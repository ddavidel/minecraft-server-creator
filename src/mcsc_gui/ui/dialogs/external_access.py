"""Play over the internet: public address, reachability check and port on the router."""

from __future__ import annotations

import math

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QCheckBox, QHBoxLayout, QWidget

from mcsc import MinecraftServer, ServerState

from mcsc_gui.core import external_access, port_mapping
from mcsc_gui.core import server_manager as sm
from mcsc_gui.core.external_access import CheckResult, Reachability
from mcsc_gui.core.port_mapping import MappingState
from mcsc_gui.core.translations import translate as _
from mcsc_gui.ui.server_events import ServerEvents
from mcsc_gui.ui.tasks import run_task, toasts
from mcsc_gui.ui.theme.tokens import TOKENS
from mcsc_gui.ui.widgets.common import button, icon_button, label, separator
from mcsc_gui.ui.widgets.overlay_dialog import MessageDialog, OverlayDialog

_BUSY_STATES = (MappingState.OPENING, MappingState.CLOSING)


def check_text(result: CheckResult) -> str:
    """Translated outcome of a reachability check."""
    return {
        Reachability.REACHABLE: _("Reachable: your friends can join."),
        Reachability.UNREACHABLE: _("Not reachable from the internet."),
        Reachability.UNKNOWN: _("Can't check right now. Try again later."),
    }[result.state]


def check_hints(server: MinecraftServer, result: CheckResult) -> str:
    """What to try when the server isn't reachable, most likely cause first."""
    if result.state is not Reachability.UNREACHABLE:
        return ""
    firewall = _("Windows Firewall (or another firewall) is blocking Java: allow it on this PC.")
    router = _("The port isn't open on the router: turn on the option below, or open TCP port "
               "{port} in the router settings.", port=sm.current_endpoint(server).port)
    provider = _("Your provider shares your public address with other customers (CGNAT): ask "
                 "for a public IP address.")
    # With the port open on the router the firewall is the first suspect
    is_open = port_mapping.status(server.id).state is MappingState.OPEN
    causes = (firewall, provider) if is_open else (router, firewall, provider)
    return "\n".join(f"{n}. {text}" for n, text in enumerate(causes, 1))


