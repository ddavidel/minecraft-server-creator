"""
Game port of the servers: where a server listens and which ports are free.

``server.properties`` (``server-port``, ``server-ip``) is what Minecraft really
uses; the registry values are only a fallback for a server that never started.
Every reader of the port (connection address, player tracking, port mapping,
clone) goes through :func:`server_endpoint`.

Every Minecraft server defaults to 25565, so two of them can't run together
until one moves: :func:`next_free_port` finds where to. The policy (when a
server moves) is in :mod:`mcsc_gui.core.server_manager`.
"""

from __future__ import annotations

import errno
import ipaddress
import logging
import socket
import sys
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

import psutil

from mcsc import MinecraftServer

logger = logging.getLogger(__name__)

DEFAULT_PORT = 25565
# Default rcon.port: never given to a server as its game port
RCON_PORT = 25575
MAX_PORT = 65535

# "Every interface" in server-ip or in the registry ("default" is the legacy value)
_ANY_HOSTS = ("", "0.0.0.0", "::", "default")


@dataclass(frozen=True)
class Endpoint:
    """Where a server listens."""

    host: str | None  # server-ip, None = all interfaces
    port: int  # server-port

    @property
    def local_only(self) -> bool:
        """True if only this PC can connect (``server-ip=127.0.0.1``)."""
        if self.host is None:
            return False
        if self.host.lower() == "localhost":
            return True
        try:
            return ipaddress.ip_address(self.host).is_loopback
        except ValueError:
            return False


def parse_port(value: Any, default: int = DEFAULT_PORT) -> int:
    try:
        port = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return port if 0 < port <= MAX_PORT else default


def server_port(properties: dict[str, str]) -> int:
    """The game port in ``server.properties`` (25565 when missing, like Minecraft)."""
    return parse_port(properties.get("server-port", DEFAULT_PORT))


def endpoint_from(server: MinecraftServer, properties: dict[str, str]) -> Endpoint:
    """:func:`server_endpoint` for properties already read."""
    port = server_port(properties) if properties else parse_port(server.config.port)
    host = (properties.get("server-ip") or "").strip() or (server.config.address or "").strip()
    return Endpoint(None if host.lower() in _ANY_HOSTS else host, port)


def read_properties(server: MinecraftServer) -> dict[str, str]:
    """``server.properties``, ``{}`` if missing or unreadable. Blocking, never raises."""
    try:
        return dict(server.read_properties())
    except (OSError, ValueError) as e:
        logger.warning(f"Can't read server.properties of server {server.id}: {e}")
        return {}


def server_endpoint(server: MinecraftServer) -> Endpoint:
    """Where the server listens (or will, at the next start). Blocking, never raises."""
    return endpoint_from(server, read_properties(server))


# ------------------------------------------------------------- free ports


def _has_listener(host: str | None, port: int) -> bool:
    """True if a program already listens on an address overlapping ``host:port``."""
    try:
        connections = psutil.net_connections("tcp")
    except (psutil.Error, OSError):
        return False  # not allowed here (macOS): the bind test is enough
    return any(
        c.status == psutil.CONN_LISTEN and c.laddr and c.laddr.port == port
        and (host is None or c.laddr.ip in (host, "0.0.0.0", "::"))
        for c in connections
    )


def _can_bind(host: str | None, port: int) -> bool:
    """False only if the port is taken: any other problem is left to Minecraft to report."""
    if host is None:
        # Like Java: one socket for both IPv4 and IPv6
        family = socket.AF_INET6 if socket.has_dualstack_ipv6() else socket.AF_INET
        address = "::" if family == socket.AF_INET6 else "0.0.0.0"
    else:
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        address = host
    try:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            if sys.platform == "win32":
                # Without it Windows lets two programs share a port
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                # A server stopped a moment ago leaves connections in TIME_WAIT
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if host is None and family == socket.AF_INET6:
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            sock.bind((address, port))
    except OSError as e:
        # EACCES: held exclusively by another program, or reserved by Windows
        return e.errno not in (errno.EADDRINUSE, errno.EACCES,
                               getattr(errno, "WSAEADDRINUSE", errno.EADDRINUSE),
                               getattr(errno, "WSAEACCES", errno.EACCES))
    return True


def is_port_free(port: int, host: str | None = None) -> bool:
    """True if a server could listen on ``port`` now. Only binds: never listens."""
    return not _has_listener(host, port) and _can_bind(host, port)


def next_free_port(start: int = DEFAULT_PORT, *, taken: Collection[int] = (),
                   host: str | None = None) -> int | None:
    """First port from ``start`` up that isn't ``taken`` nor in use, ``None`` if there's none."""
    for port in range(max(1, start), MAX_PORT + 1):
        if port != RCON_PORT and port not in taken and is_port_free(port, host):
            return port
    return None
