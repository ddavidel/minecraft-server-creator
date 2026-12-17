"""
Dashboard: the page the app opens on. What is going on at a glance: alerts, totals,
the last used server, the history of all the servers and the recent activity.

It's a persistent page, so it works only while it's visible: the live values are read
every :data:`LIVE_INTERVAL_MS`, what comes from files and databases is read in worker
threads every :data:`SLOW_INTERVAL_MS` and when something changes.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psutil
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QScrollArea,
    QSizePolicy,
    QStackedLayout,
    QVBoxLayout,
    QWidget,
)

from mcsc import MinecraftServer, ServerState

from mcsc_gui.config import settings as mcssettings
from mcsc_gui.core import activity, overview, players, stats_history
from mcsc_gui.core import server_manager as sm
from mcsc_gui.core.activity import PLAYER_MANAGEMENT_KINDS, Activity, ActivityKind
from mcsc_gui.core.os_utils import open_file_explorer
from mcsc_gui.core.overview import Alert, AlertKind, DiskUsage, ServerFacts
from mcsc_gui.core.stats_history import Trend
from mcsc_gui.core.translations import translate as _
from mcsc_gui.ui import backup_actions
from mcsc_gui.ui.dialogs.stats_history import HOUR, RANGES
from mcsc_gui.ui.navigator import BACKUPS, CONSOLE, PLAYERS, SERVER
from mcsc_gui.ui.server_events import ServerEvents
from mcsc_gui.ui.tasks import run_blocking, run_task
from mcsc_gui.ui.theme.icons import icon
from mcsc_gui.ui.theme.tokens import TOKENS
from mcsc_gui.ui.widgets.activity_list import (
    ROW_GAP,
    ROW_HEIGHT,
    ActivityList,
    relative_time,
)
from mcsc_gui.ui.widgets.alert_bar import AlertBar
from mcsc_gui.ui.widgets.backup_list import format_size
from mcsc_gui.ui.widgets.card import Card
from mcsc_gui.ui.widgets.common import button, label
from mcsc_gui.ui.widgets.empty_state import EmptyState
from mcsc_gui.ui.widgets.overlay_dialog import MessageDialog
from mcsc_gui.ui.widgets.stat_tile import StatTile
from mcsc_gui.ui.widgets.status_badge import StatusBadge, state_color
from mcsc_gui.ui.widgets.trend_chart import TrendChart, format_value

LIVE_INTERVAL_MS = 2000
SLOW_INTERVAL_MS = 60_000
CHANGE_DELAY_MS = 300  # several changes in a row are read once
DEFAULT_RANGE = 6 * HOUR
SPARKLINE_RANGE = HOUR
ACTIVITIES = 30
VISIBLE_ACTIVITIES = 6  # at least; the list scrolls
WIDE = 940  # narrower pages put everything in one column
SIDE_WIDTH = 340
CHART_HEIGHT = 112


@dataclass(frozen=True)
class DashboardState:
    """What is read from the databases and the backups."""

    activities: list[Activity] = field(default_factory=list)
    facts: list[ServerFacts] = field(default_factory=list)
    dismissed: frozenset[str] = frozenset()


def load_state(servers: list[MinecraftServer]) -> DashboardState:
    """Blocking."""
    store = activity.get_store()
    if store is None:
        return DashboardState(facts=overview.server_facts(servers, {}))
    return DashboardState(store.latest(ACTIVITIES),
                          overview.server_facts(servers, store.last_run_events()),
                          frozenset(store.dismissed()))


class StopAllDialog(MessageDialog):
    def __init__(self, parent: QWidget, online: int) -> None:
        super().__init__(
            parent, _("Stop all servers?"),
            _("1 player is online and will be disconnected.") if online == 1 else
            _("{count} players are online and will be disconnected.", count=online),
            confirm=_("Stop all"), cancel=_("Cancel"), confirm_variant="danger",
            confirm_icon="stop")


def _fill_height(widget: QWidget, minimum: int) -> None:
    """Ask for the minimum and take the height that's left, so the page fits the window."""
    widget.setMinimumHeight(minimum)
    widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)


