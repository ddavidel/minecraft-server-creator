"""
Client of the Modrinth API (https://docs.modrinth.com): search, versions, downloads.

Plain blocking functions without Qt nor servers: which project fits a server is
decided in :mod:`mcsc_gui.core.addon_catalog`. Modrinth is contacted only when the
user asks for it (see the README privacy policy).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import requests

from mcsc_gui.config import settings as mcssettings
from mcsc_gui.core.external_access import request_headers

logger = logging.getLogger(__name__)

TIMEOUT = 15.0
DOWNLOAD_TIMEOUT = 30.0
DOWNLOAD_HOST = "cdn.modrinth.com"
HASH = "sha512"
_CHUNK = 64 * 1024
# Characters that can't be in a Windows file name (":" would open an alternate stream)
_UNSAFE_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


class ModrinthError(Exception):
    """Modrinth can't be used now, or gave an unexpected answer."""


class ModrinthOfflineError(ModrinthError):
    """No answer: offline or timeout."""


class ModrinthRateLimitError(ModrinthError):
    """Too many requests from this address."""


class ModrinthNotFoundError(ModrinthError):
    """The project or version doesn't exist (anymore)."""


class ModrinthRetiredError(ModrinthError):
    """This version of the API was turned off: the app has to be updated."""


class ModrinthDownloadError(ModrinthError):
    """The file can't be downloaded, or isn't the one Modrinth describes."""


class Channel(StrEnum):
    RELEASE = "release"
    BETA = "beta"
    ALPHA = "alpha"


@dataclass(frozen=True)
class Project:
    """A search result."""

    id: str
    slug: str
    title: str
    author: str
    description: str
    downloads: int


@dataclass(frozen=True)
class SearchPage:
    projects: tuple[Project, ...]
    total: int


@dataclass(frozen=True)
class VersionFile:
    filename: str
    url: str
    size: int
    sha512: str
    primary: bool = False


@dataclass(frozen=True)
class Dependency:
    type: str
    """``required``, ``optional``, ``incompatible`` or ``embedded``."""
    project_id: str | None = None
    version_id: str | None = None
    filename: str | None = None


@dataclass(frozen=True)
class ProjectVersion:
    id: str
    project_id: str
    number: str
    channel: Channel
    published: datetime
    loaders: frozenset[str]
    game_versions: frozenset[str]
    files: tuple[VersionFile, ...]
    dependencies: tuple[Dependency, ...] = ()

    @property
    def main_file(self) -> VersionFile | None:
        """The ``.jar`` to install: the primary one, else the first."""
        jars = [f for f in self.files if f.filename.lower().endswith(".jar")]
        return next((f for f in jars if f.primary), jars[0] if jars else None)


# ------------------------------------------------------------------- requests


def _send(method: str, url: str, **kwargs: Any) -> requests.Response:
    try:
        response = requests.request(method, url, headers=request_headers(), **kwargs)
    except (requests.ConnectionError, requests.Timeout) as e:
        raise ModrinthOfflineError(type(e).__name__) from e
    except requests.RequestException as e:
        raise ModrinthError(type(e).__name__) from e
    status = response.status_code
    if response.ok:
        return response
    response.close()
    error = {404: ModrinthNotFoundError, 410: ModrinthRetiredError,
             429: ModrinthRateLimitError}.get(status, ModrinthError)
    raise error(f"HTTP {status}")


def _call(method: str, path: str, **kwargs: Any) -> Any:
    response = _send(method, f"{mcssettings.MODRINTH_API}/{path}", timeout=TIMEOUT, **kwargs)
    try:
        return response.json()
    except ValueError as e:
        raise ModrinthError("not a JSON answer") from e


def _parsed(parse, data: Any) -> Any:
    """``parse(data)``, with any surprise in the answer reported as :class:`ModrinthError`."""
    try:
        return parse(data)
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise ModrinthError(f"unexpected answer: {e!r}") from e


def _version(data: dict[str, Any]) -> ProjectVersion:
    return ProjectVersion(
        id=data["id"],
        project_id=data["project_id"],
        number=str(data["version_number"]),
        channel=Channel(data["version_type"]),
        published=datetime.fromisoformat(data["date_published"]),
        loaders=frozenset(data["loaders"]),
        game_versions=frozenset(data["game_versions"]),
        files=tuple(VersionFile(f["filename"], f["url"], int(f["size"]), f["hashes"][HASH].lower(),
                                bool(f.get("primary"))) for f in data["files"]),
        dependencies=tuple(Dependency(d["dependency_type"], d.get("project_id"),
                                      d.get("version_id"), d.get("file_name"))
                           for d in data.get("dependencies") or ()),
    )


