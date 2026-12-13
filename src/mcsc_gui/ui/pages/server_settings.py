"""Server settings: name, RAM, automatic backups, auto start, player tracking and port on
the router; Java;
version update, export, clone and delete."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtWidgets import QCheckBox, QComboBox, QFileDialog, QGridLayout, QHBoxLayout, \
    QLineEdit, QScrollArea, QVBoxLayout, QWidget

from mcsc import JAVA_AUTO, IncompatibleJavaError, MinecraftServer, suggested_ram_gb, \
    total_ram_gb

from mcsc_gui.core import players, port_mapping
from mcsc_gui.core import server_manager as sm
from mcsc_gui.core.translations import translate as _
from mcsc_gui.ui import backup_actions
from mcsc_gui.ui.dialogs.external_access import OfflineModeDialog
from mcsc_gui.ui.dialogs.fields import Field, name_field, validate_name
from mcsc_gui.ui.navigator import SERVER_SETTINGS
from mcsc_gui.ui.pages.server_base import ServerPage
from mcsc_gui.ui.server_events import ServerEvents
from mcsc_gui.ui.tasks import run_blocking, run_task
from mcsc_gui.ui.theme.tokens import TOKENS
from mcsc_gui.ui.widgets.card import Card
from mcsc_gui.ui.widgets.common import button, icon_button, label, separator
from mcsc_gui.ui.widgets.ram_slider import RamSlider

ExportPicker = Callable[[QWidget, MinecraftServer], str | None]
JavaPicker = Callable[[QWidget, str], str | None]


def pick_java_executable(parent: QWidget, current: str) -> str | None:
    """Native open dialog for a ``java`` executable."""
    pattern = "java.exe" if sys.platform == "win32" else "java"
    path, _filter = QFileDialog.getOpenFileName(
        parent, _("Choose the Java executable"), current,
        _("Java executable") + f" ({pattern})",
    )
    return path or None


class _WheelGuard(QObject):
    """Lets the wheel scroll the page, instead of changing the fields it passes over."""

    def guard(self, widget: QWidget) -> None:
        # Not WheelFocus (the combo box default): the wheel would focus the field
        widget.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        widget.installEventFilter(self)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt API
        if event.type() == QEvent.Type.Wheel and not watched.hasFocus():
            event.ignore()  # goes on to the scroll area
            return True
        return super().eventFilter(watched, event)


class ServerSettingsPage(ServerPage):
    section = SERVER_SETTINGS

    def __init__(self, server: MinecraftServer, events: ServerEvents,
                 parent: QWidget | None = None, *,
                 choose_export_path: ExportPicker = backup_actions.pick_export_path,
                 choose_java_path: JavaPicker = pick_java_executable) -> None:
        super().__init__(server, events, parent)
        self._choose_export_path = choose_export_path
        self._choose_java_path = choose_java_path
        self._java_key: tuple | None = None  # what the Java status was loaded for
        self._java_request = 0
        config = server.config
        s = TOKENS.spacing

        content = QWidget()
        grid = QGridLayout(content)
        grid.setContentsMargins(0, 0, s.sm, 0)  # gap before the scrollbar
        grid.setSpacing(s.lg)
        grid.setColumnStretch(0, 3)
        grid.setColumnStretch(1, 2)

        # --------------------------------------------------------- general
        general = Card(padding=s.lg)
        general.layout_.setSpacing(s.md)
        general.layout_.addWidget(label(_("GENERAL"), "overline"))
        self.name = name_field(config.name)
        general.layout_.addWidget(self.name)
        self.eula = QCheckBox(_("Accept EULA (Required)"))
        self.eula.setChecked(server.eula_accepted)
        self.eula.setEnabled(False)
        general.layout_.addWidget(self.eula)
        general.layout_.addWidget(separator())
        # The configured RAM may exceed this machine's: keep it reachable
        self.ram = RamSlider(max(total_ram_gb(), config.ram_gb), config.ram_gb,
                             suggested_ram_gb())
        general.layout_.addWidget(self.ram)
        general.layout_.addWidget(separator())

        row = QHBoxLayout()
        row.setSpacing(s.md)
        edits = []
        for caption, value in ((_("Server Type"), config.server_type.label),
                               (_("Server Version"), config.version)):
            edit = QLineEdit(value)
            edit.setReadOnly(True)
            edit.setEnabled(False)
            row.addWidget(Field(caption, edit), 1)
            edits.append(edit)
        self.version_edit = edits[1]
        general.layout_.addLayout(row)
        self.update_version_button = button(_("Update version"), "upgrade", variant="ghost")
        self.update_version_button.clicked.connect(
            lambda: self.update_version_requested.emit(self.server.id))
        general.layout_.addWidget(self.update_version_button, 0, Qt.AlignmentFlag.AlignLeft)

        self.auto_backup = QComboBox()
        app_policy = _(sm.BACKUP_POLICY_LABELS[sm.app_backup_policy()])
        for policy in sm.SERVER_BACKUP_POLICIES:
            text = _(sm.BACKUP_POLICY_LABELS[policy])
            if policy == sm.DEFAULT_POLICY:
                text = f"{text} ({app_policy})"
            self.auto_backup.addItem(text, policy)
        self._saved_policy = sm.server_backup_policy(server)
        self.auto_backup.setCurrentIndex(max(0, self.auto_backup.findData(self._saved_policy)))
        general.layout_.addWidget(Field(_("Automatic backups"), self.auto_backup))

        self.auto_start = QCheckBox(_("Start automatically when the app opens"))
        self._saved_auto_start = sm.server_auto_start(server)
        self.auto_start.setChecked(self._saved_auto_start)
        general.layout_.addWidget(self.auto_start)

        self.player_tracking = QCheckBox(_("Track online players"))
        self._saved_player_tracking = sm.player_tracking_enabled(server)
        self.player_tracking.setChecked(self._saved_player_tracking)
        self.player_tracking.setToolTip(_(
            "MCSC turns on the Query protocol (enable-query and query.port in "
            "server.properties) to read the online players. Query answers on UDP on the "
            "server port and shares the player names, the version and the plugins: it is "
            "not reachable from the internet unless you forward UDP too. When off, MCSC "
            "leaves server.properties alone and shows only the player count."))
        self.player_tracking.toggled.connect(self._update_tracking_note)
        general.layout_.addWidget(self.player_tracking)
        self.tracking_note = label(_("The change applies at the next start."), "caption")
        self.tracking_note.hide()
        general.layout_.addWidget(self.tracking_note)

        self.upnp = QCheckBox(_("Open the port automatically (UPnP)"))
        self._saved_upnp = sm.upnp_enabled(server)
        self.upnp.setChecked(self._saved_upnp)
        self.upnp.setToolTip(_(
            "MCSC opens the port on your router only while the server runs, and closes it when "
            "it stops. If the app is killed or the PC is turned off, the router closes it by "
            "itself within {minutes} minutes.", minutes=port_mapping.LEASE // 60))
        self.upnp.clicked.connect(self._on_upnp_clicked)
        general.layout_.addWidget(self.upnp)
        general.layout_.addWidget(label(
            _("When on, friends join from the internet and the server page shows the public "
              "address. When off, only players on your network can join and it shows the local "
              "address."), "caption", wrap=True))

        save_row = QHBoxLayout()
        save_row.addWidget(label(_("RAM changes apply at the next start."), "muted"), 1)
        self.save_button = button(_("Save"), "save", variant="primary")
        self.save_button.clicked.connect(self.save)
        save_row.addWidget(self.save_button)
        general.layout_.addLayout(save_row)
        main = QVBoxLayout()
        main.setSpacing(s.lg)
        main.addWidget(general)
        main.addWidget(self._build_java_card())
        main.addStretch(1)
        grid.addLayout(main, 0, 0)

        # ------------------------------------------------- export / delete
        side = QVBoxLayout()
        side.setSpacing(s.lg)
        move = Card(padding=s.lg)
        move.layout_.addWidget(label(_("MOVE THE SERVER"), "overline"))
        move.layout_.addWidget(label(
            _("Export the whole server to a single .zip, to keep it or import it on "
              "another PC."), "muted", wrap=True))
        self.export_button = button(_("Export server"), "export")
        self.export_button.clicked.connect(self.export)
        move.layout_.addWidget(self.export_button, 0, Qt.AlignmentFlag.AlignLeft)
        side.addWidget(move)

        copy = Card(padding=s.lg)
        copy.layout_.addWidget(label(_("CLONE THE SERVER"), "overline"))
        copy.layout_.addWidget(label(
            _("Creates a new server with a copy of this one's files and settings."),
            "muted", wrap=True))
        self.clone_button = button(_("Clone server"), "content_copy")
        self.clone_button.clicked.connect(lambda: self.clone_requested.emit(self.server.id))
        copy.layout_.addWidget(self.clone_button, 0, Qt.AlignmentFlag.AlignLeft)
        side.addWidget(copy)

        danger = Card(padding=s.lg)
        danger.setObjectName("DangerZone")
        danger.setStyleSheet(
            f"QFrame#DangerZone {{ border-color: {TOKENS.palette.danger_shadow}; }}")
        title = label(_("DANGER ZONE"), "overline")
        title.setStyleSheet(f"color: {TOKENS.palette.danger_text};")
        danger.layout_.addWidget(title)
        danger.layout_.addWidget(label(
            _("Removes the server from MCSC. You choose whether to delete its folder and "
              "its backups too."), "muted", wrap=True))
        self.delete_button = button(_("Delete server"), "delete", variant="danger")
        self.delete_button.clicked.connect(lambda: self.delete_requested.emit(self.server.id))
        danger.layout_.addWidget(self.delete_button, 0, Qt.AlignmentFlag.AlignLeft)
        side.addWidget(danger)
        side.addStretch(1)
        grid.addLayout(side, 0, 1)

        # The cards need more height than a small window has: scroll instead of
        # squeezing the fields
        self.content_scroll = QScrollArea()
        self.content_scroll.setWidgetResizable(True)
        self.content_scroll.setWidget(content)
        self.body.addWidget(self.content_scroll, 1)
        self._wheel_guard = _WheelGuard(self)
        for widget in (self.ram.slider, self.auto_backup, self.java_mode):
            self._wheel_guard.guard(widget)
        self.refresh()

    # ------------------------------------------------------------------ java

    def _build_java_card(self) -> Card:
        s = TOKENS.spacing
        card = Card(padding=s.lg)
        card.layout_.setSpacing(s.md)
        card.layout_.addWidget(label(_("JAVA"), "overline"))

        self.java_mode = QComboBox()
        for mode in sm.JAVA_MODES:
            self.java_mode.addItem(_(sm.JAVA_MODE_LABELS[mode]), mode)
        java_path = self.server.config.java_path
        self.java_mode.setCurrentIndex(max(0, self.java_mode.findData(sm.java_mode(java_path))))
        self.java_mode.currentIndexChanged.connect(self._update_java_widgets)
        card.layout_.addWidget(Field(_("Java to use"), self.java_mode))

        path_box = QWidget()
        path_row = QHBoxLayout(path_box)
        path_row.setContentsMargins(0, 0, 0, 0)
        path_row.setSpacing(s.sm)
        self.java_path_edit = QLineEdit(
            java_path if sm.java_mode(java_path) == sm.JAVA_MODE_CUSTOM else "")
        self.java_path_edit.setPlaceholderText(_("Path of the java executable"))
        self.java_path_edit.textChanged.connect(lambda _t: self.java_path_field.set_error(None))
        path_row.addWidget(self.java_path_edit, 1)
        self.java_browse_button = icon_button("folder", _("Browse"))
        self.java_browse_button.clicked.connect(self.browse_java)
        path_row.addWidget(self.java_browse_button)
        self.java_path_field = Field(_("Java executable"), path_box)
        self.java_path_field.caption.setBuddy(self.java_path_edit)
        card.layout_.addWidget(self.java_path_field)

        self.java_required_label = label("", "muted")
        card.layout_.addWidget(self.java_required_label)
        self.java_in_use_label = label("", "muted")
        self.java_in_use_label.setTextFormat(Qt.TextFormat.PlainText)
        card.layout_.addWidget(self.java_in_use_label)
        self.java_note = label("", "caption", wrap=True)
        card.layout_.addWidget(self.java_note)
        self._update_java_widgets()
        return card

    @property
    def selected_java_path(self) -> str:
        """``java_path`` chosen in the Java card."""
        mode = self.java_mode.currentData()
        if mode == sm.JAVA_MODE_AUTO:
            return JAVA_AUTO
        if mode == sm.JAVA_MODE_SYSTEM:
            return sm.SYSTEM_JAVA
        return self.java_path_edit.text().strip()

    def browse_java(self) -> None:
        path = self._choose_java_path(self, self.java_path_edit.text().strip())
        if path:
            self.java_path_edit.setText(path)

    def _update_java_widgets(self, *_args) -> None:
        """Enable/show the Java widgets from the mode and the server state."""
        editable = not self.server.is_active
        mode = self.java_mode.currentData()
        self.java_mode.setEnabled(editable)
        self.java_path_field.setVisible(mode == sm.JAVA_MODE_CUSTOM)
        self.java_path_edit.setEnabled(editable)
        self.java_browse_button.setEnabled(editable)
        if not editable:
            note = _("Stop the server to change its Java.")
        elif mode == sm.JAVA_MODE_AUTO:
            note = _("MCSC downloads the Java this Minecraft version needs (Eclipse Temurin) "
                     "on the next start, if it's not already there.")
        else:
            note = _("If this Java stops working (e.g. after a version update), the server "
                     "is moved to automatic Java when it starts.")
        self.java_note.setText(note)

    def reload_java(self) -> None:
        """Read the required Java and the Java in use (in the background: it runs Java)."""
        self._java_request += 1
        request = self._java_request
        self.java_required_label.setText(_("Required: …"))
        self.java_in_use_label.setText(_("In use: …"))

        def loaded(status: sm.JavaStatus) -> None:
            if request != self._java_request:
                return
            if status.required is None:
                self.java_required_label.setText(_("Required: unknown"))
            else:
                self.java_required_label.setText(
                    _("Required: Java {major}", major=status.required))
            if status.runtime is not None:
                self.java_in_use_label.setText(
                    _("In use: {java}", java=sm.java_runtime_label(status.runtime)))
            elif status.mode == sm.JAVA_MODE_AUTO:
                self.java_in_use_label.setText(_("In use: downloaded at the next start"))
            else:
                self.java_in_use_label.setText(_("In use: not found"))

        def failed(_error: Exception) -> None:
            if request == self._java_request:
                self.java_required_label.setText(_("Required: unknown"))
                self.java_in_use_label.setText(_("In use: unknown"))

        run_blocking(sm.java_status, self.server, on_success=loaded, on_error=failed,
                     show_errors=False)

    def _refresh_java(self) -> None:
        config = self.server.config
        key = (config.java_path, config.version, self.server.state)
        if key != self._java_key:
            if self._java_key is not None and key[0] != self._java_key[0]:
                # Changed outside this page (e.g. moved to automatic Java at start)
                self.java_mode.setCurrentIndex(
                    max(0, self.java_mode.findData(sm.java_mode(config.java_path))))
                if sm.java_mode(config.java_path) == sm.JAVA_MODE_CUSTOM:
                    self.java_path_edit.setText(config.java_path)
            self._java_key = key
            self.reload_java()
        self._update_java_widgets()

    # --------------------------------------------------------------- refresh

    def refresh(self) -> None:
        super().refresh()
        self._refresh_java()
        busy = sm.is_busy(self.server)
        self.save_button.setEnabled(not busy)
        self.delete_button.setEnabled(not busy)
        reason = backup_actions.backup_block_reason(self.server)
        self.export_button.setEnabled(reason is None)
        self.export_button.setToolTip(reason or "")
        self._update_tracking_note()
        clone_reason = sm.clone_block_reason(self.server)
        self.clone_button.setEnabled(clone_reason is None)
        self.clone_button.setToolTip(clone_reason or "")
        self.version_edit.setText(self.server.version)
        update_reason = sm.upgrade_block_reason(self.server)
        self.update_version_button.setEnabled(update_reason is None)
        self.update_version_button.setToolTip(update_reason or "")

    def _update_tracking_note(self, *_args) -> None:
        # Compared with what the running server uses, also after saving
        applied = players.uses_query(self.server.id)
        if applied is None:
            applied = sm.player_tracking_enabled(self.server)
        changed = self.player_tracking.isChecked() != applied
        self.tracking_note.setVisible(changed and self.server.is_active)

    def _on_upnp_clicked(self, checked: bool) -> None:
        if checked and not self._saved_upnp and sm.is_offline_mode(self.server):
            self.upnp.setChecked(False)  # until confirmed
            dialog = OfflineModeDialog(self)
            dialog.accepted.connect(lambda: self.upnp.setChecked(True))
            dialog.open()

    async def _save(self, upnp: bool | None, *args) -> None:
        await asyncio.to_thread(sm.update_server, self.server, *args)
        if upnp is not None:
            await sm.set_upnp(self.server, upnp)  # at once, also on a running server

    def save(self) -> None:
        error = validate_name(self.name.widget.text())
        self.name.set_error(error)
        if error:
            return
        policy = self.auto_backup.currentData()
        auto_start = self.auto_start.isChecked()
        tracking = self.player_tracking.isChecked()
        upnp = self.upnp.isChecked()
        java_path = self.selected_java_path
        self.java_path_field.set_error(None)
        if not java_path:
            self.java_path_field.set_error(_("Choose a Java executable"))
            return

        def done(_result) -> None:
            self._saved_policy = policy
            self._saved_auto_start = auto_start
            self._saved_player_tracking = tracking
            self._saved_upnp = upnp
            self._refresh_java()

        def failed(error: Exception) -> None:
            if isinstance(error, (ValueError, IncompatibleJavaError)) \
                    and java_path != self.server.config.java_path:
                field = self.java_path_field if self.java_path_field.isVisible() else None
                if field is not None:
                    field.set_error(sm.error_message(error))

        run_task(
            self._save(
                upnp if upnp != self._saved_upnp else None,
                self.name.widget.text(), self.ram.value(),
                policy if policy != self._saved_policy else None,
                auto_start if auto_start != self._saved_auto_start else None,
                tracking if tracking != self._saved_player_tracking else None,
                java_path if java_path != self.server.config.java_path else None,
            ),
            progress=_("Saving settings of server '{name}'", name=self.server.name),
            success=_("Settings saved!"),
            disable=[self.save_button],
            on_success=done,
            on_error=failed,
        )

    def export(self) -> None:
        path = self._choose_export_path(self, self.server)
        if path:
            backup_actions.export(self.server, path, [self.export_button])
