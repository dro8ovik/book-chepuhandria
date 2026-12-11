from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import CreateForumTopic

from bot.storage import Store
from bot.topics import create_topic


@pytest.fixture
def store(tmp_path):
    db = Store(tmp_path / "test.sqlite3")
    yield db
    db.db.close()


def register(store, parent, name="Лис", mode="shared"):
    store.write("INSERT INTO registration VALUES (?, 'mode', 'draft-1', 100, ?, 9)", parent, name)
    return store.register(parent, mode, -100)


@pytest.mark.asyncio
async def test_multiple_children_restart_and_duplicate(store):
    parent = store.parent(10)["id"]
    first = register(store, parent)
    second = register(store, parent, "Кот")
    assert first != second
    assert store.register(parent, "shared", -100) is None
    api = AsyncMock()
    api.create_forum_topic.side_effect = [
        SimpleNamespace(message_thread_id=101), SimpleNamespace(message_thread_id=102),
    ]
    assert await create_topic(store, api, first, -100)
    assert not await create_topic(store, api, first, -100)
    assert await create_topic(store, api, second, -100)
    assert api.create_forum_topic.await_count == 2
    path = store.one("PRAGMA database_list")["file"]
    reopened = Store(path)
    assert [row["thread_id"] for row in reopened.all("SELECT * FROM admin_topics ORDER BY child_id")] == [101, 102]
    assert reopened.one("SELECT COUNT(*) FROM consents")[0] == 2
    reopened.db.close()


@pytest.mark.asyncio
async def test_uncertain_topic_result_is_not_retried(store):
    child = register(store, store.parent(10)["id"])
    api = AsyncMock()
    api.create_forum_topic.side_effect = TelegramNetworkError(
        CreateForumTopic(chat_id=-100, name="test"), "timeout",
    )
    assert not await create_topic(store, api, child, -100)
    assert not await create_topic(store, api, child, -100)
    assert api.create_forum_topic.await_count == 1
