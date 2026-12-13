"""Add and remove mods/plugins from the UI: file dialog, confirmations and toasts."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path

from PySide6.QtWidgets import QFileDialog, QWidget

from mcsc import Addon, AddonKind, MinecraftServer

from mcsc_gui.core import server_manager as sm
from mcsc_gui.core.translations import translate as _
from mcsc_gui.ui import tasks
from mcsc_gui.ui.tasks import run_task
from mcsc_gui.ui.widgets.addon_list import display_name
from mcsc_gui.ui.widgets.overlay_dialog import MessageDialog

def _is_plugin(server: MinecraftServer) -> bool:
    return sm.addon_kind(server) is AddonKind.PLUGIN


def add_label(server: MinecraftServer) -> str:
    """Text of the "add" button: "Add mods" or "Add plugins"."""
    return _("Add plugins") if _is_plugin(server) else _("Add mods")


def pick_jars(parent: QWidget, server: MinecraftServer) -> list[str]:
    """Native dialog to choose one or more ``.jar`` files."""
    paths, _filter = QFileDialog.getOpenFileNames(
        parent, add_label(server), str(Path.home()), _("Java archives") + " (*.jar)",
    )
    return list(paths)


class ReplaceAddonDialog(MessageDialog):
    """A file with the same name is installed. ``accepted`` = replace, ``rejected`` = skip."""

    def __init__(self, parent: QWidget, server: MinecraftServer, filename: str) -> None:
        title = _("Replace plugin?") if _is_plugin(server) else _("Replace mod?")
        super().__init__(
            parent, title,
            _("'{file}' is already installed. Replace it with the new file?", file=filename),
            confirm=_("Replace"), cancel=_("Skip"), confirm_icon="restart",
            cancel_icon="close",
        )
        self.filename = filename


class RemoveAddonDialog(MessageDialog):
    """Asks to confirm deleting a mod/plugin. ``accepted`` means "remove it"."""

    def __init__(self, parent: QWidget, server: MinecraftServer, addon: Addon) -> None:
        if _is_plugin(server):
            title = _("Remove plugin?")
            message = _("'{file}' will be deleted from the server. Its configuration and data "
                        "folder are kept.", file=addon.filename)
        else:
            title = _("Remove mod?")
            message = _("'{file}' will be deleted from the server.", file=addon.filename)
        message += "\n\n" + _("This can't be undone. The change applies the next time the "
                              "server starts.")
        super().__init__(parent, title, message, confirm=_("Remove"), cancel=_("Cancel"),
                         confirm_variant="danger", confirm_icon="delete")
        self.cancel_button.setDefault(True)
        self.confirm_button.setDefault(False)
        self.server = server
        self.addon = addon


def conflicts(server: MinecraftServer, paths: Iterable[str | Path]) -> list[str]:
    """File names of ``paths`` that are already installed (case-insensitive, like Windows)."""
    installed = {addon.filename.casefold() for addon in sm.list_addons(server)}
    return [Path(p).name for p in paths if Path(p).name.casefold() in installed]


def add(parent: QWidget, server: MinecraftServer, paths: Iterable[str | Path], *,
        disable: Iterable[QWidget] = (),
        on_done: Callable[[sm.AddResult], None] | None = None) -> None:
    """Add the files ``paths``, asking first whether to replace each one already installed."""
    paths = [str(p) for p in paths]
    if not paths:
        return
    disable = list(disable)
    pending = conflicts(server, paths)
    replace: set[str] = set()

    def ask_next() -> None:
        if not pending:
            _copy(server, paths, replace, disable, on_done)
            return
        filename = pending.pop(0)
        dialog = ReplaceAddonDialog(parent, server, filename)
        dialog.accepted.connect(lambda: replace.add(filename))
        dialog.closed.connect(ask_next)  # after accept or reject (Skip, Esc)
        dialog.open()

    ask_next()


def _copy(server: MinecraftServer, paths: list[str], replace: set[str],
          disable: list[QWidget], on_done: Callable[[sm.AddResult], None] | None) -> None:
    def done(result: sm.AddResult) -> None:
        report(server, result)
        if on_done is not None:
            on_done(result)

    run_task(sm.add_addons(server, paths, overwrite=lambda name: name in replace),
             disable=disable, on_success=done)


def added_message(server: MinecraftServer, count: int) -> str:
    """ "2 mods added", "1 plugin added"..."""
    if _is_plugin(server):
        return _("1 plugin added") if count == 1 else _("{count} plugins added", count=count)
    return _("1 mod added") if count == 1 else _("{count} mods added", count=count)


def report(server: MinecraftServer, result: sm.AddResult) -> None:
    """Toasts with the outcome of an add: what was added, and every file that wasn't."""
    toasts = tasks.toasts()
    if toasts is None:
        return
    if result.added:
        toasts.success(added_message(server, len(result.added)))
    for filename, error in result.failed:
        toasts.error(_("'{file}' was not added: {error}", file=filename, error=error))


def confirm_remove(parent: QWidget, server: MinecraftServer, addon: Addon) -> None:
    dialog = RemoveAddonDialog(parent, server, addon)
    dialog.accepted.connect(lambda: remove(server, addon))
    dialog.open()


def remove(server: MinecraftServer, addon: Addon) -> None:
    run_task(sm.remove_addon(server, addon.filename),
             success=_("'{name}' removed", name=display_name(addon)))
