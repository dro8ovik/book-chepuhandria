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
        assert [type(method) for method in methods] == [SendMessage, SendVideo, SendMessage]
        button = methods[-1].reply_markup.inline_keyboard[0][0]
        assert button.text == "Продолжить"
        await dp.feed_update(bot, Update.model_validate({
            "update_id": 2, "callback_query": {
                "id": "query", "from": user, "chat_instance": "test",
                "message": message(2, bot_user, "Открыть меню?"), "data": button.callback_data,
            },
        }))
        assert isinstance(session.make_request.await_args_list[-2].args[1], AnswerCallbackQuery)
        assert session.make_request.await_args.args[1].text == "Меню родителя"
        assert not any(isinstance(call.args[1], CopyMessage) for call in session.make_request.await_args_list)
