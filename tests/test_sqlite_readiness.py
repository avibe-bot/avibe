"""Uncached initialization must prove readiness without the repair pipeline.

The previous entry always took the migration lock, even with complete receipts.
These tests own that startup boundary; they do not promise revalidation of a
process's cached target or a lease between ensure and a caller's later operation.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing

import pytest
from tests.migration_helpers import downgrade_legacy_schema, latest_migration_revision
from sqlalchemy import Engine, event

from storage import importer, migrations
from storage.lock import migration_lock_path_for

pytestmark = pytest.mark.no_sqlite_template

DATA_MARKER = "migrations.legacy_deferred_resource_contexts.v1"
COMPLETED = {
    "schema_version": 3,
    "state": "completed",
    "instance_id": "synthetic-personal-instance",
    "instance_kind": "personal",
    "completed_at": "2026-11-06T00:00:00+00:00",
    "updated_at": "2026-11-06T00:00:00+00:00",
}


@pytest.fixture
def ready_db(tmp_path, sqlite_db_factory):
    """A released current database with already-completed data migration."""
    db = sqlite_db_factory(tmp_path / "state" / "vibe.sqlite")
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(
            "INSERT OR REPLACE INTO state_meta (key, value_json, updated_at) VALUES (?, ?, ?)",
            (DATA_MARKER, json.dumps(COMPLETED), COMPLETED["updated_at"]),
        )
        conn.commit()
    importer.reset_ensured_sqlite_state()
    return db


def test_current_startup_is_read_only_even_behind_migration_and_sqlite_writers(
    ready_db, monkeypatch, hold_migration_lock_elsewhere,
):
    def forbidden(*args, **kwargs):
        pytest.fail("current startup entered the write-capable repair path")

    for name in (
        "MigrationFileLock", "run_migrations", "create_sqlite_engine", "_current_counts",
        "begin_sqlite_backup_validation", "complete_sqlite_backup_validation", "prune_state_backups",
        "_ensure_sqlite_target_dirs",
    ):
        monkeypatch.setattr(importer, name, forbidden)

    statements = []
    connect = sqlite3.connect

    def read_only_connect(database, *args, **kwargs):
        assert str(database).endswith("?mode=ro")
        assert kwargs["uri"] is True
        assert kwargs["timeout"] == 0
        conn = connect(database, *args, **kwargs)
        conn.set_trace_callback(statements.append)
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("CREATE TABLE forbidden_probe_write (id INTEGER)")
        return conn

    outcome = []
    errors = []

    def initialize():
        try:
            outcome.append(importer.ensure_sqlite_state(db_path=ready_db, state_dir=ready_db.parent))
        except BaseException as exc:
            errors.append(exc)

    with closing(connect(ready_db)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        monkeypatch.setattr(importer.sqlite3, "connect", read_only_connect)
        with hold_migration_lock_elsewhere(migration_lock_path_for(ready_db)):
            worker = threading.Thread(target=initialize, daemon=True)
            worker.start()
            worker.join(10)
            assert not worker.is_alive(), "ready startup waited for a migration lock"
        writer.rollback()
    assert errors == []
    assert len(outcome) == 1
    assert outcome[0].db_path == ready_db
    assert outcome[0].imported is False
    assert outcome[0].counts == {}
    assert outcome[0].backup_attempt_id is None
    reads = [sql for sql in statements if sql.startswith("SELECT")]
    assert len(reads) == 1
    assert "COUNT" not in reads[0].upper()
    assert not any(sql.startswith(("BEGIN", "COMMIT")) for sql in statements)
    with closing(connect(ready_db)) as conn:
        plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + reads[0])]
    assert sum("SEARCH state_meta USING INDEX" in step for step in plan) == 6
    # This is ordinary main readiness, not a proof of the device cut. All six
    # required metadata probes remain indexed; no private receipt is read.
    assert 'device.storage.cut.v1' not in reads[0]
    assert not any('SCAN state_meta' in step for step in plan)


def test_upgrade_retires_stale_provisions_once_without_callbacks(ready_db):
    from storage import vault_service
    from storage.db import create_sqlite_engine

    db = ready_db
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("DELETE FROM state_meta WHERE key=?", (importer.PROVISION_EXPIRY_MARKER,))
        conn.execute("INSERT INTO agent_sessions(id,agent_backend,agent_variant,session_anchor,native_session_id,"
                     "status,metadata_json,created_at,updated_at) VALUES('old','test','test','old','','archived','{}','t','t')")
        conn.executemany("INSERT INTO vault_requests(id,request_type,secret_name,status,delivery,created_at,expires_at) "
                         "VALUES(?,?,'KEY',?,'{\"card\":{\"session_id\":\"old\"}}','t',?)", [
                             ('legacy', 'provision', 'pending', None), ('archived', 'provision', 'pending', '2099-01-01'),
                             ('live', 'provision', 'pending', '2099-01-01'), ('terminal', 'provision', 'denied', None),
                             ('access', 'access', 'pending', None),
                         ])
        conn.execute("UPDATE vault_requests SET requester=? WHERE id IN ('legacy','live')", ('{\"session_id\":\"live\"}',))
    importer.ensure_sqlite_state(db_path=db, state_dir=db.parent)
    engine = create_sqlite_engine(db)
    try:
        with engine.begin() as conn:
            assert dict(conn.exec_driver_sql('SELECT id,status FROM vault_requests').all()) == {
                'legacy': 'expired', 'archived': 'expired', 'live': 'pending', 'terminal': 'denied', 'access': 'pending',
            }
            assert conn.exec_driver_sql("SELECT DISTINCT callback_status FROM vault_requests WHERE status='expired'").all() == [('skipped',)]
            assert vault_service.list_pending_request_callbacks(conn) == []
            # Older binaries can still omit expires_at; a second repair does not replay the upgrade.
            conn.exec_driver_sql("INSERT INTO vault_requests(id,request_type,status,secret_name,created_at) "
                                 "VALUES('after','provision','pending','AFTER','t')")
        importer.repair_sqlite_state(db_path=db, state_dir=db.parent)
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT status FROM vault_requests WHERE id='after'").scalar_one() == 'pending'
    finally:
        engine.dispose()


@pytest.mark.parametrize("change", [
    "old_revision", "future_revision", "empty_revision", "multiple_revisions", "missing_version_table",
    "missing_meta_table", "missing_json_import", "missing_background_import", "missing_data_marker",
    "malformed_json_import", "non_timestamp_import", "non_string_import", "malformed_data_marker",
    "pending_data_marker", "old_completed_marker", "unknown_marker_version", "bool_marker_version",
])
def test_uncertain_receipts_never_skip_existing_repair(ready_db, monkeypatch, change):
    with closing(sqlite3.connect(ready_db)) as conn:
        if change == "old_revision":
            conn.execute("UPDATE alembic_version SET version_num = '20261020_0071'")
        elif change == "future_revision":
            conn.execute("UPDATE alembic_version SET version_num = '20990101_future'")
        elif change == "empty_revision":
            conn.execute("DELETE FROM alembic_version")
        elif change == "multiple_revisions":
            conn.execute("INSERT INTO alembic_version VALUES ('20990101_other_head')")
        elif change == "missing_version_table":
            conn.execute("DROP TABLE alembic_version")
        elif change == "missing_meta_table":
            conn.execute("DROP TABLE state_meta")
        elif change.startswith("missing_"):
            key = {
                "missing_json_import": "json_import_completed_at",
                "missing_background_import": "background_json_import_completed_at",
                "missing_data_marker": DATA_MARKER,
            }[change]
            conn.execute("DELETE FROM state_meta WHERE key = ?", (key,))
        else:
            key, value = {
                "malformed_json_import": ("json_import_completed_at", "not-json"),
                "non_timestamp_import": ("json_import_completed_at", '"not-a-timestamp"'),
                "non_string_import": ("json_import_completed_at", "123"),
                "malformed_data_marker": (DATA_MARKER, "not-json"),
                "pending_data_marker": (DATA_MARKER, json.dumps({**COMPLETED, "state": "pending"})),
                "old_completed_marker": (DATA_MARKER, json.dumps({**COMPLETED, "schema_version": 2})),
                "unknown_marker_version": (DATA_MARKER, json.dumps({**COMPLETED, "schema_version": 4})),
                "bool_marker_version": (DATA_MARKER, json.dumps({**COMPLETED, "schema_version": True})),
            }[change]
            conn.execute("UPDATE state_meta SET value_json = ? WHERE key = ?", (value, key))
        conn.commit()
    assert importer.probe_current_sqlite_state(ready_db) is False

    class RepairRequired(Exception):
        pass

    def repair(**kwargs):
        assert kwargs == {"db_path": ready_db, "state_dir": ready_db.parent, "primary_platform": "avibe"}
        raise RepairRequired

    monkeypatch.setattr(importer, "repair_sqlite_state", repair)
    with pytest.raises(RepairRequired):
        importer.ensure_sqlite_state(db_path=ready_db, state_dir=ready_db.parent, primary_platform="avibe")


def test_terminal_seal_is_ready_but_fresh_unpaired_state_keeps_slow_path(ready_db, tmp_path):
    with closing(sqlite3.connect(ready_db)) as conn:
        conn.execute("UPDATE state_meta SET value_json = ? WHERE key = ?", (
            json.dumps({"state": "sealed_unattributed", "schema_version": 2, "instance_id": None}), DATA_MARKER,
        ))
        conn.commit()
    assert importer.probe_current_sqlite_state(ready_db) is True

    fresh = tmp_path / "unpaired" / "vibe.sqlite"
    importer.ensure_sqlite_state(db_path=fresh, state_dir=fresh.parent)
    with closing(sqlite3.connect(fresh)) as conn:
        assert conn.execute("SELECT value_json FROM state_meta WHERE key = ?", (DATA_MARKER,)).fetchone() is None
    assert importer.probe_current_sqlite_state(fresh) is False


@pytest.mark.parametrize("state", ["missing", "empty", "corrupt"])
def test_probe_never_creates_or_changes_unknown_files(tmp_path, state):
    db = tmp_path / "absent-directory" / "vibe.sqlite"
    if state != "missing":
        db.parent.mkdir()
        db.write_bytes(b"" if state == "empty" else b"not a sqlite database")
    before = {path.relative_to(tmp_path): path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    assert importer.probe_current_sqlite_state(db) is False
    after = {path.relative_to(tmp_path): path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    assert after == before
    if state == "missing":
        assert not db.parent.exists()


def test_uncached_initialization_repairs_replacement_before_returning(ready_db, tmp_path, historical_parent_writer):
    importer.ensure_sqlite_state(db_path=ready_db, state_dir=ready_db.parent)
    replacement = tmp_path / "replacement" / "vibe.sqlite"
    migrations.run_migrations(replacement, revision="20261020_0071")
    replacement.replace(ready_db)
    # Model the next CLI process, not an unsupported cached-path replacement.
    importer.reset_ensured_sqlite_state()
    assert importer.probe_current_sqlite_state(ready_db) is False
    report = importer.ensure_sqlite_state(db_path=ready_db, state_dir=ready_db.parent)
    with closing(sqlite3.connect(ready_db)) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [(latest_migration_revision(),)]
        assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'session_digests'").fetchone()
    assert report.imported is True


@pytest.fixture
def current_registry(tmp_path, monkeypatch):
    from config import paths
    from config.v2_config import V2Config
    from tests.fixtures.device_fresh_paired import started_pair

    db = paths.get_sqlite_state_path()
    with started_pair(monkeypatch, V2Config.default(), test_root=tmp_path):
        pass
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute('INSERT OR REPLACE INTO state_meta(key,value_json,updated_at) VALUES (?,?,?)',
                     (DATA_MARKER, json.dumps(COMPLETED), COMPLETED['updated_at']))
    importer.reset_ensured_sqlite_state()
    assert importer.probe_current_sqlite_state(db)
    return db


@pytest.mark.parametrize('change', ['future', 'previous', 'replaced', 'missing_deferred', 'parent_ceiling'])
def test_ordinary_recheck_requires_the_same_complete_current_registry(current_registry, monkeypatch, change):
    from tests.fixtures.registry_positions import PARENT

    db = current_registry
    if change == 'replaced':
        # The file that wins the race is itself fully current; only its identity differs.
        replacement = db.with_suffix('.incoming')
        db.rename(replacement)
        db.write_bytes(b'old')
        acquire = importer.MigrationFileLock.acquire
        probe = importer.probe_current_sqlite_state

        def acquire_after_other_writer(migration):
            replacement.replace(db)
            assert probe(db)
            acquire(migration)

        monkeypatch.setattr(importer.MigrationFileLock, 'acquire', acquire_after_other_writer)
    else:
        with closing(sqlite3.connect(db)) as conn, conn:
            if change == 'missing_deferred':
                conn.execute('DELETE FROM state_meta WHERE key=?', (DATA_MARKER,))
            else:
                stamp = {'future': '20990101_future', 'previous': '20261215_0119', 'parent_ceiling': PARENT}[change]
                conn.execute('UPDATE alembic_version SET version_num=?', (stamp,))
                if change == 'parent_ceiling':
                    conn.execute("UPDATE state_meta SET value_json='3' WHERE key='compatibility_epoch'")

    class PreflightRequired(Exception):
        pass

    def preflight(path, **kwargs):
        assert path == db
        raise PreflightRequired

    # Cross the actual lock boundary, unlike the entry-only malformed-receipt tests.
    monkeypatch.setattr(importer, 'probe_current_sqlite_state', lambda path: False)
    monkeypatch.setattr(importer, 'run_migrations', preflight)
    with pytest.raises(PreflightRequired):
        importer.ensure_sqlite_state()


def test_ordinary_recheck_preserves_same_file_validation_and_explicit_repair(current_registry, monkeypatch):
    from config import paths

    db = current_registry
    key = db.resolve(), paths.get_state_dir().resolve()
    repair = importer.repair_sqlite_state
    runs = []
    migrate = importer.run_migrations

    def validated_in_meantime(*, db_path, state_dir, primary_platform):
        with importer._ensured_lock:
            importer._remember_ensure(key, importer.MigrationImportReport(
                db_path=db, imported=False, backup_attempt_id='own-validation'))
        return repair(db_path=db_path, state_dir=state_dir, primary_platform=primary_platform)

    monkeypatch.setattr(importer, 'probe_current_sqlite_state', lambda path: False)
    monkeypatch.setattr(importer, 'repair_sqlite_state', validated_in_meantime)
    monkeypatch.setattr(importer, 'run_migrations', lambda *a, **kw: runs.append(True) or migrate(*a, **kw))
    assert not importer.ensure_sqlite_state().imported
    assert not runs
    assert importer.validated_sqlite_backup_attempt(db) == 'own-validation'
    repair(include_counts=False)  # Outside the ordinary miss, even the same file requires full validation.
    assert runs == [True]


def test_startup_waits_for_concurrent_upgrade_instead_of_using_old_revision(ready_db, monkeypatch, historical_parent_writer):
    downgrade_legacy_schema(migrations.alembic_config(ready_db), "20261020_0071")
    before_stamp = threading.Event()
    allow_stamp = threading.Event()
    repair_entered = threading.Event()
    finished = threading.Event()
    errors = []

    def pause_before_stamp(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE alembic_version SET") and not before_stamp.is_set():
            before_stamp.set()
            assert allow_stamp.wait(20)

    event.listen(Engine, "before_cursor_execute", pause_before_stamp)
    repair = importer.repair_sqlite_state

    def observed_repair(**kwargs):
        repair_entered.set()
        return repair(**kwargs)

    monkeypatch.setattr(importer, "repair_sqlite_state", observed_repair)

    def upgrade():
        try:
            migrations.run_migrations(ready_db)
        except BaseException as exc:
            errors.append(exc)

    def initialize_and_use():
        try:
            importer.ensure_sqlite_state(db_path=ready_db, state_dir=ready_db.parent)
            with closing(sqlite3.connect(ready_db)) as conn:
                assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [(latest_migration_revision(),)]
                conn.execute("SELECT session_id FROM session_digests").fetchall()
            finished.set()
        except BaseException as exc:
            errors.append(exc)

    migrator = threading.Thread(target=upgrade, daemon=True)
    caller = threading.Thread(target=initialize_and_use, daemon=True)
    try:
        migrator.start()
        assert before_stamp.wait(10)
        assert importer.probe_current_sqlite_state(ready_db) is False
        caller.start()
        assert repair_entered.wait(10)
        assert not finished.is_set()
    finally:
        allow_stamp.set()
        migrator.join(20)
        if caller.ident is not None:
            caller.join(20)
        event.remove(Engine, "before_cursor_execute", pause_before_stamp)
    assert not migrator.is_alive() and not caller.is_alive()
    assert errors == []
    assert finished.is_set()
