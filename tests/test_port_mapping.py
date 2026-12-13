"""The port on the router: open only while the server runs, whatever goes wrong."""

import asyncio
import json
import random
import time

import pytest

from mcsc import ServerState

from fake_router import PC, PUBLIC, FakeRouter, make_server, set_state, wait_until
from mcsc_gui.core import external_access
from mcsc_gui.core import port_mapping as pm
from mcsc_gui.core.port_mapping import MappingState, Record
from mcsc_gui.core.ports import Endpoint


@pytest.fixture
def router(monkeypatch):
    fake = FakeRouter()

    async def public_ip(*, refresh=False):
        del refresh
        return PUBLIC

    monkeypatch.setattr(pm, "_find_gateway", fake.find)
    monkeypatch.setattr(pm, "_local_ip", lambda: PC)
    monkeypatch.setattr(pm, "_public_ip", public_ip)
    monkeypatch.setattr(pm, "GUARD_INTERVAL", 0.02)
    monkeypatch.setattr(pm, "OPEN_RETRY", 0.05)
    monkeypatch.setattr(pm, "RENEW_RETRY", 0.02)
    monkeypatch.setattr(pm, "CLOSE_RETRY", (0.005, 0.01))
    monkeypatch.setattr(pm, "CLEANUP_RETRY", (0.0, 0.01))
    return fake


@pytest.fixture
def server(tmp_path):
    s = make_server(tmp_path)
    set_state(s, ServerState.RUNNING)
    return s


def state(server):
    return pm.status(server.id).state


def journal():
    return pm._journal.records()  # pylint: disable=protected-access


async def open_port(server, router):
    pm.request_open(server)
    await wait_until(lambda: state(server) is MappingState.OPEN)
    assert router.open_ports == {25565}


async def closed(server, router):
    await wait_until(lambda: state(server) is MappingState.OFF)
    assert router.open_ports == set()
    assert journal() == [] and not pm.is_any_open()


# ------------------------------------------------------------- normal life


async def test_opens_and_closes(server, router):
    await open_port(server, router)
    mapping = router.entries[25565][0]
    assert mapping.internal_ip == PC and mapping.description == "MCSC a1b2c3d4"
    assert mapping.lease == pm.LEASE  # never permanent
    assert len(journal()) == 1 and pm.is_any_open()
    pm.request_close(server.id)
    await closed(server, router)


async def test_the_journal_is_written_before_the_port_is_opened(server, router):
    seen = []
    router.on_add = lambda: seen.append(json.loads(
        pm._journal.path.read_text(encoding="utf-8")))  # pylint: disable=protected-access
    await open_port(server, router)
    assert seen[0][0]["port"] == 25565


async def test_not_opened_if_the_journal_cant_be_written(server, router, monkeypatch):
    def fail(_record):
        raise OSError("disk full")
    monkeypatch.setattr(pm._journal, "put", fail)  # pylint: disable=protected-access
    pm.request_open(server)
    await wait_until(lambda: state(server) is MappingState.FAILED)
    assert "add" not in router.calls


async def test_lease_is_renewed_while_running(server, router, monkeypatch):
    monkeypatch.setattr(pm, "RENEW_INTERVAL", 0.01)
    await open_port(server, router)
    await wait_until(lambda: router.calls.count("add") >= 4)
    assert state(server) is MappingState.OPEN
    pm.request_close(server.id)
    await closed(server, router)


async def test_router_that_refuses_to_renew(server, router, monkeypatch):
    monkeypatch.setattr(pm, "RENEW_INTERVAL", 0.01)
    router.refuses_renewal = True
    await open_port(server, router)
    await wait_until(lambda: router.calls.count("delete") >= 2)
    await wait_until(lambda: router.open_ports == {25565})
    pm.request_close(server.id)
    await closed(server, router)


async def test_two_servers_are_independent(server, router, tmp_path):
    other = make_server(tmp_path, "ffff0000aa", 25566)
    set_state(other, ServerState.RUNNING)
    pm.request_open(server)
    pm.request_open(other)
    await wait_until(lambda: router.open_ports == {25565, 25566})
    await wait_until(lambda: state(server) is state(other) is MappingState.OPEN)
    pm.request_close(server.id)
    await wait_until(lambda: router.open_ports == {25566})
    assert state(other) is MappingState.OPEN
    assert await pm.close_all(2)
    assert router.open_ports == set()


async def test_restart_on_another_port_closes_the_old_one(server, router):
    await open_port(server, router)
    pm.request_close(server.id)
    pm.request_open(server, Endpoint(None, 25570))
    await wait_until(lambda: router.open_ports == {25570})
    await wait_until(lambda: state(server) is MappingState.OPEN)
    assert pm.status(server.id).port == 25570


# ------------------------------------------- never open without the server


