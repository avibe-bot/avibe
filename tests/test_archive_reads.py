"""Real service entry points against a synthetic v1 image. No production mover."""
import base64
from contextlib import closing
from pathlib import Path
from hashlib import sha256
import json
import sqlite3
import zlib

import pytest

from storage import message_quotes, message_todos, messages_service, session_archive
from storage.db import create_sqlite_engine
from storage.read_only_query import ReadOnlyQueryError
from tests.test_read_only_query_recall import _message, _rows, _session
from tests.test_context_return import _turn, transcript  # noqa: F401
from tests.test_restore_points import _input, _save, engine, session  # noqa: F401


SID = 'ses_archive_1'
TEXT = 'Café 工具 needle'
AT = '2026-01-03T10:00:00+00:00'


def freeze(path, sid=SID, kinds=('messages',)):
    """Independently encode rows in insertion order. One row per chunk to test pruning."""
    cold = path.with_name('archive.sqlite')
    manifest = []
    existing = cold.exists()
    generation = 'next-' + sid if existing else 'first'
    with closing(sqlite3.connect(path)) as db, closing(sqlite3.connect(cold)) as store, db:
        if not existing:
            store.executescript(session_archive.SCHEMA)
        with store:
            for kind in sorted(kinds):
                owner = 'author_session_id' if kind == 'message_revisions' else 'session_id'
                cursor = db.execute(f'SELECT rowid,* FROM {kind} WHERE {owner}=? ORDER BY rowid ASC', (sid,))
                names = [info[0] for info in cursor.description][1:]
                for idx, (rowid, *cells) in enumerate(cursor):
                    values = dict(zip(names, cells))
                    doc = dict(v=1, sid=sid, generation=generation, kind=kind, idx=idx, rowids=[rowid], columns=names,
                               rows=[cells], refs={})
                    if kind == 'agent_events' and (ref := json.loads(values['content_json']).get('content_blob_ref')):
                        codec, size, data, at = db.execute('SELECT codec,raw_bytes,data,created_at FROM payload_blobs WHERE sha256=?', (ref,)).fetchone()
                        doc['refs']['payload_blobs'] = {ref: [codec, size, {'base64': base64.b64encode(data).decode()}, at]}
                    raw = json.dumps(doc, ensure_ascii=False).encode()
                    stamp = values.get('created_at') or values.get('submitted_at') or values.get('at')
                    times = [stamp, values.get('delivered_at') or stamp]
                    meta = [kind, idx, min(times), max(times), 1, len(raw), 'zlib', sha256(raw).hexdigest()]
                    manifest.append(meta)
                    store.execute('INSERT INTO archived_chunks VALUES (?,?,?,?,?,?,?,?,?,?)', (sid, *meta, zlib.compress(raw)))
                    if kind == 'messages':
                        store.execute('INSERT INTO archived_message_loc VALUES (?,?,?)', (values['id'], sid, idx))
                        if values['native_message_id'] is not None:
                            key = json.dumps([values['platform'], values['scope_id'], values['native_message_id']], separators=(',', ':'))
                            store.execute("INSERT INTO archived_key_loc VALUES ('msg_native',?,?,?,?)", (key, sid, kind, idx))
                    if kind == 'message_deliveries':
                        store.execute("INSERT INTO archived_key_loc VALUES ('delivery_id',?,?,?,?)", (values['id'], sid, kind, idx))
                    if kind == 'message_deliveries' and values['dedupe_key'] is not None:
                        store.execute("INSERT INTO archived_key_loc VALUES ('delivery_dedupe',?,?,?,?)",
                                      (values['dedupe_key'], sid, kind, idx))
            bundle = sha256(json.dumps([1, sid, generation, manifest], separators=(',', ':')).encode()).hexdigest()
            store.execute('INSERT INTO archived_sessions VALUES (?,?,?,1,?)', (sid, generation, AT, bundle))
        words = db.execute('SELECT id,content_text FROM messages WHERE session_id=? AND content_text!=\'\'', (sid,)).fetchall()
        for kind in kinds:
            owner = 'author_session_id' if kind == 'message_revisions' else 'session_id'
            db.execute(f'DELETE FROM {kind} WHERE {owner}=?', (sid,))
        db.executemany('INSERT OR REPLACE INTO message_search_words(message_id,text) VALUES(?,?)', words)
        db.execute('INSERT OR REPLACE INTO message_search_words_state(id,ready) VALUES(1,1)')
        db.execute('INSERT INTO state_meta VALUES(?,?,?)', ('archive.live:' + sid,
                   json.dumps(dict(generation=generation, bundle_sha256=bundle)), AT))
    assert session_archive.verify_pair(path, cold, deep=True)
    return cold


