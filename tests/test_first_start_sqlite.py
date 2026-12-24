"""The first database must not expose a partly applied pre-bridge migration."""

from contextlib import closing
import errno
import sqlite3

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine

from storage import migrations


def test_first_start_never_publishes_a_partial_migration(tmp_path):
    path = tmp_path / 'vibe.sqlite'
    observed = []

    def interrupt(conn, cursor, statement, parameters, context, many):
        if 'ALTER TABLE' in statement.upper() and 'queue_hold_state' in statement:
            observed.append(path.exists())
            raise OSError(errno.ENOSPC, 'disk full')

    event.listen(Engine, 'after_cursor_execute', interrupt)
    try:
        with pytest.raises(migrations.DatabaseDiskFullError) as error:
            migrations.run_migrations(path)
        assert error.value.rollback_confirmed
    finally:
        event.remove(Engine, 'after_cursor_execute', interrupt)
    assert observed == [False]
    assert not path.exists()
    assert not list(tmp_path.glob('*building*'))
    migrations.run_migrations(path)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT 1 FROM sqlite_schema WHERE name='ix_message_deliveries_turn'").fetchone()
        assert db.execute('PRAGMA integrity_check').fetchall() == [('ok',)]


@pytest.mark.parametrize('content', ['empty', 'between-renames', 'setting', 'row'])
def test_restart_only_sets_aside_a_proven_empty_interrupted_home(tmp_path, content, monkeypatch):
    path = tmp_path / 'vibe.sqlite'
    migrations.run_migrations(path, revision='20260731_0043')
    with closing(sqlite3.connect(path)) as db:
        db.execute("ALTER TABLE agent_sessions ADD COLUMN queue_hold_state VARCHAR DEFAULT 'open' NOT NULL")
        if content == 'row':
            db.execute('CREATE TABLE extra(value TEXT)')
            db.execute("INSERT INTO extra VALUES ('keep')")
        if content == 'setting':
            db.execute("INSERT INTO state_meta(key,value_json,updated_at) VALUES ('setting','true','today')")
        db.commit()

    if content == 'between-renames':
        from storage import mobile_store_file

        publish = mobile_store_file.rename_exclusive

        def cut(source, target):
            publish(source, target)
            if source == path:
                raise InterruptedError('cut')

        with monkeypatch.context() as patch:
            patch.setattr(mobile_store_file, 'rename_exclusive', cut)
            with pytest.raises(InterruptedError, match='cut'):
                migrations.run_migrations(path)
        assert not any((tmp_path / f'vibe.sqlite{s}').exists() for s in ('', '-wal', '-shm', '-journal'))
        migrations.preflight_database(path, read_only=True)

    if content in ('empty', 'between-renames'):
        migrations.run_migrations(path)
        kept, = tmp_path.glob('vibe.sqlite.unfinished-*')
        with closing(sqlite3.connect(kept)) as old:
            assert old.execute('SELECT version_num FROM alembic_version').fetchone() == ('20260731_0043',)
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT 1 FROM sqlite_schema WHERE name='ix_message_deliveries_turn'").fetchone()
    else:
        from sqlalchemy.exc import OperationalError

        with pytest.raises(OperationalError, match='duplicate column name: queue_hold_state'):
            migrations.run_migrations(path)
        assert not list(tmp_path.glob('*.unfinished-*'))
        with closing(sqlite3.connect(path)) as db:
            if content == 'row':
                assert db.execute('SELECT value FROM extra').fetchone() == ('keep',)
            else:
                assert db.execute("SELECT value_json FROM state_meta WHERE key='setting'").fetchone() == ('true',)
