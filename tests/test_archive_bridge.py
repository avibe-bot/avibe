"""The reader bridge: no automatic mover. The only cold data here is test-made."""
from contextlib import closing
import json
import shutil
import sqlite3

import pytest
from sqlalchemy import select

from storage import archive_reads, archive_writes, compatibility, empty_topic, message_deliveries, message_todos, messages_service
from storage import session_archive as archive
from storage.db import create_sqlite_engine
from storage.models import agent_sessions, scopes
from tests.test_archive_reads import AT, SID, TEXT, freeze, history  # noqa: F401


def _scoped(path, platform='avibe'):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('''INSERT INTO scopes(id,platform,scope_type,native_id,is_private,supports_threads,metadata_json,
                   first_seen_at,last_seen_at,updated_at) VALUES('project',?,'channel','one',0,0,'{}',?,?,?)''',
                   (platform, AT, AT, AT))
        db.execute("UPDATE agent_sessions SET scope_id='project' WHERE id=?", (SID,))
        db.execute("UPDATE messages SET scope_id='project', platform=? WHERE session_id=?", (platform, SID))
    return freeze(path)


def test_superseded_history_stays_even_with_no_sibling(history):
    from storage.sessions_service import RECLAIM_PAUSE, _delete_agent_session_rows

    cold = freeze(history)
    away = cold.rename(cold.with_suffix('.away'))
    engine = create_sqlite_engine(history)
    with engine.begin() as conn:
        assert _delete_agent_session_rows(conn, select(agent_sessions.c.id).where(agent_sessions.c.id == SID),
                                          reclaim_mode=RECLAIM_PAUSE, reclaim_reason=None) == 1
        assert conn.scalar(select(agent_sessions.c.status).where(agent_sessions.c.id == SID)) == 'archived'
    away.rename(cold)
    with engine.connect() as conn:
        assert messages_service.get_message(conn, 'z')['text'] == TEXT
    engine.dispose()


def test_scope_removal_only_dismisses_history(history):
    from core.chat_discovery import _remove_scope_row_preserving_history

    _scoped(history).unlink()
    engine = create_sqlite_engine(history)
    with engine.begin() as conn:
        row = dict(conn.execute(select(scopes).where(scopes.c.id == 'project')).mappings().one())
        assert _remove_scope_row_preserving_history(conn, row)[0] == {'removed': False, 'dismissed': True}
        assert archive.pointers(conn.connection.driver_connection, [SID])
    engine.dispose()


def test_topic_with_cold_words_is_not_reusable_or_discardable(history):
    freeze(history).unlink()
    engine = create_sqlite_engine(history)
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == SID).values(
            title='', metadata_json=json.dumps(empty_topic.stamp_opened_empty({}, None))))
        assert not empty_topic.is_strictly_empty(conn, SID)
    engine.dispose()


@pytest.mark.parametrize('table,owner', [(agent_sessions, SID), (scopes, 'project')])
@pytest.mark.parametrize('crash', [False, True])
def test_physical_purge_is_atomic_and_restart_drains_debt(history, monkeypatch, table, owner, crash):
    cold = _scoped(history)
    freeze(history, 'active')
    engine = create_sqlite_engine(history)
    with engine.connect() as conn:
        for commit in (False, True):
            with monkeypatch.context() as patch:
                if crash:
                    patch.setattr(archive_writes, 'after_commit', lambda db: None)
                db = conn.connection.driver_connection
                assert SID in archive.pointers(db)
                conn.execute(table.delete().where(table.c.id == owner))
                assert set(archive.pointers(db)) == {'active'}
                assert json.loads(conn.exec_driver_sql("SELECT value_json FROM state_meta WHERE key='archive.gc:first'").scalar_one())['session_id'] == SID
                with archive.reader(cold) as store:
                    assert store.execute('SELECT count(*) FROM archived_sessions').fetchone() == (2,)
                if commit:
                    conn.commit()
                else:
                    conn.rollback()
    engine.dispose()
    if crash:
        from storage import archive_startup
        engine = create_sqlite_engine(history)
        archive_startup.maintain(engine)
    with archive.reader(cold) as store:
        for name in ('archived_sessions', 'archived_chunks', 'archived_message_loc'):
            assert store.execute(f'SELECT DISTINCT session_id FROM {name}').fetchall() == [('active',)]
    with closing(sqlite3.connect(history)) as db:
        assert not db.execute("SELECT 1 FROM state_meta WHERE key GLOB 'archive.gc:*'").fetchone()
        assert db.execute('SELECT message_id FROM message_search_words').fetchall() == [('now',)]
    assert archive.verify_pair(history, cold, deep=True)
    engine.dispose()


