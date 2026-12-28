"""Mods (Forge, Fabric) or plugins (Paper) of a server: add, remove, search and update.

Shown only for the server types that load them. Files can be added with the
file dialog, dragged onto the page or installed from Modrinth; changes need the
server stopped and apply on its next start. Modrinth is contacted only when the
user searches or checks for updates.
"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import QHBoxLayout, QWidget

from mcsc import Addon, AddonKind, MinecraftServer

from mcsc_gui.core import addon_catalog
from mcsc_gui.core import server_manager as sm
from mcsc_gui.core.addon_catalog import AddonUpdate, UpdateState
from mcsc_gui.core.os_utils import open_file_explorer
from mcsc_gui.core.translations import translate as _
from mcsc_gui.ui import addon_actions, tasks
from mcsc_gui.ui.dialogs.addon_search import AddonSearchDialog
from mcsc_gui.ui.navigator import ADDONS
from mcsc_gui.ui.pages.server_base import ServerPage
from mcsc_gui.ui.server_events import ServerEvents
from mcsc_gui.ui.theme.tokens import TOKENS
from mcsc_gui.ui.widgets.addon_list import AddonTable
from mcsc_gui.ui.widgets.common import button, icon_button, label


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
        self._updates: dict[str, AddonUpdate] = {}  # by file name
        self._checked_version = server.version
        self._updating = False
        s = TOKENS.spacing
        plugins = sm.addon_kind(server) is AddonKind.PLUGIN

        toolbar = QHBoxLayout()
        toolbar.setSpacing(s.sm)
        self.search_button = button(_("Search on Modrinth"), "search", variant="primary")
        self.search_button.clicked.connect(self.open_search)
        toolbar.addWidget(self.search_button)
        self.add_button = button(addon_actions.add_label(server), "add")
        self.add_button.clicked.connect(self.choose_files)
        toolbar.addWidget(self.add_button)
        self.check_button = button(_("Check for updates"), "sync")
        self.check_button.clicked.connect(self.check_updates)
        toolbar.addWidget(self.check_button)
        toolbar.addStretch(1)
        self.folder_button = icon_button(
            "folder", _("Open plugins folder") if plugins else _("Open mods folder"))
        self.folder_button.clicked.connect(
            lambda: open_file_explorer(sm.addons_folder(self.server)))
        toolbar.addWidget(self.folder_button)
        self.reload_button = icon_button("refresh", _("Reload the list"))
        self.reload_button.clicked.connect(self.reload)
        toolbar.addWidget(self.reload_button)
        self.body.addLayout(toolbar)

        # Shown when a check finds updates
        self.updates_bar = QWidget()
        updates_row = QHBoxLayout(self.updates_bar)
        updates_row.setContentsMargins(0, 0, 0, 0)
        updates_row.setSpacing(s.md)
        self.updates_label = label("", "title")
        updates_row.addWidget(self.updates_label)
        self.update_all_button = button(_("Update all"), "upgrade", variant="primary")
        self.update_all_button.clicked.connect(self.update_all)
        updates_row.addWidget(self.update_all_button)
        updates_row.addStretch(1)
        self.updates_bar.hide()
        self.body.addWidget(self.updates_bar)

        self.table = AddonTable(sm.addon_kind(server))
        self.table.remove_requested.connect(
            lambda addon: addon_actions.confirm_remove(self, self.server, addon))
        self.table.update_requested.connect(lambda update: self.update_addons([update]))
        self.table.page_requested.connect(addon_actions.open_project)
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
        addons = self._load_addons(self.server)
        self.table.set_addons(addons)
        # What a check found is still true for the files that didn't change
        self._updates = {a.filename: self._updates[a.filename] for a in addons
                         if a.filename in self._updates
                         and self._updates[a.filename].addon == a}
        self._show_updates()
        self.refresh()

    def refresh(self) -> None:
        super().refresh()
        reason = sm.addons_block_reason(self.server)
        self.add_button.setEnabled(reason is None)
        self.add_button.setToolTip(reason or "")
        if self._checked_version != self.server.version:  # the server was updated meanwhile
            self._checked_version = self.server.version
            self._updates = {}
            self._show_updates()
        enabled = reason is None and not self._updating
        self.table.set_actions_enabled(enabled, reason)
        self.update_all_button.setEnabled(enabled)
        self.update_all_button.setToolTip(reason or "")

    def choose_files(self) -> None:
        paths = self._pick_files(self, self.server)
        self.add_files(paths)

    def add_files(self, paths: list[str]) -> None:
        if not paths or not sm.can_manage_addons(self.server):
            return
        addon_actions.add(self, self.server, paths, disable=[self.add_button])

    # ------------------------------------------------------------ Modrinth

    def open_search(self) -> None:
        AddonSearchDialog(self, self.server, self._events).open()

    def check_updates(self) -> None:
        version = self.server.version

        def checked(updates: list[AddonUpdate]) -> None:
            if version != self.server.version:
                return
            self._checked_version = version
            self._updates = {update.addon.filename: update for update in updates}
            self.reload()
            if not self._available() and tasks.toasts() is not None:
                tasks.toasts().info(_("No updates found"))

        tasks.run_blocking(addon_catalog.check_updates, self.server,
                           progress=_("Checking for updates…"), disable=[self.check_button],
                           on_success=checked)

    def _available(self) -> list[AddonUpdate]:
        return [u for u in self._updates.values() if u.state is UpdateState.AVAILABLE]

    def _show_updates(self) -> None:
        self.table.set_updates(self._updates)
        count = len(self._available())
        self.updates_label.setText(_("1 update available") if count == 1
                                   else _("{count} updates available", count=count))
        self.updates_bar.setVisible(count > 0)

    def update_all(self) -> None:
        self.update_addons(self._available())

    def update_addons(self, updates: list[AddonUpdate]) -> None:
        if self._updating or not updates or not sm.can_manage_addons(self.server):
            return

        def done() -> None:
            self._updating = False
            self.refresh()

        self._updating = True
        self.refresh()
        addon_actions.update(self, self.server, updates, on_done=done)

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
