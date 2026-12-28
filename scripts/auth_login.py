"""One-time interactive personal Telegram authentication script.

Run this manually on your VPS via SSH:
    /opt/telegram-task-monitor/venv/bin/python scripts/auth_login.py

This script NEVER logs or prints your API hash, OTP, 2FA password, or session contents.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import ConfigError, load_settings  # noqa: E402
from app.telegram_client import (  # noqa: E402
    build_telegram_client,
    get_failed_required_destinations,
    verify_destinations,
)


async def _authorize(env_file: Path | str | None = None) -> int:
    try:
        settings = load_settings(env_file=env_file if env_file is not None else PROJECT_ROOT / ".env")
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    settings.ensure_directories()
    session_file = settings.session_file_path
    print(f"Session file will be saved OUTSIDE the repo at: {session_file}")

    client = build_telegram_client(settings)
    try:
        await client.start()
        me = await client.get_me()
        if getattr(me, "bot", False):
            print("ERROR: Loaded account is a bot, not a personal account.", file=sys.stderr)
            return 3
        print(f"Success! Authorized personal account ID: {me.id} (username: {getattr(me, 'username', None) or 'none'})")
        required_ok, preflight = await verify_destinations(client, settings, logging.getLogger("auth_login"))
        print("Destination preflight check:")
        for label, info in preflight.items():
            print(
                f"  - {label} [{info['tier']}/{info['operation']}]: "
                f"{info['status']} (permission={info['permission_status']}) — {info['detail']}"
            )
        if not required_ok:
            failed = get_failed_required_destinations(preflight)
            print(
                "ERROR: Mandatory Telegram destination verification failed for: " + ", ".join(failed),
                file=sys.stderr,
            )
            return 4
    finally:
        await client.disconnect()
        if session_file.exists():
            os.chmod(session_file, 0o600)
            print(f"Restricted permissions on session file to 0600: {session_file}")

    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_authorize()))