def test_scope_then_session_delete_queues_each_generation_only_once(history):
    _scoped(history)
    with closing(sqlite3.connect(history)) as db, db:
        db.execute("UPDATE agent_sessions SET scope_id='project' WHERE id='active'")
    freeze(history, 'active')
    engine = create_sqlite_engine(history)
    with engine.begin() as conn:
        conn.execute(scopes.delete().where(scopes.c.id == 'project'))
        conn.execute(agent_sessions.delete().where(agent_sessions.c.id.in_([SID, 'active'])))
        assert dict(conn.exec_driver_sql("""SELECT key,json_extract(value_json,'$.session_id')
            FROM state_meta WHERE key GLOB 'archive.gc:*'""").all()) == {
            'archive.gc:first': SID, 'archive.gc:next-active': 'active'}
    engine.dispose()


def test_epoch_five_batch_rebuild_preserves_history_and_subsequent_purge(history):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    cold = _scoped(history)
    with closing(sqlite3.connect(history)) as db, db:
        db.execute("UPDATE alembic_version SET version_num='20990101_9999'")
        db.execute("UPDATE state_meta SET value_json='5' WHERE key='compatibility_epoch'")
    engine = create_sqlite_engine(history)
    with engine.connect() as conn:
        conn.exec_driver_sql('PRAGMA foreign_keys=OFF')
        ops = Operations(MigrationContext.configure(conn))
        for table in ('state_meta', 'agent_sessions', 'scopes'):
            with ops.batch_alter_table(table, recreate='always'):
                pass
        conn.commit()
        assert SID in archive.pointers(conn.connection.driver_connection)
        conn.exec_driver_sql('PRAGMA foreign_keys=ON')
        conn.execute(scopes.delete().where(scopes.c.id == 'project'))
        conn.commit()
    with archive.reader(cold) as store:
        assert not store.execute('SELECT 1 FROM archived_sessions').fetchone()
    engine.dispose()


def test_explicit_purge_discards_a_damaged_generation_without_wedging_gc(history, caplog):
    cold = freeze(history)
    freeze(history, 'active')
    with closing(sqlite3.connect(cold)) as db, db:
        db.execute("UPDATE archived_chunks SET data=x'00' WHERE session_id=? AND chunk_idx=1", (SID,))
    engine = create_sqlite_engine(history)
    with engine.begin() as conn:
        conn.execute(agent_sessions.delete().where(agent_sessions.c.id == SID))
    with engine.connect() as conn:
        assert not conn.exec_driver_sql("SELECT 1 FROM state_meta WHERE key GLOB 'archive.gc:*'").first()
    with archive.reader(cold) as store:
        assert store.execute('SELECT session_id FROM archived_sessions').fetchall() == [('active',)]
        assert not store.execute('SELECT 1 FROM archived_chunks WHERE session_id=?', (SID,)).fetchone()
    assert 'damaged' in caplog.text and archive.verify_pair(history, cold, deep=True)
    engine.dispose()


def test_pooled_writer_observes_first_publication_after_checkout(history):
    engine = create_sqlite_engine(history)
    with engine.connect() as conn:
        writer = conn.connection.driver_connection
    cold = freeze(history)
    with engine.begin() as conn:
        assert conn.connection.driver_connection is writer
        conn.execute(agent_sessions.delete().where(agent_sessions.c.id == SID))
        assert not archive.pointers(writer)
    with archive.reader(cold) as store:
        assert not store.execute('SELECT 1 FROM archived_sessions').fetchone()
    engine.dispose()


def test_restart_drains_more_than_one_batch_including_after_the_last_pointer(history, monkeypatch):
    from storage import archive_startup
    from tests.test_read_only_query_recall import _message, _session

    with closing(sqlite3.connect(history)) as db, db:
        for i in range(17):
            _session(db, f's{i}', 'Old', AT)
            _message(db, f'm{i}', f's{i}', 'user', 'user', 'words', AT)
    for i in range(17):
        cold = freeze(history, f's{i}')
    engine = create_sqlite_engine(history)
    monkeypatch.setattr(archive_writes, 'after_commit', lambda db: None)
    with engine.begin() as conn:
        conn.execute(agent_sessions.delete().where(agent_sessions.c.id.in_([f's{i}' for i in range(17)])))
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM state_meta WHERE key GLOB 'archive.gc:*'").scalar_one() == 17
    assert archive_startup.maintain(engine)
    with archive.reader(cold) as store:
        assert not store.execute('SELECT 1 FROM archived_sessions').fetchone()
    engine.dispose()


