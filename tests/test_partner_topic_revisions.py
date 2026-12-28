"""A topic owns the visible Message, not its partner's runtime or Deliveries. The owner's reply: test_revision_owner."""
from unittest.mock import Mock

import pytest

from core import revision_events, web_push_notifications
from storage import messages_service, topic_list_setting
from tests.test_partner_topic_talk import (  # noqa: F401
    accept, create, end, history, main_delivery, management_http, partner, send, start, talk,
)
from tests.test_room_revisions import _call, _start
from tests.two_rooms import begin, hear, step


async def _answers(talk, *partners):
    engine, owner, wakes = talk
    rooms = [create(owner, handle) for handle in partners]
    for sid in rooms:
        send(owner, sid)
    person = wakes[0]['session_id']
    turn = await begin(engine, wakes[0])
    for delivery in wakes[1:]:
        await hear(engine, turn, delivery)
    for n, sid in enumerate(rooms):
        await step(engine, turn, f'answer{n}', address=sid, words='original\n\n---\n[yes] | [no]', person=person)
    assert end(engine, turn)
    wakes.clear()
    return [(sid, _messages(owner, sid)[-1]['id']) for sid in rooms]


def _messages(owner, sid):
    return owner('GET', f'/api/sessions/{sid}/messages').get_json()['messages']


@pytest.mark.asyncio
async def test_edit_publishes_only_topic_change_and_keeps_independent_heads(talk, monkeypatch):
    engine, owner, _ = talk
    (sid, mid), (other, second) = await _answers(talk, 'main', 'main')
    turn = _start(engine)
    push, emit = Mock(), Mock()
    monkeypatch.setattr(web_push_notifications, 'maybe_notify_inbox_message', push)
    monkeypatch.setattr(revision_events, '_emit', emit)
    # A missing initial receipt can be swallowed by optional bookkeeping.
    # Verify the command returns the new reference and persists its receipt.
    receipt = _call(engine, f'{mid}@1', 'fresh')
    assert receipt == dict(ok=True, changed=True, ref=f'{mid}@2', withdrawn=False)
    assert _call(engine, f'{mid}@1', 'fresh') == {**receipt, 'changed': False, 'replayed': True}
    assert [(event, data['session_id']) for event, data in (call.args for call in emit.call_args_list)] == [
        ('message.updated', sid), ('inbox.session.updated', sid)]
    live = emit.call_args_list[1].args[1]
    assert live['preview_text'] == 'fresh'
    card = owner('GET', f'/api/inbox?session={sid}').get_json()['sessions'][0]
    topic = owner('GET', f'/api/topic-list/row/{sid}').get_json()['row']
    for row in (live, card, topic):
        assert (row['partner'], row['agent_backend']) == ('main', 'vibey')
    assert 'replied' not in live and 'replied' not in card
    push.assert_not_called()
    assert owner('GET', f'/api/sessions/{sid}/bootstrap').get_json()['unread_count'] == 1
    assert _messages(owner, sid)[-1]['revision'] == 2
    assert _call(engine, f'{second}@1')['withdrawn']
    assert _messages(owner, other)[-1]['withdrawn']
    assert 'fresh' not in str(_messages(owner, 'ses_main'))
    assert end(engine, turn)


@pytest.mark.asyncio
@pytest.mark.parametrize('case,code', [
    ('archived', 'not_yours'), ('disabled', 'disabled'),
    ('enabled_again', 'superseded'), ('person', None), ('wrong_bot', 'not_yours'), ('im', None),
])
async def test_reference_alone_cannot_grant_authority(talk, case, code):
    engine, owner, _ = talk
    (sid, mid), = await _answers(talk, 'research' if case == 'wrong_bot' else 'main')
    if case == 'person':
        tid = start(engine, [main_delivery(engine)], 'turn_person')
        with engine.begin() as conn:
            accept(conn, tid)
    else:
        _start(engine, platform='slack' if case == 'im' else 'avibe')
    with engine.begin() as conn:
        if case == 'archived':
            conn.exec_driver_sql("UPDATE agent_sessions SET status='archived' WHERE id=?", (sid,))
        elif case in ('disabled', 'enabled_again'):
            topic_list_setting.update_settings(conn, {'enabled': False})
            if case == 'enabled_again':
                topic_list_setting.update_settings(conn, {'enabled': True})
    result = _call(engine, f'{mid}@1', 'updated')
    assert (result.get('code'), result['changed']) == (code, code is None)
    assert history(engine, sid)[1] == ('result', 'original' if code else 'updated')


@pytest.mark.asyncio
async def test_topic_reader_gets_text_but_no_revision_coordinates_or_witness(talk):
    from storage import revision_display, revision_replies
    from vibe.authorization import AuthorizationContext

    engine, _, _ = talk
    (sid, mid), = await _answers(talk, 'main')
    _start(engine)
    assert _call(engine, f'{mid}@1', 'updated')['changed']
    reader = AuthorizationContext(instance_role='viewer')
    with engine.connect() as conn:
        row = conn.exec_driver_sql('SELECT * FROM messages WHERE id=?', (mid,)).mappings().one()
        message = messages_service._row_to_payload(row, revisions=revision_display.Projection(conn, reader))
    assert message['text'] == 'updated'
    assert not set(revision_display.FIELDS).intersection(message.keys() | message['content'].keys())
    held = dict(message_id=mid, revision=2)
    assert not revision_display.seen_candidates(reader, sid, [held])
    assert revision_replies.admission(sid, reader, held) is None
