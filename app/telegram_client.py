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


def _is_group_or_channel(target: int | str, entity: object | None) -> bool:
    """Return True if target/entity represents a Telegram group, supergroup, or channel."""
    if entity is not None:
        cls_name = type(entity).__name__
        if cls_name in {"Chat", "Channel", "ChatForbidden", "ChannelForbidden"}:
            return True
        if getattr(entity, "broadcast", None) is not None or getattr(entity, "megagroup", None) is not None:
            return True
        if getattr(entity, "default_banned_rights", None) is not None:
            return True
    return isinstance(target, int) and target < 0


def _is_self_chat(target: int | str, entity: object | None) -> bool:
    """Return True if target/entity represents the authenticated user's own Saved Messages chat."""
    if isinstance(target, str) and target.lower() == "me":
        return True
    return bool(getattr(entity, "is_self", False))


def get_failed_required_destinations(preflight: dict[str, dict[str, object]]) -> list[str]:
    """Return labels of mandatory destinations that failed verification."""
    return [
        label
        for label, info in preflight.items()
        if info.get("tier") == "required" and str(info.get("status", "")).startswith("error:")
    ]


async def _resolve_destination_entity(
    client: object,
    target: int | str,
    dialogs_state: dict[str, bool],
    logger: logging.Logger,
) -> tuple[bool, object | None, str | None]:
    """Resolve input entity (and full entity if supported), refreshing dialogs at most once."""
    try:
        input_entity = await client.get_input_entity(target)  # type: ignore[attr-defined]
    except Exception as first_exc:
        if not dialogs_state["loaded"]:
            try:
                await client.get_dialogs()  # type: ignore[attr-defined]
                dialogs_state["loaded"] = True
            except Exception as dlg_exc:
                log_event(logger, logging.ERROR, "Failed refreshing dialogs", error=str(dlg_exc))
                return False, None, f"failed loading dialogs: {dlg_exc}"
        try:
            input_entity = await client.get_input_entity(target)  # type: ignore[attr-defined]
        except Exception as second_exc:
            return False, None, f"{type(second_exc).__name__}: {second_exc} (initial: {first_exc})"

    entity: object | None = input_entity
    get_entity_fn = getattr(client, "get_entity", None)
    if callable(get_entity_fn):
        try:
            entity = await get_entity_fn(target)
        except Exception as exc:
            return False, None, f"get_entity failed: {type(exc).__name__}: {exc}"

    return True, entity, None


async def _check_read_permissions(
    client: object,
    target: int | str,
    entity: object | None,
) -> tuple[bool, str, str]:
    """Check read access for the source task group without sending any messages.

    Returns (ok, permission_status, detail).
    """
    if getattr(entity, "left", False):
        return False, "denied", "Account has left the source task group."
    if getattr(entity, "kicked", False):
        return False, "denied", "Account was kicked/removed from the source task group."
    if getattr(entity, "deactivated", False):
        return False, "denied", "Source task group is deactivated."

    get_perms_fn = getattr(client, "get_permissions", None)
    if callable(get_perms_fn) and _is_group_or_channel(target, entity):
        try:
            perms = await get_perms_fn(entity if entity is not None else target, "me")
        except Exception as exc:
            return False, "denied", f"Permission lookup failed: {type(exc).__name__}: {exc}"

        if perms is not None:
            if getattr(perms, "has_left", False):
                return False, "denied", "Account is no longer a participant in the source task group."
            if getattr(perms, "view_messages", None) is False:
                return False, "denied", "Account lacks view_messages permission in the source task group."
            if getattr(perms, "is_banned", False):
                banned_rights = getattr(getattr(perms, "participant", None), "banned_rights", None)
                if banned_rights is None or getattr(banned_rights, "view_messages", False):
                    return False, "denied", "Account is banned from viewing messages in the source task group."

    iter_messages_fn = getattr(client, "iter_messages", None)
    if callable(iter_messages_fn):
        try:
            async for _ in iter_messages_fn(target, limit=1):
                break
        except Exception as exc:
            return False, "denied", f"History read check failed: {type(exc).__name__}: {exc}"
        return True, "verified", "Entity resolved and read access verified via supported Telegram history query."

    if callable(get_perms_fn) and _is_group_or_channel(target, entity):
        return True, "verified", "Entity resolved and participant read permissions verified."

    return (
        True,
        "unverified",
        "Entity resolved only; client did not expose read-verification methods (get_permissions/iter_messages).",
    )


