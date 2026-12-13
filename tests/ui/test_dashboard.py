"""The Dashboard page and its widgets."""

import time
from unittest import mock

import pytest

from mcsc import ResourceUsage, ServerState

from mcsc_gui.core import activity, players
from mcsc_gui.core import server_manager as sm
from mcsc_gui.core.activity import DAY, Activity, ActivityKind, ActivityStore
from mcsc_gui.core.overview import Alert, AlertItem, AlertKind, DiskUsage, LowDisk, ServerFacts
from mcsc_gui.core.server_prefs import ServerPrefs
from mcsc_gui.core.stats_history import Trend
from mcsc_gui.core.translations import set_language
from mcsc_gui.ui.navigator import BACKUPS, CONSOLE, SERVER
from mcsc_gui.ui.pages import dashboard
from mcsc_gui.ui.pages.dashboard import DashboardPage, DashboardState, StopAllDialog
from mcsc_gui.ui.server_events import ServerEvents
from mcsc_gui.ui.theme.tokens import TOKENS
from mcsc_gui.ui.widgets.activity_list import activity_text, relative_time
from mcsc_gui.ui.widgets.alert_bar import AlertBar, alert_text

P = TOKENS.palette


@pytest.fixture(autouse=True)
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
def make_page(qtbot, events):
    def make(servers, width=1068):
        events.attach_all(servers)
        page = DashboardPage(events, servers=lambda: servers)
        qtbot.addWidget(page)
        page.resize(width, 756)
        page.show()
        return page
    return make


def used(server, first, last=None):
    sm.prefs.set(server.id, sm.FIRST_STARTED_PREF, int(first))
    sm.prefs.set(server.id, sm.LAST_STARTED_PREF, int(last or first))


def set_state(server, state):
    server._set_state(state)  # pylint: disable=protected-access


def publish(server, count, names=()):
    players._publish(server.id, players.PlayerStatus(count, 20, names))  # pylint: disable=protected-access


def text(page_label) -> str:
    return page_label.text()


# ------------------------------------------------------------------- tiles


def test_tiles_follow_the_servers(qtbot, make_page, make_server):
    a, b, c = make_server("a", "Survival"), make_server("b", "Creative"), make_server("c", "Old")
    page = make_page([a, b, c])
    assert (text(page.servers_tile.value_label), text(page.servers_tile.suffix_label)) == ("0", "/ 3")
    assert text(page.players_tile.value_label) == "0"
    assert not page.stop_all_button.isEnabled()

    a.monitor.usage = ResourceUsage(ram_mb=3072)
    set_state(a, ServerState.RUNNING)
    set_state(b, ServerState.STARTING)
    qtbot.waitUntil(lambda: text(page.servers_tile.value_label) == "1", timeout=1000)
    assert page.stop_all_button.isEnabled()
    assert page.servers_tile.meter.cells == [P.accent, P.warning, P.border_strong]
    assert text(page.ram_tile.value_label) == "3.0"
    # Unknown players are not "0 players"
    assert text(page.players_tile.value_label) == "—"
    publish(a, 3)
    qtbot.waitUntil(lambda: text(page.players_tile.value_label) == "3", timeout=1000)
    assert text(page.players_tile.detail_label) == "Survival 3"


def test_crashed_server_is_red(make_page, make_server):
    server = make_server("a", "Survival")
    page = make_page([server])
    crashed = Activity(1, int(time.time()), ActivityKind.SERVER_CRASHED, "a", "Survival", "1")
    page.set_state(DashboardState(facts=[ServerFacts("a", "Survival", crashed)]))
    assert page.servers_tile.meter.cells == [P.danger_text]
    assert [a.kind for a in page.alert_bar.alerts] == [AlertKind.CRASH]
    # Started again: the alert goes away at once
    set_state(server, ServerState.STARTING)
    page.refresh()
    assert page.alert_bar.alerts == [] and page.alert_bar.isHidden()


def test_disk_tile_and_low_disk(make_page, make_server):
    page = make_page([make_server()])
    gb = 1 << 30
    page.set_disk(DiskUsage(3 * gb, gb, 3 * gb, (LowDisk("C:", 3 * gb),)))
    assert text(page.disk_tile.value_label) == "4.0 GB"
    assert text(page.disk_tile.suffix_label) == "· 3.0 GB free"
    assert page.disk_tile.meter.cells == [P.dirt] * 18 + [P.info] * 6
    row = page.alert_bar.rows[0]
    assert "3.0 GB" in text(row.text_label) and row.dismiss_button.isHidden()


