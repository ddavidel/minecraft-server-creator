"""Server overview: resources, players, read-only logs, connection, latest backups,
config files."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from mcsc import Backup, MinecraftServer, ServerState

from mcsc_gui.config import settings as mcssettings
from mcsc_gui.core import external_access, players, port_mapping
from mcsc_gui.core import server_manager as sm
from mcsc_gui.core.translations import translate as _
from mcsc_gui.ui import backup_actions
from mcsc_gui.ui.config_files import config_file_label, visible_config_files
from mcsc_gui.ui.dialogs.external_access import ExternalAccessDialog, check_text
from mcsc_gui.ui.dialogs.stats_history import StatsHistoryDialog
from mcsc_gui.ui.navigator import BACKUPS, CONFIGURATION, PLAYERS, SERVER
from mcsc_gui.ui.pages.server_base import ServerPage
from mcsc_gui.ui.server_events import ServerEvents
from mcsc_gui.ui.tasks import run_task, toasts
from mcsc_gui.ui.theme.tokens import TOKENS
from mcsc_gui.ui.usage import UsageHistory, usage_history
from mcsc_gui.ui.widgets.backup_list import RecentBackups
from mcsc_gui.ui.widgets.card import Card
from mcsc_gui.ui.widgets.common import button, icon_button, label
from mcsc_gui.ui.widgets.console import ConsoleView
from mcsc_gui.ui.widgets.player_list import PlayerList
from mcsc_gui.ui.widgets.stat_tile import StatTile

USAGE_INTERVAL_MS = 1000
SIDE_WIDTH = 380


def _card_title(text: str, action: QWidget | None = None) -> QHBoxLayout:
    row = QHBoxLayout()
    row.setSpacing(TOKENS.spacing.sm)
    row.addWidget(label(text, "overline"), 1)
    if action is not None:
        row.addWidget(action)
    return row


class ServerOverviewPage(ServerPage):
    """Landing page of a server. The logs are read-only: commands go in the console."""

    section = SERVER

    def __init__(self, server: MinecraftServer, events: ServerEvents,
                 history: UsageHistory = usage_history, parent: QWidget | None = None, *,
                 backups: Callable[[MinecraftServer], list[Backup]] = sm.list_backups) -> None:
        super().__init__(server, events, parent)
        self._history = history
        self._load_backups = backups
        self._looking_up = False
        self._looked_up = False  # tried since the page opened or the server changed state
        s = TOKENS.spacing
        p = TOKENS.palette

        # ------------------------------------------------------- resources
        # Every tile opens the saved history too
        self.history_button = button(_("History"), "trend", variant="ghost")
        self.history_button.setToolTip(_("Stats history"))
        self.history_button.clicked.connect(self.show_history)
        self.body.addLayout(_card_title(_("LIVE STATS"), self.history_button))
        stats = QGridLayout()
        stats.setSpacing(s.md)
        self.ram_tile = StatTile("donut_large", _("RAM usage"), "MB", p.accent, row=True,
                                 clickable=True)
        self.cpu_tile = StatTile("memory", _("CPU usage"), "%", p.info, row=True,
                                 clickable=True)
        self.read_tile = StatTile("disk_read", _("Disk read"), "MB/s", p.warning, row=True,
                                  clickable=True)
        self.write_tile = StatTile("disk_write", _("Disk write"), "MB/s", p.dirt, row=True,
                                   clickable=True)
        self.players_tile = StatTile("players", _("Players"), color=p.text_muted, row=True,
                                     clickable=True)
        for tile in (self.players_tile, self.ram_tile, self.cpu_tile, self.read_tile,
                     self.write_tile):
            tile.setToolTip(_("Stats history"))
            tile.clicked.connect(self.show_history)
        for column, tile in enumerate((self.players_tile, self.ram_tile, self.cpu_tile,
                                       self.read_tile, self.write_tile)):
            stats.addWidget(tile, 0, column)
            stats.setColumnStretch(column, 1)
        self.body.addLayout(stats)

        content = QHBoxLayout()
        content.setSpacing(s.lg)

        # ------------------------------------------------ logs (the console is in the sidebar)
        logs = QVBoxLayout()
        logs.setSpacing(s.sm)
        self.logs = ConsoleView(mcssettings.MAX_LOG_LINES, read_only=True)
        logs.addWidget(self.logs, 1)
        content.addLayout(logs, 1)

        # ------------------------------------------------------- side cards
        side = QVBoxLayout()
        side.setSpacing(s.md)
        side_widget = QWidget()
        side_widget.setFixedWidth(SIDE_WIDTH)
        side_widget.setLayout(side)
        side.setContentsMargins(0, 0, 0, 0)

        connection = Card(padding=s.md)
        connection.layout_.setSpacing(s.sm)
        connection.layout_.addLayout(_card_title(_("CONNECTION")))
        address_row = QHBoxLayout()
        address_row.setSpacing(s.sm)
        self.address_label = label("", "title")
        self.address_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        address_row.addWidget(self.address_label, 1)
        self.copy_button = icon_button("content-copy", _("Copy address"))
        self.copy_button.clicked.connect(self.copy_address)
        address_row.addWidget(self.copy_button)
        connection.layout_.addLayout(address_row)
        self.address_note = label("", "muted", wrap=True)
        connection.layout_.addWidget(self.address_note)
        self.internet_button = button(_("Play over the internet"), "web")
        self.internet_button.clicked.connect(self.show_external_access)
        connection.layout_.addWidget(self.internet_button, 0, Qt.AlignmentFlag.AlignLeft)
        side.addWidget(connection)

        players_card = Card(padding=s.md)
        players_card.layout_.setSpacing(s.sm)
        players_title_row = QHBoxLayout()
        players_title_row.setSpacing(s.sm)
        self.players_title = label("", "overline")
        players_title_row.addWidget(self.players_title, 1)
        self.manage_players_button = button(_("Manage"), variant="ghost")
        self.manage_players_button.setToolTip(_("Kick, ban, operators and whitelist"))
        self.manage_players_button.clicked.connect(lambda: self.go_to(PLAYERS))
        players_title_row.addWidget(self.manage_players_button)
        players_card.layout_.addLayout(players_title_row)
        self.player_list = PlayerList()
        players_card.layout_.addWidget(self.player_list)
        side.addWidget(players_card)

        backups_card = Card(padding=s.md)
        backups_card.layout_.setSpacing(s.sm)
        self.all_backups_button = button(_("All backups"), variant="ghost")
        self.all_backups_button.clicked.connect(lambda: self.go_to(BACKUPS))
        backups_card.layout_.addLayout(_card_title(_("BACKUPS"), self.all_backups_button))
        self.recent_backups = RecentBackups()
        backups_card.layout_.addWidget(self.recent_backups)
        backup_row = QHBoxLayout()
        backup_row.setSpacing(s.sm)
        self.backup_button = button(_("Back up now"), "archive-arrow-down-outline")
        self.backup_button.clicked.connect(
            lambda: backup_actions.back_up(self.server, [self.backup_button]))
        backup_row.addWidget(self.backup_button)
        self.policy_label = label("", "mono", wrap=True)
        backup_row.addWidget(self.policy_label, 1)
        backups_card.layout_.addLayout(backup_row)
        side.addWidget(backups_card)

        files_card = Card(padding=s.md)
        files_card.layout_.setSpacing(2)
        self.configuration_button = button(_("Open"), variant="ghost")
        self.configuration_button.clicked.connect(lambda: self.go_to(CONFIGURATION))
        files_card.layout_.addLayout(_card_title(_("CONFIGURATION"), self.configuration_button))
        self._files_layout = QVBoxLayout()
        self._files_layout.setSpacing(2)
        files_card.layout_.addLayout(self._files_layout)
        self.file_buttons: dict[str, QWidget] = {}
        side.addWidget(files_card)
        side.addStretch(1)
        # The cards may need more height than the window has (players, several
        # config files): scroll instead of squeezing them
        self.side_scroll = QScrollArea()
        self.side_scroll.setObjectName("SideScroll")
        self.side_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.side_scroll.setWidgetResizable(True)
        self.side_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.side_scroll.setStyleSheet(
            "QScrollArea#SideScroll, QScrollArea#SideScroll > QWidget > QWidget "
            "{ background: transparent; }")
        self.side_scroll.setWidget(side_widget)
        bar = self.side_scroll.verticalScrollBar().sizeHint().width()
        self.side_scroll.setFixedWidth(SIDE_WIDTH + bar + s.xs)
        content.addWidget(self.side_scroll)
        self.body.addLayout(content, 1)

        # ----------------------------------------------------------- wiring
        self.logs.set_lines(list(server.output))
        self.reload_backups()
        self.refresh()
        self.usage_timer = QTimer(self)
        self.usage_timer.setInterval(USAGE_INTERVAL_MS)
        self.usage_timer.timeout.connect(self._sample_usage)
        self.usage_timer.start()
        self._sample_usage()

    # ----------------------------------------------------------------- state

    def refresh(self) -> None:
        super().refresh()
        self._refresh_address()
        reason = backup_actions.backup_block_reason(self.server)
        self.backup_button.setEnabled(reason is None)
        self.backup_button.setToolTip(reason or "")
        self.policy_label.setText(_("Automatic: {policy}", policy=_(
            sm.BACKUP_POLICY_LABELS[sm.effective_backup_policy(self.server)])))
        self._refresh_files()
        self._show_players(players.status(self.server.id))

    def _show_players(self, status: players.PlayerStatus) -> None:
        running = self.server.state is ServerState.RUNNING
        self.player_list.set_status(status, running=running)
        if running and status.known:
            self.players_title.setText(_("PLAYERS ({count})", count=status.label()))
        else:
            self.players_title.setText(_("PLAYERS"))
        self.players_tile.set_text(status.label() if running else None,
                                   self._history.series(self.server.id, "players"))

    def show_history(self) -> StatsHistoryDialog:
        dialog = StatsHistoryDialog(self, self.server)
        dialog.open()
        return dialog

    def reload_backups(self) -> None:
        backups = self._load_backups(self.server)
        self.recent_backups.set_backups(backups)
        self.all_backups_button.setText(_("All backups ({count})", count=len(backups)))

    def _refresh_files(self) -> None:
        files = visible_config_files(self.server)
        if [f for f, _e in files] != list(self.file_buttons):
            while self._files_layout.count():
                item = self._files_layout.takeAt(0)
                if item.widget() is not None:
                    item.widget().deleteLater()
            self.file_buttons = {}
            for filename, _enabled in files:
                btn = button(config_file_label(filename), "edit_note", variant="ghost",
                             tooltip=filename)
                btn.setStyleSheet("text-align: left;")
                btn.clicked.connect(
                    lambda _c=False, f=filename: self.edit_file_requested.emit(self.server.id, f))
                self._files_layout.addWidget(btn)
                self.file_buttons[filename] = btn
        for filename, enabled in files:
            self.file_buttons[filename].setEnabled(enabled)

    def _refresh_address(self) -> None:
        """The public address if the server is open to the internet, else the local one."""
        public = sm.upnp_enabled(self.server)
        if public and not self._looked_up:
            self._look_up_address()
        address = sm.internet_address(self.server) if public else None
        if address is not None:
            check = external_access.last_check(self.server.id)
            status = port_mapping.status(self.server.id)
            if check is not None:
                note = check_text(check)
            else:
                note = sm.mapping_message(status) or _(
                    "Your friends join with this address while the server is running.")
        elif public and self._looking_up:
            address, note = "", _("Looking up your public address…")
        else:
            address = sm.connection_address(self.server)
            note = _("Public address not available: only players on your network can join "
                     "with this one.") if public else \
                _("Players on your network join with this address.")
        self.address_label.setText(address)
        self.address_note.setText(note)
        self.copy_button.setEnabled(bool(address))

    def _look_up_address(self) -> None:
        self._looked_up = True

        def done(_result) -> None:
            self._looking_up = False
            if not self._disposed:
                self._refresh_address()

        self._looking_up = run_task(external_access.public_ip(), on_success=done,
                                    on_error=done, show_errors=False) is not None

    def show_external_access(self) -> ExternalAccessDialog:
        dialog = ExternalAccessDialog(self, self.server, self._events)
        dialog.closed.connect(self._refresh_address)
        dialog.open()
        return dialog

    def copy_address(self) -> None:
        QGuiApplication.clipboard().setText(self.address_label.text())
        manager = toasts()
        if manager is not None:
            manager.success(_("Address copied"))

    # ----------------------------------------------------------------- hooks

    def on_state_changed(self, old: str, new: str) -> None:
        self._looked_up = self._looking_up  # the address may have changed, or be back
        if sm.is_new_run(self.server, old, new):
            self.logs.set_lines([])  # pymcsc clears its buffer on start
            self._history.reset(self.server.id)
        elif new == ServerState.STOPPED:
            self._history.reset(self.server.id)
            self._sample_usage()

    def on_output(self, lines: list) -> None:
        self.logs.append_lines(lines)

    def on_backups_changed(self) -> None:
        self.reload_backups()

    def on_players_changed(self, status: players.PlayerStatus) -> None:
        self._show_players(status)

    def on_port_mapping_changed(self, status: port_mapping.MappingStatus) -> None:
        self._refresh_address()

    def on_dispose(self) -> None:
        self.usage_timer.stop()

    def _sample_usage(self) -> None:
        status = players.status(self.server.id)
        running = self.server.state is ServerState.RUNNING
        usage = self._history.sample(self.server, status.online if running else None)
        active = self.server.is_active
        sid = self.server.id
        h = self._history
        self.ram_tile.set_value(usage.ram_mb if active else None, h.series(sid, "ram_mb"))
        self.cpu_tile.set_value(usage.cpu_percent if active else None,
                                h.series(sid, "cpu_percent"))
        self.read_tile.set_value(usage.disk_read_mb if active else None,
                                 h.series(sid, "disk_read_mb"))
        self.write_tile.set_value(usage.disk_write_mb if active else None,
                                  h.series(sid, "disk_write_mb"))
        self.players_tile.set_text(status.label() if running else None,
                                   h.series(sid, "players"))
