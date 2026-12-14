SCHEMA = """
CREATE TABLE IF NOT EXISTS adventure_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL REFERENCES products(id),
    version INTEGER NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    UNIQUE(product_id, version)
);
CREATE TABLE IF NOT EXISTS adventure_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    parent_id INTEGER NOT NULL REFERENCES parents(id),
    version_id INTEGER NOT NULL REFERENCES adventure_versions(id),
    kind TEXT NOT NULL CHECK(kind IN ('individual','family')),
    mode TEXT NOT NULL CHECK(mode IN ('shared','separate')),
    reading TEXT NOT NULL DEFAULT 'together' CHECK(reading IN ('together','familiar')),
    status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft','ready','paused','completed','cancelled')),
    created_at INTEGER NOT NULL,
    not_before INTEGER,
    permitted_at INTEGER,
    ended_at INTEGER,
    connection_revision INTEGER NOT NULL DEFAULT 0,
    CHECK(kind <> 'family' OR mode = 'shared')
);
CREATE TABLE IF NOT EXISTS adventure_members (
    run_id INTEGER NOT NULL REFERENCES adventure_runs(id) ON DELETE CASCADE,
    child_id INTEGER NOT NULL REFERENCES children(id) ON DELETE CASCADE,
    PRIMARY KEY(run_id, child_id)
);
CREATE INDEX IF NOT EXISTS adventure_members_child ON adventure_members(child_id);
CREATE TABLE IF NOT EXISTS adventure_answers (
    run_id INTEGER NOT NULL,
    child_id INTEGER NOT NULL,
    question_key TEXT NOT NULL,
    answer TEXT NOT NULL,
    PRIMARY KEY(run_id, child_id, question_key),
    FOREIGN KEY(run_id, child_id) REFERENCES adventure_members(run_id, child_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS adventure_progress (
    run_id INTEGER NOT NULL,
    child_id INTEGER NOT NULL,
    task_key TEXT NOT NULL,
    state TEXT NOT NULL,
    PRIMARY KEY(run_id, child_id, task_key),
    FOREIGN KEY(run_id, child_id) REFERENCES adventure_members(run_id, child_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS parent_prompts (
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    child_id INTEGER REFERENCES children(id) ON DELETE CASCADE,
    run_id INTEGER REFERENCES adventure_runs(id) ON DELETE CASCADE,
    action TEXT NOT NULL,
    item TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(chat_id, message_id)
);
CREATE TABLE IF NOT EXISTS adventure_connections (
    run_id INTEGER PRIMARY KEY REFERENCES adventure_runs(id) ON DELETE CASCADE,
    bot_id INTEGER NOT NULL REFERENCES bot_identities(bot_id),
    account_id INTEGER NOT NULL,
    generation TEXT NOT NULL UNIQUE,
    UNIQUE(bot_id, account_id)
);
CREATE TABLE IF NOT EXISTS adventure_invites (
    run_id INTEGER PRIMARY KEY REFERENCES adventure_runs(id) ON DELETE CASCADE,
    digest TEXT NOT NULL UNIQUE,
    expires_at INTEGER NOT NULL,
    claimant INTEGER,
    request TEXT UNIQUE
);
CREATE TABLE IF NOT EXISTS adventure_gifts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    parent_id INTEGER NOT NULL REFERENCES parents(id),
    child_id INTEGER NOT NULL REFERENCES children(id) ON DELETE CASCADE,
    product_id INTEGER NOT NULL REFERENCES products(id),
    days INTEGER NOT NULL CHECK(days BETWEEN 1 AND 3650),
    accepted_at INTEGER
);
CREATE TRIGGER IF NOT EXISTS retire_child_prompts
BEFORE DELETE ON children
BEGIN
    UPDATE parent_prompts SET child_id=NULL,run_id=NULL,action='closed',item='' WHERE child_id=OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS retire_run_prompts
BEFORE DELETE ON adventure_runs
BEGIN
    UPDATE parent_prompts SET child_id=NULL,run_id=NULL,action='closed',item='' WHERE run_id=OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS adventure_member_deleted
AFTER DELETE ON adventure_members
BEGIN
    DELETE FROM adventure_invites WHERE run_id=OLD.run_id;
    DELETE FROM adventure_connections WHERE run_id=OLD.run_id;
    DELETE FROM adventure_runs WHERE id=OLD.run_id
        AND NOT EXISTS (SELECT 1 FROM adventure_members WHERE run_id=OLD.run_id);
END;
"""

WIZARD_SCHEMA = """
UPDATE parent_prompts SET action='closed',item='',run_id=NULL,child_id=NULL
WHERE run_id IS NOT NULL AND action IN ('answer','choice','date');
CREATE TABLE IF NOT EXISTS adventure_wizards (
    run_id INTEGER PRIMARY KEY REFERENCES adventure_runs(id) ON DELETE CASCADE,
    step INTEGER NOT NULL CHECK(step BETWEEN 1 AND 5),
    nonce TEXT NOT NULL,
    permission TEXT,
    local_date TEXT,
    pending_date TEXT,
    delete_pending INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS adventure_picks (
    chat_id INTEGER PRIMARY KEY,
    version_id INTEGER NOT NULL REFERENCES adventure_versions(id),
    run_id INTEGER REFERENCES adventure_runs(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK(kind IN ('individual','family')),
    selected TEXT NOT NULL,
    nonce TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS parent_zones (
    chat_id INTEGER PRIMARY KEY,
    zone TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS registration_returns (
    chat_id INTEGER PRIMARY KEY,
    pick_nonce TEXT NOT NULL
);
"""

PARENT_FLOW_SCHEMA = """
ALTER TABLE adventure_wizards ADD COLUMN calendar_selected INTEGER NOT NULL DEFAULT 0;
UPDATE adventure_wizards SET local_date=COALESCE(pending_date,local_date),calendar_selected=1,
    step=CASE WHEN step=4 AND pending_date IS NOT NULL AND permission IS NOT NULL THEN 5 ELSE step END,
    pending_date=NULL
WHERE local_date IS NOT NULL OR pending_date IS NOT NULL;
CREATE TABLE IF NOT EXISTS invitation_receipts (
    digest TEXT PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES adventure_connections(run_id) ON DELETE CASCADE,
    generation TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS parent_screens (
    chat_id INTEGER PRIMARY KEY,
    message_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS paused_registrations (
    parent_id INTEGER PRIMARY KEY REFERENCES registration(parent_id) ON DELETE CASCADE
);
UPDATE parent_prompts SET action='closed',item='',run_id=NULL,child_id=NULL
WHERE action IN ('zone','settings_zone');
"""
