"""The isolated-copy engine uses real registry transactions and real paired copies."""
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sqlite3

import pytest

from storage import archive_backup, archive_startup, daily_backup, payload_blobs, session_archive as archive
from storage.archive_restore import ArchiveMaintenanceError
from tests.test_archive_reads import AT, SID, history  # noqa: F401
from tests.test_read_only_query_recall import _message, _run

NOW = datetime(2027, 1, 2, tzinfo=timezone.utc)
KINDS = ('messages', 'session_turns', 'agent_events', 'agent_runs', 'message_deliveries',
         'session_turn_replies', 'message_revisions')


@pytest.fixture
def registry(history, managed_state_dir, monkeypatch):
    from vibe import runtime
    monkeypatch.setattr(runtime, 'extra_service_process_pids', lambda **kw: [])
    monkeypatch.setattr(runtime, '_ui_process_may_be_running', lambda: False)
    monkeypatch.setattr(daily_backup, 'MIN_FREE_BYTES', 0)
    path = managed_state_dir / 'vibe.sqlite'
    shutil.copyfile(history, path)
    (managed_state_dir.parent / '.archive-rehearsal').write_text('isolated-copy\n')
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('UPDATE messages SET read_at=? WHERE author=?', (AT, 'agent'))
        db.execute("INSERT INTO message_keeps(person,message_id,place,kept_at) VALUES('owner','z','here',?)", (AT,))
        db.execute("UPDATE messages SET native_message_id='native-z' WHERE id='z'")
    return path


def _move(path):
    from storage.archive_mover import move_eligible
    return move_eligible(copy_home=path.parent.parent, now=NOW)


def _snapshot(path):
    with closing(sqlite3.connect(path)) as db:
        return {kind: db.execute(f'SELECT rowid,* FROM {kind} ORDER BY rowid').fetchall() for kind in KINDS}


def _all_tables(path):
    with closing(sqlite3.connect(path)) as db, db:
        for mid in ('z', 'a'):
            db.execute('''INSERT INTO session_turns(id,session_id,initial_delivery_id,state,backend,start_attempt_id,
                start_receipt_outcome,dispatch_text,dispatch_sha256,terminal_outcome,created_at,updated_at,started_at,terminal_at)
                VALUES(?,?,?,'terminal','claude',?,'accepted','work','sha','completed',?,?,?,?)''',
                       ('turn-' + mid, SID, 'dlv-' + mid, 'atm-' + mid, AT, AT, AT, AT))
            db.execute('''INSERT INTO message_deliveries(id,session_id,message_id,priority,state,snapshot_sha256,
                dispatch_sha256,turn_id,turn_role,turn_position,submitted_at,updated_at,materialized_at,dedupe_key)
                VALUES(?,?,?,'p1','accepted','sha','sha',?,'initial',0,?,?,?,?)''',
                       ('dlv-' + mid, SID, mid, 'turn-' + mid, AT, AT, AT, 'dedupe-' + mid))
            db.execute('INSERT INTO session_turn_replies VALUES(?,?,?)', ('turn-' + mid, 'reply', AT))
            _run(db, 'run-' + mid, SID, 'existing', 'agent', AT)
        db.execute('''INSERT INTO message_revisions(message_id,revision,author_session_id,author_agent_id,at,display_json)
            VALUES('z',1,?,'agent',?,?)''', (SID, AT, '{ "opaque" : "  bytes  " }'))
        from tests.test_payload_blobs import _sample_tool_result_payload
        body = json.dumps(_sample_tool_result_payload())
        skeleton, _, _ = payload_blobs.compact_tool_result(db, body, created_at=AT)
        db.execute('''INSERT INTO agent_events(id,session_id,platform,event_type,visibility,content_json,metadata_json,
            created_at,updated_at) VALUES('evt',?,'avibe','tool_result','context',?,'{}',?,?)''', (SID, skeleton, AT, AT))
        from hashlib import sha256
        entries = '[{"name":"test"}]'
        digest = sha256(entries.encode()).hexdigest()
        db.execute('INSERT INTO skill_catalogs VALUES(?,?)', (digest, entries))
        db.execute('''INSERT INTO agent_events(id,session_id,platform,event_type,visibility,content_json,metadata_json,
            created_at,updated_at) VALUES('catalog',?,'avibe','skill.catalog_result','trace',?,'{}',?,?)''',
                   (SID, json.dumps({'entries_ref': digest}), AT, AT))
        for i in range(103):
            _message(db, f'late-{i}', SID, 'user', 'user', f'  café \x00 {i}', AT)


