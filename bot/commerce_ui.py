import json
import logging
import re
import secrets

from aiogram.client.telegram import TEST
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.types import LabeledPrice

from .commerce import Commerce
from .terms import ADULT_TERMS_VERSION, TERMS_VERSION

navigation = logging.getLogger("chepuhandria.navigation")


class Shop:
    def __init__(self, ui):
        self.ui = ui
        self.store = ui.store
        self.bot = ui.bot
        self.config = ui.config
        self.service = Commerce(self.store)

    @property
    def test_transport(self):
        return self.config.stars_test and getattr(getattr(self.bot, "session", None), "api", None) == TEST

    @property
    def enabled(self):
        return (self.test_transport and 0 < len(self.config.purchase_terms) <= 3500
                and 0 < len(self.config.support) <= 250)

    async def terms(self, chat, order_id=None):
        order = self.service.order(chat, order_id) if order_id else None
        if order_id and not order:
            await self.ui.say(chat, "Этот заказ недоступен.")
            return
        await self.ui.say(chat, order["terms"] if order else self.config.purchase_terms or
                          "Условия покупки появятся здесь, когда откроется продажа приключений.")

    async def support(self, chat):
        await self.ui.say(chat, f"По вопросам оплаты и возврата напишите организаторам.\n{self.config.support}"
                          if self.config.support else "Приём оплаты пока закрыт.")

    def buttons(self, chat):
        rows = self.store.all(
            """SELECT r.id,r.order_id,v.title FROM participation_rights r JOIN adventure_versions v ON v.id=r.version_id
               JOIN parents p ON p.id=r.buyer_id WHERE p.telegram_id=? AND r.state='valid' AND r.assigned_at IS NULL
               ORDER BY r.id DESC LIMIT 12""", chat,
        )
        orders = self.store.all(
            """SELECT o.id,v.title FROM orders o JOIN adventure_versions v ON v.id=o.version_id
               JOIN parents p ON p.id=o.buyer_id WHERE p.telegram_id=? AND o.state IN ('open','checking')
               ORDER BY o.id DESC LIMIT 12""", chat,
        )
        return ([(f"Начать оформление: {row['title'][:35]}",
                  f"shop:right:{row['id']}") for row in rows]
                + [(f"{row['title'][:26]} Покупка не завершена", f"shop:order:{row['id']}") for row in orders])

    @staticmethod
    def reading_buttons(action, ident, back):
        return [("Уже читали", f"shop:{action}:{ident}:familiar"),
                ("Пока не читали", f"shop:{action}:{ident}:together"), ("Назад", back)]

    @staticmethod
    def needs_reading(right):
        return right["reading"] is None and json.loads(right["content"]).get("commercial", False)

    async def after_reading(self, chat, version, prompt):
        if right := self.service.unassigned(chat, version):
            if self.service.reading_choice(chat, version) == "together":
                entry = self.service.right(chat, right["id"])
                if self.needs_reading(entry):
                    await self.spoilers(chat, f"shop:save_read:{right['id']}:together", f"ad:card:{version}", None)
                    return
            elif self.needs_reading(self.service.right(chat, right["id"])):
                self.service.save_right_reading(chat, right["id"], "familiar")
            await self.choose(chat, right["id"])
            return
        if self.service.reading_choice(chat, version) == "together":
            await self.spoilers(chat, f"shop:offer:{version}", f"ad:card:{version}", None)
        else:
            await self.offer(chat, version, None)

    async def spoilers(self, chat, proceed, back, prompt):
        await self.ui.adventures.show(chat, "В письмах могут быть спойлеры. Если это Вас устраивает, можно продолжить.",
                                      [("Продолжить", proceed), ("Назад", back)], prompt)

    async def offer(self, chat, ident, prompt):
        v = self.service.offer(ident)
        if not v:
            await self.ui.say(chat, "В библиотеке появилась новая карточка этого приключения.",
                              ("В библиотеку", "ad:catalog:0"))
            return
        content = json.loads(v["content"])
        if not self.service.reading_choice(chat, ident):
            await self.ui.adventures.card(chat, ident, prompt)
            return
        if not self.enabled or not content.get("commercial") or not content.get("stars"):
            await self.ui.adventures.show(chat, "Продажи пока не открыты. Если приключение уже Ваше, его можно оформить.",
                                          [("Мои приключения", "ad:mine:0"), ("Назад", f"ad:card:{ident}")], prompt)
            return
        stamp = self.service.prepare_offer(chat, ident, self.config.purchase_terms)
        await self.ui.adventures.show(
            chat, f"{v['title']}\n\nОдна покупка даёт право на одно прохождение для одного участника. "
            f"Стоимость {content['stars']} Telegram Stars.\n\n{self.config.purchase_terms}",
            [("Согласен с условиями и хочу оплатить", f"shop:buy:{ident}:{stamp}"),
             ("Назад", f"ad:card:{ident}")], prompt,
        )

    async def invoice(self, chat, order_id):
        order = self.service.order(chat, order_id)
        if not order or order["state"] != "open" or not self.enabled:
            await self.order_screen(chat, order_id)
            return
        version = self.service.version(order["version_id"])
        content = json.loads(version["content"])
        try:
            await self.bot.send_invoice(
                chat_id=chat, title=version["title"], description=content.get("subtitle") or content["description"][:230],
                payload=order["payload"], provider_token="", currency="XTR",
                prices=[LabeledPrice(label=version["title"], amount=order["amount"])],
                start_parameter="purchase",
            )
        except TelegramAPIError:
            await self.ui.say(chat, "Не удалось показать счёт. Откройте покупку в разделе «Мои приключения».",
                              ("Мои приключения", "ad:mine:0"))

    async def order_screen(self, chat, order_id, prompt=None):
        order = self.service.order(chat, order_id)
        if not order:
            await self.ui.say(chat, "Этот заказ недоступен.")
            return
        text = f"{order['title']}\n\n"
        buttons = []
        if order["state"] == "open":
            text += "Покупка ещё не завершена."
            if self.enabled:
                buttons.append(("Вернуться к оплате", f"shop:invoice:{order_id}"))
            buttons.append(("Отменить покупку", f"shop:cancel:{order_id}"))
        elif order["state"] == "checking":
            text += "Ждём подтверждения оплаты от Telegram. Если Вы уже оплатили, подождите или напишите организаторам через /paysupport."
        elif order["state"] == "paid":
            text += "Покупка подтверждена."
        elif order["state"] == "refunded":
            text += "Оплата возвращена."
        else:
            text += "Покупка отменена."
        await self.ui.adventures.show(chat, text, buttons + [
            ("Условия покупки", f"shop:terms:{order_id}"), ("Мои приключения", "ad:mine:0"),
        ], prompt)

    async def choose(self, chat, right_id, prompt=None):
        right = self.service.right(chat, right_id)
        if not right or right["state"] != "valid":
            await self.ui.say(chat, "Это приключение пока недоступно. Если Вы уже оплатили его, напишите нам через /paysupport.")
            return
        if right["assigned_at"] is not None:
            if right["run_id"]:
                await self.ui.adventures.details(chat, right["run_id"], prompt)
            else:
                await self.ui.say(chat, "Это право уже было использовано. Если нужна помощь, напишите нам через /paysupport.")
            return
        navigation.info("parent.enrollment.open")
        if self.needs_reading(right):
            await self.ui.adventures.show(
                chat, f"{right['title']}\n\nУчастник приключения уже знаком с этой книгой?",
                self.reading_buttons("right_read", right_id, "ad:mine:0"), prompt,
            )
            return
        rows, labels = self.ui.adventures.wizard.labels(chat)
        buttons = [(labels[child["id"]], f"shop:assign:{right_id}:{child['id']}") for child in rows]
        buttons.extend([("Мой ребёнок", f"shop:register:{right_id}:minor"),
                        ("Я сам / сама", f"shop:register:{right_id}:self"), ("Позже", "ad:mine:0")])
        await self.ui.adventures.show(
            chat, "Кто отправится в приключение?", buttons, prompt,
        )

    async def assign(self, chat, right_id, child, prompt=None):
        right = self.service.right(chat, right_id)
        if right and self.needs_reading(right) and right["assigned_at"] is None:
            await self.choose(chat, right_id, prompt)
            return
        if entry := self.service.assign(chat, right_id, child):
            await self.ui.adventures.details(chat, entry, prompt)
        else:
            await self.ui.say(chat, "Пока не получилось выбрать этот профиль. Проверьте согласие в разделе «Моя семья» "
                              "и убедитесь, что это приключение ещё не начато.",
                              ("К выбору участника", f"shop:right:{right_id}"))

    async def register(self, chat, right_id, role, prompt):
        right = self.service.right(chat, right_id) if right_id else None
        if (right_id and (not right or right["state"] != "valid" or right["assigned_at"] is not None)
                or role not in ("minor", "self")):
            return
        if right and self.needs_reading(right):
            await self.choose(chat, right_id, prompt)
            return
        self.ui.adventures.close_input(chat)
        await self.ui.adventures.retire_screen(chat)
        await self.ui.clear_buttons(prompt)
        parent = self.store.parent(chat)["id"]
        nonce = secrets.token_hex(8)
        version = ADULT_TERMS_VERSION if role == "self" else TERMS_VERSION
        previous = self.store.one(
            """SELECT r.* FROM registration r JOIN purchase_registration q ON q.parent_id=r.parent_id
               WHERE r.parent_id=? AND q.right_id IS ? AND q.role=? AND r.version=?""",
            parent, right_id or None, role, version,
        )
        if previous:
            self.store.write("DELETE FROM paused_registrations WHERE parent_id=?", parent)
            await self.ui.registration_step(chat, previous)
            return
        with self.store.transaction() as db:
            db.execute(
                """INSERT INTO registration(parent_id,step,version,nonce) VALUES (?,'consent',?,?)
                   ON CONFLICT(parent_id) DO UPDATE SET step='consent',version=excluded.version,nonce=excluded.nonce,
                   name=NULL,age=NULL,granted_at=NULL""", (parent, version, nonce),
            )
            db.execute("DELETE FROM paused_registrations WHERE parent_id=?", (parent,))
            db.execute("INSERT OR REPLACE INTO purchase_registration VALUES (?,?,?)", (parent, right_id or None, role))
        await self.ui.registration_step(chat, self.store.one("SELECT * FROM registration WHERE parent_id=?", parent))

    async def callback(self, chat, data, prompt):
        _, action, ident, *args = data.split(":") if data.count(":") >= 2 else ("", "", "")
        if not re.fullmatch(r"[0-9]{1,18}", ident):
            return
        ident = int(ident)
        if action == "read" and len(args) == 1 and self.service.choose_reading(chat, ident, args[0]):
            await self.after_reading(chat, ident, prompt)
        elif action == "right_read" and len(args) == 1 and args[0] == "together":
            right = self.service.right(chat, ident)
            if right and right["assigned_at"] is None and right["state"] == "valid" and self.needs_reading(right):
                await self.spoilers(chat, f"shop:save_read:{ident}:together", f"shop:right:{ident}", None)
        elif action in ("right_read", "save_read") and len(args) == 1:
            self.service.save_right_reading(chat, ident, args[0])
            await self.choose(chat, ident)
        elif action == "offer":
            await self.offer(chat, ident, prompt)
        elif action == "buy" and len(args) == 1 and self.enabled:
            order = self.service.checkout(chat, ident, self.config.purchase_terms, args[0], once=True)
            if order:
                await self.invoice(chat, order)
            else:
                await self.offer(chat, ident, prompt)
        elif action == "terms":
            await self.terms(chat, ident)
        elif action == "order":
            await self.order_screen(chat, ident, prompt)
        elif action == "invoice":
            await self.invoice(chat, ident)
        elif action == "cancel":
            self.service.cancel(chat, ident)
            await self.order_screen(chat, ident, prompt)
        elif action == "right":
            await self.choose(chat, ident, prompt)
        elif action == "register" and len(args) == 1:
            await self.register(chat, ident, args[0], prompt)
        elif action == "assign" and len(args) == 1 and re.fullmatch(r"[0-9]{1,18}", args[0]):
            await self.assign(chat, ident, int(args[0]), prompt)

    async def pre_checkout(self, query):
        ok = self.enabled and self.service.pre_checkout(query.from_user.id, query.invoice_payload,
                                                        query.total_amount, query.currency, query.id)
        if ok:
            await query.answer(ok=True)
        else:
            await query.answer(ok=False, error_message="Этот счёт больше недоступен. Проверьте покупку в разделе «Мои приключения».")

    async def payment(self, message):
        if not self.test_transport:
            return
        p = message.successful_payment
        if right := self.service.paid(message.from_user.id, p.invoice_payload, p.total_amount,
                                      p.currency, p.telegram_payment_charge_id):
            await self.choose(message.from_user.id, right)

    async def refunded(self, message):
        if not self.test_transport:
            return
        payment = message.refunded_payment
        # RefundedPayment can arrive as a service message without a usable sender.
        self.service.refunded_event(message.chat.id, payment.telegram_payment_charge_id, payment.invoice_payload,
                                    payment.total_amount, payment.currency)

    async def refund(self, message, command, admin):
        if not self.test_transport or not await admin.authorized(message):
            return
        charge = (command.args or "").strip()
        if not charge or len(charge) > 256:
            await message.answer("Укажите идентификатор платежа.")
            return
        account = self.service.begin_refund(charge)
        if account is None:
            await message.answer("Платёж не найден или запрос возврата уже сохранён. Проверьте журнал платежей.")
            return
        try:
            result = await self.bot.refund_star_payment(account, charge)
        except (TelegramBadRequest, TelegramForbiddenError) as error:
            # “Already refunded” is confirmation; other explicit refusals are recorded.
            result = None
            state = "rejected"
            if "already_refunded" in error.message.casefold() or "already refunded" in error.message.casefold():
                state = "confirmed"
        except TelegramAPIError:
            result = None
            state = "unknown"
        else:
            state = "confirmed" if result else "unknown"
        self.service.finish_refund(charge, state)
        await message.answer({"confirmed": "Возврат подтверждён.", "unknown": "Telegram ещё не подтвердил возврат.",
                              "rejected": "Telegram отклонил возврат."}[state])