def _scroll_area(content: QWidget) -> QScrollArea:
    scroll = QScrollArea()
    scroll.setFrameShape(QFrame.Shape.NoFrame)
    scroll.setWidgetResizable(True)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    scroll.setWidget(content)
    return scroll


class DashboardPage(QWidget):
    section_requested = Signal(str, str)  # server_id, section
    servers_requested = Signal()
    new_server_requested = Signal()
    import_server_requested = Signal()
    stop_all_requested = Signal()  # already confirmed
    update_requested = Signal()

    def __init__(self, events: ServerEvents,
                 servers: Callable[[], list[MinecraftServer]] = sm.get_servers,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Page")
        self._servers = servers
        self._state = DashboardState()
        self._disk: DiskUsage | None = None
        self._update_available = False
        self._loading: set[str] = set()
        self._load_again: set[str] = set()
        self._trend_loaded = 0.0
        self._trend_bucket = 0
        self._wide: bool | None = None
        self._cpu_count = psutil.cpu_count() or 1
        self._ram_total = psutil.virtual_memory().total
        s = TOKENS.spacing

        self._content = QStackedLayout(self)
        page = QWidget()
        body = QVBoxLayout(page)
        body.setContentsMargins(s.xxl, s.xl, s.xxl, s.xl)
        body.setSpacing(s.lg)
        body.addLayout(self._build_header())
        self.alert_bar = AlertBar(self._alert_action)
        self.alert_bar.action_clicked.connect(self._on_alert_action)
        self.alert_bar.dismissed.connect(self._dismiss)
        body.addWidget(self.alert_bar)
        self._tiles = QGridLayout()
        self._tiles.setSpacing(s.md)
        self._build_tiles()
        body.addLayout(self._tiles)
        self._grid = QGridLayout()
        self._grid.setSpacing(s.lg)
        self._build_last_used()
        self._build_charts()
        self._build_activity()
        body.addLayout(self._grid, 1)
        self.scroll = _scroll_area(page)
        self._content.addWidget(self.scroll)
        self._content.addWidget(self._build_empty())
        self._place(wide=True)

        self._live_timer = QTimer(self)
        self._live_timer.setInterval(LIVE_INTERVAL_MS)
        self._live_timer.timeout.connect(self._on_live_tick)
        self._slow_timer = QTimer(self)
        self._slow_timer.setInterval(SLOW_INTERVAL_MS)
        self._slow_timer.timeout.connect(self._on_slow_tick)
        self._change_timer = QTimer(self)
        self._change_timer.setSingleShot(True)
        self._change_timer.setInterval(CHANGE_DELAY_MS)
        self._change_timer.timeout.connect(self._reload_changes)

        events.state_changed.connect(self._on_state_changed)
        events.server_updated.connect(self._on_server_changed)
        events.busy_changed.connect(self._on_server_changed)
        events.backups_changed.connect(self._on_server_changed)
        events.server_added.connect(self._on_server_changed)
        events.server_removed.connect(self._on_server_changed)
        events.players_changed.connect(self._on_players_changed)
        events.activity_added.connect(self._on_activity)
        self.refresh()

    @staticmethod
    def page_title() -> str:
        return _("Dashboard")

    # -------------------------------------------------------------- building

    def _build_header(self) -> QHBoxLayout:
        header = QHBoxLayout()
        header.setSpacing(TOKENS.spacing.sm)
        title = label(_("Dashboard"), "display")
        title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        header.addWidget(title, 1)
        self.stop_all_button = button(_("Stop all"), "stop")
        self.stop_all_button.clicked.connect(self.stop_all)
        self.folder_button = button("", "folder", tooltip=_("Open servers folder"))
        self.folder_button.setStyleSheet("padding: 0;")  # square: only an icon
        self.folder_button.setFixedWidth(TOKENS.control_height + TOKENS.spacing.xs)
        self.folder_button.clicked.connect(self.open_folder)
        self.import_button = button(_("Import server"), "import")
        self.import_button.clicked.connect(self.import_server_requested)
        self.new_button = button(_("New server"), "add", variant="primary",
                                 tooltip=_("New server") + " (Ctrl+N)")
        self.new_button.clicked.connect(self.new_server_requested)
        for btn in (self.stop_all_button, self.folder_button, self.import_button,
                    self.new_button):
            header.addWidget(btn)
        return header

    def _build_tiles(self) -> None:
        p = TOKENS.palette
        self.servers_tile = StatTile("server", _("Servers online"), color=p.accent,
                                     summary=True, meter=True)
        self.players_tile = StatTile("players", _("Players online"), color=p.accent,
                                     summary=True)
        self.ram_tile = StatTile("donut_large", _("RAM used by servers"), color=p.warning,
                                 summary=True, meter=True)
        self.disk_tile = StatTile("harddisk", _("Disk space"), color=p.dirt,
                                  summary=True, meter=True)
        self.disk_tile.setToolTip(_("Disk space used by the servers and their backups"))
        self._tile_list = (self.servers_tile, self.players_tile, self.ram_tile, self.disk_tile)

    def _build_last_used(self) -> None:
        s = TOKENS.spacing
        self.last_card = Card(padding=s.md)
        self.last_card.layout_.setSpacing(s.xs)
        head = QHBoxLayout()
        head.addWidget(label(_("LAST USED"), "overline"), 1)
        self.last_badge = StatusBadge()
        head.addWidget(self.last_badge)
        self.last_card.layout_.addLayout(head)
        row = QHBoxLayout()
        row.setSpacing(s.md)
        texts = QVBoxLayout()
        texts.setSpacing(0)
        self.last_name = label("", "title")
        self.last_name.setTextFormat(Qt.TextFormat.PlainText)
        self.last_info = label("", "mono")
        for text in (self.last_name, self.last_info):
            text.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            texts.addWidget(text)
        row.addLayout(texts, 1)
        self.resume_button = button(_("Resume"), "play_arrow", variant="primary")
        self.resume_button.clicked.connect(self.resume)
        row.addWidget(self.resume_button)
        self.open_button = button(_("Open"), "open_in_new")
        self.open_button.clicked.connect(self._open_last_used)
        row.addWidget(self.open_button)
        self.last_card.layout_.addLayout(row)

    def _build_charts(self) -> None:
        s, p = TOKENS.spacing, TOKENS.palette
        self.charts_card = Card(padding=s.md)
        self.charts_card.layout_.setSpacing(s.sm)
        head = QHBoxLayout()
        head.addWidget(label(_("ALL SERVERS OVER TIME"), "overline"), 1)
        self.range_combo = QComboBox()
        for seconds, text in RANGES:
            self.range_combo.addItem(_(text), seconds)
        self.range_combo.setCurrentIndex(self.range_combo.findData(DEFAULT_RANGE))
        self.range_combo.setAccessibleName(_("Period"))
        self.range_combo.currentIndexChanged.connect(self.reload_trend)
        head.addWidget(self.range_combo)
        self.charts_card.layout_.addLayout(head)

        self.cpu_chart = TrendChart(p.info, "%")
        self.ram_chart = TrendChart(p.warning, "GB")
        self.players_chart = TrendChart(p.accent, integer=True)
        self._peaks: dict[TrendChart, Any] = {}
        grid = QGridLayout()
        grid.setHorizontalSpacing(s.lg)
        grid.setVerticalSpacing(s.sm)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        grid.addLayout(self._chart("memory", _("CPU, % of this PC"), self.cpu_chart), 0, 0)
        grid.addLayout(self._chart("donut_large", _("RAM usage"), self.ram_chart), 0, 1)
        grid.addLayout(self._chart("players", _("Online players"), self.players_chart), 1, 0, 1, 2)
        self.charts_card.layout_.addLayout(grid, 1)

    def _chart(self, icon_name: str, caption: str, chart: TrendChart) -> QVBoxLayout:
        column = QVBoxLayout()
        column.setSpacing(TOKENS.spacing.xs)
        head = QHBoxLayout()
        head.setSpacing(TOKENS.spacing.sm)
        art = label()
        art.setPixmap(icon(icon_name, chart.color).pixmap(16, 16))
        head.addWidget(art)
        head.addWidget(label(caption, "caption"), 1)
        self._peaks[chart] = label("", "caption")
        head.addWidget(self._peaks[chart])
        column.addLayout(head)
        _fill_height(chart, CHART_HEIGHT)
        chart.setAccessibleName(caption)
        column.addWidget(chart, 1)
        return column

    def _build_activity(self) -> None:
        s = TOKENS.spacing
        self.activity_card = Card(padding=s.md)
        self.activity_card.layout_.setSpacing(s.sm)
        self.activity_card.layout_.addWidget(label(_("RECENT ACTIVITY"), "overline"))
        self.activity_list = ActivityList(lambda server_id: self._find(server_id) is not None)
        self.activity_list.activated.connect(self._on_activity_clicked)
        scroll = _scroll_area(self.activity_list)
        _fill_height(scroll, VISIBLE_ACTIVITIES * (ROW_HEIGHT + ROW_GAP))
        self.activity_card.layout_.addWidget(scroll, 1)

    def _build_empty(self) -> EmptyState:
        actions = QWidget()
        row = QHBoxLayout(actions)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(TOKENS.spacing.sm)
        import_existing = button(_("Import server"), "import")
        import_existing.clicked.connect(self.import_server_requested)
        create = button(_("Create Server"), "add", variant="primary")
        create.clicked.connect(self.new_server_requested)
        row.addWidget(import_existing)
        row.addWidget(create)
        self.empty_state = EmptyState(
            "splitscreen", _("No servers yet"),
            _("Create your first server, or import one you already have. Players, resources "
              "and activity will show up here."), action=actions)
        return self.empty_state

    # ---------------------------------------------------------------- layout

    def _place(self, wide: bool) -> None:
        """Two columns, or everything in one when the page is narrow."""
        if wide == self._wide:
            return
        self._wide = wide
        for tile in self._tile_list:
            self._tiles.removeWidget(tile)
        columns = 4 if wide else 2
        for index, tile in enumerate(self._tile_list):
            self._tiles.addWidget(tile, index // columns, index % columns)
        for column in range(4):
            self._tiles.setColumnStretch(column, 1 if column < columns else 0)

        for card in (self.last_card, self.charts_card, self.activity_card):
            self._grid.removeWidget(card)
        if wide:
            self._grid.addWidget(self.charts_card, 0, 0, 2, 1)
            self._grid.addWidget(self.last_card, 0, 1)
            self._grid.addWidget(self.activity_card, 1, 1)
        else:
            self._grid.addWidget(self.last_card, 0, 0)
            self._grid.addWidget(self.charts_card, 1, 0)
            self._grid.addWidget(self.activity_card, 2, 0)
        self._grid.setColumnStretch(0, 1)
        self._grid.setRowStretch(1, 1 if wide else 0)
        for card in (self.last_card, self.activity_card):
            card.setMinimumWidth(SIDE_WIDTH if wide else 0)
            card.setMaximumWidth(SIDE_WIDTH if wide else 16_777_215)  # QWIDGETSIZE_MAX

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self._place(wide=self.width() >= WIDE)

    # ------------------------------------------------------- when to refresh

    @property
    def _awake(self) -> bool:
        return self.isVisible() and not self.window().isMinimized()

    def showEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().showEvent(event)
        self._live_timer.start()
        self._slow_timer.start()
        self.refresh()
        # After the first paint: opening the app never waits for the disk
        QTimer.singleShot(0, self.reload)

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._live_timer.stop()
        self._slow_timer.stop()
        super().hideEvent(event)

    def _on_live_tick(self) -> None:
        if self._awake:
            self._refresh_tiles()

    def _on_slow_tick(self) -> None:
        if not self._awake:
            return
        self.reload_state()
        self.reload_disk()
        if time.time() - self._trend_loaded >= self._trend_bucket:
            self.reload_trend()

    def _on_state_changed(self, _server_id: str, _old: str, _new: str) -> None:
        if self._awake:
            self.refresh()

    def _on_server_changed(self, server_id: str) -> None:
        overview.forget(server_id)
        if self._awake:
            self.refresh()
            self._change_timer.start()

    def _on_players_changed(self, _server_id: str, _status) -> None:
        if self._awake:
            self._refresh_tiles()

    def _on_activity(self, _activity: Activity) -> None:
        if self._awake and not self._change_timer.isActive():
            self._change_timer.start()

    def _reload_changes(self) -> None:
        if self._awake:
            self.reload_state()
            self.reload_disk()

    def refresh(self) -> None:
        """Show again what is already known (nothing is read from the disk)."""
        self._content.setCurrentIndex(0 if self._servers() else 1)
        self._refresh_tiles()
        self._refresh_last_used()
        self._refresh_alerts()

    def reload(self) -> None:
        """Read everything again, in worker threads."""
        if not self._awake or not self._servers():
            return
        self.reload_state()
        self.reload_disk()
        self.reload_trend()

    def _load(self, name: str, read: Callable[..., Any], *args: Any,
              apply: Callable[[Any], None]) -> None:
        """Run ``read`` in a worker, one at a time: asked again meanwhile, it runs again."""
        if name in self._loading:
            self._load_again.add(name)
            return

        def done(result: Any = None, error: bool = False) -> None:
            self._loading.discard(name)
            if name in self._load_again:
                self._load_again.discard(name)
                getattr(self, f"reload_{name}")()
            elif not error:
                apply(result)

        self._loading.add(name)
        future = run_blocking(read, *args, on_success=done, show_errors=False,
                              on_error=lambda _e: done(error=True))
        if future is None:  # the app is closing
            self._loading.discard(name)

    # -------------------------------------------------------- slow, in workers

    def reload_state(self) -> None:
        self._load("state", load_state, self._servers(), apply=self.set_state)

    def set_state(self, state: DashboardState) -> None:
        self._state = state
        self.activity_list.set_activities(state.activities)
        self._refresh_tiles()  # a crashed server is red
        self._refresh_last_used()
        self._refresh_alerts()

    def reload_disk(self) -> None:
        self._load("disk", overview.disk_usage, self._servers(), apply=self.set_disk)

    def set_disk(self, disk: DiskUsage) -> None:
        self._disk = disk
        p = TOKENS.palette
        free = "" if disk.free is None else _("{size} free", size=format_size(disk.free))
        self.disk_tile.set_summary(
            format_size(disk.used), f"· {free}" if free else "",
            _("Servers {servers} · Backups {backups}", servers=format_size(disk.servers),
              backups=format_size(disk.backups)))
        self.disk_tile.meter.set_shares([(disk.servers, p.dirt), (disk.backups, p.info)],
                                        disk.used)
        self._refresh_alerts()

    @property
    def period(self) -> int:
        return int(self.range_combo.currentData() or DEFAULT_RANGE)

    def reload_trend(self) -> None:
        period = self.period

        def read() -> tuple[Trend, Trend]:
            return (stats_history.overall_trend(period),
                    stats_history.overall_trend(SPARKLINE_RANGE))

        self._load("trend", read, apply=lambda trends: self.set_trend(*trends))

    def set_trend(self, trend: Trend, last_hour: Trend) -> None:
        self._trend_loaded, self._trend_bucket = time.time(), trend.bucket
        cpu: list[tuple[float, float | None]] = []
        ram: list[tuple[float, float | None]] = []
        online: list[tuple[float, float | None]] = []
        for start, count, cpu_percent, ram_mb in trend.rows:
            at = min(start + trend.bucket / 2, trend.end)
            cpu.append((at, cpu_percent / self._cpu_count))  # it's the sum of the cores
            ram.append((at, ram_mb / 1024))
            online.append((at, count))
        for chart, points in ((self.cpu_chart, cpu), (self.ram_chart, ram),
                              (self.players_chart, online)):
            chart.interval = trend.bucket
            chart.set_points(points, trend.start, trend.end)
            peak = chart.peak()
            self._peaks[chart].setText(
                "" if peak is None else _("Peak: {value}", value=format_value(peak, chart.unit)))
        by_start = {start: count or 0 for start, count, _cpu, _ram in last_hour.rows}
        self.players_tile.sparkline.set_values(
            by_start.get(at, 0) for at in range(last_hour.start, last_hour.end, last_hour.bucket))

    # ------------------------------------------------------------------ tiles

    def _find(self, server_id: str) -> MinecraftServer | None:
        return next((s for s in self._servers() if s.id == server_id), None)

    def online_players(self) -> int | None:
        """Players of the running servers; ``None`` if none of the servers tells them."""
        running = [s for s in self._servers() if s.state is ServerState.RUNNING]
        known = [status.online for status in (players.status(s.id) for s in running)
                 if status.online is not None]
        return sum(known) if known or not running else None

    def _refresh_tiles(self) -> None:
        p = TOKENS.palette
        servers = self._servers()
        running = [s for s in servers if s.state is ServerState.RUNNING]
        active = [s for s in servers if s.is_active]
        crashed = {f.server_id for f in self._state.facts if f.crashed_at is not None}

        def color(server: MinecraftServer) -> str:
            if server.is_active:
                return state_color(server.state)
            return p.danger_text if server.id in crashed else p.border_strong

        self.servers_tile.set_summary(
            str(len(running)), f"/ {len(servers)}",
            ", ".join(s.name for s in running) or _("No servers running"))
        self.servers_tile.meter.set_cells(color(s) for s in sorted(
            servers, key=lambda s: (not s.is_active, s.id not in crashed)))

        online = self.online_players()
        counts = [(s.name, players.status(s.id).online) for s in running]
        self.players_tile.set_summary(
            None if online is None else str(online), "",
            " · ".join(f"{name} {count}" for name, count in counts if count)
            or (_("Nobody is online.") if online is not None
                else _("Can't read the online players.")))

        used = sum(s.monitor.usage.ram_mb for s in active) * 1024 ** 2
        self.ram_tile.set_summary(
            f"{used / 1024 ** 3:.1f}", f"/ {format_size(self._ram_total)}",
            _("{percent}% of this PC's memory", percent=round(100 * used / self._ram_total)))
        self.ram_tile.meter.set_shares([(used, p.warning)], self._ram_total)
        self.stop_all_button.setEnabled(bool(active))

    # -------------------------------------------------------------- last used

    def last_used(self) -> MinecraftServer | None:
        used = [s for s in self._servers() if sm.use_times(s).last is not None]
        return max(used, key=lambda s: sm.use_times(s).last or 0, default=None)

    def _refresh_last_used(self) -> None:
        server = self.last_used()
        self.last_card.setVisible(server is not None)
        if server is None:
            return
        self.last_name.setText(server.name)
        self.last_name.setToolTip(server.name)
        self.last_badge.set_state(server.state)
        self.last_badge.set_installed(server.installed)
        self.last_badge.set_activity(sm.activity_label(server))
        if server.state is ServerState.RUNNING:
            self.last_info.setText(sm.connection_address(server))
        else:
            when = relative_time(sm.use_times(server).last or 0, time.time())
            self.last_info.setText(_("Started {when}", when=when))
        self.resume_button.setVisible(not server.is_active)
        self.resume_button.setEnabled(sm.can_start(server))
        self.open_button.setVisible(server.is_active)

    def resume(self) -> None:
        server = self.last_used()
        if server is not None and sm.can_start(server):
            run_task(sm.start_server(server), disable=[self.resume_button],
                     on_success=lambda _r: self._refresh_last_used())

    def _open_last_used(self) -> None:
        server = self.last_used()
        if server is not None:
            self.section_requested.emit(server.id, SERVER)

    # ----------------------------------------------------------------- alerts

    def set_update_available(self, available: bool) -> None:
        self._update_available = available
        self._refresh_alerts()

    def _refresh_alerts(self) -> None:
        now = time.time()
        servers = {s.id: s for s in self._servers()}
        facts = [f for f in self._state.facts if f.server_id in servers
                 and not (f.crashed_at is not None and servers[f.server_id].is_active)]
        self.alert_bar.set_alerts(overview.build_alerts(
            facts, now=now, reminder_days=sm.backup_reminder_days(),
            low=self._disk.low if self._disk is not None else (),
            update_available=self._update_available, dismissed=self._state.dismissed), now)

    def _alert_action(self, alert: Alert) -> tuple[str, str]:
        """Text and icon of the button of an alert."""
        if alert.kind is AlertKind.UPDATE:
            return _("Update"), "download"
        if alert.kind is AlertKind.LOW_DISK:
            return _("Open servers folder"), "folder"
        if len(alert.items) > 1:
            return _("Show servers"), "server"
        if alert.kind is AlertKind.CRASH:
            return _("Open console"), "terminal"
        server = self._find(alert.items[0].server_id)
        if server is not None and backup_actions.backup_block_reason(server) is None:
            return _("Back up now"), "archive-arrow-down-outline"
        return _("Open backups"), "archive-outline"

    def _on_alert_action(self, alert: Alert) -> None:
        if alert.kind is AlertKind.UPDATE:
            self.update_requested.emit()
        elif alert.kind is AlertKind.LOW_DISK:
            self.open_folder()
        elif len(alert.items) > 1:
            self.servers_requested.emit()
        elif alert.kind is AlertKind.CRASH:
            self.section_requested.emit(alert.items[0].server_id, CONSOLE)
        else:
            server = self._find(alert.items[0].server_id)
            if server is not None and backup_actions.backup_block_reason(server) is None:
                backup_actions.back_up(server)
            else:
                self.section_requested.emit(alert.items[0].server_id, BACKUPS)

    def _dismiss(self, alert: Alert) -> None:
        store = activity.get_store()
        if store is not None:
            run_blocking(store.dismiss, [item.key for item in alert.items],
                         on_success=lambda _r: self.reload_state())

    # ---------------------------------------------------------------- actions

    def _on_activity_clicked(self, event: Activity) -> None:
        if self._find(event.server_id) is None:
            return
        section = {ActivityKind.SERVER_CRASHED: CONSOLE, ActivityKind.BACKUP_CREATED: BACKUPS,
                   ActivityKind.BACKUP_FAILED: BACKUPS,
                   ActivityKind.BACKUP_RESTORED: BACKUPS,
                   **dict.fromkeys(PLAYER_MANAGEMENT_KINDS, PLAYERS)}.get(event.kind, SERVER)
        self.section_requested.emit(event.server_id, section)

    def stop_all(self) -> None:
        """Ask first only if somebody is playing."""
        online = self.online_players()
        if not online:
            self.stop_all_requested.emit()
            return
        dialog = StopAllDialog(self, online)
        dialog.accepted.connect(self.stop_all_requested)
        dialog.open()

    @staticmethod
    def open_folder() -> None:
        folder = Path(mcssettings.SERVER_DIR_PATH)
        os.makedirs(folder, exist_ok=True)
        open_file_explorer(folder)