def _dependencies(path):
    with closing(sqlite3.connect(path)) as db:
        return {kind: db.execute(f'SELECT * FROM {kind} ORDER BY 1').fetchall()
                for kind in ('skill_catalogs', 'payload_blobs')}


def test_mover_round_trip_preserves_every_cell_global_order_search_and_witness(registry):
    _all_tables(registry)
    before = _snapshot(registry)
    refs = _dependencies(registry)
    assert all(refs.values())
    assert all(before.values())
    first = _move(registry)
    from storage.archive_maintenance import compact, rehydrate_all
    assert first['sessions_moved'] == 1
    cold = archive.archive_path(registry)
    assert archive.verify_pair(registry, cold, deep=True)
    with closing(sqlite3.connect(registry)) as db, archive.reader(cold) as store:
        assert db.execute('SELECT id FROM messages').fetchall() == [('now',)]
        assert db.execute('SELECT count(*) FROM message_search_words').fetchone() == (106,)
        assert db.execute("SELECT value_json FROM state_meta WHERE key='archive.keep:z'").fetchone() == (json.dumps(SID),)
        assert db.execute("SELECT value_json FROM state_meta WHERE key='compatibility_epoch'").fetchone() == ('4',)
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
        assert store.execute("SELECT row_count FROM archived_chunks WHERE kind='messages' ORDER BY chunk_idx").fetchall() == [(100,), (5,)]
        assert store.execute('SELECT count(*) FROM archived_key_loc').fetchone() == (5,)
    assert not any(_dependencies(registry).values())
    if os.name != 'nt':
        result = compact(copy_home=registry.parent.parent)
        saved = Path(result['displaced_path'])
        assert saved.is_file() and saved.stat().st_nlink == 1 and archive.verify_pair(saved, cold, deep=True)
        assert archive.verify_pair(registry, cold, deep=True)
        with closing(sqlite3.connect(registry)) as db:
            assert db.execute('PRAGMA auto_vacuum').fetchone() == (2,)
    restored = rehydrate_all(strict_rowids=True)
    assert _dependencies(registry) == refs
    assert restored['sessions_rehydrated'] == restored['generations_retired'] == 1
    assert restored['rows_by_table'] == {k: len(v) - int(k == 'messages') for k, v in before.items()}
    assert _snapshot(registry) == before and not archive.live_pointers(registry)
    assert _move(registry)['sessions_moved'] == 1
    assert archive.verify_pair(registry, cold, deep=True)


