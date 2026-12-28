from unittest import mock

import pytest

from mcsc_gui import telemetry
from mcsc_gui.core import activity, external_access, modrinth, overview, players, port_mapping, \
    ports, stats_history, translations
from mcsc_gui.core import server_manager as sm


@pytest.fixture(autouse=True, scope="session")
def _no_stats_database():
    """Tests never write the user's stats history and activity (server_manager configures
    them on import)."""
    previous, previous_activity = stats_history.get_store(), activity.get_store()
    stats_history.configure(None)
    activity.configure(None)
    yield
    stats_history.configure(previous)
    activity.configure(previous_activity)


@pytest.fixture(autouse=True, scope="session")
def _no_telemetry():
    """Tests never send telemetry, nor queue it in the user's folder (the app would send it
    at its next start)."""
    def no_post(*_args, **_kwargs):
        raise AssertionError("a test tried to send data to the internet")

    fake = mock.create_autospec(telemetry.TelemetryClient, instance=True)
    telemetry.get_telemetry_client.cache_clear()
    with mock.patch.object(telemetry, "TelemetryClient", return_value=fake):
        # Cached for the whole process, whoever imported the function: it's never restored,
        # because a background thread may still send an event after the last test
        assert telemetry.get_telemetry_client() is fake
    with mock.patch.object(telemetry.requests, "post", no_post):
        yield


@pytest.fixture(autouse=True)
def _forget_runs():
    yield
    overview.forget()
    sm._quitting = False  # pylint: disable=protected-access
    for state in (sm._old_crash_reports, sm._reached_running):  # pylint: disable=protected-access
        state.clear()


@pytest.fixture(autouse=True)
def _forget_players():
    yield
    players.stop_all()


@pytest.fixture(autouse=True)
def _no_network(monkeypatch, tmp_path):
    """Tests never contact the router or the external services, nor depend on the ports in
    use on this PC."""
    async def no_router(*_args, **_kwargs):
        return None

    def no_requests(*_args, **_kwargs):
        raise AssertionError("a test tried to reach the internet")

    monkeypatch.setattr(port_mapping, "_find_gateway", no_router)
    monkeypatch.setattr(port_mapping, "_journal",
                        port_mapping.Journal(tmp_path / "port_mappings.json"))
    monkeypatch.setattr(external_access.requests, "get", no_requests)
    monkeypatch.setattr(modrinth.requests, "request", no_requests)
    monkeypatch.setattr(ports, "is_port_free", lambda _port, _host=None: True)
    yield
    external_access.reset()
    port_mapping.reset()
    for state in (sm._mapping_reported, sm._run_endpoints):  # pylint: disable=protected-access
        state.clear()


@pytest.fixture(autouse=True)
def _english():
    """Tests read the English texts, whatever the user's language; a test may switch it."""
    translations.set_language("en")
    yield
    translations.set_language("en")