@pytest.fixture
def history(tmp_path, sqlite_db_factory):
    path = sqlite_db_factory(tmp_path / 'vibe.sqlite')
    with closing(sqlite3.connect(path)) as db, db:
        _session(db, SID, 'Cold', AT)
        _session(db, 'active', 'Hot', AT)
        _message(db, 'z', SID, 'user', 'user', TEXT, AT)
        _message(db, 'a', SID, 'agent', 'result', 'Other reply', '2026-02-04T10:00:00+00:00')
        _message(db, 'now', 'active', 'user', 'user', 'Hot words', '2027-01-01T00:00:00+00:00')
    return path


def test_kept_message_opens_after_its_session_leaves_hot_storage(history):
    engine = create_sqlite_engine(history)
    with engine.begin() as conn:
        message_todos.change(conn, None, SID, 'z', {'kept': True}, todo=False)
        before = message_todos.keeps(conn, None)
        assert before['keeps'][0]['line'] == TEXT
    freeze(history)
    with engine.connect() as conn:
        assert message_todos.keeps(conn, None) == before
        page = messages_service.list_session_messages(conn, session_id=SID, around_id='z')
        assert [m['id'] for m in page['messages']] == ['z', 'a']
        assert conn.exec_driver_sql('SELECT id FROM messages WHERE session_id=?', (SID,)).first() is None
    engine.dispose()


def test_quoted_words_resolve_after_both_messages_go_cold(history):
    engine = create_sqlite_engine(history)
    with engine.begin() as conn:
        quote = message_quotes.capture(conn, SID, {'message_id': 'z'})
        assert quote
        conn.exec_driver_sql('UPDATE messages SET content_json=? WHERE id=?', (json.dumps({message_quotes.KEY: quote}), 'a'))
    freeze(history)
    with engine.connect() as conn:
        assert message_quotes.shown(message_quotes.source(conn, SID, 'z')) == TEXT
        assert messages_service.get_message(conn, 'a')['quote']['text'] == TEXT
    engine.dispose()


@pytest.mark.parametrize(('table', 'key', 'words', 'stamp'), [('messages', 'id', 'content_text', 'created_at'),
                                                             ('transcript', 'message_id', 'text', 'at')])
def test_query_prunes_by_verified_range_and_hot_words(history, monkeypatch, table, key, words, stamp):
    freeze(history)
    decoded = []
    unpack = session_archive._unpack

    def track(*args):
        decoded.append(args[6])
        return unpack(*args)

    monkeypatch.setattr(session_archive, '_unpack', track)
    select = f'SELECT {key} AS mid FROM {table} WHERE '
    assert _rows(select + f"{words} LIKE '%needle%'", history) == [{'mid': 'z'}]
    assert decoded == [0]
    decoded.clear()
    assert _rows(select + f"{stamp} >= '2026-12-01' ORDER BY {stamp}", history) == [{'mid': 'now'}]
    assert not decoded
    assert _rows(select + f"{stamp} >= '2026-02-01' AND {stamp} < '2026-03-01'", history) == [{'mid': 'a'}]
    assert decoded == [1]
    assert {r['mid'] for r in _rows(select + f"{words} LIKE '%needle%' OR {key}='a'", history)} == {'z', 'a'}
    assert {r['mid'] for r in _rows(f'SELECT {key} AS mid FROM {table} UNION ALL ' + select + f"{words} LIKE '%absent%'", history)} == {'now', 'z', 'a'}
    assert _rows(select + f"{words} LIKE '%Hot words%'", history) == [{'mid': 'now'}]


