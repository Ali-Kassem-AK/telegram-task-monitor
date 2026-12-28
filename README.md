# Telegram Task Monitor (Personal Account / Zero-Cost Cloud)

A lightweight, deterministic Python daemon that monitors a Telegram group through your **existing personal Telegram account** (Telethon MTProto API), detects task messages from **one specific administrator numeric user ID**, parses English and Arabic task details, stores them in SQLite with duplicate prevention, and sends structured notifications — all on a daily **10:00 AM – 8:00 PM `Africa/Cairo`** schedule using `systemd` timers.

> **Policy & scope note:** This software automates legitimate message monitoring, data extraction, duplicate detection, SQLite tracking, and status notifications only. It does **not** submit Google Maps reviews, generate ratings/comments, or create screenshots purporting to prove paid reviews.

---

## Architecture Overview

```
Telegram Task Group (MTProto)
        │
        ▼  (Personal account session stored outside repo, chmod 0600)
Telethon User Client  ──►  AdminDetector (group ID + admin numeric user ID)
                                  │
                                  ├── unauthorized / wrong chat ──► message_audit log
                                  ▼
                            TaskParser (English + Arabic + Maps URL allowlist)
                                  │
                                  ├── NOT_A_TASK ──► message_audit log
                                  ├── INVALID_TASK ──► message_audit + PARSE_ERROR alert
                                  ▼
                            TaskDatabase (SQLite WAL + unique constraints)
                                  │
                                  ├── Duplicate ──► message_audit + DUPLICATE alert
                                  ▼
                         NotificationService (personal Telethon account)
                            ├── Primary: NOTIFICATION_CHAT_ID (e.g. "me" Saved Messages)
                            ├── Optional: GROUP_STATUS_CHAT_ID
                            └── Optional: CASHIER_CHAT_ID
```

**Operating schedule:** `systemd` timers (`Africa/Cairo`):
- `telegram-monitor-start.timer`: Starts at **10:00 AM Africa/Cairo** daily (`Persistent=true` so a reboot during 10:00–20:00 catches up immediately).
- `telegram-monitor-stop.timer`: Stops gracefully (`SIGTERM`) at **8:00 PM Africa/Cairo** daily.
- The Python daemon also checks the schedule window internally so it exits cleanly even if started manually after 8:00 PM.

**Important reliability policy:**
- **No Telegram Bot API fallback.** If the personal session file is missing, expired, revoked, or belongs to a bot, the service exits with code `3` and logs a critical `PersonalAuthRequiredError` instead of switching accounts.

---

## Project Structure

```text
telegram-task-monitor/
├── app/
│   ├── __init__.py
│   ├── main.py                # Daemon loop, reconnect backoff, heartbeat, --health-check
│   ├── config.py              # Validated env config + security invariants
│   ├── telegram_client.py     # Personal Telethon MTProto client & session guards
│   ├── message_listener.py    # Filter -> parse -> persist -> notify pipeline
│   ├── admin_detector.py      # Strict chat_id + admin_user_id verification
│   ├── task_parser.py         # Bilingual (EN/AR) deterministic parser & Maps URL validator
│   ├── database.py            # SQLite WAL repository, audit log, integrity checks
│   ├── notifications.py       # Distinct alerts: NEW_TASK, DUPLICATE, PARSE_ERROR
│   ├── scheduler.py           # Africa/Cairo schedule window logic
│   └── logging_config.py      # Rotating structured JSON logs with secret redaction
├── tests/
│   ├── test_admin_detector.py
│   ├── test_parser.py
│   ├── test_database.py
│   ├── test_duplicates.py
│   ├── test_scheduler.py
│   └── test_reliability.py
├── deployment/
│   ├── telegram-monitor.service
│   ├── telegram-monitor-start.timer
│   ├── telegram-monitor-stop.service
│   └── telegram-monitor-stop.timer
├── scripts/
│   ├── setup_server.sh        # Installs Ubuntu packages & creates protected data dirs
│   ├── deploy.sh              # Creates venv, installs deps, runs pytest, installs systemd timers
│   └── auth_login.py          # One-time interactive personal-account login on your VPS
├── .env.example
├── .gitignore
├── requirements.txt
├── SECURITY_AUDIT.md
└── README.md
```

---

## 1. Create an Oracle Cloud Free Tier Account

1. Visit https://www.oracle.com/cloud/free/ and sign up.
2. Complete identity and payment-card verification (Oracle requires a card for verification even on Always Free accounts).
3. Choose a home region close to Egypt (for example, **Germany Central (Frankfurt)**, **Italy Northwest (Milan)**, or **UAE East (Dubai)**).