def test_empty_state(qtbot, events, make_page, make_server):
    servers = []
    page = make_page(servers)
    assert page.empty_state.isVisible() and not page.scroll.isVisible()
    servers.append(make_server())
    events.server_added.emit("srv")
    qtbot.waitUntil(page.scroll.isVisible, timeout=1000)


# --------------------------------------------------------------- last used


def test_last_used_card(qtbot, bridge, make_page, make_server):
    del bridge
    old, recent, never = make_server("a", "Old"), make_server("b", "Recent"), make_server("c", "N")
    now = time.time()
    page = make_page([never])
    assert page.last_card.isHidden()

    used(old, now - 9 * DAY, now - 2 * DAY)
    used(recent, now - 3 * DAY, now - 2 * 3600 - 5)
    page = make_page([old, recent, never])
    assert text(page.last_name) == "Recent"
    assert page.resume_button.isVisible() and page.open_button.isHidden()

    started = []

    async def fake_start(server):
        started.append(server.id)

    with mock.patch.object(sm, "start_server", fake_start):
        page.resume_button.click()
        qtbot.waitUntil(lambda: started == ["b"], timeout=1000)

    set_state(recent, ServerState.RUNNING)
    qtbot.waitUntil(page.open_button.isVisible, timeout=1000)
    assert page.resume_button.isHidden() and ":" in text(page.last_info)
    with qtbot.waitSignal(page.section_requested) as blocker:
        page.open_button.click()
    assert blocker.args == ["b", SERVER]


def test_resume_is_disabled_while_the_server_is_busy(make_page, make_server):
    server = make_server()
    used(server, time.time())
    page = make_page([server])
    with mock.patch.dict(sm._operations, {server.id: "backup"}):  # pylint: disable=protected-access
        page.refresh()
        assert page.resume_button.isVisible() and not page.resume_button.isEnabled()


# ------------------------------------------------------------------ stop all


def test_stop_all_asks_only_if_somebody_is_playing(qtbot, make_page, make_server):
    server = make_server()
    page = make_page([server])
    set_state(server, ServerState.RUNNING)
    page.refresh()
    with qtbot.waitSignal(page.stop_all_requested):
        page.stop_all_button.click()

    publish(server, 2)
    with qtbot.assertNotEmitted(page.stop_all_requested):
        page.stop_all_button.click()
    dialog = page.window().findChild(StopAllDialog)
    assert "2 players" in dialog.message_label.text()
    with qtbot.waitSignal(page.stop_all_requested):
        dialog.confirm_button.click()


# ------------------------------------------------------------------- charts


def test_trend_is_the_share_of_the_whole_pc(make_page, make_server):
    page = make_page([make_server()])
    page._cpu_count = 8  # pylint: disable=protected-access
    rows = [(1200, 3, 80.0, 2048.0), (1320, None, 160.0, 4096.0)]
    page.set_trend(Trend(1200, 1440, 120, rows), Trend(1200, 1440, 120, rows))
    assert page.cpu_chart.points == [(1260.0, 10.0), (1380.0, 20.0)]
    assert page.ram_chart.points == [(1260.0, 2.0), (1380.0, 4.0)]
    assert page.players_chart.points == [(1260.0, 3.0)]  # unknown: no point
    assert page.cpu_chart.interval == 120  # or every gap would break the line
    assert page.players_tile.sparkline.values == [3.0, 0.0]


def test_wide_and_narrow(qtbot, make_page, make_server):
    server = make_server()
    used(server, time.time())
    page = make_page([server], width=1068)
    qtbot.wait(10)
    assert page.activity_card.x() > page.charts_card.x()
    assert page.servers_tile.y() == page.disk_tile.y()
    page.resize(768, 596)  # the smallest window
    qtbot.wait(10)
    assert page.activity_card.x() == page.charts_card.x()
    assert page.disk_tile.y() > page.servers_tile.y()
    assert page.scroll.widget().width() <= page.width()


# ----------------------------------------------------------------- database


