"""A sync read is a conversation read by the same person, not a second ACL."""
import json
from urllib.parse import urlencode

import pytest

from storage import messages_service, project_access_service
from storage.db import create_sqlite_engine
from storage.room_journal import invalidate_history
from tests.test_ui_project_access import REMOTE_ORIGIN, REMOTE_PEER, _get, _intent, _remote_client, _setup_state
from tests.ui_server_test_helpers import csrf_headers


@pytest.fixture
def rooms(tmp_path, monkeypatch):
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    config, ids = _setup_state(tmp_path)
    engine = create_sqlite_engine()
    try:
        yield config, ids, engine, _remote_client(config, role='viewer', email='alice@example.com')
    finally:
        engine.dispose()


def _visible(client, ids, *, csrf=True):
    return client.post('/api/sync/visible', base_url=REMOTE_ORIGIN, environ_base=REMOTE_PEER,
                       headers=csrf_headers(client, REMOTE_ORIGIN) if csrf else {}, json={'session_ids': ids})


def _pull(client, **params):
    result = _get(client, '/api/sync/sessions?' + urlencode(params))
    assert result.status_code == 200, result.get_json()
    return result.get_json()


def _since(client, sid, cursor, **params):
    return _get(client, f'/api/sessions/{sid}/changes?' + urlencode(dict(since=cursor, **params)))


def test_LSYNC_001_009_017_snapshot_and_incremental_only_name_current_readable_rooms(rooms):
    """LSYNC-001, LSYNC-009, LSYNC-017: snapshot and incremental only name current readable rooms."""
    config, ids, engine, alice = rooms
    sid, hidden = ids['session_a'], ids['session_b']
    from storage.workbench_sessions_service import create_session
    with engine.begin() as conn:
        create_session(conn, scope_id=project_access_service.project_scope_id(ids['project_a']), agent_backend='codex')
    identity = _get(alice, '/api/session').get_json()
    page = _pull(alice, limit=1)
    assert page['reader'] == identity['author_id'] and page['access_digest'] == identity['access_digest']
    assert page['instance_role'] == 'viewer'
    resume = page['resume_cursor']
    assert page['has_more'] and page['snapshot_after']
    bob = _remote_client(config, role='viewer', email='bob@example.com')
    assert _pull(bob, snapshot_after=page['snapshot_after'])['reset']
    assert _pull(bob, cursor=resume)['reset']
    assert _pull(alice, cursor=page['snapshot_after'])['reset']
    assert _pull(alice, snapshot_after=resume)['reset']
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE agent_sessions SET title='changed' WHERE id=?", (sid,))
        conn.exec_driver_sql("UPDATE agent_sessions SET title='invisible' WHERE id=?", (hidden,))
    seen = []
    for _ in range(20):
        seen.extend(c['session_id'] for c in page['changes'])
        assert hidden not in str(page) and page['resume_cursor'] == resume
        if not page['has_more']:
            break
        page = _pull(alice, snapshot_after=page['snapshot_after'], limit=1)
    assert page['next_cursor'] == resume and seen.count(sid) == 1 and ids['unscoped'] not in seen
    page = _pull(alice, cursor=resume)
    assert [c['session']['title'] for c in page['changes']] == ['changed']
    assert hidden not in str(page) and not page['has_more']
    assert not _pull(alice, cursor=page['next_cursor'])['changes']
    assert _since(alice, hidden, resume).status_code == 404
    assert _visible(alice, [sid], csrf=False).status_code == 403
    assert _visible(alice, [sid] * 501).status_code == 400
    visible = _visible(alice, [hidden, sid, 'unknown']).get_json()
    assert visible['session_ids'] == [sid] and list(visible['room_access']) == [sid]
    assert visible['reader'] == page['reader'] and hidden not in str(visible)


