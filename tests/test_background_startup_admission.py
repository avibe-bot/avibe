"""Admission reuse is positive-only and cannot hide schema or registry replacement."""

from contextlib import closing
import sqlite3

import pytest

from storage import migrations
from storage.background import SQLiteBackgroundTaskStore
from storage.db import dispose_cached_sqlite_engines, get_cached_sqlite_engine


def test_background_admission_rechecks_schema_and_binding(tmp_path, sqlite_db_factory, monkeypatch):
    path = sqlite_db_factory(tmp_path / 'one.sqlite')
    second = sqlite_db_factory(tmp_path / 'two.sqlite')
    replacement = sqlite_db_factory(tmp_path / 'replacement.sqlite')
    # Creating the writer pool has its own mandatory preflight. Isolate the
    # repeated read-only decisions in the store wrappers.
    get_cached_sqlite_engine(path)
    checks = 0
    validate = migrations._compatible_schema_problem

    def count(*args, **kwargs):
        nonlocal checks
        checks += 1
        return validate(*args, **kwargs)

    monkeypatch.setattr(migrations, '_compatible_schema_problem', count)
    with closing(SQLiteBackgroundTaskStore(path)) as first, closing(SQLiteBackgroundTaskStore(path)) as other:
        assert first.engine is other.engine
        assert first._probe is not other._probe
        assert checks == 1
    dispose_cached_sqlite_engines(path)
    replacement.replace(path)
    assert migrations.background_store_current(path)
    assert checks == 2
    assert migrations.background_store_current(second)
    assert checks == 3
    with closing(sqlite3.connect(second)) as db:
        cookie = db.execute('PRAGMA schema_version').fetchone()[0]
        db.execute('DROP INDEX ix_messages_turn_id')
        db.execute(f'PRAGMA schema_version = {cookie}')
        db.commit()
    assert not migrations.background_store_current(second)
    assert checks == 4
    with pytest.raises(migrations.IncompatibleDatabaseRevisionError):
        SQLiteBackgroundTaskStore(second)


def test_background_admission_rejects_changed_epoch_without_ddl(tmp_path, sqlite_db_factory):
    path = sqlite_db_factory(tmp_path / 'epoch.sqlite')
    assert migrations.background_store_current(path)
    with closing(sqlite3.connect(path)) as db:
        db.execute("UPDATE state_meta SET value_json='999' WHERE key='compatibility_epoch'")
        db.commit()
    assert not migrations.background_store_current(path)
    with pytest.raises(migrations.IncompatibleDatabaseRevisionError):
        SQLiteBackgroundTaskStore(path)
