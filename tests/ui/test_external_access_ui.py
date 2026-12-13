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


def test_page_makes_no_request(qtbot, setup):
    page = ServerOverviewPage(setup.server, setup.events)
    qtbot.addWidget(page)
    qtbot.wait(50)
    assert setup.calls == []
    assert page.internet_box.isHidden()
    page.dispose()


def test_card_shows_the_address_once_known(qtbot, setup):
    set_props(setup.server, "server-port=25570\n")
    page = ServerOverviewPage(setup.server, setup.events)
    qtbot.addWidget(page)
    assert page.address_label.text().endswith(":25570")
    dialog = page.show_external_access()
    qtbot.waitUntil(lambda: IP in dialog.address_label.text(), timeout=2000)
    dialog.reject()
    qtbot.waitUntil(lambda: not page.internet_box.isHidden(), timeout=2000)
    assert page.internet_label.text() == f"{IP}:25570"
    page.internet_copy_button.click()
    assert QApplication.clipboard().text() == f"{IP}:25570"
    page.dispose()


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
    dialog = open_dialog(qtbot, setup)
    assert not dialog.upnp.isChecked()  # off by default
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