def test_recent_keyword_search_keeps_sessions_only_in_the_archive(history):
    with closing(sqlite3.connect(history)) as db, db:
        db.execute("UPDATE messages SET created_at = strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE id='z'")
    freeze(history)
    sql = "SELECT message_id FROM transcript WHERE at >= datetime('now','-1 hour') AND text LIKE '%needle%' ORDER BY at"
    assert 'SCAN w' in [r['detail'] for r in _rows('EXPLAIN QUERY PLAN ' + sql, history)]
    assert _rows(sql, history) == [{'message_id': 'z'}]


def test_raw_archive_and_recall_helpers_are_not_query_sources(history):
    freeze(history)
    assert _rows(f"SELECT id FROM messages WHERE session_id='{SID}' ORDER BY id", history) == [{'id': 'a'}, {'id': 'z'}]
    for source in ('archive.archived_chunks', 'archived_sessions', 'archived_message_loc', 'archived_key_loc', 'state_meta',
                   'message_search_words', 'temp.sqlite_master'):
        with pytest.raises(ReadOnlyQueryError):
            _rows(f'SELECT * FROM {source}', history)
    with pytest.raises(ReadOnlyQueryError):
        _rows("SELECT visible_context('active','now',1)", history)


@pytest.mark.parametrize('damage', ['missing', 'corrupt', 'mismatch'])
def test_bad_archive_is_local_to_cold_reads_and_never_reinitialized(history, damage):
    cold = freeze(history)
    if damage == 'missing':
        cold.unlink()
    elif damage == 'corrupt':
        cold.write_bytes(b'bad')
    else:
        with closing(sqlite3.connect(cold)) as db, db:
            db.execute("UPDATE archived_sessions SET generation='wrong'")
    before = cold.read_bytes() if cold.exists() else None
    engine = create_sqlite_engine(history)
    with engine.connect() as conn:
        assert messages_service.list_session_messages(conn, session_id='active')['messages'][0]['id'] == 'now'
        with pytest.raises(session_archive.ArchiveUnavailable) as failure:
            messages_service.list_session_messages(conn, session_id=SID)
        assert failure.value.code == 'archive_unavailable' and failure.value.session_id == SID
        assert failure.value.recovery_action == 'restore_matching_archive'
        assert conn.exec_driver_sql("SELECT 1 FROM state_meta WHERE key='archive.live:'||?", (SID,)).first()
    engine.dispose()
    assert _rows("SELECT id FROM messages WHERE session_id='active'", history) == [{'id': 'now'}]
    with pytest.raises(ReadOnlyQueryError) as failure:
        _rows(f"SELECT id FROM messages WHERE session_id='{SID}'", history)
    assert failure.value.code == 'archive_unavailable' and failure.value.session_id == SID
    assert (cold.read_bytes() if cold.exists() else None) == before


def test_rehydration_is_one_writer_transaction_and_preserves_original_order(history):
    engine = create_sqlite_engine(history)
    with engine.connect() as conn:
        before = conn.exec_driver_sql('SELECT * FROM messages WHERE session_id=? ORDER BY rowid', (SID,)).all()
    cold = freeze(history)
    for commit in (False, True):
        with engine.begin() as conn:
            new = messages_service.append(conn, session_id=SID, scope_id=None, platform='avibe', author='user', text='Next')
            rows = conn.exec_driver_sql('SELECT * FROM messages WHERE session_id=? ORDER BY rowid', (SID,)).all()
            assert rows[:-1] == before and rows[-1].id == new['id']
            assert conn.exec_driver_sql("SELECT key FROM state_meta WHERE key GLOB 'archive.*'").scalars().all() == ['archive.gc:first']
            with closing(sqlite3.connect(cold)) as db:
                assert db.execute('SELECT generation FROM archived_sessions').fetchone() == ('first',)
            if not commit:
                conn.rollback()
        if not commit:
            assert session_archive.verify_pair(history, cold, deep=True)
            with engine.connect() as conn:
                assert not conn.exec_driver_sql('SELECT 1 FROM messages WHERE session_id=?', (SID,)).first()
    with closing(sqlite3.connect(cold)) as db:
        for table in ('archived_sessions', 'archived_chunks', 'archived_message_loc', 'archived_key_loc'):
            assert not db.execute(f'SELECT 1 FROM {table}').fetchone()
    engine.dispose()