@pytest.mark.parametrize("after", [None, "find", "external_ip", "get", "add"])
async def test_close_during_the_opening(server, router, after):
    """Stopped at any point of the opening, the port ends up closed."""
    router.latency = 0.01
    pm.request_open(server)
    if after is not None:
        await wait_until(lambda: after in router.calls)
    set_state(server, ServerState.STOPPED)
    pm.request_close(server.id)
    await wait_until(lambda: state(server) is MappingState.OFF)
    assert router.open_ports == set() and journal() == []


async def test_process_gone_without_a_state_change(server, router, monkeypatch):
    """The state still says RUNNING, but the process died."""
    alive = [True]
    monkeypatch.setattr(type(server), "pid", property(lambda _s: 4242))
    monkeypatch.setattr(pm.psutil, "pid_exists", lambda _pid: alive[0])
    await open_port(server, router)
    alive[0] = False
    await wait_until(lambda: router.open_ports == set())
    assert journal() == []


async def test_not_opened_if_the_process_is_already_gone(server, router):
    pm.request_open(server, alive=lambda _s: False)
    await asyncio.sleep(0.05)
    assert "add" not in router.calls


async def test_process_dies_right_before_the_request(server, router, monkeypatch):
    alive = [True]
    put = pm._journal.put  # pylint: disable=protected-access

    def put_and_die(record):
        put(record)
        alive[0] = False

    monkeypatch.setattr(pm._journal, "put", put_and_die)  # pylint: disable=protected-access
    pm.request_open(server, alive=lambda _s: alive[0])
    await wait_until(lambda: not alive[0])
    await wait_until(lambda: not journal())
    assert "add" not in router.calls


async def test_unconfirmed_opening_is_closed_at_once(server, router, monkeypatch):
    """Not left half open until the next attempt, even if the server still runs."""
    monkeypatch.setattr(pm, "OPEN_RETRY", 60)
    router.lose_add_answers = 1
    pm.request_open(server)
    await wait_until(lambda: "delete" in router.calls)
    await wait_until(lambda: router.open_ports == set() and not journal())
    assert state(server) is MappingState.FAILED


async def test_lost_answer_to_the_opening(server, router):
    """The router opened the port but the answer got lost: it's still closed at the end."""
    router.lose_add_answers = 1
    router.on_add = lambda: pm.request_close(server.id)
    pm.request_open(server)
    await wait_until(lambda: "add" in router.calls)
    await closed(server, router)


async def test_close_is_retried_until_confirmed(server, router):
    await open_port(server, router)
    router.failing_deletes = 4
    router.lying_deletes = 2
    seen = []
    listener = lambda _id, s: seen.append(s.state)  # noqa: E731
    pm.add_listener(listener)
    pm.request_close(server.id)
    await closed(server, router)
    pm.remove_listener(listener)
    assert MappingState.CLOSE_FAILED in seen  # the user was told meanwhile


async def test_close_waits_for_the_router_to_come_back(server, router):
    await open_port(server, router)
    router.online = False
    pm.request_close(server.id)
    assert not await pm.close_all(0.05)
    assert pm.is_any_open() and len(journal()) == 1
    router.online = True
    await closed(server, router)


async def test_unexpected_errors_dont_leave_the_port_open(server, router, monkeypatch):
    await open_port(server, router)
    real, left = router.get, [3]

    async def broken(port):
        if left[0]:
            left[0] -= 1
            raise RuntimeError("bug")
        return await real(port)

    monkeypatch.setattr(router, "get", broken)
    pm.request_close(server.id)
    await closed(server, router)


async def test_permanent_only_router_is_refused(server, router):
    router.permanent_only = True
    pm.request_open(server)
    await wait_until(lambda: state(server) is MappingState.NO_LEASE)
    await asyncio.sleep(0.1)
    assert router.calls.count("add") == 1 and router.open_ports == set()


@pytest.mark.parametrize("fault", [{"ignores_lease": True}, {"minimum_lease": 86400}])
async def test_router_that_ignores_the_lease_is_refused(server, router, fault):
    vars(router).update(fault)
    router.failing_deletes = 2
    pm.request_open(server)
    await wait_until(lambda: state(server) is MappingState.NO_LEASE)
    await wait_until(lambda: router.open_ports == set() and not journal())
    await asyncio.sleep(0.1)
    assert router.calls.count("add") == 1  # not tried again, nor for the next servers
    assert state(server) is MappingState.NO_LEASE


