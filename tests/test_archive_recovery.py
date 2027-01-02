"""Synthetic recovery, mixed lists and late writers not covered by single-session reads."""
from contextlib import closing
import sqlite3
import subprocess
import sys

import pytest

from storage import archive_reads, archive_writes, message_todos, messages_service, session_archive
from storage.db import create_sqlite_engine
from tests.test_archive_reads import AT, SID, TEXT, freeze, history  # noqa: F401
from tests.test_read_only_query_recall import _message, _rows, _run, _session


def test_projection_rejects_writes_and_restores_writer(history):
    freeze(history)
    engine = create_sqlite_engine(history)
    with engine.begin() as conn:
        db = conn.connection.driver_connection
        db.execute('BEGIN IMMEDIATE')
        with archive_reads.projection(conn, [SID]):
            with pytest.raises(sqlite3.OperationalError, match='readonly'):
                db.execute("UPDATE agent_sessions SET title='lost'")
        assert db.execute('PRAGMA query_only').fetchone()[0] == 0
        db.execute("UPDATE agent_sessions SET title='kept'")
    engine.dispose()


def test_unrelated_read_during_cold_delete_sees_committed_state(history):
    cold = freeze(history)
    freeze(history, 'active')
    engine = create_sqlite_engine(history)
    with closing(sqlite3.connect(cold)) as writer:
        writer.execute('BEGIN IMMEDIATE')
        writer.execute("DELETE FROM archived_chunks WHERE session_id='active'")
        assert cold.with_name('archive.sqlite-journal').exists()
        with engine.connect() as conn:
            assert messages_service.get_message(conn, 'z', session_id=SID)['text'] == TEXT
        assert _rows(f"SELECT id FROM messages WHERE session_id='{SID}' ORDER BY id", history) == [{'id': 'a'}, {'id': 'z'}]
        writer.rollback()
    engine.dispose()


@pytest.mark.parametrize('first', ['service', 'query', 'collect', 'rehydrate'])
def test_killed_cold_writer_recovers_without_backup(history, first):
    cold = freeze(history)
    program = '''import os, sqlite3, sys
c = sqlite3.connect(sys.argv[1])
c.execute('PRAGMA cache_size=2')
c.execute('BEGIN IMMEDIATE')
c.execute('DELETE FROM archived_sessions')
c.execute('UPDATE archived_chunks SET data=zeroblob(1048576)')
os._exit(17)
'''
    assert subprocess.run([sys.executable, '-I', '-c', program, str(cold)], timeout=15).returncode == 17
    journal = cold.with_name('archive.sqlite-journal')
    assert journal.stat().st_size > 512
    engine = create_sqlite_engine(history)
    with engine.begin() as conn:
        if first == 'collect':
            with session_archive.pair_lock(history):
                archive_writes.collect(conn.connection.driver_connection)
        elif first == 'query':
            assert _rows("SELECT id FROM messages WHERE id='z'", history) == [{'id': 'z'}]
        elif first == 'rehydrate':
            archive_writes.rehydrate(conn, SID)
        else:
            assert messages_service.get_message(conn, 'a')['text'] == 'Other reply'
        assert not journal.exists()
        assert messages_service.get_message(conn, 'z')['text'] == TEXT
    engine.dispose()


def test_unknown_message_verifies_counts_without_decoding_and_does_not_delete_its_keep(history, monkeypatch):
    engine = create_sqlite_engine(history)
    with engine.begin() as conn:
        message_todos.change(conn, None, 'active', 'now', {'kept': True}, todo=False)
        conn.exec_driver_sql("DELETE FROM messages WHERE id='now'")
    cold = freeze(history)
    seen = []
    unpack = session_archive._unpack

    def decode(*args):
        seen.append(args[3])
        return unpack(*args)

    monkeypatch.setattr(session_archive, '_unpack', decode)
    with engine.connect() as conn:
        assert messages_service.get_message(conn, 'unknown') is None
        assert not seen
        cold.unlink()
        # Its own chat is not archived: the message was deleted, and that is as silent as it always was.
        assert message_todos.keeps(conn, None) == {'keeps': []}
        assert conn.exec_driver_sql("SELECT message_id FROM message_keeps").scalar() == 'now'
    engine.dispose()