@pytest.mark.parametrize('reader', ['service', 'query'])
def test_reader_pinned_before_restore_keeps_its_generation_until_release(history, monkeypatch, reader):
    from storage import archive_query, archive_writes

    cold = freeze(history)
    engine = create_sqlite_engine(history)

    def restore():
        with engine.begin() as writer:
            messages_service.append(writer, session_id=SID, scope_id=None, platform='avibe', author='user', text='New')

    if reader == 'service':
        with engine.connect() as conn:
            conn.exec_driver_sql('BEGIN')
            assert session_archive.pointers(conn.connection.driver_connection, [SID])
            restore()
            assert [m['id'] for m in messages_service.list_session_messages(conn, session_id=SID)['messages']] == ['z', 'a']
    else:
        prepare = archive_query.prepare

        def interleave(db, sql):
            plan = prepare(db, sql)
            restore()
            return plan

        monkeypatch.setattr(archive_query, 'prepare', interleave)
        assert _rows(f"SELECT id FROM messages WHERE session_id='{SID}' ORDER BY id", history) == [{'id': 'a'}, {'id': 'z'}]
    with engine.connect() as conn, session_archive.pair_lock(history):
        db = conn.connection.driver_connection
        assert db.execute("SELECT 1 FROM state_meta WHERE key='archive.gc:first'").fetchone()
        archive_writes.collect(db)
        assert not db.execute("SELECT 1 FROM state_meta WHERE key='archive.gc:first'").fetchone()
    with closing(sqlite3.connect(cold)) as db:
        assert not db.execute('SELECT 1 FROM archived_sessions').fetchone()
    engine.dispose()


def test_excluded_inbox_owners_cannot_break_or_identify_themselves_to_reader(history):
    with closing(sqlite3.connect(history)) as db, db:
        _message(db, 'reply', 'active', 'agent', 'result', 'Current', AT)
    freeze(history).unlink()
    engine = create_sqlite_engine(history)
    with engine.connect() as conn:
        for restrictions, expected in [({'hidden_session_ids': [SID]}, ['active']), ({'scope_ids': []}, []),
                                       ({'category': 'bot'}, []), ({'only_session': SID, 'hidden_session_ids': [SID]}, []),
                                       ({'only_session': 'active'}, ['active'])]:
            data = messages_service.list_inbox_sessions(conn, **restrictions)
            assert [s['session_id'] for s in data['sessions']] == expected
        assert messages_service.list_inbox_sessions(conn)['archive_unavailable']['affected_session_ids'] == [SID]
        with pytest.raises(session_archive.ArchiveUnavailable) as exc:
            messages_service.get_inbox_session(conn, SID)
        assert exc.value.affected_session_ids == [SID]
    engine.dispose()


def test_nested_projection_covers_kinds_and_partial_frames_only_in_its_scope(history):
    from storage import archive_reads

    with closing(sqlite3.connect(history)) as db, db:
        db.execute('''INSERT INTO message_revisions(message_id,revision,author_session_id,author_agent_id,at,display_json)
            VALUES('a',1,?,'agent',?,'{}')''', (SID, AT))
    freeze(history, kinds=('messages', 'message_revisions'))
    engine = create_sqlite_engine(history, read_only=True)
    with engine.connect() as conn, archive_reads.projection(conn, [SID], kinds={'messages'}, pattern='%needle%'):
        def counts():
            return conn.exec_driver_sql('SELECT (SELECT COUNT(*) FROM messages WHERE session_id=?), '
                                        '(SELECT COUNT(*) FROM message_revisions)', (SID,)).one()

        assert counts() == (1, 0)
        with archive_reads.projection(conn, [SID], kinds={'messages', 'message_revisions'}):
            assert counts() == (2, 1)
        assert counts() == (1, 0)
    engine.dispose()


