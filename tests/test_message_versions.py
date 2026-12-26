"""Only a reader with a visible rewrite can read earlier words, in either room."""
import sqlite3
from datetime import datetime, timedelta

import pytest
from sqlalchemy import event

from storage import context_return, message_revisions, messages_service, restore_points, topic_list_setting
from storage.db import get_cached_sqlite_engine
from tests.test_partner_topics import management_http, partner, topic  # noqa: F401
from tests.test_restore_points import _save
from tests.test_revision_owner import _post


MAIN = 'ses_main'


def _original(conn, sid, **options):
    author = message_revisions.revision_author(conn, sid)
    row = messages_service.append(conn, session_id=sid, scope_id=None, platform='avibe', author='agent',
                                  source='agent', message_type='result', text='original', metadata={'author_agent_id': author},
                                  content={'quick_replies': ['yes', 'no']}, **options)
    assert message_revisions.receipt(conn, row, final=True, committed=False, files=False, secrets=False, author_id=author)
    return row['id']


def _edit(conn, sid, mid, revision, **content):
    assert message_revisions.change_display(conn, sid, mid, content, base=revision - 1, op_key=f'{mid}:{revision}') == revision


def _get(reader, sid, mid):
    return reader('GET', f'/api/sessions/{sid}/messages/{mid}/versions')


@pytest.mark.parametrize('room', ['main', 'topic'])
def test_versions_follow_the_readers_transcript(topic, management_http, room):
    sid = MAIN if room == 'main' else topic[0]
    with get_cached_sqlite_engine().begin() as conn:
        mid = _original(conn, sid)
        _edit(conn, sid, mid, 2, text='', withdrawn=True)
        _edit(conn, sid, mid, 3, text='original', references=[{'title': 'stale'}], frozen_from=None,
              attempt_fence='private', attachments=[{'path': '/private'}], tool_calls=['private'])
        _edit(conn, sid, mid, 4, text='current @<bot:research>', citations=[{'url': 'https://example.org'}],
              quick_replies=['now'], held_revision=1)
    for role in ('owner', 'member', 'viewer'):
        reader = management_http(role)
        rows = reader('GET', f'/api/sessions/{sid}/messages').get_json()['messages']
        live, = [r for r in rows if r['id'] == mid]
        response = _get(reader, sid, mid)
        if role == 'owner' or (role == 'member' and room == 'main'):
            assert live['revision'] == 4
        if role == 'viewer':
            assert 'revision' not in live
        # Topic membership can change independently. The visible row owns that decision.
        if 'revision' not in live:
            assert response.status_code == 404
            assert response.content == _get(reader, MAIN, 'missing').content
            continue
        assert response.status_code == 200, response.text
        result = response.get_json()
        versions = result.pop('versions')
        assert result == {'message_id': mid, 'total': 3}
        for item in versions:
            assert datetime.fromisoformat(item['at'].replace('Z', '+00:00')).utcoffset() == timedelta(0)
        assert versions[-1]['at'] == live['revised_at']
        assert [{k: v for k, v in item.items() if k != 'at'} for item in versions] == [
            dict(revision=1, text='original', content={'quick_replies': ['yes', 'no']}),
            dict(revision=3, text='original', content={}),
            dict(revision=live['revision'], text=live['text'],
                 content={k: live['content'][k] for k in ('quick_replies', 'references', 'citations')}),
        ]


def test_ten_rejected_retries_keep_only_the_partners_words_and_times(topic, management_http, monkeypatch):
    async def reject(_payload):
        return {'status_code': 500, 'body': {'error': 'rejected'}}

    monkeypatch.setattr('vibe.internal_client.dispatch_async', reject)
    engine, owner = get_cached_sqlite_engine(), management_http('owner')
    with engine.begin() as conn:
        mid = _original(conn, MAIN)
        _edit(conn, MAIN, mid, 2, text='second @<bot:research>')
        _edit(conn, MAIN, mid, 3, text='original')
    before = _get(owner, MAIN, mid).get_json()['versions']
    assert [v['text'] for v in before] == ['original', 'second @<bot:research>', 'original']
    assert before[1]['content']['references'][0]['display_name'] == 'Research'
    for _ in range(10):
        assert _post(mid, held=1).status_code == 502
    assert _get(owner, MAIN, mid).get_json() == {
        'message_id': mid, 'total': 3, 'versions': [*before[:2], {**before[2], 'revision': 23}],
    }


