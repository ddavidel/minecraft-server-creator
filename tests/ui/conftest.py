import os

# Widget tests run headless (CI and terminals without a display).
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path  # noqa: E402

import pytest  # noqa: E402

from mcsc import PaperServer, ServerConfig, ServerType  # noqa: E402

from mcsc_gui.core.async_bridge import AsyncBridge  # noqa: E402
from mcsc_gui.ui import tasks  # noqa: E402
from mcsc_gui.ui.invoke import install_invoker  # noqa: E402


@pytest.fixture(autouse=True)
def _ui_setup(qapp):
    from mcsc_gui.ui.theme.qss import build_stylesheet  # pylint: disable=import-outside-toplevel

    install_invoker()
    qapp.setStyleSheet(build_stylesheet())
    yield


@pytest.fixture
def bridge():
    """A running bridge wired into ui.tasks (no toasts)."""
    b = AsyncBridge()
    b.start()
    tasks.configure(b, None)
    yield b
    b.shutdown()
    tasks.configure(None, None)


@pytest.fixture
def host(qtbot):
    from PySide6.QtWidgets import QWidget  # pylint: disable=import-outside-toplevel

    from shiboken6 import delete, isValid  # pylint: disable=import-outside-toplevel

    widget = QWidget()
    widget.resize(1100, 760)
    qtbot.addWidget(widget)
    widget.show()
    yield widget
    # Destroy it (and its dialogs) now: deleteLater alone leaves it to the garbage
    # collector, and a fade animation still running could then fire during a later
    # test, on a dialog whose Python object is already gone.
    if isValid(widget):
        delete(widget)


@pytest.fixture
def make_server(tmp_path: Path):
    def make(server_id="srv", name="Test", eula=True):
        path = tmp_path / server_id
        path.mkdir(parents=True, exist_ok=True)
        if eula:
            (path / "eula.txt").write_text("eula=true\n", encoding="utf-8")
        return PaperServer(ServerConfig(name, "1.21.4", ServerType.PAPER, ram_gb=2,
                                        id=server_id, path=path))
    return make


@pytest.fixture(autouse=True)
def _no_java_probe():
    """Pages never run Java nor read the Mojang manifest: a fixed Java status."""
    from unittest import mock  # pylint: disable=import-outside-toplevel

    from mcsc_gui.core import server_manager as sm  # pylint: disable=import-outside-toplevel

    def status(server):
        java_path = server.config.java_path
        return sm.JavaStatus(sm.java_mode(java_path), java_path, 21, None)

    with mock.patch.object(sm, "java_status", side_effect=status) as patched:
        yield patched
