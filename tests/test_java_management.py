"""Automatic Java and installation on the first start: the app side (pymcsc does the work)."""

import asyncio
from pathlib import Path
from unittest import mock

import pytest

from mcsc import (
    JAVA_AUTO,
    IncompatibleJavaError,
    InstallCancelledError,
    JavaExitDiagnosis,
    JavaInstallFinished,
    JavaNotFoundError,
    JavaNotInstalledError,
    JavaRuntime,
    JavaSwitchedToAuto,
    JavaSwitchReason,
    PaperServer,
    ServerConfig,
    ServerInstalled,
    ServerNotInstalledError,
    ServerRunningError,
    ServerState,
    ServerType,
    UnsupportedPlatformError,
)

from mcsc_gui.core import server_manager as sm
from mcsc_gui.core.notifier import set_notifier
from mcsc_gui.core.server_prefs import ServerPrefs


class Recorder:
    def __init__(self):
        self.messages = []

    def info(self, message):
        self.messages.append(("info", message))

    def success(self, message):
        self.messages.append(("success", message))

    def warning(self, message):
        self.messages.append(("warning", message))

    def error(self, message):
        self.messages.append(("error", message))


@pytest.fixture
def notifier():
    recorder = Recorder()
    set_notifier(recorder)
    yield recorder
    set_notifier(None)


@pytest.fixture
def sent():
    events = []

    async def fake_send(event, details=None):
        events.append((event, details))

    with mock.patch.object(sm, "send_event_async", fake_send):
        yield events


@pytest.fixture
def prefs(tmp_path):
    with mock.patch.object(sm, "prefs", ServerPrefs(tmp_path / "prefs.json")), \
            mock.patch.object(sm, "_settings", lambda: {}):
        yield


def make_server(tmp_path: Path, *, installed=True, java_path=JAVA_AUTO, version="1.21.4"):
    path = tmp_path / "srv"
    path.mkdir(exist_ok=True)
    config = ServerConfig("Test", version, ServerType.PAPER, id="srv", path=path,
                          installed=installed, java_path=java_path)
    return PaperServer(config)


def runtime(major, version=None, managed=False, vendor="Eclipse Adoptium"):
    return JavaRuntime(major, version or f"{major}.0.5", Path(f"/java{major}/bin/java"),
                       Path(f"/java{major}"), managed, vendor)


# ------------------------------------------------------------------ labels


def test_not_installed_server_label_and_actions(tmp_path):
    server = make_server(tmp_path, installed=False)
    assert sm.server_status_label(server) == "Not installed"
    assert sm.status_label(ServerState.INSTALLING) == "Installing"
    assert sm.can_start(server)
    assert not sm.can_backup(server)
    assert not sm.can_clone(server)
    assert not sm.can_upgrade(server)
    assert sm.clone_block_reason(server) == sm.NOT_INSTALLED_REASON
    assert sm.upgrade_block_reason(server) == sm.NOT_INSTALLED_REASON

    server.config.installed = True
    assert sm.server_status_label(server) == "Stopped"
    assert sm.can_backup(server) and sm.can_clone(server) and sm.can_upgrade(server)


def test_installing_server_can_be_stopped(tmp_path):
    server = make_server(tmp_path, installed=False)
    server._state = ServerState.INSTALLING  # pylint: disable=protected-access
    assert sm.server_status_label(server) == "Installing"
    assert sm.can_stop(server)
    assert not sm.can_start(server)
    assert sm.clone_block_reason(server) == "Stop the server to clone it"


def test_java_error_messages_use_the_versions():
    assert sm.error_message(IncompatibleJavaError("x", required=21, found=17)) == (
        "Java 17 is too old: this server needs Java 21 or newer. Choose automatic Java in "
        "the server settings")
    assert sm.error_message(IncompatibleJavaError("x")) == (
        "The configured Java is too old for this server. Choose automatic Java in the "
        "server settings")
    assert sm.error_message(JavaNotInstalledError("x", required=21)).startswith(
        "Java 21 is needed")
    assert sm.error_message(JavaNotFoundError("x")) == (
        "Java not found. Choose automatic Java in the server settings")
    assert sm.error_message(UnsupportedPlatformError("x")).startswith("Automatic Java")
    assert sm.error_message(ServerNotInstalledError("x")) == sm.NOT_INSTALLED_REASON


def test_java_mode():
    assert sm.java_mode(JAVA_AUTO) == sm.JAVA_MODE_AUTO
    assert sm.java_mode("java") == sm.JAVA_MODE_SYSTEM
    assert sm.java_mode("C:/jdk/bin/java.exe") == sm.JAVA_MODE_CUSTOM


# ------------------------------------------------------------- java setting


