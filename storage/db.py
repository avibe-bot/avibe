from __future__ import annotations

import logging
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from threading import RLock
from typing import Callable, TypeVar

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import URL
from sqlalchemy.exc import DBAPIError, OperationalError

from config import paths
from storage import loop_writers

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

#: Pauses between the attempts of ``retry_sqlite_write``: three attempts in all.
SQLITE_WRITE_RETRY_DELAYS = (0.05, 0.1)
_SQLITE_BUSY = 5


def escape_sql_like(value: str) -> str:
    """Escape the LIKE/ILIKE metacharacters in *value* for use with ``escape="\\"``.

    Backslash first (so the escapes we add aren't re-escaped), then the two
    wildcards ``%`` and ``_`` — a literal one in a user query must match itself,
    not widen the pattern. Shared by every LIKE-based search (session title +
    message content) so the escaping can't drift between call sites.
    """
    return str(value).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class RegistryPathError(RuntimeError):
    """Typed diagnostic, never permission to remove or repair a file."""

    def __init__(self, reason: str, path: Path, detail: str):
        super().__init__(detail)
        self.reason = reason
        self.path = path


def inspect_registry_path(path: Path, *, require_link_target: bool) -> Path:
    return _inspect_registry(path, require_link_target=require_link_target)[0]


def _inspect_registry(path: Path, *, require_link_target: bool) -> tuple[Path, os.stat_result | None]:
    """Keep the positive stat from this selection, before resolving aliases."""
    path = path.expanduser()
    missing = False
    try:
        info = path.stat()
        empty = info.st_size == 0
    except FileNotFoundError:
        info = None
        missing = empty = True
        # Released OFF startup follows a clean link to create its target.
        if require_link_target and any(
            part.is_symlink() and not part.exists() for part in (path, *path.parents)
        ):
            raise RegistryPathError('registry_link_target_missing', path, 'Registry link target is missing') from None
    resolved = path.resolve()
    if empty and require_link_target:
        # A crash in the first transaction can leave the original empty main
        # and its rollback journal. SQLite owns recovery of that pair. With no
        # main, no journal can be attributed; WAL/SHM also do not identify an
        # empty main as their original database. Do not open or unlink them.
        suffixes = ("-wal", "-shm", "-journal") if missing else ("-wal", "-shm")
        recovery = sorted({p.name + s for p in (path, resolved) for s in suffixes if os.path.lexists(str(p) + s)})
        if recovery:
            raise RegistryPathError(
                'registry_recovery_files_present', path,
                f"Cannot initialize {path.name}: SQLite recovery files present ({', '.join(recovery)}). "
                "Stop all Avibe processes and preserve the state directory. Recover the matching database and its "
                "files together, or set the directory aside and select a new empty home for an intentional reset."
            )
    return resolved, info


def resolve_sqlite_path(db_path: Path | None = None) -> Path:
    from core import device_channel_release
    from storage.migrations import IncompatibleDatabaseRevisionError

    try:
        return inspect_registry_path(db_path or paths.get_sqlite_state_path(),
                                     require_link_target=device_channel_release.SHIPS_V1)
    except RegistryPathError as exc:
        # Keep ordinary store callers' public compatibility exception.
        raise IncompatibleDatabaseRevisionError(str(exc)) from exc


def sqlite_url(db_path: Path | None = None) -> str:
    path = resolve_sqlite_path(db_path)
    return URL.create("sqlite", database=str(path)).render_as_string(hide_password=False)


