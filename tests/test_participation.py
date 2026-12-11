from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import DeleteForumTopic

from bot.access import Access
from test_messaging import setup, staff
from test_registration import store  # noqa: F401


@pytest.mark.asyncio
async def test_pause_and_revoke_consent_only_affect_one_child(store):
    bot, ui, messaging, _, first, second = setup(store)
    store.write("UPDATE children SET status='active'")
    await ui.callback(10, f"active:{first}")
    await ui.callback(10, f"pause:{first}")
    assert messaging.route(10, first) is None
    assert messaging.route(10, second)
    await ui.callback(10, f"resume:{first}")
    assert messaging.route(10, first)
    messaging.remember(10, 200, first)
    bot.delete_forum_topic.side_effect = [
        TelegramNetworkError(DeleteForumTopic(chat_id=-100, message_thread_id=101), "timeout"),
        True,
    ]
    await ui.callback(99, f"erase:{first}")
    bot.delete_forum_topic.assert_not_awaited()
    confirm = await request_parent_delete(ui, bot, first)
    assert messaging.route(10, first)
    await ui.callback(10, confirm)
    assert messaging.route(10, first) is None
    assert store.one("SELECT revoked_at FROM consents WHERE child_id=?", first)[0]
    assert store.one("SELECT active_child FROM parents")[0] is None
    await ui.callback(10, confirm)
    assert bot.delete_forum_topic.await_count == 1
    await ui.callback(10, await request_parent_delete(ui, bot, first))
    assert bot.delete_forum_topic.await_count == 2
    for table in ("consents", "chat_bindings", "admin_topics", "message_routes"):
        assert store.one(f"SELECT 1 FROM {table} WHERE child_id=?", first) is None
    assert messaging.route(10, second)


def test_manual_access_independent_per_child_and_program(store):
    _, _, _, _, first, second = setup(store)
    store.write("INSERT INTO products(code,name) VALUES ('castle','Замок'), ('forest','Лес')")
    now = [100]
    access = Access(store, lambda: now[0])
    assert not access.valid(first, "castle")
    assert access.change("grant", first, "castle", 1)
    assert access.change("grant", second, "castle", 2)
    assert access.change("grant", first, "forest", 5)
    assert access.change("extend", second, "castle", 2)
    assert not access.change("grant", second, "castle", 1)
    now[0] += 86400
    assert not access.valid(first, "castle")
    assert access.valid(second, "castle")
    assert access.change("revoke", second, "castle")
    assert not access.valid(second, "castle")
    assert access.valid(first, "forest")


async def request_parent_delete(ui, bot, child):
    await ui.callback(10, f"delete:{child}")
    return bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data


@pytest.mark.asyncio
async def test_parent_confirmation_expires_and_can_be_cancelled_or_replaced(store):
    bot, ui, _, _, child, _ = setup(store)
    now = [100]
    ui.participation.clock = lambda: now[0]

    await ui.callback(10, f"erase:{child}")  # Button from the previous implementation.
    replaced = await request_parent_delete(ui, bot, child)
    expired = await request_parent_delete(ui, bot, child)
    await ui.callback(10, replaced)
    now[0] += 600
    await ui.callback(10, expired)

    cancelled = await request_parent_delete(ui, bot, child)
    await ui.callback(10, cancelled.replace("erase:", "keep:"))
    await ui.callback(10, cancelled)
    assert store.owner(10, child)
    bot.delete_forum_topic.assert_not_awaited()

    valid = await request_parent_delete(ui, bot, child)
    assert await ui.participation.confirm_delete(99, token=valid[6:]) is None
    await ui.callback(10, valid)
    await ui.callback(10, valid)
    bot.delete_forum_topic.assert_awaited_once_with(-100, 101)
    assert not store.owner(10, child)


@pytest.mark.asyncio
async def test_staff_delete_requires_fresh_request_for_same_actor_and_topic(store):
    bot, _, _, admin, first, second = setup(store)
    bot.get_chat_member.return_value.status = "administrator"
    now = [100]
    admin.participation.clock = lambda: now[0]
    confirm = staff(101, "/confirm_delete")
    await admin.handle(confirm)
    assert "Сначала отправьте /delete" in confirm.answer.await_args.args[0]
    await admin.handle(staff(101, "/delete"))
    await admin.handle(staff(101, "/confirm_delete", sender=2))
    await admin.handle(staff(102, "/confirm_delete"))
    now[0] += 600
    await admin.handle(staff(101, "/confirm_delete"))
    bot.delete_forum_topic.assert_not_awaited()
    await admin.handle(staff(101, "/delete"))
    await admin.handle(staff(101, "/confirm_delete"))
    await admin.handle(staff(101, "/confirm_delete"))
    bot.delete_forum_topic.assert_awaited_once_with(-100, 101)
    assert not store.owner(10, first)
    assert store.owner(10, second)
