"""Players section: online players with actions, whitelist, operators and bans."""

import json
from unittest import mock

import pytest
from PySide6.QtWidgets import QComboBox

from mcsc import ServerState

from mcsc_gui.core import players
from mcsc_gui.core import server_manager as sm
from mcsc_gui.core.player_lists import PlayerAction, PlayerNotFoundError
from mcsc_gui.core.players import PlayerStatus
from mcsc_gui.core.server_prefs import ServerPrefs
from mcsc_gui.ui import tasks
from mcsc_gui.ui.dialogs.player_action import PlayerActionDialog
from mcsc_gui.ui.navigator import PLAYERS
from mcsc_gui.ui.pages.server_overview import ServerOverviewPage
from mcsc_gui.ui.pages.server_players import ServerPlayersPage
from mcsc_gui.ui.server_events import ServerEvents
from mcsc_gui.ui.usage import UsageHistory
from mcsc_gui.ui.widgets.player_table import PlayerRow, RowSpec


@pytest.fixture(autouse=True)
def _forget_statuses():
    """Statuses published here have no tracker: players.stop_all() doesn't clear them."""
    yield
    with players._lock:  # pylint: disable=protected-access
        players._statuses.clear()  # pylint: disable=protected-access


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
def server(make_server, events, prefs):
    s = make_server()
    events.attach(s)
    return s


def write(server, filename, data):
    (server.server_dir / filename).write_text(json.dumps(data), encoding="utf-8")


class FakeApply:
    def __init__(self, error=None):
        self.calls = []
        self.error = error

    async def __call__(self, server, action, name="", **options):
        self.calls.append((action, name, options))
        if self.error is not None:
            raise self.error
        return True


@pytest.fixture
def make_page(qtbot, server, events):
    pages = []

    def make(**options):
        page = ServerPlayersPage(server, events, **options)
        qtbot.addWidget(page)
        page.resize(1100, 760)
        page.show()
        pages.append(page)
        return page

    yield make
    for page in pages:
        page.dispose()


def set_state(qtbot, events, server, state):
    with qtbot.waitSignal(events.state_changed, timeout=1000):
        server._set_state(state)  # pylint: disable=protected-access


def publish(qtbot, events, status):
    with qtbot.waitSignal(events.players_changed, timeout=1000):
        players._publish("srv", status)  # pylint: disable=protected-access


def dialogs(page):
    return [d for d in page.window().findChildren(PlayerActionDialog) if d.result is None]


# ---------------------------------------------------------------- stopped


def test_stopped_server_shows_the_lists(make_page, server):
    write(server, "whitelist.json", [{"uuid": "u1", "name": "Steve"}, {"uuid": "u2", "name": "alex"}])
    write(server, "ops.json", [{"uuid": "u1", "name": "Steve", "level": 2}])
    write(server, "banned-players.json", [{"uuid": "u3", "name": "Griefer", "reason": "Griefing",
                                           "created": "2026-12-01 10:00:00 +0100",
                                           "source": "Server", "expires": "forever"}])
    server.write_properties({"white-list": "true"})
    page = make_page()

    assert page.online_card.empty_label.text() == "The server is not running."
    assert page.whitelist_card.names == ["alex", "Steve"]
    assert page.whitelist_switch.isChecked()
    assert page.whitelist_card.warning_label.isHidden()
    assert page.ops_card.names == ["Steve"]
    combo = page.ops_card.rows[0].spec.extra
    assert combo is not None and combo.currentData() == 2
    assert page.bans_card.rows[0].detail_label.text() == "Griefing · 2026-12-01 10:00 · by Server"
    assert page.state_note.isHidden()
    assert page.whitelist_card.add_button.isEnabled()


def test_empty_whitelist_warning(make_page, server):
    server.write_properties({"white-list": "true"})
    page = make_page()
    assert page.whitelist_card.warning_label.text() == \
        "The whitelist is on and empty: nobody can join."


