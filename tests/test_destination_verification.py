"""Comprehensive regression tests for Telegram destination verification, config, auth_login, and health status."""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from app.config import ConfigError, Settings, load_settings
from app.database import TaskDatabase
from app.main import run_health_check, run_monitor, write_heartbeat
from app.telegram_client import get_failed_required_destinations, verify_destinations
from scripts import auth_login

CAIRO = ZoneInfo("Africa/Cairo")


def _make_settings(tmp_path: Path, **overrides) -> Settings:
    base = dict(
        telegram_api_id=123456,
        telegram_api_hash="a" * 32,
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
        enforce_schedule_window=False,
        reconnect_base_delay_seconds=5,
        reconnect_max_delay_seconds=60,
        health_check_interval_seconds=60,
        max_heartbeat_age_seconds=180,
        allow_session_inside_repo=True,
        require_notification_chat=True,
        require_group_status_destination=False,
        require_cashier_destination=False,
    )
    base.update(overrides)
    return Settings(**base)


def test_missing_mandatory_destination_configuration_raises(tmp_path: Path):
    # Mandatory group status enabled=False -> ConfigError
    s1 = _make_settings(
        tmp_path,
        enable_group_status_notifications=False,
        group_status_chat_id=-1001234567890,
        require_group_status_destination=True,
    )
    with pytest.raises(ConfigError, match="ENABLE_GROUP_STATUS_NOTIFICATIONS"):
        s1.validate_security()

    # Mandatory group status missing chat ID -> ConfigError
    s2 = _make_settings(
        tmp_path,
        enable_group_status_notifications=True,
        group_status_chat_id=None,
        require_group_status_destination=True,
    )
    with pytest.raises(ConfigError, match="GROUP_STATUS_CHAT_ID"):
        s2.validate_security()

    # Mandatory cashier enabled=False -> ConfigError
    s3 = _make_settings(
        tmp_path,
        enable_cashier_notifications=False,
        cashier_chat_id=555666777,
        require_cashier_destination=True,
    )
    with pytest.raises(ConfigError, match="ENABLE_CASHIER_NOTIFICATIONS"):
        s3.validate_security()

    # Mandatory cashier missing chat ID -> ConfigError
    s4 = _make_settings(
        tmp_path,
        enable_cashier_notifications=True,
        cashier_chat_id=None,
        require_cashier_destination=True,
    )
    with pytest.raises(ConfigError, match="CASHIER_CHAT_ID"):
        s4.validate_security()


def test_load_settings_parses_explicit_requirement_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env_file = tmp_path / "test.env"
    env_file.write_text(
        "\n".join(
            [
                "TELEGRAM_API_ID=123456",
                f"TELEGRAM_API_HASH={'a' * 32}",
                f"TELEGRAM_SESSION_PATH={tmp_path / 'personal_account'}",
                "TASK_GROUP_ID=-1001234567890",
                "ADMIN_USER_ID=424242",
                "NOTIFICATION_CHAT_ID=me",
                "REQUIRE_NOTIFICATION_CHAT=true",
                "ENABLE_GROUP_STATUS_NOTIFICATIONS=true",
                "GROUP_STATUS_CHAT_ID=-1001234567890",
                "REQUIRE_GROUP_STATUS_DESTINATION=true",
                "ENABLE_CASHIER_NOTIFICATIONS=true",
                "CASHIER_CHAT_ID=555666777",
                "REQUIRE_CASHIER_DESTINATION=false",
                "ALLOW_SESSION_INSIDE_REPO=true",
            ]
        ),
        encoding="utf-8",
    )
    for key in (
        "TELEGRAM_API_ID",
        "TELEGRAM_API_HASH",
        "TELEGRAM_SESSION_PATH",
        "TASK_GROUP_ID",
        "ADMIN_USER_ID",
        "NOTIFICATION_CHAT_ID",
        "REQUIRE_NOTIFICATION_CHAT",
        "ENABLE_GROUP_STATUS_NOTIFICATIONS",
        "GROUP_STATUS_CHAT_ID",
        "REQUIRE_GROUP_STATUS_DESTINATION",
        "ENABLE_CASHIER_NOTIFICATIONS",
        "CASHIER_CHAT_ID",
        "REQUIRE_CASHIER_DESTINATION",
        "ALLOW_SESSION_INSIDE_REPO",
    ):
        monkeypatch.delenv(key, raising=False)

    settings = load_settings(env_file=env_file)
    assert settings.require_notification_chat is True
    assert settings.require_group_status_destination is True
    assert settings.require_cashier_destination is False