def test_native_lookup_decodes_only_the_proven_frame(history, monkeypatch):
    from storage import message_deliveries

    with closing(sqlite3.connect(history)) as db, db:
        db.execute('UPDATE messages SET native_message_id=id')
    cold = freeze(history)
    with closing(sqlite3.connect(cold)) as db:
        plan = db.execute('EXPLAIN QUERY PLAN SELECT session_id,kind,chunk_idx FROM archived_key_loc '
                          'WHERE namespace=? AND key=?', ('msg_native', 'new')).fetchone()[3]
        assert 'SEARCH archived_key_loc USING PRIMARY KEY (namespace=? AND key=?)' in plan
    decoded = []
    unpack = session_archive._unpack

    def track(*args):
        decoded.append((args[5], args[6]))
        return unpack(*args)

    monkeypatch.setattr(session_archive, '_unpack', track)
    engine = create_sqlite_engine(history)
    with engine.begin() as conn:
        def seen(mid):
            return messages_service.native_message_exists(conn, platform='avibe', scope_id=None, native_message_id=mid)

        assert seen('now') and not seen('new')
        assert not message_deliveries.get_delivery_by_native_identity(conn, platform='avibe', scope_id=None, native_message_id='new')
        assert not decoded
        assert seen('a') and decoded == [('messages', 1)]
        with closing(sqlite3.connect(cold)) as db, db:
            db.execute('UPDATE archived_chunks SET data=zeroblob(12) WHERE chunk_idx=0')
        assert seen('a') and not seen('new')
        with pytest.raises(session_archive.ArchiveUnavailable):
            seen('z')
        cold.unlink()
        assert seen('now') and not seen('new')
        assert not message_deliveries.get_delivery_by_native_identity(conn, platform='avibe', scope_id=None,
                                                                    native_message_id='new', session_id='active', normalize_legacy=True)
        with pytest.raises(session_archive.ArchiveUnavailable):
            message_deliveries.get_delivery_by_native_identity(conn, platform='avibe', scope_id=None,
                                                              native_message_id='new', session_id=SID, normalize_legacy=True)
        assert not cold.exists()
    engine.dispose()


@pytest.mark.parametrize('change', ["DELETE FROM archived_key_loc", "UPDATE archived_key_loc SET chunk_idx=1",
                                    "UPDATE archived_key_loc SET key='stale'"])
def test_native_locator_must_match_frames_before_restore_or_replay(history, change):
    with closing(sqlite3.connect(history)) as db, db:
        db.execute("UPDATE messages SET native_message_id='event' WHERE id='z'")
    cold = freeze(history)
    with closing(sqlite3.connect(cold)) as db, db:
        db.execute(change)
    with pytest.raises(session_archive.ArchiveUnavailable):
        session_archive.verify_pair(history, cold, deep=True)
    engine = create_sqlite_engine(history)
    with engine.begin() as conn:
        with pytest.raises(session_archive.ArchiveUnavailable):
            messages_service.append(conn, session_id=SID, scope_id=None, platform='avibe', author='user', text='new')
        assert session_archive.pointers(conn.connection.driver_connection, [SID])
    engine.dispose()


def test_fork_resolves_anchor_only_after_rehydration(tmp_path):
    from core.services.session_fork import reserve_forked_session
    from tests.test_session_fork import _seed_source_session

    path = tmp_path / 'vibe.sqlite'
    sid = _seed_source_session(path, tmp_path)
    with closing(sqlite3.connect(path)) as db, db:
        _message(db, 'z', sid, 'user', 'user', TEXT, AT)
        _message(db, 'a', sid, 'agent', 'result', 'Ended', '2026-02-01T00:00:00+00:00')
    freeze(path, sid)
    result = reserve_forked_session(source_session_id=sid, db_path=path)
    assert result.fork.source_message_id == 'a'
    with closing(sqlite3.connect(path)) as db:
        assert db.execute('SELECT id FROM messages WHERE session_id=? ORDER BY rowid', (sid,)).fetchall() == [('z',), ('a',)]
        assert not db.execute("SELECT 1 FROM state_meta WHERE key GLOB 'archive.live:*'").fetchone()


def test_archive_failure_reaches_http_as_a_recoverable_code(history):
    from vibe import ui_server
    from vibe.ui_compat import CompatApp

    freeze(history).unlink()
    app = CompatApp()
    app.errorhandler(Exception)(ui_server.handle_exception)
    engine = create_sqlite_engine(history)

    @app.route('/api/history')
    def read():
        with engine.connect() as conn:
            return messages_service.list_session_messages(conn, session_id=SID)

    response = app.test_client().get('/api/history')
    assert response.status_code == 503
    body = response.json()
    assert body['code'] == body['error']['code'] == 'archive_unavailable'
    assert body['session_id'] == SID and body['affected_session_ids'] == [SID]
    assert body['recovery_action'] == 'restore_matching_archive'
    engine.dispose()


