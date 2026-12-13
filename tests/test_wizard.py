from datetime import UTC, date, datetime
from types import SimpleNamespace as NS

import pytest

from bot.config import Config
from bot.enrollment import Enrollment, child_labels
from bot.participant import Participant
from bot.storage import Store
from test_adventures import QUESTIONS, setup
from test_registration import register, store  # noqa: F401


class Message:
    def __init__(self, bot, text, **kwargs):
        self.bot = bot
        self.message_id = len(bot.messages) + 1
        self.text = text
        self.reply_markup = kwargs.get("reply_markup")

    async def edit_text(self, text, **kwargs):
        self.text = text
        self.reply_markup = kwargs.get("reply_markup")
        return self

    async def edit_reply_markup(self, reply_markup=None):
        self.reply_markup = reply_markup
        return self

    def button(self, label):
        return next(b.callback_data for row in self.reply_markup.inline_keyboard for b in row if b.text.startswith(label))


class Bot:
    def __init__(self):
        self.messages = []

    async def send_message(self, chat, text, **kwargs):
        msg = Message(self, text, **kwargs)
        self.messages.append(msg)
        return msg


def ui_for(store, service, bot=None):
    ui = Participant(store, bot or Bot(), Config("123:test", -100, frozenset({1}), game_token="456:test"))
    ui.adventures.service = service
    return ui


async def press(ui, label, msg=None):
    source = msg or ui.bot.messages[-1]
    await ui.callback(10, source.button(label), source)
    return ui.bot.messages[-1]


@pytest.mark.asyncio
async def test_individual_wizard_back_and_resume_after_reopen(store):
    service, version, one, _, _, now = setup(store, QUESTIONS)
    ui = ui_for(store, service)
    await ui.adventures.card(10, version, None)
    assert "<b>Путешествие</b>" in ui.bot.messages[-1].text
    await press(ui, "Для одного ребёнка")
    await press(ui, "Лис")
    run = service.open_for(one, service.catalog()[0]["product_id"])["id"]
    assert "Шаг 2 из 5" in ui.bot.messages[-1].text
    await press(ui, "Продолжить анкету")
    source = ui.bot.messages[-1]
    old = source.button("Да")
    await press(ui, "Пока нет")
    current = ui.bot.messages[-1]
    assert "Можно выбрать несколько" in current.text
    await ui.callback(10, old, current)
    assert not store.one("SELECT 1 FROM adventure_answers WHERE question_key='choices'")
    await press(ui, "Фонарь", current)
    await press(ui, "Карту", current)
    await press(ui, "Готово", current)
    marker = current
    await press(ui, "Пропустить", marker)
    assert any("Шаг 3 из 5" in msg.text for msg in ui.bot.messages)
    path = store.one("PRAGMA database_list")["file"]
    reopened = Store(path)
    try:
        from bot.adventures import Adventures

        resumed = ui_for(reopened, Adventures(reopened, lambda: now[0]))
        await resumed.adventures.details(10, run)
        assert "Шаг 3 из 5" in resumed.bot.messages[-1].text
        await press(resumed, "Разрешаю")
        assert "Когда вам удобно начать?" in resumed.bot.messages[-1].text
        await press(resumed, "Сегодня")
        await press(resumed, "Москва")
        await press(resumed, "Завтра")
        assert "Шаг 5 из 5" in resumed.bot.messages[-1].text
        await press(resumed, "Назад к дате")
        assert "Выбрано:" in resumed.bot.messages[-1].text
        await press(resumed, "Завтра")
        await press(resumed, "В чате родителя")
        assert resumed.adventures.service.run(10, run)["status"] == "ready"
        assert "Осталось подключить чат" in resumed.bot.messages[-1].text
    finally:
        reopened.db.close()


@pytest.mark.asyncio
async def test_family_registration_return_and_next_child_automatic(store):
    service, version, first, second, _, _ = setup(store, [QUESTIONS[0]])
    ui = ui_for(store, service)
    await ui.adventures.pick(10, version, "f", None)
    await press(ui, "Лис")
    await press(ui, "Добавить ребёнка")
    token = store.one("SELECT nonce FROM registration")[0]
    await ui.callback(10, f"consent:{token}")
    for value in ("Лис", "9"):
        await ui.registration_message(NS(chat=NS(id=10), text=value))
    assert "отличительное" in ui.bot.messages[-1].text
    await press(ui, "Оставить как есть")
    assert "Шаг 1 из 5" in ui.bot.messages[-1].text
    assert ui.bot.messages[-1].button("✓ Лис")
    assert ui.bot.messages[-1].button("Лис, 9 лет · профиль 2")
    await press(ui, "Сова")
    await press(ui, "Подтвердить состав")
    await press(ui, "Продолжить анкету")
    await press(ui, "Да")
    assert "Сова" in ui.bot.messages[-1].text
    assert "Анкета заполнена" in ui.bot.messages[-1].text
    await press(ui, "Пока нет")
    assert "Разрешение на контакт" in ui.bot.messages[-1].text
    assert store.one("SELECT count(*) FROM adventure_answers")[0] == 2


