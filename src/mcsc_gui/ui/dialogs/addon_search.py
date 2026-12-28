"""Search mods/plugins on Modrinth and install them on a server."""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QHBoxLayout,
    QLineEdit,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from mcsc import AddonKind, MinecraftServer
from mcsc.versions import minecraft_version

from mcsc_gui.core import addon_catalog
from mcsc_gui.core import server_manager as sm
from mcsc_gui.core.modrinth import Project, SearchPage
from mcsc_gui.core.translations import translate as _
from mcsc_gui.ui import addon_actions
from mcsc_gui.ui.server_events import ServerEvents
from mcsc_gui.ui.tasks import run_blocking
from mcsc_gui.ui.theme.tokens import TOKENS
from mcsc_gui.ui.widgets.common import button, icon_button, label, separator
from mcsc_gui.ui.widgets.overlay_dialog import OverlayDialog
from mcsc_gui.ui.widgets.spinner import Spinner

PANEL_WIDTH = 780
SEARCH_DELAY_MS = 300  # after the last key


def format_downloads(count: int) -> str:
    """ "950", "12.3K", "4.7M"."""
    for limit, suffix in ((1_000_000, "M"), (1_000, "K")):
        if count >= limit:
            return f"{count / limit:.1f}".removesuffix(".0") + suffix
    return str(count)