class RegistryBinding:
    """One selection, including the first observed identity. Never reselect on checkout."""

    def __init__(self, original: Path):
        self.original = original.expanduser().absolute()
        self.path, info = self._inspect()
        self.identity = (info.st_dev, info.st_ino) if info is not None else None

    def _inspect(self):
        from storage.migrations import IncompatibleDatabaseRevisionError

        try:
            return _inspect_registry(self.original, require_link_target=True)
        except RegistryPathError as exc:
            raise IncompatibleDatabaseRevisionError(str(exc)) from exc

    def check(self):
        from storage.migrations import IncompatibleDatabaseRevisionError

        path, info = self._inspect()
        identity = (info.st_dev, info.st_ino) if info is not None else None
        if path != self.path or identity != self.identity:
            raise IncompatibleDatabaseRevisionError('Registry path or identity changed since selection')
        return info

    def open_writer(self, connect, *, allow_create=False, **kwargs):
        from storage.lock import MigrationFileLock, migration_lock_path_for
        from storage.migrations import IncompatibleDatabaseRevisionError

        if self.identity is None:
            if not allow_create:
                raise IncompatibleDatabaseRevisionError('Registry was not present at selection')
            with MigrationFileLock(migration_lock_path_for(self.path), timeout_seconds=None):
                self.check()
                if self.identity is None:
                    fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    try:
                        info = os.fstat(fd)
                        self.identity = (info.st_dev, info.st_ino)
                    finally:
                        os.close(fd)
        self.check()
        return connect(self.path.as_uri() + '?mode=rw', **{**kwargs, 'uri': True})


def bind_registry_engine(engine, binding, *, allow_create):
    @event.listens_for(engine, 'do_connect')
    def open_bound(dialect, _record, args, kwargs):
        return binding.open_writer(dialect.connect, allow_create=allow_create, **kwargs)


def create_sqlite_engine(db_path: Path | None = None, *, read_only: bool = False) -> Engine:
    return _create_sqlite_engine(db_path, read_only=read_only)


def _create_sqlite_engine(db_path, *, read_only, binding=None) -> Engine:
    """Open normal state, or existing state without creation or journal changes."""
    from core import device_channel_release

    original = db_path or paths.get_sqlite_state_path()
    if binding is None and device_channel_release.SHIPS_V1 and not read_only:
        binding = RegistryBinding(original)
    path = binding.path if binding is not None else resolve_sqlite_path(original)
    if binding is not None:
        observed = binding.check()
    else:
        try:
            observed = path.stat()
        except FileNotFoundError:
            observed = None
    if observed is not None and observed.st_size:
        # Explicit-path stores also use this factory, sometimes without the
        # importer. Reject incompatible epochs before even changing WAL mode.
        from storage.migrations import alembic_config, preflight_database, preflight_for_write

        identity = (observed.st_dev, observed.st_ino)
        with _cached_engine_lock:
            checked = _checked_sqlite_paths.get(path)
        if checked != identity:
            try:
                if binding is not None:
                    cfg = alembic_config(original, binding=binding)
                    decision = preflight_for_write(path, cfg=cfg)
                else:
                    decision = preflight_database(path, read_only=True) if read_only else preflight_for_write(path)
            except sqlite3.Error as exc:
                # Factory callers already handle SQLAlchemy's DBAPI error
                # hierarchy. Preserve it when the earlier raw-SQLite admission
                # check observes corruption, busy state or a missing table.
                raise DBAPIError.instance(
                    "SQLite compatibility preflight", None, exc, sqlite3.Error, hide_parameters=True,
                ) from exc
            # Do not memoize pending copy-backed upgrades: a read-only open
            # must not authorize the later writer, and capacity is not stable.
            if decision.backup_revisions is None or decision.compatible_open or decision.skip_snapshot:
                with _cached_engine_lock:
                    _checked_sqlite_paths[path] = identity
    if not read_only:
        path.parent.mkdir(parents=True, exist_ok=True)
    # ``hide_parameters`` keeps bound values out of ``str(exc)`` on every
    # SQLAlchemy error. Those values are the user's identity and access-control
    # data -- emails, subjects, instance and scope ids, serialized authorization
    # claims -- and any caller that logs a database failure with a traceback
    # otherwise writes them into the unrotated service log. Owning it here rather
    # than at each log site is what makes that true for callers not yet written:
    # this is the only ``create_engine`` in the codebase, so every engine
    # inherits it. The statement text, the traceback, and the underlying sqlite3
    # error all survive, which is what a diagnostic actually needs.
    url = (
        URL.create("sqlite", database=path.as_uri(), query={"mode": "ro", "uri": "true"})
        if read_only else sqlite_url(path)
    )
    # Every connection is a ``CensusConnection`` so the loop-writer census (#2710)
    # can time a loop transaction to the end of SQLite's own commit.
    engine = create_engine(
        url,
        future=True,
        hide_parameters=True,
        connect_args={"factory": loop_writers.CensusConnection},
    )

    if binding is not None:
        bind_registry_engine(engine, binding, allow_create=True)

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragmas(dbapi_connection, _connection_record) -> None:
        from storage.device_migration_target import check_connection_cut

        # The engine may outlive the factory's inode memo. Inspect the newly
        # opened handle before changing its journal mode or exposing it.
        dbapi_connection.execute('BEGIN')
        try:
            check_connection_cut(dbapi_connection, path)
        finally:
            dbapi_connection.rollback()
        cursor = dbapi_connection.cursor()
        if read_only:
            cursor.execute("PRAGMA query_only = ON")
        else:
            with loop_writers.track_autocommit_write(dbapi_connection):
                cursor.execute("PRAGMA journal_mode = WAL")
        cursor.execute("PRAGMA foreign_keys = ON")
        cursor.execute("PRAGMA busy_timeout = 5000")
        cursor.close()

    loop_writers.watch_engine(engine)
    return engine


