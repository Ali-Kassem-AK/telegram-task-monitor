"""Final reliability regression tests for cursor safety, preflight tiers, and retry queue."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.admin_detector import AdminDetector
from app.config import Settings
from app.database import TaskDatabase
from app.main import initialize_cursor_if_unset, run_dead_letter_report
from app.message_listener import LiveCatchupCoordinator, MessageProcessor
from app.notifications import NotificationService
from app.telegram_client import verify_destinations


def _make_settings(tmp_path: Path, **overrides) -> Settings:
    base = dict(
        telegram_api_id=123456,
        telegram_api_hash="0" * 32,
        telegram_session_path=tmp_path / "personal_account",
        task_group_id=-1001234567890,
        admin_user_id=424242,
        notification_chat_id=111222333,
        enable_group_status_notifications=False,
        group_status_chat_id=None,
        enable_cashier_notifications=False,
        cashier_chat_id=None,
        notify_on_duplicate=True,
        notify_on_parse_error=True,
        sqlite_db_path=tmp_path / "tasks.db",
        log_dir=tmp_path / "logs",
        log_level="INFO",
        log_format="json",
        heartbeat_path=tmp_path / "heartbeat.json",
        timezone_name="Africa/Cairo",
        schedule_start_hour=10,
        schedule_start_minute=0,
        schedule_end_hour=20,
        schedule_end_minute=0,
        enforce_schedule_window=True,
        reconnect_base_delay_seconds=5,
        reconnect_max_delay_seconds=60,
        health_check_interval_seconds=60,
        max_heartbeat_age_seconds=180,
        allow_session_inside_repo=True,
    )
    base.update(overrides)
    return Settings(**base)


@pytest.mark.asyncio
async def test_cursor_does_not_advance_on_processing_failure(tmp_path: Path):
    settings = _make_settings(tmp_path)
    db = TaskDatabase(settings.sqlite_db_path)
    db.connect()
    db.update_last_message_id(settings.task_group_id, 50)

    logger = logging.getLogger("test_cursor_fail")
    notifier = NotificationService(sender=AsyncMock(), settings=settings, database=db, logger=logger)
    processor = MessageProcessor(
        admin_detector=AdminDetector(task_group_id=settings.task_group_id, admin_user_id=settings.admin_user_id),
        database=db,
        notifications=notifier,
        logger=logger,
    )

    # Simulate DB failure during atomic insert_task_with_outbox
    def _boom(_task, _outbox_entries, **_kwargs):
        raise RuntimeError("disk full")

    db.insert_task_with_outbox = _boom  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="disk full"):
        await processor.process_message(
            chat_id=settings.task_group_id,
            sender_id=settings.admin_user_id,
            message_id=55,
            text="Task: 1\nHotel: Boom Hotel\nhttps://maps.app.goo.gl/boom",
            received_at=datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc),
        )

    # Cursor MUST remain at 50, NOT 55
    assert db.get_last_message_id(settings.task_group_id) == 50
    db.close()


@pytest.mark.asyncio
async def test_concurrent_messages_are_serialized(tmp_path: Path):
    settings = _make_settings(tmp_path)
    db = TaskDatabase(settings.sqlite_db_path)
    db.connect()
    logger = logging.getLogger("test_serialize")
    notifier = NotificationService(sender=AsyncMock(), settings=settings, database=db, logger=logger)
    processor = MessageProcessor(
        admin_detector=AdminDetector(task_group_id=settings.task_group_id, admin_user_id=settings.admin_user_id),
        database=db,
        notifications=notifier,
        logger=logger,
    )

    in_flight = 0
    max_in_flight = 0
    orig_update = db.update_last_message_id

    def _tracked_update(chat_id: int, message_id: int) -> None:
        orig_update(chat_id, message_id)

    orig_deliver = notifier.deliver_task_outbox

    async def _slow_deliver(task_id):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.02)
        res = await orig_deliver(task_id)
        in_flight -= 1
        return res

    notifier.deliver_task_outbox = _slow_deliver  # type: ignore[method-assign]
    db.update_last_message_id = _tracked_update  # type: ignore[method-assign]

    await asyncio.gather(
        processor.process_message(
            chat_id=settings.task_group_id,
            sender_id=settings.admin_user_id,
            message_id=10,
            text="Task: 10\nHotel: First Hotel\nhttps://maps.app.goo.gl/first",
        ),
        processor.process_message(
            chat_id=settings.task_group_id,
            sender_id=settings.admin_user_id,
            message_id=11,
            text="Task: 11\nHotel: Second Hotel\nhttps://maps.app.goo.gl/second",
        ),
    )

    assert max_in_flight == 1
    assert db.get_last_message_id(settings.task_group_id) == 11
    db.close()


@pytest.mark.asyncio
async def test_first_run_cursor_initialization_sets_tip_without_replaying_old_tasks(tmp_path: Path):
    settings = _make_settings(tmp_path)
    db = TaskDatabase(settings.sqlite_db_path)
    db.connect()

    class _FakeClient:
        async def iter_messages(self, _chat_id, limit=1):
            assert limit == 1
            yield SimpleNamespace(id=999)

    initialized = await initialize_cursor_if_unset(
        client=_FakeClient(),
        settings=settings,
        database=db,
        logger=logging.getLogger("test_first_run"),
    )
    assert initialized == 999
    assert db.get_last_message_id(settings.task_group_id) == 999
    assert db.list_tasks() == []
    db.close()


@pytest.mark.asyncio
async def test_live_messages_during_catchup_are_buffered_and_drained_in_order(tmp_path: Path):
    settings = _make_settings(tmp_path)
    db = TaskDatabase(settings.sqlite_db_path)
    db.connect()
    logger = logging.getLogger("test_buffer")
    notifier = NotificationService(sender=AsyncMock(), settings=settings, database=db, logger=logger)
    processor = MessageProcessor(
        admin_detector=AdminDetector(task_group_id=settings.task_group_id, admin_user_id=settings.admin_user_id),
        database=db,
        notifications=notifier,
        logger=logger,
    )
    coord = LiveCatchupCoordinator(processor=processor, logger=logger)

    # Messages arrive out-of-order (with duplicate) during catch-up
    r1 = await coord.handle_live_message(
        chat_id=settings.task_group_id,
        sender_id=settings.admin_user_id,
        message_id=202,
        text="Task: 202\nHotel: Hotel B\nhttps://maps.app.goo.gl/b202",
    )
    r2 = await coord.handle_live_message(
        chat_id=settings.task_group_id,
        sender_id=settings.admin_user_id,
        message_id=201,
        text="Task: 201\nHotel: Hotel A\nhttps://maps.app.goo.gl/a201",
    )
    r3 = await coord.handle_live_message(
        chat_id=settings.task_group_id,
        sender_id=settings.admin_user_id,
        message_id=201,
        text="Task: 201\nHotel: Hotel A\nhttps://maps.app.goo.gl/a201",
    )
    assert (r1, r2, r3) == ("buffered", "buffered", "buffered")

    drained = await coord.finish_catchup_and_drain()
    assert drained == 2
    assert coord.is_catching_up is False
    assert db.get_last_message_id(settings.task_group_id) == 202
    assert [t["task_number"] for t in db.list_tasks()] == ["202", "201"]
    db.close()


@pytest.mark.asyncio
async def test_preflight_distinguishes_required_and_optional_failures(tmp_path: Path):
    settings = _make_settings(
        tmp_path,
        enable_cashier_notifications=True,
        cashier_chat_id=555666777,
    )

    class _OptionalFailClient:
        async def get_dialogs(self):
            return []

        async def get_input_entity(self, target):
            if target == 555666777:
                raise ValueError("cashier not found")
            return target

    req_ok, details = await verify_destinations(_OptionalFailClient(), settings, logging.getLogger("t"))
    assert req_ok is True
    assert details["CASHIER_CHAT_ID"]["tier"] == "optional"
    assert details["CASHIER_CHAT_ID"]["status"].startswith("error:")

    class _RequiredFailClient:
        async def get_dialogs(self):
            return []

        async def get_input_entity(self, target):
            if target == settings.task_group_id:
                raise ValueError("group not found")
            return target

    req_ok2, details2 = await verify_destinations(_RequiredFailClient(), settings, logging.getLogger("t"))
    assert req_ok2 is False
    assert details2["TASK_GROUP_ID"]["tier"] == "required"
    assert details2["TASK_GROUP_ID"]["status"].startswith("error:")


@pytest.mark.asyncio
async def test_retry_queue_persistence_dedup_atomic_claim_and_dead_letter(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
):
    settings = _make_settings(tmp_path)
    db1 = TaskDatabase(settings.sqlite_db_path)
    db1.connect()

    # Duplicate active enqueue returns the SAME queue ID
    q1 = db1.enqueue_notification_retry(
        task_id=None,
        destination="555666777",
        notification_type="STATUS_CASHIER",
        message_text="hello",
        error_info="err1",
        delay_seconds=0,
        max_attempts=2,
    )
    # Mark PROCESSING to simulate abrupt crash before restart
    assert db1.claim_notification_retry(q1) is True
    assert db1.claim_notification_retry(q1) is False  # second claim blocked atomically
    db1.close()

    # Reopen DB to simulate restart
    db2 = TaskDatabase(settings.sqlite_db_path)
    db2.connect()
    assert db2.reset_stuck_processing_retries() == 1

    sender = AsyncMock()
    # First call fails the cashier retry; second call succeeds the dead-letter alert to owner
    sender.send_message.side_effect = [ConnectionError("still down"), None]
    notifier = NotificationService(
        sender=sender,
        settings=settings,
        database=db2,
        logger=logging.getLogger("test_dlq"),
    )
    assert await notifier.process_retry_queue() == 0
    dead_items = db2.list_dead_letter_notifications()
    assert len(dead_items) == 1
    assert dead_items[0]["id"] == q1
    assert sender.send_message.await_count == 2
    assert "DEAD-LETTER NOTIFICATION ALERT" in sender.send_message.call_args_list[1].args[1]
    db2.close()

    assert run_dead_letter_report(settings) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["dead_letter_count"] == 1
