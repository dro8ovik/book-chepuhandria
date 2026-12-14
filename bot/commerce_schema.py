SCHEMA = """
CREATE TABLE IF NOT EXISTS purchase_terms (
    revision TEXT PRIMARY KEY,
    body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    buyer_id INTEGER NOT NULL REFERENCES parents(id),
    version_id INTEGER NOT NULL REFERENCES adventure_versions(id),
    amount INTEGER NOT NULL CHECK (amount > 0),
    currency TEXT NOT NULL CHECK (currency='XTR'),
    terms_revision TEXT NOT NULL REFERENCES purchase_terms(revision),
    payload TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL CHECK (state IN ('open','checking','paid','cancelled','refunded')),
    checkout_id TEXT UNIQUE,
    created_at INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS open_order ON orders(buyer_id,version_id)
WHERE state IN ('open','checking');
CREATE TABLE IF NOT EXISTS purchase_intents (
    buyer_id INTEGER PRIMARY KEY REFERENCES parents(id),
    version_id INTEGER NOT NULL REFERENCES adventure_versions(id),
    token TEXT NOT NULL UNIQUE,
    revision TEXT NOT NULL,
    order_id INTEGER REFERENCES orders(id)
);
CREATE TABLE IF NOT EXISTS payments (
    charge_id TEXT PRIMARY KEY,
    order_id INTEGER NOT NULL REFERENCES orders(id),
    amount INTEGER NOT NULL,
    currency TEXT NOT NULL,
    received_at INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('primary','duplicate'))
);
CREATE UNIQUE INDEX IF NOT EXISTS primary_order_payment ON payments(order_id) WHERE kind='primary';
CREATE TABLE IF NOT EXISTS participation_rights (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    buyer_id INTEGER NOT NULL REFERENCES parents(id),
    version_id INTEGER NOT NULL REFERENCES adventure_versions(id),
    order_id INTEGER UNIQUE REFERENCES orders(id),
    run_id INTEGER UNIQUE REFERENCES adventure_runs(id) ON DELETE SET NULL,
    assigned_at INTEGER,
    state TEXT NOT NULL DEFAULT 'valid' CHECK(state IN ('valid','held','revoked'))
);
CREATE TABLE IF NOT EXISTS payment_exceptions (
    charge_id TEXT PRIMARY KEY,
    buyer_telegram_id INTEGER NOT NULL,
    payload_digest TEXT NOT NULL,
    amount INTEGER NOT NULL,
    currency TEXT NOT NULL,
    received_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS refunds (
    charge_id TEXT PRIMARY KEY REFERENCES payments(charge_id),
    state TEXT NOT NULL CHECK (state IN ('sending','unknown','confirmed','rejected')),
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS purchase_registration (
    parent_id INTEGER PRIMARY KEY REFERENCES registration(parent_id) ON DELETE CASCADE,
    right_id INTEGER REFERENCES participation_rights(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('minor','self'))
);
CREATE TABLE IF NOT EXISTS profile_roles (
    child_id INTEGER PRIMARY KEY REFERENCES children(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('minor','self'))
);
DROP TRIGGER IF EXISTS retire_child_prompts;
CREATE TRIGGER retire_child_prompts BEFORE DELETE ON children
BEGIN
    UPDATE parent_prompts SET action='closed',item='',run_id=NULL,child_id=NULL WHERE child_id=OLD.id;
END;
"""

READING_SCHEMA = """
ALTER TABLE purchase_intents ADD COLUMN reading TEXT CHECK(reading IN ('familiar','together'));
ALTER TABLE orders ADD COLUMN reading TEXT CHECK(reading IN ('familiar','together'));
ALTER TABLE participation_rights ADD COLUMN reading TEXT CHECK(reading IN ('familiar','together'));
CREATE TABLE reading_choices (
    buyer_id INTEGER NOT NULL REFERENCES parents(id),
    version_id INTEGER NOT NULL REFERENCES adventure_versions(id),
    reading TEXT NOT NULL CHECK(reading IN ('familiar','together')),
    PRIMARY KEY(buyer_id,version_id)
);
CREATE TABLE adventure_intro_attempts (
    run_id INTEGER PRIMARY KEY REFERENCES adventure_runs(id) ON DELETE CASCADE
);
"""
