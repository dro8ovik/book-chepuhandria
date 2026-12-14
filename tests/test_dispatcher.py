from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.methods import AnswerCallbackQuery, CopyMessage, SendMessage, SendVideo
from aiogram.types import Update

from bot.__main__ import dispatcher
from bot.config import Config
from test_registration import store  # noqa: F401


@pytest.mark.asyncio
async def test_start_intro_and_menu_via_aiogram_dispatcher(store):
    user = {"id": 10, "is_bot": False, "first_name": "Test"}
    bot_user = {"id": 123, "is_bot": True, "first_name": "Cat"}
    chat = {"id": 10, "type": "private"}

    def message(message_id, sender, text):
        return {"message_id": message_id, "from": sender, "chat": chat,
                "date": 1700000000, "text": text}

    session = AiohttpSession()
    session.make_request = AsyncMock(return_value=True)
    async with Bot("123:test", session=session) as bot:
        dp = dispatcher(store, bot, Config("123:test", -100, frozenset({1}), video="test-video"))
        await dp.feed_update(bot, Update.model_validate({
            "update_id": 1, "message": message(1, user, "/start"),
        }))
        methods = [call.args[1] for call in session.make_request.await_args_list]
        assert [type(method) for method in methods] == [SendMessage, SendMessage]
        button = methods[-1].reply_markup.inline_keyboard[0][0]
        assert button.text == "Выбрать приключение"
        await dp.feed_update(bot, Update.model_validate({
            "update_id": 2, "callback_query": {
                "id": "query", "from": user, "chat_instance": "test",
                "message": message(2, bot_user, "Открыть меню?"), "data": button.callback_data,
            },
        }))
        assert isinstance(session.make_request.await_args_list[-2].args[1], AnswerCallbackQuery)
        assert session.make_request.await_args.args[1].text == "В библиотеке пока нет открытых приключений."
        assert not any(isinstance(call.args[1], CopyMessage) for call in session.make_request.await_args_list)


@pytest.mark.asyncio
async def test_update_replay_after_restart_and_second_button_click(store):
    from bot.storage import Store

    user = {"id": 10, "is_bot": False, "first_name": "Test"}
    bot_user = {"id": 123, "is_bot": True, "first_name": "Cat"}
    chat = {"id": 10, "type": "private"}
    prompt = {"message_id": 15, "from": bot_user, "chat": chat,
              "date": 1700000000, "text": "Меню"}

    def click(update_id, callback_id):
        return Update.model_validate({"update_id": update_id, "callback_query": {
            "id": callback_id, "from": user, "chat_instance": "test",
            "message": prompt, "data": "add",
        }})

    store.parent(10)
    session = AiohttpSession()
    session.make_request = AsyncMock(return_value=True)
    config = Config("123:test", -100, frozenset({1}))
    async with Bot(config.token, session=session) as bot:
        dp = dispatcher(store, bot, config)
        await dp.feed_update(bot, click(1, "first"))
        nonce = store.one("SELECT nonce FROM registration")[0]
        methods = session.make_request.await_count
        reopened = Store(store.one("PRAGMA database_list")["file"])
        try:
            dp = dispatcher(reopened, bot, config)
            await dp.feed_update(bot, click(1, "first"))
            assert session.make_request.await_count == methods
            await dp.feed_update(bot, click(2, "second"))
            assert session.make_request.await_count == methods + 1
            assert isinstance(session.make_request.await_args.args[1], AnswerCallbackQuery)
            assert reopened.one("SELECT nonce FROM registration")[0] == nonce
        finally:
            reopened.db.close()


@pytest.mark.asyncio
async def test_replayed_staff_update_does_not_resend_after_unknown_result(store):
    from types import SimpleNamespace

    from aiogram.exceptions import TelegramNetworkError
    from aiogram.methods import GetChatMember

    from test_registration import register

    child = register(store, store.parent(10)["id"])
    store.write("UPDATE children SET status='active'")
    store.write("UPDATE admin_topics SET state='ready', thread_id=101 WHERE child_id=?", child)

    async def telegram(bot, method, **kwargs):
        if isinstance(method, GetChatMember):
            return SimpleNamespace(status="administrator")
        if isinstance(method, SendMessage) and method.text == "Привет":
            raise TelegramNetworkError(method, "timeout")
        return SimpleNamespace(message_id=500)

    session = AiohttpSession()
    session.make_request = AsyncMock(side_effect=telegram)
    config = Config("123:test", -100, frozenset({1}))
    update = Update.model_validate({"update_id": 31, "message": {
        "message_id": 90, "from": {"id": 1, "is_bot": False, "first_name": "Admin"},
        "chat": {"id": -100, "type": "supergroup", "is_forum": True},
        "message_thread_id": 101, "is_topic_message": True, "date": 1700000000,
        "text": "/send Привет",
    }})
    async with Bot(config.token, session=session) as bot:
        dp = dispatcher(store, bot, config)
        await dp.feed_update(bot, update)
        await dp.feed_update(bot, update)
    calls = [call.args[1] for call in session.make_request.await_args_list]
    assert [type(method) for method in calls] == [GetChatMember, SendMessage, SendMessage, SendMessage]
    assert calls[2].text == "Привет"
    assert calls[3].chat_id == -100
    assert "Результат отправки ответа неизвестен" in calls[3].text