def test_add_to_whitelist_writes_the_file(qtbot, bridge, make_page, server):
    server.write_properties({"online-mode": "false"})
    page = make_page()
    card = page.whitelist_card
    card.name_edit.setText("Steve")
    card.add_button.click()
    qtbot.waitUntil(lambda: card.names == ["Steve"], timeout=3000)
    assert card.name_edit.text() == ""
    assert json.loads((server.server_dir / "whitelist.json").read_text())[0]["name"] == "Steve"


def test_add_validates_the_name(make_page, server):
    apply = FakeApply()
    write(server, "ops.json", [{"uuid": "u1", "name": "Steve", "level": 4}])
    page = make_page(apply=apply)
    card = page.ops_card
    card.name_edit.setText("no spaces")
    card.add_button.click()
    assert "Invalid name" in card.error_label.text()
    card.name_edit.setText("steve")
    assert card.error_label.isHidden()  # cleared while typing
    card.add_button.click()
    assert card.error_label.text() == "steve is already on the list."
    assert apply.calls == []


def test_lookup_errors_are_shown_in_the_card(qtbot, bridge, make_page):
    page = make_page(apply=FakeApply(PlayerNotFoundError("Nobody")))
    card = page.whitelist_card
    card.name_edit.setText("Nobody")
    card.add_button.click()
    qtbot.waitUntil(lambda: card.error_label.isVisible(), timeout=3000)
    assert card.error_label.text() == "Player Nobody not found: check the name."


def test_operator_level_and_removal(qtbot, bridge, make_page, server):
    write(server, "ops.json", [{"uuid": "u1", "name": "Steve", "level": 4}])
    apply = FakeApply()
    page = make_page(apply=apply)
    combo = page.ops_card.rows[0].spec.extra
    combo.setCurrentIndex(combo.findData(2))
    qtbot.waitUntil(lambda: len(apply.calls) == 1, timeout=3000)
    assert apply.calls[0] == (PlayerAction.SET_OP_LEVEL, "Steve", {"reason": None, "level": 2})
    page.ops_card.rows[0].buttons["deop"].click()
    qtbot.waitUntil(lambda: len(apply.calls) == 2, timeout=3000)
    assert apply.calls[1][:2] == (PlayerAction.DEOP, "Steve")


def test_ban_from_the_form_asks_first(qtbot, bridge, make_page):
    apply = FakeApply()
    page = make_page(apply=apply)
    card = page.bans_card
    card.name_edit.setText("Griefer")
    card.add_button.click()
    [dialog] = dialogs(page)
    dialog.reason_edit.setText("Griefing")
    dialog.confirm_button.click()
    qtbot.waitUntil(lambda: apply.calls != [], timeout=3000)
    assert apply.calls == [(PlayerAction.BAN, "Griefer", {"reason": "Griefing", "level": None})]


def test_whitelist_switch(qtbot, bridge, make_page, server):
    page = make_page()
    page.whitelist_switch.click()
    qtbot.waitUntil(lambda: server.read_properties().get("white-list") == "true", timeout=3000)
    qtbot.waitUntil(lambda: page.lists.whitelist_enabled, timeout=3000)


def test_files_changed_elsewhere_are_reloaded(make_page, server):
    page = make_page()
    assert page.ops_card.names == []
    write(server, "ops.json", [{"uuid": "u1", "name": "Alex", "level": 4}])
    page.check_files()
    assert page.ops_card.names == ["Alex"]


def test_invalid_file_is_reported_and_locked(make_page, server):
    (server.server_dir / "banned-players.json").write_text("{oops", encoding="utf-8")
    page = make_page()
    assert page.bans_card.warning_label.text() == \
        "Can't read banned-players.json: fix or delete it, then try again."
    assert not page.bans_card.add_button.isEnabled()
    assert page.whitelist_card.add_button.isEnabled()


# ---------------------------------------------------------------- running


