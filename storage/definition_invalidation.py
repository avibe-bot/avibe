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

from core.read_attribution import count_logical, track_read_op

if TYPE_CHECKING:
    from storage.db import SqliteInvalidationProbe


_lock = Lock()
_probes: weakref.WeakKeyDictionary[SqliteInvalidationProbe, Path] = weakref.WeakKeyDictionary()


def register(probe: SqliteInvalidationProbe, path: Path) -> None:
    with _lock:
        _probes[probe] = path


class _TrackedCursor(sqlite3.Cursor):
    def close(self) -> None:
        super().close()
        # SQLAlchemy can retain the cursor through the result context after
        # closing it. Only an open statement can pin a snapshot.
        self.connection._handles.discard(self)


_DEFINITION_REVISION_TRIGGERS = frozenset({
    "definition_revisions_replace",
    "definition_revisions_replace_update",
    "definition_revisions_insert",
    "definition_revisions_update",
    "definition_revisions_delete",
})


class DefinitionWriter(sqlite3.Connection):
    definition_path: Path | None = None
    _path: Path | None = None
    _definitions = False
    _unexpected_trigger = False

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

        def authorize(action, table, _column, _database, source):
            if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
                if table and table.lower() == 'run_definitions':
                    owner()._definitions = True
                elif source and source not in _DEFINITION_REVISION_TRIGGERS:
                    owner()._unexpected_trigger = True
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
        if self._path is not None and not args and not kwargs:
            return self._track(super().cursor(factory=_TrackedCursor))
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

    _last_large_commit_mtime: int | None = None

    def _commit_transaction(self) -> None:
        with track_read_op("db_commit") as span:
            super().commit()
        # Only the trailing sample tells us that the delta was large. Compare
        # consecutive qualifying observations on this connection, not every
        # transaction. This is a correlation signal, not a checkpoint count.
        changed = 0
        if span.write_delta >= 1024 * 1024 and self.definition_path is not None:
            try:
                current = self.definition_path.stat().st_mtime_ns
            except OSError:
                self._last_large_commit_mtime = None
            else:
                changed = int(self._last_large_commit_mtime not in (None, current))
                self._last_large_commit_mtime = current
        count_logical("db_commit", commits=1, main_db_mtime_changes=changed)

    _single_definition: tuple[str, int] | None = None

    def note_definition_write(self, definition_id: str, changes_before: int, *, expected_changes: int | None = None) -> None:
        # Called only by the single PK upsert in a fresh transaction. Extra
        # writes (including unexpected trigger effects) invalidate this proof at commit.
        if self._unexpected_trigger:
            self._single_definition = None
            return
        target = changes_before + 1 if expected_changes is None else expected_changes
        self._single_definition = (definition_id, target)

    def rollback(self) -> None:
        self._single_definition = None
        self._unexpected_trigger = False
        super().rollback()

    def commit(self) -> None:
        hint, self._single_definition = self._single_definition, None
        unexpected_trigger, self._unexpected_trigger = self._unexpected_trigger, False
        if not self.in_transaction:
            return super().commit()
        if self._path is None:
            return self._commit_transaction()
        if self._definitions:
            # Authorization happens at prepare time. Reinstalling the callback
            # expires cached statements, including the next identical UPDATE.
            if hint is not None and not unexpected_trigger and self.total_changes == hint[1]:
                self._observed_commit(hint[0])
            else:
                self._commit_transaction()
            super().set_authorizer(self._authorize)
            self._definitions = False
            return
        self._observed_commit(None)

    def _observed_commit(self, definition_id: str | None) -> None:
        if self._handles or self.row_factory is not None:
            return self._commit_transaction()
        with _lock:
            probes = [probe for probe, path in _probes.items() if path == self._path]
        if not probes:
            return self._commit_transaction()
        try:
            before = super().execute('PRAGMA data_version').fetchone()
            clean = [(p, p.clean_version()) for p in probes]
        except sqlite3.Error:
            return self._commit_transaction()
        self._commit_transaction()
        try:
            observed = [(p, old, p.clean_version(require_clean=False)) for p, old in clean if old is not None]
            if before == super().execute('PRAGMA data_version').fetchone():
                for probe, old, current in observed:
                    probe.skip_commit(old, current, definition_id=definition_id)
        except sqlite3.Error:
            # Instrumentation failure must never turn a successful commit into
            # an apparent failure or acknowledge an unknown version.
            pass