> **Honest hosting limitation:** Oracle's Always Free compute instances depend on regional capacity and **Oracle may reclaim idle Always Free instances** if CPU, network, and (for Ampere) memory utilization remain below documented thresholds for 7 consecutive days. A lightweight Telegram listener can fall below those thresholds, so Oracle Always Free is a great $0 host to test, not an SLA-guaranteed forever-free server.

---

## 2. Provision an Ubuntu Server VPS

1. Open **Oracle Cloud Console → Compute → Instances → Create Instance**.
2. Name: `telegram-task-monitor`.
3. **Image:** Ubuntu 24.04 LTS (marked *Always Free Eligible*).
4. **Shape:** An Always Free eligible AMD (`VM.Standard.E2.1.Micro`) or Ampere (`VM.Standard.A1.Flex`) shape.
5. **Networking:** Assign a public IPv4 address. Keep inbound firewall rules minimal (SSH port 22 only — this monitor uses outbound MTProto connections and needs **no** open HTTP ports).
6. **SSH Keys:** Download and save your private key locally.
7. Connect from your computer:
   ```bash
   ssh -i /path/to/your_key.pem ubuntu@YOUR_VPS_PUBLIC_IP
   ```

---

## 3. Obtain Telegram API Credentials

1. Visit https://my.telegram.org and sign in with your personal Telegram phone number.
2. Open **API development tools**.
3. Create a new application (any app title/short name, platform `Other`).
4. Save your numeric **`api_id`** and 32-character **`api_hash`**.
5. **Never** share `api_hash`, your OTP code, your 2FA password, or your `.session` file with anyone or any AI.

---

## 4. Prepare the VPS & Configure `.env`

Run on your Ubuntu VPS:

```bash
# Install Python, venv, Git, SQLite, tzdata
git clone https://github.com/Ali-Kassem-AK/telegram-task-monitor.git /tmp/ttm
sudo mv /tmp/ttm /opt/telegram-task-monitor
sudo chown -R ubuntu:ubuntu /opt/telegram-task-monitor
cd /opt/telegram-task-monitor

./scripts/setup_server.sh
cp .env.example .env
chmod 600 .env
nano .env
```

Fill in these required values in `.env`:
- `TELEGRAM_API_ID` — your numeric API ID from `my.telegram.org`
- `TELEGRAM_API_HASH` — your API hash from `my.telegram.org`
- `TELEGRAM_SESSION_PATH` — leave **outside** `/opt/telegram-task-monitor` (default `/home/ubuntu/.local/share/telegram-task-monitor/personal_account`)
- `TASK_GROUP_ID` — numeric ID of the target group (usually `-100...`)
- `ADMIN_USER_ID` — numeric Telegram user ID of the single trusted administrator
- `NOTIFICATION_CHAT_ID` — `"me"` (your Saved Messages) or your numeric private chat ID

Optional outgoing status destinations (disabled by default):
- `ENABLE_GROUP_STATUS_NOTIFICATIONS=true` + `GROUP_STATUS_CHAT_ID`
- `ENABLE_CASHIER_NOTIFICATIONS=true` + `CASHIER_CHAT_ID`

---

## 5. Authenticate Telethon Directly on the VPS

Run the one-time interactive login **yourself** over SSH:

```bash
cd /opt/telegram-task-monitor
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
./venv/bin/python scripts/auth_login.py
```

Enter your phone number, the OTP sent to Telegram, and your 2FA password (if enabled).
The session file is saved **outside the repository** at `/home/ubuntu/.local/share/telegram-task-monitor/personal_account.session` with permissions `0600`.

---

## 6. Deploy & Enable Daily Scheduling

```bash
cd /opt/telegram-task-monitor
./scripts/deploy.sh
```

This script:
1. Ensures the virtual environment and dependencies are installed.
2. Enforces `chmod 600` on `.env` and `chmod 700` on runtime data directories.
3. Runs the full `pytest` suite.
4. Installs and enables `telegram-monitor.service`, `telegram-monitor-start.timer` (10:00 AM Cairo), and `telegram-monitor-stop.timer` (8:00 PM Cairo).

---

## 7. Start, Stop & Check Status

```bash
# Check active timers and next scheduled run
systemctl list-timers 'telegram-monitor*'

# Manually start or stop the service
sudo systemctl start telegram-monitor.service
sudo systemctl stop telegram-monitor.service

# Check service status
sudo systemctl status telegram-monitor.service

# Run built-in SQLite + heartbeat health check
/opt/telegram-task-monitor/venv/bin/python -m app.main --health-check
```

