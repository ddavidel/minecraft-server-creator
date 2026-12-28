"""An in-memory Modrinth: projects, versions and files, without network."""

import hashlib
import io
import json
import zipfile
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

EPOCH = datetime(2026, 1, 1, tzinfo=timezone.utc)
CDN = "https://cdn.modrinth.com/data"


def jar(content: str) -> bytes:
    """A small valid ``.jar``."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("fabric.mod.json", json.dumps({"name": content, "version": "1"}))
    return buffer.getvalue()


def sha512(data: bytes) -> str:
    return hashlib.sha512(data).hexdigest()


class FakeResponse:
    def __init__(self, status=200, data=None, content=b""):
        self.status_code, self._data, self._content = status, data, content
        self.ok = status < 400

    def json(self):
        if self._data is None:
            raise ValueError("no JSON")
        return self._data

    def iter_content(self, _size):
        yield self._content

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


class FakeModrinth:
    """Use :meth:`request` in place of ``requests.request``."""

    def __init__(self):
        self.versions: list[dict] = []
        self.files: dict[str, bytes] = {}
        self.calls: list[tuple[str, str, dict]] = []
        self.status: int | None = None  # answer every request with this error

    def add(self, project, number, *, day=0, channel="release", loaders=("fabric",),
            game=("1.21.4",), deps=(), filename=None, extra_file=None):
        """Publish a version; returns the content of its main file."""
        version_id = f"{project}-{number}"
        names = [filename or f"{version_id}.jar"] + ([extra_file] if extra_file else [])
        files = []
        for index, name in enumerate(names):
            data, url = jar(f"{version_id}/{index}"), f"{CDN}/{version_id}/{index}"
            self.files[url] = data
            files.append({"filename": name, "url": url, "size": len(data), "primary": not index,
                          "hashes": {"sha1": "x", "sha512": sha512(data)}})
        self.versions.append({
            "id": version_id, "project_id": project, "version_number": number,
            "version_type": channel, "loaders": list(loaders), "game_versions": list(game),
            "date_published": (EPOCH + timedelta(days=day)).isoformat().replace("+00:00", "Z"),
            "files": files,
            "dependencies": [{"dependency_type": kind, "project_id": p, "version_id": v,
                              "file_name": f} for kind, p, v, f in deps],
        })
        return self.files[files[0]["url"]]

    def request(self, method, url, params=None, json=None, **_kwargs):  # noqa: A002
        path = urlsplit(url).path.removeprefix("/v2/")
        self.calls.append((method, path, params or json or {}))
        if self.status is not None:
            return FakeResponse(self.status)
        if url in self.files:
            return FakeResponse(content=self.files[url])
        return self._answer(path, params or {}, json or {})

    def _answer(self, path, params, body):
        parts = path.split("/")
        if path == "search":
            ids = list(dict.fromkeys(v["project_id"] for v in self.versions))
            hits = [{"project_id": p, "slug": p, "title": p.title(), "author": "someone",
                     "description": f"About {p}", "downloads": 1234567} for p in ids
                    if params["query"] in p]
            start = params["offset"]
            return FakeResponse(data={"hits": hits[start:start + params["limit"]],
                                      "total_hits": len(hits)})
        if path == "projects":
            known = {v["project_id"] for v in self.versions}
            return FakeResponse(data=[{"id": p, "title": p.title()}
                                      for p in loads(params["ids"]) if p in known])
        if parts[0] == "project":
            found = [v for v in self.versions if v["project_id"] == parts[1]]
            if not found:
                return FakeResponse(404)
            return FakeResponse(data=[v for v in found if self._fits(
                v, loads(params["loaders"]), loads(params.get("game_versions", "null")), None)])
        if parts[0] == "version":
            found = [v for v in self.versions if v["id"] == parts[1]]
            return FakeResponse(data=found[0]) if found else FakeResponse(404)
        by_hash = {f["hashes"]["sha512"]: v for v in self.versions for f in v["files"]}
        known = {h: by_hash[h] for h in body["hashes"] if h in by_hash}
        if path == "version_files":
            return FakeResponse(data=known)
        assert path == "version_files/update", path
        answer = {}
        for file_hash, version in known.items():
            fits = [v for v in self.versions if v["project_id"] == version["project_id"]
                    and self._fits(v, body["loaders"], body["game_versions"],
                                   body["version_types"])]
            if fits:
                answer[file_hash] = max(fits, key=lambda v: v["date_published"])
        return FakeResponse(data=answer)

    @staticmethod
    def _fits(version, loaders, games, channels):
        return (bool(set(version["loaders"]) & set(loaders))
                and (games is None or bool(set(version["game_versions"]) & set(games)))
                and (channels is None or version["version_type"] in channels))


loads = json.loads
