from contextlib import AsyncExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import GetChatMember, PinChatMessage, SendMessage
from aiogram.types import Update

from bot.__main__ import check_staff_access, dispatcher
from bot.config import Config
from bot.game_staff import GAME_TOPIC_NOTICE
from bot.storage import Store
from test_registration import register, store  # noqa: F401


def update(update_id, text, *, thread=None, user=10, reply=None):
    chat = {"id": 10, "type": "private"} if thread is None else {"id": -100, "type": "supergroup"}
    message = {
        "message_id": update_id + 500, "from": {"id": user, "is_bot": False, "first_name": "Test"},
        "chat": chat, "date": 1700000000, "text": text,
    }
    if thread is not None:
        message.update(message_thread_id=thread, is_topic_message=True)
    if reply is not None:
        message["reply_to_message"] = {
            "message_id": reply, "from": {"id": 456, "is_bot": True, "first_name": "Cat"},
            "chat": chat, "date": 1700000000, "text": GAME_TOPIC_NOTICE,
            "message_thread_id": thread, "is_topic_message": True,
        }
    return Update.model_validate({"update_id": update_id, "message": message})


def session_for(handler):
    session = AiohttpSession()
    session.make_request = AsyncMock(side_effect=handler)
    return session


async def telegram(bot, method, **kwargs):
    if isinstance(method, GetChatMember):
        return SimpleNamespace(status="administrator")
    return SimpleNamespace(message_id=700)


@pytest.mark.asyncio
async def test_two_bots_independent_updates_and_legacy_commands(store):
    config = Config("123:test", -100, frozenset({1}), game_token="456:test")
    store.bind_bots(123, 456)
    child = register(store, store.parent(10)["id"])
    store.write("UPDATE children SET status='active' WHERE id=?", child)
    store.write("UPDATE admin_topics SET state='ready',thread_id=101 WHERE child_id=?", child)
    async with AsyncExitStack() as sessions:
        parent = await sessions.enter_async_context(Bot(config.token, session=session_for(telegram)))
        game = await sessions.enter_async_context(Bot(config.game_token, session=session_for(telegram)))
        dp = dispatcher(store, parent, config, game)
        start = update(1, "/start")
        await dp.feed_update(game, start)
        assert not store.one("SELECT welcomed FROM parents")[0]
        game.session.make_request.assert_not_awaited()
        await dp.feed_update(parent, start)
        assert store.one("SELECT welcomed FROM parents")[0]
        assert [tuple(row) for row in store.all("SELECT bot_id, update_id FROM processed_updates ORDER BY bot_id")] == [
            (123, 1), (456, 1),
        ]
        assert store.claim_action(123, 10, 11, "delete:1")
        assert store.claim_action(456, 10, 11, "delete:1")
        assert not store.claim_action(123, 10, 11, "delete:1")
        parent.session.make_request.reset_mock()
        send = update(2, "/send Привет", thread=101, user=1)
        await dp.feed_update(game, send)
        game.session.make_request.assert_not_awaited()
        await dp.feed_update(parent, send)
        assert any(
            isinstance(call.args[1], SendMessage) and call.args[1].text == "Привет"
            for call in parent.session.make_request.await_args_list
        )


@pytest.mark.asyncio
async def test_game_staff_pins_notice_once_and_does_not_relay(store):
    config = Config("123:test", -100, frozenset({1}), game_token="456:test")
    store.bind_bots(123, 456)
    child = register(store, store.parent(10)["id"])
    store.write("UPDATE admin_topics SET state='ready',thread_id=101 WHERE child_id=?", child)
    async with AsyncExitStack() as sessions:
        parent = await sessions.enter_async_context(Bot(config.token, session=session_for(telegram)))
        game = await sessions.enter_async_context(Bot(config.game_token, session=session_for(telegram)))
        dp = dispatcher(store, parent, config, game)
        await dp.feed_update(game, update(1, "/prepare_game_topic", thread=1, user=1))
        await dp.feed_update(game, update(2, "/prepare_game_topic", thread=102, user=2))
        await dp.feed_update(game, update(3, "/prepare_game_topic", thread=101, user=1))
        assert not store.all("SELECT * FROM game_topics")
        command = update(4, "/prepare_game_topic", thread=102, user=1)
        await dp.feed_update(game, command)
        await dp.feed_update(game, command)
        await dp.feed_update(game, update(5, "/prepare_game_topic", thread=102, user=1))
        await dp.feed_update(game, update(6, "Внутренний текст", thread=102, user=1))
        methods = [call.args[1] for call in game.session.make_request.await_args_list]
        notices = [m for m in methods if isinstance(m, SendMessage) and m.text == GAME_TOPIC_NOTICE]
        assert len(notices) == 1 and notices[0].chat_id == -100 and notices[0].message_thread_id == 102
        pins = [m for m in methods if isinstance(m, PinChatMessage)]
        assert len(pins) == 1 and pins[0].message_id == 700
        assert all(m.chat_id == -100 for m in methods if isinstance(m, SendMessage))
        assert store.one("SELECT notice_state FROM game_topics")[0] == "pinned"
        assert not store.all("SELECT * FROM message_routes")


