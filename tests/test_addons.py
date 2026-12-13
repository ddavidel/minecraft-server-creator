"""Mods/plugins through the app core (pymcsc copies and deletes the files)."""

import zipfile
from pathlib import Path
from unittest import mock

import pytest

from mcsc import (
    AddonKind,
    AddonNotFoundError,
    AddonsNotSupportedError,
    FabricServer,
    ForgeServer,
    PaperServer,
    ServerBusyError,
    ServerConfig,
    ServerRunningError,
    ServerState,
    ServerType,
    VanillaServer,
)

from mcsc_gui.core import server_manager as sm

SERVER_CLASSES = {
    ServerType.VANILLA: VanillaServer,
    ServerType.PAPER: PaperServer,
    ServerType.FABRIC: FabricServer,
    ServerType.FORGE: ForgeServer,
}


@pytest.fixture
def events():
    """Telemetry and addons callbacks, recorded."""
    sent, changed = [], []

    async def fake_send(event, details=None):
        sent.append((event, details))

    def on_changed(server):
        changed.append(server.id)

    sm.on_addons_changed(on_changed)
    with mock.patch.object(sm, "send_event_async", fake_send):
        yield mock.Mock(sent=sent, changed=changed)
    sm.remove_callback(on_changed)


@pytest.fixture
def make_server(tmp_path: Path):
    def make(server_type=ServerType.FABRIC, server_id="srv"):
        path = tmp_path / server_id
        path.mkdir(parents=True, exist_ok=True)
        config = ServerConfig("Test", "1.21.4", server_type, ram_gb=2, id=server_id, path=path)
        return SERVER_CLASSES[server_type](config)
    return make


def make_jar(folder: Path, name: str, content: bytes = b"{}") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    with zipfile.ZipFile(path, "w") as jar:
        jar.writestr("fabric.mod.json", content)
    return path


# ------------------------------------------------------------------ support


@pytest.mark.parametrize("server_type, kind, title", [
    (ServerType.PAPER, AddonKind.PLUGIN, "Plugins"),
    (ServerType.FABRIC, AddonKind.MOD, "Mods"),
    (ServerType.FORGE, AddonKind.MOD, "Mods"),
])
def test_supported_types(make_server, server_type, kind, title):
    server = make_server(server_type)
    assert sm.supports_addons(server)
    assert sm.addon_kind(server) is kind
    assert sm.addons_title(server) == title


def test_vanilla_has_no_addons(make_server):
    server = make_server(ServerType.VANILLA)
    assert not sm.supports_addons(server)
    assert sm.addon_kind(server) is None
    assert sm.list_addons(server) == []
    assert not sm.can_manage_addons(server)
    with pytest.raises(AddonsNotSupportedError):
        sm.addons_folder(server)


def test_forge_mods_are_in_the_server_subfolder(make_server):
    server = make_server(ServerType.FORGE)
    assert sm.addons_folder(server) == server.path / "server" / "mods"
    assert (server.path / "server" / "mods").is_dir()


def test_list_without_folder_is_empty(make_server):
    assert sm.list_addons(make_server(ServerType.PAPER)) == []


def test_list_only_jars(make_server):
    server = make_server(ServerType.PAPER)
    plugins = server.path / "plugins"
    make_jar(plugins, "b.jar")
    make_jar(plugins, "A.jar")
    (plugins / "A").mkdir()
    (plugins / "old.jar.disabled").write_bytes(b"x")
    assert [a.filename for a in sm.list_addons(server)] == ["A.jar", "b.jar"]


# --------------------------------------------------------------- can manage


def test_block_reason(make_server):
    server = make_server(ServerType.FABRIC)
    assert sm.can_manage_addons(server) and sm.addons_block_reason(server) is None
    server._state = ServerState.RUNNING  # pylint: disable=protected-access
    assert not sm.can_manage_addons(server)
    assert sm.addons_block_reason(server) == "Stop the server to change its mods"
    server._state = ServerState.STOPPED  # pylint: disable=protected-access
    with sm._operation(server, "backup"):  # pylint: disable=protected-access
        assert not sm.can_manage_addons(server)
        assert sm.addons_block_reason(server) == "Backing up…"


def test_plugin_block_reason(make_server):
    server = make_server(ServerType.PAPER)
    server._state = ServerState.STARTING  # pylint: disable=protected-access
    assert sm.addons_block_reason(server) == "Stop the server to change its plugins"


# ---------------------------------------------------------------------- add


