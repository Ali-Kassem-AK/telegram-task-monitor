"""Tests for SQLite TaskDatabase persistence and integrity."""

from pathlib import Path

from app.database import TaskDatabase, TaskStatus
from app.task_parser import ParsedTask


def _sample_task(message_id: int = 1, task_number: str = "16", url: str = "https://maps.app.goo.gl/abc") -> ParsedTask:
    return ParsedTask(
        message_id=message_id,
        sender_id=424242,
        chat_id=-1001234567890,
        received_at="2026-12-28T10:00:00+00:00",
        task_number=task_number,
        business_name="فندق بارسيلو بيراميد القاهرة",
        maps_url=url,
        commission_amount="EGP 50",
        deadline_minutes=25,
        deadline_text="25 minutes",
        next_task_time="10:30 AM",
        raw_text="Task: 16",
    )


def test_database_persistence_across_restart(tmp_path: Path):
    db_path = tmp_path / "tasks.db"

    db1 = TaskDatabase(db_path)
    db1.connect()
    ok, detail = db1.check_integrity()
    assert ok is True
    assert detail.lower() == "ok"

    res = db1.insert_task(_sample_task())
    assert res.inserted is True
    assert res.task_id is not None
    db1.update_task_status(res.task_id, TaskStatus.NOTIFIED)
    db1.record_message_audit(
        chat_id=-1001234567890,
        message_id=1,
        sender_id=424242,
        classification="DETECTED",
        received_at="2026-12-28T10:00:00+00:00",
    )
    db1.log_notification(
        task_id=res.task_id,
        destination="me",
        notification_type="NEW_TASK",
        status="SENT",
    )
    db1.close()

    # Re-open to simulate VPS/service restart
    db2 = TaskDatabase(db_path)
    db2.connect()
    row = db2.get_task(res.task_id)
    assert row is not None
    assert row["task_number"] == "16"
    assert row["processing_status"] == TaskStatus.NOTIFIED.value
    assert row["business_name"] == "فندق بارسيلو بيراميد القاهرة"
    assert len(db2.list_audit_records()) == 1
    db2.close()
