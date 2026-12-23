from __future__ import annotations

import json
import logging
import shutil
import sqlite3
import stat
import tempfile
import threading
from contextlib import closing
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import Connection, func, select

from config import paths
from config.atomic_io import read_snapshot
from config.discovered_chats import DiscoveredChatsStore
from config.json_time import (
    json_dumps as _json_dumps,
    utc_now_iso as _utc_now_iso,
)
from config.v2_sessions import (
    SessionState,
    infer_platform_from_thread_ids,
    is_legacy_session_mapping_key,
    load_session_state_from_json,
    migrate_session_state_active_polls,
    migrate_session_state_mappings,
)
from config.v2_settings import SettingsState, load_settings_state_from_json
from storage.backups import (
    BACKUP_MANIFEST_VERSION,
    DirectBackupEdge,
    begin_sqlite_backup_validation,
    complete_sqlite_backup_validation,
    next_backup_sequence,
    prune_state_backups,
)
from storage.compatibility import (
    COMPATIBILITY_EPOCH_KEY, parse_compatibility_epoch, require_supported_compatibility_epoch,
)
from storage.db import create_sqlite_engine, resolve_sqlite_path
from storage.lock import MigrationFileLock, migration_lock_path_for
from storage.migrations import _epoch3_omission_recorded, guard_source_checkout_default_state_migration, run_migrations
from storage.models import (
    agents,
    agent_sessions,
    agent_runs,
    auth_codes,
    imported_state_tables,
    run_definitions,
    runtime_records,
    scope_settings,
    scopes,
    state_meta,
)
from storage.sessions_service import SESSIONS_LAST_ACTIVITY_KEY, SQLiteSessionsService
from storage.settings_service import SQLiteSettingsService, upsert_scope

JSON_IMPORT_MARKER = "json_import_completed_at"
BACKGROUND_IMPORT_MARKER = "background_json_import_completed_at"
PROVISION_EXPIRY_MARKER = "migrations.vault_provision_expiry.v1"
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MigrationImportReport:
    db_path: Path
    imported: bool
    backup_path: Path | None = None
    counts: dict[str, int] = field(default_factory=dict)
    backup_attempt_id: str | None = None
    direct_backup_edge: DirectBackupEdge | None = None
    schema_check: str = "probe"


_ordinary_miss: ContextVar[tuple[Path, tuple[int, int] | None] | None] = ContextVar('ordinary_miss', default=None)
_ensured_lock = threading.Lock()
_ensured_targets: dict[tuple[Path, Path], tuple[tuple[int, int], MigrationImportReport]] = {}


def _registry_identity(path: Path) -> tuple[int, int] | None:
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino


def _remember_ensure(key, report, *, observed_identity=None):
    identity = observed_identity if observed_identity is not None else _registry_identity(key[0])
    if identity is not None:
        previous = _ensured_targets.get(key)
        if (observed_identity is not None and previous and previous[0] == identity
                and report.backup_attempt_id is None):
            # A waiter cannot revoke the service's own validation before readiness.
            report = replace(report, backup_attempt_id=previous[1].backup_attempt_id)
        # The direct service edge belongs to this invocation, not the ensure
        # cache shared by later callers (including a later lock acquisition).
        cached = replace(report, direct_backup_edge=None) if report.direct_backup_edge is not None else report
        _ensured_targets[key] = (identity, cached)


def validated_sqlite_backup_attempt(db_path: Path) -> str | None:
    """The exact backup attempt this process validated, never one guessed from disk."""
    target = db_path.expanduser().resolve()
    with _ensured_lock:
        attempts = {
            report.backup_attempt_id
            for (database, _state_dir), (_identity, report) in _ensured_targets.items()
            if database == target and report.backup_attempt_id is not None
        }
    return attempts.pop() if len(attempts) == 1 else None


def reset_ensured_sqlite_state() -> None:
    """Forget which targets this process already ensured.

    Production relies on process lifetime: a target is ensured once and stays
    ensured. Tests call this around isolated homes so a rebuilt database is
    migrated again instead of trusting a previous test's result.
    """

    with _ensured_lock:
        _ensured_targets.clear()


@lru_cache(maxsize=1)
def _installed_schema_revision() -> str | None:
    from storage.migrations import _script_directory, alembic_config

    return _script_directory(alembic_config()).get_current_head()


@lru_cache(maxsize=1)
def _installed_schema_epoch() -> int:
    from storage.migrations import _script_directory, alembic_config, declared_compatibility_epoch

    script = _script_directory(alembic_config())
    return declared_compatibility_epoch(script, set(script.get_heads()))


def _valid_import_receipts(values: tuple, *, allow_missing_deferred: bool = False,
                           pending_instance: str | None = None) -> bool:
    try:
        for value in values[:2]:
            timestamp = json.loads(value)
            if not isinstance(timestamp, str) or datetime.fromisoformat(timestamp).tzinfo is None:
                return False
        if values[3] != "true":
            return False
        if values[2] is None and allow_missing_deferred:
            return True
        marker = json.loads(values[2])
        return (
            isinstance(marker, dict)
            and type(marker.get("schema_version")) is int
            and (
                (marker.get("state"), marker["schema_version"]) in {("completed", 3), ("sealed_unattributed", 2)}
                or (bool(pending_instance) and marker.get('state') == 'pending'
                    and marker['schema_version'] == 2 and marker.get('instance_id') == pending_instance)
            )
        )
    except (TypeError, ValueError):
        return False


