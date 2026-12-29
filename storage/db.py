from __future__ import annotations

import logging
import sqlite3
import time
import weakref
from contextlib import contextmanager
from pathlib import Path
from threading import RLock
from typing import Callable, Iterator, TypeVar
from urllib.parse import parse_qs, urlsplit
from urllib.request import url2pathname

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import URL
from sqlalchemy.exc import DBAPIError, OperationalError

from config import paths
from storage import loop_writers
from storage.registry_binding import IncompatibleDatabaseRevisionError, RegistryBinding, RegistryPathError, inspect_registry_path

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

#: Pauses between the attempts of ``retry_sqlite_write``: three attempts in all.
SQLITE_WRITE_RETRY_DELAYS = (0.05, 0.1)
_SQLITE_BUSY = 5
#: QueuePool sizing for file-backed SQLite engines. Keep a right-sized warm pool
#: per engine (4 default writable, 2 full-sync writable, 2 read-only, 1
#: binding-read) so normal concurrency stays hot without pinning excessive
#: per-connection SQLite page caches when idle, while overflow handles burst
#: checkouts and closes surplus connections cleanly on checkin.
SQLITE_POOL_SIZE = 4
SQLITE_FULL_SYNC_POOL_SIZE = 2
SQLITE_READ_ONLY_POOL_SIZE = 2
SQLITE_BINDING_READ_POOL_SIZE = 1
SQLITE_MAX_OVERFLOW = 16
#: Per-connection SQLite page cache budget (negative = KiB, so -4096 = 4 MiB,
#: or 1,024 4-KiB pages). Upper B-tree index nodes fit comfortably in 4 MiB per
#: connection while leaf pages on multi-GB databases are shared across processes
#: by the OS page cache, working on both read-only and writable connections with
#: zero write I/O.
SQLITE_CACHE_SIZE_PRAGMA = -4096
#: Default per-connection SQLite busy timeout in milliseconds.
SQLITE_BUSY_TIMEOUT_MS = 5000
#: Busy timeout (ms) for lightweight read-only ``SqliteInvalidationProbe`` handles.
SQLITE_PROBE_BUSY_TIMEOUT_MS = 1000
#: Cap retained SQLite WAL file size on writable connections (64 MiB).
#: SQLite applies this limit on WAL reset and connection close so a transient
#: write burst does not leave a multi-hundred-MiB ``-wal`` file pinned on disk.
SQLITE_JOURNAL_SIZE_LIMIT_BYTES = 64 * 1024 * 1024
#: Auto-checkpoint threshold (in 4-KiB pages, so 4096 = 16 MiB) on writable
#: WAL connections. Coalesces 4x more WAL frames before rewriting main-DB
#: pages than SQLite's 1000-page (4 MiB) default while staying well below
#: ``SQLITE_JOURNAL_SIZE_LIMIT_BYTES`` (64 MiB). Graded WAL durability: default
#: writable WAL connections use ``PRAGMA synchronous = NORMAL`` (1), whereas
#: ``synchronous_full=True`` connections (Vault, migrations, imports, repair)
#: explicitly execute ``PRAGMA synchronous = FULL`` (2). Non-WAL rollback-journal
#: databases are never lowered from SQLite's ``FULL`` default.
SQLITE_WAL_AUTOCHECKPOINT_PAGES = 4096


@contextmanager
def try_read_index(index_name: str) -> Iterator[None]:
    """Ignore only a missing INDEXED BY hint; the caller then reads unhinted."""
    try:
        yield
    except OperationalError as exc:
        if not isinstance(exc.orig, sqlite3.OperationalError) or str(exc.orig) != f"no such index: {index_name}":
            raise
        logger.warning("Missing SQLite index %s; using unhinted read", index_name)


def escape_sql_like(value: str) -> str:
    """Escape the LIKE/ILIKE metacharacters in *value* for use with ``escape="\\"``.

    Backslash first (so the escapes we add aren't re-escaped), then the two
    wildcards ``%`` and ``_`` — a literal one in a user query must match itself,
    not widen the pattern. Shared by every LIKE-based search (session title +
    message content) so the escaping can't drift between call sites.
    """
    return str(value).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def resolve_sqlite_path(db_path: Path | None = None) -> Path:
    from core import device_channel_release

    try:
        return inspect_registry_path(db_path or paths.get_sqlite_state_path(),
                                     require_link_target=device_channel_release.SHIPS_V1)
    except RegistryPathError as exc:
        # Keep ordinary store callers' public compatibility exception.
        raise IncompatibleDatabaseRevisionError(str(exc)) from exc


