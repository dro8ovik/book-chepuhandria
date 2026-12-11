from pathlib import Path

from aiogram.exceptions import TelegramAPIError

from .terms import consent_allows_play

WELCOME = Path(__file__).with_name("cat_welcome.txt").read_text(encoding="utf-8").strip()


async def welcome_child(store, bot, config, child_id):
    with store.transaction() as db:
        child = store.one(
            """SELECT c.name,b.telegram_id FROM children c JOIN chat_bindings b ON b.child_id=c.id
               JOIN admin_topics t ON t.child_id=c.id
               WHERE c.id=? AND c.status='active' AND t.state='ready' AND t.group_id=?""",
            child_id, config.group,
        )
        if not child or not consent_allows_play(store, child_id):
            return
        if not db.execute("INSERT OR IGNORE INTO child_welcomes VALUES (?)", (child_id,)).rowcount:
            return
    chat = child["telegram_id"]
    try:
        welcome = await bot.send_message(chat, WELCOME.format(name=child["name"]))
    except TelegramAPIError:
        # Even a network failure can mean Telegram delivered the message.
        return
    remember(store, chat, welcome.message_id, child_id)
    if config.video:
        try:
            video = await bot.send_video(chat, config.video)
        except TelegramAPIError:
            return
        remember(store, chat, video.message_id, child_id)


def remember(store, chat, message_id, child_id):
    store.write("INSERT INTO message_routes VALUES (?,?,?)", chat, message_id, child_id)