def completed_sqlite_imports(conn: sqlite3.Connection, *, additive_upgrade_db: Path | None = None) -> bool:
    """Prove importer work is complete or this upgrade has nothing left to import."""
    from storage.resource_access_service import LEGACY_DEFERRED_CONTEXT_MIGRATION_KEY, unpaired_deferred_import_is_noop

    row = conn.execute(
        "SELECT (SELECT value_json FROM state_meta WHERE key = ?), "
        "(SELECT value_json FROM state_meta WHERE key = ?), "
        "(SELECT value_json FROM state_meta WHERE key = ?), "
        "(SELECT value_json FROM state_meta WHERE key = ?)",
        (JSON_IMPORT_MARKER, BACKGROUND_IMPORT_MARKER, LEGACY_DEFERRED_CONTEXT_MIGRATION_KEY, PROVISION_EXPIRY_MARKER),
    ).fetchone()
    if additive_upgrade_db is not None and row[2] is None:
        return _valid_import_receipts(row, allow_missing_deferred=True) and unpaired_deferred_import_is_noop(conn, additive_upgrade_db)
    return _valid_import_receipts(row)


def probe_current_sqlite_state(db_path: Path | None = None, *, pending_instance: str | None = None) -> bool:
    """Read-only proof; only push attestation can tolerate a pending kind backfill.

    A paired home can legitimately await its own resource-context backfill
    after all schema work completed. Never treat this as general admission.
    """
    return _probe_current_sqlite_state(db_path, previously_ensured=False, pending_instance=pending_instance)


def _probe_current_sqlite_state(db_path: Path | None, *, previously_ensured: bool,
                                pending_instance: str | None = None,
                                installed: tuple[str, int] | None = None) -> bool:
    """Check existing completion receipts without acquiring a lock, engine, or repair.

    One bounded SELECT observes the revision and all receipts in the same SQLite
    snapshot. This does not extend that snapshot to the caller's later operation;
    the existing process-lifetime ensure contract is unchanged.
    """
    from storage.resource_access_service import LEGACY_DEFERRED_CONTEXT_MIGRATION_KEY

    try:
        target_db = resolve_sqlite_path(db_path)
        with closing(sqlite3.connect(f"{target_db.as_uri()}?mode=ro", uri=True, timeout=0)) as conn:
            conn.execute("PRAGMA query_only = ON")
            query = (
                "SELECT version_num, "
                "(SELECT value_json FROM state_meta WHERE key = ?), "
                "(SELECT value_json FROM state_meta WHERE key = ?), "
                "(SELECT value_json FROM state_meta WHERE key = ?), "
                "(SELECT value_json FROM state_meta WHERE key = ?), "
                "(SELECT value_json FROM state_meta WHERE key = ?), "
                "(SELECT value_json FROM state_meta WHERE key = ?) "
                "FROM alembic_version LIMIT 2"
            )
            parameters = (JSON_IMPORT_MARKER, BACKGROUND_IMPORT_MARKER, LEGACY_DEFERRED_CONTEXT_MIGRATION_KEY,
                          PROVISION_EXPIRY_MARKER, COMPATIBILITY_EPOCH_KEY, 'storage.epoch3_backup_skipped')
            rows = conn.execute(query, parameters).fetchall()
            if len(rows) != 1:
                return False
            stamp, epoch = rows[0][0], parse_compatibility_epoch(rows[0][5])
            require_supported_compatibility_epoch(epoch)
            if installed is not None:
                # A queued repair needs positive proof, never a memo, parent ceiling
                # or an inference about a missing deferred-context receipt.
                return ((stamp, epoch) == installed
                        and (stamp != '20261114_0089' or _epoch3_omission_recorded(rows[0][6]))
                        and _valid_import_receipts(rows[0][1:5]))
            from storage.migrations import HEAD_EPOCH, _startup_head
            from storage.registry_binding import RegistryBinding
            if epoch == HEAD_EPOCH and stamp == _startup_head() and stamp is not None:
                RegistryBinding(target_db).check()
            else:
                from storage.device_migration_target import cut_epoch, device_boundary
                from storage.migrations import alembic_config, _script_directory
                graph = _script_directory(alembic_config(target_db))
                cut = device_boundary(graph)
                boundary_epoch = cut_epoch(cut) if cut is not None else None
                if cut is not None and stamp == cut.down_revision and epoch == boundary_epoch - 1:
                    # A memo for this predecessor must not short-circuit a later
                    # service-owned migration in the same interpreter.
                    from storage.db import sqlite_url
                    from storage.device_migration_target import live_guard
                    if live_guard(sqlite_url(target_db)) is not None:
                        return False
                    # Receipts at the ceiling do not establish that a later build's
                    # application schema exists. Let locked preflight classify it.
                    if not previously_ensured and set(graph.get_heads()) != {cut.revision}:
                        from storage.migrations import _compatible_schema_problem
                        if _compatible_schema_problem(conn, script=graph):
                            return False
                elif stamp != _installed_schema_revision() or epoch != _installed_schema_epoch():
                    return False
            if stamp == '20261114_0089':
                _epoch3_omission_recorded(rows[0][6])
            # Import repair already completed in this process on this inode.
            # A fresh home need not have a terminal deferred-context receipt.
            # Its memo substitutes only for import receipts, never cut admission.
            if previously_ensured:
                return True
            receipts = rows[0][1:5]
            if _valid_import_receipts(receipts, pending_instance=pending_instance):
                return True
            if receipts[2] is None and _valid_import_receipts(receipts, allow_missing_deferred=True):
                from storage.resource_access_service import unpaired_deferred_import_is_noop

                return unpaired_deferred_import_is_noop(conn, target_db, allow_missing_config=True)
            return False
    except sqlite3.OperationalError as exc:
        from storage.db import _is_sqlite_busy

        if previously_ensured and (_is_sqlite_busy(exc) or 'locked' in str(exc).lower()):
            raise  # Do not turn a busy observation into an unbounded repair lock wait.
        return False
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return False


