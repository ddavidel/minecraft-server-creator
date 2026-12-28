"""The mods/plugins section: sidebar entry, page, confirmations."""

import zipfile
from pathlib import Path
from unittest import mock

import pytest
from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
from PySide6.QtGui import QDropEvent

from mcsc import FabricServer, ServerConfig, ServerState, ServerType, VanillaServer

from mcsc_gui.core import addon_catalog, modrinth
from mcsc_gui.core import server_manager as sm
from mcsc_gui.core.server_prefs import ServerPrefs
from mcsc_gui.ui import addon_actions
from mcsc_gui.ui.dialogs.addon_plan import InstallAddonDialog, UpdateAddonsDialog
from mcsc_gui.ui.dialogs.addon_search import AddonSearchDialog
from mcsc_gui.ui.navigator import ADDONS, SERVER, Route
from mcsc_gui.ui.pages.server_addons import ServerAddonsPage
from mcsc_gui.ui.pages.server_overview import ServerOverviewPage
from mcsc_gui.ui.server_events import ServerEvents
from mcsc_gui.ui.widgets.sidebar import Sidebar

from fake_modrinth import FakeModrinth


@pytest.fixture
def prefs(tmp_path):
    with mock.patch.object(sm, "prefs", ServerPrefs(tmp_path / "prefs.json")) as p, \
            mock.patch.object(sm, "_settings", lambda: {}):
        yield p


@pytest.fixture
def events():
    e = ServerEvents(track_registry=False)
    yield e
    e.close()


@pytest.fixture
def no_telemetry():
    async def fake_send(_event, details=None):  # pylint: disable=unused-argument
        return None

    with mock.patch.object(sm, "send_event_async", fake_send):
        yield


def make_typed(tmp_path: Path, cls, server_type, server_id="mod"):
    path = tmp_path / server_id
    path.mkdir(parents=True, exist_ok=True)
    return cls(ServerConfig("Modded", "1.21.4", server_type, ram_gb=2, id=server_id, path=path))


