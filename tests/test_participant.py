from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendPhoto

from bot.config import Config
from bot.participant import Participant
from bot.terms import TERMS_VERSION
from test_registration import store  # noqa: F401


@pytest.mark.asyncio
async def test_intro_failure_and_repeat_start(store):
    bot = AsyncMock()
    bot.send_photo.side_effect = TelegramBadRequest(SendPhoto(chat_id=10, photo="photo"), "bad photo")
    ui = Participant(store, bot, Config("token", -100, frozenset({1}), hosts_photo="photo"))
    await ui.start(10)
    assert bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0][0].text == "Выбрать приключение"
    await ui.start(10)
    assert bot.send_photo.await_count == 1
    assert bot.send_message.await_args.args[1] == "С чего начнём?"


@pytest.mark.asyncio
async def test_refusal_invalid_age_and_versioned_consent(store):
    bot = AsyncMock()
    bot.create_forum_topic.return_value = SimpleNamespace(message_thread_id=100)
    ui = Participant(store, bot, Config("token", -100, frozenset({1})))
    await ui.start(10)
    await ui.callback(10, "add")
    old = store.one("SELECT nonce FROM registration")[0]
    await ui.callback(10, f"cancel:{old}")
    await ui.callback(10, f"mode:shared:{old}")
    bot.create_forum_topic.assert_not_awaited()
    await ui.callback(10, "add")
    await ui.callback(10, "consent:draft-0")
    assert store.one("SELECT step FROM registration")[0] == "consent"
    nonce = store.one("SELECT nonce FROM registration")[0]
    await ui.callback(10, f"consent:{nonce}")
    for text in ("Лис", "99"):
        await ui.registration_message(SimpleNamespace(chat=SimpleNamespace(id=10), text=text))
    assert store.one("SELECT step FROM registration")[0] == "age"
    await ui.registration_message(SimpleNamespace(chat=SimpleNamespace(id=10), text="8"))
    await ui.callback(10, f"mode:shared:{old}")
    assert store.one("SELECT COUNT(*) FROM children")[0] == 0
    await ui.callback(10, f"mode:shared:{nonce}")
    assert store.one("SELECT status FROM children")[0] == "pending"
    assert store.one("SELECT version FROM consents")[0] == TERMS_VERSION
