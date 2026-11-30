"""Updating a server to another version through the app core (pymcsc swaps the files)."""

import asyncio
from pathlib import Path
from unittest import mock

import pytest

from mcsc import (
    BackupKind,
    DownloadError,
    ServerBusyError,
    ServerConfig,
    ServerRunningError,
    ServerState,
    ServerType,
    VersionCatalog,
)

from mcsc_gui.core import server_manager as sm
from test_backups import app, hashes, make_registered  # noqa: F401  pylint: disable=unused-import

CATALOG = {
    ServerType.VANILLA: {v: f"https://example.invalid/vanilla-{v}.jar"
                         for v in ("1.20.4", "1.21.4", "1.21.5", "24w14a")},
    ServerType.PAPER: {v: f"https://example.invalid/paper-{v}.jar"
                       for v in ("1.20.4", "1.21.4", "1.21.5", "1.21.6")},
    ServerType.FORGE: {v: f"https://example.invalid/forge-{v}.jar"
                       for v in ("1.20.1-47.3.0", "1.20.1-47.4.0", "1.21.1-52.0.1")},
}


@pytest.fixture
def upgrade_app(app):  # noqa: F811
    app.manager.catalog = VersionCatalog(data=CATALOG)
    with mock.patch.object(sm.mcssettings, "JAR_VERSIONS_FILTER", "stable"):
        yield app


@pytest.fixture
def downloads(monkeypatch):
    calls = []

    def fake_download(url, destination, **_):
        calls.append(url)
        Path(destination).write_bytes(f"jar:{url}".encode())
        return Path(destination)

    monkeypatch.setattr("mcsc.servers.base.download_file", fake_download)
    monkeypatch.setattr("mcsc.servers.forge.download_file", fake_download)
    return calls


def make_paper(app, version="1.21.4"):  # noqa: F811
    server = make_registered(app)
    (server.path / "server.jar").write_bytes(b"old jar")
    (server.path / "plugins").mkdir()
    (server.path / "plugins" / "Foo.jar").write_bytes(b"plugin")
    server.config.version = version
    app.manager.save()
    return server


def make_forge(app, version="1.20.1-47.3.0"):  # noqa: F811
    path = app.manager.servers_dir / "forge"
    (path / "server").mkdir(parents=True)
    config = ServerConfig("Modded", version, ServerType.FORGE, ram_gb=4, id="forge", path=path)
    return app.manager.register(config)


# ------------------------------------------------------------------ targets


def test_targets_are_newer_versions_of_the_same_type(upgrade_app):
    server = make_paper(upgrade_app)
    assert sm.upgrade_targets(server) == ["1.21.6", "1.21.5"]
    assert sm.upgrade_targets(server, include_older=True) == ["1.21.6", "1.21.5", "1.20.4"]


def test_targets_follow_the_stable_filter(upgrade_app):
    server = make_registered(upgrade_app)
    server.config.server_type = ServerType.VANILLA
    assert "24w14a" not in sm.upgrade_targets(server, include_older=True)
    with mock.patch.object(sm.mcssettings, "JAR_VERSIONS_FILTER", "all"):
        assert "24w14a" in sm.upgrade_targets(server, include_older=True)


def test_targets_when_latest_or_unknown(upgrade_app):
    server = make_paper(upgrade_app, "1.21.6")
    assert sm.upgrade_targets(server) == []
    # A version no longer in the catalog still compares by version_key
    server.config.version = "1.21.5.1"
    assert sm.upgrade_targets(server) == ["1.21.6"]
    # Legacy servers without a parsable version get every version
    server.config.version = ""
    assert sm.upgrade_targets(server) == ["1.21.6", "1.21.5", "1.21.4", "1.20.4"]


def test_targets_raise_when_the_catalog_is_unreachable(upgrade_app):
    server = make_paper(upgrade_app)
    with mock.patch.object(upgrade_app.manager.catalog, "versions",
                           side_effect=DownloadError("offline")):
        with pytest.raises(DownloadError):
            sm.upgrade_targets(server)


# --------------------------------------------------------------------- plan


def test_plan_paper_upgrade_warns_about_plugins(upgrade_app):
    plan = sm.upgrade_plan(make_paper(upgrade_app), "1.21.5")
    assert not plan.is_downgrade and not plan.backup_required
    assert not plan.changes_minecraft_version
    assert plan.warnings == ["Plugins are not updated: check that they support the new version."]


def test_plan_downgrade_requires_backup(upgrade_app):
    plan = sm.upgrade_plan(make_paper(upgrade_app), "1.20.4")
    assert plan.is_downgrade and plan.backup_required
    assert "downgrade worlds" in plan.warnings[0]


def test_plan_forge(upgrade_app):
    server = make_forge(upgrade_app)
    same_mc = sm.upgrade_plan(server, "1.20.1-47.4.0")
    assert not same_mc.changes_minecraft_version
    assert same_mc.warnings == [
        "Mods are not updated and may not be compatible with the new version."]
    other_mc = sm.upgrade_plan(server, "1.21.1-52.0.1")
    assert other_mc.changes_minecraft_version and not other_mc.backup_required
    assert "mods will almost certainly need to be replaced" in other_mc.warnings[-1]