def make_jar(folder: Path, name: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    with zipfile.ZipFile(path, "w") as jar:
        jar.writestr("fabric.mod.json", '{"name": "Nice Mod", "version": "1.2.3"}')
    return path


def open_page(qtbot, page):
    qtbot.addWidget(page)
    page.resize(1100, 760)
    page.show()
    return page


# ------------------------------------------------------------------ sidebar


def test_sidebar_entry_follows_the_server_type(qtbot, tmp_path, make_server, prefs):
    sidebar = Sidebar()
    qtbot.addWidget(sidebar)
    sidebar.show()
    entry = sidebar.section_buttons[ADDONS]

    sidebar.show_server(make_server(), SERVER)  # Paper
    assert entry.isVisible() and entry.text() == "Plugins"

    sidebar.show_server(make_typed(tmp_path, FabricServer, ServerType.FABRIC), SERVER)
    assert entry.isVisible() and entry.text() == "Mods"

    sidebar.show_server(make_typed(tmp_path, VanillaServer, ServerType.VANILLA, "van"), SERVER)
    assert not entry.isVisible()


# --------------------------------------------------------------------- page


def test_page_lists_the_plugins(qtbot, make_server, events, prefs):
    server = make_server()
    events.attach(server)
    make_jar(server.path / "plugins", "nice.jar")
    (server.path / "plugins" / "notes.txt").write_text("x", encoding="utf-8")
    page = open_page(qtbot, ServerAddonsPage(server, events))
    assert page.page_title() == "Test · Plugins"
    assert page.add_button.text() == "Add plugins"
    assert [a.filename for a in page.table.addons] == ["nice.jar"]
    row = page.table.rows[0]
    assert row.name_label.text() == "Nice Mod" and row.file_label.isVisibleTo(row)
    assert row.version_label.text() == "1.2.3"
    assert not page.table.empty_state.isVisibleTo(page.table)


def test_page_empty_state_without_folder(qtbot, tmp_path, events, prefs):
    server = make_typed(tmp_path, FabricServer, ServerType.FABRIC)
    page = open_page(qtbot, ServerAddonsPage(server, events))
    assert page.table.addons == []
    assert page.table.empty_state.isVisibleTo(page.table)
    assert page.table.empty_state.title_label.text() == "No mods installed"
    assert page.add_button.isEnabled()  # the folder is created by the first add


def test_actions_disabled_while_running(qtbot, make_server, events, prefs):
    server = make_server()
    events.attach(server)
    make_jar(server.path / "plugins", "nice.jar")
    page = open_page(qtbot, ServerAddonsPage(server, events))
    assert page.add_button.isEnabled() and page.table.rows[0].remove_button.isEnabled()
    server._state = ServerState.RUNNING  # pylint: disable=protected-access
    page.refresh()
    assert not page.add_button.isEnabled()
    assert page.add_button.toolTip() == "Stop the server to change its plugins"
    remove = page.table.rows[0].remove_button
    assert not remove.isEnabled() and remove.toolTip() == "Stop the server to change its plugins"


def test_add_from_file_dialog_refreshes_the_table(qtbot, bridge, tmp_path, events, prefs,
                                                  no_telemetry):
    server = make_typed(tmp_path, FabricServer, ServerType.FABRIC)
    sources = [str(make_jar(tmp_path / "downloads", "a.jar")),
               str(make_jar(tmp_path / "downloads", "b.jar"))]
    sm.on_addons_changed(events._on_addons_changed)  # pylint: disable=protected-access
    try:
        page = open_page(qtbot, ServerAddonsPage(server, events,
                                                 pick_files=lambda _p, _s: sources))
        page.add_button.click()
        qtbot.waitUntil(lambda: len(page.table.rows) == 2, timeout=3000)
    finally:
        sm.remove_callback(events._on_addons_changed)  # pylint: disable=protected-access
    assert [a.filename for a in page.table.addons] == ["a.jar", "b.jar"]


def test_add_asks_before_replacing(qtbot, host, bridge, tmp_path, events, prefs):
    server = make_typed(tmp_path, FabricServer, ServerType.FABRIC)
    make_jar(server.path / "mods", "same.jar")
    sources = [str(make_jar(tmp_path / "downloads", "same.jar")),
               str(make_jar(tmp_path / "downloads", "new.jar"))]
    result = sm.AddResult()
    with mock.patch.object(sm, "add_addons", new=mock.AsyncMock(return_value=result)) as add:
        addon_actions.add(host, server, sources)
        dialog = host.findChild(addon_actions.ReplaceAddonDialog)
        assert dialog is not None and dialog.filename == "same.jar"
        dialog.confirm_button.click()
        qtbot.waitUntil(lambda: add.await_count == 1, timeout=3000)
    overwrite = add.call_args.kwargs["overwrite"]
    assert overwrite("same.jar") and not overwrite("new.jar")


def test_add_skip_keeps_the_installed_file(qtbot, host, bridge, tmp_path, events, prefs):
    server = make_typed(tmp_path, FabricServer, ServerType.FABRIC)
    make_jar(server.path / "mods", "same.jar")
    source = str(make_jar(tmp_path / "downloads", "same.jar"))
    with mock.patch.object(sm, "add_addons",
                           new=mock.AsyncMock(return_value=sm.AddResult())) as add:
        addon_actions.add(host, server, [source])
        dialog = host.findChild(addon_actions.ReplaceAddonDialog)
        dialog.cancel_button.click()  # Skip
        qtbot.waitUntil(lambda: add.await_count == 1, timeout=3000)
    assert not add.call_args.kwargs["overwrite"]("same.jar")


def test_drop_adds_the_files(qtbot, tmp_path, events, prefs):
    server = make_typed(tmp_path, FabricServer, ServerType.FABRIC)
    page = open_page(qtbot, ServerAddonsPage(server, events))
    jar = make_jar(tmp_path / "downloads", "drop.jar")
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(jar))])
    event = QDropEvent(QPointF(10, 10), Qt.DropAction.CopyAction, mime,
                       Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    with mock.patch.object(addon_actions, "add") as add:
        page.dropEvent(event)
    assert [Path(p) for p in add.call_args.args[2]] == [jar]


def test_remove_dialog_mentions_the_kept_data_folder(host, make_server):
    server = make_server()
    make_jar(server.path / "plugins", "nice.jar")
    addon = sm.list_addons(server)[0]
    dialog = addon_actions.RemoveAddonDialog(host, server, addon)
    assert "data folder are kept" in dialog.message_label.text()
    assert dialog.cancel_button.isDefault()


def test_remove_confirmed_deletes_the_file(qtbot, host, bridge, make_server, prefs,
                                           no_telemetry):
    server = make_server()
    make_jar(server.path / "plugins", "nice.jar")
    addon = sm.list_addons(server)[0]
    addon_actions.confirm_remove(host, server, addon)
    dialog = host.findChild(addon_actions.RemoveAddonDialog)
    dialog.confirm_button.click()
    qtbot.waitUntil(lambda: not (server.path / "plugins" / "nice.jar").exists(), timeout=3000)


def test_added_message():
    server = mock.Mock(supports_addons=True, addon_kind=sm.AddonKind.MOD)
    assert addon_actions.added_message(server, 1) == "1 mod added"
    assert addon_actions.added_message(server, 2) == "2 mods added"


# -------------------------------------------------------------- main window


def test_main_window_redirects_vanilla_addons_route(qtbot, bridge, tmp_path, prefs):
    from mcsc import ServerManager  # pylint: disable=import-outside-toplevel

    from mcsc_gui.ui.main_window import MainWindow  # pylint: disable=import-outside-toplevel

    manager = ServerManager(tmp_path / "servers", tmp_path / "servers.json",
                            backups_dir=tmp_path / "backups")
    vanilla = manager.register(
        make_typed(tmp_path, VanillaServer, ServerType.VANILLA, "van").config)
    modded = manager.register(make_typed(tmp_path, FabricServer, ServerType.FABRIC).config)
    events = ServerEvents(track_registry=False)
    events.attach_all([vanilla, modded])
    with mock.patch.object(sm, "manager", manager):
        window = MainWindow(events, bridge, native_title_bar=True)
        qtbot.addWidget(window)
        try:
            window.navigator.to_section(modded.id, ADDONS)
            assert isinstance(window.navigator.current_page, ServerAddonsPage)
            assert window.sidebar.section_buttons[ADDONS].isChecked()
            assert window.title_bar.title_label.text() == "Modded · Mods"

            window.navigator.to_section(vanilla.id, ADDONS)
            qtbot.waitUntil(lambda: window.navigator.current_route == Route(SERVER, (vanilla.id,)),
                            timeout=2000)
            assert isinstance(window.navigator.current_page, ServerOverviewPage)
        finally:
            events.close()


# ----------------------------------------------------------------- Modrinth


@pytest.fixture
def api(monkeypatch):
    fake = FakeModrinth()
    monkeypatch.setattr(modrinth.requests, "request", fake.request)
    return fake


@pytest.fixture
def live_events(events):
    """``events`` told about the changes, like in the app."""
    sm.on_addons_changed(events._on_addons_changed)  # pylint: disable=protected-access
    sm.on_server_busy_changed(events._on_busy_changed)  # pylint: disable=protected-access
    yield events
    sm.remove_callback(events._on_addons_changed)  # pylint: disable=protected-access
    sm.remove_callback(events._on_busy_changed)  # pylint: disable=protected-access


def open_search(qtbot, host, server, events, count):
    dialog = AddonSearchDialog(host, server, events)
    dialog.open()
    qtbot.waitUntil(lambda: len(dialog.rows) == count, timeout=3000)
    return dialog


def test_opening_the_page_never_asks_modrinth(qtbot, api, bridge, make_server, events, prefs):
    server = make_server()
    make_jar(server.path / "plugins", "nice.jar")
    page = open_page(qtbot, ServerAddonsPage(server, events))
    qtbot.wait(50)
    assert api.calls == [] and page.updates_bar.isHidden()


def test_search_and_install_with_dependencies(qtbot, api, host, bridge, tmp_path, live_events,
                                              prefs, no_telemetry):
    server = make_typed(tmp_path, FabricServer, ServerType.FABRIC)
    api.add("bridge", "1", deps=[("required", "library", None, None)])
    api.add("library", "1")
    dialog = open_search(qtbot, host, server, live_events, 2)
    assert dialog.any_version.isHidden() and not dialog.more_button.isVisibleTo(dialog)
    row = dialog.rows[0]
    assert row.install_button.isVisibleTo(row) and row.installed_label.isHidden()
    row.install_button.click()
    assert not dialog.rows[1].install_button.isEnabled()  # one at a time
    qtbot.waitUntil(lambda: host.findChild(InstallAddonDialog) is not None, timeout=3000)
    summary = host.findChild(InstallAddonDialog)
    assert summary.lines == ["Bridge 1", "Library 1"] and summary.warnings == []
    summary.confirm_button.click()
    qtbot.waitUntil(lambda: not row.installed_label.isHidden(), timeout=3000)
    assert not dialog.rows[1].installed_label.isHidden()
    assert len(sm.list_addons(server)) == 2


def test_cancelled_install_can_be_retried(qtbot, api, host, bridge, tmp_path, events, prefs):
    server = make_typed(tmp_path, FabricServer, ServerType.FABRIC)
    api.add("a", "1", channel="beta")
    dialog = open_search(qtbot, host, server, events, 1)
    dialog.rows[0].install_button.click()
    qtbot.waitUntil(lambda: host.findChild(InstallAddonDialog) is not None, timeout=3000)
    summary = host.findChild(InstallAddonDialog)
    assert "beta" in summary.warnings[0]
    summary.cancel_button.click()
    assert dialog.rows[0].install_button.isEnabled() and sm.list_addons(server) == []


def test_search_while_running_cannot_install(qtbot, api, host, bridge, make_server, events, prefs):
    server = make_server()
    api.add("a", "1", loaders=("paper",))
    server._state = ServerState.RUNNING  # pylint: disable=protected-access
    dialog = open_search(qtbot, host, server, events, 1)
    assert not dialog.any_version.isHidden()
    assert dialog.reason_label.text() == "Stop the server to change its plugins"
    assert not dialog.rows[0].install_button.isEnabled()
    server._state = ServerState.STOPPED  # pylint: disable=protected-access
    events.state_changed.emit(server.id, "running", "stopped")
    assert dialog.rows[0].install_button.isEnabled() and dialog.reason_label.isHidden()


def test_search_pages_errors_and_old_answers(qtbot, api, host, bridge, tmp_path, events, prefs):
    server = make_typed(tmp_path, FabricServer, ServerType.FABRIC)
    for index in range(25):
        api.add(f"mod{index:02}", "1")
    dialog = open_search(qtbot, host, server, events, 20)
    dialog.more_button.click()
    qtbot.waitUntil(lambda: len(dialog.rows) == 25, timeout=3000)
    assert dialog.more_button.isHidden()

    dialog.search_edit.setText("mod0")  # searched after a pause
    qtbot.waitUntil(lambda: len(dialog.rows) == 10, timeout=3000)
    dialog.search_edit.setText("mod1")
    dialog.search()
    dialog.search_edit.setText("mod24")
    dialog.search()
    qtbot.waitUntil(lambda: len(dialog.rows) == 1, timeout=3000)
    qtbot.wait(50)
    assert [r.project.id for r in dialog.rows] == ["mod24"]

    api.status = 429
    dialog.search()
    qtbot.waitUntil(lambda: dialog.retry_button.isVisibleTo(dialog), timeout=3000)
    assert "Too many requests" in dialog.status_label.text()
    api.status = None
    dialog.retry_button.click()
    qtbot.waitUntil(lambda: dialog.stack.currentWidget() is dialog.scroll, timeout=3000)


def test_check_and_update_all(qtbot, api, bridge, tmp_path, live_events, prefs, no_telemetry):
    server = make_typed(tmp_path, FabricServer, ServerType.FABRIC)
    folder = sm.addons_folder(server)
    for name in ("a", "b"):
        (folder / f"{name}-1.jar").write_bytes(api.add(name, "1"))
        api.add(name, "2", day=1)
    make_jar(folder, "mine.jar")
    page = open_page(qtbot, ServerAddonsPage(server, live_events))
    page.check_button.click()
    qtbot.waitUntil(lambda: page.updates_bar.isVisible(), timeout=3000)
    assert page.updates_label.text() == "2 updates available"
    rows = page.table.rows
    assert rows[0].update_button.isVisible() and rows[0].new_version_label.text() == "→ 2"
    assert rows[2].update_label.text() == "Not on Modrinth"

    # One file replaced by another: no question, and the other results are kept
    rows[0].update_button.click()
    qtbot.waitUntil(lambda: page.updates_label.text() == "1 update available", timeout=3000)
    qtbot.waitUntil(page.update_all_button.isEnabled, timeout=3000)
    assert [a.filename for a in page.table.addons] == ["a-2.jar", "b-1.jar", "mine.jar"]

    server._state = ServerState.RUNNING  # pylint: disable=protected-access
    page.refresh()
    assert not page.update_all_button.isEnabled() and page.check_button.isEnabled()
    assert not page.table.rows[1].update_button.isEnabled()


def test_update_all_asks_first(qtbot, api, host, bridge, make_server, events, prefs):
    server = make_server()
    folder = sm.addons_folder(server)
    for name in ("a", "b", "c"):
        (folder / f"{name}.jar").write_bytes(api.add(name, "1", loaders=("spigot",)))
        api.add(name, "2", day=1, loaders=("spigot",),
                deps=[("required", "gone", None, None)] if name == "c" else ())
    finished = []
    addon_actions.update(host, server, addon_catalog.check_updates(server),
                         on_done=lambda: finished.append(True))
    qtbot.waitUntil(lambda: host.findChild(UpdateAddonsDialog) is not None, timeout=3000)
    dialog = host.findChild(UpdateAddonsDialog)
    assert dialog.title_label.text() == "Update 2 plugins?"
    assert dialog.lines == ["A 1 → 2", "B 1 → 2"]
    assert "c.jar" in dialog.warnings[0] and "backup" in dialog.warnings[-1]
    dialog.cancel_button.click()
    assert finished == [True] and len(sm.list_addons(server)) == 3
