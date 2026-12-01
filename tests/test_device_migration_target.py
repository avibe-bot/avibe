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
