import sqlite3
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import EditForumTopic, SendMessage

from bot.storage import Store
from bot.terms import TERMS, TERMS_VERSION
from bot.topics import sync_topic_titles
from bot.welcome import welcome_child
from test_messaging import private, setup, staff
from test_registration import register, store  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize("activate_first", [True, False])
async def test_child_welcome_once_when_both_conditions_met(store, activate_first):
    bot, ui, _, admin, child, _ = setup(store)
    admin.config = ui.config = replace(ui.config, video="fictional_video")
    bot.get_chat_member.return_value = NS(status="administrator")
    bot.get_chat.return_value = NS(username="test_child")
    bot.send_video.return_value = NS(message_id=502)
    ui.invitations.set_mode(10, child, "separate")
    invite = ui.invitations.issue(10, child)

    # The parent cannot consume the invitation.
    await ui.start(10, f"invite_{invite}")
    assert "для отдельного аккаунта ребёнка" in bot.send_message.await_args.args[1]
    await ui.start(20, f"invite_{invite}")
    request = store.one("SELECT request_id FROM invitations")[0]
    prompt = AsyncMock()
    if activate_first:
        await admin.handle(staff(101, "/activate"))
    assert not store.one("SELECT * FROM child_welcomes")
    await ui.callback(10, f"approve:{request}", prompt)
    prompt.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
    if not activate_first:
        assert not store.one("SELECT * FROM child_welcomes")
        await admin.handle(staff(101, "/activate"))
    await admin.handle(staff(101, "/activate"))
    await ui.start(20, f"invite_{invite}")
    assert bot.send_message.await_args.args == (20, "Этот аккаунт уже подключён.")
    await ui.start(20)
    assert not store.one("SELECT id FROM parents WHERE telegram_id=20")
    await ui.start(90, f"invite_{invite}")
    assert "недоступно" in bot.send_message.await_args.args[1]
    bot.send_video.assert_not_awaited()
    welcome = [call.args[1] for call in bot.send_message.await_args_list if "к Вам обращается" in call.args[1]]
    assert len(welcome) == 1 and "Лис" in welcome[0]
    assert store.one("SELECT child_id FROM message_routes WHERE chat_id=20 AND message_id=501")[0] == child


@pytest.mark.asyncio
async def test_unknown_welcome_delivery_is_not_repeated_after_reopen(store):
    bot, ui, _, _, child, _ = setup(store)
    store.write("UPDATE children SET status='active' WHERE id=?", child)
    bot.send_message.side_effect = TelegramNetworkError(SendMessage(chat_id=10, text="test"), "timeout")
    await welcome_child(store, bot, ui.config, child)
    copied = Store(store.one("PRAGMA database_list")["file"])
    try:
        await welcome_child(copied, bot, ui.config, child)
    finally:
        copied.db.close()
    bot.send_message.assert_awaited_once()
    bot.send_video.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("media", ["text", "photo", "video", "voice", "video_note"])
async def test_both_sides_copy_reply_with_no_child_header(store, media):
    bot, ui, messages, admin, child, _ = setup(store)
    ui.invitations.set_mode(10, child, "separate")
    invite = ui.invitations.issue(10, child)
    request = ui.invitations.claim(invite, 20)["request_id"]
    ui.invitations.decide(10, request, True)
    store.write("UPDATE children SET status='active' WHERE id=?", child)
    messages.remember(20, 60, child)
    bot.copy_message.side_effect = [NS(message_id=77), NS(message_id=78)]
    bot.get_chat_member.return_value = NS(status="administrator")

    incoming = private(media, reply=NS(message_id=60))
    incoming.chat.id = 20
    await messages.from_player(incoming)
    assert bot.copy_message.await_args.args == (-100, 20, 44)
    assert bot.copy_message.await_args.kwargs == {"message_thread_id": 101, "protect_content": True}
    await admin.handle(staff(101, None, reply=NS(message_id=77, message_thread_id=101), media=media))
    assert bot.copy_message.await_args.args == (20, -100, 55)
    assert not bot.copy_message.await_args.kwargs
    bot.send_message.assert_not_awaited()
    assert store.one("SELECT child_id FROM message_routes WHERE chat_id=20 AND message_id=78")[0] == child


