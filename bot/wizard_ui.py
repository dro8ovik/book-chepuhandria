import json
import logging
from datetime import UTC, date, datetime, timedelta

from .enrollment import Enrollment, child_labels

BACK = ("В меню", "menu")
navigation = logging.getLogger("chepuhandria.navigation")



class WizardMenu:
    def __init__(self, menu):
        self.menu = menu

    @property
    def state(self):
        return Enrollment(self.menu.service)

    @property
    def store(self):
        return self.menu.store

    def labels(self, chat):
        rows = self.store.all("""SELECT c.* FROM children c JOIN parents p ON p.id=c.parent_id
                                WHERE p.telegram_id=? AND c.status<>'deleting' ORDER BY c.id""", chat)
        return rows, child_labels(rows)

    async def show(self, chat, text, buttons, prompt=None):
        return await self.menu.show(chat, text, buttons, prompt)

    async def selection(self, chat, prompt=None, notice=""):
        pick = self.state.selection(chat)
        if not pick:
            await self.menu.catalog(chat, 0, prompt)
            return
        version = self.state.version(pick["version_id"])
        selected = json.loads(pick["selected"])
        buttons = []
        rows, labels = self.labels(chat)
        for child in rows:
            ident = child["id"]
            reason = self.state.access_reason(child, version["code"])
            suffix = (" · срок истёк" if "закончился" in reason else " · нет доступа") if reason else ""
            label = ("Выбран: " if ident in selected else "") + labels[ident] + suffix
            buttons.append((label[:63], f"wiz:sel:{pick['nonce']}:{ident}"))
        if pick["kind"] == "family":
            buttons.append(("Продолжить", f"wiz:confirm:{pick['nonce']}"))
        text = ("Кто отправится в приключение вместе? Выберите не менее двух детей." if pick["kind"] == "family"
                else "Кто отправится в приключение?")
        back = f"ad:run:{pick['run_id']}" if pick["run_id"] else f"ad:card:{version['id']}"
        await self.show(chat, f"Шаг 1 из 5 · Участники\n\n{text}" + (f"\n\n{notice}" if notice else ""),
                        buttons + [("Добавить ребёнка", f"wiz:child:{pick['nonce']}"), ("Назад", back)], prompt)

    async def render(self, chat, run, prompt=None, notice="", *, overview=False):
        ident = run["id"]
        flow = self.state.ensure(run)
        action = lambda key: f"wiz:{key}:{ident}:{flow['nonce']}"
        step = flow["step"]
        navigation.info("parent.enrollment.step_%s", step)
        if step == 1:
            pick = self.state.selection(chat)
            if not pick or pick["run_id"] != ident:
                self.state.pick(chat, run["version_id"], run["kind"], ident)
            else:
                self.state.refresh_selection(chat)
            await self.selection(chat, prompt, notice)
            return
        _, labels = self.labels(chat)
        members = self.menu.service.members(ident)
        names = ", ".join(labels.get(c["id"], c["name"]) for c in members)
        reason = next((reason for c in members if (reason := self.state.access_reason(c, run["code"], ident))), "")
        if reason:
            await self.show(chat, reason, [("К участникам", action("members")), BACK], prompt)
            return
        purchased = self.store.one("SELECT 1 FROM participation_rights WHERE run_id=?", ident)
        if step == 2 and not overview:
            await self.next(chat, run, prompt)
            return
        if step == 2:
            questions = self.state.questions(run)
            answers = self.state.question_rows(ident)
            lines = []
            for child in members:
                total = sum((child["id"], q["key"]) in answers for q in questions)
                lines.append(f"{'Готово: ' if total == len(questions) else ''}{labels[child['id']]} · {total} из {len(questions)}")
            text = ("Шаг 2 из 5 · Знакомство с участниками\n\n"
                    "Чтобы Чёрный Кот мог подобрать интересные задания, ответьте на несколько вопросов "
                    "о Вашем ребёнке.\n\n" + "\n".join(lines))
            buttons = [("Продолжить анкету", action("next"))] if self.state.missing(run) else [
                ("К разрешению на контакт", action("permission")),
            ]
            if answers:
                buttons.append(("Посмотреть ответы", action("review")))
            if not purchased:
                buttons.append(("Назад к участникам", action("members")))
        elif step == 3:
            recipients = names if run["kind"] == "family" else members[0]["name"]
            if len(members) == 1 and members[0]["age"] >= 18:
                text = "Шаг 3 из 5. Разрешение на общение\n\nМожно Чёрному Коту написать Вам об этом приключении?"
            else:
                who = "ребёнком" if run["kind"] == "individual" else "детьми"
                text = (f"Шаг 3 из 5. Разрешение на общение\n\n{recipients}\n\n"
                        f"Разрешаете Чёрному Коту начать общение с {who}? "
                        "Каждый ребёнок сможет самостоятельно решить, хочет ли он играть.")
            buttons = [("Разрешаю", action("permit")), ("Не сейчас", action("later")), ("Назад", action("forms"))]
        elif step == 4:
            text = "Шаг 4 из 5 · Дата начала\n\nКогда начнём приключение?"
            if flow["local_date"]:
                text += f"\nВыбрано: {self.date_text(date.fromisoformat(flow['local_date']))}."
            buttons = [("Как можно скорее", action("soon")), ("Выбрать дату", action("date")),
                       ("Назад", action("permission"))]
        else:
            if (len(members) == 1 and members[0]["age"] >= 18) or run["kind"] == "family":
                if self.state.finish(chat, ident, "shared", flow["nonce"]):
                    await self.menu.offer_connection(chat, ident, prompt)
                    return
            text = ("Шаг 5 из 5 · Подключение\n\nГде будем общаться с Чёрным Котом? "
                    "Отдельный аккаунт подходит, если это разрешено возрастными требованиями Telegram.")
            if run["kind"] == "family":
                text = "Шаг 5 из 5 · Подключение\n\nГде будем общаться с Чёрным Котом? Для семейного приключения используйте общий чат в Вашем Telegram."
                buttons = [("В моём Telegram", action("shared"))]
            else:
                buttons = [("В моём Telegram", action("shared")), ("В Telegram ребёнка", action("separate"))]
            buttons.append(("Назад", action("dates")))
        await self.show(chat, text + (f"\n\n{notice}" if notice else ""),
                        buttons, prompt)

    @staticmethod
    def date_text(day):
        months = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
        return f"{day.day} {months[day.month - 1]} {day.year}"

    async def review(self, chat, run, prompt, page=0):
        flow = self.state.flow(run["id"])
        answers = self.state.question_rows(run["id"])
        _, labels = self.labels(chat)
        entries = [(child, i, q) for child in self.menu.service.members(run["id"])
                   for i, q in enumerate(self.state.questions(run)) if (child["id"], q["key"]) in answers]
        page = min(page, max(0, (len(entries) - 1) // 3))
        visible = []
        lines = []
        for child, index, question in entries[page * 3:(page + 1) * 3]:
            answer = self.answer_text(question, answers[(child["id"], question["key"])])[:500]
            lines.append(f"{labels[child['id']]}\n{question['text']}\nОтвет: {answer}")
            visible.append((f"Изменить: {question['text'][:43]}",
                            f"wiz:edit:{run['id']}:{flow['nonce']}:{child['id']}:{index}"))
        navigation = f"wiz:review:{run['id']}:{flow['nonce']}"
        if page > 0:
            visible.append(("Назад к предыдущим ответам", f"{navigation}:{page - 1}"))
        if (page + 1) * 3 < len(entries):
            visible.append(("Следующие ответы", f"{navigation}:{page + 1}"))
        await self.show(chat, "Шаг 2 из 5 · Ответы\n\n" + ("\n\n".join(lines) or "Ответов пока нет."),
                        visible + [("Назад", f"wiz:forms:{run['id']}:{flow['nonce']}")], prompt)

    @staticmethod
    def answer_text(question, value):
        if value is None:
            return "Пропущен"
        if question["type"] == "single":
            return question["options"][value]
        if question["type"] == "multiple":
            return ", ".join(question["options"][i] for i in value)
        return value

    async def next(self, chat, run, prompt=None, thanks=""):
        missing = self.state.missing(run)
        if missing:
            child, question = missing
            await self.question(chat, run, child, question, prompt, thanks=thanks)
        else:
            flow = self.state.flow(run["id"])
            step = 3
            if flow and flow["permission"] == self.menu.service.member_stamp(run["id"]):
                step = 5 if self.calendar_chosen(flow) else 4
            self.state.move(run["id"], step)
            await self.render(chat, run, prompt, "Спасибо! Анкеты заполнены.")

    async def question(self, chat, run, child, question, prompt=None, *, editing=False, thanks=""):
        ident = run["id"]
        self.state.move(ident, 2)
        flow = self.state.flow(ident)
        _, labels = self.labels(chat)
        questions = self.state.questions(run)
        index = questions.index(question)
        key = question["key"]
        current = self.state.question_rows(ident).get((child["id"], key))
        context = json.dumps([key, current if isinstance(current, list) else [], editing, flow["nonce"]])
        tip = "\nМожно выбрать несколько вариантов." if question["type"] == "multiple" else ""
        if editing:
            if current is None:
                answer = "Пропущен"
            elif question["type"] == "single":
                answer = question["options"][current]
            elif question["type"] == "multiple":
                answer = ", ".join(question["options"][i] for i in current)
            else:
                answer = current
            tip += f"\nСохранённый ответ: {answer}"
        intro = f"Давайте познакомимся поближе!\n" if index == 0 and not editing else ""
        text = (f"Шаг 2 из 5 · Анкета\n{intro}{labels[child['id']]} · вопрос {index + 1} из {len(questions)}"
                f"\n\n{question['text']}{tip}" + (f"\n\n{thanks}" if thanks else ""))
        back = self.question_navigation(ident, child["id"], index, flow["nonce"], editing)
        if question["type"] == "text":
            from .participant import keyboard

            buttons = [("Пропустить", f"wizq:skip:{flow['nonce']}")] if not question.get("required", True) else []
            if buttons:
                buttons += back
            await self.menu.ask(chat, text + "\n\nНапишите ответ.", "answer", run=ident, child=child["id"],
                                item=context, buttons=keyboard(*buttons) if buttons else None)
        else:
            buttons = self.buttons(question, current if isinstance(current, list) else [], flow["nonce"])
            msg = await self.show(chat, text, buttons + back, prompt)
            self.store.write("INSERT OR REPLACE INTO parent_prompts VALUES (?,?,?,?,?,?)",
                             chat, msg.message_id, child["id"], ident, "choice", context)

    @staticmethod
    def question_navigation(run, child, index, stamp, editing):
        buttons = []
        if index and not editing:
            buttons.append(("Предыдущий ответ", f"wiz:edit:{run}:{stamp}:{child}:{index - 1}"))
        buttons.append(("Назад к ответам" if editing else "Назад к анкетам",
                        f"wiz:{'review' if editing else 'forms'}:{run}:{stamp}"))
        return buttons

    def buttons(self, question, selected, stamp):
        return [(text, f"wizq:{data.rsplit(':', 1)[1]}:{stamp}") for text, data in self.menu.choices(question, selected)]

    def prompt_question(self, chat, row):
        if not row or not row["item"].startswith("["):
            return None
        run = self.menu.service.run(chat, row["run_id"])
        flow = self.state.flow(row["run_id"])
        key, selected, editing, stamp = json.loads(row["item"])
        if not flow or flow["step"] != 2 or flow["nonce"] != stamp or not self.menu.service.draft_valid(run, row["child_id"]):
            return None
        question = next((q for q in self.state.questions(run) if q["key"] == key), None)
        return run, question, selected, editing, stamp

    async def answer(self, chat, row, value, prompt=None):
        context = self.prompt_question(chat, row)
        if not context:
            await self.menu.ui.say(chat, "Этот вопрос уже закрыт. Откройте текущее оформление.")
            return
        run, question, selected, editing, stamp = context
        child = row["child_id"]
        text_reply = row["action"] == "answer" and prompt is None
        if not text_reply:
            value, _, submitted = value.partition(":")
            if submitted != stamp:
                await self.menu.ui.say(chat, "Этот вопрос уже изменился.")
                return
            if value == "skip":
                value = None
            elif question["type"] == "multiple" and value == "done":
                value = selected
            elif value.isascii() and value.isdecimal() and len(value) < 3 and int(value) < len(question.get("options", [])):
                value = int(value)
                if question["type"] == "multiple":
                    selected = sorted(set(selected) ^ {value})
                    self.store.write("UPDATE parent_prompts SET item=? WHERE chat_id=? AND message_id=?",
                                     json.dumps([question["key"], selected, editing, stamp]), chat, prompt.message_id)
                    index = self.state.questions(run).index(question)
                    nav = self.question_navigation(run["id"], child, index, stamp, editing)
                    await self.menu.ui.replace_buttons(prompt, *self.buttons(question, selected, stamp), *nav)
                    return
            else:
                return
        if not self.state.answer(chat, run["id"], child, question["key"], value):
            await self.show(chat, "Выберите ответ или, если нужен текст, напишите до 500 символов.",
                            [("К оформлению", f"ad:run:{run['id']}")])
            return
        self.state.move(run["id"], 2)
        if editing:
            await self.review(chat, run, prompt)
        else:
            next_item = self.state.missing(run)
            thanks = "Спасибо! Анкета заполнена. Теперь вопросы о следующем ребёнке." if next_item and next_item[0]["id"] != child else ""
            await self.next(chat, run, prompt, thanks)

    @staticmethod
    def calendar_chosen(flow):
        return bool(flow["local_date"] or flow["calendar_selected"])

    def parse_date(self, value):
        try:
            chosen = datetime.strptime(value, "%d.%m.%Y").date()
        except ValueError:
            return None
        # With no timezone, reject dates that have already elapsed everywhere.
        earliest = (datetime.fromtimestamp(self.menu.service.clock(), UTC) - timedelta(hours=12)).date()
        return chosen if chosen >= earliest else None

    async def reply(self, chat, row, value):
        if row["action"] == "answer":
            await self.answer(chat, row, value)
            return
        ident = row["run_id"]
        flow = self.state.flow(ident)
        run = self.menu.service.run(chat, ident)
        if not flow or not run or run["status"] != "draft" or flow["step"] != 4 or flow["nonce"] != row["item"]:
            await self.show(chat, "Этот запрос уже закрыт.", [("Мои приключения", "ad:mine:0")])
            return
        chosen = self.parse_date(value)
        if not chosen:
            await self.menu.ui.say(chat, "Напишите сегодняшнюю или будущую дату в формате день.месяц.год.")
            return
        if self.state.set_calendar_date(chat, ident, chosen, advance=True):
            await self.render(chat, self.menu.service.run(chat, ident))

    async def callback(self, chat, data, prompt):
        _, action, *args = data.split(":")
        if action == "selection":
            await self.selection(chat, prompt)
            return
        if action in ("sel", "confirm", "child", "apply") and args:
            pick = self.state.selection(chat)
            if not pick or pick["nonce"] != args[0]:
                await self.selection(chat, prompt, "Этот шаг уже изменился.")
                return
            if action == "child":
                self.store.write("INSERT OR REPLACE INTO registration_returns VALUES (?,?)", chat, pick["nonce"])
                await self.menu.ui.callback(chat, "add", prompt)
                return
            if action == "sel":
                error = self.state.select(chat, args[0], int(args[1])) if len(args) == 2 and args[1].isdigit() else True
                if isinstance(error, tuple):
                    existing, kind = error
                    if kind != pick["kind"]:
                        child = self.store.owner(chat, int(args[1]))
                        await self.show(chat, self.state.conflict(child, kind),
                                        [("К выбору участников", "wiz:selection"),
                                         ("Открыть семейное приключение" if kind == "family" else "Открыть индивидуальное приключение",
                                          f"ad:run:{existing}")], prompt)
                    else:
                        await self.show(chat, "Оформление уже начато. Продолжим с того места, где остановились?",
                                        [("Продолжить оформление", f"ad:run:{existing}"),
                                         ("К выбору участников", "wiz:selection")], prompt)
                    return
                if error or pick["kind"] == "family":
                    child = self.store.owner(chat, int(args[1])) if len(args) == 2 and args[1].isdigit() else None
                    notice = str(error) if error else ""
                    if child and "пока не открыт" in notice:
                        notice = f"Для {child['name']} пока не открыт доступ к этому приключению. Обратитесь к организатору."
                    elif child and "закончился" in notice:
                        notice = f"Срок доступа для {child['name']} закончился. Организатор может его продлить."
                    await self.selection(chat, prompt, notice)
                    return
                pick = self.state.selection(chat)
            if pick["run_id"] and action != "apply":
                prior = {c["id"] for c in self.menu.service.members(pick["run_id"])}
                if prior - set(json.loads(pick["selected"])):
                    await self.show(chat, "Сохраним новый состав участников?\n\nОтветы детей, которые отправятся в приключение, сохранятся. Для остальных анкеты этого приключения нужно будет заполнить заново, если они решат присоединиться.",
                                    [("Сохранить состав", f"wiz:apply:{pick['nonce']}"),
                                     ("Вернуться к выбору", f"ad:run:{pick['run_id']}")], prompt)
                    return
            run_id, notice = self.state.confirm_selection(chat, pick["nonce"])
            if run_id:
                await self.menu.details(chat, run_id, prompt, notice)
            else:
                await self.selection(chat, prompt, notice)
            return

        if len(args) < 2 or not args[0].isascii() or not args[0].isdecimal() or len(args[0]) > 18:
            return
        ident = int(args[0])
        run = self.menu.service.run(chat, ident)
        flow = self.state.flow(ident)
        if not run or run["status"] != "draft" or not flow or flow["nonce"] != args[1]:
            await self.show(chat, "Этот шаг уже изменился.", [("К оформлению", f"ad:run:{ident}"), BACK], prompt)
            return
        step = flow["step"]
        if action == "delete":
            self.state.move(ident, step)
            stamp = self.state.flow(ident)["nonce"]
            self.store.write("UPDATE adventure_wizards SET delete_pending=1 WHERE run_id=?", ident)
            await self.show(chat, "Удалить незавершённое оформление? Его ответы будут удалены, "
                            "а профили и другие приключения сохранятся.",
                            [("Удалить черновик", f"wiz:erase:{ident}:{stamp}"), ("Назад", f"wiz:keep:{ident}:{stamp}")], prompt)
        elif action == "keep":
            self.state.move(ident, step)
            await self.render(chat, run, prompt)
        elif action == "erase":
            if self.state.delete(chat, ident, args[1]):
                await self.menu.list_runs(chat, False, prompt=prompt)
        elif action == "members" and step == 2 and not self.store.one(
            "SELECT 1 FROM participation_rights WHERE run_id=?", ident,
        ):
            self.state.move(ident, 1)
            self.state.pick(chat, run["version_id"], run["kind"], ident)
            await self.selection(chat, prompt)
        elif action == "forms" and step in (2, 3):
            self.state.move(ident, 2)
            await self.render(chat, run, prompt, overview=True)
        elif action == "review" and step in (2, 3):
            self.state.move(ident, 2)
            page = int(args[2]) if len(args) == 3 and args[2].isdecimal() and len(args[2]) <= 6 else 0
            await self.review(chat, run, prompt, page)
        elif action == "edit" and step == 2 and len(args) == 4 and all(v.isdecimal() and len(v) <= 18 for v in args[2:]):
            child = self.store.owner(chat, int(args[2]))
            qs = self.state.questions(run)
            index = int(args[3])
            if child and index < len(qs) and self.menu.service.draft_valid(run, child["id"]):
                await self.question(chat, run, child, qs[index], prompt, editing=True)
        elif action == "next" and step == 2:
            await self.next(chat, run, prompt)
        elif action == "permission" and step in (2, 4) and not self.state.missing(run):
            self.state.move(ident, 3)
            await self.render(chat, run, prompt)
        elif action == "later" and step == 3:
            self.state.move(ident, 3)
            await self.menu.list_runs(chat, False, prompt=prompt)
        elif action == "permit" and step == 3 and self.state.permit(run):
            await self.render(chat, run, prompt)
        elif action == "dates" and step == 5:
            self.state.move(ident, 4)
            await self.render(chat, run, prompt)
        elif action == "soon" and step == 4:
            if self.state.set_calendar_date(chat, ident, None, advance=True):
                await self.render(chat, self.menu.service.run(chat, ident), prompt)
        elif action == "date" and step == 4:
            self.state.move(ident, 4)
            await self.menu.ask(chat, "Напишите дату в формате день.месяц.год, например 24.12.2026.",
                                "wizard_date", run=ident, item=self.state.flow(ident)["nonce"])
        elif action in ("shared", "separate") and step == 5 and self.state.finish(chat, ident, action, args[1]):
            await self.menu.offer_connection(chat, ident, prompt)
        else:
            await self.render(chat, run, prompt, "Это действие больше недоступно.")
