#!/usr/bin/env bash
set -euo pipefail

# Idempotent deployment script for Ubuntu + systemd.
# Run as the non-root user that owns the service (default: ubuntu).

APP_DIR="${APP_DIR:-/opt/telegram-task-monitor}"
DATA_DIR="${HOME}/.local/share/telegram-task-monitor"

if [ ! -d "${APP_DIR}" ]; then
  echo "ERROR: ${APP_DIR} does not exist. Clone the repo there first." >&2
  exit 1
fi

echo "==> Ensuring Python virtual environment exists..."
if [ ! -d "${APP_DIR}/venv" ]; then
  python3 -m venv "${APP_DIR}/venv"
fi

echo "==> Installing/updating Python dependencies..."
"${APP_DIR}/venv/bin/pip" install --upgrade pip --quiet
"${APP_DIR}/venv/bin/pip" install -r "${APP_DIR}/requirements.txt" --quiet

echo "==> Preparing protected data directories..."
mkdir -p "${DATA_DIR}/logs"
chmod 700 "${DATA_DIR}" "${DATA_DIR}/logs"

if [ ! -f "${APP_DIR}/.env" ]; then
  cp "${APP_DIR}/.env.example" "${APP_DIR}/.env"
  chmod 600 "${APP_DIR}/.env"
  echo "WARNING: Created ${APP_DIR}/.env from template. Edit it with real values before starting!"
else
  chmod 600 "${APP_DIR}/.env"
fi

echo "==> Running automated test suite..."
"${APP_DIR}/venv/bin/pytest" "${APP_DIR}/tests" -v

echo "==> Installing systemd unit and timer files..."
sudo cp "${APP_DIR}/deployment/telegram-monitor.service" /etc/systemd/system/
sudo cp "${APP_DIR}/deployment/telegram-monitor-start.timer" /etc/systemd/system/
sudo cp "${APP_DIR}/deployment/telegram-monitor-stop.service" /etc/systemd/system/
sudo cp "${APP_DIR}/deployment/telegram-monitor-stop.timer" /etc/systemd/system/
sudo cp "${APP_DIR}/deployment/telegram-monitor-backup.service" /etc/systemd/system/
sudo cp "${APP_DIR}/deployment/telegram-monitor-backup.timer" /etc/systemd/system/
sudo systemctl daemon-reload

echo "==> Enabling boot recovery, daily schedule timers, and backup timer (Africa/Cairo)..."
# Enabling the service ensures a daytime VPS reboot resumes immediately;
# outside 10:00-20:00 Africa/Cairo, app.main checks the window and exits 0 cleanly.
sudo systemctl enable telegram-monitor.service
sudo systemctl enable --now telegram-monitor-start.timer
sudo systemctl enable --now telegram-monitor-stop.timer
sudo systemctl enable --now telegram-monitor-backup.timer

echo "==> Checking whether to start the service now..."
if "${APP_DIR}/venv/bin/python" -m app.main --env-file "${APP_DIR}/.env" --check-window; then
  SESSION_PATH="$(grep -E '^TELEGRAM_SESSION_PATH=' "${APP_DIR}/.env" | cut -d= -f2- | tr -d '[:space:]')"
  if [ -n "${SESSION_PATH}" ]; then
    case "${SESSION_PATH}" in
      *.session) SESSION_FILE="${SESSION_PATH}" ;;
      *) SESSION_FILE="${SESSION_PATH}.session" ;;
    esac
    if [ -f "${SESSION_FILE}" ]; then
      echo "==> Inside operating window and authorized session exists; starting service..."
      sudo systemctl start telegram-monitor.service
    else
      echo "==> Session file not found at ${SESSION_FILE}; authorize first with scripts/auth_login.py before starting."
    fi
  fi
else
  echo "==> Outside 10:00 AM - 8:00 PM Africa/Cairo operating window; not starting now."
  echo "    The service will start automatically via telegram-monitor-start.timer."
fi

echo "==> Deployment complete!"
echo "Check timers with: systemctl list-timers 'telegram-monitor*'"
echo "If you have not authorized Telethon yet, run:"
echo "  ${APP_DIR}/venv/bin/python ${APP_DIR}/scripts/auth_login.py"
