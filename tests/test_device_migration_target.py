"""The production graph must be safe in a plain migration caller, with no service issuer."""
from contextlib import closing
import sqlite3

import pytest
from alembic.script import ScriptDirectory

from storage import migrations
from storage.device_migration_target import device_boundary


@pytest.mark.parametrize('requested', ['head', 'explicit-cut'])
def test_bare_candidate_stops_at_exact_released_parent(tmp_path, requested):
    db = tmp_path / 'state' / 'vibe.sqlite'
    graph = ScriptDirectory.from_config(migrations.alembic_config(db))
    cut = device_boundary(graph)
    assert cut is not None and isinstance(cut.down_revision, str)
    migrations.run_migrations(db, revision=cut.revision if requested == 'explicit-cut' else requested)
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute('SELECT version_num FROM alembic_version').fetchall() == [(cut.down_revision,)]
        assert conn.execute("SELECT value_json FROM state_meta WHERE key='compatibility_epoch'").fetchall() == [('3',)]
        assert not conn.execute("SELECT 1 FROM state_meta WHERE key='device.storage.cut.v1'").fetchall()
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name GLOB 'device_sealed_*'").fetchall()
        before = list(conn.iterdump())
    decision = migrations.run_migrations(db)
    assert decision.backup_revisions is None
    assert not (db.parent / 'mobile').exists()
    assert not (db.parent / 'backups').exists()
    with closing(sqlite3.connect(db)) as conn:
        assert list(conn.iterdump()) == before


def test_unguarded_successor_request_stops_at_declared_parent(tmp_path, monkeypatch):
    import shutil

    db = tmp_path / 'vibe.sqlite'
    graph_dir = tmp_path / 'alembic'
    shutil.copytree(migrations.alembic_dir(), graph_dir, ignore=shutil.ignore_patterns('__pycache__'))
    monkeypatch.setattr(migrations, 'alembic_dir', lambda: graph_dir)
    graph = ScriptDirectory.from_config(migrations.alembic_config(db))
    cut = device_boundary(graph)
    assert cut is not None
    successor = '20991231_9999'
    (graph_dir / 'versions' / '20991231_9999_sentinel.py').write_text(
        f'revision = {successor!r}\ndown_revision = {cut.revision!r}\n'
        "MIGRATION_COMPATIBILITY = 'additive'\n"
        "def upgrade():\n    raise AssertionError('successor entered without a verified pair')\n",
        encoding='utf-8',
    )
    migrations.run_migrations(db, revision=cut.down_revision)
    for requested in (successor, 'head'):
        decision = migrations.run_migrations(db, revision=requested)
        assert decision.effective_revision == cut.down_revision
        assert decision.backup_revisions is None
        with closing(sqlite3.connect(db)) as conn:
            assert conn.execute('SELECT version_num FROM alembic_version').fetchall() == [(cut.down_revision,)]
    assert not (db.parent / 'backups').exists()


def test_first_transaction_crash_leaves_a_recoverable_registry(tmp_path):
    import subprocess
    import sys

    db = tmp_path / 'vibe.sqlite'
    child = subprocess.run([sys.executable, '-c', (
        'import os, sqlite3, sys\n'
        'db = sqlite3.connect(sys.argv[1])\n'
        'db.execute("PRAGMA journal_mode=DELETE")\n'
        'db.execute("BEGIN IMMEDIATE")\n'
        'db.execute("CREATE TABLE not_committed(x)")\n'
        'os._exit(42)\n'
    ), str(db)])
    assert child.returncode == 42
    assert db.stat().st_size == 0 and db.with_name('vibe.sqlite-journal').exists()
    migrations.run_migrations(db)
    graph = ScriptDirectory.from_config(migrations.alembic_config(db))
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute('SELECT version_num FROM alembic_version').fetchall() == [(device_boundary(graph).down_revision,)]
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='not_committed'").fetchone()
    assert not db.with_name('vibe.sqlite-journal').exists()


