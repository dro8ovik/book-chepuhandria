import json
import logging
from datetime import UTC, date, datetime
from urllib.parse import urlencode

from aiogram.exceptions import TelegramAPIError
from aiogram.types import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup

from .adventures import Adventures, text_field
from .wizard_ui import WizardMenu
from .terms import INTRO
from .messaging import REJECTED

navigation = logging.getLogger("chepuhandria.navigation")


STATUSES = {
    "draft": "оформляется", "ready": "оформлено, ждёт начала", "paused": "на паузе",
    "completed": "завершено", "cancelled": "прекращено",
}


class AdventureMenu:
    def __init__(self, ui, game_bot):
        self.ui = ui
        self.store = ui.store
        self.bot = ui.bot
        self.game_bot = game_bot
        self.service = Adventures(self.store)
        self.wizard = WizardMenu(self)

    async def show(self, chat, text, buttons, prompt=None):
        screen = await self.ui.screen(chat, text, *buttons, prompt=prompt)
        await self.focus(chat, screen)
        return screen

    def close_input(self, chat, *, choices=True):
        self.store.write(
            """UPDATE parent_prompts SET action='closed',item='',run_id=NULL,child_id=NULL
               WHERE chat_id=? AND action<>'closed' AND (? OR action<>'choice')""", chat, choices,
        )

    async def retire_screen(self, chat, replacing=None):
        previous = self.store.one("SELECT message_id FROM parent_screens WHERE chat_id=?", chat)
        if previous and previous["message_id"] != replacing:
            self.store.write("DELETE FROM parent_screens WHERE chat_id=?", chat)
            try:
                await self.bot.edit_message_reply_markup(chat_id=chat, message_id=previous["message_id"], reply_markup=None)
            except TelegramAPIError:
                pass

    async def focus(self, chat, message):
        message_id = getattr(message, "message_id", None)
        if type(message_id) is int:
            await self.retire_screen(chat, replacing=message_id)
            self.store.write("INSERT OR REPLACE INTO parent_screens VALUES (?,?)", chat, message_id)

    async def ask(self, chat, text, action, *, run=None, child=None, item="", buttons=None):
        self.close_input(chat, choices=False)
        await self.retire_screen(chat)
        msg = await self.bot.send_message(chat, text, reply_markup=buttons or ForceReply())
        self.store.write("INSERT INTO parent_prompts VALUES (?,?,?,?,?,?)",
                         chat, msg.message_id, child, run, action, item)
        if buttons:
            await self.focus(chat, msg)
        return msg

    async def reply(self, message):
        chat = message.chat.id
        previous = message.reply_to_message
        prompt = self.store.one("SELECT * FROM parent_prompts WHERE chat_id=? AND message_id=?",
                                chat, previous.message_id) if previous else None
        active = self.store.one(
            """SELECT * FROM parent_prompts WHERE chat_id=? AND action IN ('answer','wizard_date','date','edit')
               ORDER BY message_id DESC LIMIT 1""", chat,
        )
        if prompt is None and not previous:
            prompt = active
        if not prompt:
            if active:
                await self.ui.say(chat, "Чтобы продолжить, ответьте на текущий вопрос или откройте /menu.")
                return True
            return False
        value = (message.text or "").strip()
        run_id, child_id, item = prompt["run_id"], prompt["child_id"], prompt["item"]
        if prompt["action"] in ("wizard_date", "zone") or (prompt["action"] == "answer" and item.startswith("[")):
            await self.wizard.reply(chat, prompt, value)
            return True
        if prompt["action"] == "answer":
            if not self.service.answer(chat, run_id, child_id, item, value):
                await self.ui.say(chat, "Ответ не сохранён. Проверьте доступ и ответьте текстом до 500 символов.",
                                  ("К приключению", f"ad:run:{run_id}"))
                return True
        elif prompt["action"] == "date":
            day = self.wizard.parse_date(value)
            if not day:
                await self.ui.say(chat, "Напишите сегодняшнюю или будущую дату в формате день.месяц.год.")
                return True
            if not self.wizard.state.set_calendar_date(chat, run_id, day):
                await self.ui.say(chat, "Это действие уже недоступно.")
                return True
        elif prompt["action"] == "edit":
            if not await self.ui.edit_profile(chat, child_id, item, value):
                return True
        else:
            await self.ui.say(chat, "Этот запрос уже закрыт. Откройте актуальную карточку в меню.")
            return True
        self.store.write(
            "UPDATE parent_prompts SET action='closed',item='',run_id=NULL,child_id=NULL WHERE chat_id=? AND message_id=?",
            chat, prompt["message_id"],
        )
        if prompt["action"] == "edit":
            await self.ui.profile(chat, self.store.owner(chat, child_id))
        elif prompt["action"] == "answer":
            await self.question(chat, run_id, child_id)
        else:
            await self.details(chat, run_id)
        return True

    async def catalog(self, chat, offset, prompt):
        entries = self.service.catalog(offset)
        buttons = [(r["title"][:60], f"ad:card:{r['id']}") for r in entries[:8]]
        if offset:
            buttons.append(("Назад", f"ad:catalog:{max(0, offset - 8)}"))
        if len(entries) > 8:
            buttons.append(("Дальше", f"ad:catalog:{offset + 8}"))
        navigation.info("parent.catalog.render")
        await self.show(chat, "Выберите книжное приключение" if entries else "Приключений пока нет.",
                        buttons + [("Назад", "menu")], prompt)

    async def card(self, chat, ident, prompt):
        version = self.store.one("SELECT * FROM adventure_versions WHERE id=?", ident)
        if not version:
            return
        content = json.loads(version["content"])
        from html import escape
        from .participant import keyboard

        navigation.info("parent.card.render")
        authors = ", ".join(dict.fromkeys(book["author"] for book in content["books"]))
        age = f"{content['age'][0]}–{content['age'][1]} лет"
        subtitle = content.get("subtitle")
        parts = [f"<b>{escape(version['title'])}</b>", escape(authors[:190])]
        if subtitle:
            parts.append(escape(subtitle.rstrip(".") + "."))
        text = "\n\n".join(parts)
        if not subtitle or not content.get("subtitle_includes_duration"):
            text += f"\nПродолжительность: {content['days']} дней."
        text += f"\nРекомендуемый возраст: {age}."
        if content.get("commercial"):
            price = content.get("stars")
            if price:
                text += f"\nТестовая стоимость: {price} Telegram Stars."
            elif not self.ui.shop.enabled:
                text += "\nПродажи пока не открыты."
            text += "\n\nУчастник приключения уже знаком с этой книгой?"
            buttons = self.ui.shop.reading_buttons("read", ident, "ad:catalog:0")
        else:
            buttons = [("Для одного ребёнка", f"ad:pick:{ident}:i"), ("Назад", "ad:catalog:0")]
        if content.get("cover"):
            try:
                screen = await self.bot.send_photo(chat, content["cover"], caption=text, parse_mode="HTML",
                                                   reply_markup=keyboard(*buttons))
                if getattr(screen, "message_id", None) != getattr(prompt, "message_id", None):
                    await self.ui.clear_buttons(prompt)
                await self.focus(chat, screen)
                return
            except REJECTED:
                pass
            except TelegramAPIError:
                return
        if content.get("commercial") and prompt:
            await self.ui.clear_buttons(prompt)
            prompt = None
        screen = await self.ui.screen(chat, text, *buttons, prompt=prompt, parse_mode="HTML")
        await self.focus(chat, screen)

    async def list_runs(self, chat, history, child_id=0, prompt=None, offset=0):
        navigation.info("parent.adventures.render")
        runs = self.store.all(
            """SELECT r.id,r.status,r.kind,v.title,c.account_id FROM adventure_runs r JOIN parents p ON p.id=r.parent_id
               JOIN adventure_versions v ON v.id=r.version_id LEFT JOIN adventure_connections c ON c.run_id=r.id
               WHERE p.telegram_id=? AND (?=0 OR r.status IN ('completed','cancelled'))
               AND (?=0 OR EXISTS(SELECT 1 FROM adventure_members m WHERE m.run_id=r.id AND m.child_id=?))
               ORDER BY (r.status IN ('completed','cancelled')), r.id DESC LIMIT 9 OFFSET ?""", chat, history, child_id, child_id, offset,
        )
        title = "История приключений" if history else "Мои приключения"
        _, labels = self.wizard.labels(chat)
        buttons, lines = [], []
        for row in runs[:8]:
            members = self.service.members(row["id"])
            names = " и ".join(labels.get(c["id"], c["name"]) for c in members)
            kind = "Семейное" if row["kind"] == "family" else "Индивидуальное"
            status = self.parent_status(row["status"], row["account_id"] is not None)
            lines.append(f"{row['title']} · {names} · {kind}\n{status}")
            short_names = " и ".join(labels.get(c["id"], c["name"]).split(", ", 1)[0]
                                     + (" · " + labels[c["id"]].split(" · ", 1)[1]
                                        if " · " in labels.get(c["id"], "") else "") for c in members)
            action = "Продолжить оформление" if row["status"] == "draft" or (row["status"] == "ready" and row["account_id"] is None) else "Открыть приключение"
            buttons.append((f"{action}: {row['title'][:25]} / {short_names[:20]}", f"ad:run:{row['id']}"))
            if row["status"] == "draft" and not self.store.one("SELECT 1 FROM participation_rights WHERE run_id=?", row["id"]):
                buttons.append((f"Управление: {short_names[:35]}", f"ad:draft_settings:{row['id']}"))
        page = "history" if history else "mine"
        if not history and not child_id and offset == 0:
            purchases = self.ui.shop.buttons(chat)
            if purchases:
                buttons = purchases + buttons
                lines.insert(0, "Здесь можно начать оформление полученного приключения или вернуться к покупке.")
        if not history and not child_id and offset == 0 and self.wizard.state.selection(chat):
            buttons.insert(0, ("Продолжить выбор участников", "wiz:selection"))
        if offset:
            buttons.append(("Назад", f"ad:{page}:{child_id}:{max(0, offset - 8)}"))
        if len(runs) > 8:
            buttons.append(("Дальше", f"ad:{page}:{child_id}:{offset + 8}"))
        await self.show(chat, title + "\n\n" + ("\n\n".join(lines) or "Когда Вы выберете приключение, оно появится здесь."),
                        buttons + [("В меню", "menu")], prompt)

    @staticmethod
    def parent_status(state, connected):
        return {
            "draft": "Оформление не завершено",
            "ready": "Ждёт начала" if connected else "Ожидает подключения",
            "paused": "На паузе", "completed": "Завершено", "cancelled": "Прекращено",
        }[state]

    async def pick(self, chat, ident, kind, prompt):
        self.wizard.state.pick(chat, ident, "individual" if kind == "i" else "family")
        await self.wizard.selection(chat, prompt)

    async def details(self, chat, ident, prompt=None, notice="", *, settings=False):
        run = self.service.run(chat, ident)
        if not run:
            await self.ui.say(chat, "Приключение недоступно.")
            return
        if run["status"] == "draft":
            flow = self.wizard.state.flow(ident)
            if flow and flow["delete_pending"]:
                self.wizard.state.move(ident, flow["step"])
            await self.wizard.render(chat, run, prompt, notice)
            return
        members = self.service.members(ident)
        _, labels = self.wizard.labels(chat)
        state = run["status"]
        revision = run["connection_revision"]
        buttons = []
        if settings and state in ("ready", "paused"):
            buttons.extend([("Изменить дату", f"ad:date:{ident}"), ("Начать без отсрочки", f"ad:now:{ident}")])
            if run["kind"] == "individual" and all(c["age"] < 18 for c in members):
                mode = "separate" if run["mode"] == "shared" else "shared"
                buttons.append(("В отдельном аккаунте" if mode == "separate" else "В чате родителя",
                                f"ad:change:{ident}:{mode}:{revision}"))
            buttons.append(("Прекратить участие", f"ad:stop:{ident}"))
        connected = self.store.one("SELECT 1 FROM adventure_connections WHERE run_id=?", ident)
        if state == "ready":
            if self.game_bot:
                if settings or not connected:
                    buttons.append(("Отключить аккаунт" if connected else "Подключить чат",
                                    f"ad:{'disconnect' if connected else 'invite'}:{ident}:{revision}"))
                pending = self.store.one("SELECT request,claimant FROM adventure_invites WHERE run_id=? AND expires_at>? AND request IS NOT NULL",
                                         ident, int(self.service.clock()))
                if pending:
                    try:
                        account = await self.game_bot.get_chat(pending["claimant"])
                    except TelegramAPIError:
                        account = None
                    if account:
                        label = f"@{account.username}" if account.username else account.full_name
                        if label:
                            buttons.append((f"Подключить {label[:38]}", f"ad:yes:{pending['request']}"))
                    buttons.append(("Отклонить подключение", f"ad:no:{pending['request']}"))
                    buttons.append(("Отозвать ссылку", f"ad:disconnect:{ident}:{revision}"))
            if settings:
                buttons.append(("На паузу", f"ad:pause:{ident}"))
        elif state == "paused" and settings:
            buttons.append(("Возобновить", f"ad:resume:{ident}"))
        flow = self.wizard.state.flow(ident)
        when = (self.wizard.date_text(date.fromisoformat(flow["local_date"])) if flow and flow["local_date"] else
                self.wizard.date_text(datetime.fromtimestamp(run["not_before"], UTC).date())
                if run["not_before"] else "как можно скорее")
        mode_text = "в чате родителя" if run["mode"] == "shared" else "в отдельном аккаунте"
        kind = "семейное" if run["kind"] == "family" else "индивидуальное"
        access = all(self.service.can_join(c, run["code"], ident) for c in members)
        waiting = state == "ready" and flow and not connected
        if waiting:
            buttons.append(("Назад к оформлению", f"ad:reopen:{ident}:{revision}"))
        text = ("Шаг 5 из 5 · Подключение\n\n" if waiting else "") + (f"{run['title']} · {kind}\n{self.parent_status(state, connected)}\n"
                f"Участники: {', '.join(labels.get(c['id'], c['name']) for c in members)}\n"
                f"Желаемое начало: {when}")
        if settings:
            text += f"\nПодключение: {mode_text} · {'подключено' if connected else 'не подключено'}"
        pending = self.store.one("SELECT 1 FROM adventure_invites WHERE run_id=? AND claimant IS NOT NULL AND expires_at>?",
                                 ident, int(self.service.clock()))
        if state == "ready" and not connected and pending:
            text += "\nОжидает вашего подтверждения."
        if state in ("draft", "ready", "paused") and not access:
            text += "\nДоступ оформлен не для всех участников или истёк."
        if notice:
            text = f"{notice}\n\n{text}"
        purchase = self.store.one("SELECT order_id FROM participation_rights WHERE run_id=?", ident)
        if purchase and purchase["order_id"] and (settings or state in ("completed", "cancelled")):
            buttons.append(("Условия покупки", f"shop:terms:{purchase['order_id']}"))
        if state in ("ready", "paused"):
            buttons.append(("Назад к приключению" if settings else "Настройки",
                            f"ad:{'run' if settings else 'settings'}:{ident}"))
        await self.show(chat, text, buttons + [("Мои приключения", "ad:mine:0")], prompt)

    def next_question(self, chat, run_id, child_id):
        run = self.service.run(chat, run_id)
        if not self.service.draft_valid(run, child_id):
            return None
        answered = {r[0] for r in self.store.all(
            "SELECT question_key FROM adventure_answers WHERE run_id=? AND child_id=?", run_id, child_id,
        )}
        return next((q for q in json.loads(run["content"]).get("questions", []) if q["key"] not in answered), None)

    async def question(self, chat, run_id, child_id):
        question = self.next_question(chat, run_id, child_id)
        if not question:
            await self.details(chat, run_id, notice="Нет открытых вопросов для этого ребёнка.")
            return
        child = self.store.owner(chat, child_id)
        text = f"Анкета · {child['name']}\n\n{question['text']}"
        with self.store.transaction() as db:
            db.execute(
                """UPDATE parent_prompts SET action='closed',item='',run_id=NULL,child_id=NULL
                   WHERE chat_id=? AND run_id=? AND child_id=? AND action IN ('answer','choice')""",
                (chat, run_id, child_id),
            )
        if question["type"] == "text":
            if not question.get("required", True):
                marker = await self.ui.say(chat, "Этот вопрос можно пропустить.", ("Пропустить", "ad:q:skip"))
                self.store.write("INSERT INTO parent_prompts VALUES (?,?,?,?,?,?)",
                                 chat, marker.message_id, child_id, run_id, "choice", json.dumps([question["key"], []]))
            await self.ask(chat, text + "\n\nОтветьте на это сообщение.", "answer",
                           run=run_id, child=child_id, item=question["key"])
            return
        msg = await self.ui.say(chat, text, *self.choices(question, []))
        self.store.write("INSERT INTO parent_prompts VALUES (?,?,?,?,?,?)",
                         chat, msg.message_id, child_id, run_id, "choice", json.dumps([question["key"], []]))

    @staticmethod
    def choices(question, selected):
        buttons = [(("Выбрано: " if i in selected else "") + option, f"ad:q:{i}")
                   for i, option in enumerate(question.get("options", []))]
        if question["type"] == "multiple":
            buttons.append(("Готово", "ad:q:done"))
        if not question.get("required", True):
            buttons.append(("Пропустить", "ad:q:skip"))
        return buttons

    async def choose_answer(self, chat, prompt, value):
        if prompt is None:
            return
        row = self.store.one("SELECT * FROM parent_prompts WHERE chat_id=? AND message_id=? AND action='choice'",
                             chat, prompt.message_id)
        if not row:
            return
        run, child = row["run_id"], row["child_id"]
        question = self.next_question(chat, run, child)
        key, selected = json.loads(row["item"])
        if not question or question["key"] != key:
            await self.ui.clear_buttons(prompt)
            return
        if value == "skip":
            answer = None
        elif value == "done" and question["type"] == "multiple":
            answer = selected
        elif value.isascii() and value.isdigit() and len(value) < 3 and int(value) < len(question.get("options", [])):
            index = int(value)
            if question["type"] == "multiple":
                selected = sorted(set(selected) ^ {index})
                self.store.write("UPDATE parent_prompts SET item=? WHERE chat_id=? AND message_id=?",
                                 json.dumps([key, selected]), chat, prompt.message_id)
                await self.ui.replace_buttons(prompt, *self.choices(question, selected))
                return
            answer = index
        else:
            return
        if self.service.answer(chat, run, child, key, answer):
            await self.ui.clear_buttons(prompt)
            await self.question(chat, run, child)
        else:
            await self.ui.say(chat, "Выберите хотя бы один ответ.")

    async def game_start(self, chat, payload):
        token = payload.removeprefix("adventure_")
        if token == payload:
            return
        state = self.service.link_state(token, chat, self.game_bot.id)
        if state == "connected":
            entry = self.store.one(
                "SELECT c.run_id,p.telegram_id FROM adventure_connections c JOIN adventure_runs r ON r.id=c.run_id "
                "JOIN parents p ON p.id=r.parent_id WHERE c.bot_id=? AND c.account_id=?", self.game_bot.id, chat,
            )
            if entry:
                await self.send_intro(entry["telegram_id"], entry["run_id"])
            return
        if state:
            return
        result = self.service.redeem(token, chat, self.game_bot.id)
        if not result:
            return
        owner, run, request = result
        if request:
            try:
                account = await self.game_bot.get_chat(chat)
            except TelegramAPIError:
                await self.details(owner, run, notice="Запрос получен. Откройте карточку, чтобы проверить аккаунт.")
                return
            label = f"@{account.username}" if account.username else account.full_name
            if not label:
                await self.details(owner, run, notice="Аккаунт пока не удалось распознать.")
                return
            entry = self.service.run(owner, run)
            if not entry:
                return
            title = entry["title"]
            notice = await self.ui.say(owner, f"Аккаунт «{label[:100]}» просит подключение к приключению «{title}». "
                              "Подтвердите, если узнаёте его.",
                              ("Подтвердить", f"ad:yes:{request}"), ("Отклонить", f"ad:no:{request}"))
            await self.focus(owner, notice)
        else:
            await self.send_intro(owner, run)
            await self.retire_screen(owner)
            await self.details(owner, run, notice="Готово! Чат с Чёрным Котом подключён.")

    async def send_intro(self, owner, ident):
        if not self.game_bot:
            return
        with self.store.transaction() as db:
            run = self.service.run(owner, ident)
            if not self.service.connectable(run):
                return
            connection = self.store.one(
                "SELECT account_id FROM adventure_connections WHERE run_id=? AND bot_id=?", ident, self.game_bot.id,
            )
            if not connection or not db.execute("INSERT OR IGNORE INTO adventure_intro_attempts VALUES (?)", (ident,)).rowcount:
                return
        try:
            await self.game_bot.send_message(connection["account_id"], INTRO)
        except TelegramAPIError:
            # An unconfirmed delivery must not produce a second introductory letter.
            navigation.warning("game.intro.delivery_unconfirmed")

    async def callback(self, chat, data, prompt):
        _, action, *args = data.split(":")
        if action == "q" and len(args) == 1:
            await self.choose_answer(chat, prompt, args[0])
            return
        if action in ("yes", "no") and len(args) == 1:
            pending = self.store.one("SELECT run_id FROM adventure_invites WHERE request=?", args[0])
            if self.game_bot and pending and self.service.decide(chat, args[0], action == "yes", self.game_bot.id):
                if action == "yes":
                    await self.send_intro(chat, pending["run_id"])
                await self.details(chat, pending["run_id"], prompt,
                                   "Готово! Чат с Чёрным Котом подключён." if action == "yes" else "Подключение отклонено.")
            else:
                await self.ui.say(chat, "Подключение недоступно. Проверьте текущий статус в карточке приключения.",
                                  ("Мои приключения", "ad:mine:0"))
            return
        numeric = [int(arg) for arg in args if 0 < len(arg) <= 18 and arg.isascii() and arg.isdecimal()]
        ident = numeric[0] if numeric else 0
        if action == "catalog" and len(numeric) == 1:
            await self.catalog(chat, ident, prompt)
        elif action == "card" and len(numeric) == 1:
            await self.card(chat, ident, prompt)
        elif action in ("mine", "history") and len(numeric) in (1, 2):
            await self.list_runs(chat, action == "history", ident, prompt, numeric[1] if len(numeric) == 2 else 0)
        elif action == "pick" and len(args) == 2 and ident and args[1] in ("i", "f"):
            await self.pick(chat, ident, args[1], prompt)
        elif action == "begin" and len(args) == 3 and len(numeric) == 2 and args[1] in ("i", "f"):
            await self.pick(chat, ident, args[1], prompt)
        elif action == "gifts":
            await self.gifts(chat, prompt, ident)
        elif action == "accept_gift" and ident:
            if self.service.accept_gift(chat, ident):
                await self.ui.clear_buttons(prompt)
                await self.ui.say(chat, "Подарок принят. Доступ ребёнку открыт.", ("В каталог", "ad:catalog:0"))
            else:
                await self.ui.say(chat, "Подарок уже принят или недоступен.")
        elif ident and self.service.run(chat, ident):
            await self.run_action(chat, action, ident, numeric, args, prompt)

    async def gifts(self, chat, prompt, offset=0):
        gifts = self.store.all(
            """SELECT g.id,p.name,c.name AS child FROM adventure_gifts g JOIN parents a ON a.id=g.parent_id
               JOIN products p ON p.id=g.product_id JOIN children c ON c.id=g.child_id
               WHERE a.telegram_id=? AND g.accepted_at IS NULL AND c.status<>'deleting'
               ORDER BY g.id LIMIT 9 OFFSET ?""", chat, offset,
        )
        buttons = [(f"{g['name'][:27]} · {g['child'][:23]}", f"ad:accept_gift:{g['id']}") for g in gifts[:8]]
        if offset:
            buttons.append(("Назад", f"ad:gifts:{max(0, offset - 8)}"))
        if len(gifts) > 8:
            buttons.append(("Дальше", f"ad:gifts:{offset + 8}"))
        await self.show(chat, "Подарки\nВыберите подарок, чтобы принять его." if gifts else "Новых подарков нет.",
                        buttons + [("В меню", "menu")], prompt)

    async def run_action(self, chat, action, ident, numeric, args, prompt):
        run = self.service.run(chat, ident)
        if run["status"] == "draft":
            if action == "draft_settings":
                flow = self.wizard.state.ensure(run)
                await self.wizard.show(chat, f"{run['title']}\nУправление оформлением",
                                       [("Продолжить оформление", f"ad:run:{ident}"),
                                        ("Удалить черновик", f"wiz:delete:{ident}:{flow['nonce']}"),
                                        ("Назад", "ad:mine:0")], prompt)
            else:
                await self.details(chat, ident, prompt)
            return
        if action == "reopen" and len(numeric) == 2:
            if self.wizard.state.reopen(chat, ident, numeric[1]):
                await self.details(chat, ident, prompt)
            else:
                await self.details(chat, ident, prompt, "Это оформление уже изменилось.")
            return
        if action == "settings":
            await self.details(chat, ident, prompt, settings=True)
            return
        notice = ""
        if action == "date" and run["status"] in ("draft", "ready", "paused"):
            self.retire_date_prompt(chat, ident)
            await self.ask(chat, "Напишите дату начала в формате день.месяц.год.", "date", run=ident)
            return
        elif action == "now":
            self.retire_date_prompt(chat, ident)
            self.wizard.state.set_calendar_date(chat, ident, None)
        elif action == "change" and len(args) == 3 and len(numeric) == 2:
            if self.service.set_mode(chat, ident, args[1], numeric[1]):
                notice = "Способ подключения изменён. При смене аккаунта прежняя ссылка и привязка отключаются."
        elif action in ("pause", "resume", "cancel"):
            self.service.transition(chat, ident, {"pause": "paused", "resume": "ready", "cancel": "cancelled"}[action])
        elif action == "stop":
            await self.show(chat, "Прекратить участие? Это прохождение останется в истории.",
                            [("Да, прекратить", f"ad:cancel:{ident}"), ("Назад", f"ad:run:{ident}")], prompt)
            return
        elif action == "disconnect" and len(numeric) == 2:
            if self.service.disconnect(chat, ident, numeric[1]):
                notice = "Аккаунт отключён. Старые ссылки больше не действуют."
        elif action == "invite" and len(numeric) == 2:
            await self.offer_connection(chat, ident, prompt, revision=numeric[1])
            return
        await self.details(chat, ident, prompt, notice)

    async def offer_connection(self, chat, ident, prompt=None, *, revision=None):
        run = self.service.run(chat, ident)
        if not run or not self.game_bot:
            await self.details(chat, ident, prompt, "Подключение пока недоступно.")
            return
        if run["mode"] == "shared" and self.store.one(
            "SELECT 1 FROM adventure_connections WHERE bot_id=? AND account_id=? AND run_id<>?",
            self.game_bot.id, chat, ident,
        ):
            await self.details(chat, ident, prompt,
                               "Ваш чат Кота уже связан с другим приключением. Отключите его в прежней карточке.")
            return
        info = await self.game_bot.me()
        token = self.service.issue(chat, ident, run["mode"], revision)
        if not token:
            await self.details(chat, ident, prompt, "Ссылка больше недоступна. Откройте текущую карточку.")
            return
        url = f"https://t.me/{info.username}?start=adventure_{token}"
        shared = run["mode"] == "shared"
        label = "Открыть чат с Котом" if shared else "Передать ссылку ребёнку"
        if not shared:
            url = "https://t.me/share/url?" + urlencode({"url": url})
        markup = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=label, url=url)],
            [InlineKeyboardButton(text="К приключению", callback_data=f"ad:run:{ident}")],
        ])
        await self.retire_screen(chat)
        await self.ui.clear_buttons(prompt)
        text = (f"{run['title']}\nОжидает подключения\n\n"
                "Откройте чат и нажмите Start, если Telegram предложит это сделать." if shared else
                f"{run['title']}\nОжидает подключения\n\n"
                "Передайте ссылку ребёнку. После открытия подтвердите его аккаунт здесь.")
        message = await self.bot.send_message(chat, text, reply_markup=markup)
        await self.focus(chat, message)

    def retire_date_prompt(self, chat, ident):
        self.store.write(
            """UPDATE parent_prompts SET action='closed',run_id=NULL,item=''
               WHERE chat_id=? AND run_id=? AND action='date'""", chat, ident,
        )
