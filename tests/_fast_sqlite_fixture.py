"""Pure test-side SQLite & migration-policy speed helpers.

These helpers keep every test hermetically isolated on its own ``tmp_path``
database and preserve every assertion while eliminating repeated, identical
pure-AST parsing of immutable Alembic migration files and repeated empty-DB
ancestor replays during test setup.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
import shutil
import sqlite3
import threading
import warnings

from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, event
from sqlalchemy.exc import SAWarning

from storage import migration_policy, migrations
from storage.db import dispose_cached_sqlite_engines

_REPO_ALEMBIC_DIR = (Path(__file__).resolve().parents[1] / "storage" / "alembic").resolve()


def _is_immutable_alembic_dir(resolved: Path) -> bool:
    return resolved == _REPO_ALEMBIC_DIR or resolved.name == "parent-writer-alembic"


def _versions_mtime(alembic_dir: Path) -> int | None:
    versions_dir = alembic_dir / "versions"
    try:
        return versions_dir.stat().st_mtime_ns
    except OSError:
        return None


@contextmanager
def memoize_migration_policy() -> Iterator[None]:
    """Memoize pure AST inspection of migration source files for one test module.

    ``declared_migration_epoch(source, strict=...)`` and
    ``classify_migration_source(source)`` are pure functions of the migration's
    exact Python source text. Caching non-raising results by exact source text
    (never by path/mtime) guarantees that any test modifying a migration file
    observes a cache miss and executes the real parser, and any invalid source
    still raises the exact original exception.

    Must be entered at module scope (before ``conftest._seed_sqlite_state_template``
    snapshots ``storage.migrations`` callables) so template seeding remains active.
    """
    orig_declared = migration_policy.declared_migration_epoch
    orig_migrations_declared = migrations.declared_migration_epoch
    orig_classify_source = migration_policy.classify_migration_source
    orig_declared_compat_epoch = migrations.declared_compatibility_epoch
    orig_from_config = ScriptDirectory.__dict__["from_config"]

    epoch_cache: dict[tuple[str, bool], int | None] = {}
    classify_cache: dict[str, migration_policy.MigrationCompatibility] = {}
    compat_epoch_cache: dict[tuple[Path, int, frozenset[str]], int] = {}
    script_cache: dict[tuple[Path, int], ScriptDirectory] = {}
    cache_lock = threading.Lock()

    def cached_declared_migration_epoch(source: str, *, strict: bool = False) -> int | None:
        key = (source, bool(strict))
        with cache_lock:
            if key in epoch_cache:
                return epoch_cache[key]
        result = orig_declared(source, strict=strict)
        with cache_lock:
            epoch_cache[key] = result
        return result

    def cached_classify_migration_source(source: str) -> migration_policy.MigrationCompatibility:
        with cache_lock:
            cached = classify_cache.get(source)
        if cached is not None:
            return cached
        result = orig_classify_source(source)
        with cache_lock:
            classify_cache[source] = result
        return result

    def cached_declared_compatibility_epoch(script: ScriptDirectory, revisions: set[str]) -> int:
        resolved = Path(script.dir).resolve()
        if _is_immutable_alembic_dir(resolved):
            mtime = _versions_mtime(resolved)
            if mtime is not None:
                key = (resolved, mtime, frozenset(revisions))
                with cache_lock:
                    cached_epoch = compat_epoch_cache.get(key)
                if cached_epoch is not None:
                    return cached_epoch
                result = orig_declared_compat_epoch(script, revisions)
                with cache_lock:
                    compat_epoch_cache[key] = result
                return result
        return orig_declared_compat_epoch(script, revisions)

    @classmethod
    def cached_from_config(cls, config):
        location = config.get_alembic_option("script_location")
        if (
            location
            and not config.get_version_locations_list()
            and not config.get_prepend_sys_paths_list()
            and not config.get_hooks_list()
            and config.get_alembic_option("file_template") is None
            and config.get_alembic_option("truncate_slug_length") is None
            and not config.get_alembic_boolean_option("sourceless")
            and config.get_alembic_option("output_encoding", "utf-8") == "utf-8"
            and config.get_alembic_option("timezone") is None
            and not config.get_alembic_boolean_option("recursive_version_locations")
            and not config.messaging_opts
        ):
            resolved = Path(location).resolve()
            if _is_immutable_alembic_dir(resolved):
                mtime = _versions_mtime(resolved)
                if mtime is not None:
                    key = (resolved, mtime)
                    with cache_lock:
                        cached_script = script_cache.get(key)
                    if cached_script is not None:
                        return cached_script
                    built = orig_from_config.__func__(cls, config)
                    with cache_lock:
                        script_cache[key] = built
                    return built
        return orig_from_config.__func__(cls, config)

    migration_policy.declared_migration_epoch = cached_declared_migration_epoch
    migrations.declared_migration_epoch = cached_declared_migration_epoch
    migration_policy.classify_migration_source = cached_classify_migration_source
    migrations.declared_compatibility_epoch = cached_declared_compatibility_epoch
    ScriptDirectory.from_config = cached_from_config
    try:
        yield
    finally:
        migration_policy.declared_migration_epoch = orig_declared
        migrations.declared_migration_epoch = orig_migrations_declared
        migration_policy.classify_migration_source = orig_classify_source
        migrations.declared_compatibility_epoch = orig_declared_compat_epoch
        ScriptDirectory.from_config = orig_from_config


@contextmanager
def memoize_ready_background_schema() -> Iterator[None]:
    """Memoize repeated ``SQLiteBackgroundTaskStore`` schema readiness checks by inode.

    Behavioral tests (not schema/migration tests) construct many short-lived
    ``ScheduledTaskStore`` / ``ManagedWatchStore`` / ``TaskExecutionStore``
    instances against the exact same already-migrated DB file inside a single
    test. Caching positive readiness and index-check outcomes per
    ``(resolved_path, st_dev, st_ino)`` skips redundant full-schema PRAGMA scans
    while automatically invalidating whenever a file is absent or replaced.
    """
    from storage import background
    from storage.db import resolve_sqlite_path

    orig_ready = background.background_tables_ready
    orig_indexes = background.ensure_background_indexes
    ready_inodes: set[tuple[Path, int, int]] = set()
    indexed_inodes: set[tuple[Path, int, int]] = set()
    lock = threading.Lock()

    def _inode_key(db_path: Path | None) -> tuple[Path, int, int] | None:
        try:
            target = resolve_sqlite_path(db_path)
            st = target.stat()
        except Exception:
            return None
        if not st.st_size:
            return None
        return (target, st.st_dev, st.st_ino)

    def cached_ready(db_path: Path | None = None) -> bool:
        key = _inode_key(db_path)
        if key is not None:
            with lock:
                if key in ready_inodes:
                    return True
        ready = orig_ready(db_path)
        if ready and key is not None:
            with lock:
                ready_inodes.add(key)
        return ready

    def cached_indexes(db_path: Path | None = None) -> None:
        key = _inode_key(db_path)
        if key is not None:
            with lock:
                if key in indexed_inodes:
                    return
        orig_indexes(db_path)
        if key is not None:
            with lock:
                indexed_inodes.add(key)

    background.background_tables_ready = cached_ready
    background.ensure_background_indexes = cached_indexes
    try:
        yield
    finally:
        background.background_tables_ready = orig_ready
        background.ensure_background_indexes = orig_indexes


@contextmanager
def sqlite_busy_timeout_ms(timeout_ms: int, *, engine: Engine | None = None) -> Iterator[None]:
    """Override ``PRAGMA busy_timeout`` on SQLite connections for contention tests.

    Tests that deliberately hold ``BEGIN IMMEDIATE`` to prove real SQLite
    ``SQLITE_BUSY`` handling otherwise spend 5s per contended statement waiting
    for the production busy timeout. Listening on ``connect`` and ``checkout``
    keeps real SQLite locking while bounding contention wait time, then
    restores the production 5000ms pragma on every touched connection.
    """
    target = engine if engine is not None else Engine
    touched: list[tuple[int, object]] = []
    touched_lock = threading.Lock()

    def _apply_pragma(dbapi_connection, _connection_record, *_extra) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute(f"PRAGMA busy_timeout = {int(timeout_ms)}")
        finally:
            cursor.close()
        with touched_lock:
            touched.append((threading.get_ident(), dbapi_connection))

    event.listen(target, "connect", _apply_pragma)
    event.listen(target, "checkout", _apply_pragma)
    try:
        yield
    finally:
        event.remove(target, "connect", _apply_pragma)
        event.remove(target, "checkout", _apply_pragma)
        current_tid = threading.get_ident()
        with touched_lock:
            items = list(touched)
            touched.clear()
        for tid, conn in items:
            if tid != current_tid:
                continue
            try:
                cursor = conn.cursor()
                try:
                    cursor.execute("PRAGMA busy_timeout = 5000")
                finally:
                    cursor.close()
            except sqlite3.Error:
                pass
        if engine is not None:
            engine.dispose()


def _checkpoint_sqlite(db_path: Path) -> None:
    dispose_cached_sqlite_engines()
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


class RevisionSnapshotCache:
    """Incrementally cache checkpointed empty SQLite schemas by Alembic revision.

    Each requested historical revision is built by copying the closest already-
    cached ancestor snapshot and applying only the remaining delta revisions.
    Tests receive a fresh isolated file copy in their own ``tmp_path``; all
    subsequent test-body upgrades, downgrades, repairs, and data assertions run
    against that isolated copy unmodified.
    """

    def __init__(self, root: Path) -> None:
        self._root = root
        self._root.mkdir(parents=True, exist_ok=True)
        self._script = ScriptDirectory.from_config(migrations.alembic_config())
        from storage.device_migration_target import device_boundary

        cut = device_boundary(self._script)
        self._parent_ceiling_rev = cut.down_revision if cut is not None else None
        self._ancestors: dict[str, frozenset[str]] = {}
        self._snapshots: dict[tuple[str, str], Path] = {}
        self._counter = 0

    def _ancestor_set(self, revision: str) -> frozenset[str]:
        cached = self._ancestors.get(revision)
        if cached is not None:
            return cached
        ancestors = frozenset(
            item.revision for item in self._script.iterate_revisions(revision, "base")
        )
        self._ancestors[revision] = ancestors
        return ancestors

    def _best_ancestor(self, mode: str, revision: str) -> Path | None:
        target_ancestors = self._ancestor_set(revision)
        best_path: Path | None = None
        best_size = -1
        for (snap_mode, snap_rev), snap_path in self._snapshots.items():
            if snap_mode != mode or snap_rev == "head" or snap_rev.startswith("head:"):
                continue
            snap_ancestors = self._ancestor_set(snap_rev)
            if snap_ancestors <= target_ancestors and len(snap_ancestors) > best_size:
                best_size = len(snap_ancestors)
                best_path = snap_path
        return best_path

    def _build_snapshot(self, mode: str, revision: str) -> Path:
        if revision == "head":
            current_head = ScriptDirectory.from_config(migrations.alembic_config()).get_current_head()
            key = (mode, f"head:{current_head}")
        else:
            key = (mode, revision)
        existing = self._snapshots.get(key)
        if existing is not None:
            return existing

        self._counter += 1
        snap_dir = self._root / f"snap-{self._counter}-{mode}-{revision}"
        snap_dir.mkdir(parents=True, exist_ok=True)
        snap_path = snap_dir / "vibe.sqlite"

        with warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore",
                category=SAWarning,
                message=r"Skipped unsupported reflection of expression-based index .*",
            )
            if mode == "run_migrations" and revision == "head":
                migrations.run_migrations(snap_path)
            else:
                ancestor_path = self._best_ancestor(mode, revision)
                if ancestor_path is not None:
                    shutil.copy2(ancestor_path, snap_path)
                    cfg = migrations.alembic_config(snap_path)
                    if mode == "run_migrations" and revision == self._parent_ceiling_rev:
                        cfg.attributes["parent_ceiling"] = True
                    command.upgrade(cfg, revision)
                elif mode == "run_migrations":
                    migrations.run_migrations(snap_path, revision=revision)
                else:
                    command.upgrade(migrations.alembic_config(snap_path), revision)

        _checkpoint_sqlite(snap_path)
        self._snapshots[key] = snap_path
        return snap_path

    def seed_command_upgrade(self, db_path: Path, revision: str) -> Path:
        """Clone an isolated DB migrated via ``command.upgrade(..., revision)``."""
        snap = self._build_snapshot("command_upgrade", revision)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(snap, db_path)
        dispose_cached_sqlite_engines()
        return db_path

    def seed_run_migrations(self, db_path: Path, revision: str = "head") -> Path:
        """Clone an isolated DB migrated via ``run_migrations(..., revision=revision)``."""
        snap = self._build_snapshot("run_migrations", revision)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(snap, db_path)
        dispose_cached_sqlite_engines()
        return db_path
