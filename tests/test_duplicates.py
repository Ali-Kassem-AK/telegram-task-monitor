"""Tests for duplicate detection and restart recovery."""

from pathlib import Path

from app.database import TaskDatabase
from app.task_parser import ParsedTask


def _make_task(msg_id: int, number: str, url: str) -> ParsedTask:
    return ParsedTask(
        message_id=msg_id,
        sender_id=424242,
        chat_id=-1001234567890,
        received_at="2026-12-28T10:05:00+00:00",
        task_number=number,
        business_name="Test Hotel",
        maps_url=url,
        commission_amount="EGP 50",
    )


def test_duplicate_message_id_is_rejected(tmp_path: Path):
    db = TaskDatabase(tmp_path / "dup.db")
    db.connect()

    first = db.insert_task(_make_task(100, "16", "https://maps.app.goo.gl/one"))
    second = db.insert_task(_make_task(100, "17", "https://maps.app.goo.gl/two"))

    assert first.inserted is True
    assert second.inserted is False
    assert second.is_duplicate is True
    assert second.duplicate_reason == "duplicate_message_id"
    db.close()


def test_duplicate_task_number_and_url_is_rejected_after_restart(tmp_path: Path):
    db_path = tmp_path / "dup_restart.db"

    db1 = TaskDatabase(db_path)
    db1.connect()
    first = db1.insert_task(_make_task(101, "16", "https://maps.app.goo.gl/same"))
    assert first.inserted is True
    db1.close()

    # Simulate service restart
    db2 = TaskDatabase(db_path)
    db2.connect()
    second = db2.insert_task(_make_task(202, "16", "https://maps.app.goo.gl/same"))
    assert second.inserted is False
    assert second.is_duplicate is True
    assert second.duplicate_reason == "duplicate_task_number_and_url"

    # Different task number with same URL is allowed
    third = db2.insert_task(_make_task(203, "17", "https://maps.app.goo.gl/same"))
    assert third.inserted is True
    db2.close()
