"""
Whitelist, operators and bans of a server, and the actions on its players.

Minecraft keeps these lists in three JSON files of the server folder
(:data:`FILES`). **While the server runs it holds them in memory and rewrites the
files on every change**, so a file edited meanwhile would be overwritten: a running
server is changed only with console commands (``op``, ``whitelist add``, ``ban``...),
which the server applies at once, saves itself and that also resolve the player's
UUID. A stopped server is changed by writing the files, which needs the UUID:
:func:`resolve_player` finds it (lists, ``usercache.json``, offline UUID, Mojang).
In any other state (starting, stopping, busy with a backup...) nothing is changed.

:func:`apply` is the single entry point the UI uses to change anything. Player
names stay on this PC: they are not sent with the telemetry nor written in the logs.

No UI toolkit here.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

import requests

from mcsc import MinecraftServer, ServerState

from mcsc_gui.core import activity, ansi
from mcsc_gui.core import server_manager as sm
from mcsc_gui.core.activity import ActivityKind
from mcsc_gui.telemetry import send_event_async

logger = logging.getLogger(__name__)

ListName = Literal["whitelist", "ops", "bans"]
FILES: dict[ListName, str] = {
    "whitelist": "whitelist.json",
    "ops": "ops.json",
    "bans": "banned-players.json",
}
USERCACHE = "usercache.json"
PROPERTIES = "server.properties"

NAME_PATTERN = re.compile(r"^[A-Za-z0-9_]{3,16}$")
MAX_REASON_LENGTH = 200
DEFAULT_OP_LEVEL = 4
OP_LEVELS = (1, 2, 3, 4)
BAN_SOURCE = "MCSC"
DEFAULT_BAN_REASON = "Banned by an operator."
BAN_DATE_FORMAT = "%Y-%m-%d %H:%M:%S %z"  # Minecraft's "yyyy-MM-dd HH:mm:ss Z"

MOJANG_PROFILE_URL = "https://api.mojang.com/users/profiles/minecraft/{name}"
LOOKUP_TIMEOUT = 5.0  # seconds

TELEMETRY_EVENT = "player_management"

# Console replies of a command that did nothing (vanilla, Paper, Forge)
_FAILURE_PATTERNS = (
    "That player does not exist",
    "No player was found",
    "Nothing changed",
    "Player is already whitelisted",
    "Player is not whitelisted",
    "Unknown or incomplete command",
    "Could not ",
)
_LOG_PREFIX = re.compile(r"^.*?\]: ")


class PlayerAction(StrEnum):
    """What the user can do on a player (the value is also the telemetry ``action``)."""

    KICK = "kick"
    OP = "op"
    DEOP = "deop"
    SET_OP_LEVEL = "op_level"
    BAN = "ban"
    PARDON = "pardon"
    WHITELIST_ADD = "whitelist_add"
    WHITELIST_REMOVE = "whitelist_remove"
    WHITELIST_ON = "whitelist_on"
    WHITELIST_OFF = "whitelist_off"


# Actions without a player name
TOGGLES = (PlayerAction.WHITELIST_ON, PlayerAction.WHITELIST_OFF)

_ACTIVITY: dict[PlayerAction, ActivityKind] = {
    PlayerAction.KICK: ActivityKind.PLAYER_KICKED,
    PlayerAction.OP: ActivityKind.PLAYER_OPPED,
    PlayerAction.DEOP: ActivityKind.PLAYER_DEOPPED,
    PlayerAction.BAN: ActivityKind.PLAYER_BANNED,
    PlayerAction.PARDON: ActivityKind.PLAYER_PARDONED,
    PlayerAction.WHITELIST_ADD: ActivityKind.WHITELIST_ADDED,
    PlayerAction.WHITELIST_REMOVE: ActivityKind.WHITELIST_REMOVED,
}


# ------------------------------------------------------------------ errors


class PlayerListError(Exception):
    """Base of the errors of this module."""


class InvalidPlayerNameError(PlayerListError):
    def __init__(self, name: str) -> None:
        super().__init__(f"Invalid player name: {name!r}")
        self.name = name


class PlayerNotFoundError(PlayerListError):
    def __init__(self, name: str) -> None:
        super().__init__(f"Player not found: {name!r}")
        self.name = name


class PlayerLookupError(PlayerListError):
    """The UUID of a player can't be found now (no internet, Mojang down)."""

    def __init__(self, name: str, reason: str = "") -> None:
        super().__init__(f"Can't look up player {name!r}: {reason}")
        self.name = name


class PlayersNotEditableError(PlayerListError):
    """The server is starting, stopping or busy: its players can't be changed now."""

    def __init__(self, server_id: str, state: str) -> None:
        super().__init__(f"Players of server {server_id} can't be changed now ({state})")
        self.server_id = server_id
        self.state = state