def ensure_sqlite_state(
    *,
    db_path: Path | None = None,
    state_dir: Path | None = None,
    primary_platform: str | Callable[[], str | None] | None = None,
) -> MigrationImportReport:
    """Prove current state read-only, or run the conservative repair path once.

    CLI and service callers share this precondition. Preserve the existing
    process-lifetime memo: a successful ensure is not a live replacement or
    concurrent-version exclusion protocol.
    """
    target_db = resolve_sqlite_path(db_path)
    target_state_dir = (state_dir or paths.get_state_dir()).expanduser().resolve()
    guard_source_checkout_default_state_migration(target_db, state_dir=target_state_dir)
    ensured_key = (target_db, target_state_dir)
    with _ensured_lock:
        memo = _ensured_targets.get(ensured_key)
    identity = _registry_identity(target_db)
    ensured = memo[1] if memo is not None and memo[0] == identity else None
    if ensured is not None:
        from core import device_channel_release

        if not device_channel_release.SHIPS_V1:
            return ensured  # Ordinary OFF process: same inode, no writer can issue a cut here.
        from storage.device_migration_target import device_boundary
        from storage.migrations import _script_directory, _startup_head, alembic_config

        if _startup_head() is None and device_boundary(_script_directory(alembic_config(target_db))) is None:
            return ensured
    if (_probe_current_sqlite_state(target_db, previously_ensured=True) if ensured is not None
            else probe_current_sqlite_state(target_db)):
        if ensured is not None:
            return ensured
        report = MigrationImportReport(db_path=target_db, imported=False)
        with _ensured_lock:
            _remember_ensure(ensured_key, report)
        return report
    # Only a legacy import can need the platform. Don't parse config.json on
    # either a process memo hit or a successful read-only database probe.
    if primary_platform is None:
        primary_platform = resolve_primary_platform_from_config(target_state_dir)
    elif callable(primary_platform):
        primary_platform = primary_platform()
    token = _ordinary_miss.set((target_db, identity))
    try:
        return repair_sqlite_state(db_path=db_path, state_dir=state_dir, primary_platform=primary_platform)
    finally:
        _ordinary_miss.reset(token)


def _completed_while_waiting(db_path, target, identity, installed) -> bool:
    """Recheck the same existing file on both sides of one read-only snapshot."""
    from storage.db import sqlite_url
    from storage.device_migration_target import live_guard

    def unchanged():
        if resolve_sqlite_path(db_path) != target:
            return False
        info = target.stat()
        return stat.S_ISREG(info.st_mode) and info.st_size > 0 and (info.st_dev, info.st_ino) == identity

    try:
        return (unchanged() and live_guard(sqlite_url(target)) is None
                and _probe_current_sqlite_state(target, previously_ensured=False, installed=installed)
                and unchanged())
    except Exception:
        return False  # Only a successful proof may replace the conservative repair.


