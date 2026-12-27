"""Hold the Delivery/Message gap open using a real Web POST and file SQLite."""
import asyncio
import json
from pathlib import Path

import pytest

from core.message_answers import revision
from core.message_mirror import persist_agent_message_async
from storage import message_deliveries as deliveries, messages_service
from storage.db import get_cached_sqlite_engine
from tests.test_revise_latest import _head, _put, bot, isolated_state  # noqa: F401
from tests.ui_server_test_helpers import csrf_headers


SID = 'ses_main'


@pytest.fixture
async def question(bot):
    engine = get_cached_sqlite_engine()
    _put(engine, True)
    result = await persist_agent_message_async(bot, 'result', 'original', final_reply=True)
    mid = result['id']
    with engine.begin() as conn:
        for number, text, button in [(2, 'held', 'then'), (3, 'newer', 'now')]:
            # Simulate two committed Bot edits; the attempt-bound command is independent.
            body = json.dumps(dict(kind='result', text=text, quick_replies=[button], revision=number,
                                   revised_at='2026-12-21T23:00:00+00:00', withdrawn=False))
            conn.exec_driver_sql('UPDATE messages SET content_text=?,content_json=? WHERE id=?', (text, body, mid))
            conn.exec_driver_sql('UPDATE message_revision_heads SET revision=? WHERE session_id=?', (number, SID))
            conn.exec_driver_sql('''INSERT INTO message_revisions
                (message_id,revision,author_agent_id,author_session_id,at,display_json)
                SELECT message_id,?,author_agent_id,author_session_id,at,? FROM message_revisions
                WHERE message_id=? AND revision=1''', (number, body, mid))
    return engine, mid


@pytest.fixture
def queue(monkeypatch):
    calls = []

    async def dispatch(payload):
        engine = get_cached_sqlite_engine()
        did = payload['user_message_id']
        calls.append(did)
        with engine.begin() as conn:
            row = deliveries.get_delivery(conn, did)
            assert deliveries.cas_delivery(conn, did, expected_version=row['version'], expected_states=('reserved',),
                                           values={'state': 'queued'})
        return {'status_code': 202, 'body': {'delivery_state': 'queued'}}

    monkeypatch.setattr('vibe.internal_client.dispatch_async', dispatch)
    return calls


def _post(mid, *, tap=False, held=2, key='device-1', text='then'):
    from vibe.ui_server import app

    client = app.test_client()
    metadata = {'client_message_id': key}
    if held is not None:
        metadata['held_revision'] = {'message_id': mid, 'revision': held}
    payload = {'text': text, 'metadata': metadata}
    if tap:
        metadata['quick_reply_for'] = mid
        if tap != 'legacy':
            payload.update(operation_id=key, revision=revision([text]))
    return client.post(f'/api/sessions/{SID}/messages', json=payload, headers=csrf_headers(client))


def _accept(conn, ids):
    turn = deliveries.new_turn_id()
    deliveries.claim_start_batch(conn, turn_id=turn, session_id=SID, backend='vibey', dispatch_text='then',
                                 deliveries=[deliveries.get_delivery(conn, did) for did in ids])
    assert deliveries.bind_native_start(conn, turn, expected_version=deliveries.get_turn(conn, turn)['version'],
                                        runtime_key='runtime', runtime_turn_id='token', native_turn_id='native')
    for _ in range(2):
        assert deliveries.materialize_start_acceptance(conn, turn_id=turn, evidence={'kind': 'test'})
    return turn


def _number(engine, mid):
    """What a Bot calls its message by."""
    from storage.room_numbers import number_for

    with engine.connect() as conn:
        return str(number_for(conn, SID, mid))


async def _input(engine, ids):
    from types import SimpleNamespace
    from core.session_turns import SessionTurnManager
    from modules.im import MessageContext
    from tests.test_im_input import _prepare

    manager = SessionTurnManager(SimpleNamespace(), build_context=lambda sid: MessageContext('owner', sid, 'avibe'))
    _prepare(manager)
    with engine.connect() as conn:
        rows = [deliveries.get_delivery(conn, did) for did in ids]
    prepared = await manager._steer_input_metadata(rows)
    return prepared, prepared.render('then', None).splitlines()


@pytest.mark.parametrize('tap', [False, True])
async def test_admission_freezes_before_queued_start_and_recovery_posts_one_successor(question, queue, tap):
    engine, mid = question
    response = await asyncio.to_thread(_post, mid, tap=tap)
    assert response.status_code == 202, response.get_json()
    did, = queue
    head = _head(engine)
    assert (head['freeze_delivery_id'], head['revision']) == (did, 4)
    with engine.connect() as conn:
        assert not conn.exec_driver_sql('SELECT 1 FROM messages WHERE id=?', (did,)).first()
        plain, raw = conn.exec_driver_sql('SELECT content_text,content_json FROM messages WHERE id=?', (mid,)).one()
        display = json.loads(raw)
        assert plain == 'held' and 'text' not in display and display['quick_replies'] == ['then']
        assert display['revision'] == 4 and 'frozen_from' not in display
        restored = messages_service.get_message(conn, mid)
        assert restored['revision_restored'] is True and restored['revised_at'] == display['revised_at']
        assert conn.exec_driver_sql("SELECT json_extract(display_json,'$.frozen_from') FROM message_revisions "
                                    'WHERE message_id=? AND revision=4', (mid,)).scalar_one() == f'{mid}@2'
        assert display.get('quick_reply_chosen') == ('then' if tap else None)
        assert conn.exec_driver_sql('SELECT answered_revision,newer_revision,frozen_revision,state '
                                    'FROM message_revision_splits WHERE delivery_id=?', (did,)).one() == (2, 3, 4, 'pending')
    prepared, lines = await _input(engine, queue)
    assert lines[0].startswith('[Now:') and lines[1].startswith('[Reply sent ') and lines[-1] == 'then'
    assert prepared.replies[0].case == ('tap' if tap else 'split')
    assert prepared.replies[0].slots['split']
    assert prepared.replies[0].slots['first_line'] == 'held'
    engine.dispose()  # lose the ACK and reconnect using the file, not cached objects
    replay = await asyncio.to_thread(_post, mid, tap=tap, held=3)
    assert replay.status_code in (200, 202) and queue == [did]
    assert _head(engine)['reason'] is None  # A replay is not a second reply.
    with engine.begin() as conn:
        _accept(conn, [did])
        rows = conn.exec_driver_sql('SELECT id,author,type,content_text,read_at,metadata_json,context_seq FROM messages '
                                    'WHERE session_id=? ORDER BY coalesce(delivered_at,created_at), id', (SID,)).all()
        assert [row[3] for row in rows] == ['go', 'held', 'then', 'newer']
        user, successor = rows[-2:]
        assert user[0] == did and f'{mid}@' not in user[5]
        assert '_revision_replies' not in deliveries.public_message_metadata(json.loads(user[5]))
        assert conn.exec_driver_sql('''SELECT s.answered_message_id,s.answered_revision,s.newer_revision
            FROM message_deliveries d JOIN message_revision_splits s ON s.delivery_id=d.id
            WHERE d.message_id=? AND d.id=?''', (user[0], did)).one() == (mid, 2, 3)
        assert successor[1:3] == ('agent', 'output') and successor[4] and successor[6] is None
        assert messages_service.get_message(conn, successor[0])['number'] > messages_service.get_message(conn, user[0])['number']
        assert conn.exec_driver_sql('SELECT successor_id,state FROM message_revision_splits WHERE delivery_id=?',
                                    (did,)).one() == (successor[0], 'materialized')
    recovered, lines = await _input(engine, queue)
    fact, = recovered.replies
    assert (fact.case, fact.slots['split'], fact.slots['r'], fact.slots['k']) == ('tap' if tap else 'split', True, 2, 3)
    assert fact.slots['T'] == prepared.replies[0].slots['T'] and 'revision 4' not in lines[1]


