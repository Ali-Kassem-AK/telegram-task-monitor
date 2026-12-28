"""Persistent SQLite storage with transactions, duplicate prevention, cursor sync, delivery tracking, and retry queue."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from app.task_parser import ParsedTask


class TaskStatus(str, Enum):
    """Lifecycle states stored in SQLite."""

    DETECTED = "DETECTED"
    NOTIFIED = "NOTIFIED"
    PARTIALLY_NOTIFIED = "PARTIALLY_NOTIFIED"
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

CREATE TABLE IF NOT EXISTS sync_state (
    chat_id INTEGER PRIMARY KEY,
    last_message_id INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL,
    destination TEXT NOT NULL,
    notification_type TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(task_id, destination, notification_type),
    FOREIGN KEY(task_id) REFERENCES tasks(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS notification_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER,
    destination TEXT NOT NULL,
    notification_type TEXT NOT NULL,
    message_text TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING',
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 5,
    next_retry_at TEXT NOT NULL,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(task_id) REFERENCES tasks(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_number ON tasks(task_number);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(processing_status);
CREATE INDEX IF NOT EXISTS idx_audit_classification ON message_audit(classification);
CREATE INDEX IF NOT EXISTS idx_deliveries_task ON task_deliveries(task_id);
CREATE INDEX IF NOT EXISTS idx_queue_due ON notification_queue(status, next_retry_at);
"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _utc_after(seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


class TaskDatabase:
    """Single-process SQLite repository for task monitoring, cursor sync, and retry queues."""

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

    # --- Sync cursor for missed-message recovery ---

    def get_last_message_id(self, chat_id: int) -> int:
        """Return the highest processed Telegram message ID for chat_id (0 if none)."""
        conn = self._require_conn()
        row = conn.execute(
            "SELECT last_message_id FROM sync_state WHERE chat_id = ?",
            (chat_id,),
        ).fetchone()
        return int(row["last_message_id"]) if row is not None else 0

    def update_last_message_id(self, chat_id: int, message_id: int) -> None:
        """Monotonically advance the persisted last-processed message ID cursor."""
        if message_id <= 0:
            return
        conn = self._require_conn()
        now = _utc_now()
        with conn:
            conn.execute(
                """
                INSERT INTO sync_state (chat_id, last_message_id, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    last_message_id = MAX(sync_state.last_message_id, excluded.last_message_id),
                    updated_at = excluded.updated_at
                """,
                (chat_id, message_id, now),
            )

    # --- Tasks ---

    def insert_task(self, task: ParsedTask) -> InsertTaskResult:
        """Persist a new task atomically, detecting duplicate message IDs or duplicate task+URL."""
        conn = self._require_conn()
        now = _utc_now()

        try:
            with conn:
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

    def insert_task_with_outbox(
        self,
        task: ParsedTask,
        outbox_entries: list[tuple[str, str, str]],
        *,
        max_attempts: int = 5,
    ) -> InsertTaskResult:
        """Atomically persist a new task AND its pending outbox delivery records.

        Each item in outbox_entries is (destination, notification_type, message_text).
        If the same (chat_id, telegram_message_id) already exists, returns
        duplicate_reason="same_message_replay" so the caller can resume pending deliveries
        without treating the replay as a genuine duplicate task.
        """
        conn = self._require_conn()
        now = _utc_now()

        try:
            with conn:
                existing_msg = conn.execute(
                    "SELECT id FROM tasks WHERE chat_id = ? AND telegram_message_id = ?",
                    (task.chat_id, task.message_id),
                ).fetchone()
                if existing_msg is not None:
                    return InsertTaskResult(
                        inserted=False,
                        is_duplicate=True,
                        duplicate_reason="same_message_replay",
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
                task_id = int(cursor.lastrowid)

                for destination, notification_type, message_text in outbox_entries:
                    conn.execute(
                        """
                        INSERT INTO task_deliveries (
                            task_id, destination, notification_type, status, attempts, last_error, updated_at
                        ) VALUES (?, ?, ?, 'PENDING', 0, NULL, ?)
                        """,
                        (task_id, destination, notification_type, now),
                    )
                    conn.execute(
                        """
                        INSERT INTO notification_queue (
                            task_id, destination, notification_type, message_text,
                            status, attempts, max_attempts, next_retry_at, last_error,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, 'PENDING', 0, ?, ?, NULL, ?, ?)
                        """,
                        (task_id, destination, notification_type, message_text, max_attempts, now, now, now),
                    )

                return InsertTaskResult(
                    inserted=True,
                    is_duplicate=False,
                    duplicate_reason=None,
                    task_id=task_id,
                )
        except sqlite3.IntegrityError:
            return InsertTaskResult(
                inserted=False,
                is_duplicate=True,
                duplicate_reason="integrity_constraint_duplicate",
                task_id=None,
            )

    def get_pending_outbox_for_task(self, task_id: int) -> list[dict[str, Any]]:
        """Return all PENDING notification_queue rows belonging to task_id."""
        conn = self._require_conn()
        rows = conn.execute(
            """
            SELECT * FROM notification_queue
            WHERE task_id = ? AND status = 'PENDING'
            ORDER BY id ASC
            """,
            (task_id,),
        ).fetchall()
        return [dict(r) for r in rows]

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

    # --- Per-destination delivery tracking ---

    def upsert_task_delivery(
        self,
        *,
        task_id: int,
        destination: str,
        notification_type: str,
        status: str,
        error_info: str | None = None,
    ) -> None:
        """Record or update delivery status independently for each destination."""
        conn = self._require_conn()
        now = _utc_now()
        with conn:
            conn.execute(
                """
                INSERT INTO task_deliveries (
                    task_id, destination, notification_type, status, attempts, last_error, updated_at
                ) VALUES (?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(task_id, destination, notification_type) DO UPDATE SET
                    status = excluded.status,
                    attempts = task_deliveries.attempts + 1,
                    last_error = excluded.last_error,
                    updated_at = excluded.updated_at
                """,
                (task_id, destination, notification_type, status, error_info, now),
            )

    def list_task_deliveries(self, task_id: int) -> list[dict[str, Any]]:
        """Return per-destination delivery rows for a task."""
        conn = self._require_conn()
        rows = conn.execute(
            "SELECT * FROM task_deliveries WHERE task_id = ? ORDER BY id ASC",
            (task_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def refresh_task_delivery_status(self, task_id: int) -> TaskStatus:
        """Recompute overall task status from individual destination delivery statuses."""
        deliveries = self.list_task_deliveries(task_id)
        if not deliveries:
            return TaskStatus.DETECTED

        sent = sum(1 for d in deliveries if d["status"] == "SENT")
        failed = [d for d in deliveries if d["status"] != "SENT"]
        if sent == len(deliveries):
            status = TaskStatus.NOTIFIED
            err = None
        elif sent > 0:
            status = TaskStatus.PARTIALLY_NOTIFIED
            err = f"Failed destinations: {', '.join(d['notification_type'] for d in failed)}"
        else:
            status = TaskStatus.NOTIFICATION_FAILED
            err = f"All destinations failed: {', '.join(d['notification_type'] for d in failed)}"

        self.update_task_status(task_id, status, error_info=err)
        return status

    # --- Persistent notification retry queue ---

    def enqueue_notification_retry(
        self,
        *,
        task_id: int | None,
        destination: str,
        notification_type: str,
        message_text: str,
        error_info: str,
        delay_seconds: int = 30,
        max_attempts: int = 5,
    ) -> int:
        """Add a failed notification to the persistent retry queue, avoiding duplicate active entries."""
        conn = self._require_conn()
        now = _utc_now()
        next_retry = _utc_after(delay_seconds)
        with conn:
            if task_id is not None:
                existing = conn.execute(
                    """
                    SELECT id FROM notification_queue
                    WHERE task_id = ? AND destination = ? AND notification_type = ?
                      AND status IN ('PENDING', 'PROCESSING')
                    ORDER BY id ASC LIMIT 1
                    """,
                    (task_id, destination, notification_type),
                ).fetchone()
                if existing is not None:
                    return int(existing["id"])

            cursor = conn.execute(
                """
                INSERT INTO notification_queue (
                    task_id, destination, notification_type, message_text,
                    status, attempts, max_attempts, next_retry_at, last_error,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'PENDING', 1, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    destination,
                    notification_type,
                    message_text,
                    max_attempts,
                    next_retry,
                    error_info,
                    now,
                    now,
                ),
            )
            return int(cursor.lastrowid)

    def reset_stuck_processing_retries(self, *, min_age_seconds: int = 0) -> int:
        """Reset rows left in PROCESSING state back to PENDING.

        When min_age_seconds > 0, only rows whose updated_at is older than the cutoff
        are reset so recently claimed rows being actively sent are never disturbed.
        """
        conn = self._require_conn()
        now = _utc_now()
        with conn:
            if min_age_seconds > 0:
                cutoff = (datetime.now(timezone.utc) - timedelta(seconds=min_age_seconds)).isoformat()
                cursor = conn.execute(
                    """
                    UPDATE notification_queue
                    SET status = 'PENDING', updated_at = ?
                    WHERE status = 'PROCESSING' AND updated_at <= ?
                    """,
                    (now, cutoff),
                )
            else:
                cursor = conn.execute(
                    """
                    UPDATE notification_queue
                    SET status = 'PENDING', updated_at = ?
                    WHERE status = 'PROCESSING'
                    """,
                    (now,),
                )
            return int(cursor.rowcount)

    def claim_notification_retry(self, queue_id: int) -> bool:
        """Atomically claim a PENDING retry row so it cannot be processed concurrently."""
        conn = self._require_conn()
        with conn:
            cursor = conn.execute(
                """
                UPDATE notification_queue
                SET status = 'PROCESSING', updated_at = ?
                WHERE id = ? AND status = 'PENDING'
                """,
                (_utc_now(), queue_id),
            )
            return cursor.rowcount == 1

    def get_due_notification_retries(self, limit: int = 20) -> list[dict[str, Any]]:
        """Fetch PENDING notifications whose next_retry_at is now or in the past."""
        conn = self._require_conn()
        now = _utc_now()
        rows = conn.execute(
            """
            SELECT * FROM notification_queue
            WHERE status = 'PENDING' AND next_retry_at <= ?
            ORDER BY id ASC
            LIMIT ?
            """,
            (now, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def mark_retry_sent(self, queue_id: int) -> None:
        """Mark a queued notification retry as SENT."""
        conn = self._require_conn()
        with conn:
            conn.execute(
                """
                UPDATE notification_queue
                SET status = 'SENT', last_error = NULL, updated_at = ?
                WHERE id = ?
                """,
                (_utc_now(), queue_id),
            )

    def mark_retry_failed(self, queue_id: int, error_info: str, next_delay_seconds: int) -> str:
        """Increment retry attempt count; mark DEAD when max_attempts is reached."""
        conn = self._require_conn()
        row = conn.execute(
            "SELECT attempts, max_attempts FROM notification_queue WHERE id = ?",
            (queue_id,),
        ).fetchone()
        if row is None:
            return "MISSING"

        attempts = int(row["attempts"]) + 1
        max_attempts = int(row["max_attempts"])
        new_status = "DEAD" if attempts >= max_attempts else "PENDING"
        next_retry = _utc_after(next_delay_seconds)
        with conn:
            conn.execute(
                """
                UPDATE notification_queue
                SET status = ?, attempts = ?, next_retry_at = ?, last_error = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_status, attempts, next_retry, error_info, _utc_now(), queue_id),
            )
        return new_status

    def list_dead_letter_notifications(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return exhausted (DEAD) notifications for alerting and manual review."""
        conn = self._require_conn()
        rows = conn.execute(
            """
            SELECT id, task_id, destination, notification_type, attempts, max_attempts, last_error, updated_at
            FROM notification_queue
            WHERE status = 'DEAD'
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    # --- Audit & notification logs ---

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
