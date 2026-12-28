"""Persistent SQLite storage with transactions, duplicate prevention, and integrity checks."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from app.task_parser import ParsedTask


class TaskStatus(str, Enum):
    """Lifecycle states stored in SQLite."""

    DETECTED = "DETECTED"
    NOTIFIED = "NOTIFIED"
    DUPLICATE = "DUPLICATE"
    PARSE_ERROR = "PARSE_ERROR"
    NOTIFICATION_FAILED = "NOTIFICATION_FAILED"


@dataclass(frozen=True)
class InsertTaskResult:
    """Outcome of attempting to persist a parsed task."""

    inserted: bool
    is_duplicate: bool
    duplicate_reason: str | None
    task_id: int | None


class DatabaseError(RuntimeError):
    """Raised when SQLite operations or integrity checks fail."""


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_message_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    administrator_id INTEGER NOT NULL,
    task_number TEXT NOT NULL,
    business_name TEXT NOT NULL,
    maps_url TEXT NOT NULL,
    commission_amount TEXT,
    deadline_minutes INTEGER,
    deadline_text TEXT,
    next_task_time TEXT,
    received_at TEXT NOT NULL,
    processing_status TEXT NOT NULL,
    error_info TEXT,
    raw_text TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(chat_id, telegram_message_id),
    UNIQUE(chat_id, task_number, maps_url)
);

CREATE TABLE IF NOT EXISTS message_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    telegram_message_id INTEGER NOT NULL,
    sender_id INTEGER,
    classification TEXT NOT NULL,
    error_info TEXT,
    received_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(chat_id, telegram_message_id)
);

CREATE TABLE IF NOT EXISTS notification_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER,
    destination TEXT NOT NULL,
    notification_type TEXT NOT NULL,
    status TEXT NOT NULL,
    error_info TEXT,
    sent_at TEXT NOT NULL,
    FOREIGN KEY(task_id) REFERENCES tasks(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_number ON tasks(task_number);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(processing_status);
CREATE INDEX IF NOT EXISTS idx_audit_classification ON message_audit(classification);
"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class TaskDatabase:
    """Thread-safe-enough single-process SQLite repository for task monitoring."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self._conn: sqlite3.Connection | None = None

    def connect(self) -> None:
        """Open the SQLite connection, enable WAL & foreign keys, and initialize schema."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.executescript(_SCHEMA_SQL)
        conn.commit()
        self._conn = conn

    def close(self) -> None:
        """Close the SQLite connection cleanly."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise DatabaseError("Database connection is not open. Call connect() first.")
        return self._conn

    def check_integrity(self) -> tuple[bool, str]:
        """Run SQLite PRAGMA integrity_check."""
        conn = self._require_conn()
        row = conn.execute("PRAGMA integrity_check;").fetchone()
        result = str(row[0]) if row else "unknown"
        return (result.lower() == "ok", result)

    def insert_task(self, task: ParsedTask) -> InsertTaskResult:
        """Persist a new task atomically, detecting duplicate message IDs or duplicate task+URL."""
        conn = self._require_conn()
        now = _utc_now()

        try:
            with conn:
                # Check existing message ID first for clear duplicate reason
                existing_msg = conn.execute(
                    "SELECT id FROM tasks WHERE chat_id = ? AND telegram_message_id = ?",
                    (task.chat_id, task.message_id),
                ).fetchone()
                if existing_msg is not None:
                    return InsertTaskResult(
                        inserted=False,
                        is_duplicate=True,
                        duplicate_reason="duplicate_message_id",
                        task_id=int(existing_msg["id"]),
                    )

                existing_task = conn.execute(
                    "SELECT id FROM tasks WHERE chat_id = ? AND task_number = ? AND maps_url = ?",
                    (task.chat_id, task.task_number, task.maps_url),
                ).fetchone()
                if existing_task is not None:
                    return InsertTaskResult(
                        inserted=False,
                        is_duplicate=True,
                        duplicate_reason="duplicate_task_number_and_url",
                        task_id=int(existing_task["id"]),
                    )

                cursor = conn.execute(
                    """
                    INSERT INTO tasks (
                        telegram_message_id,
                        chat_id,
                        administrator_id,
                        task_number,
                        business_name,
                        maps_url,
                        commission_amount,
                        deadline_minutes,
                        deadline_text,
                        next_task_time,
                        received_at,
                        processing_status,
                        error_info,
                        raw_text,
                        created_at,
                        updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        task.message_id,
                        task.chat_id,
                        task.sender_id,
                        task.task_number,
                        task.business_name,
                        task.maps_url,
                        task.commission_amount,
                        task.deadline_minutes,
                        task.deadline_text,
                        task.next_task_time,
                        task.received_at,
                        TaskStatus.DETECTED.value,
                        None,
                        task.raw_text,
                        now,
                        now,
                    ),
                )
                return InsertTaskResult(
                    inserted=True,
                    is_duplicate=False,
                    duplicate_reason=None,
                    task_id=int(cursor.lastrowid),
                )
        except sqlite3.IntegrityError:
            return InsertTaskResult(
                inserted=False,
                is_duplicate=True,
                duplicate_reason="integrity_constraint_duplicate",
                task_id=None,
            )

    def update_task_status(
        self,
        task_id: int,
        status: TaskStatus,
        error_info: str | None = None,
    ) -> None:
        """Update processing status and optional error info for a stored task."""
        conn = self._require_conn()
        with conn:
            conn.execute(
                """
                UPDATE tasks
                SET processing_status = ?, error_info = ?, updated_at = ?
                WHERE id = ?
                """,
                (status.value, error_info, _utc_now(), task_id),
            )

    def record_message_audit(
        self,
        *,
        chat_id: int,
        message_id: int,
        sender_id: int | None,
        classification: str,
        received_at: str,
        error_info: str | None = None,
    ) -> None:
        """Record every handled message outcome so nothing is silently discarded."""
        conn = self._require_conn()
        with conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO message_audit (
                    chat_id,
                    telegram_message_id,
                    sender_id,
                    classification,
                    error_info,
                    received_at,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (chat_id, message_id, sender_id, classification, error_info, received_at, _utc_now()),
            )

    def log_notification(
        self,
        *,
        task_id: int | None,
        destination: str,
        notification_type: str,
        status: str,
        error_info: str | None = None,
    ) -> None:
        """Record an outgoing Telegram notification attempt."""
        conn = self._require_conn()
        with conn:
            conn.execute(
                """
                INSERT INTO notification_logs (
                    task_id, destination, notification_type, status, error_info, sent_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (task_id, destination, notification_type, status, error_info, _utc_now()),
            )

    def get_task(self, task_id: int) -> dict[str, Any] | None:
        """Fetch a single task row as a dictionary."""
        conn = self._require_conn()
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return dict(row) if row is not None else None

    def list_tasks(self, limit: int = 50) -> list[dict[str, Any]]:
        """List recent tasks ordered newest first."""
        conn = self._require_conn()
        rows = conn.execute(
            "SELECT * FROM tasks ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def list_audit_records(self, limit: int = 100) -> list[dict[str, Any]]:
        """List recent message audit entries."""
        conn = self._require_conn()
        rows = conn.execute(
            "SELECT * FROM message_audit ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