def _is_sqlite_busy(error: BaseException) -> bool:
    """Whether ``error`` is SQLite writer contention: primary code ``SQLITE_BUSY``, ``BUSY_SNAPSHOT`` included.

    ``SQLITE_LOCKED`` ("database table is locked") is a conflict inside one connection or shared cache, which
    waiting does not end, so it is not contention. Python 3.10 has no ``sqlite_errorcode``; there the exact busy
    message stands for the code.
    """
    if isinstance(error, OperationalError):
        error = error.orig
    if not isinstance(error, sqlite3.OperationalError):
        return False
    code = getattr(error, "sqlite_errorcode", None)
    if code is None:
        return str(error) == "database is locked"
    return code & 0xFF == _SQLITE_BUSY


def retry_sqlite_write(operation: Callable[[], _T]) -> _T:
    """Run a complete write transaction again while another writer holds SQLite (``docs/plans/sqlite-write-retries.md``).

    ``operation`` opens its own transaction, repeats every read it decides on, and rolls back before it raises, as
    ``engine.begin()`` does; it has no external effect, and nothing after its commit can fail. Each attempt can
    wait the full ``busy_timeout``, so three attempts bound the wait at about 15.15 s. Worker threads only: this
    sleeps between attempts.
    """
    for attempt, delay in enumerate(SQLITE_WRITE_RETRY_DELAYS, start=1):
        try:
            return operation()
        except Exception as exc:
            if not _is_sqlite_busy(exc):
                raise
            logger.warning(
                "SQLite writer busy; retrying %s (attempt %d of %d)",
                getattr(operation, "__qualname__", operation),
                attempt + 1,
                len(SQLITE_WRITE_RETRY_DELAYS) + 1,
            )
        time.sleep(delay)
    return operation()


_cached_engine_lock = RLock()
_cached_engines: dict[tuple[Path, bool, bool], Engine] = {}
_cached_bindings: dict[tuple[Path, bool, bool], RegistryBinding] = {}
# Same process-lifetime contract as importer.ensure_sqlite_state. A replacement
# inode is rechecked; concurrently breaking upgrades require all writers stopped.
_checked_sqlite_paths: dict[Path, tuple[int, int]] = {}


def get_cached_sqlite_engine(db_path: Path | None = None, *, read_only: bool = False) -> Engine:
    """Return a process-local engine with a pool isolated by path and capability.

    ``create_sqlite_engine`` intentionally remains a fresh-engine factory for
    tests, migrations, and short one-off tools. Controller hot paths use this
    cache so repeated writes and binding-state reads do not allocate an engine
    and SQLite connection pool each time. Read-only and writable callers never
    share a pool; both follow the existing process/reset disposal lifecycle.
    """
    from core import device_channel_release

    original = (db_path or paths.get_sqlite_state_path()).expanduser().absolute()
    bound = device_channel_release.SHIPS_V1 and not read_only
    key = (original if bound else resolve_sqlite_path(original), read_only, bound)
    with _cached_engine_lock:
        engine = _cached_engines.get(key)
        if engine is None:
            if bound:
                binding = RegistryBinding(original)
                engine = _create_sqlite_engine(original, read_only=False, binding=binding)
                _cached_bindings[key] = binding
            else:
                engine = create_sqlite_engine(key[0], read_only=read_only)
            _cached_engines[key] = engine
        elif bound:
            _cached_bindings[key].check()
        return engine


