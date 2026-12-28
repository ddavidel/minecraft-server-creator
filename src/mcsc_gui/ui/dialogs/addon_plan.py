"""Summary to confirm before files are installed or updated from Modrinth."""

from __future__ import annotations

from collections.abc import Iterable

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QScrollArea, QVBoxLayout, QWidget

from mcsc import AddonKind, MinecraftServer

from mcsc_gui.core import server_manager as sm
from mcsc_gui.core.addon_catalog import InstallPlan, PlanItem, UpdatePlan
from mcsc_gui.core.modrinth import Channel
from mcsc_gui.core.translations import translate as _
from mcsc_gui.ui.theme.tokens import TOKENS
from mcsc_gui.ui.widgets.backup_list import format_size
from mcsc_gui.ui.widgets.card import Card
from mcsc_gui.ui.widgets.common import button, label
from mcsc_gui.ui.widgets.overlay_dialog import OverlayDialog

PANEL_WIDTH = 580
MAX_LIST_HEIGHT = 240


def _plain(text: str, role: str | None = None, *, wrap: bool = False) -> QWidget:
    """A label for texts that come from Modrinth: never rich text."""
    widget = label(text, role, wrap=wrap)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    return widget


def install_warnings(plans: Iterable[InstallPlan]) -> list[str]:
    """What the user should know before confirming (translated)."""
    warnings: dict[str, None] = {}  # ordered, without repetitions
    for plan in plans:
        for first, second in plan.conflicts:
            warnings[_("'{first}' declares it is not compatible with '{second}'.",
                       first=first, second=second)] = None
        for name in plan.external:
            warnings[_("It also needs '{file}', which is not on Modrinth: add it yourself.",
                       file=name)] = None
        for item in plan.unstable:
            warnings[_("'{name}' only has a {channel} version: it may be unstable.",
                       name=item.title, channel=item.version.channel.value)] = None
        for item in plan.undeclared:
            warnings[_("'{name}' doesn't declare support for this server's version: "
                       "it may not work.", name=item.title)] = None
    return list(warnings)


class _PlanDialog(OverlayDialog):
    """A list of files, warnings, Cancel and a confirm button. ``accepted`` = go on."""

    def __init__(self, parent: QWidget, title: str, intro: str, *, confirm: str,
                 icon: str) -> None:
        super().__init__(parent, title, width=PANEL_WIDTH)
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        self.title_label.setWordWrap(True)
        self.body.addWidget(label(intro, "muted", wrap=True))
        self._content = QWidget()
        self._rows = QVBoxLayout(self._content)
        self._rows.setContentsMargins(TOKENS.spacing.md, TOKENS.spacing.sm, TOKENS.spacing.md,
                                      TOKENS.spacing.sm)
        self._rows.setSpacing(TOKENS.spacing.sm)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setWidget(self._content)
        card = Card(padding=0)
        card.layout_.addWidget(self.scroll)
        self.body.addWidget(card)
        self.cancel_button = self.add_button(button(_("Cancel"), "close"))
        self.cancel_button.clicked.connect(self.reject)
        self.confirm_button = self.add_button(button(confirm, icon, variant="primary"))
        self.confirm_button.clicked.connect(self.accept)
        self.lines: list[str] = []
        self.warnings: list[str] = []

    def _add_row(self, name: str, version: str, item: PlanItem, note: str = "") -> None:
        row = QHBoxLayout()
        row.setSpacing(TOKENS.spacing.md)
        names = QVBoxLayout()
        names.setSpacing(0)
        names.addWidget(_plain(name, wrap=True))
        if note:
            names.addWidget(label(note, "caption"))
        row.addLayout(names, 1)
        text = _plain(version, "mono", wrap=True)
        text.setFixedWidth(210)
        text.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(text)
        size = label(format_size(item.file.size), "mono")
        size.setFixedWidth(70)
        size.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(size)
        self._rows.addLayout(row)
        self.lines.append(f"{name} {version}")

    def _set_warnings(self, warnings: list[str]) -> None:
        """Last step of the constructor: the warnings and the height of the list."""
        self._rows.addStretch(1)
        width = PANEL_WIDTH - 2 * TOKENS.spacing.xl - 2 * TOKENS.borders.width
        needed = (self._rows.heightForWidth(width) if self._rows.hasHeightForWidth()
                  else self._content.sizeHint().height())
        self.scroll.setFixedHeight(min(needed + TOKENS.spacing.xs, MAX_LIST_HEIGHT))
        self.warnings = warnings
        for text in warnings:
            self.body.addWidget(_plain(text, "warning", wrap=True))


class InstallAddonDialog(_PlanDialog):
    """Asks to confirm installing a project with what it needs."""

    def __init__(self, parent: QWidget, plan: InstallPlan) -> None:
        super().__init__(
            parent, _("Install '{name}'?", name=plan.items[0].title),
            _("These files will be added, including the ones it needs to work:")
            if len(plan.items) > 1 else _("This file will be added:"),
            confirm=_("Install"), icon="download")
        self.plan = plan
        for item in plan.items:
            number = item.version.number
            if item.version.channel is not Channel.RELEASE:
                number += f" ({item.version.channel.value})"
            self._add_row(item.title, number, item, _("Required") if item.dependency else "")
        self._set_warnings(install_warnings([plan]))


class UpdateAddonsDialog(_PlanDialog):
    """Asks to confirm replacing installed files with their new versions."""

    def __init__(self, parent: QWidget, server: MinecraftServer, plan: UpdatePlan) -> None:
        plugins = sm.addon_kind(server) is AddonKind.PLUGIN
        count = len(plan.steps)
        if count == 1:
            title = _("Update '{name}'?", name=plan.steps[0].plan.items[0].title)
        else:
            title = (_("Update {count} plugins?", count=count) if plugins
                     else _("Update {count} mods?", count=count))
        super().__init__(
            parent, title,
            _("The files are replaced. Configuration and data are kept."),
            confirm=_("Update"), icon="upgrade")
        self.plan = plan
        shown: set[str] = set()
        for step in plan.steps:
            main, *others = step.plan.items
            self._add_row(main.title, f"{step.installed.number} → {main.version.number}", main)
            for item in others:
                if item.version.id not in shown:
                    shown.add(item.version.id)
                    self._add_row(item.title, item.version.number, item, _("New, required"))
        warnings = install_warnings(
            [InstallPlan([], s.plan.conflicts, s.plan.external) for s in plan.steps])
        warnings += [_("'{file}' can't be updated: {error}", file=name,
                       error=sm.error_message(error)) for name, error in plan.blocked]
        warnings.append(_("Consider making a backup of the server first."))
        self._set_warnings(warnings)
