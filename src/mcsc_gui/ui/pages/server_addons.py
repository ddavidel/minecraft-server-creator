"""Mods (Forge, Fabric) or plugins (Paper) of a server: add, remove, open the folder.

Shown only for the server types that load them. Files can be added with the
file dialog or dragged onto the page; changes need the server stopped and
apply on its next start.
"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import QHBoxLayout, QWidget

from mcsc import Addon, AddonKind, MinecraftServer

from mcsc_gui.core import server_manager as sm
from mcsc_gui.core.os_utils import open_file_explorer
from mcsc_gui.core.translations import translate as _
from mcsc_gui.ui import addon_actions
from mcsc_gui.ui.navigator import ADDONS
from mcsc_gui.ui.pages.server_base import ServerPage
from mcsc_gui.ui.server_events import ServerEvents
from mcsc_gui.ui.theme.tokens import TOKENS
from mcsc_gui.ui.widgets.addon_list import AddonTable
from mcsc_gui.ui.widgets.common import button, label


def _dropped_files(event: QDragEnterEvent | QDropEvent) -> list[str]:
    """Local files carried by a drag (pymcsc rejects the ones that aren't ``.jar``)."""
    mime = event.mimeData()
    if not mime.hasUrls():
        return []
    return [url.toLocalFile() for url in mime.urls() if url.isLocalFile()]


class ServerAddonsPage(ServerPage):
    section = ADDONS

    def __init__(self, server: MinecraftServer, events: ServerEvents,
                 parent: QWidget | None = None, *,
                 addons: Callable[[MinecraftServer], list[Addon]] = sm.list_addons,
                 pick_files: Callable[[QWidget, MinecraftServer], list[str]] = (
                     addon_actions.pick_jars)) -> None:
        super().__init__(server, events, parent)
        self._load_addons = addons
        self._pick_files = pick_files
        s = TOKENS.spacing
        plugins = sm.addon_kind(server) is AddonKind.PLUGIN

        toolbar = QHBoxLayout()
        toolbar.setSpacing(s.sm)
        self.add_button = button(addon_actions.add_label(server), "add", variant="primary")
        self.add_button.clicked.connect(self.choose_files)
        toolbar.addWidget(self.add_button)
        self.folder_button = button(
            _("Open plugins folder") if plugins else _("Open mods folder"), "folder")
        self.folder_button.clicked.connect(
            lambda: open_file_explorer(sm.addons_folder(self.server)))
        toolbar.addWidget(self.folder_button)
        self.reload_button = button(_("Refresh"), "refresh")
        self.reload_button.clicked.connect(self.reload)
        toolbar.addWidget(self.reload_button)
        toolbar.addStretch(1)
        self.body.addLayout(toolbar)

        self.table = AddonTable(sm.addon_kind(server))
        self.table.remove_requested.connect(
            lambda addon: addon_actions.confirm_remove(self, self.server, addon))
        self.body.addWidget(self.table, 1)
        note = (_("Changes apply the next time the server starts. Removing a plugin keeps "
                  "its configuration and data folder.") if plugins
                else _("Changes apply the next time the server starts. Mods must match the "
                       "server's Minecraft version and loader."))
        self.body.addWidget(label(note + " " + _("Stop the server to add or remove files."),
                                  "muted", wrap=True))

        self.setAcceptDrops(True)
        self.reload()

    def page_title(self) -> str:
        return f"{self.server.name} · {sm.addons_title(self.server)}"

    # ------------------------------------------------------------- actions

    def reload(self) -> None:
        """Re-read the files of the mods/plugins folder."""
        self.table.set_addons(self._load_addons(self.server))
        self.refresh()

    def refresh(self) -> None:
        super().refresh()
        reason = sm.addons_block_reason(self.server)
        self.add_button.setEnabled(reason is None)
        self.add_button.setToolTip(reason or "")
        self.table.set_actions_enabled(reason is None, reason)

    def choose_files(self) -> None:
        paths = self._pick_files(self, self.server)
        self.add_files(paths)

    def add_files(self, paths: list[str]) -> None:
        if not paths or not sm.can_manage_addons(self.server):
            return
        addon_actions.add(self, self.server, paths, disable=[self.add_button])

    def on_addons_changed(self) -> None:
        self.reload()

    # --------------------------------------------------------- drag & drop

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802 - Qt API
        if _dropped_files(event) and sm.can_manage_addons(self.server):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:  # noqa: N802 - Qt API
        if _dropped_files(event) and sm.can_manage_addons(self.server):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802 - Qt API
        paths = _dropped_files(event)
        if not paths:
            event.ignore()
            return
        event.acceptProposedAction()
        self.add_files(paths)