@pytest.mark.parametrize('change', ['insert', 'edit', 'activity', 'unread', 'damage'])
def test_concurrent_change_between_readback_and_delete_keeps_hot_authority(registry, monkeypatch, change):
    from storage import archive_mover
    publish = archive_mover._publish

    def interfere(*args, **kwargs):
        cold = archive.archive_path(registry)
        assert cold.exists() and not archive.live_pointers(registry)
        with closing(sqlite3.connect(cold if change == 'damage' else registry)) as db, db:
            if change == 'insert':
                _message(db, 'new', SID, 'user', 'user', 'new', AT)
            elif change == 'edit':
                db.execute("UPDATE messages SET content_text='edited' WHERE id='z'")
            elif change == 'activity':
                db.execute("UPDATE agent_sessions SET last_active_at='2026-01-01' WHERE id=?", (SID,))
            elif change == 'unread':
                db.execute('UPDATE agent_sessions SET marked_unread_at=? WHERE id=?', (AT, SID))
            else:
                db.execute("UPDATE archived_chunks SET data=x'00'")
        return publish(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(archive_mover, '_publish', interfere)
        try:
            assert _move(registry)['sessions_moved'] == 0
        except ArchiveMaintenanceError:
            assert change == 'damage'
    state = _snapshot(registry)
    assert not archive.live_pointers(registry) and len(state['messages']) == 3 + (change == 'insert')
    if change == 'edit':
        assert 'edited' in state['messages'][0]
    if change != 'unread':
        from storage.archive_maintenance import rehydrate_all
        assert _move(registry)['sessions_moved'] == 1
        rehydrate_all()
        assert _snapshot(registry) == state


def test_paired_backup_across_actual_publication_is_complete(registry, monkeypatch):
    from storage import archive_mover
    before = _snapshot(registry)
    publish = archive_mover._publish
    saved = registry.parent / 'before.sqlite'
    companion = registry.parent / 'before.archive.sqlite'

    def straddle(*args, **kwargs):
        with closing(sqlite3.connect(registry)) as db, closing(sqlite3.connect(saved)) as dest:
            db.backup(dest)
        result = publish(*args, **kwargs)
        assert archive.live_pointers(registry)
        assert archive_backup.capture(registry, saved, companion)['archive_generations']
        return result

    monkeypatch.setattr(archive_mover, '_publish', straddle)
    assert _move(registry)['sessions_moved'] == 1
    assert not archive.live_pointers(saved) and archive.verify_pair(saved, companion, deep=True)
    assert _snapshot(saved) == before and archive.verify_pair(registry, archive.archive_path(registry), deep=True)


@pytest.mark.parametrize('reason', ['unread', 'marked', 'todo', 'recent', 'scope', 'run', 'media', 'watch',
                                     'active', 'legacy_wait', 'queued_input', 'missing_fk', 'topic_fk', 'callback',
                                     'external_delivery', 'event_scope', 'archived_unread', 'own_callback',
                                     'turn', 'show', 'gc'])
def test_eligibility_never_moves_work_or_detaches_references(registry, reason):
    if reason == 'turn':
        _all_tables(registry)
    before = len(_snapshot(registry)['messages'])
    with closing(sqlite3.connect(registry)) as db, db:
        if reason in ('unread', 'archived_unread'):
            db.execute("UPDATE messages SET read_at=NULL WHERE id='a'")
            if reason == 'archived_unread':
                db.execute("UPDATE agent_sessions SET status='archived' WHERE id=?", (SID,))
        elif reason == 'turn':
            db.execute("UPDATE session_turns SET state='active',terminal_outcome=NULL,terminal_at=NULL WHERE id='turn-z'")
            assert not db.execute('PRAGMA foreign_key_check').fetchall()
        elif reason == 'show':
            db.execute('''INSERT INTO show_session_events(id,session_id,event_type,actor,scope,anchor_json,payload_json,
                          message_id,created_at) VALUES('event','active','test','agent','show','{}','{}','z',?)''', (AT,))
        elif reason == 'gc':
            receipt = json.dumps(dict(session_id=SID, generation='old', bundle_sha256='a' * 64))
            db.execute("INSERT INTO state_meta VALUES('archive.gc:old',?,?)", (receipt, AT))
        elif reason == 'own_callback':
            _run(db, 'completed', SID, 'existing', 'owner', AT)
            db.execute("UPDATE agent_runs SET callback_status='pending',callback_session_id='active'")
        elif reason == 'marked':
            db.execute('UPDATE agent_sessions SET marked_unread_at=? WHERE id=?', (AT, SID))
        elif reason == 'todo':
            db.execute("INSERT INTO message_todos(message_id,n,session_id,put_by,put_at) VALUES('z',0,?,'owner',?)", (SID, AT))
        elif reason == 'recent':
            db.execute("UPDATE agent_sessions SET last_active_at='2026-12-19T00:00:00Z' WHERE id=?", (SID,))
        elif reason == 'scope':
            db.execute("UPDATE messages SET scope_id='another' WHERE id='z'")
        elif reason == 'run':
            _run(db, 'running', SID, 'existing', 'owner', AT)
            db.execute("UPDATE agent_runs SET status='running'")
        elif reason == 'active':
            db.execute("UPDATE agent_sessions SET agent_status='running' WHERE id=?", (SID,))
        elif reason == 'legacy_wait':
            db.execute('''INSERT INTO session_waits(session_id,key,name,message,address,written_at)
                          VALUES(?,'work','work','wake me','other',?)''', (SID, AT))
        elif reason == 'queued_input':
            db.execute('''INSERT INTO message_deliveries(id,session_id,priority,state,snapshot_json,
                snapshot_sha256,dispatch_text,dispatch_sha256,submitted_at,updated_at)
                VALUES('d',?,'p1','queued','{}','sha','user','sha',?,?)''', (SID, AT, AT))
        elif reason in ('missing_fk', 'topic_fk'):
            _run(db, 'completed', SID, 'existing', 'owner', AT)
            db.execute("UPDATE agent_runs SET delivery_id='elsewhere'")
            if reason == 'topic_fk':
                db.execute('''INSERT INTO message_deliveries(id,session_id,priority,state,snapshot_json,
                    snapshot_sha256,dispatch_text,dispatch_sha256,submitted_at,updated_at)
                    VALUES('elsewhere','active','p1','queued','{}','sha','user','sha',?,?)''', (AT, AT))
        elif reason == 'external_delivery':
            db.execute('''INSERT INTO session_turns(id,session_id,initial_delivery_id,state,backend,start_attempt_id,
                start_receipt_outcome,dispatch_text,dispatch_sha256,terminal_outcome,created_at,updated_at,started_at,terminal_at)
                VALUES('other','active','outside','terminal','claude','atm','accepted','work','sha','completed',?,?,?,?)''',
                       (AT, AT, AT, AT))
            db.execute('''INSERT INTO message_deliveries(id,session_id,message_id,priority,state,snapshot_sha256,
                dispatch_sha256,turn_id,turn_role,turn_position,submitted_at,updated_at,materialized_at)
                VALUES('outside','active','z','p1','accepted','sha','sha','other','initial',0,?,?,?)''', (AT, AT, AT))
        elif reason == 'event_scope':
            db.execute('''INSERT INTO agent_events(id,session_id,scope_id,platform,event_type,visibility,content_json,
                metadata_json,created_at,updated_at) VALUES('orphan',?,'other','avibe','event','trace','{}','{}',?,?)''',
                       (SID, AT, AT))
        elif reason == 'callback':
            _run(db, 'running', 'active', 'existing', 'owner', AT)
            db.execute("UPDATE agent_runs SET callback_status='pending',callback_session_id=?", (SID,))
        elif reason == 'media':
            db.execute("INSERT INTO media_objects(token,message_id,kind,source,local_path,created_at) VALUES('t','z','file','upload','x',?)", (AT,))
        else:
            from tests.test_session_archive import _insert_def
            from storage.db import create_sqlite_engine
            engine = create_sqlite_engine(registry)
            with engine.begin() as conn:
                _insert_def(conn, def_id='watch', session_id=SID, definition_type='watch')
            engine.dispose()
    assert not _move(registry)['sessions_moved'] and not archive.live_pointers(registry)
    assert len(_snapshot(registry)['messages']) == before


def test_interrupted_rollback_resumes_with_interleaved_owners_and_no_live_receipt(registry, monkeypatch):
    from storage import archive_maintenance
    with closing(sqlite3.connect(registry)) as db, db:
        db.execute("UPDATE messages SET created_at=? WHERE id='now'", (AT,))
        _message(db, 'tail', SID, 'user', 'user', 'final byte', AT)
    before = _snapshot(registry)
    assert _move(registry)['sessions_moved'] == 2
    assert archive_maintenance.verify_copy(copy_home=registry.parent.parent)['verified_sessions'] == 2
    replay = archive_maintenance._replay

    def interrupt(*args):
        replay(*args)
        raise OSError('interrupted after one durable commit')

    with monkeypatch.context() as patch:
        patch.setattr(archive_maintenance, '_replay', interrupt)
        with pytest.raises(ArchiveMaintenanceError):
            archive_maintenance.rehydrate_all()
    assert len(archive.live_pointers(registry)) == 1
    assert archive_maintenance.rehydrate_all()['sessions_rehydrated'] == 1
    assert before == _snapshot(registry)
    with closing(sqlite3.connect(registry)) as db:
        assert not db.execute("SELECT key FROM state_meta WHERE key GLOB 'archive.gc:*' OR key GLOB 'archive.live:*'").fetchall()


def test_used_home_replays_in_order_without_overwriting_newer_slots(registry):
    from storage.archive_maintenance import rehydrate_all
    _all_tables(registry)
    original = _snapshot(registry)
    assert _move(registry)['sessions_moved'] == 1
    with closing(sqlite3.connect(registry)) as db, db:
        _message(db, 'fresh', 'active', 'user', 'user', 'after the move', AT)
        _run(db, 'run-fresh', 'active', 'existing', 'agent', AT)
        db.execute('''INSERT INTO message_revisions(message_id,revision,author_session_id,author_agent_id,at,display_json)
            VALUES('fresh',1,'active','agent',?,'{}')''', (AT,))
        # A high hot slot forces even the second frame to use the new order.
        _message(db, 'later', 'active', 'user', 'user', 'later', AT)
        db.execute("UPDATE messages SET rowid=500 WHERE id='later'")
    before = _snapshot(registry)
    with pytest.raises(ArchiveMaintenanceError) as caught:
        rehydrate_all(strict_rowids=True)
    assert caught.value.code == 'rowid_occupied'
    assert before == _snapshot(registry) and SID in archive.live_pointers(registry)
    assert archive.verify_pair(registry, archive.archive_path(registry), deep=True)
    assert rehydrate_all()['sessions_rehydrated'] == 1
    assert not archive.live_pointers(registry)
    for kind, rows in _snapshot(registry).items():
        assert [r for r in rows if r in before[kind]] == before[kind]
        assert [r[1:] for r in rows if r not in before[kind]] == [r[1:] for r in original[kind] if r not in before[kind]]


@pytest.mark.parametrize('conflict', ['native', 'dedupe', 'primary'])
def test_used_home_replay_honors_hot_keys_and_continues_to_next_owner(registry, conflict, caplog):
    from storage.archive_maintenance import rehydrate_all
    from tests.test_read_only_query_recall import _session
    _all_tables(registry)
    with closing(sqlite3.connect(registry)) as db, db:
        _session(db, 'zz-next', 'Next', AT)
        _message(db, 'tail', 'zz-next', 'user', 'user', 'next owner', AT)
    assert _move(registry)['sessions_moved'] == 2
    with closing(sqlite3.connect(registry)) as db, db:
        if conflict == 'native':
            db.execute("UPDATE messages SET native_message_id='native-z' WHERE id='now'")
        elif conflict == 'dedupe':
            db.execute('''INSERT INTO message_deliveries(rowid,id,session_id,priority,state,snapshot_json,
                snapshot_sha256,dispatch_text,dispatch_sha256,submitted_at,updated_at,dedupe_key)
                VALUES(500,'retry','active','p1','queued','{}','sha','user','sha',?,?,'dedupe-z')''', (AT, AT))
        else:
            _message(db, 'a', SID, 'agent', 'result', 'newer hot answer', AT)
            db.execute("UPDATE messages SET rowid=500 WHERE id='a'")
    before = _snapshot(registry)
    with pytest.raises(ArchiveMaintenanceError) as caught:
        rehydrate_all(strict_rowids=True)
    assert caught.value.code == 'key_conflict'
    assert _snapshot(registry) == before and len(archive.live_pointers(registry)) == 2
    result = rehydrate_all()
    assert result['sessions_rehydrated'] == 2 and not archive.live_pointers(registry)
    after = _snapshot(registry)
    assert all(set(before[kind]) <= set(after[kind]) for kind in KINDS)
    assert result['rows_by_table']['messages'] == len(after['messages']) - len(before['messages'])
    with closing(sqlite3.connect(registry)) as db:
        assert db.execute("SELECT content_text FROM messages WHERE id='tail'").fetchone() == ('next owner',)
        if conflict == 'native':
            assert db.execute("SELECT native_message_id FROM messages WHERE id='z'").fetchone() == (None,)
            assert 'z without native_message_id; hot row now' in caplog.text
        elif conflict == 'dedupe':
            assert db.execute("SELECT dedupe_key FROM message_deliveries WHERE id='dlv-z'").fetchone() == (None,)
            assert 'dlv-z without dedupe_key; hot row retry' in caplog.text
        else:
            assert db.execute("SELECT content_text FROM messages WHERE id='a'").fetchall() == [('newer hot answer',)]


def test_replay_rejects_changed_cell_even_when_counts_match(registry):
    from storage.archive_maintenance import rehydrate_all
    assert _move(registry)['sessions_moved'] == 1
    with closing(sqlite3.connect(registry)) as db:
        db.execute('''CREATE TRIGGER change_replay AFTER INSERT ON messages BEGIN
            UPDATE messages SET content_text='unexpected' WHERE id=new.id; END''')
    before = _snapshot(registry)
    with pytest.raises(ArchiveMaintenanceError):
        rehydrate_all()
    assert _snapshot(registry) == before and SID in archive.live_pointers(registry)


@pytest.mark.skipif(os.name == 'nt', reason='Windows refuses replacing an open file')
@pytest.mark.parametrize('fault', ['count', 'rowid', 'pointer'])
def test_compaction_verifies_stage_before_displacing_registry(registry, monkeypatch, fault):
    from storage import archive_maintenance
    assert _move(registry)['sessions_moved'] == 1
    before = registry.stat().st_ino, _snapshot(registry)
    verify = archive_maintenance._verify_compaction
    checked = []

    def corrupt(db, staged, cold):
        with closing(sqlite3.connect(staged)) as copy, copy:
            copy.execute({'count': 'DELETE FROM message_keeps', 'rowid': 'UPDATE messages SET rowid=rowid+100',
                          'pointer': "UPDATE state_meta SET value_json='{}' WHERE key GLOB 'archive.live:*'"}[fault])
        try:
            verify(db, staged, cold)
        except archive.ArchiveUnavailable:
            checked.append(fault)
            raise

    monkeypatch.setattr(archive_maintenance, '_verify_compaction', corrupt)
    with pytest.raises(ArchiveMaintenanceError):
        archive_maintenance.compact(copy_home=registry.parent.parent)
    assert checked == [fault] and before == (registry.stat().st_ino, _snapshot(registry))
    assert not list(registry.parent.glob('replaced-registry-*'))


@pytest.mark.parametrize(('problem', 'reason'), [('missing', 'missing_payload_blob'), ('damaged', 'invalid_hot_row'),
                                                ('json', 'invalid_hot_row'), ('large', 'row_too_large')])
def test_unpackable_owner_does_not_block_following_session(registry, monkeypatch, problem, reason):
    _all_tables(registry)
    with closing(sqlite3.connect(registry)) as db, db:
        db.execute("UPDATE agent_sessions SET last_active_at='2026-06-30' WHERE id='active'")
        db.execute("UPDATE messages SET created_at=? WHERE id='now'", (AT,))
        if problem == 'missing':
            db.execute('DELETE FROM payload_blobs')
        elif problem == 'damaged':
            db.execute("UPDATE payload_blobs SET data=x'00'")
        elif problem == 'json':
            db.execute("UPDATE agent_events SET content_json='{' WHERE id='catalog'")
        else:
            monkeypatch.setattr(archive, '_MAX_BYTES', 8192)
            db.execute("UPDATE messages SET content_text=? WHERE id='a'", ('x' * 9000,))
    before = _snapshot(registry)
    result = _move(registry)
    assert result == {'sessions_moved': 1, 'skipped': [{'session_id': SID, 'reason': reason}]}
    assert list(archive.live_pointers(registry)) == ['active']
    with archive.reader(archive.archive_path(registry)) as db:
        assert not db.execute('SELECT 1 FROM archived_chunks WHERE session_id=?', (SID,)).fetchone()
    before['messages'] = [r for r in before['messages'] if r[1] != 'now']
    assert _snapshot(registry) == before


def test_invalid_utf8_owner_is_left_hot_and_next_owner_moves(registry):
    with closing(sqlite3.connect(registry)) as db, db:
        db.execute("UPDATE agent_sessions SET last_active_at='2026-06-30' WHERE id='active'")
        db.execute("UPDATE messages SET created_at=? WHERE id='now'", (AT,))
        db.execute("UPDATE messages SET content_text=CAST(x'61ff' AS TEXT) WHERE id='a'")
    assert _move(registry) == {'sessions_moved': 1, 'skipped': [{'session_id': SID, 'reason': 'invalid_utf8'}]}
    assert list(archive.live_pointers(registry)) == ['active']
    with closing(sqlite3.connect(registry)) as db:
        assert db.execute("SELECT hex(content_text) FROM messages WHERE id='a'").fetchone() == ('61FF',)


def test_large_frame_splits_at_row_boundaries_and_replays(registry, monkeypatch):
    from storage.archive_maintenance import rehydrate_all
    with closing(sqlite3.connect(registry)) as db, db:
        db.execute("UPDATE messages SET content_text=? WHERE session_id=?", ('x' * 5000, SID))
    monkeypatch.setattr(archive, '_MAX_BYTES', 8192)
    before = _snapshot(registry)
    assert _move(registry) == {'sessions_moved': 1, 'skipped': []}
    with archive.reader(archive.archive_path(registry)) as db:
        assert db.execute('SELECT row_count FROM archived_chunks ORDER BY chunk_idx').fetchall() == [(1,), (1,)]
    rehydrate_all(strict_rowids=True)
    assert _snapshot(registry) == before


@pytest.mark.parametrize('shared', ['event', 'message', 'none', 'on_demand'])
def test_reclaim_only_copied_unshared_blobs_then_restore_exact_bytes(registry, shared):
    from storage import archive_maintenance, archive_writes
    from storage.db import create_sqlite_engine
    _all_tables(registry)
    with closing(sqlite3.connect(registry)) as db, db:
        db.execute("INSERT INTO payload_blobs VALUES('unrelated','zlib',2,x'1234',?)", (AT,))
        if shared == 'event':
            db.execute('''INSERT INTO agent_events(id,session_id,platform,event_type,visibility,content_json,metadata_json,
                created_at,updated_at) SELECT 'hot','active',platform,event_type,visibility,content_json,metadata_json,
                created_at,updated_at FROM agent_events WHERE id='evt' ''')
        if shared == 'message':
            db.execute("UPDATE messages SET content_json=(SELECT content_json FROM agent_events WHERE id='evt') WHERE id='now'")
    before = _dependencies(registry)['payload_blobs']
    assert len(before) == 2 and _move(registry)['sessions_moved'] == 1
    assert _dependencies(registry)['payload_blobs'] == (before if shared in ('event', 'message') else [before[-1]])
    if shared == 'on_demand':
        engine = create_sqlite_engine(registry)
        try:
            with engine.begin() as conn:
                archive_writes.rehydrate(conn, SID)
        finally:
            engine.dispose()
    else:
        archive_maintenance.rehydrate_all()
    assert _dependencies(registry)['payload_blobs'] == before


@pytest.mark.parametrize('later_ref', [True, False])
def test_blob_gc_tracks_last_owner_and_rechecks_after_an_external_commit(registry, monkeypatch, later_ref):
    from storage import archive_mover
    from storage.archive_maintenance import rehydrate_all
    from tests.test_read_only_query_recall import _session
    _all_tables(registry)
    before = _dependencies(registry)['payload_blobs']
    with closing(sqlite3.connect(registry)) as db, db:
        _session(db, 'second', 'Second', '2026-04-01')
        db.execute('''INSERT INTO agent_events(id,session_id,platform,event_type,visibility,content_json,metadata_json,
            created_at,updated_at) SELECT 'shared','second',platform,event_type,visibility,content_json,metadata_json,
            created_at,updated_at FROM agent_events WHERE id='evt' ''')
    publish = archive_mover._publish

    def interfere(db, path, sid, *args):
        if sid == 'second':
            assert SID in archive.live_pointers(registry) and _dependencies(registry)['payload_blobs'] == before
            if later_ref:
                with closing(sqlite3.connect(registry)) as other, other:
                    other.execute("UPDATE messages SET content_json=(SELECT content_json FROM agent_events WHERE id='shared') WHERE id='now'")
        return publish(db, path, sid, *args)

    monkeypatch.setattr(archive_mover, '_publish', interfere)
    assert _move(registry)['sessions_moved'] == 2
    assert _dependencies(registry)['payload_blobs'] == (before if later_ref else [])
    rehydrate_all(strict_rowids=True)
    assert _dependencies(registry)['payload_blobs'] == before


@pytest.mark.parametrize('damaged', [False, True])
def test_same_tool_result_reinterned_after_move_keeps_new_hot_record(registry, damaged):
    from storage.archive_maintenance import rehydrate_all
    from tests.test_payload_blobs import _sample_tool_result_payload
    _all_tables(registry)
    assert _move(registry)['sessions_moved'] == 1
    with closing(sqlite3.connect(registry)) as db, db:
        body = json.dumps(_sample_tool_result_payload())
        payload_blobs.compact_tool_result(db, body, created_at='2027-01-01')
        if damaged:
            db.execute("UPDATE payload_blobs SET data=x'00'")
    newer = _dependencies(registry)['payload_blobs']
    assert newer[0][-1] == '2027-01-01'
    if damaged:
        before = _snapshot(registry)
        with pytest.raises(ArchiveMaintenanceError) as caught:
            rehydrate_all()
        assert isinstance(caught.value.__cause__.__cause__, payload_blobs.PayloadBlobError)
        assert _snapshot(registry) == before and SID in archive.live_pointers(registry)
    else:
        assert rehydrate_all()['sessions_rehydrated'] == 1
    assert _dependencies(registry)['payload_blobs'] == newer


def test_damage_after_cold_commit_aborts_before_publish(registry, monkeypatch):
    from storage import archive_mover
    cold = archive.archive_path(registry)
    sync = archive_mover.backups._fsync_file

    def damage(path):
        sync(path)
        if path == cold:
            with closing(sqlite3.connect(cold)) as store, store:
                store.execute("UPDATE archived_chunks SET data=x'00'")

    monkeypatch.setattr(archive_mover.backups, '_fsync_file', damage)
    monkeypatch.setattr(archive_mover, '_publish', lambda *a: pytest.fail('publish before verified fresh read'))
    before = _snapshot(registry)
    with pytest.raises(ArchiveMaintenanceError, match='archive_unavailable'):
        _move(registry)
    assert before == _snapshot(registry) and not archive.live_pointers(registry)


def test_wrong_companion_cannot_acquire_new_pointers(registry):
    from tests.test_archive_reads import freeze
    cold = freeze(registry, 'active')
    with closing(sqlite3.connect(cold)) as db, db:
        db.execute('DELETE FROM archived_sessions')
    before = _snapshot(registry)
    with pytest.raises(ArchiveMaintenanceError):
        _move(registry)
    assert _snapshot(registry) == before and list(archive.live_pointers(registry)) == ['active']


@pytest.mark.skipif(os.name == 'nt', reason='Windows refuses replacing an open file')
def test_unavailable_space_or_open_transaction_never_replaces_the_registry(registry, monkeypatch):
    from storage.archive_maintenance import compact
    before = registry.stat().st_ino, _snapshot(registry)
    with closing(sqlite3.connect(registry)) as writer:
        writer.execute('BEGIN IMMEDIATE')
        with pytest.raises(ArchiveMaintenanceError):
            compact(copy_home=registry.parent.parent)
    monkeypatch.setattr(daily_backup, 'MIN_FREE_BYTES', 2**62)
    with pytest.raises(ArchiveMaintenanceError, match='insufficient_space'):
        compact(copy_home=registry.parent.parent)
    assert before == (registry.stat().st_ino, _snapshot(registry))
    assert not list(registry.parent.glob('*.compacting'))


@pytest.mark.skipif(os.name == 'nt', reason='Windows refuses replacing an open file')
def test_pre_swap_failure_has_no_hardlink_window_and_retry_converts_none(registry, monkeypatch):
    from storage.archive_maintenance import compact
    with closing(sqlite3.connect(registry)) as db:
        db.execute('PRAGMA auto_vacuum=NONE')
        db.execute('VACUUM')
        assert db.execute('PRAGMA auto_vacuum').fetchone() == (0,)
    before = _snapshot(registry)
    replace = os.replace
    observed = []

    def interrupt(source, target):
        if target == registry:
            observed.append(registry.stat().st_nlink)
            raise OSError('interrupted')
        replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'replace', interrupt)
        try:
            compact(copy_home=registry.parent.parent)
        except ArchiveMaintenanceError:
            assert observed == [1]
    assert registry.stat().st_nlink == 1 and _snapshot(registry) == before
    compact(copy_home=registry.parent.parent)
    with closing(sqlite3.connect(registry)) as db:
        assert db.execute('PRAGMA auto_vacuum').fetchone() == (2,)
    assert _snapshot(registry) == before