def sqlite_url(db_path: Path | None = None) -> str:
    path = resolve_sqlite_path(db_path)
    return URL.create("sqlite", database=str(path)).render_as_string(hide_password=False)


def bind_registry_engine(engine, binding, *, allow_create):
    @event.listens_for(engine, 'do_connect')
    def open_bound(dialect, _record, args, kwargs):
        return binding.open_writer(dialect.connect, allow_create=allow_create, **kwargs)


def _bind_readonly_engine(engine: Engine, binding: RegistryBinding | None) -> None:
    """Fence every physical read-only open to the admitted selection, failing closed if absent."""
    @event.listens_for(engine, 'do_connect')
    def open_bound_ro(dialect, _record, args, kwargs):
        if binding is None or binding.identity is None:
            raise IncompatibleDatabaseRevisionError('Registry was not present at selection')
        binding.check()
        return dialect.connect(*args, **kwargs)


def create_sqlite_engine(
    db_path: Path | None = None,
    *,
    read_only: bool = False,
    synchronous_full: bool = False,
) -> Engine:
    return _create_sqlite_engine(db_path, read_only=read_only, synchronous_full=synchronous_full)


def _create_sqlite_engine(
    db_path,
    *,
    read_only,
    binding=None,
    binding_read=False,
    synchronous_full: bool = False,
) -> Engine:
    """Open normal state, or existing state without creation or journal changes."""
    from core import device_channel_release

    if read_only and synchronous_full:
        raise ValueError("Read-only SQLite engines cannot set synchronous_full=True")
    synchronous_full = bool(synchronous_full)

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
        from storage.migrations import preflight_database, preflight_for_write

        identity = (observed.st_dev, observed.st_ino)
        with _cached_engine_lock:
            checked = _checked_sqlite_paths.get(path)
        if checked != identity:
            try:
                if binding is not None:
                    decision = preflight_for_write(original, binding=binding)
                elif binding_read:
                    decision = preflight_database(path, read_only=True, application_open=False)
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
            if not binding_read and (decision.backup_revisions is None or decision.compatible_open or decision.skip_snapshot):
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
        if read_only else URL.create("sqlite", database=str(path))
    )
    if binding_read:
        pool_size = SQLITE_BINDING_READ_POOL_SIZE
    elif read_only:
        pool_size = SQLITE_READ_ONLY_POOL_SIZE
    elif synchronous_full:
        pool_size = SQLITE_FULL_SYNC_POOL_SIZE
    else:
        pool_size = SQLITE_POOL_SIZE
    # Every connection is a ``CensusConnection`` so the loop-writer census (#2710)
    # can time a loop transaction to the end of SQLite's own commit.
    engine = create_engine(
        url,
        future=True,
        hide_parameters=True,
        pool_size=pool_size,
        max_overflow=SQLITE_MAX_OVERFLOW,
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
            mode_row = cursor.execute("PRAGMA journal_mode").fetchone()
            journal_mode = (
                str(mode_row[0]).lower()
                if mode_row is not None and mode_row[0] is not None
                else ""
            )
            if journal_mode != "wal":
                with loop_writers.track_autocommit_write(dbapi_connection):
                    page_count_row = cursor.execute("PRAGMA page_count").fetchone()
                    if page_count_row is not None and int(page_count_row[0] or 0) == 0:
                        cursor.execute("PRAGMA auto_vacuum = INCREMENTAL")
                    set_mode_row = cursor.execute("PRAGMA journal_mode = WAL").fetchone()
                journal_mode = (
                    str(set_mode_row[0]).lower()
                    if set_mode_row is not None and set_mode_row[0] is not None
                    else ""
                )
            if synchronous_full:
                # Vault, migration, import, and repair paths explicitly enforce FULL (2)
                # regardless of journal mode rather than relying on build defaults.
                cursor.execute("PRAGMA synchronous = FULL")
            elif journal_mode == "wal":
                # General WAL runtime writes use NORMAL (1) so routine commits skip
                # per-commit fsync while remaining crash-safe; non-WAL DBs stay FULL.
                cursor.execute("PRAGMA synchronous = NORMAL")
            if journal_mode == "wal":
                cursor.execute(f"PRAGMA wal_autocheckpoint = {SQLITE_WAL_AUTOCHECKPOINT_PAGES}")
            cursor.execute(f"PRAGMA journal_size_limit = {SQLITE_JOURNAL_SIZE_LIMIT_BYTES}")
        cursor.execute("PRAGMA foreign_keys = ON")
        cursor.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
        cursor.execute(f"PRAGMA cache_size = {SQLITE_CACHE_SIZE_PRAGMA}")
        cursor.close()
        if not read_only and journal_mode == "wal":
            dbapi_connection.definition_path = path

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
_cached_engines: dict[tuple[Path, bool, bool, bool, bool], Engine] = {}
_cached_bindings: dict[tuple[Path, bool, bool, bool, bool], RegistryBinding] = {}
# Admitted inode per cached read-only pool, tracked independently of preflight memos
# so an inode replacement never hands back an idle handle to a previous file.
_cached_readonly_identities: dict[tuple[Path, bool, bool, bool, bool], tuple[int, int]] = {}
# Same process-lifetime contract as importer.ensure_sqlite_state. A replacement
# inode is rechecked; concurrently breaking upgrades require all writers stopped.
_checked_sqlite_paths: dict[Path, tuple[int, int]] = {}
# Kept separate from _checked_sqlite_paths so non-application binding_read opens
# never authorize later writers or application readers.
_checked_binding_read_paths: dict[Path, tuple[int, int]] = {}


def is_migration_lock_held_by_current_thread(db_path: Path | None = None) -> bool:
    """Whether the calling thread holds the SQLite migration lock for ``db_path``.

    Bootstrap and repair flows (such as ``storage.importer.repair_sqlite_state``)
    must leave no cached engine, idle pooled connection, or ``RegistryBinding``
    behind when they finish; services opened on the migrating thread therefore
    use a private engine disposed on close.
    """
    from storage import lock as migration_lock

    target = db_path or paths.get_sqlite_state_path()
    key = migration_lock._state_key(migration_lock.migration_lock_path_for(target))
    with migration_lock._registry_lock:
        state = migration_lock._states.get(key)
    if state is None:
        return False
    if not state.gate.acquire(blocking=False):
        return False
    try:
        return state.depth > 0
    finally:
        state.gate.release()


def get_cached_sqlite_engine(
    db_path: Path | None = None,
    *,
    read_only: bool = False,
    binding_read: bool = False,
    synchronous_full: bool = False,
) -> Engine:
    """Return a process-local engine with a pool isolated by path, capability, and durability.

    ``create_sqlite_engine`` intentionally remains a fresh-engine factory for
    tests, migrations, and short one-off tools. Controller hot paths use this
    cache so repeated writes and binding-state reads do not allocate an engine
    and SQLite connection pool each time. Read-only, default-WAL (``NORMAL``),
    and ``synchronous_full=True`` (``FULL``) callers never share a pool; all
    follow the existing process/reset disposal lifecycle.
    """
    from core import device_channel_release

    original = (db_path or paths.get_sqlite_state_path()).expanduser().absolute()
    bound = device_channel_release.SHIPS_V1 and not read_only
    if binding_read and not read_only:
        raise ValueError('Binding admission is read-only')
    if read_only and synchronous_full:
        raise ValueError('Read-only SQLite engines cannot set synchronous_full=True')
    synchronous_full = bool(synchronous_full)
    disposed_engines: list[Engine] = []
    try:
        with _cached_engine_lock:
            if read_only:
                writer_bindings: list[RegistryBinding] = []
                if device_channel_release.SHIPS_V1:
                    for writer_full in (False, True):
                        writer_binding = _cached_bindings.get((original, False, True, False, writer_full))
                        if writer_binding is None:
                            continue
                        with writer_binding._state_lock:
                            if writer_binding.identity is not None:
                                writer_binding.check()
                            else:
                                observed_path, _ = writer_binding._inspect()
                                if observed_path != writer_binding.path:
                                    raise IncompatibleDatabaseRevisionError(
                                        'Registry path or identity changed since selection'
                                    )
                        writer_bindings.append(writer_binding)
                read_binding = RegistryBinding(original) if device_channel_release.SHIPS_V1 else None
                path = read_binding.path if read_binding is not None else resolve_sqlite_path(original)
                try:
                    observed = path.stat()
                except FileNotFoundError:
                    observed = None
                identity = (observed.st_dev, observed.st_ino) if observed is not None else None
                if read_binding is not None:
                    if read_binding.identity != identity:
                        raise IncompatibleDatabaseRevisionError('Registry path or identity changed since selection')
                    for writer_binding in writer_bindings:
                        if path != writer_binding.path:
                            raise IncompatibleDatabaseRevisionError(
                                'Registry path or identity changed since selection'
                            )
                        if writer_binding.identity is not None and identity != writer_binding.identity:
                            raise IncompatibleDatabaseRevisionError(
                                'Registry path or identity changed since selection'
                            )
                key = (path, True, False, binding_read, False)
                if observed is None or not observed.st_size:
                    # Never cache an un-preflighted read-only engine for an absent or zero-byte file,
                    # and fence deferred opens on the returned handle so it fails closed if a file appears later.
                    stale = _cached_engines.pop(key, None)
                    _cached_readonly_identities.pop(key, None)
                    if stale is not None:
                        disposed_engines.append(stale)
                    uncached = _create_sqlite_engine(path, read_only=True, binding_read=binding_read)
                    if device_channel_release.SHIPS_V1:
                        _bind_readonly_engine(uncached, None)
                    return uncached
                assert identity is not None
                engine = _cached_engines.get(key)
                if engine is not None and _cached_readonly_identities.get(key) != identity:
                    # The pathname now points to a different inode: drop the old pool so checked-in
                    # handles to the previous file are never handed back.
                    _cached_engines.pop(key, None)
                    _cached_readonly_identities.pop(key, None)
                    disposed_engines.append(engine)
                    engine = None
                if engine is not None:
                    checked_map = _checked_binding_read_paths if binding_read else _checked_sqlite_paths
                    if checked_map.get(path) != identity:
                        from storage.migrations import preflight_database

                        try:
                            decision = preflight_database(
                                path, read_only=True, application_open=not binding_read
                            )
                        except sqlite3.Error as exc:
                            raise DBAPIError.instance(
                                "SQLite compatibility preflight",
                                None,
                                exc,
                                sqlite3.Error,
                                hide_parameters=True,
                            ) from exc
                        if binding_read:
                            _checked_binding_read_paths[path] = identity
                        elif (
                            decision.backup_revisions is None
                            or decision.compatible_open
                            or decision.skip_snapshot
                        ):
                            _checked_sqlite_paths[path] = identity
                    return engine
                engine = _create_sqlite_engine(path, read_only=True, binding_read=binding_read)
                if read_binding is not None:
                    _bind_readonly_engine(engine, read_binding)
                    try:
                        read_binding.check()
                    except BaseException:
                        disposed_engines.append(engine)
                        raise
                if binding_read:
                    _checked_binding_read_paths[path] = identity
                _cached_engines[key] = engine
                _cached_readonly_identities[key] = identity
                return engine

            key = (original if bound else resolve_sqlite_path(original), False, bound, False, synchronous_full)

            if bound:
                other_key = (original, False, True, False, not synchronous_full)
                existing_binding = _cached_bindings.get(key) or _cached_bindings.get(other_key)
                if existing_binding is not None:
                    refresh_identity: tuple[int, int] | None = None
                    with existing_binding._state_lock:
                        if existing_binding.identity is None:
                            observed_path, observed_info = existing_binding._inspect()
                            if observed_path != existing_binding.path:
                                raise IncompatibleDatabaseRevisionError(
                                    'Registry path or identity changed since selection'
                                )
                            if observed_info is not None:
                                refresh_identity = (observed_info.st_dev, observed_info.st_ino)
                    if refresh_identity is not None:
                        # Keep existing_binding in the cache until a candidate matching
                        # the exact observed path and inode passes full admission.
                        candidate = RegistryBinding(original)
                        if (
                            candidate.path != existing_binding.path
                            or candidate.identity != refresh_identity
                        ):
                            raise IncompatibleDatabaseRevisionError(
                                'Registry path or identity changed since selection'
                            )
                        new_engine = _create_sqlite_engine(
                            original,
                            read_only=False,
                            binding=candidate,
                            synchronous_full=synchronous_full,
                        )
                        try:
                            with existing_binding._state_lock:
                                if existing_binding.identity is not None:
                                    disposed_engines.append(new_engine)
                                    if existing_binding.identity != candidate.identity:
                                        raise IncompatibleDatabaseRevisionError(
                                            'Registry path or identity changed since selection'
                                        )
                                    existing_binding.check()
                                else:
                                    candidate.check()
                                    existing_binding._retired = True
                                    for stale_key in (key, other_key):
                                        if _cached_bindings.get(stale_key) is existing_binding:
                                            _cached_bindings.pop(stale_key, None)
                                            stale_engine = _cached_engines.pop(stale_key, None)
                                            if stale_engine is not None:
                                                disposed_engines.append(stale_engine)
                                    _cached_bindings[key] = candidate
                                    _cached_engines[key] = new_engine
                                    return new_engine
                        except BaseException:
                            if new_engine not in disposed_engines:
                                disposed_engines.append(new_engine)
                            raise
            engine = _cached_engines.get(key)
            if engine is None:
                if bound:
                    other_key = (original, False, True, False, not synchronous_full)
                    binding = _cached_bindings.get(other_key)
                    if binding is not None:
                        # Share one checked RegistryBinding across NORMAL and FULL writer
                        # pools so an alias/inode swap raises instead of splitting databases.
                        binding.check()
                    else:
                        binding = RegistryBinding(original)
                    engine = _create_sqlite_engine(
                        original,
                        read_only=False,
                        binding=binding,
                        synchronous_full=synchronous_full,
                    )
                    _cached_bindings[key] = binding
                else:
                    engine = create_sqlite_engine(key[0], read_only=False, synchronous_full=synchronous_full)
                _cached_engines[key] = engine
            elif bound:
                _cached_bindings[key].check()
            return engine
    finally:
        for stale_engine in disposed_engines:
            stale_engine.dispose()


@contextmanager
def sqlite_engine_scope(
    db_path: Path | None = None,
    *,
    read_only: bool = False,
    synchronous_full: bool = False,
) -> Iterator[Engine]:
    """Reuse the process-local pooled engine unless this thread holds the migration lock.

    Outside a migration lock, yields ``get_cached_sqlite_engine(...)`` without
    disposing the shared pool on exit. While the calling thread holds the
    migration lock for ``db_path``, yields a private ``create_sqlite_engine(...)``
    (with ``synchronous_full=not read_only`` so migration/import writes stay on
    ``FULL``) and disposes it in ``finally`` so bootstrap/repair flows leave no
    cached handles or ``RegistryBinding`` behind.
    """
    if read_only and synchronous_full:
        raise ValueError("Read-only SQLite engines cannot set synchronous_full=True")
    owns_engine = is_migration_lock_held_by_current_thread(db_path)
    engine = (
        create_sqlite_engine(db_path, read_only=read_only, synchronous_full=not read_only)
        if owns_engine
        else get_cached_sqlite_engine(db_path, read_only=read_only, synchronous_full=synchronous_full)
    )
    try:
        yield engine
    finally:
        if owns_engine:
            engine.dispose()


def _stat_file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


def _checkpoint(conn, sql: str):
    from core.read_attribution import track_read_op

    with track_read_op("wal_checkpoint") as span:
        row = conn.exec_driver_sql(sql).fetchone()
        if row is not None and len(row) >= 3:
            span.busy, span.log_frames, span.checkpointed_frames = row[:3]
        return row


def checkpoint_sqlite_wal(
    db_path: Path | None = None,
    *,
    min_wal_bytes: int = SQLITE_JOURNAL_SIZE_LIMIT_BYTES,
    busy_timeout_ms: int = 250,
) -> dict[str, int | bool] | None:
    """Run a bounded WAL checkpoint and truncation when ``<db>-wal`` reaches ``min_wal_bytes``.

    Checks the ``-wal`` file size with a fast ``stat`` first and returns ``None``
    without touching SQLite or taking any lock when the database or WAL file is
    absent, empty, or smaller than ``min_wal_bytes``.

    When above threshold, reuses ``sqlite_engine_scope(db_path, read_only=False)``
    to preserve cached pooling, migration-lock isolation, and ``RegistryBinding``
    safety. Runs non-blocking ``PRAGMA wal_checkpoint(PASSIVE)`` first; if ``-wal``
    still meets ``min_wal_bytes``, runs ``PRAGMA wal_checkpoint(TRUNCATE)`` under a
    temporary ``busy_timeout_ms`` cap and always restores the connection's previous
    ``busy_timeout`` before returning it to the pool.
    """
    threshold = max(0, int(min_wal_bytes))
    capped_timeout = max(0, int(busy_timeout_ms))
    try:
        resolved_path = resolve_sqlite_path(db_path)
    except (IncompatibleDatabaseRevisionError, OSError) as exc:
        logger.debug("SQLite WAL checkpoint skipped (path unresolved): %s", exc)
        return None

    wal_path = Path(f"{resolved_path}-wal")
    try:
        if resolved_path.stat().st_size <= 0:
            return None
        wal_bytes_before = wal_path.stat().st_size
    except OSError:
        return None
    if wal_bytes_before == 0 or wal_bytes_before < threshold:
        return None

    try:
        with sqlite_engine_scope(db_path, read_only=False) as engine:
            with engine.connect() as conn:
                passive_row = _checkpoint(conn, "PRAGMA wal_checkpoint(PASSIVE)")
                busy = int(passive_row[0]) if passive_row is not None and len(passive_row) >= 3 else 0
                log_frames = int(passive_row[1]) if passive_row is not None and len(passive_row) >= 3 else 0
                checkpointed_frames = int(passive_row[2]) if passive_row is not None and len(passive_row) >= 3 else 0

                wal_bytes_after = _stat_file_size(wal_path)
                truncate_completed = False
                if wal_bytes_after > 0 and wal_bytes_after >= threshold:
                    prev_row = conn.exec_driver_sql("PRAGMA busy_timeout").fetchone()
                    prev_timeout = (
                        int(prev_row[0])
                        if prev_row is not None and prev_row[0] is not None
                        else SQLITE_BUSY_TIMEOUT_MS
                    )
                    conn.exec_driver_sql(f"PRAGMA busy_timeout = {capped_timeout}")
                    try:
                        trunc_row = _checkpoint(conn, "PRAGMA wal_checkpoint(TRUNCATE)")
                    finally:
                        try:
                            conn.exec_driver_sql(f"PRAGMA busy_timeout = {prev_timeout}")
                        except Exception:
                            # Never return a connection with a lowered busy_timeout to the shared pool.
                            conn.invalidate()
                    if trunc_row is not None and len(trunc_row) >= 3:
                        busy = int(trunc_row[0])
                        log_frames = int(trunc_row[1])
                        checkpointed_frames = int(trunc_row[2])
                        truncate_completed = (
                            busy == 0 and log_frames >= 0 and checkpointed_frames == log_frames
                        )
                    wal_bytes_after = _stat_file_size(wal_path)
    except (OperationalError, sqlite3.OperationalError, OSError, IncompatibleDatabaseRevisionError) as exc:
        logger.debug("SQLite WAL checkpoint deferred for %s: %s", resolved_path, exc)
        return None
    except DBAPIError as exc:
        if isinstance(exc.orig, sqlite3.OperationalError):
            logger.debug("SQLite WAL checkpoint deferred for %s: %s", resolved_path, exc)
            return None
        raise

    truncated = bool(truncate_completed)
    if truncated:
        logger.info(
            "Truncated SQLite WAL for %s: %d -> %d bytes (busy=%d, log=%d, checkpointed=%d)",
            resolved_path.name,
            wal_bytes_before,
            wal_bytes_after,
            busy,
            log_frames,
            checkpointed_frames,
        )
    else:
        logger.debug(
            "SQLite WAL checkpoint for %s: %d -> %d bytes (busy=%d, log=%d, checkpointed=%d, truncated=%s)",
            resolved_path.name,
            wal_bytes_before,
            wal_bytes_after,
            busy,
            log_frames,
            checkpointed_frames,
            truncated,
        )
    return {
        "wal_bytes_before": wal_bytes_before,
        "wal_bytes_after": wal_bytes_after,
        "busy": busy,
        "log": log_frames,
        "checkpointed": checkpointed_frames,
        "truncated": truncated,
    }


@contextmanager
def prepared_home_writer(home: Path, deadline: float):
    """Dedicated, existing-only registry after service schema admission; no pool wait or bootstrap."""
    from time import monotonic
    from sqlalchemy.pool import NullPool
    from storage.device_migration_target import check_connection_cut

    binding = RegistryBinding(paths.get_sqlite_state_path())
    if not binding.path.is_relative_to(home):
        raise ValueError('registry outside home')
    engine = create_engine('sqlite://', poolclass=NullPool, hide_parameters=True,
                           creator=lambda: binding.open_writer(sqlite3.connect, timeout=0))
    with engine.connect() as conn:
        db = conn.connection.driver_connection
        def remaining():
            ms = int((deadline - monotonic()) * 1000)
            if ms <= 0:
                raise TimeoutError('home relocation')
            return ms
        db.set_progress_handler(lambda: int(monotonic() >= deadline), 256)
        try:
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('PRAGMA synchronous=FULL')
            if db.execute('PRAGMA journal_mode').fetchone()[0] == 'wal':
                db.execute(f'PRAGMA wal_autocheckpoint={SQLITE_WAL_AUTOCHECKPOINT_PAGES}')
            db.execute(f'PRAGMA busy_timeout={remaining()}')
            db.execute('BEGIN IMMEDIATE')
            check_connection_cut(db, binding.path)
            yield conn
            db.execute(f'PRAGMA busy_timeout={remaining()}')
            db.commit()
        finally:
            db.set_progress_handler(None, 0)
            if db.in_transaction:
                db.rollback()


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
        base_path = original if bound else resolve_sqlite_path(original)
        candidates = (
            (base_path, False, bound, False, False),
            (base_path, False, bound, False, True),
        )
        key = next((candidate for candidate in candidates if candidate in _cached_engines), None)
        if key is None:
            raise RuntimeError('database not yet admitted for writes')
        binding = _cached_bindings.get(key)
        if bound and (binding is None or binding.identity is None):
            raise RuntimeError('database not yet admitted for writes')
        path = binding.path if binding is not None else key[0]
        info = binding.check() if binding is not None else path.stat()
        if info is None or _checked_sqlite_paths.get(path) != (info.st_dev, info.st_ino):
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
        conn.exec_driver_sql('PRAGMA synchronous=FULL')
        if conn.exec_driver_sql('PRAGMA journal_mode').scalar_one() == 'wal':
            conn.exec_driver_sql(f'PRAGMA wal_autocheckpoint={SQLITE_WAL_AUTOCHECKPOINT_PAGES}')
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
            _cached_readonly_identities.clear()
            _checked_sqlite_paths.clear()
            _checked_binding_read_paths.clear()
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
                _cached_readonly_identities.pop(key, None)
            for target in targets:
                _checked_sqlite_paths.pop(target, None)
                _checked_binding_read_paths.pop(target, None)
    for engine in engines:
        engine.dispose()


def _read_pool_metric(pool: object, method_name: str) -> int:
    getter = getattr(pool, method_name, None)
    if not callable(getter):
        return 0
    try:
        value = int(getter())
    except (NotImplementedError, AttributeError, TypeError, ValueError):
        return 0
    return max(0, value)


def sqlite_pool_stats() -> dict[str, int]:
    """Return privacy-safe aggregate counts for process-local cached SQLite pools.

    Snapshots ``_cached_engines`` under ``_cached_engine_lock`` without I/O or
    opening connections, returning only static keys and non-negative integer
    counts (never database paths, URLs, or credentials).
    """
    with _cached_engine_lock:
        snapshot = list(_cached_engines.items())

    cached_engines = len(snapshot)
    writable_engines = 0
    readonly_engines = 0
    pool_size = 0
    checkedin = 0
    checkedout = 0
    overflow = 0

    for key, engine in snapshot:
        if bool(key[1]):
            readonly_engines += 1
        else:
            writable_engines += 1
        pool = getattr(engine, "pool", None)
        if pool is None:
            continue
        pool_size += _read_pool_metric(pool, "size")
        checkedin += _read_pool_metric(pool, "checkedin")
        checkedout += _read_pool_metric(pool, "checkedout")
        overflow += _read_pool_metric(pool, "overflow")

    return {
        "cached_engines": cached_engines,
        "writable_engines": writable_engines,
        "readonly_engines": readonly_engines,
        "pool_size": pool_size,
        "checkedin": checkedin,
        "checkedout": checkedout,
        "overflow": overflow,
    }


def _sqlite_probe_file_path(engine: Engine) -> Path | None:
    """Return the resolved existing file path for a file-backed SQLite engine, or None."""
    url = getattr(engine, "url", None)
    if url is None:
        return None
    drivername = getattr(url, "drivername", "")
    if not isinstance(drivername, str) or not drivername.startswith("sqlite"):
        return None
    database = getattr(url, "database", None)
    if not isinstance(database, str) or not database or database == ":memory:":
        return None
    query = getattr(url, "query", None) or {}
    query_mode = query.get("mode") if hasattr(query, "get") else None
    if isinstance(query_mode, (list, tuple)):
        if any(str(value).lower() == "memory" for value in query_mode):
            return None
    elif query_mode is not None and str(query_mode).lower() == "memory":
        return None

    try:
        if database.startswith("file:"):
            parsed = urlsplit(database)
            uri_modes = parse_qs(parsed.query).get("mode", [])
            if any(mode.lower() == "memory" for mode in uri_modes):
                return None
            if parsed.netloc and parsed.netloc.lower() != "localhost":
                raw_path = url2pathname(f"//{parsed.netloc}{parsed.path}")
            else:
                raw_path = url2pathname(parsed.path)
        else:
            raw_path = database

        if not raw_path or raw_path == ":memory:":
            return None
        resolved = Path(raw_path).expanduser().resolve()
        if not resolved.is_file():
            return None
    except OSError:
        return None
    return resolved


def _close_probe_handle(conn) -> None:
    try:
        conn.close()
    except Exception:
        pass


class SqliteInvalidationProbe:
    """Detect external SQLite writes with PRAGMA data_version.

    SQLite data_version values are only meaningful when compared across
    repeated calls on the same connection, so this probe keeps one dedicated
    connection for its lifetime. For file-backed SQLite engines, it opens a
    lightweight read-only ``sqlite3`` connection with ``PRAGMA cache_size = 0``
    and autocommit (``isolation_level=None``) so it never pins a pooled engine
    connection, a 4 MiB SQLite page cache, or a WAL read snapshot.
    """

    def __init__(self, engine: Engine):
        self._lock = RLock()
        self._closed = False
        self._raw_connection: sqlite3.Connection | None = None
        self._connection = None
        self._finalizer: weakref.finalize | None = None

        self._definition_ids: set[str] = set()
        probe_path = _sqlite_probe_file_path(engine)
        if probe_path is not None:
            raw_conn: sqlite3.Connection | None = None
            try:
                raw_conn = sqlite3.connect(
                    f"{probe_path.as_uri()}?mode=ro",
                    uri=True,
                    isolation_level=None,
                    check_same_thread=False,
                )
            except sqlite3.OperationalError:
                if probe_path.is_file():
                    raise
            if raw_conn is not None:
                try:
                    raw_conn.execute("PRAGMA query_only = ON")
                    raw_conn.execute("PRAGMA cache_size = 0")
                    raw_conn.execute(f"PRAGMA busy_timeout = {SQLITE_PROBE_BUSY_TIMEOUT_MS}")
                    self._raw_connection = raw_conn
                    self._last_data_version = self._read_data_version()
                except BaseException:
                    self._raw_connection = None
                    self._closed = True
                    raw_conn.close()
                    raise
                self._finalizer = weakref.finalize(self, _close_probe_handle, raw_conn)
                return

        conn = engine.connect()
        try:
            self._connection = conn
            self._last_data_version = self._read_data_version()
        except BaseException:
            self._connection = None
            self._closed = True
            conn.close()
            raise
        self._finalizer = weakref.finalize(self, _close_probe_handle, conn)

    def _read_data_version(self) -> int:
        if self._raw_connection is not None:
            row = self._raw_connection.execute("PRAGMA data_version").fetchone()
            if row is None:
                raise sqlite3.OperationalError("PRAGMA data_version returned no row")
            return int(row[0])
        if self._connection is not None:
            return int(self._connection.exec_driver_sql("PRAGMA data_version").scalar_one())
        raise sqlite3.ProgrammingError("Cannot operate on a closed SqliteInvalidationProbe.")

    def track_definitions(self, engine: Engine) -> None:
        from storage.definition_invalidation import register

        path = _sqlite_probe_file_path(engine)
        if path is not None and self._raw_connection is not None:
            register(self, path)

    def clean_version(self, *, require_clean: bool = True) -> int | None:
        # Optional fast path: never serialize a DB commit behind a busy probe.
        if not self._lock.acquire(blocking=False):
            return None
        try:
            if self._closed:
                return None
            version = self._read_data_version()
            return version if not require_clean or version == self._last_data_version else None
        finally:
            self._lock.release()

    def skip_commit(self, before: int, after: int | None, *, definition_id: str | None = None) -> None:
        if after is not None and self._lock.acquire(blocking=False):
            try:
                if self._last_data_version == before:
                    if definition_id is not None:
                        # Bound the pending key set. On overflow leave the
                        # version dirty for the ordinary full comparison.
                        if len(self._definition_ids) >= 32:
                            return
                        self._definition_ids.add(definition_id)
                    self._last_data_version = after
            finally:
                self._lock.release()

    def has_external_write(self) -> bool:
        return self.changed_keys() != set()

    def changed_keys(self) -> set[str] | None:
        """Consume the exact local key set, or None if any commit was ambiguous."""
        with self._lock:
            version = self._read_data_version()
            keys, self._definition_ids = self._definition_ids, set()
            changed = version != self._last_data_version
            self._last_data_version = version
            return None if changed else keys

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            finalizer, self._finalizer = self._finalizer, None
            if finalizer is not None:
                finalizer.detach()
            raw_conn, self._raw_connection = self._raw_connection, None
            conn, self._connection = self._connection, None
            if raw_conn is not None:
                raw_conn.close()
            if conn is not None:
                conn.close()

    def __enter__(self) -> "SqliteInvalidationProbe":
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.close()
