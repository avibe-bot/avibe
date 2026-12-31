"""A sync read is a conversation read by the same person, not a second ACL."""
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