@pytest.mark.asyncio
async def test_families_and_internal_staff_messages_are_isolated(store):
    bot, _, messaging, admin, child, _ = setup(store)
    other = register(store, store.parent(30)["id"], "Сова")
    store.write("UPDATE admin_topics SET state='ready', thread_id=103 WHERE child_id=?", other)
    store.write("UPDATE children SET status='active'")
    bot.get_chat_member.return_value = NS(status="administrator")
    await admin.handle(staff(101, "Внутреннее сообщение"))
    bot.send_message.assert_not_awaited()
    message = private()
    message.chat.id = 30
    message.reply_to_message = NS(message_id=100, from_user=NS(is_bot=False))
    messaging.remember(10, 100, child)
    await messaging.from_player(message)
    assert bot.copy_message.await_args.kwargs["message_thread_id"] == 103
    await messaging.choose(30, f"route:44:{child}")
    assert bot.copy_message.await_count == 1


@pytest.mark.asyncio
async def test_renewed_consent_explicit_and_old_consent_preserved(store):
    bot, ui, _, _, child, _ = setup(store)
    await ui.callback(10, f"renew:{child}")
    sent = bot.send_message.await_args
    assert sent.args[1] == TERMS and sent.kwargs["parse_mode"] == "HTML"
    assert TERMS.startswith("<b>Несколько важных слов для родителей</b>")
    assert TERMS.count("\n\n") == 5
    yes, no = [line[0].callback_data for line in sent.kwargs["reply_markup"].inline_keyboard]
    await ui.callback(10, no)
    await ui.callback(10, yes)
    assert [row["version"] for row in store.all("SELECT version FROM consents WHERE child_id=?", child)] == ["draft-1"]
    await ui.callback(10, f"renew:{child}")
    yes = bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    store.parent(30)
    await ui.callback(30, yes)
    await ui.callback(10, yes)
    await ui.callback(10, yes)
    assert [row["version"] for row in store.all("SELECT version FROM consents WHERE child_id=? ORDER BY id", child)] == [
        "draft-1", TERMS_VERSION,
    ]


@pytest.mark.asyncio
async def test_additive_migration_and_existing_topic_rename(store):
    bot, _, messaging, _, first, second = setup(store)
    old_tables = ("child_welcomes", "topic_titles", "consent_requests", "game_topics", "bot_identities")
    messaging.remember(-100, 250, first)
    store.write("UPDATE children SET status='active' WHERE id=?", first)
    for table in old_tables:
        store.write(f"DROP TABLE {table}")
    for name in ("reading_choices", "adventure_intro_attempts"):
        store.write(f"DROP TABLE {name}")
    for name in ("purchase_intents", "orders", "participation_rights"):
        store.write(f"ALTER TABLE {name} DROP COLUMN reading")
    store.write("ALTER TABLE adventure_wizards DROP COLUMN calendar_selected")
    store.write("PRAGMA user_version = 0")
    with sqlite3.connect(":memory:") as snapshot:
        store.db.backup(snapshot)
        old_profile = snapshot.execute("SELECT * FROM children ORDER BY id").fetchall()
        old_binding = snapshot.execute("SELECT * FROM chat_bindings ORDER BY child_id").fetchall()
        old_consent = snapshot.execute("SELECT * FROM consents ORDER BY id").fetchall()
        old_routes = snapshot.execute("SELECT * FROM message_routes").fetchall()

    migrated = Store(store.one("PRAGMA database_list")["file"])
    try:
        bot.edit_forum_topic.side_effect = [
            TelegramNetworkError(EditForumTopic(chat_id=-100, message_thread_id=101), "timeout"),
            True, True,
        ]
        await sync_topic_titles(migrated, bot, -100)
        await sync_topic_titles(migrated, bot, -100)
        await sync_topic_titles(migrated, bot, -100)
        assert [call.args for call in bot.edit_forum_topic.await_args_list] == [(-100, 101), (-100, 102), (-100, 101)]
        assert bot.edit_forum_topic.await_args.kwargs["name"] == f"Лис · 9 лет · №{first}"
        assert [tuple(r) for r in migrated.all("SELECT * FROM children ORDER BY id")] == old_profile
        assert [tuple(r) for r in migrated.all("SELECT * FROM chat_bindings ORDER BY child_id")] == old_binding
        assert [tuple(r) for r in migrated.all("SELECT * FROM consents ORDER BY id")] == old_consent
        assert [tuple(r) for r in migrated.all("SELECT * FROM message_routes")] == old_routes
        assert [tuple(r) for r in migrated.all("SELECT child_id,thread_id FROM admin_topics ORDER BY child_id")] == [
            (first, 101), (second, 102),
        ]
        assert not migrated.all("PRAGMA foreign_key_check")
        bot.create_forum_topic.assert_not_awaited()
    finally:
        migrated.db.close()


