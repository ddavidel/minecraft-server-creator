"""The port on the router follows the server, with a real process."""

import asyncio
import sys

import psutil
import pytest

from mcsc import ServerState

from fake_router import PC, PUBLIC, FakeRouter, set_state, wait_until
from mcsc_gui.core import external_access, shutdown
from mcsc_gui.core import port_mapping as pm
from mcsc_gui.core import server_manager as sm
from mcsc_gui.core.async_bridge import AsyncBridge
from mcsc_gui.core.port_mapping import MappingState
from mcsc_gui.telemetry import ALLOWED_EVENTS
from test_backups import app, make_registered  # noqa: F401  pylint: disable=unused-import

# Prints what a Minecraft server does and waits for "stop"
SERVER = """
import sys
print("[10:00:00] [Server thread/INFO]: Done (1.234s)! For help, type \\"help\\"", flush=True)
for line in sys.stdin:
    if line.strip() == "stop":
        break
    if line.strip() == "crash":
        sys.exit(1)
"""


@pytest.fixture
def router(monkeypatch):
    fake = FakeRouter()

    async def public_ip(*, refresh=False):
        del refresh
        return PUBLIC

    monkeypatch.setattr(pm, "_find_gateway", fake.find)
    monkeypatch.setattr(pm, "_local_ip", lambda: PC)
    monkeypatch.setattr(pm, "_public_ip", public_ip)
    monkeypatch.setattr(pm, "CLOSE_RETRY", (0.01,))
    return fake


@pytest.fixture
def server(app, monkeypatch):  # noqa: F811
    s = make_registered(app)
    s.java = None
    monkeypatch.setattr(s, "build_command", lambda: [sys.executable, "-c", SERVER])
    sm._attach(s)  # pylint: disable=protected-access
    sm.set_player_tracking(s, False)
    yield s
    sm._detach(s)  # pylint: disable=protected-access


async def start_open(server, router):
    await sm.set_upnp(server, True)
    await sm.start_server(server)
    await wait_until(lambda: router.open_ports == {25565}, 10)
    assert server.state is ServerState.RUNNING


async def assert_closed(router):
    await wait_until(lambda: not pm.is_any_open() and router.open_ports == set(), 10)
    assert pm._journal.records() == []  # pylint: disable=protected-access


async def test_on_by_default(server, router):
    assert sm.upnp_enabled(server)
    await sm.start_server(server)
    await wait_until(lambda: router.open_ports == {25565}, 10)
    await sm.stop_server(server)
    await assert_closed(router)


@pytest.mark.parametrize("offline", [False, True])
async def test_when_off_the_router_is_never_contacted(server, router, offline):
    """Turned off by the user, or never turned on with online-mode=false."""
    if offline:
        (server.path / "server.properties").write_text("online-mode=false\n", encoding="utf-8")
    else:
        await sm.set_upnp(server, False)
    assert not sm.upnp_enabled(server)
    await sm.start_server(server)
    await wait_until(lambda: server.state is ServerState.RUNNING, 10)
    await sm.stop_server(server)
    assert router.calls == []


async def test_stop(server, router, app):  # noqa: F811
    await start_open(server, router)
    await sm.stop_server(server)
    await assert_closed(router)
    sent = [d for e, d in app.sent if e == "external_access"]
    assert sent == [{"action": "upnp_open", "result": "open"}]  # no address, no port
    assert "external_access" in ALLOWED_EVENTS


async def test_crash(server, router):
    await start_open(server, router)
    await server.send_command("crash")
    await assert_closed(router)


async def test_process_killed_from_outside(server, router):
    await start_open(server, router)
    psutil.Process(server.pid).kill()
    await assert_closed(router)


async def test_stop_all_waits_for_the_router(server, router):
    """The quit path: when it returns the port is already closed."""
    await start_open(server, router)
    router.latency = 0.05
    await sm.stop_all_servers()
    assert router.open_ports == set() and not pm.is_any_open()


async def test_quit_never_waits_forever_for_a_dead_router(server, router, monkeypatch):
    monkeypatch.setattr(sm.mcssettings, "PORT_CLOSE_TIMEOUT", 0.1)
    await start_open(server, router)
    router.online = False
    await asyncio.wait_for(sm.stop_all_servers(), 5)
    assert len(pm._journal.records()) == 1  # closed at the next start  pylint: disable=protected-access


