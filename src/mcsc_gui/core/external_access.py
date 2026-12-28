"""
Can friends join from the internet? Public address and reachability check.

Both ask a third party (:data:`~mcsc_gui.config.settings.PUBLIC_IP_API`,
:data:`~mcsc_gui.config.settings.REACHABILITY_API`), so the address is looked up
only for a server open to the internet (or when the user asks) and the check runs only
when the user asks for it. Connecting from this PC to its own public address proves
nothing: many routers don't support it (NAT loopback).

Addresses are never logged, nor put in the messages of the errors raised.
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import ipaddress
import logging
import threading
import time
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import requests

from mcsc_gui.config import settings as mcssettings

logger = logging.getLogger(__name__)

PUBLIC_IP_TIMEOUT = 5.0
PUBLIC_IP_TTL = 600.0  # seconds the public address is reused
CHECK_TIMEOUT = 9.0  # the whole check has to answer within 10 seconds
MIN_CHECK_INTERVAL = 5.0
CACHE_HEADER = "X-Cache-Time-Remaining"


class Reachability(StrEnum):
    REACHABLE = "reachable"
    UNREACHABLE = "unreachable"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class CheckResult:
    state: Reachability
    checked_at: float
    """``time.time()`` of the answer."""
    retry_after: float = MIN_CHECK_INTERVAL
    """Seconds before another check can give a different answer (the service caches it)."""


class PublicIpError(Exception):
    """The public address can't be read (offline, service down, unexpected answer)."""


_lock = threading.Lock()
_public_ip: str | None = None
_public_ip_at = 0.0
_checks: dict[str, CheckResult] = {}
_next_check: dict[str, float] = {}  # time.monotonic() the service can answer something new


def request_headers() -> dict[str, str]:
    """Identify the app (never the user) to the services it asks."""
    try:
        version = importlib.metadata.version(mcssettings.PACKAGE_NAME)
    except importlib.metadata.PackageNotFoundError:
        version = "dev"
    return {"User-Agent": f"{mcssettings.PACKAGE_NAME}/{version}"}


# ------------------------------------------------------------- public address


def _fetch_public_ip() -> str:
    try:
        response = requests.get(mcssettings.PUBLIC_IP_API, headers=request_headers(),
                                timeout=PUBLIC_IP_TIMEOUT)
    except requests.RequestException as e:
        raise PublicIpError(type(e).__name__) from None
    if not response.ok:
        raise PublicIpError(f"HTTP {response.status_code}")
    try:
        address = ipaddress.IPv4Address(response.text.strip())
    except ValueError:
        raise PublicIpError("not an IPv4 address") from None
    if not address.is_global:
        raise PublicIpError("not a public address")
    return str(address)


async def public_ip(*, refresh: bool = False) -> str:
    """The public IPv4 address, reused for :data:`PUBLIC_IP_TTL`. Raises :class:`PublicIpError`."""
    global _public_ip, _public_ip_at  # pylint: disable=global-statement
    with _lock:
        if not refresh and _public_ip and time.monotonic() - _public_ip_at < PUBLIC_IP_TTL:
            return _public_ip
    address = await asyncio.to_thread(_fetch_public_ip)
    with _lock:
        _public_ip, _public_ip_at = address, time.monotonic()
    return address


def known_public_ip() -> str | None:
    """Public address already looked up in this session, ``None`` if it never was."""
    with _lock:
        return _public_ip


# --------------------------------------------------------------- reachability


def _retry_after(response: requests.Response) -> float:
    try:
        remaining = float(response.headers.get(CACHE_HEADER, 0))
    except ValueError:
        remaining = 0.0
    return min(max(MIN_CHECK_INTERVAL, remaining), 600.0)


def _check(host: str, port: int) -> CheckResult:
    def result(state: Reachability, retry_after: float = MIN_CHECK_INTERVAL) -> CheckResult:
        return CheckResult(state, time.time(), retry_after)

    try:
        response = requests.get(f"{mcssettings.REACHABILITY_API}/{host}:{port}",
                                params={"query": "false"}, headers=request_headers(),
                                timeout=CHECK_TIMEOUT)
    except requests.RequestException as e:
        logger.warning(f"Reachability check failed: {type(e).__name__}")
        return result(Reachability.UNKNOWN)
    if not response.ok:
        logger.warning(f"Reachability check failed: HTTP {response.status_code}")
        return result(Reachability.UNKNOWN, _retry_after(response))
    try:
        data: Any = response.json()
    except ValueError:
        data = None
    online = data.get("online") if isinstance(data, dict) else None
    if not isinstance(online, bool):
        logger.warning("Reachability check failed: unexpected answer")
        return result(Reachability.UNKNOWN)
    return result(Reachability.REACHABLE if online else Reachability.UNREACHABLE,
                  _retry_after(response))


async def check(host: str, port: int) -> CheckResult:
    """Ask the external service whether a Minecraft server answers at ``host:port``. Never raises.

    ``unknown`` (offline, service down...) is never reported as ``unreachable``.
    """
    try:
        return await asyncio.wait_for(asyncio.to_thread(_check, host, port), CHECK_TIMEOUT + 0.5)
    except TimeoutError:
        return CheckResult(Reachability.UNKNOWN, time.time())


async def check_server(server_id: str, host: str, port: int) -> CheckResult:
    """:func:`check`, remembered for :func:`last_check`."""
    return _remember(server_id, await check(host, port))


def unknown_result(server_id: str) -> CheckResult:
    """The check of a server couldn't even start (no public address)."""
    return _remember(server_id, CheckResult(Reachability.UNKNOWN, time.time()))


def _remember(server_id: str, result: CheckResult) -> CheckResult:
    with _lock:
        _checks[server_id] = result
        _next_check[server_id] = time.monotonic() + result.retry_after
    return result


def last_check(server_id: str) -> CheckResult | None:
    """Latest check of the server's current run."""
    with _lock:
        return _checks.get(server_id)


def check_wait(server_id: str) -> float:
    """Seconds before another check makes sense: until then the service repeats its answer,
    even if the port was opened meanwhile."""
    with _lock:
        return max(0.0, _next_check.get(server_id, 0.0) - time.monotonic())


def forget_check(server_id: str) -> None:
    """The server stopped or its port was opened/closed: the last check is out of date.
    :func:`check_wait` still holds."""
    with _lock:
        _checks.pop(server_id, None)


def reset() -> None:
    """Forget everything (tests)."""
    global _public_ip  # pylint: disable=global-statement
    with _lock:
        _public_ip = None
        _checks.clear()
        _next_check.clear()
