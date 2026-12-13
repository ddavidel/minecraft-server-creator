"""Alerts of the Dashboard: what is wrong and the button that solves it."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from html import escape

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QVBoxLayout, QWidget

from mcsc_gui.core.activity import DAY
from mcsc_gui.core.overview import Alert, AlertKind
from mcsc_gui.core.translations import translate as _
from mcsc_gui.ui.theme.icons import icon
from mcsc_gui.ui.theme.tokens import TOKENS
from mcsc_gui.ui.widgets.backup_list import format_size
from mcsc_gui.ui.widgets.common import button, icon_button, label

MAX_SHOWN = 3  # the others wait behind "Show all"

# kind -> (tone of the stylesheet, icon)
_LOOK: dict[AlertKind, tuple[str, str]] = {
    AlertKind.CRASH: ("danger", "error"),
    AlertKind.LOW_DISK: ("danger", "harddisk"),
    AlertKind.BACKUP: ("warning", "warning"),
    AlertKind.UPDATE: ("info", "upgrade"),
}


def _tone_color(tone: str) -> str:
    p = TOKENS.palette
    return {"danger": p.danger_text, "warning": p.warning_text}.get(tone, p.info)


def alert_text(alert: Alert, now: float) -> str:
    """The message, in rich text (the names are escaped)."""
    def bold(text: str) -> str:
        return f"<b>{escape(text)}</b>"

    if alert.kind is AlertKind.UPDATE:
        return escape(_("A new version of MCSC is available"))
    if alert.disk is not None:
        return _("Low disk space: {size} left on {disk}", size=bold(format_size(alert.disk.free)),
                 disk=bold(alert.disk.name))
    names = ", ".join(bold(item.name) for item in alert.items)
    count = len(alert.items)
    first = alert.items[0]
    if alert.kind is AlertKind.CRASH:
        if count > 1:
            return _("{count} servers crashed: {names}", count=count, names=names)
        when = datetime.fromtimestamp(first.since or now)
        today = when.date() == datetime.fromtimestamp(now).date()
        return _("{name} crashed at {time}", name=names,
                 time=when.strftime("%H:%M" if today else "%d/%m %H:%M"))
    if count > 1:
        return _("{count} servers have no recent backup: {names}", count=count, names=names)
    if first.since is None:
        return _("{name} was never backed up", name=names)
    return _("{name}: last backup {days} days ago, used since", name=names,
             days=int((now - first.since) // DAY))


class AlertRow(QFrame):
    action_clicked = Signal(object)  # Alert
    dismissed = Signal(object)  # Alert

    def __init__(self, alert: Alert, now: float, action: str, action_icon: str,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.alert = alert
        tone, icon_name = _LOOK[alert.kind]
        self.setProperty("alert", tone)
        s = TOKENS.spacing
        row = QHBoxLayout(self)
        row.setContentsMargins(s.md, s.xs, s.xs, s.xs)
        row.setSpacing(s.sm)
        art = label()
        art.setPixmap(icon(icon_name, _tone_color(tone)).pixmap(18, 18))
        row.addWidget(art)
        self.text_label = label(alert_text(alert, now), wrap=True)
        self.text_label.setTextFormat(Qt.TextFormat.RichText)
        row.addWidget(self.text_label, 1)
        self.action_button = button(action, action_icon)
        self.action_button.setProperty("compact", "true")
        self.action_button.clicked.connect(lambda: self.action_clicked.emit(self.alert))
        row.addWidget(self.action_button)
        self.dismiss_button = icon_button("close", _("Dismiss"))
        self.dismiss_button.clicked.connect(lambda: self.dismissed.emit(self.alert))
        row.addWidget(self.dismiss_button)
        if not alert.dismissible:  # same width, so the action buttons stay aligned
            policy = self.dismiss_button.sizePolicy()
            policy.setRetainSizeWhenHidden(True)
            self.dismiss_button.setSizePolicy(policy)
            self.dismiss_button.hide()


class AlertBar(QWidget):
    """The alerts one under the other; hidden when there are none.

    ``action`` gives the text and the icon of the button of an alert.
    """

    action_clicked = Signal(object)  # Alert
    dismissed = Signal(object)  # Alert

    def __init__(self, action: Callable[[Alert], tuple[str, str]],
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._action = action
        self._alerts: list[Alert] = []
        self._shown: list[tuple] = []  # what the rows show now
        self._expanded = False
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(TOKENS.spacing.xs + 2)
        self.rows: list[AlertRow] = []
        self.more_button = button("", variant="ghost")
        self.more_button.clicked.connect(self._toggle)
        self._layout.addWidget(self.more_button, 0, Qt.AlignmentFlag.AlignLeft)
        self.hide()

    @property
    def alerts(self) -> list[Alert]:
        return list(self._alerts)

    def set_alerts(self, alerts: list[Alert], now: float) -> None:
        self._alerts = list(alerts)
        visible = self._alerts if self._expanded else self._alerts[:MAX_SHOWN]
        shown = [(alert, alert_text(alert, now), self._action(alert)) for alert in visible]
        if shown != self._shown:  # else keep the rows: one may have the focus
            self._shown = shown
            self._rebuild(now)
        hidden = len(self._alerts) > MAX_SHOWN
        self.more_button.setText(_("Show less") if self._expanded
                                 else _("Show all ({count})", count=len(self._alerts)))
        self.more_button.setVisible(hidden)
        self.setVisible(bool(self._alerts))

    def _rebuild(self, now: float) -> None:
        for row in self.rows:
            self._layout.removeWidget(row)
            row.hide()
            row.deleteLater()
        self.rows = []
        for index, (alert, _text, (action, action_icon)) in enumerate(self._shown):
            row = AlertRow(alert, now, action, action_icon)
            row.action_clicked.connect(self.action_clicked)
            row.dismissed.connect(self.dismissed)
            self._layout.insertWidget(index, row)
            self.rows.append(row)

    def _toggle(self) -> None:
        self._expanded = not self._expanded
        self.set_alerts(self._alerts, datetime.now().timestamp())
