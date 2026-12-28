"""Personal-account Telethon client management with strict no-bot-fallback policy."""

from __future__ import annotations

import logging
import os
from pathlib import Path

from telethon import TelegramClient

from app.config import Settings
from app.logging_config import log_event


class PersonalAuthRequiredError(RuntimeError):
    """Raised when the personal Telegram MTProto session is missing or unauthorized.

    By design, this application never falls back to a Telegram bot.
    """


def compute_backoff_delay(attempt: int, base_delay: int, max_delay: int) -> int:
    """Calculate bounded exponential backoff delay in seconds."""
    if attempt <= 0:
        return base_delay
    return min(max_delay, base_delay * (2 ** (attempt - 1)))


def restrict_session_permissions(session_file: Path, logger: logging.Logger) -> None:
    """Ensure the Telethon session file is readable/writable only by its owner (0600)."""
    if not session_file.exists():
        return
    try:
        os.chmod(session_file, 0o600)
    except OSError as exc:
        log_event(
            logger,
            logging.WARNING,
            "Could not restrict session file permissions",
            session_file=str(session_file),
            error=str(exc),
        )


def build_telegram_client(settings: Settings) -> TelegramClient:
    """Create a Telethon user client configured for the personal MTProto session."""
    return TelegramClient(
        session=str(settings.telegram_session_path),
        api_id=settings.telegram_api_id,
        api_hash=settings.telegram_api_hash,
        auto_reconnect=True,
        connection_retries=None,
        retry_delay=settings.reconnect_base_delay_seconds,
    )


async def ensure_personal_session_authorized(
    client: TelegramClient,
    settings: Settings,
    logger: logging.Logger,
) -> dict[str, str | int]:
    """Connect and verify the existing personal-account session without interactive prompts.

    Never attempts bot login or interactive OTP entry during daemon execution.
    """
    session_file = settings.session_file_path
    if not session_file.exists():
        raise PersonalAuthRequiredError(
            f"Telethon session file not found at {session_file}. "
            "Run 'python3 scripts/auth_login.py' manually on your VPS to authorize your personal account. "
            "Bot API fallback is disabled by policy."
        )

    restrict_session_permissions(session_file, logger)

    if not client.is_connected():
        await client.connect()

    if not await client.is_user_authorized():
        raise PersonalAuthRequiredError(
            "Personal Telegram session is not authorized (expired or revoked). "
            "Re-run 'python3 scripts/auth_login.py' manually on your VPS. "
            "Bot API fallback is disabled by policy."
        )

    me = await client.get_me()
    if getattr(me, "bot", False):
        raise PersonalAuthRequiredError(
            "The loaded session belongs to a bot account, not a personal Telegram account. "
            "Refusing to run."
        )

    user_info: dict[str, str | int] = {
        "user_id": int(me.id),
        "username": getattr(me, "username", None) or "",
    }
    log_event(
        logger,
        logging.INFO,
        "Authorized personal Telegram account",
        user_id=user_info["user_id"],
        username=user_info["username"],
    )
    return user_info
