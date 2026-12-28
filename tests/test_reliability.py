"""Tests for pipeline integration, connection failure backoff, and no-bot policy."""

import logging
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.admin_detector import AdminDetector
from app.config import Settings
from app.database import TaskDatabase, TaskStatus
from app.message_listener import MessageProcessor
from app.notifications import NotificationService
from app.telegram_client import (
    PersonalAuthRequiredError,
    compute_backoff_delay,
    ensure_personal_session_authorized,
)


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        telegram_api_id=123456,
        telegram_api_hash="0" * 32,
        telegram_session_path=tmp_path / "personal_account",
        task_group_id=-1001234567890,
        admin_user_id=424242,
        notification_chat_id="me",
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


def test_exponential_backoff_is_bounded():
    assert compute_backoff_delay(1, 5, 60) == 5
    assert compute_backoff_delay(2, 5, 60) == 10
    assert compute_backoff_delay(3, 5, 60) == 20
    assert compute_backoff_delay(4, 5, 60) == 40
    assert compute_backoff_delay(5, 5, 60) == 60
    assert compute_backoff_delay(10, 5, 60) == 60


@pytest.mark.asyncio
async def test_missing_session_raises_without_bot_fallback(tmp_path: Path):
    settings = _make_settings(tmp_path)
    fake_client = AsyncMock()
    with pytest.raises(PersonalAuthRequiredError):
        await ensure_personal_session_authorized(fake_client, settings, logging.getLogger("test"))


@pytest.mark.asyncio
async def test_pipeline_handles_new_duplicate_error_and_notification_failure(tmp_path: Path):
    settings = _make_settings(tmp_path)
    db = TaskDatabase(settings.sqlite_db_path)
    db.connect()
    sender = AsyncMock()
    logger = logging.getLogger("test_pipeline")

    notifier = NotificationService(sender=sender, settings=settings, database=db, logger=logger)
    processor = MessageProcessor(
        admin_detector=AdminDetector(task_group_id=settings.task_group_id, admin_user_id=settings.admin_user_id),
        database=db,
        notifications=notifier,
        logger=logger,
    )

    valid_msg = "Task: 16\nCommission: EGP 50\nHotel: Test Hotel\nhttps://maps.app.goo.gl/abc123\nDuration: 25 min"
    ts = datetime(2026, 12, 28, 10, 0, 0, tzinfo=timezone.utc)

    # 1. Unauthorized user ignored
    out1 = await processor.process_message(
        chat_id=settings.task_group_id, sender_id=999, message_id=1, text=valid_msg, received_at=ts
    )
    assert out1 == "ignored:unauthorized_sender"
    assert sender.send_message.await_count == 0

    # 2. Valid task stored and notified
    out2 = await processor.process_message(
        chat_id=settings.task_group_id, sender_id=settings.admin_user_id, message_id=2, text=valid_msg, received_at=ts
    )
    assert out2 == "notified"
    assert "NEW TASK DETECTED" in sender.send_message.call_args.args[1]

    # 3. Duplicate task caught and distinct duplicate notice sent
    out3 = await processor.process_message(
        chat_id=settings.task_group_id, sender_id=settings.admin_user_id, message_id=3, text=valid_msg, received_at=ts
    )
    assert out3 == "duplicate"
    assert "DUPLICATE TASK IGNORED" in sender.send_message.call_args.args[1]

    # 4. Incomplete task triggers parse error notice
    out4 = await processor.process_message(
        chat_id=settings.task_group_id,
        sender_id=settings.admin_user_id,
        message_id=4,
        text="Task: 17\nHotel: Missing Link Hotel",
        received_at=ts,
    )
    assert out4 == "parse_error"
    assert "TASK PARSING ERROR" in sender.send_message.call_args.args[1]

    # 5. Notification failure is recorded cleanly without crashing
    sender.send_message.side_effect = ConnectionError("network down")
    out5 = await processor.process_message(
        chat_id=settings.task_group_id,
        sender_id=settings.admin_user_id,
        message_id=5,
        text="Task: 18\nHotel: Offline Hotel\nhttps://maps.app.goo.gl/offline",
        received_at=ts,
    )
    assert out5 == "notification_failed"
    latest = db.list_tasks(limit=1)[0]
    assert latest["processing_status"] == TaskStatus.NOTIFICATION_FAILED.value
    db.close()


@pytest.mark.asyncio
async def test_notifications_send_to_personal_group_and_cashier_when_enabled(tmp_path: Path):
    base = _make_settings(tmp_path)
    settings = Settings(
        **{
            **base.__dict__,
            "notification_chat_id": 111222333,
            "enable_group_status_notifications": True,
            "group_status_chat_id": -1001234567890,
            "enable_cashier_notifications": True,
            "cashier_chat_id": 555666777,
        }
    )
    db = TaskDatabase(settings.sqlite_db_path)
    db.connect()
    sender = AsyncMock()
    logger = logging.getLogger("test_multi_dest")

    notifier = NotificationService(sender=sender, settings=settings, database=db, logger=logger)
    processor = MessageProcessor(
        admin_detector=AdminDetector(task_group_id=settings.task_group_id, admin_user_id=settings.admin_user_id),
        database=db,
        notifications=notifier,
        logger=logger,
    )

    msg = "Task: 25\nCommission: EGP 50\nHotel: Test Hotel\nhttps://maps.app.goo.gl/multi123\nDuration: 25 min"
    out = await processor.process_message(
        chat_id=settings.task_group_id,
        sender_id=settings.admin_user_id,
        message_id=50,
        text=msg,
        received_at=datetime(2026, 12, 28, 11, 0, 0, tzinfo=timezone.utc),
    )

    assert out == "notified"
    destinations = [call.args[0] for call in sender.send_message.call_args_list]
    assert destinations == [111222333, -1001234567890, 555666777]
    assert "NEW TASK DETECTED" in sender.send_message.call_args_list[0].args[1]
    assert "TASK STATUS — Task 25" in sender.send_message.call_args_list[1].args[1]
    assert "TASK STATUS — Task 25" in sender.send_message.call_args_list[2].args[1]
    db.close()

