"""Regression tests for reconnect PROCESSING recovery and first-run watermark ordering."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.admin_detector import AdminDetector
from app.config import Settings
from app.database import TaskDatabase
from app.main import run_connection_bootstrap
from app.message_listener import LiveCatchupCoordinator, MessageProcessor
from app.notifications import NotificationService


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
async def test_stuck_processing_retry_is_recovered_on_controlled_reconnect(tmp_path: Path):
    settings = _make_settings(tmp_path)
    db = TaskDatabase(settings.sqlite_db_path)
    db.connect()
    db.update_last_message_id(settings.task_group_id, 10)

    # Enqueue and claim a retry row, simulating a retry task cancelled mid-send before a reconnect
    q_id = db.enqueue_notification_retry(
        task_id=None,
        destination="111222333",
        notification_type="NEW_TASK",
        message_text="Pending task alert",
        error_info="interrupted",
        delay_seconds=0,
        max_attempts=5,
    )
    assert db.claim_notification_retry(q_id) is True
    assert db.get_due_notification_retries() == []  # currently stuck in PROCESSING

    # Simulate controlled reconnect within the SAME running process (DB stays open)
    sender = AsyncMock()
    logger = logging.getLogger("test_reconnect_stuck")
    notifications = NotificationService(sender=sender, settings=settings, database=db, logger=logger)
    processor = MessageProcessor(
        admin_detector=AdminDetector(task_group_id=settings.task_group_id, admin_user_id=settings.admin_user_id),
        database=db,
        notifications=notifications,
        logger=logger,
    )
    coordinator = LiveCatchupCoordinator(processor=processor, logger=logger)

    class _EmptyClient:
        async def iter_messages(self, _chat_id, **_kwargs):
            if False:
                yield None

    summary = await run_connection_bootstrap(
        client=_EmptyClient(),
        settings=settings,
        database=db,
        notifications=notifications,
        processor=processor,
        coordinator=coordinator,
        register_live_handler=lambda _coord: None,
        logger=logger,
    )
    assert summary["recovered_stuck_retries"] == 1
    assert len(db.get_due_notification_retries()) == 1

    # Now retry worker delivers it cleanly
    sent = await notifications.process_retry_queue()
    assert sent == 1
    assert sender.send_message.await_count == 1
    db.close()


@pytest.mark.asyncio
async def test_recovery_does_not_reset_processing_row_while_worker_is_actively_sending(tmp_path: Path):
    settings = _make_settings(tmp_path)
    db = TaskDatabase(settings.sqlite_db_path)
    db.connect()

    q_id = db.enqueue_notification_retry(
        task_id=None,
        destination="111222333",
        notification_type="NEW_TASK",
        message_text="In-flight alert",
        error_info="first_fail",
        delay_seconds=0,
        max_attempts=5,
    )

    send_started = asyncio.Event()
    allow_finish = asyncio.Event()

    class _SlowSender:
        async def send_message(self, entity, message, link_preview=False):
            send_started.set()
            await allow_finish.wait()

    logger = logging.getLogger("test_active_worker")
    notifications = NotificationService(sender=_SlowSender(), settings=settings, database=db, logger=logger)

    worker_task = asyncio.create_task(notifications.process_retry_queue())
    await send_started.wait()

    # While worker_task is actively sending, recovery MUST NOT reset the PROCESSING row
    assert await notifications.recover_stuck_processing_retries() == 0
    # Age-guarded DB reset also protects freshly claimed rows
    assert db.reset_stuck_processing_retries(min_age_seconds=60) == 0

    row_mid = db._require_conn().execute(
        "SELECT status FROM notification_queue WHERE id = ?", (q_id,)
    ).fetchone()
    assert row_mid["status"] == "PROCESSING"

    allow_finish.set()
    assert await worker_task == 1
    row_done = db._require_conn().execute(
        "SELECT status FROM notification_queue WHERE id = ?", (q_id,)
    ).fetchone()
    assert row_done["status"] == "SENT"
    db.close()


@pytest.mark.asyncio
async def test_first_run_watermark_catches_messages_arriving_during_initial_startup(tmp_path: Path):
    settings = _make_settings(tmp_path)
    db = TaskDatabase(settings.sqlite_db_path)
    db.connect()

    sender = AsyncMock()
    logger = logging.getLogger("test_first_run_watermark")
    notifications = NotificationService(sender=sender, settings=settings, database=db, logger=logger)
    processor = MessageProcessor(
        admin_detector=AdminDetector(task_group_id=settings.task_group_id, admin_user_id=settings.admin_user_id),
        database=db,
        notifications=notifications,
        logger=logger,
    )
    coordinator = LiveCatchupCoordinator(processor=processor, logger=logger)

    events_order: list[str] = []
    live_coord_ref: dict[str, LiveCatchupCoordinator] = {}

    class _StartupRaceClient:
        async def iter_messages(self, _chat_id, **kwargs):
            if kwargs.get("limit") == 1:
                events_order.append("watermark_query")
                # Existing historical tip before startup is 500
                yield SimpleNamespace(id=500)
                return

            events_order.append(f"catchup_min_{kwargs.get('min_id')}")
            assert kwargs.get("min_id") == 500
            assert kwargs.get("reverse") is True

            # Message 501 arrived AFTER watermark 500 was captured, BEFORE live listener registered
            yield SimpleNamespace(
                id=501,
                sender_id=settings.admin_user_id,
                message="Task: 501\nHotel: Startup Gap Hotel\nhttps://maps.app.goo.gl/gap501",
                date=datetime(2026, 12, 28, 10, 0, 1, tzinfo=timezone.utc),
            )
            # Message 502 arrives live during catch-up and gets buffered in coordinator
            await live_coord_ref["coord"].handle_live_message(
                chat_id=settings.task_group_id,
                sender_id=settings.admin_user_id,
                message_id=502,
                text="Task: 502\nHotel: Live Buffer Hotel\nhttps://maps.app.goo.gl/live502",
                received_at=datetime(2026, 12, 28, 10, 0, 2, tzinfo=timezone.utc),
            )

    def _register(coord: LiveCatchupCoordinator) -> None:
        events_order.append("register_live_handler")
        live_coord_ref["coord"] = coord

    summary = await run_connection_bootstrap(
        client=_StartupRaceClient(),
        settings=settings,
        database=db,
        notifications=notifications,
        processor=processor,
        coordinator=coordinator,
        register_live_handler=_register,
        logger=logger,
    )

    assert events_order == ["watermark_query", "register_live_handler", "catchup_min_500"]
    assert summary["watermark_id"] == 500
    assert summary["recovered_messages"] == 1
    assert summary["drained_messages"] == 1
    assert db.get_last_message_id(settings.task_group_id) == 502
    assert sorted(t["task_number"] for t in db.list_tasks()) == ["501", "502"]
    assert sender.send_message.await_count == 2
    db.close()


@pytest.mark.asyncio
async def test_first_run_watermark_on_empty_group_catches_first_message(tmp_path: Path):
    settings = _make_settings(tmp_path)
    db = TaskDatabase(settings.sqlite_db_path)
    db.connect()

    sender = AsyncMock()
    logger = logging.getLogger("test_first_run_empty")
    notifications = NotificationService(sender=sender, settings=settings, database=db, logger=logger)
    processor = MessageProcessor(
        admin_detector=AdminDetector(task_group_id=settings.task_group_id, admin_user_id=settings.admin_user_id),
        database=db,
        notifications=notifications,
        logger=logger,
    )
    coordinator = LiveCatchupCoordinator(processor=processor, logger=logger)

    class _EmptyThenNewClient:
        async def iter_messages(self, _chat_id, **kwargs):
            if kwargs.get("limit") == 1:
                return
            assert kwargs.get("min_id") == 0
            assert kwargs.get("reverse") is True
            yield SimpleNamespace(
                id=1,
                sender_id=settings.admin_user_id,
                message="Task: 1\nHotel: First Ever Hotel\nhttps://maps.app.goo.gl/first1",
                date=datetime(2026, 12, 28, 10, 0, 1, tzinfo=timezone.utc),
            )

    summary = await run_connection_bootstrap(
        client=_EmptyThenNewClient(),
        settings=settings,
        database=db,
        notifications=notifications,
        processor=processor,
        coordinator=coordinator,
        register_live_handler=lambda _c: None,
        logger=logger,
    )

    assert summary["watermark_id"] == 0
    assert summary["recovered_messages"] == 1
    assert db.get_last_message_id(settings.task_group_id) == 1
    assert [t["task_number"] for t in db.list_tasks()] == ["1"]
    db.close()
