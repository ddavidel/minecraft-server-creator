"""
Bridge between the GUI and the pymcsc library (imported as ``mcsc``).

pymcsc owns everything about servers (registry, install, process, monitoring,
config files, backups). This module adds what the library deliberately leaves to
the app: the shared ``ServerManager`` instance, telemetry, translated labels and
errors, user notifications, the automatic backup policy and the servers
started automatically when the app opens (``auto_start``).

It must not import any UI toolkit: errors are reported through
:func:`mcsc_gui.core.notifier.get_notifier` and registry changes through the
``on_server_added`` / ``on_server_removed`` / ``on_server_updated`` callbacks;
backups through ``on_backups_changed``, mods/plugins through ``on_addons_changed`` and
running operations (backup, restore, clone, export...) through ``on_server_busy_changed``.
Callbacks may run in the asyncio bridge thread.

Backups, restore, export and import are done by pymcsc (archives in
``BACKUPS_DIR_PATH/<server id>/``); the app adds the automatic backup policy
(app-wide setting + per-server override in :mod:`mcsc_gui.core.server_prefs`),
retention, telemetry and notifications.

New servers are only registered when created: pymcsc downloads Java (Temurin
runtimes shared in ``JAVA_DIR_PATH``) and the server files on the first start,
in the ``INSTALLING`` state, writing the progress in the console. The app turns
the pymcsc events (installation finished, Java switched to automatic, Java too
old) into notifications and telemetry.

Mods (Forge, Fabric) and plugins (Paper), called "addons" in the code, are
``.jar`` files managed by pymcsc; the app runs the copies in a worker thread,
marks the server busy meanwhile and adds telemetry.
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import logging
import os
import sqlite3
import string
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcsc import (
    Addon,
    AddonError,
    AddonExistsError,
    AddonKind,
    AddonNotFoundError,
    AddonsNotSupportedError,
    ArchiveInfo,
    Backup,
    BackupError,
    BackupKind,
    BackupManifest,
    DetectedServer,
    JAVA_AUTO,
    DownloadError,
    EulaNotAcceptedError,
    IncompatibleBackupError,
    IncompatibleJavaError,
    InstallCancelledError,
    InvalidAddonError,
    InstallError,
    InsufficientDiskSpaceError,
    InvalidArchiveError,
    InvalidServerFolderError,
    JavaExitDiagnosis,
    JavaInstallFinished,
    JavaNotFoundError,
    JavaNotInstalledError,
    JavaRuntime,
    JavaSwitchedToAuto,
    JavaSwitchReason,
    MCSCError,
    MinecraftServer,
    ServerBusyError,
    ServerConfig,
    ServerEvent,
    ServerInstalled,
    ServerManager,
    ServerNotFoundError,
    ServerNotInstalledError,
    ServerNotRunningError,
    ServerRunningError,
    ServerState,
    ServerType,
    UnsupportedArchiveVersionError,
    UnsupportedPlatformError,
    UnsupportedVersionError,
    VersionNotFoundError,
    detect_server_folder,
    probe_java,
)
from mcsc.java import java_satisfies
from mcsc.manager import VERSION_CHANGE_MARKER
from mcsc.versions import minecraft_version, version_key

from mcsc_gui.config import settings as mcssettings
from mcsc_gui.core import activity, addon_catalog, external_access, modrinth, players, \
    port_mapping, ports, stats_history
from mcsc_gui.core.activity import ActivityKind
from mcsc_gui.core.notifier import get_notifier, notify_warning
from mcsc_gui.core.os_utils import folder_size, local_ip_address
from mcsc_gui.core.port_mapping import MappingState, MappingStatus
from mcsc_gui.core.ports import Endpoint, server_endpoint
from mcsc_gui.core.server_prefs import ServerPrefs
from mcsc_gui.core.translations import translate as _
from mcsc_gui.core.user_settings import (
    AUTO_BACKUP_POLICIES,
    DEFAULT_AUTO_BACKUP,
    DEFAULT_BACKUP_REMINDER_DAYS,
    DEFAULT_BACKUP_RETENTION,
    UserSettings,
)
from mcsc_gui.telemetry import get_telemetry_client, send_event_async

logger = logging.getLogger(__name__)


def _app_version() -> str | None:
    """App version written in backup manifests."""
    try:
        return importlib.metadata.version(mcssettings.PACKAGE_NAME)
    except importlib.metadata.PackageNotFoundError:
        return None


manager = ServerManager(
    mcssettings.SERVER_DIR_PATH,
    mcssettings.SERVERS_JSON_PATH,
    output_buffer=mcssettings.MAX_LOG_LINES,
    backups_dir=mcssettings.BACKUPS_DIR_PATH,
    java_dir=mcssettings.JAVA_DIR_PATH,
    app_version=_app_version(),
)

# Per-server app preferences (automatic backup override, auto start, player tracking)
prefs = ServerPrefs(mcssettings.SERVER_PREFS_PATH)

# Stats history for the trend charts (the database is opened on first use)
stats_history.configure(stats_history.StatsStore(mcssettings.STATS_DB_PATH))
# What happened to the servers, for the Dashboard (opened on first use too)
activity.configure(activity.ActivityStore(mcssettings.ACTIVITY_DB_PATH))

# Options for the "Server Type" selects: {0: "Vanilla", 1: "Paper", 2: "Forge"}
SERVER_TYPES: dict[int, str] = {int(t): t.label for t in ServerType}

STATE_LABELS: dict[ServerState, str] = {
    ServerState.STOPPED: "Stopped",
    ServerState.INSTALLING: "Installing",
    ServerState.STARTING: "Starting",
    ServerState.RUNNING: "Running",
    ServerState.STOPPING: "Stopping",
}

# A stopped server whose files are downloaded on its first start
NOT_INSTALLED_LABEL = "Not installed"
NOT_INSTALLED_REASON = "The server is not installed yet: start it once"

# Java used by a server (ServerConfig.java_path): "auto" (runtime downloaded by
# pymcsc for the Minecraft version), "java" (the one on PATH) or an executable
JAVA_MODE_AUTO = "auto"
JAVA_MODE_SYSTEM = "system"
JAVA_MODE_CUSTOM = "custom"
JAVA_MODES: tuple[str, ...] = (JAVA_MODE_AUTO, JAVA_MODE_SYSTEM, JAVA_MODE_CUSTOM)
JAVA_MODE_LABELS: dict[str, str] = {
    JAVA_MODE_AUTO: "Automatic (recommended)",
    JAVA_MODE_SYSTEM: "System Java",
    JAVA_MODE_CUSTOM: "Custom path",
}
SYSTEM_JAVA = "java"

# Per-server preference: start the server when the app opens
AUTO_START_PREF = "auto_start"
# Auto start: each server gets up to AUTO_START_WAIT seconds to finish starting
# before the next one starts
AUTO_START_WAIT = 120
AUTO_START_POLL = 0.5
# Per-server preference: read the online players through the Query protocol and
# keep enable-query/query.port on in server.properties (absent = on)
PLAYER_TRACKING_PREF = "player_tracking"
# Server prefs written by the app: when the server was started the first and the last time
FIRST_STARTED_PREF = "first_started"
LAST_STARTED_PREF = "last_started"
# Per-server preference: open the port on the router while the server runs (absent = on,
# unless the server doesn't verify its players: see upnp_enabled)
UPNP_PREF = "upnp"
# External port the router gave a server when its own was refused: [server port, external].
# Kept so that the address friends use stays the same
UPNP_PORT_PREF = "upnp_port"
# Servers being started by auto_start_servers (telemetry "trigger")
_auto_starting: set[str] = set()
# Servers whose current run reached STARTING ("server_start" sent once per run, even
# when a Java download goes STARTING -> INSTALLING -> STARTING)
_started_runs: set[str] = set()

# Where each server listens in its current (or last) run: server.properties may be edited
# while it runs, the port only changes at the next start
_run_endpoints: dict[str, Endpoint] = {}
# Servers between the choice of their port and the end of start_server
_claiming_port: set[str] = set()
_ports_lock = threading.Lock()  # one port is chosen at a time
# Seconds a port taken by something that isn't a server has to become free
PORT_RELEASE_WAIT = 1.0
# (server id, outcome of opening the port) already reported in the current run
_mapping_reported: set[tuple[str, MappingState]] = set()

# Automatic backup policy of a server: "default" follows the app setting
DEFAULT_POLICY = "default"
SERVER_BACKUP_POLICIES: tuple[str, ...] = (DEFAULT_POLICY, *AUTO_BACKUP_POLICIES)
BACKUP_POLICY_LABELS: dict[str, str] = {
    DEFAULT_POLICY: "Use app default",
    "never": "Never",
    "on_start": "When the server starts",
    "on_stop": "When the server stops",
}

BACKUP_KIND_LABELS: dict[BackupKind, str] = {
    BackupKind.MANUAL: "Manual",
    BackupKind.AUTOMATIC: "Automatic",
    BackupKind.BEFORE_RESTORE: "Before restore",
    BackupKind.BEFORE_UPGRADE: "Before upgrade",
    BackupKind.EXPORT: "Export",
}

# Operation name of a version update (the same as pymcsc's)
CHANGE_VERSION_OPERATION = "change version"
# Operation names of the mods/plugins changes (the app's own)
ADD_ADDONS_OPERATION = "add addons"
REMOVE_ADDON_OPERATION = "remove addon"
INSTALL_ADDONS_OPERATION = "install addons"
UPDATE_ADDONS_OPERATION = "update addons"

# What a busy server is doing (pymcsc operation names + the app's own)
OPERATION_LABELS: dict[str, str] = {
    "backup": "Backing up…",
    "restore": "Restoring…",
    "export": "Exporting…",
    "delete": "Deleting…",
    "delete backup": "Deleting…",
    "clone": "Cloning…",
    CHANGE_VERSION_OPERATION: "Updating version…",
    ADD_ADDONS_OPERATION: "Copying files…",
    REMOVE_ADDON_OPERATION: "Deleting…",
    INSTALL_ADDONS_OPERATION: "Installing from Modrinth…",
    UPDATE_ADDONS_OPERATION: "Updating from Modrinth…",
}

# Name of the mods/plugins section of a server, by what the server loads
ADDON_SECTION_TITLES: dict[AddonKind, str] = {
    AddonKind.MOD: "Mods",
    AddonKind.PLUGIN: "Plugins",
}


class CloneNotSupportedError(InvalidServerFolderError):
    """The server's folder can't be copied into a new server (e.g. legacy Forge layout)."""


# Messages without the placeholders, used when the error doesn't carry the values
_ERROR_FALLBACKS: dict[type[MCSCError], str] = {
    IncompatibleJavaError: "The configured Java is too old for this server. Choose automatic "
                           "Java in the server settings",
    JavaNotInstalledError: "The Java this server needs couldn't be downloaded. Check your "
                           "internet connection",
}

# Most specific first: the first matching type wins. Messages may use the error's
# attributes as placeholders ({required}, {found}): see error_message().
ERROR_MESSAGES: tuple[tuple[type[Exception], str], ...] = (
    (ServerBusyError, "Wait until the current operation on this server is finished"),
    (InvalidAddonError, "This file is not a valid .jar mod or plugin"),
    (AddonExistsError, "A file with the same name is already installed"),
    (AddonNotFoundError, "This file is not installed anymore"),
    (AddonsNotSupportedError, "This server type doesn't support mods or plugins"),
    (AddonError, "Can't change the mods or plugins of this server"),
    (EulaNotAcceptedError, "EULA not accepted"),
    (ServerNotInstalledError, NOT_INSTALLED_REASON),
    (ServerRunningError, "Can't do this while the server is running"),
    (ServerNotRunningError, "The server is not running"),
    (ServerNotFoundError, "Invalid server"),
    (InstallCancelledError, "Installation cancelled"),
    (IncompatibleJavaError, "Java {found} is too old: this server needs Java {required} or "
                            "newer. Choose automatic Java in the server settings"),
    (JavaNotInstalledError, "Java {required} is needed and couldn't be downloaded. Check your "
                            "internet connection"),
    (UnsupportedPlatformError, "Automatic Java is not available on this system: set the path "
                               "of a Java executable in the server settings"),
    (JavaNotFoundError, "Java not found. Choose automatic Java in the server settings"),
    (UnsupportedVersionError, "Unsupported Forge Version. THIS IS NOT A BUG!"),
    (VersionNotFoundError, "Version URL not found"),
    (DownloadError, "Download failed. Check your internet connection"),
    (InstallError, "Server installation failed"),
    (InsufficientDiskSpaceError, "Not enough disk space"),
    (UnsupportedArchiveVersionError, "This archive was created by a newer version of MCSC"),
    (InvalidArchiveError, "This file is not a valid MCSC backup or export"),
    (IncompatibleBackupError, "This backup belongs to a different server type"),
    (CloneNotSupportedError, "This server can't be cloned"),
    (InvalidServerFolderError, "This folder doesn't look like a Minecraft server"),
    (BackupError, "The backup operation failed"),
    (addon_catalog.UnknownServerVersionError,
     "The Minecraft version of this server is unknown: update the server first"),
    (addon_catalog.NoCompatibleVersionError, "No version compatible with this server: {names}"),
    (modrinth.ModrinthOfflineError, "Can't reach Modrinth. Check your internet connection"),
    (modrinth.ModrinthRateLimitError, "Too many requests to Modrinth. Try again in a minute"),
    (modrinth.ModrinthNotFoundError, "This project is not on Modrinth anymore"),
    (modrinth.ModrinthRetiredError, "Modrinth changed: update MCSC to keep using it"),
    (modrinth.ModrinthDownloadError, "The downloaded file is not the expected one: nothing "
                                     "was changed"),
    (modrinth.ModrinthError, "Modrinth is not working right now. Try again later"),
)

_attached: set[str] = set()

ServerCallback = Callable[[MinecraftServer], Any]
_added_callbacks: list[ServerCallback] = []
_removed_callbacks: list[ServerCallback] = []
_updated_callbacks: list[ServerCallback] = []
_busy_callbacks: list[ServerCallback] = []
_backups_callbacks: list[ServerCallback] = []
_addons_callbacks: list[ServerCallback] = []

# Operations started by the app, by server id ("backup", "restore", ...). pymcsc
# marks a server busy only once its worker runs; this covers the whole call.
_operations: dict[str, str] = {}
_operations_lock = threading.Lock()
# Automatic backups scheduled when a server stopped ("on_stop" policy)
_pending_backups: set[asyncio.Future] = set()


# --------------------------------------------------------------- callbacks


def on_server_added(callback: ServerCallback) -> None:
    """Call ``callback(server)`` after a server is created or registered."""
    _added_callbacks.append(callback)


def on_server_removed(callback: ServerCallback) -> None:
    """Call ``callback(server)`` after a server is deleted."""
    _removed_callbacks.append(callback)


def on_server_updated(callback: ServerCallback) -> None:
    """Call ``callback(server)`` after a server's settings (name, RAM, version) change."""
    _updated_callbacks.append(callback)


