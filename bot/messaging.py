from enum import Enum

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

from .terms import consent_allows_play
from .enrollment import child_labels
from .welcome import remember

SUPPORTED = {"text", "photo", "video", "voice", "video_note"}


class Delivery(Enum):
    SENT = "sent"
    UNAVAILABLE = "unavailable"
    CONSENT = "consent"
    PENDING = "pending"
    PAUSED = "paused"
    DISCONNECTED = "disconnected"
    UNSUPPORTED = "unsupported"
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
        if not consent_allows_play(self.store, child_id):
            return None
        return self.store.one(
            """SELECT c.*, b.telegram_id, t.thread_id FROM chat_bindings b
               JOIN children c ON b.child_id=c.id JOIN admin_topics t ON t.child_id=c.id
               WHERE b.telegram_id=? AND c.id=? AND t.group_id=?
               AND c.status='active' AND t.state='ready'""",
            chat, child_id, self.config.group,
        )

    def remember(self, chat, message, child):
        remember(self.store, chat, message, child)

    async def from_player(self, message):
        chat = message.chat.id
        if message.content_type not in SUPPORTED:
            await self.ui.say(chat, "Можно отправить текст, фото, видео, голосовое или видеокружок.")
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
                    await self.explain_unavailable(chat, previous["child_id"])
                return

        candidates = self.store.all(
            """SELECT c.id,c.name,c.age,c.status,b.mode,p.active_child FROM chat_bindings b
               JOIN children c ON b.child_id=c.id JOIN parents p ON p.id=c.parent_id
               WHERE b.telegram_id=? AND c.status<>'deleting' ORDER BY c.id""", chat,
        )
        if not candidates:
            await self.ui.say(chat, "Игровой профиль пока не подключён.")
            return
        chosen = next((c for c in candidates if c["id"] == c["active_child"]), None)
        if len(candidates) == 1 and candidates[0]["mode"] == "separate":
            chosen = candidates[0]
        elif reply and reply.from_user and reply.from_user.is_bot:
            chosen = None
        if chosen is not None:
            route = self.route(chat, chosen["id"])
            if route:
                await self.copy_to_staff(chat, message.message_id, route)
                return
            await self.explain_unavailable(chat, chosen["id"])
            return

        eligible = [c for c in candidates if self.route(chat, c["id"])]
        if not eligible:
            reasons = {c["status"] for c in candidates}
            if len(reasons) == 1:
                await self.explain_unavailable(chat, candidates[0]["id"])
            else:
                await self.ui.say(chat, "Сейчас ни один из ваших профилей не может отправлять сообщения: "
                                  "участие ещё не началось или поставлено на паузу.")
            return
        self.store.write(
            """INSERT INTO pending_routes VALUES (?,?) ON CONFLICT(chat_id)
               DO UPDATE SET message_id=excluded.message_id""", chat, message.message_id,
        )
        names = child_labels(candidates)
        await self.ui.say(chat, "Для какого ребёнка отправить последнее сообщение?",
                          *((names[c["id"]], f"route:{message.message_id}:{c['id']}")
                            for c in eligible))

    async def explain_unavailable(self, chat, child_id):
        state = self.store.one(
            """SELECT c.status FROM children c JOIN chat_bindings b ON b.child_id=c.id
               WHERE c.id=? AND b.telegram_id=?""", child_id, chat,
        )
        texts = {
            "pending": "Участие ещё не началось. Кот напишет, когда всё будет готово.",
            "paused": "Участие сейчас на паузе.",
            "deleting": "Переписка по этому профилю закрыта.",
            "active": ("Организаторы ещё готовят чат для переписки." if consent_allows_play(self.store, child_id)
                       else "Перед продолжением нужно обновить согласие в меню родителя."),
        }
        await self.ui.say(chat, texts[state["status"]] if state else "Аккаунт больше не связан с этой перепиской.")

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
                self.config.group, chat, message_id, message_thread_id=route["thread_id"], protect_content=True,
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
        status = {"pending": Delivery.PENDING, "paused": Delivery.PAUSED, "deleting": Delivery.UNAVAILABLE}
        if child["status"] in status:
            return status[child["status"]]
        if child["telegram_id"] is None:
            return Delivery.DISCONNECTED
        if not consent_allows_play(self.store, child["id"]):
            return Delivery.CONSENT
        route = self.route(child["telegram_id"], child["id"])
        if not route:
            return Delivery.UNAVAILABLE
        chat = route["telegram_id"]
        if text is None and message.content_type not in SUPPORTED:
            return Delivery.UNSUPPORTED
        if route["mode"] == "shared":
            try:
                label = await self.bot.send_message(chat, f"Для {route['name']} · {route['age']} лет")
            except REJECTED:
                return Delivery.LABEL_FAILED
            except TelegramAPIError:
                return Delivery.LABEL_UNKNOWN
            self.remember(chat, label.message_id, route["id"])
        try:
            if text is None:
                answer = await self.bot.copy_message(chat, message.chat.id, message.message_id)
            else:
                answer = await self.bot.send_message(chat, text)
        except REJECTED:
            return Delivery.REJECTED
        except TelegramAPIError:
            return Delivery.UNKNOWN
        self.remember(chat, answer.message_id, route["id"])
        return Delivery.SENT
