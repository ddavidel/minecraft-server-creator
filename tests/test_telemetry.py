"""Every event the code sends must be allowed, or it's dropped without anybody noticing."""

import ast
from pathlib import Path
from unittest import mock

import pytest

import mcsc_gui
from mcsc_gui import telemetry
from mcsc_gui.telemetry import ALLOWED_EVENTS

SENDERS = {"send_event", "send_event_async", "send_event_durable", "_send_event",
           "_send_event_in_background"}


def sent_events() -> dict[str, str]:
    """Event names written in the calls that send them, with where they are."""
    found = {}
    for path in Path(mcsc_gui.__file__).parent.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "attr", getattr(node.func, "id", None))
            if name not in SENDERS:
                continue
            values = [*node.args[:1], *(k.value for k in node.keywords if k.arg == "event_name")]
            for value in values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    found[value.value] = f"{path.name}:{node.lineno}"
    return found


def test_every_event_sent_is_allowed():
    events = sent_events()
    assert {"app_start", "server_backup", "addon_added", "whats_new_shown"} <= set(events)
    missing = {name: where for name, where in events.items() if name not in ALLOWED_EVENTS}
    assert not missing, f"add them to ALLOWED_EVENTS in telemetry.py: {missing}"


def test_tests_never_send_real_telemetry():
    """The shared client is fake (see conftest.py) and a real one can't reach the server."""
    assert isinstance(telemetry.get_telemetry_client(), mock.NonCallableMagicMock)
    with pytest.raises(AssertionError):
        telemetry.requests.post(telemetry.TELEMETRY_API, json={})