def on_server_busy_changed(callback: ServerCallback) -> None:
    """Call ``callback(server)`` when an operation (backup, restore...) starts or ends on a server."""
    _busy_callbacks.append(callback)


def on_backups_changed(callback: ServerCallback) -> None:
    """Call ``callback(server)`` after a backup of the server is created or deleted."""
    _backups_callbacks.append(callback)


def on_addons_changed(callback: ServerCallback) -> None:
    """Call ``callback(server)`` after mods/plugins of the server are added or removed."""
    _addons_callbacks.append(callback)


def remove_callback(callback: ServerCallback) -> None:
    """Unregister ``callback`` from every registry event."""
    for callbacks in (_added_callbacks, _removed_callbacks, _updated_callbacks,
                      _busy_callbacks, _backups_callbacks, _addons_callbacks):
        while callback in callbacks:
            callbacks.remove(callback)


def _fire(callbacks: list[ServerCallback], server: MinecraftServer) -> None:
    for callback in list(callbacks):
        try:
            callback(server)
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception(f"Server callback {callback!r} failed")


# ------------------------------------------------------------------ helpers


def status_label(state: ServerState) -> str:
    """Translated, display friendly server state."""
    return _(STATE_LABELS[ServerState(state)])


def server_status_label(server: MinecraftServer) -> str:
    """Like :func:`status_label`, but "Not installed" for a stopped server never started."""
    if server.state is ServerState.STOPPED and not server.installed:
        return _(NOT_INSTALLED_LABEL)
    return status_label(server.state)


def error_message(error: Exception) -> str:
    """Translated message for an error raised by pymcsc (or any other error).

    Placeholders of the message (``{required}``, ``{found}``) are filled from
    the error's attributes; if one is missing the generic message is used.
    """
    for error_type, message in ERROR_MESSAGES:
        if isinstance(error, error_type):
            params = {k: v for k, v in vars(error).items()
                      if not k.startswith("_") and v is not None}
            placeholders = {f for _t, f, _s, _c in string.Formatter().parse(message) if f}
            if placeholders - params.keys():
                return _(_ERROR_FALLBACKS.get(error_type, message))
            return _(message, **params)
    return str(error)


def server_operation(server: MinecraftServer) -> str | None:
    """Operation running on a server (``"backup"``, ``"restore"``...), ``None`` if idle."""
    with _operations_lock:
        operation = _operations.get(server.id)
    return operation or server.operation


def is_busy(server: MinecraftServer) -> bool:
    """True while a backup, restore, export, clone or delete runs on the server."""
    return server_operation(server) is not None


def activity_label(server: MinecraftServer) -> str | None:
    """Translated label of the running operation ("Backing up…"), ``None`` if idle."""
    operation = server_operation(server)
    if operation is None:
        return None
    return _(OPERATION_LABELS.get(operation, "Busy…"))


def any_operation_running() -> bool:
    """True while a backup, restore, export or delete runs, or an automatic backup is pending."""
    with _operations_lock:
        if _operations:
            return True
    return bool(_pending_backups) or bool(manager.busy_servers)


def can_start(server: MinecraftServer) -> bool:
    """True when the start button should be enabled."""
    return not server.is_active and not is_busy(server)


def can_stop(server: MinecraftServer) -> bool:
    """True when the stop button should be enabled (also to cancel an installation)."""
    return server.state in (ServerState.INSTALLING, ServerState.STARTING, ServerState.RUNNING)


def can_backup(server: MinecraftServer) -> bool:
    """True when backup, export and restore are possible (stopped, idle, installed server)."""
    return server.state is ServerState.STOPPED and not is_busy(server) and server.installed


def can_clone(server: MinecraftServer) -> bool:
    """True when the server can be cloned (stopped, idle and installed)."""
    return server.state is ServerState.STOPPED and not is_busy(server) and server.installed


def can_delete(server: MinecraftServer) -> bool:
    """True when the server can be deleted (stopped and idle)."""
    return server.state is ServerState.STOPPED and not is_busy(server)


def clone_block_reason(server: MinecraftServer) -> str | None:
    """Why the server can't be cloned now (translated), ``None`` if it can."""
    if is_busy(server):
        return activity_label(server)
    if server.state is not ServerState.STOPPED:
        return _("Stop the server to clone it")
    if not server.installed:
        return _(NOT_INSTALLED_REASON)
    return None


def delete_block_reason(server: MinecraftServer) -> str | None:
    """Why the server can't be deleted now (translated), ``None`` if it can."""
    if is_busy(server):
        return activity_label(server)
    if not can_delete(server):
        return _("Stop the server to delete it")
    return None


def backup_kind_label(kind: BackupKind | str) -> str:
    """Translated, display friendly backup kind."""
    return _(BACKUP_KIND_LABELS.get(BackupKind(kind), str(kind)))


def telemetry_details(server: MinecraftServer) -> dict[str, Any]:
    """Server info sent with telemetry events (same keys as the legacy settings, no local paths)."""
    config = server.config
    return {
        "uuid": config.id,
        "name": config.name,
        "version": config.version,
        "jar_type": int(config.server_type),
        "dedicated_ram": config.ram_gb,
        "port": config.port,
    }


def notify_error(error: Exception) -> None:
    """Show a translated error notification through the registered notifier."""
    get_notifier().error(error_message(error))


async def _send_event(event: str, details: dict[str, Any]) -> None:
    """Telemetry that never breaks the operation it reports."""
    try:
        await send_event_async(event, details=details)
    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.warning(f"Can't send telemetry event {event}: {e}")