def test_reads_the_database_only_while_visible(qtbot, bridge, tmp_path, make_page, make_server):
    del bridge
    server = make_server()
    store = ActivityStore(tmp_path / "activity.db")
    store.add(ActivityKind.SERVER_STARTED, "srv", "Test")
    store.add(ActivityKind.PLAYER_JOINED, "gone", "Gone", "Steve")
    activity.configure(store)
    try:
        page = make_page([server])
        qtbot.waitUntil(lambda: len(page.activity_list.rows) == 2, timeout=2000)
        with qtbot.waitSignal(page.section_requested) as blocker:
            page.activity_list.rows[1].clicked.emit()
        assert blocker.args == ["srv", SERVER]
        with qtbot.assertNotEmitted(page.section_requested):  # its server was deleted
            page.activity_list.rows[0].clicked.emit()

        # A new event shows up by itself
        activity.record(ActivityKind.SERVER_CRASHED, server, "1")
        qtbot.waitUntil(lambda: len(page.activity_list.rows) == 3, timeout=2000)
        assert [a.kind for a in page.alert_bar.alerts] == [AlertKind.CRASH]
        with qtbot.waitSignal(page.section_requested) as blocker:
            page.alert_bar.rows[0].action_button.click()
        assert blocker.args == ["srv", CONSOLE]
        page.alert_bar.rows[0].dismiss_button.click()
        qtbot.waitUntil(lambda: page.alert_bar.alerts == [], timeout=2000)

        page.hide()
        with mock.patch.object(dashboard, "run_blocking") as run:
            activity.record(ActivityKind.SERVER_STARTED, server)
            activity.flush()
            qtbot.wait(dashboard.CHANGE_DELAY_MS + 100)
            run.assert_not_called()
        page.show()  # and it catches up when it's opened again
        qtbot.waitUntil(lambda: len(page.activity_list.rows) == 4, timeout=2000)
    finally:
        activity.configure(None)


def test_old_backup_action_depends_on_the_server(qtbot, make_page, make_server):
    server = make_server()
    server.config.installed = True
    now = time.time()
    page = make_page([server])
    page.set_state(DashboardState(facts=[
        ServerFacts("srv", "Test", None, now - 99 * DAY, now - DAY, now - 12 * DAY)]))
    row = page.alert_bar.rows[0]
    assert "12 days ago" in text(row.text_label)
    assert row.action_button.text() == "Back up now"
    with mock.patch.object(dashboard.backup_actions, "back_up") as back_up:
        row.action_button.click()
    back_up.assert_called_once_with(server)

    set_state(server, ServerState.RUNNING)  # a running server can't be backed up
    page.refresh()
    row = page.alert_bar.rows[0]
    assert row.action_button.text() == "Open backups"
    with qtbot.waitSignal(page.section_requested) as blocker:
        row.action_button.click()
    assert blocker.args == ["srv", BACKUPS]


def test_update_alert(qtbot, make_page, make_server):
    page = make_page([make_server()])
    page.set_update_available(True)
    with qtbot.waitSignal(page.update_requested):
        page.alert_bar.rows[0].action_button.click()
    page.set_update_available(False)
    assert page.alert_bar.isHidden()


# ------------------------------------------------------------------ widgets


def test_alert_bar_shows_three_then_all(qtbot):
    bar = AlertBar(lambda _a: ("Go", "folder"))
    qtbot.addWidget(bar)
    bar.set_alerts([Alert(AlertKind.LOW_DISK, disk=LowDisk(f"{d}:", 1)) for d in "CDEF"], 0)
    assert len(bar.rows) == 3 and text(bar.more_button) == "Show all (4)"
    first = bar.rows[0]
    bar.set_alerts(bar.alerts, 0)
    assert bar.rows[0] is first  # nothing changed: the focus is not lost
    bar.more_button.click()
    assert len(bar.rows) == 4 and text(bar.more_button) == "Show less"


def test_texts_escape_the_names():
    item = AlertItem("s", "<img src=x>", "k", 1000)
    assert "<img" not in alert_text(Alert(AlertKind.CRASH, (item,)), 2000)
    event = Activity(1, 0, ActivityKind.PLAYER_JOINED, "s", "A {b} <i>", "St<eve")
    assert activity_text(event) == "<b>St&lt;eve</b> joined <b>A {b} &lt;i&gt;</b>"


def test_every_text_is_translated():
    from mcsc_gui.localization.it import translations  # pylint: disable=import-outside-toplevel
    from mcsc_gui.ui.widgets.activity_list import _LOOK  # pylint: disable=import-outside-toplevel

    assert set(_LOOK) == set(ActivityKind)
    assert all(look[0] in translations for look in _LOOK.values())
    set_language("it")
    assert activity_text(Activity(1, 0, ActivityKind.SERVER_STARTED, "s", "S")) == "<b>S</b> avviato"


def test_relative_time():
    noon = time.mktime((2026, 12, 13, 12, 0, 0, 0, 0, -1))
    assert relative_time(noon - 5, noon) == "just now"
    assert relative_time(noon + 50, noon) == "just now"  # the clock went back
    assert relative_time(noon - 125, noon) == "2 min ago"
    assert relative_time(noon - 3 * 3600, noon) == "3 h ago"
    assert relative_time(noon - 13 * 3600, noon) == "yesterday"
    assert relative_time(noon - 5 * DAY, noon) == "08/12"