# ------------------------------------------------------------------------ API


def search(query: str, facets: list[list[str]], *, offset: int = 0,
           limit: int = 20) -> SearchPage:
    """Projects matching ``query`` (the most downloaded ones if it's empty)."""
    query = query.strip()
    data = _call("GET", "search", params={
        "query": query,
        "facets": json.dumps(facets),
        "index": "relevance" if query else "downloads",
        "offset": offset,
        "limit": limit,
    })
    return _parsed(lambda d: SearchPage(tuple(
        Project(hit["project_id"], hit.get("slug") or hit["project_id"], hit["title"],
                hit.get("author") or "", hit.get("description") or "",
                int(hit.get("downloads") or 0))
        for hit in d["hits"]), int(d["total_hits"])), data)


def project_versions(project_id: str, loaders: Iterable[str],
                     game_version: str | None = None) -> list[ProjectVersion]:
    """Versions of a project for any of ``loaders`` (and ``game_version``), newest first."""
    params = {"loaders": json.dumps(list(loaders)), "include_changelog": "false"}
    if game_version is not None:
        params["game_versions"] = json.dumps([game_version])
    data = _call("GET", f"project/{quote(project_id, safe='')}/version", params=params)
    versions = _parsed(lambda d: [_version(v) for v in d], data)
    return sorted(versions, key=lambda v: v.published, reverse=True)


def version(version_id: str) -> ProjectVersion:
    return _parsed(_version, _call("GET", f"version/{quote(version_id, safe='')}"))


def project_titles(project_ids: Iterable[str]) -> dict[str, str]:
    """``{project id: title}`` (projects that don't exist are missing)."""
    ids = sorted(set(project_ids))
    if not ids:
        return {}
    data = _call("GET", "projects", params={"ids": json.dumps(ids)})
    return _parsed(lambda d: {p["id"]: p["title"] for p in d}, data)


def versions_by_hash(hashes: Iterable[str]) -> dict[str, ProjectVersion]:
    """``{sha512: version}`` of the files Modrinth knows (the others are missing)."""
    hashes = sorted(set(hashes))
    if not hashes:
        return {}
    data = _call("POST", "version_files", json={"hashes": hashes, "algorithm": HASH})
    return _parsed(lambda d: {h: _version(v) for h, v in d.items() if v}, data)


def latest_by_hash(hashes: Iterable[str], loaders: Iterable[str], game_version: str,
                   channels: Iterable[Channel]) -> dict[str, ProjectVersion]:
    """``{sha512: latest version}`` of the files' projects that fits the filters.

    The latest matching version may be **older** than the file: compare the dates.
    """
    hashes = sorted(set(hashes))
    if not hashes:
        return {}
    data = _call("POST", "version_files/update", json={
        "hashes": hashes, "algorithm": HASH, "loaders": list(loaders),
        "game_versions": [game_version], "version_types": [str(c) for c in channels],
    })
    return _parsed(lambda d: {h: _version(v) for h, v in d.items() if v}, data)


# ---------------------------------------------------------------------- files


def file_hash(path: str | Path) -> str:
    """SHA-512 of a file, the way Modrinth identifies it."""
    with open(path, "rb") as file:
        return hashlib.file_digest(file, HASH).hexdigest()


def download(file: VersionFile, folder: Path) -> Path:
    """Download ``file`` into ``folder`` and check its size and SHA-512.

    Raises :class:`ModrinthError`; nothing is left in ``folder`` then.
    """
    url = urlsplit(file.url)
    if url.scheme != "https" or url.hostname != DOWNLOAD_HOST:
        raise ModrinthDownloadError(f"unexpected download address: {url.hostname}")
    if _UNSAFE_NAME.search(file.filename) or not file.filename.lower().endswith(".jar"):
        raise ModrinthDownloadError(f"unsafe file name: {file.filename!r}")
    target = folder / file.filename
    digest, size = hashlib.new(HASH), 0
    try:
        with _send("GET", file.url, timeout=DOWNLOAD_TIMEOUT, stream=True) as response, \
                open(target, "wb") as out:
            for chunk in response.iter_content(_CHUNK):
                size += len(chunk)
                if size > file.size:
                    raise ModrinthDownloadError(f"{file.filename!r} is bigger than expected")
                digest.update(chunk)
                out.write(chunk)
        if digest.hexdigest() != file.sha512:
            raise ModrinthDownloadError(f"{file.filename!r} doesn't match its SHA-512")
    except requests.RequestException as e:  # connection lost while reading
        target.unlink(missing_ok=True)
        raise ModrinthOfflineError(type(e).__name__) from e
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    logger.info(f"Downloaded {file.filename!r} from Modrinth")
    return target