@pytest.mark.asyncio
async def test_required_destination_inaccessible_blocks_and_optional_inaccessible_allows(tmp_path: Path):
    # Case 1: Optional cashier inaccessible -> required_ok=True
    settings_opt = _make_settings(
        tmp_path,
        enable_cashier_notifications=True,
        cashier_chat_id=555666777,
        require_cashier_destination=False,
    )

    class _Client:
        def __init__(self, fail_target: int):
            self.fail_target = fail_target
            self.send_message = AsyncMock()

        async def get_dialogs(self):
            return []

        async def get_input_entity(self, target):
            if target == self.fail_target:
                raise ValueError("Cannot find entity")
            return target

        async def get_entity(self, target):
            if target == "me":
                return SimpleNamespace(is_self=True)
            if target == settings_opt.task_group_id:
                return SimpleNamespace(megagroup=True, broadcast=False, left=False, kicked=False, deactivated=False)
            return SimpleNamespace(deleted=False)

        async def get_permissions(self, _entity, _user="me"):
            return SimpleNamespace(is_admin=True, is_creator=False, is_banned=False, has_left=False)

        async def iter_messages(self, _target, limit=1):
            yield SimpleNamespace(id=1)

    c1 = _Client(fail_target=555666777)
    req_ok, details = await verify_destinations(c1, settings_opt, logging.getLogger("test"))
    assert req_ok is True
    assert get_failed_required_destinations(details) == []
    assert details["CASHIER_CHAT_ID"]["tier"] == "optional"
    assert str(details["CASHIER_CHAT_ID"]["status"]).startswith("error:")
    assert c1.send_message.await_count == 0

    # Case 2: Mandatory cashier inaccessible -> required_ok=False and identifies CASHIER_CHAT_ID
    settings_req = _make_settings(
        tmp_path,
        enable_cashier_notifications=True,
        cashier_chat_id=555666777,
        require_cashier_destination=True,
    )
    c2 = _Client(fail_target=555666777)
    req_ok2, details2 = await verify_destinations(c2, settings_req, logging.getLogger("test"))
    assert req_ok2 is False
    assert get_failed_required_destinations(details2) == ["CASHIER_CHAT_ID"]
    assert details2["CASHIER_CHAT_ID"]["tier"] == "required"

    # Case 3: Source TASK_GROUP_ID is ALWAYS required
    c3 = _Client(fail_target=settings_opt.task_group_id)
    req_ok3, details3 = await verify_destinations(c3, settings_opt, logging.getLogger("test"))
    assert req_ok3 is False
    assert get_failed_required_destinations(details3) == ["TASK_GROUP_ID"]