def _send_event_in_background(event: str, details: dict[str, Any]) -> None:
    """Telemetry from any thread, without waiting for it (e.g. from a download worker)."""
    def send() -> None:
        try:
            get_telemetry_client().send_event(event, details)
        except Exception as e:  # pylint: disable=broad-exception-caught
            logger.warning(f"Can't send telemetry event {event}: {e}")

    threading.Thread(target=send, name=f"telemetry-{event}", daemon=True).start()


# --------------------------------------------------------------- lifecycle


def is_new_run(server: MinecraftServer, old: ServerState | str, new: ServerState | str) -> bool:
    """True when a state change starts a new run whose console starts empty.

    That is leaving ``STOPPED``, except for the automatic restart with the
    automatic Java (the console keeps the error that caused it).
    """
    if ServerState(old) is not ServerState.STOPPED or ServerState(new) is ServerState.STOPPED:
        return False
    diagnosis = server.exit_diagnosis
    return not (diagnosis is not None and diagnosis.restarted)


async def _on_state_change(server: MinecraftServer, old: ServerState, new: ServerState) -> None:
    """Server state listener: players and stats tracking, start/stop telemetry and the
    "on stop" automatic backup.

    An installation that fails or is cancelled (``INSTALLING -> STOPPED``) is not
    a run: no ``server_stop`` and no automatic backup.
    """
    if new is ServerState.RUNNING:
        players.start_tracking(server, use_query=player_tracking_enabled(server))
        stats_history.start_recording(server)
    elif new in (ServerState.STOPPING, ServerState.STOPPED):
        players.stop_tracking(server.id)
        stats_history.stop_recording(server.id)

    if old is ServerState.STOPPED:
        _started_runs.discard(server.id)  # a new run (or installation) begins
    if new is ServerState.STARTING and server.id not in _started_runs:
        _started_runs.add(server.id)
        details = telemetry_details(server)
        if server.id in _auto_starting:
            details["trigger"] = "auto"
        await send_event_async("server_start", details=details)
    elif new is ServerState.STOPPED and old is not ServerState.STOPPED:
        if server.id not in _started_runs:
            return
        _started_runs.discard(server.id)
        diagnosis = server.exit_diagnosis
        restarting = diagnosis is not None and diagnosis.restarted
        if effective_backup_policy(server) == "on_stop" and server.installed \
                and not restarting:
            _schedule_auto_backup(server)
        await send_event_async("server_stop", details=telemetry_details(server))


# Exit codes of a process closed from outside together with its console or the OS session
# (Ctrl+C, log off, shutdown): not a crash. Windows, then POSIX signals and their shell form.
_INTERRUPTED_CODES = frozenset({0xC000013A, -2, -15, 130, 143})
CRASH_REPORTS_DIR = "crash-reports"

# Server id -> the crash reports it already had when its process was started
_old_crash_reports: dict[str, set[str]] = {}
_reached_running: set[str] = set()  # servers whose current run got past the startup
_quitting = False


def begin_quit() -> None:
    """The app (or the OS session) is closing: from now on a server that ends is no crash."""
    global _quitting  # pylint: disable=global-statement
    _quitting = True


def _crash_reports(server: MinecraftServer) -> set[str]:
    try:
        return set(os.listdir(server.server_dir / CRASH_REPORTS_DIR))
    except OSError:  # no crash so far
        return set()


def is_crash(server: MinecraftServer, old: ServerState) -> bool:
    """True if the server, just ``STOPPED`` after ``old``, crashed.

    Nobody asked it to stop, and it exited with an error or saved a crash report:
    Minecraft often saves the report and then exits with code 0. Call it in a state
    listener that is not a coroutine: a restart clears the exit code.
    """
    if _quitting or ServerState(old) not in (ServerState.STARTING, ServerState.RUNNING):
        return False
    diagnosis = server.exit_diagnosis
    if diagnosis is not None and diagnosis.restarted:
        return False
    code = server.returncode
    if code is None or code in _INTERRUPTED_CODES:  # None: the process never started
        return False
    return code != 0 or bool(_crash_reports(server) - _old_crash_reports.get(server.id, set()))


def _track_run(server: MinecraftServer, old: ServerState, new: ServerState) -> None:
    """State listener: activity log, last use of the server and crashes.

    Not a coroutine on purpose, see :func:`is_crash`.
    """
    if new is ServerState.STARTING:
        _old_crash_reports[server.id] = _crash_reports(server)
    elif new is ServerState.RUNNING:
        _reached_running.add(server.id)
        _remember_use(server)
        activity.record(ActivityKind.SERVER_STARTED, server)
    elif new is ServerState.STOPPED:
        ran = server.id in _reached_running
        _reached_running.discard(server.id)
        if is_crash(server, old):
            logger.warning(f"Server {server.id} crashed (exit code {server.returncode})")
            activity.record(ActivityKind.SERVER_CRASHED, server, str(server.returncode))
            if server.exit_diagnosis is None:  # else the Java problem was already reported
                get_notifier().error(_("Server '{name}' crashed", name=server.name))
        elif ran:
            activity.record(ActivityKind.SERVER_STOPPED, server)


def _sync_router_port(server: MinecraftServer, _old: ServerState, new: ServerState) -> None:
    """State listener: the port is open on the router only in ``RUNNING``.

    Not a coroutine on purpose: the request is made in the same step as the state
    change, whatever the other listeners are waiting for.
    """
    if new is ServerState.RUNNING:
        if upnp_enabled(server):
            _open_router_port(server)
        return
    port_mapping.request_close(server.id)
    external_access.forget_check(server.id)


def java_switch_message(server: MinecraftServer, event: JavaSwitchedToAuto) -> str:
    """Translated notification for a server moved to the automatic Java."""
    if event.reason is JavaSwitchReason.CLASS_VERSION:
        return _("Server '{name}' needs Java {required}: it was moved to automatic Java "
                 "and restarted", name=server.name, required=event.required)
    if event.reason is JavaSwitchReason.MISSING or event.found is None:
        return _("The Java of server '{name}' was not found: it now uses automatic Java "
                 "(Java {required})", name=server.name, required=event.required)
    return _("Java {found} is too old for server '{name}': it now uses automatic Java "
             "(Java {required})", name=server.name, found=event.found,
             required=event.required)


async def _on_server_event(server: MinecraftServer, event: ServerEvent) -> None:
    """pymcsc event listener: installation, Java changes and diagnosis (notifications,
    telemetry and UI refresh)."""
    if isinstance(event, ServerInstalled):
        _fire(_updated_callbacks, server)
        details = {
            **telemetry_details(server),
            "success": event.success,
            "duration_s": round(event.duration_s, 1),
        }
        if event.error is not None:
            details["error"] = type(event.error).__name__
        await _send_event("server_install", details)
    elif isinstance(event, JavaSwitchedToAuto):
        _fire(_updated_callbacks, server)
        notify_warning(java_switch_message(server, event))
        await _send_event("java_switched_to_auto", {
            **telemetry_details(server),
            "reason": str(event.reason),
            "required": event.required,
            "found": event.found,
        })
    elif isinstance(event, JavaExitDiagnosis) and not event.restarted:
        # Already on automatic Java (or no Java manager): nothing more MCSC can do
        get_notifier().error(_("Server '{name}' needs Java {required} or newer to start",
                               name=server.name, required=event.required))


def _on_java_installed(event: JavaInstallFinished) -> None:
    """JavaManager listener (download worker thread): ``java_install`` telemetry."""
    _send_event_in_background("java_install", {
        "major": event.major,
        "feature": event.feature,
        "os": event.os,
        "arch": event.arch,
        "success": event.success,
        "duration_s": round(event.duration_s, 1),
    })


manager.java.add_install_listener(_on_java_installed)


def _on_output(server: MinecraftServer, line: str) -> None:
    """Output listener: a player joined or left, log it and read the players again now."""
    event = players.parse_join_leave(line)
    if event is None:
        return
    players.poke(server.id)
    name, joined = event
    if joined:
        activity.record(ActivityKind.PLAYER_JOINED, server, name)
    elif server.state is ServerState.RUNNING:  # a server that stops sends everybody away
        activity.record(ActivityKind.PLAYER_LEFT, server, name)


def _attach(server: MinecraftServer) -> MinecraftServer:
    """Register the app listeners on a server (once)."""
    if server.id not in _attached:
        server.add_state_listener(_track_run)
        server.add_state_listener(_sync_router_port)
        server.add_state_listener(_on_state_change)
        server.add_output_listener(_on_output)
        server.add_event_listener(_on_server_event)
        _attached.add(server.id)
    return server


def _detach(server: MinecraftServer) -> None:
    _attached.discard(server.id)
    for remove, listener in ((server.remove_state_listener, _track_run),
                             (server.remove_state_listener, _sync_router_port),
                             (server.remove_state_listener, _on_state_change),
                             (server.remove_output_listener, _on_output),
                             (server.remove_event_listener, _on_server_event)):
        try:
            remove(listener)
        except ValueError:
            pass


def load_servers() -> list[MinecraftServer]:
    """Load the servers registry (also reads the legacy servers.json format)."""
    logger.info("Loading servers...")
    servers = manager.load()
    for server in servers:
        _attach(server)
    return servers


def cleanup_temporary_files() -> None:
    """Remove leftovers of interrupted backups, restores, imports and version updates
    (call at startup). Never raises.

    pymcsc rolls back an interrupted version update (or completes it, if the
    registry had already been saved with the new version).
    """
    try:
        removed = manager.cleanup_temporary_files()
    except Exception:  # pylint: disable=broad-exception-caught
        logger.exception("Can't clean up the temporary backup files")
        return
    if removed:
        logger.info(f"Removed {len(removed)} leftover temporary files")
    for path in removed:
        if path.name == VERSION_CHANGE_MARKER:
            logger.warning(f"Recovered the interrupted version update of {path.parent}")


def register_server(config: ServerConfig) -> MinecraftServer:
    """Register an already installed server (used by the legacy migration)."""
    server = _attach(manager.register(config))
    _fire(_added_callbacks, server)
    return server


def get_servers() -> list[MinecraftServer]:
    """All registered servers."""
    return manager.servers


def find_server(uuid: str) -> MinecraftServer | None:
    """Server with the given id, ``None`` if it doesn't exist."""
    return manager.find(uuid)


def any_server_active() -> bool:
    """True if at least one server process is alive or a server is installing."""
    return bool(manager.active_servers)