def test_online_players_and_actions(qtbot, bridge, make_page, server, events):
    write(server, "ops.json", [{"uuid": "u1", "name": "Alex", "level": 4}])
    apply = FakeApply()
    page = make_page(apply=apply)
    set_state(qtbot, events, server, ServerState.RUNNING)
    publish(qtbot, events, PlayerStatus(2, 20, ("Alex", "Steve")))

    card = page.online_card
    assert card.names == ["Alex", "Steve"]
    assert card.title_label.text() == "ONLINE (2 / 20)"
    alex, steve = card.rows
    assert alex.badge_label.text() == "Op" and "deop" in alex.buttons
    assert not steve.badge_label.text() and "op" in steve.buttons
    # A running server: the level of an operator is read-only
    assert page.ops_card.rows[0].spec.extra is None
    assert page.ops_card.rows[0].detail_label.text() == "Level 4"

    steve.buttons["op"].click()
    qtbot.waitUntil(lambda: len(apply.calls) == 1, timeout=3000)
    assert apply.calls[0][:2] == (PlayerAction.OP, "Steve")

    steve.buttons["kick"].click()
    [dialog] = dialogs(page)
    assert dialog.title_label.text() == "Kick Steve?"
    dialog.reason_edit.setText("Be nice")
    dialog.confirm_button.click()
    qtbot.waitUntil(lambda: len(apply.calls) == 2, timeout=3000)
    assert apply.calls[1] == (PlayerAction.KICK, "Steve", {"reason": "Be nice", "level": None})


def test_cancelled_ban_does_nothing(qtbot, make_page, server, events):
    apply = FakeApply()
    page = make_page(apply=apply)
    set_state(qtbot, events, server, ServerState.RUNNING)
    publish(qtbot, events, PlayerStatus(1, 20, ("Steve",)))
    page.online_card.rows[0].buttons["ban"].click()
    [dialog] = dialogs(page)
    dialog.cancel_button.click()
    assert apply.calls == []


def test_command_failures_are_reported(qtbot, bridge, make_page, server, events):
    page = make_page(apply=FakeApply())
    set_state(qtbot, events, server, ServerState.RUNNING)
    page.whitelist_card.name_edit.setText("Nobody")
    page.whitelist_card.add_button.click()
    toasts = mock.Mock()
    with mock.patch.object(tasks, "toasts", return_value=toasts):
        qtbot.waitUntil(lambda: toasts.success.called, timeout=3000)
        page.on_output(["[12:00:00] [Server thread/INFO]: That player does not exist",
                        "[12:00:00] [Server thread/INFO]: Done"])
    toasts.warning.assert_called_once_with("That player does not exist")


@pytest.mark.parametrize("state", [ServerState.STARTING, ServerState.STOPPING])
def test_nothing_can_change_while_starting_or_stopping(qtbot, make_page, server, events, state):
    write(server, "whitelist.json", [{"uuid": "u1", "name": "Steve"}])
    page = make_page()
    set_state(qtbot, events, server, state)
    assert page.state_note.isVisible()
    assert not page.whitelist_card.add_button.isEnabled()
    assert not page.whitelist_card.rows[0].buttons["whitelist_remove"].isEnabled()
    assert not page.whitelist_switch.isEnabled()


def test_busy_server_is_read_only(make_page):
    with mock.patch.object(sm, "server_operation", return_value="backup"):
        page = make_page()
        assert page.state_note.isVisible()
        assert not page.ops_card.add_button.isEnabled()


def test_overview_manage_opens_the_players_section(qtbot, server, events):
    page = ServerOverviewPage(server, events, history=UsageHistory(), backups=lambda _s: [])
    qtbot.addWidget(page)
    try:
        with qtbot.waitSignal(page.section_requested) as blocker:
            page.manage_players_button.click()
        assert blocker.args == [server.id, PLAYERS]
    finally:
        page.dispose()


@pytest.mark.parametrize("detail", ["", "Griefing · 2026-12-17 09:30"])
def test_row_icon_is_aligned_with_the_name(qtbot, detail):
    row = PlayerRow(RowSpec("lapde", detail=detail, extra=QComboBox()))
    qtbot.addWidget(row)
    row.resize(400, 60)
    row.show()

    def center(widget):
        return widget.mapTo(row, widget.rect().center()).y()

    assert abs(center(row.picture) - center(row.name_label)) <= 1
