"""
Data of the Dashboard page: disk space and alerts (no UI toolkit).

:func:`disk_usage` and :func:`server_facts` read files, so the page calls them in a
worker thread. They keep what is slow to read (folder sizes, the manifest inside each
backup) for :data:`CACHE_SECONDS`; :func:`forget` drops it when something changed.
:func:`build_alerts` is a pure function of the facts.
"""

from __future__ import annotations

import os
import shutil
import threading
import time
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from mcsc import MinecraftServer

from mcsc_gui.config import settings as mcssettings
from mcsc_gui.core import server_manager as sm
from mcsc_gui.core.activity import DAY, Activity, ActivityKind
from mcsc_gui.core.os_utils import folder_size

CACHE_SECONDS = 600
LOW_DISK_BYTES = 5 * 1024 ** 3
CRASH_ALERT_DAYS = 7  # an older crash is not news anymore

# ------------------------------------------------------------------ cache

_cache: dict[str, tuple[float, Any]] = {}
_cache_lock = threading.Lock()
_forgotten = 0  # how many times forget() was called


def _cached(key: str, read: Callable[[], Any]) -> Any:
    now = time.monotonic()
    with _cache_lock:
        entry = _cache.get(key)
        forgotten = _forgotten
    if entry is not None and now - entry[0] < CACHE_SECONDS:
        return entry[1]
    value = read()
    with _cache_lock:
        if forgotten == _forgotten:  # else it may have changed while it was read
            _cache[key] = (now, value)
    return value


def forget(server_id: str | None = None) -> None:
    """Read again the sizes and the last backup of a server (``None``: of all of them)."""
    global _forgotten  # pylint: disable=global-statement
    with _cache_lock:
        _forgotten += 1
        if server_id is None:
            _cache.clear()
            return
        for key in (f"size:{server_id}", f"backup:{server_id}", "backups"):
            _cache.pop(key, None)


# ------------------------------------------------------------------- disk


@dataclass(frozen=True)
class LowDisk:
    name: str  # "C:" or a mount point
    free: int


@dataclass(frozen=True)
class DiskUsage:
    """Bytes used by the servers and the backups, and free on the disk of the servers."""

    servers: int = 0
    backups: int = 0
    free: int | None = None
    low: tuple[LowDisk, ...] = ()

    @property
    def used(self) -> int:
        return self.servers + self.backups


def _existing(path: Path) -> Path:
    """``path`` or its nearest folder that exists (nothing was created yet)."""
    while not path.exists() and path != path.parent:
        path = path.parent
    return path


def _disk_name(path: Path) -> str:
    path = path.resolve()
    if path.drive:
        return path.drive
    while not os.path.ismount(path) and path != path.parent:
        path = path.parent
    return str(path)


def low_disks(paths: Iterable[Path]) -> tuple[LowDisk, ...]:
    """The disks of ``paths`` with less than :data:`LOW_DISK_BYTES` free."""
    disks: dict[str, int] = {}
    for path in paths:
        try:
            path = _existing(path)
            name = _disk_name(path)
            if name not in disks:
                disks[name] = shutil.disk_usage(path).free
        except OSError:
            continue
    return tuple(LowDisk(name, free) for name, free in sorted(disks.items())
                 if free < LOW_DISK_BYTES)


def disk_usage(servers: Iterable[MinecraftServer]) -> DiskUsage:
    """Blocking: seconds with big worlds the first time, then only the free space is read."""
    servers = list(servers)
    home = Path(mcssettings.SERVER_DIR_PATH)
    backups = Path(mcssettings.BACKUPS_DIR_PATH)
    try:
        free: int | None = shutil.disk_usage(_existing(home)).free
    except OSError:
        free = None
    return DiskUsage(
        servers=sum(_cached(f"size:{s.id}", lambda s=s: sm.server_size(s)) for s in servers),
        backups=_cached("backups", lambda: folder_size(backups)),
        free=free,
        low=low_disks([home, backups, *(s.server_dir for s in servers)]),
    )


