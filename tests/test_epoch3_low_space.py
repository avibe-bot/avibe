"""S2 owns exactly the proven 3.2.6 boundary, not arbitrary backup failures.

The reserve-refusal tests deliberately disable predecessor proof. These cases
exercise completed and incomplete predecessor receipts, so they catch a blanket
refusal, skipped pending repair, unsafe omission on I/O errors, and notices
escaping a rolled-back schema transaction. Capacity
is stubbed only here; actual non-cloning/disk-full evidence belongs to Incus.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime
import errno
import json
from pathlib import Path
import shutil
import sqlite3
from types import SimpleNamespace

from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError as SQLAlchemyOperationalError

from storage import backups, importer, migration_space, migrations
from tests.test_migration_space import protected_bytes
from tests.test_sqlite_readiness import COMPLETED, DATA_MARKER

pytestmark = pytest.mark.no_sqlite_template
NOTICE = "storage.epoch3_backup_skipped"
NOTICE_LOG = (
    "The disk is nearly full, so Avibe updated its database without keeping a backup copy. "
    "You can still go back to 3.2.6; 3.2.5 and older can no longer open this database. "
    "Freeing some disk space is recommended."
)


# I3 review D7: pin both the historical ancestor graph and its historical schema validator.
@pytest.fixture
def exact_epoch3_graph(tmp_path, monkeypatch):
    """Keep these historical boundary tests on the exact 0089 graph.

    Every current or future successor is removed by ancestry, not by a filename
    list, so default ``head`` continues to mean the S2 boundary this module owns.
    """
    source = migrations.alembic_dir()
    script = ScriptDirectory.from_config(migrations.alembic_config())
    ancestors = {
        Path(revision.path).name
        for revision in script.iterate_revisions("20261114_0089", "base")
    }
    graph = tmp_path / "epoch3-graph"
    shutil.copytree(source, graph, ignore=shutil.ignore_patterns("__pycache__"))
    # The copied env keeps its production rule: current-model schema validation
    # belongs only to the real installed graph head, never this historical
    # fixture's synthetic head.
    env = graph / "env.py"
    env_source = env.read_text(encoding="utf-8")
    installed_head_expression = (
        "ScriptDirectory.from_config(alembic_config()).get_heads()"
    )
    assert installed_head_expression in env_source
    env.write_text(
        env_source.replace(
            installed_head_expression,
            f"ScriptDirectory({str(source)!r}).get_heads()",
        ),
        encoding="utf-8",
    )
    for path in (graph / "versions").glob("*.py"):
        if path.name != "__init__.py" and path.name not in ancestors:
            path.unlink()
    monkeypatch.setattr(migrations, "alembic_dir", lambda: graph)

    reference = tmp_path / "epoch3-reference.sqlite"
    migrations.run_migrations(reference)
    with closing(sqlite3.connect(reference)) as conn:
        expected_tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
            if not row[0].startswith("sqlite_")
        }
        expected_columns = {
            table: {
                row[1]
                for row in conn.execute(f'PRAGMA table_info("{table}")')
            }
            for table in expected_tables
        }

    def historical_schema_problem(conn, *, script=None):
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        for table in expected_tables:
            if table not in tables:
                return f"compatible schema is missing table {table}"
            columns = {
                row[1]: row
                for row in conn.execute(f'PRAGMA table_info("{table}")')
            }
            missing = expected_columns[table] - columns.keys()
            if missing:
                return (
                    f"compatible schema is missing {table} columns: "
                    f"{sorted(missing)}"
                )
            for name in columns.keys() - expected_columns[table]:
                column = columns[name]
                if column[3] and (
                    column[4] is None
                    or str(column[4]).strip("() ").upper() == "NULL"
                ):
                    return (
                        "compatible schema requires old writers to supply new "
                        f"column {table}.{name}"
                    )
        for table, index in (
            ("messages", "ix_messages_turn_id"),
            ("agent_events", "ix_agent_events_turn_sequence_id"),
            ("agent_events", "ix_agent_events_session_type_context_seq"),
            ("message_deliveries", "ix_message_deliveries_turn"),
            ("message_deliveries", "ix_message_deliveries_recovery_owner"),
        ):
            if not conn.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type = 'index' AND tbl_name = ? AND name = ?",
                (table, index),
            ).fetchone():
                return f"compatible schema is missing required index {index}"
        return None

    monkeypatch.setattr(
        migrations,
        "_compatible_schema_problem",
        historical_schema_problem,
    )


@pytest.fixture
def predecessor(tmp_path, exact_epoch3_graph):
    path = tmp_path / "state" / "vibe.sqlite"
    migrations.run_migrations(path, revision="20261112_0088")
    with closing(sqlite3.connect(path)) as conn, conn:
        for key, value in (
            (importer.JSON_IMPORT_MARKER, "2026-11-12T12:00:00+00:00"),
            (importer.BACKGROUND_IMPORT_MARKER, "2026-11-12T12:00:00+00:00"),
            (DATA_MARKER, COMPLETED),
            (importer.PROVISION_EXPIRY_MARKER, True),
        ):
            conn.execute("INSERT INTO state_meta(key,value_json,updated_at) VALUES (?,?,'old')", (key, json.dumps(value)))
        conn.execute(
            "INSERT INTO agent_events(id,platform,event_type,visibility,content_json,metadata_json,created_at,updated_at) "
            "VALUES ('history','test','skill.catalog_result','trace',?, '{}','old','old')",
            ('{"entries":[{"name":"old inline content"}]}',),
        )
    return path


@pytest.fixture
def released_3210_home(tmp_path, monkeypatch, request):
    import os
    import subprocess
    import sys
    from config import paths
    from tests.test_device_health_release_compat import phone_env, source

    tree = tmp_path / 'released'
    tree.mkdir()
    source(getattr(request, 'param', 'v3.2.10'), tree)
    home = tmp_path / 'home'
    home.mkdir()
    env = {**phone_env(home), 'TMPDIR': os.environ.get('TMPDIR', str(tmp_path))}
    subprocess.run([sys.executable, '-IB', '-c',
                    'import sys; sys.path.insert(0, sys.argv[1]); from storage.importer import ensure_sqlite_state; '
                    'ensure_sqlite_state()', str(tree)], env=env, cwd=home, check=True, timeout=60)
    monkeypatch.setenv('AVIBE_HOME', env['AVIBE_HOME'])
    return paths.get_sqlite_state_path()


@pytest.mark.parametrize('released_3210_home', ['v3.2.9', 'v3.2.10'], indirect=True)
def test_low_space_released_home_reaches_cut_after_required_parent_backup(released_3210_home, monkeypatch, request):
    import main
    from storage.device_migration_target import device_boundary
    from vibe import runtime

    path = released_3210_home
    graph = ScriptDirectory.from_config(migrations.alembic_config(path))
    boundary = device_boundary(graph)
    capacity(monkeypatch, 1)
    if request.node.callspec.params['released_3210_home'] == 'v3.2.9':
        # This positive case models a released home whose ordinary data
        # imports are complete, not every newly created 3.2.9 home.
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('INSERT OR REPLACE INTO state_meta(key,value_json,updated_at) VALUES (?,?,?)',
                       (DATA_MARKER, json.dumps(COMPLETED), COMPLETED['updated_at']))
            assert importer.completed_sqlite_imports(db)
        decision = migrations.preflight_database(path, read_only=True)
        assert decision.stored_revisions != {boundary.down_revision}
        assert decision.compatibility_epoch == 3
        assert decision.effective_revision == boundary.down_revision and decision.skip_snapshot
    else:
        # The tagged 3.2.10 writer stops at 0104. Its ordinary upgrade needs
        # room for a rollback copy before the device move is even eligible.
        def stamp():
            with closing(sqlite3.connect(path)) as db:
                return db.execute('SELECT version_num FROM alembic_version').fetchall()

        assert stamp() == [('20261130_0104',)]
        with pytest.raises(migration_space.InsufficientMigrationSpaceError):
            migrations.run_migrations(path, revision=boundary.down_revision)
        assert stamp() == [('20261130_0104',)]
        with monkeypatch.context() as ample:
            capacity(ample, 2**30)
            copies = []
            backup = migrations.create_sqlite_migration_backup

            def record_backup(*args, **kwargs):
                copy = backup(*args, **kwargs)
                assert copy.exists()
                copies.append(copy)
                return copy

            ample.setattr(migrations, 'create_sqlite_migration_backup', record_backup)
            migrations.run_migrations(path, revision=boundary.down_revision)
            assert len(copies) == 1
        assert stamp() == [(boundary.down_revision,)]
    monkeypatch.setattr(migrations, 'create_sqlite_migration_backup', lambda *a, **k: pytest.fail('unexpected snapshot'))
    runtime.acquire_service_instance_lock()
    try:
        assert main.prepare_sqlite_state(SimpleNamespace(platform='avibe')).db_path == path
    finally:
        runtime.release_service_instance_lock()
    with closing(sqlite3.connect(path)) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [(graph.get_current_head(),)]
        assert migrations.read_compatibility_epoch(db) == 4
        assert json.loads(db.execute("SELECT value_json FROM state_meta WHERE key='device.storage.cut.v1'").fetchone()[0])['phase'] == 'uninspected'
    assert not list((path.parent / 'mobile').glob('baseline-*'))


def test_copy_required_ordinary_upgrade_refuses_low_space(released_3210_home, monkeypatch):
    """A required pre-cut copy still gates ordinary DDL, including a live WAL."""
    import subprocess
    import sys
    from storage.device_migration_target import device_boundary
    from vibe import runtime

    path = released_3210_home
    # A read-only WAL probe may create empty sidecars. Instead of ignoring a
    # new WAL, leave a *committed* frame with no live writer and compare every
    # protected byte, including the WAL, across the refused migration.
    subprocess.run([sys.executable, '-IB', '-c', '''
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
assert db.execute('PRAGMA journal_mode').fetchone() == ('wal',)
db.execute('PRAGMA wal_autocheckpoint=0')
db.execute("INSERT INTO state_meta(key,value_json,updated_at) VALUES ('space-fixture','1','now')")
db.commit()
os._exit(0)
''', str(path)], check=True, timeout=15)
    assert Path(str(path) + '-wal').stat().st_size > 32
    before = protected_bytes(path)
    capacity(monkeypatch, 1)
    monkeypatch.setattr(migrations.command, 'upgrade', lambda *a, **k: pytest.fail('low space admitted DDL'))
    boundary = device_boundary(ScriptDirectory.from_config(migrations.alembic_config(path)))
    runtime.acquire_service_instance_lock()
    try:
        with runtime.service_database_preparation(), pytest.raises(migration_space.InsufficientMigrationSpaceError):
            migrations.run_migrations(path, revision=boundary.down_revision)
    finally:
        runtime.release_service_instance_lock()
    assert protected_bytes(path) == before
    assert not list((path.parent / 'mobile').glob('baseline-*'))


def capacity(monkeypatch, value):
    monkeypatch.setattr(migration_space.shutil, "disk_usage", lambda _: SimpleNamespace(free=value))


def unsupported(source, destination):
    raise OSError(errno.ENOTSUP, "fixture filesystem does not clone")


def marker(path):
    with closing(sqlite3.connect(path)) as conn:
        row = conn.execute("SELECT value_json FROM state_meta WHERE key=?", (NOTICE,)).fetchone()
    return json.loads(row[0]) if row else None


@pytest.mark.parametrize("kind", ["clone", "copy", "omitted"])
def test_exact_boundary_clones_before_reserve_or_copies_or_omits(predecessor, monkeypatch, caplog, kind):
    path = predecessor
    with closing(sqlite3.connect(path)) as conn:
        history = conn.execute("SELECT * FROM agent_events").fetchall()
    capacity(monkeypatch, 10**12 if kind == "copy" else 1)
    monkeypatch.setattr(backups, "_clone_file", shutil.copyfile if kind == "clone" else unsupported)
    from storage import compatibility

    # The historical backup path is still eligible with verbose application writes.
    monkeypatch.setattr(compatibility, 'VERIFIED_COMPACT_WRITER_EPOCH', None)
    decision = migrations.preflight_for_write(path)
    assert decision.clone_first_backup and decision.imports_complete and not decision.skip_snapshot
    result = migrations.run_migrations(path)
    assert not result.skip_snapshot and result.backup_omitted is (kind == "omitted")
    copies = list((path.parent / "backups").glob("*/manifest.json"))
    assert len(copies) == (0 if kind == "omitted" else 1)
    if copies:
        manifest = json.loads(copies[0].read_text())
        assert manifest["copy_method"] == ("filesystem_clone" if kind == "clone" else "sqlite_online_backup")
        with closing(sqlite3.connect(copies[0].parent / "vibe.sqlite")) as conn:
            assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == ("20261112_0088",)
            assert conn.execute("SELECT * FROM agent_events").fetchall() == history
    notice = marker(path)
    if kind == "omitted":
        assert set(notice) == {"converted_at", "database_bytes"}
        assert notice["database_bytes"] > 0
        assert datetime.fromisoformat(notice["converted_at"].replace("Z", "+00:00")).tzinfo is not None
    else:
        assert notice is None
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == ("20261114_0089",)
        assert conn.execute("SELECT value_json FROM state_meta WHERE key='compatibility_epoch'").fetchone() == ("3",)
        assert conn.execute("SELECT * FROM agent_events").fetchall() == history
    # A read-only WAL connection may create an empty WAL/SHM pair. Establish
    # that bookkeeping before checking that a repeated startup changes no data.
    migrations.preflight_database(path, read_only=True)
    before = protected_bytes(path)
    migrations.run_migrations(path)
    assert protected_bytes(path) == before  # restart does not recreate a receipt or copy
    assert marker(path) == notice
    assert sum(record.getMessage() == NOTICE_LOG for record in caplog.records) == (1 if kind == "omitted" else 0)


@pytest.mark.parametrize("error", [errno.EIO, errno.EACCES, errno.ENOSPC])
def test_real_clone_errors_never_authorize_omission(predecessor, monkeypatch, error):
    capacity(monkeypatch, 1)
    def fail(source, destination):
        destination.write_bytes(b"partial")
        raise OSError(error, "fixture clone failed")
    monkeypatch.setattr(backups, "_clone_file", fail)
    before = migrations._epoch3_transaction_state(predecessor)
    with pytest.raises(OSError) as caught:
        migrations.run_migrations(predecessor)
    assert caught.value.errno == error
    assert migrations._epoch3_transaction_state(predecessor) == before
    assert marker(predecessor) is None
    assert not list((predecessor.parent / "backups").glob("avibe-sqlite-*"))


@pytest.mark.parametrize("invalid", ["proof", "old-target", "future-batch"])
def test_unproved_paths_keep_reserve_before_any_clone(predecessor, monkeypatch, tmp_path, invalid):
    if invalid == "proof":
        from storage import compatibility
        monkeypatch.setattr(compatibility, 'VERIFIED_PRE_CUT_NO_COPY_EPOCH', None)
        # Compact writing alone cannot grant clone-first or low-space omission.
        monkeypatch.setattr(compatibility, 'VERIFIED_COMPACT_WRITER_EPOCH', 3)
    elif invalid == "old-target":
        # An actual older database must not gain the exception for its batch.
        predecessor = tmp_path / "older.sqlite"
        migrations.run_migrations(predecessor, revision="20261112_0087")
    else:
        graph = tmp_path / "graph"
        shutil.copytree(migrations.alembic_dir(), graph, ignore=shutil.ignore_patterns("__pycache__"))
        (graph / "versions" / "20990101_9001_later.py").write_text(
            "revision='20990101_9001'\ndown_revision='20261114_0089'\n"
            "branch_labels=None\ndepends_on=None\nMIGRATION_COMPATIBILITY='additive'\n"
            "def upgrade(): pass\ndef downgrade(): pass\n"
        )
        monkeypatch.setattr(migrations, "alembic_dir", lambda: graph)
    capacity(monkeypatch, 1)
    monkeypatch.setattr(backups, "_clone_file", lambda *args: pytest.fail("unproven boundary tried clone"))
    migrations.preflight_database(predecessor, read_only=True)
    before = protected_bytes(predecessor)
    with pytest.raises(migration_space.InsufficientMigrationSpaceError):
        migrations.run_migrations(predecessor)
    assert protected_bytes(predecessor) == before


@pytest.mark.parametrize("receipt", ["missing", "malformed", "pending", "missing-json", "missing-background", "fresh-unpaired"])
@pytest.mark.parametrize("cloned", [True, False])
def test_incomplete_imports_still_repair_after_clone_or_omission(predecessor, tmp_path, monkeypatch, receipt, cloned):
    if receipt == "fresh-unpaired":
        # Exercise real predecessor importer semantics, not a fabricated
        # completed marker. Hold its graph at 0088 only for fixture creation.
        from alembic.script import ScriptDirectory
        graph = tmp_path / "predecessor-graph"
        shutil.copytree(migrations.alembic_dir(), graph, ignore=shutil.ignore_patterns("__pycache__"))
        (graph / "versions" / "20261114_0089_coordinated_writers.py").unlink()
        with monkeypatch.context() as old:
            old.setattr(migrations, "alembic_dir", lambda: graph)
            assert ScriptDirectory.from_config(migrations.alembic_config()).get_current_head() == "20261112_0088"
            predecessor = tmp_path / "fresh" / "vibe.sqlite"
            importer.repair_sqlite_state(db_path=predecessor, state_dir=predecessor.parent)
    else:
        with closing(sqlite3.connect(predecessor)) as conn, conn:
            if receipt in {"missing", "missing-json", "missing-background"}:
                key = {"missing": DATA_MARKER, "missing-json": importer.JSON_IMPORT_MARKER,
                       "missing-background": importer.BACKGROUND_IMPORT_MARKER}[receipt]
                conn.execute("DELETE FROM state_meta WHERE key=?", (key,))
            else:
                value = "invalid JSON" if receipt == "malformed" else json.dumps({"schema_version": 3, "state": "pending"})
                conn.execute("UPDATE state_meta SET value_json=? WHERE key=?", (value, DATA_MARKER))
    decision = migrations.preflight_for_write(predecessor)
    assert decision.clone_first_backup and not decision.imports_complete
    capacity(monkeypatch, 1)
    monkeypatch.setattr(backups, "_clone_file", shutil.copyfile if cloned else unsupported)
    result = migrations.run_migrations(predecessor)
    assert not result.skip_snapshot
    assert result.backup_omitted is (not cloned)
    if cloned:
        assert len(list((predecessor.parent / "backups").glob("*/manifest.json"))) >= 1
        lifecycle = json.loads(predecessor.with_name("." + predecessor.name + ".backup-lifecycle.json").read_text())
        assert lifecycle["phase"] == "migrated"
        assert marker(predecessor) is None
    else:
        assert marker(predecessor) is not None
        monkeypatch.setattr(importer, "begin_sqlite_backup_validation", lambda *args: pytest.fail("adopted prior backup"))
        monkeypatch.setattr(importer, "complete_sqlite_backup_validation", lambda *args: pytest.fail("validated prior backup"))
        monkeypatch.setattr(importer, "prune_state_backups", lambda *args: pytest.fail("pruned prior backup"))
    repairs = []
    original = importer._run_sqlite_data_migrations
    def repair(conn):
        repairs.append(True)
        return original(conn)
    monkeypatch.setattr(importer, "_run_sqlite_data_migrations", repair)
    # Model death after conversion but before importer entry: only persisted
    # provenance, not the first call's in-memory decision, crosses this boundary.
    importer.reset_ensured_sqlite_state()
    importer.repair_sqlite_state(db_path=predecessor, state_dir=predecessor.parent)
    assert repairs == [True]
    assert (marker(predecessor) is not None) is (not cloned)


@pytest.mark.parametrize("copy_available", [True, False])
def test_external_reader_on_restored_delete_database_fails_closed(predecessor, monkeypatch, tmp_path, copy_available):
    # Product edge, not our acceptance keeper: a real read transaction on a
    # restored DELETE-mode database must not mutate it or masquerade as ENOSPC.
    restored = tmp_path / "restored" / "vibe.sqlite"
    restored.parent.mkdir()
    with closing(sqlite3.connect(predecessor)) as source, closing(sqlite3.connect(restored)) as destination:
        source.backup(destination)
        assert destination.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
    capacity(monkeypatch, 10**12 if copy_available else 1)
    monkeypatch.setattr(backups, "_clone_file", unsupported)
    before = restored.read_bytes()
    facts = migrations._epoch3_transaction_state(restored)
    with closing(sqlite3.connect(f"{restored.as_uri()}?mode=ro", uri=True)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM agent_events").fetchall()
        with pytest.raises(SQLAlchemyOperationalError, match="database is locked") as caught:
            migrations.run_migrations(restored)
        assert not isinstance(caught.value, migrations.DatabaseDiskFullError)
        assert not migrations._is_disk_full_error(caught.value)
        assert restored.read_bytes() == before
        assert migrations._epoch3_transaction_state(restored) == facts
        assert marker(restored) is None
    # Once the external reader leaves, the unchanged DB can be migrated normally.
    migrations.run_migrations(restored)
    with closing(sqlite3.connect(restored)) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == ("20261114_0089",)
        assert conn.execute("PRAGMA quick_check").fetchone() == ("ok",)


@pytest.mark.parametrize("failure", ["full", "io"])
def test_partial_conversion_rolls_back_schema_epoch_and_notice(predecessor, monkeypatch, failure):
    capacity(monkeypatch, 1)
    monkeypatch.setattr(backups, "_clone_file", unsupported)
    before = migrations._epoch3_transaction_state(predecessor)
    with closing(sqlite3.connect(predecessor)) as conn:
        history = conn.execute("SELECT * FROM agent_events").fetchall()
    reached = []
    def fail_after_marker(conn, cursor, statement, parameters, context, executemany):
        if "INSERT INTO state_meta" in statement and "storage.epoch3_backup_skipped" in statement:
            assert conn.connection.driver_connection.in_transaction
            reached.append(True)
            error = sqlite3.OperationalError("database or disk is full" if failure == "full" else "disk I/O error")
            error.sqlite_errorcode = 13 if failure == "full" else 10
            raise error
    event.listen(Engine, "after_cursor_execute", fail_after_marker)
    try:
        expected = migrations.DatabaseDiskFullError if failure == "full" else SQLAlchemyOperationalError
        with pytest.raises(expected) as caught:
            migrations.run_migrations(predecessor)
        if failure == "full":
            assert caught.value.rollback_confirmed is True
    finally:
        event.remove(Engine, "after_cursor_execute", fail_after_marker)
    assert reached == [True]
    assert migrations._epoch3_transaction_state(predecessor) == before
    assert marker(predecessor) is None
    with closing(sqlite3.connect(predecessor)) as conn:
        assert conn.execute("SELECT * FROM agent_events").fetchall() == history
        assert conn.execute("PRAGMA quick_check").fetchone() == ("ok",)
    # Removing the failure is enough; no restamp/restore or manual repair.
    migrations.run_migrations(predecessor)
    assert marker(predecessor) is not None


@pytest.mark.parametrize("phase", ["migrating", "migrated", "validating", "validated"])
def test_omission_restart_repairs_without_adopting_same_target_old_attempt(predecessor, monkeypatch, phase):
    from tests.test_sqlite_backup_expiry import _attempt

    with closing(sqlite3.connect(predecessor)) as conn, conn:
        conn.execute("DELETE FROM state_meta WHERE key=?", (DATA_MARKER,))
    _attempt(predecessor, phase=phase, revision="20261114_0089")
    # Model a stale same-target attempt retained beside a restored predecessor.
    # A migrating record is rejected already; the other phases are adoptable
    # without the durable no-copy provenance added by this change.
    with closing(sqlite3.connect(predecessor)) as conn, conn:
        conn.execute("UPDATE alembic_version SET version_num='20261112_0088'")
    before = {k: v for k, v in protected_bytes(predecessor).items()
              if "/backups/" in k or k.endswith("backup-lifecycle.json")}
    capacity(monkeypatch, 1)
    monkeypatch.setattr(backups, "_clone_file", unsupported)
    assert migrations.run_migrations(predecessor).backup_omitted
    with closing(sqlite3.connect(predecessor)) as conn, conn:
        conn.execute("UPDATE state_meta SET value_json=json_set(value_json,'$.notified_at','2026-11-16T12:00:00Z') WHERE key=?", (NOTICE,))
    decision = migrations.preflight_for_write(predecessor)
    assert decision.backup_omitted and not decision.imports_complete
    importer.reset_ensured_sqlite_state()
    report = importer.repair_sqlite_state(db_path=predecessor, state_dir=predecessor.parent)
    assert report.backup_attempt_id is None
    after = {k: v for k, v in protected_bytes(predecessor).items()
             if "/backups/" in k or k.endswith("backup-lifecycle.json")}
    assert after == before
    assert marker(predecessor)["notified_at"] == "2026-11-16T12:00:00Z"


@pytest.mark.parametrize("value", ["not json", "{}", '{"database_bytes":true,"converted_at":"2026-11-16T12:00:00Z"}'])
def test_malformed_omission_provenance_is_not_trusted(predecessor, monkeypatch, value):
    capacity(monkeypatch, 1)
    monkeypatch.setattr(backups, "_clone_file", unsupported)
    migrations.run_migrations(predecessor)
    with closing(sqlite3.connect(predecessor)) as conn, conn:
        conn.execute("UPDATE state_meta SET value_json=? WHERE key=?", (value, NOTICE))
    with pytest.raises(migrations.IncompatibleDatabaseRevisionError, match="invalid epoch-3 backup omission receipt"):
        migrations.preflight_database(predecessor, read_only=True)
    assert importer.probe_current_sqlite_state(predecessor) is False
    importer.reset_ensured_sqlite_state()
    with pytest.raises(migrations.IncompatibleDatabaseRevisionError, match="invalid epoch-3 backup omission receipt"):
        importer.ensure_sqlite_state(db_path=predecessor, state_dir=predecessor.parent)


def test_omission_never_adopts_previous_backup_lifecycle(predecessor, monkeypatch):
    capacity(monkeypatch, 1)
    monkeypatch.setattr(backups, "_clone_file", unsupported)
    receipt = predecessor.with_name("." + predecessor.name + ".backup-lifecycle.json")
    receipt.write_text('{"unrelated_previous_attempt":"retain exactly"}')
    original = receipt.read_bytes()
    monkeypatch.setattr(importer, "begin_sqlite_backup_validation", lambda *args: pytest.fail("adopted old attempt"))
    monkeypatch.setattr(importer, "_run_sqlite_data_migrations", lambda *args: pytest.fail("replayed importer"))
    result = importer.repair_sqlite_state(db_path=predecessor, state_dir=predecessor.parent)
    assert result.backup_attempt_id is None
    assert receipt.read_bytes() == original
    assert marker(predecessor) is not None