class ResultRow(QWidget):
    """A project: name, author, downloads, description and Install."""

    install_requested = Signal(object)  # Project

    def __init__(self, project: Project, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.project = project
        s = TOKENS.spacing
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(s.sm)
        row = QHBoxLayout()
        row.setContentsMargins(s.sm, s.sm, s.md, 0)
        row.setSpacing(s.md)
        texts = QVBoxLayout()
        texts.setSpacing(2)
        for text, role in (
                (project.title, "title"),
                (_("by {author} · {count} downloads", author=project.author,
                   count=format_downloads(project.downloads)), "caption"),
                (project.description, None)):
            line = label(text, role, wrap=True)
            line.setTextFormat(Qt.TextFormat.PlainText)  # written by the authors
            line.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            texts.addWidget(line)
        row.addLayout(texts, 1)
        self.page_button = icon_button("open_in_new", _("Open on Modrinth"),
                                       color=TOKENS.palette.text_muted)
        self.page_button.clicked.connect(lambda: addon_actions.open_project(project.id))
        row.addWidget(self.page_button)
        self.installed_label = label(_("Installed"), "muted")
        self.installed_label.hide()
        row.addWidget(self.installed_label)
        self.install_button = button(_("Install"), "download", variant="primary")
        self.install_button.setProperty("compact", "true")
        self.install_button.clicked.connect(lambda: self.install_requested.emit(project))
        row.addWidget(self.install_button)
        outer.addLayout(row)
        outer.addWidget(separator())

    def set_state(self, installed: bool, reason: str | None) -> None:
        """``reason``: why it can't be installed now (tooltip), ``None`` if it can."""
        self.installed_label.setVisible(installed)
        self.install_button.setVisible(not installed)
        self.install_button.setEnabled(reason is None)
        self.install_button.setToolTip(reason or "")


class AddonSearchDialog(OverlayDialog):
    """Works with the server running too, but then nothing can be installed."""

    def __init__(self, parent: QWidget, server: MinecraftServer, events: ServerEvents) -> None:
        super().__init__(parent, _("Search on Modrinth"), width=PANEL_WIDTH)
        self.server = server
        self.rows: list[ResultRow] = []
        self._installed: set[str] = set()
        self._working = False
        self._request = 0  # answers of older searches are ignored
        s = TOKENS.spacing
        plugins = sm.addon_kind(server) is AddonKind.PLUGIN
        version = minecraft_version(server.version or "?")
        params = {"type": server.config.server_type.label, "version": version}
        self.body.addWidget(label(
            _("Plugins compatible with {type} {version}", **params) if plugins
            else _("Mods compatible with {type} {version}", **params), "muted"))

        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText(_("Search a plugin…") if plugins
                                            else _("Search a mod…"))
        self.search_edit.setAccessibleName(self.search_edit.placeholderText())
        self.search_edit.setMaxLength(100)
        self.search_edit.setClearButtonEnabled(True)
        self.body.addWidget(self.search_edit)
        # Many plugins work on versions they don't list; mods are tied to theirs
        self.any_version = QCheckBox(_("Also show plugins that don't declare {version}",
                                       version=version))
        self.any_version.setVisible(plugins)
        self.body.addWidget(self.any_version)
        self.reason_label = label("", "warning", wrap=True)
        self.body.addWidget(self.reason_label)

        content = QWidget()
        self._list = QVBoxLayout(content)
        self._list.setContentsMargins(0, 0, s.sm, 0)
        self._list.setSpacing(0)
        self.more_button = button(_("Load more"), "add", variant="ghost")
        self.more_button.clicked.connect(self.load_more)
        self._list.addWidget(self.more_button, 0, Qt.AlignmentFlag.AlignHCenter)
        self._list.addStretch(1)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setWidget(content)

        status = QWidget()
        status_layout = QVBoxLayout(status)
        status_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        status_layout.setSpacing(s.md)
        self.spinner = Spinner(28)
        status_layout.addWidget(self.spinner, 0, Qt.AlignmentFlag.AlignHCenter)
        self.status_label = label("", "muted", wrap=True)
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.status_label.setFixedWidth(460)
        status_layout.addWidget(self.status_label)
        self.retry_button = button(_("Try again"), "refresh")
        self.retry_button.clicked.connect(self.search)
        status_layout.addWidget(self.retry_button, 0, Qt.AlignmentFlag.AlignHCenter)
        self._status = status

        self.stack = QStackedWidget()
        self.stack.addWidget(self.scroll)
        self.stack.addWidget(status)
        self.stack.setFixedHeight(max(200, min(460, self._host.height() - 330)))
        self.body.addWidget(self.stack)

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(SEARCH_DELAY_MS)
        self._timer.timeout.connect(self.search)
        self.search_edit.textChanged.connect(lambda _text: self._timer.start())
        self.search_edit.returnPressed.connect(self.search)
        self.any_version.toggled.connect(lambda _on: self.search())
        events.state_changed.connect(self._on_server_event)
        events.busy_changed.connect(self._on_server_event)

        self._refresh_actions()
        self.search()
        self._load_installed()

    # ---------------------------------------------------------------- search

    def search(self) -> None:
        """Search again from the first result."""
        self._timer.stop()
        self._show_status("", loading=True)
        self._fetch(0)

    def load_more(self) -> None:
        self.more_button.setEnabled(False)
        self._fetch(len(self.rows))

    def _fetch(self, offset: int) -> None:
        self._request += 1
        request = self._request

        def loaded(page: SearchPage) -> None:
            if request == self._request:
                self._show_page(page, offset)

        def failed(error: Exception) -> None:
            if request != self._request:
                return
            if offset:  # keep the results already shown
                self.more_button.setEnabled(True)
            self._show_status(sm.error_message(error), retry=True)

        run_blocking(addon_catalog.search, self.server, self.search_edit.text(), offset=offset,
                     any_version=self.any_version.isChecked(), on_success=loaded,
                     on_error=failed, show_errors=False)

    def _show_status(self, text: str, *, loading: bool = False, retry: bool = False) -> None:
        self.spinner.setVisible(loading)
        self.status_label.setText(text)
        self.status_label.setVisible(bool(text))
        self.retry_button.setVisible(retry)
        self.stack.setCurrentWidget(self._status)

    def _show_page(self, page: SearchPage, offset: int) -> None:
        if not offset:
            for row in self.rows:
                self._list.removeWidget(row)
                row.hide()
                row.deleteLater()
            self.rows = []
            self.scroll.verticalScrollBar().setValue(0)
        for project in page.projects:
            row = ResultRow(project)
            row.install_requested.connect(self.install)
            self._list.insertWidget(len(self.rows), row)
            self.rows.append(row)
        self.more_button.setEnabled(True)
        self.more_button.setVisible(bool(page.projects)
                                    and offset + len(page.projects) < page.total)
        if not self.rows:
            self._show_status(_("Nothing found for this server"))
            return
        self._refresh_actions()
        self.stack.setCurrentWidget(self.scroll)

    # --------------------------------------------------------------- install

    def _load_installed(self) -> None:
        """Find which projects are installed. Without the answer they can still be searched."""
        def loaded(projects: set[str]) -> None:
            self._installed |= projects
            self._refresh_actions()

        run_blocking(addon_catalog.installed_projects, self.server, on_success=loaded,
                     show_errors=False)

    def install(self, project: Project) -> None:
        if self._working or not sm.can_manage_addons(self.server):
            return
        self._working = True
        self._refresh_actions()
        addon_actions.install(self, self.server, project.id,
                              any_version=self.any_version.isChecked(), on_done=self._done)

    def _done(self, projects: set[str]) -> None:
        self._working = False
        self._installed |= projects
        self._refresh_actions()

    def _on_server_event(self, server_id: str, *_args) -> None:
        if server_id == self.server.id:
            self._refresh_actions()

    def _refresh_actions(self) -> None:
        reason = sm.addons_block_reason(self.server)
        self.reason_label.setText(reason or "")
        self.reason_label.setVisible(reason is not None)
        if reason is None and self._working:
            reason = _("Looking for the files to install…")
        for row in self.rows:
            row.set_state(row.project.id in self._installed, reason)