@pytest.mark.parametrize('role', ['owner', 'member', 'viewer'])
def test_LSYNC_001_private_writes_do_not_change_page_counts_or_reveal_offsets(rooms, role):
    """LSYNC-001: private writes do not change page counts or reveal offsets."""
    # Compare all three routes, both existing reads and the actual delivery boundary.
    from vibe import ui_server
    from vibe.authorization import AuthorizationContext

    config, ids, engine, _ = rooms
    client = _remote_client(config, role=role, email='alice@example.com')
    from tests.two_rooms import open_conversation
    sid, private = ids['session_a'], open_conversation('main')
    # An unavailable partner is hidden even from an owner and, unlike an
    # unopened private draft, can have real messages and message events.
    with engine.begin() as conn:
        conn.exec_driver_sql('UPDATE agents SET enabled=0 WHERE id=(SELECT agent_id FROM agent_sessions WHERE id=?)',
                             (private,))
    cursor = _pull(client)['next_cursor']

    def answers():
        return [_pull(client, cursor=cursor, limit=1), _since(client, sid, cursor, limit=1).get_json(),
                _visible(client, [sid, private]).get_json(),
                *[_get(client, f'/api/sessions/{sid}/{route}').get_json() for route in ('bootstrap', 'messages')]]

    silent = answers()
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE agent_sessions SET title='private planted words' WHERE id=?", (private,))
        messages_service.append(conn, session_id=private, scope_id=None, platform='avibe', author='agent',
                                message_type='result', text='private planted words')
    busy = answers()
    assert not busy[0]['has_more'] and not busy[0]['changes']
    for left, right in zip(silent, busy):
        assert 'private planted words' not in str(right) and private not in str(right)
        assert not {'floor_seq', 'sync_seq', 'last_seq', 'seq'}.intersection(right)
        for field in ('sync_cursor', 'next_cursor'):
            if field in right:
                a, b = left.pop(field), right.pop(field)
                assert a != b and len(a) == len(b) == len(cursor)
        assert left == right
    context = AuthorizationContext(is_remote=True, instance_role=role, subject='alice', email='alice@example.com')
    for name in ('message.new', 'message.updated', 'session.activity'):
        payload = json.dumps({'type': name, 'data': {'session_id': private, 'event': 'updated',
                                                     'type': 'result', 'text': 'private planted words'}})
        assert ui_server._workbench_payload_for_delivery(context, name, payload) is None


def test_LSYNC_002_003_014_move_narrow_and_grant_without_a_room_write(rooms):
    """LSYNC-002, LSYNC-003, LSYNC-014: move narrow and grant without a room write."""
    _, ids, engine, alice = rooms
    sid = ids['session_a']
    before = _pull(alice)
    with engine.begin() as conn:
        conn.exec_driver_sql('UPDATE agent_sessions SET scope_id=? WHERE id=?',
                             (project_access_service.project_scope_id(ids['project_b']), sid))
    assert _visible(alice, [sid]).get_json()['session_ids'] == []
    assert not _pull(alice, cursor=before['next_cursor'])['changes']
    with engine.begin() as conn:
        project_access_service.apply_project_access_intent(conn, {**_intent(ids['project_b'], 'alice@example.com'), 'revision': 2})
    granted = _pull(alice, cursor=before['next_cursor'])
    assert granted['reset'] and granted['access_digest'] != before['access_digest']
    after_grant = _pull(alice)['next_cursor']
    assert set(c['session_id'] for c in _pull(alice)['changes']) >= {sid, ids['session_b']}
    with engine.begin() as conn:
        project_access_service.apply_project_access_intent(conn, {**_intent(ids['project_b'], 'bob@example.com'), 'revision': 3})
    assert _visible(alice, [sid, ids['session_b']]).get_json()['session_ids'] == []
    assert _pull(alice, cursor=after_grant)['reset']


def test_LSYNC_005_archive_restore_and_room_scoped_reset(rooms):
    """LSYNC-005: archive restore and room scoped reset."""
    _, ids, engine, alice = rooms
    sid = ids['session_a']
    page = _pull(alice)
    for status, op in [('archived', 'remove'), ('active', 'upsert')]:
        with engine.begin() as conn:
            conn.exec_driver_sql('UPDATE agent_sessions SET status=? WHERE id=?', (status, sid))
        page = _pull(alice, cursor=page['next_cursor'])
        assert [(row['session_id'], row['op']) for row in page['changes']] == [(sid, op)]
    with engine.begin() as conn:
        invalidate_history(conn, sid)
    reset = _since(alice, sid, page['next_cursor']).get_json()
    assert reset['reset'] and reset['session_id'] == sid
    assert _since(alice, sid, '0').get_json()['reset']


