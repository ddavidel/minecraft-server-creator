"""UI of the installation on first start and of the automatic Java."""

from unittest import mock

import pytest

from mcsc import JAVA_AUTO, IncompatibleJavaError, ServerState

from mcsc_gui.core import server_manager as sm
from mcsc_gui.core.server_prefs import ServerPrefs
from mcsc_gui.ui.pages.dashboard import DashboardPage
from mcsc_gui.ui.pages.server_console import ServerConsolePage
from mcsc_gui.ui.pages.server_settings import ServerSettingsPage
from mcsc_gui.ui.server_events import ServerEvents
from mcsc_gui.ui.widgets.console import ConsoleView, is_mcsc_line
from mcsc_gui.ui.widgets.status_badge import StatusBadge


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
def new_server(make_server, events, prefs):
    s = make_server()
    s.config.installed = False
    events.attach(s)
    return s


def open_page(qtbot, page):
    qtbot.addWidget(page)
    page.resize(1100, 760)
    page.show()
    return page


def set_state(qtbot, events, server, state):
    with qtbot.waitSignal(events.state_changed, timeout=1000):
        server._set_state(state)  # pylint: disable=protected-access


def test_badge_shows_not_installed_and_installing(qtbot):
    badge = StatusBadge()
    qtbot.addWidget(badge)
    badge.set_installed(False)
    assert badge.text == "Not installed"
    assert not badge.pulsing
    badge.set_state(ServerState.INSTALLING)
    assert badge.text == "Installing"
    assert badge.pulsing
    badge.set_installed(True)
    badge.set_state(ServerState.STOPPED)
    assert badge.text == "Stopped"


def test_card_of_a_server_to_install(qtbot, new_server, events):
    page = DashboardPage(events, servers=lambda: [new_server], find={"srv": new_server}.get)
    qtbot.addWidget(page)
    page.show()
    card = page.cards["srv"]
    assert card.badge.text == "Not installed"
    assert card.start_button.isEnabled()
    menu = card.build_menu()
    actions = {a.text(): a for a in menu.actions()}
    assert not actions["Clone"].isEnabled()
    assert actions["Clone"].toolTip() == sm.NOT_INSTALLED_REASON
    assert not actions["Update version"].isEnabled()

    set_state(qtbot, events, new_server, ServerState.INSTALLING)
    assert card.badge.text == "Installing"
    assert card.stop_button.isEnabled()  # cancels the installation
    assert not card.start_button.isEnabled()

    new_server.config.installed = True
    set_state(qtbot, events, new_server, ServerState.STARTING)
    set_state(qtbot, events, new_server, ServerState.STOPPED)
    assert card.badge.text == "Stopped"


def test_console_keeps_the_installation_lines(qtbot, new_server, events):
    page = open_page(qtbot, ServerConsolePage(new_server, events))
    try:
        page.console.set_lines(["old run"])
        set_state(qtbot, events, new_server, ServerState.INSTALLING)
        assert page.console.line_count() == 0  # new run
        assert not page.console.input.isEnabled()  # nothing to send commands to
        with qtbot.waitSignal(events.output_lines, timeout=1000):
            new_server._log("Downloading paper.jar… 40%")  # pylint: disable=protected-access
        set_state(qtbot, events, new_server, ServerState.STARTING)
        assert page.console.log.toPlainText() == "[MCSC] Downloading paper.jar… 40%"
        assert page.console.input.isEnabled()
    finally:
        page.dispose()


def test_mcsc_lines_are_highlighted(qtbot):
    assert is_mcsc_line("[MCSC] Using Java 21")
    assert not is_mcsc_line("[12:00:00 INFO]: [MCSC] fake")
    view = ConsoleView(100)
    qtbot.addWidget(view)
    view.set_lines(["[MCSC] Using Java 21", "[MCSC] Installation failed: boom", "plain"])
    doc = view.log.document()

    def color(block):
        ranges = doc.findBlockByNumber(block).layout().formats()
        if not ranges:
            return None
        fmt = ranges[0].format  # keep the format alive while reading it
        return fmt.foreground().color().name()

    assert color(0) is not None
    assert color(1) is not None and color(1) != color(0)  # info vs error
    assert color(2) is None


def test_settings_java_card(qtbot, bridge, make_server, events, prefs):
    server = make_server()
    events.attach(server)
    picker = mock.Mock(return_value="/jdk17/bin/java")
    page = open_page(qtbot, ServerSettingsPage(server, events, choose_java_path=picker))
    try:
        assert page.java_mode.currentData() == sm.JAVA_MODE_AUTO
        assert not page.java_path_field.isVisible()
        qtbot.waitUntil(lambda: page.java_required_label.text() == "Required: Java 21",
                        timeout=2000)
        assert page.java_in_use_label.text() == "In use: downloaded at the next start"

        page.java_mode.setCurrentIndex(page.java_mode.findData(sm.JAVA_MODE_CUSTOM))
        assert page.java_path_field.isVisible()
        page.save()
        assert page.java_path_field.error == "Choose a Java executable"

        page.java_browse_button.click()
        assert page.java_path_edit.text() == "/jdk17/bin/java"
        too_old = IncompatibleJavaError("x", required=21, found=17)
        with mock.patch.object(sm, "check_java", side_effect=too_old), \
                mock.patch.object(sm.manager, "save"):
            page.save()
            qtbot.waitUntil(lambda: page.java_path_field.error is not None, timeout=2000)
        assert page.java_path_field.error.startswith("Java 17 is too old")
        assert server.config.java_path == JAVA_AUTO

        with mock.patch.object(sm, "check_java") as check, \
                mock.patch.object(sm.manager, "save"):
            page.save()
            qtbot.waitUntil(lambda: server.config.java_path == "/jdk17/bin/java", timeout=2000)
        check.assert_called_once_with(server, "/jdk17/bin/java")

        set_state(qtbot, events, server, ServerState.RUNNING)
        assert not page.java_mode.isEnabled()
        assert not page.java_path_edit.isEnabled()
    finally:
        page.dispose()


def test_settings_follow_a_switch_to_auto(qtbot, make_server, events, prefs):
    server = make_server()
    server.config.java_path = "java"
    events.attach(server)
    page = open_page(qtbot, ServerSettingsPage(server, events))
    try:
        assert page.java_mode.currentData() == sm.JAVA_MODE_SYSTEM
        server.config.java_path = JAVA_AUTO  # moved to automatic Java at start
        set_state(qtbot, events, server, ServerState.STARTING)
        assert page.java_mode.currentData() == sm.JAVA_MODE_AUTO
    finally:
        page.dispose()


def test_settings_page_of_a_server_to_install(qtbot, new_server, events):
    page = open_page(qtbot, ServerSettingsPage(new_server, events))
    try:
        assert not page.export_button.isEnabled()
        assert page.export_button.toolTip() == sm.NOT_INSTALLED_REASON
        assert not page.clone_button.isEnabled()
        assert not page.update_version_button.isEnabled()
    finally:
        page.dispose()
