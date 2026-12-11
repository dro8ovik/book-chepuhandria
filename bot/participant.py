import time

from aiogram.exceptions import TelegramAPIError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .terms import INTRO, TERMS, TERMS_VERSION
from .topics import create_topic


def keyboard(*buttons):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=value)] for label, value in buttons
    ])


class Participant:
    def __init__(self, store, bot, config):
        self.store = store
        self.bot = bot
        self.config = config

    async def say(self, chat_id, text, *buttons):
        await self.bot.send_message(chat_id, text, reply_markup=keyboard(*buttons) if buttons else None)

    async def intro(self, chat_id, first=False):
        await self.say(chat_id, INTRO)
        if self.config.video:
            try:
                await self.bot.send_video(chat_id, self.config.video)
            except TelegramAPIError:
                await self.say(chat_id, "Мультфильм сейчас недоступен.")
        else:
            await self.say(chat_id, "Мультфильм пока недоступен.")
        await self.say(chat_id, "Открыть меню?", ("Продолжить" if first else "В меню", "menu"))

    async def start(self, chat_id):
        parent = self.store.parent(chat_id)
        if not parent["welcomed"]:
            await self.intro(chat_id, first=True)
            self.store.write("UPDATE parents SET welcomed=1 WHERE id=?", parent["id"])
        else:
            await self.menu(chat_id)

    async def menu(self, chat_id):
        await self.say(chat_id, "Меню родителя", ("Мои дети", "children"),
                       ("Добавить ребёнка", "add"), ("О Чёрном Коте", "intro"))

    async def children(self, chat_id, parent):
        children = self.store.all(
            "SELECT * FROM children WHERE parent_id=? ORDER BY id", parent["id"],
        )
        labels = [(row["name"], f"child:{row['id']}") for row in children]
        await self.say(chat_id, "Мои дети" if labels else "Профилей пока нет.",
                       *labels, ("В меню", "menu"))

    async def callback(self, chat_id, data):
        if data == "intro":
            await self.intro(chat_id)
            return
        if data == "menu":
            await self.menu(chat_id)
            return
        parent = self.store.one("SELECT * FROM parents WHERE telegram_id=?", chat_id)
        if not parent:
            return
        parent_id = parent["id"]
        if data == "children":
            await self.children(chat_id, parent)
        elif data == "add":
            self.store.write(
                """INSERT INTO registration(parent_id,step,version) VALUES (?, 'consent', ?)
                   ON CONFLICT(parent_id) DO UPDATE SET step='consent', version=excluded.version,
                   granted_at=NULL, name=NULL, age=NULL""", parent_id, TERMS_VERSION,
            )
            await self.say(chat_id, TERMS, ("Подтверждаю", f"consent:{TERMS_VERSION}"),
                           ("Отказаться", "cancel"))
        elif data == "cancel":
            self.store.write("DELETE FROM registration WHERE parent_id=?", parent_id)
            await self.menu(chat_id)
        elif data == f"consent:{TERMS_VERSION}":
            changed = self.store.write(
                """UPDATE registration SET step='name', granted_at=?
                   WHERE parent_id=? AND step='consent' AND version=?""",
                int(time.time()), parent_id, TERMS_VERSION,
            )
            if changed:
                await self.say(chat_id, "Как зовут ребёнка? Можно указать псевдоним.", ("Отмена", "cancel"))
        elif data in {"mode:shared", "mode:separate"}:
            child = self.store.register(parent_id, data.split(":")[1], self.config.group)
            if child is not None:
                ready = await create_topic(self.store, self.bot, child, self.config.group)
                await self.registered(chat_id, child, ready)
        else:
            await self.profile_action(chat_id, data)

    async def registered(self, chat_id, child, ready):
        status = "Тема создана." if ready else "Тема ожидает настройки администратором."
        await self.say(chat_id, f"Профиль создан. {status} Участие ожидает активации.",
                       ("Мои дети", "children"))

    async def profile_action(self, chat_id, data):
        return

    async def registration_message(self, message):
        draft = self.store.one(
            """SELECT r.* FROM registration r JOIN parents p ON p.id=r.parent_id
               WHERE p.telegram_id=?""", message.chat.id,
        )
        if not draft:
            return False
        chat_id = message.chat.id
        value = (message.text or "").strip()
        if draft["step"] == "name":
            if not value or len(value) > 64 or not value.isprintable():
                await self.say(chat_id, "Введите имя или псевдоним до 64 символов.")
            else:
                self.store.write("UPDATE registration SET step='age', name=? WHERE parent_id=?",
                                 value, draft["parent_id"])
                await self.say(chat_id, "Укажите возраст в полных годах.", ("Отмена", "cancel"))
        elif draft["step"] == "age":
            if not (value.isascii() and value.isdecimal() and len(value) <= 2 and 0 <= int(value) <= 17):
                await self.say(chat_id, "Укажите целое число от 0 до 17.")
            else:
                self.store.write("UPDATE registration SET step='mode', age=? WHERE parent_id=?",
                                 int(value), draft["parent_id"])
                await self.say(chat_id, "Где ребёнок будет участвовать?",
                               ("В моём чате под присмотром", "mode:shared"),
                               ("В своём Telegram, если возраст позволяет", "mode:separate"),
                               ("Отмена", "cancel"))
        else:
            await self.say(chat_id, "Продолжите анкету с помощью кнопок.", ("Отмена", "cancel"))
        return True
