# Security Audit Report — Telegram Task Monitor

**Date:** 2026-12-28
**Scope:** Static review of source code, configuration defaults, `systemd` hardening, backup permissions, and repository hygiene.

## Summary of Controls Implemented

| Area | Control | Status |
| --- | --- | --- |
| **Telegram session protection** | `app/config.py` refuses to start if `TELEGRAM_SESSION_PATH` resides inside the Git repository. | Enforced in code |
| **Fail-closed file permissions** | `ensure_directories()` sets `0700` on runtime folders; `restrict_session_permissions()` **raises `PersonalAuthRequiredError`** if `chmod 0600` fails or group/world bits remain; `deploy.sh` sets `0600` on `.env`; `backup_db.sh` sets `0700` on `backups/` and `0600` on backup files. | Enforced in code & scripts |
| **Strict configuration validation** | `_parse_bool()` raises `ConfigError` on typos/invalid values instead of silently defaulting to `False`. | Enforced in code & tested |
| **Git hygiene** | `.gitignore` blocks `.env`, `.env.*` (except `.env.example`), `*.session*`, `*.db*`, `logs/`, `heartbeat.json`, and private keys. | Configured |
| **No Bot API fallback** | `ensure_personal_session_authorized()` checks `getattr(me, "bot", False)` and raises `PersonalAuthRequiredError` if the session is missing, unauthorized, or a bot. | Enforced in code & tested |
| **Destination preflight checks** | `verify_destinations()` distinguishes required (`TASK_GROUP_ID`, `NOTIFICATION_CHAT_ID`) from optional enabled destinations; required failures exit with code `4` during both auth and startup. | Enforced in code & tested |
| **Secret redaction in logs** | `JsonLogFormatter` redacts sensitive extra log keys **and** `key=value` / `key: value` patterns in log messages and formatted exception tracebacks. | Enforced in code & tested |
| **Cursor & retry safety** | Serialized `MessageProcessor` advances `sync_state` only after DB persistence; `LiveCatchupCoordinator` buffers live events during catch-up; `notification_queue` uses deduplication, `asyncio.Lock`, atomic `PROCESSING` claiming, stuck-row recovery, and dead-letter alerting. | Enforced in code & tested |
| **Input & URL validation** | `AdminDetector` strictly verifies both `chat_id` and numeric `sender_id`; `is_valid_google_maps_url()` allows only HTTP/HTTPS links on allowlisted Google Maps hostnames and `/maps` paths. | Enforced in code & tested |
| **SQL injection protection** | All SQLite queries in `app/database.py` use parameterized `?` placeholders. | Enforced in code |
| **No open network ports** | Daemon operates strictly via outbound MTProto connections; no HTTP server or webhook listener exposed. | By design |
| **systemd hardening** | `NoNewPrivileges=true`, `PrivateTmp=true`, `ProtectSystem=strict`, `ProtectHome=read-only`, and scoped `ReadWritePaths`. | Configured |

## Known Limitations & Operational Risks

1. **Repository visibility:** Confirm on GitHub whether the repository should be **Private** or **Public**. No secrets, `.env`, or `.session` files are tracked in Git.
2. **Live Telegram integration not verified here:** Only mocked `pytest` tests were executed in this build environment. Live authentication, preflight resolution, real task messages, and deliveries must be verified on your VPS after running `scripts/auth_login.py`.
3. **Local backups do not protect against VPS loss:** The daily `telegram-monitor-backup.timer` protects against accidental corruption/deletion, **not** full VPS loss or Oracle Always Free reclamation. Keep off-VPS copies (see README.md).
4. **Oracle Cloud Always Free reclamation risk:** Idle VMs may be reclaimed by Oracle over 7 days.
5. **Personal account security:** A Telethon `.session` file grants full access to the authorized personal Telegram account. Protect VPS SSH access (disable password auth, use SSH keys) and never copy the `.session` file off the server or commit it to Git.
6. **Single-process SQLite:** WAL mode supports safe persistence and restart recovery for a single daemon instance; do not run two concurrent copies against the same session or DB file.
