"""
Ports opened on the router (UPnP), only while their server runs.

**The rule: a port is never left open without its server running.** Nothing here
trusts a single step to succeed; each layer covers the failure of the others:

1. *Desired state, not commands.* One worker per server compares what should be
   (server running and switch on) with what is, and runs one step at a time: a late
   "open" can't win over a "close". The check is repeated right before the request
   that opens the port, and an interrupted open is always closed.
2. *The process is checked, not only its state*: every :data:`GUARD_INTERVAL` the
   worker looks at the real process, in case a state change never arrives.
3. *A close counts only once verified*: the worker asks the router whether the port
   is really closed and tries again until it is, for as long as the app runs.
4. *Written down first*: the mapping is saved on disk **before** the router is asked
   to open it, so what a crash leaves behind is closed at the next start.
5. *It expires by itself*: every mapping has a short lease (:data:`LEASE`), renewed
   while the server runs. App killed, PC off, network gone: the router closes it on
   its own. The lease is read back, and **a router that only does permanent mappings
   is refused**: nobody could close the port after a power loss.

Only mappings made by MCSC are ever closed or replaced. Addresses are never logged.

**The external port may differ from the server's.** Some providers share one public
address between customers and give each a slice of the ports (e.g. Iliad: a quarter):
the router refuses the others, with the same error as a port already taken. So when
the server's own port is refused other ones are tried, spread over the whole range
(:func:`external_candidates`), all forwarded to the running server.

Everything runs in the asyncio bridge loop, except :func:`status` and
:func:`is_any_open` (any thread). Listeners are called in the loop.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Any, TypeVar

import psutil

from mcsc import MinecraftServer, ServerState

from mcsc_gui.config import settings as mcssettings
from mcsc_gui.core import external_access, upnp
from mcsc_gui.core.os_utils import local_ip_address
from mcsc_gui.core.ports import MAX_PORT, Endpoint, server_endpoint
from mcsc_gui.core.upnp import Gateway, GatewayError, Mapping

logger = logging.getLogger(__name__)

T = TypeVar("T")

# Seconds. The lease is the longest a port can stay open if the app is killed: short,
# with room for a failed renewal before it expires
LEASE = 300
RENEW_INTERVAL = 120.0
RENEW_RETRY = 15.0
EXPIRY_MARGIN = 30.0
GUARD_INTERVAL = 5.0  # between two checks of the server process
OPEN_RETRY = 60.0  # before trying again to open (router rebooting, network not ready)
REFUSED_RETRY = 600.0  # the router refused every port: no point in insisting
CLOSE_RETRY = (1.0, 2.0, 5.0, 10.0, 30.0)  # the last one repeats
CLOSE_WARNING_AFTER = 3  # failed attempts before the user is told
CLEANUP_RETRY = (0.0, 10.0, 30.0, 60.0, 300.0, 600.0)  # the last one repeats

DESCRIPTION_PREFIX = "MCSC "


class MappingState(StrEnum):
    OFF = "off"
    OPENING = "opening"
    OPEN = "open"
    CLOSING = "closing"
    LOCAL_ONLY = "local_only"  # server-ip=127.0.0.1
    NO_ROUTER = "no_router"
    CONFLICT = "conflict"  # another device or program took the port while it was open
    REFUSED = "refused"  # the router refused every port tried
    CGNAT = "cgnat"  # the router has no public address
    NO_LEASE = "no_lease"  # only permanent mappings: refused
    FAILED = "failed"
    CLOSE_FAILED = "close_failed"  # not confirmed closed yet, still trying


@dataclass(frozen=True)
class MappingStatus:
    state: MappingState
    port: int | None = None
    """The external port once chosen (the one friends use), the server's until then."""


OFF = MappingStatus(MappingState.OFF)


# ---------------------------------------------------------------- journal


