"""Mods/plugins from Modrinth: what fits a server, dependencies, updates, files."""

import json
from pathlib import Path
from unittest import mock

import pytest

from mcsc import (
    AddonExistsError,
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

from mcsc_gui import telemetry
from mcsc_gui.core import addon_catalog as catalog
from mcsc_gui.core import modrinth
from mcsc_gui.core import server_manager as sm
from mcsc_gui.core.addon_catalog import UpdateState

from fake_modrinth import FakeModrinth, jar

CLASSES = {ServerType.VANILLA: VanillaServer, ServerType.PAPER: PaperServer,
           ServerType.FABRIC: FabricServer, ServerType.FORGE: ForgeServer}


@pytest.fixture
def api(monkeypatch):
    fake = FakeModrinth()
    monkeypatch.setattr(modrinth.requests, "request", fake.request)
    return fake


@pytest.fixture
def events():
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
    def make(server_type=ServerType.FABRIC, version="1.21.4"):
        path = tmp_path / "srv"
        path.mkdir(exist_ok=True)
        return CLASSES[server_type](
            ServerConfig("Test", version, server_type, ram_gb=2, id="srv", path=path))
    return make


def put(server, name, data):
    (sm.addons_folder(server) / name).write_bytes(data)


def names(server):
    return [a.filename for a in sm.list_addons(server)]


def requires(project, version=None):
    return ("required", project, version, None)


# ------------------------------------------------------------- compatibility


@pytest.mark.parametrize("server_type, version, loaders, game", [
    (ServerType.FABRIC, "1.21.4", ("fabric",), "1.21.4"),
    (ServerType.FORGE, "1.20.6-50.1.39", ("forge",), "1.20.6"),
    (ServerType.PAPER, "26.4", ("paper", "spigot", "bukkit"), "26.4"),
])
def test_target(make_server, server_type, version, loaders, game):
    target = catalog.target(make_server(server_type, version))
    assert target.loaders == loaders and target.game_version == game
    assert target.plugins is (server_type is ServerType.PAPER)


def test_target_needs_a_known_version(make_server):
    with pytest.raises(catalog.UnknownServerVersionError) as info:
        catalog.target(make_server(version=""))
    assert "update the server first" in sm.error_message(info.value)


def facets(api):
    return [f for group in json.loads(api.calls[-1][2]["facets"]) for f in group]


def test_search_filters(api, make_server):
    catalog.search(make_server(), "x")
    assert facets(api) == ["project_type:mod", "categories:fabric", "versions:1.21.4",
                           "environment!=client_only", "environment!=singleplayer_only"]
    server = make_server(ServerType.PAPER)
    catalog.search(server, "x")
    assert "project_type:plugin" in facets(api) and "categories:bukkit" in facets(api)
    catalog.search(server, "x", any_version=True)
    assert "versions:1.21.4" not in facets(api)


def test_prefers_a_release(api, make_server):
    api.add("a", "1", day=1)
    api.add("a", "2-beta", day=2, channel="beta")
    plan = catalog.plan_install(make_server(), "a")
    assert [i.version.number for i in plan.items] == ["1"] and not plan.needs_confirmation


def test_a_beta_needs_confirmation(api, make_server):
    api.add("a", "1-alpha", day=3, channel="alpha")
    api.add("a", "1-beta", day=2, channel="beta")
    plan = catalog.plan_install(make_server(), "a")
    assert plan.items[0].version.number == "1-beta"
    assert plan.unstable and plan.needs_confirmation


def test_no_compatible_version(api, make_server):
    api.add("a", "1", game=("1.20.1",))
    with pytest.raises(catalog.NoCompatibleVersionError) as info:
        catalog.plan_install(make_server(), "a")
    assert sm.error_message(info.value) == "No version compatible with this server: A"


def test_any_version_is_flagged(api, make_server):
    api.add("a", "1", game=("1.21.11",), loaders=("spigot",))
    plan = catalog.plan_install(make_server(ServerType.PAPER), "a", any_version=True)
    assert plan.undeclared and plan.needs_confirmation


# -------------------------------------------------------------- dependencies


def test_dependencies_at_any_depth_with_cycles(api, make_server):
    api.add("a", "1", deps=[requires("b"), ("optional", "z", None, None)])
    api.add("b", "1", deps=[requires("c")])
    api.add("c", "1", deps=[requires("a"), requires("b")])
    plan = catalog.plan_install(make_server(), "a")
    assert [(i.title, i.dependency) for i in plan.items] == [
        ("A", False), ("B", True), ("C", True)]


def test_installed_dependency_is_not_added(api, make_server):
    server = make_server()
    put(server, "renamed.jar", api.add("b", "1"))
    api.add("b", "2", day=1)
    api.add("a", "1", deps=[requires("b"), requires(None, "b-2")])
    assert len(catalog.plan_install(server, "a").items) == 1


def test_exact_dependency_version(api, make_server):
    api.add("b", "1")
    api.add("b", "2", day=1)
    api.add("c", "old", game=("1.20.1",))
    api.add("c", "new", day=1)
    api.add("a", "1", deps=[requires("b", "b-1"), requires("c", "c-old")])
    items = catalog.plan_install(make_server(), "a").items
    # The exact version, unless it's for another Minecraft version
    assert [i.version.number for i in items] == ["1", "1", "new"]


def test_missing_dependency_blocks_the_install(api, make_server):
    api.add("b", "1", game=("1.20.1",))
    api.add("a", "1", deps=[requires("b"), requires("gone")])
    with pytest.raises(catalog.NoCompatibleVersionError) as info:
        catalog.plan_install(make_server(), "a")
    assert info.value.names == "B, gone"


def test_conflicts_and_external_files(api, make_server):
    server = make_server()
    put(server, "old.jar", api.add("old", "1", deps=[("incompatible", "a", None, None)]))
    api.add("a", "1", deps=[("incompatible", "old", None, None),
                            ("required", None, None, "outside.jar")])
    plan = catalog.plan_install(server, "a")
    assert plan.conflicts == [("Old", "A")] and plan.external == ["outside.jar"]
    assert plan.needs_confirmation


# ------------------------------------------------------------------- install


async def test_install(api, events, make_server):
    server = make_server()
    api.add("a", "1", deps=[requires("b")])
    api.add("b", "1")
    added = await sm.install_addons(server, catalog.plan_install(server, "a"))
    assert [a.filename for a in added] == names(server) == ["a-1.jar", "b-1.jar"]
    assert events.changed == ["srv"] and not sm.is_busy(server)
    event, details = events.sent[0]
    assert event == "addon_installed" and details["count"] == 2
    assert "a-1" not in str(details)
    assert {"addon_installed", "addon_updated"} <= telemetry.ALLOWED_EVENTS


async def test_install_is_all_or_nothing(api, events, make_server):
    server = make_server()
    api.add("a", "1", deps=[requires("b")])
    api.add("b", "1", filename="taken.jar")
    put(server, "taken.jar", jar("someone else's"))
    plan = catalog.plan_install(server, "a")
    with pytest.raises(AddonExistsError):
        await sm.install_addons(server, plan)
    assert names(server) == ["taken.jar"]
    assert modrinth.file_hash(server.addons_dir / "taken.jar") != plan.items[1].file.sha512
    assert events.changed == [] and events.sent == []


async def test_corrupted_download_changes_nothing(api, events, make_server):
    server = make_server()
    api.add("a", "1", deps=[requires("b")])
    api.add("b", "1")
    plan = catalog.plan_install(server, "a")
    api.files[plan.items[1].file.url] = jar("tampered")
    with pytest.raises(modrinth.ModrinthDownloadError):
        await sm.install_addons(server, plan)
    assert names(server) == []


async def test_install_needs_a_stopped_idle_server(api, events, make_server):
    server = make_server()
    api.add("a", "1")
    plan = catalog.plan_install(server, "a")
    downloads = len(api.calls)
    server._state = ServerState.RUNNING  # pylint: disable=protected-access
    with pytest.raises(ServerRunningError):
        await sm.install_addons(server, plan)
    server._state = ServerState.STOPPED  # pylint: disable=protected-access
    with sm._operation(server, "backup"), pytest.raises(ServerBusyError):  # pylint: disable=protected-access
        await sm.install_addons(server, plan)
    assert len(api.calls) == downloads and names(server) == []


# ------------------------------------------------------------------- updates


def states(server):
    return {u.addon.filename: u.state for u in catalog.check_updates(server)}


def test_check_updates(api, make_server):
    server = make_server()
    put(server, "available.jar", api.add("a", "1"))
    api.add("a", "2", day=1)
    put(server, "current.jar", api.add("b", "1"))
    put(server, "none.jar", api.add("c", "1", game=("1.20.1",)))
    put(server, "unknown.jar", jar("mine"))
    assert states(server) == {
        "available.jar": UpdateState.AVAILABLE, "current.jar": UpdateState.CURRENT,
        "none.jar": UpdateState.NO_COMPATIBLE, "unknown.jar": UpdateState.UNKNOWN}
    assert len(api.calls) <= 4


def test_an_older_version_is_never_an_update(api, make_server):
    server = make_server()
    api.add("a", "2.21")
    put(server, "a.jar", api.add("a", "2.22", day=9, game=("1.21.11",)))
    assert states(server) == {"a.jar": UpdateState.NO_COMPATIBLE}


def test_updates_follow_the_installed_channel(api, make_server):
    server = make_server()
    put(server, "release.jar", api.add("a", "1"))
    api.add("a", "2", day=1, channel="beta")
    put(server, "beta.jar", api.add("b", "1", channel="beta"))
    api.add("b", "2", day=1, channel="beta")
    api.add("b", "3", day=2, channel="alpha")
    found = {u.addon.filename: u for u in catalog.check_updates(server)}
    assert found["release.jar"].state is UpdateState.CURRENT
    assert found["beta.jar"].latest.number == "2"


def test_ambiguous_files_are_updated_by_hand(api, make_server):
    server = make_server()
    api.add("a", "1", extra_file="a-chat.jar")
    put(server, "a-chat.jar", api.files[api.versions[0]["files"][1]["url"]])
    api.add("a", "2", day=1)
    put(server, "b-1.jar", api.add("b", "1"))
    put(server, "b-2.jar", api.add("b", "2", day=1))
    api.add("b", "3", day=2)
    assert set(states(server).values()) == {UpdateState.MANUAL}


async def update_all(server, **kwargs):
    plan = catalog.plan_updates(server, catalog.check_updates(server))
    return await sm.update_addons(server, plan, **kwargs)


async def test_update_replaces_the_files(api, events, make_server):
    server = make_server()
    put(server, "a-1.jar", api.add("a", "1"))
    api.add("a", "2", day=1, deps=[requires("lib")])
    put(server, "same.jar", api.add("b", "1", filename="same.jar"))
    api.add("b", "2", day=1, filename="same.jar", deps=[requires("lib")])
    api.add("lib", "1")
    (server.addons_dir / "config").mkdir()
    progress = []
    result = await update_all(server, progress=lambda *p: progress.append(p))
    assert result.failed == [] and progress == [(0, 2), (1, 2)]
    assert names(server) == ["a-2.jar", "lib-1.jar", "same.jar"]
    assert sm.list_addons(server)[2].name == "b-2/0"
    assert (server.addons_dir / "config").is_dir()
    assert events.sent[0][0] == "addon_updated" and events.sent[0][1]["count"] == 2


async def test_a_failure_keeps_the_old_file_and_goes_on(api, events, make_server):
    server = make_server()
    put(server, "a.jar", api.add("a", "1"))
    api.add("a", "2", day=1, deps=[requires("gone")])
    put(server, "b.jar", api.add("b", "1"))
    api.add("b", "2", day=1, filename="taken.jar", deps=[requires("lib")])
    api.add("lib", "1")
    put(server, "taken.jar", jar("someone else's"))
    put(server, "c.jar", api.add("c", "1"))
    api.add("c", "2", day=1)
    result = await update_all(server)
    assert [name for name, _error in result.failed] == ["a.jar", "b.jar"]
    # The dependency added for "b" was removed too
    assert names(server) == ["a.jar", "b.jar", "c-2.jar", "taken.jar"]


async def test_locked_file_never_leaves_two_versions(api, events, make_server):
    server = make_server()
    put(server, "a-1.jar", api.add("a", "1"))
    api.add("a", "2", day=1)
    remove = server.remove_addon

    def locked(filename):
        if filename == "a-1.jar":
            raise PermissionError("locked")
        remove(filename)

    with mock.patch.object(server, "remove_addon", locked):
        result = await update_all(server)
    assert [name for name, _error in result.failed] == ["a-1.jar"]
    assert names(server) == ["a-1.jar"] and events.changed == []
