import sqlite3

from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramAPIError

from .access import Access
from .messaging import Delivery
from .participation import DELETE_TTL_MINUTES, Participation
from .topics import attach_topic, create_topic, sync_topic_titles
from .welcome import welcome_child


class Admin:
    def __init__(self, store, bot, config, messaging):
        self.store = store
        self.bot = bot
        self.config = config
        self.messaging = messaging
        self.access = Access(store)
        self.participation = Participation(store, bot)

    async def authorized(self, message):
        user = message.from_user
        if (message.chat.id != self.config.group or message.sender_chat or
                not user or user.id not in self.config.admins):
            return False
        try:
            member = await self.bot.get_chat_member(self.config.group, user.id)
        except TelegramAPIError:
            return False
        return member.status in {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR}

    @staticmethod
    def authorized_command(verb):
        return verb.split("@", 1)[0] in {
            "/activate", "/send", "/delete", "/confirm_delete", "/grant", "/extend",
            "/revoke", "/attach_topic", "/retry_topic",
        }

    async def handle(self, message):
        verb, _, payload = (message.text or "").partition(" ")
        if not self.authorized_command(verb) and not message.reply_to_message:
            return
        if not await self.authorized(message):
            if self.authorized_command(verb) and message.chat.id == self.config.group:
                await message.answer("Эта команда доступна только уполномоченным администраторам.")
            return
        if "@" in verb and verb.startswith("/") and verb.split("@", 1)[1].casefold() != (await self.bot.me()).username.casefold():
            return
        command = verb.split("@", 1)[0]
        thread = message.message_thread_id if message.is_topic_message else None

        if command in {"/attach_topic", "/retry_topic"}:
            await self.recover_topic(message, thread, command, payload.strip())
            return
        child = self.store.one(
            """SELECT c.*, b.telegram_id FROM admin_topics t JOIN children c ON c.id=t.child_id
               LEFT JOIN chat_bindings b ON b.child_id=c.id
               WHERE t.group_id=? AND t.thread_id=? AND t.state='ready'""", self.config.group, thread,
        )
        if not child:
            return
        if command == "/activate":
            updated = self.store.write(
                "UPDATE children SET status='active' WHERE id=? AND status='pending'", child["id"],
            )
            if updated or child["status"] == "active":
                await welcome_child(self.store, self.bot, self.config, child["id"])
            await message.answer("Участие началось." if updated else
                                 "Участие уже началось." if child["status"] == "active" else
                                 "Сейчас начать участие нельзя. Проверьте состояние профиля.")
            if updated:
                parent = self.store.one("SELECT telegram_id FROM parents WHERE id=?", child["parent_id"])
                try:
                    await self.bot.send_message(parent["telegram_id"], f"Участие для «{child['name']}» активировано.")
                except TelegramAPIError:
                    pass
        elif command == "/send":
            if not payload.strip():
                await message.answer("Используйте /send <текст>.")
                return
            await self.delivery_result(message, child, payload.strip())
        elif command.startswith("/"):
            await self.other_command(message, child, command, payload.strip())
        elif message.reply_to_message and message.reply_to_message.message_thread_id == thread:
            origin = self.store.one(
                "SELECT child_id FROM message_routes WHERE chat_id=? AND message_id=?",
                self.config.group, message.reply_to_message.message_id,
            )
            if origin and origin["child_id"] == child["id"]:
                await self.delivery_result(message, child)

    async def other_command(self, message, child, command, payload):
        if command == "/delete":
            self.participation.request_delete(child["id"], message.from_user.id, staff=True)
            await message.answer(f"Для удаления отправьте /confirm_delete в этой теме "
                                 f"в течение {DELETE_TTL_MINUTES} мин. с того же аккаунта.")
            return
        if command == "/confirm_delete":
            owner = self.store.one("SELECT telegram_id FROM parents WHERE id=?", child["parent_id"])
            done = await self.participation.confirm_delete(message.from_user.id, staff_child=child["id"])
            if done is None:
                await message.answer("Нет действующего запроса. Сначала отправьте /delete в этой теме.")
            elif done:
                try:
                    await self.bot.send_message(owner["telegram_id"], f"Профиль «{child['name']}» удалён.")
                except TelegramAPIError:
                    pass
            else:
                await message.answer("Удаление темы ещё не подтверждено. Для новой попытки отправьте /delete и подтвердите.")
            return
        if command not in {"/grant", "/extend", "/revoke"}:
            return
        parts = payload.split()
        operation = command[1:]
        days = None
        if operation == "revoke" and len(parts) == 1:
            code = parts[0]
        elif operation != "revoke" and len(parts) == 2 and parts[1].isascii() and parts[1].isdigit() and len(parts[1]) <= 4:
            code, raw_days = parts
            days = int(raw_days)
        else:
            await message.answer("Используйте /grant код дни, /extend код дни или /revoke код.")
            return
        changed = self.access.change(operation, child["id"], code, days)
        await message.answer("Доступ обновлён." if changed else "Проверьте код программы, срок и состояние доступа.")

    async def delivery_result(self, message, child, text=None):
        result = await self.messaging.to_player(message, child, text)
        statuses = {
            Delivery.CONSENT: "Сообщение не отправлено. Родителю нужно обновить согласие.",
            Delivery.PENDING: "Сообщение не отправлено. Сначала начните участие командой /activate.",
            Delivery.PAUSED: "Сообщение не отправлено. Участие на паузе.",
            Delivery.DISCONNECTED: "Сообщение не отправлено. Аккаунт ребёнка пока не подключён.",
            Delivery.UNSUPPORTED: "Можно отправить текст, фото, видео, голосовое или видеокружок.",
            Delivery.UNAVAILABLE: "Переписка для этого профиля закрыта.",
            Delivery.REJECTED: "Telegram отклонил отправку ответа. Ответ не доставлен.",
            Delivery.UNKNOWN: "Результат отправки ответа неизвестен. Ответ мог дойти. Бот не отправит его повторно.",
            Delivery.LABEL_FAILED: "Telegram отклонил отправку отметки профиля. Ответ не отправлен.",
            Delivery.LABEL_UNKNOWN: "Отметка профиля могла дойти. Ответ не отправлен. Автоматического повтора не будет.",
        }
        if result != Delivery.SENT:
            await message.answer(statuses[result])

    async def recover_topic(self, message, thread, command, payload):
        if len(payload) > 18 or not payload.isascii() or not payload.isdecimal():
            return
        child = int(payload)
        if command == "/retry_topic":
            ready = await create_topic(self.store, self.bot, child, self.config.group)
        else:
            if not thread:
                return
            if self.store.one("SELECT 1 FROM game_topics WHERE group_id=? AND thread_id=?", self.config.group, thread):
                await message.answer("Эта тема подготовлена для игрового бота.")
                return
            try:
                ready = attach_topic(self.store, child, self.config.group, thread)
            except sqlite3.IntegrityError:
                ready = False
        if ready and command == "/attach_topic":
            await sync_topic_titles(self.store, self.bot, self.config.group)
        await message.answer("Тема привязана." if ready else "Привязка темы недоступна.")