@dataclass(frozen=True)
class Record:
    """A port that is, or may be, open on a router."""

    server_id: str
    router: str
    location: str
    port: int
    """The external port."""
    internal_ip: str
    internal_port: int
    description: str
    seen_description: str | None = None
    """The description as the router reports it (some change it)."""
    expires_at: float | None = None
    """``time.time()`` after which the router has surely closed it, ``None`` if unknown."""

    @property
    def key(self) -> str:
        return f"{self.router}|{self.port}"

    @property
    def expired(self) -> bool:
        return self.expires_at is not None and time.time() > self.expires_at

    def owns(self, mapping: Mapping) -> bool:
        """True if ``mapping`` is this one (routers may cut or drop the description)."""
        return mapping.internal_ip == self.internal_ip and (
            mapping.description == self.seen_description
            or self.description.startswith(mapping.description))


class Journal:
    """The records on disk, written before a port is opened and removed once it's closed."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._records: dict[str, Record] | None = None

    def _load(self) -> dict[str, Record]:
        if self._records is None:
            self._records = {}
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                for item in data:
                    record = Record(**item)
                    self._records[record.key] = record
            except FileNotFoundError:
                pass
            except (OSError, ValueError, TypeError) as e:
                logger.warning(f"Can't read the port mappings journal: {type(e).__name__}")
        return self._records

    def _save(self, records: dict[str, Record]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as file:
            json.dump([asdict(r) for r in records.values()], file, indent=4)
            file.flush()
            os.fsync(file.fileno())  # it has to survive a power loss
        os.replace(tmp, self.path)

    def records(self) -> list[Record]:
        with self._lock:
            return list(self._load().values())

    def get(self, key: str) -> Record | None:
        with self._lock:
            return self._load().get(key)

    def put(self, record: Record) -> None:
        """Save ``record``. Raises ``OSError``: without it the port must not be opened."""
        with self._lock:
            records = {**self._load(), record.key: record}
            self._save(records)
            self._records = records

    def remove(self, record: Record) -> None:
        with self._lock:
            records = dict(self._load())
            if records.pop(record.key, None) is None:
                return
            self._records = records
            try:
                self._save(records)
            except OSError as e:  # harmless: checked again at the next start
                logger.warning(f"Can't update the port mappings journal: {type(e).__name__}")


# ------------------------------------------- dependencies (replaced by the tests)

GatewayFinder = Callable[..., Awaitable[Gateway | None]]

_journal = Journal(mcssettings.PORT_MAPPINGS_PATH)
_find_gateway: GatewayFinder = upnp.find_gateway
_local_ip: Callable[[], str | None] = local_ip_address
_public_ip: Callable[..., Awaitable[str]] = external_access.public_ip


def is_serving(server: MinecraftServer) -> bool:
    """True while the server is running for real: its state says so and its process exists."""
    if server.state is not ServerState.RUNNING:
        return False
    pid = server.pid
    return pid is None or psutil.pid_exists(pid)


# ----------------------------------------------------------------- closing


async def _remove(record: Record, gateway: Gateway | None, *, trusted: bool) -> bool:
    """Close the port of ``record``. True only if the router confirms it's closed (or
    it now belongs to someone else, or its lease is over). Never raises.

    ``trusted``: opened in this session on a port checked to be free, so the same
    address is enough to recognise it, whatever the router did to the description.
    """
    def ours(mapping: Mapping) -> bool:
        return record.owns(mapping) or (trusted and mapping.internal_ip == record.internal_ip)

    try:
        if gateway is None:
            local_ip = await asyncio.to_thread(_local_ip) or record.internal_ip
            gateway = await _find_gateway(local_ip, location=record.location,
                                          gateway_id=record.router)
        if gateway is None:
            logger.warning(f"Can't close port {record.port}: the router doesn't answer")
            return record.expired
        mapping = await gateway.get(record.port)
        if mapping is None or not ours(mapping):
            return True
        await gateway.delete(record.port)
        mapping = await gateway.get(record.port)
        if mapping is None or not ours(mapping):
            return True
        logger.warning(f"The router says port {record.port} is closed but it's still open")
    except GatewayError as e:
        logger.warning(f"Can't close port {record.port}: {e}")
    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.error(f"Can't close port {record.port}: {type(e).__name__}")
    return record.expired


# ------------------------------------------------------------------ worker


def external_candidates(port: int, preferred: int | None = None) -> list[int]:
    """External ports to try for a server on ``port``, best first.

    The one used before (friends already have it), the server's own, then one in each
    sixteenth of the range: whatever slice the provider gives, some fall in it.
    Quarters first, the most common slice. Always the same for the same server.
    """
    step = 4096
    base = port % step
    blocks = sorted(range(16), key=lambda block: (block % 4 != (port // step) % 4, block))
    ports = [preferred, port]
    for shift in (0, 1):  # a second round in case the first ones are taken
        for block in blocks:
            candidate = block * step + (base + shift) % step
            ports.append(candidate + 1024 if candidate < 1024 else candidate)
    return list(dict.fromkeys(p for p in ports if p is not None and 0 < p <= MAX_PORT))


class _Interrupted(Exception):
    """The port isn't wanted anymore, nothing was asked to the router yet."""


