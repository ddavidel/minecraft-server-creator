"""
Activity log: what happened to the servers, for the Dashboard page.

Events (server started, crashed, backup created, player joined...) are stored in
a small SQLite database for :data:`RETENTION_DAYS` days, so the user also sees
what happened while the window was closed. Only the kind of event and its data are
stored, never a sentence: the UI translates them when it shows them.

Player names stay on this PC: they are not sent anywhere nor written in the logs,
and deleting a server deletes its events.

:func:`record` can be called from any thread and never blocks: one worker thread
writes the events in order, then calls the listeners (:func:`add_listener`).
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from mcsc import MinecraftServer

from mcsc_gui.core.sqlite_store import SqliteStore

logger = logging.getLogger(__name__)

RETENTION_DAYS = 30
DISMISS_DAYS = 7  # a dismissed alert comes back after this time, if it's still true
DAY = 86400


class ActivityKind(StrEnum):
    SERVER_CREATED = "server_created"  # also imported or cloned
    SERVER_DELETED = "server_deleted"
    SERVER_STARTED = "server_started"
    SERVER_STOPPED = "server_stopped"
    SERVER_CRASHED = "server_crashed"  # detail: the exit code
    SERVER_UPDATED = "server_updated"  # detail: the new version
    BACKUP_CREATED = "backup_created"
    BACKUP_FAILED = "backup_failed"
    BACKUP_RESTORED = "backup_restored"
    PLAYER_JOINED = "player_joined"  # detail: the player's name
    PLAYER_LEFT = "player_left"
    # From the Players section; detail: the player's name
    PLAYER_KICKED = "player_kicked"
    PLAYER_BANNED = "player_banned"
    PLAYER_PARDONED = "player_pardoned"
    PLAYER_OPPED = "player_opped"
    PLAYER_DEOPPED = "player_deopped"
    WHITELIST_ADDED = "whitelist_added"
    WHITELIST_REMOVED = "whitelist_removed"


# Events of the Players section (the Dashboard opens it when one is clicked)
PLAYER_MANAGEMENT_KINDS = frozenset({
    ActivityKind.PLAYER_KICKED, ActivityKind.PLAYER_BANNED, ActivityKind.PLAYER_PARDONED,
    ActivityKind.PLAYER_OPPED, ActivityKind.PLAYER_DEOPPED, ActivityKind.WHITELIST_ADDED,
    ActivityKind.WHITELIST_REMOVED,
})


@dataclass(frozen=True)
class Activity:
    id: int
    ts: int  # unix time, seconds
    kind: ActivityKind
    server_id: str
    server_name: str  # as it was then: still readable after the server is deleted
    detail: str = ""


COLUMNS = "id, ts, kind, server_id, server_name, detail"


class ActivityStore(SqliteStore):
    schema = """
    CREATE TABLE IF NOT EXISTS activity (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts INTEGER NOT NULL,          -- unix time, seconds
        kind TEXT NOT NULL,
        server_id TEXT NOT NULL,
        server_name TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX IF NOT EXISTS activity_server ON activity (server_id, id);
    CREATE INDEX IF NOT EXISTS activity_ts ON activity (ts);
    CREATE TABLE IF NOT EXISTS dismissed_alerts (key TEXT PRIMARY KEY, ts INTEGER NOT NULL);
    """

    def add(self, kind: ActivityKind, server_id: str, server_name: str, detail: str = "",
            ts: float | None = None) -> Activity:
        when = int(time.time() if ts is None else ts)
        with self._connect() as db:
            row_id = db.execute(
                "INSERT INTO activity (ts, kind, server_id, server_name, detail)"
                " VALUES (?, ?, ?, ?, ?)",
                (when, str(kind), server_id, server_name, detail)).lastrowid
        return Activity(int(row_id or 0), when, kind, server_id, server_name, detail)

    def latest(self, limit: int = 20) -> list[Activity]:
        """The last events, newest first (kinds written by a newer version are skipped)."""
        known = [str(kind) for kind in ActivityKind]
        marks = ", ".join("?" * len(known))
        with self._connect() as db:
            rows = db.execute(
                f"SELECT {COLUMNS} FROM activity WHERE kind IN ({marks})"
                " ORDER BY id DESC LIMIT ?", (*known, limit)).fetchall()
        return [_activity(row) for row in rows]

    def last_run_events(self) -> dict[str, Activity]:
        """The last started or crashed event of each server."""
        with self._connect() as db:
            rows = db.execute(
                f"SELECT {COLUMNS} FROM activity WHERE id IN"
                " (SELECT MAX(id) FROM activity WHERE kind IN (?, ?) GROUP BY server_id)",
                (str(ActivityKind.SERVER_STARTED), str(ActivityKind.SERVER_CRASHED))).fetchall()
        return {row[3]: _activity(row) for row in rows}

    def remove_server(self, server_id: str) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM activity WHERE server_id = ?", (server_id,))

    def dismiss(self, keys: Iterable[str], now: float | None = None) -> None:
        """Hide the alerts with these keys for :data:`DISMISS_DAYS`."""
        when = int(time.time() if now is None else now)
        with self._connect() as db:
            db.executemany("INSERT OR REPLACE INTO dismissed_alerts (key, ts) VALUES (?, ?)",
                           [(key, when) for key in keys])

    def dismissed(self, now: float | None = None) -> set[str]:
        since = (time.time() if now is None else now) - DISMISS_DAYS * DAY
        with self._connect() as db:
            return {row[0] for row in db.execute(
                "SELECT key FROM dismissed_alerts WHERE ts > ?", (int(since),))}

    def prune(self, now: float | None = None) -> int:
        """Delete the events and the dismissed alerts that are too old. Returns how many events."""
        now = time.time() if now is None else now
        with self._connect() as db:
            db.execute("DELETE FROM dismissed_alerts WHERE ts <= ?",
                       (int(now - DISMISS_DAYS * DAY),))
            return db.execute("DELETE FROM activity WHERE ts < ?",
                              (int(now - RETENTION_DAYS * DAY),)).rowcount


def _activity(row: tuple) -> Activity:
    row_id, ts, kind, server_id, server_name, detail = row
    return Activity(row_id, ts, ActivityKind(kind), server_id, server_name, detail)


# ---------------------------------------------------------------- app log

Listener = Callable[[Activity], Any]
_store: ActivityStore | None = None
_listeners: list[Listener] = []
_listeners_lock = threading.Lock()
# One thread: the events are written in the order they happened. Python waits for
# it at exit, so the last events (servers stopped while quitting) are not lost.
_writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="activity")


def configure(store: ActivityStore | None) -> None:
    """Set the store used by :func:`record` (``None`` turns the log off)."""
    global _store  # pylint: disable=global-statement
    _store = store


def get_store() -> ActivityStore | None:
    return _store


def add_listener(listener: Listener) -> None:
    """Call ``listener(activity)`` after an event is saved (in the writer thread)."""
    with _listeners_lock:
        _listeners.append(listener)


def remove_listener(listener: Listener) -> None:
    with _listeners_lock:
        while listener in _listeners:
            _listeners.remove(listener)


def _submit(write: Callable[[ActivityStore], Activity]) -> None:
    store = _store
    if store is None:
        return

    def run() -> None:
        try:
            activity = write(store)
        except (OSError, sqlite3.Error) as e:
            logger.warning(f"Can't save the activity: {e}")
            return
        with _listeners_lock:
            listeners = list(_listeners)
        for listener in listeners:
            try:
                listener(activity)
            except Exception:  # pylint: disable=broad-exception-caught
                logger.exception(f"Activity listener {listener!r} failed")

    try:
        _writer.submit(run)
    except RuntimeError as e:  # the interpreter is shutting down
        logger.debug(f"Activity not saved: {e}")


def record(kind: ActivityKind, server: MinecraftServer, detail: str = "") -> None:
    """Save an event of ``server``. Any thread, never blocks, never raises."""
    server_id, name, now = server.id, server.name, time.time()
    _submit(lambda store: store.add(kind, server_id, name, detail, now))


def record_deleted(server: MinecraftServer) -> None:
    """Forget the events of a deleted server; only "deleted" stays."""
    server_id, name, now = server.id, server.name, time.time()

    def write(store: ActivityStore) -> Activity:
        store.remove_server(server_id)
        return store.add(ActivityKind.SERVER_DELETED, server_id, name, ts=now)

    _submit(write)


def flush(timeout: float = 5) -> None:
    """Wait until the events recorded so far are saved and the listeners called."""
    _writer.submit(lambda: None).result(timeout)


def prune_old() -> None:
    """Delete the old events. Blocking, never raises."""
    if _store is None:
        return
    try:
        removed = _store.prune()
    except (OSError, sqlite3.Error) as e:
        logger.warning(f"Can't prune the activity: {e}")
        return
    if removed:
        logger.info(f"Removed {removed} old events")
