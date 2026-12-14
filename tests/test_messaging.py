from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from bot.admin import Admin
from bot.config import Config
from bot.messaging import Messaging
from bot.participant import Participant
from test_registration import register, store  # noqa: F401


def setup(store):
    config = Config("token", -100, frozenset({1, 2}))
    bot = AsyncMock()
    bot.send_message.return_value = NS(message_id=501)
    bot.copy_message.return_value = NS(message_id=502)
    ui = Participant(store, bot, config)
    messaging = Messaging(store, bot, config, ui)
    parent = store.parent(10)["id"]
    first, second = register(store, parent), register(store, parent, "Кот")
    for child, thread in ((first, 101), (second, 102)):
        store.write("UPDATE admin_topics SET state='ready',thread_id=? WHERE child_id=?", thread, child)
    return bot, ui, messaging, Admin(store, bot, config, messaging), first, second


def private(media="text", reply=None):
    return NS(chat=NS(id=10), content_type=media, message_id=44, reply_to_message=reply)


def staff(thread, text, sender=1, reply=None, media="text"):
    return NS(chat=NS(id=-100), from_user=NS(id=sender), sender_chat=None, text=text,
              message_thread_id=thread, is_topic_message=True, reply_to_message=reply,
              answer=AsyncMock(), content_type=media, message_id=55)


@pytest.mark.asyncio
async def test_activation_and_admin_permissions(store):
    bot, ui, messages, admin, first, _ = setup(store)
    await ui.callback(10, f"active:{first}")
    await messages.from_player(private())
    bot.copy_message.assert_not_awaited()
    bot.get_chat_member.return_value = NS(status="member")
    await admin.handle(staff(101, "/activate", sender=2))
    assert messages.route(10, first) is None
    bot.get_chat_member.return_value = NS(status="administrator")
    await admin.handle(staff(101, "/activate", sender=3))
    assert messages.route(10, first) is None
    await admin.handle(staff(101, "/activate", sender=2))
    assert messages.route(10, first)
    await messages.from_player(private())
    assert bot.copy_message.await_args.kwargs["message_thread_id"] == 101


@pytest.mark.asyncio
async def test_reply_routes_to_original_child_after_switch(store):
    bot, ui, messages, admin, first, second = setup(store)
    store.write("UPDATE children SET status='active'")
    bot.get_chat_member.return_value = NS(status="administrator")
    bot.send_message.side_effect = [NS(message_id=10), NS(message_id=11), NS(message_id=12)]
    await admin.handle(staff(101, "/send Привет"))
    await ui.callback(10, f"active:{second}")
    await messages.from_player(private("voice", reply=NS(message_id=11)))
    assert bot.copy_message.await_args.kwargs["message_thread_id"] == 101
    bot.copy_message.return_value = NS(message_id=503)
    await messages.from_player(private("video"))
    assert bot.copy_message.await_args.kwargs["message_thread_id"] == 102


@pytest.mark.asyncio
async def test_ambiguity_requires_valid_one_time_choice(store):
    bot, _, messages, _, first, second = setup(store)
    store.write("UPDATE children SET status='active'")
    store.write("UPDATE parents SET active_child=NULL")
    await messages.from_player(private("photo"))
    bot.copy_message.assert_not_awaited()
    await messages.choose(99, f"route:44:{first}")
    bot.copy_message.assert_not_awaited()
    await messages.choose(10, f"route:44:{second}")
    await messages.choose(10, f"route:44:{first}")
    assert bot.copy_message.await_count == 1
    assert bot.copy_message.await_args.kwargs["message_thread_id"] == 102


@pytest.mark.asyncio
async def test_admin_cannot_reply_to_message_from_another_topic(store):
    bot, _, messages, admin, first, _ = setup(store)
    store.write("UPDATE children SET status='active'")
    messages.remember(-100, 123, first)
    bot.get_chat_member.return_value = NS(status="creator")
    await admin.handle(staff(102, None, reply=NS(message_thread_id=102, message_id=123), media="photo"))
    bot.copy_message.assert_not_awaited()
    await admin.handle(staff(101, None, reply=NS(message_thread_id=101, message_id=123), media="photo"))
    assert bot.copy_message.await_args.args == (10, -100, 55)


@pytest.mark.asyncio
@pytest.mark.parametrize("uncertain", [True, False])
async def test_incoming_delivery_distinguishes_unknown_and_rejection(store, uncertain):
    from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
    from aiogram.methods import CopyMessage

    bot, _, messaging, _, _, _ = setup(store)
    store.write("UPDATE children SET status='active'")
    error_type = TelegramNetworkError if uncertain else TelegramBadRequest
    bot.copy_message.side_effect = error_type(CopyMessage(chat_id=-100, from_chat_id=10, message_id=44), "test")
    await messaging.from_player(private())
    bot.copy_message.assert_awaited_once()
    notice = bot.send_message.await_args.args[1]
    assert ("неизвестен" in notice) if uncertain else ("отклонил" in notice)
    assert store.one("SELECT * FROM message_routes") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("header_fails", [True, False])
async def test_outbound_timeout_is_not_retried(store, header_fails):
    from aiogram.exceptions import TelegramNetworkError
    from aiogram.methods import SendMessage

    bot, _, _, admin, _, _ = setup(store)
    store.write("UPDATE children SET status='active'")
    bot.get_chat_member.return_value = NS(status="administrator")
    error = TelegramNetworkError(SendMessage(chat_id=10, text="test"), "timeout")
    bot.send_message.side_effect = [error] if header_fails else [NS(message_id=501), error]
    command = staff(101, "/send Привет")
    await admin.handle(command)
    assert bot.send_message.await_count == (1 if header_fails else 2)
    notice = command.answer.await_args.args[0]
    assert ("Ответ не отправлен" in notice) if header_fails else ("Результат отправки ответа неизвестен" in notice)
    assert "повтор" in notice