def test_LSYNC_010_011_015_016_change_projection_and_progress_across_silent_writes(rooms):
    """LSYNC-010, LSYNC-011, LSYNC-015, LSYNC-016: change projection and progress across silent writes."""
    _, ids, engine, alice = rooms
    sid = ids['session_a']
    tail = _get(alice, f'/api/sessions/{sid}/messages?tail=1').get_json()
    start = tail['sync_cursor']
    with engine.connect() as conn:
        head = conn.exec_driver_sql('SELECT max(seq) FROM sync_changes').scalar_one()
    assert tail['reader'] == _get(alice, '/api/session').get_json()['author_id']
    with engine.begin() as conn:
        def add(kind):
            return messages_service.append(conn, session_id=sid, scope_id=None, platform='avibe',
                                           message_type=kind, author='agent', text=kind)['id']
        silent = add('assistant')
        visible = add('result')
    second = _since(alice, sid, start, limit=1).get_json()
    assert not second['has_more'] and silent not in str(second)
    assert second['reader'] == tail['reader'] and second['changes'][0]['message_id'] == visible
    expected = _get(alice, f'/api/sessions/{sid}/messages?tail=1').get_json()
    assert second['changes'][0]['message'] == next(r for r in expected['messages'] if r['id'] == visible)
    with engine.begin() as conn:
        conn.exec_driver_sql('UPDATE messages SET session_id=? WHERE id=?', (ids['session_b'], visible))
    removed = _since(alice, sid, second['next_cursor']).get_json()
    change, = removed['changes']
    assert change['op'] == 'remove' and change['message_id'] == visible and ids['session_b'] not in str(removed)
    with engine.begin() as conn:
        conn.exec_driver_sql('UPDATE sync_state SET floor_seq=?', (head + 1,))
    assert _since(alice, sid, start).get_json()['reset']
    assert _pull(alice, cursor=start)['reset']
    assert _pull(alice, cursor='another.1')['reset']
    assert _pull(alice, cursor=tail['incarnation'] + '.9999999999')['reset']


def test_LSYNC_004_partner_rooms_private_empty_and_an_offline_downgrade(rooms):
    """LSYNC-004: A roster or details change needs no message write. The next check must tell the page before replay."""
    from tests.two_rooms import open_conversation, open_topic

    config, ids, engine, alice = rooms
    main = open_conversation('main')
    topic = open_topic(main, project_id=ids['project_a'])
    denied = open_topic(main, project_id=ids['project_b'])
    root = open_topic(main)
    private = ids['session_a']
    held = [main, topic, denied, root, private]
    manager = _remote_client(config, role='member', email='alice@example.com')
    with engine.begin() as conn:
        conn.exec_driver_sql('UPDATE agent_sessions SET metadata_json=? WHERE id=?',
                             (json.dumps({'opened_empty_by': 'remote:user-viewer-alice@example.com'}), private))
        agent = conn.exec_driver_sql('SELECT agent_id FROM agent_sessions WHERE id=?', (main,)).scalar_one()
        conn.exec_driver_sql("UPDATE agents SET metadata_json=json_set(metadata_json, '$.bot.hide_details', 0) WHERE id=?", (agent,))
    before = _visible(manager, held).get_json()
    assert set(before['session_ids']) == set(held) - {private}
    assert before['instance_role'] == 'member'
    assert _since(manager, private, '0').status_code == 404
    check = _visible(alice, held).get_json()
    assert check['instance_role'] == 'viewer' and check['access_digest'] != before['access_digest']
    assert check['session_ids'] == [main, topic, private]
    listing = _pull(alice)
    manager_cursor = _pull(manager)['next_cursor']
    rows = {row['session_id']: row for row in listing['changes']}
    assert denied not in str(listing) and root not in str(listing)
    assert _since(alice, denied, listing['next_cursor']).status_code == 404
    for sid in (main, topic):
        assert before['room_access'][sid]['details_hidden'] is False
        assert check['room_access'][sid] == {'role': 'viewer', 'details_hidden': True}
        assert rows[sid]['details_hidden'] and not rows[sid]['session']['workdir']
        with engine.begin() as conn:
            detail = messages_service.append(conn, session_id=sid, platform='avibe', scope_id=None,
                                             message_type='harness', author='harness', text='not for a viewer')
        page = _since(alice, sid, listing['next_cursor']).get_json()
        assert page['details_hidden'] and detail['id'] not in str(page) and 'not for a viewer' not in str(page)
        assert _since(manager, sid, listing['next_cursor']).get_json()['reset']
        assert detail['id'] in str(_since(manager, sid, manager_cursor).get_json())
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE agents SET metadata_json=json_set(metadata_json, '$.bot.hide_details', 1) WHERE id=?", (agent,))
    changed = _visible(manager, held).get_json()
    assert changed['access_digest'] != before['access_digest']
    assert all(changed['room_access'][sid]['details_hidden'] for sid in (main, topic))
    with engine.begin() as conn:
        conn.exec_driver_sql('UPDATE agents SET enabled=0 WHERE id=?', (agent,))
    for reader in (alice, manager):
        assert main not in _visible(reader, held).get_json()['session_ids']
        assert _since(reader, main, listing['next_cursor']).status_code == 404
        assert main not in {c['session_id'] for c in _pull(reader)['changes']}


