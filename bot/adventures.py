import hashlib
import json
import re
import secrets
import time

from .access import Access
from .terms import consent_allows_play


def text_field(value, limit):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit


def validate_content(data):
    if not isinstance(data, dict):
        raise ValueError("Ожидается объект с настройками приключения.")
    if not text_field(data.get("title"), 100) or not text_field(data.get("description"), 1400):
        raise ValueError("Укажите название и описание.")
    if data.get("format") not in ("one_book", "several_books", "author", "theme"):
        raise ValueError("Неизвестный формат приключения.")
    books = data.get("books")
    if not isinstance(books, list) or not books or any(
        not isinstance(b, dict) or not text_field(b.get("title"), 140) or not text_field(b.get("author"), 100)
        for b in books
    ):
        raise ValueError("Нужен список произведений с названием и автором.")
    if len(books) > 30 or (data["format"] == "one_book" and len(books) != 1):
        raise ValueError("Список произведений не соответствует формату или слишком длинный.")
    if data["format"] == "several_books" and len(books) < 2:
        raise ValueError("Укажите несколько произведений.")
    if data["format"] == "author" and len({b["author"].strip().casefold() for b in books}) != 1:
        raise ValueError("Для этого формата укажите произведения одного автора.")
    ages = data.get("age")
    if not isinstance(ages, list) or len(ages) != 2 or any(type(a) is not int for a in ages) or not 0 <= ages[0] <= ages[1] <= 999:
        raise ValueError("Укажите возрастной диапазон.")
    if type(data.get("days")) is not int or not 1 <= data["days"] <= 3650:
        raise ValueError("Укажите продолжительность в днях.")
    cover = data.get("cover")
    if cover is not None and (not text_field(cover, 500) or
                              not (cover.startswith("https://") or re.fullmatch(r"[A-Za-z0-9_-]+", cover))):
        raise ValueError("Укажите Telegram file_id либо HTTPS-адрес обложки.")
    questions = data.get("questions", [])
    if not isinstance(questions, list):
        raise ValueError("Анкета должна быть списком вопросов.")
    keys = set()
    for question in questions:
        if not isinstance(question, dict) or not isinstance(question.get("key"), str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,20}", question["key"]):
            raise ValueError("У каждого вопроса нужен короткий постоянный ключ.")
        if question["key"] in keys or not text_field(question.get("text"), 500):
            raise ValueError("Повтор ключа или пустой текст вопроса.")
        keys.add(question["key"])
        kind = question.get("type")
        if kind not in ("single", "multiple", "text") or type(question.get("required", True)) is not bool:
            raise ValueError("Проверьте тип и обязательность вопроса.")
        options = question.get("options", [])
        if kind != "text" and (
            not isinstance(options, list) or not 1 <= len(options) <= 40
            or any(not text_field(option, 55) for option in options) or len(set(options)) != len(options)
        ):
            raise ValueError("Проверьте варианты ответа.")
    if type(data.get("subtitle_includes_duration", False)) is not bool:
        raise ValueError("Проверьте параметр subtitle_includes_duration.")
    if type(data.get("commercial", False)) is not bool:
        raise ValueError("Параметр commercial должен быть логическим.")
    if data.get("stars") is not None and (type(data["stars"]) is not int or not 1 <= data["stars"] <= 10000):
        raise ValueError("Цена должна быть целым числом Stars.")
    for field, limit in (("subtitle", 120), ("includes", 800), ("participation_terms", 800), ("spoilers", 280)):
        if field in data and not text_field(data[field], limit):
            raise ValueError(f"Проверьте поле {field}.")
    illustrations = data.get("illustrations", [])
    if not isinstance(illustrations, list) or any(
        not text_field(item, 500) or not (item.startswith("https://") or re.fullmatch(r"[A-Za-z0-9_-]+", item))
        for item in illustrations
    ):
        raise ValueError("Проверьте список иллюстраций.")
    return data


def token_digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


