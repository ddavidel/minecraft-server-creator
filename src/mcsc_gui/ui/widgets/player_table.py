"""Lists of players with actions (Players section): online, whitelist, operators, bans."""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QGridLayout, QHBoxLayout, QLineEdit, QPushButton, QSizePolicy, \
    QVBoxLayout, QWidget

from mcsc_gui.core.translations import translate as _
from mcsc_gui.ui.theme.icons import icon
from mcsc_gui.ui.theme.tokens import TOKENS
from mcsc_gui.ui.widgets.card import Card
from mcsc_gui.ui.widgets.common import button, icon_button, label, set_prop


@dataclass(frozen=True)
class RowAction:
    """A button of a row: ``key`` is emitted with the player's name when clicked."""

    key: str
    icon: str
    tooltip: str
    danger: bool = False


@dataclass(frozen=True)
class RowSpec:
    name: str
    detail: str = ""  # muted text under the name
    badge: str = ""  # short tag next to the name ("Op")
    actions: tuple[RowAction, ...] = ()
    extra: QWidget | None = None  # e.g. the level of an operator


class PlayerRow(QWidget):
    action_requested = Signal(str, str)  # action key, player name

    def __init__(self, spec: RowSpec, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.spec = spec
        s = TOKENS.spacing
        row = QHBoxLayout(self)
        row.setContentsMargins(0, s.xs, 0, s.xs)
        row.setSpacing(s.sm)

        # The icon shares the grid row of the name: aligned with it, not with the detail
        text = QGridLayout()
        text.setContentsMargins(0, 0, 0, 0)
        text.setHorizontalSpacing(s.sm)
        text.setVerticalSpacing(0)
        text.setColumnStretch(1, 1)
        self.picture = label()
        self.picture.setPixmap(icon("player", TOKENS.palette.text_muted).pixmap(16, 16))
        text.addWidget(self.picture, 0, 0, Qt.AlignmentFlag.AlignVCenter)
        name_row = QHBoxLayout()
        name_row.setSpacing(s.sm)
        self.name_label = label(spec.name)
        self.name_label.setTextFormat(Qt.TextFormat.PlainText)
        self.name_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        name_row.addWidget(self.name_label)
        self.badge_label = label(spec.badge, "overline")
        self.badge_label.setStyleSheet(f"color: {TOKENS.palette.accent};")
        self.badge_label.setVisible(bool(spec.badge))
        name_row.addWidget(self.badge_label)
        name_row.addStretch(1)
        text.addLayout(name_row, 0, 1)
        self.detail_label = label(spec.detail, "caption", wrap=True)
        self.detail_label.setTextFormat(Qt.TextFormat.PlainText)
        self.detail_label.setVisible(bool(spec.detail))
        text.addWidget(self.detail_label, 1, 1)
        holder = QWidget()
        holder.setLayout(text)
        holder.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        row.addWidget(holder, 1)

        if spec.extra is not None:
            row.addWidget(spec.extra, 0, Qt.AlignmentFlag.AlignVCenter)
        self.buttons: dict[str, QPushButton] = {}
        for action in spec.actions:
            btn = icon_button(action.icon, action.tooltip,
                              color=TOKENS.palette.danger if action.danger else None)
            btn.clicked.connect(lambda _c=False, key=action.key:
                                self.action_requested.emit(key, self.spec.name))
            row.addWidget(btn, 0, Qt.AlignmentFlag.AlignVCenter)
            self.buttons[action.key] = btn

    def set_actions_enabled(self, enabled: bool) -> None:
        for btn in self.buttons.values():
            btn.setEnabled(enabled)
        if self.spec.extra is not None:
            self.spec.extra.setEnabled(enabled)


class PlayerListCard(Card):
    """Title, optional header widgets, the rows, an optional "add" form and notes."""

    action_requested = Signal(str, str)  # action key, player name
    add_requested = Signal(str)  # player name

    def __init__(self, title: str, empty_text: str, *, add_text: str | None = None,
                 add_icon: str = "account-plus-outline", add_variant: str = "secondary",
                 parent: QWidget | None = None) -> None:
        super().__init__(parent, padding=TOKENS.spacing.md)
        s = TOKENS.spacing
        self.layout_.setSpacing(s.sm)
        self._title = title
        self._empty_text = empty_text
        self.rows: list[PlayerRow] = []
        self._enabled = True

        self.header = QHBoxLayout()
        self.header.setSpacing(s.sm)
        self.title_label = label(title, "overline")
        self.header.addWidget(self.title_label, 1)
        self.layout_.addLayout(self.header)

        self.warning_label = label("", "error", wrap=True)
        self.warning_label.hide()
        self.layout_.addWidget(self.warning_label)

        self._rows_layout = QVBoxLayout()
        self._rows_layout.setSpacing(0)
        self.layout_.addLayout(self._rows_layout)
        self.empty_label = label(empty_text, "muted", wrap=True)
        self.layout_.addWidget(self.empty_label)
        self.note_label = label("", "caption", wrap=True)
        self.note_label.hide()
        self.layout_.addWidget(self.note_label)

        self.name_edit: QLineEdit | None = None
        self.add_button: QPushButton | None = None
        self.error_label = label("", "error", wrap=True)
        self.error_label.setTextFormat(Qt.TextFormat.PlainText)
        self.error_label.hide()
        if add_text is not None:
            form = QHBoxLayout()
            form.setSpacing(s.sm)
            self.name_edit = QLineEdit()
            self.name_edit.setPlaceholderText(_("Player name"))
            self.name_edit.setAccessibleName(_("Player name"))
            self.name_edit.setMaxLength(16)
            self.name_edit.returnPressed.connect(self._submit)
            self.name_edit.textChanged.connect(lambda _t: self.set_error(None))
            form.addWidget(self.name_edit, 1)
            self.add_button = button(add_text, add_icon, variant=add_variant)
            self.add_button.clicked.connect(self._submit)
            form.addWidget(self.add_button)
            self.layout_.addLayout(form)
        self.layout_.addWidget(self.error_label)
        self.layout_.addStretch(1)

    @property
    def names(self) -> list[str]:
        return [row.spec.name for row in self.rows]

    def row(self, name: str) -> PlayerRow | None:
        return next((r for r in self.rows if r.spec.name == name), None)

    def set_rows(self, specs: list[RowSpec], *, count: str | None = None) -> None:
        for row in self.rows:
            self._rows_layout.removeWidget(row)
            row.deleteLater()
        self.rows = []
        for spec in specs:
            row = PlayerRow(spec)
            row.action_requested.connect(self.action_requested)
            row.set_actions_enabled(self._enabled)
            self._rows_layout.addWidget(row)
            self.rows.append(row)
        self.empty_label.setVisible(not self.rows)
        if count is None:
            count = str(len(self.rows)) if self.rows else None
        self.title_label.setText(f"{self._title} ({count})" if count else self._title)

    def set_empty_text(self, text: str) -> None:
        self.empty_label.setText(text)

    def set_note(self, text: str | None) -> None:
        self.note_label.setText(text or "")
        self.note_label.setVisible(bool(text))

    def set_warning(self, text: str | None) -> None:
        self.warning_label.setText(text or "")
        self.warning_label.setVisible(bool(text))

    def set_error(self, message: str | None) -> None:
        self.error_label.setText(message or "")
        self.error_label.setVisible(bool(message))
        if self.name_edit is not None:
            set_prop(self.name_edit, "invalid", "true" if message else "false")

    def set_editable(self, enabled: bool, reason: str | None = None) -> None:
        """Enable the row actions and the form (``reason``: tooltip when disabled)."""
        self._enabled = enabled
        for row in self.rows:
            row.set_actions_enabled(enabled)
        for widget in (self.name_edit, self.add_button):
            if widget is not None:
                widget.setEnabled(enabled)
                widget.setToolTip("" if enabled else reason or "")

    def clear_input(self) -> None:
        if self.name_edit is not None:
            self.name_edit.clear()
        self.set_error(None)

    def _submit(self) -> None:
        if self.name_edit is None or not self._enabled:
            return
        self.add_requested.emit(self.name_edit.text().strip())