def _daily(path, day):
    directory = path.parent / 'backups' / 'daily'
    directory.mkdir(parents=True, exist_ok=True)
    hot = directory / (day + '.sqlite')
    cold = hot.with_suffix('.archive.sqlite')
    with closing(sqlite3.connect(path)) as db, closing(sqlite3.connect(hot)) as dest:
        db.backup(dest)
    shutil.copyfile(archive.archive_path(path), cold)
    hot.with_suffix('.archive').write_text(json.dumps({'archive_generations': archive.verify_pair(hot, cold, deep=True)}))
    return cold


@pytest.fixture
def repair_space(monkeypatch):
    # Success paths need only space for the fixture, even on a small runner.
    monkeypatch.setattr('storage.daily_backup.MIN_FREE_BYTES', 0)


@pytest.mark.parametrize('damage', ['missing', 'corrupt', 'wrong', 'chunk'])
def test_restore_only_a_deeply_verified_sibling_and_keep_the_damaged_bytes(history, damage, repair_space):
    cold = freeze(history)
    freeze(history, 'active')
    _daily(history, '2027-01-01')
    bad = _daily(history, '2027-01-02')
    with closing(sqlite3.connect(bad)) as db, db:
        db.execute("UPDATE archived_chunks SET data=x'00' WHERE session_id='active'")
    before = archive.live_pointers(history)
    if damage == 'corrupt':
        cold.write_bytes(b'important bytes')
    elif damage == 'chunk':
        shutil.copyfile(bad, cold)
    else:
        cold.unlink()
        if damage == 'wrong':
            with closing(sqlite3.connect(cold)) as db:
                db.executescript(archive.SCHEMA)
    damaged = cold.read_bytes() if cold.exists() else None
    engine = create_sqlite_engine(history)
    from storage import archive_startup
    archive_startup.maintain(engine)
    assert archive.live_pointers(history) == before and archive.verify_pair(history, cold, deep=True)
    assert [p.read_bytes() for p in history.parent.glob('archive.sqlite.corrupt.*')] == ([] if damaged is None else [damaged])
    with engine.connect() as conn:
        assert messages_service.get_message(conn, 'now')['text'] == 'Hot words'
    engine.dispose()


def test_daily_repair_never_reinstalls_a_retired_generation(history, repair_space):
    from storage import archive_startup

    cold = freeze(history, 'active')
    freeze(history)
    daily = _daily(history, '2027-01-01')
    engine = create_sqlite_engine(history)
    with engine.begin() as conn:
        archive_writes.rehydrate(conn, 'active')
    cold.unlink()
    assert archive_startup.maintain(engine) and archive.verify_pair(history, cold, deep=True)
    with archive.reader(cold) as store, archive.reader(daily) as original:
        assert original.execute('SELECT count(*) FROM archived_sessions').fetchone() == (2,)
        for table in ('archived_sessions', 'archived_chunks', 'archived_message_loc', 'archived_key_loc'):
            assert not store.execute(f"SELECT 1 FROM {table} WHERE session_id='active'").fetchone()
    freeze(history, 'active')  # No stale SID or locator blocks later publication.
    engine.dispose()


def _worker(engine, monkeypatch):
    from core.controller import Controller
    from storage import archive_wait
    from vibe import runtime

    controller = Controller.__new__(Controller)
    controller._avault_orphans_reaped = True
    controller._next_credential_check = controller._next_sqlite_backup_check = float('inf')
    monkeypatch.setattr(runtime, 'service_credential_migration_ready', lambda: True)
    monkeypatch.setattr(archive_wait, 'confirm', lambda: False)
    monkeypatch.setattr('storage.db.get_cached_sqlite_engine', lambda: engine)
    monkeypatch.setattr('storage.message_search_index.run_pass', lambda *args, **kwargs: 'done')
    monkeypatch.setattr(Controller, '_run_agent_events_retention_pass', lambda *args: {'status': 'disabled'})

    def tick():
        controller._next_archive_check = 0
        controller._run_background_storage_pass()
    return tick