def preload_versions() -> None:
    """Fetch the version lists at startup, so dialogs open instantly. Never raises."""
    try:
        manager.catalog.load()
    except MCSCError as e:
        logger.warning(f"Can't load server versions: {e}")


def get_versions(server_type: int | ServerType) -> list[str]:
    """Available versions for a server type, newest first (``[]`` if they can't be loaded)."""
    try:
        return manager.catalog.versions(
            ServerType(server_type),
            stable_only=mcssettings.JAR_VERSIONS_FILTER == "stable",
        )
    except MCSCError as e:
        logger.warning(f"Can't load versions for server type {server_type}: {e}")
        return []


async def create_server(
    name: str,
    version: str,
    server_type: int | ServerType,
    ram_gb: int,
    accept_eula: bool,
) -> MinecraftServer:
    """Register a new server. Instant: its files (and Java, if needed) are downloaded
    by pymcsc on the first start, with the progress in the console. It gets a port no
    other server uses."""
    name = (name or "").strip()
    if not name:
        raise ValueError(_("Server name can't be empty"))
    if not version:
        raise ValueError(_("Server version can't be empty"))

    logger.info(f"Creating server {name!r} ({version})...")
    port = await asyncio.to_thread(_new_server_port)
    server = await manager.create_async(
        name,
        version,
        ServerType(server_type),
        accept_eula=accept_eula,
        ram_gb=int(ram_gb),
        port=port,
    )
    _attach(server)
    activity.record(ActivityKind.SERVER_CREATED, server)
    _fire(_added_callbacks, server)
    await send_event_async("server_create", details=telemetry_details(server))
    return server


def update_server(server: MinecraftServer, name: str, ram_gb: int,
                  auto_backup: str | None = None, auto_start: bool | None = None,
                  player_tracking: bool | None = None, java_path: str | None = None) -> None:
    """Change a server's editable settings and persist them. Blocking (it may run Java).

    ``auto_backup`` (one of :data:`SERVER_BACKUP_POLICIES`) is the server's
    automatic backup override, ``auto_start`` whether it starts when the app
    opens, ``player_tracking`` whether the app turns Query on to read the
    online players and ``java_path`` the Java to use (``"auto"``, ``"java"``
    or an executable, checked with :func:`check_java`); ``None`` leaves them
    unchanged.
    """
    name = (name or "").strip()
    if not name:
        raise ValueError(_("Server name can't be empty"))
    if java_path is not None and java_path != server.config.java_path:
        if server.is_active:
            raise ServerRunningError(f"Can't change the Java of server {server.name!r} "
                                     f"while it's {server.state}")
        if java_path != JAVA_AUTO:
            check_java(server, java_path)
        server.config.java_path = java_path
    if auto_backup is not None:
        set_server_backup_policy(server, auto_backup)
    if auto_start is not None:
        prefs.set(server.id, AUTO_START_PREF, True if auto_start else None)
    if player_tracking is not None:
        prefs.set(server.id, PLAYER_TRACKING_PREF, None if player_tracking else False)
    server.config.name = name
    server.config.ram_gb = int(ram_gb)
    manager.save()
    _fire(_updated_callbacks, server)


async def delete_server(server: MinecraftServer, delete_files: bool,
                        delete_backups: bool = False) -> None:
    """Unregister a stopped server, optionally deleting its folder and its backups."""
    _check_idle(server)
    details = telemetry_details(server)
    manager.delete(server, delete_files=delete_files, delete_backups=delete_backups)
    prefs.remove(server.id)
    _detach(server)
    port_mapping.request_close(server.id)  # already closed: it's stopped
    external_access.forget_check(server.id)
    _run_endpoints.pop(server.id, None)
    _old_crash_reports.pop(server.id, None)
    activity.record_deleted(server)
    store = stats_history.get_store()
    if store is not None:
        try:
            await asyncio.to_thread(store.remove_server, server.id)
        except Exception as e:  # pylint: disable=broad-exception-caught
            logger.warning(f"Can't delete the stats history of server {server.id}: {e}")
    _fire(_removed_callbacks, server)
    await send_event_async("server_delete", details=details)


async def start_server(server: MinecraftServer) -> None:
    """Start a server, notifying the user on failure.

    A server never started is installed first (Java and server files, in the
    ``INSTALLING`` state): this returns once the process is spawned, or when
    the installation fails or is cancelled with :func:`stop_server` (not
    reported: the user asked for it).

    With the "on start" automatic backup policy the server is backed up first
    (if installed); a failed backup is only a warning, the server starts
    anyway. A busy server (backup, restore, clone...) is never started.

    If its port is taken the server moves to a free one first (:func:`claim_port`).
    """
    operation = server_operation(server)
    if operation is not None:
        notify_error(ServerBusyError(f"Server {server.name!r} is busy ({operation} in progress)"))
        return
    if not server.is_active and not is_busy(server) and server.installed \
            and effective_backup_policy(server) == "on_start":
        await auto_backup(server)
    try:
        if not server.is_active:
            await _claim_port(server)
        if not server.is_active and player_tracking_enabled(server):
            await _enable_query(server)
        await server.start()
    except InstallCancelledError:
        logger.info(f"Start of server {server.id} cancelled")
    except MCSCError as e:
        logger.error(f"Can't start server {server.id}: {e}")
        notify_error(e)
    finally:
        _claiming_port.discard(server.id)  # from now on its state says if it's in use


async def stop_server(server: MinecraftServer) -> None:
    """Gracefully stop a server (killed after the timeout), notifying the user on failure."""
    if not server.is_active:
        return
    try:
        await server.stop(mcssettings.SERVER_STOP_TIMEOUT)
    except MCSCError as e:
        logger.error(f"Can't stop server {server.id}: {e}")
        notify_error(e)


async def send_command(server: MinecraftServer, command: str) -> None:
    """Send a console command; "stop" goes through :func:`stop_server`."""
    command = command.strip()
    if not command:
        return
    if command == server.STOP_COMMAND:
        await stop_server(server)
        return
    try:
        await server.send_command(command)
    except (MCSCError, ConnectionError) as e:
        notify_error(e)


async def stop_all_servers() -> None:
    """Stop every running server, then wait for their ports to be closed on the router
    (bounded) and for their "on stop" automatic backups."""
    logger.info("Stopping all servers...")
    try:
        await manager.stop_all(mcssettings.SERVER_STOP_TIMEOUT)
        await asyncio.sleep(0)  # let the state listeners schedule the post-stop backups
    finally:
        await port_mapping.close_all(mcssettings.PORT_CLOSE_TIMEOUT)
    await wait_pending_backups()


def config_file_exists(server: MinecraftServer, filename: str) -> bool:
    """True if an editable config file exists in the server folder."""
    try:
        return server.config_file_path(filename).is_file()
    except ValueError:
        return False


# ------------------------------------------------------------------ backups


def _check_idle(server: MinecraftServer) -> None:
    operation = server_operation(server)
    if operation is not None:
        raise ServerBusyError(f"Server {server.name!r} is busy ({operation} in progress)")


@contextmanager
def _operation(server: MinecraftServer, name: str) -> Iterator[None]:
    """Mark ``server`` busy with ``name`` for the app (one operation per server)."""
    with _operations_lock:
        current = _operations.get(server.id) or server.operation
        if current is not None:
            raise ServerBusyError(f"Server {server.name!r} is busy ({current} in progress)")
        _operations[server.id] = name
    _fire(_busy_callbacks, server)
    try:
        yield
    finally:
        with _operations_lock:
            _operations.pop(server.id, None)
        _fire(_busy_callbacks, server)


def _settings() -> dict[str, Any]:
    """The current user settings (re-read, so changes apply without a restart)."""
    return UserSettings().user_settings


def app_backup_policy() -> str:
    """App-wide automatic backup policy: "never", "on_start" or "on_stop"."""
    value = _settings().get("auto_backup", DEFAULT_AUTO_BACKUP)
    return value if value in AUTO_BACKUP_POLICIES else DEFAULT_AUTO_BACKUP


def backup_retention() -> int:
    """How many automatic backups are kept per server (0 = unlimited)."""
    try:
        return max(0, int(_settings().get("backup_retention", DEFAULT_BACKUP_RETENTION)))
    except (TypeError, ValueError):
        return DEFAULT_BACKUP_RETENTION


def backup_reminder_days(settings: dict[str, Any] | None = None) -> int:
    """Age in days of a backup that the Dashboard reports as old (0 = never)."""
    settings = _settings() if settings is None else settings
    try:
        return max(0, int(settings.get("backup_reminder_days", DEFAULT_BACKUP_REMINDER_DAYS)))
    except (TypeError, ValueError):
        return DEFAULT_BACKUP_REMINDER_DAYS


def server_backup_policy(server: MinecraftServer) -> str:
    """The server's own policy: "default" (follow the app) or an override."""
    value = prefs.get(server.id, "auto_backup", DEFAULT_POLICY)
    return value if value in SERVER_BACKUP_POLICIES else DEFAULT_POLICY


def set_server_backup_policy(server: MinecraftServer, policy: str) -> None:
    """Set the server's automatic backup override ("default" removes it)."""
    if policy not in SERVER_BACKUP_POLICIES:
        raise ValueError(f"Invalid backup policy: {policy!r}")
    prefs.set(server.id, "auto_backup", None if policy == DEFAULT_POLICY else policy)


def effective_backup_policy(server: MinecraftServer) -> str:
    """The policy that applies to the server: its override, else the app setting."""
    policy = server_backup_policy(server)
    return app_backup_policy() if policy == DEFAULT_POLICY else policy


# ---------------------------------------------------------- auto start


@dataclass(frozen=True)
class UseTimes:
    """When a server was started the first and the last time (unix time, ``None``: never)."""

    first: int | None = None
    last: int | None = None


def use_times(server: MinecraftServer) -> UseTimes:
    first, last = prefs.get(server.id, FIRST_STARTED_PREF), prefs.get(server.id, LAST_STARTED_PREF)
    if not isinstance(first, int) or not isinstance(last, int):
        return UseTimes()
    return UseTimes(first, last)


def _remember_use(server: MinecraftServer) -> None:
    now = int(time.time())
    try:
        if use_times(server).first is None:
            prefs.set(server.id, FIRST_STARTED_PREF, now)
        prefs.set(server.id, LAST_STARTED_PREF, now)
    except OSError as e:
        logger.warning(f"Can't save the last use of server {server.id}: {e}")