async def test_switch_while_running(server, router):
    await start_open(server, router)
    await sm.set_upnp(server, False)
    await assert_closed(router)
    await sm.set_upnp(server, True)
    await wait_until(lambda: router.open_ports == {25565})
    await sm.stop_server(server)
    await assert_closed(router)


async def test_slow_router_never_delays_the_start(server, router):
    router.latency = 0.3
    await sm.set_upnp(server, True)
    await sm.start_server(server)
    await wait_until(lambda: server.state is ServerState.RUNNING, 10)
    assert router.open_ports == set()  # still looking for the router
    await sm.stop_server(server)
    await assert_closed(router)


async def test_java_restart_leaves_nothing_behind(server, router):
    """STARTING -> STOPPED -> STARTING -> RUNNING (automatic Java)."""
    await sm.set_upnp(server, True)
    for state in (ServerState.STARTING, ServerState.STOPPED, ServerState.STARTING,
                  ServerState.RUNNING):
        set_state(server, state)
    await wait_until(lambda: router.open_ports == {25565})
    assert router.calls.count("add") == 1
    set_state(server, ServerState.STOPPED)
    await assert_closed(router)


async def test_external_port_is_remembered(server, router, monkeypatch):
    """The provider refuses 25565: friends get an address that stays the same."""
    router.allowed = range(1, 16384)
    monkeypatch.setattr(external_access, "known_public_ip", lambda: PUBLIC)
    await sm.set_upnp(server, True)
    await sm.start_server(server)
    await wait_until(lambda: pm.status(server.id).state is MappingState.OPEN, 10)
    external = sm.external_port(server)
    assert external in router.allowed
    assert sm.connection_address(server).endswith(":25565")  # the server doesn't move
    assert sm.internet_address(server) == f"{PUBLIC}:{external}"
    await sm.stop_server(server)
    await assert_closed(router)
    assert sm.external_port(server) == external

    router.calls.clear()
    await sm.start_server(server)
    await wait_until(lambda: router.open_ports == {external}, 10)
    assert router.calls.count("add") == 1  # first try
    await sm.set_upnp(server, False)
    await assert_closed(router)
    assert sm.external_port(server) == 25565  # opened by hand: no other port
    await sm.stop_server(server)


async def test_offline_server_is_opened_only_if_asked(server):
    (server.path / "server.properties").write_text("online-mode=false\n", encoding="utf-8")
    await sm.set_upnp(server, True)
    assert sm.upnp_enabled(server)


async def test_closed_server_is_cloned_closed(server, router, app):  # noqa: F811
    (server.path / "server.jar").write_bytes(b"jar")
    await sm.set_upnp(server, False)
    clone = await sm.clone_server(server, "Copy", 2, accept_eula=True)
    assert not sm.upnp_enabled(clone)
    await sm.delete_server(server, delete_files=False)
    assert sm.prefs.get("srv", sm.UPNP_PREF) is None
    assert router.calls == []


def test_emergency_stop_closes_the_port(server, router, monkeypatch):
    """Interpreter exit, OS shutdown: the servers are stopped and the port closed."""
    bridge = AsyncBridge()
    bridge.start()
    try:
        bridge.submit(start_open(server, router)).result(15)
        shutdown.emergency_stop(bridge)
        assert router.open_ports == set() and not sm.any_server_active()

        # Even when the graceful stop fails and the process is killed
        bridge.submit(start_open(server, router)).result(15)

        async def broken():
            raise RuntimeError("broken")

        monkeypatch.setattr(sm, "stop_all_servers", broken)
        shutdown.emergency_stop(bridge)
        assert router.open_ports == set()
        bridge.submit(server.wait()).result(10)
    finally:
        bridge.shutdown()


async def test_check_without_public_address_is_unknown(server, monkeypatch, app):  # noqa: F811
    async def offline(*, refresh=False):
        raise external_access.PublicIpError("offline")
    monkeypatch.setattr(external_access, "public_ip", offline)
    result = await sm.check_access(server)
    assert result.state is external_access.Reachability.UNKNOWN
    assert app.sent[-1] == ("external_access", {"action": "check", "result": "unknown"})
