"""PR1 verified storage, not the bytes a second device receives after a rewrite.

Exercise real file-backed reads. Seed the future command's display UPDATE, never
its public projection. Push, commit and answer writers run without a fake store.
"""
import asyncio
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import event

from core.message_mirror import persist_agent_message_async
from storage import messages_service as messages
from storage.db import get_cached_sqlite_engine
from tests.test_revise_latest import _put, bot, isolated_state  # noqa: F401
from tests.test_revision_owner import _post, queue, question  # noqa: F401
from tests.ui_server_test_helpers import csrf_headers

SID = 'ses_main'
STAMP = '2026-12-22T14:20:00.000000Z'
FIELDS = {'revision', 'revised_at', 'withdrawn', 'seen_revision', 'revision_successor'}


def _change(conn, mid, number=2, *, text='current words', **extra):
    body = dict(kind='result', text=text, revision=number, revised_at=STAMP, withdrawn=not text,
                model={'private': 'model original'}, **extra)
    if text:
        body['quick_replies'] = ['new label']
    conn.exec_driver_sql('''UPDATE messages SET content_json=?,content_text=?,updated_at=?,
        read_at=CASE WHEN ?='' THEN coalesce(read_at,?) ELSE read_at END WHERE id=?''',
        (json.dumps(body), text, STAMP, text, STAMP, mid))


@pytest.fixture
async def display(bot, monkeypatch):
    engine = get_cached_sqlite_engine()
    _put(engine, True)
    monkeypatch.setattr('core.web_push_notifications.maybe_notify_inbox_message', lambda *_: None)
    first = await persist_agent_message_async(bot, 'result', 'previous', final_reply=True)
    item = await persist_agent_message_async(bot, 'result', 'obsolete words', final_reply=True)
    return engine, first['id'], item['id']


async def test_receipt_is_versioned_on_first_live_publication_not_just_after_refetch(bot, monkeypatch):
    from core.inbox_events import bus

    engine = get_cached_sqlite_engine()
    _put(engine, True)
    pushes, events = [], []
    monkeypatch.setattr('core.web_push_notifications.maybe_notify_inbox_message', lambda *args: pushes.append(args))
    monkeypatch.setattr(bus, 'publish', lambda key, data: events.append((key, data)))
    item = await persist_agent_message_async(bot, 'result', 'original', final_reply=True)
    row, = [data for key, data in events if key == 'message.new']
    card, = [data for key, data in events if key == 'inbox.session.updated']
    assert len(pushes) == 1
    assert row['revision'] == card['revision'] == 1 and card['message_id'] == item['id']
    assert row['revised_at'] is row['seen_revision'] is None and 'revising' not in row
    assert not row['withdrawn'] and FIELDS.isdisjoint(row['content'])


@pytest.mark.parametrize('projection', ['receipt', 'inbox'])
@pytest.mark.parametrize('whole_rollback', [False, True])
async def test_projection_read_fault_cannot_publish_a_rolled_back_reply(bot, monkeypatch, projection, whole_rollback):
    """The two setting reads after receipt are optional only while the reply survives."""
    import sqlite3
    from core.inbox_events import bus
    from storage import message_revisions

    engine = get_cached_sqlite_engine()
    _put(engine, True)
    reads, errors, events, pushes = [], [], {}, []
    enabled = message_revisions.enabled

    def read(conn):
        reads.append('receipt' if not reads else 'inbox')
        if reads[-1] == projection:
            if whole_rollback:
                conn.connection.driver_connection.rollback()
            raise sqlite3.OperationalError('disk I/O error')
        return enabled(conn)

    monkeypatch.setattr(message_revisions, 'enabled', read)
    monkeypatch.setattr(bus, 'publish', lambda key, data: events.update({key: data}))
    monkeypatch.setattr('core.web_push_notifications.maybe_notify_inbox_message', lambda *args: pushes.append(args))
    row = await persist_agent_message_async(bot, 'result', 'ordinary', final_reply=True, error_sink=errors)
    assert projection in reads
    with engine.connect() as conn:
        stored = conn.exec_driver_sql('SELECT id FROM messages WHERE session_id=? AND content_text=?',
                                      (SID, 'ordinary')).scalar_one_or_none()
    if whole_rollback:
        assert row is None and stored is None and errors
        assert not events and not pushes
    else:
        assert not errors and stored == row['id'] == events['message.new']['id'] and len(pushes) == 1
        missing, present = (row, events['inbox.session.updated'])
        if projection == 'inbox':
            missing, present = present, missing
        assert FIELDS.isdisjoint(missing) and present['revision'] == 1


