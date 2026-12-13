"""A router with UPnP, in memory, with the faults real ones have."""

import asyncio
import time

from mcsc import PaperServer, ServerConfig, ServerState, ServerType

from mcsc_gui.core.upnp import CONFLICT, ONLY_PERMANENT_LEASES, GatewayError, Mapping

PC = "192.168.1.10"
PUBLIC = "93.184.216.34"


class FakeRouter:
    id = "uuid:router"
    location = "http://192.168.1.1:5000/desc.xml"

    def __init__(self):
        self.entries: dict[int, tuple[Mapping, float]] = {}
        self.external = PUBLIC
        self.calls = []
        self.online = True
        self.latency = 0.0
        self.permanent_only = False  # error 725
        self.ignores_lease = False  # accepts the lease, opens for ever
        self.minimum_lease = 0  # makes shorter leases longer
        self.allowed = range(1, 65536)  # the provider gives a slice of the ports
        self.refuses_renewal = False  # error 718 on a port already open
        self.lose_add_answers = 0  # opens the port, but the answer never arrives
        self.failing_deletes = 0
        self.lying_deletes = 0  # says yes, does nothing
        self.drops_description = False
        self.on_add = None

    # ------------------------------------------------------------ for tests

    @property
    def open_ports(self):
        return {p for p, (m, end) in self.entries.items() if not m.lease or time.time() < end}

    def put(self, port, ip, description, lease=3600, internal_port=None):
        self.entries[port] = (Mapping(ip, internal_port or port, description, lease),
                              time.time() + lease)

    async def find(self, _local_ip, *, location=None, gateway_id=None):
        del location
        await asyncio.sleep(self.latency)
        self.calls.append("find")
        return self if self.online and gateway_id in (None, self.id) else None

    async def _request(self, name):
        await asyncio.sleep(self.latency)
        self.calls.append(name)
        if not self.online:
            raise GatewayError(f"{name}: timeout")

    # --------------------------------------------------------------- Gateway

    async def external_ip(self):
        await self._request("external_ip")
        return self.external

    async def get(self, port):
        await self._request("get")
        return self.entries[port][0] if port in self.open_ports else None

    async def add(self, port, internal_ip, internal_port, description, lease):
        await self._request("add")
        if self.on_add is not None:
            self.on_add()
        if port not in self.allowed:  # the same error as a port already taken
            raise GatewayError("add: error 718", CONFLICT)
        if self.permanent_only and lease:
            raise GatewayError("add: error 725", ONLY_PERMANENT_LEASES)
        if self.refuses_renewal and port in self.open_ports:
            raise GatewayError("add: error 718", CONFLICT)
        self.put(port, internal_ip, "" if self.drops_description else description,
                 0 if self.ignores_lease else max(lease, self.minimum_lease), internal_port)
        if self.lose_add_answers:
            self.lose_add_answers -= 1
            raise GatewayError("add: timeout")

    async def delete(self, port):
        await self._request("delete")
        if self.failing_deletes:
            self.failing_deletes -= 1
            raise GatewayError("delete: error 501", 501)
        if self.lying_deletes:
            self.lying_deletes -= 1
            return
        self.entries.pop(port, None)


def make_server(tmp_path, server_id="a1b2c3d4e5", port=25565):
    path = tmp_path / server_id
    path.mkdir(parents=True, exist_ok=True)
    (path / "server.properties").write_text(f"server-port={port}\n", encoding="utf-8")
    return PaperServer(ServerConfig("Survival", "1.21.4", ServerType.PAPER, id=server_id,
                                    path=path))


def set_state(server, state: ServerState):
    server._set_state(state)  # pylint: disable=protected-access


async def wait_until(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.002)