class PlayerListFileError(PlayerListError):
    """A list file is not valid JSON: it is never overwritten."""

    def __init__(self, filename: str, reason: str) -> None:
        super().__init__(f"Can't read {filename}: {reason}")
        self.filename = filename


# ------------------------------------------------------------------- model


@dataclass(frozen=True)
class ListedPlayer:
    """An entry of the whitelist, the operators or the bans."""

    name: str
    uuid: str = ""
    level: int | None = None  # operators
    reason: str | None = None  # bans
    source: str | None = None
    created: str | None = None
    expires: str | None = None


@dataclass(frozen=True)
class PlayerLists:
    whitelist: tuple[ListedPlayer, ...] = ()
    ops: tuple[ListedPlayer, ...] = ()
    bans: tuple[ListedPlayer, ...] = ()
    whitelist_enabled: bool = False
    op_level: int = DEFAULT_OP_LEVEL  # "op-permission-level" of server.properties
    errors: dict[str, str] = field(default_factory=dict)  # list name -> unreadable file

    def get(self, name: ListName) -> tuple[ListedPlayer, ...]:
        return getattr(self, name)

    def find(self, name: ListName, player: str) -> ListedPlayer | None:
        key = player.casefold()
        return next((p for p in self.get(name) if p.name.casefold() == key), None)

    def is_op(self, player: str) -> bool:
        return self.find("ops", player) is not None


def valid_name(name: str) -> bool:
    """A Java Edition player name: 3-16 letters, digits or underscores."""
    return bool(NAME_PATTERN.fullmatch(name or ""))


def offline_uuid(name: str) -> str:
    """UUID a server in offline mode gives a player (Java's ``nameUUIDFromBytes``)."""
    digest = hashlib.md5(f"OfflinePlayer:{name}".encode()).digest()
    return str(uuid.UUID(bytes=digest, version=3))


def _dashed(value: str) -> str:
    """``"069a79f4..."`` (Mojang, no dashes) -> ``"069a79f4-44e9-..."``."""
    return str(uuid.UUID(value))


def _sorted(players: list[ListedPlayer]) -> tuple[ListedPlayer, ...]:
    return tuple(sorted(players, key=lambda p: p.name.casefold()))


# ------------------------------------------------------------- read files


def _read_json(server: MinecraftServer, filename: str) -> list[dict[str, Any]]:
    """Entries of a list file (``[]`` if it doesn't exist). Raises :class:`PlayerListFileError`."""
    path = server.config_file_path(filename)
    if not path.is_file():
        return []
    try:
        data = server.read_config(filename)
    except (OSError, ValueError) as e:
        raise PlayerListFileError(filename, str(e)) from e
    if not isinstance(data, list):
        raise PlayerListFileError(filename, "not a list")
    return [entry for entry in data if isinstance(entry, dict)]


def _entry(data: dict[str, Any]) -> ListedPlayer | None:
    name = str(data.get("name") or "").strip()
    if not name:
        return None
    level = data.get("level")
    return ListedPlayer(
        name=name,
        uuid=str(data.get("uuid") or ""),
        level=level if isinstance(level, int) else None,
        reason=data.get("reason"),
        source=data.get("source"),
        created=data.get("created"),
        expires=data.get("expires"),
    )


def _properties(server: MinecraftServer) -> dict[str, str]:
    try:
        return dict(server.read_properties())
    except (OSError, ValueError) as e:
        logger.warning(f"Can't read server.properties of server {server.id}: {e}")
        return {}


def _op_level(properties: dict[str, str]) -> int:
    try:
        level = int(properties.get("op-permission-level", DEFAULT_OP_LEVEL))
    except ValueError:
        return DEFAULT_OP_LEVEL
    return level if level in OP_LEVELS else DEFAULT_OP_LEVEL


def load(server: MinecraftServer) -> PlayerLists:
    """The three lists and the whitelist switch. Blocking (small files)."""
    lists: dict[str, tuple[ListedPlayer, ...]] = {}
    errors: dict[str, str] = {}
    for list_name, filename in FILES.items():
        try:
            entries = [_entry(e) for e in _read_json(server, filename)]
        except PlayerListFileError as e:
            errors[list_name] = filename
            logger.warning(str(e))
            entries = []
        lists[list_name] = _sorted([e for e in entries if e is not None])
    properties = _properties(server)
    return PlayerLists(
        whitelist_enabled=properties.get("white-list", "").strip().lower() == "true",
        op_level=_op_level(properties),
        errors=errors,
        **lists,
    )


def mtimes(server: MinecraftServer) -> tuple[float, ...]:
    """Modification times of the list files and ``server.properties`` (0 if missing)."""
    times = []
    for filename in (*FILES.values(), PROPERTIES):
        try:
            times.append(os.stat(server.config_file_path(filename)).st_mtime)
        except OSError:
            times.append(0.0)
    return tuple(times)