async def test_web_reply_freezes_held_revision_while_quota_wait_is_pending(question, queue):
    from storage import quota_continuations as quota
    from tests.backend_failure_retry_helpers import seed_failed_notice
    from tests.test_quota_continuation import _evidence

    engine, mid = question
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=SID, backend='vibey', evidence=_evidence(backend='vibey'))
        wait = quota.pending(conn, SID)
        assert wait and wait['state'] == 'queued'

    assert (await asyncio.to_thread(_post, mid, held=2)).status_code == 202
    did, = queue
    head = _head(engine)
    assert (head['message_id'], head['freeze_delivery_id'], head['revision']) == (mid, did, 4)
    with engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT content_text FROM messages WHERE id=?', (mid,)).scalar_one() == 'held'
        assert conn.exec_driver_sql('SELECT answered_revision,newer_revision,frozen_revision '
                                    'FROM message_revision_splits WHERE delivery_id=?', (did,)).one() == (2, 3, 4)
        assert did != wait['id'] and quota.pending(conn, SID) == wait


async def test_quota_claim_after_reply_to_revised_bot_message(question, queue):
    from core.session_turns import SessionTurnManager
    from storage import quota_continuations as quota, revision_replies
    from tests.test_quota_continuation import _claim, _cut
    from tests.test_session_delivery_fsm import _Controller, _context

    engine, mid = question
    assert (await asyncio.to_thread(_post, mid, held=3)).status_code == 202
    did, = queue
    with engine.begin() as conn:
        source = _accept(conn, queue)
    head = _head(engine)
    assert head['message_id'] == mid and head['revision'] == 3 and head['freeze_delivery_id'] == did
    manager = SessionTurnManager(_Controller(), build_context=_context)
    manager._engine = engine
    _cut(manager, source, backend='vibey')
    with engine.connect() as conn:
        original = deliveries.execution_delivery_payload(conn, deliveries.get_delivery(conn, did))
        assert original['metadata'][revision_replies.FACTS] == [did]
        wait = quota.pending(conn, SID)
        assert wait['state'] == 'queued' and quota.current_cut(conn, wait)['turn_id'] == source
        assert quota.cuts(wait)[0]['input_ids'] == [did]
    rows, _ = manager.scan_runtime_delivery_recovery(limit=50, occupied=frozenset())
    observed = next(row for row in rows if row.delivery_id == wait['id'])
    assert _claim(manager, observed) and not _claim(manager, observed)
    with engine.connect() as conn:
        claimed = deliveries.get_delivery(conn, wait['id'])
        assert claimed['state'] == 'claimed'
        payload = deliveries.delivery_payload(claimed)
        assert payload['source'] == 'harness' and revision_replies.FACTS not in payload['metadata']
    assert _head(engine) == head


@pytest.mark.parametrize('path', ['pending', 'receipt', 'clear'])
async def test_optional_bookkeeping_fault_never_aborts_ordinary_writes(bot, path, caplog):
    from storage.agent_transcript import SQLiteTranscriptStore
    from tests.test_agent_transcript import _assistant

    engine = get_cached_sqlite_engine()
    _put(engine, True)
    await persist_agent_message_async(bot, 'result', 'prior', final_reply=True)
    store = SQLiteTranscriptStore(engine)
    table, operation = {'pending': ('message_revision_heads', 'INSERT'),
                        'receipt': ('message_revisions', 'INSERT'), 'clear': ('message_revision_heads', 'DELETE')}[path]
    with engine.begin() as conn:
        conn.exec_driver_sql(f"CREATE TRIGGER fail_book BEFORE {operation} ON {table} "
                             "BEGIN SELECT RAISE(ABORT, 'injected'); END")
    if path == 'pending':
        await store.append_response(SID, _assistant('new output'), final=True)
    elif path == 'receipt':
        await persist_agent_message_async(bot, 'result', 'new output', final_reply=True)
    else:
        await store.append_response(SID, _assistant('answer'), final=True)
        assert (await store.reset_conversation(SID, notice='new output'))['changed']
    with engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT 1 FROM messages WHERE session_id=? AND content_text=?',
                                    (SID, 'new output')).first()
        assert not conn.exec_driver_sql("SELECT 1 FROM message_revision_heads WHERE state='live'").first()
    assert 'revision bookkeeping' in caplog.text