def test_check_java(tmp_path):
    server = make_server(tmp_path)
    with mock.patch.object(sm, "required_java", return_value=21):
        with mock.patch.object(sm, "probe_java", return_value=None):
            with pytest.raises(ValueError, match="not a working Java"):
                sm.check_java(server, "/nope/java")
            with pytest.raises(ValueError, match="not installed"):
                sm.check_java(server, "java")
        with mock.patch.object(sm, "probe_java", return_value=runtime(17)):
            with pytest.raises(IncompatibleJavaError) as error:
                sm.check_java(server, "/java17/bin/java")
        assert (error.value.required, error.value.found) == (21, 17)
        with mock.patch.object(sm, "probe_java", return_value=runtime(25)):
            assert sm.check_java(server, "/java25/bin/java").major == 25
    with pytest.raises(ValueError):
        sm.check_java(server, "  ")


def test_update_server_changes_java_after_checking_it(tmp_path, prefs):
    server = make_server(tmp_path)
    with mock.patch.object(sm.manager, "save"), \
            mock.patch.object(sm, "required_java", return_value=21):
        with mock.patch.object(sm, "probe_java", return_value=runtime(17)):
            with pytest.raises(IncompatibleJavaError):
                sm.update_server(server, "Renamed", 2, java_path="/java17/bin/java")
        assert server.config.java_path == JAVA_AUTO
        assert server.config.name == "Test"  # nothing saved

        with mock.patch.object(sm, "probe_java", return_value=runtime(21)):
            sm.update_server(server, "Test", 2, java_path="/java21/bin/java")
        assert server.config.java_path == "/java21/bin/java"

        sm.update_server(server, "Test", 2, java_path=JAVA_AUTO)  # never checked
        assert server.config.java_path == JAVA_AUTO

        server._state = ServerState.RUNNING  # pylint: disable=protected-access
        with pytest.raises(ServerRunningError):
            sm.update_server(server, "Test", 2, java_path="java")


def test_java_status(tmp_path):
    server = make_server(tmp_path)
    managed = runtime(21, "21.0.5+11", managed=True)
    with mock.patch.object(sm, "required_java", return_value=21), \
            mock.patch.object(sm.manager.java, "find", return_value=managed):
        status = sm.java_status(server)
    assert (status.mode, status.required, status.runtime) == (sm.JAVA_MODE_AUTO, 21, managed)
    assert sm.java_runtime_label(managed) == "Temurin 21.0.5+11"

    server.config.java_path = "java"
    with mock.patch.object(sm, "required_java", return_value=21), \
            mock.patch.object(sm, "probe_java", return_value=None):
        status = sm.java_status(server)
    assert (status.mode, status.runtime) == (sm.JAVA_MODE_SYSTEM, None)


# --------------------------------------------------------------- lifecycle


async def test_start_server_skips_the_backup_of_a_server_to_install(tmp_path, prefs, notifier):
    server = make_server(tmp_path, installed=False)
    with mock.patch.object(sm, "effective_backup_policy", return_value="on_start"), \
            mock.patch.object(sm, "auto_backup", new=mock.AsyncMock()) as backup, \
            mock.patch.object(sm, "_enable_query", new=mock.AsyncMock()), \
            mock.patch.object(server, "start", new=mock.AsyncMock(
                side_effect=InstallCancelledError("stopped"))):
        await sm.start_server(server)
    backup.assert_not_awaited()
    assert notifier.messages == []  # a cancelled installation is not an error


async def test_failed_installation_is_not_a_run(tmp_path, prefs, sent):
    server = make_server(tmp_path, installed=False)
    with mock.patch.object(sm, "effective_backup_policy", return_value="on_stop"), \
            mock.patch.object(sm, "_schedule_auto_backup") as backup:
        await sm._on_state_change(  # pylint: disable=protected-access
            server, ServerState.STOPPED, ServerState.INSTALLING)
        await sm._on_state_change(  # pylint: disable=protected-access
            server, ServerState.INSTALLING, ServerState.STOPPED)
        assert sent == []
        backup.assert_not_called()

        # Installed and started: one start even with a Java download in between
        server.config.installed = True
        for old, new in ((ServerState.STOPPED, ServerState.STARTING),
                         (ServerState.STARTING, ServerState.INSTALLING),
                         (ServerState.INSTALLING, ServerState.STARTING),
                         (ServerState.STARTING, ServerState.STOPPED)):
            await sm._on_state_change(server, old, new)  # pylint: disable=protected-access
    assert [e for e, _d in sent] == ["server_start", "server_stop"]
    backup.assert_called_once_with(server)


