"""Play over the internet: dialog and CONNECTION card."""

import time

import pytest
from PySide6.QtWidgets import QApplication

from mcsc import ServerManager, ServerState

from mcsc_gui.core import external_access, port_mapping
from mcsc_gui.core import server_manager as sm
from mcsc_gui.core.external_access import CheckResult, Reachability
from mcsc_gui.core.port_mapping import MappingState, MappingStatus
from mcsc_gui.core.server_prefs import ServerPrefs
from mcsc_gui.ui import tasks
from mcsc_gui.ui.dialogs.external_access import ExternalAccessDialog, OfflineModeDialog
from mcsc_gui.ui.pages.server_overview import ServerOverviewPage
from mcsc_gui.ui.pages.server_settings import ServerSettingsPage
from mcsc_gui.ui.server_events import ServerEvents

IP = "93.184.216.34"


@pytest.fixture
def setup(qtbot, host, bridge, make_server, monkeypatch, tmp_path):
    """Host, server, events and the calls to the external services."""
    class Setup:
        calls = []
        answer = Reachability.REACHABLE
        public = True

    s = Setup()
    s.calls = []

    def fetch():
        s.calls.append("ip")
        if not s.public:
            raise external_access.PublicIpError("offline")
        return IP

    def check(address, port):
        s.calls.append(("check", address, port))
        return CheckResult(s.answer, time.time(), 60)

    async def send(event, details=None):
        s.calls.append((event, details))

    monkeypatch.setattr(external_access, "_fetch_public_ip", fetch)
    monkeypatch.setattr(external_access, "_check", check)
    monkeypatch.setattr(sm, "send_event_async", send)
    monkeypatch.setattr(sm, "prefs", ServerPrefs(tmp_path / "prefs.json"))
    monkeypatch.setattr(sm, "manager", ServerManager(tmp_path / "s", tmp_path / "s.json"))
    s.host, s.server = host, make_server()
    s.events = ServerEvents(track_registry=False)
    s.events.attach(s.server)
    yield s
    s.events.close()


def set_props(server, text):
    (server.path / "server.properties").write_text(text, encoding="utf-8")


def run(server):
    server._set_state(ServerState.RUNNING)  # pylint: disable=protected-access


def open_dialog(qtbot, setup):
    dialog = ExternalAccessDialog(setup.host, setup.server, setup.events)
    dialog.open()
    if setup.public:
        qtbot.waitUntil(lambda: IP in dialog.address_label.text(), timeout=2000)
    return dialog


def publish(server, state):
    async def in_loop():
        port_mapping._publish(server.id, MappingStatus(state, 25565))  # pylint: disable=protected-access

    tasks.bridge().submit(in_loop()).result(2)


@pytest.fixture
def open_page(qtbot, setup):
    pages = []

    def make(page_type):
        page = page_type(setup.server, setup.events)
        qtbot.addWidget(page)
        pages.append(page)
        return page

    yield make
    for page in pages:
        page.dispose()


def turn_off(setup):
    tasks.bridge().submit(sm.set_upnp(setup.server, False)).result(2)


def test_page_shows_the_public_address(qtbot, setup, open_page):
    set_props(setup.server, "server-port=25570\n")
    page = open_page(ServerOverviewPage)
    assert page.address_label.text() == "" and not page.copy_button.isEnabled()
    qtbot.waitUntil(lambda: page.address_label.text() == f"{IP}:25570", timeout=2000)
    page.copy_button.click()
    assert QApplication.clipboard().text() == f"{IP}:25570"
    assert setup.calls == ["ip"]  # never checked by itself


def test_page_shows_the_local_address_when_off(qtbot, setup, open_page):
    turn_off(setup)
    page = open_page(ServerOverviewPage)
    qtbot.wait(50)
    assert setup.calls == []
    assert page.address_label.text() == sm.connection_address(setup.server)
    # Even when the dialog looks the public one up
    dialog = page.show_external_access()
    qtbot.waitUntil(lambda: IP in dialog.address_label.text(), timeout=2000)
    dialog.reject()
    qtbot.wait(50)
    assert page.address_label.text() == sm.connection_address(setup.server)


def test_page_without_public_address(qtbot, setup, open_page):
    setup.public = False
    page = open_page(ServerOverviewPage)
    qtbot.waitUntil(lambda: "not available" in page.address_note.text(), timeout=2000)
    assert page.address_label.text() == sm.connection_address(setup.server)
    page.refresh()
    assert setup.calls == ["ip"]
    setup.public = True  # tries again when the server starts
    run(setup.server)
    qtbot.waitUntil(lambda: IP in page.address_label.text(), timeout=2000)