async def test_windows_find_inbox_and_disabled_stream_share_public_fields(display):
    from vibe.ui_server import app, _workbench_payload_for_delivery
    from vibe.authorization import instance_owner_context

    engine, first, mid = display
    with engine.begin() as conn:
        _change(conn, mid, seen_revision=1, revising='private', revising_until=STAMP,
                frozen_from='private-origin', attempt_fence='private-fence')
    client = app.test_client()
    path = f'/api/sessions/{SID}/messages'
    held = None
    for on in (True, False):
        if not on:
            _put(engine, False)
        rows = [client.get(path + suffix).get_json()['messages'][-1]
                for suffix in ('?tail=1', '?around_id=' + mid, '?after_id=' + first)]
        hit, = client.get(path + '/find?q=current').get_json()['matches']
        with engine.connect() as conn:
            card = messages.get_inbox_session(conn, SID)
            row = messages.get_message(conn, mid)
        assert card['preview_message_id'] == mid
        held = held or json.dumps({'type': 'message.updated', 'data': row})
        frame = json.loads(_workbench_payload_for_delivery(instance_owner_context(), 'message.updated', held))['data']
        for value in [*rows, card, hit, row, frame]:
            assert not FIELDS.intersection(value.get('content', {}))
            assert not any(s in json.dumps(value) for s in ('model original', 'private-origin', 'private-fence', 'revising_until'))
            if on:
                assert value.get('message_id', value.get('id')) == mid
                assert value['revision'] == 2 and value['revised_at'] == STAMP and value['seen_revision'] == 1
                assert not value['withdrawn']
                assert 'revising' not in value and 'revising' not in value.get('content', {})
            else:
                assert FIELDS.isdisjoint(value)
    # A second change while the frame was queued must not appear as unversioned old text.
    with engine.begin() as conn:
        _change(conn, mid, 3, text='')
    assert _workbench_payload_for_delivery(instance_owner_context(), 'message.updated', held) is None


async def test_preview_skips_only_twenty_predecessors_without_reranking(display):
    engine, first, mid = display
    with engine.begin() as conn:
        before = messages.get_inbox_session(conn, SID)
        _change(conn, mid, text='')
        card = messages.get_inbox_session(conn, SID)
        assert card['preview_text'] == 'previous' and card['message_id'] == first
        assert card['summary'] == {'text': 'previous'} and card['preview_message_id'] == first
        assert card['last_activity_at'] == before['last_activity_at'] and card['preview_at'] != before['preview_at']
        assert card['unread_count'] == before['unread_count'] - 1
        for i in range(20):
            item = messages.append(conn, scope_id=None, session_id=SID, platform='avibe', author='agent',
                                   source='agent', message_type='result', text='next')
            _change(conn, item['id'], text='')
            if i == 18:
                assert messages.get_inbox_session(conn, SID)['preview_text'] == 'previous'
        card = messages.get_inbox_session(conn, SID)
        assert card['preview_text'] == '' and card['preview_at'] is None and 'message_id' not in card
        assert card['summary'] is None and card['preview_message_id'] is None
        assert messages.get_message(conn, mid)['withdrawn']


@pytest.mark.parametrize('enabled', [True, False])
async def test_seen_only_leaves_this_and_later_unread_replies_unread(display, enabled, monkeypatch):
    """An observation is not a read cursor; even an invalid until ID must be ignored."""
    from vibe.ui_server import app
    from vibe.sse_broker import broker

    engine, mid, later = display
    with engine.begin() as conn:
        _change(conn, mid)
    _put(engine, enabled)
    client = app.test_client()
    events = []
    monkeypatch.setattr(broker, 'publish', lambda *args: events.append(args))
    path = f'/api/sessions/{SID}/mark-read'
    for seen, cursor in (([], 'missing'), ([{'message_id': mid, 'revision': 2}], later)):
        response = client.post(path, json={'seen_revisions': seen, 'mark_read': False, 'until_message_id': cursor},
                               headers=csrf_headers(client))
        assert response.status_code == 200
        result = response.get_json()
        assert type(result['updated']) is int and result['updated'] == 0
        assert result['unread_by_session'][SID] == 2 and not events
    with engine.connect() as conn:
        row = messages.get_message(conn, mid)
        assert row['read_at'] is messages.get_message(conn, later)['read_at'] is None
        assert row.get('seen_revision') == (2 if enabled else None)
    # An integer 0 is not a JSON boolean, nor is the string "false".
    assert client.post(path, json={'mark_read': 0}, headers=csrf_headers(client)).get_json()['updated'] == 2