async def test_add_addons(make_server, events, tmp_path):
    server = make_server(ServerType.FABRIC)
    sources = [make_jar(tmp_path / "downloads", "one.jar"),
               make_jar(tmp_path / "downloads", "two.jar")]
    busy = []

    def on_busy(s):
        busy.append(sm.server_operation(s))

    sm.on_server_busy_changed(on_busy)
    try:
        result = await sm.add_addons(server, sources)
    finally:
        sm.remove_callback(on_busy)
    assert [a.filename for a in result.added] == ["one.jar", "two.jar"]
    assert result.skipped == [] and result.failed == []
    assert sorted(p.name for p in (server.path / "mods").iterdir()) == ["one.jar", "two.jar"]
    assert busy == [sm.ADD_ADDONS_OPERATION, None]
    assert events.changed == [server.id]
    event, details = events.sent[0]
    assert event == "addon_added"
    assert details["count"] == 2 and details["addon_kind"] == "mod"
    assert "one.jar" not in str(details)


async def test_add_invalid_files_does_not_stop_the_others(make_server, events, tmp_path):
    server = make_server(ServerType.PAPER)
    downloads = tmp_path / "downloads"
    good = make_jar(downloads, "good.jar")
    text = downloads / "readme.txt"
    text.write_text("hi", encoding="utf-8")
    broken = downloads / "broken.jar"
    broken.write_bytes(b"not a zip")
    result = await sm.add_addons(server, [text, broken, good])
    assert [a.filename for a in result.added] == ["good.jar"]
    assert [name for name, _error in result.failed] == ["readme.txt", "broken.jar"]
    assert all(error == "This file is not a valid .jar mod or plugin"
               for _name, error in result.failed)
    assert sorted(p.name for p in (server.path / "plugins").iterdir()) == ["good.jar"]


async def test_add_existing_skips_or_replaces(make_server, events, tmp_path):
    server = make_server(ServerType.FABRIC)
    make_jar(server.path / "mods", "mod.jar", b'{"version": "1"}')
    new = make_jar(tmp_path / "downloads", "mod.jar", b'{"version": "2"}')

    result = await sm.add_addons(server, [new])
    assert result.skipped == ["mod.jar"] and not result.added
    assert sm.list_addons(server)[0].version == "1"
    assert events.changed == [] and events.sent == []

    asked = []
    result = await sm.add_addons(server, [new], overwrite=lambda n: asked.append(n) or True)
    assert asked == ["mod.jar"]
    assert [a.version for a in result.added] == ["2"]


async def test_add_needs_a_stopped_idle_server(make_server, events, tmp_path):
    server = make_server(ServerType.FABRIC)
    source = make_jar(tmp_path / "downloads", "mod.jar")
    server._state = ServerState.RUNNING  # pylint: disable=protected-access
    with pytest.raises(ServerRunningError):
        await sm.add_addons(server, [source])
    server._state = ServerState.STOPPED  # pylint: disable=protected-access
    with sm._operation(server, "backup"):  # pylint: disable=protected-access
        with pytest.raises(ServerBusyError):
            await sm.add_addons(server, [source])
    assert not (server.path / "mods").exists()
    assert not sm.is_busy(server)


async def test_add_to_vanilla_fails(make_server, events, tmp_path):
    server = make_server(ServerType.VANILLA)
    with pytest.raises(AddonsNotSupportedError):
        await sm.add_addons(server, [make_jar(tmp_path / "downloads", "mod.jar")])


# ------------------------------------------------------------------- remove


async def test_remove_addon(make_server, events):
    server = make_server(ServerType.PAPER)
    make_jar(server.path / "plugins", "plugin.jar")
    (server.path / "plugins" / "Plugin").mkdir()
    await sm.remove_addon(server, "plugin.jar")
    assert sm.list_addons(server) == []
    assert (server.path / "plugins" / "Plugin").is_dir()  # data folder kept
    assert events.changed == [server.id]
    assert events.sent[0][0] == "addon_removed" and events.sent[0][1]["count"] == 1


async def test_remove_missing_or_unsafe(make_server, events):
    server = make_server(ServerType.FABRIC)
    with pytest.raises(AddonNotFoundError):
        await sm.remove_addon(server, "missing.jar")
    with pytest.raises(Exception) as info:
        await sm.remove_addon(server, "../server.jar")
    assert sm.error_message(info.value) == "This file is not a valid .jar mod or plugin"
    assert events.changed == []


async def test_remove_needs_a_stopped_server(make_server, events):
    server = make_server(ServerType.FABRIC)
    make_jar(server.path / "mods", "mod.jar")
    server._state = ServerState.RUNNING  # pylint: disable=protected-access
    with pytest.raises(ServerRunningError):
        await sm.remove_addon(server, "mod.jar")
    assert (server.path / "mods" / "mod.jar").is_file()
