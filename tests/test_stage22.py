from types import SimpleNamespace as NS
from urllib.parse import parse_qs, urlparse

import pytest
from aiogram import Bot
from aiogram.methods import CopyMessage, GetChat, GetMe, SendMessage
from aiogram.types import Update

from bot.__main__ import dispatcher
from bot.adventures import Adventures
from bot.config import Config
from bot.enrollment import Enrollment
from bot.participant import Participant
from bot.storage import Store
from test_adventures import content, setup
from test_registration import register, store  # noqa: F401
from test_two_bots import session_for


def event(update_id, text, *, user=10, reply=None, sender=123):
    chat = {"id": user, "type": "private"}
    data = {"message_id": 1000 + update_id, "chat": chat, "date": 1700000000, "text": text,
            "from": {"id": user, "is_bot": False, "first_name": "User"}}
    if reply is not None:
        data["reply_to_message"] = {
            "message_id": reply, "chat": chat, "date": 1700000000,
            "from": {"id": sender, "is_bot": True, "first_name": "Bot"}, "text": "Вопрос",
        }
    return Update.model_validate({"update_id": update_id, "message": data})


def response_session():
    counter = iter(range(2000, 3000))

    async def telegram(bot, method, **kwargs):
        if isinstance(method, GetMe):
            return NS(username="test_cat")
        if isinstance(method, GetChat):
            return NS(username="test_child")
        return NS(message_id=next(counter))

    return session_for(telegram)


def copies(bot):
    return [call.args[1] for call in bot.session.make_request.await_args_list if isinstance(call.args[1], CopyMessage)]


@pytest.mark.asyncio
async def test_parent_text_never_falls_through_to_other_child_with_two_runs_and_restart(store):
    service, version, first, second, _, _ = setup(store)
    store.write("UPDATE entitlements SET ends_at=9999999999")
    store.write("UPDATE children SET status='active'")
    store.write("UPDATE admin_topics SET state='ready',thread_id=101 WHERE child_id=?", first)
    store.write("UPDATE admin_topics SET state='ready',thread_id=102 WHERE child_id=?", second)
    store.write("INSERT INTO message_routes VALUES (10,80,?)", first)
    store.write("INSERT INTO message_routes VALUES (10,81,?)", second)
    store.write("INSERT INTO pending_routes VALUES (10,999)")
    one = service.begin(10, version, first, "individual")
    two = service.begin(10, version, second, "individual")
    assert one != two
    flow = Enrollment(service)
    flow.ensure(service.run(10, two))
    flow.move(two, 3)
    assert flow.permit(service.run(10, two))
    config = Config("123:test", -100, frozenset({1}))
    path = store.one("PRAGMA database_list")["file"]
    async with Bot(config.token, session=response_session()) as bot:
        ui = Participant(store, bot, config)
        await ui.adventures.ask(10, "Введите дату", "wizard_date", run=two, item=flow.flow(two)["nonce"])
        request = store.one("SELECT message_id FROM parent_prompts WHERE run_id=?", two)[0]
        dp = dispatcher(store, bot, config)
        await dp.feed_update(bot, event(1, "Белград", reply=request))
        await dp.feed_update(bot, event(2, "Belgrade"))
        await dp.feed_update(bot, event(3, "явный Reply во время анкеты", reply=80))
        assert not copies(bot)
        assert flow.flow(two)["step"] == 4
        reopened = Store(path)
        try:
            dp = dispatcher(reopened, bot, config)
            await dp.feed_update(bot, event(4, "24.12.2099"))
            assert Enrollment(Adventures(reopened)).flow(two)["local_date"] == "2099-12-24"
            await dp.feed_update(bot, event(5, "/menu"))
            assert bot.session.make_request.await_args.args[1].text == "С чего начнём?"
            await dp.feed_update(bot, event(6, "Александрино"))
            await dp.feed_update(bot, event(7, "Заметка", reply=request))
            await dp.feed_update(bot, event(8, "Неизвестное сообщение", reply=700))
            await dp.feed_update(bot, event(9, "Чужой отправитель", reply=80, sender=456))
            routed_button = Update.model_validate({
                "update_id": 19,
                "callback_query": {"id": "old-route", "from": {"id": 10, "is_bot": False, "first_name": "User"},
                                   "chat_instance": "stage22", "message": event(19, "Старая кнопка").message,
                                   "data": f"route:999:{first}"},
            })
            await dp.feed_update(bot, routed_button)
            assert not copies(bot)
            await dp.feed_update(bot, event(10, "Ответ в прежнюю переписку", reply=81))
            assert [msg.message_thread_id for msg in copies(bot)] == [102]
            reopened.write("DELETE FROM chat_bindings WHERE child_id=?", second)
            await dp.feed_update(bot, event(11, "Ответ после отключения", reply=81))
            assert [msg.message_thread_id for msg in copies(bot)] == [102]
        finally:
            reopened.db.close()


