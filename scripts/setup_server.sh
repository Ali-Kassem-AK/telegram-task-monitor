#!/usr/bin/env bash
set -euo pipefail

# Initial Ubuntu Server preparation script for Oracle Cloud Always Free VPS.
# Installs only free, open-source system packages required by telegram-task-monitor.

echo "==> Updating apt package index..."
sudo DEBIAN_FRONTEND=noninteractive apt-get update -y

echo "==> Installing Python 3, venv, Git, SQLite, and tzdata..."
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y \
  python3 \
  python3-venv \
  python3-pip \
  git \
  sqlite3 \
  tzdata

echo "==> Setting system timezone to Africa/Cairo (optional but keeps logs aligned)..."
sudo timedatectl set-timezone Africa/Cairo || true

DATA_DIR="${HOME}/.local/share/telegram-task-monitor"
echo "==> Creating protected runtime data directory at ${DATA_DIR}..."
mkdir -p "${DATA_DIR}/logs"
chmod 700 "${DATA_DIR}" "${DATA_DIR}/logs"

echo "==> Server setup complete."
echo "Next steps:"
echo "  1. Place the repository at /opt/telegram-task-monitor (or run scripts/deploy.sh)"
echo "  2. Copy .env.example to .env and fill in your values (chmod 600 .env)"
echo "  3. Run scripts/auth_login.py directly on this VPS to authorize your personal account"
