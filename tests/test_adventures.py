import json
import sqlite3
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.methods import SendMessage

from bot.__main__ import dispatcher
from bot.adventures import Adventures, validate_content
from bot.config import Config
from bot.participant import Participant
from bot.storage import SCHEMA, TWO_BOT_SCHEMA, Store
from test_registration import register, store  # noqa: F401
from test_two_bots import session_for, update


def content(title="Путешествие", questions=None):
    return {"title": title, "description": "Читаем вместе", "format": "one_book",
            "age": [6, 12], "days": 12, "books": [{"title": "Тестовая книга", "author": "Тестовый автор"}],
            "questions": questions or []}


QUESTIONS = [
    {"key": "read", "text": "Знакома ли книга?", "type": "single", "options": ["Да", "Пока нет"]},
    {"key": "choices", "text": "Что взять?", "type": "multiple", "options": ["Фонарь", "Карту"]},
    {"key": "idea", "text": "Чего ждёшь?", "type": "text", "required": False},
]


def setup(store, questions=None):
    now = [100]
    service = Adventures(store, lambda: now[0])
    parent = store.parent(10)["id"]
    one = register(store, parent)
    two = register(store, parent, "Сова")
    other = register(store, store.parent(20)["id"])
    v = service.publish("castle", content(questions=questions))
    for child in (one, two, other):
        assert service.access.change("grant", child, "castle", 2)
    store.bind_bots(123, 456)
    return service, v, one, two, other, now


@pytest.mark.parametrize("kind", ["one_book", "several_books", "author", "theme"])
def test_catalog_formats(kind):
    config = content()
    config["format"] = kind
    if kind != "one_book":
        config["books"].append({"title": "Другая книга", "author": "Тестовый автор"})
    assert validate_content(config) == config
    with pytest.raises(ValueError):
        validate_content({**config, "questions": [QUESTIONS[0], QUESTIONS[0]]})


def test_version_repeat_and_independent_runs(store):
    service, first_version, one, two, other, _ = setup(store)
    first = service.begin(10, first_version, one, "individual")
    assert service.begin(10, first_version, one, "individual") == first
    assert service.begin(10, first_version, other, "individual") is None
    assert service.run(20, first) is None
    second_version = service.publish("castle", content("Новая версия"))
    assert service.catalog()[0]["id"] == second_version
    assert not service.begin(10, first_version, two, "individual")
    assert service.run(10, first)["title"] == "Путешествие"
    other_product = service.publish("forest", content("Лес"))
    assert service.begin(10, other_product, one, "individual") is None
    assert service.access.change("grant", one, "forest", 2)
    parallel = service.begin(10, other_product, one, "individual")
    assert service.finish_form(10, first)
    assert service.transition(10, first, "completed")
    repeated = service.begin(10, second_version, one, "individual")
    assert repeated not in (parallel, first)
    assert service.run(10, first)["status"] == "completed"
    assert service.run(10, parallel)["status"] == "draft"


def test_family_answers_and_permission_are_per_participant(store):
    service, version, one, two, other, _ = setup(store, QUESTIONS)
    family = service.begin(10, version, one, "family")
    initial = service.member_stamp(family)
    assert not service.add_member(10, family, other)
    assert service.add_member(10, family, two)
    assert not service.set_mode(10, family, "separate")
    assert not service.finish_form(10, family)
    assert not service.answer(20, family, one, "read", 0)
    assert not service.answer(10, family, one, "choices", [0, 0])
    assert not service.answer(10, family, one, "read", None)
    for child in (one, two):
        assert service.answer(10, family, child, "read", 1)
        assert service.answer(10, family, child, "choices", [0, 1])
    assert service.answer(10, family, one, "idea", None)
    assert service.answer(10, family, two, "idea", "Разгадать тайну")
    assert not service.finish_form(10, family, initial)
    assert service.finish_form(10, family, service.member_stamp(family))
    assert not service.answer(10, family, two, "idea", "Переписать")
    assert [json.loads(r[0]) for r in store.all(
        "SELECT answer FROM adventure_answers WHERE run_id=? AND question_key='idea' ORDER BY child_id", family,
    )] == [None, "Разгадать тайну"]
    store.write("DELETE FROM children WHERE id=?", one)
    assert service.run(10, family)
    assert [c["id"] for c in service.members(family)] == [two]
    assert not store.one("SELECT 1 FROM adventure_answers WHERE child_id=?", one)
    assert store.one("SELECT 1 FROM adventure_answers WHERE child_id=?", two)


