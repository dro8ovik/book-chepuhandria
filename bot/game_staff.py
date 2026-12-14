from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramAPIError

from .messaging import REJECTED

GAME_TOPIC_NOTICE = (
    "🐈‍⬛ Внимание! Всё, что вы пишете в этой теме, получает участник приключения. "
    "Для обсуждений между организаторами используйте внутренние темы штаба"
)


class GameStaff:
    def __init__(self, store, bot, config):
        self.store = store
        self.bot = bot
        self.config = config

    async def prepare_topic(self, message):
        user = message.from_user
        thread = message.message_thread_id
        if (message.chat.id != self.config.group or not message.is_topic_message
                or thread is None or thread <= 1 or message.sender_chat or not user
                or user.is_bot or user.id not in self.config.admins):
            return
        group = message.chat.id
        try:
            member = await self.bot.get_chat_member(group, user.id)
        except TelegramAPIError:
            await message.answer("Не удалось проверить права организатора.")
            return
        if member.status not in {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR}:
            return
        if self.store.one("SELECT 1 FROM admin_topics WHERE group_id=? AND thread_id=?", group, thread):
            await message.answer("Эта тема уже используется для прежней переписки.")
            return
        status = await self.ensure_notice(group, thread, message.reply_to_message)
        await message.answer(status)

    async def ensure_notice(self, group, thread, reply):
        created = self.store.write(
            "INSERT OR IGNORE INTO game_topics VALUES (?,?,?,'posting',NULL)", group, thread, self.bot.id,
        )
        row = self.store.one("SELECT * FROM game_topics WHERE group_id=? AND thread_id=?", group, thread)
        if row["bot_id"] != self.bot.id:
            return "Тема закреплена за другим ботом."
        if row["notice_state"] == "pinned":
            return "Предупреждение уже закреплено. Пересылка на этом этапе выключена."
        if created:
            try:
                notice = await self.bot.send_message(group, GAME_TOPIC_NOTICE, message_thread_id=thread)
            except REJECTED:
                self.store.write("DELETE FROM game_topics WHERE group_id=? AND thread_id=?", group, thread)
                return "Telegram отклонил отправку предупреждения. Проверьте права и повторите команду."
            except TelegramAPIError:
                return ("Неясно, дошло ли предупреждение. Если оно появилось, ответьте на него "
                        "командой /prepare_game_topic.")
            notice_id = notice.message_id
        elif row["notice_state"] == "sent":
            notice_id = row["notice_message_id"]
        elif (reply and reply.from_user and reply.from_user.id == self.bot.id
              and reply.message_thread_id == thread and reply.text == GAME_TOPIC_NOTICE):
            notice_id = reply.message_id
        else:
            return ("Результат отправки предупреждения неизвестен. Если оно есть в теме, "
                    "ответьте на него командой /prepare_game_topic.")
        self.store.write(
            "UPDATE game_topics SET notice_state='sent', notice_message_id=? WHERE group_id=? AND thread_id=?",
            notice_id, group, thread,
        )
        try:
            await self.bot.pin_chat_message(group, notice_id, disable_notification=True)
        except TelegramAPIError:
            return "Закрепление не подтверждено. Повторите команду, чтобы закрепить то же сообщение."
        self.store.write(
            "UPDATE game_topics SET notice_state='pinned' WHERE group_id=? AND thread_id=?", group, thread,
        )
        return "Предупреждение закреплено. Пересылка на этом этапе выключена."