def test_startup_worker_rechecks_only_changed_evidence_and_retries_busy_locks(history, monkeypatch, repair_space):
    from storage.lock import MigrationFileLock, MigrationLockTimeout

    cold = freeze(history)
    daily = _daily(history, '2027-01-01')
    new = _daily(history, '2027-01-02')
    away = new.rename(history.parent / 'held')
    daily.write_bytes(b'damaged')
    cold.unlink()
    engine = create_sqlite_engine(history)
    tick = _worker(engine, monkeypatch)
    checks = []
    verify = archive.verify_pointers

    def count(live, path, **kwargs):
        if path == cold:
            checks.append(path)
        return verify(live, path, **kwargs)

    monkeypatch.setattr(archive, 'verify_pointers', count)
    for _ in range(5):
        tick()
    assert len(checks) == 1 and not cold.exists()
    tick = _worker(engine, monkeypatch)  # A fresh controller checks once even without a change.
    tick()
    assert len(checks) == 2 and not cold.exists()
    away.rename(new)
    with monkeypatch.context() as patch:
        enter = MigrationFileLock.__enter__

        def busy(self):
            if self.lock_path.name == locked:
                raise MigrationLockTimeout('busy')
            return enter(self)

        patch.setattr(MigrationFileLock, '__enter__', busy)
        for locked in ('.daily.lock', '.archive.lock'):
            tick()
            assert len(checks) == 2 and not cold.exists()
    tick()
    assert len(checks) == 3 and archive.verify_pair(history, cold, deep=True)
    engine.dispose()


def test_low_space_never_stages_or_repeats_deep_checks_until_space_returns(history, monkeypatch):
    from types import SimpleNamespace
    from storage import archive_startup, daily_backup

    cold = freeze(history)
    daily = _daily(history, '2027-01-01')
    cold.write_bytes(b'damaged')
    engine = create_sqlite_engine(history)
    tick = _worker(engine, monkeypatch)
    free = daily.stat().st_size + daily_backup.MIN_FREE_BYTES - 1
    monkeypatch.setattr(shutil, 'disk_usage', lambda path: SimpleNamespace(free=free))
    checks = []
    verify = archive.verify_pointers

    def count(live, path, **kwargs):
        checks.append(path)
        return verify(live, path, **kwargs)

    monkeypatch.setattr(archive, 'verify_pointers', count)
    with monkeypatch.context() as patch:
        def no_space(*args, **kwargs):
            pytest.fail('tried to stage a copy below the free-space floor')
        patch.setattr(archive_startup.tempfile, 'NamedTemporaryFile', no_space)
        tick()
        tick()
        assert cold.read_bytes() == b'damaged' and checks.count(cold) == 1
    free += 1
    tick()
    assert archive.verify_pair(history, cold, deep=True)
    engine.dispose()


def test_neither_partial_coverage_nor_damaged_payload_can_replace_live(history):
    cold = freeze(history)
    _daily(history, '2027-01-01')
    freeze(history, 'active')
    bad = _daily(history, '2027-01-02')
    with closing(sqlite3.connect(bad)) as db, db:
        db.execute("UPDATE archived_chunks SET data=x'00' WHERE session_id='active'")
    cold.write_bytes(b'unreadable')
    engine = create_sqlite_engine(history)
    from storage import archive_startup
    archive_startup.maintain(engine)
    assert cold.read_bytes() == b'unreadable' and not list(history.parent.glob('archive.sqlite.corrupt.*'))
    cold.unlink()
    archive_startup.maintain(engine)
    assert not cold.exists()
    engine.dispose()


def test_killed_after_preservation_does_not_block_the_next_repair(history, repair_space):
    from pathlib import Path
    import subprocess
    import sys
    from storage import archive_startup

    cold = freeze(history)
    _daily(history, '2027-01-01')
    cold.write_bytes(b'damaged original')
    # A caught exception runs the cleanup; kill a real repair at the swap instead.
    program = '''import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from storage import archive_startup
from storage.db import create_sqlite_engine
hot = Path(sys.argv[2])
cold = hot.with_name('archive.sqlite')
replace = os.replace
def interrupt(source, destination):
    if Path(destination) == cold:
        os._exit(17)
    replace(source, destination)
os.replace = interrupt
archive_startup.daily_backup.MIN_FREE_BYTES = 0
archive_startup.maintain(create_sqlite_engine(hot))
'''
    child = subprocess.run([sys.executable, '-c', program, str(Path(__file__).resolve().parents[1]), str(history)], timeout=30)
    assert child.returncode == 17
    saved, = history.parent.glob('archive.sqlite.corrupt.*')
    assert saved.read_bytes() == b'damaged original'
    engine = create_sqlite_engine(history)
    assert archive_startup.maintain(engine) and archive.verify_pair(history, cold, deep=True)
    assert saved.read_bytes() == b'damaged original'
    engine.dispose()


def test_failed_promotion_keeps_live_bytes_and_can_retry(history, monkeypatch, repair_space):
    import os
    from storage import archive_startup

    cold = freeze(history)
    _daily(history, '2027-01-01')
    cold.write_bytes(b'keep')
    engine = create_sqlite_engine(history)
    replace = os.replace

    def fail(source, destination):
        if destination == cold:
            raise OSError('promotion failed')
        replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'replace', fail)
        assert not archive_startup.maintain(engine)
    assert cold.read_bytes() == b'keep'
    assert archive_startup.maintain(engine) and archive.verify_pair(history, cold, deep=True)
    engine.dispose()


