import hashlib
import sqlite3
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import PRODUCTION, TEST
from aiogram.methods import AnswerPreCheckoutQuery, SendInvoice, SendMessage
from aiogram.types import Update

from bot.__main__ import dispatcher
from bot.adventure_schema import PARENT_FLOW_SCHEMA, SCHEMA as ADVENTURE_SCHEMA, WIZARD_SCHEMA
from bot.adventures import Adventures
from bot.commerce import Commerce
from bot.config import Config
from bot.enrollment import Enrollment
from bot.participant import Participant
from bot.storage import SCHEMA, TWO_BOT_SCHEMA, Store
from bot.terms import TERMS_VERSION
from test_registration import register, store  # noqa: F401


TERMS = "Условия тестовой покупки."
REV = hashlib.sha256(TERMS.encode()).hexdigest()[:20]


def example(price=10):
    import json
    data = json.loads(Path("examples/waffle-heart.json").read_text(encoding="utf-8"))
    data["stars"] = price
    return data


def setup(store):
    store.parent(10)
    store.parent(20)
    service = Commerce(store, lambda: 100)
    version = Adventures(store, lambda: 100).publish("waffle", example())
    order_id = service.checkout(10, version, TERMS, REV)
    return service, version, service.order(10, order_id)


def test_checks_buyer_payload_currency_amount_and_precheckout_replay(store):
    service, _, order = setup(store)
    payload = order["payload"]
    assert not service.pre_checkout(20, payload, 10, "XTR", "q")
    assert not service.pre_checkout(10, payload, 11, "XTR", "q")
    assert not service.pre_checkout(10, payload, 10, "USD", "q")
    assert not service.pre_checkout(10, "fake", 10, "XTR", "q")
    assert not service.paid(10, payload, 10, "XTR", "charge")
    assert service.pre_checkout(10, payload, 10, "XTR", "q")
    assert service.pre_checkout(10, payload, 10, "XTR", "q")
    assert not service.pre_checkout(10, payload, 10, "XTR", "other")
    assert not service.cancel(10, order["id"])
    assert not service.paid(20, payload, 10, "XTR", "charge")
    assert service.paid(10, payload, 10, "XTR", "charge")
    assert not service.paid(10, payload, 10, "XTR", "charge")
    assert not service.paid(10, payload, 10, "XTR", "second-charge")
    assert store.one("SELECT count(*) FROM participation_rights")[0] == 1
    assert {r["kind"] for r in store.all("SELECT kind FROM payments")} == {"primary", "duplicate"}


def test_order_cancel_price_version_and_rights_survive_restart(store):
    service, version, order = setup(store)
    assert service.checkout(10, version, TERMS, REV) == order["id"]
    assert not service.cancel(20, order["id"])
    assert service.cancel(10, order["id"])
    assert not service.pre_checkout(10, order["payload"], 10, "XTR", "cancelled")
    newer_order = service.checkout(10, version, TERMS, REV)
    assert newer_order != order["id"]
    newer_order = service.order(10, newer_order)
    assert service.pre_checkout(10, newer_order["payload"], 10, "XTR", "q")
    Adventures(store).publish("waffle", {**example(20), "title": "Вафельное сердце, новая версия"})
    path = store.one("PRAGMA database_list")["file"]
    reopened = Store(path)
    try:
        recovered = Commerce(reopened, lambda: 101)
        right = recovered.paid(10, newer_order["payload"], 10, "XTR", "charge")
        assert recovered.right(10, right)["version_id"] == version
        assert recovered.right(10, right)["assigned_at"] is None
        assert recovered.order(10, newer_order["id"])["terms"] == TERMS
        assert recovered.right(20, right) is None
    finally:
        reopened.db.close()


def test_one_right_one_run_free_right_and_refund_isolation(store):
    service, version, order = setup(store)
    child = register(store, store.parent(10)["id"])
    other = register(store, store.parent(10)["id"], "Боря")
    store.write("UPDATE consents SET version=?", TERMS_VERSION)
    assert service.pre_checkout(10, order["payload"], 10, "XTR", "q")
    right = service.paid(10, order["payload"], 10, "XTR", "payment")
    free = service.grant(10, version)
    assert service.save_right_reading(10, right, "familiar")
    assert service.save_right_reading(10, free, "together")
    run = service.assign(10, right, child)
    free_run = service.assign(10, free, other)
    assert run and free_run and free_run != run
    assert service.assign(10, right, other) is None
    assert service.assign(20, right, child) is None
    assert service.assign(10, right, child) == run
    adventures = Adventures(store)
    assert not adventures.can_join(store.owner(10, child), "waffle")
    assert adventures.can_join(store.owner(10, child), "waffle", run)
    assert service.begin_refund("payment") == 10
    assert service.begin_refund("payment") is None
    assert service.finish_refund("payment", "unknown")
    assert not adventures.can_join(store.owner(10, child), "waffle", run)
    assert adventures.can_join(store.owner(10, other), "waffle", free_run)
    assert not service.refunded_event(20, "payment", order["payload"], 10, "XTR")
    assert service.refunded_event(10, "payment", order["payload"], 10, "XTR")
    assert service.order(10, order["id"])["state"] == "refunded"
    assert adventures.run(10, run)["status"] == "cancelled"
    assert adventures.run(10, free_run)["status"] == "draft"
    assert not service.finish_refund("payment", "rejected")