def test_token_rotation_one_chat_confirmation_and_pause(store):
    service, version, one, two, _, now = setup(store)
    a = service.begin(10, version, one, "individual")
    b = service.begin(10, version, two, "individual")
    for run in (a, b):
        assert service.finish_form(10, run)
    old = service.issue(10, a, "shared", 0)
    assert service.issue(10, a, "shared", 0) is None
    assert not service.redeem(old, 80, 456)
    assert service.set_mode(10, a, "separate", 1)
    assert not service.redeem(old, 10, 456)
    assert not service.disconnect(10, a, 1)
    new = service.issue(10, a, "separate", 2)
    assert not service.redeem(new, 10, 456)
    _, _, request = service.redeem(new, 80, 456)
    assert not service.redeem(new, 81, 456)
    assert not service.decide(20, request, True, 456)
    assert service.decide(10, request, True, 456)
    assert not service.decide(10, request, True, 456)
    assert service.set_mode(10, b, "separate")
    second = service.issue(10, b, "separate")
    assert not service.redeem(second, 80, 456)
    assert service.transition(10, b, "paused")
    assert not service.redeem(second, 81, 456)
    assert service.transition(10, b, "ready")
    expiring = service.issue(10, b, "separate")
    now[0] += 86400
    assert not service.redeem(expiring, 81, 456)
    assert service.disconnect(10, a)
    assert not store.all("SELECT * FROM adventure_connections")


def test_gift_explicit_acceptance_and_deferred_start(store):
    service, version, one, _, _, now = setup(store)
    assert service.access.change("revoke", one, "castle")
    gift = service.gift(10, one, "castle", 3)
    assert gift and not service.access.valid(one, "castle")
    assert not service.accept_gift(20, gift)
    assert service.accept_gift(10, gift)
    assert not service.accept_gift(10, gift)
    run = service.begin(10, version, one, "individual")
    assert service.defer(10, run, now[0] + 900)
    assert service.finish_form(10, run)
    assert not service.is_due(service.run(10, run))
    now[0] += 900
    assert service.is_due(service.run(10, run))
    assert service.access.change("revoke", one, "castle")
    assert not service.is_due(service.run(10, run))


def test_version_one_to_two_migration_keeps_existing_rows(tmp_path):
    path = tmp_path / "existing.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA + TWO_BOT_SCHEMA + "PRAGMA user_version=1;")
        db.executescript("""
          INSERT INTO parents(id,telegram_id) VALUES (1,10);
          INSERT INTO children(id,parent_id,name,age,mode) VALUES (4,1,'Лис',9,'shared');
          INSERT INTO admin_topics VALUES (4,-100,101,'ready');
          INSERT INTO message_routes VALUES (10,78,4);
          INSERT INTO bot_identities VALUES ('parent',123),('game',456);
        """)
    for _ in range(2):
        opened = Store(path)
        try:
            assert opened.one("PRAGMA user_version")[0] == 6
            assert tuple(opened.one("SELECT * FROM message_routes")) == (10, 78, 4)
            assert opened.owner(10, 4)["name"] == "Лис"
            assert opened.one("SELECT thread_id FROM admin_topics")[0] == 101
            assert not opened.all("PRAGMA foreign_key_check")
        finally:
            opened.db.close()


@pytest.mark.asyncio
async def test_parent_quiz_ui_and_old_reply_cannot_fall_into_legacy_chat(store):
    service, version, one, _, _, _ = setup(store, QUESTIONS)
    run = service.begin(10, version, one, "individual")
    bot = AsyncMock()
    ids = iter(range(500, 530))

    async def send(*args, **kwargs):
        return NS(message_id=next(ids))

    bot.send_message.side_effect = send
    ui = Participant(store, bot, Config("123:test", -100, frozenset({1})))
    menu = ui.adventures
    menu.service = service
    await menu.question(10, run, one)
    first = AsyncMock(message_id=500)
    await menu.callback(10, "ad:q:1", first)
    await menu.callback(10, "ad:q:0", first)
    second = AsyncMock(message_id=501)
    await menu.callback(10, "ad:q:0", second)
    await menu.callback(10, "ad:q:1", second)
    await menu.callback(10, "ad:q:done", second)
    msg = NS(chat=NS(id=10), reply_to_message=NS(message_id=503), text="Свой ответ")
    assert await menu.reply(msg)
    assert await menu.reply(msg)
    assert [json.loads(r[0]) for r in store.all(
        "SELECT answer FROM adventure_answers WHERE run_id=? ORDER BY question_key", run,
    )] == [[0, 1], "Свой ответ", 1]
    assert service.finish_form(10, run)
    store.write("DELETE FROM children WHERE id=?", one)
    assert await menu.reply(msg)