def recover_use_times() -> None:
    """Servers used before the app remembered it: take the times from the stats history.
    Blocking, never raises (call it at startup)."""
    store = stats_history.get_store()
    missing = [s for s in get_servers() if use_times(s).last is None]
    if store is None or not missing:
        return
    try:
        bounds = store.time_bounds()
        for server in missing:
            if server.id in bounds and use_times(server).last is None:
                first, last = bounds[server.id]
                prefs.set(server.id, FIRST_STARTED_PREF, first)
                prefs.set(server.id, LAST_STARTED_PREF, last)
                _fire(_updated_callbacks, server)
    except (OSError, sqlite3.Error) as e:
        logger.warning(f"Can't read the last use of the servers: {e}")


def server_auto_start(server: MinecraftServer) -> bool:
    """True if the server starts automatically when the app opens."""
    return prefs.get(server.id, AUTO_START_PREF, False) is True


def set_server_auto_start(server: MinecraftServer, enabled: bool) -> None:
    """Turn the server's auto start on or off (and notify the UI)."""
    prefs.set(server.id, AUTO_START_PREF, True if enabled else None)
    _fire(_updated_callbacks, server)


# ---------------------------------------------------------- player tracking


def player_tracking_enabled(server: MinecraftServer) -> bool:
    """True if the app turns Query on for the server (the default)."""
    return prefs.get(server.id, PLAYER_TRACKING_PREF, True) is not False


def set_player_tracking(server: MinecraftServer, enabled: bool) -> None:
    """Turn player tracking on or off; it applies at the next start."""
    prefs.set(server.id, PLAYER_TRACKING_PREF, None if enabled else False)
    _fire(_updated_callbacks, server)


def manages_query_keys(server: MinecraftServer, filename: str) -> bool:
    """True if the app rewrites enable-query/query.port of this file at every start."""
    return filename == "server.properties" and player_tracking_enabled(server)


async def _enable_query(server: MinecraftServer) -> None:
    """Turn Query on in server.properties before a start. Never raises."""
    try:
        await asyncio.to_thread(players.ensure_query_enabled, server)
    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.warning(f"Can't enable the query protocol of server {server.id}: {e}")


# ---------------------------------------------------------- game port


def current_endpoint(server: MinecraftServer) -> Endpoint:
    """Where the server listens now, or will at the next start if it's stopped. Blocking."""
    if server.is_active:
        endpoint = _run_endpoints.get(server.id)
        if endpoint is not None:
            return endpoint
    return server_endpoint(server)


def _other_ports(server: MinecraftServer | None = None) -> set[int]:
    """Ports of the other servers, running or not. Blocking."""
    return {current_endpoint(s).port for s in get_servers() if s is not server}


def _new_server_port() -> int:
    """A port no server uses, from 25565 up. Blocking."""
    with _ports_lock:
        return ports.next_free_port(taken=_other_ports()) or ports.DEFAULT_PORT


def _port_user(server: MinecraftServer, port: int) -> MinecraftServer | None:
    """The server running (or starting) on ``port``, other than ``server``."""
    for other in get_servers():
        if other is server or not (other.is_active or other.id in _claiming_port):
            continue
        endpoint = _run_endpoints.get(other.id) or server_endpoint(other)
        if endpoint.port == port:
            return other
    return None


def _wait_port_free(endpoint: Endpoint) -> bool:
    """True if nothing uses the port, waiting a little for it to be released."""
    deadline = time.monotonic() + PORT_RELEASE_WAIT
    while not ports.is_port_free(endpoint.port, endpoint.host):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
    return True


def set_port(server: MinecraftServer, port: int) -> None:
    """Make a stopped server listen on ``port`` from its next start. Blocking.

    ``query.port`` follows if it was the same as the game port.
    """
    properties = dict(server.read_properties())
    old = ports.endpoint_from(server, properties).port
    if properties or port != ports.DEFAULT_PORT:
        if properties.get("query.port", "").strip() == str(old):
            properties["query.port"] = str(port)
        properties["server-port"] = str(port)
        server.server_dir.mkdir(parents=True, exist_ok=True)
        server.write_properties(properties)
    server.config.port = port
    manager.save()


@dataclass(frozen=True)
class PortClaim:
    """The port a server is about to start on (see :func:`claim_port`)."""

    endpoint: Endpoint
    moved_from: int | None = None
    used_by: MinecraftServer | None = None
    """The server that has the previous port, ``None`` if it's something else."""


def claim_port(server: MinecraftServer) -> PortClaim:
    """Choose the port for a start and reserve it, moving the server if it's taken. Blocking.

    The server keeps its port unless another server runs on it or another program
    uses it. The new port is saved, so the address stays the same from then on.
    Servers that share a port but never run together are left alone. The router has
    no say: the external port can be another one (see :mod:`~mcsc_gui.core.port_mapping`).
    """
    with _ports_lock:
        endpoint = server_endpoint(server)
        used_by = _port_user(server, endpoint.port)
        claim = PortClaim(endpoint)
        if used_by is not None or not _wait_port_free(endpoint):
            port = ports.next_free_port(
                endpoint.port + 1, taken=_other_ports(server), host=endpoint.host)
            if port is None:
                logger.warning(f"No free port for server {server.id}")
            else:
                set_port(server, port)
                claim = PortClaim(Endpoint(endpoint.host, port), endpoint.port, used_by)
        elif not server.has_server_properties and endpoint.port != ports.DEFAULT_PORT:
            # First start: without the file Minecraft would use 25565
            set_port(server, endpoint.port)
        _run_endpoints[server.id] = claim.endpoint
        _claiming_port.add(server.id)
        return claim


async def _claim_port(server: MinecraftServer) -> None:
    """:func:`claim_port` and tell the user if the port changed. Never raises."""
    try:
        claim = await asyncio.to_thread(claim_port, server)
    except Exception:  # pylint: disable=broad-exception-caught
        _run_endpoints.pop(server.id, None)
        logger.exception(f"Can't choose the port of server {server.id}")
        return
    if claim.moved_from is None:
        return
    logger.info(f"Server {server.id} moved from port {claim.moved_from} to "
                f"{claim.endpoint.port}")
    if claim.used_by is not None:
        message = _("Port {old} is used by server '{other}': '{name}' now uses port {port}",
                    old=claim.moved_from, other=claim.used_by.name, name=server.name,
                    port=claim.endpoint.port)
    else:
        message = _("Port {old} is already in use: '{name}' now uses port {port}",
                    old=claim.moved_from, name=server.name, port=claim.endpoint.port)
    notify_warning(message)
    _fire(_updated_callbacks, server)


# ---------------------------------------------------- access from outside


# Why a port isn't open on the router (dialog and notifications)
MAPPING_MESSAGES: dict[MappingState, str] = {
    MappingState.OPENING: "Opening the port on the router…",
    MappingState.OPEN: "Port {port} is open. It closes when the server stops.",
    MappingState.CLOSING: "Closing the port on the router…",
    MappingState.LOCAL_ONLY: "Only this PC can connect: server-ip is set to this PC in "
                             "server.properties.",
    MappingState.NO_ROUTER: "No router with UPnP found. Turn UPnP on in the router settings, or "
                            "open port {port} there by hand.",
    MappingState.CONFLICT: "Another device or program took port {port} on the router. MCSC is "
                           "looking for another one.",
    MappingState.REFUSED: "The router refused every port MCSC tried. Your provider may not allow "
                          "it on this connection: ask for a public IP address of your own.",
    MappingState.CGNAT: "The port can't be opened on this connection: the router doesn't have "
                        "a public address of its own (the provider shares it, there's a second "
                        "router, or a VPN is on). Ask your provider for a public IP address.",
    MappingState.NO_LEASE: "The router can only open ports permanently: MCSC doesn't do it, "
                           "because the port could stay open with the server off.",
    MappingState.FAILED: "The router didn't open the port. MCSC tries again every minute.",
    MappingState.CLOSE_FAILED: "The router didn't confirm that port {port} is closed. MCSC "
                               "keeps trying; check the router settings if this doesn't go away.",
}
_MAPPING_PROBLEMS = (
    MappingState.LOCAL_ONLY, MappingState.NO_ROUTER, MappingState.CONFLICT, MappingState.CGNAT,
    MappingState.NO_LEASE, MappingState.FAILED, MappingState.REFUSED,
)


def mapping_message(status: MappingStatus) -> str | None:
    """Translated description of a port mapping, ``None`` when there's nothing to say."""
    message = MAPPING_MESSAGES.get(status.state)
    return None if message is None else _(message, port=status.port or "")


def upnp_enabled(server: MinecraftServer) -> bool:
    """True if the port is opened on the router while the server runs. Blocking.

    On by default, except with ``online-mode=false``: anyone could join with any name,
    so that server is opened only if the user says so.
    """
    value = prefs.get(server.id, UPNP_PREF)
    return value if isinstance(value, bool) else not is_offline_mode(server)


async def set_upnp(server: MinecraftServer, enabled: bool) -> None:
    """Turn the port on the router on or off; on a running server it applies at once."""
    await asyncio.to_thread(prefs.set, server.id, UPNP_PREF, enabled)
    if enabled and server.state is ServerState.RUNNING:
        _open_router_port(server)
    elif not enabled:
        port_mapping.request_close(server.id)
    _fire(_updated_callbacks, server)


def _open_router_port(server: MinecraftServer) -> None:
    """Keep the port of a running server open on the router (bridge loop)."""
    endpoint = _run_endpoints.get(server.id)
    preferred = None if endpoint is None else _remembered_port(server, endpoint.port)
    port_mapping.request_open(server, endpoint, preferred=preferred)


def _remembered_port(server: MinecraftServer, port: int) -> int | None:
    """External port the server got while it was on ``port``, ``None`` if it was the same."""
    saved = prefs.get(server.id, UPNP_PORT_PREF)
    if isinstance(saved, list) and len(saved) == 2 and saved[0] == port:
        return ports.parse_port(saved[1], port)
    return None