class Adventures:
    def __init__(self, store, clock=time.time):
        self.store = store
        self.clock = clock
        self.access = Access(store, clock)

    def publish(self, code, content):
        validate_content(content)
        if not re.fullmatch(r"[a-z0-9_-]{1,32}", code):
            raise ValueError("Некорректный код приключения.")
        with self.store.transaction() as db:
            db.execute("INSERT OR IGNORE INTO products(code,name) VALUES (?,?)", (code, content["title"]))
            product = self.store.one("SELECT id FROM products WHERE code=?", code)[0]
            return db.execute(
                """INSERT INTO adventure_versions(product_id,version,title,content)
                   SELECT ?, COALESCE(MAX(version),0)+1, ?, ? FROM adventure_versions WHERE product_id=?
                   RETURNING id""", (product, content["title"], json.dumps(content, ensure_ascii=False), product),
            ).fetchone()[0]

    def catalog(self, offset=0):
        return self.store.all(
            """SELECT v.* FROM adventure_versions v WHERE NOT EXISTS
               (SELECT 1 FROM adventure_versions n WHERE n.product_id=v.product_id AND n.version>v.version)
               ORDER BY v.title, v.id LIMIT 9 OFFSET ?""", offset,
        )

    def run(self, owner, run_id):
        return self.store.one(
            """SELECT r.*, v.title, v.content, v.product_id, p.code FROM adventure_runs r
               JOIN parents a ON a.id=r.parent_id JOIN adventure_versions v ON v.id=r.version_id
               JOIN products p ON p.id=v.product_id WHERE a.telegram_id=? AND r.id=?""", owner, run_id,
        )

    def members(self, run_id):
        return self.store.all(
            """SELECT c.* FROM adventure_members m JOIN children c ON c.id=m.child_id
               WHERE m.run_id=? ORDER BY c.id""", run_id,
        )

    def can_join(self, child, code, run_id=None):
        right = self.store.one("SELECT state FROM participation_rights WHERE run_id=?", run_id) if run_id else None
        has_access = right["state"] == "valid" if right else self.access.valid(child["id"], code)
        return (child["status"] != "deleting" and has_access
                and consent_allows_play(self.store, child["id"])
                and self.store.one("SELECT 1 FROM consents WHERE child_id=? AND revoked_at IS NULL", child["id"]))

    def begin(self, owner, version_id, child_id, kind):
        if kind not in ("individual", "family"):
            return None
        with self.store.transaction() as db:
            child = self.store.owner(owner, child_id)
            version = self.store.one(
                """SELECT v.*,p.code FROM adventure_versions v JOIN products p ON p.id=v.product_id
                   WHERE v.id=? AND v.version=(SELECT max(version) FROM adventure_versions WHERE product_id=p.id)""",
                version_id,
            )
            if not child or not version or not self.can_join(child, version["code"]):
                return None
            existing = self.open_for(child_id, version["product_id"])
            if existing:
                return existing["id"] if existing["kind"] == kind else None
            run_id = db.execute(
                """INSERT INTO adventure_runs(parent_id,version_id,kind,mode,created_at)
                   VALUES (?,?,?,'shared',?) RETURNING id""",
                (child["parent_id"], version_id, kind, int(self.clock())),
            ).fetchone()[0]
            db.execute("INSERT INTO adventure_members VALUES (?,?)", (run_id, child_id))
            return run_id

    def open_for(self, child_id, product_id):
        return self.store.one(
            """SELECT r.id,r.kind FROM adventure_members m JOIN adventure_runs r ON r.id=m.run_id
               JOIN adventure_versions v ON v.id=r.version_id WHERE m.child_id=? AND v.product_id=?
               AND r.status IN ('draft','ready','paused')""", child_id, product_id,
        )

    def add_member(self, owner, run_id, child_id):
        with self.store.transaction() as db:
            run = self.run(owner, run_id)
            child = self.store.owner(owner, child_id)
            if (not run or run["kind"] != "family" or run["status"] != "draft" or not child
                    or not self.can_join(child, run["code"], run["id"]) or self.open_for(child_id, run["product_id"])):
                return False
            return bool(db.execute("INSERT INTO adventure_members VALUES (?,?)", (run_id, child_id)).rowcount)

    def draft_valid(self, run, child_id):
        return (run and run["status"] == "draft" and any(
            child["id"] == child_id and self.can_join(child, run["code"], run["id"]) for child in self.members(run["id"])
        ))

    def answer(self, owner, run_id, child_id, key, value):
        with self.store.transaction() as db:
            run = self.run(owner, run_id)
            if not self.draft_valid(run, child_id):
                return False
            question = next((q for q in json.loads(run["content"]).get("questions", []) if q["key"] == key), None)
            if not question or not valid_answer(question, value):
                return False
            db.execute(
                """INSERT INTO adventure_answers VALUES (?,?,?,?) ON CONFLICT(run_id,child_id,question_key)
                   DO UPDATE SET answer=excluded.answer""", (run_id, child_id, key, json.dumps(value, ensure_ascii=False)),
            )
            return True

    def member_stamp(self, run_id):
        return token_digest(",".join(str(child["id"]) for child in self.members(run_id)))[:24]

    def finish_form(self, owner, run_id, expected_members=None):
        with self.store.transaction() as db:
            run = self.run(owner, run_id)
            if not run or run["status"] != "draft":
                return False
            if expected_members is not None and expected_members != self.member_stamp(run_id):
                return False
            members = self.members(run_id)
            if len(members) < (2 if run["kind"] == "family" else 1):
                return False
            expected = {q["key"] for q in json.loads(run["content"]).get("questions", [])}
            for child in members:
                if not self.can_join(child, run["code"], run["id"]):
                    return False
                answered = self.store.all(
                    "SELECT question_key FROM adventure_answers WHERE run_id=? AND child_id=?", run_id, child["id"],
                )
                if expected != {row[0] for row in answered}:
                    return False
            db.execute("UPDATE adventure_runs SET status='ready',permitted_at=? WHERE id=?",
                       (int(self.clock()), run_id))
            return True

    def set_mode(self, owner, run_id, mode, revision=None):
        with self.store.transaction() as db:
            run = self.run(owner, run_id)
            if (not run or run["status"] not in ("draft", "ready", "paused")
                    or (revision is not None and revision != run["connection_revision"])
                    or mode not in ("shared", "separate")
                    or (mode == "separate" and (run["kind"] == "family"
                        or any(child["age"] >= 18 for child in self.members(run_id))))):
                return False
            if run["mode"] != mode:
                self.clear_connection(db, run_id)
                db.execute("UPDATE adventure_runs SET mode=?,connection_revision=connection_revision+1 WHERE id=?", (mode, run_id))
            return True

    @staticmethod
    def clear_connection(db, run_id):
        db.execute("DELETE FROM adventure_connections WHERE run_id=?", (run_id,))
        db.execute("DELETE FROM adventure_invites WHERE run_id=?", (run_id,))

    def transition(self, owner, run_id, target):
        sources = {"paused": ("ready",), "ready": ("paused",), "cancelled": ("draft", "ready", "paused"),
                   "completed": ("ready", "paused")}
        with self.store.transaction() as db:
            run = self.run(owner, run_id)
            if not run or run["status"] not in sources[target]:
                return False
            ended = target in ("cancelled", "completed")
            if ended or target == "paused":
                db.execute("DELETE FROM adventure_invites WHERE run_id=?", (run_id,))
                db.execute("UPDATE adventure_runs SET connection_revision=connection_revision+1 WHERE id=?", (run_id,))
            if ended:
                self.clear_connection(db, run_id)
            db.execute("UPDATE adventure_runs SET status=?,ended_at=? WHERE id=?",
                       (target, int(self.clock()) if ended else None, run_id))
            return True

    def connectable(self, run):
        return (run and run["status"] == "ready" and run["permitted_at"] is not None
                and (members := self.members(run["id"])) and all(self.can_join(c, run["code"], run["id"]) for c in members))

    def issue(self, owner, run_id, mode, revision=None):
        token = secrets.token_urlsafe(24)
        with self.store.transaction() as db:
            run = self.run(owner, run_id)
            if (not self.connectable(run) or run["mode"] != mode
                    or (revision is not None and run["connection_revision"] != revision) or self.store.one(
                "SELECT 1 FROM adventure_connections WHERE run_id=?", run_id,
            )):
                return None
            db.execute("INSERT OR REPLACE INTO adventure_invites(run_id,digest,expires_at) VALUES (?,?,?)",
                       (run_id, token_digest(token), int(self.clock()) + 86400))
            db.execute("UPDATE adventure_runs SET connection_revision=connection_revision+1 WHERE id=?", (run_id,))
        return token

    def redeem(self, token, account, game_id):
        if not re.fullmatch(r"[A-Za-z0-9_-]{32}", token):
            return None
        with self.store.transaction() as db:
            invite = self.store.one(
                """SELECT i.run_id,p.telegram_id AS owner FROM adventure_invites i
                   JOIN adventure_runs r ON r.id=i.run_id JOIN parents p ON p.id=r.parent_id
                   WHERE i.digest=? AND i.expires_at>? AND i.claimant IS NULL""",
                token_digest(token), int(self.clock()),
            )
            if not invite:
                return None
            run = self.run(invite["owner"], invite["run_id"])
            if not self.connectable(run):
                return None
            if run["mode"] == "shared":
                if account == invite["owner"] and self.bind(db, run["id"], account, game_id):
                    self.save_receipt(db, run["id"], token_digest(token))
                    db.execute("DELETE FROM adventure_invites WHERE run_id=?", (run["id"],))
                    return invite["owner"], run["id"], None
                return None
            if (account == invite["owner"] or self.store.one("SELECT 1 FROM parents WHERE telegram_id=?", account)
                    or self.store.one("SELECT 1 FROM adventure_connections WHERE bot_id=? AND account_id=?", game_id, account)):
                return None
            request = secrets.token_hex(12)
            db.execute("UPDATE adventure_invites SET claimant=?,request=? WHERE run_id=?",
                       (account, request, run["id"]))
            return invite["owner"], run["id"], request

    def decide(self, owner, request, approve, game_id):
        with self.store.transaction() as db:
            invite = self.store.one("SELECT * FROM adventure_invites WHERE request=? AND expires_at>?",
                                    request, int(self.clock()))
            run = self.run(owner, invite["run_id"]) if invite else None
            if not self.connectable(run) or run["mode"] != "separate":
                return False
            if approve and (self.store.one("SELECT 1 FROM parents WHERE telegram_id=?", invite["claimant"])
                            or not self.bind(db, run["id"], invite["claimant"], game_id)):
                return False
            if approve:
                self.save_receipt(db, run["id"], invite["digest"])
            db.execute("DELETE FROM adventure_invites WHERE run_id=?", (run["id"],))
            return True

    @staticmethod
    def save_receipt(db, run_id, digest):
        db.execute(
            """INSERT INTO invitation_receipts(digest,run_id,generation)
               SELECT ?,run_id,generation FROM adventure_connections WHERE run_id=?""", (digest, run_id),
        )

    def link_state(self, token, account, game_id):
        if not re.fullmatch(r"[A-Za-z0-9_-]{32}", token):
            return None
        digest = token_digest(token)
        if self.store.one(
            """SELECT 1 FROM invitation_receipts r JOIN adventure_connections c
               ON c.run_id=r.run_id AND c.generation=r.generation
               WHERE r.digest=? AND c.bot_id=? AND c.account_id=?""", digest, game_id, account,
        ):
            return "connected"
        pending = self.store.one(
            """SELECT i.*,p.telegram_id AS owner FROM adventure_invites i
               JOIN adventure_runs r ON r.id=i.run_id JOIN parents p ON p.id=r.parent_id WHERE i.digest=?""", digest,
        )
        if not pending or account not in (pending["owner"], pending["claimant"]):
            return None
        if pending["expires_at"] <= self.clock():
            return "expired"
        return "pending" if pending["claimant"] == account else None

    @staticmethod
    def bind(db, run_id, account, game_id):
        return db.execute("INSERT OR IGNORE INTO adventure_connections VALUES (?,?,?,?)",
                          (run_id, game_id, account, secrets.token_hex(16))).rowcount

    def disconnect(self, owner, run_id, revision=None):
        with self.store.transaction() as db:
            run = self.run(owner, run_id)
            if not run or (revision is not None and run["connection_revision"] != revision):
                return False
            self.clear_connection(db, run_id)
            db.execute("UPDATE adventure_runs SET connection_revision=connection_revision+1 WHERE id=?", (run_id,))
            return True


    def choose_reading(self, owner, run_id, reading):
        if reading not in ("together", "familiar"):
            return False
        return bool(self.store.write(
            """UPDATE adventure_runs SET reading=? WHERE status='draft' AND id=?
               AND parent_id=(SELECT id FROM parents WHERE telegram_id=?)""", reading, run_id, owner,
        ))

    def is_due(self, run):
        return bool(self.connectable(run) and
                    (run["not_before"] is None or run["not_before"] <= self.clock()))

    def defer(self, owner, run_id, starts):
        with self.store.transaction() as db:
            run = self.run(owner, run_id)
            if not run or run["status"] not in ("draft", "ready", "paused"):
                return False
            db.execute("UPDATE adventure_runs SET not_before=? WHERE id=?", (starts, run_id))
            return True

    def gift(self, owner, child_id, code, days):
        with self.store.transaction() as db:
            child = self.store.owner(owner, child_id)
            product = self.store.one(
                """SELECT p.id FROM products p WHERE p.code=? AND EXISTS
                   (SELECT 1 FROM adventure_versions v WHERE v.product_id=p.id)""", code,
            )
            if not child or child["status"] == "deleting" or not product or not 1 <= days <= 3650:
                return None
            return db.execute(
                """INSERT INTO adventure_gifts(parent_id,child_id,product_id,days)
                   VALUES (?,?,?,?) RETURNING id""", (child["parent_id"], child_id, product["id"], days),
            ).fetchone()[0]

    def accept_gift(self, owner, gift_id):
        now = int(self.clock())
        with self.store.transaction() as db:
            gift = db.execute(
                """UPDATE adventure_gifts SET accepted_at=? WHERE id=? AND accepted_at IS NULL AND
                   parent_id=(SELECT id FROM parents WHERE telegram_id=?) AND
                   child_id IN (SELECT id FROM children WHERE status<>'deleting')
                   RETURNING child_id, product_id, days""", (now, gift_id, owner),
            ).fetchone()
            if not gift:
                return False
            db.execute(
                """INSERT INTO entitlements(child_id,product_id,starts_at,ends_at) VALUES (?,?,?,?)
                   ON CONFLICT(child_id,product_id) WHERE revoked_at IS NULL
                   DO UPDATE SET ends_at=max(entitlements.ends_at,excluded.starts_at)+?""",
                (gift["child_id"], gift["product_id"], now, now + gift["days"] * 86400, gift["days"] * 86400),
            )
            return True


def valid_answer(question, value):
    if value is None:
        return not question.get("required", True)
    if question["type"] == "text":
        return text_field(value, 500)
    size = len(question["options"])
    if question["type"] == "single":
        return type(value) is int and 0 <= value < size
    return (isinstance(value, list) and bool(value) and all(type(v) is int and 0 <= v < size for v in value)
            and len(set(value)) == len(value))
