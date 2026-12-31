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
    config, ids, engine, alice = rooms
    sid, hidden = ids['session_a'], ids['session_b']
    identity = _get(alice, '/api/session').get_json()
    page = _pull(alice, limit=1)
    assert page['reader'] == identity['author_id'] and page['access_digest'] == identity['access_digest']
    assert page['instance_role'] == 'viewer'
    resume = page['resume_cursor']
    assert page['has_more'] and page['snapshot_after']
    bob = _remote_client(config, role='viewer', email='bob@example.com')
    assert _pull(bob, snapshot_after=page['snapshot_after'])['reset']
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


def test_LSYNC_002_003_014_move_narrow_and_grant_without_a_room_write(rooms):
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
    assert granted['access_digest'] != before['access_digest']
    assert set(c['session_id'] for c in _pull(alice)['changes']) >= {sid, ids['session_b']}
    with engine.begin() as conn:
        project_access_service.apply_project_access_intent(conn, {**_intent(ids['project_b'], 'bob@example.com'), 'revision': 3})
    assert _visible(alice, [sid, ids['session_b']]).get_json()['session_ids'] == []


def test_LSYNC_005_archive_restore_and_room_scoped_reset(rooms):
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
    _, ids, engine, alice = rooms
    sid = ids['session_a']
    tail = _get(alice, f'/api/sessions/{sid}/messages?tail=1').get_json()
    start = f"{tail['incarnation']}.{tail['sync_seq']}"
    assert tail['reader'] == _get(alice, '/api/session').get_json()['author_id']
    with engine.begin() as conn:
        def add(kind):
            return messages_service.append(conn, session_id=sid, scope_id=None, platform='avibe',
                                           message_type=kind, author='agent', text=kind)['id']
        silent = add('assistant')
        visible = add('result')
    first = _since(alice, sid, start, limit=1).get_json()
    assert first['has_more'] and not first['changes'] and silent not in str(first)
    second = _since(alice, sid, first['next_cursor']).get_json()
    assert second['reader'] == tail['reader'] and second['changes'][0]['message_id'] == visible
    expected = _get(alice, f'/api/sessions/{sid}/messages?tail=1').get_json()
    assert second['changes'][0]['message'] == next(r for r in expected['messages'] if r['id'] == visible)
    with engine.begin() as conn:
        conn.exec_driver_sql('UPDATE messages SET session_id=? WHERE id=?', (ids['session_b'], visible))
    removed = _since(alice, sid, second['next_cursor']).get_json()
    change, = removed['changes']
    assert change['op'] == 'remove' and change['message_id'] == visible and ids['session_b'] not in str(removed)
    with engine.begin() as conn:
        conn.exec_driver_sql('UPDATE sync_state SET floor_seq=?', (tail['sync_seq']+1,))
    assert _since(alice, sid, start).get_json()['reset']
    assert _pull(alice, cursor=start)['reset']
    assert _pull(alice, cursor='another.1')['reset']
    assert _pull(alice, cursor=tail['incarnation'] + '.9999999999')['reset']


def test_LSYNC_004_partner_rooms_private_empty_and_an_offline_downgrade(rooms):
    """A roster or details change needs no message write. The next check must tell the page before replay."""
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
        assert detail['id'] in str(_since(manager, sid, listing['next_cursor']).get_json())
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


def test_LSYNC_011_events_keep_the_sequence_of_their_own_words_and_projection(rooms, monkeypatch):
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
    assert original['seq'] < changed['seq'] == page['changes'][0]['seq']
    context = instance_owner_context()
    for name, data in [('message.new', original), ('message.updated', changed),
                       ('session.activity', {'session_id': sid, 'event': 'updated'})]:
        payload = json.dumps({'type': name, 'data': data})
        delivered = json.loads(ui_server._workbench_payload_for_delivery(context, name, payload))['data']
        assert delivered['seq'] == (original if name == 'message.new' else changed)['seq']

    def unavailable(*_):
        raise RuntimeError('No sequence hint')

    monkeypatch.setattr('storage.room_journal.stamp_activity', unavailable)
    ordinary = json.loads(ui_server._workbench_payload_for_delivery(context, name, payload))['data']
    assert ordinary['project_id'] == ids['project_a'] and ordinary['sorted_at']
    assert ordinary == {key: value for key, value in delivered.items() if key != 'seq'}


def test_LSYNC_004_page_access_has_no_per_room_queries(rooms):
    """A page shares a single roster and policy projection, even across many topics."""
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
            page = Pull(conn, context, 'reader').visible(held)
            assert page['room_access'] == expected
            assert len(queries) <= 9, len(queries)
            queries.clear()
            snapshot = Pull(conn, context, 'reader').sessions(None, None, 200)
            assert set(held).issubset(c['session_id'] for c in snapshot['changes'])
            assert len(queries) <= 23, len(queries)


def test_LSYNC_017_pages_and_event_tags_seek_by_their_own_key(rooms):
    from storage import room_journal, room_sync

    _, ids, engine, _ = rooms
    sid = ids['session_a']
    with engine.connect() as conn:
        for sql, params, key in (
            (room_sync._GLOBAL, (1, 10), 'INTEGER PRIMARY KEY'),
            (room_sync._SNAPSHOT, (sid, 10), 'sqlite_autoindex_agent_sessions_1'),
            (room_sync._SCOPED, (sid, 1, 10), 'ix_sync_session_seq'),
            (room_journal._MESSAGE_SEQ, (sid, 'mid', 'user'), 'ix_sync_latest'),
            (room_journal._ROOM_SEQ, (sid,), 'ix_sync_session_seq'),
        ):
            plan = [r[-1] for r in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + sql, params)]
            assert any('SEARCH' in r and key in r for r in plan) and not any('TEMP B-TREE' in r for r in plan), plan
