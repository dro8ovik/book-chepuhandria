import time


class Access:
    def __init__(self, store, clock=time.time):
        self.store = store
        self.clock = clock

    def valid(self, child, product):
        now = int(self.clock())
        return bool(self.store.one(
            """SELECT 1 FROM entitlements e JOIN products p ON p.id=e.product_id
               JOIN children c ON c.id=e.child_id
               WHERE e.child_id=? AND p.code=? AND e.revoked_at IS NULL
               AND c.status<>'deleting' AND e.starts_at<=? AND e.ends_at>?""",
            child, product, now, now,
        ))

    def change(self, operation, child, code, days=None):
        now = int(self.clock())
        with self.store.transaction() as db:
            product = self.store.one("SELECT id FROM products WHERE code=?", code)
            profile = self.store.one("SELECT id FROM children WHERE id=? AND status<>'deleting'", child)
            if not product or not profile:
                return False
            current = self.store.one(
                """SELECT * FROM entitlements WHERE child_id=? AND product_id=?
                   AND revoked_at IS NULL""", child, product["id"],
            )
            if operation == "revoke":
                if not current:
                    return False
                db.execute("UPDATE entitlements SET revoked_at=? WHERE id=?", (now, current["id"]))
                return True
            if operation not in {"grant", "extend"} or not isinstance(days, int) or not 1 <= days <= 3650:
                return False
            duration = days * 86400
            if operation == "extend":
                if not current or current["ends_at"] <= now:
                    return False
                db.execute("UPDATE entitlements SET ends_at=ends_at+? WHERE id=?", (duration, current["id"]))
                return True
            if current and current["ends_at"] > now:
                return False
            if current:
                db.execute("UPDATE entitlements SET revoked_at=? WHERE id=?", (now, current["id"]))
            db.execute(
                "INSERT INTO entitlements(child_id,product_id,starts_at,ends_at) VALUES (?,?,?,?)",
                (child, product["id"], now, now + duration),
            )
            return True
