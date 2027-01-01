"""The first database must not expose a partly applied pre-bridge migration."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import errno
import os
from pathlib import Path
import sqlite3
import threading

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine

from storage import migrations, mobile_store_file

pytestmark = pytest.mark.no_sqlite_template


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


def test_two_direct_starts_share_one_publication(tmp_path, monkeypatch):
    path = tmp_path / 'vibe.sqlite'
    waiting = threading.Event()
    lock = migrations.MigrationFileLock

    def entering(*args, **kwargs):
        waiting.set()
        return lock(*args, **kwargs)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with lock(migrations.migration_lock_path_for(path), timeout_seconds=None):
            monkeypatch.setattr(migrations, 'MigrationFileLock', entering)
            other = pool.submit(migrations.run_migrations, path)
            assert waiting.wait(10)
            assert not path.exists()
            migrations.run_migrations(path)
            identity = path.stat()
        other.result(timeout=10)
    assert os.path.samestat(identity, path.stat())
    assert migrations.preflight_database(path, read_only=True).stored_revisions


@pytest.mark.parametrize('links', [True, False])
@pytest.mark.parametrize('collision', [True, False])
def test_start_on_a_volume_without_exclusive_rename(tmp_path, monkeypatch, links, collision):
    path = tmp_path / 'vibe.sqlite'

    def unsupported(source, target):
        if collision:
            target.write_bytes(b'other database')
        raise mobile_store_file.UnsupportedPublication('renameat2 unavailable')

    def no_links(*args):
        raise OSError(errno.EOPNOTSUPP, 'hard links unavailable')

    monkeypatch.setattr(mobile_store_file, 'rename_exclusive', unsupported)
    if not links:
        monkeypatch.setattr(os, 'link', no_links)
    if collision:
        with pytest.raises(FileExistsError):
            migrations.run_migrations(path)
        assert path.read_bytes() == b'other database'
    else:
        migrations.run_migrations(path)
        assert migrations.preflight_database(path, read_only=True).stored_revisions
    assert not list(tmp_path.glob('*building*'))


@pytest.mark.parametrize('suffix', ['', '-wal'])
def test_first_start_preserves_an_arrival_during_the_build(tmp_path, monkeypatch, suffix):
    path = tmp_path / 'vibe.sqlite'
    arrival = tmp_path / (path.name + suffix)
    sync = migrations._fsync_file

    def racing_sync(stage):
        sync(stage)
        arrival.write_bytes(b'late arrival')

    monkeypatch.setattr(migrations, '_fsync_file', racing_sync)
    with pytest.raises((migrations.IncompatibleDatabaseRevisionError, FileExistsError)):
        migrations.run_migrations(path)
    assert arrival.read_bytes() == b'late arrival'
    if suffix:
        assert not path.exists()


def test_transient_windows_sharing_errors_do_not_block_start(tmp_path, monkeypatch):
    path = tmp_path / 'vibe.sqlite'
    stale = tmp_path / ('.vibe.sqlite.building-' + 'a' * 32)
    stale.touch()
    unlink = Path.unlink
    attempts = []

    def held(file, **kwargs):
        if file == stale:
            raise PermissionError('still open')
        return unlink(file, **kwargs)

    def flaky(operation, code):
        def run(*args):
            if code not in attempts:
                attempts.append(code)
                error = PermissionError('temporarily held')
                error.winerror = code
                raise error
            return operation(*args)
        return run

    monkeypatch.setattr(Path, 'unlink', held)
    monkeypatch.setattr(migrations, '_fsync_file', flaky(migrations._fsync_file, 5))
    monkeypatch.setattr(mobile_store_file, 'rename_exclusive', flaky(mobile_store_file.rename_exclusive, 32))
    migrations.run_migrations(path)
    assert stale.exists() and attempts == [5, 32]
    assert migrations.preflight_database(path, read_only=True).stored_revisions
