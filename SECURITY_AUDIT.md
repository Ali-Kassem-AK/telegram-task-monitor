# Security Audit Report — Telegram Task Monitor

**Date:** 2026-12-28
**Scope:** Static review of source code, configuration defaults, `systemd` hardening, and repository hygiene.

## Summary of Controls Implemented

| Area | Control | Status |
| --- | --- | --- |
| **Telegram session protection** | `app/config.py` refuses to start if `TELEGRAM_SESSION_PATH` resides inside the Git repository. | Enforced in code |
| **File permissions** | `ensure_directories()` sets `0700` on runtime folders; `restrict_session_permissions()` and `auth_login.py` set `0600` on the `.session` file; `deploy.sh` sets `0600` on `.env`. | Enforced in code & scripts |
| **Git hygiene** | `.gitignore` blocks `.env`, `.env.*` (except `.env.example`), `*.session*`, `*.db*`, `logs/`, `heartbeat.json`, and private keys. | Configured |
| **No Bot API fallback** | `ensure_personal_session_authorized()` checks `getattr(me, "bot", False)` and raises `PersonalAuthRequiredError` if the session is missing, unauthorized, or a bot. | Enforced in code & tested |
| **Secret redaction in logs** | `JsonLogFormatter` redacts extra log keys matching `api_hash`, `password`, `otp`, `code`, `session`, `token`, or `secret`. | Enforced in code |
| **Input & URL validation** | `AdminDetector` strictly verifies both `chat_id` and numeric `sender_id`; `is_valid_google_maps_url()` allows only HTTP/HTTPS links on allowlisted Google Maps hostnames and `/maps` paths. | Enforced in code & tested |
| **SQL injection protection** | All SQLite queries in `app/database.py` use parameterized `?` placeholders. | Enforced in code |
| **No open network ports** | Daemon operates strictly via outbound MTProto connections; no HTTP server or webhook listener exposed. | By design |
| **systemd hardening** | `NoNewPrivileges=true`, `PrivateTmp=true`, `ProtectSystem=strict`, `ProtectHome=read-only`, and scoped `ReadWritePaths`. | Configured |

## Known Limitations & Operational Risks

1. **Live Telegram integration not verified here:** Only mocked `pytest` tests were executed in this build environment. Live authentication and delivery must be verified on your VPS after running `scripts/auth_login.py`.
2. **Oracle Cloud Always Free reclamation risk:** Idle VMs may be reclaimed by Oracle. Keep periodic backups of `/home/ubuntu/.local/share/telegram-task-monitor/tasks.db`.
3. **Personal account security:** A Telethon `.session` file grants full access to the authorized personal Telegram account. Protect VPS SSH access (disable password auth, use SSH keys) and never copy the `.session` file off the server or commit it to Git.
4. **Regex drift:** If the administrator changes their message template, `TaskParser` will classify it as `INVALID_TASK` and notify you rather than silently dropping it.
5. **Single-process SQLite:** WAL mode supports safe persistence and restart recovery for a single daemon instance; do not run two concurrent copies against the same session or DB file.
