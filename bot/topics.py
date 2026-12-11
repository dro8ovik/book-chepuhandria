from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter


async def create_topic(store, bot, child_id, group_id):
    claimed = store.write(
        """UPDATE admin_topics SET state='creating' WHERE child_id=? AND state='new' AND group_id=? AND EXISTS
           (SELECT 1 FROM children WHERE children.id=admin_topics.child_id AND status<>'deleting')""",
        child_id, group_id,
    )
    if not claimed:
        return False
    try:
        topic = await bot.create_forum_topic(group_id, f"Ребёнок №{child_id}")
    except (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter):
        store.write("UPDATE admin_topics SET state='new' WHERE child_id=?", child_id)
        return False
    except TelegramAPIError:
        return False
    return attach_topic(store, child_id, group_id, topic.message_thread_id)


def attach_topic(store, child_id, group_id, thread_id):
    return bool(store.write(
        """UPDATE admin_topics SET thread_id=?, state='ready'
           WHERE child_id=? AND group_id=? AND state='creating'""",
        thread_id, child_id, group_id,
    ))
