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
from typing import Any

from telethon import events

from app.admin_detector import AdminDetector
from app.config import ConfigError, Settings, load_settings
from app.database import TaskDatabase
from app.logging_config import configure_logging, log_event
from app.message_listener import LiveCatchupCoordinator, MessageProcessor, handle_telethon_event
from app.notifications import NotificationService
from app.scheduler import ScheduleWindow
from app.telegram_client import (
    PersonalAuthRequiredError,
    build_telegram_client,
    compute_backoff_delay,
    ensure_personal_session_authorized,
    get_failed_required_destinations,
    verify_destinations,
)


def write_heartbeat(
    heartbeat_path: Path,
    *,
    status: str,
    connected: bool,
    user_id: int | None = None,
    failed_destinations: list[str] | None = None,
) -> None:
    """Atomically write the heartbeat file used by health checks."""
    payload: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "status": status,
        "connected": connected,
        "user_id": user_id,
    }
    if failed_destinations:
        payload["failed_destinations"] = list(failed_destinations)
    heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = heartbeat_path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(payload), encoding="utf-8")
    tmp_path.replace(heartbeat_path)


def run_health_check(settings: Settings, *, now: datetime | None = None) -> int:
    """Verify SQLite integrity and heartbeat state, accounting for scheduled off-hours.

    Returns 0 when healthy (including expected scheduled shutdown outside Cairo working hours),
    and 1 when unhealthy (auth required, preflight failed, unexpected disconnection, stale heartbeat, or DB error).
    """
    errors: list[str] = []
    state = "unknown"

    schedule = ScheduleWindow(
        timezone_name=settings.timezone_name,
        start_hour=settings.schedule_start_hour,
        start_minute=settings.schedule_start_minute,
        end_hour=settings.schedule_end_hour,
        end_minute=settings.schedule_end_minute,
    )
    in_window = (not settings.enforce_schedule_window) or schedule.is_within_window(now)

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
        if not in_window:
            state = "scheduled_off_hours"
        else:
            state = "missing_heartbeat"
            errors.append(f"Heartbeat file not found: {settings.heartbeat_path}")
    else:
        try:
            data = json.loads(settings.heartbeat_path.read_text(encoding="utf-8"))
            hb_status = str(data.get("status", "unknown"))
            hb_connected = bool(data.get("connected", False))
            ts = datetime.fromisoformat(str(data["timestamp"]))
            ref_now = now.astimezone(timezone.utc) if now and now.tzinfo else datetime.now(timezone.utc)
            age = (ref_now - ts.astimezone(timezone.utc)).total_seconds()

            if hb_status == "auth_required":
                state = "auth_required"
                errors.append("Personal Telegram authorization is required (status=auth_required)")
            elif hb_status == "preflight_failed":
                state = "preflight_failed"
                failed = data.get("failed_destinations") or []
                detail = f": {', '.join(str(x) for x in failed)}" if failed else ""
                errors.append(f"Mandatory Telegram destination preflight failed{detail}")
            elif not in_window and hb_status == "stopped":
                state = "scheduled_off_hours"
            elif not in_window and not hb_connected:
                state = "off_hours_disconnected"
                errors.append(f"Service is disconnected outside working hours (status={hb_status})")
            else:
                if age > settings.max_heartbeat_age_seconds:
                    state = "stale_heartbeat"
                    errors.append(f"Heartbeat is stale ({age:.0f}s old > {settings.max_heartbeat_age_seconds}s)")
                if not hb_connected:
                    state = hb_status if hb_status != "unknown" else "disconnected"
                    errors.append(f"Service reports disconnected state (status={hb_status})")
                elif not errors:
                    state = "running"
        except Exception as exc:
            state = "invalid_heartbeat"
            errors.append(f"Invalid heartbeat file: {exc}")

    healthy = len(errors) == 0
    print(json.dumps({"healthy": healthy, "state": state, "in_window": in_window, "errors": errors}, indent=2))
    return 0 if healthy else 1


def run_dead_letter_report(settings: Settings) -> int:
    """Print exhausted (DEAD) notification queue entries as JSON."""
    if not settings.sqlite_db_path.exists():
        print(json.dumps({"dead_letter_count": 0, "items": [], "note": "database_not_found"}, indent=2))
        return 0
    db = TaskDatabase(settings.sqlite_db_path)
    try:
        db.connect()
        items = db.list_dead_letter_notifications()
        print(json.dumps({"dead_letter_count": len(items), "items": items}, indent=2))
        return 0
    finally:
        db.close()


