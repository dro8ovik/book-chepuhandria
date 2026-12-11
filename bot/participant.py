import secrets
import time

from aiogram.exceptions import TelegramAPIError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .invitations import Invitations
from .participation import DELETE_TTL_MINUTES, Participation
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
        self.invitations = Invitations(store)
        self.participation = Participation(store, bot)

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

    async def start(self, chat_id, payload=""):
        if payload.startswith("invite_"):
            await self.claim(chat_id, payload.removeprefix("invite_"))
            return
        if self.store.one("SELECT 1 FROM chat_bindings WHERE telegram_id=? AND mode='separate'", chat_id):
            await self.say(chat_id, "Игровой аккаунт подключён. Участие активирует администратор.")
            return
        if self.store.one("SELECT 1 FROM invitations WHERE claimant=? AND expires_at>?", chat_id, int(time.time())):
            await self.say(chat_id, "Подключение ожидает подтверждения родителя.")
            return
        parent = self.store.parent(chat_id)
        if not parent["welcomed"]:
            await self.intro(chat_id, first=True)
            self.store.write("UPDATE parents SET welcomed=1 WHERE id=?", parent["id"])
        else:
            await self.menu(chat_id)

    async def menu(self, chat_id):
        active = self.store.one(
            """SELECT c.name,c.id FROM parents p JOIN children c ON c.id=p.active_child
               WHERE p.telegram_id=?""", chat_id,
        )
        title = "Меню родителя"
        if active:
            title += f"\nАктивный профиль: {active['name']} · №{active['id']}"
        await self.say(chat_id, title, ("Мои дети", "children"),
                       ("Добавить ребёнка", "add"), ("О Чёрном Коте", "intro"))

    async def children(self, chat_id, parent):
        children = self.store.all(
            "SELECT * FROM children WHERE parent_id=? ORDER BY id", parent["id"],
        )
        labels = [(f"{row['name']} · №{row['id']}" +
                   (" (активный)" if row["id"] == parent["active_child"] else ""), f"child:{row['id']}") for row in children]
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
            nonce = secrets.token_hex(8)
            self.store.write(
                """INSERT INTO registration(parent_id,step,version,nonce) VALUES (?, 'consent', ?, ?)
                   ON CONFLICT(parent_id) DO UPDATE SET step='consent', version=excluded.version,
                   nonce=excluded.nonce, granted_at=NULL, name=NULL, age=NULL""",
                parent_id, TERMS_VERSION, nonce,
            )
            await self.say(chat_id, TERMS, ("Подтверждаю", f"consent:{nonce}"),
                           ("Отказаться", f"cancel:{nonce}"))
        elif data.startswith("cancel:"):
            self.store.write("DELETE FROM registration WHERE parent_id=? AND nonce=?", parent_id, data[7:])
            await self.menu(chat_id)
        elif data.startswith("consent:"):
            nonce = data[8:]
            changed = self.store.write(
                """UPDATE registration SET step='name', granted_at=?
                   WHERE parent_id=? AND step='consent' AND version=? AND nonce=?""",
                int(time.time()), parent_id, TERMS_VERSION, nonce,
            )
            if changed:
                await self.say(chat_id, "Как зовут ребёнка? Можно указать псевдоним.",
                               ("Отмена", f"cancel:{nonce}"))
        elif data.startswith(("mode:shared:", "mode:separate:")):
            _, mode, nonce = data.split(":", 2)
            child = self.store.register(parent_id, mode, self.config.group, nonce)
            if child is not None:
                ready = await create_topic(self.store, self.bot, child, self.config.group)
                await self.registered(chat_id, child, ready)
        else:
            await self.profile_action(chat_id, data)

    async def registered(self, chat_id, child, ready):
        status = "Тема создана." if ready else "Тема ожидает настройки администратором."
        active = self.store.one("SELECT 1 FROM parents WHERE active_child=?", child)
        name = self.store.owner(chat_id, child)["name"]
        label = f"\nАктивный профиль: {name} · №{child}" if active else ""
        await self.say(chat_id, f"Профиль создан. {status} Участие ожидает активации.{label}",
                       ("Мои дети", "children"))

        child_row = self.store.owner(chat_id, child)
        if child_row["mode"] == "separate":
            await self.invite(chat_id, child)

    async def invite(self, chat_id, child_id):
        bot_info = await self.bot.get_me()
        token = self.invitations.issue(chat_id, child_id)
        if token:
            link = f"https://t.me/{bot_info.username}?start=invite_{token}"
            await self.say(chat_id, "Передайте ссылку ребёнку, если его возраст допускает "
                           f"использование Telegram. Ссылка действует 24 часа.\n{link}")

    async def claim(self, chat_id, token):
        request = self.invitations.claim(token, chat_id)
        if not request:
            await self.say(chat_id, "Приглашение недоступно. Попросите родителя выпустить новую ссылку.")
            return
        await self.say(chat_id, "Подключение ожидает подтверждения родителя.")
        await self.approval_prompt(request["telegram_id"], request["name"], chat_id, request["request_id"])

    async def approval_prompt(self, owner, name, claimant, request_id):
        account = await self.bot.get_chat(claimant)
        identity = f"@{account.username}" if account.username else str(claimant)
        await self.say(owner, f"Аккаунт {identity} запросил подключение к профилю «{name}». "
                       "Подтвердите, если узнаёте аккаунт ребёнка.",
                       ("Подтвердить", f"approve:{request_id}"),
                       ("Отклонить", f"reject:{request_id}"))

    async def profile_action(self, chat_id, data):
        action, _, value = data.partition(":")
        if action in {"approve", "reject"}:
            account = self.invitations.decide(chat_id, value, action == "approve")
            if account:
                await self.say(chat_id, "Аккаунт подключён." if action == "approve" else "Заявка отклонена.")
                await self.say(account, "Подключение подтверждено." if action == "approve" else "Заявка отклонена.")
            else:
                await self.say(chat_id, "Заявка недоступна.")
            return
        if action == "erase":
            done = await self.participation.confirm_delete(chat_id, token=value)
            if done is None:
                status = "Подтверждение недействительно. Откройте профиль и запросите удаление заново."
            elif done:
                status = "Профиль удалён."
            else:
                status = "Участие остановлено. Удаление темы ещё не подтверждено. Запросите удаление заново."
            await self.say(chat_id, status, ("Мои дети", "children"))
            return
        if action == "keep":
            child_id = self.participation.cancel_delete(chat_id, value)
            child = self.store.owner(chat_id, child_id) if child_id is not None else None
            if child:
                await self.profile(chat_id, child)
            return
        if len(value) > 18 or not value.isascii() or not value.isdecimal():
            return
        child_id = int(value)
        child = self.store.owner(chat_id, child_id)
        if not child:
            return
        if action == "child":
            await self.profile(chat_id, child)
        elif action == "active":
            if child["mode"] == "shared" and child["status"] != "deleting":
                self.store.write("UPDATE parents SET active_child=? WHERE telegram_id=?", child_id, chat_id)
                await self.say(chat_id, f"Активный профиль: {child['name']} · №{child_id}",
                               ("Мои дети", "children"))
        elif action == "history":
            await self.say(chat_id, f"У профиля «{child['name']}» пока нет приключений.",
                           ("Назад", f"child:{child_id}"))
        elif action in {"pause", "resume"}:
            self.participation.set_pause(child_id, action == "pause")
            await self.profile(chat_id, self.store.owner(chat_id, child_id))
        elif action == "delete":
            token = self.participation.request_delete(child_id, chat_id)
            if token:
                await self.say(chat_id, f"Отозвать согласие и удалить профиль «{child['name']}» и его тему? "
                               f"Подтверждение действует {DELETE_TTL_MINUTES} мин.",
                               ("Подтвердить удаление", f"erase:{token}"),
                               ("Отмена", f"keep:{token}"))
        elif action == "invite":
            await self.invite(chat_id, child_id)
        elif action in {"shared", "separate", "disconnect"}:
            mode = "separate" if action == "disconnect" else action
            if self.invitations.set_mode(chat_id, child_id, mode):
                await self.profile(chat_id, self.store.owner(chat_id, child_id))

    async def profile(self, chat_id, child):
        ident = child["id"]
        binding = self.store.one("SELECT * FROM chat_bindings WHERE child_id=?", ident)
        buttons = []
        if child["status"] == "active":
            buttons.append(("Приостановить участие", f"pause:{ident}"))
        elif child["status"] == "paused":
            buttons.append(("Возобновить участие", f"resume:{ident}"))
        if child["status"] != "deleting":
            if child["mode"] == "shared" and binding:
                buttons.append(("Выбрать активным", f"active:{ident}"))
            if child["mode"] == "separate" and not binding:
                pending = self.invitations.pending(chat_id, ident)
                if pending:
                    await self.approval_prompt(chat_id, child["name"], pending["claimant"], pending["request_id"])
                buttons.append(("Выпустить новую ссылку", f"invite:{ident}"))
            if binding and child["mode"] == "separate":
                buttons.append(("Отключить игровой аккаунт", f"disconnect:{ident}"))
            if not binding or child["mode"] == "separate":
                buttons.append(("Участвовать через мой чат", f"shared:{ident}"))
            else:
                buttons.append(("Участвовать через отдельный аккаунт", f"separate:{ident}"))
        if child["status"] == "deleting":
            buttons.append(("Повторить удаление", f"delete:{ident}"))
        else:
            buttons.extend((("История приключений", f"history:{ident}"),
                            ("Отозвать согласие и удалить профиль", f"delete:{ident}")))
        status = {"pending": "ожидает активации", "active": "участвует",
                  "paused": "на паузе", "deleting": "удаляется"}[child["status"]]
        await self.say(chat_id, f"{child['name']} · №{ident}, {child['age']} лет · {status}",
                       *buttons, ("Мои дети", "children"))


    async def registration_message(self, message):
        draft = self.store.one(
            """SELECT r.* FROM registration r JOIN parents p ON p.id=r.parent_id
               WHERE p.telegram_id=?""", message.chat.id,
        )
        if not draft:
            return False
        chat_id = message.chat.id
        nonce = draft["nonce"]
        value = (message.text or "").strip()
        if draft["step"] == "name":
            if not value or len(value) > 64 or not value.isprintable():
                await self.say(chat_id, "Введите имя или псевдоним до 64 символов.")
            else:
                self.store.write("UPDATE registration SET step='age', name=? WHERE parent_id=?",
                                 value, draft["parent_id"])
                await self.say(chat_id, "Укажите возраст в полных годах.", ("Отмена", f"cancel:{nonce}"))
        elif draft["step"] == "age":
            if not (value.isascii() and value.isdecimal() and len(value) <= 2 and 0 <= int(value) <= 17):
                await self.say(chat_id, "Укажите целое число от 0 до 17.")
            else:
                self.store.write("UPDATE registration SET step='mode', age=? WHERE parent_id=?",
                                 int(value), draft["parent_id"])
                await self.say(chat_id, "Где ребёнок будет участвовать?",
                               ("В моём чате под присмотром", f"mode:shared:{nonce}"),
                               ("В своём Telegram, если возраст позволяет", f"mode:separate:{nonce}"),
                               ("Отмена", f"cancel:{nonce}"))
        else:
            await self.say(chat_id, "Продолжите анкету с помощью кнопок.", ("Отмена", f"cancel:{nonce}"))
        return True