def _remember_external_port(server_id: str, external: int) -> None:
    server = find_server(server_id)
    endpoint = _run_endpoints.get(server_id)
    if server is None or endpoint is None:
        return
    value = None if external == endpoint.port else [endpoint.port, external]
    if prefs.get(server_id, UPNP_PORT_PREF) != value:
        try:
            prefs.set(server_id, UPNP_PORT_PREF, value)
        except OSError as e:
            logger.warning(f"Can't save the external port: {type(e).__name__}")


def external_port(server: MinecraftServer) -> int:
    """Port friends use from the internet. Blocking.

    It may differ from the server's only when MCSC opens it on the router.
    """
    status = port_mapping.status(server.id)
    if status.state is MappingState.OPEN and status.port is not None:
        return status.port
    port = current_endpoint(server).port
    return (_remembered_port(server, port) or port) if upnp_enabled(server) else port


def is_offline_mode(server: MinecraftServer) -> bool:
    """True if players aren't verified (``online-mode=false``): anyone can use any name."""
    value = ports.read_properties(server).get("online-mode", "true")
    return value.strip().lower() == "false"


def ports_open() -> bool:
    """True while a port is open on the router or isn't confirmed closed."""
    return port_mapping.is_any_open()


def internet_address(server: MinecraftServer) -> str | None:
    """``ip:port`` to join from the internet, ``None`` until it's looked up."""
    address = external_access.known_public_ip()
    return None if address is None else f"{address}:{external_port(server)}"


async def check_access(server: MinecraftServer) -> external_access.CheckResult:
    """Ask the external service if the server can be reached from the internet."""
    try:
        address = await external_access.public_ip()
    except external_access.PublicIpError as e:
        logger.warning(f"Can't read the public address: {e}")
        result = external_access.unknown_result(server.id)
    else:
        port = await asyncio.to_thread(external_port, server)
        result = await external_access.check_server(server.id, address, port)
    await _send_event("external_access", {"action": "check", "result": str(result.state)})
    return result


_background: set[asyncio.Future] = set()


def _on_port_mapping(server_id: str, status: MappingStatus) -> None:
    """Port mapping listener (bridge loop): notifications and telemetry, once per run."""
    state = status.state
    if state is MappingState.OFF:
        _mapping_reported.difference_update([r for r in _mapping_reported if r[0] == server_id])
        return
    external_access.forget_check(server_id)
    if state is MappingState.OPEN and status.port is not None:
        _remember_external_port(server_id, status.port)
    if (server_id, state) in _mapping_reported:
        return
    if state is MappingState.CLOSE_FAILED:
        _mapping_reported.add((server_id, state))
        notify_warning(mapping_message(status))
        return
    if state is not MappingState.OPEN and state not in _MAPPING_PROBLEMS:
        return
    _mapping_reported.add((server_id, state))
    server = find_server(server_id)
    if state is not MappingState.OPEN and server is not None:
        notify_warning(f"{server.name}: {mapping_message(status)}")
    task = asyncio.ensure_future(
        _send_event("external_access", {"action": "upnp_open", "result": str(state)}))
    _background.add(task)
    task.add_done_callback(_background.discard)


port_mapping.add_listener(_on_port_mapping)


async def close_leftover_ports() -> None:
    """Close the ports a crash left open on the router (call at startup). Doesn't contact
    the router if there are none."""
    await port_mapping.cleanup_leftovers()


# ------------------------------------------------------- auto start (run)


def auto_start_candidates() -> list[MinecraftServer]:
    """The servers to start when the app opens, in the order of the Servers page."""
    return [s for s in get_servers() if server_auto_start(s)]


async def auto_start_servers() -> list[MinecraftServer]:
    """Start the auto start servers one at a time. Returns the started ones.

    Active or busy servers are skipped; a server that fails to start is reported
    (by :func:`start_server`) and doesn't prevent the others from starting.
    """
    started = []
    for server in auto_start_candidates():
        if server.is_active or is_busy(server):
            continue
        logger.info(f"Auto starting server {server.id}")
        _auto_starting.add(server.id)
        try:
            await start_server(server)
        except Exception as e:  # pylint: disable=broad-exception-caught
            logger.exception(f"Auto start of server {server.id} failed")
            notify_error(e)
            continue
        finally:
            _auto_starting.discard(server.id)
        if server.is_active:
            started.append(server)
            await _wait_started(server)
    return started


async def _wait_started(server: MinecraftServer) -> None:
    """Wait (bounded) until the server is past STARTING: one heavy start at a time."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + AUTO_START_WAIT
    while server.state is ServerState.STARTING and loop.time() < deadline:
        await asyncio.sleep(AUTO_START_POLL)


def list_backups(server: MinecraftServer) -> list[Backup]:
    """Backups of a server, newest first (what is on disk)."""
    try:
        return manager.list_backups(server)
    except OSError as e:
        logger.warning(f"Can't list the backups of server {server.id}: {e}")
        return []


def backups_folder(server: MinecraftServer) -> Path:
    """Folder of a server's backups (created, so it can be opened)."""
    folder = manager.backups_path(server)
    folder.mkdir(parents=True, exist_ok=True)
    return folder


async def backup_server(server: MinecraftServer, kind: BackupKind | str = BackupKind.MANUAL,
                        *, progress: Callable[[int, int], Any] | None = None) -> Backup:
    """Back up a stopped server into its backups folder (in a worker thread).

    Other features (e.g. server upgrade) use ``kind="before_upgrade"``.
    """
    kind = BackupKind(kind)
    with _operation(server, "backup"):
        backup = await manager.backup_async(server, kind, progress=progress)
    logger.info(f"Backed up server {server.id} ({kind}): {backup.path.name}")
    activity.record(ActivityKind.BACKUP_CREATED, server)
    _fire(_backups_callbacks, server)
    await _send_event("server_backup", {**telemetry_details(server), "kind": str(kind)})
    return backup


async def auto_backup(server: MinecraftServer) -> Backup | None:
    """Automatic backup + retention. Never raises: a failure is only a warning."""
    try:
        backup = await backup_server(server, BackupKind.AUTOMATIC)
    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.warning(f"Automatic backup of server {server.id} failed: {e!r}")
        activity.record(ActivityKind.BACKUP_FAILED, server)
        notify_warning(_("Automatic backup of server '{name}' failed: {error}",
                         name=server.name, error=error_message(e)))
        return None
    try:
        removed = await asyncio.to_thread(manager.prune_backups, server, backup_retention())
    except Exception:  # pylint: disable=broad-exception-caught
        logger.exception(f"Can't prune the automatic backups of server {server.id}")
    else:
        if removed:
            _fire(_backups_callbacks, server)
    return backup


def _schedule_auto_backup(server: MinecraftServer) -> None:
    """Run :func:`auto_backup` in the background (see :func:`wait_pending_backups`)."""
    task = asyncio.ensure_future(auto_backup(server))
    _pending_backups.add(task)
    task.add_done_callback(_pending_backups.discard)


def pending_backups() -> int:
    """Automatic backups scheduled after a server stopped and not finished yet."""
    return len(_pending_backups)


async def wait_pending_backups() -> None:
    """Wait for the scheduled automatic backups (used when the app quits)."""
    while _pending_backups:
        logger.info(f"Waiting for {len(_pending_backups)} automatic backups...")
        await asyncio.gather(*list(_pending_backups), return_exceptions=True)


def delete_backup(backup: Backup) -> None:
    """Delete a backup archive. Blocking (call it with ``run_blocking``)."""
    server = find_server(backup.server_id)
    if server is None:
        manager.delete_backup(backup)
        return
    with _operation(server, "delete backup"):
        manager.delete_backup(backup)
    _fire(_backups_callbacks, server)


async def restore_backup(server: MinecraftServer, backup: Backup | str | os.PathLike[str], *,
                         progress: Callable[[int, int], Any] | None = None) -> Backup | None:
    """Replace a stopped server's files with a backup; returns the safety backup made first."""
    with _operation(server, "restore"):
        safety = await manager.restore_backup_async(server, backup, progress=progress)
    logger.info(f"Restored server {server.id}")
    activity.record(ActivityKind.BACKUP_RESTORED, server)
    _fire(_updated_callbacks, server)  # the version may have changed
    _fire(_backups_callbacks, server)  # new "before restore" backup
    details = telemetry_details(server)
    if isinstance(backup, Backup):
        details["kind"] = str(backup.kind)
    await _send_event("server_restore", details)
    return safety


async def export_server(server: MinecraftServer, dest: str | os.PathLike[str], *,
                        progress: Callable[[int, int], Any] | None = None) -> BackupManifest:
    """Export a stopped server to a ``.zip`` chosen by the user (same format as a backup)."""
    with _operation(server, "export"):
        manifest = await manager.export_async(server, dest, progress=progress)
    logger.info(f"Exported server {server.id}")
    await _send_event("server_export", telemetry_details(server))
    return manifest


def inspect_archive(archive: str | os.PathLike[str]) -> ArchiveInfo:
    """Preview of an MCSC export/backup before importing it. Blocking."""
    return manager.inspect_archive(archive)


def detect_folder(folder: str | os.PathLike[str]) -> DetectedServer:
    """Guess type, version and jar of an existing server folder. Blocking."""
    return detect_server_folder(folder)


def _check_name(name: str) -> str:
    name = (name or "").strip()
    if not name:
        raise ValueError(_("Server name can't be empty"))
    return name


async def import_server(archive: str | os.PathLike[str], name: str, ram_gb: int,
                        accept_eula: bool, *,
                        progress: Callable[[int, int], Any] | None = None) -> MinecraftServer:
    """Create a new server (new id and folder) from an MCSC export/backup."""
    name = _check_name(name)
    server = await manager.import_archive_async(
        archive, name=name, ram_gb=int(ram_gb), accept_eula=accept_eula, progress=progress
    )
    _attach(server)
    activity.record(ActivityKind.SERVER_CREATED, server)
    _fire(_added_callbacks, server)
    await _send_event("server_import", {**telemetry_details(server), "source": "archive"})
    return server


async def import_server_folder(folder: str | os.PathLike[str], server_type: int | ServerType,
                               version: str, name: str, ram_gb: int, accept_eula: bool,
                               jar: str | os.PathLike[str] | None = None) -> MinecraftServer:
    """Copy (never move) an existing server folder into a new registered server."""
    name = _check_name(name)
    version = (version or "").strip()
    if not version:
        raise ValueError(_("Server version can't be empty"))
    server = await manager.import_folder_async(
        folder, ServerType(server_type), version, name=name, ram_gb=int(ram_gb),
        accept_eula=accept_eula, jar=jar,
    )
    _attach(server)
    activity.record(ActivityKind.SERVER_CREATED, server)
    _fire(_added_callbacks, server)
    await _send_event("server_import", {**telemetry_details(server), "source": "folder"})
    return server