@pytest.mark.parametrize('empty_main,suffix', [(False, '-journal'), (False, '-wal'), (False, '-shm'),
                                                (True, '-wal'), (True, '-shm')])
def test_unattributable_registry_sidecar_is_preserved(tmp_path, empty_main, suffix):
    db = tmp_path / 'vibe.sqlite'
    if empty_main:
        db.touch()
    sidecar = db.with_name(db.name + suffix)
    sidecar.write_bytes(b'orphan recovery evidence')
    with pytest.raises(migrations.IncompatibleDatabaseRevisionError, match='recovery files present') as caught:
        migrations.run_migrations(db)
    assert sidecar.name in str(caught.value)
    assert sidecar.read_bytes() == b'orphan recovery evidence'
    assert db.exists() == empty_main
    if empty_main:
        assert db.stat().st_size == 0


def test_session_open_and_lookup_do_not_attempt_to_install_schedule_tables(tmp_path):
    """An actual stamped pre-schedule DB exercises the DDL boundary without simulating a cut."""
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    from storage.device_cutover import MAIN_TABLES
    from storage.sessions_service import RESERVATION_ABSENT, SQLiteSessionsService

    db = tmp_path / 'vibe.sqlite'
    migrations.run_migrations(db, revision='20261114_0089')
    attempts = []
    observed = []

    def observe(connection, _record):
        def authorize(action, name, *_):
            if action == sqlite3.SQLITE_CREATE_TABLE and name in MAIN_TABLES:
                attempts.append(name)  # Survives caught exceptions and rollbacks.
            return sqlite3.SQLITE_OK
        connection.set_authorizer(authorize)
        observed.append(True)

    def check_absent():
        with closing(sqlite3.connect(db)) as conn:
            assert set(MAIN_TABLES).isdisjoint(row[0] for row in conn.execute('SELECT name FROM sqlite_schema'))

    check_absent()
    event.listen(Engine, 'connect', observe)
    try:
        with closing(SQLiteSessionsService(db)) as sessions:
            check_absent()
            assert sessions.classify_reserved_agent_session('absent') == RESERVATION_ABSENT
            check_absent()
    finally:
        event.remove(Engine, 'connect', observe)
    assert observed and not attempts


@pytest.mark.parametrize('read_only', [False, True])
def test_new_connection_on_cached_engine_rechecks_in_place_partial_evidence(tmp_path, read_only):
    from storage.db import dispose_cached_sqlite_engines, get_cached_sqlite_engine

    db = tmp_path / 'vibe.sqlite'
    migrations.run_migrations(db)
    engine = get_cached_sqlite_engine(db, read_only=read_only)
    try:
        with engine.connect() as conn:
            assert conn.exec_driver_sql('SELECT 1').scalar_one() == 1
        engine.dispose()  # Same factory memo and Engine; next checkout must physically reopen.
        identity = db.stat().st_ino
        with closing(sqlite3.connect(db)) as writer:
            assert writer.execute('PRAGMA journal_mode=DELETE').fetchone() == ('delete',)
            writer.execute('ALTER TABLE system_schedule_attempts RENAME TO device_sealed_system_schedule_attempts')
        assert db.stat().st_ino == identity
        assert get_cached_sqlite_engine(db, read_only=read_only) is engine
        with pytest.raises(migrations.IncompatibleDatabaseRevisionError):
            with engine.connect() as conn:
                conn.exec_driver_sql('SELECT 1')
        with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as check:
            assert check.execute('PRAGMA journal_mode').fetchone() == ('delete',)
    finally:
        dispose_cached_sqlite_engines(db)


def test_partial_evidence_never_treated_as_an_uncut_parent(tmp_path):
    db = tmp_path / 'vibe.sqlite'
    migrations.run_migrations(db)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute('ALTER TABLE system_schedule_attempts RENAME TO device_sealed_system_schedule_attempts')
    with pytest.raises(migrations.IncompatibleDatabaseRevisionError):
        migrations.run_migrations(db)
    assert not (db.parent / 'backups').exists()
