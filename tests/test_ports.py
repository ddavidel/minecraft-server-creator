"""Game ports: where servers listen, and how they get one each."""

import asyncio
import socket

import pytest

from mcsc import ServerState

from fake_router import make_server, set_state
from mcsc_gui.core import ports
from mcsc_gui.core import server_manager as sm
from mcsc_gui.core.ports import Endpoint, server_endpoint
from test_backups import app, make_registered  # noqa: F401  pylint: disable=unused-import

real_is_port_free = ports.is_port_free  # the tests replace it (see conftest)


def props(server, text):
    (server.server_dir / "server.properties").write_text(text, encoding="utf-8")


# ----------------------------------------------------------------- endpoint


def test_endpoint_comes_from_server_properties(tmp_path):
    server = make_server(tmp_path, port=25570)
    server.config.port = 1234
    assert server_endpoint(server) == Endpoint(None, 25570)
    props(server, "server-ip=192.168.1.5\nserver-port=25571\n")
    assert server_endpoint(server) == Endpoint("192.168.1.5", 25571)
    props(server, "motd=x\n")
    assert server_endpoint(server).port == 25565  # what Minecraft does
    (server.server_dir / "server.properties").unlink()
    assert server_endpoint(server).port == 1234  # never started


@pytest.mark.parametrize("host, local", [
    ("127.0.0.1", True), ("localhost", True), ("::1", True), ("192.168.1.5", False),
    (None, False), ("my-pc", False)])
def test_local_only(host, local):
    assert Endpoint(host, 25565).local_only is local


@pytest.mark.parametrize("family, host, dual", [
    (socket.AF_INET, "0.0.0.0", False), (socket.AF_INET, "127.0.0.1", False),
    (socket.AF_INET6, "::", True),  # what Java does
])
def test_port_in_use_is_detected(family, host, dual):
    if dual and not socket.has_dualstack_ipv6():
        pytest.skip("no IPv6")
    with socket.create_server((host, 0), family=family, dualstack_ipv6=dual) as listener:
        port = listener.getsockname()[1]
        assert not real_is_port_free(port)
    assert real_is_port_free(port)


def test_next_free_port_skips_taken_and_rcon(monkeypatch):
    monkeypatch.setattr(ports, "is_port_free", lambda p, _h=None: p != 25567)
    assert ports.next_free_port(taken={25565, 25566}) == 25568
    assert ports.next_free_port(25575) == 25576
    assert ports.next_free_port(65535, taken={65535}) is None


# --------------------------------------------------- servers on the same port


def fake_start(monkeypatch, server):
    async def start():
        set_state(server, ServerState.STARTING)
    monkeypatch.setattr(server, "start", start)


async def test_second_server_moves_to_a_free_port(app, monkeypatch):  # noqa: F811
    first, second = make_registered(app, "one", "One"), make_registered(app, "two", "Two")
    fake_start(monkeypatch, first)
    fake_start(monkeypatch, second)
    await sm.start_server(first)
    await sm.start_server(second)
    assert sm.current_endpoint(first).port == 25565
    assert sm.current_endpoint(second).port == 25566
    written = second.read_properties()
    assert written["server-port"] == written["query.port"] == "25566"
    assert written["motd"] == "hello"
    assert second.config.port == 25566
    assert ("warning", "Port 25565 is used by server 'One': 'Two' now uses port 25566") \
        in app.notifier.messages
    # From then on it keeps it, also when it runs alone
    set_state(first, ServerState.STOPPED)
    set_state(second, ServerState.STOPPED)
    await sm.start_server(second)
    assert sm.current_endpoint(second).port == 25566


async def test_started_together_they_never_share_a_port(app, monkeypatch):  # noqa: F811
    servers = [make_registered(app, f"s{n}", f"S{n}") for n in range(5)]
    for server in servers:
        fake_start(monkeypatch, server)
    await asyncio.gather(*(sm.start_server(s) for s in servers))
    assert len({sm.current_endpoint(s).port for s in servers}) == 5


async def test_servers_that_dont_run_together_keep_their_port(app, monkeypatch):  # noqa: F811
    make_registered(app, "one", "One")
    second = make_registered(app, "two", "Two")
    fake_start(monkeypatch, second)
    await sm.start_server(second)
    assert sm.current_endpoint(second).port == 25565
    assert app.notifier.messages == []


async def test_port_used_by_another_program(app, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ports, "is_port_free", lambda p, _h=None: p != 25565)
    monkeypatch.setattr(sm, "PORT_RELEASE_WAIT", 0)
    server = make_registered(app)
    fake_start(monkeypatch, server)
    await sm.start_server(server)
    assert sm.current_endpoint(server).port == 25566
    assert "already in use" in app.notifier.messages[0][1]


async def test_failed_start_releases_the_port(app, monkeypatch):  # noqa: F811
    first, second = make_registered(app, "one", "One"), make_registered(app, "two", "Two")

    async def fail():
        raise sm.JavaNotFoundError("no java")

    monkeypatch.setattr(first, "start", fail)
    fake_start(monkeypatch, second)
    await sm.start_server(first)
    await sm.start_server(second)
    assert sm.current_endpoint(second).port == 25565


async def test_editing_the_port_while_running_applies_at_the_next_start(
        app, monkeypatch):  # noqa: F811
    server = make_registered(app)
    fake_start(monkeypatch, server)
    await sm.start_server(server)
    props(server, "server-port=25999\n")
    assert sm.connection_address(server).endswith(":25565")
    set_state(server, ServerState.STOPPED)
    assert sm.connection_address(server).endswith(":25999")


async def test_new_server_first_start_writes_its_port(app, monkeypatch):  # noqa: F811
    """Without server.properties Minecraft would use 25565."""
    server = make_registered(app)
    (server.server_dir / "server.properties").unlink()
    server.config.port = 25566
    fake_start(monkeypatch, server)
    await sm.start_server(server)
    assert server.read_properties()["server-port"] == "25566"


def test_new_servers_get_a_port_nobody_uses(app):  # noqa: F811
    first = make_registered(app)
    assert sm._new_server_port() == 25566  # pylint: disable=protected-access
    props(first, "server-port=25580\n")
    assert sm._new_server_port() == 25565  # pylint: disable=protected-access
