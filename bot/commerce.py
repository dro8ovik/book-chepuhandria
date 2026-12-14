import hashlib
import json
import secrets
import time

from .terms import has_current_consent


class Commerce:
    def __init__(self, store, clock=time.time):
        self.store = store
        self.clock = clock

    def version(self, ident):
        return self.store.one("SELECT * FROM adventure_versions WHERE id=?", ident)

    def offer(self, ident):
        return self.store.one(
            """SELECT v.* FROM adventure_versions v WHERE v.id=? AND NOT EXISTS
               (SELECT 1 FROM adventure_versions n WHERE n.product_id=v.product_id AND n.version>v.version)""", ident,
        )

    def order(self, buyer, ident):
        return self.store.one(
            """SELECT o.*,v.title,t.body AS terms FROM orders o JOIN parents p ON p.id=o.buyer_id
               JOIN adventure_versions v ON v.id=o.version_id JOIN purchase_terms t ON t.revision=o.terms_revision
               WHERE o.id=? AND p.telegram_id=?""", ident, buyer,
        )

    def reading_choice(self, buyer, version_id):
        row = self.store.one(
            """SELECT c.reading FROM reading_choices c JOIN parents p ON p.id=c.buyer_id
               WHERE p.telegram_id=? AND c.version_id=?""", buyer, version_id,
        )
        return row["reading"] if row else None

    def choose_reading(self, buyer, version_id, reading):
        if reading not in ("familiar", "together") or not self.offer(version_id):
            return False
        with self.store.transaction() as db:
            changed = db.execute(
                """INSERT OR REPLACE INTO reading_choices
                   SELECT id,?,? FROM parents WHERE telegram_id=?""", (version_id, reading, buyer),
            ).rowcount
            if changed:
                db.execute(
                    """UPDATE orders SET state='cancelled' WHERE version_id=? AND state='open'
                       AND reading IS NOT ? AND buyer_id=(SELECT id FROM parents WHERE telegram_id=?)""",
                    (version_id, reading, buyer),
                )
                db.execute(
                    """DELETE FROM purchase_intents WHERE version_id=? AND order_id IS NULL AND
                       buyer_id=(SELECT id FROM parents WHERE telegram_id=?)""", (version_id, buyer),
                )
            return bool(changed)

    def unassigned(self, buyer, version_id):
        return self.store.one(
            """SELECT r.* FROM participation_rights r JOIN parents p ON p.id=r.buyer_id
               WHERE p.telegram_id=? AND r.version_id=? AND r.assigned_at IS NULL AND r.state='valid'
               ORDER BY r.id LIMIT 1""", buyer, version_id,
        )

    def save_right_reading(self, buyer, right_id, reading):
        if reading not in ("familiar", "together"):
            return False
        return bool(self.store.write(
            """UPDATE participation_rights SET reading=? WHERE id=? AND assigned_at IS NULL
               AND reading IS NULL AND state='valid' AND buyer_id=(SELECT id FROM parents WHERE telegram_id=?)""",
            reading, right_id, buyer,
        ))

    def prepare_offer(self, buyer, version_id, terms):
        token = secrets.token_urlsafe(16)
        self.store.write(
            """INSERT OR REPLACE INTO purchase_intents(buyer_id,version_id,token,revision,reading)
               SELECT id,?,?,?,? FROM parents WHERE telegram_id=?""",
            version_id, token, hashlib.sha256(terms.encode()).hexdigest(), self.reading_choice(buyer, version_id), buyer,
        )
        return token

    def checkout(self, buyer, version_id, terms, expected, *, once=False):
        revision = hashlib.sha256(terms.encode()).hexdigest()
        if not terms.strip() or (not once and revision[:20] != expected):
            return None
        with self.store.transaction() as db:
            parent = self.store.one("SELECT id FROM parents WHERE telegram_id=?", buyer)
            if not parent:
                return None
            reading = None
            if once:
                intent = self.store.one(
                    "SELECT * FROM purchase_intents WHERE buyer_id=? AND version_id=? AND token=? AND revision=?",
                    parent["id"], version_id, expected, revision,
                )
                if not intent:
                    return None
                if intent["order_id"] is not None:
                    return intent["order_id"]
                reading = intent["reading"]
            offer = self.offer(version_id)
            if not offer:
                return None
            details = json.loads(offer["content"])
            price = details.get("stars")
            if not details.get("commercial") or type(price) is not int or not 1 <= price <= 10000:
                return None
            existing = self.store.one(
                "SELECT id,terms_revision,state,reading FROM orders WHERE buyer_id=? AND version_id=? AND state IN ('open','checking')",
                parent["id"], version_id,
            )
            order_id = None
            if existing:
                if existing["state"] == "checking" or (existing["terms_revision"] == revision and existing["reading"] == reading):
                    order_id = existing["id"]
                else:
                    db.execute("UPDATE orders SET state='cancelled' WHERE id=?", (existing["id"],))
            if order_id is None:
                db.execute("INSERT OR IGNORE INTO purchase_terms VALUES (?,?)", (revision, terms))
                order_id = db.execute(
                    """INSERT INTO orders(buyer_id,version_id,amount,currency,terms_revision,payload,state,created_at,reading)
                       VALUES (?,?,?,'XTR',?,?,'open',?,?) RETURNING id""",
                    (parent["id"], version_id, price, revision, "stars_" + secrets.token_urlsafe(24), int(self.clock()), reading),
                ).fetchone()[0]
            if once:
                db.execute("UPDATE purchase_intents SET order_id=? WHERE buyer_id=?", (order_id, parent["id"]))
            return order_id

    def matching_order(self, sender, payload, amount, currency):
        return self.store.one(
            """SELECT o.* FROM orders o JOIN parents p ON p.id=o.buyer_id
               WHERE p.telegram_id=? AND o.payload=? AND o.amount=? AND o.currency=? AND o.currency='XTR'""",
            sender, payload, amount, currency,
        )

    def pre_checkout(self, sender, payload, amount, currency, query_id):
        with self.store.transaction() as db:
            order = self.matching_order(sender, payload, amount, currency)
            if not order:
                return False
            if order["state"] == "checking":
                return order["checkout_id"] == query_id
            if order["state"] != "open":
                return False
            db.execute("UPDATE orders SET state='checking',checkout_id=? WHERE id=?", (query_id, order["id"]))
            return True

    def paid(self, sender, payload, amount, currency, charge):
        if not charge:
            return None
        with self.store.transaction() as db:
            order = self.matching_order(sender, payload, amount, currency)
            if self.store.one("SELECT 1 FROM payments WHERE charge_id=?", charge):
                return None
            if not order or not order["checkout_id"]:
                db.execute(
                    "INSERT OR IGNORE INTO payment_exceptions VALUES (?,?,?,?,?,?)",
                    (charge, sender, hashlib.sha256(payload.encode()).hexdigest(), amount, currency, int(self.clock())),
                )
                return None
            db.execute("DELETE FROM payment_exceptions WHERE charge_id=?", (charge,))
            prior = self.store.one("SELECT 1 FROM payments WHERE order_id=? AND kind='primary'", order["id"])
            db.execute("INSERT INTO payments VALUES (?,?,?,?,?,?)",
                       (charge, order["id"], amount, currency, int(self.clock()), "duplicate" if prior else "primary"))
            if prior:
                return None
            db.execute("UPDATE orders SET state='paid' WHERE id=?", (order["id"],))
            return db.execute(
                "INSERT INTO participation_rights(buyer_id,version_id,order_id,reading) VALUES (?,?,?,?) RETURNING id",
                (order["buyer_id"], order["version_id"], order["id"], order["reading"]),
            ).fetchone()[0]

    def cancel(self, buyer, order_id):
        return self.store.write(
            """UPDATE orders SET state='cancelled' WHERE id=? AND state='open'
               AND buyer_id=(SELECT id FROM parents WHERE telegram_id=?)""", order_id, buyer,
        )

    def grant(self, buyer, version_id):
        parent = self.store.one("SELECT id FROM parents WHERE telegram_id=?", buyer)
        if not parent or not self.offer(version_id):
            return None
        with self.store.transaction() as db:
            return db.execute(
                "INSERT INTO participation_rights(buyer_id,version_id) VALUES (?,?) RETURNING id",
                (parent["id"], version_id),
            ).fetchone()[0]

    def right(self, buyer, right_id):
        return self.store.one(
            """SELECT r.*,v.title,v.product_id,v.content FROM participation_rights r JOIN parents p ON p.id=r.buyer_id
               JOIN adventure_versions v ON v.id=r.version_id WHERE p.telegram_id=? AND r.id=?""", buyer, right_id,
        )

    def assign(self, buyer, right_id, child_id):
        with self.store.transaction() as db:
            right = self.right(buyer, right_id)
            if not right or right["state"] != "valid":
                return None
            if right["assigned_at"] is not None:
                return right["run_id"] if self.store.one(
                    "SELECT 1 FROM adventure_members WHERE run_id=? AND child_id=?", right["run_id"], child_id,
                ) else None
            if right["reading"] is None and json.loads(right["content"]).get("commercial"):
                return None
            child = self.store.owner(buyer, child_id)
            if not child or child["status"] == "deleting" or not has_current_consent(self.store, child_id):
                return None
            if child["age"] >= 18 and not self.store.one(
                "SELECT 1 FROM profile_roles WHERE child_id=? AND role='self'", child_id,
            ):
                return None
            if self.store.one(
                """SELECT 1 FROM adventure_runs r JOIN adventure_members m ON m.run_id=r.id
                   JOIN adventure_versions v ON v.id=r.version_id WHERE m.child_id=? AND v.product_id=?
                   AND r.status IN ('draft','ready','paused')""", child_id, right["product_id"],
            ):
                return None
            now = int(self.clock())
            run_id = db.execute(
                """INSERT INTO adventure_runs(parent_id,version_id,kind,mode,created_at,reading)
                   VALUES (?,?,'individual','shared',?,?) RETURNING id""", (right["buyer_id"], right["version_id"], now, right["reading"] or "together"),
            ).fetchone()[0]
            db.execute("INSERT INTO adventure_members VALUES (?,?)", (run_id, child_id))
            db.execute("UPDATE participation_rights SET run_id=?,assigned_at=? WHERE id=?", (run_id, now, right_id))
            return run_id

    def begin_refund(self, charge):
        with self.store.transaction() as db:
            payment = self.store.one(
                """SELECT a.telegram_id,p.kind,p.order_id FROM payments p JOIN orders o ON o.id=p.order_id
                   JOIN parents a ON a.id=o.buyer_id WHERE p.charge_id=?""", charge,
            )
            if not payment or not db.execute(
                "INSERT OR IGNORE INTO refunds VALUES (?,'sending',?)", (charge, int(self.clock())),
            ).rowcount:
                return None
            if payment["kind"] == "primary":
                db.execute("UPDATE participation_rights SET state='held' WHERE order_id=? AND state='valid'", (payment["order_id"],))
            return payment["telegram_id"]

    def finish_refund(self, charge, state):
        if state not in ("unknown", "confirmed", "rejected"):
            return False
        with self.store.transaction() as db:
            payment = self.store.one("SELECT * FROM payments WHERE charge_id=?", charge)
            if not payment or not db.execute(
                "UPDATE refunds SET state=?,updated_at=? WHERE charge_id=? AND state IN ('sending','unknown')",
                (state, int(self.clock()), charge),
            ).rowcount:
                return False
            self.apply_refund(db, payment, state)
            return True

    def refunded_event(self, sender, charge, payload, amount, currency):
        with self.store.transaction() as db:
            order = self.matching_order(sender, payload, amount, currency)
            payment = self.store.one("SELECT * FROM payments WHERE charge_id=?", charge)
            if not order or not payment or payment["order_id"] != order["id"]:
                return False
            db.execute(
                """INSERT INTO refunds VALUES (?,'confirmed',?) ON CONFLICT(charge_id)
                   DO UPDATE SET state='confirmed',updated_at=excluded.updated_at""", (charge, int(self.clock())),
            )
            self.apply_refund(db, payment, "confirmed")
            return True

    def apply_refund(self, db, payment, state):
        if payment["kind"] != "primary":
            return
        order = payment["order_id"]
        if state == "rejected":
            db.execute("UPDATE participation_rights SET state='valid' WHERE order_id=? AND state='held'", (order,))
        if state != "confirmed":
            return
        db.execute("UPDATE orders SET state='refunded' WHERE id=?", (order,))
        db.execute("UPDATE participation_rights SET state='revoked' WHERE order_id=?", (order,))
        right = self.store.one("SELECT run_id FROM participation_rights WHERE order_id=?", order)
        if right and right["run_id"]:
            ident = right["run_id"]
            db.execute(
                """UPDATE adventure_runs SET status='cancelled',ended_at=?,connection_revision=connection_revision+1
                   WHERE id=? AND status IN ('draft','ready','paused')""", (int(self.clock()), ident),
            )
            db.execute("DELETE FROM adventure_invites WHERE run_id=?", (ident,))
            db.execute("DELETE FROM adventure_connections WHERE run_id=?", (ident,))