@pytest.mark.parametrize('whole_rollback', [False, True])
async def test_receipt_route_read_fault_never_reports_a_lost_write_as_saved(bot, whole_rollback):
    """A read can roll back the outer write before the optional head update starts a new one."""
    import sqlite3
    from sqlalchemy import event

    engine = get_cached_sqlite_engine()
    _put(engine, True)
    faults, errors = [], []

    def fail_route(conn, cursor, sql, params, *_):
        if not faults and 'FROM message_deliveries d LEFT JOIN messages m' in sql:
            faults.append(sql)
            if whole_rollback:
                conn.connection.driver_connection.rollback()
            raise sqlite3.OperationalError('disk I/O error')

    event.listen(engine, 'before_cursor_execute', fail_route)
    try:
        row = await persist_agent_message_async(bot, 'result', 'ordinary', final_reply=True,
                                                metadata={'turn_id': 'turn-x'}, error_sink=errors)
    finally:
        event.remove(engine, 'before_cursor_execute', fail_route)
    assert faults
    with engine.connect() as conn:
        stored = conn.exec_driver_sql('SELECT id FROM messages WHERE session_id=? AND content_text=?',
                                      (SID, 'ordinary')).scalar_one_or_none()
        assert not conn.exec_driver_sql("SELECT 1 FROM message_revision_heads WHERE state='live'").first()
    if whole_rollback:
        assert row is None and stored is None and errors
    else:
        assert row and stored == row['id'] and not errors


@pytest.mark.parametrize('guard', [False, True])
async def test_optional_read_failure_without_an_outer_write_is_isolated(question, monkeypatch, guard):
    """A failed read must not look like loss of a transaction that never existed."""
    from storage import message_revisions

    def unavailable(conn):
        # A plain missing-table failure leaves SQLite's SAVEPOINT open on
        # ROLLBACK TO. Model a read fault that ends that savepoint instead.
        conn.connection.driver_connection.rollback()
        return conn.exec_driver_sql('SELECT * FROM missing_revision_setting').scalar()

    engine, _ = question
    with engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT 1').scalar_one() == 1
        assert not conn.connection.driver_connection.in_transaction
        if guard:
            monkeypatch.setattr(message_revisions, 'writer_generation', unavailable)
            assert message_revisions.guard_replay(conn, SID) is True
        else:
            with message_revisions.optional(conn):
                unavailable(conn)
        assert conn.exec_driver_sql('SELECT 1').scalar_one() == 1


@pytest.mark.parametrize('invalidate', [False, True])
async def test_optional_bookkeeping_propagates_whole_transaction_rollback(question, invalidate):
    """Unlike a statement ABORT, a ROLLBACK has already undone the ordinary write."""
    from sqlalchemy.exc import DBAPIError
    from storage import message_revisions

    engine, mid = question
    with engine.begin() as conn:
        action = 'UPDATE' if invalidate else 'DELETE'
        conn.exec_driver_sql(f'CREATE TRIGGER fail_book BEFORE {action} ON message_revision_heads '
                             "BEGIN SELECT RAISE(ROLLBACK, 'lost transaction'); END")
    with pytest.raises(DBAPIError):
        with engine.begin() as conn:
            conn.exec_driver_sql("UPDATE messages SET content_text='ordinary write' WHERE id=?", (mid,))
            with message_revisions.optional(conn, invalidate=SID):
                if invalidate:
                    raise ValueError('try invalidation')
                conn.exec_driver_sql('DELETE FROM message_revision_heads WHERE session_id=?', (SID,))
    with engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT content_text FROM messages WHERE id=?', (mid,)).scalar_one() == 'newer'
    assert _head(engine)['state'] == 'live'


@pytest.mark.parametrize('fault', ['insert', 'cas', 'snapshot'])
async def test_failed_mandatory_freeze_rolls_back_owner_reservation(question, queue, fault):
    engine, mid = question
    event = {'insert': 'INSERT ON message_revision_splits', 'cas': 'UPDATE OF freeze_delivery_id ON message_revision_heads',
             'snapshot': 'INSERT ON message_revisions'}[fault]
    with engine.begin() as conn:
        action = "ABORT, 'injected'" if fault == 'insert' else 'IGNORE'
        conn.exec_driver_sql(f"CREATE TRIGGER fail_freeze BEFORE {event} BEGIN SELECT RAISE({action}); END")
    response = await asyncio.to_thread(_post, mid)
    assert response.status_code == 503 and not queue
    with engine.connect() as conn:
        assert not conn.exec_driver_sql('SELECT 1 FROM message_deliveries WHERE session_id=?', (SID,)).first()
        assert conn.exec_driver_sql('SELECT revision,freeze_delivery_id FROM message_revision_heads WHERE session_id=?',
                                    (SID,)).one() == (3, None)


@pytest.mark.parametrize('retire', [False, True])
async def test_optional_split_fault_commits_real_input_and_retries_once_after_restart(question, queue, retire, caplog):
    """The happy gap test cannot detect a failed late CAS leaving an output but no marker."""
    from storage import revision_replies

    engine, mid = question
    assert (await asyncio.to_thread(_post, mid)).status_code == 202
    did, = queue
    with engine.begin() as conn:
        conn.exec_driver_sql('''CREATE TRIGGER fail_split BEFORE UPDATE OF successor_id ON message_revision_splits
            BEGIN SELECT RAISE(ABORT,'injected'); END''')
        if retire:
            assert deliveries.retire_queued(conn, SID, did)
            conn.exec_driver_sql("UPDATE message_deliveries SET retired_at='2026-12-23T01:02:03Z' WHERE id=?", (did,))
        else:
            _accept(conn, [did])
    engine.dispose()
    with engine.begin() as conn:
        assert deliveries.get_delivery(conn, did)['state'] == ('retired' if retire else 'accepted')
        assert bool(conn.exec_driver_sql('SELECT 1 FROM messages WHERE id=?', (did,)).first()) != retire
        assert not conn.exec_driver_sql("SELECT 1 FROM messages WHERE type='output'").first()
        assert conn.exec_driver_sql('SELECT state FROM message_revision_splits').scalar_one() == 'pending'
        conn.exec_driver_sql('DROP TRIGGER fail_split')
    assert 'revision bookkeeping' in caplog.text and 'injected' not in caplog.text
    _put(engine, False)
    for _ in range(2):
        revision_replies.maintain(engine)
    with engine.connect() as conn:
        row = conn.exec_driver_sql("SELECT content_text,read_at,context_seq FROM messages WHERE type='output'").one()
        assert row[0] == 'newer' and row[1] and row[2] is None
        if retire:
            stamps = conn.exec_driver_sql("SELECT created_at,updated_at,delivered_at,read_at FROM messages WHERE type='output'").one()
            assert tuple(stamps) == ('2026-12-23T01:02:03.000000Z',) * 4
            assert stamps.delivered_at < '2026-12-23T01:02:03.000001Z'
        assert conn.exec_driver_sql('SELECT state FROM message_revision_splits').scalar_one() == (
            'retired' if retire else 'materialized')
    assert queue == [did] and _head(engine)['freeze_delivery_id'] == did