@pytest.mark.asyncio
async def test_new_registration_waits_for_adventure_and_edit_keeps_identity(store):
    bot = AsyncMock()
    ui = Participant(store, bot, Config("123:test", -100, frozenset({1}), game_token="456:test"))
    parent = store.parent(10)["id"]
    register(store, parent, "Лис")
    await ui.callback(10, "add")
    nonce = store.one("SELECT nonce FROM registration")[0]
    await ui.callback(10, f"consent:{nonce}")
    for text in ("ЛИС", "9"):
        await ui.registration_message(NS(chat=NS(id=10), text=text))
    assert "уже есть профиль" in bot.send_message.await_args.args[1]
    await ui.callback(10, f"mode:shared:{nonce}")
    latest = store.one("SELECT max(id) FROM children")[0]
    assert not ui.has_legacy_topic(latest)
    bot.create_forum_topic.assert_not_awaited()
    bot.send_message.return_value = NS(message_id=510)
    await ui.callback(10, f"edit_age:{latest}")
    assert await ui.adventures.reply(NS(chat=NS(id=10), reply_to_message=NS(message_id=510), text="10"))
    assert store.owner(10, latest)["age"] == 10
    assert store.one("SELECT count(*) FROM children")[0] == 2


@pytest.mark.asyncio
async def test_game_start_invite_only_notifies_parent(store):
    service, version, one, _, _, _ = setup(store)
    run = service.begin(10, version, one, "individual")
    assert service.finish_form(10, run)
    token = service.issue(10, run, "shared")
    store.write("UPDATE adventure_invites SET expires_at=9999999999")
    store.write("UPDATE entitlements SET ends_at=9999999999")

    async def telegram(bot, method, **kwargs):
        return NS(message_id=700)

    config = Config("123:test", -100, frozenset({1}), game_token="456:test")
    async with Bot(config.token, session=session_for(telegram)) as parent:
        async with Bot(config.game_token, session=session_for(telegram)) as game:
            dp = dispatcher(store, parent, config, game)
            msg = update(10, f"/start adventure_{token}")
            await dp.feed_update(game, msg)
            await dp.feed_update(game, msg)
            game.session.make_request.assert_awaited_once()
            assert store.one("SELECT account_id FROM adventure_connections")[0] == 10
            calls = [c.args[1] for c in parent.session.make_request.await_args_list]
            assert len(calls) == 1 and isinstance(calls[0], SendMessage)
            assert "Чат с Чёрным Котом подключён" in calls[0].text


def test_organizer_cli_uses_existing_access_and_run_history(store, tmp_path, monkeypatch):
    from bot.catalog import main
    import sys

    parent = store.parent(10)
    child = register(store, parent["id"])
    source = tmp_path / "adventure.json"
    source.write_text(json.dumps(content()), encoding="utf-8")
    monkeypatch.setenv("BOT_TOKEN", "123:test")
    monkeypatch.setenv("ADMIN_GROUP_ID", "-100")
    monkeypatch.setenv("ADMIN_USER_ID", "1")
    monkeypatch.setenv("DATABASE_PATH", store.one("PRAGMA database_list")["file"])

    def cli(*args):
        monkeypatch.setattr(sys, "argv", ["catalog", *args])
        main()

    cli("publish", "castle", str(source))
    cli("grant", str(child), "castle", "7")
    service = Adventures(store)
    run = service.begin(10, service.catalog()[0]["id"], child, "individual")
    assert service.finish_form(10, run)
    cli("runs", str(child))
    cli("finish", str(run))
    assert service.run(10, run)["status"] == "completed"