def repair_sqlite_state(
    *,
    db_path: Path | None = None,
    state_dir: Path | None = None,
    primary_platform: str | None = None,
    include_counts: bool = True,
) -> MigrationImportReport:
    """Create/migrate/import state, retaining the full conservative repair path.

    Service startup does not consume diagnostic row counts; omit those scans
    there without bypassing migration or the service's own backup validation.
    """
    target_db = resolve_sqlite_path(db_path)
    target_state_dir = (state_dir or paths.get_state_dir()).expanduser().resolve()
    guard_source_checkout_default_state_migration(target_db, state_dir=target_state_dir)
    ensured_key = (target_db, target_state_dir)
    if not target_db.exists() or not target_db.stat().st_size:
        _ensure_sqlite_target_dirs(
            target_state_dir=target_state_dir,
            target_db=target_db,
            use_default_dirs=db_path is None and state_dir is None,
        )
    miss = _ordinary_miss.get()
    installed = None
    if miss is not None:
        _ordinary_miss.set(None)  # Consume once; a nested explicit repair is not an ordinary opener.
        if miss[0] == target_db and miss[1] is not None:
            try:
                # Declaring the installed epoch can parse the migration graph on a cold open.
                revision = _installed_schema_revision()
                if revision is not None:
                    installed = revision, _installed_schema_epoch()
            except Exception:
                pass  # Let normal preflight diagnose the graph.
    # The same lock `run_migrations` takes, re-entered rather than duplicated,
    # and derived from the database so the two can never resolve differently.
    # Held across the JSON import as well: the import is the other half of
    # establishing this database, and a second process must not start migrating
    # it in between.
    with MigrationFileLock(migration_lock_path_for(target_db), timeout_seconds=None):
        if (installed is not None and miss is not None
                and _completed_while_waiting(db_path, target_db, miss[1], installed)):
            report = MigrationImportReport(db_path=target_db, imported=False)
            with _ensured_lock:
                _remember_ensure(ensured_key, report, observed_identity=miss[1])
            return report
        decision = run_migrations(target_db, prune_backups_after_upgrade=False)
        # Populated upgrades must pass read-only space admission before even
        # creating backups/. The migration owner rechecks under this same lock.
        _ensure_sqlite_target_dirs(
            target_state_dir=target_state_dir,
            target_db=target_db,
            use_default_dirs=db_path is None and state_dir is None,
        )
        if decision.compatible_open or decision.skip_snapshot or (decision.backup_omitted and decision.imports_complete):
            # Compatible-open belongs to the newer runtime. A no-copy batch
            # proved there was no importer work on its preflight snapshot. An omitted epoch-3
            # copy may short-circuit ONLY with that independent completion proof.
            # Pending importer work below must still run exactly as before.
            report = MigrationImportReport(
                db_path=target_db, imported=False, direct_backup_edge=decision.direct_backup_edge,
                schema_check=decision.schema_check,
            )
            with _ensured_lock:
                _remember_ensure(ensured_key, report)
            return report
        backup_attempt = None
        if not decision.backup_omitted:
            try:
                backup_attempt = begin_sqlite_backup_validation(target_db)
            except OSError:
                logger.warning("Could not track SQLite backup validation; retaining backups", exc_info=True)
        engine = create_sqlite_engine(target_db, synchronous_full=True)
        report: MigrationImportReport | None = None
        try:
            backup_path: Path | None = None
            with engine.begin() as conn:
                _retire_legacy_provisions_once(conn)
                if _has_import_marker(conn):
                    imported_background = False
                    background_counts: dict[str, int] = {}
                    if not _has_background_import_marker(conn):
                        backup_path = _backup_json_state(target_state_dir)
                        background_counts = _import_background_state(conn, target_state_dir)
                        _set_background_import_marker(conn)
                        _validate_import(conn, _current_counts(conn))
                        imported_background = bool(
                            background_counts.get("background_scheduled_tasks")
                            or background_counts.get("background_watches")
                            or background_counts.get("background_runs_imported")
                        )
                    data_migration_counts = _run_sqlite_data_migrations(conn)
                    report = MigrationImportReport(
                        db_path=target_db,
                        imported=imported_background,
                        backup_path=backup_path,
                        counts=background_counts | data_migration_counts,
                    )
                else:
                    _clear_imported_state(conn)

            if report is not None and include_counts:
                # Report-only scans must not extend a migration's writer hold.
                # Initial import validation below keeps its original boundary.
                with engine.connect() as conn:
                    report = replace(report, counts=_current_counts(conn) | report.counts)

            if report is None:
                backup_path = _backup_json_state(target_state_dir)
                parsed = _parse_json_state(target_state_dir, primary_platform=primary_platform)
                _write_parsed_state(target_db, parsed)

                with engine.begin() as conn:
                    discovered_count = _import_discovered_chats(conn, parsed.discovered)
                    background_counts = _import_background_state(conn, target_state_dir)
                    data_migration_counts = _run_sqlite_data_migrations(conn)
                    counts = _current_counts(conn)
                    counts["discovered_scopes"] = discovered_count
                    counts.update(background_counts)
                    counts.update(data_migration_counts)
                    if parsed.discovered_skipped:
                        counts["discovered_chats_skipped"] = 1
                    _validate_import(conn, counts)
                    _set_import_marker(conn)
                    _set_background_import_marker(conn)
                    report = MigrationImportReport(
                        db_path=target_db,
                        imported=True,
                        backup_path=backup_path,
                        counts=_current_counts(conn)
                        | {"discovered_scopes": discovered_count}
                        | background_counts
                        | data_migration_counts
                        | ({"discovered_chats_skipped": 1} if parsed.discovered_skipped else {}),
                    )
        finally:
            engine.dispose()
        if report is None:
            raise RuntimeError("SQLite state initialization completed without a report")
        report = replace(report, direct_backup_edge=decision.direct_backup_edge, schema_check=decision.schema_check)
        if not decision.backup_omitted:
            try:
                complete_sqlite_backup_validation(target_db, backup_attempt)
            except OSError:
                logger.warning("SQLite state validated without expiry evidence; retaining backups", exc_info=True)
            else:
                report = replace(report, backup_attempt_id=backup_attempt)
            prune_state_backups(target_state_dir / "backups")
        elif decision.fresh_registry and report.backup_path is not None:
            # The completed JSON import owns this snapshot, not the no-copy SQLite edge.
            prune_state_backups(target_state_dir / "backups", sqlite_retention=None)
        with _ensured_lock:
            _remember_ensure(ensured_key, report)
        return report


