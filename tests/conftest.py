import pytest

from mcsc_gui.core import external_access, players, port_mapping, ports, stats_history, \
    translations
from mcsc_gui.core import server_manager as sm


@pytest.fixture(autouse=True, scope="session")
def _no_stats_database():
    """Tests never write the user's stats history (server_manager configures it on import)."""
    previous = stats_history.get_store()
    stats_history.configure(None)
    yield
    stats_history.configure(previous)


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