@contextmanager
def try_admitted_sqlite_writer():
    """Optional work only: never bootstrap a DB, run cold preflight or wait in the shared pool."""
    from sqlalchemy.pool import NullPool

    from core import device_channel_release

    original = paths.get_sqlite_state_path().expanduser().absolute()
    bound = device_channel_release.SHIPS_V1
    if not _cached_engine_lock.acquire(blocking=False):
        raise TimeoutError('database factory busy')
    try:
        key = (original if bound else resolve_sqlite_path(original), False, bound)
        binding = _cached_bindings.get(key)
        if bound and (binding is None or binding.identity is None):
            raise RuntimeError('database not yet admitted for writes')
        path = binding.path if binding is not None else key[0]
        info = binding.check() if binding is not None else path.stat()
        if (key not in _cached_engines or info is None or
                _checked_sqlite_paths.get(path) != (info.st_dev, info.st_ino)):
            raise RuntimeError('database not yet admitted for writes')
    finally:
        _cached_engine_lock.release()
    # Only a service that already passed normal compatibility/space admission
    # on this inode can get here. No create, migration, journal change or pool wait.
    engine = create_engine(URL.create('sqlite', database=path.as_uri(), query={'mode': 'rw', 'uri': 'true'}),
                           poolclass=NullPool, hide_parameters=True, connect_args={'timeout': 0})
    if binding is not None:
        bind_registry_engine(engine, binding, allow_create=False)
    with engine.begin() as conn:
        conn.exec_driver_sql('PRAGMA foreign_keys=ON')
        conn.exec_driver_sql('BEGIN IMMEDIATE')
        from storage.device_migration_target import check_connection_cut

        check_connection_cut(conn.connection.driver_connection, path)
        yield conn


def dispose_cached_sqlite_engines(db_path: Path | None = None) -> None:
    """Drop idle pools before an offline restore, or all pools when resetting test state."""
    with _cached_engine_lock:
        if db_path is None:
            engines = list(_cached_engines.values())
            _cached_engines.clear()
            _cached_bindings.clear()
            _checked_sqlite_paths.clear()
        else:
            # Disposing an idle pool is not opening the database. Offline
            # recovery must be able to evict it even if live storage is gone.
            path = db_path.expanduser().resolve()
            original = db_path.expanduser().absolute()
            targets = {path}
            targets.update(binding.path for binding in _cached_bindings.values() if binding.original == original)
            keys = {key for key in _cached_engines if key[0] == original or key[0] in targets}
            keys.update(key for key, binding in _cached_bindings.items() if binding.path in targets)
            engines = [_cached_engines.pop(key) for key in keys]
            for key in keys:
                _cached_bindings.pop(key, None)
            for target in targets:
                _checked_sqlite_paths.pop(target, None)
    for engine in engines:
        engine.dispose()


class SqliteInvalidationProbe:
    """Detect external SQLite writes with PRAGMA data_version.

    SQLite data_version values are only meaningful when compared across
    repeated calls on the same connection, so this probe keeps one dedicated
    connection for its lifetime.
    """

    def __init__(self, engine: Engine):
        self._connection = engine.connect()
        try:
            self._last_data_version = int(
                self._connection.exec_driver_sql("PRAGMA data_version").scalar_one()
            )
        except BaseException:
            self._connection.close()
            raise
        self._lock = RLock()

    def has_external_write(self) -> bool:
        # Runtime work lanes may ask the same store to refresh from separate
        # executor workers. The probe deliberately owns one persistent
        # connection, so its read-and-compare operation must remain single-file.
        with self._lock:
            version = int(
                self._connection.exec_driver_sql("PRAGMA data_version").scalar_one()
            )
            changed = version != self._last_data_version
            self._last_data_version = version
            return changed

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def __enter__(self) -> "SqliteInvalidationProbe":
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.close()