def test_enqueue_restores_old_run_before_assigning_the_new_rowid(history):
    from storage.background_turn_runs import enqueue_run_in_connection

    with closing(sqlite3.connect(history)) as db, db:
        _run(db, 'first-run', SID, 'existing', 'active', AT)
    freeze(history, kinds=('messages', 'agent_runs'))
    engine = create_sqlite_engine(history)
    with engine.begin() as conn:
        enqueue_run_in_connection(conn, dict(id='next-run', session_id=SID, run_type='agent_run', status='queued',
                                            session_policy='existing', source_kind='agent', source_actor='active',
                                            metadata_json='{}', created_at=AT, updated_at=AT))
        assert conn.exec_driver_sql('SELECT id FROM agent_runs ORDER BY rowid').scalars().all() == ['first-run', 'next-run']
    engine.dispose()


def _answer(db, sid, mid, did):
    db.execute('''INSERT INTO session_turns(id,session_id,initial_delivery_id,state,backend,start_attempt_id,
        start_receipt_outcome,dispatch_text,dispatch_sha256,terminal_outcome,created_at,updated_at,started_at,terminal_at)
        VALUES(?,?,?,'terminal','claude',?,'accepted','work','sha','completed',?,?,?,?)''',
               ('turn-' + mid, sid, did, 'attempt-' + mid, AT, AT, AT, AT))
    db.execute('''INSERT INTO message_deliveries(id,session_id,message_id,priority,state,snapshot_sha256,
        dispatch_sha256,turn_id,turn_role,turn_position,submitted_at,updated_at,materialized_at,dedupe_key)
        VALUES(?,?,?,'p1','accepted','sha','sha',?,'initial',0,?,?,?,'avibe:retry')''', (did, sid, mid, 'turn-' + mid, AT, AT, AT))


def test_replay_preserves_both_receipts_after_retry_while_missing(history, caplog):
    with closing(sqlite3.connect(history)) as db, db:
        db.execute("UPDATE messages SET native_message_id='retry' WHERE id='z'")
        _answer(db, SID, 'z', 'old-delivery')
    cold = freeze(history, kinds=('messages', 'session_turns', 'message_deliveries'))
    parked = cold.rename(cold.with_suffix('.away'))
    with closing(sqlite3.connect(history)) as db, db:
        db.execute("UPDATE messages SET native_message_id='retry' WHERE id='now'")
        _answer(db, 'active', 'now', 'new-delivery')
    parked.rename(cold)
    engine = create_sqlite_engine(history)
    with engine.begin() as conn:
        archive_writes.rehydrate(conn, SID)
        assert conn.exec_driver_sql('SELECT id,native_message_id,content_text,created_at FROM messages ORDER BY rowid').all() == [
            ('now', 'retry', 'Hot words', '2027-01-01T00:00:00+00:00'), ('z', None, TEXT, AT),
            ('a', None, 'Other reply', '2026-02-04T10:00:00+00:00')]
        assert conn.exec_driver_sql('SELECT id,dedupe_key FROM message_deliveries ORDER BY rowid').all() == [
            ('new-delivery', 'avibe:retry'), ('old-delivery', None)]
    assert all(name in caplog.text for name in ('new-delivery', 'old-delivery', 'now', 'z'))
    engine.dispose()


def test_answered_todo_never_reopens_and_old_answer_skips_message_frames(history, monkeypatch):
    with closing(sqlite3.connect(history)) as db, db:
        _answer(db, SID, 'z', 'answer')
        db.execute('''INSERT INTO message_todos(message_id,n,session_id,put_by,put_at,answered_delivery_id)
                      VALUES('a',0,?,'owner',?,'answer')''', (SID, AT))
    engine = create_sqlite_engine(history)
    with engine.connect() as conn:
        before = message_todos.open_in(conn, [SID])
        assert before[0]['state'] == 'answered' and not message_todos.listed(conn, None)['todos']
    freeze(history, kinds=('messages', 'session_turns', 'message_deliveries'))
    seen = []
    unpack = session_archive._unpack

    def decode(*args):
        seen.append(args[5])
        return unpack(*args)

    monkeypatch.setattr(session_archive, '_unpack', decode)
    with engine.connect() as conn:
        assert message_todos.open_in(conn, [SID]) == before
        seen.clear()
        assert not message_todos.listed(conn, None)['todos']
        assert seen == ['message_deliveries']
    engine.dispose()