# -------------------------------------------------------------------- clone


def suggest_clone_name(server: MinecraftServer) -> str:
    """Default name of a copy of ``server``: its name made unique ("Survival (2)")."""
    return manager.unique_name(server.name)


def server_size(server: MinecraftServer) -> int:
    """Bytes in the server folder (what a clone copies). Blocking, never raises."""
    return folder_size(server.server_dir)


def suggest_clone_port(source: MinecraftServer) -> int:
    """Port of a copy of ``source``: the first free one after its own. Blocking."""
    endpoint = current_endpoint(source)
    with _ports_lock:
        return ports.next_free_port(endpoint.port + 1, taken=_other_ports(),
                                    host=endpoint.host) or endpoint.port


async def clone_server(source: MinecraftServer, name: str, ram_gb: int,
                       accept_eula: bool) -> MinecraftServer:
    """Copy a stopped server (files and settings, not its backups) into a new server.

    The copy has a new id and folder and keeps type, version, address, Java and
    JVM arguments and the automatic backup override of ``source``. It gets a port
    of its own, so both can run together, and stays closed to the internet if
    the user closed ``source``.
    ``source`` is busy ("clone") for the whole copy; on failure nothing is left
    on disk or in the registry.
    """
    name = _check_name(name)
    if source.state is not ServerState.STOPPED:
        raise ServerRunningError(f"Can't clone server {source.name!r} while it's {source.state}")
    config = source.config
    with _operation(source, "clone"):
        try:
            server = await manager.import_folder_async(
                source.server_dir, config.server_type, config.version,
                name=name, ram_gb=int(ram_gb), accept_eula=accept_eula,
                port=config.port, address=config.address,
                java_path=config.java_path, jvm_args=list(config.jvm_args),
            )
        except InvalidServerFolderError as e:
            raise CloneNotSupportedError(str(e)) from e
    policy = server_backup_policy(source)
    if policy != DEFAULT_POLICY:
        set_server_backup_policy(server, policy)
    if not player_tracking_enabled(source):
        prefs.set(server.id, PLAYER_TRACKING_PREF, False)
    if prefs.get(source.id, UPNP_PREF) is False:
        prefs.set(server.id, UPNP_PREF, False)
    try:
        # The copy still has the source's port here
        await asyncio.to_thread(lambda: set_port(server, suggest_clone_port(server)))
    except (OSError, ValueError) as e:  # not fatal: it moves when they run together
        logger.warning(f"Can't change the port of server {server.id}: {type(e).__name__}")
    logger.info(f"Cloned server {source.id} into {server.id}")
    _attach(server)
    activity.record(ActivityKind.SERVER_CREATED, server)
    _fire(_added_callbacks, server)
    await _send_event("server_clone", {**telemetry_details(server), "source_uuid": source.id})
    return server


# ------------------------------------------------------------ mods/plugins


@dataclass
class AddResult:
    """Outcome of :func:`add_addons`, file by file."""

    added: list[Addon] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # already installed, not replaced
    failed: list[tuple[str, str]] = field(default_factory=list)  # (file name, translated error)


def supports_addons(server: MinecraftServer) -> bool:
    """True if the server type loads mods (Forge, Fabric) or plugins (Paper)."""
    return server.supports_addons


def addon_kind(server: MinecraftServer) -> AddonKind | None:
    """What the server loads: mods, plugins or nothing (``None``, e.g. Vanilla)."""
    return server.addon_kind if server.supports_addons else None


def addons_title(server: MinecraftServer) -> str:
    """Translated name of the server's mods/plugins section: "Mods" or "Plugins"."""
    kind = addon_kind(server)
    return _(ADDON_SECTION_TITLES[kind]) if kind is not None else ""


def list_addons(server: MinecraftServer) -> list[Addon]:
    """Installed mods/plugins of a server, by file name (``[]`` if unsupported or unreadable)."""
    if not server.supports_addons:
        return []
    try:
        return server.list_addons()
    except OSError as e:
        logger.warning(f"Can't list the addons of server {server.id}: {e}")
        return []


def addons_folder(server: MinecraftServer) -> Path:
    """Folder of the server's mods/plugins (created, so it can be opened)."""
    folder = server.addons_dir
    if folder is None:
        raise AddonsNotSupportedError(
            f"{server.config.server_type.label} servers don't support mods or plugins")
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def can_manage_addons(server: MinecraftServer) -> bool:
    """True when mods/plugins can be added or removed (supported, stopped and idle server)."""
    return (server.supports_addons and server.state is ServerState.STOPPED
            and not is_busy(server))


def addons_block_reason(server: MinecraftServer) -> str | None:
    """Why mods/plugins can't be added or removed now (translated), ``None`` if they can."""
    kind = addon_kind(server)
    if kind is None:
        return _("This server type doesn't support mods or plugins")
    if is_busy(server):
        return activity_label(server)
    if server.state is not ServerState.STOPPED:
        if kind is AddonKind.PLUGIN:
            return _("Stop the server to change its plugins")
        return _("Stop the server to change its mods")
    return None


def _addon_details(server: MinecraftServer, count: int) -> dict[str, Any]:
    """Telemetry of a mods/plugins change: never the file names."""
    return {**telemetry_details(server), "addon_kind": str(addon_kind(server)), "count": count}


async def add_addons(server: MinecraftServer, paths: list[str | os.PathLike[str]], *,
                     overwrite: Callable[[str], bool] = lambda _name: False) -> AddResult:
    """Copy the ``.jar`` files ``paths`` into the server's mods/plugins folder.

    Files are copied one at a time in a worker thread, with the server marked
    busy. A file with the same name as an installed one is replaced only if
    ``overwrite(file name)`` (called in the worker thread) is true, else it is
    skipped. Invalid files are reported in :attr:`AddResult.failed` and don't
    stop the others. Raises (nothing copied) if the server is running, busy or
    doesn't support mods/plugins.
    """
    result = AddResult()
    with _operation(server, ADD_ADDONS_OPERATION):
        for path in paths:
            name = Path(path).name
            try:
                addon = await asyncio.to_thread(server.add_addon, path,
                                                overwrite=overwrite(name))
            except AddonExistsError:
                result.skipped.append(name)
            except (ServerRunningError, ServerBusyError, AddonsNotSupportedError):
                raise
            except (AddonError, OSError) as e:
                logger.warning(f"Can't add {name!r} to server {server.id}: {e}")
                result.failed.append((name, error_message(e)))
            else:
                result.added.append(addon)
    if result.added:
        logger.info(f"Added {len(result.added)} addons to server {server.id}")
        _fire(_addons_callbacks, server)
        await _send_event("addon_added", _addon_details(server, len(result.added)))
    return result


async def remove_addon(server: MinecraftServer, filename: str) -> None:
    """Delete a mod/plugin ``.jar`` (its data folder, if any, is kept)."""
    with _operation(server, REMOVE_ADDON_OPERATION):
        await asyncio.to_thread(server.remove_addon, filename)
    logger.info(f"Removed addon {filename!r} from server {server.id}")
    _fire(_addons_callbacks, server)
    await _send_event("addon_removed", _addon_details(server, 1))


@dataclass
class UpdateResult:
    """Outcome of :func:`update_addons`, file by file."""

    updated: list[Addon] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)  # (file name, translated error)


def _check_can_change_addons(server: MinecraftServer) -> None:
    """Fail before downloading (pymcsc checks again when it copies the files)."""
    if not server.supports_addons:
        raise AddonsNotSupportedError(
            f"{server.config.server_type.label} servers don't support mods or plugins")
    if server.state is not ServerState.STOPPED:
        raise ServerRunningError(f"Server {server.name!r} is {server.state}")


def _discard_addons(server: MinecraftServer, addons: list[Addon]) -> None:
    """Undo the files just added by an operation that failed."""
    for addon in addons:
        try:
            server.remove_addon(addon.filename)
        except (AddonError, OSError) as e:
            logger.error(f"Can't undo the copy of {addon.filename!r}: {e}")


def _download_addons(files: list[modrinth.VersionFile], folder: Path) -> list[Path]:
    """Download ``files``, each one in its own subfolder (names can repeat)."""
    paths = []
    for file in files:
        paths.append(modrinth.download(file, Path(tempfile.mkdtemp(dir=folder))))
    return paths


def _add_all(server: MinecraftServer, paths: list[Path]) -> list[Addon]:
    """Add every file, or none. An installed file is never overwritten."""
    added: list[Addon] = []
    try:
        for path in paths:
            added.append(server.add_addon(path))
    except BaseException:
        _discard_addons(server, added)
        raise
    return added


def _replace_addon(server: MinecraftServer, filename: str, path: Path) -> Addon:
    """Put ``path`` in place of the installed ``filename``, which is kept on failure."""
    folder = addons_folder(server)
    old, new = folder / filename, folder / path.name
    if not old.is_file():
        raise AddonNotFoundError(f"{filename!r} is not installed", filename=filename)
    if new.exists() and new.samefile(old):
        return server.add_addon(path, overwrite=True)  # atomic
    addon = server.add_addon(path)
    try:
        server.remove_addon(filename)
    except BaseException:
        _discard_addons(server, [addon])  # never two versions of the same mod
        raise
    return addon


async def install_addons(server: MinecraftServer, plan: addon_catalog.InstallPlan) -> list[Addon]:
    """Download the files of ``plan`` from Modrinth and add them: all of them, or none.

    The server is busy meanwhile. Raises :class:`~mcsc_gui.core.modrinth.ModrinthError`
    or the errors of :meth:`~mcsc.MinecraftServer.add_addon`.
    """
    def work() -> list[Addon]:
        with tempfile.TemporaryDirectory(prefix="mcsc-addons-",
                                         ignore_cleanup_errors=True) as folder:
            return _add_all(server, _download_addons([i.file for i in plan.items], Path(folder)))

    with _operation(server, INSTALL_ADDONS_OPERATION):
        _check_can_change_addons(server)
        added = await asyncio.to_thread(work)
    logger.info(f"Installed {len(added)} addons from Modrinth on server {server.id}")
    _fire(_addons_callbacks, server)
    await _send_event("addon_installed", _addon_details(server, len(added)))
    return added


