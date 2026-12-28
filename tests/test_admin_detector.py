"""Tests for AdminDetector authorization logic."""

import pytest

from app.admin_detector import AdminDetector


def test_authorized_admin_in_target_group():
    detector = AdminDetector(task_group_id=-1001234567890, admin_user_id=424242)
    result = detector.check(chat_id=-1001234567890, sender_id=424242)
    assert result.is_authorized is True
    assert result.reason == "authorized_admin"


def test_unauthorized_user_in_target_group():
    detector = AdminDetector(task_group_id=-1001234567890, admin_user_id=424242)
    result = detector.check(chat_id=-1001234567890, sender_id=999999)
    assert result.is_authorized is False
    assert result.reason == "unauthorized_sender"


def test_other_admin_is_rejected():
    detector = AdminDetector(task_group_id=-1001234567890, admin_user_id=424242)
    result = detector.check(chat_id=-1001234567890, sender_id=424243)
    assert result.is_authorized is False
    assert result.reason == "unauthorized_sender"


def test_authorized_admin_in_wrong_chat_rejected():
    detector = AdminDetector(task_group_id=-1001234567890, admin_user_id=424242)
    result = detector.check(chat_id=-1009999999999, sender_id=424242)
    assert result.is_authorized is False
    assert result.reason == "wrong_chat_id"


def test_missing_sender_or_chat_rejected():
    detector = AdminDetector(task_group_id=-1001234567890, admin_user_id=424242)
    assert detector.check(chat_id=None, sender_id=424242).reason == "missing_chat_id"
    assert detector.check(chat_id=-1001234567890, sender_id=None).reason == "missing_sender_id"


def test_invalid_detector_configuration():
    with pytest.raises(ValueError):
        AdminDetector(task_group_id=0, admin_user_id=42)
    with pytest.raises(ValueError):
        AdminDetector(task_group_id=-100123, admin_user_id=0)