def test_LSYNC_011_events_carry_no_journal_position_even_after_withdrawal(rooms):
    """LSYNC-011: events carry no journal position even after withdrawal."""
    from vibe import ui_server
    from vibe.authorization import instance_owner_context

    _, ids, engine, alice = rooms
    sid = ids['session_a']
    cursor = _pull(alice)['next_cursor']
    with engine.begin() as conn:
        original = messages_service.append(conn, session_id=sid, scope_id=None, platform='avibe', author='agent',
                                            message_type='result', text='words since withdrawn', content={'revision': 1})
    with engine.begin() as conn:
        conn.exec_driver_sql('UPDATE messages SET content_text=?, content_json=? WHERE id=?',
                             ('', json.dumps({'withdrawn': True, 'revision': 2}), original['id']))
        changed = messages_service.get_message(conn, original['id'])
    page = _since(alice, sid, cursor).get_json()
    assert 'words since withdrawn' not in str(page) and 'revision' not in page['changes'][0]['message']
    assert all('seq' not in row for row in (original, changed, page['changes'][0]))
    context = instance_owner_context()
    for name, data in [('message.new', original), ('message.updated', changed),
                       ('session.activity', {'session_id': sid, 'event': 'updated'})]:
        payload = json.dumps({'type': name, 'data': data})
        delivered = json.loads(ui_server._workbench_payload_for_delivery(context, name, payload))['data']
        assert 'seq' not in delivered
        if name == 'session.activity':
            assert delivered['project_id'] == ids['project_a'] and delivered['sorted_at']


def test_LSYNC_004_page_access_has_no_per_room_queries(rooms):
    """LSYNC-004: A page shares a single roster and policy projection, even across many topics."""
    from sqlalchemy import event
    from storage.room_sync import Pull
    from tests.two_rooms import open_conversation, open_topic
    from vibe.authorization import AuthorizationContext

    _, ids, engine, _ = rooms
    main = open_conversation('main')
    topic = open_topic(main, project_id=ids['project_a'])
    with engine.begin() as conn:
        held = [main]
        for n in range(8):
            for sid, source in [(f'top{n:010d}', topic), (f'ses{n:010d}', ids['session_a'])]:
                held.append(sid)
                conn.exec_driver_sql('''INSERT INTO agent_sessions
                    (id, scope_id, agent_backend, agent_variant, session_anchor, native_session_id,
                     status, visibility, metadata_json, created_at, updated_at)
                    SELECT ?, scope_id, agent_backend, agent_variant, ?, ?, status, visibility,
                           metadata_json, created_at, updated_at FROM agent_sessions WHERE id=?''', (sid, sid, sid, source))
    for role in ('owner', 'member', 'viewer'):
        context = AuthorizationContext(is_remote=True, instance_role=role, subject='alice', email='alice@example.com')
        with engine.connect() as conn:
            expected = {sid: dict(role=project_access_service.chat_visibility_role(conn, context, sid, bot_conversation=True),
                                  details_hidden=messages_service.details_hidden(conn, sid, context)) for sid in held}
            assert all(entry['role'] for entry in expected.values())
            queries = []
            event.listen(conn, 'before_cursor_execute', lambda *args: queries.append(args[2]))
            page = Pull(conn, context, 'reader', key=b'test').visible(held)
            assert page['room_access'] == expected
            assert len(queries) <= 9, len(queries)
            queries.clear()
            snapshot = Pull(conn, context, 'reader', key=b'test').sessions(None, None, 200)
            assert set(held).issubset(c['session_id'] for c in snapshot['changes'])
            assert len(queries) <= 23, len(queries)