class OfflineModeDialog(MessageDialog):
    """Asks to confirm opening to the internet a server that doesn't verify players."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(
            parent, _("Open the server to anyone?"),
            _("This server has online-mode=false: it doesn't verify who joins. Once the port is "
              "open anyone on the internet can join with any name, including an operator's."),
            confirm=_("Open anyway"), cancel=_("Cancel"), confirm_variant="danger",
            confirm_icon="warning",
        )
        self.cancel_button.setDefault(True)
        self.confirm_button.setDefault(False)


class ExternalAccessDialog(OverlayDialog):
    """Opening it looks up the public address; the check runs only when asked."""

    def __init__(self, parent: QWidget, server: MinecraftServer, events: ServerEvents) -> None:
        super().__init__(parent, _("Play over the internet"), width=560)
        self.server = server
        self._checking = False
        self._address: str | None = None
        s = TOKENS.spacing

        # --------------------------------------------------------- address
        self.body.addWidget(label(
            _("Friends outside your network join with this address:"), "muted", wrap=True))
        row = QHBoxLayout()
        row.setSpacing(s.sm)
        self.address_label = label("", "title")
        self.address_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        row.addWidget(self.address_label, 1)
        self.copy_button = icon_button("content-copy", _("Copy address"))
        self.copy_button.clicked.connect(self.copy_address)
        row.addWidget(self.copy_button)
        self.body.addLayout(row)
        self.local_only_label = label(
            _(sm.MAPPING_MESSAGES[MappingState.LOCAL_ONLY]), "caption", wrap=True)
        self.local_only_label.setStyleSheet(f"color: {TOKENS.palette.warning_text};")
        self.body.addWidget(self.local_only_label)

        # ----------------------------------------------------------- check
        row = QHBoxLayout()
        row.setSpacing(s.md)
        self.check_button = button(_("Check"), "search")
        self.check_button.clicked.connect(self.check)
        row.addWidget(self.check_button)
        self.result_label = label("", wrap=True)
        row.addWidget(self.result_label, 1)
        self.body.addLayout(row)
        self.hints_label = label("", "muted", wrap=True)
        self.body.addWidget(self.hints_label)

        # ------------------------------------------------------------ upnp
        self.body.addWidget(separator())
        self.upnp = QCheckBox(_("Open the port automatically (UPnP)"))
        self.upnp.setChecked(sm.upnp_enabled(server))
        self.upnp.clicked.connect(self._on_upnp_clicked)
        self.body.addWidget(self.upnp)
        self.body.addWidget(label(
            _("MCSC opens the port on your router only while the server runs, and closes it when "
              "it stops. If the app is killed or the PC is turned off, the router closes it by "
              "itself within {minutes} minutes.", minutes=port_mapping.LEASE // 60),
            "muted", wrap=True))
        self.offline_label = label(
            _("online-mode=false: anyone can join with any name while the port is open."),
            "caption", wrap=True)
        self.offline_label.setStyleSheet(f"color: {TOKENS.palette.warning_text};")
        self.body.addWidget(self.offline_label)
        self.mapping_label = label("", wrap=True)
        self.body.addWidget(self.mapping_label)

        self.done_button = self.add_button(button(_("Close"), "close"))
        self.done_button.clicked.connect(self.reject)

        # Time left before another check makes sense
        self._countdown = QTimer(self)
        self._countdown.setInterval(1000)
        self._countdown.timeout.connect(self.refresh_check)

        self._connections = [
            (events.state_changed, self._on_state_changed),
            (events.port_mapping_changed, self._on_mapping_changed),
        ]
        for signal, slot in self._connections:
            signal.connect(slot)
        self.closed.connect(self._disconnect)

        self._offline = sm.is_offline_mode(server)
        self.refresh()
        self.look_up_address()

    def _disconnect(self) -> None:
        self._countdown.stop()
        for signal, slot in self._connections:
            try:
                signal.disconnect(slot)
            except (RuntimeError, TypeError):
                pass
        self._connections = []

    # --------------------------------------------------------------- address

    def look_up_address(self) -> None:
        self.address_label.setText(_("Looking up your public address…"))
        self.copy_button.setEnabled(False)

        def found(address: str) -> None:
            self._address = address
            self.refresh()

        def failed(_error: Exception) -> None:
            self._address = None
            self.address_label.setText(_("Public address not available"))

        run_task(external_access.public_ip(), on_success=found, on_error=failed,
                 show_errors=False)

    def copy_address(self) -> None:
        QGuiApplication.clipboard().setText(self.address_label.text())
        manager = toasts()
        if manager is not None:
            manager.success(_("Address copied"))

    # ----------------------------------------------------------------- check

    def check(self) -> None:
        if self._checking:
            return
        self._checking = True
        self.refresh_check()

        def done(_result) -> None:
            self._checking = False
            self.refresh()

        if run_task(sm.check_access(self.server), on_success=done, on_error=done,
                    show_errors=False) is None:
            done(None)

    def refresh_check(self) -> None:
        running = self.server.state is ServerState.RUNNING
        result = external_access.last_check(self.server.id)
        # Opening or closing the port forgets the answer, not the service's cache
        wait = math.ceil(external_access.check_wait(self.server.id))
        self.check_button.setEnabled(running and not self._checking and wait == 0)
        self.check_button.setText(
            _("Check ({seconds}s)", seconds=wait) if wait and running else _("Check"))
        if wait:
            self._countdown.start()
        else:
            self._countdown.stop()

        color = TOKENS.palette.text_muted
        hints = ""
        if not running:
            text = _("Start the server first")
        elif self._checking:
            text = _("Checking…")
        elif result is None:
            text = _("Checks from the internet if the server can be reached.")
        else:
            text = check_text(result)
            hints = check_hints(self.server, result)
            color = {
                Reachability.REACHABLE: TOKENS.palette.success,
                Reachability.UNREACHABLE: TOKENS.palette.danger_text,
            }.get(result.state, TOKENS.palette.warning_text)
        self.result_label.setText(text)
        self.result_label.setStyleSheet(f"color: {color};")
        self.hints_label.setText(hints)
        self.hints_label.setVisible(bool(hints))

    # ------------------------------------------------------------------ upnp

    def _on_upnp_clicked(self, checked: bool) -> None:
        if checked and self._offline:
            self.upnp.setChecked(False)  # until confirmed
            dialog = OfflineModeDialog(self)
            dialog.accepted.connect(lambda: self._set_upnp(True))
            dialog.open()
            return
        self._set_upnp(checked)

    def _set_upnp(self, enabled: bool) -> None:
        self.upnp.setChecked(enabled)

        def failed(_error: Exception) -> None:
            self.upnp.setChecked(sm.upnp_enabled(self.server))

        run_task(sm.set_upnp(self.server, enabled), disable=[self.upnp],
                 on_success=lambda _r: self.refresh(), on_error=failed)

    def refresh_mapping(self) -> None:
        status = port_mapping.status(self.server.id)
        enabled = self.upnp.isChecked()
        text = sm.mapping_message(status)
        if text is None and enabled and self.server.state is not ServerState.RUNNING:
            text = _("The port will be opened when the server starts.")
        self.mapping_label.setText(text or "")
        self.mapping_label.setVisible(bool(text))
        if status.state is MappingState.OPEN:
            color = TOKENS.palette.success
        elif status.state in _BUSY_STATES or status.state is MappingState.OFF:
            color = TOKENS.palette.text_muted
        else:
            color = TOKENS.palette.warning_text
        self.mapping_label.setStyleSheet(f"color: {color};")
        self.offline_label.setVisible(self._offline and enabled)

    # --------------------------------------------------------------- refresh

    def refresh(self) -> None:
        endpoint = sm.current_endpoint(self.server)
        self.local_only_label.setVisible(endpoint.local_only)
        if self._address is not None:
            self.address_label.setText(f"{self._address}:{sm.external_port(self.server)}")
            self.copy_button.setEnabled(True)
        self.refresh_check()
        self.refresh_mapping()

    def _on_state_changed(self, server_id: str, _old: str, _new: str) -> None:
        if server_id == self.server.id:
            self._offline = sm.is_offline_mode(self.server)
            self.refresh()

    def _on_mapping_changed(self, server_id: str, _status) -> None:
        if server_id == self.server.id:
            self.refresh()
