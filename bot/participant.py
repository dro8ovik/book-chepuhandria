import secrets
import time

from aiogram.exceptions import TelegramAPIError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .invitations import Invitations
from .participation import DELETE_TTL_MINUTES, Participation
from .terms import INTRO, TERMS, TERMS_VERSION, has_current_consent
from .topics import create_topic
from .welcome import welcome_child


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

    async def consent_prompt(self, chat_id, accept, decline):
        await self.bot.send_message(chat_id, TERMS, parse_mode="HTML", reply_markup=keyboard(
            ("Согласен / согласна", accept), ("Не сейчас", decline),
        ))

    async def intro(self, chat_id, first=False):
        await self.say(chat_id, INTRO)
        if self.config.video:
            try:
                await self.bot.send_video(chat_id, self.config.video)
            except TelegramAPIError:
                await self.say(chat_id, "Сегодня мультфильм не открылся. Можно продолжить.")
        await self.say(chat_id, "Открыть меню?", ("Продолжить" if first else "В меню", "menu"))

    async def start(self, chat_id, payload=""):
        if payload.startswith("invite_"):
            await self.claim(chat_id, payload.removeprefix("invite_"))
            return
        if self.store.one("SELECT 1 FROM chat_bindings WHERE telegram_id=? AND mode='separate'", chat_id):
            await self.say(chat_id, "Этот аккаунт уже подключён.")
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
            title += f"\nАктивный профиль: {active['name']}"
        await self.say(chat_id, title, ("Мои дети", "children"),
                       ("Добавить ребёнка", "add"), ("О Чёрном Коте", "intro"))

    async def children(self, chat_id, parent):
        children = self.store.all(
            "SELECT * FROM children WHERE parent_id=? ORDER BY id", parent["id"],
        )
        labels = [(f"{row['name']} · {row['age']} лет" +
                   (" (активный)" if row["id"] == parent["active_child"] else ""), f"child:{row['id']}") for row in children]
        await self.say(chat_id, "Мои дети" if labels else "Профилей пока нет.",
                       *labels, ("В меню", "menu"))

    async def callback(self, chat_id, data, prompt=None):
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
            await self.consent_prompt(chat_id, f"consent:{nonce}", f"cancel:{nonce}")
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
            child = self.store.register(parent_id, mode, self.config.group, nonce, version=TERMS_VERSION)
            if child is not None:
                ready = await create_topic(self.store, self.bot, child, self.config.group)
                await self.registered(chat_id, child, ready)
        else:
            await self.profile_action(chat_id, data, prompt)

    async def registered(self, chat_id, child, ready):
        status = "" if ready else " Организаторы ещё готовят всё к началу."
        active = self.store.one("SELECT 1 FROM parents WHERE active_child=?", child)
        name = self.store.owner(chat_id, child)["name"]
        label = f"\nАктивный профиль: {name}" if active else ""
        await self.say(chat_id, f"Профиль создан. Кот напишет, когда участие начнётся.{status}{label}",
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
        if self.store.one("SELECT 1 FROM chat_bindings WHERE telegram_id=? AND mode='separate'", chat_id):
            await self.say(chat_id, "Этот аккаунт уже подключён.")
            return
        if self.store.one("SELECT 1 FROM parents WHERE telegram_id=?", chat_id):
            await self.say(chat_id, "Эта ссылка для отдельного аккаунта ребёнка. "
                           "Если ребёнок будет участвовать в вашем чате, выберите это в его профиле.")
            return
        request = self.invitations.claim(token, chat_id)
        if not request:
            pending = self.store.one(
                "SELECT 1 FROM invitations WHERE claimant=? AND expires_at>?", chat_id, int(time.time()),
            )
            if pending:
                await self.say(chat_id, "Подключение ожидает подтверждения родителя.")
                return
            await self.say(chat_id, "Приглашение недоступно. Попросите родителя выпустить новую ссылку.")
            return
        await self.say(chat_id, "Подключение ожидает подтверждения родителя.")
        await self.approval_prompt(request["telegram_id"], request["name"], chat_id, request["request_id"])

    async def approval_prompt(self, owner, name, claimant, request_id):
        account = await self.bot.get_chat(claimant)
        identity = f"@{account.username}" if account.username else account.full_name
        identity = identity or "без указанного имени"
        await self.say(owner, f"Аккаунт {identity} запросил подключение к профилю «{name}». "
                       "Подтвердите, если узнаёте аккаунт ребёнка.",
                       ("Подтвердить", f"approve:{request_id}"),
                       ("Отклонить", f"reject:{request_id}"))

    async def profile_action(self, chat_id, data, prompt=None):
        action, _, value = data.partition(":")
        if action in {"approve", "reject"}:
            account = self.invitations.decide(chat_id, value, action == "approve")
            if prompt is not None:
                try:
                    await prompt.edit_reply_markup(reply_markup=None)
                except TelegramAPIError:
                    pass
            if account:
                if action == "approve":
                    binding = self.store.one(
                        "SELECT child_id FROM chat_bindings WHERE telegram_id=? AND mode='separate'", account,
                    )
                    if binding:
                        await welcome_child(self.store, self.bot, self.config, binding["child_id"])
                await self.say(chat_id, "Аккаунт подключён." if action == "approve" else "Заявка отклонена.")
                await self.say(account, "Подключение подтверждено." if action == "approve" else "Заявка отклонена.")
            else:
                await self.say(chat_id, "Заявка недоступна.")
            return
        if action in {"renew_yes", "renew_no"}:
            with self.store.transaction() as db:
                request = db.execute(
                    """DELETE FROM consent_requests WHERE token=? AND version=? AND child_id IN
                       (SELECT c.id FROM children c JOIN parents p ON p.id=c.parent_id
                        WHERE p.telegram_id=? AND c.status<>'deleting') RETURNING child_id""",
                    (value, TERMS_VERSION, chat_id),
                ).fetchone()
                if request and action == "renew_yes":
                    db.execute(
                        """INSERT INTO consents(child_id,parent_id,version,granted_at)
                           SELECT id,parent_id,?,? FROM children WHERE id=?""",
                        (TERMS_VERSION, int(time.time()), request["child_id"]),
                    )
            if request:
                if action == "renew_yes":
                    await welcome_child(self.store, self.bot, self.config, request["child_id"])
                await self.say(chat_id, "Спасибо, согласие сохранено." if action == "renew_yes"
                               else "Хорошо, вернёмся к этому позже.", ("Мои дети", "children"))
            else:
                await self.say(chat_id, "Это предложение устарело. Откройте профиль ещё раз.")
            return
        if action == "erase":
            done = await self.participation.confirm_delete(chat_id, token=value)
            if done is None:
                status = "Подтверждение недействительно. Откройте профиль и запросите удаление заново."
            elif done:
                status = "Профиль удалён."
            else:
                status = "Участие остановлено. Пока не удалось завершить удаление. Попробуйте ещё раз из карточки ребёнка."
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
                await self.say(chat_id, f"Активный профиль: {child['name']}",
                               ("Мои дети", "children"))
        elif action == "renew":
            if child["status"] == "deleting" or has_current_consent(self.store, child_id):
                return
            token = secrets.token_hex(16)
            self.store.write("INSERT OR REPLACE INTO consent_requests VALUES (?,?,?)", child_id, token, TERMS_VERSION)
            await self.consent_prompt(chat_id, f"renew_yes:{token}", f"renew_no:{token}")
        elif action == "history":
            await self.say(chat_id, f"У профиля «{child['name']}» пока нет приключений.",
                           ("Назад", f"child:{child_id}"))
        elif action in {"pause", "resume"}:
            self.participation.set_pause(child_id, action == "pause")
            if action == "resume":
                await welcome_child(self.store, self.bot, self.config, child_id)
            await self.profile(chat_id, self.store.owner(chat_id, child_id))
        elif action == "delete":
            token = self.participation.request_delete(child_id, chat_id)
            if token:
                await self.say(chat_id, f"Удалить профиль «{child['name']}» и его тему? "
                               f"Подтверждение действует {DELETE_TTL_MINUTES} мин.",
                               ("Подтвердить удаление", f"erase:{token}"),
                               ("Отмена", f"keep:{token}"))
        elif action == "invite":
            await self.invite(chat_id, child_id)
        elif action in {"shared", "separate", "disconnect"}:
            mode = "separate" if action == "disconnect" else action
            if self.invitations.set_mode(chat_id, child_id, mode):
                if mode == "shared":
                    await welcome_child(self.store, self.bot, self.config, child_id)
                await self.profile(chat_id, self.store.owner(chat_id, child_id))

    async def profile(self, chat_id, child):
        ident = child["id"]
        binding = self.store.one("SELECT * FROM chat_bindings WHERE child_id=?", ident)
        buttons = []
        if child["status"] == "active":
            buttons.append(("На паузу", f"pause:{ident}"))
        elif child["status"] == "paused":
            buttons.append(("Продолжить участие", f"resume:{ident}"))
        if child["status"] != "deleting":
            if not has_current_consent(self.store, ident):
                buttons.append(("Обновить согласие", f"renew:{ident}"))
            if child["mode"] == "shared" and binding:
                buttons.append(("Выбрать активным", f"active:{ident}"))
            if child["mode"] == "separate" and not binding:
                pending = self.invitations.pending(chat_id, ident)
                if pending:
                    await self.approval_prompt(chat_id, child["name"], pending["claimant"], pending["request_id"])
                buttons.append(("Новая ссылка", f"invite:{ident}"))
            if binding and child["mode"] == "separate":
                buttons.append(("Отключить аккаунт", f"disconnect:{ident}"))
            if not binding or child["mode"] == "separate":
                buttons.append(("В чате родителя", f"shared:{ident}"))
            else:
                buttons.append(("В отдельном аккаунте", f"separate:{ident}"))
        if child["status"] == "deleting":
            buttons.append(("Повторить удаление", f"delete:{ident}"))
        else:
            buttons.extend((("История приключений", f"history:{ident}"),
                            ("Удалить профиль", f"delete:{ident}")))
        status = {"pending": "ждёт начала", "active": "участвует",
                  "paused": "на паузе", "deleting": "удаляется"}[child["status"]]
        details = f"{child['name']}, {child['age']} лет · {status}"
        if child["status"] != "deleting":
            details += "\nОтдельный аккаунт подходит, если возраст ребёнка позволяет пользоваться Telegram."
        await self.say(chat_id, details,
                       *buttons, ("Мои дети", "children"))


    async def registration_message(self, message):
        draft = self.store.one(
            """SELECT r.* FROM registration r JOIN parents p ON p.id=r.parent_id
               WHERE p.telegram_id=?""", message.chat.id,
        )
        if not draft:
            return False
        if draft["version"] != TERMS_VERSION:
            await self.say(message.chat.id, "Условия изменились. Начните анкету заново.",
                           ("Добавить ребёнка", "add"))
            return True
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
                await self.say(chat_id, "Напишите возраст в полных годах, от 0 до 17.")
            else:
                self.store.write("UPDATE registration SET step='mode', age=? WHERE parent_id=?",
                                 int(value), draft["parent_id"])
                await self.say(chat_id, "Где ребёнок будет участвовать? Выберите свой чат для участия под присмотром. "
                               "Отдельный аккаунт подходит, если возраст ребёнка позволяет пользоваться Telegram.",
                               ("В чате родителя", f"mode:shared:{nonce}"),
                               ("В отдельном аккаунте", f"mode:separate:{nonce}"),
                               ("Отмена", f"cancel:{nonce}"))
        else:
            await self.say(chat_id, "Продолжите анкету с помощью кнопок.", ("Отмена", f"cancel:{nonce}"))
        return True