class _Worker:
    """Keeps the port of one server as it should be. Lives in the bridge loop."""

    def __init__(self, server: MinecraftServer, alive: Callable[[MinecraftServer], bool]) -> None:
        self.server = server
        self.endpoint: Endpoint | None = None
        self.preferred: int | None = None  # external port used the last time
        self.record: Record | None = None  # set = the port is, or may be, open
        self.claim: str | None = None  # external port being tried: not for other servers
        self.wanted = False
        self.task: asyncio.Task | None = None
        self._alive = alive
        self._gateway: Gateway | None = None
        self._must_close = False  # opened but not usable: close it, then maybe try again
        self._open_at = 0.0  # time.time() of the next open or renewal
        self._open_until = 0.0  # time.time() the last confirmed lease ends
        self._close_failures = 0
        self._last_state = MappingState.OFF  # outcome of the last attempt to open
        self._wake = asyncio.Event()
        self._unwanted = asyncio.Event()

    # Requests only change what is wanted and wake the worker: they never wait.

    def want(self, endpoint: Endpoint | None, preferred: int | None) -> None:
        self.wanted = True
        self.endpoint = endpoint
        self.preferred = preferred
        self._open_at = 0.0
        self._unwanted.clear()
        self._wake.set()

    def unwant(self) -> None:
        self.wanted = False
        self._unwanted.set()
        self._wake.set()

    def should_be_open(self) -> bool:
        return self.wanted and self._alive(self.server)

    async def run(self) -> None:
        while True:
            self._wake.clear()
            try:
                delay = await self._step()
            except Exception:  # pylint: disable=broad-exception-caught
                # Whatever happens the worker must not die with a port open
                logger.exception(f"Port mapping of server {self.server.id}: unexpected error")
                self._must_close = self.record is not None
                delay = CLOSE_RETRY[0]
            if delay is None:
                return  # already unregistered, in the same step that found nothing to do
            try:
                await asyncio.wait_for(self._wake.wait(), delay)
            except TimeoutError:
                pass

    async def _step(self) -> float | None:
        """Bring the port one step closer to what it should be; seconds to the next look."""
        should_be_open = self.should_be_open()
        record = self.record
        if record is not None:
            changed = self.endpoint is not None and self.endpoint.port != record.internal_port
            if not should_be_open or self._must_close or changed:
                return await self._close(record)
        if should_be_open:
            if time.time() >= self._open_at:
                await self._open()
                if not self.should_be_open() or self._must_close:
                    return 0
            return max(0.0, min(GUARD_INTERVAL, self._open_at - time.time()))
        if self.wanted:
            return GUARD_INTERVAL  # the process is gone, the state will follow
        _unregister(self)
        return None

    async def _interruptible(self, work: Awaitable[T]) -> T:
        """``work``, abandoned as soon as the port isn't wanted anymore."""
        task = asyncio.ensure_future(work)
        unwanted = asyncio.ensure_future(self._unwanted.wait())
        try:
            await asyncio.wait({task, unwanted}, return_when=asyncio.FIRST_COMPLETED)
            if self._unwanted.is_set():
                raise _Interrupted
            return task.result()
        finally:
            unwanted.cancel()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, unwanted, return_exceptions=True)

    # ---------------------------------------------------------------- close

    async def _close(self, record: Record) -> float:
        if not self.wanted and self._close_failures < CLOSE_WARNING_AFTER:
            self._publish(MappingState.CLOSING, record.port)
        if await _remove(record, self._gateway, trusted=True):
            logger.info(f"Port {record.port} of server {self.server.id} closed on the router")
            await asyncio.to_thread(_journal.remove, record)
            self.record = None
            self._must_close = False
            if self.wanted and self._close_failures >= CLOSE_WARNING_AFTER:
                self._publish(self._last_state, record.port)  # no longer "not closed yet"
            self._close_failures = 0
            return 0
        self._gateway = None  # it may have a new address: look for it again
        self._close_failures += 1
        if self._close_failures >= CLOSE_WARNING_AFTER:
            self._publish(MappingState.CLOSE_FAILED, record.port)
        return CLOSE_RETRY[min(self._close_failures, len(CLOSE_RETRY)) - 1]

    # ----------------------------------------------------------------- open

    async def _open(self) -> None:
        """Open the port, or renew its lease."""
        self._open_at = time.time() + OPEN_RETRY
        if self.record is None:
            self._publish(MappingState.OPENING, self.endpoint.port if self.endpoint else None)
        try:
            state = await self._try_open()
        except _Interrupted:
            return
        except GatewayError as e:
            logger.warning(f"Can't open the port of server {self.server.id}: {e}")
            state = MappingState.FAILED
        port = self.endpoint.port if self.endpoint else None
        if self.record is not None:
            port = self.record.port
        if state is not MappingState.OPEN and state is not self._last_state:
            logger.warning(f"Port of server {self.server.id} not open on the router: {state}")

        if state is MappingState.OPEN:
            if status(self.server.id).state is not MappingState.OPEN:
                logger.info(f"Port {port} of server {self.server.id} opened on the router")
            self._open_at = time.time() + RENEW_INTERVAL
        elif self.record is not None and not self._must_close:
            # A renewal failed: the port is still open until the lease ends
            if state in (MappingState.FAILED, MappingState.NO_ROUTER) \
                    and time.time() < self._open_until:
                self._gateway = None
                self._open_at = time.time() + RENEW_RETRY
                return
            self._must_close = True
        elif state is MappingState.NO_LEASE:
            self._open_at = float("inf")  # trying again would open it again
        elif state is MappingState.CONFLICT:
            self._open_at = time.time() + RENEW_RETRY  # on another port
        elif state is MappingState.REFUSED:
            self._open_at = time.time() + REFUSED_RETRY
        if state is not MappingState.OPEN:
            self._gateway = None
        self._last_state = state
        self._publish(state, port)

    async def _try_open(self) -> MappingState:
        if self.endpoint is None:
            self.endpoint = await asyncio.to_thread(server_endpoint, self.server)
        endpoint = self.endpoint
        if endpoint.local_only:
            return MappingState.LOCAL_ONLY
        internal_ip = endpoint.host or await asyncio.to_thread(_local_ip)
        if internal_ip is None:
            return MappingState.NO_ROUTER
        try:
            ipaddress.IPv4Address(internal_ip)
        except ValueError:
            return MappingState.FAILED  # IPv6 or a host name in server-ip
        if self.record is not None and self.record.internal_ip != internal_ip:
            # This PC moved to another network (or address): the old router is left to the
            # cleanup, that doesn't hold this one back
            self.record = None
            self._gateway = None
            start_cleanup()
        renewing = self.record is not None

        if self._gateway is None:
            self._gateway = await self._interruptible(_find_gateway(internal_ip))
        gateway = self._gateway
        if gateway is None:
            return MappingState.NO_ROUTER
        external_ip = await self._interruptible(gateway.external_ip())
        if not external_ip or external_ip == "0.0.0.0":
            return MappingState.FAILED  # the router is offline
        if not upnp.is_public(external_ip) or (
                not renewing and not await self._interruptible(_same_address(external_ip))):
            return MappingState.CGNAT

        if gateway.id in _no_lease_routers:
            return MappingState.NO_LEASE

        if renewing:
            return await self._open_external(gateway, self.record.port, internal_ip)
        for port in external_candidates(endpoint.port, self.preferred):
            state = await self._open_external(gateway, port, internal_ip)
            if state is not MappingState.CONFLICT:
                return state
        return MappingState.REFUSED

    async def _open_external(self, gateway: Gateway, port: int, internal_ip: str) -> MappingState:
        """Open (or renew) one external port. ``CONFLICT``: not this one, it's surely closed
        or someone else's, another can be tried."""
        key = f"{gateway.id}|{port}"
        with _lock:
            others = [w for w in _workers.values() if w is not self]
        if any(key == w.claim or (w.record is not None and key == w.record.key) for w in others):
            return MappingState.CONFLICT  # another server of ours
        self.claim = key
        try:
            return await self._open_claimed(gateway, port, internal_ip)
        finally:
            self.claim = None

    async def _open_claimed(self, gateway: Gateway, port: int, internal_ip: str) -> MappingState:
        renewing = self.record is not None
        existing = await self._interruptible(gateway.get(port))
        if existing is not None and not self._can_replace(gateway, port, existing, internal_ip):
            if renewing:
                await asyncio.to_thread(_journal.remove, self.record)
                self.record = None
            return MappingState.CONFLICT
        if existing is not None and not renewing:
            await self._interruptible(gateway.delete(port))  # left by an earlier run

        record = Record(self.server.id, gateway.id, gateway.location, port, internal_ip,
                        self.endpoint.port, f"{DESCRIPTION_PREFIX}{self.server.id[:8]}")
        if renewing and self.record.expires_at is not None:
            record = replace(record, seen_description=self.record.seen_description,
                             expires_at=time.time() + LEASE + EXPIRY_MARGIN)
        try:
            await asyncio.to_thread(_journal.put, record)
        except OSError as e:
            logger.error(f"Can't write the port mappings journal: {type(e).__name__}")
            return MappingState.FAILED

        # Last look, with nothing awaited between it and the request
        if not self.should_be_open():
            if not renewing:
                await asyncio.to_thread(_journal.remove, record)
            raise _Interrupted
        self.record = record
        state = await self._add(gateway, record, renewing)
        if state is not MappingState.CONFLICT or renewing:
            return state
        # Refused: make sure nothing was opened before trying another port
        if not await _remove(record, gateway, trusted=True):
            return MappingState.FAILED  # _must_close is set: the worker insists
        await asyncio.to_thread(_journal.remove, record)
        self.record = None
        self._must_close = False
        return state

    async def _add(self, gateway: Gateway, record: Record, renewing: bool) -> MappingState:
        """Ask the router and check what it really did. From here on the port may be open:
        every way out either confirms it or leaves :attr:`record` to be closed."""
        port = record.port
        if not renewing:
            self._must_close = True  # until confirmed
        try:
            try:
                await gateway.add(port, record.internal_ip, record.internal_port,
                                  record.description, LEASE)
            except GatewayError as e:
                if not (renewing and e.code == upnp.CONFLICT):
                    raise
                # This router doesn't renew: replace the mapping
                await gateway.delete(port)
                if not self.should_be_open():
                    raise _Interrupted from None
                await gateway.add(port, record.internal_ip, record.internal_port,
                                  record.description, LEASE)
        except GatewayError as e:
            # Even when refused the port is checked to be closed (see _must_close)
            if e.code == upnp.ONLY_PERMANENT_LEASES:
                _no_lease_routers.add(gateway.id)
                self._must_close = True
                return MappingState.NO_LEASE
            if e.code is None or renewing:
                raise
            # Not only 718: routers use different codes for a port they don't allow
            logger.info(f"The router refused external port {port} (error {e.code})")
            if e.code == upnp.SAME_PORT_REQUIRED:
                return MappingState.REFUSED
            return MappingState.CONFLICT

        mapping = await gateway.get(port)
        if mapping is None:
            return MappingState.FAILED
        if mapping.internal_ip != record.internal_ip:
            self._must_close = True  # _remove leaves it alone: it's not ours
            return MappingState.CONFLICT
        if not 0 < mapping.lease <= LEASE:  # 0 = permanent, or longer than asked
            logger.warning("The router doesn't respect the expiry of the port: closing it")
            _no_lease_routers.add(gateway.id)
            self._must_close = True
            return MappingState.NO_LEASE
        self._open_until = time.time() + mapping.lease
        record = replace(record, seen_description=mapping.description,
                         expires_at=time.time() + mapping.lease + EXPIRY_MARGIN)
        self.record = record
        try:
            await asyncio.to_thread(_journal.put, record)
        except OSError:
            pass  # the first write is there, without the expiry
        self._must_close = False
        return MappingState.OPEN

    def _can_replace(self, gateway: Gateway, port: int, existing: Mapping,
                     internal_ip: str) -> bool:
        """True if the mapping found on the port was made by MCSC on this PC."""
        if self.record is not None and self.record.owns(existing):
            return True
        if existing.internal_ip == internal_ip \
                and existing.description.startswith(DESCRIPTION_PREFIX):
            return True
        left = _journal.get(f"{gateway.id}|{port}")
        return left is not None and left.owns(existing)

    def _publish(self, state: MappingState, port: int | None) -> None:
        _publish(self.server.id, MappingStatus(state, port))


