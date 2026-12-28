"""Incoming message orchestration pipeline: filter -> parse -> persist -> notify."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from app.admin_detector import AdminDetector
from app.database import TaskDatabase, TaskStatus
from app.logging_config import log_event
from app.notifications import NotificationService
from app.task_parser import ParseStatus, parse_task_message


class MessageProcessor:
    """Deterministic pipeline for handling each incoming Telegram message event."""

    def __init__(
        self,
        *,
        admin_detector: AdminDetector,
        database: TaskDatabase,
        notifications: NotificationService,
        logger: logging.Logger,
    ) -> None:
        self.admin_detector = admin_detector
        self.database = database
        self.notifications = notifications
        self.logger = logger

    async def process_message(
        self,
        *,
        chat_id: int | None,
        sender_id: int | None,
        message_id: int,
        text: str | None,
        received_at: datetime | None = None,
    ) -> str:
        """Process one incoming message and return its classification outcome."""
        ts = received_at or datetime.now(timezone.utc)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        received_iso = ts.astimezone(timezone.utc).isoformat()
        safe_chat_id = chat_id if chat_id is not None else 0

        # 1. Verify group and administrator numeric user ID
        check = self.admin_detector.check(chat_id=chat_id, sender_id=sender_id)
        # Always advance the target group cursor even for non-admin messages so catch-up stays fast
        if chat_id is not None and check.reason != "wrong_chat_id":
            self.database.update_last_message_id(chat_id, message_id)

        if not check.is_authorized:
            self.database.record_message_audit(
                chat_id=safe_chat_id,
                message_id=message_id,
                sender_id=sender_id,
                classification=f"IGNORED_{check.reason.upper()}",
                received_at=received_iso,
            )
            log_event(
                self.logger,
                logging.DEBUG,
                "Ignored message",
                reason=check.reason,
                chat_id=chat_id,
                sender_id=sender_id,
                message_id=message_id,
            )
            return f"ignored:{check.reason}"

        # 2. Parse task message deterministically
        parse_result = parse_task_message(
            text=text,
            message_id=message_id,
            sender_id=int(sender_id),  # type: ignore[arg-type]
            chat_id=int(chat_id),  # type: ignore[arg-type]
            received_at=ts,
        )

        if parse_result.status == ParseStatus.NOT_A_TASK:
            self.database.record_message_audit(
                chat_id=safe_chat_id,
                message_id=message_id,
                sender_id=sender_id,
                classification="ADMIN_NON_TASK",
                error_info=parse_result.error_reason,
                received_at=received_iso,
            )
            log_event(
                self.logger,
                logging.INFO,
                "Admin message is not a task",
                message_id=message_id,
                reason=parse_result.error_reason,
            )
            return "admin_non_task"

        if parse_result.status == ParseStatus.INVALID_TASK:
            self.database.record_message_audit(
                chat_id=safe_chat_id,
                message_id=message_id,
                sender_id=sender_id,
                classification=TaskStatus.PARSE_ERROR.value,
                error_info=parse_result.error_reason,
                received_at=received_iso,
            )
            log_event(
                self.logger,
                logging.WARNING,
                "Admin task message failed parsing",
                message_id=message_id,
                reason=parse_result.error_reason,
                missing_fields=list(parse_result.missing_fields),
            )
            await self.notifications.notify_parse_error(
                message_id=message_id,
                parse_result=parse_result,
                received_at=received_iso,
            )
            return "parse_error"

        # 3. Persist valid task with duplicate detection
        assert parse_result.task is not None
        task = parse_result.task
        insert_res = self.database.insert_task(task)

        if insert_res.is_duplicate:
            self.database.record_message_audit(
                chat_id=safe_chat_id,
                message_id=message_id,
                sender_id=sender_id,
                classification=TaskStatus.DUPLICATE.value,
                error_info=insert_res.duplicate_reason,
                received_at=received_iso,
            )
            log_event(
                self.logger,
                logging.INFO,
                "Duplicate task detected",
                task_number=task.task_number,
                message_id=message_id,
                reason=insert_res.duplicate_reason,
                existing_task_id=insert_res.task_id,
            )
            await self.notifications.notify_duplicate(
                task,
                insert_res.duplicate_reason or "duplicate",
                insert_res.task_id,
            )
            return "duplicate"

        assert insert_res.task_id is not None
        self.database.record_message_audit(
            chat_id=safe_chat_id,
            message_id=message_id,
            sender_id=sender_id,
            classification=TaskStatus.DETECTED.value,
            received_at=received_iso,
        )
        log_event(
            self.logger,
            logging.INFO,
            "New task detected and stored",
            task_id=insert_res.task_id,
            task_number=task.task_number,
            business_name=task.business_name,
            message_id=message_id,
        )

        # 4. Send notification via personal account (independent per-destination status)
        final_status = await self.notifications.notify_new_task(task, insert_res.task_id)
        if final_status == TaskStatus.NOTIFIED:
            return "notified"
        if final_status == TaskStatus.PARTIALLY_NOTIFIED:
            return "partially_notified"
        return "notification_failed"


async def handle_telethon_event(event: Any, processor: MessageProcessor) -> str:
    """Adapter converting a Telethon NewMessage.Event into MessageProcessor arguments."""
    message = event.message
    chat_id = getattr(event, "chat_id", None)
    sender_id = getattr(event, "sender_id", None)
    if sender_id is None and message is not None:
        sender_id = getattr(message, "sender_id", None)
    message_id = int(getattr(message, "id", 0))
    text = getattr(message, "message", None)
    received_at = getattr(message, "date", None)
    return await processor.process_message(
        chat_id=int(chat_id) if chat_id is not None else None,
        sender_id=int(sender_id) if sender_id is not None else None,
        message_id=message_id,
        text=text,
        received_at=received_at,
    )
