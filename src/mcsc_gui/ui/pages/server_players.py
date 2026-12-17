"""
Players of a server: who is online (kick, op, ban), the whitelist, the operators and
the bans, so nobody has to edit ``whitelist.json``, ``ops.json`` or
``banned-players.json`` by hand.

A running server is changed with console commands, a stopped one by writing its
files (see :mod:`mcsc_gui.core.player_lists`). The files are checked every
:data:`POLL_MS` while the page is open, so changes made from the console or by the
server show up by themselves.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QCheckBox, QComboBox, QGridLayout, QScrollArea, QWidget

from mcsc import MinecraftServer, ServerState

from mcsc_gui.core import player_lists, players
from mcsc_gui.core import server_manager as sm
from mcsc_gui.core.player_lists import (
    InvalidPlayerNameError,
    PlayerAction,
    PlayerListFileError,
    PlayerLists,
    PlayerLookupError,
    PlayerNotFoundError,
    PlayersNotEditableError,
)
from mcsc_gui.core.translations import translate as _
from mcsc_gui.ui import tasks
from mcsc_gui.ui.dialogs.player_action import PlayerActionDialog
from mcsc_gui.ui.navigator import PLAYERS
from mcsc_gui.ui.pages.server_base import ServerPage
from mcsc_gui.ui.server_events import ServerEvents
from mcsc_gui.ui.tasks import run_task
from mcsc_gui.ui.theme.tokens import TOKENS
from mcsc_gui.ui.widgets.common import label
from mcsc_gui.ui.widgets.player_table import PlayerListCard, RowAction, RowSpec

logger = logging.getLogger(__name__)

POLL_MS = 2000  # check the list files this often
RELOAD_AFTER_COMMAND_MS = 700  # the server saves its file right after a command
FAILURE_WINDOW = 5.0  # seconds after a command in which a failure line is reported

SUCCESS_MESSAGES: dict[PlayerAction, str] = {
    PlayerAction.KICK: "{name} kicked",
    PlayerAction.BAN: "{name} banned",
    PlayerAction.PARDON: "{name} unbanned",
    PlayerAction.OP: "{name} is now an operator",
    PlayerAction.DEOP: "{name} is no longer an operator",
    PlayerAction.SET_OP_LEVEL: "Level of {name} changed",
    PlayerAction.WHITELIST_ADD: "{name} added to the whitelist",
    PlayerAction.WHITELIST_REMOVE: "{name} removed from the whitelist",
    PlayerAction.WHITELIST_ON: "Whitelist turned on",
    PlayerAction.WHITELIST_OFF: "Whitelist turned off",
}

Apply = Callable[..., object]


def player_error_message(error: Exception) -> str:
    """Translated message for an error of a player action."""
    if isinstance(error, InvalidPlayerNameError):
        return _("Invalid name: use 3 to 16 letters, numbers or underscores.")
    if isinstance(error, PlayerNotFoundError):
        return _("Player {name} not found: check the name.", name=error.name)
    if isinstance(error, PlayerLookupError):
        return _("Can't look up {name}: check the internet connection, or start the server "
                 "and try again.", name=error.name)
    if isinstance(error, PlayersNotEditableError):
        return _("Players can't be changed now: wait for the server to start or stop.")
    if isinstance(error, PlayerListFileError):
        return _("Can't read {file}: fix or delete it, then try again.", file=error.filename)
    return sm.error_message(error)


def _short_date(created: str | None) -> str:
    """``"2026-12-17 09:30:00 +0100"`` -> ``"2026-12-17 09:30"``."""
    return (created or "")[:16]


class ServerPlayersPage(ServerPage):
    section = PLAYERS

    def __init__(self, server: MinecraftServer, events: ServerEvents,
                 parent: QWidget | None = None, *,
                 loader: Callable[[MinecraftServer], PlayerLists] = player_lists.load,
                 apply: Apply = player_lists.apply, poll_ms: int = POLL_MS) -> None:
        super().__init__(server, events, parent)
        self._load = loader
        self._apply = apply
        self._lists = PlayerLists()
        self._mtimes: tuple[float, ...] = ()
        self._command_at = 0.0
        s = TOKENS.spacing

        self.state_note = label("", "muted", wrap=True)
        self.state_note.hide()
        self.body.addWidget(self.state_note)

        content = QWidget()
        grid = QGridLayout(content)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(s.lg)
        grid.setVerticalSpacing(s.lg)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)

        self.online_card = PlayerListCard(_("ONLINE"), _("Nobody is online."))
        self.online_card.action_requested.connect(self._on_online_action)
        grid.addWidget(self.online_card, 0, 0)

        self.whitelist_card = PlayerListCard(_("WHITELIST"), _("Nobody is on the whitelist."),
                                             add_text=_("Add"))
        self.whitelist_switch = QCheckBox(_("Only players on the whitelist can join"))
        self.whitelist_switch.toggled.connect(self._on_whitelist_toggled)
        self.whitelist_card.layout_.insertWidget(1, self.whitelist_switch)
        self.whitelist_card.add_requested.connect(
            lambda name: self._add("whitelist", PlayerAction.WHITELIST_ADD, name))
        self.whitelist_card.action_requested.connect(self._on_list_action)
        grid.addWidget(self.whitelist_card, 0, 1)

        self.ops_card = PlayerListCard(_("OPERATORS"), _("Nobody is an operator."),
                                       add_text=_("Add"), add_icon="shield-account-outline")
        self.ops_card.add_requested.connect(lambda name: self._add("ops", PlayerAction.OP, name))
        self.ops_card.action_requested.connect(self._on_list_action)
        grid.addWidget(self.ops_card, 1, 0)

        self.bans_card = PlayerListCard(_("BANNED PLAYERS"), _("Nobody is banned."),
                                        add_text=_("Ban"), add_icon="cancel",
                                        add_variant="danger")
        self.bans_card.add_requested.connect(self._ban_from_form)
        self.bans_card.action_requested.connect(self._on_list_action)
        grid.addWidget(self.bans_card, 1, 1)
        grid.setRowStretch(2, 1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(content)
        self.body.addWidget(scroll, 1)

        self._poll = QTimer(self)
        self._poll.setInterval(poll_ms)
        self._poll.timeout.connect(self.check_files)
        self._poll.start()

        self.reload()

    # ----------------------------------------------------------------- state

    @property
    def lists(self) -> PlayerLists:
        return self._lists

    @property
    def running(self) -> bool:
        return self.server.state is ServerState.RUNNING

    def _block_reason(self) -> str | None:
        """Why nothing can be changed now (``None`` if it can)."""
        if sm.is_busy(self.server):
            return sm.activity_label(self.server)
        if not player_lists.editable(self.server):
            return _("Players can't be changed while the server is starting or stopping.")
        return None

    def reload(self) -> None:
        """Read the list files again (small files: read in the UI thread)."""
        self._mtimes = player_lists.mtimes(self.server)
        self._lists = self._load(self.server)
        self._render()

    def check_files(self) -> None:
        if player_lists.mtimes(self.server) != self._mtimes:
            self.reload()

    def refresh(self) -> None:
        super().refresh()
        self._render()

    def on_players_changed(self, status: players.PlayerStatus) -> None:
        self._render_online()

    def on_output(self, lines: list) -> None:
        if time.monotonic() - self._command_at > FAILURE_WINDOW:
            return
        toasts = tasks.toasts()
        for line in lines:
            message = player_lists.command_failure(str(line))
            if message and toasts is not None:
                toasts.warning(message)

    def on_dispose(self) -> None:
        self._poll.stop()

    # --------------------------------------------------------------- render

    def _render(self) -> None:
        reason = self._block_reason()
        self.state_note.setText(reason or "")
        self.state_note.setVisible(bool(reason))
        self._render_online()
        self._render_whitelist(reason)
        self._render_ops(reason)
        self._render_bans(reason)

    def _render_online(self) -> None:
        card = self.online_card
        status = players.status(self.server.id)
        running = self.running
        names = status.names if running else ()
        specs = []
        for name in names:
            op = self._lists.is_op(name)
            specs.append(RowSpec(name, badge=_("Op") if op else "", actions=(
                RowAction("kick", "account-remove-outline", _("Kick {name}", name=name)),
                RowAction("deop", "shield-off-outline", _("Remove operator"))
                if op else RowAction("op", "shield-account-outline", _("Make operator")),
                RowAction("ban", "cancel", _("Ban {name}", name=name), danger=True),
            )))
        if not running:
            card.set_empty_text(_("The server is not running."))
        elif not status.known:
            card.set_empty_text(_("Can't read the online players."))
        else:
            card.set_empty_text(_("Nobody is online."))
        card.set_rows(specs, count=status.label() if running and status.known else None)
        if running and status.partial and status.online:
            card.set_note(_("Only some names are available: turn on player tracking in the "
                            "server settings."))
        else:
            card.set_note(None)
        card.set_editable(running and self._block_reason() is None)

    def _file_warning(self, list_name: str) -> str | None:
        filename = self._lists.errors.get(list_name)
        if filename is None:
            return None
        return _("Can't read {file}: fix or delete it, then try again.", file=filename)

    def _render_whitelist(self, reason: str | None) -> None:
        card = self.whitelist_card
        lists = self._lists
        card.set_rows([RowSpec(p.name, actions=(
            RowAction("whitelist_remove", "account-minus-outline", _("Remove from the whitelist")),
        )) for p in lists.whitelist])
        self.whitelist_switch.blockSignals(True)
        self.whitelist_switch.setChecked(lists.whitelist_enabled)
        self.whitelist_switch.blockSignals(False)
        self.whitelist_switch.setEnabled(reason is None)
        warning = self._file_warning("whitelist")
        if warning is None and lists.whitelist_enabled and not lists.whitelist:
            warning = _("The whitelist is on and empty: nobody can join.")
        card.set_warning(warning)
        card.set_note(None if lists.whitelist_enabled else
                      _("The whitelist is off: everybody can join."))
        card.set_editable(reason is None and "whitelist" not in lists.errors, reason)

    def _render_ops(self, reason: str | None) -> None:
        card = self.ops_card
        lists = self._lists
        stopped = self.server.state is ServerState.STOPPED
        specs = []
        for player in lists.ops:
            level = player.level or lists.op_level
            extra = None
            detail = _("Level {level}", level=level)
            if stopped:
                extra = self._level_combo(player.name, level)
                detail = ""
            specs.append(RowSpec(player.name, detail=detail, extra=extra, actions=(
                RowAction("deop", "shield-off-outline", _("Remove operator")),
            )))
        card.set_rows(specs)
        card.set_warning(self._file_warning("ops"))
        card.set_note(_("Stop the server to change the level of an operator.")
                      if lists.ops and not stopped else None)
        card.set_editable(reason is None and "ops" not in lists.errors, reason)

    def _level_combo(self, name: str, level: int) -> QComboBox:
        combo = QComboBox()
        combo.setAccessibleName(_("Level of {name}", name=name))
        for value in player_lists.OP_LEVELS:
            combo.addItem(_("Level {level}", level=value), value)
        combo.setCurrentIndex(max(0, combo.findData(level)))
        combo.setToolTip(_("1: build in the spawn area · 2: cheats and command blocks · "
                           "3: kick and ban · 4: every command"))
        combo.currentIndexChanged.connect(
            lambda _i, c=combo, n=name: self._run(PlayerAction.SET_OP_LEVEL, n,
                                                  level=c.currentData()))
        return combo

    def _render_bans(self, reason: str | None) -> None:
        card = self.bans_card
        lists = self._lists
        specs = []
        for player in lists.bans:
            parts = [p for p in (player.reason, _short_date(player.created),
                                 _("by {source}", source=player.source) if player.source
                                 else "") if p]
            specs.append(RowSpec(player.name, detail=" · ".join(parts), actions=(
                RowAction("pardon", "account-check-outline", _("Unban")),
            )))
        card.set_rows(specs)
        card.set_warning(self._file_warning("bans"))
        card.set_editable(reason is None and "bans" not in lists.errors, reason)

    # -------------------------------------------------------------- actions

    def _on_online_action(self, key: str, name: str) -> None:
        action = PlayerAction(key)
        if action in (PlayerAction.KICK, PlayerAction.BAN):
            self.confirm(action, name)
        else:
            self._run(action, name)

    def _on_list_action(self, key: str, name: str) -> None:
        self._run(PlayerAction(key), name)

    def _on_whitelist_toggled(self, checked: bool) -> None:
        self._run(PlayerAction.WHITELIST_ON if checked else PlayerAction.WHITELIST_OFF)

    def _check_name(self, card: PlayerListCard, list_name: str, name: str) -> bool:
        if not player_lists.valid_name(name):
            card.set_error(_("Invalid name: use 3 to 16 letters, numbers or underscores."))
            return False
        if self._lists.find(list_name, name) is not None:  # type: ignore[arg-type]
            card.set_error(_("{name} is already on the list.", name=name))
            return False
        return True

    def _card(self, list_name: str) -> PlayerListCard:
        return {"whitelist": self.whitelist_card, "ops": self.ops_card,
                "bans": self.bans_card}[list_name]

    def _add(self, list_name: str, action: PlayerAction, name: str) -> None:
        card = self._card(list_name)
        if self._check_name(card, list_name, name):
            self._run(action, name, card=card)

    def _ban_from_form(self, name: str) -> None:
        if self._check_name(self.bans_card, "bans", name):
            self.confirm(PlayerAction.BAN, name, card=self.bans_card)

    def confirm(self, action: PlayerAction, name: str, *,
                card: PlayerListCard | None = None) -> PlayerActionDialog:
        """Ask before kicking or banning (with an optional reason)."""
        dialog = PlayerActionDialog(self, action, name, self.server.name, running=self.running)
        dialog.accepted.connect(lambda: self._run(action, name, reason=dialog.reason, card=card))
        dialog.open()
        return dialog

    def _run(self, action: PlayerAction, name: str = "", *, reason: str | None = None,
             level: int | None = None, card: PlayerListCard | None = None) -> None:
        if self._block_reason() is not None:
            return
        running = self.running
        if running:
            self._command_at = time.monotonic()
        disable: list[QWidget] = [self.whitelist_switch]
        if card is not None and card.add_button is not None:
            disable.append(card.add_button)
        run_task(self._apply(self.server, action, name, reason=reason, level=level),
                 disable=disable, show_errors=False,
                 on_success=lambda changed: self._done(action, name, running, changed, card),
                 on_error=lambda error: self._failed(error, card))

    def _done(self, action: PlayerAction, name: str, running: bool, changed: bool,
              card: PlayerListCard | None) -> None:
        if card is not None:
            card.clear_input()
        toasts = tasks.toasts()
        if changed and toasts is not None:
            toasts.success(_(SUCCESS_MESSAGES[action], name=name))
        if running:
            QTimer.singleShot(RELOAD_AFTER_COMMAND_MS, self, self.check_files)
        else:
            self.reload()

    def _failed(self, error: Exception, card: PlayerListCard | None) -> None:
        message = player_error_message(error)
        logger.warning(f"Player action failed on server {self.server.id}: {error!r}")
        if card is not None:
            card.set_error(message)
        else:
            toasts = tasks.toasts()
            if toasts is not None:
                toasts.error(message)
        self._render()  # e.g. the whitelist switch back to the real value