@pytest.mark.asyncio
async def test_new_registration_saves_after_valid_age_and_returns_to_selection(store):
    service = Adventures(store)
    version = service.publish("new", content())
    config = Config("123:test", -100, frozenset({1}), game_token="456:test")
    async with Bot(config.token, session=response_session()) as bot:
        ui = Participant(store, bot, config)
        store.parent(10)
        await ui.adventures.pick(10, version, "i", None)
        pick = ui.adventures.wizard.state.selection(10)
        await ui.callback(10, f"wiz:child:{pick['nonce']}")
        nonce = store.one("SELECT nonce FROM registration")[0]
        await ui.callback(10, f"consent:{nonce}")
        dp = dispatcher(store, bot, config)
        for i, value in enumerate(("Александрино", "Белград", "/menu", "11"), 1):
            await dp.feed_update(bot, event(i, value))
        assert not store.all("SELECT * FROM children")
        await ui.callback(10, "add")
        await dp.feed_update(bot, event(5, "11"))
        assert store.one("SELECT name,age FROM children")["name"] == "Александрино"
        assert "Шаг 1 из 5" in bot.session.make_request.await_args.args[1].text
        assert not copies(bot)


@pytest.mark.asyncio
async def test_conflicting_family_draft_does_not_steal_individual_selection(store):
    service, version, first, second, _, _ = setup(store)
    family = service.begin(10, version, first, "family")
    assert service.add_member(10, family, second)
    config = Config("123:test", -100, frozenset({1}))
    async with Bot(config.token, session=response_session()) as bot:
        ui = Participant(store, bot, config)
        ui.adventures.service = service
        await ui.adventures.pick(10, version, "i", None)
        pick = ui.adventures.wizard.state.selection(10)
        await ui.callback(10, f"wiz:sel:{pick['nonce']}:{first}")
        response = [call.args[1] for call in bot.session.make_request.await_args_list
                    if isinstance(call.args[1], SendMessage)][-1]
        assert "семейном прохождении" in response.text
        labels = [b.text for line in response.reply_markup.inline_keyboard for b in line]
        assert "Открыть семейное приключение" in labels
        assert "Продолжить оформление" not in labels
        assert store.one("SELECT count(*) FROM adventure_runs")[0] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["shared", "separate"])