@pytest.mark.parametrize('when', ['before_send', 'before_accept'])
async def test_missing_source_does_not_freeze_or_publish_an_orphan(question, queue, when):
    """Imports can remove the Message even though every private snapshot still exists."""
    engine, mid = question
    if when == 'before_accept':
        assert (await asyncio.to_thread(_post, mid)).status_code == 202
    with engine.begin() as conn:
        conn.exec_driver_sql('DELETE FROM messages WHERE id=?', (mid,))
    if when == 'before_send':
        assert (await asyncio.to_thread(_post, mid)).status_code == 202
        assert _head(engine)['freeze_delivery_id'] is None
    with engine.begin() as conn:
        _accept(conn, queue)
        assert conn.exec_driver_sql('SELECT content_text FROM messages WHERE id=?', (queue[0],)).scalar_one() == 'then'
        assert not conn.exec_driver_sql("SELECT 1 FROM messages WHERE type='output'").first()
    from storage import revision_replies
    revision_replies.maintain(engine)
    with engine.connect() as conn:
        assert not conn.exec_driver_sql("SELECT 1 FROM message_revision_splits WHERE state='pending'").first()


async def test_repair_distinguishes_unavailable_read_from_missing_user_link(question, queue, monkeypatch):
    """No permanent writer churn on a dead receipt; a failed probe is not deletion evidence."""
    from storage import revision_replies

    engine, mid = question
    assert (await asyncio.to_thread(_post, mid)).status_code == 202
    with engine.begin() as conn:
        conn.exec_driver_sql('''CREATE TRIGGER defer_output BEFORE INSERT ON messages WHEN NEW.type='output'
            BEGIN SELECT RAISE(ABORT,'injected'); END''')
        _accept(conn, queue)
        conn.exec_driver_sql('DROP TRIGGER defer_output')
    def unavailable(*args, **kwargs):
        raise RuntimeError('fault')
    with monkeypatch.context() as patch:
        patch.setattr(revision_replies, '_visible', unavailable)
        revision_replies.maintain(engine)
    with engine.begin() as conn:
        assert conn.exec_driver_sql('SELECT state FROM message_revision_splits').scalar_one() == 'pending'
        # The accepted Delivery FK prevents a standalone user deletion. A
        # missing membership link must also fail closed, without bypassing it.
        conn.exec_driver_sql("UPDATE messages SET metadata_json='{}' WHERE id=?", (queue[0],))
    revision_replies.maintain(engine)
    with engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT state FROM message_revision_splits').scalar_one() == 'discarded'
        assert not conn.exec_driver_sql("SELECT 1 FROM messages WHERE type='output'").first()


@pytest.mark.parametrize('enabled', [True, False])
async def test_empty_send_does_not_reserve_freeze_or_clear_draft(question, queue, enabled):
    engine, mid = question
    if not enabled:
        _put(engine, False)
    with engine.begin() as conn:
        deliveries.set_draft(conn, SID, 'still typing')
    response = await asyncio.to_thread(_post, mid, text='  \n ')
    assert response.status_code == 400 and not queue
    assert _head(engine)['freeze_delivery_id'] is None
    with engine.connect() as conn:
        assert not conn.exec_driver_sql('SELECT 1 FROM message_deliveries WHERE session_id=?', (SID,)).first()
        assert not conn.exec_driver_sql('SELECT 1 FROM message_revision_splits').first()
        assert 'still typing' in str(deliveries.get_draft_state(conn, SID))
    def valid_input():
        from vibe.ui_server import app
        client = app.test_client()
        headers = csrf_headers(client)
        upload = client.post(f'/api/sessions/{SID}/attachments', data={'upload_id': 'upload-id-123456'},
                             files={'file': ('note.txt', b'words', 'text/plain')}, headers=headers)
        assert upload.status_code == 201
        for payload in ({'text': 'dictated', 'metadata': {'input': 'voice'}},
                        {'content': {'attachments': [{'token': upload.get_json()['token']}]}}):
            assert client.post(f'/api/sessions/{SID}/messages', json=payload, headers=headers).status_code == 202
    await asyncio.to_thread(valid_input)
    assert len(queue) == 2
    assert _head(engine)['freeze_delivery_id'] == (queue[0] if enabled else None)
    assert (await _input(engine, queue[:1]))[0].voice


async def test_unverified_tap_admits_only_words_and_is_not_a_winner(question, queue):
    """An old hash alone cannot win a different block, even on operation replay."""
    engine, mid = question
    for _ in range(2):
        response = await asyncio.to_thread(_post, mid, held=None, tap=True)
        assert response.status_code in (200, 202)
        receipt = response.get_json()['answer']
        assert receipt['choice'] is None and receipt['choice_unverified']
    did, = queue
    with engine.connect() as conn:
        payload = deliveries.delivery_payload(deliveries.get_delivery(conn, did))
        assert payload['message_kind'] == 'original' and 'quick_reply_for' not in payload['metadata']
        assert not json.loads(conn.exec_driver_sql('SELECT content_json FROM messages WHERE id=?', (mid,)).scalar_one()).get('quick_reply_chosen')
    assert _head(engine)['freeze_delivery_id'] == did
    assert (await asyncio.to_thread(_post, mid, key='other-device', tap=True)).status_code == 202
    assert len(queue) == 2


@pytest.mark.parametrize('held', [None, False, 0, 99, 2 ** 80, '2', {}, []])
async def test_unverified_hint_freezes_current_without_claiming_a_version(question, queue, held):
    engine, mid = question
    assert (await asyncio.to_thread(_post, mid, held=held)).status_code == 202
    head = _head(engine)
    assert (head['revision'], head['freeze_delivery_id']) == (3, queue[0])
    prepared, _ = await _input(engine, queue)
    fact, = prepared.replies
    assert fact.case == 'unknown' and 'r' not in fact.slots and fact.slots['revised']