---

## 8. Inspect Logs & Database

```bash
# Live systemd journal logs
journalctl -u telegram-monitor.service -f

# Rotating JSON log file
tail -n 50 /home/ubuntu/.local/share/telegram-task-monitor/logs/telegram-task-monitor.log

# Check stored tasks in SQLite
sqlite3 /home/ubuntu/.local/share/telegram-task-monitor/tasks.db \
  "SELECT id, task_number, business_name, processing_status, received_at FROM tasks ORDER BY id DESC LIMIT 20;"

# Run SQLite integrity check
sqlite3 /home/ubuntu/.local/share/telegram-task-monitor/tasks.db "PRAGMA integrity_check;"
```

---

## 9. Update the Project

```bash
cd /opt/telegram-task-monitor
sudo systemctl stop telegram-monitor.service
git pull origin main
./scripts/deploy.sh
```

If updating between 10:00 AM and 8:00 PM Cairo time, start it again:

```bash
sudo systemctl start telegram-monitor.service
```

---

## 9. Reliability, Preflight & Backup Strategy

### Persistent message cursor, halt-on-failure & catch-up buffering
- `sync_state` stores `last_message_id` for `TASK_GROUP_ID`.
- Message processing is **serialized** under an `asyncio.Lock` and the cursor only advances **after** processing, database persistence, and outbox dispatch finish without raising an exception.
- If a message raises an exception, `MessageProcessor` **halts** (`ProcessingHaltedError`) so no later message can advance the cursor past the failed message. The daemon triggers a controlled reconnect (`recovery_event`) and resumes historical catch-up from the failed cursor.
- On connect/reconnect (`run_connection_bootstrap`), the daemon:
  1. Safely recovers any stuck `PROCESSING` notification rows (only when no worker holds `_retry_lock`).
  2. Establishes a consistent starting message watermark **before** registering the live listener (on first run when `last_message_id == 0`, captures the current group tip or `0` if empty).
  3. Registers the live `NewMessage` handler (buffering live events in `LiveCatchupCoordinator`).
  4. Runs historical catch-up from that watermark (capturing any messages that arrived during initial startup).
  5. Drains buffered live messages in ascending order, skipping any ID `<= cursor`.

### Durable notification outbox, retry queue & at-least-once semantics
- New tasks and all pending delivery rows (`task_deliveries` + `notification_queue`) are written inside a **single atomic SQLite transaction** (`insert_task_with_outbox()`).
- If the process crashes after task insertion but before notifications complete, replaying the **same Telegram message ID** resumes the pending outbox deliveries instead of treating it as a duplicate task. A repeated task with a **different Telegram message ID** is still classified as a genuine `DUPLICATE`.
- **At-least-once delivery note:** If a network drop occurs *after* Telegram accepts a message but *before* SQLite commits `SENT`, the subsequent retry or replay can deliver that destination's message a second time.
- `task_deliveries` tracks each destination independently (`NEW_TASK`, `STATUS_GROUP`, `STATUS_CASHIER`). A task's aggregate status in `tasks.processing_status` is:
  - `NOTIFIED` — all enabled destinations succeeded
  - `PARTIALLY_NOTIFIED` — at least one succeeded and at least one failed
  - `NOTIFICATION_FAILED` — all enabled destinations failed
- Failed sends are persisted in `notification_queue` (surviving restarts), deduplicated for active `(task_id, destination, notification_type)` entries, and retried safely using an `asyncio.Lock` plus atomic SQLite `PROCESSING` claiming. Stuck `PROCESSING` rows are safely recovered on both application startup and controlled reconnects via `recover_stuck_processing_retries()`, which never resets rows while another worker is actively sending.
- Exhausted retries move to `DEAD`, log a `CRITICAL` event, send a best-effort owner alert (unless the dead destination is the owner alert chat itself), and can be inspected with:
  ```bash
  /opt/telegram-task-monitor/venv/bin/python -m app.main --dead-letter-report
  ```

