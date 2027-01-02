"""One mark per selection, beside the words it belongs to, not on a copy or a stale question."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from threading import Barrier

import pytest

from storage import message_reactions as reactions, message_todos as todos
from storage.message_reactions import AGENT
from tests.test_partner_topic_talk import local_owner, talk  # noqa: F401
from tests.test_room_revisions import _call, _start, live  # noqa: F401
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


@pytest.mark.parametrize('struck', [False, True])
async def test_what_is_to_be_told_of_it_goes_only_where_it_went(question, queue, struck):  # noqa: F811
    from storage import todo_telling

    engine, mid = question
    with engine.begin() as conn:
        assert todos.put(conn, SID, mid, 0, by=AGENT, line='New decision')
        if struck:
            assert todos.strike(conn, mid, 0, by='owner')
        at = datetime.now(timezone.utc).isoformat()
        todo_telling.write(conn, SID, mid, todo_telling.key(0), {'emoji': 'struck', 'heard': 'waits/', 'at': at, 'owed': {}, 'quiet': True}, at)
    assert (await asyncio.to_thread(_post, mid, tap=True)).status_code == 202
    with engine.begin() as conn:
        _accept(conn, queue)
        successor = conn.exec_driver_sql('SELECT successor_id FROM message_revision_splits WHERE delivery_id=?', tuple(queue)).scalar_one()
        assert bool(todo_telling.held(conn, mid, 'todo:0')) is struck and bool(todo_telling.held(conn, successor, 'todo:0')) is not struck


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
        conn.exec_driver_sql("UPDATE messages SET content_text='this this this' WHERE id=?", (mid,))
    stale = owner('GET', '/api/todos').get_json()['todos'][1]
    assert not stale['words']['stands']
    # A delayed Undo must not refresh an existing selection after the message changes.
    assert owner('PUT', path+'keep', payload={'words': saved[0]['words'], 'kept': True, 'at': saved[0]['at']}).status_code == 200
    assert not owner('GET', '/api/keeps').get_json()['keeps'][0]['words']['stands']
    for route, key in [('todo', 'waits'), ('keep', 'kept')]:
        assert owner('PUT', path+route, payload={'words': stale['words'], key: True}).status_code == 200
    renewed = owner('GET', '/api/todos').get_json()['todos'][1]
    assert renewed['id'] == second['id'] and renewed['words']['of'] == 3 and renewed['words']['stands']
    assert owner('GET', '/api/keeps').get_json()['keeps'][0]['words'] == renewed['words']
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


async def test_undo_keep_restores_exact_order_without_retiming_a_new_save(talk, here, monkeypatch):  # noqa: F811
    engine, owner, wakes = talk
    mid = (await _spoken(engine, owner, wakes, here, 'First or second?'))['id']
    path = f'/api/sessions/{here}/messages/{mid}/keep'
    now = datetime.now(timezone.utc).replace(microsecond=100001)
    monkeypatch.setattr(todos, '_now', lambda: now)

    def put(words, kept, **extra):
        payload = dict(words=words, kept=kept, **extra)
        assert owner('PUT', path, payload=payload).get_json() == {'kept': kept}

    def saved():
        return owner('GET', '/api/keeps').get_json()['keeps']

    first, second = ({'text': text, 'nth': 0} for text in ('First', 'second'))
    for words in (first, None, second):
        put(words, True)
        now += timedelta(microseconds=1)
    original = saved()
    assert [row['line'] for row in original] == ['second', 'First or second', 'First']
    for row in original[1:]:
        put(row['words'], False)
        put(row['words'], True, at=row['at'])
        assert saved() == original
    put(None, False)
    put(None, True)
    put(None, True, at=original[1]['at'])
    assert saved()[0]['at'] == now.isoformat()
    for invalid in ((now + timedelta(days=1)).isoformat(), now.replace(tzinfo=None).isoformat(), 'wrong', None, 42):
        now += timedelta(seconds=1)
        put(first, False)
        put(first, True, at=invalid)
        assert saved()[0]['at'] == now.isoformat()


async def test_a_quote_answers_the_card_and_only_matching_reader_marks(talk, here, management_http):  # noqa: F811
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

    for n, hurry in [(0, 'later'), (2, 'urgent')]:
        for changed in (True, False):
            assert owner('PUT', path, payload={'n': n, 'hurry': hurry}).get_json()['changed'] is changed
    assert [r['n'] for r in owner('GET', '/api/todos').get_json()['todos']] == [2, 1, 3, 0]
    second_manager = management_http('member')
    _say(second_manager, here, 'Yes', 'whole', {'message_id': mid})
    assert pale() == {0, 1}
    assert owner('GET', '/api/todos').get_json()['todos'][-1]['answered_by']['kind'] in ('person', 'other')
    assert second_manager('GET', '/api/todos').get_json()['todos'][-1]['answered_by'] == {'kind': 'me'}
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
    passage_id = wakes[-1]['id']
    with engine.begin() as conn:
        assert todos.answered_in(conn, [passage_id]) == [mid]
        conn.exec_driver_sql("UPDATE message_deliveries SET state='retired' WHERE id=?", (did,))
    assert pale() == {0, 3}
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE message_deliveries SET state='retired' WHERE id=?", (passage_id,))
    assert not pale()
    _say(owner, here, 'Resent', 'another', {'message_id': mid})
    assert pale() == {0, 1}


async def test_an_emoji_of_a_person_answers_it_as_long_as_it_stands(talk, here, management_http):  # noqa: F811
    """The user, 2027-01-02: an emoji on the message of a to-do, or on words of it, is a reply."""
    engine, owner, wakes = talk
    mid = (await _spoken(engine, owner, wakes, here, 'Choose this or this?'))['id']
    path = f'/api/sessions/{here}/messages/{mid}/'
    first, second = ({'words': {'text': 'this', 'nth': n}} for n in (0, 1))

    def react(emoji, who=owner, **on):
        response = who('PUT', path+'reaction', payload={'emoji': emoji, **on})
        assert response.status_code == 200, response.text

    def pale(who=owner):
        return {r['n']: r['answered_by'] for r in who('GET', '/api/todos').get_json()['todos'] if r['answered_at']}

    react('🎉')  # Before any of it was on the list.
    with engine.begin() as conn:
        todos.put(conn, here, mid, 0, by=AGENT)
    for data in ({}, first, second):  # 1, 2 and 3
        assert owner('PUT', path+'todo', payload={**data, 'waits': True}).status_code == 200
    with engine.begin() as conn:
        reactions.write(conn, here, mid, AGENT, {'emoji': '👍', 'at': datetime.now(timezone.utc).isoformat()}, 'now')
    assert not pale()

    me = {'kind': 'me'}
    react('✅')
    assert pale() == dict.fromkeys(range(4), me)
    react(None)
    assert not pale()
    react('✅', **second)
    assert pale() == dict.fromkeys((0, 1, 3), me)
    react('👍', **{'words': {'text': 'or this', 'nth': 0}})  # Reaches into the second one, and takes the place of the other.
    assert pale() == dict.fromkeys((0, 1, 3), me)
    react(None, **{'words': {'text': 'or this', 'nth': 0}})
    assert not pale()

    manager = management_http('member')
    react('🎉', manager, **first)
    assert pale(manager) == dict.fromkeys((0, 1, 2), me)
    assert {each['kind'] for each in pale().values()} <= {'person', 'other'} and set(pale()) == {0, 1, 2}
    react('✅')  # Who was first has answered it; the other rows are his.
    assert pale()[3] == me and pale()[0] != me
    # Struck and put back it is the same to-do; chosen anew it waits for a new answer.
    for data in ({'n': 1, 'waits': False}, {'n': 1, 'waits': True}):
        assert owner('PUT', path+'todo', payload=data).status_code == 200
    assert 1 in pale()
    for data in ({'n': 1, 'waits': False}, {'waits': True}):
        assert owner('PUT', path+'todo', payload=data).status_code == 200
    assert set(pale()) == {0, 2, 3}
    # Words that no longer stand where the emoji was put say nothing, and the one on the whole message still does.
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE messages SET content_text='this this this' WHERE id=?", (mid,))
    react(None)
    assert not pale()
    react('👍')
    assert set(pale()) == {0, 1, 2, 3}


async def test_the_list_is_called_when_an_emoji_can_change_it(talk, here, monkeypatch):  # noqa: F811
    """Also for a row that left every page three days after its emoji, and waits again once that is taken back."""
    from core import speech

    engine, owner, wakes = talk
    called = []
    monkeypatch.setattr(speech, '_emit_lifecycle', lambda name, data: called.append((name, data)))
    mid = (await _spoken(engine, owner, wakes, here, 'Choose one.'))['id']

    def react(emoji):
        called.clear()
        assert owner('PUT', f'/api/sessions/{here}/messages/{mid}/reaction', payload={'emoji': emoji}).status_code == 200
        return [name for name, data in called if data == {'session_id': here}]

    assert react('👍') == []  # It is on nobody's list.
    with engine.begin() as conn:
        todos.put(conn, here, mid, 0, by=AGENT)
    assert react('✅') == ['todos.changed'] and react('✅') == []
    monkeypatch.setattr(todos, '_now', lambda: datetime.now(timezone.utc) + timedelta(days=4))
    assert owner('GET', '/api/todos').get_json()['todos'] == []
    assert react(None) == ['todos.changed']
    assert [r['answered_at'] for r in owner('GET', '/api/todos').get_json()['todos']] == [None]
    with engine.begin() as conn:
        todos.strike(conn, mid, 0, by='owner')
    assert react('✅') == []


async def test_viewer_keeps_only_for_himself_in_both_rooms(talk, management_http, tmp_project_folder):  # noqa: F811
    from storage import projects_service
    from tests.test_rooms import PERSON

    engine, owner, wakes = talk
    with engine.begin() as conn:
        pid = projects_service.create_project(conn, str(tmp_project_folder))['id']
    topic = owner('POST', '/api/sessions', payload={'partner': 'main', 'project_id': pid}).get_json()['id']
    viewer = management_http('viewer')
    assert viewer('GET', '/api/todos').status_code == 403
    mid = (await _spoken(engine, owner, wakes, topic))['id']
    from tests.test_inbox_perf import _insert_message
    ordinary = owner('POST', '/api/sessions', payload={'project_id': pid, 'agent_name': 'vibey'}).get_json()['id']
    for room in (topic, PERSON, ordinary):
        if room != topic:
            mid = f'word_{room}'
            with engine.begin() as conn:
                _insert_message(conn, msg_id=mid, scope_id=None, session_id=room, author='agent', msg_type='output', text='Here',
                                created_at='2026-06-01T00:00:00.000000Z')
        path = f'/api/sessions/{room}/messages/{mid}/'
        assert viewer('PUT', path+'todo', payload={'waits': True}).status_code in (403, 404)
        assert viewer('PUT', path+'keep', payload={'kept': True}).status_code == 200
    assert len(viewer('GET', '/api/keeps').get_json()['keeps']) == 3
    assert not owner('GET', '/api/keeps').get_json()['keeps']


def test_concurrent_managers_share_marks_but_not_private_keeps(talk, management_http, monkeypatch):  # noqa: F811
    from tests.test_inbox_perf import _insert_message
    from vibe import ui_server
    from vibe.authorization import AuthorizationContext, instance_owner_context
    from vibe.sse_broker import broker

    engine, owner, _ = talk
    member, local = management_http('member'), local_owner()
    with engine.begin() as conn:
        _insert_message(conn, msg_id='one', scope_id=None, session_id=SID, author='agent', msg_type='output', text='Here',
                        created_at='2026-06-01T00:00:00.000000Z')
    with engine.begin() as conn:
        assert todos.put(conn, SID, 'one', 1, by='remote:gone', words={'text': 'He', 'nth': 0, 'of': 1})
        assert todos.put(conn, SID, 'one', 2, by='owner', words={'text': 're', 'nth': 0, 'of': 1})
    assert [r['by'] for r in member('GET', '/api/todos').get_json()['todos']] == [{'kind': 'other'}, {'kind': 'owner'}]
    events = []
    monkeypatch.setattr(broker, 'publish', lambda name, data: events.append((name, data)))
    path = f'/api/sessions/{SID}/messages/one/'
    for waits in (True, False):
        start = Barrier(2)

        def swipe(client):
            start.wait(timeout=10)
            response = client('PUT', path+'todo', payload={'waits': waits})
            assert response.status_code == 200, response.text
            return response.get_json()['changed']

        with ThreadPoolExecutor(2) as workers:
            assert sorted(workers.map(swipe, [member, owner])) == [False, True]
    assert events == [('todos.changed', {'session_id': SID})]*2
    assert owner('PUT', path+'keep', payload={'kept': True}).status_code == 200
    assert local('GET', '/api/keeps').get_json()['keeps'][0]['message_id'] == 'one'
    assert not member('GET', '/api/keeps').get_json()['keeps']
    assert events[-1][0] == 'keeps.changed'
    other = AuthorizationContext(instance_role='member', subject='member', is_remote=True)
    viewer = AuthorizationContext(instance_role='viewer', subject='viewer', is_remote=True)
    for name, payload in events:
        frame = json.dumps({'type': name, 'data': payload})
        assert not ui_server._local_owner_event_passes_through(instance_owner_context(), name, frame, engine)
        assert ui_server._workbench_payload_for_delivery(viewer, name, frame) is None
        assert bool(ui_server._workbench_payload_for_delivery(other, name, frame)) == (name == 'todos.changed')
        sent = ui_server._workbench_payload_for_delivery(instance_owner_context(), name, frame)
        assert json.loads(sent)['data'] == ({} if name == 'keeps.changed' else {'session_id': SID})


async def test_ending_a_topic_hides_without_striking_or_forgetting(talk, partner, tmp_path):  # noqa: F811
    from storage import projects_service
    from tests.test_partner_topic_talk import create

    engine, owner, _ = talk
    sid = create(owner)
    from tests.test_inbox_perf import _insert_message
    with engine.begin() as conn:
        _insert_message(conn, msg_id='there', scope_id=None, session_id=sid, author='agent', msg_type='output', text='Original',
                        created_at='2026-06-01T00:00:00.000000Z')
    path = f'/api/sessions/{sid}'
    mark = path+'/messages/there/'
    assert owner('PUT', mark+'todo', payload={'waits': True}).status_code == 200
    assert owner('PUT', mark+'keep', payload={'kept': True}).status_code == 200
    assert owner('DELETE', path).status_code == 200
    data = owner('GET', '/api/todos').get_json()
    assert not data['todos'] and data['struck_today'][0]['struck_by'] == {'kind': 'ended'}
    assert owner('PUT', mark+'todo', payload={'waits': True}).status_code == 409
    assert len(owner('GET', '/api/keeps').get_json()['keeps']) == 1
    assert owner('POST', path+'/restore', payload={}).status_code == 200
    assert len(owner('GET', '/api/todos').get_json()['todos']) == 1
    bots = partner[1]
    bots.remove_bot('research')
    assert not owner('GET', '/api/todos').get_json()['todos']
    assert not owner('GET', '/api/keeps').get_json()['keeps']
    assert owner('PUT', mark+'todo', payload={'waits': False}).status_code == 404
    bots.set_bot('research', display_name='Research')
    assert len(owner('GET', '/api/todos').get_json()['todos']) == 1
    assert len(owner('GET', '/api/keeps').get_json()['keeps']) == 1
    with engine.begin() as conn:
        pid = projects_service.create_project(conn, str(tmp_path))['id']
        conn.exec_driver_sql('UPDATE agent_sessions SET scope_id=? WHERE id=?', (todos.access.project_scope_id(pid), sid))
        projects_service.archive_project(conn, pid)
    assert not owner('GET', '/api/todos').get_json()['todos']


async def test_withdrawal_erases_both_marks_but_edits_do_not(live):  # noqa: F811
    engine, mid = live
    owner = local_owner()
    path = f'/api/sessions/{SID}/messages/{mid}/'
    assert owner('PUT', path+'todo', payload={'waits': True}).status_code == 200
    assert owner('PUT', path+'keep', payload={'kept': True}).status_code == 200
    _start(engine)
    assert _call(engine, f'{mid}@1', 'Revised **my_file_name**! More.')['changed']
    from storage.message_revisions import move_down
    with engine.begin() as conn:
        assert move_down(conn, SID, mid)
    assert owner('GET', '/api/todos').get_json()['todos'][0]['line'] == 'Revised my_file_name'
    assert owner('GET', '/api/keeps').get_json()['keeps'][0]['line'] == 'Revised my_file_name'
    assert _call(engine, f'{mid}@2')['changed']
    assert not owner('GET', '/api/todos').get_json()['todos']
    assert not owner('GET', '/api/keeps').get_json()['keeps']
    with engine.connect() as conn:
        assert not conn.exec_driver_sql('SELECT * FROM message_todos').all()
        assert not conn.exec_driver_sql('SELECT * FROM message_keeps').all()


@pytest.mark.parametrize('kind', ['button', 'legacy', 'text', 'im'])
async def test_today_answer_to_old_question_goes_pale_for_three_days(live, queue, kind, monkeypatch):  # noqa: F811
    from core.message_answers import revision
    from storage.messages_service import set_quick_reply_chosen

    engine, mid = live
    owner = local_owner()
    with engine.begin() as conn:
        if kind == 'im':
            conn.exec_driver_sql("UPDATE messages SET created_at='2023-01-01T00:00:00.000000Z' WHERE id=?", (mid,))
        todos.put(conn, SID, mid, 0, by=AGENT)
    path = f'/api/sessions/{SID}/messages/{mid}/todo'
    assert owner('PUT', path, payload={'waits': True}).get_json()['todo']['n'] == 1
    part = {'text': 'original', 'nth': 0}
    assert owner('PUT', path, payload={'waits': True, 'words': part}).get_json()['todo']['n'] == 2
    if kind == 'im':
        with engine.begin() as conn:
            assert set_quick_reply_chosen(conn, SID, mid, 'old')
    elif kind == 'text':
        response = owner('POST', f'/api/sessions/{SID}/messages', payload={'in_reply_to': mid, 'text': 'In words',
                         'operation_id': 'written', 'revision': revision(['old'])})
        assert response.status_code == 202, response.text
    else:
        assert _post(mid, tap='legacy' if kind == 'legacy' else True, held=1, text='old').status_code == 202
    rows = {r['n']: r for r in owner('GET', '/api/todos').get_json()['todos']}
    assert rows[0]['answered_at'] and rows[0]['answered_by'] == {'kind': 'me'}
    assert not rows[2]['answered_at']
    if kind == 'text':
        assert not rows[1]['answered_at']
    else:
        assert rows[1]['answered_at'] == rows[0]['answered_at'] and rows[1]['answered_by'] == {'kind': 'me'}
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(todos, '_now', lambda: now + timedelta(days=4))
    waiting = owner('GET', '/api/todos').get_json()['todos']
    assert [r['n'] for r in waiting] == ([1, 2] if kind == 'text' else [2])
    if kind != 'text':
        fresh = owner('PUT', path, payload={'waits': True}).get_json()
        assert fresh['changed'] and not fresh['todo']['answered_at']
    with engine.connect() as conn:
        assert todos.of(conn, mid, 0)['state'] == 'answered'


@pytest.mark.parametrize('kind', ['page', 'im'])
async def test_a_mark_added_after_a_press_waits_even_on_replay(live, queue, kind):  # noqa: F811
    from storage.messages_service import set_quick_reply_chosen

    engine, mid = live
    owner = local_owner()
    path = f'/api/sessions/{SID}/messages/{mid}/todo'
    if kind == 'im':
        with engine.begin() as conn:
            assert set_quick_reply_chosen(conn, SID, mid, 'old')
    else:
        assert _post(mid, tap=True, held=1, text='old').status_code == 202
    assert owner('PUT', path, payload={'waits': True}).get_json()['changed']
    if kind == 'page':
        assert _post(mid, tap=True, held=1, text='old').get_json()['answer']['outcome'] == 'duplicate'
        assert len(queue) == 1
    row, = owner('GET', '/api/todos').get_json()['todos']
    assert row['n'] == 1 and not row['answered_at']


async def test_unverified_press_is_not_an_answer_to_a_reader_mark(question, queue):  # noqa: F811
    _, mid = question
    owner = local_owner()
    path = f'/api/sessions/{SID}/messages/{mid}/todo'
    assert owner('PUT', path, payload={'waits': True}).get_json()['changed']
    assert _post(mid, held=None, tap=True).get_json()['answer']['choice_unverified']
    row, = owner('GET', '/api/todos').get_json()['todos']
    assert row['n'] == 1 and not row['answered_at']


async def test_a_press_and_a_swipe_cannot_undo_each_other(live, queue):  # noqa: F811
    engine, mid = live
    owner = local_owner()
    path = f'/api/sessions/{SID}/messages/{mid}/todo'
    with engine.begin() as conn:
        todos.put(conn, SID, mid, 0, by=AGENT, hurry='urgent')
    start = Barrier(2)

    def act(press):
        start.wait(timeout=10)
        if press:
            return _post(mid, tap=True, held=1, text='old').status_code
        return owner('PUT', path, payload={'n': 0, 'waits': False}).status_code

    assert await asyncio.gather(asyncio.to_thread(act, True), asyncio.to_thread(act, False)) == [202, 200]
    data = owner('GET', '/api/todos').get_json()
    assert not data['todos'] and data['struck_today'][0]['answered_at']
    back = owner('PUT', path, payload={'n': 0, 'waits': True}).get_json()['todo']
    assert back['answered_at'] and back['hurry'] == 'urgent'


async def test_real_dispatch_rejection_and_retry_then_renew_aged_mark(talk, here, monkeypatch):  # noqa: F811
    from vibe import internal_client

    engine, owner, wakes = talk
    mid = (await _spoken(engine, owner, wakes, here))['id']
    path = f'/api/sessions/{here}/messages'
    mark = path+f'/{mid}/todo'
    original = owner('PUT', mark, payload={'waits': True}).get_json()['todo']
    payload = {'metadata': {'client_message_id': 'retry-me'}, 'text': 'Yes', 'quote': {'message_id': mid}}
    rejected = []

    async def reject(message):
        rejected.append(message['user_message_id'])
        return {'status_code': 500, 'body': {'error': 'controller rejected'}}

    with monkeypatch.context() as patch:
        patch.setattr(internal_client, 'dispatch_async', reject)
        assert owner('POST', path, payload=payload).status_code == 502
    assert not owner('GET', '/api/todos').get_json()['todos'][0]['answered_at']
    assert owner('POST', path, payload=payload).status_code == 202
    assert rejected == [wakes[-1]['id']]
    assert owner('GET', '/api/todos').get_json()['todos'][0]['answered_at']
    assert not owner('PUT', mark, payload={'waits': True}).get_json()['changed']
    later = datetime.now(timezone.utc)+timedelta(days=4)
    monkeypatch.setattr(todos, '_now', lambda: later)
    assert not owner('GET', '/api/todos').get_json()['todos']
    fresh = owner('PUT', mark, payload={'waits': True}).get_json()
    assert fresh['changed'] and fresh['todo']['id'] == original['id']
    row, = owner('GET', '/api/todos').get_json()['todos']
    assert row['at'] == later.isoformat() and not row['answered_at']