@pytest.mark.asyncio
async def test_material_consent_change_can_gate_play_until_explicit_renewal(store, monkeypatch):
    from bot import terms

    bot, ui, messages, _, child, _ = setup(store)
    store.write("UPDATE children SET status='active' WHERE id=?", child)
    monkeypatch.setattr(terms, "REQUIRE_CURRENT_CONSENT", True)
    assert messages.route(10, child) is None
    await welcome_child(store, bot, ui.config, child)
    bot.send_message.assert_not_awaited()
    await ui.callback(10, f"renew:{child}")
    yes = bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    await ui.callback(10, yes)
    assert messages.route(10, child)
    welcome_texts = [c.args[1] for c in bot.send_message.await_args_list if "к Вам обращается" in c.args[1]]
    assert len(welcome_texts) == 1
    assert not any("мультфильм" in c.args[1].casefold() for c in bot.send_message.await_args_list)
    bot.send_video.assert_not_awaited()


@pytest.mark.asyncio
async def test_rejection_clears_buttons_and_old_request_cannot_bind(store):
    bot, ui, _, _, child, _ = setup(store)
    ui.invitations.set_mode(10, child, "separate")
    token = ui.invitations.issue(10, child)
    request = ui.invitations.claim(token, 20)["request_id"]
    prompt = AsyncMock()
    await ui.callback(10, f"reject:{request}", prompt)
    prompt.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
    await ui.callback(10, f"approve:{request}")
    await ui.start(20, f"invite_{token}")
    assert not store.one("SELECT 1 FROM chat_bindings WHERE child_id=?", child)


@pytest.mark.asyncio
async def test_distinct_delivery_statuses_for_pending_paused_disconnected_format_and_rights(store):
    bot, ui, messages, admin, child, _ = setup(store)
    bot.get_chat_member.return_value = NS(status="administrator")
    command = staff(101, "/send Тест")
    await admin.handle(command)
    assert "/activate" in command.answer.await_args.args[0]
    store.write("UPDATE children SET status='paused' WHERE id=?", child)
    await messages.from_player(private())
    assert "на паузе" in bot.send_message.await_args.args[1]
    await admin.handle(command)
    assert "на паузе" in command.answer.await_args.args[0]
    store.write("UPDATE children SET status='active' WHERE id=?", child)
    await messages.from_player(private("sticker"))
    assert "видеокружок" in bot.send_message.await_args.args[1]
    ui.invitations.set_mode(10, child, "separate")
    await admin.handle(command)
    assert "пока не подключён" in command.answer.await_args.args[0]
    denied = staff(101, "/send Тест", sender=99)
    await admin.handle(denied)
    assert "только уполномоченным администраторам" in denied.answer.await_args.args[0]
    bot.copy_message.assert_not_awaited()
