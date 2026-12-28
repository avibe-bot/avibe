"""One mark per selection, beside the words it belongs to, not on a copy or a stale question."""
import asyncio

from storage import message_todos as todos
from storage.message_reactions import AGENT
from tests.test_partner_topic_talk import talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_quotes_both_ways import _spoken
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
    assert second['words'] == {'text': 'this', 'nth': 1, 'of': 2} and second['n'] == 2
    saved = owner('GET', '/api/keeps').get_json()['keeps']
    assert [entry['words'] for entry in saved] == [second['words'], None]
    for waits, changed in ((False, True), (False, False), (True, True)):
        assert owner('PUT', path+'todo', payload={'n': 2, 'waits': waits}).get_json()['changed'] is changed
        data = owner('GET', '/api/todos').get_json()
        assert len(data['todos']) == 1+waits and len(data['struck_today']) == int(not waits)
    assert len(wakes) == number