@pytest.mark.parametrize('steer', [False, True])
async def test_merged_nonleader_keeps_its_ordinal_and_real_user_link(question, queue, steer):
    """Rebuilding from a leader alone must not lose another device's answer."""
    engine, mid = question
    _put(engine, False)
    # A compatible previously queued input with no witness occupies position one.
    assert (await asyncio.to_thread(_post, mid, key='early')).status_code == 202
    if steer:
        with engine.begin() as conn:
            turn = _accept(conn, queue)
        queue.clear()
        assert (await asyncio.to_thread(_post, mid, key='leader')).status_code == 202
    _put(engine, True)
    with engine.begin() as conn:
        # Fixture: simulate a fresh eligible receipt in the new generation.
        conn.exec_driver_sql('''UPDATE message_revision_heads SET generation=(SELECT json_extract(value_json,'$.generation')
            FROM state_meta WHERE key='experimental.topic-list') WHERE session_id=?''', (SID,))
    assert (await asyncio.to_thread(_post, mid, key='late')).status_code == 202
    prepared, _ = await _input(engine, queue)
    fact, = prepared.replies
    assert (fact.slots['i'], fact.slots['n'], fact.case) == (2, 2, 'split')
    with engine.begin() as conn:
        if steer:
            rows = [deliveries.get_delivery(conn, did) for did in queue]
            assert deliveries.open_steer_attempt_batch(conn, deliveries=rows, turn_id=turn, attempt_id='att_owner',
                                                       expected_native_turn_id='native')
            assert deliveries.materialize_steer_acceptance(conn, leader_delivery_id=queue[0],
                expected_attempt_id='att_owner', turn_id=turn, evidence={})
        else:
            _accept(conn, queue)
        assert deliveries.get_delivery(conn, queue[1])['message_id'] == queue[0]
        assert conn.exec_driver_sql("SELECT content_text FROM messages WHERE type='output'").all() == [('newer',)]
    engine.dispose()
    recovered, lines = await _input(engine, queue[:1])
    assert any(line.startswith('[Reply 2 of 2 sent ') for line in lines) and recovered.replies[0].slots['split']


@pytest.mark.parametrize('topic_between', [False, True])
@pytest.mark.parametrize('profile_change', [False, True])
async def test_rejected_composer_reclaims_same_split_monotonically(question, queue, monkeypatch, topic_between, profile_change):
    """A profile notice is not a new reply. A lost 502 cannot create two successors."""
    from core.bots import BotService
    from vibe import internal_client

    engine, mid = question
    async def unavailable(_payload):
        if profile_change:
            with BotService() as service:
                service.update_bot('main', caller_session_id=SID, display_name='Renamed')
        return {'status_code': 500, 'body': {'error': 'controller rejected'}}
    with monkeypatch.context() as patch:
        patch.setattr(internal_client, 'dispatch_async', unavailable)
        assert (await asyncio.to_thread(_post, mid)).status_code == 502
    did = _head(engine)['freeze_delivery_id']
    with engine.connect() as conn:
        if profile_change:
            assert conn.exec_driver_sql("SELECT COUNT(*) FROM messages WHERE type='notify' AND session_id=?",
                                        (SID,)).scalar_one() == 1
        assert not conn.exec_driver_sql("SELECT 1 FROM messages WHERE type='output'").first()
        assert conn.exec_driver_sql('SELECT state FROM message_revision_splits').scalar_one() == 'suspended'
        assert 'revision_restored' not in messages_service.get_message(conn, mid)
        assert conn.exec_driver_sql('SELECT content_text FROM messages WHERE id=?', (mid,)).scalar_one() == 'newer'
    assert _head(engine)['revision'] == 5
    if topic_between:
        from tests.two_rooms import said_before_the_one_road
        with engine.begin() as conn:
            did_topic = said_before_the_one_road(conn, SID, 'top23456789ab', 'words')['id']
            turn = _accept(conn, [did_topic])
            assert deliveries.terminalize_turn(conn, turn, outcome='completed', settled_by='terminal_result',
                                               evidence_kind='terminal_result')['changed']
    assert (await asyncio.to_thread(_post, mid, held=3)).status_code == 202
    assert queue == [did] and _head(engine)['revision'] == 6
    assert _head(engine)['reason'] is None  # Nor is reclaiming the original Delivery.
    with engine.begin() as conn:
        assert conn.exec_driver_sql('SELECT content_text FROM messages WHERE id=?', (mid,)).scalar_one() == 'held'
        assert messages_service.get_message(conn, mid)['revision_restored'] is True
        _accept(conn, queue)
        assert conn.exec_driver_sql("SELECT content_text FROM messages WHERE type='output'").all() == [('newer',)]