async def test_random_life(tmp_path, router, monkeypatch):
    """Starts, stops and faults at random: once stopped, no port is ever left open."""
    rng = random.Random(7)
    monkeypatch.setattr(pm, "RENEW_INTERVAL", 0.01)
    servers = [make_server(tmp_path, f"{n}{n}{n}{n}{n}{n}{n}{n}", 25565 + n) for n in range(3)]
    for _round in range(60):
        for _ in range(rng.randint(1, 6)):
            s = rng.choice(servers)
            if rng.random() < 0.6:
                set_state(s, ServerState.RUNNING)
                pm.request_open(s)
            else:
                set_state(s, ServerState.STOPPED)
                pm.request_close(s.id)
            router.latency = rng.choice((0, 0.001, 0.003))
            router.online = rng.random() > 0.2
            router.lose_add_answers = rng.choice((0, 0, 1, 2))
            router.failing_deletes = rng.choice((0, 0, 1, 3))
            router.lying_deletes = rng.choice((0, 0, 1))
            router.refuses_renewal = rng.random() < 0.3
            router.drops_description = rng.random() < 0.3
            await asyncio.sleep(rng.random() * 0.02)
        router.online = True
        for s in servers:
            set_state(s, ServerState.STOPPED)
            pm.request_close(s.id)
        assert await pm.close_all(5)
        assert router.open_ports == set()
        assert journal() == []


# ----------------------------------------------------------- reasons not to


@pytest.mark.parametrize("external, expected", [
    ("100.72.1.2", MappingState.CGNAT), ("192.168.0.2", MappingState.CGNAT),
    ("8.8.8.8", MappingState.CGNAT), ("", MappingState.FAILED), ("0.0.0.0", MappingState.FAILED),
])
async def test_router_without_the_public_address(server, router, external, expected):
    router.external = external
    pm.request_open(server)
    await wait_until(lambda: state(server) is expected)
    assert "add" not in router.calls


async def test_public_address_unknown_trusts_the_router(server, router, monkeypatch):
    async def offline(*, refresh=False):
        raise external_access.PublicIpError("offline")
    monkeypatch.setattr(pm, "_public_ip", offline)
    await open_port(server, router)


@pytest.mark.parametrize("ip, description", [
    ("192.168.1.77", "MCSC ffffffff"),  # MCSC on another PC
    (PC, "Skype"),  # another program of this PC
])
async def test_never_touches_the_mappings_of_others(server, router, ip, description):
    router.put(25565, ip, description)
    pm.request_open(server)
    await wait_until(lambda: state(server) is MappingState.OPEN)
    external = pm.status(server.id).port  # another port, towards the server's own
    assert external != 25565 and router.entries[external][0].internal_port == 25565
    pm.request_close(server.id)
    await wait_until(lambda: state(server) is MappingState.OFF)
    assert router.open_ports == {25565}
    assert router.entries[25565][0].description == description


@pytest.mark.parametrize("start", range(0, 65536, 16384))
@pytest.mark.parametrize("port", [25565, 25571, 1024, 65535])
async def test_provider_that_gives_a_slice_of_the_ports(tmp_path, router, start, port):
    """Iliad and others: the router refuses the ports outside of it with error 718."""
    router.allowed = range(max(start, 1), start + 16384)
    server = make_server(tmp_path, port=port)
    set_state(server, ServerState.RUNNING)
    pm.request_open(server)
    await wait_until(lambda: state(server) is MappingState.OPEN)
    external = pm.status(server.id).port
    assert router.open_ports == {external} and external in router.allowed
    assert router.entries[external][0].internal_port == port
    assert [r.port for r in journal()] == [external]
    pm.request_close(server.id)
    await closed(server, router)


async def test_external_port_used_before_is_tried_first(server, router):
    pm.request_open(server, preferred=9181)
    await wait_until(lambda: state(server) is MappingState.OPEN)
    assert router.open_ports == {9181} and router.calls.count("add") == 1


async def test_two_servers_never_share_an_external_port(tmp_path, router):
    router.allowed = range(1, 4096)
    router.latency = 0.001
    servers = [make_server(tmp_path, f"{n}" * 8, 25565) for n in range(2)]
    for s in servers:
        set_state(s, ServerState.RUNNING)
        pm.request_open(s)
    await wait_until(lambda: all(state(s) is MappingState.OPEN for s in servers))
    assert len(router.open_ports) == 2
    assert await pm.close_all(5)
    assert router.open_ports == set() and journal() == []


async def test_every_port_refused(server, router):
    router.allowed = ()
    pm.request_open(server)
    await wait_until(lambda: state(server) is MappingState.REFUSED)
    assert router.open_ports == set() and journal() == [] and not pm.is_any_open()
    tries = router.calls.count("add")
    await asyncio.sleep(0.1)
    assert router.calls.count("add") == tries  # it doesn't insist