def test_unmarked_home_cannot_move_or_compact_and_startup_never_moves(registry):
    from storage.db import create_sqlite_engine
    (registry.parent.parent / '.archive-rehearsal').unlink()
    engine = create_sqlite_engine(registry)
    assert archive_startup.maintain(engine)
    engine.dispose()
    with pytest.raises(ArchiveMaintenanceError):
        _move(registry)
    from storage.archive_maintenance import compact
    with pytest.raises(ArchiveMaintenanceError):
        compact(copy_home=registry.parent.parent)
    assert not archive.archive_path(registry).exists() and not archive.live_pointers(registry)


@pytest.mark.skipif(os.name == 'nt', reason='Windows refuses replacing an open file')
def test_compaction_stale_idle_wal_handle_cannot_publish_into_new_database(registry):
    from storage.archive_maintenance import compact
    with closing(sqlite3.connect(registry)) as db:
        assert db.execute('PRAGMA journal_mode=WAL').fetchone() == ('wal',)
    with closing(sqlite3.connect(registry, timeout=0)) as stale:
        compact(copy_home=registry.parent.parent)
        with pytest.raises(sqlite3.OperationalError):
            stale.execute("UPDATE messages SET content_text='lost'")
            stale.commit()
    with closing(sqlite3.connect(registry)) as db:
        assert db.execute('PRAGMA quick_check').fetchall() == [('ok',)]
        assert not db.execute("SELECT 1 FROM messages WHERE content_text='lost'").fetchone()