@pytest.mark.parametrize('intervene', [
    'tap_before_reject', 'tap_before_reclaim', 'winner_before_ack', 'speech_before_reclaim',
    'plain_before_reject', 'plain_before_reclaim', 'retired_plain_before_reclaim',
    'harness_before_reject', 'harness_before_reclaim', 'im_before_reclaim', 'member_before_reclaim',
])
async def test_rejection_never_overwrites_an_answer_or_a_superseded_message(bot, question, queue, monkeypatch, intervene):
    """The normal 502 test has no device racing the suspend or reclaim."""
    from vibe import internal_client
    engine, mid = question
    enqueue = internal_client.dispatch_async
    before = intervene.endswith('_before_reject')
    plain = 'plain' in intervene

    later = intervene.split('_', 1)[0]
    transcript = later in ('harness', 'im', 'member')

    def accept_other_input():
        author = 'harness' if later == 'harness' else 'user'
        with engine.begin() as conn:
            messages_service.append(conn, session_id=SID, scope_id=None, platform='slack' if later == 'im' else 'avibe',
                                    author=author, source=author, message_type=author, text='intervening input')

    async def unavailable(payload):
        if before and transcript:
            accept_other_input()
        elif before:
            # The first HTTP request has committed the freeze but has no dispatch receipt yet.
            patch.setattr(internal_client, 'dispatch_async', enqueue)
            second = await asyncio.to_thread(_post, mid, key='second', held=4, tap=not plain)
            assert second.status_code == 202
        return {'status_code': 500, 'body': {'error': 'controller rejected'}}
    with monkeypatch.context() as patch:
        patch.setattr(internal_client, 'dispatch_async', unavailable)
        assert (await asyncio.to_thread(_post, mid)).status_code == 502
    did = _head(engine)['freeze_delivery_id']
    if plain and before:
        assert _head(engine)['revision'] == 4  # The 502 itself cannot suspend over device two.
    if transcript and not before:
        accept_other_input()
    elif plain and not before:
        assert (await asyncio.to_thread(_post, mid, key='second', held=5, text='another reply')).status_code == 202
        if intervene == 'retired_plain_before_reclaim':
            with engine.begin() as conn:
                assert deliveries.retire_queued(conn, SID, queue[0])
    elif intervene in ('tap_before_reclaim', 'winner_before_ack'):
        # An off-switch tap leaves no shared marker: both answer guards still matter.
        _put(engine, False)
        if intervene == 'winner_before_ack':
            # Simulate a lost HTTP receipt after the winner was durably admitted.
            async def lost_ack(payload):
                await enqueue(payload)
                raise internal_client.InternalServerTimeout('lost ack')
            with monkeypatch.context() as patch:
                patch.setattr(internal_client, 'dispatch_async', lost_ack)
                assert (await asyncio.to_thread(_post, mid, key='tap', held=5, tap=True, text='now')).status_code == 200
        else:
            assert (await asyncio.to_thread(_post, mid, key='tap', held=5, tap=True, text='now')).status_code == 202
    elif intervene == 'speech_before_reclaim':
        await persist_agent_message_async(bot, 'result', 'later', final_reply=True)
    assert (await asyncio.to_thread(_post, mid)).status_code == 202
    assert queue[-1] == did
    if intervene == 'winner_before_ack':
        replay = await asyncio.to_thread(_post, mid, key='tap', held=5, tap=True, text='now')
        assert replay.get_json()['answer']['original_outcome'] == 'accepted'
    if plain or transcript:
        with engine.connect() as conn:
            display = conn.exec_driver_sql("SELECT content_text,json_extract(content_json,'$.revision') "
                                           'FROM messages WHERE id=?', (mid,)).one()
            assert display == (('held', 4) if before else ('newer', 5))
        assert _head(engine)['freeze_delivery_id'] == did
        assert _head(engine)['reason'] == ('shared' if plain else None)
    fact, = (await _input(engine, [did]))[0].replies
    assert fact.case == 'stale_older' and not fact.slots['split']
    with engine.begin() as conn:
        _accept(conn, [did])
        words, raw = conn.exec_driver_sql('SELECT content_text,content_json FROM messages WHERE id=?', (mid,)).one()
        body = json.loads(raw)
        if plain or transcript:
            assert (words, body['revision']) == display
        elif intervene != 'speech_before_reclaim':
            assert body['quick_reply_chosen'] == ('then' if before else 'now')
        assert body['revision'] == (4 if before else 5)
        assert conn.exec_driver_sql("SELECT count(*) FROM messages WHERE content_text='newer'").scalar_one() == 1
        state = conn.exec_driver_sql('SELECT state FROM message_revision_splits WHERE delivery_id=?', (did,)).scalar_one()
        assert state == ('retired' if before else 'witness')


async def test_pending_receipt_is_frozen_at_authorized_send(bot, queue):
    """Exercise the real Web send in the pre-receipt gap, not a seeded freeze id."""
    from storage.agent_transcript import SQLiteTranscriptStore
    from tests.test_agent_transcript import _assistant

    engine = get_cached_sqlite_engine()
    _put(engine, True)
    item = await SQLiteTranscriptStore(engine).append_response(SID, _assistant('before'), final=True)
    assert (await asyncio.to_thread(_post, item.row_id, held=None)).status_code == 202
    assert _head(engine)['freeze_delivery_id'] == queue[0]
    await persist_agent_message_async(bot, 'result', 'display', existing_row_id=item.row_id, final_reply=True)
    head = _head(engine)
    assert (head['revision'], head['freeze_delivery_id']) == (1, queue[0])
    assert not (await _input(engine, queue))[0].replies


async def test_later_speech_freezes_current_but_attributes_verified_older_target(bot, question, queue):
    engine, mid = question
    later = await persist_agent_message_async(bot, 'result', 'next', final_reply=True)
    assert (await asyncio.to_thread(_post, mid, tap=True)).status_code == 202
    head = _head(engine)
    assert (head['message_id'], head['freeze_delivery_id'], head['revision']) == (later['id'], queue[0], 1)
    fact, = (await _input(engine, queue))[0].replies
    assert (fact.case, fact.slots['id'], fact.slots['r'], fact.slots['k']) == ('tap', _number(engine, mid), 2, 3)
    assert not fact.slots['split']
    with engine.begin() as conn:
        _accept(conn, queue)
        assert not conn.exec_driver_sql("SELECT 1 FROM messages WHERE type='output'").first()
        words, raw = conn.exec_driver_sql('SELECT content_text,content_json FROM messages WHERE id=?', (mid,)).one()
        assert words == 'newer' and 'quick_reply_chosen' not in raw


@pytest.mark.parametrize('author', ['harness', 'user'])
async def test_first_stale_send_splits_even_after_a_harness_or_member_input(question, queue, author):
    """A first send shows the words the owner answered. A retry would move
    the text by itself, long after the click, so only retries check later rows.
    """
    from storage import messages_service

    engine, mid = question
    with engine.begin() as conn:
        messages_service.append(conn, session_id=SID, scope_id=None, platform='avibe', author=author, author_id='other',
                                source=author, message_type=author, text='wake')
    assert (await asyncio.to_thread(_post, mid, held=2)).status_code == 202
    with engine.begin() as conn:
        assert conn.exec_driver_sql("SELECT content_text,json_extract(content_json,'$.revision') FROM messages "
                                    'WHERE id=?', (mid,)).one() == ('held', 4)
        _accept(conn, queue)
        rows = conn.exec_driver_sql('SELECT id,content_text FROM messages WHERE session_id=? '
                                    'ORDER BY coalesce(delivered_at,created_at),id', (SID,)).all()
        assert [row[1] for row in rows] == ['go', 'held', 'wake', 'then', 'newer']
        assert rows[1][0] == mid and rows[-2][0] == queue[0]