async def test_url_invite_success_replay_expiry_and_revocation(store, mode):
    service, version, first, _, _, now = setup(store)
    store.write("UPDATE entitlements SET ends_at=9999999999")
    run = service.begin(10, version, first, "individual")
    assert service.set_mode(10, run, mode)
    assert service.finish_form(10, run)
    expiry = service.issue(10, run, mode)
    now[0] += 86401
    user = 10 if mode == "shared" else 30
    assert service.redeem(expiry, user, 456) is None
    config = Config("123:test", -100, frozenset({1}), game_token="456:test")
    async with Bot(config.token, session=response_session()) as parent:
        async with Bot(config.game_token, session=response_session()) as game:
            ui = Participant(store, parent, config, game)
            await ui.adventures.offer_connection(10, run)
            sent = parent.session.make_request.await_args.args[1]
            assert isinstance(sent, SendMessage)
            assert "Ожидает подключения" in sent.text and "https://" not in sent.text
            url = sent.reply_markup.inline_keyboard[0][0].url
            if mode == "separate":
                url = parse_qs(urlparse(url).query)["url"][0]
            payload = parse_qs(urlparse(url).query)["start"][0]
            token = payload.removeprefix("adventure_")
            dp = dispatcher(store, parent, config, game)
            if mode == "shared":
                await dp.feed_update(game, event(1, f"/start {payload}", user=20))
                assert not store.all("SELECT * FROM adventure_connections")
            await dp.feed_update(game, event(2, f"/start {payload}", user=user))
            if mode == "separate":
                assert not store.all("SELECT * FROM adventure_connections")
                assert not [c for c in game.session.make_request.await_args_list if isinstance(c.args[1], SendMessage)]
                request = store.one("SELECT request FROM adventure_invites WHERE run_id=?", run)[0]
                assert not service.decide(20, request, True, 456)
                await ui.callback(10, f"ad:yes:{request}")
                notices = [call.args[1].text for call in parent.session.make_request.await_args_list
                           if isinstance(call.args[1], SendMessage)]
                assert any("просит подключение" in text for text in notices)
                assert any("Готово! Чат с Чёрным Котом подключён." in text for text in notices)
            letters = [c.args[1] for c in game.session.make_request.await_args_list if isinstance(c.args[1], SendMessage)]
            assert len(letters) == 1 and letters[0].chat_id == user
            assert service.run(10, run)["status"] == "ready"
            assert service.link_state(token, user, 456) == "connected"
            count = parent.session.make_request.await_count
            await dp.feed_update(game, event(3, f"/start {payload}", user=user))
            assert parent.session.make_request.await_count == count
            assert service.disconnect(10, run)
            assert service.link_state(token, user, 456) is None
            await dp.feed_update(game, event(4, f"/start {payload}", user=user))
            assert not store.all("SELECT * FROM adventure_connections")


@pytest.mark.asyncio
async def test_configures_standard_telegram_command_button():
    from unittest.mock import AsyncMock

    from aiogram.types import BotCommandScopeAllPrivateChats, MenuButtonCommands

    from bot.__main__ import configure_parent_menu

    bot = AsyncMock()
    await configure_parent_menu(bot)
    assert isinstance(bot.set_chat_menu_button.await_args.kwargs["menu_button"], MenuButtonCommands)
    assert isinstance(bot.set_my_commands.await_args.kwargs["scope"], BotCommandScopeAllPrivateChats)
    assert [command.command for command in bot.set_my_commands.await_args.args[0]] == ["start", "menu", "terms", "paysupport"]


def test_upgrade_from_v3_keeps_pending_calendar_and_closes_city_prompt(store):
    service, version, first, _, _, _ = setup(store)
    run = service.begin(10, version, first, "individual")
    flow = Enrollment(service)
    flow.ensure(service.run(10, run))
    flow.move(run, 3)
    assert flow.permit(service.run(10, run))
    store.write("UPDATE adventure_wizards SET pending_date='2099-12-24' WHERE run_id=?", run)
    store.write("INSERT INTO parent_prompts VALUES (10,500,NULL,?,'zone','old')", run)
    for name in ("reading_choices", "adventure_intro_attempts"):
        store.write(f"DROP TABLE {name}")
    for name in ("purchase_intents", "orders", "participation_rights"):
        store.write(f"ALTER TABLE {name} DROP COLUMN reading")
    store.write("ALTER TABLE adventure_wizards DROP COLUMN calendar_selected")
    store.write("PRAGMA user_version=3")
    reopened = Store(store.one("PRAGMA database_list")["file"])
    try:
        migrated = Enrollment(Adventures(reopened))
        assert reopened.one("PRAGMA user_version")[0] == 6
        assert (migrated.flow(run)["step"], migrated.flow(run)["local_date"]) == (5, "2099-12-24")
        assert migrated.flow(run)["permission"]
        assert reopened.one("SELECT action FROM parent_prompts WHERE chat_id=10 AND message_id=500")[0] == "closed"
        assert not reopened.all("PRAGMA foreign_key_check")
    finally:
        reopened.db.close()