async def test_seen_is_a_bounded_max_even_when_already_read(display, monkeypatch):
    from vibe.ui_server import app
    from vibe.sse_broker import broker

    from tests.test_read_only_query_recall import _session

    engine, first, mid = display
    with engine.begin() as conn:
        _session(conn.connection, 'ses_other', 'Other', STAMP)
        foreign = messages.append(conn, scope_id=None, session_id='ses_other', platform='avibe', author='agent',
                                  source='agent', message_type='result', text='other')['id']
        _change(conn, foreign)
        _change(conn, mid, 4)
        messages.mark_session_read(conn, SID)
        before = messages.get_message(conn, mid)
    client = app.test_client()
    events, trace = [], []
    monkeypatch.setattr(broker, 'publish', lambda *args: events.append(args))

    def capture(conn, cursor, sql, args, *rest):
        if 'seen_revision' in sql and sql.lstrip().upper().startswith('UPDATE'):
            trace.append((sql, args))

    def mark(items):
        response = client.post(f'/api/sessions/{SID}/mark-read', json={'seen_revisions': items}, headers=csrf_headers(client))
        assert response.get_json()['updated'] == 0

    event.listen(engine, 'before_cursor_execute', capture)
    try:
        mark([{'message_id': mid, 'revision': 4}] * 21)
        assert not trace
        mark([{'message_id': mid, 'revision': n} for n in (3, 99, True, 2 ** 65, '4', 1)] +
             [{'message_id': key, 'revision': 1} for key in ('unknown', first, foreign)])
        mark([{'message_id': mid, 'revision': 2}])
        with engine.connect() as conn:
            after = messages.get_message(conn, mid)
            assert after['seen_revision'] == 3 and messages.get_message(conn, first)['seen_revision'] is None
            assert (after['read_at'], after['updated_at']) == (before['read_at'], before['updated_at'])
            assert conn.exec_driver_sql("SELECT json_extract(content_json,'$.seen_revision') FROM messages WHERE id=?",
                                        (foreign,)).scalar_one() is None
            assert trace and len(trace) <= 7
            for sql, args in trace:
                plan = [step[3] for step in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + sql, args)]
                assert any('SEARCH messages' in step and 'id=?' in step for step in plan), plan
        _put(engine, False)
        trace.clear()
        mark([{'message_id': mid, 'revision': 4}])
        assert not events and not trace
    finally:
        event.remove(engine, 'before_cursor_execute', capture)


async def test_dirty_index_and_find_never_recall_old_display(display):
    """A stale FTS hit is only a candidate. The replacement must match before drain too."""
    from tests.test_message_search_index import drain

    engine, _, mid = display
    drain(engine)
    for revision, text in [(2, 'replacement'), (3, '')]:
        with engine.begin() as conn:
            _change(conn, mid, revision, text=text)
        with engine.connect() as conn:
            for needle in ('obsolete', 'replacement', 'model original'):
                expected = int(text == needle)
                assert messages.find_in_session(conn, session_id=SID, query=needle)['total'] == expected
                assert messages.search_messages(conn, query=needle, include_visible_bots=True)['total'] == expected
        drain(engine)


