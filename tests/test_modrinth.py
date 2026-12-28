"""The Modrinth client: requests, errors, downloads."""

import dataclasses
import json

import pytest
import requests

from mcsc_gui.core import modrinth
from mcsc_gui.core import server_manager as sm

from fake_modrinth import FakeModrinth, FakeResponse


@pytest.fixture
def api(monkeypatch):
    fake = FakeModrinth()
    monkeypatch.setattr(modrinth.requests, "request", fake.request)
    return fake


def answer(monkeypatch, response):
    def request(*_args, **_kwargs):
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(modrinth.requests, "request", request)


def test_search(api):
    api.add("lithium", "1")
    page = modrinth.search(" lith ", [["project_type:mod"]], offset=0, limit=5)
    assert page.total == 1
    assert page.projects[0].title == "Lithium" and page.projects[0].downloads == 1234567
    params = api.calls[0][2]
    assert params["query"] == "lith" and params["index"] == "relevance"
    assert json.loads(params["facets"]) == [["project_type:mod"]]


def test_empty_search_shows_the_most_downloaded(api):
    modrinth.search("  ", [])
    assert api.calls[0][2]["index"] == "downloads"


def test_versions_newest_first(api):
    api.add("a", "1", day=1)
    api.add("a", "3", day=3)
    api.add("a", "2", day=2)
    versions = modrinth.project_versions("a", ["fabric"], "1.21.4")
    assert [v.number for v in versions] == ["3", "2", "1"]
    assert versions[0].main_file.filename == "a-3.jar"


def test_requests_identify_the_app(monkeypatch):
    sent = {}

    def request(_method, _url, headers=None, **_kwargs):
        sent.update(headers)
        return FakeResponse(data={"hits": [], "total_hits": 0})

    monkeypatch.setattr(modrinth.requests, "request", request)
    modrinth.search("", [])
    assert sent["User-Agent"].startswith("minecraft-server-creator/")


def test_nothing_to_ask_sends_nothing(api):
    assert modrinth.versions_by_hash([]) == {} and modrinth.project_titles([]) == {}
    assert modrinth.latest_by_hash([], ["fabric"], "1.21.4", ["release"]) == {}
    assert api.calls == []


@pytest.mark.parametrize("response, error, message", [
    (FakeResponse(404), modrinth.ModrinthNotFoundError, "not on Modrinth anymore"),
    (FakeResponse(410), modrinth.ModrinthRetiredError, "update MCSC"),
    (FakeResponse(429), modrinth.ModrinthRateLimitError, "Too many requests"),
    (FakeResponse(503), modrinth.ModrinthError, "not working right now"),
    (FakeResponse(200), modrinth.ModrinthError, "not working right now"),  # not JSON
    (FakeResponse(data={"unexpected": 1}), modrinth.ModrinthError, "not working right now"),
    (requests.ConnectionError(), modrinth.ModrinthOfflineError, "Can't reach Modrinth"),
    (requests.Timeout(), modrinth.ModrinthOfflineError, "Can't reach Modrinth"),
])
def test_errors(monkeypatch, response, error, message):
    answer(monkeypatch, response)
    with pytest.raises(error) as info:
        modrinth.version("x")
    assert message in sm.error_message(info.value)


# ------------------------------------------------------------------ download


def main_file(api):
    api.add("a", "1")
    return modrinth.version("a-1").main_file


def test_download(api, tmp_path):
    file = main_file(api)
    path = modrinth.download(file, tmp_path)
    assert path.name == "a-1.jar" and modrinth.file_hash(path) == file.sha512


@pytest.mark.parametrize("change", [
    {"sha512": "0" * 128},
    {"size": 3},
    {"url": "https://example.com/a.jar"},
    {"url": "http://cdn.modrinth.com/a.jar"},
    {"filename": "../a.jar"},
    {"filename": "a.jar:stream.jar"},
    {"filename": "a.exe"},
])
def test_download_refuses_unexpected_files(api, tmp_path, change):
    file = dataclasses.replace(main_file(api), **change)
    with pytest.raises(modrinth.ModrinthDownloadError):
        modrinth.download(file, tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_connection_lost_while_downloading(api, monkeypatch, tmp_path):
    file = main_file(api)
    response = FakeResponse()

    def broken(_size):
        yield b"x"
        raise requests.exceptions.ChunkedEncodingError()

    response.iter_content = broken
    answer(monkeypatch, response)
    with pytest.raises(modrinth.ModrinthOfflineError):
        modrinth.download(file, tmp_path)
    assert list(tmp_path.iterdir()) == []
