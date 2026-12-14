import logging
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse

import pytest
from aiogram import Bot
from aiogram.methods import SendMessage, SendPhoto

from bot.__main__ import dispatcher
from bot.adventures import Adventures
from bot.commerce import Commerce
from bot.config import Config
from bot.enrollment import Enrollment
from bot.participant import Participant
from bot.storage import Store
from bot.terms import INTRO
from test_commerce import REV, TERMS, example
from test_stage22 import event, response_session
from test_registration import register, store  # noqa: F401
from test_wizard import Bot as MockUIBot, press


def parent_config(photo=""):
    return Config("123:fake", -100, frozenset({1}), game_token="456:fake", hosts_photo=photo)


def sent(bot):
    return [call.args[1] for call in bot.session.make_request.await_args_list
            if isinstance(call.args[1], (SendMessage, SendPhoto))]


def menu_labels(markup):
    return [button.text for row in markup.inline_keyboard for button in row]


@pytest.mark.asyncio
@pytest.mark.parametrize("photo", ["", "hosts-photo"])
async def test_first_start_one_exact_parent_letter_and_returning_menu(store, photo):
    config = parent_config(photo)
    async with Bot(config.token, session=response_session()) as bot:
        dp = dispatcher(store, bot, config)
        await dp.feed_update(bot, event(1, "/start"))
        assert len(sent(bot)) == 1
        first = sent(bot)[0]
        text = first.caption if photo else first.text
        assert isinstance(first, SendPhoto if photo else SendMessage)
        assert text == Path("bot/hosts_intro.txt").read_text(encoding="utf-8").strip()
        assert text.startswith("Здравствуйте! Мы Инна и Юля.")
        assert INTRO not in text
        assert menu_labels(first.reply_markup) == ["Выбрать приключение", "Мои приключения", "Моя семья"]
        await dp.feed_update(bot, event(2, "/START"))
        assert len(sent(bot)) == 2 and sent(bot)[-1].text == "С чего начнём?"


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/start", "/menu"])
@pytest.mark.parametrize("step", [1, 2, 3, 4, 5])
async def test_menu_from_each_step_preserves_draft_and_diagnoses_without_data(store, step, command, caplog):
    service = Adventures(store)
    child_id = register(store, store.parent(10)["id"])
    version = service.publish("legacy", {**example(), "commercial": False})
    assert service.access.change("grant", child_id, "legacy", 30)
    run = service.begin(10, version, child_id, "individual")
    assert service.answer(10, run, child_id, "read", 0)
    wizard = Enrollment(service)
    wizard.ensure(service.run(10, run))
    wizard.move(run, step)
    previous = wizard.flow(run)["nonce"]
    store.write("UPDATE parents SET welcomed=1 WHERE telegram_id=10")
    store.write("INSERT INTO parent_prompts VALUES (10,500,?,?,'answer','test-private-data')", child_id, run)
    config = parent_config()
    async with Bot(config.token, session=response_session()) as bot:
        dp = dispatcher(store, bot, config)
        with caplog.at_level(logging.INFO, logger="chepuhandria"):
            await dp.feed_update(bot, event(1, command))
        assert sent(bot)[-1].text == "С чего начнём?"
        assert wizard.flow(run)["step"] == step
        assert wizard.flow(run)["nonce"] != previous
        assert wizard.question_rows(run)[(child_id, "read")] == 0
        assert store.one("SELECT action FROM parent_prompts WHERE message_id=500")[0] == "closed"
        assert "parent.menu.rendered" in caplog.text
        assert "test-private-data" not in caplog.text and config.token not in caplog.text


@pytest.mark.asyncio
async def test_commercial_card_and_free_offline_path_with_restart(store):
    config = parent_config()
    bot = MockUIBot()
    game = NS(id=456, me=AsyncMock(return_value=NS(username="test_cat")), send_message=AsyncMock())
    ui = Participant(store, bot, config, game)
    store.bind_bots(123, 456)
    data = example()
    data["questions"].append({"key": "idea", "text": "Что Вам особенно нравится в книгах?",
                              "type": "single", "options": ["Герои", "Приключения"]})
    version = ui.adventures.service.publish("waffle", data)
    await ui.start(10)
    await press(ui, "Выбрать приключение")
    assert "Выберите книжное приключение" in bot.messages[-1].text
    await press(ui, "Вафельное сердце")
    card = bot.messages[-1]
    assert card.text.count("Вафельное сердце") == 1 and card.text.count("Мария Парр") == 1
    assert "Участник приключения уже знаком с этой книгой?" in card.text
    assert menu_labels(card.reply_markup) == ["Уже читали", "Пока не читали", "Назад"]
    stale = card.button("Уже читали")
    await press(ui, "Пока не читали")
    assert "спойлеры" in bot.messages[-1].text
    await ui.callback(10, stale, card)
    assert ui.shop.service.reading_choice(10, version) == "together"

    right = ui.shop.service.grant(10, version)
    await ui.open_menu(10)
    await press(ui, "Мои приключения")
    await press(ui, "Начать оформление")
    await press(ui, "Пока не читали")
    assert "спойлеры" in bot.messages[-1].text
    await press(ui, "Назад")
    await press(ui, "Уже читали")
    assert "Кто отправится в приключение?" in bot.messages[-1].text
    await press(ui, "Мой ребёнок")
    await press(ui, "Согласен")
    await ui.registration_message(NS(chat=NS(id=10), text="Лис"))
    await ui.registration_message(NS(chat=NS(id=10), text="9"))
    assert "Что Вам особенно нравится" in bot.messages[-1].text
    assigned = ui.shop.service.right(10, right)
    assert assigned["reading"] == "familiar"
    run = assigned["run_id"]
    assert ui.adventures.service.run(10, run)["reading"] == "familiar"
    assert not store.all("SELECT * FROM orders")
    await ui.open_menu(10)

    reopened = Store(store.one("PRAGMA database_list")["file"])
    try:
        resumed = Participant(reopened, bot, config, game)
        await press(resumed, "Мои приключения")
        await press(resumed, "Продолжить оформление")
        assert "Что Вам особенно нравится" in bot.messages[-1].text
        await press(resumed, "Герои")
        await press(resumed, "Разрешаю")
        await press(resumed, "Как можно скорее")
        await press(resumed, "В моём Telegram")
        link = bot.messages[-1].reply_markup.inline_keyboard[0][0].url
        payload = parse_qs(urlparse(link).query)["start"][0]
        game.send_message.assert_not_awaited()
        await resumed.adventures.game_start(10, payload)
        await resumed.adventures.game_start(10, payload)
        game.send_message.assert_awaited_once_with(10, INTRO)
        assert resumed.adventures.service.run(10, run)["status"] == "ready"
        assert "Ждёт начала" in bot.messages[-1].text
        assert reopened.one("SELECT count(*) FROM adventure_runs")[0] == 1
    finally:
        reopened.db.close()


