#!/usr/bin/env bash
set -euo pipefail

# Safe online SQLite backup script for telegram-task-monitor.
# Uses sqlite3 .backup so it is safe while the daemon is running in WAL mode.
# NOTE: Local backups do NOT protect against VPS loss or Oracle reclamation.
# See README.md for off-VPS backup instructions.

DATA_DIR="${DATA_DIR:-${HOME}/.local/share/telegram-task-monitor}"
DB_PATH="${SQLITE_DB_PATH:-${DATA_DIR}/tasks.db}"
BACKUP_DIR="${BACKUP_DIR:-${DATA_DIR}/backups}"
KEEP_COUNT="${KEEP_COUNT:-14}"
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

# Prune backups older than KEEP_DAYS
find "${BACKUP_DIR}" -name 'tasks-*.db' -type f -mtime "+${KEEP_DAYS}" -delete

# Also retain at most KEEP_COUNT newest backups
mapfile -t BACKUPS < <(ls -1t "${BACKUP_DIR}"/tasks-*.db 2>/dev/null || true)
if [ "${#BACKUPS[@]}" -gt "${KEEP_COUNT}" ]; then
  for old in "${BACKUPS[@]:${KEEP_COUNT}}"; do
    rm -f "${old}"
  done
fi

echo "Backup created and verified: ${DEST} (retained up to ${KEEP_COUNT} files / ${KEEP_DAYS} days)"
