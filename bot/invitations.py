import hashlib
import re
import secrets
import time


def digest(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()


class Invitations:
    def __init__(self, store, clock=time.time):
        self.store = store
        self.clock = clock

    def issue(self, owner_id, child_id):
        token = secrets.token_urlsafe(24)
        with self.store.transaction() as db:
            child = self.store.owner(owner_id, child_id)
            if not child or child["status"] == "deleting" or child["mode"] != "separate":
                return None
            if self.store.one("SELECT 1 FROM chat_bindings WHERE child_id=?", child_id):
                return None
            db.execute(
                """INSERT INTO invitations(child_id,digest,expires_at) VALUES (?,?,?)
                   ON CONFLICT(child_id) DO UPDATE SET digest=excluded.digest,
                   expires_at=excluded.expires_at, claimant=NULL, request_id=NULL""",
                (child_id, digest(token), int(self.clock()) + 86400),
            )
        return token

    def claim(self, token, account_id):
        if not re.fullmatch(r"[A-Za-z0-9_-]{32}", token):
            return None
        request_id = secrets.token_hex(12)
        with self.store.transaction() as db:
            if self.store.one("SELECT 1 FROM parents WHERE telegram_id=?", account_id):
                return None
            if self.store.one("SELECT 1 FROM chat_bindings WHERE telegram_id=?", account_id):
                return None
            row = db.execute(
                """UPDATE invitations SET claimant=?, request_id=?
                   WHERE digest=? AND expires_at>? AND claimant IS NULL
                   RETURNING child_id""", (account_id, request_id, digest(token), int(self.clock())),
            ).fetchone()
            if not row:
                return None
            return self.store.one(
                """SELECT c.name, p.telegram_id, i.request_id
                   FROM children c JOIN parents p ON p.id=c.parent_id
                   JOIN invitations i ON i.child_id=c.id WHERE c.id=?""", row["child_id"],
            )

    def pending(self, owner_id, child_id):
        return self.store.one(
            """SELECT i.claimant, i.request_id FROM invitations i JOIN children c ON c.id=i.child_id
               JOIN parents p ON p.id=c.parent_id WHERE p.telegram_id=? AND c.id=?
               AND i.claimant IS NOT NULL AND i.expires_at>?""",
            owner_id, child_id, int(self.clock()),
        )

    def decide(self, owner_id, request_id, approve):
        with self.store.transaction() as db:
            row = self.store.one(
                """SELECT i.child_id,i.claimant FROM invitations i JOIN children c ON c.id=i.child_id
                   JOIN parents p ON p.id=c.parent_id
                   WHERE p.telegram_id=? AND i.request_id=? AND i.expires_at>?
                   AND c.status<>'deleting' AND c.mode='separate'""",
                owner_id, request_id, int(self.clock()),
            )
            if not row:
                return None
            if approve:
                if self.store.one("SELECT 1 FROM parents WHERE telegram_id=?", row["claimant"]):
                    return None
                bound = db.execute(
                    "INSERT OR IGNORE INTO chat_bindings VALUES (?,?,'separate')",
                    (row["child_id"], row["claimant"]),
                ).rowcount
                if not bound:
                    return None
            db.execute("DELETE FROM invitations WHERE child_id=?", (row["child_id"],))
            return row["claimant"]

    def set_mode(self, owner_id, child_id, mode):
        with self.store.transaction() as db:
            row = self.store.owner(owner_id, child_id)
            if not row or row["status"] == "deleting":
                return False
            db.execute(
                """DELETE FROM pending_routes WHERE chat_id IN
                   (SELECT telegram_id FROM chat_bindings WHERE child_id=?)""", (child_id,),
            )
            db.execute("DELETE FROM invitations WHERE child_id=?", (child_id,))
            db.execute("DELETE FROM chat_bindings WHERE child_id=?", (child_id,))
            db.execute("UPDATE children SET mode=? WHERE id=?", (mode, child_id))
            db.execute("UPDATE parents SET active_child=NULL WHERE active_child=?", (child_id,))
            if mode == "shared":
                db.execute("INSERT INTO chat_bindings VALUES (?,?,'shared')", (child_id, owner_id))
            return True