def test_plan_unknown_version_requires_backup(upgrade_app):
    server = make_paper(upgrade_app, "")
    plan = sm.upgrade_plan(server, "1.20.4")
    assert plan.backup_required and not plan.is_downgrade
    assert any("unknown" in w for w in plan.warnings)


# ------------------------------------------------------------------ upgrade


def test_upgrade_keeps_files_backs_up_and_notifies(upgrade_app, downloads):
    server = make_paper(upgrade_app)
    before = hashes(server.path)

    backup = asyncio.run(sm.upgrade_server(server, "1.21.5"))

    assert downloads == ["https://example.invalid/paper-1.21.5.jar"]
    assert server.version == "1.21.5"
    reloaded = sm.ServerManager(upgrade_app.manager.servers_dir, upgrade_app.manager.registry_file)
    reloaded.load()
    assert reloaded.get(server.id).version == "1.21.5"
    after = hashes(server.path)
    assert after.pop("server.jar") != before.pop("server.jar")
    assert after == before  # world, properties, eula, plugins untouched

    assert backup.kind is BackupKind.BEFORE_UPGRADE and backup.version == "1.21.4"
    assert sm.list_backups(server) == [backup]
    assert upgrade_app.events == [("busy", "srv", True), ("busy", "srv", False),
                                  ("updated", "srv"), ("backups", "srv")]
    assert not sm.is_busy(server)
    event, details = upgrade_app.sent[-1]
    assert event == "server_update"
    assert details["from_version"] == "1.21.4" and details["to_version"] == "1.21.5"
    assert details["version"] == "1.21.5" and details["downgrade"] is False
    assert not any(isinstance(v, str) and str(upgrade_app.tmp) in v for v in details.values())


def test_upgrade_without_backup(upgrade_app, downloads):
    server = make_paper(upgrade_app)
    assert asyncio.run(sm.upgrade_server(server, "1.21.5", backup=False)) is None
    assert sm.list_backups(server) == []
    assert ("backups", "srv") not in upgrade_app.events


def test_downgrade_refuses_to_skip_the_backup(upgrade_app, downloads):
    server = make_paper(upgrade_app)
    with pytest.raises(ValueError, match="backup is required"):
        asyncio.run(sm.upgrade_server(server, "1.20.4", backup=False))
    assert downloads == [] and server.version == "1.21.4"
    asyncio.run(sm.upgrade_server(server, "1.20.4"))
    assert server.version == "1.20.4"
    assert upgrade_app.sent[-1][1]["downgrade"] is True


def test_failed_upgrade_leaves_the_server_as_it_was(upgrade_app, monkeypatch):
    server = make_paper(upgrade_app)
    before = hashes(server.path)

    def offline(url, destination, **_):
        raise DownloadError("offline")

    monkeypatch.setattr("mcsc.servers.base.download_file", offline)
    with pytest.raises(DownloadError):
        asyncio.run(sm.upgrade_server(server, "1.21.5"))

    assert server.version == "1.21.4"
    assert hashes(server.path) == before
    assert not sm.is_busy(server)
    assert ("updated", "srv") in upgrade_app.events  # the UI re-reads the server anyway
    assert not any(event == "server_update" for event, _ in upgrade_app.sent)
    assert sm.error_message(DownloadError("x")) == \
        "Download failed. Check your internet connection"


def test_upgrade_refused_while_running_or_busy(upgrade_app, downloads):
    server = make_paper(upgrade_app)
    server._state = ServerState.RUNNING  # pylint: disable=protected-access
    assert not sm.can_upgrade(server)
    assert sm.upgrade_block_reason(server) == "Stop the server to update it"
    with pytest.raises(ServerRunningError):
        asyncio.run(sm.upgrade_server(server, "1.21.5"))
    server._state = ServerState.STOPPED  # pylint: disable=protected-access

    sm._operations[server.id] = "backup"  # pylint: disable=protected-access
    try:
        assert sm.upgrade_block_reason(server) == "Backing up…"
        with pytest.raises(ServerBusyError):
            asyncio.run(sm.upgrade_server(server, "1.21.5"))
    finally:
        sm._operations.clear()  # pylint: disable=protected-access
    assert downloads == [] and server.version == "1.21.4"


def test_start_refused_during_upgrade(upgrade_app, monkeypatch):
    server = make_paper(upgrade_app)

    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()
        loop = asyncio.get_running_loop()

        def slow_download(url, destination, **_):
            loop.call_soon_threadsafe(started.set)
            asyncio.run_coroutine_threadsafe(release.wait(), loop).result()
            Path(destination).write_bytes(b"new")
            return Path(destination)

        monkeypatch.setattr("mcsc.servers.base.download_file", slow_download)
        task = asyncio.create_task(sm.upgrade_server(server, "1.21.5", backup=False))
        await started.wait()
        assert sm.is_upgrading(server)
        assert sm.activity_label(server) == "Updating version…"
        assert not sm.can_start(server)
        assert sm.any_operation_running()
        with mock.patch.object(server, "start") as start:
            await sm.start_server(server)
            start.assert_not_called()
        release.set()
        await task

    asyncio.run(scenario())
    assert server.version == "1.21.5"
    assert not sm.is_upgrading(server)
    assert any(kind == "error" for kind, _ in upgrade_app.notifier.messages)