@pytest.mark.asyncio
async def test_notice_timeout_recovers_by_reply_without_resending(store):
    config = Config("123:test", -100, frozenset({1}), game_token="456:test")
    store.bind_bots(123, 456)

    async def delayed_notice(bot, method, **kwargs):
        if isinstance(method, SendMessage) and method.text == GAME_TOPIC_NOTICE:
            raise TelegramNetworkError(method, "timeout")
        return await telegram(bot, method)

    async with AsyncExitStack() as sessions:
        parent = await sessions.enter_async_context(Bot(config.token, session=session_for(telegram)))
        game = await sessions.enter_async_context(Bot(config.game_token, session=session_for(delayed_notice)))
        dp = dispatcher(store, parent, config, game)
        await dp.feed_update(game, update(1, "/prepare_game_topic", thread=102, user=1))
        await dp.feed_update(game, update(2, "/prepare_game_topic", thread=102, user=1))
        assert store.one("SELECT notice_state FROM game_topics")[0] == "posting"
        await dp.feed_update(game, update(3, "/prepare_game_topic", thread=102, user=1, reply=888))
        methods = [call.args[1] for call in game.session.make_request.await_args_list]
        assert sum(isinstance(m, SendMessage) and m.text == GAME_TOPIC_NOTICE for m in methods) == 1
        assert [m.message_id for m in methods if isinstance(m, PinChatMessage)] == [888]


def test_version_one_migration_preserves_full_previous_database(store):
    child = register(store, store.parent(10)["id"], mode="separate")
    store.write("UPDATE admin_topics SET state='ready',thread_id=101 WHERE child_id=?", child)
    store.write("INSERT INTO chat_bindings VALUES (?,20,'separate')", child)
    store.write("INSERT INTO message_routes VALUES (20,300,?)", child)
    store.write("INSERT INTO products VALUES (1,'book','Book')")
    store.write("INSERT INTO entitlements VALUES (1,?,1,100,200,NULL)", child)
    store.write("DROP TABLE game_topics")
    store.write("DROP TABLE bot_identities")
    for name in ("reading_choices", "adventure_intro_attempts"):
        store.write(f"DROP TABLE {name}")
    for name in ("purchase_intents", "orders", "participation_rights"):
        store.write(f"ALTER TABLE {name} DROP COLUMN reading")
    store.write("ALTER TABLE adventure_wizards DROP COLUMN calendar_selected")
    store.write("PRAGMA user_version=0")

    def snapshot(db):
        return {row[0]: [tuple(entry) for entry in db.all(f'SELECT * FROM "{row[0]}"')]
                for row in db.all("SELECT name FROM sqlite_master WHERE type='table'")
                if row[0] not in {"bot_identities", "game_topics", "adventure_intro_attempts", "reading_choices"}}

    original = snapshot(store)
    path = store.one("PRAGMA database_list")["file"]
    for _ in range(2):
        reopened = Store(path)
        try:
            assert reopened.one("PRAGMA user_version")[0] == 6
            assert not reopened.all("PRAGMA foreign_key_check")
            assert snapshot(reopened) == original
            reopened.bind_bots(123, 456)
            with pytest.raises(ValueError):
                reopened.bind_bots(456, 123)
            with pytest.raises(ValueError):
                reopened.bind_bots(123, 123)
        finally:
            reopened.db.close()


@pytest.mark.asyncio
async def test_only_game_bot_requires_pin_permission():
    bot = AsyncMock(id=456)
    bot.get_chat.return_value = SimpleNamespace(is_forum=True, username=None, active_usernames=None)
    bot.get_chat_member.return_value = SimpleNamespace(
        status="administrator", can_manage_topics=True, can_delete_messages=True, can_pin_messages=False,
    )
    await check_staff_access(bot, -100)
    with pytest.raises(ValueError, match="Pin Messages"):
        await check_staff_access(bot, -100, game=True)