async def update_addons(server: MinecraftServer, plan: addon_catalog.UpdatePlan,
                        progress: Callable[[int, int], Any] | None = None) -> UpdateResult:
    """Replace the installed files with their new versions, one at a time.

    A file that can't be updated is left as it was, reported in
    :attr:`UpdateResult.failed` and doesn't stop the others.
    """
    result = UpdateResult(failed=[(name, error_message(e)) for name, e in plan.blocked])
    done: set[str] = set()  # dependencies already added: two mods can need the same one

    def update(step: addon_catalog.UpdateStep) -> Addon:
        main, *others = step.plan.items
        extra = [i.file for i in others if i.file.sha512 not in done]
        with tempfile.TemporaryDirectory(prefix="mcsc-addons-",
                                         ignore_cleanup_errors=True) as folder:
            path, *paths = _download_addons([main.file, *extra], Path(folder))
            added = _add_all(server, paths)
            try:
                addon = _replace_addon(server, step.addon.filename, path)
            except BaseException:
                _discard_addons(server, added)
                raise
        done.update(file.sha512 for file in extra)
        return addon

    with _operation(server, UPDATE_ADDONS_OPERATION):
        _check_can_change_addons(server)
        for index, step in enumerate(plan.steps):
            if progress is not None:
                progress(index, len(plan.steps))
            name = step.addon.filename
            try:
                result.updated.append(await asyncio.to_thread(update, step))
            except (modrinth.ModrinthError, AddonError, OSError) as e:
                logger.warning(f"Can't update {name!r} of server {server.id}: {e}")
                result.failed.append((name, error_message(e)))
    if result.updated:
        logger.info(f"Updated {len(result.updated)} addons of server {server.id}")
        _fire(_addons_callbacks, server)
        await _send_event("addon_updated", _addon_details(server, len(result.updated)))
    return result


# ----------------------------------------------------------- version update


# Server types whose mods are tied to the Minecraft version
_MODDED_TYPES = (ServerType.FORGE, ServerType.FABRIC)


@dataclass(frozen=True)
class UpgradePlan:
    """What updating ``server`` to ``target_version`` implies (see :func:`upgrade_plan`)."""

    server: MinecraftServer
    target_version: str
    is_downgrade: bool
    """The target is older than the current version (worlds can't be downgraded)."""
    changes_minecraft_version: bool
    """Modded server (Forge/Fabric) moving to another Minecraft version: mods must be replaced."""
    backup_required: bool
    """The before-update backup can't be skipped (downgrades, unknown current version)."""
    warnings: list[str] = field(default_factory=list)
    """Translated warnings to show before confirming."""


def is_known_version(version: str) -> bool:
    """True if ``version`` can be compared with others (legacy servers may have none)."""
    return any(version_key(version or ""))


def is_downgrade(server: MinecraftServer, version: str) -> bool:
    """True if ``version`` is older than the server's (known) current version."""
    current = server.version
    return is_known_version(current) and version_key(version) < version_key(current)


def is_upgrading(server: MinecraftServer) -> bool:
    """True while the server's version is being updated."""
    return server_operation(server) == CHANGE_VERSION_OPERATION


def can_upgrade(server: MinecraftServer) -> bool:
    """True when the server's version can be updated (stopped, idle and installed)."""
    return server.state is ServerState.STOPPED and not is_busy(server) and server.installed


def upgrade_block_reason(server: MinecraftServer) -> str | None:
    """Why the version can't be updated now (translated), ``None`` if it can."""
    if is_busy(server):
        return activity_label(server)
    if server.state is not ServerState.STOPPED:
        return _("Stop the server to update it")
    if not server.installed:
        return _(NOT_INSTALLED_REASON)
    return None


def upgrade_targets(server: MinecraftServer, include_older: bool = False) -> list[str]:
    """Versions ``server`` can be updated to, newest first. Blocking.

    Same server type, filtered by the stable/snapshot setting, without the current
    version; only newer ones unless ``include_older``. If the current version is
    unknown or can't be compared, every version is offered. Raises
    :class:`~mcsc.MCSCError` if the version list can't be loaded.
    """
    versions = manager.catalog.versions(
        server.config.server_type,
        stable_only=mcssettings.JAR_VERSIONS_FILTER == "stable",
    )
    current = server.version
    versions = [v for v in versions if v != current]
    if include_older or not is_known_version(current):
        return versions
    key = version_key(current)
    return [v for v in versions if version_key(v) > key]


def upgrade_plan(server: MinecraftServer, version: str) -> UpgradePlan:
    """Downgrade/compatibility checks and warnings for updating ``server`` to ``version``."""
    current = server.version
    server_type = server.config.server_type
    known = is_known_version(current)
    downgrade = is_downgrade(server, version)
    changes_mc = server_type in _MODDED_TYPES and (
        not known or minecraft_version(version) != minecraft_version(current))
    warnings: list[str] = []
    if downgrade:
        warnings.append(_("Minecraft can't downgrade worlds: the world may get corrupted. "
                          "A backup is required."))
    if not known:
        warnings.append(_("The current version of this server is unknown: a backup is "
                          "required."))
    if server_type is ServerType.PAPER:
        warnings.append(_("Plugins are not updated: check that they support the new "
                          "version."))
    elif server_type in _MODDED_TYPES:
        warnings.append(_("Mods are not updated and may not be compatible with the new "
                          "version."))
    if changes_mc:
        warnings.append(_("The Minecraft version changes: the mods will almost certainly "
                          "need to be replaced."))
    return UpgradePlan(
        server=server,
        target_version=version,
        is_downgrade=downgrade,
        changes_minecraft_version=changes_mc,
        backup_required=downgrade or not known,
        warnings=warnings,
    )


async def upgrade_server(server: MinecraftServer, version: str, *, backup: bool = True,
                         progress: Callable[[int, int], Any] | None = None) -> Backup | None:
    """Move a stopped server to another version of its type; returns the backup made first.

    pymcsc backs up (``before_upgrade``), installs the new files and saves the
    registry; on failure the server is left as it was. The server is busy
    ("change version") for the whole update, so it can't be started meanwhile.
    ``progress`` reports the backup.
    """
    version = (version or "").strip()
    if not version:
        raise ValueError(_("Server version can't be empty"))
    plan = upgrade_plan(server, version)
    if plan.backup_required and not backup:
        raise ValueError(_("A backup is required for this update"))
    from_version = server.version
    logger.info(f"Updating server {server.id} from {from_version} to {version}...")
    try:
        with _operation(server, CHANGE_VERSION_OPERATION):
            safety = await manager.change_version_async(server, version, backup=backup,
                                                        progress=progress)
    finally:
        # Also on failure: the backup may exist and the version may have been restored
        _fire(_updated_callbacks, server)
        if backup:
            _fire(_backups_callbacks, server)
    logger.info(f"Updated server {server.id} from {from_version} to {version}")
    activity.record(ActivityKind.SERVER_UPDATED, server, version)
    await _send_event("server_update", {
        **telemetry_details(server),
        "from_version": from_version,
        "to_version": version,
        "downgrade": plan.is_downgrade,
        "backup": backup,
    })
    return safety


# --------------------------------------------------------------------- java


@dataclass(frozen=True)
class JavaStatus:
    """What the Java card of a server shows (see :func:`java_status`)."""

    mode: str
    """One of :data:`JAVA_MODES`."""
    java_path: str
    """``ServerConfig.java_path``."""
    required: int | None
    """Java major version the server's Minecraft version needs (``None`` if unknown)."""
    runtime: JavaRuntime | None
    """The Java the server uses (or would use at the next start), ``None`` if none works yet."""


def java_mode(java_path: str) -> str:
    """:data:`JAVA_MODES` value of a ``java_path``."""
    if java_path == JAVA_AUTO:
        return JAVA_MODE_AUTO
    if java_path == SYSTEM_JAVA:
        return JAVA_MODE_SYSTEM
    return JAVA_MODE_CUSTOM


def required_java(server: MinecraftServer) -> int | None:
    """Java major version needed by the server. Blocking (may read the Mojang manifest once)."""
    try:
        return manager.java.requirement(server.version, server.config.server_type).major
    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.warning(f"Can't get the Java required by server {server.id}: {e}")
        return None


def java_status(server: MinecraftServer) -> JavaStatus:
    """Java mode, required version and Java in use of a server. Blocking (runs Java)."""
    java_path = server.config.java_path
    required = required_java(server)
    runtime = server.java_runtime if server.is_active else None
    if runtime is None:
        if java_path == JAVA_AUTO:
            runtime = manager.java.find(required) if required is not None else None
        else:
            runtime = probe_java(java_path)
    return JavaStatus(java_mode(java_path), java_path, required, runtime)


def java_runtime_label(runtime: JavaRuntime) -> str:
    """"Temurin 21.0.5+11", "Oracle Corporation 17.0.2"..."""
    vendor = "Temurin" if runtime.managed else (runtime.vendor or "Java")
    return f"{vendor} {runtime.version}"


def check_java(server: MinecraftServer, java_path: str) -> JavaRuntime:
    """Check that ``java_path`` is a Java able to run ``server``. Blocking (runs Java).

    Raises :class:`ValueError` (translated) if it isn't a working Java, or
    :class:`~mcsc.IncompatibleJavaError` if it's too old.
    """
    java_path = (java_path or "").strip()
    if not java_path:
        raise ValueError(_("Choose a Java executable"))
    runtime = probe_java(java_path)
    if runtime is None:
        if java_path == SYSTEM_JAVA:
            raise ValueError(_("Java is not installed on this system"))
        raise ValueError(_("This file is not a working Java executable"))
    required = required_java(server)
    if required is not None and not java_satisfies(runtime.major, required):
        raise IncompatibleJavaError(
            f"Java {runtime.major} is too old for Minecraft {server.version} "
            f"(requires Java {required})",
            required=required, found=runtime.major, path=java_path,
        )
    return runtime


def connection_address(server: MinecraftServer) -> str:
    """Address players on the local network use to join (``ip:port``)."""
    endpoint = current_endpoint(server)
    return f"{endpoint.host or local_ip_address() or 'localhost'}:{endpoint.port}"
