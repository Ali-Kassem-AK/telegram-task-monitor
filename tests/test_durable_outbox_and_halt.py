"""Regression tests for halt-on-failure cursor safety, durable outbox, catch-up overlap, and deploy window."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from app.admin_detector import AdminDetector
from app.config import Settings
from app.database import TaskDatabase, TaskStatus
from app.main import is_within_operating_window, recover_missed_messages
from app.message_listener import LiveCatchupCoordinator, MessageProcessor, ProcessingHaltedError
from app.notifications import NotificationService
from app.task_parser import parse_task_message

CAIRO = ZoneInfo("Africa/Cairo")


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
async def test_failed_message_100_halts_message_101_and_recovers_after_reconnect(tmp_path: Path):
    settings = _make_settings(tmp_path)
    db = TaskDatabase(settings.sqlite_db_path)
    db.connect()
    db.update_last_message_id(settings.task_group_id, 99)

    sender = AsyncMock()
    logger = logging.getLogger("test_halt")
    notifier = NotificationService(sender=sender, settings=settings, database=db, logger=logger)
    processor = MessageProcessor(
        admin_detector=AdminDetector(task_group_id=settings.task_group_id, admin_user_id=settings.admin_user_id),
        database=db,
        notifications=notifier,
        logger=logger,
    )

    real_insert = db.insert_task_with_outbox
    fail_once = {"flag": True}

    def _flaky_insert(task, outbox_entries, **kwargs):
        if fail_once["flag"] and task.message_id == 100:
            fail_once["flag"] = False
            raise RuntimeError("transient sqlite lock")
        return real_insert(task, outbox_entries, **kwargs)

    db.insert_task_with_outbox = _flaky_insert  # type: ignore[method-assign]

    # Message 100 fails
    with pytest.raises(RuntimeError, match="transient sqlite lock"):
        await processor.process_message(
            chat_id=settings.task_group_id,
            sender_id=settings.admin_user_id,
            message_id=100,
            text="Task: 100\nHotel: Hotel 100\nhttps://maps.app.goo.gl/h100",
        )
    assert processor.halted_on_message_id == 100
    assert db.get_last_message_id(settings.task_group_id) == 99

    # Message 101 MUST be blocked and MUST NOT advance cursor past 99
    with pytest.raises(ProcessingHaltedError):
        await processor.process_message(
            chat_id=settings.task_group_id,
            sender_id=settings.admin_user_id,
            message_id=101,
            text="Task: 101\nHotel: Hotel 101\nhttps://maps.app.goo.gl/h101",
        )
    assert db.get_last_message_id(settings.task_group_id) == 99

    # Simulate reconnect: fresh processor runs catch-up from persisted cursor (99)
    fresh_processor = MessageProcessor(
        admin_detector=AdminDetector(task_group_id=settings.task_group_id, admin_user_id=settings.admin_user_id),
        database=db,
        notifications=notifier,
        logger=logger,
    )

    class _FakeClient:
        async def iter_messages(self, _chat_id, min_id=0, reverse=True):
            assert min_id == 99
            assert reverse is True
            yield SimpleNamespace(
                id=100,
                sender_id=settings.admin_user_id,
                message="Task: 100\nHotel: Hotel 100\nhttps://maps.app.goo.gl/h100",
                date=datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc),
            )
            yield SimpleNamespace(
                id=101,
                sender_id=settings.admin_user_id,
                message="Task: 101\nHotel: Hotel 101\nhttps://maps.app.goo.gl/h101",
                date=datetime(2026, 12, 28, 12, 1, tzinfo=timezone.utc),
            )

    recovered = await recover_missed_messages(
        client=_FakeClient(),
        settings=settings,
        database=db,
        processor=fresh_processor,
        logger=logger,
    )
    assert recovered == 2
    assert db.get_last_message_id(settings.task_group_id) == 101
    assert sorted(t["task_number"] for t in db.list_tasks()) == ["100", "101"]
    db.close()


@pytest.mark.asyncio
async def test_durable_outbox_recovers_all_pending_destinations_after_crash(tmp_path: Path):
    settings = _make_settings(
        tmp_path,
        enable_group_status_notifications=True,
        group_status_chat_id=-1001234567890,
        enable_cashier_notifications=True,
        cashier_chat_id=555666777,
    )
    db1 = TaskDatabase(settings.sqlite_db_path)
    db1.connect()
    logger = logging.getLogger("test_outbox")
    notifier1 = NotificationService(sender=AsyncMock(), settings=settings, database=db1, logger=logger)

    msg_text = "Task: 77\nHotel: Crash Hotel\nhttps://maps.app.goo.gl/crash77"
    parsed = parse_task_message(
        text=msg_text,
        message_id=77,
        sender_id=settings.admin_user_id,
        chat_id=settings.task_group_id,
        received_at=datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc),
    )
    assert parsed.task is not None

    # Simulate crash immediately AFTER atomic task+outbox insertion, BEFORE any send
    outbox = notifier1.build_outbox_entries(parsed.task)
    insert_res = db1.insert_task_with_outbox(parsed.task, outbox)
    assert insert_res.inserted is True
    assert len(outbox) == 3
    assert len(db1.get_pending_outbox_for_task(insert_res.task_id)) == 3  # type: ignore[arg-type]
    db1.close()

    # Restart and replay the EXACT SAME Telegram message ID (77)
    db2 = TaskDatabase(settings.sqlite_db_path)
    db2.connect()
    sender = AsyncMock()
    notifier2 = NotificationService(sender=sender, settings=settings, database=db2, logger=logger)
    processor = MessageProcessor(
        admin_detector=AdminDetector(task_group_id=settings.task_group_id, admin_user_id=settings.admin_user_id),
        database=db2,
        notifications=notifier2,
        logger=logger,
    )

    result = await processor.process_message(
        chat_id=settings.task_group_id,
        sender_id=settings.admin_user_id,
        message_id=77,
        text=msg_text,
        received_at=datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc),
    )
    assert result == "notified_replay"
    assert sender.send_message.await_count == 3
    destinations = [call.args[0] for call in sender.send_message.call_args_list]
    assert destinations == [settings.notification_chat_id, settings.task_group_id, 555666777]
    # Must NOT have sent a DUPLICATE TASK IGNORED alert
    assert all("DUPLICATE TASK IGNORED" not in call.args[1] for call in sender.send_message.call_args_list)

    task_row = db2.get_task(insert_res.task_id)  # type: ignore[arg-type]
    assert task_row is not None
    assert task_row["processing_status"] == TaskStatus.NOTIFIED.value
    deliveries = {d["notification_type"]: d["status"] for d in db2.list_task_deliveries(insert_res.task_id)}  # type: ignore[arg-type]
    assert deliveries == {"NEW_TASK": "SENT", "STATUS_GROUP": "SENT", "STATUS_CASHIER": "SENT"}
    db2.close()


@pytest.mark.asyncio
async def test_duplicate_historical_and_live_overlap_and_genuine_duplicate_different_id(tmp_path: Path):
    settings = _make_settings(tmp_path)
    db = TaskDatabase(settings.sqlite_db_path)
    db.connect()
    db.update_last_message_id(settings.task_group_id, 50)

    sender = AsyncMock()
    logger = logging.getLogger("test_overlap")
    notifier = NotificationService(sender=sender, settings=settings, database=db, logger=logger)
    processor = MessageProcessor(
        admin_detector=AdminDetector(task_group_id=settings.task_group_id, admin_user_id=settings.admin_user_id),
        database=db,
        notifications=notifier,
        logger=logger,
    )
    coord = LiveCatchupCoordinator(processor=processor, logger=logger)

    msg_text = "Task: 51\nHotel: Overlap Hotel\nhttps://maps.app.goo.gl/overlap51"

    # Message 51 arrives live and is buffered while catch-up runs
    await coord.handle_live_message(
        chat_id=settings.task_group_id,
        sender_id=settings.admin_user_id,
        message_id=51,
        text=msg_text,
    )

    # Historical catch-up ALSO returns message 51
    class _FakeClient:
        async def iter_messages(self, _chat_id, min_id=0, reverse=True):
            yield SimpleNamespace(
                id=51,
                sender_id=settings.admin_user_id,
                message=msg_text,
                date=datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc),
            )

    await recover_missed_messages(
        client=_FakeClient(),
        settings=settings,
        database=db,
        processor=processor,
        logger=logger,
    )
    drained = await coord.finish_catchup_and_drain(database=db, chat_id=settings.task_group_id)
    assert drained == 0
    assert db.get_last_message_id(settings.task_group_id) == 51
    assert sender.send_message.await_count == 1  # sent exactly ONCE

    # Genuine repeated task with DIFFERENT Telegram message ID (52) MUST be flagged as duplicate
    dup_out = await coord.handle_live_message(
        chat_id=settings.task_group_id,
        sender_id=settings.admin_user_id,
        message_id=52,
        text=msg_text,
    )
    assert dup_out == "duplicate"
    assert sender.send_message.await_count == 2
    assert "DUPLICATE TASK IGNORED" in sender.send_message.call_args_list[1].args[1]
    db.close()


def test_startup_operating_window_check(tmp_path: Path):
    settings = _make_settings(tmp_path)
    inside = datetime(2026, 12, 28, 12, 0, 0, tzinfo=CAIRO)
    outside = datetime(2026, 12, 28, 22, 0, 0, tzinfo=CAIRO)
    assert is_within_operating_window(settings, now=inside) is True
    assert is_within_operating_window(settings, now=outside) is False
