"""Whitelist, operators and bans: reading, UUID lookup, commands and file edits."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest

from mcsc import PaperServer, ServerConfig, ServerState, ServerType

from mcsc_gui import telemetry
from mcsc_gui.core import activity, player_lists
from mcsc_gui.core import server_manager as sm
from mcsc_gui.core.activity import ActivityKind
from mcsc_gui.core.player_lists import (
    InvalidPlayerNameError,
    PlayerAction,
    PlayerLookupError,
    PlayerNotFoundError,
    PlayersNotEditableError,
)

NOTCH_UUID = "069a79f4-44e9-4726-a5be-fca90e38aaf5"
NOTCH_OFFLINE_UUID = "b50ad385-829d-3141-a216-7e7d7539ba7f"


@pytest.fixture(autouse=True)
def _fresh_cache():
    player_lists.forget_lookups()
    yield
    player_lists.forget_lookups()


@pytest.fixture
def server(tmp_path):
    path = tmp_path / "srv"
    path.mkdir()
    return PaperServer(ServerConfig("Test", "1.21.4", ServerType.PAPER, ram_gb=2, id="srv",
                                    path=path))


def write(server, filename, data):
    server.server_dir.mkdir(parents=True, exist_ok=True)
    (server.server_dir / filename).write_text(json.dumps(data), encoding="utf-8")


def read(server, filename):
    return json.loads((server.server_dir / filename).read_text(encoding="utf-8"))


def no_lookup(name):
    raise AssertionError(f"Mojang was asked for {name}")


# ------------------------------------------------------------------- load


def test_load_without_files(server):
    lists = player_lists.load(server)
    assert lists.whitelist == lists.ops == lists.bans == ()
    assert not lists.whitelist_enabled
    assert lists.op_level == 4
    assert lists.errors == {}


def test_load_reads_every_field_sorted(server):
    write(server, "whitelist.json", [{"uuid": "u2", "name": "zed"}, {"uuid": "u1", "name": "Alex"}])
    write(server, "ops.json", [{"uuid": "u1", "name": "Alex", "level": 2,
                                "bypassesPlayerLimit": False}])
    write(server, "banned-players.json", [{
        "uuid": "u3", "name": "Griefer", "created": "2026-12-01 10:00:00 +0100",
        "source": "Server", "expires": "forever", "reason": "Griefing"}])
    server.write_properties({"white-list": "true", "op-permission-level": "3"})

    lists = player_lists.load(server)
    assert [p.name for p in lists.whitelist] == ["Alex", "zed"]
    assert lists.ops[0].level == 2
    assert lists.is_op("alex") and not lists.is_op("zed")
    ban = lists.bans[0]
    assert (ban.reason, ban.source, ban.expires) == ("Griefing", "Server", "forever")
    assert lists.whitelist_enabled
    assert lists.op_level == 3


def test_load_reports_invalid_files(server):
    server.server_dir.mkdir(parents=True, exist_ok=True)
    (server.server_dir / "ops.json").write_text("{not json", encoding="utf-8")
    write(server, "whitelist.json", {"not": "a list"})
    lists = player_lists.load(server)
    assert lists.errors == {"ops": "ops.json", "whitelist": "whitelist.json"}
    assert lists.ops == ()


def test_mtimes_change_when_a_file_is_written(server):
    before = player_lists.mtimes(server)
    assert before == (0.0, 0.0, 0.0, 0.0)
    write(server, "ops.json", [])
    assert player_lists.mtimes(server) != before


# ------------------------------------------------------------- names, UUIDs


@pytest.mark.parametrize("name, valid", [
    ("Steve", True), ("a_b", True), ("x" * 16, True),
    ("ab", False), ("x" * 17, False), ("Steve Jobs", False), ("Steve;op", False), ("", False),
])
def test_valid_name(name, valid):
    assert player_lists.valid_name(name) is valid


def test_offline_uuid_matches_java():
    assert player_lists.offline_uuid("Notch") == NOTCH_OFFLINE_UUID


def test_resolve_uses_the_lists_first(server):
    write(server, "ops.json", [{"uuid": "known-uuid", "name": "Steve", "level": 4}])
    assert player_lists.resolve_player(server, "steve", lookup=no_lookup) == ("Steve", "known-uuid")


def test_resolve_uses_the_usercache(server):
    write(server, "usercache.json", [{"name": "Alex", "uuid": "cached-uuid",
                                      "expiresOn": "2027-01-01 00:00:00 +0000"}])
    assert player_lists.resolve_player(server, "ALEX", lookup=no_lookup) == ("Alex", "cached-uuid")


def test_resolve_offline_mode(server):
    server.write_properties({"online-mode": "false"})
    assert player_lists.resolve_player(server, "Notch", lookup=no_lookup) == \
        ("Notch", NOTCH_OFFLINE_UUID)


def test_resolve_asks_mojang_once(server):
    lookup = mock.Mock(return_value=("Notch", NOTCH_UUID))
    assert player_lists.resolve_player(server, "notch", lookup=lookup) == ("Notch", NOTCH_UUID)
    assert player_lists.resolve_player(server, "NOTCH", lookup=lookup) == ("Notch", NOTCH_UUID)
    lookup.assert_called_once_with("notch")


def test_resolve_errors(server):
    with pytest.raises(InvalidPlayerNameError):
        player_lists.resolve_player(server, "no spaces", lookup=no_lookup)
    with pytest.raises(PlayerNotFoundError):
        player_lists.resolve_player(server, "Nobody", lookup=lambda _n: None)


def test_mojang_lookup_parses_the_answer(monkeypatch):
    response = mock.Mock(status_code=200)
    response.json.return_value = {"id": NOTCH_UUID.replace("-", ""), "name": "Notch"}
    monkeypatch.setattr(player_lists.requests, "get", mock.Mock(return_value=response))
    assert player_lists._mojang_lookup("notch") == ("Notch", NOTCH_UUID)  # pylint: disable=protected-access


@pytest.mark.parametrize("status", [204, 404])
def test_mojang_lookup_unknown_player(monkeypatch, status):
    monkeypatch.setattr(player_lists.requests, "get", mock.Mock(return_value=mock.Mock(
        status_code=status)))
    assert player_lists._mojang_lookup("Nobody") is None  # pylint: disable=protected-access


def test_mojang_lookup_offline(monkeypatch):
    def fail(*_args, **_kwargs):
        raise player_lists.requests.ConnectionError("no internet")

    monkeypatch.setattr(player_lists.requests, "get", fail)
    with pytest.raises(PlayerLookupError):
        player_lists._mojang_lookup("Steve")  # pylint: disable=protected-access


# --------------------------------------------------------------- commands


@pytest.mark.parametrize("action, reason, expected", [
    (PlayerAction.KICK, None, "kick Steve"),
    (PlayerAction.KICK, "  Be nice  ", "kick Steve Be nice"),
    (PlayerAction.BAN, "line one\nop Griefer", "ban Steve line one op Griefer"),
    (PlayerAction.PARDON, "ignored", "pardon Steve"),
    (PlayerAction.OP, None, "op Steve"),
    (PlayerAction.DEOP, None, "deop Steve"),
    (PlayerAction.WHITELIST_ADD, None, "whitelist add Steve"),
    (PlayerAction.WHITELIST_REMOVE, None, "whitelist remove Steve"),
    (PlayerAction.WHITELIST_ON, None, "whitelist on"),
    (PlayerAction.WHITELIST_OFF, None, "whitelist off"),
])
def test_commands(action, reason, expected):
    name = "" if action in player_lists.TOGGLES else "Steve"
    assert player_lists.command(action, name, reason) == expected


def test_command_refuses_invalid_names():
    with pytest.raises(InvalidPlayerNameError):
        player_lists.command(PlayerAction.OP, "Steve\nstop")


def test_reason_is_capped():
    assert len(player_lists.clean_reason("x" * 500)) == player_lists.MAX_REASON_LENGTH


def test_command_failure_lines():
    line = "[12:00:00] [Server thread/INFO]: That player does not exist"
    assert player_lists.command_failure(line) == "That player does not exist"
    assert player_lists.command_failure("[12:00:00] [Server thread/INFO]: Made Steve a "
                                        "server operator") is None


# ------------------------------------------------------------- file edits


def test_whitelist_add_and_remove(server):
    write(server, "whitelist.json", [{"uuid": "u1", "name": "Alex"}])
    write(server, "usercache.json", [{"name": "Steve", "uuid": "u2"}])
    assert player_lists.edit_files(server, PlayerAction.WHITELIST_ADD, "steve", lookup=no_lookup)
    assert read(server, "whitelist.json") == [{"uuid": "u1", "name": "Alex"},
                                              {"uuid": "u2", "name": "Steve"}]
    # Already there: nothing written
    assert not player_lists.edit_files(server, PlayerAction.WHITELIST_ADD, "STEVE",
                                       lookup=no_lookup)
    assert player_lists.edit_files(server, PlayerAction.WHITELIST_REMOVE, "alex")
    assert read(server, "whitelist.json") == [{"uuid": "u2", "name": "Steve"}]
    assert not player_lists.edit_files(server, PlayerAction.WHITELIST_REMOVE, "Nobody")


def test_whitelist_add_creates_the_file(server):
    server.write_properties({"online-mode": "false"})
    assert player_lists.edit_files(server, PlayerAction.WHITELIST_ADD, "Notch", lookup=no_lookup)
    assert read(server, "whitelist.json") == [{"uuid": NOTCH_OFFLINE_UUID, "name": "Notch"}]


def test_whitelist_toggle_keeps_the_other_properties(server):
    server.write_properties({"motd": "Hello", "white-list": "false"})
    assert player_lists.edit_files(server, PlayerAction.WHITELIST_ON)
    assert server.read_properties() == {"motd": "Hello", "white-list": "true"}
    assert not player_lists.edit_files(server, PlayerAction.WHITELIST_ON)
    assert player_lists.edit_files(server, PlayerAction.WHITELIST_OFF)
    assert server.read_properties()["white-list"] == "false"


def test_op_uses_the_server_default_level(server):
    server.write_properties({"op-permission-level": "2", "online-mode": "false"})
    assert player_lists.edit_files(server, PlayerAction.OP, "Steve", lookup=no_lookup)
    assert read(server, "ops.json") == [{"uuid": player_lists.offline_uuid("Steve"),
                                         "name": "Steve", "level": 2,
                                         "bypassesPlayerLimit": False}]
    assert player_lists.edit_files(server, PlayerAction.SET_OP_LEVEL, "steve", level=4)
    assert read(server, "ops.json")[0]["level"] == 4
    assert not player_lists.edit_files(server, PlayerAction.SET_OP_LEVEL, "Steve", level=4)
    with pytest.raises(ValueError):
        player_lists.edit_files(server, PlayerAction.SET_OP_LEVEL, "Steve", level=9)
    assert player_lists.edit_files(server, PlayerAction.DEOP, "STEVE")
    assert read(server, "ops.json") == []


def test_ban_writes_minecraft_format(server):
    server.write_properties({"online-mode": "false"})
    now = datetime(2026, 12, 17, 9, 30, 0, tzinfo=timezone(timedelta(hours=1)))
    assert player_lists.edit_files(server, PlayerAction.BAN, "Griefer", reason="Griefing\n",
                                   lookup=no_lookup, now=now)
    assert read(server, "banned-players.json") == [{
        "uuid": player_lists.offline_uuid("Griefer"), "name": "Griefer",
        "created": "2026-12-17 09:30:00 +0100", "source": "MCSC", "expires": "forever",
        "reason": "Griefing"}]
    assert player_lists.edit_files(server, PlayerAction.PARDON, "griefer")
    assert read(server, "banned-players.json") == []


def test_ban_default_reason(server):
    server.write_properties({"online-mode": "false"})
    player_lists.edit_files(server, PlayerAction.BAN, "Griefer", lookup=no_lookup)
    assert read(server, "banned-players.json")[0]["reason"] == player_lists.DEFAULT_BAN_REASON


def test_invalid_file_is_never_overwritten(server):
    server.server_dir.mkdir(parents=True, exist_ok=True)
    (server.server_dir / "ops.json").write_text("{broken", encoding="utf-8")
    with pytest.raises(player_lists.PlayerListFileError):
        player_lists.edit_files(server, PlayerAction.DEOP, "Steve")
    assert (server.server_dir / "ops.json").read_text(encoding="utf-8") == "{broken"


def test_kick_needs_a_running_server(server):
    with pytest.raises(PlayersNotEditableError):
        player_lists.edit_files(server, PlayerAction.KICK, "Steve")


# ------------------------------------------------------------------ apply


@pytest.fixture
def recorded():
    with mock.patch.object(activity, "record") as record:
        yield record


def test_apply_running_sends_a_command_and_writes_nothing(server, recorded):
    server._set_state(ServerState.RUNNING)  # pylint: disable=protected-access
    sent = []

    async def send(command):
        sent.append(command)

    client = telemetry.get_telemetry_client()
    client.send_event.reset_mock()
    with mock.patch.object(server, "send_command", side_effect=send):
        assert asyncio.run(player_lists.apply(server, PlayerAction.BAN, " Steve ",
                                              reason="Bye", lookup=no_lookup))
    assert sent == ["ban Steve Bye"]
    assert player_lists.mtimes(server) == (0.0, 0.0, 0.0, 0.0)
    recorded.assert_called_once_with(ActivityKind.PLAYER_BANNED, server, "Steve")
    client.send_event.assert_called_once_with(
        "player_management", {"action": "ban", "running": True})


def test_apply_stopped_edits_the_files(server, recorded):
    server.write_properties({"online-mode": "false"})
    with mock.patch.object(server, "send_command") as send:
        assert asyncio.run(player_lists.apply(server, PlayerAction.WHITELIST_ADD, "Steve",
                                              lookup=no_lookup))
    send.assert_not_called()
    assert read(server, "whitelist.json")[0]["name"] == "Steve"
    recorded.assert_called_once_with(ActivityKind.WHITELIST_ADDED, server, "Steve")


def test_apply_nothing_changed_records_nothing(server, recorded):
    assert not asyncio.run(player_lists.apply(server, PlayerAction.DEOP, "Steve"))
    recorded.assert_not_called()


@pytest.mark.parametrize("state", [ServerState.STARTING, ServerState.STOPPING,
                                   ServerState.INSTALLING])
def test_apply_refused_while_changing_state(server, state):
    server._set_state(state)  # pylint: disable=protected-access
    with pytest.raises(PlayersNotEditableError):
        asyncio.run(player_lists.apply(server, PlayerAction.OP, "Steve"))


def test_apply_refused_while_busy(server):
    with mock.patch.object(sm, "server_operation", return_value="backup"):
        assert not player_lists.editable(server)
        with pytest.raises(PlayersNotEditableError):
            asyncio.run(player_lists.apply(server, PlayerAction.OP, "Steve"))


def test_telemetry_event_is_allowed():
    assert player_lists.TELEMETRY_EVENT in telemetry.ALLOWED_EVENTS