async def _same_address(external_ip: str) -> bool:
    """False if the router's address isn't the public one (shared by the provider, VPN...).

    If the public address can't be read the router is trusted.
    """
    try:
        if await _public_ip() == external_ip:
            return True
        return await _public_ip(refresh=True) == external_ip  # it may have just changed
    except external_access.PublicIpError:
        return True


# ---------------------------------------------------------------- registry

_lock = threading.Lock()
_workers: dict[str, _Worker] = {}
_statuses: dict[str, MappingStatus] = {}
Listener = Callable[[str, MappingStatus], Any]
_listeners: list[Listener] = []
# Routers found to only do permanent mappings: not asked again in this session
_no_lease_routers: set[str] = set()
_cleanup_task: asyncio.Task | None = None


def add_listener(listener: Listener) -> None:
    """Call ``listener(server_id, status)`` when the port of a server changes (bridge loop)."""
    with _lock:
        _listeners.append(listener)


def remove_listener(listener: Listener) -> None:
    with _lock:
        while listener in _listeners:
            _listeners.remove(listener)


def _publish(server_id: str, new: MappingStatus) -> None:
    with _lock:
        if _statuses.get(server_id, OFF) == new:
            return
        if new == OFF:
            _statuses.pop(server_id, None)
        else:
            _statuses[server_id] = new
        listeners = list(_listeners)
    for listener in listeners:
        try:
            listener(server_id, new)
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception(f"Port mapping listener {listener!r} failed")


