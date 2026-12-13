import json
from datetime import UTC, date, datetime, time

from aiogram.exceptions import TelegramAPIError
from aiogram.types import ForceReply

from .adventures import Adventures, text_field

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

    async def show(self, chat, text, buttons, prompt=None):
        return await self.ui.screen(chat, text, *buttons, prompt=prompt)

    async def ask(self, chat, text, action, *, run=None, child=None, item=""):
        msg = await self.bot.send_message(chat, text, reply_markup=ForceReply())
        self.store.write("INSERT INTO parent_prompts VALUES (?,?,?,?,?,?)",
                         chat, msg.message_id, child, run, action, item)

    async def reply(self, message):
        if not message.reply_to_message:
            return False
        chat = message.chat.id
        prompt = self.store.one("SELECT * FROM parent_prompts WHERE chat_id=? AND message_id=?",
                                chat, message.reply_to_message.message_id)
        if not prompt:
            return False
        value = (message.text or "").strip()
        run_id, child_id, item = prompt["run_id"], prompt["child_id"], prompt["item"]
        if prompt["action"] == "answer":
            if not self.service.answer(chat, run_id, child_id, item, value):
                await self.ui.say(chat, "Ответ не сохранён. Проверьте доступ и ответьте текстом до 500 символов.",
                                  ("К приключению", f"ad:run:{run_id}"))
                return True
        elif prompt["action"] == "date":
            try:
                day = date.fromisoformat(value)
                start = datetime.combine(day, time.min, tzinfo=UTC).timestamp()
                if start <= self.service.clock():
                    raise ValueError
            except ValueError:
                await self.ui.say(chat, "Укажите будущую дату в формате ГГГГ-ММ-ДД.")
                return True
            if not self.service.defer(chat, run_id, int(start)):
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
            buttons.append(("← Назад", f"ad:catalog:{max(0, offset - 8)}"))
        if len(entries) > 8:
            buttons.append(("Дальше →", f"ad:catalog:{offset + 8}"))
        await self.show(chat, "Все приключения" if entries else "Приключений пока нет.",
                        buttons + [("В меню", "menu")], prompt)

    async def card(self, chat, ident, prompt):
        version = self.store.one("SELECT * FROM adventure_versions WHERE id=?", ident)
        if not version:
            return
        content = json.loads(version["content"])
        books = "\n".join(f"• {book['title']} — {book['author']}" for book in content["books"])
        description = (f"{version['title']}\n\n{content['description']}\n\n"
                       f"Возраст: {content['age'][0]}–{content['age'][1]} лет. Длительность: {content['days']} дн.\n\n{books}")
        if content.get("cover"):
            try:
                await self.bot.send_photo(chat, content["cover"])
            except TelegramAPIError:
                pass
        if len(description.encode("utf-16-le")) > 7800:
            description = description.encode("utf-16-le")[:7700].decode("utf-16-le", errors="ignore") + "…"
        await self.show(chat, description, [("Индивидуально", f"ad:pick:{ident}:i"),
                        ("Семьёй", f"ad:pick:{ident}:f"), ("К каталогу", "ad:catalog:0")], prompt)

    async def list_runs(self, chat, history, child_id=0, prompt=None, offset=0):
        states = ("completed", "cancelled", "") if history else ("draft", "ready", "paused")
        runs = self.store.all(
            """SELECT r.id,r.status,v.title FROM adventure_runs r JOIN parents p ON p.id=r.parent_id
               JOIN adventure_versions v ON v.id=r.version_id WHERE p.telegram_id=? AND r.status IN (?, ?, ?)
               AND (?=0 OR EXISTS(SELECT 1 FROM adventure_members m WHERE m.run_id=r.id AND m.child_id=?))
               ORDER BY r.id DESC LIMIT 9 OFFSET ?""", chat, *states, child_id, child_id, offset,
        )
        title = "История приключений" if history else "Мои приключения"
        buttons = [(f"{r['title'][:35]} · {STATUSES[r['status']]}", f"ad:run:{r['id']}") for r in runs[:8]]
        page = "history" if history else "mine"
        if offset:
            buttons.append(("← Назад", f"ad:{page}:{child_id}:{max(0, offset - 8)}"))
        if len(runs) > 8:
            buttons.append(("Дальше →", f"ad:{page}:{child_id}:{offset + 8}"))
        await self.show(chat, title if buttons else f"{title}\nПока здесь пусто.", buttons + [("В меню", "menu")], prompt)

    async def pick(self, chat, ident, kind, prompt):
        children = self.store.all(
            """SELECT c.* FROM children c JOIN parents p ON p.id=c.parent_id
               WHERE p.telegram_id=? AND c.status<>'deleting' ORDER BY c.id""", chat,
        )
        await self.show(chat, "Выберите ребёнка." if children else "Сначала добавьте ребёнка.",
                        [(f"{c['name'][:42]} · №{c['id']}", f"ad:begin:{ident}:{kind}:{c['id']}") for c in children]
                        + [("Добавить ребёнка", "add"), ("В меню", "menu")], prompt)

    async def details(self, chat, ident, prompt=None, notice=""):
        run = self.service.run(chat, ident)
        if not run:
            await self.ui.say(chat, "Приключение недоступно.")
            return
        members = self.service.members(ident)
        state = run["status"]
        revision = run["connection_revision"]
        buttons = []
        if state == "draft":
            buttons.extend([("Читаем с Котом", f"ad:reading:{ident}:together"),
                            ("Уже знакомы с книгой", f"ad:reading:{ident}:familiar")])
            if run["kind"] == "family":
                buttons.append(("Добавить участника", f"ad:members:{ident}"))
            buttons.extend((f"Анкета · {c['name'][:40]}", f"ad:question:{ident}:{c['id']}") for c in members)
            buttons.append(("Разрешить Коту написать", f"ad:confirm:{ident}"))
        if state in ("draft", "ready", "paused"):
            buttons.extend([("Выбрать дату", f"ad:date:{ident}"), ("Начать без отсрочки", f"ad:now:{ident}")])
            if run["kind"] == "individual":
                mode = "separate" if run["mode"] == "shared" else "shared"
                buttons.append(("В отдельном аккаунте" if mode == "separate" else "В чате родителя",
                                f"ad:change:{ident}:{mode}:{revision}"))
            buttons.append(("Прекратить участие", f"ad:stop:{ident}"))
        connected = self.store.one("SELECT 1 FROM adventure_connections WHERE run_id=?", ident)
        if state == "ready":
            if self.game_bot:
                buttons.append(("Отключить аккаунт" if connected else "Подключить аккаунт",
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
            buttons.append(("На паузу", f"ad:pause:{ident}"))
        elif state == "paused":
            buttons.append(("Возобновить", f"ad:resume:{ident}"))
        when = datetime.fromtimestamp(run["not_before"], UTC).strftime("%d.%m.%Y (UTC)") if run["not_before"] else "без отсрочки"
        mode_text = "в чате родителя" if run["mode"] == "shared" else "в отдельном аккаунте"
        kind = "семейное" if run["kind"] == "family" else "индивидуальное"
        access = all(self.service.can_join(c, run["code"]) for c in members)
        text = (f"{run['title']} · {kind}\n{STATUSES[state].capitalize()}\n"
                f"Участники: {', '.join(c['name'] for c in members)}\n"
                f"Чтение: {'вместе с Котом' if run['reading'] == 'together' else 'книга уже знакома'}\n"
                f"Начало: {when}\nПодключение: {mode_text} · {'подключено' if connected else 'не подключено'}")
        if state in ("draft", "ready", "paused") and not access:
            text += "\nДоступ оформлен не для всех участников или истёк."
        if notice:
            text += f"\n\n{notice}"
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
        buttons = [(("✓ " if i in selected else "") + option, f"ad:q:{i}")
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
            await self.ui.say(owner, f"Аккаунт «{label[:100]}» просит подключение к приключению «{title}». "
                              "Подтвердите, если узнаёте его.",
                              ("Подтвердить", f"ad:yes:{request}"), ("Отклонить", f"ad:no:{request}"))
        else:
            await self.details(owner, run, notice="Ваш чат с Котом подключён.")

    async def callback(self, chat, data, prompt):
        _, action, *args = data.split(":")
        if action == "q" and len(args) == 1:
            await self.choose_answer(chat, prompt, args[0])
            return
        if action in ("yes", "no") and len(args) == 1:
            if self.game_bot and self.service.decide(chat, args[0], action == "yes", self.game_bot.id):
                await self.ui.clear_buttons(prompt)
                await self.ui.say(chat, "Аккаунт подключён." if action == "yes" else "Подключение отклонено.",
                                  ("Мои приключения", "ad:mine:0"))
            else:
                await self.ui.say(chat, "Подключение недоступно. Проверьте текущий статус в карточке приключения.")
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
            run_id = self.service.begin(chat, ident, numeric[1], "family" if args[1] == "f" else "individual")
            if run_id:
                await self.details(chat, run_id, prompt)
            else:
                await self.ui.say(chat, "Оформить участие пока нельзя. Проверьте доступ или уже начатое оформление.")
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
            buttons.append(("← Назад", f"ad:gifts:{max(0, offset - 8)}"))
        if len(gifts) > 8:
            buttons.append(("Дальше →", f"ad:gifts:{offset + 8}"))
        await self.show(chat, "Подарки\nВыберите подарок, чтобы принять его." if gifts else "Новых подарков нет.",
                        buttons + [("В меню", "menu")], prompt)

    async def run_action(self, chat, action, ident, numeric, args, prompt):
        run = self.service.run(chat, ident)
        notice = ""
        if action == "members" and run["kind"] == "family" and run["status"] == "draft":
            children = self.store.all("SELECT * FROM children WHERE parent_id=? AND status<>'deleting' ORDER BY id",
                                      run["parent_id"])
            available = [c for c in children if self.service.can_join(c, run["code"])
                         and not self.service.open_for(c["id"], run["product_id"])]
            await self.show(chat, "Кого добавить в семейное приключение?",
                            [(f"{c['name'][:42]} · №{c['id']}", f"ad:add:{ident}:{c['id']}") for c in available]
                            + [("Назад", f"ad:run:{ident}")], prompt)
            return
        if action == "question" and len(numeric) == 2:
            await self.ui.clear_buttons(prompt)
            await self.question(chat, ident, numeric[1])
            return
        if action == "add" and len(numeric) == 2:
            notice = "" if self.service.add_member(chat, ident, numeric[1]) else "Добавить этого ребёнка не удалось."
        elif action == "reading" and len(args) == 2:
            self.service.choose_reading(chat, ident, args[1])
        elif action == "confirm":
            # Show precisely what the parent permits before the durable confirmation.
            names = ", ".join(child["name"] for child in self.service.members(ident))
            await self.show(chat, f"Разрешаете Коту написать участникам приключения «{run['title']}»? "
                            f"Участники: {names}. Каждый ребёнок сможет согласиться играть или отказаться.",
                            [("Разрешаю", f"ad:permit:{ident}:{self.service.member_stamp(ident)}"), ("Назад", f"ad:run:{ident}")], prompt)
            return
        elif action == "permit":
            notice = ("Разрешение сохранено." if len(args) == 2 and self.service.finish_form(chat, ident, args[1]) else
                      "Проверьте, что у всех есть доступ и анкеты заполнены. Для семьи нужны минимум двое.")
        elif action == "date" and run["status"] in ("draft", "ready", "paused"):
            self.retire_date_prompt(chat, ident)
            await self.ask(chat, "Укажите дату начала (ГГГГ-ММ-ДД, полночь UTC). Ответьте на это сообщение.",
                           "date", run=ident)
            return
        elif action == "now":
            self.retire_date_prompt(chat, ident)
            self.service.defer(chat, ident, None)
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
        elif action == "invite" and self.game_bot and len(numeric) == 2:
            if run["mode"] == "shared" and self.store.one(
                "SELECT 1 FROM adventure_connections WHERE bot_id=? AND account_id=?", self.game_bot.id, chat,
            ):
                await self.ui.say(chat, "Ваш чат Кота уже связан с другим приключением. "
                                  "Отключите его в карточке прежнего приключения.",
                                  ("Мои приключения", "ad:mine:0"))
                return
            info = await self.game_bot.me()
            token = self.service.issue(chat, ident, run["mode"], numeric[1])
            if token:
                text = ("Откройте ссылку со своего аккаунта. В одном чате может быть одно подключение."
                        if run["mode"] == "shared" else
                        "Передайте ссылку ребёнку, если его возраст позволяет пользоваться Telegram. "
                        "Подключение потребует вашего подтверждения.")
                await self.ui.say(chat, f"{text}\nСсылка действует 24 часа.\nhttps://t.me/{info.username}?start=adventure_{token}")
                await self.details(chat, ident, prompt)
                return
            notice = "Ссылка недоступна. Проверьте участие и доступ."
        await self.details(chat, ident, prompt, notice)



    def retire_date_prompt(self, chat, ident):
        self.store.write(
            """UPDATE parent_prompts SET action='closed',run_id=NULL,item=''
               WHERE chat_id=? AND run_id=? AND action='date'""", chat, ident,
        )