def test_candidates():
    ports = pm.external_candidates(25571, 9999)
    assert ports[:2] == [9999, 25571]
    assert {p // 16384 for p in ports[1:5]} == {0, 1, 2, 3}  # every quarter at once
    assert {p // 4096 for p in ports} == set(range(16))
    assert min(ports) >= 1024 and max(ports) <= 65535 and len(ports) == len(set(ports))


async def test_someone_else_takes_the_port_meanwhile(server, router):
    await open_port(server, router)
    router.put(25565, "192.168.1.77", "Xbox")
    pm.request_close(server.id)
    await wait_until(lambda: state(server) is MappingState.OFF)
    assert router.entries[25565][0].description == "Xbox"


async def test_own_leftover_is_replaced(server, router):
    router.put(25565, PC, "MCSC 99999999", lease=0)
    await open_port(server, router)
    assert router.entries[25565][0].lease == pm.LEASE


async def test_local_only_and_no_router(server, router):
    pm.request_open(server, Endpoint("127.0.0.1", 25565))
    await wait_until(lambda: state(server) is MappingState.LOCAL_ONLY)
    assert router.calls == []
    router.online = False
    pm.request_open(server, Endpoint(None, 25565))
    await wait_until(lambda: state(server) is MappingState.NO_ROUTER)
    router.online = True  # e.g. the network came up after the server
    await wait_until(lambda: state(server) is MappingState.OPEN)


async def test_failed_renewal_stays_open_until_the_lease_ends(server, router, monkeypatch):
    monkeypatch.setattr(pm, "RENEW_INTERVAL", 0.01)
    monkeypatch.setattr(pm, "LEASE", 1)
    monkeypatch.setattr(pm, "EXPIRY_MARGIN", 0.0)
    await open_port(server, router)
    router.online = False
    await asyncio.sleep(0.2)
    assert state(server) is MappingState.OPEN
    await wait_until(lambda: state(server) in (MappingState.NO_ROUTER, MappingState.FAILED))
    assert router.open_ports == set()  # expired by itself
    router.online = True
    await wait_until(lambda: state(server) is MappingState.OPEN)


# -------------------------------------------------------------- leftovers


def leftover(port=25565, **values):
    record = Record(**{"server_id": "a1b2c3d4e5", "router": FakeRouter.id,
                       "location": FakeRouter.location, "port": port, "internal_ip": PC,
                       "internal_port": port,
                       "description": "MCSC a1b2c3d4", **values})
    pm._journal.put(record)  # pylint: disable=protected-access
    return record


async def test_killed_app_leaves_a_journal_that_is_cleaned_up(server, router):
    await open_port(server, router)
    worker = pm._workers[server.id]  # pylint: disable=protected-access
    worker.task.cancel()  # killed: no goodbye
    await asyncio.gather(worker.task, return_exceptions=True)
    pm.reset()
    pm._journal = pm.Journal(pm._journal.path)  # pylint: disable=protected-access
    assert router.open_ports == {25565} and len(journal()) == 1
    await pm.cleanup_leftovers()
    assert router.open_ports == set() and journal() == []


async def test_cleanup_without_leftovers_never_contacts_the_router(router):
    await pm.cleanup_leftovers()
    assert router.calls == []


async def test_cleanup_waits_for_the_network(router):
    leftover()
    router.put(25565, PC, "MCSC a1b2c3d4", lease=0)
    router.online = False
    task = asyncio.ensure_future(pm.cleanup_leftovers())
    await asyncio.sleep(0.05)
    assert len(journal()) == 1
    router.online = True
    await asyncio.wait_for(task, 2)
    assert router.open_ports == set() and journal() == []


async def test_cleanup_leaves_the_mappings_of_others(router):
    leftover()
    router.put(25565, PC, "Skype")
    await pm.cleanup_leftovers()
    assert router.open_ports == {25565} and journal() == []


async def test_cleanup_forgets_expired_leases_of_a_router_not_here(router):
    leftover(expires_at=time.time() - 1)
    router.online = False
    await asyncio.wait_for(pm.cleanup_leftovers(), 2)
    assert journal() == []


async def test_cleanup_leaves_running_servers_alone(server, router):
    await open_port(server, router)
    assert not await pm.cleanup_once()
    assert router.open_ports == {25565} and len(journal()) == 1


async def test_pc_changes_address_while_running(server, router, monkeypatch):
    monkeypatch.setattr(pm, "RENEW_INTERVAL", 0.01)
    await open_port(server, router)
    monkeypatch.setattr(pm, "_local_ip", lambda: "192.168.1.11")
    await wait_until(lambda: router.entries.get(25565, [None])[0] is not None
                     and router.entries[25565][0].internal_ip == "192.168.1.11")
    pm.request_close(server.id)
    await wait_until(lambda: state(server) is MappingState.OFF)
    await wait_until(lambda: router.open_ports == set() and not journal())


def test_broken_journal_is_ignored(tmp_path):
    path = tmp_path / "broken.json"
    path.write_text("[{", encoding="utf-8")
    assert pm.Journal(path).records() == []