async def test_withdrawal_and_later_device_do_not_duplicate_or_overwrite_model(bot, question, queue):
    from vibe.authorization import instance_owner_context
    from vibe.ui_server import _workbench_payload_for_delivery

    engine, mid = question
    with engine.begin() as conn:
        tombstone = json.dumps(dict(kind='result', revision=3, withdrawn=True, text=''))
        conn.exec_driver_sql('UPDATE message_revisions SET display_json=? WHERE message_id=? AND revision=3', (tombstone, mid))
        conn.exec_driver_sql('''UPDATE messages SET content_json=json_set(?, '$.model','immutable', '$.seen_revision',2),
             content_text='',read_at='seen' WHERE id=?''', (tombstone, mid))
        conn.exec_driver_sql("UPDATE message_revision_heads SET state='withdrawn'")
    assert (await asyncio.to_thread(_post, mid)).status_code == 202
    assert _head(engine)['freeze_delivery_id'] == queue[0]
    assert (await _input(engine, queue))[0].replies[0].case == 'withdrawn'
    assert (await asyncio.to_thread(_post, mid, held=4, key='device-2')).status_code == 202
    assert _head(engine)['freeze_delivery_id'] == queue[0]
    facts = (await _input(engine, queue))[0].replies
    assert [fact.slots['r'] for fact in facts] == [2, 2]
    assert [(fact.case, fact.slots['split']) for fact in facts] == [('withdrawn', True), ('withdrawn', False)]
    with engine.begin() as conn:
        _accept(conn, queue)
        raw, words, stamp = conn.exec_driver_sql('SELECT content_json,content_text,read_at FROM messages WHERE id=?', (mid,)).one()
        body = json.loads(raw)
        assert (body['revision'], words, body['model'], body['seen_revision'], stamp) == (4, 'held', 'immutable', 2, 'seen')
        extra_id, extra = conn.exec_driver_sql("SELECT id,content_json FROM messages WHERE type='output'").one()
        assert json.loads(extra) == {'kind': 'output', 'withdrawn': True, 'revision_successor': True}
        output = messages_service.get_message(conn, extra_id)
    assert output['revision_successor'] is True and output['withdrawn'] is True
    held_event = json.dumps({'type': 'message.new', 'data': output})
    await persist_agent_message_async(bot, 'result', 'later', final_reply=True)
    for held in (4, 1):
        assert (await asyncio.to_thread(_post, mid, held=held, key=f'later-{held}')).status_code == 202
        later, = (await _input(engine, queue[-1:]))[0].replies
        assert (later.case, later.slots['r'], later.slots['k']) == (
            ('withdrawn', 2, 3) if held == 4 else ('stale_older', 1, 3))

    # Both streams project a queued frame again at delivery, after the switch can change.
    _put(engine, False)
    with engine.connect() as conn:
        reread = messages_service.get_message(conn, extra_id)
    frame = json.loads(_workbench_payload_for_delivery(instance_owner_context(), 'message.new', held_event))['data']
    for item in (reread, frame):
        assert item['revision_successor'] is True and item['text'] == ''
        assert item['content'] == {'kind': 'output', 'text': ''}
        assert {'withdrawn', 'revised_at', 'revision', 'seen_revision'}.isdisjoint(item)


async def test_send_probes_and_repair_are_bounded_and_off_adds_no_statement(question, queue):
    from sqlalchemy import event
    from storage import revision_replies

    engine, mid = question
    trace = []
    def capture(conn, cursor, sql, params, *_):
        if ('message_revision' in sql or '_revision_setting' in sql or 'FROM messages m LEFT JOIN context_message_epochs' in sql
                or 'AS bot_agent_id' in sql or 'main.agent_events INDEXED BY' in sql):
            trace.append((sql, params))

    event.listen(engine, 'before_cursor_execute', capture)
    try:
        assert (await asyncio.to_thread(_post, mid)).status_code == 202
        revision_replies.maintain(engine)
        with engine.begin() as conn:
            # Pin the real guarded suspension path, including the live-winner seek.
            row = deliveries.get_delivery(conn, queue[0])
            assert deliveries.cas_delivery(conn, row['id'], expected_version=row['version'], expected_states=('queued',),
                values={'state': 'retired'}, history_event={'kind': 'retire', 'reason': 'internal_dispatch_unavailable'})
        assert (await asyncio.to_thread(_post, mid, key='second', held=5)).status_code == 202
        with engine.connect() as conn:
            shared, = [(sql, params) for sql, params in trace if "SET reason='shared'" in sql]
            assert any('SEARCH message_revision_heads' in line[3] and 'session_id=?' in line[3]
                       for line in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + shared[0], shared[1]).all())
            plans = [line[3] for sql, params in trace if sql.lstrip().upper().startswith('SELECT')
                     for line in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + sql, params).all()]
        assert not [p for p in plans if 'USE TEMP B-TREE' in p or ('SCAN ' in p and 'CONSTANT' not in p)]
        assert any('SEARCH later' in line and 'ix_messages_session_transcript_id' in line
                   and 'session_id=? AND <expr>>?' in line for line in plans), plans
        for key in ('state_meta', 'message_revision_heads', 'message_revisions', 'messages',
                    'ix_message_revision_splits_pending', 'ix_message_answer_operations_winner'):
            assert any(key in line and 'SEARCH' in line for line in plans), plans
        _put(engine, False)
        trace.clear()
        assert (await asyncio.to_thread(_post, mid, key='off')).status_code == 202
        relevant = [sql for sql, params in trace if '_revision_setting' in sql or 'message_revision' in sql]
        assert len(relevant) == 1 and 'agent_sessions' in relevant[0] and 'state_meta' in relevant[0]
        assert not (await _input(engine, queue[-1:]))[0].replies
    finally:
        event.remove(engine, 'before_cursor_execute', capture)


@pytest.mark.parametrize('r', [1, 2])
@pytest.mark.parametrize('later', [False, True])
async def test_restored_origin_outlives_its_head(bot, question, queue, r, later):
    """New speech or a generation change cannot make a restored @1 silent or @2 latest."""
    engine, mid = question
    assert (await asyncio.to_thread(_post, mid, held=r)).status_code == 202
    with engine.begin() as conn:
        _accept(conn, queue)
    if later:
        await persist_agent_message_async(bot, 'result', 'later', final_reply=True)
    else:
        _put(engine, False)
        _put(engine, True)
    assert (await asyncio.to_thread(_post, mid, held=4, key='second')).status_code == 202
    prepared, lines = await _input(engine, queue[1:])
    fact, = prepared.replies
    assert (fact.case, fact.slots['id'], fact.slots['r'], fact.slots['k']) == ('stale_older', _number(engine, mid), r, 3)
    assert lines[1].startswith('[Reply ') and 'latest' not in lines[1]