def _ensure_sqlite_target_dirs(*, target_state_dir: Path, target_db: Path, use_default_dirs: bool) -> None:
    if use_default_dirs:
        paths.ensure_data_dirs()
        return
    target_state_dir.mkdir(parents=True, exist_ok=True)
    target_db.parent.mkdir(parents=True, exist_ok=True)


def resolve_primary_platform_from_config(state_dir: Path | None = None) -> str | None:
    """Best-effort primary platform lookup for store-level SQLite bootstrap."""
    config_paths = _candidate_config_paths(state_dir)
    for config_path in config_paths:
        platform = _resolve_primary_platform_from_config_path(config_path)
        if platform is not None:
            return platform
    return None


def _candidate_config_paths(state_dir: Path | None) -> list[Path]:
    if state_dir is None:
        return [paths.get_config_path()]

    state_path = Path(state_dir).expanduser().resolve()
    candidates: list[Path] = []
    if state_path.name == "state":
        candidates.append(state_path.parent / "config" / "config.json")
    candidates.append(state_path / "config.json")
    return candidates


def _resolve_primary_platform_from_config_path(config_path: Path) -> str | None:
    try:
        if not config_path.exists():
            return None
        payload = json.loads(read_snapshot(config_path, encoding="utf-8"))
    except Exception:
        return None

    if not isinstance(payload, dict):
        return None

    platforms = payload.get("platforms")
    if isinstance(platforms, dict):
        primary = platforms.get("primary")
        if isinstance(primary, str) and primary.strip():
            return primary.strip()

    platform = payload.get("platform")
    if isinstance(platform, str) and platform.strip():
        return platform.strip()
    return None


def _has_import_marker(conn: Connection) -> bool:
    return (
        conn.execute(select(state_meta.c.value_json).where(state_meta.c.key == JSON_IMPORT_MARKER)).scalar_one_or_none()
        is not None
    )


def _has_background_import_marker(conn: Connection) -> bool:
    return (
        conn.execute(
            select(state_meta.c.value_json).where(state_meta.c.key == BACKGROUND_IMPORT_MARKER)
        ).scalar_one_or_none()
        is not None
    )


def _set_import_marker(conn: Connection) -> None:
    now = _utc_now_iso()
    conn.execute(
        state_meta.insert().values(
            key=JSON_IMPORT_MARKER,
            value_json=_json_dumps(now),
            updated_at=now,
        )
    )


def _set_background_import_marker(conn: Connection) -> None:
    now = _utc_now_iso()
    conn.execute(
        state_meta.delete().where(state_meta.c.key == BACKGROUND_IMPORT_MARKER),
    )
    conn.execute(
        state_meta.insert().values(
            key=BACKGROUND_IMPORT_MARKER,
            value_json=_json_dumps(now),
            updated_at=now,
        )
    )


def _retire_legacy_provisions_once(conn: Connection) -> None:
    receipt = state_meta.c.key == PROVISION_EXPIRY_MARKER
    if conn.execute(select(state_meta.c.value_json).where(receipt)).scalar_one_or_none() == "true":
        return
    from storage.vault_service import retire_legacy_provision_requests

    # Called under the migration file lock, after schema upgrade; the receipt and
    # all transitions commit together. Older binaries understand the terminal rows.
    conn.execute(state_meta.insert().prefix_with("OR REPLACE").values(
        key=PROVISION_EXPIRY_MARKER, value_json="true", updated_at=_utc_now_iso(),
    ))
    retire_legacy_provision_requests(conn)


def _run_sqlite_data_migrations(conn: Connection) -> dict[str, int]:
    from storage.resource_access_service import migrate_legacy_deferred_resource_contexts

    return migrate_legacy_deferred_resource_contexts(conn)


