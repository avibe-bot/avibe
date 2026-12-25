"""An old, interrupted bootstrap is evidence for a diagnosis, never a repair."""
from contextlib import closing
import sqlite3

import pytest
from sqlalchemy import exc as sa_exc

from config import paths
from storage import migrations
from vibe import runtime

pytestmark = pytest.mark.no_sqlite_template


@pytest.fixture(scope='module')
def interrupted_template(tmp_path_factory):
    path = tmp_path_factory.mktemp('interrupted') / 'old.sqlite'
    migrations.run_migrations(path, revision='20260731_0043')
    with closing(sqlite3.connect(path)) as db:
        db.execute('ALTER TABLE agent_sessions ADD COLUMN queue_hold_state TEXT')
        db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    return path


@pytest.fixture
def registry(interrupted_template, sqlite_db_factory):
    return sqlite_db_factory(paths.get_sqlite_state_path(), template=interrupted_template)


def test_interrupted_0044_at_service_start(registry, configured_service_lock, monkeypatch):
    # Keep references so garbage collection cannot hide an unclosed pre-bridge
    # connection. Our own handles must not leave WAL/SHM at diagnosis time.
    handles = []
    open_existing = migrations._open_existing_for_write

    def observe(*args, **kwargs):
        db = open_existing(*args, **kwargs)
        handles.append(db)
        return db

    monkeypatch.setattr(migrations, '_open_existing_for_write', observe)
    with runtime.service_database_preparation(), pytest.raises(migrations.InterruptedFirstStartError) as raised:
        migrations.run_migrations(registry)
    error = raised.value
    assert error.code == 'interrupted_first_start'
    assert error.path == registry.resolve()
    assert isinstance(error.__cause__, sa_exc.OperationalError)
    assert str(error.__cause__.orig) == 'duplicate column name: queue_hold_state'
    assert str(error) == str(error.__cause__)


def test_lost_index_detected_only_at_final_validation(configured_service_lock):
    path = paths.get_sqlite_state_path()
    with runtime.service_database_preparation():
        migrations.run_migrations(path, revision='20260811_0050')
        with closing(sqlite3.connect(path)) as db:
            db.execute('DROP INDEX ix_message_deliveries_turn')
        with pytest.raises(migrations.InterruptedFirstStartError) as raised:
            migrations.run_migrations(path)
    assert str(raised.value) == 'compatible schema is missing required index ix_message_deliveries_turn'


def _failure():
    driver = sqlite3.OperationalError('duplicate column name: queue_hold_state')
    return sa_exc.OperationalError('ALTER TABLE agent_sessions', {}, driver)


def _fail_upgrade(monkeypatch, error, before_error=None):
    def fail(*args, **kwargs):
        if before_error is not None:
            before_error()
        raise error

    monkeypatch.setattr(migrations, '_run_migrations_locked', fail)
    monkeypatch.setattr(migrations, '_startup_head', lambda: None)


def _files(path):
    return {p.name: (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes()) for p in path.parent.glob(path.name + '*')}


@pytest.mark.parametrize('case', [
    'empty', 'ordinary-row', 'metadata', 'additional-stamp', 'wrong-stamp', 'view', 'missing-marker',
    'wal', 'shm', 'journal', 'private', 'stage', 'historical', 'changed', 'unreadable', 'similar', 'wrong-type',
])
def test_failure_evidence_is_read_only_and_conservative(registry, monkeypatch, case):
    error = _failure()
    revision = 'head'
    before_error = None
    if case == 'stage':
        registry = registry.rename(registry.with_name('.vibe.sqlite.building-' + 'a' * 32))
    elif case == 'historical':
        revision = '20260801_0044'
    elif case == 'similar':
        error = sa_exc.OperationalError(str(error.orig), {}, sqlite3.OperationalError(str(error.orig) + '_other'))
    elif case == 'wrong-type':
        error = RuntimeError(str(error.orig))
    elif case == 'changed':
        replacement = registry.with_name('replacement')
        replacement.write_bytes(registry.read_bytes())
        def before_error():
            replacement.replace(registry)
    elif case == 'unreadable':
        def deny(*args, **kwargs):
            raise sqlite3.OperationalError('cannot read')
        monkeypatch.setattr(sqlite3, 'connect', deny)
    elif case == 'private':
        private = paths.get_mobile_sqlite_path()
        private.parent.mkdir(exist_ok=True)
        private.touch()
    elif case in ('wal', 'shm', 'journal'):
        registry.with_name(f'{registry.name}-{case}').write_bytes(b'preserve')
    elif case != 'empty':
        with closing(sqlite3.connect(registry)) as db:
            db.executescript({
                'ordinary-row': 'CREATE TABLE "other""table"(n); INSERT INTO "other""table" VALUES (1)',
                'metadata': "INSERT INTO state_meta VALUES ('other','true','now')",
                'additional-stamp': "INSERT INTO alembic_version VALUES ('20260801_0044')",
                'wrong-stamp': "UPDATE alembic_version SET version_num='20260809_0049'",
                'view': 'CREATE VIEW uncertain AS SELECT 1',
                'missing-marker': 'DELETE FROM state_meta',
            }[case])
    _fail_upgrade(monkeypatch, error, before_error)
    before = _files(registry)
    with pytest.raises(Exception) as raised:
        migrations.run_migrations(registry, revision=revision)
    if case == 'empty':
        assert isinstance(raised.value, migrations.InterruptedFirstStartError)
        assert raised.value.__cause__ is error
    else:
        assert raised.value is error
    if case != 'changed':
        assert _files(registry) == before


def test_live_wal_is_neither_ignored_nor_checkpointed(registry, monkeypatch):
    error = _failure()
    _fail_upgrade(monkeypatch, error)
    with closing(sqlite3.connect(registry)) as writer:
        writer.execute('PRAGMA journal_mode=WAL')
        writer.execute("INSERT INTO state_meta VALUES ('user','true','now')")
        writer.commit()
        before = _files(registry)
        assert before['vibe.sqlite-wal'][2]
        with pytest.raises(sa_exc.OperationalError) as raised:
            migrations.run_migrations(registry)
        assert raised.value is error
        assert _files(registry) == before