@pytest.mark.asyncio
async def test_required_group_lacks_send_permission_fails_even_when_entity_resolves(tmp_path: Path):
    settings = _make_settings(
        tmp_path,
        enable_group_status_notifications=True,
        group_status_chat_id=-1001234567890,
        require_group_status_destination=True,
    )

    class _ReadOnlyGroupClient:
        def __init__(self):
            self.send_message = AsyncMock()

        async def get_dialogs(self):
            return []

        async def get_input_entity(self, target):
            return target

        async def get_entity(self, target):
            if target == "me":
                return SimpleNamespace(is_self=True)
            # Non-admin members cannot send messages due to default_banned_rights.send_messages=True
            return SimpleNamespace(
                megagroup=True,
                broadcast=False,
                left=False,
                kicked=False,
                deactivated=False,
                default_banned_rights=SimpleNamespace(send_messages=True, view_messages=False),
            )

        async def get_permissions(self, _entity, user=None):
            if user is None:
                return SimpleNamespace(send_messages=True, view_messages=False)
            return SimpleNamespace(
                is_admin=False,
                is_creator=False,
                is_banned=False,
                has_left=False,
                post_messages=False,
            )

        async def iter_messages(self, _target, limit=1):
            yield SimpleNamespace(id=1)

    client = _ReadOnlyGroupClient()
    req_ok, details = await verify_destinations(client, settings, logging.getLogger("test"))

    # Reading the task group succeeds, but sending to the mandatory group status destination FAILS
    assert details["TASK_GROUP_ID"]["status"] == "ok"
    assert details["TASK_GROUP_ID"]["permission_status"] == "verified"
    assert details["GROUP_STATUS_CHAT_ID"]["entity_resolved"] is True
    assert details["GROUP_STATUS_CHAT_ID"]["permission_status"] == "denied"
    assert str(details["GROUP_STATUS_CHAT_ID"]["status"]).startswith("error:")
    assert req_ok is False
    assert get_failed_required_destinations(details) == ["GROUP_STATUS_CHAT_ID"]
    assert client.send_message.await_count == 0


@pytest.mark.asyncio
async def test_private_chat_reports_limitation_honestly_without_sending_test_message(tmp_path: Path):
    settings = _make_settings(
        tmp_path,
        notification_chat_id=99887766,
        enable_cashier_notifications=True,
        cashier_chat_id=555666777,
        require_cashier_destination=True,
    )

    class _PrivateChatClient:
        def __init__(self):
            self.send_message = AsyncMock()

        async def get_dialogs(self):
            return []

        async def get_input_entity(self, target):
            return target

        async def get_entity(self, target):
            if target == settings.task_group_id:
                return SimpleNamespace(megagroup=True, broadcast=False, left=False, kicked=False, deactivated=False)
            return SimpleNamespace(is_self=False, deleted=False)

        async def get_permissions(self, _entity, _user="me"):
            return SimpleNamespace(is_admin=False, is_creator=False, is_banned=False, has_left=False)

        async def iter_messages(self, _target, limit=1):
            yield SimpleNamespace(id=1)

    client = _PrivateChatClient()
    req_ok, details = await verify_destinations(client, settings, logging.getLogger("test"))

    assert req_ok is True
    assert details["CASHIER_CHAT_ID"]["status"] == "ok_unverified_send"
    assert details["CASHIER_CHAT_ID"]["permission_status"] == "unverified_private_chat"
    assert "without sending a message" in str(details["CASHIER_CHAT_ID"]["detail"])
    assert client.send_message.await_count == 0


@pytest.mark.asyncio
async def test_auth_login_failure_exit_codes_and_session_permissions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    # 1. Config error -> exit code 2
    bad_env = tmp_path / "bad.env"
    bad_env.write_text("TELEGRAM_API_ID=not_an_int\n", encoding="utf-8")
    monkeypatch.delenv("TELEGRAM_API_ID", raising=False)
    assert await auth_login._authorize(env_file=bad_env) == 2

    # 2. Bot account -> exit code 3
    settings = _make_settings(
        tmp_path,
        enable_group_status_notifications=True,
        group_status_chat_id=-1001234567890,
        require_group_status_destination=True,
    )
    settings.session_file_path.write_text("dummy", encoding="utf-8")

    class _BotClient:
        async def start(self):
            return None

        async def get_me(self):
            return SimpleNamespace(id=1, username="mybot", bot=True)

        async def disconnect(self):
            return None

    monkeypatch.setattr(auth_login, "load_settings", lambda env_file=None: settings)
    monkeypatch.setattr(auth_login, "build_telegram_client", lambda _s: _BotClient())
    assert await auth_login._authorize() == 3

    # 3. Required destination lacks send permission -> exit code 4, exact destination named, session 0600
    class _RestrictedClient:
        async def start(self):
            return None

        async def get_me(self):
            return SimpleNamespace(id=12345, username="owner", bot=False)

        async def get_dialogs(self):
            return []

        async def get_input_entity(self, target):
            return target

        async def get_entity(self, target):
            if target == "me":
                return SimpleNamespace(is_self=True)
            return SimpleNamespace(
                megagroup=True,
                broadcast=False,
                left=False,
                kicked=False,
                deactivated=False,
                default_banned_rights=SimpleNamespace(send_messages=True, view_messages=False),
            )

        async def get_permissions(self, _entity, user=None):
            if user is None:
                return SimpleNamespace(send_messages=True, view_messages=False)
            return SimpleNamespace(is_admin=False, is_creator=False, is_banned=False, has_left=False)

        async def iter_messages(self, _target, limit=1):
            yield SimpleNamespace(id=1)

        async def disconnect(self):
            return None

    monkeypatch.setattr(auth_login, "build_telegram_client", lambda _s: _RestrictedClient())
    code = await auth_login._authorize()
    captured = capsys.readouterr()
    assert code == 4
    assert "GROUP_STATUS_CHAT_ID" in captured.err
    assert (settings.session_file_path.stat().st_mode & 0o777) == 0o600


