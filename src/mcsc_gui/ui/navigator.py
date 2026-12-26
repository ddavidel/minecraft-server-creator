"""
Page navigation inside the main window's ``QStackedWidget`` (FR-022).

The root pages (Dashboard and Servers) are persistent; server and editor pages are
created on every navigation and destroyed when left (their ``dispose()`` is called first, then
``deleteLater``). A page can block leaving (e.g. unsaved changes) by
implementing ``can_leave() -> bool`` and ``confirm_leave(proceed)``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from PySide6.QtCore import QEasingCurve, QObject, QPropertyAnimation, Signal
from PySide6.QtWidgets import QGraphicsOpacityEffect, QStackedWidget, QWidget
from shiboken6 import isValid

from mcsc_gui.ui.theme.tokens import TOKENS

logger = logging.getLogger(__name__)

DASHBOARD = "dashboard"  # what is going on, opened at app start
SERVERS = "servers"  # the list of servers
# Sections of a server page, in sidebar order (the sidebar becomes contextual on them)
SERVER = "server"  # overview
CONSOLE = "console"
PLAYERS = "players"  # online players, whitelist, operators, bans
CONFIGURATION = "configuration"
ADDONS = "addons"  # mods or plugins, only for the server types that load them
BACKUPS = "backups"
SERVER_SETTINGS = "server_settings"
SERVER_SECTIONS = (SERVER, CONSOLE, PLAYERS, CONFIGURATION, ADDONS, BACKUPS, SERVER_SETTINGS)
EDITOR = "editor"  # a config file, opened from the configuration section


def section_of(route: "Route") -> str | None:
    """The server section a route belongs to (the editor is part of the configuration)."""
    if route.kind in SERVER_SECTIONS:
        return route.kind
    if route.kind == EDITOR:
        return CONFIGURATION
    return None


@dataclass(frozen=True)
class Route:
    kind: str
    args: tuple[str, ...] = ()


PageFactory = Callable[[Route], QWidget | None]


class Navigator(QObject):
    page_changed = Signal(str)  # route kind

    def __init__(self, stack: QStackedWidget, roots: Mapping[str, QWidget],
                 factory: PageFactory, parent: QObject | None = None, *,
                 animate: bool = True) -> None:
        """``roots``: the persistent pages by route kind; the first one is opened."""
        super().__init__(parent)
        self._stack = stack
        self._roots = dict(roots)
        self._factory = factory
        self._animate = animate
        start = next(iter(self._roots))
        self._history: list[Route] = [Route(start)]
        self._anim: QPropertyAnimation | None = None
        for page in self._roots.values():
            if stack.indexOf(page) < 0:
                stack.addWidget(page)
        stack.setCurrentWidget(self._roots[start])

    # ------------------------------------------------------------ properties

    @property
    def current_route(self) -> Route:
        return self._history[-1]

    @property
    def current_page(self) -> QWidget:
        return self._stack.currentWidget()

    @property
    def can_go_back(self) -> bool:
        return len(self._history) > 1

    @property
    def history(self) -> list[Route]:
        return list(self._history)

    # -------------------------------------------------------------- actions

    def to_dashboard(self) -> None:
        self._go(Route(DASHBOARD), mode="reset")

    def to_servers(self) -> None:
        self._go(Route(SERVERS), mode="reset")

    def to_server(self, server_id: str) -> None:
        """Open a server's overview."""
        self.to_section(server_id, SERVER)

    def to_section(self, server_id: str, section: str) -> None:
        """Open a section of a server. Sections are siblings: "back" goes to the root page
        (Dashboard or Servers) the server was opened from."""
        if section not in SERVER_SECTIONS:
            raise ValueError(f"Unknown server section: {section!r}")
        self._go(Route(section, (server_id,)), mode="section")

    def to_editor(self, server_id: str, filename: str) -> None:
        self._go(Route(EDITOR, (server_id, filename)), mode="push")

    def back(self) -> None:
        if not self.can_go_back:
            return
        self._go(self._history[-2], mode="back")

    def reload(self) -> None:
        """Recreate the current page (e.g. after the server was renamed)."""
        if self.current_route.kind not in self._roots:
            self._go(self.current_route, mode="replace", force=True)

    def dispose(self) -> None:
        """Destroy the current page (if not a root page): the navigator is being replaced."""
        if self._anim is not None:
            self._anim.stop()
        page = self.current_page
        if page is not None and not self._is_root(page):
            self._destroy(page)

    # ------------------------------------------------------------ internals

    def _is_root(self, page: QWidget) -> bool:
        return any(page is root for root in self._roots.values())

    def _go(self, route: Route, *, mode: str, force: bool = False) -> None:
        if route == self.current_route and not force:
            return
        page = self.current_page
        can_leave = getattr(page, "can_leave", None)
        if can_leave is not None and not can_leave():
            confirm = getattr(page, "confirm_leave", None)
            if confirm is not None:
                confirm(lambda: self._navigate(route, mode))
            return
        self._navigate(route, mode)

    def _navigate(self, route: Route, mode: str) -> None:
        new_page = self._roots.get(route.kind)
        if new_page is None:
            new_page = self._factory(route)
            if new_page is None:  # e.g. the server doesn't exist anymore
                logger.warning(f"Can't open {route}")
                return

        if mode == "reset":
            self._history = [route]
        elif mode == "back":
            self._history.pop()
        elif mode == "replace":
            self._history[-1] = route
        elif mode == "section":
            self._history = [self._history[0], route]
        else:
            self._history.append(route)
        if self._history[-1] != route:
            self._history.append(route)

        old_page = self.current_page
        if not self._is_root(new_page):
            self._stack.addWidget(new_page)
        self._stack.setCurrentWidget(new_page)
        if not self._is_root(old_page) and old_page is not new_page:
            self._destroy(old_page)
        self._fade_in(new_page)
        self.page_changed.emit(route.kind)

    def _destroy(self, page: QWidget) -> None:
        if not isValid(page):
            return
        dispose = getattr(page, "dispose", None)
        if dispose is not None:
            try:
                dispose()
            except Exception:  # pylint: disable=broad-exception-caught
                logger.exception("Error disposing a page")
        self._stack.removeWidget(page)
        page.deleteLater()

    def _fade_in(self, page: QWidget) -> None:
        if not self._animate:
            return
        if self._anim is not None:
            self._anim.stop()
        effect = QGraphicsOpacityEffect(page)
        effect.setOpacity(0.0)
        page.setGraphicsEffect(effect)
        anim = QPropertyAnimation(effect, b"opacity", self)
        anim.setDuration(TOKENS.motion.normal_ms)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)

        def _done() -> None:
            if isValid(page):
                page.setGraphicsEffect(None)

        anim.finished.connect(_done)
        self._anim = anim
        anim.start()
