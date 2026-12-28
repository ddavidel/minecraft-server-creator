"""Mods/plugins installed on a server: the table of the mods/plugins page."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QHBoxLayout, QScrollArea, QSizePolicy, QVBoxLayout, QWidget

from mcsc import Addon, AddonKind

from mcsc_gui.core.addon_catalog import AddonUpdate, UpdateState
from mcsc_gui.core.translations import translate as _
from mcsc_gui.ui.theme.tokens import TOKENS
from mcsc_gui.ui.widgets.backup_list import format_size
from mcsc_gui.ui.widgets.card import Card
from mcsc_gui.ui.widgets.common import button, icon_button, label, separator
from mcsc_gui.ui.widgets.empty_state import EmptyState

# Column widths of the table (the name column takes the rest)
# "update" takes the place of "modified" after a check for updates
COLUMN_WIDTHS = {"version": 150, "size": 100, "modified": 150, "update": 190, "actions": 60}

UPDATE_LABELS = {
    UpdateState.CURRENT: "Up to date",
    UpdateState.NO_COMPATIBLE: "No compatible version",
    UpdateState.UNKNOWN: "Not on Modrinth",
}


def format_modified(addon: Addon) -> str:
    """Local date and time the file was last changed."""
    return addon.modified.astimezone().strftime("%Y-%m-%d %H:%M")


def display_name(addon: Addon) -> str:
    """The mod/plugin name from its metadata, else the file name."""
    return addon.name or addon.filename


def _cell(widget: QWidget, key: str) -> QWidget:
    widget.setFixedWidth(COLUMN_WIDTHS[key])
    return widget


class AddonRow(QWidget):
    remove_requested = Signal(object)  # Addon
    update_requested = Signal(object)  # AddonUpdate
    page_requested = Signal(str)  # Modrinth project id

    def __init__(self, addon: Addon, kind: AddonKind, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.addon = addon
        self.update_info: AddonUpdate | None = None
        layout = QHBoxLayout(self)
        layout.setContentsMargins(TOKENS.spacing.md, TOKENS.spacing.xs, TOKENS.spacing.md,
                                  TOKENS.spacing.xs)
        layout.setSpacing(TOKENS.spacing.md)

        names = QWidget()
        names.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        names_layout = QVBoxLayout(names)
        names_layout.setContentsMargins(0, 0, 0, 0)
        names_layout.setSpacing(0)
        self.name_label = label(display_name(addon))
        self.name_label.setTextFormat(Qt.TextFormat.PlainText)
        names_layout.addWidget(self.name_label)
        # The file name too, when the metadata gives a different name
        self.file_label = label(addon.filename, "caption")
        self.file_label.setTextFormat(Qt.TextFormat.PlainText)
        self.file_label.setVisible(display_name(addon) != addon.filename)
        names_layout.addWidget(self.file_label)
        layout.addWidget(names, 1)

        versions = QWidget()
        versions_layout = QVBoxLayout(versions)
        versions_layout.setContentsMargins(0, 0, 0, 0)
        versions_layout.setSpacing(0)
        self.version_label = label(addon.version or "—", "mono")
        self.version_label.setTextFormat(Qt.TextFormat.PlainText)
        versions_layout.addWidget(self.version_label)
        self.new_version_label = label("", "mono")
        self.new_version_label.setTextFormat(Qt.TextFormat.PlainText)
        self.new_version_label.setStyleSheet(f"color: {TOKENS.palette.accent};")
        self.new_version_label.hide()
        versions_layout.addWidget(self.new_version_label)
        layout.addWidget(_cell(versions, "version"))
        self.size_label = _cell(label(format_size(addon.size), "mono"), "size")
        layout.addWidget(self.size_label)
        self.modified_label = _cell(label(format_modified(addon), "mono"), "modified")
        layout.addWidget(self.modified_label)

        self.update_cell = QWidget()
        update_layout = QHBoxLayout(self.update_cell)
        update_layout.setContentsMargins(0, 0, 0, 0)
        self.update_label = label("", "caption", wrap=True)
        update_layout.addWidget(self.update_label, 1)
        self.update_button = button(_("Update"), "upgrade", variant="primary")
        self.update_button.setProperty("compact", "true")
        self.update_button.clicked.connect(lambda: self.update_requested.emit(self.update_info))
        update_layout.addWidget(self.update_button)
        self.page_button = button(_("Update by hand"), "open_in_new", tooltip=_(
            "MCSC can't tell which file replaces this one: open its page on Modrinth"))
        self.page_button.setProperty("compact", "true")
        self.page_button.clicked.connect(
            lambda: self.page_requested.emit(self.update_info.latest.project_id))
        update_layout.addWidget(self.page_button)
        update_layout.addStretch()
        layout.addWidget(_cell(self.update_cell, "update"))
        self.update_cell.hide()

        actions = QWidget()
        actions_layout = QHBoxLayout(actions)
        actions_layout.setContentsMargins(0, 0, 0, 0)
        actions_layout.addStretch(1)
        self.remove_tooltip = _("Remove plugin") if kind is AddonKind.PLUGIN else _("Remove mod")
        self.remove_button = icon_button("delete", self.remove_tooltip,
                                         color=TOKENS.palette.danger)
        self.remove_button.clicked.connect(lambda: self.remove_requested.emit(self.addon))
        actions_layout.addWidget(self.remove_button)
        layout.addWidget(_cell(actions, "actions"))
        self.setToolTip(addon.filename)

    def set_update(self, info: AddonUpdate | None, checked: bool) -> None:
        """Outcome of the check for updates. ``checked``: some row of the table has one."""
        self.update_info = info
        state = info.state if info is not None else None
        self.modified_label.setVisible(not checked)
        self.update_cell.setVisible(checked)
        self.update_label.setText(_(UPDATE_LABELS[state]) if state in UPDATE_LABELS else "")
        self.update_label.setVisible(state in UPDATE_LABELS)
        self.update_button.setVisible(state is UpdateState.AVAILABLE)
        self.page_button.setVisible(state is UpdateState.MANUAL)
        newer = state in (UpdateState.AVAILABLE, UpdateState.MANUAL)
        self.new_version_label.setVisible(newer)
        if newer:
            self.new_version_label.setText(f"→ {info.latest.number}")
            self.new_version_label.setToolTip(info.latest.number)


class AddonTable(Card):
    """The ``.jar`` files of the mods/plugins folder, by file name, with Remove and Update."""

    remove_requested = Signal(object)  # Addon
    update_requested = Signal(object)  # AddonUpdate
    page_requested = Signal(str)  # Modrinth project id

    def __init__(self, kind: AddonKind, parent: QWidget | None = None) -> None:
        super().__init__(parent, padding=0)
        self.kind = kind
        self.layout_.setSpacing(0)
        self.rows: list[AddonRow] = []
        self._enabled = True
        self._reason: str | None = None

        # Column titles: hidden with the rows when nothing is installed
        self.header = QWidget()
        self.header.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        header_layout = QVBoxLayout(self.header)
        header_layout.setContentsMargins(0, 0, 0, 0)
        header_layout.setSpacing(0)
        head = QHBoxLayout()
        head.setContentsMargins(TOKENS.spacing.md, TOKENS.spacing.md, TOKENS.spacing.md,
                                TOKENS.spacing.sm)
        head.setSpacing(TOKENS.spacing.md)
        name = label(_("NAME"), "overline")
        name.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        head.addWidget(name, 1)
        self._titles: dict[str, QWidget] = {}
        for key, text in (("version", _("VERSION")), ("size", _("SIZE")),
                          ("modified", _("MODIFIED")), ("update", _("UPDATES")),
                          ("actions", "")):
            self._titles[key] = _cell(label(text, "overline"), key)
            head.addWidget(self._titles[key])
        self._titles["update"].hide()
        header_layout.addLayout(head)
        header_layout.addWidget(separator())
        self.layout_.addWidget(self.header)

        self._rows_widget = QWidget()
        self._rows_layout = QVBoxLayout(self._rows_widget)
        self._rows_layout.setContentsMargins(0, TOKENS.spacing.xs, 0, TOKENS.spacing.xs)
        self._rows_layout.setSpacing(TOKENS.spacing.xs)
        self._rows_layout.addStretch(1)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setWidget(self._rows_widget)
        self.layout_.addWidget(self.scroll, 1)

        if kind is AddonKind.PLUGIN:
            title = _("No plugins installed")
            text = _("Add the .jar files of the plugins with \"Add plugins\", "
                     "or drag them here.")
        else:
            title = _("No mods installed")
            text = _("Add the .jar files of the mods with \"Add mods\", or drag them here.")
        self.empty_state = EmptyState("puzzle-outline", title, text)
        self.layout_.addWidget(self.empty_state, 1)
        self.set_addons([])

    @property
    def addons(self) -> list[Addon]:
        return [row.addon for row in self.rows]

    def set_addons(self, addons: list[Addon]) -> None:
        for row in self.rows:
            self._rows_layout.removeWidget(row)
            row.deleteLater()
        self.rows = []
        for index, addon in enumerate(addons):
            row = AddonRow(addon, self.kind)
            row.remove_requested.connect(self.remove_requested)
            row.update_requested.connect(self.update_requested)
            row.page_requested.connect(self.page_requested)
            self._rows_layout.insertWidget(index, row)
            self.rows.append(row)
        self.empty_state.setVisible(not self.rows)
        self.header.setVisible(bool(self.rows))
        self.scroll.setVisible(bool(self.rows))
        self._apply_enabled()

    def set_updates(self, updates: dict[str, AddonUpdate]) -> None:
        """Show the outcome of a check for updates, by file name (``{}`` = never checked)."""
        self._titles["modified"].setVisible(not updates)
        self._titles["update"].setVisible(bool(updates))
        for row in self.rows:
            row.set_update(updates.get(row.addon.filename), bool(updates))

    def set_actions_enabled(self, enabled: bool, reason: str | None = None) -> None:
        """Enable Remove and Update (``reason`` is its tooltip when disabled)."""
        self._enabled = enabled
        self._reason = reason
        self._apply_enabled()

    def _apply_enabled(self) -> None:
        for row in self.rows:
            row.remove_button.setEnabled(self._enabled)
            row.remove_button.setToolTip(
                self._reason if not self._enabled and self._reason else row.remove_tooltip)
            row.update_button.setEnabled(self._enabled)
            row.update_button.setToolTip("" if self._enabled else self._reason or "")