def test_is_new_run(tmp_path):
    server = make_server(tmp_path)
    assert sm.is_new_run(server, ServerState.STOPPED, ServerState.INSTALLING)
    assert sm.is_new_run(server, "stopped", "starting")
    assert not sm.is_new_run(server, ServerState.INSTALLING, ServerState.STARTING)
    server._exit_diagnosis = JavaExitDiagnosis(21, True)  # pylint: disable=protected-access
    assert not sm.is_new_run(server, ServerState.STOPPED, ServerState.STARTING)


# ------------------------------------------------------------------ events


async def test_java_switched_to_auto_is_notified_and_sent(tmp_path, notifier, sent):
    server = make_server(tmp_path)
    updated = []
    sm.on_server_updated(updated.append)
    try:
        await sm._on_server_event(server, JavaSwitchedToAuto(  # pylint: disable=protected-access
            JavaSwitchReason.INCOMPATIBLE, 21, 17, "C:/jdk17/bin/java.exe"))
        await sm._on_server_event(server, JavaSwitchedToAuto(  # pylint: disable=protected-access
            JavaSwitchReason.MISSING, 21, None, "java"))
        await sm._on_server_event(server, JavaSwitchedToAuto(  # pylint: disable=protected-access
            JavaSwitchReason.CLASS_VERSION, 21, 17, "java", restarting=True))
    finally:
        sm.remove_callback(updated.append)
    assert updated == [server] * 3
    assert notifier.messages == [
        ("warning", "Java 17 is too old for server 'Test': it now uses automatic Java "
                    "(Java 21)"),
        ("warning", "The Java of server 'Test' was not found: it now uses automatic Java "
                    "(Java 21)"),
        ("warning", "Server 'Test' needs Java 21: it was moved to automatic Java and "
                    "restarted"),
    ]
    assert [e for e, _d in sent] == ["java_switched_to_auto"] * 3
    details = sent[0][1]
    assert (details["reason"], details["required"], details["found"]) == (
        "incompatible", 21, 17)
    assert not any("jdk" in str(v) for v in details.values())  # no local paths


async def test_exit_diagnosis_without_restart_is_an_error(tmp_path, notifier, sent):
    server = make_server(tmp_path)
    await sm._on_server_event(server, JavaExitDiagnosis(25, False))  # pylint: disable=protected-access
    await sm._on_server_event(server, JavaExitDiagnosis(21, True))  # pylint: disable=protected-access
    assert notifier.messages == [("error", "Server 'Test' needs Java 25 or newer to start")]


async def test_installation_telemetry(tmp_path, sent):
    server = make_server(tmp_path)
    await sm._on_server_event(server, ServerInstalled(  # pylint: disable=protected-access
        True, 12.345, ServerType.PAPER, "1.21.4"))
    await sm._on_server_event(server, ServerInstalled(  # pylint: disable=protected-access
        False, 1.0, ServerType.PAPER, "1.21.4", InstallCancelledError("stop")))
    assert [e for e, _d in sent] == ["server_install"] * 2
    assert (sent[0][1]["success"], sent[0][1]["duration_s"]) == (True, 12.3)
    assert sent[1][1]["error"] == "InstallCancelledError"


def test_java_install_telemetry_runs_in_background():
    event = JavaInstallFinished(21, 21, "windows", "x64", True, 30.04)
    with mock.patch.object(sm, "_send_event_in_background") as send:
        sm._on_java_installed(event)  # pylint: disable=protected-access
    send.assert_called_once_with("java_install", {
        "major": 21, "feature": 21, "os": "windows", "arch": "x64", "success": True,
        "duration_s": 30.0})


def test_app_listens_to_java_downloads_and_server_events(tmp_path):
    assert sm._on_java_installed in sm.manager.java._listeners  # pylint: disable=protected-access
    server = make_server(tmp_path)
    sm._attach(server)  # pylint: disable=protected-access
    try:
        assert sm._on_server_event in server._event_listeners  # pylint: disable=protected-access
    finally:
        sm._detach(server)  # pylint: disable=protected-access
    assert sm._on_server_event not in server._event_listeners  # pylint: disable=protected-access


def test_java_dir_is_in_the_app_data():
    assert sm.manager.java.java_dir == Path(sm.mcssettings.JAVA_DIR_PATH)


def test_start_server_reports_java_errors(tmp_path, prefs, notifier):
    server = make_server(tmp_path)

    async def run():
        with mock.patch.object(sm, "_enable_query", new=mock.AsyncMock()), \
                mock.patch.object(server, "start", new=mock.AsyncMock(
                    side_effect=JavaNotInstalledError("x", required=21))):
            await sm.start_server(server)

    asyncio.run(run())
    assert notifier.messages == [
        ("error", "Java 21 is needed and couldn't be downloaded. Check your internet "
                  "connection")]
