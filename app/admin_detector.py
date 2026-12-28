"""Trusted administrator detection for incoming Telegram messages."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SenderCheckResult:
    """Result of verifying whether a message came from the trusted admin in the target group."""

    is_authorized: bool
    reason: str
    sender_id: int | None
    chat_id: int | None


class AdminDetector:
    """Validates that a message originates strictly from the configured group and admin ID."""

    def __init__(self, *, task_group_id: int, admin_user_id: int) -> None:
        if task_group_id == 0:
            raise ValueError("task_group_id must be non-zero")
        if admin_user_id <= 0:
            raise ValueError("admin_user_id must be a positive integer")
        self.task_group_id = task_group_id
        self.admin_user_id = admin_user_id

    def check(self, *, chat_id: int | None, sender_id: int | None) -> SenderCheckResult:
        """Check whether an incoming message matches both the target group and admin user ID."""
        if chat_id is None:
            return SenderCheckResult(
                is_authorized=False,
                reason="missing_chat_id",
                sender_id=sender_id,
                chat_id=chat_id,
            )

        if chat_id != self.task_group_id:
            return SenderCheckResult(
                is_authorized=False,
                reason="wrong_chat_id",
                sender_id=sender_id,
                chat_id=chat_id,
            )

        if sender_id is None:
            return SenderCheckResult(
                is_authorized=False,
                reason="missing_sender_id",
                sender_id=sender_id,
                chat_id=chat_id,
            )

        if sender_id != self.admin_user_id:
            return SenderCheckResult(
                is_authorized=False,
                reason="unauthorized_sender",
                sender_id=sender_id,
                chat_id=chat_id,
            )

        return SenderCheckResult(
            is_authorized=True,
            reason="authorized_admin",
            sender_id=sender_id,
            chat_id=chat_id,
        )
