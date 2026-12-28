"""One mark per selection, beside the words it belongs to, not on a copy or a stale question."""
import asyncio

from storage import message_todos as todos
from storage.message_reactions import AGENT
from tests.test_partner_topic_talk import talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_quotes_both_ways import _say, _spoken
from tests.test_revision_owner import SID, _accept, _post, bot, isolated_state, question, queue  # noqa: F401
from tests.test_rooms import here  # noqa: F401


async def test_older_press_leaves_one_open_mark_on_the_newer_question(question, queue):  # noqa: F811
    engine, mid = question
    with engine.begin() as conn:
        assert todos.put(conn, SID, mid, 0, by=AGENT, line='New decision', hurry='urgent')
    assert (await asyncio.to_thread(_post, mid, tap=True)).status_code == 202
    with engine.begin() as conn:
        _accept(conn, queue)
        successor = conn.exec_driver_sql('SELECT successor_id FROM message_revision_splits WHERE delivery_id=?', tuple(queue)).scalar_one()
        row, = todos.open_in(conn, [SID])
        assert (row['message_id'], row['n'], row['state'], row['line'], row['hurry']) == (successor, 0, 'waits', 'New decision', 'urgent')


async def test_mark_a_message_and_its_second_passage(talk, here):  # noqa: F811
    engine, owner, wakes = talk
    mid = (await _spoken(engine, owner, wakes, here, '**Choose this** or this? Two options.'))['id']
    path = f'/api/sessions/{here}/messages/{mid}/'
    number = len(wakes)
    for body in ({}, {'words': {'text': 'this', 'nth': 1}}):
        for changed in (True, False):
            response = owner('PUT', path+'todo', payload={**body, 'waits': True})
            assert response.status_code == 200, response.text
            assert response.get_json()['changed'] is changed
        assert owner('PUT', path+'keep', payload={**body, 'kept': True}).get_json() == {'kept': True}
    first, second = owner('GET', '/api/todos').get_json()['todos']
    assert first['line'] == 'Choose this or this' and first['by'] == {'kind': 'me'}
    assert second['words'] == {'text': 'this', 'nth': 1, 'of': 2, 'stands': True} and second['n'] == 2
    saved = owner('GET', '/api/keeps').get_json()['keeps']
    assert [entry['words'] for entry in saved] == [second['words'], None]
    for waits, changed in ((False, True), (False, False), (True, True)):
        assert owner('PUT', path+'todo', payload={'n': 2, 'waits': waits}).get_json()['changed'] is changed
        data = owner('GET', '/api/todos').get_json()
        assert len(data['todos']) == 1+waits and len(data['struck_today']) == int(not waits)
    assert len(wakes) == number
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE messages SET content_text='my_file_name' WHERE id=?", (mid,))
    first, second = owner('GET', '/api/todos').get_json()['todos']
    assert first['line'] == 'my_file_name' and not second['words']['stands']
    saved = owner('GET', '/api/keeps').get_json()['keeps'][0]
    assert saved['line'] == 'this' and not saved['words']['stands']
    for route, key in [('keep', 'kept'), ('todo', 'waits')]:
        payload = {'words': saved['words'], key: True}
        stale = owner('PUT', path+route, payload=payload)
        assert stale.status_code == 409 and stale.get_json()['error']['code'] == 'message_changed'
        assert owner('PUT', path+route, payload={**payload, key: False}).status_code == 200
    assert len(owner('GET', '/api/keeps').get_json()['keeps']) == 1
    assert len(owner('GET', '/api/todos').get_json()['todos']) == 1


async def test_only_the_quoted_mark_turns_pale_and_a_new_mark_starts_fresh(talk, here):  # noqa: F811
    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here, 'Choose this or this?')
    mid = said['id']
    path = f'/api/sessions/{here}/messages/{mid}/todo'
    with engine.begin() as conn:
        todos.put(conn, here, mid, 0, by=AGENT)
    for data in ({}, {'words': {'text': 'this', 'nth': 0}}, {'words': {'text': 'this', 'nth': 1}}):
        assert owner('PUT', path, payload={**data, 'waits': True}).status_code == 200

    def pale():
        return {r['n'] for r in owner('GET', '/api/todos').get_json()['todos'] if r['answered_at']}

    _say(owner, here, 'Yes', 'whole', {'message_id': mid})
    assert pale() == {0, 1}
    did = wakes[-1]['id']
    with engine.connect() as conn:
        assert todos.answered_in(conn, [did]) == [mid]
    for data in ({'n': 1, 'waits': False}, {'n': 1, 'waits': True}):
        assert owner('PUT', path, payload=data).status_code == 200
    assert pale() == {0, 1}
    for data in ({'n': 1, 'waits': False}, {'waits': True}):
        assert owner('PUT', path, payload=data).status_code == 200
    assert pale() == {0}
    reply = owner('POST', f'/api/sessions/{here}/messages', payload={'text': '「this」 please', 'metadata': {'client_message_id': 'second'},
                  'passages': [{'message_id': mid, 'nth': 1, 'text': 'this', 'revision': said.get('revision')}]})
    assert reply.status_code == 202, reply.text
    assert pale() == {0, 3}
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE message_deliveries SET state='retired' WHERE id=?", (did,))
    assert pale() == {3}
    _say(owner, here, 'Resent', 'another', {'message_id': mid})
    assert pale() == {0, 1, 3}


async def test_viewer_keeps_only_for_himself_in_both_rooms(talk, management_http, tmp_path):  # noqa: F811
    from storage import projects_service
    from tests.test_rooms import PERSON

    engine, owner, wakes = talk
    with engine.begin() as conn:
        pid = projects_service.create_project(conn, str(tmp_path))['id']
    topic = owner('POST', '/api/sessions', payload={'partner': 'main', 'project_id': pid}).get_json()['id']
    viewer = management_http('viewer')
    assert viewer('GET', '/api/todos').status_code == 403
    mid = (await _spoken(engine, owner, wakes, topic))['id']
    for room in (topic, PERSON):
        if room == PERSON:
            with engine.begin() as conn:
                copied = 'main_copy'
                conn.exec_driver_sql('''INSERT INTO messages(id,session_id,platform,author,type,source,content_text,content_json,metadata_json,created_at,updated_at)
                    SELECT ?,?,platform,author,type,source,content_text,content_json,metadata_json,created_at,updated_at FROM messages WHERE id=?''', (copied, room, mid))
                mid = copied
        path = f'/api/sessions/{room}/messages/{mid}/'
        assert viewer('PUT', path+'todo', payload={'waits': True}).status_code in (403, 404)
        assert viewer('PUT', path+'keep', payload={'kept': True}).status_code == 200
    assert len(viewer('GET', '/api/keeps').get_json()['keeps']) == 2
    assert not owner('GET', '/api/keeps').get_json()['keeps']