def test_settings_page_turns_it_off(qtbot, setup, open_page):
    sm.manager.register(setup.server.config)
    page = open_page(ServerSettingsPage)
    assert page.upnp.isChecked()
    page.upnp.click()
    assert sm.upnp_enabled(setup.server)  # only when saved
    page.save_button.click()
    qtbot.waitUntil(lambda: not sm.upnp_enabled(setup.server), timeout=2000)


def test_settings_page_offline_mode_asks_first(qtbot, setup, open_page):
    set_props(setup.server, "online-mode=false\n")
    page = open_page(ServerSettingsPage)
    assert not page.upnp.isChecked()
    page.upnp.click()
    assert not page.upnp.isChecked()
    page.findChild(OfflineModeDialog).accept()
    assert page.upnp.isChecked()
    page.save_button.click()
    qtbot.waitUntil(lambda: sm.upnp_enabled(setup.server), timeout=2000)


def test_check_needs_a_running_server(qtbot, setup):
    dialog = open_dialog(qtbot, setup)
    assert not dialog.check_button.isEnabled()
    assert dialog.result_label.text() == "Start the server first"
    run(setup.server)
    qtbot.waitUntil(dialog.check_button.isEnabled, timeout=2000)
    assert setup.calls == ["ip"]  # nothing else until Check is clicked


def test_reachable(qtbot, setup):
    run(setup.server)
    dialog = open_dialog(qtbot, setup)
    dialog.check_button.click()
    qtbot.waitUntil(lambda: "Reachable" in dialog.result_label.text(), timeout=2000)
    assert ("check", IP, 25565) in setup.calls
    assert dialog.hints_label.isHidden()
    # The service repeats its answer for a while
    assert not dialog.check_button.isEnabled() and "s)" in dialog.check_button.text()


def test_unreachable_hints(qtbot, setup):
    setup.answer = Reachability.UNREACHABLE
    run(setup.server)
    dialog = open_dialog(qtbot, setup)
    dialog.check_button.click()
    qtbot.waitUntil(lambda: "Not reachable" in dialog.result_label.text(), timeout=2000)
    hints = dialog.hints_label.text().splitlines()
    assert "router" in hints[0] and "Firewall" in hints[1] and "CGNAT" in hints[2]


def test_offline_is_never_not_reachable(qtbot, setup):
    setup.public = False
    run(setup.server)
    dialog = open_dialog(qtbot, setup)
    qtbot.waitUntil(lambda: "not available" in dialog.address_label.text(), timeout=2000)
    assert not dialog.copy_button.isEnabled()
    dialog.check_button.click()
    qtbot.waitUntil(lambda: "Can't check" in dialog.result_label.text(), timeout=2000)


def test_switch(qtbot, setup):
    turn_off(setup)
    dialog = open_dialog(qtbot, setup)
    assert not dialog.upnp.isChecked()
    dialog.upnp.click()
    qtbot.waitUntil(lambda: sm.upnp_enabled(setup.server), timeout=2000)
    qtbot.waitUntil(lambda: "when the server starts" in dialog.mapping_label.text(), timeout=2000)
    qtbot.waitUntil(dialog.upnp.isEnabled, timeout=2000)
    dialog.upnp.click()
    qtbot.waitUntil(lambda: not sm.upnp_enabled(setup.server), timeout=2000)


def test_offline_mode_asks_first(qtbot, setup):
    set_props(setup.server, "online-mode=false\n")
    dialog = open_dialog(qtbot, setup)

    def confirmation():
        found = [d for d in setup.host.findChildren(OfflineModeDialog) if d.result is None]
        return found[0] if found else None

    dialog.upnp.click()
    assert not dialog.upnp.isChecked()
    confirmation().reject()
    assert not sm.upnp_enabled(setup.server)
    dialog.upnp.click()
    confirmation().accept()
    qtbot.waitUntil(lambda: sm.upnp_enabled(setup.server), timeout=2000)
    assert dialog.upnp.isChecked() and not dialog.offline_label.isHidden()


@pytest.mark.parametrize("state, text", [
    (MappingState.OPEN, "Port 25565 is open"), (MappingState.CGNAT, "VPN"),
    (MappingState.NO_LEASE, "permanently"), (MappingState.CLOSE_FAILED, "keeps trying"),
])
def test_mapping_state_is_shown(qtbot, setup, state, text):
    run(setup.server)
    dialog = open_dialog(qtbot, setup)
    with qtbot.waitSignal(setup.events.port_mapping_changed):
        publish(setup.server, state)
    assert text in dialog.mapping_label.text()


def test_closed_dialog_ignores_the_events(qtbot, setup):
    dialog = open_dialog(qtbot, setup)
    with qtbot.waitSignal(dialog.closed):
        dialog.reject()
    publish(setup.server, MappingState.OPEN)
    run(setup.server)
    qtbot.wait(20)
