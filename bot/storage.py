import hashlib
import sqlite3
import time
from contextlib import contextmanager

from .commerce_schema import READING_SCHEMA, SCHEMA as COMMERCE_SCHEMA
from .adventure_schema import PARENT_FLOW_SCHEMA, SCHEMA as ADVENTURE_SCHEMA, WIZARD_SCHEMA

SCHEMA = """
CREATE TABLE IF NOT EXISTS parents (
    id INTEGER PRIMARY KEY,
    telegram_id INTEGER NOT NULL UNIQUE,
    welcomed INTEGER NOT NULL DEFAULT 0,
    active_child INTEGER REFERENCES children(id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS children (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    parent_id INTEGER NOT NULL REFERENCES parents(id),
    name TEXT NOT NULL,
    age INTEGER NOT NULL CHECK (age BETWEEN 0 AND 17),
    mode TEXT NOT NULL CHECK (mode IN ('shared', 'separate')),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'active', 'paused', 'deleting'))
);
CREATE TABLE IF NOT EXISTS consents (
    id INTEGER PRIMARY KEY,
    child_id INTEGER NOT NULL REFERENCES children(id) ON DELETE CASCADE,
    parent_id INTEGER NOT NULL REFERENCES parents(id),
    version TEXT NOT NULL,
    granted_at INTEGER NOT NULL,
    revoked_at INTEGER
);
CREATE TABLE IF NOT EXISTS registration (
    parent_id INTEGER PRIMARY KEY REFERENCES parents(id) ON DELETE CASCADE,
    step TEXT NOT NULL,
    version TEXT NOT NULL,
    granted_at INTEGER,
    name TEXT,
    age INTEGER,
    nonce TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS admin_topics (
    child_id INTEGER PRIMARY KEY REFERENCES children(id) ON DELETE CASCADE,
    group_id INTEGER NOT NULL,
    thread_id INTEGER,
    state TEXT NOT NULL DEFAULT 'new' CHECK (state IN ('new', 'creating', 'ready')),
    UNIQUE (group_id, thread_id)
);
CREATE TABLE IF NOT EXISTS chat_bindings (
    child_id INTEGER PRIMARY KEY REFERENCES children(id) ON DELETE CASCADE,
    telegram_id INTEGER NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('shared', 'separate'))
);
CREATE UNIQUE INDEX IF NOT EXISTS separate_account
    ON chat_bindings(telegram_id) WHERE mode='separate';
CREATE TABLE IF NOT EXISTS invitations (
    child_id INTEGER PRIMARY KEY REFERENCES children(id) ON DELETE CASCADE,
    digest TEXT NOT NULL UNIQUE,
    expires_at INTEGER NOT NULL,
    claimant INTEGER,
    request_id TEXT UNIQUE
);
CREATE TABLE IF NOT EXISTS message_routes (
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    child_id INTEGER NOT NULL REFERENCES children(id) ON DELETE CASCADE,
    PRIMARY KEY(chat_id,message_id)
);
CREATE TABLE IF NOT EXISTS pending_routes (
    chat_id INTEGER PRIMARY KEY,
    message_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS delete_requests (
    child_id INTEGER NOT NULL REFERENCES children(id) ON DELETE CASCADE,
    actor_id INTEGER NOT NULL,
    channel TEXT NOT NULL CHECK (channel IN ('parent', 'staff')),
    token TEXT NOT NULL UNIQUE,
    expires_at INTEGER NOT NULL,
    PRIMARY KEY(child_id, actor_id, channel)
);
CREATE TABLE IF NOT EXISTS processed_updates (
    bot_id INTEGER NOT NULL,
    update_id INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    PRIMARY KEY(bot_id, update_id)
);
CREATE INDEX IF NOT EXISTS processed_updates_expiry ON processed_updates(expires_at);
CREATE TABLE IF NOT EXISTS pressed_actions (
    fingerprint TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS child_welcomes (
    child_id INTEGER PRIMARY KEY REFERENCES children(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS topic_titles (
    child_id INTEGER PRIMARY KEY REFERENCES admin_topics(child_id) ON DELETE CASCADE,
    title TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS consent_requests (
    child_id INTEGER PRIMARY KEY REFERENCES children(id) ON DELETE CASCADE,
    token TEXT NOT NULL UNIQUE,
    version TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY,
    code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS entitlements (
    id INTEGER PRIMARY KEY,
    child_id INTEGER NOT NULL REFERENCES children(id) ON DELETE CASCADE,
    product_id INTEGER NOT NULL REFERENCES products(id),
    starts_at INTEGER NOT NULL,
    ends_at INTEGER NOT NULL CHECK (ends_at > starts_at),
    revoked_at INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS current_entitlement
    ON entitlements(child_id,product_id) WHERE revoked_at IS NULL;
"""