def status(server_id: str) -> MappingStatus:
    """The port of a server on the router. Thread-safe."""
    with _lock:
        return _statuses.get(server_id, OFF)


def is_any_open() -> bool:
    """True while a port is open, or isn't confirmed closed yet. Thread-safe."""
    with _lock:
        return any(worker.record is not None for worker in _workers.values())


def _unregister(worker: _Worker) -> None:
    with _lock:
        if _workers.get(worker.server.id) is worker:
            del _workers[worker.server.id]
    _publish(worker.server.id, OFF)


def request_open(server: MinecraftServer, endpoint: Endpoint | None = None, *,
                 preferred: int | None = None,
                 alive: Callable[[MinecraftServer], bool] = is_serving) -> None:
    """Keep the port of a running server open until :func:`request_close`. Returns at once.

    ``endpoint`` is where the server listens in this run (read from its
    ``server.properties`` if missing), ``preferred`` the external port to try first.
    """
    with _lock:
        worker = _workers.get(server.id)
        if worker is None:
            worker = _workers[server.id] = _Worker(server, alive)
    worker.want(endpoint, preferred)
    if worker.task is None:
        worker.task = asyncio.ensure_future(worker.run())


def request_close(server_id: str) -> None:
    """Close the port of a server (nothing to do if it isn't open). Returns at once."""
    with _lock:
        worker = _workers.get(server_id)
    if worker is not None:
        worker.unwant()


