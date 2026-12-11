import asyncio
import logging

from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.types import ErrorEvent, Message

from .admin import Admin
from .config import Config
from .messaging import Messaging
from .participant import Participant
from .storage import Store
from .topics import sync_topic_titles

log = logging.getLogger("chepuhandria")


ONE_USE_ACTIONS = {
    "add", "cancel", "consent", "mode", "approve", "reject", "active", "pause", "resume",
    "delete", "erase", "keep", "invite", "shared", "separate", "disconnect", "route",
    "renew", "renew_yes", "renew_no",
}


async def acknowledge(query, text=None):
    try:
        if text:
            await query.answer(text)
        else:
            await query.answer()
    except TelegramAPIError:
        # A failed spinner acknowledgement does not affect the durable action.
        return


def dispatcher(store, bot, config):
    ui = Participant(store, bot, config)
    messaging = Messaging(store, bot, config, ui)
    admin = Admin(store, bot, config, messaging)
    dp = Dispatcher(disable_fsm=True)

    @dp.update.outer_middleware()
    async def process_update_once(handler, update, data):
        if not store.claim_update(bot.id, update.update_id):
            return
        return await handler(update, data)

    router = Router()
    router.message.register(admin.handle, F.chat.id == config.group)
    private = Router()
    private.message.filter(F.chat.type == "private", F.from_user.id == F.chat.id)
    private.callback_query.filter(F.message.chat.type == "private", F.from_user.id == F.message.chat.id)

    @private.message(CommandStart())
    async def start(message, command):
        await ui.start(message.chat.id, command.args or "")

    @private.message(Command("menu"))
    async def menu(message):
        if store.one("SELECT 1 FROM parents WHERE telegram_id=?", message.chat.id):
            await ui.menu(message.chat.id)

    @private.message(F.text.startswith("/"))
    async def unknown_command(message):
        await ui.say(message.chat.id, "Используйте /start или /menu.")

    @private.callback_query(F.data)
    async def callback(query):
        if query.data.partition(":")[0] in ONE_USE_ACTIONS and not store.claim_action(
            bot.id, query.from_user.id, query.message.message_id, query.data,
        ):
            await acknowledge(query, "Эта кнопка уже использована. Откройте актуальное меню.")
            return
        await acknowledge(query)
        if query.data.startswith("route:"):
            await messaging.choose(query.from_user.id, query.data)
        else:
            await ui.callback(query.from_user.id, query.data, query.message if isinstance(query.message, Message) else None)

    @private.message()
    async def player(message):
        if not await ui.registration_message(message):
            await messaging.from_player(message)

    @dp.errors()
    async def failed(event: ErrorEvent):
        log.warning("Ошибка обработки обновления (%s).", type(event.exception).__name__)
        return True

    router.include_router(private)
    dp.include_router(router)
    return dp


async def main():
    config = Config.from_environment()
    async with Bot(config.token) as bot:
        group = await bot.get_chat(config.group)
        member = await bot.get_chat_member(config.group, bot.id)
        if (not group.is_forum or group.username or group.active_usernames or member.status != ChatMemberStatus.ADMINISTRATOR
                or not member.can_manage_topics or not member.can_delete_messages):
            raise ValueError("Штаб должен быть закрытой группой с темами. Боту нужны Manage Topics и Delete Messages.")
        store = Store(config.database)
        try:
            await sync_topic_titles(store, bot, config.group)
            await dispatcher(store, bot, config).start_polling(
                bot, handle_as_tasks=False, close_bot_session=False,
            )
        finally:
            store.db.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    # aiogram may log raw Telegram exceptions during polling and shutdown.
    logging.getLogger("aiogram").disabled = True
    for name in ("aiogram.dispatcher", "aiogram.event", "aiogram.middlewares", "aiohttp"):
        logging.getLogger(name).propagate = False
    try:
        asyncio.run(main())
    except TelegramAPIError as exc:
        raise SystemExit(f"Telegram API недоступен ({type(exc).__name__}).") from None
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