@pytest.mark.asyncio
async def test_startup_stops_on_preflight_failure_and_health_check_reports_unhealthy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    settings = _make_settings(
        tmp_path,
        enable_group_status_notifications=True,
        group_status_chat_id=-1001234567890,
        require_group_status_destination=True,
        enforce_schedule_window=False,
    )
    settings.session_file_path.write_text("dummy", encoding="utf-8")

    class _FakeMonitorClient:
        def __init__(self):
            self._connected = True

        def is_connected(self):
            return self._connected

        async def disconnect(self):
            self._connected = False

        async def get_dialogs(self):
            return []

        async def get_input_entity(self, target):
            return target

        async def get_entity(self, target):
            if target == "me":
                return SimpleNamespace(is_self=True)
            return SimpleNamespace(
                megagroup=True,
                broadcast=False,
                left=False,
                kicked=False,
                deactivated=False,
                default_banned_rights=SimpleNamespace(send_messages=True, view_messages=False),
            )

        async def get_permissions(self, _entity, user=None):
            if user is None:
                return SimpleNamespace(send_messages=True, view_messages=False)
            return SimpleNamespace(is_admin=False, is_creator=False, is_banned=False, has_left=False)

        async def iter_messages(self, _target, limit=1):
            yield SimpleNamespace(id=1)

    monkeypatch.setattr("app.main.build_telegram_client", lambda _s: _FakeMonitorClient())
    monkeypatch.setattr(
        "app.main.ensure_personal_session_authorized",
        AsyncMock(return_value={"user_id": 12345, "username": "owner"}),
    )

    exit_code = await run_monitor(settings)
    captured = capsys.readouterr()
    assert exit_code == 4
    assert "GROUP_STATUS_CHAT_ID" in captured.err

    # Heartbeat must record preflight_failed and exact failed destination
    hb = json.loads(settings.heartbeat_path.read_text(encoding="utf-8"))
    assert hb["status"] == "preflight_failed"
    assert hb["connected"] is False
    assert hb["failed_destinations"] == ["GROUP_STATUS_CHAT_ID"]

    # Health check must report unhealthy BOTH inside and outside working hours
    settings_enforced = _make_settings(
        tmp_path,
        enforce_schedule_window=True,
        sqlite_db_path=settings.sqlite_db_path,
        heartbeat_path=settings.heartbeat_path,
    )
    for dt in (
        datetime(2026, 12, 28, 12, 0, 0, tzinfo=CAIRO),  # inside window
        datetime(2026, 12, 28, 22, 0, 0, tzinfo=CAIRO),  # outside window
    ):
        hc_code = run_health_check(settings_enforced, now=dt)
        assert hc_code == 1
        hc_out = json.loads(capsys.readouterr().out)
        assert hc_out["healthy"] is False
        assert hc_out["state"] == "preflight_failed"
        assert any("GROUP_STATUS_CHAT_ID" in err for err in hc_out["errors"])
