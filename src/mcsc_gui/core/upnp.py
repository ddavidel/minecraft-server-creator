"""
The router, through UPnP (Internet Gateway Device). The only module that knows
``async-upnp-client``: :mod:`mcsc_gui.core.port_mapping` uses the :class:`Gateway`
protocol, faked in its tests.

The SOAP actions are called directly, not through the library's ``IgdDevice``: that
one silently does nothing when the router lacks an action, and can't delete a
mapping without a remote host. Closing a port must never "succeed" that way.

TCP only: the Query port (UDP) exposes the player names and is never opened.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Protocol
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

SEARCH_TIMEOUT = 3  # seconds the router has to answer the search
REQUEST_TIMEOUT = 5  # seconds for each request to the router
PROTOCOL = "TCP"

_IGD = "urn:schemas-upnp-org:device:InternetGatewayDevice:"
_SEARCH_TARGETS = (f"{_IGD}1", f"{_IGD}2")
_WAN_SERVICES = (
    "urn:schemas-upnp-org:service:WANIPConnection:",
    "urn:schemas-upnp-org:service:WANPPPConnection:",
)
_REQUIRED_ACTIONS = ("AddPortMapping", "DeletePortMapping", "GetSpecificPortMappingEntry",
                     "GetExternalIPAddress")

# UPnP error codes
NO_SUCH_ENTRY = (713, 714)
CONFLICT = 718
SAME_PORT_REQUIRED = 724
ONLY_PERMANENT_LEASES = 725


class GatewayError(Exception):
    """A request to the router failed.

    With a ``code`` the router answered and refused; without one it may or may not
    have done what it was asked to (timeout, broken answer).
    """

    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Mapping:
    """A port open on the router."""

    internal_ip: str
    internal_port: int
    description: str
    lease: int
    """Seconds before the router closes it by itself, 0 = never."""


class Gateway(Protocol):
    """A router. Every method raises :class:`GatewayError`."""

    id: str
    location: str

    async def external_ip(self) -> str | None: ...

    async def get(self, port: int) -> Mapping | None:
        """The mapping of an external TCP port, ``None`` if it's closed."""

    async def add(self, port: int, internal_ip: str, internal_port: int, description: str,
                  lease: int) -> None:
        """Open an external port towards ``internal_ip:internal_port``."""

    async def delete(self, port: int) -> None:
        """Close the port (no error if it's already closed)."""


class UpnpGateway:
    """:class:`Gateway` on a WAN connection service of ``async-upnp-client``."""

    def __init__(self, device: Any, service: Any, location: str) -> None:
        self.id: str = device.udn
        self.location = location
        self._service = service

    async def _call(self, name: str, **arguments: Any) -> Any:
        from async_upnp_client.exceptions import (  # pylint: disable=import-outside-toplevel
            UpnpActionError,
        )

        try:
            async with asyncio.timeout(REQUEST_TIMEOUT + 1):
                return await self._service.action(name).async_call(**arguments)
        except UpnpActionError as e:
            raise GatewayError(f"{name}: error {e.error_code}", e.error_code) from None
        except Exception as e:  # pylint: disable=broad-exception-caught
            # The library's messages hold the arguments (addresses): only the type
            raise GatewayError(f"{name}: {type(e).__name__}") from None

    async def external_ip(self) -> str | None:
        answer = await self._call("GetExternalIPAddress")
        return str(answer.get("NewExternalIPAddress") or "").strip() or None

    async def get(self, port: int) -> Mapping | None:
        try:
            answer = await self._call("GetSpecificPortMappingEntry", NewRemoteHost="",
                                      NewExternalPort=port, NewProtocol=PROTOCOL)
        except GatewayError as e:
            if e.code in NO_SUCH_ENTRY:
                return None
            raise
        try:
            return Mapping(
                internal_ip=str(answer["NewInternalClient"]).strip(),
                internal_port=int(answer["NewInternalPort"]),
                description=str(answer.get("NewPortMappingDescription") or ""),
                lease=int(answer.get("NewLeaseDuration") or 0),
            )
        except (KeyError, TypeError, ValueError):
            raise GatewayError("GetSpecificPortMappingEntry: unexpected answer") from None

    async def add(self, port: int, internal_ip: str, internal_port: int, description: str,
                  lease: int) -> None:
        await self._call(
            "AddPortMapping", NewRemoteHost="", NewExternalPort=port, NewProtocol=PROTOCOL,
            NewInternalPort=internal_port, NewInternalClient=internal_ip, NewEnabled=True,
            NewPortMappingDescription=description,
            NewLeaseDuration=int(timedelta(seconds=lease).total_seconds()),
        )

    async def delete(self, port: int) -> None:
        try:
            await self._call("DeletePortMapping", NewRemoteHost="", NewExternalPort=port,
                             NewProtocol=PROTOCOL)
        except GatewayError as e:
            if e.code not in NO_SUCH_ENTRY:
                raise