def test_no_mark_or_no_access_has_one_response(topic, management_http):
    owner, viewer = management_http('owner'), management_http('viewer')
    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        mid = _original(conn, MAIN)
    missing = _get(owner, MAIN, 'missing')
    assert missing.status_code == 404

    def denied(reader, sid, key):
        response = _get(reader, sid, key)
        assert (response.status_code, response.content) == (404, missing.content)

    denied(owner, MAIN, mid)  # The initial receipt alone has no mark.
    with engine.begin() as conn:
        _edit(conn, MAIN, mid, 2, text='changed')
    assert _get(owner, MAIN, mid).status_code == 200
    denied(viewer, MAIN, mid)
    denied(owner, topic[0], mid)
    denied(owner, 'missing', mid)
    with engine.begin() as conn:
        _edit(conn, MAIN, mid, 3, text='', withdrawn=True)
    denied(owner, MAIN, mid)
    with engine.begin() as conn:
        _edit(conn, MAIN, mid, 4, text='original', revision_restored=True)
    denied(owner, MAIN, mid)
    with engine.begin() as conn:
        hidden = _original(conn, MAIN, private_topic=True)
        _edit(conn, MAIN, hidden, 2, text='hidden')
        mid = _original(conn, MAIN)
        _edit(conn, MAIN, mid, 2, text='visible')
    denied(owner, MAIN, hidden)
    assert _get(owner, MAIN, mid).status_code == 200
    topic_list_setting.apply(engine, {'enabled': False})
    denied(owner, MAIN, mid)
    denied(viewer, topic[0], mid)


def test_returning_past_the_message_hides_its_history(topic, management_http):
    engine, owner = get_cached_sqlite_engine(), management_http('owner')
    with engine.begin() as conn:
        restore_points.set_enabled(conn, True)
        _original(conn, MAIN)
    point = _save(engine, MAIN)
    with engine.begin() as conn:
        mid = _original(conn, MAIN)
        _edit(conn, MAIN, mid, 2, text='later')
    assert _get(owner, MAIN, mid).status_code == 200
    context_return.switch(engine, MAIN, point, save_present=False)
    assert _get(owner, MAIN, mid).status_code == 404


def test_optional_history_fault_is_not_a_lost_snapshot(topic, management_http):
    engine, owner = get_cached_sqlite_engine(), management_http('owner')
    with engine.begin() as conn:
        mid = _original(conn, MAIN)
        _edit(conn, MAIN, mid, 2, text='changed')

    def unavailable(conn, cursor, sql, args, *_):
        if 'FROM message_revisions' in sql:
            if rollback:
                conn.connection.driver_connection.rollback()
            raise sqlite3.OperationalError('read failed')

    event.listen(engine, 'before_cursor_execute', unavailable)
    try:
        for rollback, expected in ((False, 404), (True, 500)):
            response = _get(owner, MAIN, mid)
            assert response.status_code == expected and 'original' not in response.text
    finally:
        event.remove(engine, 'before_cursor_execute', unavailable)


def test_only_the_latest_fifty_are_read_in_order(topic, management_http):
    engine, owner = get_cached_sqlite_engine(), management_http('owner')
    with engine.begin() as conn:
        mid = _original(conn, MAIN)
        for n in range(2, 201):
            if n in (100, 190):
                _edit(conn, MAIN, mid, n, text='', withdrawn=True)
            else:
                _edit(conn, MAIN, mid, n, text=str(n) + 'x' * 4096)
    reads = []

    def trace(conn, cursor, sql, args, *_):
        if 'messages' in sql or 'message_revision' in sql:
            assert sql.split()[0].upper() not in {'INSERT', 'UPDATE', 'DELETE', 'REPLACE'}
        if 'FROM message_revisions' in sql:
            reads.append((sql, args))

    event.listen(engine, 'before_cursor_execute', trace)
    try:
        result = _get(owner, MAIN, mid).get_json()
    finally:
        event.remove(engine, 'before_cursor_execute', trace)
    assert result['total'] == 198 and 'truncated' not in result
    assert [v['revision'] for v in result['versions']] == [n for n in range(150, 201) if n != 190]
    lookup, (sql, args), count = reads
    assert 'revision=?' in lookup[0]
    assert 'LIMIT' in sql and args[-1] == 50
    assert 'display_json' not in count[0]
    with engine.connect() as conn:
        for statement, params in ((sql, args), count):
            plan = [r[-1] for r in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + statement, params)]
            assert len(plan) == 1 and 'SEARCH message_revisions' in plan[0] and 'message_id=?' in plan[0]
