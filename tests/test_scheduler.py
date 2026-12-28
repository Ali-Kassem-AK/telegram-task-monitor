"""Tests for Africa/Cairo operating schedule boundaries."""

from datetime import datetime
from zoneinfo import ZoneInfo

from app.scheduler import ScheduleWindow

CAIRO = ZoneInfo("Africa/Cairo")


def test_schedule_boundaries_cairo():
    window = ScheduleWindow(timezone_name="Africa/Cairo", start_hour=10, start_minute=0, end_hour=20, end_minute=0)

    assert window.is_within_window(datetime(2026, 12, 28, 9, 59, 59, tzinfo=CAIRO)) is False
    assert window.is_within_window(datetime(2026, 12, 28, 10, 0, 0, tzinfo=CAIRO)) is True
    assert window.is_within_window(datetime(2026, 12, 28, 15, 30, 0, tzinfo=CAIRO)) is True
    assert window.is_within_window(datetime(2026, 12, 28, 19, 59, 59, tzinfo=CAIRO)) is True
    assert window.is_within_window(datetime(2026, 12, 28, 20, 0, 0, tzinfo=CAIRO)) is False


def test_seconds_until_start_and_end():
    window = ScheduleWindow(timezone_name="Africa/Cairo", start_hour=10, start_minute=0, end_hour=20, end_minute=0)

    before = datetime(2026, 12, 28, 9, 30, 0, tzinfo=CAIRO)
    assert window.seconds_until_next_start(before) == 1800.0
    assert window.seconds_until_end(before) == 0.0

    inside = datetime(2026, 12, 28, 19, 0, 0, tzinfo=CAIRO)
    assert window.seconds_until_end(inside) == 3600.0
    assert window.seconds_until_next_start(inside) == 0.0

    after = datetime(2026, 12, 28, 21, 0, 0, tzinfo=CAIRO)
    assert window.seconds_until_next_start(after) == 13 * 3600.0
