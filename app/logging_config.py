"""Structured logging configuration with rotating files and secret redaction."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

_SENSITIVE_KEY_PATTERNS = re.compile(r"(api_hash|password|otp|code|session|token|secret)", re.IGNORECASE)


_SENSITIVE_TEXT_PATTERNS = re.compile(
    r"((?:api_hash|password|otp|code|session|token|secret)\s*[=:]\s*)([^\s,'\"]+)",
    re.IGNORECASE,
)


def _redact_value(key: str, value: Any) -> Any:
    if _SENSITIVE_KEY_PATTERNS.search(key):
        return "[REDACTED]"
    if isinstance(value, str):
        return _SENSITIVE_TEXT_PATTERNS.sub(r"\1[REDACTED]", value)
    return value


def _redact_text(text: str) -> str:
    return _SENSITIVE_TEXT_PATTERNS.sub(r"\1[REDACTED]", text)


class JsonLogFormatter(logging.Formatter):
    """Formats log records as single-line JSON for reliable inspection."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": _redact_text(record.getMessage()),
        }

        extra_fields = getattr(record, "extra_fields", None)
        if isinstance(extra_fields, dict):
            for key, value in extra_fields.items():
                payload[key] = _redact_value(str(key), value)

        if record.exc_info:
            payload["exception"] = _redact_text(self.formatException(record.exc_info))

        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging(
    log_dir: Path | None = None,
    level: str = "INFO",
    log_format: str = "json",
) -> logging.Logger:
    """Configure root application logging to stdout and an optional rotating file."""
    root_logger = logging.getLogger()
    root_logger.setLevel(getattr(logging, level.upper(), logging.INFO))

    # Avoid duplicate handlers if re-configured in tests or reloads
    for handler in list(root_logger.handlers):
        root_logger.removeHandler(handler)

    if log_format == "json":
        formatter: logging.Formatter = JsonLogFormatter()
    else:
        formatter = logging.Formatter(
            fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S%z",
        )

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    root_logger.addHandler(stream_handler)

    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / "telegram-task-monitor.log"
        file_handler = RotatingFileHandler(
            filename=log_file,
            maxBytes=5 * 1024 * 1024,  # 5 MB
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        root_logger.addHandler(file_handler)

    # Reduce noisy Telethon internal logs unless DEBUG is explicitly enabled
    telethon_level = logging.DEBUG if level.upper() == "DEBUG" else logging.WARNING
    logging.getLogger("telethon").setLevel(telethon_level)

    return logging.getLogger("telegram_task_monitor")


def log_event(logger: logging.Logger, level: int, message: str, **fields: Any) -> None:
    """Log a message with structured key/value fields."""
    logger.log(level, message, extra={"extra_fields": fields})
