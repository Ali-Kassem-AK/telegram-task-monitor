"""Incoming message orchestration pipeline: serialized filter -> parse -> persist -> notify -> cursor."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

from app.admin_detector import AdminDetector
from app.database import TaskDatabase, TaskStatus
from app.logging_config import log_event
from app.notifications import NotificationService
from app.task_parser import ParseStatus, parse_task_message


class MessageProcessor:
    """Serialized deterministic pipeline for handling incoming Telegram messages.

    Safety guarantee: the persisted sync cursor (`last_message_id`) is ONLY advanced
    after processing and database persistence complete without raising an exception.
    """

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
        self._lock = asyncio.Lock()

    async def process_message(
        self,
        *,
        chat_id: int | None,
        sender_id: int | None,
        message_id: int,
        text: str | None,
        received_at: datetime | None = None,
    ) -> str:
        """Process one incoming message under a serialization lock."""
        async with self._lock:
            return await self._process_message_unlocked(
                chat_id=chat_id,
                sender_id=sender_id,
                message_id=message_id,
                text=text,
                received_at=received_at,
            )

    async def _process_message_unlocked(
        self,
        *,
        chat_id: int | None,
        sender_id: int | None,
        message_id: int,
        text: str | None,
        received_at: datetime | None = None,
    ) -> str:
        ts = received_at or datetime.now(timezone.utc)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        received_iso = ts.astimezone(timezone.utc).isoformat()
        safe_chat_id = chat_id if chat_id is not None else 0

        # 1. Verify group and administrator numeric user ID
        check = self.admin_detector.check(chat_id=chat_id, sender_id=sender_id)
        is_target_group = chat_id is not None and check.reason != "wrong_chat_id"

        if not check.is_authorized:
            self.database.record_message_audit(
                chat_id=safe_chat_id,
                message_id=message_id,
                sender_id=sender_id,
                classification=f"IGNORED_{check.reason.upper()}",
                received_at=received_iso,
            )
            if is_target_group:
                self.database.update_last_message_id(chat_id, message_id)  # type: ignore[arg-type]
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
            self.database.update_last_message_id(int(chat_id), message_id)  # type: ignore[arg-type]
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
            self.database.update_last_message_id(int(chat_id), message_id)  # type: ignore[arg-type]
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
            self.database.update_last_message_id(int(chat_id), message_id)  # type: ignore[arg-type]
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

        # Advance cursor ONLY after DB persistence and notification dispatch completed without raising
        self.database.update_last_message_id(int(chat_id), message_id)  # type: ignore[arg-type]

        if final_status == TaskStatus.NOTIFIED:
            return "notified"
        if final_status == TaskStatus.PARTIALLY_NOTIFIED:
            return "partially_notified"
        return "notification_failed"


class LiveCatchupCoordinator:
    """Buffers live incoming messages during historical catch-up to prevent gaps or cursor races."""

    def __init__(self, *, processor: MessageProcessor, logger: logging.Logger) -> None:
        self.processor = processor
        self.logger = logger
        self._catching_up = True
        self._buffer: list[dict[str, Any]] = []
        self._state_lock = asyncio.Lock()

    @property
    def is_catching_up(self) -> bool:
        return self._catching_up

    async def handle_live_message(
        self,
        *,
        chat_id: int | None,
        sender_id: int | None,
        message_id: int,
        text: str | None,
        received_at: datetime | None = None,
    ) -> str:
        """Buffer message while catch-up is active; otherwise process immediately in order."""
        async with self._state_lock:
            if self._catching_up:
                self._buffer.append(
                    {
                        "chat_id": chat_id,
                        "sender_id": sender_id,
                        "message_id": message_id,
                        "text": text,
                        "received_at": received_at,
                    }
                )
                return "buffered"
            return await self.processor.process_message(
                chat_id=chat_id,
                sender_id=sender_id,
                message_id=message_id,
                text=text,
                received_at=received_at,
            )

    async def finish_catchup_and_drain(self) -> int:
        """Drain buffered live messages in ascending message_id order and switch to live mode."""
        processed = 0
        while True:
            async with self._state_lock:
                if not self._buffer:
                    self._catching_up = False
                    break
                # Deduplicate by message_id and sort ascending for strict ordered cursor advancement
                by_id: dict[int, dict[str, Any]] = {}
                for item in self._buffer:
                    by_id[int(item["message_id"])] = item
                batch = [by_id[mid] for mid in sorted(by_id)]
                self._buffer.clear()

            for item in batch:
                await self.processor.process_message(**item)
                processed += 1

        if processed > 0:
            log_event(self.logger, logging.INFO, "Drained buffered live messages after catch-up", count=processed)
        return processed


async def handle_telethon_event(event: Any, handler: MessageProcessor | LiveCatchupCoordinator) -> str:
    """Adapter converting a Telethon NewMessage.Event into processor/coordinator arguments."""
    message = event.message
    chat_id = getattr(event, "chat_id", None)
    sender_id = getattr(event, "sender_id", None)
    if sender_id is None and message is not None:
        sender_id = getattr(message, "sender_id", None)
    message_id = int(getattr(message, "id", 0))
    text = getattr(message, "message", None)
    received_at = getattr(message, "date", None)
    if isinstance(handler, LiveCatchupCoordinator):
        return await handler.handle_live_message(
            chat_id=int(chat_id) if chat_id is not None else None,
            sender_id=int(sender_id) if sender_id is not None else None,
            message_id=message_id,
            text=text,
            received_at=received_at,
        )
    return await handler.process_message(
        chat_id=int(chat_id) if chat_id is not None else None,
        sender_id=int(sender_id) if sender_id is not None else None,
        message_id=message_id,
        text=text,
        received_at=received_at,
    )