@pytest.mark.parametrize('damage', ['missing', 'orphan'])
def test_missing_locator_does_not_hide_a_live_message(history, damage):
    cold = freeze(history)
    with closing(sqlite3.connect(cold)) as db, db:
        if damage == 'missing':
            db.execute("DELETE FROM archived_message_loc WHERE message_id='z'")
        else:
            db.execute("UPDATE archived_message_loc SET session_id='orphan' WHERE message_id='z'")
    engine = create_sqlite_engine(history)
    with engine.connect() as conn:
        assert messages_service.get_message(conn, 'now')['text'] == 'Hot words'
        with pytest.raises(session_archive.ArchiveUnavailable) as error:
            messages_service.get_message(conn, 'z')
        assert error.value.session_id == SID
        data = messages_service.search_messages(conn, query='needle')
        assert data['archive_unavailable']['affected_session_ids'] == [SID]
        assert data['sessions'][0]['archive_unavailable'] and not data['total']
    engine.dispose()


def test_saved_draft_keeps_the_selected_words_of_a_cold_revision(history):
    from storage.message_deliveries import get_draft_state

    engine = create_sqlite_engine(history)
    with engine.begin() as conn:
        conn.exec_driver_sql('UPDATE agent_sessions SET composer_draft_updated_at=? WHERE id=?', (AT, SID))
        conn.exec_driver_sql("UPDATE messages SET content_json=? WHERE id='a'", (json.dumps({'revision': 1}),))
        message_quotes.save_draft(conn, SID, AT, {'message_id': 'a', 'text': 'reply'}, None)
        quote = message_quotes.capture(conn, SID, {'message_id': 'a', 'text': 'reply'})
        conn.exec_driver_sql("UPDATE messages SET native_message_id='ref',content_json=? WHERE id='z'",
                             (json.dumps({message_quotes.KEY: quote}),))
        conn.exec_driver_sql('''INSERT INTO message_revisions(message_id,revision,author_session_id,author_agent_id,at,display_json)
            VALUES('a',1,?,'agent',?,?)''', (SID, AT, json.dumps({'text': 'Other reply', 'revision': 1})))
        conn.exec_driver_sql("UPDATE messages SET content_text='New words',content_json=? WHERE id='a'", (json.dumps({'revision': 2}),))
        expected = get_draft_state(conn, SID)
        assert expected['quote']['selection'] == 'reply'
    freeze(history, kinds=('messages', 'message_revisions'))
    with engine.connect() as conn:
        assert get_draft_state(conn, SID) == expected
        native = messages_service.get_native_message(conn, platform='avibe', scope_id=None, native_message_id='ref')
        assert native['quote']['text'] == 'reply' and native['quote']['picked']
        assert not conn.exec_driver_sql('SELECT 1 FROM message_revisions').first()
    engine.dispose()


async def test_p0_restores_and_collects_outside_the_controller_loop(history, monkeypatch):
    import threading
    from core.session_turns import DeliveryRequest, SessionTurnManager
    from storage import archive_writes
    from tests.test_session_delivery_fsm import _context, _Controller

    freeze(history)
    engine = create_sqlite_engine(history)
    manager = SessionTurnManager(_Controller(), build_context=_context)
    manager._engine = engine
    threads = []
    unpack, collect = session_archive._unpack, archive_writes.collect

    def decode(*args):
        threads.append(threading.get_ident())
        return unpack(*args)

    def purge(db):
        threads.append(threading.get_ident())
        return collect(db)

    monkeypatch.setattr(session_archive, '_unpack', decode)
    monkeypatch.setattr(archive_writes, 'collect', purge)
    result = await manager._admit_p0(DeliveryRequest(session_id=SID, priority='p0'), 'claude', _context(SID))
    assert result.state == 'settled'
    assert len(threads) == 3 and threading.get_ident() not in threads
    with engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT id FROM messages WHERE session_id=? ORDER BY rowid', (SID,)).scalars().all() == ['z', 'a']
    engine.dispose()


