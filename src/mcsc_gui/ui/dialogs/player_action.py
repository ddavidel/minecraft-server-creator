"""Confirm kicking or banning a player, with an optional reason."""

from __future__ import annotations

from PySide6.QtWidgets import QLineEdit, QWidget

from mcsc_gui.core.player_lists import MAX_REASON_LENGTH, PlayerAction
from mcsc_gui.core.translations import translate as _
from mcsc_gui.ui.dialogs.fields import Field
from mcsc_gui.ui.widgets.overlay_dialog import MessageDialog


class PlayerActionDialog(MessageDialog):
    """``accepted`` means "do it"; :attr:`reason` is the text the user typed."""

    def __init__(self, parent: QWidget, action: PlayerAction, name: str, server_name: str,
                 *, running: bool) -> None:
        if action is PlayerAction.KICK:
            title = _("Kick {name}?", name=name)
            message = _("{name} will be disconnected from '{server}'. They can join again "
                        "right away.", name=name, server=server_name)
            confirm, confirm_icon = _("Kick"), "account-remove-outline"
        elif action is PlayerAction.BAN:
            title = _("Ban {name}?", name=name)
            message = _("{name} won't be able to join '{server}' until you unban them.",
                        name=name, server=server_name)
            if running:
                message += " " + _("If they are online, they are disconnected now.")
            confirm, confirm_icon = _("Ban"), "cancel"
        else:
            raise ValueError(f"No confirmation for {action}")
        super().__init__(parent, title, message, confirm=confirm, cancel=_("Cancel"),
                         confirm_variant="danger", confirm_icon=confirm_icon)
        self.cancel_button.setDefault(True)
        self.confirm_button.setDefault(False)
        self.action = action
        self.name = name
        self.reason_edit = QLineEdit()
        self.reason_edit.setMaxLength(MAX_REASON_LENGTH)
        self.reason_edit.setPlaceholderText(_("Shown to the player"))
        self.reason_field = Field(_("Reason (optional)"), self.reason_edit)
        self.body.addWidget(self.reason_field)

    @property
    def reason(self) -> str:
        return self.reason_edit.text().strip()
