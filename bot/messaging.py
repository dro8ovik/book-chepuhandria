from enum import Enum

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import ReplyParameters

SUPPORTED = {"text", "photo", "video", "voice"}


class Delivery(Enum):
    SENT = "sent"
    UNAVAILABLE = "unavailable"
    REJECTED = "rejected"
    UNKNOWN = "unknown"
    LABEL_FAILED = "label_failed"
    LABEL_UNKNOWN = "label_unknown"


REJECTED = (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter)


class Messaging:
    def __init__(self, store, bot, config, participant):
        self.store = store
        self.bot = bot
        self.config = config
        self.ui = participant

    def route(self, chat, child_id):
        return self.store.one(
            """SELECT c.*, b.telegram_id, t.thread_id FROM chat_bindings b
               JOIN children c ON b.child_id=c.id JOIN admin_topics t ON t.child_id=c.id
               WHERE b.telegram_id=? AND c.id=? AND t.group_id=?
               AND c.status='active' AND t.state='ready'""",
            chat, child_id, self.config.group,
        )

    def remember(self, chat, message, child):
        self.store.write("INSERT INTO message_routes VALUES (?,?,?)", chat, message, child)

    async def from_player(self, message):
        chat = message.chat.id
        if message.content_type not in SUPPORTED:
            await self.ui.say(chat, "Можно отправить текст, фото, видео или голосовое сообщение.")
            return
        reply = message.reply_to_message
        if reply:
            previous = self.store.one(
                "SELECT child_id FROM message_routes WHERE chat_id=? AND message_id=?", chat, reply.message_id,
            )
            if previous:
                route = self.route(chat, previous["child_id"])
                if route:
                    await self.copy_to_staff(chat, message.message_id, route)
                else:
                    await self.ui.say(chat, "Переписка по этому профилю сейчас недоступна.")
                return

        candidates = self.store.all(
            """SELECT c.id,c.name,c.status,b.mode,p.active_child FROM chat_bindings b
               JOIN children c ON b.child_id=c.id JOIN parents p ON p.id=c.parent_id
               WHERE b.telegram_id=? AND c.status<>'deleting' ORDER BY c.id""", chat,
        )
        if not candidates:
            await self.ui.say(chat, "Игровой профиль пока не подключён.")
            return
        chosen = next((c for c in candidates if c["id"] == c["active_child"]), None)
        if len(candidates) == 1 and candidates[0]["mode"] == "separate":
            chosen = candidates[0]
        if reply and reply.from_user and reply.from_user.is_bot:
            chosen = None
        if chosen is not None:
            route = self.route(chat, chosen["id"])
            if route:
                await self.copy_to_staff(chat, message.message_id, route)
                return
            await self.ui.say(chat, "Переписка недоступна. Проверьте состояние профиля в меню.")
            return

        eligible = [c for c in candidates if self.route(chat, c["id"])]
        if not eligible:
            await self.ui.say(chat, "Переписка станет доступна после активации участия.")
            return
        self.store.write(
            """INSERT INTO pending_routes VALUES (?,?) ON CONFLICT(chat_id)
               DO UPDATE SET message_id=excluded.message_id""", chat, message.message_id,
        )
        await self.ui.say(chat, "Для какого ребёнка отправить последнее сообщение?",
                          *((f"{c['name']} · №{c['id']}", f"route:{message.message_id}:{c['id']}")
                            for c in eligible))

    async def choose(self, chat, data):
        parts = data.split(":")
        if len(parts) != 3 or any(not n.isascii() or not n.isdecimal() or len(n) > 18 for n in parts[1:]):
            return
        message_id, child_id = map(int, parts[1:])
        route = self.route(chat, child_id)
        if route and self.store.write("DELETE FROM pending_routes WHERE chat_id=? AND message_id=?", chat, message_id):
            await self.copy_to_staff(chat, message_id, route)
        else:
            await self.ui.say(chat, "Выбор устарел. Отправьте сообщение снова.")

    async def copy_to_staff(self, chat, message_id, route):
        try:
            copied = await self.bot.copy_message(
                self.config.group, chat, message_id, message_thread_id=route["thread_id"],
            )
        except REJECTED:
            await self.ui.say(chat, "Telegram отклонил отправку в штаб. Сообщение не доставлено.")
            return
        except TelegramAPIError:
            await self.ui.say(chat, "Результат отправки в штаб неизвестен. Сообщение могло дойти. "
                              "Бот не будет отправлять его повторно.")
            return
        self.remember(self.config.group, copied.message_id, route["id"])

    async def to_player(self, message, child, text=None):
        route = self.route(child["telegram_id"], child["id"]) if child["telegram_id"] is not None else None
        if not route:
            return Delivery.UNAVAILABLE
        chat = route["telegram_id"]
        if text is None and message.content_type not in SUPPORTED:
            return Delivery.UNAVAILABLE
        try:
            label = await self.bot.send_message(chat, f"Ответ Чёрного Кота для «{route['name']}» · №{route['id']}")
        except REJECTED:
            return Delivery.LABEL_FAILED
        except TelegramAPIError:
            return Delivery.LABEL_UNKNOWN
        self.remember(chat, label.message_id, route["id"])
        try:
            if text is None:
                answer = await self.bot.copy_message(
                    chat, message.chat.id, message.message_id,
                    reply_parameters=ReplyParameters(message_id=label.message_id),
                )
            else:
                answer = await self.bot.send_message(
                    chat, text, reply_parameters=ReplyParameters(message_id=label.message_id),
                )
        except REJECTED:
            return Delivery.REJECTED
        except TelegramAPIError:
            return Delivery.UNKNOWN
        self.remember(chat, answer.message_id, route["id"])
        return Delivery.SENT