def test_LSYNC_015_older_restore_swaps_files_without_rotating_the_journal(rooms, tmp_path):
    """LSYNC-015: LSYNC-015: a prior release can restore a copy with identical journal rows."""
    import sqlite3
    from contextlib import closing
    from storage.room_sync import Pull
    from vibe.authorization import instance_owner_context

    _, _, engine, _ = rooms
    path = tmp_path / 'copy.sqlite'
    with engine.connect() as conn, closing(sqlite3.connect(path)) as copy:
        source = Pull(conn, instance_owner_context(), 'local', key=b'test')
        cursor = source.stamp()['sync_cursor']
        conn.connection.driver_connection.backup(copy)
    restored = create_sqlite_engine(path)
    try:
        with restored.connect() as conn:
            other = Pull(conn, instance_owner_context(), 'local', key=b'test')
            assert source.position == other.position
            assert other.sessions(cursor, None, 200)['reset']
    finally:
        restored.dispose()


def test_LSYNC_015_sealed_resume_survives_reopen_but_not_repair_or_restore(rooms):
    """LSYNC-015: sealed resume survives reopen but not repair or restore."""
    from storage.room_sync import Pull
    from vibe.authorization import instance_owner_context

    _, _, engine, _ = rooms

    def page(key, cursor=None):
        with engine.connect() as conn:
            return Pull(conn, instance_owner_context(), 'local', key=key).sessions(cursor, None, 200)

    cursor = page(b'pair-one')['next_cursor']
    same = page(b'pair-one', cursor)
    assert same['changes'] == [] and same['next_cursor'] != cursor
    assert page(b'pair-two', cursor)['reset']
    assert page(b'pair-one', cursor + '!')['reset']
    with engine.begin() as conn:
        conn.exec_driver_sql('UPDATE sync_state SET incarnation=lower(hex(randomblob(16))) WHERE id=1')
    assert page(b'pair-one', cursor)['reset']


def test_LSYNC_017_sparse_reader_gets_past_a_full_budget_of_hidden_changes(rooms, monkeypatch):
    """LSYNC-017: sparse reader gets past a full budget of hidden changes."""
    from storage import room_sync

    _, ids, engine, alice = rooms
    cursor = _pull(alice)['next_cursor']
    with engine.begin() as conn:
        for sid in (ids['session_b'], ids['unscoped'], ids['session_a']):
            conn.exec_driver_sql("UPDATE agent_sessions SET title='new' WHERE id=?", (sid,))
    # Exercise the budget boundary without creating a high-volume fixture.
    monkeypatch.setattr(room_sync, '_BATCH', 1)
    monkeypatch.setattr(room_sync, '_MAX_ROWS', 2)
    page = _pull(alice, cursor=cursor, limit=1)
    assert page['has_more'] and page['changes'] == []
    final = _pull(alice, cursor=page['next_cursor'], limit=1)
    assert not final['has_more'] and [r['session_id'] for r in final['changes']] == [ids['session_a']]
    monkeypatch.setattr(room_sync, '_READ_SECONDS', 0)
    for _ in range(3):
        page = _pull(alice, cursor=cursor)
        cursor = page['next_cursor']
        if not page['has_more']:
            break
    assert not page['has_more'] and [r['session_id'] for r in page['changes']] == [ids['session_a']]


def test_LSYNC_017_pages_seek_by_their_own_key(rooms):
    """LSYNC-017: pages seek by their own key."""
    from storage import room_sync

    _, ids, engine, _ = rooms
    sid = ids['session_a']
    with engine.connect() as conn:
        for sql, params, key in (
            (room_sync._GLOBAL, (1, 10), 'INTEGER PRIMARY KEY'),
            (room_sync._SNAPSHOT, (sid, 10), 'sqlite_autoindex_agent_sessions_1'),
            (room_sync._SCOPED, (sid, 1, 10), 'ix_sync_session_seq'),
        ):
            plan = [r[-1] for r in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + sql, params)]
            assert any('SEARCH' in r and key in r for r in plan) and not any('TEMP B-TREE' in r for r in plan), plan