SCHEMA_VERSION = 6
TWO_BOT_SCHEMA = """
CREATE TABLE IF NOT EXISTS bot_identities (
    role TEXT PRIMARY KEY CHECK (role IN ('parent', 'game')),
    bot_id INTEGER NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS game_topics (
    group_id INTEGER NOT NULL,
    thread_id INTEGER NOT NULL,
    bot_id INTEGER NOT NULL REFERENCES bot_identities(bot_id),
    notice_state TEXT NOT NULL CHECK (notice_state IN ('posting', 'sent', 'pinned')),
    notice_message_id INTEGER,
    CHECK ((notice_state='posting') = (notice_message_id IS NULL)),
    PRIMARY KEY(group_id, thread_id)
);
"""


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.execute("PRAGMA secure_delete = ON")
        try:
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise ValueError("База создана более новой версией бота.")
            migrations = ((1, SCHEMA + TWO_BOT_SCHEMA), (2, ADVENTURE_SCHEMA), (3, WIZARD_SCHEMA), (4, PARENT_FLOW_SCHEMA))
            for target, schema in migrations:
                if version < target:
                    self.db.executescript(
                        "BEGIN IMMEDIATE;\n" + schema + f"\nPRAGMA user_version = {target};\nCOMMIT;"
                    )
            if version < 5:
                self.migrate_commerce()
            if version < 6:
                self.migrate_reading()
        except Exception:
            self.db.close()
            raise

    def migrate_reading(self):
        with self.transaction() as db:
            # Recheck after acquiring the lock in case another process just migrated.
            if db.execute("PRAGMA user_version").fetchone()[0] >= 6:
                return
            for statement in READING_SCHEMA.split(";"):
                if statement.strip():
                    db.execute(statement)
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("Обновление базы не прошло проверку связей.")
            db.execute("PRAGMA user_version=6")

    def migrate_commerce(self):
        # Rebuild the age constraint without running ON DELETE actions on existing children.
        self.db.execute("PRAGMA foreign_keys=OFF")
        try:
            self.db.executescript("""
                BEGIN IMMEDIATE;
                DROP TRIGGER IF EXISTS retire_child_prompts;
                CREATE TABLE children_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    parent_id INTEGER NOT NULL REFERENCES parents(id),
                    name TEXT NOT NULL,
                    age INTEGER NOT NULL CHECK(age>=0),
                    mode TEXT NOT NULL CHECK(mode IN ('shared','separate')),
                    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','active','paused','deleting'))
                );
                INSERT INTO children_new SELECT * FROM children;
                UPDATE sqlite_sequence SET seq=max(seq,COALESCE(
                    (SELECT seq FROM sqlite_sequence WHERE name='children'),0)) WHERE name='children_new';
                INSERT INTO sqlite_sequence(name,seq)
                    SELECT 'children_new',seq FROM sqlite_sequence WHERE name='children'
                    AND NOT EXISTS (SELECT 1 FROM sqlite_sequence WHERE name='children_new');
                DROP TABLE children;
                ALTER TABLE children_new RENAME TO children;
            """ + COMMERCE_SCHEMA)
            if self.db.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("Обновление базы не прошло проверку связей.")
            self.db.execute("PRAGMA user_version=5")
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        finally:
            self.db.execute("PRAGMA foreign_keys=ON")

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        with self.db:
            yield self.db

    def one(self, sql, *args):
        return self.db.execute(sql, args).fetchone()

    def all(self, sql, *args):
        return self.db.execute(sql, args).fetchall()

    def write(self, sql, *args):
        with self.transaction() as db:
            return db.execute(sql, args).rowcount

    def claim_update(self, bot_id, update_id):
        now = int(time.time())
        with self.transaction() as db:
            db.execute("DELETE FROM processed_updates WHERE expires_at<=?", (now,))
            return bool(db.execute(
                "INSERT OR IGNORE INTO processed_updates VALUES (?,?,?)",
                (bot_id, update_id, now + 172800),
            ).rowcount)

    def claim_action(self, bot_id, chat_id, prompt_id, data):
        key = f"{bot_id}:{chat_id}:{prompt_id}:{data}"
        fingerprint = hashlib.sha256(key.encode()).hexdigest()
        return bool(self.write("INSERT OR IGNORE INTO pressed_actions VALUES (?)", fingerprint))

    def bind_bots(self, parent_id, game_id=None):
        identities = {"parent": parent_id}
        if game_id is not None:
            if game_id == parent_id:
                raise ValueError("Для родительского и игрового ботов нужны разные токены.")
            identities["game"] = game_id
        with self.transaction() as db:
            for role, bot_id in identities.items():
                bound = self.one("SELECT role, bot_id FROM bot_identities WHERE role=? OR bot_id=?", role, bot_id)
                if bound and (bound["role"], bound["bot_id"]) != (role, bot_id):
                    raise ValueError("Этот бот не соответствует роли, записанной в базе.")
                if not bound:
                    db.execute("INSERT INTO bot_identities VALUES (?,?)", (role, bot_id))

    def parent(self, telegram_id):
        self.write("INSERT OR IGNORE INTO parents(telegram_id) VALUES (?)", telegram_id)
        return self.one("SELECT * FROM parents WHERE telegram_id=?", telegram_id)

    def owner(self, telegram_id, child_id):
        return self.one(
            """SELECT c.*, p.telegram_id FROM children c JOIN parents p ON p.id=c.parent_id
               WHERE p.telegram_id=? AND c.id=?""", telegram_id, child_id,
        )

    def register(self, parent_id, mode, group_id, nonce="", *, version=None, legacy=True):
        with self.transaction() as db:
            draft = db.execute(
                "SELECT * FROM registration WHERE parent_id=? AND step='mode' AND nonce=?", (parent_id, nonce),
            ).fetchone()
            if not draft or (version is not None and draft["version"] != version):
                return None
            child_id = db.execute(
                "INSERT INTO children(parent_id,name,age,mode) VALUES (?,?,?,?)",
                (parent_id, draft["name"], draft["age"], mode),
            ).lastrowid
            db.execute(
                "INSERT INTO consents(child_id,parent_id,version,granted_at) VALUES (?,?,?,?)",
                (child_id, parent_id, draft["version"], draft["granted_at"]),
            )
            if legacy:
                db.execute("INSERT INTO admin_topics(child_id,group_id) VALUES (?,?)", (child_id, group_id))
            if mode == "shared" and legacy:
                db.execute(
                    """INSERT INTO chat_bindings(child_id,telegram_id,mode)
                       SELECT ?,telegram_id,'shared' FROM parents WHERE id=?""", (child_id, parent_id),
                )
            if mode == "shared" and legacy:
                db.execute(
                    "UPDATE parents SET active_child=? WHERE id=? AND active_child IS NULL",
                    (child_id, parent_id),
                )
            pending_role = self.one("SELECT role FROM purchase_registration WHERE parent_id=?", parent_id)
            role = pending_role["role"] if pending_role else "minor"
            if (draft["age"] >= 18) != (role == "self"):
                raise ValueError("Возраст не соответствует выбранному способу участия.")
            db.execute("INSERT INTO profile_roles VALUES (?,?)", (child_id, role))
            db.execute("DELETE FROM registration WHERE parent_id=?", (parent_id,))
            return child_id
