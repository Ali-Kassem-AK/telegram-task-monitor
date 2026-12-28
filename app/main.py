"""Main entry point for the Telegram Task Monitor daemon."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys
from datetime import datetime, timezone
from pathlib import Path

from telethon import events

from app.admin_detector import AdminDetector
from app.config import ConfigError, Settings, load_settings
from app.database import TaskDatabase
from app.logging_config import configure_logging, log_event
from app.message_listener import MessageProcessor, handle_telethon_event
from app.notifications import NotificationService
from app.scheduler import ScheduleWindow
from app.telegram_client import (
    PersonalAuthRequiredError,
    build_telegram_client,
    compute_backoff_delay,
    ensure_personal_session_authorized,
)


def write_heartbeat(heartbeat_path: Path, *, status: str, connected: bool, user_id: int | None = None) -> None:
    """Atomically write the heartbeat file used by health checks."""
    payload = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "status": status,
        "connected": connected,
        "user_id": user_id,
    }
    heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = heartbeat_path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(payload), encoding="utf-8")
    tmp_path.replace(heartbeat_path)


def run_health_check(settings: Settings) -> int:
    """Verify SQLite integrity and heartbeat freshness. Returns 0 if healthy, 1 otherwise."""
    errors: list[str] = []

    if settings.sqlite_db_path.exists():
        db = TaskDatabase(settings.sqlite_db_path)
        try:
            db.connect()
            ok, detail = db.check_integrity()
            if not ok:
                errors.append(f"SQLite integrity check failed: {detail}")
        except Exception as exc:
            errors.append(f"SQLite check error: {exc}")
        finally:
            db.close()
    else:
        errors.append(f"SQLite database not found: {settings.sqlite_db_path}")

    if not settings.heartbeat_path.exists():
        errors.append(f"Heartbeat file not found: {settings.heartbeat_path}")
    else:
        try:
            data = json.loads(settings.heartbeat_path.read_text(encoding="utf-8"))
            ts = datetime.fromisoformat(str(data["timestamp"]))
            age = (datetime.now(timezone.utc) - ts.astimezone(timezone.utc)).total_seconds()
            if age > settings.max_heartbeat_age_seconds:
                errors.append(f"Heartbeat is stale ({age:.0f}s old > {settings.max_heartbeat_age_seconds}s)")
            if not data.get("connected", False):
                errors.append(f"Service reports disconnected state (status={data.get('status')})")
        except Exception as exc:
            errors.append(f"Invalid heartbeat file: {exc}")

    if errors:
        print(json.dumps({"healthy": False, "errors": errors}, indent=2))
        return 1

    print(json.dumps({"healthy": True, "errors": []}, indent=2))
    return 0


async def _heartbeat_loop(
    *,
    stop_event: asyncio.Event,
    settings: Settings,
    schedule: ScheduleWindow,
    client_state: dict[str, object],
    logger: logging.Logger,
) -> None:
    """Periodically update heartbeat and enforce the daily Cairo stop time."""
    while not stop_event.is_set():
        connected = bool(client_state.get("connected", False))
        user_id = client_state.get("user_id")
        write_heartbeat(
            settings.heartbeat_path,
            status="running" if connected else "reconnecting",
            connected=connected,
            user_id=int(user_id) if isinstance(user_id, int) else None,
        )

        if settings.enforce_schedule_window and not schedule.is_within_window():
            log_event(
                logger,
                logging.INFO,
                "Operating window ended; initiating graceful shutdown",
                timezone=settings.timezone_name,
            )
            stop_event.set()
            return

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=settings.health_check_interval_seconds)
        except asyncio.TimeoutError:
            continue


async def run_monitor(settings: Settings) -> int:
    """Run the monitoring daemon with automatic reconnection and graceful shutdown."""
    settings.ensure_directories()
    logger = configure_logging(
        log_dir=settings.log_dir,
        level=settings.log_level,
        log_format=settings.log_format,
    )

    schedule = ScheduleWindow(
        timezone_name=settings.timezone_name,
        start_hour=settings.schedule_start_hour,
        start_minute=settings.schedule_start_minute,
        end_hour=settings.schedule_end_hour,
        end_minute=settings.schedule_end_minute,
    )

    if settings.enforce_schedule_window and not schedule.is_within_window():
        log_event(
            logger,
            logging.INFO,
            "Outside configured operating window; exiting cleanly",
            timezone=settings.timezone_name,
            start=f"{settings.schedule_start_hour:02d}:{settings.schedule_start_minute:02d}",
            end=f"{settings.schedule_end_hour:02d}:{settings.schedule_end_minute:02d}",
        )
        return 0

    database = TaskDatabase(settings.sqlite_db_path)
    database.connect()
    ok, detail = database.check_integrity()
    if not ok:
        log_event(logger, logging.CRITICAL, "SQLite integrity check failed on startup", detail=detail)
        database.close()
        return 2
    log_event(logger, logging.INFO, "SQLite database ready", path=str(settings.sqlite_db_path), integrity=detail)

    admin_detector = AdminDetector(
        task_group_id=settings.task_group_id,
        admin_user_id=settings.admin_user_id,
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _request_shutdown(sig_name: str) -> None:
        log_event(logger, logging.INFO, "Shutdown signal received", signal=sig_name)
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _request_shutdown, sig.name)
        except NotImplementedError:
            pass

    client_state: dict[str, object] = {"connected": False, "user_id": None}
    heartbeat_task = asyncio.create_task(
        _heartbeat_loop(
            stop_event=stop_event,
            settings=settings,
            schedule=schedule,
            client_state=client_state,
            logger=logger,
        )
    )

    attempt = 0
    exit_code = 0

    try:
        while not stop_event.is_set():
            client = build_telegram_client(settings)
            try:
                user_info = await ensure_personal_session_authorized(client, settings, logger)
                client_state["connected"] = True
                client_state["user_id"] = user_info["user_id"]
                attempt = 0

                notifications = NotificationService(
                    sender=client,
                    settings=settings,
                    database=database,
                    logger=logger,
                )
                processor = MessageProcessor(
                    admin_detector=admin_detector,
                    database=database,
                    notifications=notifications,
                    logger=logger,
                )

                @client.on(events.NewMessage(chats=[settings.task_group_id]))
                async def _on_new_message(event: events.NewMessage.Event) -> None:
                    try:
                        await handle_telethon_event(event, processor)
                    except Exception as exc:
                        log_event(
                            logger,
                            logging.ERROR,
                            "Unhandled error processing message",
                            error=f"{type(exc).__name__}: {exc}",
                        )

                write_heartbeat(
                    settings.heartbeat_path,
                    status="running",
                    connected=True,
                    user_id=int(user_info["user_id"]),
                )
                log_event(
                    logger,
                    logging.INFO,
                    "Monitoring started",
                    task_group_id=settings.task_group_id,
                    admin_user_id=settings.admin_user_id,
                )

                disconnect_task = asyncio.create_task(client.run_until_disconnected())
                stop_wait_task = asyncio.create_task(stop_event.wait())
                done, pending = await asyncio.wait(
                    {disconnect_task, stop_wait_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()

                if stop_event.is_set():
                    break

                # Unexpected disconnection
                client_state["connected"] = False
                exc = next(iter(done)).exception()
                log_event(
                    logger,
                    logging.WARNING,
                    "Telegram client disconnected unexpectedly; will reconnect",
                    error=str(exc) if exc else "disconnected",
                )
            except PersonalAuthRequiredError as exc:
                client_state["connected"] = False
                write_heartbeat(settings.heartbeat_path, status="auth_required", connected=False)
                log_event(logger, logging.CRITICAL, "Personal Telegram authorization required", error=str(exc))
                exit_code = 3
                break
            except Exception as exc:
                client_state["connected"] = False
                log_event(
                    logger,
                    logging.ERROR,
                    "Connection error; scheduling retry with backoff",
                    error=f"{type(exc).__name__}: {exc}",
                )
            finally:
                try:
                    if client.is_connected():
                        await client.disconnect()
                except Exception:
                    pass

            if stop_event.is_set():
                break

            attempt += 1
            delay = compute_backoff_delay(
                attempt,
                settings.reconnect_base_delay_seconds,
                settings.reconnect_max_delay_seconds,
            )
            log_event(logger, logging.INFO, "Waiting before reconnect", attempt=attempt, delay_seconds=delay)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=delay)
            except asyncio.TimeoutError:
                continue
    finally:
        stop_event.set()
        heartbeat_task.cancel()
        try:
            await heartbeat_task
        except asyncio.CancelledError:
            pass
        write_heartbeat(settings.heartbeat_path, status="stopped", connected=False)
        database.close()
        log_event(logger, logging.INFO, "Monitor stopped cleanly", exit_code=exit_code)

    return exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Telegram Task Monitor (Personal MTProto Account)")
    parser.add_argument("--env-file", default=None, help="Optional path to .env file")
    parser.add_argument("--health-check", action="store_true", help="Check SQLite integrity and heartbeat")
    args = parser.parse_args(argv)

    try:
        settings = load_settings(env_file=args.env_file)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    if args.health_check:
        return run_health_check(settings)

    return asyncio.run(run_monitor(settings))


if __name__ == "__main__":
    raise SystemExit(main())
