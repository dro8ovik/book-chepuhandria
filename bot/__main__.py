import asyncio
import logging
from contextlib import AsyncExitStack

from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatMemberStatus
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TEST
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.types import BotCommand, BotCommandScopeAllPrivateChats, ErrorEvent, MenuButtonCommands, Message

from .admin import Admin
from .config import Config
from .game_staff import GameStaff
from .messaging import Messaging
from .participant import Participant
from .storage import Store
from .topics import sync_topic_titles

log = logging.getLogger("chepuhandria")


ONE_USE_ACTIONS = {
    "add", "cancel", "consent", "mode", "approve", "reject", "active", "pause", "resume",
    "delete", "erase", "keep", "invite", "shared", "separate", "disconnect", "route",
    "renew", "renew_yes", "renew_no", "edit_name", "edit_age",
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


def dispatcher(store, bot, config, game_bot=None):
    ui = Participant(store, bot, config, game_bot)
    messaging = Messaging(store, bot, config, ui)
    admin = Admin(store, bot, config, messaging)
    dp = Dispatcher(disable_fsm=True)
    bot_ids = {bot.id} if game_bot is None else {bot.id, game_bot.id}

    @dp.update.outer_middleware()
    async def process_update_once(handler, update, data):
        incoming_bot = data["bot"]
        if incoming_bot.id not in bot_ids:
            return
        payment = update.pre_checkout_query or (update.message and
                  (update.message.successful_payment or update.message.refunded_payment))
        if not payment and not store.claim_update(incoming_bot.id, update.update_id):
            return
        return await handler(update, data)

    async def is_parent(event, bot: Bot):
        return bot.id == parent_id

    parent_id = bot.id
    router = Router(name="parent")
    router.message.filter(is_parent)
    router.callback_query.filter(is_parent)
    async def refund(message, command):
        await ui.shop.refund(message, command, admin)

    router.pre_checkout_query.filter(is_parent)
    router.pre_checkout_query.register(ui.shop.pre_checkout)
    router.message.register(refund, F.chat.id == config.group, Command("refund_star"))
    router.message.register(ui.shop.refunded, F.chat.type == "private", F.refunded_payment)
    router.message.register(admin.handle, F.chat.id == config.group)
    private = Router()
    private.message.filter(F.chat.type == "private", F.from_user.id == F.chat.id)
    private.callback_query.filter(F.message.chat.type == "private", F.from_user.id == F.message.chat.id)

    @private.message(CommandStart(ignore_case=True))
    async def start(message, command):
        log.info("parent.command.start")
        await ui.start(message.chat.id, command.args or "")

    @private.message(Command("menu", ignore_case=True))
    async def menu(message):
        log.info("parent.command.menu")
        if not store.one("SELECT 1 FROM parents WHERE telegram_id=?", message.chat.id) and store.one(
            "SELECT 1 FROM chat_bindings WHERE telegram_id=? AND mode='separate'", message.chat.id,
        ):
            return
        store.parent(message.chat.id)
        await ui.open_menu(message.chat.id)

    private.message.register(ui.shop.payment, F.successful_payment)


    @private.message(Command("terms"))
    async def purchase_terms(message):
        await ui.shop.terms(message.chat.id)

    @private.message(Command("paysupport"))
    async def payment_support(message):
        await ui.shop.support(message.chat.id)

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
            if not store.one("SELECT 1 FROM parents WHERE telegram_id=?", query.from_user.id):
                await messaging.choose(query.from_user.id, query.data)
        else:
            await ui.callback(query.from_user.id, query.data, query.message if isinstance(query.message, Message) else None)

    @private.message()
    async def player(message):
        if await ui.adventures.reply(message):
            return
        if await ui.registration_message(message):
            return
        chat = message.chat.id
        if store.one("SELECT 1 FROM parents WHERE telegram_id=?", chat):
            previous = message.reply_to_message
            if (previous and previous.from_user and previous.from_user.id == parent_id and store.one(
                "SELECT 1 FROM message_routes WHERE chat_id=? AND message_id=?", chat, previous.message_id,
            )):
                await messaging.from_player(message)
            else:
                await ui.say(chat, "Откройте /menu, чтобы продолжить. Для прежней переписки ответьте на сообщение Кота.")
            return
        if store.one("SELECT 1 FROM chat_bindings WHERE telegram_id=? AND mode='separate'", chat):
            await messaging.from_player(message)

    @dp.errors()
    async def failed(event: ErrorEvent):
        log.warning("Ошибка обработки обновления (%s).", type(event.exception).__name__)
        return True

    router.include_router(private)
    dp.include_router(router)
    if game_bot is not None:
        game_router = Router(name="game")
        game_id = game_bot.id

        async def is_game(event, bot: Bot):
            return bot.id == game_id

        game_router.message.filter(is_game)
        game_router.message.register(GameStaff(store, game_bot, config).prepare_topic,
                                     F.chat.id == config.group, Command("prepare_game_topic"))

        @game_router.message(F.chat.type == "private", F.from_user.id == F.chat.id, CommandStart())
        async def game_start(message, command):
            await ui.adventures.game_start(message.chat.id, command.args or "")
        dp.include_router(game_router)
    return dp


async def check_staff_access(bot, group_id, *, game=False):
    group = await bot.get_chat(group_id)
    member = await bot.get_chat_member(group_id, bot.id)
    if not group.is_forum or group.username or group.active_usernames:
        raise ValueError("Штаб должен быть закрытой группой с темами.")
    if (member.status != ChatMemberStatus.ADMINISTRATOR or not member.can_manage_topics
            or not member.can_delete_messages or (game and not member.can_pin_messages)):
        extra = " и Pin Messages" if game else ""
        role = "Игровому боту" if game else "Родительскому боту"
        raise ValueError(f"{role} в штабе нужны Manage Topics, Delete Messages{extra}.")


async def configure_parent_menu(bot):
    await bot.set_my_commands(
        [BotCommand(command="start", description="Открыть бота"),
         BotCommand(command="menu", description="Главное меню"),
         BotCommand(command="terms", description="Условия покупки"),
         BotCommand(command="paysupport", description="Помощь с оплатой")],
        scope=BotCommandScopeAllPrivateChats(),
    )
    await bot.set_chat_menu_button(menu_button=MenuButtonCommands())


async def main():
    config = Config.from_environment()
    async with AsyncExitStack() as sessions:
        if config.stars_test and (config.database == "chepuhandria.sqlite3" or not config.game_token):
            raise ValueError("Для тестовых платежей укажите отдельную базу DATABASE_PATH и оба тестовых токена.")
        parent = await sessions.enter_async_context(Bot(config.token, session=AiohttpSession(api=TEST) if config.stars_test else None))
        game = (await sessions.enter_async_context(Bot(config.game_token, session=AiohttpSession(api=TEST)
                                                        if config.stars_test else None)) if config.game_token else None)
        if game is not None and parent.id == game.id:
            raise ValueError("Для родительского и игрового ботов нужны разные токены.")
        await check_staff_access(parent, config.group)
        if game is not None:
            await check_staff_access(game, config.group, game=True)
        store = Store(config.database)
        try:
            store.bind_bots(parent.id, game.id if game is not None else None)
            await configure_parent_menu(parent)
            await sync_topic_titles(store, parent, config.group)
            bots = (parent, game) if game is not None else (parent,)
            await dispatcher(store, parent, config, game).start_polling(
                *bots, handle_as_tasks=False, close_bot_session=False,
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
