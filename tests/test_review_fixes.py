"""Regression tests for all findings from the technical review."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from app.admin_detector import AdminDetector
from app.config import ConfigError, Settings, _parse_bool
from app.database import TaskDatabase, TaskStatus
from app.logging_config import JsonLogFormatter
from app.main import recover_missed_messages, run_health_check, write_heartbeat
from app.message_listener import MessageProcessor
from app.notifications import NotificationService
from app.task_parser import ParseStatus, parse_task_message
from app.telegram_client import PersonalAuthRequiredError, restrict_session_permissions, verify_destinations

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


def test_parse_actual_egyptian_arabic_task_format():
    msg = """Task: 16
Task commission: EGP 50

افتح/ي "Google Maps" ودوّر/ي على:
فندق بارسيلو بيراميد القاهرة
https://maps.app.goo.gl/AbCdEf123456

وقت المهمة 25 دقيقة
المهمة الجاية هتنزل الساعة 17:40"""
    res = parse_task_message(
        text=msg,
        message_id=501,
        sender_id=424242,
        chat_id=-1001234567890,
        received_at=datetime(2026, 12, 28, 15, 0, tzinfo=timezone.utc),
    )
    assert res.status == ParseStatus.VALID_TASK
    assert res.task is not None
    assert res.task.task_number == "16"
    assert res.task.commission_amount == "EGP 50"
    assert res.task.business_name == "فندق بارسيلو بيراميد القاهرة"
    assert res.task.maps_url == "https://maps.app.goo.gl/AbCdEf123456"
    assert res.task.deadline_minutes == 25
    assert res.task.next_task_time == "17:40"


def test_strict_boolean_config_rejects_typos():
    assert _parse_bool("FLAG", "true") is True
    assert _parse_bool("FLAG", "FALSE") is False
    assert _parse_bool("FLAG", "1") is True
    assert _parse_bool("FLAG", "0") is False
    assert _parse_bool("FLAG", None, default=True) is True
    with pytest.raises(ConfigError, match="must be a boolean"):
        _parse_bool("ENFORCE_SCHEDULE_WINDOW", "tru")


def test_session_permission_failure_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    session_file = tmp_path / "personal_account.session"
    session_file.write_text("placeholder", encoding="utf-8")

    def _fail_chmod(_path, _mode):
        raise OSError("operation not permitted")

    monkeypatch.setattr("app.telegram_client.os.chmod", _fail_chmod)
    with pytest.raises(PersonalAuthRequiredError, match="Failed to restrict permissions"):
        restrict_session_permissions(session_file, logging.getLogger("test"))


def test_log_formatter_redacts_secrets_in_message_and_exception():
    formatter = JsonLogFormatter()
    try:
        raise RuntimeError("failed with api_hash=secret12345 token=abc999")
    except RuntimeError:
        record = logging.LogRecord(
            name="test",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="login error password=mysecret",
            args=(),
            exc_info=True,
        )
        import sys

        record.exc_info = sys.exc_info()
        rendered = json.loads(formatter.format(record))
        assert "mysecret" not in rendered["message"]
        assert "secret12345" not in rendered["exception"]
        assert "abc999" not in rendered["exception"]
        assert "[REDACTED]" in rendered["message"]


@pytest.mark.asyncio
async def test_missed_message_recovery_via_persistent_cursor(tmp_path: Path):
    settings = _make_settings(tmp_path)
    db = TaskDatabase(settings.sqlite_db_path)
    db.connect()
    db.update_last_message_id(settings.task_group_id, 100)

    missed_msg = SimpleNamespace(
        id=105,
        sender_id=settings.admin_user_id,
        message="Task: 30\nHotel: Missed Hotel\nhttps://maps.app.goo.gl/missed30\nوقت المهمة 20 دقيقة",
        date=datetime(2026, 12, 28, 12, 10, tzinfo=timezone.utc),
    )

    class _FakeClient:
        async def iter_messages(self, _chat_id, min_id=0, reverse=True):
            assert min_id == 100
            assert reverse is True
            yield missed_msg

    sender = AsyncMock()
    logger = logging.getLogger("test_recovery")
    notifier = NotificationService(sender=sender, settings=settings, database=db, logger=logger)
    processor = MessageProcessor(
        admin_detector=AdminDetector(task_group_id=settings.task_group_id, admin_user_id=settings.admin_user_id),
        database=db,
        notifications=notifier,
        logger=logger,
    )

    count = await recover_missed_messages(
        client=_FakeClient(),
        settings=settings,
        database=db,
        processor=processor,
        logger=logger,
    )
    assert count == 1
    assert db.get_last_message_id(settings.task_group_id) == 105
    tasks = db.list_tasks()
    assert len(tasks) == 1
    assert tasks[0]["task_number"] == "30"
    db.close()


@pytest.mark.asyncio
async def test_partial_delivery_status_and_persistent_retry_queue(tmp_path: Path):
    settings = _make_settings(
        tmp_path,
        enable_cashier_notifications=True,
        cashier_chat_id=555666777,
    )
    db = TaskDatabase(settings.sqlite_db_path)
    db.connect()

    # Primary succeeds, cashier fails on first attempt
    sender = AsyncMock()
    sender.send_message.side_effect = [None, ConnectionError("temporary outage")]
    logger = logging.getLogger("test_retry")
    notifier = NotificationService(sender=sender, settings=settings, database=db, logger=logger)
    processor = MessageProcessor(
        admin_detector=AdminDetector(task_group_id=settings.task_group_id, admin_user_id=settings.admin_user_id),
        database=db,
        notifications=notifier,
        logger=logger,
    )

    out = await processor.process_message(
        chat_id=settings.task_group_id,
        sender_id=settings.admin_user_id,
        message_id=77,
        text="Task: 44\nHotel: Retry Hotel\nhttps://maps.app.goo.gl/retry44",
        received_at=datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc),
    )
    assert out == "partially_notified"
    task = db.list_tasks()[0]
    assert task["processing_status"] == TaskStatus.PARTIALLY_NOTIFIED.value

    deliveries = {d["notification_type"]: d["status"] for d in db.list_task_deliveries(task["id"])}
    assert deliveries == {"NEW_TASK": "SENT", "STATUS_CASHIER": "FAILED"}

    # Force retry due immediately and simulate network recovery
    with db._require_conn():
        db._require_conn().execute("UPDATE notification_queue SET next_retry_at = '2000-01-01T00:00:00+00:00'")
    sender.send_message.side_effect = None
    sender.send_message.return_value = None

    retried = await notifier.process_retry_queue()
    assert retried == 1
    task_after = db.get_task(task["id"])
    assert task_after is not None
    assert task_after["processing_status"] == TaskStatus.NOTIFIED.value
    db.close()


@pytest.mark.asyncio
async def test_verify_destinations_refreshes_dialogs_once(tmp_path: Path):
    settings = _make_settings(
        tmp_path,
        enable_cashier_notifications=True,
        cashier_chat_id=555666777,
    )
    calls = {"dialogs": 0}
    seen_after_dialogs = set()

    class _FakeClient:
        async def get_dialogs(self):
            calls["dialogs"] += 1
            seen_after_dialogs.add(555666777)

        async def get_input_entity(self, target):
            if target == 555666777 and target not in seen_after_dialogs:
                raise ValueError("Could not find the input entity")
            return target

    required_ok, results = await verify_destinations(_FakeClient(), settings, logging.getLogger("test_preflight"))
    assert required_ok is True
    assert calls["dialogs"] == 1
    assert results["TASK_GROUP_ID"]["tier"] == "required"
    assert results["TASK_GROUP_ID"]["entity_resolved"] is True
    assert results["TASK_GROUP_ID"]["permission_status"] == "unverified"
    assert results["NOTIFICATION_CHAT_ID"]["tier"] == "required"
    assert results["NOTIFICATION_CHAT_ID"]["entity_resolved"] is True
    assert results["NOTIFICATION_CHAT_ID"]["permission_status"] == "unverified_private_chat"
    assert results["CASHIER_CHAT_ID"]["tier"] == "optional"
    assert results["CASHIER_CHAT_ID"]["entity_resolved"] is True
    assert results["CASHIER_CHAT_ID"]["permission_status"] == "unverified_private_chat"


def test_health_check_off_hours_and_auth_required(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    settings = _make_settings(tmp_path)
    db = TaskDatabase(settings.sqlite_db_path)
    db.connect()
    db.close()

    # 9:00 PM Cairo (outside 10:00-20:00) with clean stopped heartbeat -> HEALTHY
    write_heartbeat(settings.heartbeat_path, status="stopped", connected=False)
    off_hours_dt = datetime(2026, 12, 28, 21, 0, 0, tzinfo=CAIRO)
    code = run_health_check(settings, now=off_hours_dt)
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["healthy"] is True
    assert payload["state"] == "scheduled_off_hours"

    # auth_required must ALWAYS be unhealthy even off-hours
    write_heartbeat(settings.heartbeat_path, status="auth_required", connected=False)
    code_auth = run_health_check(settings, now=off_hours_dt)
    assert code_auth == 1
    payload_auth = json.loads(capsys.readouterr().out)
    assert payload_auth["healthy"] is False
    assert payload_auth["state"] == "auth_required"