def test_explicit_refund_failure_restores_right_without_second_refund_request(store):
    service, _, order = setup(store)
    assert service.pre_checkout(10, order["payload"], 10, "XTR", "q")
    right = service.paid(10, order["payload"], 10, "XTR", "payment")
    assert service.begin_refund("payment")
    assert service.finish_refund("payment", "rejected")
    assert service.right(10, right)["state"] == "valid"
    assert service.begin_refund("payment") is None


def api_session(api=TEST):
    session = AiohttpSession(api=api)
    session.make_request = AsyncMock(return_value=NS(message_id=600))
    return session


def config():
    return Config("123:fake", -100, frozenset({1}), game_token="456:fake",
                  stars_test=True, purchase_terms=TERMS, support="@test_support")


@pytest.mark.asyncio
async def test_sandbox_only_invoice_no_profile_before_payment_and_dispatch_replay(store):
    service, version, _ = setup(store)
    async with Bot("123:fake", session=api_session(PRODUCTION)) as production:
        ui = Participant(store, production, config())
        await ui.shop.callback(10, f"shop:buy:{version}:{REV}", None)
        production.session.make_request.assert_not_awaited()
    async with Bot("123:fake", session=api_session()) as bot:
        ui = Participant(store, bot, config())
        assert service.choose_reading(10, version, "familiar")
        stamp = service.prepare_offer(10, version, TERMS)
        await ui.shop.callback(10, f"shop:buy:{version}:{stamp}", None)
        sent = bot.session.make_request.await_args.args[1]
        assert isinstance(sent, SendInvoice)
        assert (sent.currency, sent.prices[0].amount, sent.provider_token) == ("XTR", 10, "")
        assert not store.all("SELECT * FROM children")
        dp = dispatcher(store, bot, config())
        user = {"id": 10, "is_bot": False, "first_name": "Test"}
        await dp.feed_update(bot, Update.model_validate({"update_id": 1, "pre_checkout_query": {
            "id": "q", "from": user, "currency": "XTR", "total_amount": 10, "invoice_payload": sent.payload,
        }}))
        assert isinstance(bot.session.make_request.await_args.args[1], AnswerPreCheckoutQuery)
        assert bot.session.make_request.await_args.args[1].ok
        event = Update.model_validate({"update_id": 2, "message": {
            "message_id": 2, "date": 100, "from": user, "chat": {"id": 10, "type": "private"},
            "successful_payment": {"currency": "XTR", "total_amount": 10, "invoice_payload": sent.payload,
                                   "telegram_payment_charge_id": "charge", "provider_payment_charge_id": ""},
        }})
        await dp.feed_update(bot, event)
        last = [c.args[1] for c in bot.session.make_request.await_args_list if isinstance(c.args[1], SendMessage)][-1]
        assert "Кто отправится в приключение?" in last.text
        assert not any(button.text == "Продолжить" for row in last.reply_markup.inline_keyboard for button in row)
        before = bot.session.make_request.await_count
        await dp.feed_update(bot, event)
        assert bot.session.make_request.await_count == before
        await ui.shop.callback(10, f"shop:buy:{version}:{stamp}", None)
        assert store.one("SELECT count(*) FROM orders WHERE state='paid'")[0] == 1
        assert store.one("SELECT count(*) FROM participation_rights")[0] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("role,age,wrong", [("minor", "17", "18"), ("self", "18", "17")])