def test_hot_wins_and_stale_generations_have_no_authority(history):
    freeze(history)
    with closing(sqlite3.connect(history)) as db, db:
        _message(db, 'z', SID, 'user', 'user', 'New text', AT)
    assert _rows("SELECT content_text FROM messages WHERE id='z'", history) == [{'content_text': 'New text'}]
    engine = create_sqlite_engine(history)
    with engine.begin() as conn:
        assert messages_service.get_message(conn, 'z')['text'] == 'New text'
        assert len(messages_service.list_session_messages(conn, session_id=SID)['messages']) == 2
        conn.exec_driver_sql("DELETE FROM state_meta WHERE key GLOB 'archive.live:*'")
        assert messages_service.get_message(conn, 'a') is None
    assert _rows('SELECT id FROM messages ORDER BY id', history) == [{'id': 'now'}, {'id': 'z'}]
    engine.dispose()


def test_bad_last_frame_is_atomic_even_if_outer_writer_catches(history):
    cold = freeze(history)
    with closing(sqlite3.connect(cold)) as db, db:
        db.execute('UPDATE archived_chunks SET data=zeroblob(12) WHERE chunk_idx=1')
    engine = create_sqlite_engine(history)
    with engine.begin() as conn:
        with pytest.raises(session_archive.ArchiveUnavailable) as error:
            messages_service.append(conn, session_id=SID, scope_id=None, platform='avibe', author='user', text='Next')
        assert error.value.affected_session_ids == [SID]
        messages_service.append(conn, session_id='active', scope_id=None, platform='avibe', author='user', text='Still hot')
    with engine.connect() as conn:
        assert not conn.exec_driver_sql('SELECT 1 FROM messages WHERE session_id=?', (SID,)).first()
        assert conn.exec_driver_sql("SELECT key FROM state_meta WHERE key GLOB 'archive.*'").scalars().all() == ['archive.live:' + SID]
    engine.dispose()


def test_search_inbox_and_event_reads_on_pooled_read_only_connection(history):
    from storage import agent_activity_service, agent_events_service

    engine = create_sqlite_engine(history)
    with engine.begin() as conn:
        agent_events_service.append(conn, session_id=SID, scope_id=None, platform='avibe', event_type='tool_call',
                                    text='tool', content={'id': 'call'}, created_at=AT)
        expected = agent_events_service.list_session_events(conn, session_id=SID)
        activity = agent_activity_service.list_turn_groups(conn, session_id=SID)
        inbox = messages_service.get_inbox_session(conn, SID)
        hits = messages_service.search_messages(conn, query='needle')
        assert hits['total'] == 1 and inbox and expected
    engine.dispose()
    freeze(history, kinds=('messages', 'agent_events'))
    engine = create_sqlite_engine(history, read_only=True)
    with engine.connect() as conn:
        assert messages_service.search_messages(conn, query='needle') == hits
        assert messages_service.get_inbox_session(conn, SID) == inbox
        assert agent_events_service.list_session_events(conn, session_id=SID) == expected
        assert agent_activity_service.list_turn_groups(conn, session_id=SID) == activity
        assert conn.exec_driver_sql('PRAGMA query_only').scalar() == 1
        assert not conn.exec_driver_sql('SELECT name FROM temp.sqlite_schema').all()
        assert conn.exec_driver_sql('SELECT id FROM messages').scalars().all() == ['now']
    assert _rows('SELECT event_type FROM agent_events', history) == [{'event_type': 'tool_call'}]
    engine.dispose()


