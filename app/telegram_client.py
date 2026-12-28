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
    """Enforce owner-only (0600) permissions on the Telethon session file; fail closed on error."""
    if not session_file.exists():
        return
    try:
        os.chmod(session_file, 0o600)
        mode = session_file.stat().st_mode & 0o777
    except OSError as exc:
        raise PersonalAuthRequiredError(
            f"Failed to restrict permissions on session file {session_file}: {exc}. "
            "Refusing to run with potentially insecure session permissions."
        ) from exc

    if mode & 0o077 != 0:
        raise PersonalAuthRequiredError(
            f"Session file {session_file} has overly permissive mode {oct(mode)}. "
            "Expected 0o600 (owner read/write only). Refusing to run."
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


async def verify_destinations(
    client: TelegramClient,
    settings: Settings,
    logger: logging.Logger,
) -> dict[str, str]:
    """Preflight-resolve all configured Telegram chat destinations (refreshing dialogs once if needed).

    Returns a mapping of destination_label -> "ok" | "error: <detail>".
    """
    targets: list[tuple[str, int | str]] = [
        ("TASK_GROUP_ID", settings.task_group_id),
        ("NOTIFICATION_CHAT_ID", settings.notification_chat_id),
    ]
    if settings.enable_group_status_notifications and settings.group_status_chat_id is not None:
        targets.append(("GROUP_STATUS_CHAT_ID", settings.group_status_chat_id))
    if settings.enable_cashier_notifications and settings.cashier_chat_id is not None:
        targets.append(("CASHIER_CHAT_ID", settings.cashier_chat_id))

    dialogs_loaded = False
    results: dict[str, str] = {}

    for label, target in targets:
        try:
            await client.get_input_entity(target)
            results[label] = "ok"
            continue
        except Exception as first_exc:
            if not dialogs_loaded:
                try:
                    await client.get_dialogs()
                    dialogs_loaded = True
                except Exception as dlg_exc:
                    results[label] = f"error: failed loading dialogs: {dlg_exc}"
                    log_event(logger, logging.ERROR, "Failed refreshing dialogs", error=str(dlg_exc))
                    continue
            try:
                await client.get_input_entity(target)
                results[label] = "ok"
            except Exception as second_exc:
                err = f"{type(second_exc).__name__}: {second_exc}"
                results[label] = f"error: {err}"
                log_event(
                    logger,
                    logging.ERROR,
                    "Destination preflight resolution failed",
                    label=label,
                    target=str(target),
                    error=err,
                    initial_error=str(first_exc),
                )

    return results