def _backup_json_state(state_dir: Path) -> Path:
    backups_dir = state_dir / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    existing_suffixes: list[int] = []
    prefix = f"sqlite-state-migration-{timestamp}"
    for entry in backups_dir.iterdir():
        if entry.name == prefix:
            existing_suffixes.append(0)
            continue
        if entry.name.startswith(prefix + "-") and entry.name[len(prefix) + 1 :].isdigit():
            existing_suffixes.append(int(entry.name[len(prefix) + 1 :]))
    suffix = max(existing_suffixes, default=-1) + 1
    backup_path = backups_dir / f"{prefix}{f'-{suffix}' if suffix else ''}"
    while backup_path.exists():
        suffix += 1
        backup_path = backups_dir / f"{prefix}-{suffix}"
    backup_path.mkdir(parents=True)

    try:
        manifest: dict[str, Any] = {
            "schema_version": BACKUP_MANIFEST_VERSION,
            "managed_by": "avibe",
            "kind": "json-state-migration",
            "created_at": _utc_now_iso(),
            # Recorded here for the same reason the sqlite window records it:
            # nothing reading this directory later can tell what a clock did
            # between two snapshots. Written by both kinds so that reading the
            # order off the timestamps stays a compatibility path for backups an
            # older release made, rather than a rule still in use.
            "backup_sequence": next_backup_sequence(backups_dir),
            "files": {},
        }
        for name in (
            "settings.json",
            "sessions.json",
            "discovered_chats.json",
            "scheduled_tasks.json",
            "watches.json",
        ):
            source = state_dir / name
            if not source.exists():
                manifest["files"][name] = {"present": False}
                continue
            target = backup_path / name
            shutil.copy2(source, target)
            stat = source.stat()
            manifest["files"][name] = {
                "present": True,
                "size": stat.st_size,
                "mtime_ns": stat.st_mtime_ns,
            }
        task_requests = state_dir / "task_requests"
        if task_requests.exists():
            shutil.copytree(task_requests, backup_path / "task_requests")
            manifest["files"]["task_requests"] = {"present": True}
        else:
            manifest["files"]["task_requests"] = {"present": False}

        (backup_path / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    except Exception:
        shutil.rmtree(backup_path, ignore_errors=True)
        raise
    return backup_path


@dataclass
class _ParsedState:
    settings: SettingsState
    sessions: SessionState
    discovered: DiscoveredChatsStore
    discovered_skipped: bool = False


def _parse_json_state(state_dir: Path, *, primary_platform: str | None) -> _ParsedState:
    settings = _load_settings_from_copy(state_dir / "settings.json")
    sessions = _load_sessions_from_copy(state_dir / "sessions.json", primary_platform=primary_platform)
    discovered, discovered_skipped = _load_discovered_chats_for_import(state_dir / "discovered_chats.json")
    return _ParsedState(
        settings=settings,
        sessions=sessions,
        discovered=discovered,
        discovered_skipped=discovered_skipped,
    )


def _load_settings_from_copy(source: Path) -> SettingsState:
    with tempfile.TemporaryDirectory() as tmpdir:
        target = Path(tmpdir) / "settings.json"
        if source.exists():
            shutil.copy2(source, target)
        state, _migrated = load_settings_state_from_json(target)
        return state


def _load_sessions_from_copy(source: Path, *, primary_platform: str | None) -> SessionState:
    with tempfile.TemporaryDirectory() as tmpdir:
        target = Path(tmpdir) / "sessions.json"
        if source.exists():
            shutil.copy2(source, target)
        state = load_session_state_from_json(target)
        _migrate_session_state_for_import(state, primary_platform=primary_platform)
        return state


def _load_discovered_chats_for_import(source: Path) -> tuple[DiscoveredChatsStore, bool]:
    if not source.exists():
        return DiscoveredChatsStore(source), False
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
        _validate_discovered_chats_payload(payload)
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        logger.warning(
            "Skipping discovered_chats.json during SQLite import; settings and sessions will still be migrated: %s",
            exc,
        )
        return DiscoveredChatsStore(source.with_name(f".{source.name}.skipped-for-sqlite-import")), True
    return DiscoveredChatsStore(source), False


def _validate_discovered_chats_payload(payload: Any) -> None:
    if not isinstance(payload, dict):
        raise ValueError("discovered_chats.json must contain a JSON object")

    raw_platforms = payload.get("platforms", {})
    if raw_platforms is None:
        return
    if not isinstance(raw_platforms, dict):
        raise ValueError("discovered_chats.json platforms must contain a JSON object")

    for platform, chats in raw_platforms.items():
        if not isinstance(chats, dict):
            raise ValueError(f"discovered_chats.json platform {platform!r} must contain a JSON object")
        for chat_id, chat_payload in chats.items():
            if not isinstance(chat_payload, dict):
                raise ValueError(
                    f"discovered_chats.json chat {platform!r}/{chat_id!r} must contain a JSON object"
                )


def _migrate_session_state_for_import(state: SessionState, *, primary_platform: str | None) -> None:
    if primary_platform is not None and not primary_platform.strip():
        raise ValueError("primary_platform must be non-empty when provided")

    needs_default_platform = False
    for data in state.active_polls.values():
        if not isinstance(data, dict) or data.get("platform"):
            continue
        settings_key = data.get("settings_key", "")
        if not isinstance(settings_key, str) or "::" not in settings_key or not settings_key.split("::", 1)[0]:
            needs_default_platform = True
            break

    if not needs_default_platform:
        for scope_key, agent_maps in state.session_mappings.items():
            # Only a legacy raw key can need a platform; ask the one definition
            # the migration itself uses, so the preflight cannot reject state
            # that the migration would leave untouched.
            if not is_legacy_session_mapping_key(scope_key, agent_maps):
                continue
            if not infer_platform_from_thread_ids(agent_maps):
                needs_default_platform = True
                break

    if needs_default_platform and primary_platform is None:
        raise ValueError(
            "primary_platform is required to import legacy sessions.json entries that do not encode a platform"
        )

    default_platform = primary_platform or ""
    migrate_session_state_active_polls(state, default_platform)
    migrate_session_state_mappings(state, default_platform)


def _clear_imported_state(conn: Connection) -> None:
    for table in imported_state_tables:
        conn.execute(table.delete())
    conn.execute(state_meta.delete().where(state_meta.c.key == JSON_IMPORT_MARKER))
    conn.execute(state_meta.delete().where(state_meta.c.key == BACKGROUND_IMPORT_MARKER))
    conn.execute(state_meta.delete().where(state_meta.c.key == SESSIONS_LAST_ACTIVITY_KEY))


def _write_parsed_state(db_path: Path, parsed: _ParsedState) -> None:
    settings_service = SQLiteSettingsService(db_path)
    sessions_service = SQLiteSessionsService(db_path)
    try:
        settings_service.save_state(parsed.settings)
        sessions_service.save_state(parsed.sessions)
    finally:
        settings_service.close()
        sessions_service.close()


def _import_discovered_chats(conn: Connection, discovered: DiscoveredChatsStore) -> int:
    now = _utc_now_iso()
    count = 0
    for platform, chats in discovered.state.chats.items():
        for chat_id, chat in chats.items():
            upsert_scope(
                conn,
                str(platform),
                "channel",
                str(chat_id),
                display_name=chat.name,
                native_type=chat.chat_type,
                is_private=chat.is_private,
                supports_threads=chat.supports_topics,
                metadata={
                    "username": chat.username,
                    "is_forum": chat.is_forum,
                    "last_seen_at": chat.last_seen_at,
                },
                now=now,
            )
            count += 1
    return count


def _import_background_state(conn: Connection, state_dir: Path) -> dict[str, int]:
    task_count = _import_scheduled_tasks(conn, state_dir / "scheduled_tasks.json")
    watch_count = _import_watches(conn, state_dir / "watches.json")
    request_count = _import_task_requests(conn, state_dir / "task_requests")
    runtime_count = _import_watch_runtime(conn, state_dir / "watch_runtime.json")
    return {
        "background_scheduled_tasks": task_count,
        "background_watches": watch_count,
        "background_runs_imported": request_count + runtime_count,
    }


def _import_scheduled_tasks(conn: Connection, source: Path) -> int:
    payload = _read_json_object(source)
    count = 0
    for item in payload.get("tasks", []) if isinstance(payload, dict) else []:
        if not isinstance(item, dict):
            continue
        conn.execute(
            run_definitions.insert().values(
                id=str(item.get("id") or ""),
                definition_type="scheduled",
                name=item.get("name"),
                agent_name=item.get("agent_name"),
                session_policy="existing",
                session_id=item.get("session_id"),
                legacy_session_key=item.get("session_key") or None,
                prompt=item.get("prompt") or "",
                message=item.get("message") or item.get("prompt") or "",
                message_payload_json=None,
                schedule_type=item.get("schedule_type") or "",
                cron=item.get("cron"),
                run_at=item.get("run_at"),
                timezone=item.get("timezone") or "UTC",
                command_json=None,
                shell_command=None,
                prefix=None,
                cwd=None,
                mode=None,
                timeout_seconds=None,
                lifetime_timeout_seconds=None,
                retry_exit_codes_json=None,
                retry_delay_seconds=None,
                post_to=item.get("post_to"),
                deliver_key=item.get("deliver_key"),
                enabled=1 if item.get("enabled", True) else 0,
                deleted_at=None,
                created_at=item.get("created_at") or _utc_now_iso(),
                updated_at=item.get("updated_at") or item.get("created_at") or _utc_now_iso(),
                last_started_at=None,
                last_finished_at=None,
                retired_at=item.get("retired_at"),
                retirement_reason=item.get("retirement_reason"),
                last_event_at=None,
                last_run_at=item.get("last_run_at"),
                last_error=item.get("last_error"),
                last_exit_code=None,
                last_run_id=None,
                metadata_json=_json_dumps({}),
            )
        )
        count += 1
    return count


def _import_watches(conn: Connection, source: Path) -> int:
    payload = _read_json_object(source)
    count = 0
    for item in payload.get("watches", []) if isinstance(payload, dict) else []:
        if not isinstance(item, dict):
            continue
        conn.execute(
            run_definitions.insert().values(
                id=str(item.get("id") or ""),
                definition_type="watch",
                name=item.get("name"),
                agent_name=item.get("agent_name"),
                session_policy="existing",
                session_id=item.get("session_id"),
                legacy_session_key=item.get("session_key") or None,
                prompt=None,
                message=item.get("message") or item.get("prefix"),
                message_payload_json=None,
                schedule_type=None,
                cron=None,
                run_at=None,
                timezone=None,
                command_json=_json_dumps(item.get("command") or []),
                shell_command=item.get("shell_command"),
                prefix=item.get("prefix"),
                cwd=item.get("cwd"),
                mode=item.get("mode") or "once",
                timeout_seconds=float(item.get("timeout_seconds", 21600.0)),
                lifetime_timeout_seconds=float(item.get("lifetime_timeout_seconds", 0.0)),
                retry_exit_codes_json=_json_dumps(item.get("retry_exit_codes") or []),
                retry_delay_seconds=float(item.get("retry_delay_seconds", 30.0)),
                post_to=item.get("post_to"),
                deliver_key=item.get("deliver_key"),
                enabled=1 if item.get("enabled", True) else 0,
                deleted_at=None,
                created_at=item.get("created_at") or _utc_now_iso(),
                updated_at=item.get("updated_at") or item.get("created_at") or _utc_now_iso(),
                last_started_at=item.get("last_started_at"),
                last_finished_at=item.get("last_finished_at"),
                retired_at=item.get("retired_at"),
                retirement_reason=None,
                last_event_at=item.get("last_event_at"),
                last_run_at=None,
                last_error=item.get("last_error"),
                last_exit_code=item.get("last_exit_code"),
                last_run_id=None,
                metadata_json=_json_dumps({}),
            )
        )
        count += 1
    return count


def _import_task_requests(conn: Connection, root: Path) -> int:
    count = 0
    for status_dir, status in (("pending", "queued"), ("processing", "queued"), ("completed", "succeeded")):
        directory = root / status_dir
        if not directory.exists():
            continue
        for path in sorted(directory.glob("*.json")):
            item = _read_json_object(path)
            if not item:
                continue
            ok = item.get("ok")
            run_status = "failed" if status_dir == "completed" and ok is False else status
            created_at = item.get("created_at") or item.get("completed_at") or _utc_now_iso()
            conn.execute(
                agent_runs.insert().values(
                    id=str(item.get("id") or path.stem),
                    definition_id=item.get("definition_id") or item.get("task_id"),
                    run_type=item.get("request_type") or "hook_send",
                    status=run_status,
                    source_kind="scheduler" if item.get("task_id") else "cli",
                    source_actor=None,
                    parent_run_id=None,
                    agent_name=item.get("agent_name"),
                    agent_id=None,
                    agent_backend=item.get("agent_backend"),
                    model=item.get("model"),
                    reasoning_effort=item.get("reasoning_effort"),
                    session_policy="existing" if item.get("session_id") else None,
                    session_id=item.get("session_id"),
                    legacy_session_key=item.get("session_key"),
                    post_to=item.get("post_to"),
                    deliver_key=item.get("deliver_key"),
                    prompt=item.get("prompt"),
                    message=item.get("message") or item.get("prompt"),
                    message_payload_json=None,
                    result_text=None,
                    result_payload_json=None,
                    message_ids_json=None,
                    cancel_requested=0,
                    cancel_requested_at=None,
                    pid=None,
                    exit_code=None,
                    error=item.get("error"),
                    stdout=None,
                    stderr=None,
                    created_at=created_at,
                    started_at=None,
                    completed_at=item.get("completed_at"),
                    updated_at=item.get("completed_at") or created_at,
                    metadata_json=_json_dumps({"ok": ok} if ok is not None else {}),
                )
            )
            count += 1
    return count


def _import_watch_runtime(conn: Connection, source: Path) -> int:
    payload = _read_json_object(source)
    watches = payload.get("watches", {}) if isinstance(payload, dict) else {}
    if not isinstance(watches, dict):
        return 0
    count = 0
    for watch_id, item in watches.items():
        if not isinstance(item, dict):
            continue
        now = item.get("updated_at") or _utc_now_iso()
        conn.execute(
            agent_runs.insert().values(
                id=f"runtime:{watch_id}",
                definition_id=str(watch_id),
                run_type="watch_runtime",
                status="running" if item.get("running") else "completed",
                source_kind="watch",
                source_actor=None,
                parent_run_id=None,
                agent_name=None,
                agent_id=None,
                agent_backend=None,
                model=None,
                reasoning_effort=None,
                session_policy=None,
                session_id=None,
                legacy_session_key=None,
                post_to=None,
                deliver_key=None,
                prompt=None,
                message=None,
                message_payload_json=None,
                result_text=None,
                result_payload_json=None,
                message_ids_json=None,
                cancel_requested=0,
                cancel_requested_at=None,
                pid=item.get("pid"),
                exit_code=None,
                error=None,
                stdout=None,
                stderr=None,
                created_at=item.get("started_at") or now,
                started_at=item.get("started_at"),
                completed_at=None,
                updated_at=now,
                metadata_json=_json_dumps(item),
            )
        )
        count += 1
    return count


def _validate_import(conn: Connection, _counts: dict[str, int]) -> None:
    integrity = conn.exec_driver_sql("PRAGMA integrity_check").scalar_one()
    if integrity != "ok":
        raise RuntimeError(f"SQLite integrity check failed: {integrity}")


def _current_counts(conn: Connection) -> dict[str, int]:
    tables = {
        "agents": agents,
        "scopes": scopes,
        "scope_settings": scope_settings,
        "auth_codes": auth_codes,
        "agent_sessions": agent_sessions,
        "runtime_records": runtime_records,
        "run_definitions": run_definitions,
        "agent_runs": agent_runs,
    }
    return {key: int(conn.execute(select(func.count()).select_from(table)).scalar_one()) for key, table in tables.items()}


def _read_json_object(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Skipping invalid background JSON state %s: %s", path, exc)
        return {}
    return payload if isinstance(payload, dict) else {}
