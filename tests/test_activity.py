"""Activity log, crash detection and last use of the servers, with a real process."""

import os
import sys
import time

import psutil
import pytest

from mcsc import ServerState
from mcsc.events import JavaExitDiagnosis

from fake_router import wait_until
from mcsc_gui.core import activity, players, stats_history
from mcsc_gui.core import server_manager as sm
from mcsc_gui.core.activity import DAY, ActivityKind, ActivityStore
from mcsc_gui.core.stats_history import StatsSample, StatsStore
from test_backups import app, make_registered  # noqa: F401  pylint: disable=unused-import
from test_clone import make_paper

K = ActivityKind

# Starts like a Minecraft server, then obeys. "/stop" in game doesn't go through the app.
SERVER = """
import os, sys
say = lambda text: print("[10:00:00] [Server thread/INFO]: " + text, flush=True)
def report(name="crash-1.txt"):
    os.makedirs("crash-reports", exist_ok=True)
    open(os.path.join("crash-reports", name), "w").close()
if os.path.exists("port-taken"):
    report()
    sys.exit(0)
say("Done (1.234s)! For help, type \\"help\\"")
for line in sys.stdin:
    command = line.strip()
    if command in ("stop", "ingame-stop"):
        say("Steve left the game")
        break
    if command == "error":
        sys.exit(1)
    if command == "report":
        report("crash-2.txt")
        break
    if command == "interrupted":
        os._exit(0xC000013A - 2 ** 32 if os.name == "nt" else 130)
    say(command)
"""


@pytest.fixture
def log(tmp_path):
    store = ActivityStore(tmp_path / "data" / "activity.db")
    activity.configure(store)
    yield store
    activity.flush()
    activity.configure(None)


@pytest.fixture
def server(app, log, monkeypatch):  # noqa: F811
    s = make_registered(app)
    s.java = None
    monkeypatch.setattr(s, "build_command", lambda: [sys.executable, "-c", SERVER])
    sm._attach(s)  # pylint: disable=protected-access
    sm.set_player_tracking(s, False)
    sm.prefs.set(s.id, sm.UPNP_PREF, False)
    yield s
    sm._detach(s)  # pylint: disable=protected-access


def kinds(store) -> list[ActivityKind]:
    """What was logged, oldest first."""
    activity.flush()
    return [a.kind for a in reversed(store.latest(100))]


async def start(server):
    await sm.start_server(server)
    await wait_until(lambda: server.state is ServerState.RUNNING, 10)


async def ended(server):
    await wait_until(lambda: server.state is ServerState.STOPPED, 10)


# ------------------------------------------------------------------ store


def test_store_keeps_order_and_finds_the_last_run(log):
    log.add(K.SERVER_STARTED, "a", "A", ts=10)
    log.add(K.SERVER_CRASHED, "a", "A", "1", ts=20)
    log.add(K.SERVER_CRASHED, "b", "B", "1", ts=20)
    log.add(K.SERVER_STARTED, "b", "B", ts=30)
    log.add(K.BACKUP_CREATED, "a", "A", ts=40)
    assert [a.ts for a in log.latest(2)] == [40, 30]
    last = log.last_run_events()
    assert last["a"].kind is K.SERVER_CRASHED and last["b"].kind is K.SERVER_STARTED


def test_store_prunes_old_rows_and_skips_unknown_kinds(log):
    now = 100 * DAY
    log.add(K.SERVER_STARTED, "a", "A", ts=now - 31 * DAY)
    log.add(K.SERVER_STOPPED, "a", "A", ts=now - 29 * DAY)
    log.add("from_the_future", "a", "A", ts=now)
    log.dismiss(["old"], now - 8 * DAY)
    log.dismiss(["new"], now - 6 * DAY)
    assert log.dismissed(now) == {"new"}
    assert log.prune(now) == 1
    assert [a.kind for a in log.latest()] == [K.SERVER_STOPPED]


def test_record_never_raises_with_a_broken_database(tmp_path, make_server_like):
    path = tmp_path / "broken.db"
    path.write_text("this is not a database, but it is long enough to be read as one")
    activity.configure(ActivityStore(path))
    try:
        activity.record(K.SERVER_STARTED, make_server_like)
        activity.flush()
        activity.prune_old()
    finally:
        activity.configure(None)


@pytest.fixture
def make_server_like():
    class Server:  # what record() reads
        id, name = "x", "X"
    return Server()


# ---------------------------------------------------------------- crashes


async def test_normal_stop(server, log, app):  # noqa: F811
    await start(server)
    await sm.stop_server(server)
    # No "left": the server sent the player away
    assert kinds(log) == [K.SERVER_STARTED, K.SERVER_STOPPED]
    assert app.notifier.messages == []


async def test_stop_typed_in_game_is_not_a_crash(server, log, app):  # noqa: F811
    await start(server)
    await server.send_command("ingame-stop")
    await ended(server)
    assert kinds(log)[-1] is K.SERVER_STOPPED
    assert app.notifier.messages == []


@pytest.mark.parametrize("command", ["error", "report"])
async def test_crash_with_an_error_code_or_only_a_report(server, log, app, command):  # noqa: F811
    await start(server)
    await server.send_command(command)
    await ended(server)
    assert kinds(log) == [K.SERVER_STARTED, K.SERVER_CRASHED]
    assert app.notifier.messages == [("error", "Server 'Survival' crashed")]


async def test_crash_while_starting_exits_with_zero(server, log):
    """What Minecraft really does when its port is taken."""
    (server.server_dir / "port-taken").touch()
    await sm.start_server(server)
    await wait_until(lambda: server.returncode is not None, 10)
    assert server.returncode == 0
    assert kinds(log) == [K.SERVER_CRASHED]
    assert sm.use_times(server).last is None  # it never ran


