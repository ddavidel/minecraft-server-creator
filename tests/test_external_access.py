"""Public address and reachability check (answers as recorded from the real services)."""

import logging

import pytest
import requests

from mcsc_gui.core import external_access as ea
from mcsc_gui.core.external_access import Reachability

IP = "93.184.216.34"
ONLINE = ('{"online":true,"host":"93.184.216.34","port":25565,"eula_blocked":false,'
          '"players":{"online":1,"max":20,"list":[]}}')
OFFLINE = '{"online":false,"host":"93.184.216.34","port":25565,"eula_blocked":false,"srv_record":null}'


@pytest.fixture
def web(monkeypatch):
    """Answers for requests.get, and the calls made."""
    class Web:
        body, status, headers, error = IP, 200, {}, None
        calls = []

        def get(self, url, **kwargs):
            self.calls.append((url, kwargs))
            if self.error:
                raise self.error
            response = requests.Response()
            response.status_code = self.status
            response._content = self.body.encode()  # pylint: disable=protected-access
            response.headers.update(self.headers)
            return response

    fake = Web()
    fake.calls = []
    monkeypatch.setattr(ea.requests, "get", fake.get)
    return fake


async def test_public_ip_is_cached(web):
    assert ea.known_public_ip() is None
    assert await ea.public_ip() == IP == await ea.public_ip()
    assert len(web.calls) == 1 and web.calls[0][1]["timeout"] == 5
    assert ea.known_public_ip() == IP
    await ea.public_ip(refresh=True)
    assert len(web.calls) == 2


@pytest.mark.parametrize("body, status", [
    ("<html>", 200), ("192.168.1.1", 200), ("", 200), ("2001:db8::1", 200), (IP, 503)])
async def test_invalid_public_ip(web, body, status):
    web.body, web.status = body, status
    with pytest.raises(ea.PublicIpError):
        await ea.public_ip()
    assert ea.known_public_ip() is None


@pytest.mark.parametrize("body, status, expected", [
    (ONLINE, 200, Reachability.REACHABLE), (OFFLINE, 200, Reachability.UNREACHABLE),
    (OFFLINE, 500, Reachability.UNKNOWN), ("{}", 200, Reachability.UNKNOWN),
    ("oops", 200, Reachability.UNKNOWN), ("[]", 200, Reachability.UNKNOWN),
    ('{"online":"no"}', 200, Reachability.UNKNOWN)])
async def test_check(web, body, status, expected):
    web.body, web.status = body, status
    assert (await ea.check(IP, 25570)).state is expected
    url, options = web.calls[0]
    assert url == f"https://api.mcstatus.io/v2/status/java/{IP}:25570"
    assert options["params"] == {"query": "false"}
    assert options["headers"]["User-Agent"].startswith("minecraft-server-creator/")


async def test_network_error_is_unknown_and_never_logs_the_address(web, caplog):
    web.error = requests.ConnectionError(f"can't reach {IP}")
    with caplog.at_level(logging.DEBUG):
        assert (await ea.check(IP, 25565)).state is Reachability.UNKNOWN
        with pytest.raises(ea.PublicIpError) as error:
            await ea.public_ip()
    assert IP not in caplog.text and IP not in str(error.value)


@pytest.mark.parametrize("header, wait", [("46", 46), ("1", 5), (None, 5), ("x", 5)])
async def test_wait_before_the_next_check(web, header, wait):
    web.body = OFFLINE
    web.headers = {} if header is None else {"X-Cache-Time-Remaining": header}
    await ea.check_server("srv", IP, 25565)
    assert wait - 1 < ea.check_wait("srv") <= wait
    ea.forget_check("srv")  # the port was opened: the service still repeats its answer
    assert ea.last_check("srv") is None and ea.check_wait("srv") > wait - 1