async def initialize_cursor_if_unset(
    *,
    client: Any,
    settings: Settings,
    database: TaskDatabase,
    logger: logging.Logger,
) -> int:
    """On first run (cursor == 0), initialize sync_state to the latest existing group message ID."""
    last_id = database.get_last_message_id(settings.task_group_id)
    if last_id > 0:
        return last_id

    latest_id = 0
    async for msg in client.iter_messages(settings.task_group_id, limit=1):
        latest_id = int(getattr(msg, "id", 0))
        break

    if latest_id > 0:
        database.update_last_message_id(settings.task_group_id, latest_id)
    log_event(
        logger,
        logging.INFO,
        "Initialized first-run message cursor at current group tip",
        chat_id=settings.task_group_id,
        initialized_cursor=latest_id,
    )
    return latest_id


async def recover_missed_messages(
    *,
    client: Any,
    settings: Settings,
    database: TaskDatabase,
    processor: MessageProcessor,
    logger: logging.Logger,
    start_cursor: int | None = None,
) -> int:
    """Fetch and process messages missed since the starting message watermark.

    Messages are processed strictly in ascending ID order. If a message raises an
    exception, catch-up stops immediately without advancing past the failing message.
    """
    if start_cursor is None:
        last_id = database.get_last_message_id(settings.task_group_id)
        if last_id <= 0:
            await initialize_cursor_if_unset(
                client=client,
                settings=settings,
                database=database,
                logger=logger,
            )
            return 0
    else:
        last_id = start_cursor

    recovered = 0
    async for msg in client.iter_messages(settings.task_group_id, min_id=last_id, reverse=True):
        msg_id = int(getattr(msg, "id", 0))
        if msg_id <= last_id:
            continue
        sender_id = getattr(msg, "sender_id", None)
        text = getattr(msg, "message", None)
        received_at = getattr(msg, "date", None)
        await processor.process_message(
            chat_id=settings.task_group_id,
            sender_id=int(sender_id) if sender_id is not None else None,
            message_id=msg_id,
            text=text,
            received_at=received_at,
        )
        recovered += 1

    log_event(
        logger,
        logging.INFO,
        "Missed-message catch-up complete",
        chat_id=settings.task_group_id,
        previous_cursor=last_id,
        new_cursor=database.get_last_message_id(settings.task_group_id),
        recovered_count=recovered,
    )
    return recovered


async def run_connection_bootstrap(
    *,
    client: Any,
    settings: Settings,
    database: TaskDatabase,
    notifications: NotificationService,
    processor: MessageProcessor,
    coordinator: LiveCatchupCoordinator,
    register_live_handler: Any,
    logger: logging.Logger,
) -> dict[str, int]:
    """Run the ordered connect/reconnect bootstrap sequence safely without gaps or skipped retries.

    Order:
    1. Safely recover any stuck PROCESSING notification retries (only while no worker holds the retry lock).
    2. Establish a consistent starting message watermark BEFORE registering the live listener.
    3. Register the live update handler (buffering events while catch-up runs).
    4. Catch up all messages newer than the established watermark.
    5. Drain buffered live events in ascending order, skipping already-covered message IDs.
    """
    recovered_stuck = await notifications.recover_stuck_processing_retries()
    if recovered_stuck > 0:
        log_event(
            logger,
            logging.WARNING,
            "Recovered stuck PROCESSING notification retries on connect/reconnect",
            count=recovered_stuck,
        )

    watermark_id = await initialize_cursor_if_unset(
        client=client,
        settings=settings,
        database=database,
        logger=logger,
    )

    register_live_handler(coordinator)

    recovered_messages = await recover_missed_messages(
        client=client,
        settings=settings,
        database=database,
        processor=processor,
        logger=logger,
        start_cursor=watermark_id,
    )
    drained_messages = await coordinator.finish_catchup_and_drain(
        database=database,
        chat_id=settings.task_group_id,
    )
    return {
        "recovered_stuck_retries": recovered_stuck,
        "watermark_id": watermark_id,
        "recovered_messages": recovered_messages,
        "drained_messages": drained_messages,
    }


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


async def _retry_queue_loop(
    *,
    stop_event: asyncio.Event,
    notifications: NotificationService,
    logger: logging.Logger,
    interval_seconds: int = 30,
) -> None:
    """Periodically retry due failed notifications while connected."""
    while not stop_event.is_set():
        try:
            sent = await notifications.process_retry_queue()
            if sent > 0:
                log_event(logger, logging.INFO, "Retried pending notifications", sent_count=sent)
        except Exception as exc:
            log_event(logger, logging.ERROR, "Error processing notification retry queue", error=str(exc))

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
        except asyncio.TimeoutError:
            continue


