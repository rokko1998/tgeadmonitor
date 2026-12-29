"""Exercise a delivered lead card with a real SQLite queue and offline Telegram clients."""
import asyncio
import json
import time
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon.errors import FloodWaitError
from telethon.tl.types import Channel, ChatPhotoEmpty

from src.config.loader import Chat
from src.main import resolve_sources
from src.maintenance import Maintenance
from src.processing.pipeline import Pipeline
from src.processing.semantic_policy import SemanticDecision
from src.processing.semantic_worker import SemanticWorker
from src.storage.database import Database
from src.storage.models import IncomingMessage
from src.telegram.chat_manager import ChatManager
from src.telegram.listener import Listener
from src.telegram.notifier import BotApiError, Notifier

SOURCE = -1000000000123
OTHER = -100123
GROUP = -4321


def incoming(number, chat_id=SOURCE):
    return IncomingMessage(chat_id, "Test", number, 10, "buyer_test", "Buyer",
                           "Куплю арматуру А500С 12 мм, 3 тонны для фундамента",
                           datetime.now(timezone.utc), f"https://t.me/example_chat/{number}")


@pytest.fixture
def bot(db, cfg, metrics):
    db.upsert_source(Chat("example", "Test", chat_id=SOURCE, username="example_chat", auto_join=True))
    db.grant_operator(GROUP, 42)
    cfg.chats = db.runtime_sources()
    bot = Notifier("unused", GROUP, db, metrics)
    bot.api = AsyncMock(return_value={"status": "member", "message_id": 88})
    client = AsyncMock()
    client.get_entity.return_value = Channel(id=123, title="Test", photo=ChatPhotoEmpty(),
        date=datetime.now(timezone.utc), username="example_chat", left=False, megagroup=True)
    pipeline = Pipeline(cfg, db, bot, metrics)
    listener = Listener(client, cfg.enabled_chats(), pipeline.handle)
    listener.resolved.update(pipeline.chats)
    bot.set_chat_manager(ChatManager(client, db, listener, pipeline, cfg.source_types))
    return bot


def deliver(bot, settings, label="direct"):
    bot.chat_manager.pipeline.handle(incoming(1))
    worker = SemanticWorker(bot.db, settings, bot, bot.metrics)
    worker.complete(bot.db.claim_semantic(), None, SemanticDecision(label, "test", 1))
    row, = bot.db.pending_notifications()
    asyncio.run(bot._send_row(row))
    return json.loads(row["payload"])["reply_markup"]


def click(bot, markup, *, sender=42, group=GROUP, message_id=88, data=None):
    bot.api.reset_mock()
    asyncio.run(bot._handle_update({"callback_query": {
        "id": "test", "from": {"id": sender},
        "message": {"chat": {"id": group}, "message_id": message_id, "reply_markup": markup},
        "data": data or markup["inline_keyboard"][-1][0]["callback_data"],
    }}))
    return {c.args[0]: c.kwargs for c in bot.api.await_args_list}


@pytest.mark.parametrize("label", ["direct", "indirect"])
def test_exclude_and_restore_from_same_card(bot, db, settings, label):
    markup = deliver(bot, settings, label)
    rows = markup["inline_keyboard"]
    assert rows[-1] == [{"text": "🚫 Исключить из мониторинга", "callback_data": "exclude:1"}]
    click(bot, markup, data="lead:1")
    assert db.source(SOURCE)["enabled"]
    result = click(bot, markup)
    assert "исключён" in result["answerCallbackQuery"]["text"]
    edit = result["editMessageReplyMarkup"]
    assert (edit["chat_id"], edit["message_id"]) == (GROUP, 88)
    undo = edit["reply_markup"]
    assert undo["inline_keyboard"][:-1] == rows[:-1]
    assert undo["inline_keyboard"][-1][0]["callback_data"] == "restore:1"
    assert not db.source(SOURCE)["enabled"] and not db.source(SOURCE)["analysis_enabled"]
    assert db.conn.execute("SELECT status FROM leads").fetchone()[0] == "confirmed"
    assert not db.indirect_since("2000", "2100")
    manager = bot.chat_manager
    assert set(manager.listener.resolved) == set(manager.pipeline.chats) == {OTHER}
    assert [c.chat_id for c in manager.listener.chats] == [OTHER]
    manager.client.assert_not_called()
    manager.pipeline.handle(incoming(2))
    manager.pipeline.handle(incoming(2, OTHER))
    assert not db.message_exists(SOURCE, 2) and db.message_exists(OTHER, 2)
    assert "уже" in click(bot, markup)["answerCallbackQuery"]["text"]
    restored = click(bot, undo)
    assert restored["editMessageReplyMarkup"]["reply_markup"] == markup
    assert db.source(SOURCE)["enabled"] and db.source(SOURCE)["analysis_enabled"]
    assert SOURCE in manager.listener.resolved
    manager.pipeline.handle(incoming(3))
    assert db.message_exists(SOURCE, 3)
    click(bot, undo)
    manager.client.get_entity.assert_awaited_once_with(SOURCE)


@pytest.mark.parametrize("params", [
    {"sender": 99}, {"group": -999}, {"message_id": 89}, {"data": "exclude:77"},
    {"data": "exclude:-100123"}, {"data": "exclude:9223372036854775808"},
])
def test_exclusion_requires_operator_and_original_card(bot, db, settings, params):
    result = click(bot, deliver(bot, settings), **params)
    assert "answerCallbackQuery" in result and "editMessageReplyMarkup" not in result
    assert db.source(SOURCE)["enabled"] and db.source(OTHER)["enabled"]