def test_turn_and_delivery_order_and_native_dedupe(history):
    from storage import message_deliveries as deliveries

    with closing(sqlite3.connect(history)) as db, db:
        for mid in ('z', 'a'):
            db.execute('''INSERT INTO session_turns(id,session_id,initial_delivery_id,state,backend,start_attempt_id,
                start_receipt_outcome,dispatch_text,dispatch_sha256,terminal_outcome,created_at,updated_at,started_at,terminal_at)
                VALUES(?,?,?,'terminal','claude',?,'accepted','work','sha','completed',?,?,?,?)''',
                       ('turn-' + mid, SID, 'dlv-' + mid, 'atm-' + mid, AT, AT, AT, AT))
            db.execute('''INSERT INTO message_deliveries(id,session_id,message_id,priority,state,snapshot_sha256,
                dispatch_sha256,turn_id,turn_role,turn_position,submitted_at,updated_at,materialized_at,dedupe_key)
                VALUES(?,?,?,'p1','accepted','sha','sha',?,'initial',0,?,?,?,?)''',
                       ('dlv-' + mid, SID, mid, 'turn-' + mid, AT, AT, AT, deliveries.native_dedupe_key('slack', mid)))
    kinds = ('messages', 'session_turns', 'message_deliveries')
    with closing(sqlite3.connect(history)) as db:
        before = {kind: db.execute(f'SELECT * FROM {kind} ORDER BY rowid ASC').fetchall() for kind in kinds[1:]}
    cold = freeze(history, kinds=kinds)
    assert len(_rows('SELECT * FROM turns', history)) == 2
    engine = create_sqlite_engine(history)
    with engine.begin() as conn:
        item = deliveries.get_delivery_by_native_identity(conn, platform='slack', native_message_id='a', scope_id=None, session_id=SID)
        assert item['id'] == 'dlv-a'
        assert not conn.exec_driver_sql('SELECT 1 FROM session_turns').first()
        messages_service.append(conn, session_id=SID, scope_id=None, platform='avibe', author='user', text='Go on')
        for kind, rows in before.items():
            assert conn.exec_driver_sql(f'SELECT * FROM {kind} ORDER BY rowid ASC').all() == rows
        assert not conn.exec_driver_sql('PRAGMA foreign_key_check').all()
    with closing(sqlite3.connect(cold)) as db:
        assert not db.execute('SELECT 1 FROM archived_key_loc').fetchone()
    engine.dispose()


async def test_tool_blob_and_return_mask_cross_the_same_boundary(engine, session, transcript):
    from core.agent_core.messages import ToolCallBlock, ToolResultMessage, UserMessage, text
    from storage import context_return
    from tests.agent_core.fakes import assistant
    from tests.test_payload_blobs import _compact_event_row

    path = Path(engine.url.database)
    point = _save(engine, session)
    await _turn(engine, transcript, session, 'forgotten')
    context_return.switch(engine, session, point, save_present=False)
    await transcript.consume_input(session, _input(engine, session, 'kept'), UserMessage((text('kept'),)))
    call = ToolCallBlock('call', 'read', {})
    await transcript.append_response(session, assistant('', calls=(call,)), final=False)
    event = await transcript.append_tool_result(session, ToolResultMessage(call.id, 'read', (text('工具\n' * 1000),)), details={})
    await transcript.append_response(session, assistant('done'), final=True)
    with engine.begin() as conn:
        _, digest, _ = _compact_event_row(conn, event.row_id)
        hot = messages_service.list_session_messages(conn, session_id=session)
        blob = conn.exec_driver_sql('SELECT * FROM payload_blobs WHERE sha256=?', (digest,)).one()
    queries = ['SELECT * FROM tool_results', 'SELECT * FROM tool_calls', 'SELECT text FROM transcript ORDER BY at',
               'SELECT content_text FROM messages ORDER BY created_at']
    before = [_rows(sql, path) for sql in queries]
    assert 'forgotten' not in str(before) and '工具' in str(json.loads(before[0][0]['content_json']))
    freeze(path, session, kinds=('messages', 'agent_events'))
    with engine.begin() as conn:
        conn.exec_driver_sql('DELETE FROM payload_blobs WHERE sha256=?', (digest,))
    assert [_rows(sql, path) for sql in queries] == before
    for sql in ('SELECT * FROM main.messages', 'SELECT * FROM payload_blobs', 'SELECT count(*) FROM main.agent_events'):
        with pytest.raises(ReadOnlyQueryError):
            _rows(sql, path)
    with engine.connect() as conn:
        assert messages_service.list_session_messages(conn, session_id=session) == hot
    assert 'forgotten' not in str(await transcript.load_for_preview(session))
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT key FROM state_meta WHERE key GLOB 'archive.live:*'").first()
    await transcript.load_for_run(session)
    with engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT * FROM payload_blobs WHERE sha256=?', (digest,)).one() == blob
        assert not conn.exec_driver_sql("SELECT key FROM state_meta WHERE key GLOB 'archive.live:*'").first()
