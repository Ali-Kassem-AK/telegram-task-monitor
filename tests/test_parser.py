"""Tests for bilingual (English/Arabic) task parser and Google Maps URL validation."""

from datetime import datetime, timezone

from app.task_parser import ParseStatus, is_valid_google_maps_url, parse_task_message


def _parse(text: str, msg_id: int = 101):
    return parse_task_message(
        text=text,
        message_id=msg_id,
        sender_id=424242,
        chat_id=-1001234567890,
        received_at=datetime(2026, 12, 28, 10, 30, 0, tzinfo=timezone.utc),
    )


def test_parse_bilingual_example_message():
    msg = """
Task: 16
Task commission: EGP 50

Hotel: فندق بارسيلو بيراميد القاهرة

Google Maps URL: https://maps.app.goo.gl/AbCdEf123456

Task duration: 25 minutes.
Next task: 11:00 AM
"""
    result = _parse(msg)
    assert result.status == ParseStatus.VALID_TASK
    assert result.task is not None
    assert result.task.task_number == "16"
    assert result.task.commission_amount == "EGP 50"
    assert result.task.business_name == "فندق بارسيلو بيراميد القاهرة"
    assert result.task.maps_url == "https://maps.app.goo.gl/AbCdEf123456"
    assert result.task.deadline_minutes == 25
    assert result.task.next_task_time == "11:00 AM"


def test_parse_english_task_with_full_google_maps_url():
    msg = """
Task: 22
Commission: EGP 75
Hotel: Marriott Mena House Cairo
https://www.google.com/maps/place/Marriott+Mena+House/data=!4m2!3m1!1s0x1458
Duration: 30 minutes
"""
    result = _parse(msg)
    assert result.status == ParseStatus.VALID_TASK
    assert result.task is not None
    assert result.task.task_number == "22"
    assert result.task.business_name == "Marriott Mena House Cairo"
    assert result.task.commission_amount == "EGP 75"
    assert result.task.deadline_minutes == 30
    assert "google.com/maps/place" in result.task.maps_url


def test_parse_arabic_task_message_with_arabic_indic_digits():
    msg = """
المهمة: ١٨
العمولة: ٥٠ جنيه
الفندق: فندق نايل ريتز كارلتون
https://maps.app.goo.gl/xyz987654
مدة المهمة: ٢٠ دقيقة
المهمة القادمة: 12:30 PM
"""
    result = _parse(msg)
    assert result.status == ParseStatus.VALID_TASK
    assert result.task is not None
    assert result.task.task_number == "18"
    assert result.task.business_name == "فندق نايل ريتز كارلتون"
    assert result.task.deadline_minutes == 20
    assert result.task.next_task_time == "12:30 PM"


def test_missing_maps_link_reports_invalid_task():
    msg = """
Task: 19
Task commission: EGP 50
Hotel: Cairo Hotel
Task duration: 25 minutes
"""
    result = _parse(msg)
    assert result.status == ParseStatus.INVALID_TASK
    assert "maps_url" in result.missing_fields


def test_missing_task_number_reports_invalid_task():
    msg = """
Hotel: Cairo Hotel
Google Maps URL: https://maps.app.goo.gl/AbCdEf123
Task duration: 25 minutes
"""
    result = _parse(msg)
    assert result.status == ParseStatus.INVALID_TASK
    assert "task_number" in result.missing_fields


def test_non_maps_url_is_rejected():
    assert is_valid_google_maps_url("https://example.com/maps/place/123") is False
    assert is_valid_google_maps_url("https://www.google.com/search?q=hotel") is False
    assert is_valid_google_maps_url("javascript:alert(1)") is False
    assert is_valid_google_maps_url("https://maps.app.goo.gl/AbCdEf") is True
    assert is_valid_google_maps_url("https://goo.gl/maps/AbCdEf") is True
    assert is_valid_google_maps_url("https://maps.google.com/?q=Cairo") is True


def test_casual_admin_message_classified_as_not_a_task():
    result = _parse("Good morning everyone! Please stand by.")
    assert result.status == ParseStatus.NOT_A_TASK
    assert _parse("").status == ParseStatus.NOT_A_TASK