# ------------------------------------------------------------ UUID lookup

_cache_lock = threading.Lock()
_lookup_cache: dict[str, tuple[str, str]] = {}  # casefold name -> (name, uuid), from Mojang


def forget_lookups() -> None:
    """Empty the session cache of the Mojang lookups (tests)."""
    with _cache_lock:
        _lookup_cache.clear()


def _mojang_lookup(name: str) -> tuple[str, str] | None:
    """``(name, uuid)`` of a Mojang account, ``None`` if there is none. Blocking.

    Raises :class:`PlayerLookupError` when Mojang can't be reached.
    """
    try:
        response = requests.get(MOJANG_PROFILE_URL.format(name=name), timeout=LOOKUP_TIMEOUT)
    except requests.RequestException as e:
        raise PlayerLookupError(name, type(e).__name__) from e
    if response.status_code in (204, 404):
        return None
    if response.status_code != 200:
        raise PlayerLookupError(name, f"HTTP {response.status_code}")
    try:
        data = response.json()
        return str(data["name"]), _dashed(str(data["id"]))
    except (ValueError, KeyError, TypeError) as e:
        raise PlayerLookupError(name, "unexpected answer") from e


def _usercache(server: MinecraftServer, name: str) -> tuple[str, str] | None:
    try:
        entries = _read_json(server, USERCACHE)
    except PlayerListFileError:
        return None
    key = name.casefold()
    for entry in entries:
        if str(entry.get("name", "")).casefold() == key and entry.get("uuid"):
            return str(entry["name"]), str(entry["uuid"])
    return None


def resolve_player(server: MinecraftServer, name: str, lists: PlayerLists | None = None, *,
                   lookup=_mojang_lookup) -> tuple[str, str]:
    """``(name as the server knows it, uuid)`` of a player, for a stopped server. Blocking.

    Looks, in order: in the three lists, in ``usercache.json`` (players who joined
    before), the offline UUID if ``online-mode=false``, then Mojang. Raises
    :class:`InvalidPlayerNameError`, :class:`PlayerNotFoundError` or
    :class:`PlayerLookupError`.
    """
    name = name.strip()
    if not valid_name(name):
        raise InvalidPlayerNameError(name)
    lists = lists if lists is not None else load(server)
    for list_name in FILES:
        known = lists.find(list_name, name)
        if known is not None and known.uuid:
            return known.name, known.uuid
    cached = _usercache(server, name)
    if cached is not None:
        return cached
    if _properties(server).get("online-mode", "true").strip().lower() == "false":
        return name, offline_uuid(name)
    key = name.casefold()
    with _cache_lock:
        hit = _lookup_cache.get(key)
    if hit is not None:
        return hit
    found = lookup(name)
    if found is None:
        raise PlayerNotFoundError(name)
    with _cache_lock:
        _lookup_cache[key] = found
    return found


# --------------------------------------------------------------- commands


def clean_reason(reason: str | None) -> str:
    """One line, no control characters, at most :data:`MAX_REASON_LENGTH` characters: a
    reason can't add a second console command."""
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", reason or "")
    return " ".join(text.split())[:MAX_REASON_LENGTH]


def command(action: PlayerAction, name: str = "", reason: str | None = None) -> str:
    """The console command of an action on a running server."""
    if action in TOGGLES:
        return "whitelist on" if action is PlayerAction.WHITELIST_ON else "whitelist off"
    if action is PlayerAction.SET_OP_LEVEL:
        raise ValueError("The level of an operator can't be changed while the server runs")
    if not valid_name(name):
        raise InvalidPlayerNameError(name)
    verb = {
        PlayerAction.KICK: "kick",
        PlayerAction.OP: "op",
        PlayerAction.DEOP: "deop",
        PlayerAction.BAN: "ban",
        PlayerAction.PARDON: "pardon",
        PlayerAction.WHITELIST_ADD: "whitelist add",
        PlayerAction.WHITELIST_REMOVE: "whitelist remove",
    }[action]
    text = f"{verb} {name}"
    if action in (PlayerAction.KICK, PlayerAction.BAN):
        reason = clean_reason(reason)
        if reason:
            text += f" {reason}"
    return text


def command_failure(line: str) -> str | None:
    """The message of a console line saying a command did nothing, ``None`` otherwise."""
    line = ansi.strip(line)
    if not any(pattern in line for pattern in _FAILURE_PATTERNS):
        return None
    return _LOG_PREFIX.sub("", line).strip() or None


# ------------------------------------------------------------- file edits


