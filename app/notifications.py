"""Notification formatting and delivery via the authenticated personal Telegram account."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Protocol, Union
from zoneinfo import ZoneInfo

from app.config import Settings
from app.database import TaskDatabase
from app.logging_config import log_event
from app.task_parser import ParsedTask, ParseResult


class MessageSender(Protocol):
    """Minimal protocol satisfied by Telethon's TelegramClient.send_message."""

    async def send_message(self, entity: Union[int, str], message: str, link_preview: bool = False) -> Any: ...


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
    """Sends task alerts and optional status reports using the user's personal Telethon session."""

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

    async def _send_safe(
        self,
        *,
        destination: Union[int, str],
        text: str,
        notification_type: str,
        task_id: int | None,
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
            log_event(
                self.logger,
                logging.ERROR,
                "Failed to send notification",
                notification_type=notification_type,
                destination=dest_label,
                task_id=task_id,
                error=error_msg,
            )
            return False

    async def notify_new_task(self, task: ParsedTask, task_id: int) -> bool:
        """Send private new-task alert and any explicitly enabled status destinations."""
        primary_text = format_new_task_notification(task, self.settings.timezone_name)
        primary_ok = await self._send_safe(
            destination=self.settings.notification_chat_id,
            text=primary_text,
            notification_type="NEW_TASK",
            task_id=task_id,
        )

        status_text = format_status_report(task, self.settings.timezone_name)
        if self.settings.enable_group_status_notifications and self.settings.group_status_chat_id is not None:
            await self._send_safe(
                destination=self.settings.group_status_chat_id,
                text=status_text,
                notification_type="STATUS_GROUP",
                task_id=task_id,
            )
        if self.settings.enable_cashier_notifications and self.settings.cashier_chat_id is not None:
            await self._send_safe(
                destination=self.settings.cashier_chat_id,
                text=status_text,
                notification_type="STATUS_CASHIER",
                task_id=task_id,
            )

        return primary_ok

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