def _is_local(location: str) -> bool:
    """Only talk to devices of the local network, whatever the search answers say."""
    try:
        return ipaddress.ip_address(urlparse(location).hostname or "").is_private
    except ValueError:
        return False


def is_public(address: str | None) -> bool:
    """True for an address reachable from the internet (not private, not CGNAT 100.64/10)."""
    try:
        return ipaddress.IPv4Address(address or "").is_global
    except ValueError:
        return False


async def connect(location: str) -> UpnpGateway | None:
    """The router whose description is at ``location``, ``None`` if it can't open ports.

    A router may have more than one WAN connection: the one with a public address wins.
    """
    # pylint: disable=import-outside-toplevel
    from async_upnp_client.aiohttp import AiohttpRequester
    from async_upnp_client.client_factory import UpnpFactory

    if not _is_local(location):
        return None
    try:
        async with asyncio.timeout(REQUEST_TIMEOUT * 3):
            factory = UpnpFactory(AiohttpRequester(timeout=REQUEST_TIMEOUT), non_strict=True)
            device = await factory.async_create_device(location)
    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.warning(f"Can't read the router's UPnP description: {type(e).__name__}")
        return None
    candidates = [
        UpnpGateway(device, service, location) for service in device.all_services
        if service.service_type.startswith(_WAN_SERVICES)
        and all(service.has_action(name) for name in _REQUIRED_ACTIONS)
    ]
    if len(candidates) > 1:
        for gateway in candidates:
            try:
                if is_public(await gateway.external_ip()):
                    return gateway
            except GatewayError:
                continue
    return candidates[0] if candidates else None


async def _search(local_ip: str) -> list[str]:
    """Locations of the routers that answer on the network of ``local_ip``."""
    from async_upnp_client.search import (  # pylint: disable=import-outside-toplevel
        async_search,
    )

    locations: list[str] = []

    async def on_response(headers: Any) -> None:
        location = headers.get("location")
        if location and headers.get("st") in _SEARCH_TARGETS and location not in locations:
            locations.append(location)

    results = await asyncio.gather(
        *(async_search(async_callback=on_response, source=(local_ip, 0), search_target=target,
                       timeout=SEARCH_TIMEOUT) for target in _SEARCH_TARGETS),
        return_exceptions=True,
    )
    for result in results:
        if isinstance(result, Exception):
            logger.warning(f"UPnP search failed: {type(result).__name__}")
    return locations


async def find_gateway(local_ip: str, *, location: str | None = None,
                       gateway_id: str | None = None) -> Gateway | None:
    """The router of the network of ``local_ip``, ``None`` if there's none with UPnP.

    ``location`` is tried first (no search needed); ``gateway_id`` accepts that
    router only (used to close a port opened on it).
    """
    def wanted(gateway: Gateway | None) -> bool:
        return gateway is not None and gateway_id in (None, gateway.id)

    if location is not None:
        gateway = await connect(location)
        if wanted(gateway):
            return gateway
    for found in await _search(local_ip):
        gateway = await connect(found)
        if wanted(gateway):
            return gateway
    return None