def _write(server: MinecraftServer, list_name: ListName, entries: list[dict[str, Any]]) -> None:
    server.server_dir.mkdir(parents=True, exist_ok=True)
    server.write_config(FILES[list_name], entries)


def _without(entries: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    key = name.casefold()
    return [e for e in entries if str(e.get("name", "")).casefold() != key]


def _has(entries: list[dict[str, Any]], name: str) -> bool:
    return len(_without(entries, name)) != len(entries)


def edit_files(server: MinecraftServer, action: PlayerAction, name: str = "", *,
               reason: str | None = None, level: int | None = None,
               lookup=_mojang_lookup, now: datetime | None = None) -> bool:
    """Apply an action to the files of a stopped server. Blocking.

    Returns False when there was nothing to change. Every other entry and key is
    kept as it is.
    """
    if action in TOGGLES:
        properties = _properties(server)
        value = "true" if action is PlayerAction.WHITELIST_ON else "false"
        if properties.get("white-list", "").strip().lower() == value:
            return False
        properties["white-list"] = value
        server.server_dir.mkdir(parents=True, exist_ok=True)
        server.write_properties(properties)
        return True
    if action is PlayerAction.KICK:
        raise PlayersNotEditableError(server.id, str(server.state))
    if not valid_name(name):
        raise InvalidPlayerNameError(name)

    list_name: ListName = {
        PlayerAction.OP: "ops", PlayerAction.DEOP: "ops", PlayerAction.SET_OP_LEVEL: "ops",
        PlayerAction.BAN: "bans", PlayerAction.PARDON: "bans",
        PlayerAction.WHITELIST_ADD: "whitelist", PlayerAction.WHITELIST_REMOVE: "whitelist",
    }[action]
    entries = _read_json(server, FILES[list_name])

    if action in (PlayerAction.DEOP, PlayerAction.PARDON, PlayerAction.WHITELIST_REMOVE):
        if not _has(entries, name):
            return False
        _write(server, list_name, _without(entries, name))
        return True

    if action is PlayerAction.SET_OP_LEVEL:
        if level not in OP_LEVELS:
            raise ValueError(f"Invalid operator level: {level!r}")
        key = name.casefold()
        changed = False
        for entry in entries:
            if str(entry.get("name", "")).casefold() == key and entry.get("level") != level:
                entry["level"] = level
                changed = True
        if changed:
            _write(server, list_name, entries)
        return changed

    if _has(entries, name):
        return False
    player_name, player_uuid = resolve_player(server, name, lookup=lookup)
    if action is PlayerAction.WHITELIST_ADD:
        entry: dict[str, Any] = {"uuid": player_uuid, "name": player_name}
    elif action is PlayerAction.OP:
        entry = {"uuid": player_uuid, "name": player_name,
                 "level": level if level in OP_LEVELS else _op_level(_properties(server)),
                 "bypassesPlayerLimit": False}
    else:  # BAN
        created = (now or datetime.now().astimezone()).strftime(BAN_DATE_FORMAT)
        entry = {"uuid": player_uuid, "name": player_name, "created": created,
                 "source": BAN_SOURCE, "expires": "forever",
                 "reason": clean_reason(reason) or DEFAULT_BAN_REASON}
    _write(server, list_name, [*entries, entry])
    return True


# ------------------------------------------------------------------ apply


def editable(server: MinecraftServer) -> bool:
    """True when the players of the server can be changed (running or stopped, idle)."""
    return server.state in (ServerState.RUNNING, ServerState.STOPPED) and not sm.is_busy(server)


async def apply(server: MinecraftServer, action: PlayerAction, name: str = "", *,
                reason: str | None = None, level: int | None = None,
                lookup=_mojang_lookup) -> bool:
    """Do ``action``: a console command if the server runs, a file edit if it is stopped.

    Returns False when a stopped server had nothing to change. Raises
    :class:`PlayersNotEditableError` in any other state, and the errors of
    :func:`resolve_player`.
    """
    name = name.strip()
    if not editable(server):
        raise PlayersNotEditableError(server.id, sm.server_operation(server) or str(server.state))
    running = server.state is ServerState.RUNNING
    if running:
        await server.send_command(command(action, name, reason))
        changed = True
    else:
        changed = await asyncio.to_thread(edit_files, server, action, name, reason=reason,
                                          level=level, lookup=lookup)
    logger.info(f"Player action {action} on server {server.id} "
                f"({'command' if running else 'file'}, changed={changed})")
    if changed:
        kind = _ACTIVITY.get(action)
        if kind is not None:
            activity.record(kind, server, name)
        try:
            await send_event_async(TELEMETRY_EVENT,
                                   details={"action": str(action), "running": running})
        except Exception as e:  # pylint: disable=broad-exception-caught
            logger.warning(f"Can't send telemetry event {TELEMETRY_EVENT}: {e}")
    return changed