async def test_an_old_report_is_not_a_new_crash(server, log):
    """Even when the server is started again right after the crash."""
    await start(server)
    await server.send_command("report")
    await ended(server)
    await start(server)
    await server.send_command("ingame-stop")
    await ended(server)
    assert kinds(log).count(K.SERVER_CRASHED) == 1 and kinds(log)[-1] is K.SERVER_STOPPED


async def test_killed_process_is_a_crash(server, log):
    await start(server)
    process = psutil.Process(server.pid)
    for child in process.children(recursive=True):  # the venv launcher on Windows
        child.kill()
    if process.is_running():
        try:
            process.kill()
        except psutil.NoSuchProcess:
            pass
    await ended(server)
    if os.name == "nt":
        assert kinds(log)[-1] is K.SERVER_CRASHED


async def test_closed_by_the_system_or_while_quitting_is_not_a_crash(server, log):
    await start(server)
    await server.send_command("interrupted")
    await ended(server)
    assert kinds(log)[-1] is K.SERVER_STOPPED

    await start(server)
    sm.begin_quit()
    await server.send_command("error")
    await ended(server)
    assert K.SERVER_CRASHED not in kinds(log)


def test_restart_with_automatic_java_is_not_a_crash(server):
    server._returncode = 1  # pylint: disable=protected-access
    server._exit_diagnosis = JavaExitDiagnosis(21, True)  # pylint: disable=protected-access
    assert not sm.is_crash(server, ServerState.STARTING)
    server._exit_diagnosis = JavaExitDiagnosis(21, False)  # pylint: disable=protected-access
    assert sm.is_crash(server, ServerState.STARTING)
    assert not sm.is_crash(server, ServerState.STOPPING)
    server._returncode = None  # pylint: disable=protected-access  # it never started
    assert not sm.is_crash(server, ServerState.STARTING)


# ------------------------------------------------------- players, operations


async def test_players_are_logged_and_chat_is_not(server, log):
    await start(server)
    await server.send_command("Steve joined the game")
    await server.send_command("<Steve> joined the game")
    await server.send_command("Steve left the game")
    await server.send_command("last")
    await wait_until(lambda: "last" in server.output[-1], 10)
    activity.flush()
    events = [(a.kind, a.detail) for a in reversed(log.latest())][1:]
    assert events == [(K.PLAYER_JOINED, "Steve"), (K.PLAYER_LEFT, "Steve")]
    await sm.stop_server(server)


@pytest.mark.parametrize("line, expected", [
    ("[10:00:00] [Server thread/INFO]: Steve joined the game", ("Steve", True)),
    ("[10:00:00 INFO]: \x1b[93mAlex left the game\x1b[m", ("Alex", False)),
    ("[10:00:00] [Server thread/INFO]: New (formerly known as Old) joined the game",
     ("New", True)),
    ("[10:00:00] [Server thread/INFO]: .Bedrock_1 joined the game", (".Bedrock_1", True)),
    ("[10:00:00] [Server thread/INFO]: <Steve> joined the game", None),
    ("[10:00:00] [Server thread/INFO]: [Not Secure] <Steve> joined the game", None),
    ("[10:00:00] [Server thread/INFO]: [Server] joined the game", None),
    ("[10:00:00] [Server thread/INFO]: * Steve joined the game", None),
])
def test_parse_join_leave(line, expected):
    assert players.parse_join_leave(line) == expected


async def test_operations_are_logged(app, log):  # noqa: F811
    source = make_paper(app)
    copy = await sm.clone_server(source, "Copy", 2, accept_eula=True)
    backup = await sm.backup_server(copy)
    await sm.restore_backup(copy, backup)
    assert kinds(log) == [K.SERVER_CREATED, K.BACKUP_CREATED, K.BACKUP_RESTORED]
    activity.record(K.PLAYER_JOINED, copy, "Steve")
    await sm.delete_server(copy, delete_files=True, delete_backups=True)
    activity.flush()
    # Its events are gone, player names included
    assert [(a.kind, a.server_name, a.detail) for a in log.latest()] == \
        [(K.SERVER_DELETED, "Copy", "")]


# -------------------------------------------------------------- last use


async def test_use_times_are_saved_and_not_cloned(server, log):
    del log
    before = int(time.time())
    await start(server)
    await sm.stop_server(server)
    times = sm.use_times(server)
    assert times.first is not None and times.first >= before and times.last == times.first
    (server.server_dir / "server.jar").touch()
    copy = await sm.clone_server(server, "Copy", 2, accept_eula=True)
    assert sm.use_times(copy) == sm.UseTimes()


def test_use_times_are_recovered_from_the_stats(app, tmp_path):  # noqa: F811
    used, fresh, known = (make_registered(app, i, i) for i in ("used", "fresh", "known"))
    sm.prefs.set(known.id, sm.FIRST_STARTED_PREF, 1)
    sm.prefs.set(known.id, sm.LAST_STARTED_PREF, 2)
    store = StatsStore(tmp_path / "stats.db")
    for server_id in ("used", "known", "deleted"):
        for ts in (100, 200, 300):
            store.record(StatsSample(server_id, ts, 0, 20, 1.0, 1.0))
    stats_history.configure(store)
    try:
        sm.recover_use_times()
    finally:
        stats_history.configure(None)
    assert sm.use_times(used) == sm.UseTimes(100, 300)
    assert sm.use_times(fresh) == sm.UseTimes()
    assert sm.use_times(known) == sm.UseTimes(1, 2)
    assert ("updated", "used") in app.events