def test_exclusion_survives_restart_and_pending_invite(bot, db, settings):
    click(bot, deliver(bot, settings))
    manager = bot.chat_manager
    manager.submit("@example_chat")
    result = asyncio.run(manager.process_request(db.next_source_request()))
    assert "/resume" in result and SOURCE not in manager.listener.resolved
    assert not db.set_source_analysis(SOURCE, False)
    reopened = Database(settings.db_path)
    try:
        assert SOURCE not in {c.chat_id for c in reopened.runtime_sources()}
        assert not reopened.should_auto_join(reopened.source_chat(SOURCE))
        assert reopened.message_exists(SOURCE, 1)
    finally:
        reopened.close()


def test_cancels_stale_card_jobs_and_late_results_even_after_resume(bot, db, settings):
    markup = deliver(bot, settings)
    worker = SemanticWorker(db, settings, bot, bot.metrics)
    for number in range(2, 6):
        bot.chat_manager.pipeline.handle(incoming(number))
    worker.complete(db.claim_semantic(), None, SemanticDecision("direct", "test", 1))
    stale, = db.pending_notifications()
    late_success, late_failure = db.claim_semantic(), db.claim_semantic()
    click(bot, markup)
    asyncio.run(bot._handle_update({"message": {
        "from": {"id": 42}, "chat": {"id": GROUP}, "text": f"/resume {SOURCE}"}}))
    assert db.source(SOURCE)["enabled"]
    bot.api.reset_mock()
    db.mark_notification_failed(stale["id"], "timeout")
    asyncio.run(bot._send_row(stale))
    bot.api.assert_not_awaited()
    worker.complete(late_success, "cached", SemanticDecision("direct", "test", 1))
    db.retry_semantic(late_failure["message_id"], "timeout", 0)
    assert not db.pending_notifications() and not db.claim_semantic()
    assert db.conn.execute("SELECT COUNT(*) FROM messages WHERE status='archived'").fetchone()[0] == 3


def test_restore_cannot_activate_a_reassigned_username(bot, db, settings):
    undo = click(bot, deliver(bot, settings))["editMessageReplyMarkup"]["reply_markup"]
    bot.chat_manager.client.get_entity.return_value.id = 456
    result = click(bot, undo)
    assert "Не удалось" in result["answerCallbackQuery"]["text"]
    assert "editMessageReplyMarkup" not in result
    assert not db.source(SOURCE)["enabled"]
    assert set(bot.chat_manager.listener.resolved) == {OTHER}


def test_telegram_edit_failure_does_not_replay_or_undo_exclusion(bot, db, settings):
    markup = deliver(bot, settings)
    bot.api.side_effect = [{"status": "administrator"}, BotApiError("expired"), BotApiError("unchanged")]
    click(bot, markup)
    assert not db.source(SOURCE)["enabled"]


def test_restart_during_lookup_limit_restores_members_but_not_excluded_chats(bot, db):
    manager = bot.chat_manager
    member = manager.client.get_entity.return_value
    dialog = SimpleNamespace(id=SOURCE, entity=member)
    manager.client.get_entity.side_effect = FloodWaitError(request=None, capture=120)
    listener = Listener(manager.client, db.runtime_sources(), manager.pipeline.handle)
    assert asyncio.run(resolve_sources(listener, db)) == []
    assert float(db.runtime_value("source_resolve_after")) > time.time()
    manager.client.reset_mock()
    member.username = "renamed_chat"
    restarted = Listener(manager.client, db.runtime_sources(), manager.pipeline.handle)
    restored, = asyncio.run(resolve_sources(restarted, db, [dialog]))
    assert restored.chat_id == SOURCE and restored.username == "renamed_chat"
    assert set(restarted.resolved) == {SOURCE}
    assert manager.exclude(SOURCE)
    restarted.remove_chat(SOURCE)
    assert asyncio.run(resolve_sources(restarted, db, [dialog])) == []
    assert not restarted.resolved
    manager.client.get_entity.assert_not_awaited()


def test_dialog_preload_ignores_chats_the_account_has_left(bot, db):
    manager = bot.chat_manager
    member = manager.client.get_entity.return_value
    member.left = True
    listener = Listener(manager.client, db.runtime_sources(), manager.pipeline.handle)
    assert not listener.resolve_dialogs([SimpleNamespace(id=SOURCE, entity=member)])
    assert not listener.resolved


def test_auto_pause_rechecks_exclusions_between_sources(bot, db, settings):
    markup = deliver(bot, settings)
    with db.conn:
        db.conn.execute("UPDATE sources SET observed_seconds=?", (30 * 86400,))
    maintenance = Maintenance(db, replace(settings, source_quality_min_messages=1), bot)
    candidates = db.auto_pause_candidates(30)
    assert set(candidates) == {SOURCE, OTHER}
    assert [s["chat_id"] for s in db.source_health(chat_id=SOURCE)] == [SOURCE]
    click(bot, markup)
    bot.chat_manager.pipeline.handle(replace(incoming(1, OTHER), text="Поговорим о погоде"))
    for chat_id in candidates:
        maintenance.assess_sources(chat_id)
    assert db.source(SOURCE)["pause_reason"] == "excluded"
    assert db.source(OTHER)["enabled"] and not db.source(OTHER)["analysis_enabled"]
    assert not db.auto_pause_candidates(30)
    assert len(db.pending_system_notifications()) == 1