def test_preexisting_keeps_gain_only_their_own_hot_witness(history):
    engine = create_sqlite_engine(history)
    with engine.begin() as conn:
        message_todos.change(conn, None, SID, 'z', {'kept': True}, todo=False)
        conn.exec_driver_sql("DELETE FROM state_meta WHERE key GLOB 'archive.keep:*'")
    from storage import archive_startup
    archive_startup.maintain(engine)
    archive_startup.maintain(engine)
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT key,value_json FROM state_meta WHERE key GLOB 'archive.keep:*'").all() == [
            ('archive.keep:z', json.dumps(SID))]
    freeze(history).unlink()
    with engine.connect() as conn:
        assert message_todos.keeps(conn, None)['archive_unavailable']['affected_session_ids'] == [SID]
    engine.dispose()


def test_reader_bridge_is_not_a_writer_migration(history, monkeypatch):
    with closing(sqlite3.connect(history)) as db:
        compatibility.require_supported_compatibility_epoch(5)
        assert compatibility.read_compatibility_epoch(db) == 4
        monkeypatch.setattr(compatibility.device_channel_release, 'SHIPS_V1', False)
        for epoch in (4, 5):
            with pytest.raises(compatibility.CompatibilityEpochError):
                compatibility.require_supported_compatibility_epoch(epoch)


def test_known_target_rejects_negative_lookup_on_wrong_sibling(history):
    cold = freeze(history)
    engine = create_sqlite_engine(history, read_only=True)
    with engine.connect() as conn:
        def lookup(sid):
            return message_deliveries.get_delivery_by_native_identity(conn, platform='avibe', native_message_id='absent',
                                                                      scope_id=None, session_id=sid)
        assert lookup(SID) is None
        cold.unlink()
        with closing(sqlite3.connect(cold)) as db:
            db.executescript(archive.SCHEMA)
        assert lookup('active') is None
        with pytest.raises(archive.ArchiveUnavailable) as exc:
            lookup(SID)
        assert exc.value.affected_session_ids == [SID]
    engine.dispose()


def test_missing_ids_do_not_hide_later_owners_or_repeat_manifest_work(history, monkeypatch):
    cold = freeze(history)
    live = archive.live_pointers(history)
    checks = []
    original = archive.manifest_for

    def checked(db, sid, *args):
        checks.append(sid)
        return original(db, sid, *args)

    monkeypatch.setattr(archive, 'manifest_for', checked)
    with archive.reader(cold) as store:
        assert archive_reads._owners(store, ['unknown', 'missing', 'z'], live) == {SID}
        assert checks == [SID]


def test_ended_room_never_returns_to_waiting_when_archive_is_missing(history):
    engine = create_sqlite_engine(history)
    with engine.begin() as conn:
        message_todos.put(conn, SID, 'z', 0, by='owner')
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == SID).values(status='archived'))
    cold = freeze(history)
    with engine.connect() as conn:
        assert message_todos.listed(conn, None)['todos'] == []
        cold.unlink()
        assert message_todos.listed(conn, None)['todos'] == []
    engine.dispose()


def test_missing_archive_does_not_put_struck_todos_back_on_the_waiting_list(history):
    engine = create_sqlite_engine(history)
    with engine.begin() as conn:
        for mid in ('a', 'z'):
            message_todos.put(conn, SID, mid, 0, by='owner')
        assert message_todos.strike(conn, 'a', 0, by='owner')
    freeze(history).unlink()
    with engine.connect() as conn:
        todos = message_todos.listed(conn, None)['todos']
        assert [(r['message_id'], r['archive_unavailable']) for r in todos] == [('z', True)]
    engine.dispose()


def test_unavailable_room_does_not_leak_to_other_platforms(history):
    from tests.test_read_only_query_recall import _message

    with closing(sqlite3.connect(history)) as db, db:
        _message(db, 'hot-reply', 'active', 'agent', 'result', 'A response', AT)
    _scoped(history, platform='slack').unlink()
    engine = create_sqlite_engine(history)
    with engine.connect() as conn:
        result = messages_service.list_inbox_sessions(conn, platform='avibe')
        assert SID not in str(result) and [r['session_id'] for r in result['sessions']] == ['active']
        for target in ('slack', None):
            result = messages_service.list_inbox_sessions(conn, platform=target)
            assert result['archive_unavailable']['affected_session_ids'] == [SID]
    engine.dispose()