# ----------------------------------------------------------------- alerts


class AlertKind(StrEnum):
    CRASH = "crash"
    LOW_DISK = "low_disk"
    BACKUP = "backup"
    UPDATE = "update"


@dataclass(frozen=True)
class AlertItem:
    """One server of an alert. ``since``: the crash or the last backup (``None``: never)."""

    server_id: str
    name: str
    key: str  # changes with every new crash or backup: see ActivityStore.dismiss
    since: float | None = None


@dataclass(frozen=True)
class Alert:
    kind: AlertKind
    items: tuple[AlertItem, ...] = ()  # the servers (crash and backup alerts)
    disk: LowDisk | None = None

    @property
    def dismissible(self) -> bool:
        """The others go away when they are solved."""
        return bool(self.items)


@dataclass(frozen=True)
class ServerFacts:
    """What the alerts need to know about a server."""

    server_id: str
    name: str
    last_run: Activity | None = None  # its last started or crashed event
    first_started: float | None = None
    last_started: float | None = None
    last_backup: float | None = None

    @property
    def crashed_at(self) -> float | None:
        """When it crashed, ``None`` if it was started again after the crash."""
        if self.last_run is None or self.last_run.kind is not ActivityKind.SERVER_CRASHED:
            return None
        return self.last_run.ts


def _last_backup(server: MinecraftServer) -> float | None:
    backups = sm.list_backups(server)
    return backups[0].created_at.timestamp() if backups else None


def server_facts(servers: Iterable[MinecraftServer],
                 run_events: dict[str, Activity]) -> list[ServerFacts]:
    """Blocking (it opens the backups)."""
    facts = []
    for server in servers:
        times = sm.use_times(server)
        facts.append(ServerFacts(
            server.id, server.name, run_events.get(server.id), times.first, times.last,
            _cached(f"backup:{server.id}", lambda s=server: _last_backup(s))))
    return facts


def _crash(fact: ServerFacts, now: float) -> AlertItem | None:
    at = fact.crashed_at
    if at is None or fact.last_run is None or now - at > CRASH_ALERT_DAYS * DAY:
        return None
    return AlertItem(fact.server_id, fact.name, f"crash:{fact.server_id}:{fact.last_run.id}", at)


def _old_backup(fact: ServerFacts, now: float, days: int) -> AlertItem | None:
    """Only a server used after its last backup has something to lose."""
    if days <= 0 or fact.last_started is None or fact.first_started is None:
        return None
    if fact.last_backup is None:
        unprotected_since = fact.first_started
    elif fact.last_started > fact.last_backup:
        unprotected_since = fact.last_backup
    else:
        return None
    if now - unprotected_since < days * DAY:
        return None
    last = "never" if fact.last_backup is None else int(fact.last_backup)
    return AlertItem(fact.server_id, fact.name, f"backup:{fact.server_id}:{last}",
                     fact.last_backup)


def build_alerts(facts: Iterable[ServerFacts], *, now: float, reminder_days: int,
                 low: Iterable[LowDisk] = (), update_available: bool = False,
                 dismissed: Collection[str] = ()) -> list[Alert]:
    """The alerts to show, most urgent first: one for all the crashes, one for all the backups."""
    facts = list(facts)

    def shown(items: Iterable[AlertItem | None]) -> tuple[AlertItem, ...]:
        return tuple(i for i in items if i is not None and i.key not in dismissed)

    crashes = shown(_crash(fact, now) for fact in facts)
    backups = shown(_old_backup(fact, now, reminder_days) for fact in facts)
    alerts = []
    if crashes:
        alerts.append(Alert(AlertKind.CRASH, crashes))
    alerts.extend(Alert(AlertKind.LOW_DISK, disk=disk) for disk in low)
    if backups:
        alerts.append(Alert(AlertKind.BACKUP, backups))
    if update_available:
        alerts.append(Alert(AlertKind.UPDATE))
    return alerts
