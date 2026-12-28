#!/usr/bin/env bash
set -euo pipefail

# Safe online SQLite backup script for telegram-task-monitor.
# Uses sqlite3 .backup so it is safe while the daemon is running in WAL mode.

DATA_DIR="${DATA_DIR:-${HOME}/.local/share/telegram-task-monitor}"
DB_PATH="${SQLITE_DB_PATH:-${DATA_DIR}/tasks.db}"
BACKUP_DIR="${BACKUP_DIR:-${DATA_DIR}/backups}"
KEEP_DAYS="${KEEP_DAYS:-14}"

if [ ! -f "${DB_PATH}" ]; then
  echo "ERROR: SQLite database not found at ${DB_PATH}" >&2
  exit 1
fi

mkdir -p "${BACKUP_DIR}"
chmod 700 "${BACKUP_DIR}"

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
DEST="${BACKUP_DIR}/tasks-${STAMP}.db"

sqlite3 "${DB_PATH}" ".backup '${DEST}'"
chmod 600 "${DEST}"

# Verify backup integrity
RESULT="$(sqlite3 "${DEST}" "PRAGMA integrity_check;")"
if [ "${RESULT}" != "ok" ]; then
  echo "ERROR: Backup integrity check failed: ${RESULT}" >&2
  rm -f "${DEST}"
  exit 2
fi

# Prune old backups
find "${BACKUP_DIR}" -name 'tasks-*.db' -type f -mtime "+${KEEP_DAYS}" -delete

echo "Backup created and verified: ${DEST}"
