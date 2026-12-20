"""Exclude only proven unrelated, local WAL commits from definition probes.

SQLite's data_version is connection-local and coalesces commits. Comparing a
count of writes (or indexed timestamps) would lose external edits. Instead take
two nested observations: the persistent reader sees our commit; the writer sees
*only other* commits. Never advance a reader that was already dirty or if the
writer saw another commit in that interval. Unknown writers stay conservative.
"""
from __future__ import annotations

import sqlite3
import weakref
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from storage.db import SqliteInvalidationProbe


_lock = Lock()
_probes: weakref.WeakKeyDictionary[SqliteInvalidationProbe, Path] = weakref.WeakKeyDictionary()


def register(probe: SqliteInvalidationProbe, path: Path) -> None:
    with _lock:
        _probes[probe] = path


class DefinitionWriter(sqlite3.Connection):
    definition_path: Path | None = None
    _path: Path | None = None
    _definitions = False

    def observe_definitions(self) -> None:
        # Install only on checkout in a process actually hosting mirrors. No
        # per-statement callback for CLI, migration or ordinary reader engines.
        path = self.definition_path
        if path is None or self._path is not None or not _probes:
            return
        with _lock:
            if path not in _probes.values():
                return
        self._path = path
        self._handles = weakref.WeakSet()
        owner = weakref.ref(self)

        def authorize(action, table, _column, _database, _source):
            if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
                if table and table.lower() == 'run_definitions':
                    owner()._definitions = True
            return sqlite3.SQLITE_OK

        self._authorize = authorize
        super().set_authorizer(authorize)

    def set_authorizer(self, authorizer_callback, /):
        # Never override another consumer's filter.
        self.definition_path = self._path = None
        super().set_authorizer(authorizer_callback)

    def _track(self, cursor):
        # A live SELECT can pin the writer's pre-commit snapshot even after
        # commit(). Its data_version would not yet see a racing external edit.
        if self._path is not None:
            self._handles.add(cursor)
        return cursor

    def cursor(self, *args, **kwargs):
        return self._track(super().cursor(*args, **kwargs))

    def execute(self, *args, **kwargs):
        return self._track(super().execute(*args, **kwargs))

    def executemany(self, *args, **kwargs):
        return self._track(super().executemany(*args, **kwargs))

    def executescript(self, *args, **kwargs):
        return self._track(super().executescript(*args, **kwargs))

    def blobopen(self, *args, **kwargs):
        self.definition_path = self._path = None
        return super().blobopen(*args, **kwargs)

    def commit(self) -> None:
        if self._path is None or not self.in_transaction:
            return super().commit()
        if self._definitions:
            # Authorization happens at prepare time. Reinstalling the callback
            # expires cached statements, including the next identical UPDATE.
            super().commit()
            super().set_authorizer(self._authorize)
            self._definitions = False
            return
        if self._handles or self.row_factory is not None:
            return super().commit()
        with _lock:
            probes = [probe for probe, path in _probes.items() if path == self._path]
        if not probes:
            return super().commit()
        try:
            before = super().execute('PRAGMA data_version').fetchone()
            clean = [(p, p.clean_version()) for p in probes]
        except sqlite3.Error:
            return super().commit()
        super().commit()
        try:
            observed = [(p, old, p.clean_version(require_clean=False)) for p, old in clean if old is not None]
            if before == super().execute('PRAGMA data_version').fetchone():
                for probe, old, current in observed:
                    probe.skip_commit(old, current)
        except sqlite3.Error:
            # Instrumentation failure must never turn a successful commit into
            # an apparent failure or acknowledge an unknown version.
            pass
