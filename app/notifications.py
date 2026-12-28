"""Notification formatting, per-destination tracking, and retry queue via personal Telegram account."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any, Protocol, Union
from zoneinfo import ZoneInfo

from app.config import Settings
from app.database import TaskDatabase, TaskStatus
from app.logging_config import log_event
from app.task_parser import ParsedTask, ParseResult


class MessageSender(Protocol):
    """Minimal protocol satisfied by Telethon's TelegramClient.send_message."""

    async def send_message(self, entity: Union[int, str], message: str, link_preview: bool = False) -> Any: ...


def _parse_destination(raw: str) -> Union[int, str]:
    if raw.lower() == "me":
        return "me"
    try:
        return int(raw)
    except ValueError:
        return raw


def _format_local_time(iso_utc: str, tz_name: str) -> str:
    try:
        dt = datetime.fromisoformat(iso_utc)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo("UTC"))
        return dt.astimezone(ZoneInfo(tz_name)).strftime("%Y-%m-%d %H:%M:%S %Z")
    except ValueError:
        return iso_utc


def format_new_task_notification(task: ParsedTask, tz_name: str = "Africa/Cairo") -> str:
    """Format a clear notification for a newly detected task."""
    lines = [
        "NEW TASK DETECTED",
        f"Task Number: {task.task_number}",
        f"Business Name: {task.business_name}",
        f"Commission: {task.commission_amount or 'Not specified'}",
        f"Maps URL: {task.maps_url}",
    ]
    if task.deadline_text:
        lines.append(f"Duration / Deadline: {task.deadline_text}")
    if task.next_task_time:
        lines.append(f"Next Task: {task.next_task_time}")
    lines.append(f"Received: {_format_local_time(task.received_at, tz_name)}")
    lines.append(f"Message ID: {task.message_id}")
    return "\n".join(lines)


def format_status_report(task: ParsedTask, tz_name: str = "Africa/Cairo") -> str:
    """Format a concise legitimate task-status report for optional group/cashier destinations."""
    return "\n".join(
        [
            f"TASK STATUS — Task {task.task_number}",
            "Status: DETECTED & LOGGED",
            f"Business: {task.business_name}",
            f"Maps URL: {task.maps_url}",
            f"Recorded: {_format_local_time(task.received_at, tz_name)}",
        ]
    )


def format_duplicate_notification(task: ParsedTask, reason: str, tz_name: str = "Africa/Cairo") -> str:
    """Format a distinct notification when a duplicate task is detected."""
    return "\n".join(
        [
            "DUPLICATE TASK IGNORED",
            f"Task Number: {task.task_number}",
            f"Business Name: {task.business_name}",
            f"Reason: {reason}",
            f"Message ID: {task.message_id}",
            f"Received: {_format_local_time(task.received_at, tz_name)}",
        ]
    )


def format_parse_error_notification(
    *,
    message_id: int,
    parse_result: ParseResult,
    received_at: str,
    tz_name: str = "Africa/Cairo",
) -> str:
    """Format a distinct notification when an admin task-like message cannot be parsed."""
    lines = [
        "TASK PARSING ERROR",
        f"Message ID: {message_id}",
        f"Reason: {parse_result.error_reason or 'unknown'}",
    ]
    if parse_result.missing_fields:
        lines.append(f"Missing Fields: {', '.join(parse_result.missing_fields)}")
    if parse_result.extracted_url:
        lines.append(f"Extracted URL: {parse_result.extracted_url}")
    lines.append(f"Received: {_format_local_time(received_at, tz_name)}")
    return "\n".join(lines)