async def close_all(timeout: float = mcssettings.PORT_CLOSE_TIMEOUT) -> bool:
    """Close every port and wait for the router, at most ``timeout`` seconds.

    False if some port isn't confirmed closed: the workers go on trying, and the
    lease closes it if the app quits.
    """
    with _lock:
        workers = list(_workers.values())
    for worker in workers:
        worker.unwant()
    tasks = [w.task for w in workers if w.task is not None]
    if not tasks:
        return True
    _done, pending = await asyncio.wait(tasks, timeout=timeout)
    if pending:
        logger.warning(f"{len(pending)} ports not confirmed closed after {timeout}s: "
                       f"the router closes them within {LEASE}s")
    return not pending


# ---------------------------------------------------------------- leftovers


async def cleanup_once() -> bool:
    """Close what earlier runs left open. True if something is still to be closed."""
    remaining = False
    for record in await asyncio.to_thread(_journal.records):
        in_use = _in_use(record)
        if in_use is not None:
            remaining |= not in_use
            continue
        if await _remove(record, None, trusted=False):
            if _in_use(record) is None:
                await asyncio.to_thread(_journal.remove, record)
            logger.info(f"Port {record.port} left open by an earlier run is closed")
        else:
            remaining = True
    return remaining


def _in_use(record: Record) -> bool | None:
    """``None`` if nobody uses the port of ``record``; True if it's the open port of a
    running server, False if a server is trying to open it (and replaces it itself)."""
    with _lock:
        workers = list(_workers.values())
    if any(w.record is not None and w.record.key == record.key for w in workers):
        return True
    if any(w.claim == record.key for w in workers):
        return False
    return None


async def cleanup_leftovers() -> None:
    """Run :func:`cleanup_once` until nothing is left. Never contacts the router if there's
    nothing to close."""
    attempt = 0
    while True:
        await asyncio.sleep(CLEANUP_RETRY[min(attempt, len(CLEANUP_RETRY) - 1)])
        attempt += 1
        try:
            if not await cleanup_once():
                return
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception("Can't close the ports left open")


def reset() -> None:
    """Forget every server (tests)."""
    global _cleanup_task  # pylint: disable=global-statement
    with _lock:
        _workers.clear()
        _statuses.clear()
    _no_lease_routers.clear()
    _cleanup_task = None


def start_cleanup() -> None:
    """:func:`cleanup_leftovers` in the background (bridge loop), one at a time."""
    global _cleanup_task  # pylint: disable=global-statement
    if _cleanup_task is None or _cleanup_task.done():
        _cleanup_task = asyncio.ensure_future(cleanup_leftovers())
