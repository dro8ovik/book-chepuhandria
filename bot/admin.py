import sqlite3

from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramAPIError

from .topics import attach_topic, create_topic


class Admin:
    def __init__(self, store, bot, config, messaging):
        self.store = store
        self.bot = bot
        self.config = config
        self.messaging = messaging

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

    async def handle(self, message):
        if not await self.authorized(message):
            return
        verb, _, payload = (message.text or "").partition(" ")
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
            await message.answer("Участие активировано." if updated else "Активация сейчас недоступна.")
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
        return

    async def delivery_result(self, message, child, text=None):
        if not await self.messaging.to_player(message, child, text):
            await message.answer("Доставка не подтверждена. Проверьте участие, подключение и тип сообщения.")

    async def recover_topic(self, message, thread, command, payload):
        if len(payload) > 18 or not payload.isascii() or not payload.isdecimal():
            return
        child = int(payload)
        if command == "/retry_topic":
            ready = await create_topic(self.store, self.bot, child, self.config.group)
        else:
            if not thread:
                return
            try:
                ready = attach_topic(self.store, child, self.config.group, thread)
            except sqlite3.IntegrityError:
                ready = False
        await message.answer("Тема привязана." if ready else "Привязка темы недоступна.")