class NotificationService:
    """Sends task alerts and optional status reports with per-destination status & persistent retries."""

    def __init__(
        self,
        *,
        sender: MessageSender,
        settings: Settings,
        database: TaskDatabase,
        logger: logging.Logger,
    ) -> None:
        self.sender = sender
        self.settings = settings
        self.database = database
        self.logger = logger
        self._retry_lock = asyncio.Lock()

    async def _send_safe(
        self,
        *,
        destination: Union[int, str],
        text: str,
        notification_type: str,
        task_id: int | None,
        enqueue_on_failure: bool = True,
        track_delivery: bool = False,
    ) -> bool:
        dest_label = str(destination)
        try:
            await self.sender.send_message(destination, text, link_preview=False)
            self.database.log_notification(
                task_id=task_id,
                destination=dest_label,
                notification_type=notification_type,
                status="SENT",
            )
            if track_delivery and task_id is not None:
                self.database.upsert_task_delivery(
                    task_id=task_id,
                    destination=dest_label,
                    notification_type=notification_type,
                    status="SENT",
                )
            log_event(
                self.logger,
                logging.INFO,
                "Notification sent",
                notification_type=notification_type,
                destination=dest_label,
                task_id=task_id,
            )
            return True
        except Exception as exc:
            error_msg = f"{type(exc).__name__}: {exc}"
            self.database.log_notification(
                task_id=task_id,
                destination=dest_label,
                notification_type=notification_type,
                status="FAILED",
                error_info=error_msg,
            )
            if track_delivery and task_id is not None:
                self.database.upsert_task_delivery(
                    task_id=task_id,
                    destination=dest_label,
                    notification_type=notification_type,
                    status="FAILED",
                    error_info=error_msg,
                )
            if enqueue_on_failure:
                self.database.enqueue_notification_retry(
                    task_id=task_id,
                    destination=dest_label,
                    notification_type=notification_type,
                    message_text=text,
                    error_info=error_msg,
                )
            log_event(
                self.logger,
                logging.ERROR,
                "Failed to send notification",
                notification_type=notification_type,
                destination=dest_label,
                task_id=task_id,
                error=error_msg,
                queued_for_retry=enqueue_on_failure,
            )
            return False

    def build_outbox_entries(self, task: ParsedTask) -> list[tuple[str, str, str]]:
        """Build the list of (destination, notification_type, message_text) outbox records for a task."""
        primary_text = format_new_task_notification(task, self.settings.timezone_name)
        entries: list[tuple[str, str, str]] = [
            (str(self.settings.notification_chat_id), "NEW_TASK", primary_text),
        ]
        status_text = format_status_report(task, self.settings.timezone_name)
        if self.settings.enable_group_status_notifications and self.settings.group_status_chat_id is not None:
            entries.append((str(self.settings.group_status_chat_id), "STATUS_GROUP", status_text))
        if self.settings.enable_cashier_notifications and self.settings.cashier_chat_id is not None:
            entries.append((str(self.settings.cashier_chat_id), "STATUS_CASHIER", status_text))
        return entries

    async def _process_queue_item(self, item: dict[str, Any]) -> bool:
        """Atomically claim and deliver a single notification_queue item."""
        queue_id = int(item["id"])
        if not self.database.claim_notification_retry(queue_id):
            return False

        task_id = int(item["task_id"]) if item["task_id"] is not None else None
        destination = _parse_destination(str(item["destination"]))
        notification_type = str(item["notification_type"])
        text = str(item["message_text"])
        attempts = int(item["attempts"])
        track = task_id is not None and notification_type in {"NEW_TASK", "STATUS_GROUP", "STATUS_CASHIER"}

        ok = await self._send_safe(
            destination=destination,
            text=text,
            notification_type=notification_type,
            task_id=task_id,
            enqueue_on_failure=False,
            track_delivery=track,
        )
        if ok:
            self.database.mark_retry_sent(queue_id)
        else:
            next_delay = min(300, 30 * (2 ** min(attempts, 4)))
            new_status = self.database.mark_retry_failed(queue_id, "retry_send_failed", next_delay)
            if new_status == "DEAD":
                log_event(
                    self.logger,
                    logging.CRITICAL,
                    "Notification retry exhausted and moved to dead-letter state",
                    queue_id=queue_id,
                    task_id=task_id,
                    destination=str(destination),
                    notification_type=notification_type,
                )
                if str(destination) != str(self.settings.notification_chat_id):
                    alert_text = "\n".join(
                        [
                            "DEAD-LETTER NOTIFICATION ALERT",
                            f"Queue ID: {queue_id}",
                            f"Task ID: {task_id}",
                            f"Destination: {destination}",
                            f"Type: {notification_type}",
                            "Retries exhausted; inspect with: python -m app.main --dead-letter-report",
                        ]
                    )
                    await self._send_safe(
                        destination=self.settings.notification_chat_id,
                        text=alert_text,
                        notification_type="DEAD_LETTER_ALERT",
                        task_id=task_id,
                        enqueue_on_failure=False,
                        track_delivery=False,
                    )

        if track and task_id is not None:
            self.database.refresh_task_delivery_status(task_id)
        return ok

    async def deliver_task_outbox(self, task_id: int) -> TaskStatus:
        """Deliver all PENDING outbox records for task_id and return aggregate TaskStatus."""
        async with self._retry_lock:
            pending = self.database.get_pending_outbox_for_task(task_id)
            for item in pending:
                await self._process_queue_item(item)
            return self.database.refresh_task_delivery_status(task_id)

    async def notify_new_task(self, task: ParsedTask, task_id: int) -> TaskStatus:
        """Deliver outbox records if present; otherwise send directly and return aggregate TaskStatus."""
        if self.database.get_pending_outbox_for_task(task_id):
            return await self.deliver_task_outbox(task_id)

        primary_text = format_new_task_notification(task, self.settings.timezone_name)
        await self._send_safe(
            destination=self.settings.notification_chat_id,
            text=primary_text,
            notification_type="NEW_TASK",
            task_id=task_id,
            enqueue_on_failure=True,
            track_delivery=True,
        )

        status_text = format_status_report(task, self.settings.timezone_name)
        if self.settings.enable_group_status_notifications and self.settings.group_status_chat_id is not None:
            await self._send_safe(
                destination=self.settings.group_status_chat_id,
                text=status_text,
                notification_type="STATUS_GROUP",
                task_id=task_id,
                enqueue_on_failure=True,
                track_delivery=True,
            )
        if self.settings.enable_cashier_notifications and self.settings.cashier_chat_id is not None:
            await self._send_safe(
                destination=self.settings.cashier_chat_id,
                text=status_text,
                notification_type="STATUS_CASHIER",
                task_id=task_id,
                enqueue_on_failure=True,
                track_delivery=True,
            )

        return self.database.refresh_task_delivery_status(task_id)

    async def recover_stuck_processing_retries(self, *, min_age_seconds: int = 0) -> int:
        """Safely recover stuck PROCESSING rows only when no worker is actively sending."""
        if self._retry_lock.locked():
            return 0
        async with self._retry_lock:
            return self.database.reset_stuck_processing_retries(min_age_seconds=min_age_seconds)

    async def process_retry_queue(self, limit: int = 20) -> int:
        """Retry due failed notifications safely without concurrent duplicate sends."""
        if self._retry_lock.locked():
            return 0

        async with self._retry_lock:
            due = self.database.get_due_notification_retries(limit=limit)
            succeeded = 0
            for item in due:
                if await self._process_queue_item(item):
                    succeeded += 1
            return succeeded

    async def notify_duplicate(self, task: ParsedTask, reason: str, task_id: int | None) -> bool:
        """Notify the owner privately when a duplicate task is caught."""
        if not self.settings.notify_on_duplicate:
            return False
        text = format_duplicate_notification(task, reason, self.settings.timezone_name)
        return await self._send_safe(
            destination=self.settings.notification_chat_id,
            text=text,
            notification_type="DUPLICATE",
            task_id=task_id,
        )

    async def notify_parse_error(
        self,
        *,
        message_id: int,
        parse_result: ParseResult,
        received_at: str,
    ) -> bool:
        """Notify the owner privately when an admin task-like message fails parsing."""
        if not self.settings.notify_on_parse_error:
            return False
        text = format_parse_error_notification(
            message_id=message_id,
            parse_result=parse_result,
            received_at=received_at,
            tz_name=self.settings.timezone_name,
        )
        return await self._send_safe(
            destination=self.settings.notification_chat_id,
            text=text,
            notification_type="PARSE_ERROR",
            task_id=None,
        )