def _mixed(history):
    cold_ids = [SID, 'second', 'third']
    engine = create_sqlite_engine(history)
    with closing(sqlite3.connect(history)) as db, db:
        for n, sid in enumerate([*cold_ids, 'active', 'other']):
            at = f'2026-0{n+3}-01T00:00:00+00:00'
            if sid not in (SID, 'active'):
                _session(db, sid, sid, at)
            _message(db, 'reply-' + sid, sid, 'agent', 'result', 'shared ' + sid, at)
    with engine.begin() as conn:
        for sid in [*cold_ids, 'active', 'other']:
            message_todos.change(conn, None, sid, 'reply-' + sid, {'kept': True}, todo=False)
            message_todos.put(conn, sid, 'reply-' + sid, 0, by='owner')
    for sid in cold_ids:
        freeze(history, sid)
    return engine, cold_ids


def test_three_missing_and_two_hot_open_all_lists_and_hot_chat_still_accepts_input(history):
    from storage import workbench_sessions_service

    engine, ids = _mixed(history)
    history.with_name('archive.sqlite').unlink()
    expected = dict(code='archive_unavailable', affected_session_ids=sorted(ids), recovery_action='restore_matching_archive')
    with engine.begin() as conn:
        for data, field in [(messages_service.list_inbox_sessions(conn), 'sessions'),
                            (message_todos.listed(conn, None), 'todos'), (message_todos.keeps(conn, None), 'keeps'),
                            (messages_service.search_messages(conn, query='shared'), 'sessions')]:
            assert data['archive_unavailable'] == expected
            rows = {r['session_id']: r for r in data[field]}
            assert set(rows) == {*ids, 'active', 'other'}
            assert all(rows[sid]['archive_unavailable'] and rows[sid]['title'] for sid in ids)
            assert not any(rows[sid].get('archive_unavailable') for sid in ('active', 'other'))
        page = workbench_sessions_service.list_sessions_page(conn)
        assert page.archive_unavailable == expected and len(page.items) == 5
        assert {row['id'] for row in page.items if row.get('archive_unavailable')} == set(ids)
        assert messages_service.append(conn, session_id='active', scope_id=None, platform='avibe', author='user', text='New')['id']
    engine.dispose()


def test_inbox_ranks_before_loading_archived_sessions_and_isolates_one_bad_frame(history, monkeypatch):
    engine, ids = _mixed(history)
    seen = []
    unpack = session_archive._unpack

    def decode(*args):
        seen.append(args[3])
        return unpack(*args)

    monkeypatch.setattr(session_archive, '_unpack', decode)
    with engine.connect() as conn:
        first = messages_service.list_inbox_sessions(conn, limit=1)
        assert first['sessions'][0]['session_id'] == 'active' and first['next_cursor']
        assert not seen
        with closing(sqlite3.connect(history.with_name('archive.sqlite'))) as db, db:
            db.execute("UPDATE archived_chunks SET data=X'00' WHERE session_id='second'")
        page = messages_service.list_inbox_sessions(conn, before=first['next_cursor'])
        assert page['archive_unavailable']['affected_session_ids'] == ['second']
        assert {r['session_id'] for r in page['sessions']} == {*ids, 'other'}
        assert {r['session_id'] for r in page['sessions'] if r.get('archive_unavailable')} == {'second'}
    engine.dispose()


@pytest.mark.parametrize('witness', [True, False])
@pytest.mark.parametrize('elsewhere', [True, False])
def test_a_saved_message_of_a_deleted_chat_is_not_shown(history, witness, elsewhere):
    if elsewhere:
        freeze(history)  # Another chat is archived.
    engine = create_sqlite_engine(history)
    with engine.begin() as conn:
        message_todos.change(conn, None, 'active', 'now', {'kept': True}, todo=False)
        assert [k['message_id'] for k in message_todos.keeps(conn, None)['keeps']] == ['now']
        conn.exec_driver_sql("DELETE FROM messages WHERE session_id='active'")
        conn.exec_driver_sql("DELETE FROM agent_sessions WHERE id='active'")
        if not witness:  # Kept before this version.
            conn.exec_driver_sql("DELETE FROM state_meta WHERE key='archive.keep:now'")
        assert message_todos.keeps(conn, None) == {'keeps': []}
    engine.dispose()