async def _check_send_permissions(
    client: object,
    target: int | str,
    entity: object | None,
) -> tuple[bool, str, str]:
    """Check send permissions using supported Telegram methods without sending test messages.

    Returns (ok, permission_status, detail).
    """
    if _is_self_chat(target, entity):
        return True, "verified_self", "Personal Saved Messages (self) chat allows sending."

    if _is_group_or_channel(target, entity):
        if getattr(entity, "left", False):
            return False, "denied", "Account has left this destination chat."
        if getattr(entity, "kicked", False):
            return False, "denied", "Account was kicked/removed from this destination chat."
        if getattr(entity, "deactivated", False):
            return False, "denied", "Destination chat is deactivated."

        get_perms_fn = getattr(client, "get_permissions", None)
        if not callable(get_perms_fn):
            return (
                True,
                "unverified",
                "Entity resolved only; get_input_entity() does not prove send permission and client lacks get_permissions().",
            )

        try:
            perms = await get_perms_fn(entity if entity is not None else target, "me")
        except Exception as exc:
            return False, "denied", f"Send permission lookup failed: {type(exc).__name__}: {exc}"

        if perms is None:
            return False, "denied", "Could not retrieve participant permissions for this group/channel."
        if getattr(perms, "has_left", False):
            return False, "denied", "Account has left this destination chat."
        if getattr(perms, "send_messages", None) is False:
            return False, "denied", "Account lacks send_messages permission in this destination chat."
        if getattr(perms, "is_banned", False):
            banned_rights = getattr(getattr(perms, "participant", None), "banned_rights", None)
            if (
                banned_rights is None
                or getattr(banned_rights, "send_messages", False)
                or getattr(banned_rights, "view_messages", False)
            ):
                return False, "denied", "Account is restricted from sending messages in this destination chat."

        if getattr(entity, "broadcast", False):
            if not (getattr(perms, "is_creator", False) or getattr(perms, "post_messages", False)):
                return (
                    False,
                    "denied",
                    "Broadcast channel requires creator or post_messages admin permission to send.",
                )
        elif not getattr(perms, "is_admin", False) and not getattr(perms, "is_creator", False):
            default_banned = getattr(entity, "default_banned_rights", None)
            if default_banned is None:
                try:
                    default_banned = await get_perms_fn(entity if entity is not None else target)
                except TypeError:
                    default_banned = None
                except Exception as exc:
                    return (
                        False,
                        "denied",
                        f"Failed checking default chat send restrictions: {type(exc).__name__}: {exc}",
                    )
            if getattr(default_banned, "send_messages", False):
                return (
                    False,
                    "denied",
                    "Chat default_banned_rights prohibits non-admin members from sending messages.",
                )

        return True, "verified", "Entity resolved and group/channel send permissions verified."

    # Private user conversation: check deleted account flag, but do NOT send an unsolicited test message.
    if getattr(entity, "deleted", False):
        return False, "denied", "Target private user account is deleted."

    return (
        True,
        "unverified_private_chat",
        (
            "Entity resolved only; Telegram does not expose definitive send permissions for private user "
            "chats without sending a message (blocks/privacy restrictions cannot be verified offline). "
            "No unsolicited test message was sent."
        ),
    )


async def verify_destinations(
    client: TelegramClient,
    settings: Settings,
    logger: logging.Logger,
) -> tuple[bool, dict[str, dict[str, object]]]:
    """Verify configured Telegram destinations for entity resolution and supported permissions.

    - TASK_GROUP_ID is ALWAYS required (read access).
    - NOTIFICATION_CHAT_ID, GROUP_STATUS_CHAT_ID, and CASHIER_CHAT_ID follow explicit
      require_* configuration flags.
    - Never treats get_input_entity() success alone as proof of send permission.
    - Never sends unsolicited test messages.

    Returns (required_ok, details).
    """
    targets: list[tuple[str, int | str, str, str]] = [
        ("TASK_GROUP_ID", settings.task_group_id, "required", "read"),
        (
            "NOTIFICATION_CHAT_ID",
            settings.notification_chat_id,
            "required" if settings.require_notification_chat else "optional",
            "send",
        ),
    ]
    if settings.enable_group_status_notifications and settings.group_status_chat_id is not None:
        targets.append(
            (
                "GROUP_STATUS_CHAT_ID",
                settings.group_status_chat_id,
                "required" if settings.require_group_status_destination else "optional",
                "send",
            )
        )
    if settings.enable_cashier_notifications and settings.cashier_chat_id is not None:
        targets.append(
            (
                "CASHIER_CHAT_ID",
                settings.cashier_chat_id,
                "required" if settings.require_cashier_destination else "optional",
                "send",
            )
        )

    dialogs_state = {"loaded": False}
    details: dict[str, dict[str, object]] = {}
    required_ok = True

    for label, target, tier, operation in targets:
        resolved, entity, resolve_err = await _resolve_destination_entity(client, target, dialogs_state, logger)
        if not resolved:
            details[label] = {
                "tier": tier,
                "operation": operation,
                "target": str(target),
                "entity_resolved": False,
                "permission_status": "denied",
                "status": f"error: {resolve_err}",
                "detail": f"Failed to resolve destination entity: {resolve_err}",
            }
            if tier == "required":
                required_ok = False
                level = logging.CRITICAL
            else:
                level = logging.WARNING
            log_event(
                logger,
                level,
                "Destination preflight resolution failed",
                label=label,
                tier=tier,
                operation=operation,
                target=str(target),
                error=resolve_err,
            )
            continue

        if operation == "read":
            perm_ok, perm_status, detail = await _check_read_permissions(client, target, entity)
        else:
            perm_ok, perm_status, detail = await _check_send_permissions(client, target, entity)

        if not perm_ok:
            status_str = f"error: {detail}"
            if tier == "required":
                required_ok = False
                level = logging.CRITICAL
            else:
                level = logging.WARNING
            log_event(
                logger,
                level,
                "Destination preflight permission check failed",
                label=label,
                tier=tier,
                operation=operation,
                target=str(target),
                permission_status=perm_status,
                detail=detail,
            )
        elif perm_status in {"verified", "verified_self"}:
            status_str = "ok"
            log_event(
                logger,
                logging.INFO,
                "Destination preflight verified",
                label=label,
                tier=tier,
                operation=operation,
                target=str(target),
                permission_status=perm_status,
            )
        else:
            status_str = "ok_unverified_read" if operation == "read" else "ok_unverified_send"
            log_event(
                logger,
                logging.INFO,
                "Destination entity resolved with permission verification limitation",
                label=label,
                tier=tier,
                operation=operation,
                target=str(target),
                permission_status=perm_status,
                detail=detail,
            )

        details[label] = {
            "tier": tier,
            "operation": operation,
            "target": str(target),
            "entity_resolved": True,
            "permission_status": perm_status,
            "status": status_str,
            "detail": detail,
        }

    return required_ok, details
