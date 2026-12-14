from pathlib import Path

TERMS_VERSION = "draft-2"
REQUIRE_CURRENT_CONSENT = False
TERMS = Path(__file__).with_name("consent.html").read_text(encoding="utf-8").strip()
INTRO = Path(__file__).with_name("cat_intro.txt").read_text(encoding="utf-8").strip()
HOSTS_INTRO = Path(__file__).with_name("hosts_intro.txt").read_text(encoding="utf-8").strip()
ADULT_TERMS = Path(__file__).with_name("adult_consent.html").read_text(encoding="utf-8").strip()
ADULT_TERMS_VERSION = "self-draft-1"


def has_current_consent(store, child_id):
    return bool(store.one(
        "SELECT 1 FROM consents WHERE child_id=? AND version=(CASE WHEN (SELECT age FROM children WHERE id=?)>=18 THEN ? ELSE ? END) AND revoked_at IS NULL",
        child_id, child_id, ADULT_TERMS_VERSION, TERMS_VERSION,
    ))


def consent_allows_play(store, child_id):
    return not REQUIRE_CURRENT_CONSENT or has_current_consent(store, child_id)