async def test_split_and_later_tap_match_supplied_f8_from_admission(question, queue, monkeypatch):
    """F8: a second member can be a tap without owning another split or tail."""
    from core import revision_reply_lines
    from core.first_prompt import first_words

    engine, mid = question
    assert (await asyncio.to_thread(_post, mid)).status_code == 202
    assert (await asyncio.to_thread(_post, mid, held=4, tap=True, key='button')).status_code == 202
    prepared, _ = await _input(engine, queue)
    assert [(fact.case, fact.slots['split']) for fact in prepared.replies] == [('split', True), ('tap', False)]
    fixtures = json.loads((Path(__file__).parent / 'fixtures' / 'revision_reply.json').read_text())
    f8 = next(item for item in fixtures['fixtures'] if item['name'] == 'F8')
    for variant, expected in f8['expected'].items():
        monkeypatch.setattr(revision_reply_lines, 'DEFAULT_SET', variant)
        lines = prepared.render('then', None).splitlines()
        for i, member in enumerate(f8['members']):
            sample = member['slots']
            line = expected[i].replace(sample['id'], _number(engine, mid)).replace(first_words(sample['first_line']), 'held')
            assert lines[i + 1] == line.replace(sample['T'], prepared.replies[i].slots['T'])


@pytest.mark.parametrize('enabled', [False, True])
@pytest.mark.parametrize('held', [None, 1])
@pytest.mark.parametrize('target', ['discarded', 'assistant', 'newer', 'pending'])
async def test_plain_tap_never_loses_words_or_binds_a_private_question(bot, queue, enabled, held, target):
    """MESSAGE-DELIVERY-340: a legacy tap is not the bound operation tested below."""
    from storage import context_return, restore_points
    from tests.test_restore_points import _save

    engine = get_cached_sqlite_engine()
    _put(engine, enabled)
    if target == 'discarded':
        with engine.begin() as conn:
            restore_points.set_enabled(conn, True)
        point = _save(engine, SID)
    if target == 'assistant':
        with engine.begin() as conn:
            row = messages_service.append(conn, session_id=SID, scope_id=None, platform='avibe', author='agent',
                                          message_type='assistant', text='private', content={'quick_replies': ['then']})
    else:
        row = await persist_agent_message_async(bot, 'result', 'first', quick_replies=['then'], final_reply=True)
    mid = row['id']
    private = target in ('discarded', 'assistant')
    if target == 'discarded':
        context_return.switch(engine, SID, point, save_present=False)
    elif target == 'newer':
        await persist_agent_message_async(bot, 'result', 'other', final_reply=True)
    elif target == 'pending':
        assert (await asyncio.to_thread(_post, mid, held=held, key='pending')).status_code == 202
    if private:
        bound = await asyncio.to_thread(_post, mid, tap=True, held=held, key='bound')
        assert bound.status_code == 404 and bound.get_json()['answer']['outcome'] == 'not_found'
    response = await asyncio.to_thread(_post, mid, tap='legacy', held=held)
    assert response.status_code == 202 and len(queue) == (2 if target == 'pending' else 1)
    if private:
        assert 'answer' not in response.get_json()
        with engine.connect() as conn:
            payload = deliveries.delivery_payload(deliveries.get_delivery(conn, queue[-1]))
            assert payload['text'] == 'then' and 'quick_reply_for' not in payload['metadata']
            assert not conn.exec_driver_sql('SELECT 1 FROM message_answer_operations WHERE delivery_id=?', (queue[-1],)).first()
            assert not conn.exec_driver_sql('SELECT 1 FROM message_revision_splits WHERE answered_message_id=?', (mid,)).first()
        assert not (await _input(engine, queue))[0].replies


@pytest.mark.parametrize('later', [False, True])
async def test_never_revised_tap_keeps_pending_and_newer_fences(bot, queue, later):
    """No attribution line for @1: a stale Yes must not answer the next question."""
    engine = get_cached_sqlite_engine()
    _put(engine, True)
    item = await persist_agent_message_async(bot, 'result', 'first', quick_replies=['then'], final_reply=True)
    if later:
        await persist_agent_message_async(bot, 'result', 'other', final_reply=True)
    else:
        assert (await asyncio.to_thread(_post, item['id'], held=1, key='pending')).status_code == 202
    response = await asyncio.to_thread(_post, item['id'], held=1, tap=True)
    assert response.status_code == 409 and response.get_json()['answer']['outcome'] == 'stale'
    assert len(queue) == (0 if later else 1)


async def test_unfrozen_older_withdrawal_does_not_claim_held_words_remain(bot, question, queue):
    engine, mid = question
    with engine.begin() as conn:
        body = json.dumps(dict(kind='result', revision=3, withdrawn=True, text=''))
        conn.exec_driver_sql('UPDATE message_revisions SET display_json=? WHERE message_id=? AND revision=3', (body, mid))
        conn.exec_driver_sql("UPDATE messages SET content_json=?, content_text='' WHERE id=?", (body, mid))
    await persist_agent_message_async(bot, 'result', 'next', final_reply=True)
    assert (await asyncio.to_thread(_post, mid)).status_code == 202
    fact, = (await _input(engine, queue))[0].replies
    assert fact.case == 'stale_older' and not fact.slots['split']



@pytest.mark.parametrize('held, newer', [(3, None), (2, 3), (None, None)])
async def test_a_tap_brings_the_line_only_from_an_older_version(question, queue, held, newer):
    engine, mid = question
    assert (await asyncio.to_thread(_post, mid, held=held, tap=True, text='now' if held == 3 else 'then')).status_code == 202
    lines = [line for line in (await _input(engine, queue))[1] if 'evision' in line]
    assert len(lines) == bool(newer) and all('a tap on a button of revision 2 ' in line and 'Revision 3 is newer' in line for line in lines)


def test_reply_formatter_supplied_cases():
    from core.revision_reply_lines import render

    cases = json.loads((Path(__file__).parent / 'fixtures' / 'revision_reply.json').read_text())
    for item in cases['fixtures']:
        for variant, expected in item['expected'].items():
            assert [render(member['case'], member['slots'], variant, item.get('include_time_info', True))
                    for member in item['members']] == expected, (item['name'], variant)
