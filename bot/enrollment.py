import json
import secrets
from datetime import UTC, datetime



def nonce():
    return secrets.token_hex(6)


def child_labels(rows):
    grouped = {}
    for child in rows:
        key = (child["name"].strip().casefold(), child["age"])
        grouped.setdefault(key, []).append(child)
    labels = {}
    for children in grouped.values():
        for index, child in enumerate(children, 1):
            suffix = f" · профиль {index}" if len(children) > 1 else ""
            labels[child["id"]] = f"{child['name'][:36]}, {child['age']} лет{suffix}"
    return labels


class Enrollment:
    def __init__(self, service):
        self.service = service
        self.store = service.store

    def flow(self, run_id):
        return self.store.one("SELECT * FROM adventure_wizards WHERE run_id=?", run_id)

    def ensure(self, run):
        if not self.flow(run["id"]):
            prior_date = (datetime.fromtimestamp(run["not_before"], UTC).date().isoformat()
                          if run["not_before"] else None)
            self.store.write("INSERT OR IGNORE INTO adventure_wizards(run_id,step,nonce,local_date) VALUES (?,2,?,?)",
                             run["id"], nonce(), prior_date)
        return self.flow(run["id"])

    def move(self, run_id, step):
        with self.store.transaction() as db:
            self.advance(db, run_id, step)

    @staticmethod
    def advance(db, run_id, step):
        db.execute("UPDATE adventure_wizards SET step=?,nonce=?,pending_date=NULL,delete_pending=0 WHERE run_id=?",
                   (step, nonce(), run_id))
        db.execute(
            """UPDATE parent_prompts SET action='closed',item='',run_id=NULL,child_id=NULL
               WHERE run_id=? AND action IN ('answer','choice','wizard_date','zone')""", (run_id,),
        )

    def pick(self, chat, version, kind, run_id=None):
        if kind not in ("individual", "family"):
            return None
        run = self.service.run(chat, run_id) if run_id else None
        if run_id and (not run or run["status"] != "draft"):
            return None
        current = self.selection(chat)
        if current and (current["version_id"], current["kind"], current["run_id"]) == (version, kind, run_id):
            return current
        selected = [c["id"] for c in self.service.members(run_id)] if run else []
        self.store.write("INSERT OR REPLACE INTO adventure_picks VALUES (?,?,?,?,?,?)",
                         chat, version, run_id, kind, json.dumps(selected), nonce())
        return self.selection(chat)

    def refresh_selection(self, chat):
        self.store.write("UPDATE adventure_picks SET nonce=? WHERE chat_id=?", nonce(), chat)

    def selection(self, chat):
        return self.store.one("SELECT * FROM adventure_picks WHERE chat_id=?", chat)

    def access_reason(self, child, code, run_id=None):
        if self.service.can_join(child, code, run_id):
            return ""
        right = self.store.one("SELECT state FROM participation_rights WHERE run_id=?", run_id) if run_id else None
        if right:
            return "Оформление сейчас приостановлено. Напишите организаторам через /paysupport."
        if child["status"] == "deleting":
            return "Этот профиль больше недоступен."
        if self.service.access.valid(child["id"], code):
            return "В настройках профиля нужно обновить согласие."
        previous = self.store.one(
            """SELECT 1 FROM entitlements e JOIN products p ON p.id=e.product_id
               WHERE e.child_id=? AND p.code=? AND e.ends_at<=?""", child["id"], code, int(self.service.clock()),
        )
        return ("Срок доступа закончился. Организатор может его продлить." if previous
                else "Доступ пока не открыт. Его может открыть организатор.")

    def select(self, chat, stamp, child_id):
        with self.store.transaction() as db:
            pick = self.selection(chat)
            version = self.version(pick["version_id"]) if pick and pick["nonce"] == stamp else None
            child = self.store.owner(chat, child_id)
            if not version or not child:
                return "Этот шаг уже изменился."
            selected = json.loads(pick["selected"])
            if child_id in selected and pick["kind"] == "family":
                selected.remove(child_id)
            else:
                reason = self.access_reason(child, version["code"])
                if reason:
                    return reason
                existing = self.service.open_for(child_id, version["product_id"])
                if existing and existing["id"] != pick["run_id"]:
                    return existing["id"], existing["kind"]
                selected = [child_id] if pick["kind"] == "individual" else selected + [child_id]
            db.execute("UPDATE adventure_picks SET selected=?,nonce=? WHERE chat_id=?",
                       (json.dumps(selected), nonce(), chat))
            return None

    @staticmethod
    def conflict(child, kind):
        context = "семейном" if kind == "family" else "индивидуальном"
        return f"{child['name']} уже участвует в {context} прохождении. Выберите другого ребёнка."

    def version(self, version_id):
        return self.store.one("""SELECT v.*,p.code FROM adventure_versions v JOIN products p ON p.id=v.product_id
                               WHERE v.id=?""", version_id)

    def confirm_selection(self, chat, stamp):
        with self.store.transaction() as db:
            pick = self.selection(chat)
            if not pick or pick["nonce"] != stamp:
                return None, "Состав уже изменился. Откройте актуальное оформление."
            selected = json.loads(pick["selected"])
            if len(selected) < (2 if pick["kind"] == "family" else 1):
                return None, "Для семейного приключения выберите хотя бы двоих детей."
            version = self.version(pick["version_id"])
            children = [self.store.owner(chat, ident) for ident in selected]
            if not all(children):
                return None, "Один из профилей больше недоступен. Измените состав."
            for child in children:
                reason = self.access_reason(child, version["code"])
                if reason:
                    return None, reason
                existing = self.service.open_for(child["id"], version["product_id"])
                if existing and existing["id"] != pick["run_id"]:
                    return existing["id"], existing["kind"], "Оформление уже начато."
            run_id = pick["run_id"]
            if run_id:
                run = self.service.run(chat, run_id)
                if not run or run["status"] != "draft" or self.store.one("SELECT 1 FROM participation_rights WHERE run_id=?", run_id):
                    return None, "Этот шаг больше недоступен."
                prior = {c["id"] for c in self.service.members(run_id)}
                # Add first so removing the original sole member cannot delete the run.
                db.executemany("INSERT INTO adventure_members VALUES (?,?)",
                               [(run_id, ident) for ident in set(selected) - prior])
                db.executemany("DELETE FROM adventure_members WHERE run_id=? AND child_id=?",
                               [(run_id, ident) for ident in prior - set(selected)])
                if prior != set(selected):
                    self.service.clear_connection(db, run_id)
                    db.execute("UPDATE adventure_runs SET permitted_at=NULL,connection_revision=connection_revision+1 WHERE id=?", (run_id,))
                    db.execute("UPDATE adventure_wizards SET permission=NULL WHERE run_id=?", (run_id,))
            else:
                newest = self.store.one("SELECT max(version) FROM adventure_versions WHERE product_id=?",
                                        version["product_id"])[0]
                if newest != version["version"]:
                    return None, "Вышла новая версия. Откройте приключение в каталоге."
                run_id = db.execute(
                    """INSERT INTO adventure_runs(parent_id,version_id,kind,mode,created_at)
                       VALUES (?,?,?,'shared',?) RETURNING id""",
                    (children[0]["parent_id"], version["id"], pick["kind"], int(self.service.clock())),
                ).fetchone()[0]
                db.executemany("INSERT INTO adventure_members VALUES (?,?)", [(run_id, ident) for ident in selected])
            db.execute(
                """INSERT INTO adventure_wizards(run_id,step,nonce) VALUES (?,2,?)
                   ON CONFLICT(run_id) DO UPDATE SET step=2,nonce=excluded.nonce""", (run_id, nonce()),
            )
            db.execute("DELETE FROM adventure_picks WHERE chat_id=?", (chat,))
            return run_id, ""

    def question_rows(self, run_id):
        return {(r["child_id"], r["question_key"]): json.loads(r["answer"]) for r in self.store.all(
            "SELECT * FROM adventure_answers WHERE run_id=?", run_id,
        )}

    def questions(self, run):
        content = json.loads(run["content"])
        questions = list(content.get("questions", []))
        reading = self.store.one("SELECT reading FROM participation_rights WHERE run_id=?", run["id"])
        if reading and reading["reading"]:
            historic = {key for _, key in self.question_rows(run["id"])}
            return [q for q in questions if q["key"] not in ("read", "reading_mode", "_reading_mode") or q["key"] in historic]
        if content.get("ask_reading_mode") and not any(q["key"] in ("read", "reading_mode") for q in questions):
            questions.append({"key": "_reading_mode", "type": "single", "text": "Как будете читать?",
                              "options": ["Читаем вместе с Котом", "Книга уже знакома"]})
        return questions

    def missing(self, run):
        answered = self.question_rows(run["id"])
        return next(((c, q) for c in self.service.members(run["id"]) for q in self.questions(run)
                     if (c["id"], q["key"]) not in answered), None)

    def answer(self, owner, run, child, key, value):
        if key != "_reading_mode":
            return self.service.answer(owner, run, child, key, value)
        with self.store.transaction() as db:
            entry = self.service.run(owner, run)
            if (not self.service.draft_valid(entry, child) or type(value) is not int or value not in (0, 1)
                    or not any(q["key"] == key for q in self.questions(entry))):
                return False
            db.execute("INSERT OR REPLACE INTO adventure_answers VALUES (?,?,?,?)", (run, child, key, str(value)))
            return True

    def permit(self, run):
        ident = run["id"]
        with self.store.transaction() as db:
            flow = self.flow(ident)
            if not flow or flow["step"] != 3 or self.missing(run) or not self.all_eligible(run):
                return False
            db.execute("UPDATE adventure_wizards SET permission=? WHERE run_id=?",
                       (self.service.member_stamp(ident), ident))
            self.advance(db, ident, 4)
            return True

    def all_eligible(self, run):
        members = self.service.members(run["id"])
        return (len(members) >= (2 if run["kind"] == "family" else 1)
                and all(self.service.can_join(child, run["code"], run["id"]) for child in members))

    def set_calendar_date(self, owner, ident, chosen, *, advance=False):
        with self.store.transaction() as db:
            run = self.service.run(owner, ident)
            if not run or run["status"] not in ("draft", "ready", "paused"):
                return False
            flow = self.flow(ident)
            if advance and (not flow or flow["step"] != 4 or run["status"] != "draft"):
                return False
            db.execute("UPDATE adventure_runs SET not_before=NULL WHERE id=?", (ident,))
            db.execute(
                """INSERT INTO adventure_wizards(run_id,step,nonce,local_date,calendar_selected) VALUES (?,?,?,?,1)
                   ON CONFLICT(run_id) DO UPDATE SET local_date=excluded.local_date,calendar_selected=1""",
                (ident, 5 if advance else 4, nonce(), chosen.isoformat() if chosen else None),
            )
            if advance:
                self.advance(db, ident, 5)
        return True

    def finish(self, owner, ident, mode, stamp):
        with self.store.transaction() as db:
            run = self.service.run(owner, ident)
            flow = self.flow(ident)
            if (not run or run["status"] != "draft" or not flow or flow["step"] != 5 or flow["nonce"] != stamp
                    or flow["permission"] != self.service.member_stamp(ident)
                    or self.missing(run) or not self.all_eligible(run) or mode not in ("shared", "separate")
                    or ((run["kind"] == "family" or any(c["age"] >= 18 for c in self.service.members(ident)))
                        and mode != "shared")):
                return False
            choices = [r["answer"] for r in self.store.all(
                "SELECT answer FROM adventure_answers WHERE run_id=? AND question_key='_reading_mode'", ident,
            )]
            reading = ("familiar" if all(choice == "1" for choice in choices) else "together") if choices else run["reading"]
            db.execute("UPDATE adventure_runs SET status='ready',mode=?,permitted_at=?,reading=? WHERE id=?",
                       (mode, int(self.service.clock()), reading, ident))
            return True

    def delete(self, owner, ident, stamp):
        with self.store.transaction() as db:
            run = self.service.run(owner, ident)
            flow = self.flow(ident)
            if not run or run["status"] != "draft" or not flow or flow["nonce"] != stamp or not flow["delete_pending"] or self.store.one("SELECT 1 FROM participation_rights WHERE run_id=?", ident):
                return False
            db.execute("DELETE FROM adventure_runs WHERE id=?", (ident,))
            return True


    def reopen(self, owner, ident, revision):
        with self.store.transaction() as db:
            run = self.service.run(owner, ident)
            flow = self.flow(ident)
            if (not run or not flow or run["status"] != "ready" or run["connection_revision"] != revision
                    or self.store.one("SELECT 1 FROM adventure_connections WHERE run_id=?", ident)):
                return False
            self.service.clear_connection(db, ident)
            db.execute("""UPDATE adventure_runs SET status='draft',permitted_at=NULL,
                          connection_revision=connection_revision+1 WHERE id=?""", (ident,))
            db.execute("UPDATE adventure_wizards SET step=2,nonce=?,permission=NULL WHERE run_id=?",
                       (nonce(), ident))
            return True