async def test_projection_query_budget_and_preview_index(display):
    """An unstamped window never reads settings; many stamped rows share a single lookup."""
    engine, _, mid = display
    trace = []

    def capture(conn, cursor, sql, args, *rest):
        trace.append((sql, args))

    with engine.begin() as conn:
        event.listen(conn, 'before_cursor_execute', capture)
        messages.list_session_messages(conn, session_id=SID, around_id=mid)
        assert sum('experimental.topic-list' in args for _, args in trace) == 1
        conn.exec_driver_sql("UPDATE messages SET content_json=json_remove(content_json, '$.revision') WHERE session_id=?", (SID,))
        trace.clear()
        messages.list_session_messages(conn, session_id=SID, around_id=mid)
        assert not any('experimental.topic-list' in args or 'message_revisions' in sql for sql, args in trace)
        _change(conn, mid, text='')
        trace.clear()
        messages.get_inbox_session(conn, SID)
        event.remove(conn, 'before_cursor_execute', capture)
        sql, args = next((sql, args) for sql, args in trace if 'previous_preview' in sql)
        steps = [row[3] for row in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + sql, args)]
        # Admission stamp, preview id and independent bounded withdrawal
        # windows for full preview and visible words (different detail filters).
        assert sum('SEARCH' in s and 'ix_messages_inbox_agent_reply' in s for s in steps) == 4, steps
        assert not any('SCAN messages' in s for s in steps)


@pytest.mark.parametrize('controller', [True, False])
async def test_updates_after_commit_only_and_failure_never_retries_write(display, controller, monkeypatch):
    """Savepoint rollback, outer rollback, a stale effect and a deleted target must all be silent."""
    from core import inbox_events, revision_events
    from storage.background import run_update_event_transaction
    from vibe.sse_broker import broker

    engine, first, mid = display
    events = []
    monkeypatch.setattr(inbox_events, 'is_controller_process', lambda: controller)
    monkeypatch.setattr(inbox_events.bus if controller else broker, 'publish', lambda key, data: events.append((key, data)))
    with pytest.raises(RuntimeError):
        with run_update_event_transaction(engine) as conn:
            _change(conn, mid)
            revision_events.defer(conn, SID, mid, revision=2)
            raise RuntimeError('abort')
    with run_update_event_transaction(engine) as conn:
        conn.exec_driver_sql('BEGIN IMMEDIATE')
        savepoint = conn.begin_nested()
        _change(conn, mid)
        revision_events.defer(conn, SID, mid, revision=2)
        savepoint.rollback()
    assert not events
    with run_update_event_transaction(engine) as conn:
        _change(conn, mid)
        revision_events.defer(conn, SID, mid, revision=2)
        assert not events
    assert [key for key, _ in events] == ['message.updated', 'inbox.session.updated']
    assert events[0][1]['revision'] == events[1][1]['revision'] == 2
    assert events[0][1]['text'] == events[1][1]['preview_text'] == 'current words'
    events.clear()
    with run_update_event_transaction(engine) as conn:
        _change(conn, mid, 3, text='')
        revision_events.defer(conn, SID, mid, revision=3, consumed_unread=True)
    revision_events.publish(engine, SID, mid, revision=2)
    assert [key for key, _ in events] == ['message.updated', 'inbox.session.updated', 'inbox.unread.changed']
    assert events[0][1]['withdrawn'] and events[1][1]['preview_text'] == 'previous' and events[2][1]['delta'] == -1
    with run_update_event_transaction(engine) as conn:
        conn.exec_driver_sql('DELETE FROM messages WHERE id=?', (mid,))
        revision_events.defer(conn, SID, mid, revision=3)
    assert len(events) == 3

    def failed(*args):
        raise RuntimeError('disconnected')

    monkeypatch.setattr(inbox_events.bus if controller else broker, 'publish', failed)
    with run_update_event_transaction(engine) as conn:
        _change(conn, first)
        revision_events.defer(conn, SID, first, revision=2)
    with engine.connect() as conn:
        assert messages.get_message(conn, first)['text'] == 'current words'


