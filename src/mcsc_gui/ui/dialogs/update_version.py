"""Update version dialog: move an existing server to another Minecraft version."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QCheckBox, QComboBox, QCompleter, QHBoxLayout, QLineEdit, QWidget

from mcsc import MinecraftServer
from mcsc.versions import minecraft_version

from mcsc_gui.core import server_manager as sm
from mcsc_gui.core.translations import translate as _
from mcsc_gui.ui.dialogs.fields import Field
from mcsc_gui.ui.tasks import FileProgress, run_blocking, run_task
from mcsc_gui.ui.theme.tokens import TOKENS
from mcsc_gui.ui.widgets.common import button, label, separator
from mcsc_gui.ui.widgets.overlay_dialog import OverlayDialog
from mcsc_gui.ui.widgets.spinner import Spinner

TargetsLoader = Callable[[MinecraftServer, bool], list[str]]


class UpdateVersionDialog(OverlayDialog):
    """Current version, target version, backup option and warnings.

    Downgrades are listed only with "Show older versions" and always require the
    backup. A downgrade or a Minecraft version change of a modded server asks for
    a second confirmation (the Update button turns into "Update anyway").
    """

    updated = Signal(str)  # server_id

    def __init__(self, parent: QWidget, server: MinecraftServer, *,
                 load_targets: TargetsLoader = sm.upgrade_targets) -> None:
        super().__init__(parent, _("Update version"), width=560)
        self.server = server
        self._load_targets = load_targets
        self._request = 0
        self._loading = False
        self._load_failed = False
        self._confirming = False
        self._downgrades: set[str] = set()
        s = TOKENS.spacing

        intro = label(_("Moves '{name}' to another version of {type}. Worlds, settings, "
                        "players and plugins/mods are kept.",
                        name=server.name, type=server.config.server_type.label),
                      "muted", wrap=True)
        intro.setTextFormat(Qt.TextFormat.PlainText)
        self.body.addWidget(intro)

        row = QHBoxLayout()
        row.setSpacing(s.md)
        current = QLineEdit(server.version or _("Unknown"))
        current.setReadOnly(True)
        current.setEnabled(False)
        row.addWidget(Field(_("Current version"), current), 1)

        version_box = QWidget()
        version_layout = QHBoxLayout(version_box)
        version_layout.setContentsMargins(0, 0, 0, 0)
        version_layout.setSpacing(s.sm)
        self.version_combo = QComboBox()
        self.version_combo.setEditable(True)
        self.version_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        completer = QCompleter(self.version_combo.model(), self.version_combo)
        completer.setFilterMode(Qt.MatchFlag.MatchContains)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        completer.setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        completer.popup().setObjectName("CompleterPopup")
        self.version_combo.setCompleter(completer)
        version_layout.addWidget(self.version_combo, 1)
        self.version_spinner = Spinner(18)
        self.version_spinner.hide()
        version_layout.addWidget(self.version_spinner)
        self.version_field = Field(_("New version"), version_box)
        self.version_field.caption.setBuddy(self.version_combo)
        self.version_combo.setAccessibleName(_("New version"))
        row.addWidget(self.version_field, 1)
        self.body.addLayout(row)

        self.show_older = QCheckBox(_("Show older versions (downgrade)"))
        self.body.addWidget(self.show_older)
        self.latest_label = label(_("The server is already at the latest version."), "muted",
                                  wrap=True)
        self.latest_label.hide()
        self.body.addWidget(self.latest_label)

        self.body.addWidget(separator())
        self.backup = QCheckBox(_("Create a backup before updating"))
        self.backup.setChecked(True)
        self.body.addWidget(self.backup)
        self.backup_note = label(_("If something goes wrong you can restore it from the "
                                   "Backups section."), "caption", wrap=True)
        self.body.addWidget(self.backup_note)

        self.warnings_label = label("", "caption", wrap=True)
        self.warnings_label.setTextFormat(Qt.TextFormat.PlainText)
        self.warnings_label.setStyleSheet(f"color: {TOKENS.palette.warning_text};")
        self.warnings_label.hide()
        self.body.addWidget(self.warnings_label)

        self.confirm_label = label("", "caption", wrap=True)
        self.confirm_label.setTextFormat(Qt.TextFormat.PlainText)
        self.confirm_label.setStyleSheet(f"color: {TOKENS.palette.danger_text};")
        self.confirm_label.hide()
        self.body.addWidget(self.confirm_label)

        self.cancel_button = self.add_button(button(_("Cancel"), "close"))
        self.update_button = self.add_button(button(_("Update"), "upgrade", variant="primary"))
        self.cancel_button.clicked.connect(self.reject)
        self.update_button.clicked.connect(self.submit)
        self.update_button.setDefault(True)
        self._form_widgets = [self.version_combo, self.show_older, self.backup,
                              self.cancel_button]

        self._wrapped = [intro, self.latest_label, self.backup_note, self.warnings_label,
                         self.confirm_label]
        self.version_combo.currentTextChanged.connect(self._on_version_changed)
        self.show_older.toggled.connect(self.reload_versions)
        self.reload_versions()

    def _fit_text(self) -> None:
        """Give the wrapped labels the height of their text (it changes with the version)."""
        width = self.panel.width() - 2 * TOKENS.spacing.xl
        for widget in self._wrapped:
            widget.setMinimumHeight(widget.heightForWidth(width) if widget.text() else 0)
        self.panel.updateGeometry()

    # ------------------------------------------------------------- versions

    @property
    def version(self) -> str:
        """The chosen version ("" if the text doesn't match a listed one)."""
        text = self.version_combo.currentText().strip()
        for i in range(self.version_combo.count()):
            if text in (self.version_combo.itemText(i), self.version_combo.itemData(i)):
                return self.version_combo.itemData(i)
        return ""

    @property
    def versions(self) -> list[str]:
        return [self.version_combo.itemData(i) for i in range(self.version_combo.count())]

    @property
    def loading(self) -> bool:
        return self._loading

    @property
    def confirming(self) -> bool:
        """The second confirmation (downgrade, Minecraft change) is shown."""
        return self._confirming

    def reload_versions(self, *_args) -> None:
        self._request += 1
        request = self._request
        include_older = self.show_older.isChecked()
        self._set_loading(True)
        self.version_combo.clear()
        self.version_field.set_error(None)
        self.latest_label.hide()

        def loaded(versions: list[str]) -> None:
            if request != self._request:
                return  # a newer request is running
            self._load_failed = False
            self._downgrades = {v for v in versions if sm.is_downgrade(self.server, v)}
            for version in versions:
                text = _("{version} (downgrade)", version=version) \
                    if version in self._downgrades else version
                self.version_combo.addItem(text, version)
            self.version_combo.setCurrentIndex(0 if versions else -1)
            self._set_loading(False)
            self.latest_label.setVisible(not versions and not include_older)

        def failed(_error: Exception) -> None:
            if request == self._request:
                self._load_failed = True
                self._set_loading(False)
                self.version_field.set_error(_("Can't load the versions list"))

        run_blocking(self._load_targets, self.server, include_older, on_success=loaded,
                     on_error=failed, show_errors=False)

    def _set_loading(self, loading: bool) -> None:
        self._loading = loading
        self.version_spinner.setVisible(loading)
        self.version_combo.setEnabled(not loading and not self.busy)
        self.version_combo.lineEdit().setPlaceholderText(
            _("Loading versions…") if loading else _("Search version"))
        self._on_version_changed()

    # ---------------------------------------------------------------- plan

    def plan(self) -> sm.UpgradePlan | None:
        version = self.version
        return sm.upgrade_plan(self.server, version) if version else None

    def _on_version_changed(self, *_args) -> None:
        self._set_confirming(False)
        plan = None if self._loading else self.plan()
        if plan is None:
            self.warnings_label.hide()
        else:
            self.warnings_label.setText("\n".join(f"⚠ {w}" for w in plan.warnings))
            self.warnings_label.setVisible(bool(plan.warnings))
        required = plan is not None and plan.backup_required
        if required:
            self.backup.setChecked(True)
        self.backup.setEnabled(not required and not self.busy)
        self.backup.setToolTip(_("A backup is required for this update") if required else "")
        self.version_combo.lineEdit().setCursorPosition(0)  # long versions: show the start
        self._update_enabled()
        self._fit_text()

    def _set_confirming(self, confirming: bool, message: str = "") -> None:
        self._confirming = confirming
        self.confirm_label.setText(message)
        self.confirm_label.setVisible(confirming)
        self.update_button.setText(_("Update anyway") if confirming else _("Update"))
        self.update_button.setProperty("variant", "danger" if confirming else "primary")
        self.update_button.style().unpolish(self.update_button)
        self.update_button.style().polish(self.update_button)
        self._fit_text()

    def _update_enabled(self) -> None:
        self.update_button.setEnabled(
            bool(self.version) and not self._loading and not self.busy)

    # -------------------------------------------------------------- submit

    def submit(self) -> None:
        if self.busy or self._loading:
            return
        plan = self.plan()
        if plan is None:
            self.version_field.set_error(_("Select a version from the list"))
            return
        self.version_field.set_error(None)
        if not self._confirming and (plan.is_downgrade or plan.changes_minecraft_version):
            message = _("Minecraft doesn't support downgrading worlds: the world may get "
                        "corrupted. Update anyway?") if plan.is_downgrade else \
                _("The Minecraft version changes ({old} → {new}): the mods will almost "
                  "certainly need to be replaced. Update anyway?",
                  old=minecraft_version(self.server.version or "?"),
                  new=minecraft_version(plan.target_version))
            self._set_confirming(True, message)
            return
        self._start(plan)

    def _start(self, plan: sm.UpgradePlan) -> None:
        version = plan.target_version
        backup = self.backup.isChecked() or plan.backup_required
        self.set_busy(True)
        for widget in self._form_widgets:
            widget.setEnabled(False)
        self._update_enabled()

        def done(_result) -> None:
            self.set_busy(False)
            self.updated.emit(self.server.id)
            self.accept()

        def failed(_error: Exception) -> None:
            # Keep the dialog open with the chosen version
            self.set_busy(False)
            for widget in self._form_widgets:
                widget.setEnabled(True)
            self._set_confirming(False)
            self._on_version_changed()

        tracker = FileProgress(_("Updating server {name} to {version}",
                                 name=self.server.name, version=version))
        run_task(
            sm.upgrade_server(self.server, version, backup=backup, progress=tracker),
            progress=tracker.text,
            success=_("Server updated to {version}!", version=version),
            tracker=tracker,
            on_success=done,
            on_error=failed,
        )