async def test_paid_registration_resumes_and_gates_consent_by_age(store, role, age, wrong):
    service, version, _ = setup(store)
    right = service.grant(10, version)
    assert service.save_right_reading(10, right, "familiar")
    bot = AsyncMock()
    messages = iter(range(500, 600))

    async def send(*args, **kwargs):
        return NS(message_id=next(messages))

    bot.send_message.side_effect = send
    ui = Participant(store, bot, config())
    await ui.shop.register(10, right, role, None)
    nonce = store.one("SELECT nonce FROM registration")[0]
    await ui.callback(10, f"consent:{nonce}")
    await ui.registration_message(NS(chat=NS(id=10), text="Лис"))
    await ui.open_menu(10)
    await ui.shop.register(10, right, role, None)
    assert store.one("SELECT name FROM registration")[0] == "Лис"
    await ui.registration_message(NS(chat=NS(id=10), text=wrong))
    assert not store.all("SELECT * FROM children")
    await ui.registration_message(NS(chat=NS(id=10), text=age))
    assigned = service.right(10, right)
    assert assigned["run_id"] is not None
    assert store.one("SELECT age FROM children")[0] == int(age)
    assert store.one("SELECT role FROM profile_roles")[0] == role
    assert "Разрешение на общение" in bot.send_message.await_args.args[1]
    assert store.one("SELECT count(*) FROM adventure_runs")[0] == 1
    assert not store.all("SELECT * FROM admin_topics")


def test_rebuild_keeps_v4_routes_children_and_ever_used_ids(tmp_path):
    path = tmp_path / "v4.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA + TWO_BOT_SCHEMA + ADVENTURE_SCHEMA + WIZARD_SCHEMA + PARENT_FLOW_SCHEMA)
        db.executescript("""
            PRAGMA user_version=4;
            INSERT INTO parents(id,telegram_id,active_child) VALUES (1,10,15);
            INSERT INTO children VALUES (15,1,'Лис',9,'shared','active');
            INSERT INTO children VALUES (70,1,'Сокол',7,'shared','pending');
            DELETE FROM children WHERE id=70;
            INSERT INTO message_routes VALUES (10,900,15);
            INSERT INTO admin_topics VALUES (15,-100,101,'ready');
            INSERT INTO consents VALUES (1,15,1,'draft-2',100,NULL);
        """)
    store = Store(path)
    try:
        assert store.one("PRAGMA user_version")[0] == 6
        assert not store.all("PRAGMA foreign_key_check")
        assert store.one("SELECT child_id FROM message_routes WHERE message_id=900")[0] == 15
        store.write("INSERT INTO children(parent_id,name,age,mode) VALUES (1,'Я',42,'shared')")
        assert store.one("SELECT id FROM children WHERE age=42")[0] > 70
    finally:
        store.db.close()


@pytest.mark.asyncio
async def test_payment_survives_telegram_failure_and_remains_visible(store):
    from aiogram.exceptions import TelegramNetworkError

    service, _, order = setup(store)
    assert service.pre_checkout(10, order["payload"], 10, "XTR", "q")
    session = api_session()
    event_payment = NS(invoice_payload=order["payload"], total_amount=10, currency="XTR",
                       telegram_payment_charge_id="proof")
    async with Bot("123:fake", session=session) as bot:
        ui = Participant(store, bot, config())
        session.make_request.side_effect = TelegramNetworkError(
            SendMessage(chat_id=10, text="test"), "offline",
        )
        with pytest.raises(TelegramNetworkError):
            await ui.shop.payment(NS(from_user=NS(id=10), successful_payment=event_payment))
        await ui.shop.payment(NS(from_user=NS(id=10), successful_payment=event_payment))
        new_store = Store(store.one("PRAGMA database_list")["file"])
        try:
            restarted = Participant(new_store, bot, config())
            buttons = restarted.shop.buttons(10)
            assert len(buttons) == 1 and "Начать оформление" in buttons[0][0]
            assert restarted.shop.buttons(20) == []
        finally:
            new_store.db.close()


@pytest.mark.asyncio
async def test_staff_refund_api_requires_authorization_and_calls_once(store):
    from aiogram.methods import RefundStarPayment

    service, _, order = setup(store)
    assert service.pre_checkout(10, order["payload"], 10, "XTR", "q")
    assert service.paid(10, order["payload"], 10, "XTR", "proof")
    session = api_session()
    session.make_request.return_value = True
    async with Bot("123:fake", session=session) as bot:
        ui = Participant(store, bot, config())
        msg = NS(answer=AsyncMock())
        command = NS(args="proof")
        admin = NS(authorized=AsyncMock(return_value=False))
        await ui.shop.refund(msg, command, admin)
        session.make_request.assert_not_awaited()
        admin.authorized.return_value = True
        await ui.shop.refund(msg, command, admin)
        await ui.shop.refund(msg, command, admin)
        calls = [c.args[1] for c in session.make_request.await_args_list]
        assert len(calls) == 1 and isinstance(calls[0], RefundStarPayment)
        assert calls[0].user_id == 10
        assert store.one("SELECT state FROM refunds WHERE charge_id='proof'")[0] == "confirmed"
