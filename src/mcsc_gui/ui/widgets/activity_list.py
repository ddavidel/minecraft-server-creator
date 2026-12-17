"""Recent activity of the servers (Dashboard): one line per event, newest first."""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime, timedelta
from html import escape

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QHBoxLayout, QSizePolicy, QVBoxLayout, QWidget

from mcsc_gui.core.activity import Activity, ActivityKind
from mcsc_gui.core.translations import translate as _
from mcsc_gui.ui.theme.icons import icon
from mcsc_gui.ui.theme.tokens import TOKENS
from mcsc_gui.ui.widgets.card import Card
from mcsc_gui.ui.widgets.common import label

# kind -> (text, icon, name of the color in the palette)
_LOOK: dict[ActivityKind, tuple[str, str, str]] = {
    ActivityKind.SERVER_CREATED: ("{server} created", "add", "accent"),
    ActivityKind.SERVER_DELETED: ("{server} deleted", "delete", "text_muted"),
    ActivityKind.SERVER_STARTED: ("{server} started", "play_arrow", "accent"),
    ActivityKind.SERVER_STOPPED: ("{server} stopped", "stop", "text_muted"),
    ActivityKind.SERVER_CRASHED: ("{server} crashed", "error", "danger_text"),
    ActivityKind.SERVER_UPDATED: ("{server} updated to {detail}", "upgrade", "info"),
    ActivityKind.BACKUP_CREATED: ("{server} backed up", "archive-outline", "info"),
    ActivityKind.BACKUP_FAILED: ("Backup of {server} failed", "warning", "warning_text"),
    ActivityKind.BACKUP_RESTORED: ("{server} restored from a backup", "history", "info"),
    ActivityKind.PLAYER_JOINED: ("{detail} joined {server}", "login", "accent"),
    ActivityKind.PLAYER_LEFT: ("{detail} left {server}", "logout", "text_muted"),
    ActivityKind.PLAYER_KICKED: ("{detail} kicked from {server}", "account-remove-outline",
                                 "warning_text"),
    ActivityKind.PLAYER_BANNED: ("{detail} banned from {server}", "cancel", "danger_text"),
    ActivityKind.PLAYER_PARDONED: ("{detail} unbanned on {server}", "account-check-outline",
                                   "info"),
    ActivityKind.PLAYER_OPPED: ("{detail} is now an operator of {server}",
                                "shield-account-outline", "info"),
    ActivityKind.PLAYER_DEOPPED: ("{detail} is no longer an operator of {server}",
                                  "shield-off-outline", "text_muted"),
    ActivityKind.WHITELIST_ADDED: ("{detail} added to the whitelist of {server}",
                                   "account-plus-outline", "info"),
    ActivityKind.WHITELIST_REMOVED: ("{detail} removed from the whitelist of {server}",
                                     "account-minus-outline", "text_muted"),
}


def activity_text(activity: Activity) -> str:
    """The event in the current language, in rich text (the names are escaped)."""
    return _(_LOOK[activity.kind][0], server=f"<b>{escape(activity.server_name)}</b>",
             detail=f"<b>{escape(activity.detail)}</b>")


def relative_time(ts: float, now: float) -> str:
    """``"2 min ago"``, ``"3 h ago"``, ``"yesterday"`` or the date."""
    seconds = max(0, now - ts)
    if seconds < 60:
        return _("just now")
    if seconds < 3600:
        return _("{count} min ago", count=int(seconds // 60))
    day, today = datetime.fromtimestamp(ts).date(), datetime.fromtimestamp(now).date()
    if day == today or seconds < 6 * 3600:
        return _("{count} h ago", count=int(seconds // 3600))
    if day == today - timedelta(days=1):
        return _("yesterday")
    return day.strftime("%d/%m")


ROW_HEIGHT = 28
ROW_GAP = 2


class ActivityRow(Card):
    def __init__(self, activity: Activity, now: float, *, clickable: bool,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent, clickable=clickable, padding=0)
        self.setProperty("card", "row")
        self.activity = activity
        _text, icon_name, color = _LOOK[activity.kind]
        row = QHBoxLayout()
        row.setContentsMargins(TOKENS.spacing.xs, 0, TOKENS.spacing.xs, 0)
        row.setSpacing(TOKENS.spacing.sm)
        art = label()
        art.setPixmap(icon(icon_name, getattr(TOKENS.palette, color)).pixmap(16, 16))
        row.addWidget(art)
        text = activity_text(activity)
        self.text_label = label(text)
        self.text_label.setTextFormat(Qt.TextFormat.RichText)
        # A long name is cut instead of widening the card: the tooltip has all of it
        self.text_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        row.addWidget(self.text_label, 1)
        self.time_label = label("", "caption")
        row.addWidget(self.time_label)
        self.layout_.addLayout(row)
        self.setFixedHeight(ROW_HEIGHT)
        when = datetime.fromtimestamp(activity.ts).strftime("%Y-%m-%d %H:%M")
        self.setToolTip(f"{text}<br>{when}")
        self.refresh_time(now)

    def refresh_time(self, now: float) -> None:
        self.time_label.setText(relative_time(self.activity.ts, now))


class ActivityList(QWidget):
    """``exists`` tells if a server is still there: its events open it when clicked."""

    activated = Signal(object)  # Activity

    def __init__(self, exists: Callable[[str], bool], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._exists = exists
        self._shown: list[tuple[Activity, bool]] = []
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(ROW_GAP)
        self.empty_label = label(_("Nothing happened yet."), "muted", wrap=True)
        self._layout.addWidget(self.empty_label)
        self._layout.addStretch(1)
        self.rows: list[ActivityRow] = []

    def set_activities(self, activities: list[Activity], now: float | None = None) -> None:
        now = time.time() if now is None else now
        shown = [(activity, self._exists(activity.server_id)) for activity in activities]
        if shown == self._shown:
            for row in self.rows:
                row.refresh_time(now)
            return
        self._shown = shown
        for row in self.rows:
            self._layout.removeWidget(row)
            row.hide()
            row.deleteLater()
        self.rows = []
        for activity, clickable in shown:
            row = ActivityRow(activity, now, clickable=clickable)
            row.clicked.connect(lambda a=activity: self.activated.emit(a))
            self._layout.insertWidget(len(self.rows), row)
            self.rows.append(row)
        self.empty_label.setVisible(not self.rows)
