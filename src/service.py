"""The background worker process: one per project folder.

It runs until asked to stop (the stop command, Ctrl+C or Windows closing it).
Anything unfinished is in the database and continues at the next start.
"""

from __future__ import annotations

import logging
import os
import signal
import threading
from collections.abc import Callable

from src import config, scheduler, watcher
from src.config import Channel, ConfigError, ProjectPaths
from src.database import Database, from_text, to_text
from src.files import SingleInstance
from src.logging_setup import setup_logging
from src.worker import Worker, utc_now

log = logging.getLogger(__name__)

HEARTBEAT_KEY = "heartbeat"
STOP_KEY = "stop_requested"
POLL_SECONDS = 5


class Channels:
    """Reads the channel folders afresh, so edits apply without a restart."""

    def __init__(self, paths: ProjectPaths):
        self._paths = paths
        self._reported: dict[str, str] = {}

    def load(self, defaults: config.Settings) -> list[Channel]:
        loaded = []
        for name in config.channel_names(self._paths):
            try:
                channel = config.load_channel(self._paths, name, defaults)
                channel.paths.create_directories()
            except (ConfigError, OSError) as error:
                if self._reported.get(name) != str(error):
                    log.error("Channel skipped: %s", error)
                    self._reported[name] = str(error)
            else:
                self._reported.pop(name, None)
                loaded.append(channel)
        return loaded


def run(paths: ProjectPaths, console: bool = True, poll_seconds: float = POLL_SECONDS,
        make_worker: Callable[..., Worker] = Worker,
        wake: threading.Event | None = None) -> int:
    """Run the worker until stopped. Returns 0, or 1 if one is already running."""
    settings = config.load_settings(paths.settings)
    paths.create_directories()
    lock = SingleInstance(paths.lock)
    if not lock.acquire():
        print("The worker is already running.")
        return 1

    observer = timers = database = None
    previous_handlers = {}
    stopping = threading.Event()
    wake = wake or threading.Event()
    try:
        setup_logging(paths.logs, settings.log_level, settings.log_max_mb,
                      settings.log_backups, console=console)
        database = Database(paths.database)
        # a request left over from earlier must not stop this run
        database.delete_value(STOP_KEY)

        def stop_requested() -> bool:
            if not stopping.is_set() and database.get_value(STOP_KEY):
                stopping.set()
            return stopping.is_set()

        last_beat = [None]

        def heartbeat() -> None:
            now = utc_now()
            if last_beat[0] is None or (now - last_beat[0]).total_seconds() >= 5:
                database.set_value(HEARTBEAT_KEY, to_text(now))
                last_beat[0] = now

        def on_signal(*_) -> None:
            stopping.set()
            wake.set()

        if threading.current_thread() is threading.main_thread():
            for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
                number = getattr(signal, name, None)
                if number is not None:
                    previous_handlers[number] = signal.signal(number, on_signal)

        worker = make_worker(database, should_stop=stop_requested, heartbeat=heartbeat)

        def changed(channel_name: str) -> None:
            worker.folder_changed(channel_name)
            wake.set()

        def rescan() -> None:
            worker.rescan_all()
            wake.set()

        timers = scheduler.Timers(wake.set, rescan)
        timers.start()
        observer = watcher.watch_folders(paths.channels, changed)
        worker.recover()
        channels = Channels(paths)
        log.info("Worker started (process %d)", os.getpid())

        reported = None
        while not stop_requested():
            wake.clear()
            busy = False
            try:
                try:
                    settings = config.load_settings(paths.settings)
                    reported = None
                except ConfigError as error:
                    if str(error) != reported:  # once, not every few seconds
                        reported = str(error)
                        log.error("Keeping the previous settings: %s", error)
                active = channels.load(settings)
                timers.sync(active, settings.rescan_interval_seconds)
                busy = worker.run_once(active)
                heartbeat()
            except Exception:
                log.exception("Unexpected problem; continuing")
            if not busy:
                wake.wait(poll_seconds)
        log.info("Worker stopped")
        return 0
    except Exception:
        log.exception("The worker could not run")
        raise
    finally:
        if observer is not None:
            observer.stop()
            observer.join(timeout=5)
        if timers is not None:
            timers.stop()
        for number, handler in previous_handlers.items():
            signal.signal(number, handler)
        if database is not None:
            database.delete_value(HEARTBEAT_KEY)
            database.delete_value(STOP_KEY)
            database.close()
        lock.release()


def is_running(paths: ProjectPaths) -> bool:
    return SingleInstance(paths.lock).held_elsewhere()


def heartbeat_age_seconds(database: Database) -> float | None:
    beat = database.get_value(HEARTBEAT_KEY)
    return (utc_now() - from_text(beat)).total_seconds() if beat else None