@pytest.mark.parametrize('path', ['accept', 'retire', 'repair'])
async def test_web_restore_then_one_committed_split_event(question, queue, monkeypatch, path):
    """The Web reservation and controller acceptance have different buses and transactions."""
    from core import inbox_events
    from core.session_turns import SessionTurnManager
    from modules.im import MessageContext
    from storage import message_deliveries as deliveries, revision_replies
    from storage.background import run_update_event_transaction
    from vibe.sse_broker import broker

    engine, mid = question
    web, controller, pushes = [], [], []
    monkeypatch.setattr('core.web_push_notifications.maybe_notify_inbox_message', lambda *args: pushes.append(args))
    monkeypatch.setattr(inbox_events, 'is_controller_process', lambda: False)
    monkeypatch.setattr(broker, 'publish', lambda key, data: web.append((key, data)))
    assert (await asyncio.to_thread(_post, mid)).status_code == 202
    update, = [data for key, data in web if key == 'message.updated']
    assert update['revision'] == 4 and update['text'] == 'held' and 'frozen_from' not in str(update)
    assert any(key == 'inbox.session.updated' and data['preview_text'] == 'held' for key, data in web)
    did, = queue
    monkeypatch.setattr(inbox_events, 'is_controller_process', lambda: True)
    monkeypatch.setattr(inbox_events.bus, 'publish', lambda key, data: controller.append((key, data)))
    if path == 'retire':
        with run_update_event_transaction(engine) as conn:
            assert deliveries.retire_queued(conn, SID, did)
            assert not controller
    else:
        turn = deliveries.new_turn_id()
        with engine.begin() as conn:
            deliveries.claim_start_batch(conn, turn_id=turn, session_id=SID, backend='vibey', dispatch_text='then',
                                         deliveries=[deliveries.get_delivery(conn, did)])
            if path == 'repair':
                conn.exec_driver_sql("""CREATE TRIGGER defer_split BEFORE UPDATE OF successor_id ON message_revision_splits
                    BEGIN SELECT RAISE(ABORT,'defer'); END""")
        manager = SessionTurnManager(SimpleNamespace(_session_id_from_context=lambda context: SID))
        monkeypatch.setattr(manager, '_active_identity', lambda *_: (turn, 'native'))
        context = MessageContext('owner', SID, 'avibe', platform_specific={'turn_token': turn})
        manager.on_native_start(context, backend='vibey', runtime_key='runtime', runtime_turn_id='token')
        if path == 'repair':
            assert not any(key == 'message.new' and data['type'] == 'output' for key, data in controller)
            with engine.begin() as conn:
                conn.exec_driver_sql('DROP TRIGGER defer_split')
    for _ in range(2):
        revision_replies.maintain(engine)
    rows = [data for key, data in controller if key == 'message.new']
    assert [row['type'] for row in rows] == (['output'] if path == 'retire' else ['user', 'output'])
    assert rows[-1]['text'] == 'newer' and rows[-1]['read_at'] and not pushes
    assert rows[-1]['revision_successor'] is True and FIELDS.isdisjoint(rows[-1]['content'])
    assert all('revision_successor' not in row for row in [update, *rows[:-1]])
    assert '_revision_replies' not in str(rows) and not any(key == 'inbox.unread.changed' for key, _ in controller)
    assert any(key == 'inbox.session.updated' and data['preview_text'] == 'newer' for key, data in controller)
    if path != 'accept':
        return

    # This is a permanent row identity, not a switch-gated revision coordinate.
    from vibe.authorization import AuthorizationContext
    from vibe.ui_server import _workbench_payload_for_delivery

    output = rows[-1]
    held = json.dumps({'type': 'message.new', 'data': output})
    with engine.begin() as conn:
        ordinary = messages.append(conn, scope_id=None, session_id=SID, platform='avibe', author='agent',
                                   source='agent', message_type='output', text='also newer')
    for role, enabled in [('viewer', True), ('owner', False)]:
        _put(engine, enabled)
        context = AuthorizationContext(instance_role=role)
        with engine.connect() as conn:
            reads = []
            event.listen(conn, 'before_cursor_execute', lambda c, cur, sql, args, *_: reads.append(sql))
            single = messages.get_message(conn, output['id'])
            successor_reads, reads = reads, []
            messages.get_message(conn, ordinary['id'])
            assert reads == successor_reads
            page = messages.list_session_messages(conn, session_id=SID, authorization_context=context)['messages']
            hits = messages.find_in_session(conn, session_id=SID, query='newer', authorization_context=context)['matches']
        frame = json.loads(_workbench_payload_for_delivery(context, 'message.new', held))['data']
        assert [hit for hit in hits if 'revision_successor' in hit] == [
            {'message_id': output['id'], 'count': 1, 'revision_successor': True, 'number': single['number']}]
        assert [row['id'] for row in page if 'revision_successor' in row] == [output['id']]
        assert any(row['id'] == ordinary['id'] for row in page)
        for item in (single, frame, next(row for row in page if row['id'] == output['id'])):
            assert item['revision_successor'] is True and FIELDS.isdisjoint(item['content'])
