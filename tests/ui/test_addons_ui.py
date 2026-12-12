"""The mods/plugins section: sidebar entry, page, confirmations."""

import zipfile
from pathlib import Path
from unittest import mock

import pytest
from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
from PySide6.QtGui import QDropEvent

from mcsc import FabricServer, ServerConfig, ServerState, ServerType, VanillaServer

from mcsc_gui.core import server_manager as sm
from mcsc_gui.core.server_prefs import ServerPrefs
from mcsc_gui.ui import addon_actions
from mcsc_gui.ui.navigator import ADDONS, SERVER, Route
from mcsc_gui.ui.pages.server_addons import ServerAddonsPage
from mcsc_gui.ui.pages.server_overview import ServerOverviewPage
from mcsc_gui.ui.server_events import ServerEvents
from mcsc_gui.ui.widgets.sidebar import Sidebar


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
