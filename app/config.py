"""Application configuration loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Union
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class ConfigError(ValueError):
    """Raised when configuration is missing or invalid."""


def _parse_bool(name: str, value: str | None, default: bool = False) -> bool:
    if value is None or value.strip() == "":
        return default
    cleaned = value.strip().lower()
    if cleaned in {"1", "true", "yes", "on"}:
        return True
    if cleaned in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(
        f"Environment variable {name} must be a boolean (true/false, 1/0, yes/no, on/off), got {value!r}"
    )


def _parse_int(name: str, value: str | None, default: int | None = None) -> int:
    if value is None or value.strip() == "":
        if default is not None:
            return default
        raise ConfigError(f"Missing required integer environment variable: {name}")
    try:
        return int(value.strip())
    except ValueError as exc:
        raise ConfigError(f"Environment variable {name} must be an integer, got {value!r}") from exc


def _parse_chat_target(name: str, value: str | None, default: Union[int, str, None] = None) -> Union[int, str, None]:
    if value is None or value.strip() == "":
        return default
    cleaned = value.strip()
    if cleaned.lower() == "me":
        return "me"
    try:
        return int(cleaned)
    except ValueError as exc:
        raise ConfigError(f"Environment variable {name} must be a numeric Telegram ID or 'me', got {value!r}") from exc


def _require_str(name: str, value: str | None) -> str:
    if value is None or value.strip() == "":
        raise ConfigError(f"Missing required environment variable: {name}")
    return value.strip()


def _is_within_directory(path: Path, directory: Path) -> bool:
    try:
        path.resolve().relative_to(directory.resolve())
        return True
    except ValueError:
        return False


@dataclass(frozen=True)
class Settings:
    """Validated immutable configuration for the monitoring agent."""

    telegram_api_id: int
    telegram_api_hash: str
    telegram_session_path: Path

    task_group_id: int
    admin_user_id: int

    notification_chat_id: Union[int, str]
    enable_group_status_notifications: bool
    group_status_chat_id: Union[int, str, None]
    enable_cashier_notifications: bool
    cashier_chat_id: Union[int, str, None]
    notify_on_duplicate: bool
    notify_on_parse_error: bool

    sqlite_db_path: Path
    log_dir: Path
    log_level: str
    log_format: str
    heartbeat_path: Path

    timezone_name: str
    schedule_start_hour: int
    schedule_start_minute: int
    schedule_end_hour: int
    schedule_end_minute: int
    enforce_schedule_window: bool

    reconnect_base_delay_seconds: int
    reconnect_max_delay_seconds: int
    health_check_interval_seconds: int
    max_heartbeat_age_seconds: int

    allow_session_inside_repo: bool = False
    require_notification_chat: bool = True
    require_group_status_destination: bool = False
    require_cashier_destination: bool = False

    @property
    def timezone(self) -> ZoneInfo:
        return ZoneInfo(self.timezone_name)

    @property
    def session_file_path(self) -> Path:
        """Actual path Telethon writes to on disk (with .session suffix)."""
        raw = str(self.telegram_session_path)
        return Path(raw if raw.endswith(".session") else f"{raw}.session")

    def validate_security(self) -> None:
        """Enforce security and mandatory destination configuration invariants before connecting."""
        if not self.allow_session_inside_repo and _is_within_directory(self.session_file_path, PROJECT_ROOT):
            raise ConfigError(
                "TELEGRAM_SESSION_PATH must be stored OUTSIDE the project repository "
                f"({PROJECT_ROOT}). Current path: {self.session_file_path}"
            )
        if self.task_group_id == 0:
            raise ConfigError("TASK_GROUP_ID cannot be 0.")
        if self.admin_user_id <= 0:
            raise ConfigError("ADMIN_USER_ID must be a positive Telegram numeric user ID.")
        if self.require_notification_chat and (
            self.notification_chat_id is None or str(self.notification_chat_id).strip() == ""
        ):
            raise ConfigError(
                "NOTIFICATION_CHAT_ID must be set when REQUIRE_NOTIFICATION_CHAT=true."
            )
        if self.require_group_status_destination and not self.enable_group_status_notifications:
            raise ConfigError(
                "ENABLE_GROUP_STATUS_NOTIFICATIONS must be true when REQUIRE_GROUP_STATUS_DESTINATION=true."
            )
        if (self.enable_group_status_notifications or self.require_group_status_destination) and (
            self.group_status_chat_id is None
        ):
            raise ConfigError(
                "GROUP_STATUS_CHAT_ID must be set when group status notifications are enabled or required."
            )
        if self.require_cashier_destination and not self.enable_cashier_notifications:
            raise ConfigError(
                "ENABLE_CASHIER_NOTIFICATIONS must be true when REQUIRE_CASHIER_DESTINATION=true."
            )
        if (self.enable_cashier_notifications or self.require_cashier_destination) and (
            self.cashier_chat_id is None
        ):
            raise ConfigError(
                "CASHIER_CHAT_ID must be set when cashier notifications are enabled or required."
            )

    def ensure_directories(self) -> None:
        """Create required runtime directories with restrictive permissions."""
        for directory in (
            self.session_file_path.parent,
            self.sqlite_db_path.parent,
            self.log_dir,
            self.heartbeat_path.parent,
        ):
            directory.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(directory, 0o700)
            except OSError:
                # Non-fatal on filesystems that do not support POSIX chmod
                pass


def load_settings(env_file: Path | str | None = None, *, load_dotenv_file: bool = True) -> Settings:
    """Load and validate Settings from environment variables (and optional .env)."""
    if load_dotenv_file:
        load_dotenv(dotenv_path=env_file, override=False)

    api_id = _parse_int("TELEGRAM_API_ID", os.getenv("TELEGRAM_API_ID"))
    api_hash = _require_str("TELEGRAM_API_HASH", os.getenv("TELEGRAM_API_HASH"))
    if api_hash == "replace_with_your_32_char_api_hash":
        raise ConfigError("TELEGRAM_API_HASH is still set to the placeholder value from .env.example.")

    default_data_dir = Path.home() / ".local" / "share" / "telegram-task-monitor"
    session_path = Path(
        os.getenv("TELEGRAM_SESSION_PATH", str(default_data_dir / "personal_account")).strip()
    ).expanduser()

    task_group_id = _parse_int("TASK_GROUP_ID", os.getenv("TASK_GROUP_ID"))
    admin_user_id = _parse_int("ADMIN_USER_ID", os.getenv("ADMIN_USER_ID"))

    notification_chat_id = _parse_chat_target(
        "NOTIFICATION_CHAT_ID", os.getenv("NOTIFICATION_CHAT_ID"), default="me"
    )
    assert notification_chat_id is not None

    group_status_chat_id = _parse_chat_target("GROUP_STATUS_CHAT_ID", os.getenv("GROUP_STATUS_CHAT_ID"))
    cashier_chat_id = _parse_chat_target("CASHIER_CHAT_ID", os.getenv("CASHIER_CHAT_ID"))

    timezone_name = os.getenv("TIMEZONE", "Africa/Cairo").strip() or "Africa/Cairo"
    # Validate timezone immediately
    try:
        ZoneInfo(timezone_name)
    except Exception as exc:
        raise ConfigError(f"Invalid TIMEZONE value: {timezone_name!r}") from exc

    start_hour = _parse_int("SCHEDULE_START_HOUR", os.getenv("SCHEDULE_START_HOUR"), 10)
    start_minute = _parse_int("SCHEDULE_START_MINUTE", os.getenv("SCHEDULE_START_MINUTE"), 0)
    end_hour = _parse_int("SCHEDULE_END_HOUR", os.getenv("SCHEDULE_END_HOUR"), 20)
    end_minute = _parse_int("SCHEDULE_END_MINUTE", os.getenv("SCHEDULE_END_MINUTE"), 0)

    for label, hour in (("SCHEDULE_START_HOUR", start_hour), ("SCHEDULE_END_HOUR", end_hour)):
        if not 0 <= hour <= 23:
            raise ConfigError(f"{label} must be between 0 and 23, got {hour}.")
    for label, minute in (("SCHEDULE_START_MINUTE", start_minute), ("SCHEDULE_END_MINUTE", end_minute)):
        if not 0 <= minute <= 59:
            raise ConfigError(f"{label} must be between 0 and 59, got {minute}.")

    if (start_hour, start_minute) >= (end_hour, end_minute):
        raise ConfigError("Operating schedule start time must be earlier than end time.")

    base_delay = _parse_int("RECONNECT_BASE_DELAY_SECONDS", os.getenv("RECONNECT_BASE_DELAY_SECONDS"), 5)
    max_delay = _parse_int("RECONNECT_MAX_DELAY_SECONDS", os.getenv("RECONNECT_MAX_DELAY_SECONDS"), 300)
    if base_delay < 1 or max_delay < base_delay:
        raise ConfigError("Reconnect delays must satisfy 1 <= base <= max.")

    settings = Settings(
        telegram_api_id=api_id,
        telegram_api_hash=api_hash,
        telegram_session_path=session_path,
        task_group_id=task_group_id,
        admin_user_id=admin_user_id,
        notification_chat_id=notification_chat_id,
        enable_group_status_notifications=_parse_bool(
            "ENABLE_GROUP_STATUS_NOTIFICATIONS", os.getenv("ENABLE_GROUP_STATUS_NOTIFICATIONS"), False
        ),
        group_status_chat_id=group_status_chat_id,
        enable_cashier_notifications=_parse_bool(
            "ENABLE_CASHIER_NOTIFICATIONS", os.getenv("ENABLE_CASHIER_NOTIFICATIONS"), False
        ),
        cashier_chat_id=cashier_chat_id,
        notify_on_duplicate=_parse_bool("NOTIFY_ON_DUPLICATE", os.getenv("NOTIFY_ON_DUPLICATE"), True),
        notify_on_parse_error=_parse_bool("NOTIFY_ON_PARSE_ERROR", os.getenv("NOTIFY_ON_PARSE_ERROR"), True),
        sqlite_db_path=Path(
            os.getenv("SQLITE_DB_PATH", str(default_data_dir / "tasks.db")).strip()
        ).expanduser(),
        log_dir=Path(os.getenv("LOG_DIR", str(default_data_dir / "logs")).strip()).expanduser(),
        log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
        log_format=os.getenv("LOG_FORMAT", "json").strip().lower(),
        heartbeat_path=Path(
            os.getenv("HEARTBEAT_PATH", str(default_data_dir / "heartbeat.json")).strip()
        ).expanduser(),
        timezone_name=timezone_name,
        schedule_start_hour=start_hour,
        schedule_start_minute=start_minute,
        schedule_end_hour=end_hour,
        schedule_end_minute=end_minute,
        enforce_schedule_window=_parse_bool(
            "ENFORCE_SCHEDULE_WINDOW", os.getenv("ENFORCE_SCHEDULE_WINDOW"), True
        ),
        reconnect_base_delay_seconds=base_delay,
        reconnect_max_delay_seconds=max_delay,
        health_check_interval_seconds=_parse_int(
            "HEALTH_CHECK_INTERVAL_SECONDS", os.getenv("HEALTH_CHECK_INTERVAL_SECONDS"), 60
        ),
        max_heartbeat_age_seconds=_parse_int(
            "MAX_HEARTBEAT_AGE_SECONDS", os.getenv("MAX_HEARTBEAT_AGE_SECONDS"), 180
        ),
        allow_session_inside_repo=_parse_bool(
            "ALLOW_SESSION_INSIDE_REPO", os.getenv("ALLOW_SESSION_INSIDE_REPO"), False
        ),
        require_notification_chat=_parse_bool(
            "REQUIRE_NOTIFICATION_CHAT", os.getenv("REQUIRE_NOTIFICATION_CHAT"), True
        ),
        require_group_status_destination=_parse_bool(
            "REQUIRE_GROUP_STATUS_DESTINATION", os.getenv("REQUIRE_GROUP_STATUS_DESTINATION"), False
        ),
        require_cashier_destination=_parse_bool(
            "REQUIRE_CASHIER_DESTINATION", os.getenv("REQUIRE_CASHIER_DESTINATION"), False
        ),
    )
    settings.validate_security()
    return settings