### Destination preflight checks, permissions & exit codes
Both `scripts/auth_login.py` and daemon startup call `verify_destinations()` and enforce explicit required/optional tiers:
- **Source task group (`TASK_GROUP_ID`) — ALWAYS required (`read`):** resolves entity, verifies active membership (`left`/`kicked`/`deactivated`) and `get_permissions(..., "me")` when available, and performs a lightweight 1-message read probe (`iter_messages(..., limit=1)`).
- **Personal notification chat (`NOTIFICATION_CHAT_ID`) — required by default (`REQUIRE_NOTIFICATION_CHAT=true`, `send`):** `"me"` / Saved Messages is verified as self; groups/channels are checked via `get_permissions()` and `default_banned_rights`; private user chats are checked for entity resolution and `deleted` status.
- **Group status destination (`GROUP_STATUS_CHAT_ID`) & Cashier destination (`CASHIER_CHAT_ID`) — optional by default, explicitly configurable as mandatory** via `REQUIRE_GROUP_STATUS_DESTINATION=true` and `REQUIRE_CASHIER_DESTINATION=true` (each requires its corresponding `ENABLE_*` flag and chat ID to be set).
- **Honest send-permission reporting:** `get_input_entity()` success is **never** treated as proof of send permission. For **groups/supergroups/channels**, Telethon's `get_permissions()`, `default_banned_rights`, and broadcast `post_messages` rights are checked. For **private user conversations** where Telegram does not expose definitive send permissions without sending a message (e.g., user blocks or privacy restrictions), preflight reports `status="ok_unverified_send"` (`permission_status="unverified_private_chat"`) and **never sends unsolicited test messages**.
- If any **mandatory** destination fails resolution or permission checks, startup and `scripts/auth_login.py` stop with exit code **`4`**, identify the exact failed destination(s), and record `status="preflight_failed"` + `failed_destinations` in `heartbeat.json` (which `--health-check` always reports as unhealthy).

Daemon exit codes:
- `0` — clean shutdown (or outside `10:00–20:00 Africa/Cairo` operating window)
- `2` — invalid or missing mandatory configuration, or SQLite integrity failure
- `3` — personal Telegram session missing, unauthorized, insecure permissions, or belongs to a bot (`auth_required`)
- `4` — one or more mandatory Telegram destinations failed resolution or permission verification (`preflight_failed`)

### Boot behavior & daily SQLite backups
- `telegram-monitor.service` is enabled at boot so a **daytime VPS reboot** immediately resumes monitoring; an off-hours reboot checks Cairo time and exits `0` cleanly.
- `telegram-monitor-backup.timer` runs `/opt/telegram-task-monitor/scripts/backup_db.sh` daily at **8:15 PM `Africa/Cairo`** (`Persistent=true`). It uses online `sqlite3 .backup`, verifies `PRAGMA integrity_check`, restricts permissions to `0600`, and retains up to `KEEP_COUNT` (default `14`) files / `KEEP_DAYS` (default `14`) days.
- **Off-VPS backup strategy:** Local backups on the VPS do **not** protect against VPS loss or Oracle Always Free reclamation. Periodically pull encrypted backups off the server from your computer:
  ```bash
  scp -i /path/to/your_key.pem ubuntu@YOUR_VPS_PUBLIC_IP:~/.local/share/telegram-task-monitor/backups/tasks-*.db ./local-backups/
  ```
  (Or configure `rclone` / an encrypted object-storage sync targeting a separate location you control.)

---

## 10. Troubleshooting Common Failures

| Symptom | Cause | Fix |
| --- | --- | --- |
| Exit code `3` / `PersonalAuthRequiredError` | Session file missing, revoked, or belongs to a bot | Run `./venv/bin/python scripts/auth_login.py` directly on the VPS |
| `TELEGRAM_SESSION_PATH must be stored OUTSIDE the project repository` | Security guard triggered | Set `TELEGRAM_SESSION_PATH=/home/ubuntu/.local/share/telegram-task-monitor/personal_account` |
| Service stops immediately on manual start | Outside 10:00–20:00 `Africa/Cairo` | Expected behavior; set `ENFORCE_SCHEDULE_WINDOW=false` in `.env` only for temporary testing |
| Messages ignored as `IGNORED_UNAUTHORIZED_SENDER` | Wrong `ADMIN_USER_ID` or message sent by another member | Verify the admin's numeric Telegram user ID in `message_audit` |
| `TASK PARSING ERROR` alert received | Admin sent a task-like message missing task number, business name, or valid Google Maps URL | Inspect `message_audit` and adjust regex patterns in `app/task_parser.py` if the admin changed format |
| Health check reports stale heartbeat | Service stopped or hung | Check `journalctl -u telegram-monitor.service -n 100` and restart the service |

---

## Manual Testing vs. Automated Testing

All automated tests in `tests/` use **mocked** Telethon clients and temporary SQLite databases. Live Telegram MTProto integration (real login, receiving live group messages, sending notifications to your real chats) can only be verified on your VPS after you run `scripts/auth_login.py`.
