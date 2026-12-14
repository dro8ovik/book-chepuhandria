import logging
import secrets
import time

from aiogram.exceptions import TelegramAPIError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .adventure_ui import AdventureMenu
from .commerce_ui import Shop
from .invitations import Invitations
from .messaging import REJECTED
from .enrollment import child_labels
from .participation import DELETE_TTL_MINUTES, Participation
from .terms import ADULT_TERMS, ADULT_TERMS_VERSION, HOSTS_INTRO, TERMS, TERMS_VERSION, has_current_consent
from .topics import create_topic, sync_topic_titles
from .welcome import welcome_child


navigation = logging.getLogger("chepuhandria.navigation")


def keyboard(*buttons):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=value)] for label, value in buttons
    ])


class Participant:
    def __init__(self, store, bot, config, game_bot=None):
        self.store = store
        self.bot = bot
        self.config = config
        self.invitations = Invitations(store)
        self.participation = Participation(store, bot)
        self.adventures = AdventureMenu(self, game_bot)
        self.shop = Shop(self)

    async def say(self, chat_id, text, *buttons):
        return await self.bot.send_message(chat_id, text, reply_markup=keyboard(*buttons) if buttons else None)

    async def screen(self, chat_id, text, *buttons, prompt=None, parse_mode=None):
        if prompt is not None and prompt.text != text:
            try:
                return await prompt.edit_text(text, reply_markup=keyboard(*buttons) if buttons else None, parse_mode=parse_mode)
            except TelegramAPIError:
                await self.clear_buttons(prompt)
        elif prompt is not None and await self.replace_buttons(prompt, *buttons):
            return prompt
        if parse_mode:
            return await self.bot.send_message(chat_id, text, reply_markup=keyboard(*buttons), parse_mode=parse_mode)
        return await self.say(chat_id, text, *buttons)

    @staticmethod
    async def replace_buttons(prompt, *buttons):
        try:
            await prompt.edit_reply_markup(reply_markup=keyboard(*buttons) if buttons else None)
        except TelegramAPIError as error:
            if "message is not modified" not in error.message.casefold():
                return False
        return True

    async def clear_buttons(self, prompt):
        if prompt is not None:
            await self.replace_buttons(prompt)

    @staticmethod
    def main_buttons():
        return [("Выбрать приключение", "ad:catalog:0"), ("Мои приключения", "ad:mine:0"),
                ("Моя семья", "children")]

    async def consent_prompt(self, chat_id, accept, decline, *, adult=False):
        await self.bot.send_message(chat_id, ADULT_TERMS if adult else TERMS, parse_mode="HTML",
                                    reply_markup=keyboard(("Согласен / согласна", accept), ("Не сейчас", decline)))

    async def intro(self, chat_id, first=False):
        navigation.info("parent.welcome.render")
        buttons = self.main_buttons()
        if self.config.hosts_photo:
            try:
                await self.bot.send_photo(chat_id, self.config.hosts_photo, caption=HOSTS_INTRO,
                                          reply_markup=keyboard(*buttons))
                return
            except REJECTED:
                pass
            except TelegramAPIError:
                return
        await self.say(chat_id, HOSTS_INTRO, *buttons)

    async def start(self, chat_id, payload=""):
        if not payload and self.store.one("SELECT 1 FROM parents WHERE telegram_id=? AND welcomed=1", chat_id):
            navigation.info("parent.start.returning")
            await self.open_menu(chat_id)
            return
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
            await self.open_menu(chat_id)

    async def open_menu(self, chat_id, prompt=None):
        navigation.info("parent.menu.transition")
        self.adventures.close_input(chat_id)
        self.store.write(
            """UPDATE adventure_wizards SET nonce=?,delete_pending=0 WHERE run_id IN
               (SELECT r.id FROM adventure_runs r JOIN parents p ON p.id=r.parent_id WHERE p.telegram_id=?)""",
            secrets.token_hex(6), chat_id,
        )
        self.store.write(
            """INSERT OR IGNORE INTO paused_registrations
               SELECT r.parent_id FROM registration r JOIN parents p ON p.id=r.parent_id WHERE p.telegram_id=?""", chat_id,
        )
        selection = self.adventures.wizard.state.selection(chat_id)
        if selection:
            # Keep the selection and its return link, invalidate buttons from the previous screen.
            self.adventures.wizard.state.refresh_selection(chat_id)
            self.store.write("UPDATE registration_returns SET pick_nonce=? WHERE chat_id=?",
                             self.adventures.wizard.state.selection(chat_id)["nonce"], chat_id)
        await self.adventures.retire_screen(chat_id, replacing=prompt.message_id if prompt else None)
        await self.menu(chat_id, prompt)

    async def menu(self, chat_id, prompt=None):
        screen = await self.screen(chat_id, "С чего начнём?", *self.main_buttons(), prompt=prompt)
        await self.adventures.focus(chat_id, screen)
        navigation.info("parent.menu.rendered")

    async def children(self, chat_id, parent, prompt=None):
        children = self.store.all(
            "SELECT * FROM children WHERE parent_id=? ORDER BY id", parent["id"],
        )
        names = child_labels(children)
        labels = [(names[row["id"]] +
                   (" (активный)" if row["id"] == parent["active_child"] else ""), f"child:{row['id']}") for row in children]
        await self.screen(chat_id, "Моя семья" if labels else "Здесь появятся профили участников.",
                          *labels, ("Добавить ребёнка", "add"), ("Я хочу участвовать", "shop:register:0:self"),
                          ("В меню", "menu"), prompt=prompt)

    async def callback(self, chat_id, data, prompt=None):
        if data == "intro":
            await self.intro(chat_id)
            return
        if data == "menu":
            await self.open_menu(chat_id, prompt)
            return
        parent = self.store.one("SELECT * FROM parents WHERE telegram_id=?", chat_id)
        if not parent:
            return
        parent_id = parent["id"]
        action = data.split(":")
        if action[0] in ("ad", "wiz", "wizq") and len(action) > 1:
            editing = action[0] != "ad" or action[1] not in (
                "catalog", "card", "mine", "history", "gifts", "run", "pick", "yes", "no",
            )
            recent = self.store.one("SELECT message_id FROM parent_screens WHERE chat_id=?", chat_id)
            if editing and prompt and recent and recent[0] != prompt.message_id:
                await self.clear_buttons(prompt)
                await self.say(chat_id, "Этот шаг уже изменился. Откройте текущее оформление.", ("Мои приключения", "ad:mine:0"))
                return
            if action[0] == "ad" and action[1] in ("catalog", "card", "mine", "history", "gifts", "run", "pick"):
                self.adventures.close_input(chat_id)
                self.store.write("INSERT OR IGNORE INTO paused_registrations SELECT parent_id FROM registration WHERE parent_id=?", parent_id)
        if (data.partition(":")[0] in ("consent", "rename", "mode", "cancel") and
                self.store.one("SELECT 1 FROM paused_registrations WHERE parent_id=?", parent_id)):
            await self.say(chat_id, "Регистрация на паузе. Откройте «Моя семья», чтобы продолжить.",
                           ("Моя семья", "children"))
            return
        if data.startswith("shop:"):
            if len(action) > 1 and action[1] in ("read", "right_read", "save_read") and prompt:
                recent = self.store.one("SELECT message_id FROM parent_screens WHERE chat_id=?", chat_id)
                if not recent or recent["message_id"] != prompt.message_id:
                    await self.clear_buttons(prompt)
                    await self.say(chat_id, "Эта карточка уже закрыта. Откройте приключение ещё раз.")
                    return
            self.adventures.close_input(chat_id)
            await self.shop.callback(chat_id, data, prompt)
        elif data.startswith("wiz:"):
            await self.adventures.wizard.callback(chat_id, data, prompt)
        elif data.startswith("wizq:") and prompt is not None:
            row = self.store.one("SELECT * FROM parent_prompts WHERE chat_id=? AND message_id=? AND action IN ('choice','answer')",
                                 chat_id, prompt.message_id)
            if row:
                await self.adventures.wizard.answer(chat_id, row, data[5:], prompt)
        elif data.startswith("ad:"):
            await self.adventures.callback(chat_id, data, prompt)
        elif data == "children":
            await self.children(chat_id, parent, prompt)
        elif data == "add":
            self.adventures.close_input(chat_id)
            await self.adventures.retire_screen(chat_id)
            paused = self.store.one(
                """SELECT r.* FROM registration r JOIN paused_registrations a ON a.parent_id=r.parent_id
                   WHERE r.parent_id=? AND r.version IN (?,?)""", parent_id, TERMS_VERSION, ADULT_TERMS_VERSION,
            )
            self.store.write("DELETE FROM paused_registrations WHERE parent_id=?", parent_id)
            if paused:
                await self.registration_step(chat_id, paused)
                return
            nonce = secrets.token_hex(8)
            self.store.write("DELETE FROM purchase_registration WHERE parent_id=?", parent_id)
            self.store.write(
                """INSERT INTO registration(parent_id,step,version,nonce) VALUES (?, 'consent', ?, ?)
                   ON CONFLICT(parent_id) DO UPDATE SET step='consent', version=excluded.version,
                   nonce=excluded.nonce, granted_at=NULL, name=NULL, age=NULL""",
                parent_id, TERMS_VERSION, nonce,
            )
            await self.consent_prompt(chat_id, f"consent:{nonce}", f"cancel:{nonce}")
        elif data.startswith("cancel:"):
            pending = self.store.one("SELECT right_id FROM purchase_registration WHERE parent_id=?", parent_id)
            changed = self.store.write("DELETE FROM registration WHERE parent_id=? AND nonce=?", parent_id, data[7:])
            if changed and pending and pending["right_id"]:
                await self.shop.choose(chat_id, pending["right_id"])
            elif not await self.return_to_enrollment(chat_id):
                await self.menu(chat_id)
        elif data.startswith("rename:"):
            changed = self.store.write("UPDATE registration SET step='name' WHERE parent_id=? AND nonce=? AND step='mode'",
                                       parent_id, data[7:])
            if changed:
                await self.clear_buttons(prompt)
                await self.say(chat_id, "Какое имя или псевдоним показать в меню?")
        elif data.startswith("consent:"):
            nonce = data[8:]
            draft = self.store.one("SELECT * FROM registration WHERE parent_id=? AND nonce=?", parent_id, nonce)
            if draft and draft["version"] in (TERMS_VERSION, ADULT_TERMS_VERSION) and self.store.write(
                """UPDATE registration SET step='name',granted_at=?
                   WHERE parent_id=? AND step='consent' AND nonce=?""", int(time.time()), parent_id, nonce,
            ):
                await self.clear_buttons(prompt)
                await self.registration_step(chat_id, self.store.one("SELECT * FROM registration WHERE parent_id=?", parent_id))
        elif data.startswith(("mode:shared:", "mode:separate:")):
            _, mode, nonce = data.split(":", 2)
            if not self.store.one("SELECT 1 FROM paused_registrations WHERE parent_id=?", parent_id):
                await self.save_registration(chat_id, parent_id, nonce, mode, prompt)
        else:
            await self.profile_action(chat_id, data, prompt)

    async def save_registration(self, chat, parent_id, nonce, mode, prompt=None):
        pending = self.store.one("SELECT * FROM purchase_registration WHERE parent_id=?", parent_id)
        if pending and pending["right_id"]:
            right = self.shop.service.right(chat, pending["right_id"])
            if not right or right["state"] != "valid" or right["assigned_at"] is not None:
                await self.say(chat, "Оформление сейчас недоступно. Если нужна помощь, напишите нам через /paysupport.")
                return
        legacy = not self.config.game_token and not pending
        version = ADULT_TERMS_VERSION if pending and pending["role"] == "self" else TERMS_VERSION
        child = self.store.register(parent_id, mode, self.config.group, nonce, version=version, legacy=legacy)
        if child is None:
            return
        await self.clear_buttons(prompt)
        if pending and pending["right_id"]:
            await self.shop.assign(chat, pending["right_id"], child)
            return
        ready = await create_topic(self.store, self.bot, child, self.config.group) if legacy else False
        if await self.return_to_enrollment(chat):
            return
        if legacy:
            await self.registered(chat, child, ready)
        else:
            await self.say(chat, "Профиль готов. Теперь можно выбрать приключение.",
                           ("Все приключения", "ad:catalog:0"), ("Моя семья", "children"))

    async def registration_step(self, chat, draft):
        nonce = draft["nonce"]
        if draft["step"] == "consent":
            await self.consent_prompt(chat, f"consent:{nonce}", f"cancel:{nonce}", adult=draft["version"] == ADULT_TERMS_VERSION)
        elif draft["step"] == "name":
            await self.say(chat, "Как зовут участника? Можно указать псевдоним.", ("Отмена", f"cancel:{nonce}"))
        elif draft["step"] == "age":
            await self.say(chat, "Укажите возраст в полных годах.", ("Отмена", f"cancel:{nonce}"))
        elif self.config.game_token:
            await self.say(chat, "У вас уже есть профиль с таким именем и возрастом. Можно указать другой псевдоним.",
                           ("Оставить как есть", f"mode:shared:{nonce}"),
                           ("Изменить имя", f"rename:{nonce}"), ("Отмена", f"cancel:{nonce}"))
        else:
            await self.say(chat, "Где ребёнок будет участвовать?",
                           ("В чате родителя", f"mode:shared:{nonce}"),
                           ("В отдельном аккаунте", f"mode:separate:{nonce}"), ("Отмена", f"cancel:{nonce}"))

    async def return_to_enrollment(self, chat_id):
        with self.store.transaction() as db:
            result = db.execute("DELETE FROM registration_returns WHERE chat_id=? RETURNING pick_nonce", (chat_id,)).fetchone()
        pick = self.adventures.wizard.state.selection(chat_id)
        if result and pick and pick["nonce"] == result[0]:
            await self.adventures.wizard.selection(chat_id)
            return True
        return False

    async def registered(self, chat_id, child, ready):
        status = "" if ready else " Организаторы ещё готовят всё к началу."
        active = self.store.one("SELECT 1 FROM parents WHERE active_child=?", child)
        name = self.store.owner(chat_id, child)["name"]
        label = f"\nАктивный профиль: {name}" if active else ""
        await self.say(chat_id, f"Профиль создан. Кот напишет, когда участие начнётся.{status}{label}",
                       ("Моя семья", "children"))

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
                           "Если ребёнок будет участвовать в Вашем чате, выберите это в его профиле.")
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
                await self.say(chat_id, "Эта просьба о подключении уже закрыта.")
            return
        if action in {"renew_yes", "renew_no"}:
            with self.store.transaction() as db:
                request = db.execute(
                    """DELETE FROM consent_requests WHERE token=? AND child_id IN
                       (SELECT c.id FROM children c JOIN parents p ON p.id=c.parent_id
                        WHERE p.telegram_id=? AND c.status<>'deleting'
                        AND consent_requests.version=CASE WHEN c.age>=18 THEN ? ELSE ? END)
                       RETURNING child_id,version""", (value, chat_id, ADULT_TERMS_VERSION, TERMS_VERSION),
                ).fetchone()
                if request and action == "renew_yes":
                    db.execute(
                        """INSERT INTO consents(child_id,parent_id,version,granted_at)
                           SELECT id,parent_id,?,? FROM children WHERE id=?""",
                        (request["version"], int(time.time()), request["child_id"]),
                    )
            if request:
                if action == "renew_yes":
                    await welcome_child(self.store, self.bot, self.config, request["child_id"])
                await self.say(chat_id, "Спасибо, согласие сохранено." if action == "renew_yes"
                               else "Хорошо, вернёмся к этому позже.", ("Моя семья", "children"))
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
            await self.clear_buttons(prompt)
            await self.say(chat_id, status, ("Моя семья", "children"))
            if done:
                parent = self.store.one("SELECT * FROM parents WHERE telegram_id=?", chat_id)
                await self.children(chat_id, parent)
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
            await self.profile(chat_id, child, prompt)
        elif action == "connections":
            await self.profile(chat_id, child, prompt, settings=True)
        elif action == "edit":
            await self.screen(chat_id, f"Редактировать профиль · {self.display_child(chat_id, child)}",
                              ("Изменить имя", f"edit_name:{child_id}"), ("Изменить возраст", f"edit_age:{child_id}"),
                              ("Назад", f"child:{child_id}"), prompt=prompt)
        elif action in ("edit_name", "edit_age") and child["status"] != "deleting":
            await self.clear_buttons(prompt)
            field = "name" if action == "edit_name" else "age"
            label = "новое имя или псевдоним" if field == "name" else "возраст в полных годах"
            self.store.write(
                """UPDATE parent_prompts SET child_id=NULL,action='closed',item=''
                   WHERE chat_id=? AND child_id=? AND action='edit' AND item=?""",
                chat_id, child_id, field,
            )
            await self.adventures.ask(chat_id, f"Напишите {label} в ответ на это сообщение.", "edit",
                                      child=child_id, item=field)
        elif action == "active":
            if child["mode"] == "shared" and child["status"] != "deleting":
                self.store.write("UPDATE parents SET active_child=? WHERE telegram_id=?", child_id, chat_id)
                await self.say(chat_id, f"Активный профиль: {child['name']}",
                               ("Моя семья", "children"))
        elif action == "renew":
            if child["status"] == "deleting" or has_current_consent(self.store, child_id):
                return
            token = secrets.token_hex(16)
            adult = child["age"] >= 18
            version = ADULT_TERMS_VERSION if adult else TERMS_VERSION
            self.store.write("INSERT OR REPLACE INTO consent_requests VALUES (?,?,?)", child_id, token, version)
            await self.consent_prompt(chat_id, f"renew_yes:{token}", f"renew_no:{token}", adult=adult)
        elif action == "history":
            await self.adventures.list_runs(chat_id, True, child_id, prompt)
        elif action in {"pause", "resume"}:
            self.participation.set_pause(child_id, action == "pause")
            if action == "resume":
                await welcome_child(self.store, self.bot, self.config, child_id)
            await self.profile(chat_id, self.store.owner(chat_id, child_id))
        elif action == "delete":
            token = self.participation.request_delete(child_id, chat_id)
            if token:
                await self.say(chat_id, f"Отозвать согласие и удалить профиль «{self.display_child(chat_id, child)}»? Личная тема будет удалена. "
                               "Общая семейная история может сохраниться, если сообщения нельзя разделить. "
                               "Копии в чатах Telegram могут остаться. "
                               f"Подтверждение действует {DELETE_TTL_MINUTES} мин.",
                               ("Подтвердить удаление", f"erase:{token}"),
                               ("Отмена", f"keep:{token}"))
        elif action == "invite" and self.has_legacy_topic(child_id):
            await self.invite(chat_id, child_id)
        elif action in {"shared", "separate", "disconnect"} and self.has_legacy_topic(child_id):
            mode = "separate" if action == "disconnect" else action
            if self.invitations.set_mode(chat_id, child_id, mode):
                if mode == "shared":
                    await welcome_child(self.store, self.bot, self.config, child_id)
                await self.say(chat_id, "Способ подключения обновлён. Прежняя ссылка отключена.")
                await self.profile(chat_id, self.store.owner(chat_id, child_id), prompt)

    def has_legacy_topic(self, child_id):
        return self.store.one("SELECT 1 FROM admin_topics WHERE child_id=?", child_id) is not None

    async def edit_profile(self, chat_id, child_id, field, value):
        child = self.store.owner(chat_id, child_id)
        if not child or child["status"] == "deleting":
            await self.say(chat_id, "Этот профиль больше недоступен.")
            return False
        if field == "name" and value and len(value) <= 64 and value.isprintable():
            self.store.write("UPDATE children SET name=? WHERE id=?", value, child_id)
        elif field == "age" and value.isascii() and value.isdecimal() and len(value) <= 3:
            if (int(value) >= 18) != (child["age"] >= 18):
                await self.say(chat_id, "При переходе к участию взрослого нужно отдельное согласие. Напишите организаторам.")
                return False
            self.store.write("UPDATE children SET age=? WHERE id=?", int(value), child_id)
        else:
            await self.say(chat_id, "Укажите имя до 64 символов или возраст в полных годах.")
            return False
        if self.has_legacy_topic(child_id):
            await sync_topic_titles(self.store, self.bot, self.config.group)
        return True

    def display_child(self, chat_id, child):
        rows = self.adventures.wizard.labels(chat_id)[1]
        return rows.get(child["id"], f"{child['name']}, {child['age']} лет")

    async def profile(self, chat_id, child, prompt=None, *, settings=False):
        ident = child["id"]
        if not settings and child["status"] != "deleting":
            await self.screen(chat_id, self.display_child(chat_id, child),
                              ("Приключения ребёнка", f"ad:mine:{ident}"),
                              ("История приключений", f"history:{ident}"),
                              ("Настройки подключения", f"connections:{ident}"),
                              ("Редактировать профиль", f"edit:{ident}"),
                              ("Удалить профиль", f"delete:{ident}"), ("Моя семья", "children"), prompt=prompt)
            return
        binding = self.store.one("SELECT * FROM chat_bindings WHERE child_id=?", ident)
        buttons = []
        legacy = self.has_legacy_topic(ident)
        if child["status"] == "active" and legacy:
            buttons.append(("На паузу", f"pause:{ident}"))
        elif child["status"] == "paused" and legacy:
            buttons.append(("Продолжить участие", f"resume:{ident}"))
        if child["status"] != "deleting":
            if not has_current_consent(self.store, ident):
                buttons.append(("Обновить согласие", f"renew:{ident}"))
            if child["mode"] == "shared" and binding:
                buttons.append(("Выбрать активным", f"active:{ident}"))
            if legacy and child["mode"] == "separate" and not binding:
                pending = self.invitations.pending(chat_id, ident)
                if pending:
                    await self.approval_prompt(chat_id, child["name"], pending["claimant"], pending["request_id"])
                buttons.append(("Получить ссылку", f"invite:{ident}"))
            if binding and child["mode"] == "separate":
                buttons.append(("Отключить аккаунт", f"disconnect:{ident}"))
            if legacy and (not binding or child["mode"] == "separate"):
                buttons.append(("В чате родителя", f"shared:{ident}"))
            elif legacy:
                buttons.append(("В отдельном аккаунте", f"separate:{ident}"))
        if child["status"] == "deleting":
            buttons.append(("Повторить удаление", f"delete:{ident}"))
        connection = ("чат родителя" if child["mode"] == "shared" else "отдельный аккаунт") if binding else "не подключён"
        details = f"Настройки подключения · {self.display_child(chat_id, child)}"
        if legacy:
            details += f"\nЧат для переписки: {connection}"
        if child["status"] == "deleting":
            details = "Удаление профиля ещё не завершено."
        elif legacy:
            details += "\nОтдельный аккаунт подходит, если возраст ребёнка позволяет пользоваться Telegram."
        if child["status"] != "deleting":
            buttons.append(("Отозвать согласие", f"delete:{ident}"))
        buttons.append(("Назад к профилю", f"child:{ident}"))
        await self.screen(chat_id, details, *buttons, ("Моя семья", "children"), prompt=prompt)


    async def registration_message(self, message):
        draft = self.store.one(
            """SELECT r.* FROM registration r JOIN parents p ON p.id=r.parent_id
               WHERE p.telegram_id=? AND NOT EXISTS (SELECT 1 FROM paused_registrations a WHERE a.parent_id=r.parent_id)""", message.chat.id,
        )
        if not draft:
            return False
        if draft["version"] not in (TERMS_VERSION, ADULT_TERMS_VERSION):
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
            if not (value.isascii() and value.isdecimal() and len(value) <= 3 and int(value) <= 999):
                await self.say(chat_id, "Напишите возраст в полных годах цифрами.")
            else:
                adult = draft["version"] == ADULT_TERMS_VERSION
                if (int(value) >= 18) != adult:
                    await self.say(chat_id, "В этом разделе можно оформить участие взрослого только для себя."
                                   if not adult else "Для участника младше 18 лет согласие даёт родитель или законный представитель.")
                    return True
                self.store.write("UPDATE registration SET step='mode', age=? WHERE parent_id=?",
                                 int(value), draft["parent_id"])
                duplicate = any(
                    row["name"].strip().casefold() == draft["name"].strip().casefold()
                    for row in self.store.all("SELECT name FROM children WHERE parent_id=? AND age=?",
                                              draft["parent_id"], int(value))
                )
                warning = ("У вас уже есть профиль с таким именем и возрастом. Можно выбрать отличительное "
                           "имя или псевдоним, чтобы проще различать детей.\n\n") if duplicate else ""
                edit = (("Изменить имя", f"rename:{nonce}"),) if duplicate else ()
                if self.config.game_token or self.store.one(
                    "SELECT 1 FROM purchase_registration WHERE parent_id=?", draft["parent_id"],
                ):
                    if duplicate:
                        await self.registration_step(chat_id, self.store.one(
                            "SELECT * FROM registration WHERE parent_id=?", draft["parent_id"],
                        ))
                    else:
                        await self.save_registration(chat_id, draft["parent_id"], nonce, "shared")
                    return True
                await self.say(chat_id, warning + "Где ребёнок будет участвовать? Выберите свой чат для участия под присмотром. "
                               "Отдельный аккаунт подходит, если возраст ребёнка позволяет пользоваться Telegram.",
                               ("В чате родителя", f"mode:shared:{nonce}"),
                               ("В отдельном аккаунте", f"mode:separate:{nonce}"),
                               *edit, ("Отмена", f"cancel:{nonce}"))
        else:
            await self.say(chat_id, "Продолжите анкету с помощью кнопок.", ("Отмена", f"cancel:{nonce}"))
        return True
