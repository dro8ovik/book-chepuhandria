from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import DeleteForumTopic

from bot.access import Access
from test_messaging import setup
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
    await ui.callback(10, f"delete:{first}")
    assert messaging.route(10, first)
    await ui.callback(10, f"erase:{first}")
    assert messaging.route(10, first) is None
    assert store.one("SELECT revoked_at FROM consents WHERE child_id=?", first)[0]
    assert store.one("SELECT active_child FROM parents")[0] is None
    await ui.callback(10, f"erase:{first}")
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