def test_change_family_invalidates_permission_and_stale_link(store):
    service, version, first, second, _, _ = setup(store)
    extra = register(store, store.parent(10)["id"], "Сокол")
    service.access.change("grant", extra, "castle", 3)
    flow = Enrollment(service)
    created = flow.pick(10, version, "family")
    assert flow.select(10, created["nonce"], first) is None
    assert flow.select(10, flow.selection(10)["nonce"], second) is None
    run, _ = flow.confirm_selection(10, flow.selection(10)["nonce"])
    assert flow.permit(service.run(10, run))
    store.write("INSERT INTO parent_zones VALUES (10,'Asia/Vladivostok')")
    assert flow.save_date(10, run, flow.day(10, 0))
    stale = flow.flow(run)["nonce"]
    chosen = flow.pick(10, version, "family", run)
    flow.select(10, chosen["nonce"], extra)
    assert flow.confirm_selection(10, flow.selection(10)["nonce"])[0] == run
    assert flow.flow(run)["permission"] is None
    assert not flow.finish(10, run, "shared", stale)
    assert flow.permit(service.run(10, run))
    assert flow.save_date(10, run, flow.day(10, 0))
    assert flow.finish(10, run, "shared", flow.flow(run)["nonce"])
    token = service.issue(10, run, "shared")
    assert flow.reopen(10, run, service.run(10, run)["connection_revision"])
    assert not service.redeem(token, 10, 456)


@pytest.mark.asyncio
async def test_delete_draft_confirmation_and_ownership(store):
    service, version, first, second, _, _ = setup(store)
    one = service.begin(10, version, first, "individual")
    other = service.begin(10, version, second, "individual")
    ui = ui_for(store, service)
    await ui.adventures.details(10, one)
    await press(ui, "Удалить черновик")
    msg = ui.bot.messages[-1]
    stale = msg.button("Удалить черновик")
    await press(ui, "Назад")
    await ui.callback(10, stale, msg)
    assert service.run(10, one)
    await ui.adventures.details(10, one)
    await press(ui, "Удалить черновик")
    confirmed = ui.bot.messages[-1].button("Удалить черновик")
    _, _, ident, stamp = confirmed.split(":")
    assert not ui.adventures.wizard.state.delete(20, int(ident), stamp)
    await press(ui, "Удалить черновик")
    assert not service.run(10, one)
    assert service.run(10, other)
    assert store.owner(10, first)


def test_local_day_and_duplicate_labels(store):
    service, version, first, _, _, now = setup(store)
    second = register(store, store.parent(10)["id"], "ЛИС")
    flow = Enrollment(service)
    labels = child_labels(store.all("SELECT * FROM children WHERE parent_id=(SELECT id FROM parents WHERE telegram_id=10) ORDER BY id"))
    assert labels[first].endswith("профиль 1") and labels[second].endswith("профиль 2")
    assert "№" not in labels[first]
    now[0] = int(datetime(2026, 12, 13, 22, tzinfo=UTC).timestamp())
    store.write("INSERT INTO parent_zones VALUES (10,'Europe/Moscow')")
    assert flow.day(10, 0) == date(2026, 12, 14)
    assert flow.day(10, 1) == date(2026, 12, 15)


def test_v2_upgrade_keeps_partial_answers_and_retires_previous_buttons(tmp_path):
    import sqlite3

    from bot.adventure_schema import SCHEMA as ADVENTURE_SCHEMA
    from bot.adventures import Adventures
    from bot.storage import SCHEMA, TWO_BOT_SCHEMA

    path = tmp_path / "version-two.sqlite"
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA + TWO_BOT_SCHEMA + ADVENTURE_SCHEMA + "PRAGMA user_version=2;")
        db.execute("INSERT INTO parents(id,telegram_id) VALUES (1,10)")
        db.execute("INSERT INTO children(id,parent_id,name,age,mode) VALUES (1,1,'Лис',9,'shared')")
        db.execute("INSERT INTO consents VALUES (1,1,1,'draft-2',10,NULL)")
        db.execute("INSERT INTO products VALUES (1,'test','Тест')")
        db.execute("INSERT INTO entitlements VALUES (1,1,1,10,999999,NULL)")
        from test_adventures import content
        import json

        db.execute("INSERT INTO adventure_versions VALUES (1,1,1,'Тест',?)", (json.dumps(content(questions=QUESTIONS)),))
        db.execute("INSERT INTO adventure_runs(id,parent_id,version_id,kind,mode,created_at) VALUES (1,1,1,'individual','shared',10)")
        db.execute("INSERT INTO adventure_members VALUES (1,1)")
        db.execute("INSERT INTO adventure_answers VALUES (1,1,'read','1')")
        db.execute("INSERT INTO parent_prompts VALUES (10,500,1,1,'choice','old')")
    updated = Store(path)
    try:
        flow = Enrollment(Adventures(updated, lambda: 100))
        assert updated.one("PRAGMA user_version")[0] == 3
        assert flow.question_rows(1) == {(1, "read"): 1}
        assert flow.missing(flow.service.run(10, 1))[1]["key"] == "choices"
        assert updated.one("SELECT action FROM parent_prompts WHERE message_id=500")[0] == "closed"
        assert not updated.all("PRAGMA foreign_key_check")
    finally:
        updated.db.close()


def test_access_labels_distinguish_missing_and_expired(store):
    service, _, first, second, _, now = setup(store)
    flow = Enrollment(service)
    assert not flow.access_reason(store.owner(10, first), "castle")
    assert "пока не открыт" in flow.access_reason(store.owner(10, second), "other")
    now[0] += 3 * 86400
    assert "закончился" in flow.access_reason(store.owner(10, first), "castle")