async def run_monitor(settings: Settings) -> int:
    """Run the monitoring daemon with automatic reconnection, catch-up, retries, and graceful shutdown."""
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
        write_heartbeat(settings.heartbeat_path, status="stopped", connected=False)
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
    reset_count = database.reset_stuck_processing_retries()
    if reset_count > 0:
        log_event(logger, logging.WARNING, "Reset stuck PROCESSING retries to PENDING", count=reset_count)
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
            retry_task: asyncio.Task[None] | None = None
            try:
                user_info = await ensure_personal_session_authorized(client, settings, logger)
                client_state["connected"] = True
                client_state["user_id"] = user_info["user_id"]
                attempt = 0

                # Preflight check on all configured Telegram destinations
                required_ok, preflight = await verify_destinations(client, settings, logger)
                failed_required = get_failed_required_destinations(preflight)
                log_event(
                    logger,
                    logging.INFO if required_ok else logging.CRITICAL,
                    "Destination preflight results",
                    required_ok=required_ok,
                    failed_required_destinations=failed_required,
                    results=preflight,
                )
                if not required_ok:
                    client_state["connected"] = False
                    write_heartbeat(
                        settings.heartbeat_path,
                        status="preflight_failed",
                        connected=False,
                        user_id=int(user_info["user_id"]),
                        failed_destinations=failed_required,
                    )
                    print(
                        "ERROR: Mandatory Telegram destination verification failed for: "
                        + ", ".join(failed_required),
                        file=sys.stderr,
                    )
                    exit_code = 4
                    break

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
                coordinator = LiveCatchupCoordinator(processor=processor, logger=logger)
                recovery_event = asyncio.Event()

                def _register_live_handler(coord: LiveCatchupCoordinator) -> None:
                    @client.on(events.NewMessage(chats=[settings.task_group_id]))
                    async def _on_new_message(event: events.NewMessage.Event) -> None:
                        try:
                            await handle_telethon_event(event, coord)
                        except Exception as exc:
                            log_event(
                                logger,
                                logging.ERROR,
                                "Processing failure; pausing live stream and triggering controlled recovery",
                                error=f"{type(exc).__name__}: {exc}",
                                halted_on_message_id=processor.halted_on_message_id,
                            )
                            recovery_event.set()

                await run_connection_bootstrap(
                    client=client,
                    settings=settings,
                    database=database,
                    notifications=notifications,
                    processor=processor,
                    coordinator=coordinator,
                    register_live_handler=_register_live_handler,
                    logger=logger,
                )

                retry_task = asyncio.create_task(
                    _retry_queue_loop(stop_event=stop_event, notifications=notifications, logger=logger)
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
                recovery_wait_task = asyncio.create_task(recovery_event.wait())
                done, pending = await asyncio.wait(
                    {disconnect_task, stop_wait_task, recovery_wait_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()

                if stop_event.is_set():
                    break

                client_state["connected"] = False
                if recovery_event.is_set():
                    log_event(
                        logger,
                        logging.WARNING,
                        "Reconnecting for controlled catch-up recovery from failed message cursor",
                        cursor=database.get_last_message_id(settings.task_group_id),
                        halted_on_message_id=processor.halted_on_message_id,
                    )
                else:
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
                if retry_task is not None:
                    retry_task.cancel()
                    try:
                        await retry_task
                    except asyncio.CancelledError:
                        pass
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
        if exit_code not in {3, 4}:
            write_heartbeat(settings.heartbeat_path, status="stopped", connected=False)
        database.close()
        log_event(logger, logging.INFO, "Monitor stopped cleanly", exit_code=exit_code)

    return exit_code


def is_within_operating_window(settings: Settings, *, now: datetime | None = None) -> bool:
    """Return True if current time is inside the configured operating window (or enforcement is off)."""
    if not settings.enforce_schedule_window:
        return True
    schedule = ScheduleWindow(
        timezone_name=settings.timezone_name,
        start_hour=settings.schedule_start_hour,
        start_minute=settings.schedule_start_minute,
        end_hour=settings.schedule_end_hour,
        end_minute=settings.schedule_end_minute,
    )
    return schedule.is_within_window(now)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Telegram Task Monitor (Personal MTProto Account)")
    parser.add_argument("--env-file", default=None, help="Optional path to .env file")
    parser.add_argument("--health-check", action="store_true", help="Check SQLite integrity and heartbeat")
    parser.add_argument(
        "--dead-letter-report",
        action="store_true",
        help="Print exhausted (DEAD) notification retry entries as JSON",
    )
    parser.add_argument(
        "--check-window",
        action="store_true",
        help="Exit 0 if inside operating window (or enforcement disabled), 1 otherwise",
    )
    args = parser.parse_args(argv)

    try:
        settings = load_settings(env_file=args.env_file)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    if args.health_check:
        return run_health_check(settings)
    if args.dead_letter_report:
        return run_dead_letter_report(settings)
    if args.check_window:
        return 0 if is_within_operating_window(settings) else 1

    return asyncio.run(run_monitor(settings))


if __name__ == "__main__":
    raise SystemExit(main())
