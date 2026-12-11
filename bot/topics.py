import logging

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter


async def create_topic(store, bot, child_id, group_id):
    claimed = store.write(
        """UPDATE admin_topics SET state='creating' WHERE child_id=? AND state='new' AND group_id=? AND EXISTS
           (SELECT 1 FROM children WHERE children.id=admin_topics.child_id AND status<>'deleting')""",
        child_id, group_id,
    )
    if not claimed:
        return False
    title = topic_title(store.one("SELECT * FROM children WHERE id=?", child_id))
    try:
        topic = await bot.create_forum_topic(group_id, title)
    except (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter):
        store.write("UPDATE admin_topics SET state='new' WHERE child_id=?", child_id)
        return False
    except TelegramAPIError:
        return False
    with store.transaction() as db:
        attached = db.execute(
            """UPDATE admin_topics SET thread_id=?, state='ready'
               WHERE child_id=? AND group_id=? AND state='creating'""",
            (topic.message_thread_id, child_id, group_id),
        ).rowcount
        if attached:
            db.execute("INSERT INTO topic_titles VALUES (?,?)", (child_id, title))
    return bool(attached)


def attach_topic(store, child_id, group_id, thread_id):
    return bool(store.write(
        """UPDATE admin_topics SET thread_id=?, state='ready'
           WHERE child_id=? AND group_id=? AND state='creating'""",
        thread_id, child_id, group_id,
    ))


def topic_title(child):
    suffix = f" · {child['age']} лет · №{child['id']}"
    budget = 128 - len(suffix.encode("utf-16-le")) // 2
    name = child["name"].encode("utf-16-le")[:budget * 2].decode("utf-16-le", errors="ignore")
    return name + suffix


async def sync_topic_titles(store, bot, group_id):
    topics = store.all(
        """SELECT c.*, t.thread_id, n.title FROM admin_topics t JOIN children c ON c.id=t.child_id
           LEFT JOIN topic_titles n ON n.child_id=c.id WHERE t.group_id=? AND t.state='ready'
           AND c.status<>'deleting'""", group_id,
    )
    for entry in topics:
        title = topic_title(entry)
        if entry["title"] == title:
            continue
        try:
            await bot.edit_forum_topic(group_id, entry["thread_id"], name=title)
        except TelegramBadRequest as error:
            if "topic_not_modified" not in error.message.casefold() and "topic not modified" not in error.message.casefold():
                logging.getLogger("chepuhandria").warning("Не удалось обновить название темы штаба.")
                continue
        except TelegramAPIError:
            logging.getLogger("chepuhandria").warning("Не удалось обновить название темы штаба.")
            continue
        store.write("INSERT OR REPLACE INTO topic_titles VALUES (?,?)", entry["id"], title)
