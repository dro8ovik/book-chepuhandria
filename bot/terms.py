from pathlib import Path

TERMS_VERSION = "draft-2"
REQUIRE_CURRENT_CONSENT = False
TERMS = Path(__file__).with_name("consent.html").read_text(encoding="utf-8").strip()
INTRO = (
    "Здравствуйте! Я Чёрный Кот из старого английского замка. "
    "Я читаю книги и придумываю вопросы, а привидения спорят об ответах. "
    "Здесь можно записать ребёнка в Книжную чепухандрию и управлять его участием."
)


def has_current_consent(store, child_id):
    return bool(store.one(
        "SELECT 1 FROM consents WHERE child_id=? AND version=? AND revoked_at IS NULL",
        child_id, TERMS_VERSION,
    ))


def consent_allows_play(store, child_id):
    return not REQUIRE_CURRENT_CONSENT or has_current_consent(store, child_id)