def test_checkout_keeps_reading_on_the_purchased_version(store):
    store.parent(10)
    commerce = Commerce(store)
    service = Adventures(store)
    base = service.publish("waffle", example())
    assert commerce.choose_reading(10, base, "familiar")
    old_intent = commerce.prepare_offer(10, base, TERMS)
    old = commerce.order(10, commerce.checkout(10, base, TERMS, old_intent, once=True))
    assert commerce.choose_reading(10, base, "together")
    assert not commerce.pre_checkout(10, old["payload"], 10, "XTR", "old-query")
    stamp = commerce.prepare_offer(10, base, TERMS)
    order = commerce.order(10, commerce.checkout(10, base, TERMS, stamp, once=True))
    assert commerce.pre_checkout(10, order["payload"], 10, "XTR", "new-query")
    service.publish("waffle", example(20))
    right = commerce.paid(10, order["payload"], 10, "XTR", "test-charge")
    assert commerce.right(10, right)["reading"] == "together"
    assert commerce.right(10, right)["version_id"] == base


@pytest.mark.asyncio
async def test_menu_and_start_from_closed_sales_card_with_free_adventure(store):
    config = parent_config()
    version = Adventures(store).publish("waffle", example())
    store.parent(10)
    store.write("UPDATE parents SET welcomed=1 WHERE telegram_id=10")
    right = Commerce(store).grant(10, version)
    async with Bot(config.token, session=response_session()) as bot:
        ui = Participant(store, bot, config)
        for ident, command in enumerate(("/menu", "/start"), 1):
            await ui.adventures.card(10, version, None)
            assert "Участник приключения уже знаком с этой книгой?" in sent(bot)[-1].text
            dp = dispatcher(store, bot, config)
            await dp.feed_update(bot, event(ident, command))
            assert sent(bot)[-1].text == "С чего начнём?"
        await ui.adventures.list_runs(10, False)
        assert any(label.startswith("Начать оформление") for label in menu_labels(sent(bot)[-1].reply_markup))
        assert Commerce(store).right(10, right)["assigned_at"] is None


def test_v5_migration_preserves_purchase_history_answers_and_drafts(store):
    service = Adventures(store)
    commerce = Commerce(store)
    child = register(store, store.parent(10)["id"])
    store.write("UPDATE consents SET version='draft-2'")
    factory = {**example(), "commercial": False}
    old = service.publish("old", factory)
    assert service.access.change("grant", child, "old", 30)
    run = service.begin(10, old, child, "individual")
    assert service.answer(10, run, child, "read", 1)
    Enrollment(service).ensure(service.run(10, run))
    commercial = service.publish("waffle", example())
    order = commerce.order(10, commerce.checkout(10, commercial, TERMS, REV))
    assert commerce.pre_checkout(10, order["payload"], 10, "XTR", "test-query")
    right = commerce.paid(10, order["payload"], 10, "XTR", "test-charge")
    for name in ("reading_choices", "adventure_intro_attempts"):
        store.write(f"DROP TABLE {name}")
    for name in ("purchase_intents", "orders", "participation_rights"):
        store.write(f"ALTER TABLE {name} DROP COLUMN reading")
    store.write("PRAGMA user_version=5")
    migrated = Store(store.one("PRAGMA database_list")["file"])
    try:
        assert migrated.one("PRAGMA user_version")[0] == 6
        assert Commerce(migrated).right(10, right)["version_id"] == commercial
        assert Commerce(migrated).right(10, right)["reading"] is None
        assert migrated.one("SELECT charge_id FROM payments")["charge_id"] == "test-charge"
        assert Enrollment(Adventures(migrated)).question_rows(run) == {(child, "read"): 1}
        assert migrated.owner(10, child)
        assert migrated.one("SELECT status FROM adventure_runs WHERE id=?", run)[0] == "draft"
        assert not migrated.all("PRAGMA foreign_key_check")
    finally:
        migrated.db.close()
