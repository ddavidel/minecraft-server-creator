"""Small SQLite file opened on first use (stats history, activity log)."""

from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


class SqliteStore:
    """Thread-safe: one connection per call. Subclasses set :attr:`schema`."""

    schema = ""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._ready = False

    def _upgrade(self, db: sqlite3.Connection) -> None:
        """Change a database created by an older version (after the schema ran)."""

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if not self._ready:
                self.path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(self.path, timeout=5)
            try:
                if not self._ready:
                    connection.executescript(self.schema)
                    self._upgrade(connection)
                    self._ready = True
                with connection:  # commit or rollback
                    yield connection
            finally:
                connection.close()
