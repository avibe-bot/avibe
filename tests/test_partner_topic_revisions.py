"""A topic owns the visible Message, not its partner's runtime or Deliveries.

Main chat tests cannot exercise unequal Delivery and display ids, a queued
Harness tap, or a rollback that appends unstamped topic results.
"""
from unittest.mock import Mock

import pytest

from core import revision_events, web_push_notifications
from core.message_answers import revision
from storage import messages_service, topic_list_setting
from tests.test_partner_topic_talk import (  # noqa: F401
    accept, create, end, history, main_delivery, management_http, partner, send, start, talk,
)
from tests.test_revision_owner import _input
from tests.test_room_revisions import _call, _start


def _answers(talk, *partners):
    engine, owner, wakes = talk
    rooms = [create(owner, handle) for handle in partners]
    for sid in rooms:
        send(owner, sid)
    turn = start(engine, wakes)
    with engine.begin() as conn:
        accept(conn, turn)
    assert end(engine, turn, text='original\n\n---\n[yes] | [no]')
    wakes.clear()
    return [(sid, _messages(owner, sid)[-1]['id']) for sid in rooms]


def _messages(owner, sid):
    return owner('GET', f'/api/sessions/{sid}/messages').get_json()['messages']


def test_edit_publishes_only_topic_change_and_keeps_independent_heads(talk, monkeypatch):
    engine, owner, _ = talk
    (sid, mid), (other, second) = _answers(talk, 'main', 'main')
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
    assert emit.call_args_list[1].args[1]['preview_text'] == 'fresh'
    push.assert_not_called()
    assert owner('GET', f'/api/sessions/{sid}/bootstrap').get_json()['unread_count'] == 1
    assert _messages(owner, sid)[-1]['revision'] == 2
    assert _call(engine, f'{second}@1')['withdrawn']
    assert _messages(owner, other)[-1]['withdrawn']
    assert 'fresh' not in str(_messages(owner, 'ses_main'))
    assert end(engine, turn)


@pytest.mark.parametrize('tap', [True, False])
async def test_queued_topic_send_restores_and_splits_once_before_acceptance(talk, tap):
    engine, owner, wakes = talk
    (sid, mid), = _answers(talk, 'main')
    turn = _start(engine)
    assert _call(engine, f'{mid}@1', 'later\n\n---\n[other]')['changed']
    payload = dict(text='yes', metadata=dict(client_message_id='two', held_revision=dict(message_id=mid, revision=1)))
    if tap:
        payload['metadata']['quick_reply_for'] = mid
        payload.update(operation_id='press', revision=revision(['yes', 'no']))
    for _ in range(2):
        result = owner('POST', f'/api/sessions/{sid}/messages', payload=payload)
        assert result.status_code == 200, result.text
    assert _call(engine, f'{mid}@3', 'too late')['code'] == 'frozen'
    assert history(engine, sid)[1:] == [('result', 'original'), ('user', 'yes'), ('output', 'later')]
    original, _, successor = _messages(owner, sid)[1:]
    assert original['content'].get('quick_reply_chosen') == ('yes' if tap else None)
    assert successor['revision_successor'] and 'quick_reply_chosen' not in successor['content']
    assert end(engine, turn)
    tid = start(engine, wakes[:1], 'turn_reply')
    for first in (True, False):
        _, lines = await _input(engine, [wakes[0]['id']])
        assert any('revision 1' in line and mid in line and 'Revision 2' in line for line in lines), lines
        if first:
            with engine.begin() as conn:
                accept(conn, tid)
    assert history(engine, sid).count(('output', 'later')) == 1


@pytest.mark.parametrize('case,code', [
    ('old_writer', 'superseded'), ('archived', 'not_yours'), ('disabled', 'disabled'),
    ('enabled_again', 'superseded'), ('person', None), ('wrong_bot', 'not_yours'), ('im', None),
])
def test_reference_alone_cannot_grant_authority(talk, case, code):
    engine, owner, _ = talk
    (sid, mid), = _answers(talk, 'research' if case == 'wrong_bot' else 'main')
    if case == 'person':
        tid = start(engine, [main_delivery(engine)], 'turn_person')
        with engine.begin() as conn:
            accept(conn, tid)
    else:
        _start(engine, platform='slack' if case == 'im' else 'avibe')
    with engine.begin() as conn:
        if case == 'old_writer':
            messages_service.append(conn, session_id=sid, scope_id=None, platform='avibe', author='agent',
                                    message_type='result', text='old service')
        elif case == 'archived':
            conn.exec_driver_sql("UPDATE agent_sessions SET status='archived' WHERE id=?", (sid,))
        elif case in ('disabled', 'enabled_again'):
            topic_list_setting.update_settings(conn, {'enabled': False})
            if case == 'enabled_again':
                topic_list_setting.update_settings(conn, {'enabled': True})
    result = _call(engine, f'{mid}@1', 'updated')
    assert (result.get('code'), result['changed']) == (code, code is None)
    assert history(engine, sid)[1] == ('result', 'original' if code else 'updated')


@pytest.mark.parametrize('load_fault', [False, True])
def test_unverified_old_button_preserves_words_but_marks_no_new_choice(talk, monkeypatch, load_fault):
    from storage.revision_replies import Admission

    engine, owner, _ = talk
    (sid, mid), = _answers(talk, 'main')
    _start(engine)
    assert _call(engine, f'{mid}@1', 'later\n\n---\n[yes] | [another]')['changed']
    payload = dict(text='yes', metadata=dict(quick_reply_for=mid), operation_id='old', revision=revision(['yes', 'no']))
    if load_fault:
        # A verified old tap normally splits; a missing witness must not reject its text.
        payload['metadata']['held_revision'] = dict(message_id=mid, revision=1)
        monkeypatch.setattr(Admission, 'load', Mock(side_effect=RuntimeError('optional lookup failed')))
    response = owner('POST', f'/api/sessions/{sid}/messages', payload=payload)
    assert response.status_code == 200, response.text
    assert history(engine, sid)[1:] == [('result', 'later'), ('user', 'yes')]
    assert 'quick_reply_chosen' not in _messages(owner, sid)[1]['content']
    assert _call(engine, f'{mid}@2')['code'] == ('superseded' if load_fault else 'frozen')


def test_topic_reader_gets_text_but_no_revision_coordinates_or_witness(talk):
    from storage import revision_display, revision_replies
    from vibe.authorization import AuthorizationContext

    engine, _, _ = talk
    (sid, mid), = _answers(talk, 'main')
    _start(engine)
    assert _call(engine, f'{mid}@1', 'updated')['changed']
    reader = AuthorizationContext(instance_role='member')
    with engine.connect() as conn:
        row = conn.exec_driver_sql('SELECT * FROM messages WHERE id=?', (mid,)).mappings().one()
        message = messages_service._row_to_payload(row, revisions=revision_display.Projection(conn, reader))
    assert message['text'] == 'updated'
    assert not set(revision_display.FIELDS).intersection(message.keys() | message['content'].keys())
    held = dict(message_id=mid, revision=2)
    assert not revision_display.seen_candidates(reader, sid, [held])
    assert revision_replies.admission(sid, reader, held) is None


def test_project_reader_recognizes_split_answer_without_revision_coordinates(talk, management_http, tmp_path):
    """A read-only topic page must not mistake the successor for intermediate output."""
    from storage import projects_service, revision_display

    engine, owner, _ = talk
    (sid, mid), = _answers(talk, 'main')
    _start(engine)
    assert _call(engine, f'{mid}@1', 'newer')['changed']
    url = f'/api/sessions/{sid}'
    payload = dict(text='reply', metadata=dict(held_revision=dict(message_id=mid, revision=1)))
    assert owner('POST', url + '/messages', payload=payload).status_code == 200
    with engine.begin() as conn:
        pid = projects_service.create_project(conn, str(tmp_path))['id']
    assert owner('PATCH', url, payload={'project_id': pid, 'confirm_shared': True}).status_code == 200
    original, _, successor = _messages(management_http('viewer'), sid)[1:]
    assert original['text'] == 'original' and successor['text'] == 'newer'
    assert successor['revision_successor'] is True
    for row in (original, successor):
        assert set(revision_display.FIELDS).isdisjoint(row.keys() | row['content'].keys())


def test_failed_split_read_never_publishes_a_rolled_back_successor(talk, monkeypatch):
    """Fault between the two projections: the owner row alone survives the savepoint."""
    from vibe.sse_broker import broker

    engine, owner, _ = talk
    (sid, mid), = _answers(talk, 'main')
    _start(engine)
    assert _call(engine, f'{mid}@1', 'newer')['changed']
    get_message = messages_service.get_message
    publish = Mock()

    def read(conn, message_id, **kwargs):
        if message_id == mid:
            raise RuntimeError('failed original projection')
        return get_message(conn, message_id, **kwargs)

    monkeypatch.setattr(messages_service, 'get_message', read)
    monkeypatch.setattr(broker, 'publish', publish)
    payload = dict(text='reply', metadata=dict(held_revision=dict(message_id=mid, revision=1)))
    assert owner('POST', f'/api/sessions/{sid}/messages', payload=payload).status_code == 200
    assert history(engine, sid)[1:] == [('result', 'newer'), ('user', 'reply')]
    assert [call.args[1]['text'] for call in publish.call_args_list if call.args[0] == 'message.new'] == ['reply']


def test_old_writer_blocks_repin_even_with_a_genuine_held_revision(talk):
    engine, owner, _ = talk
    (sid, mid), = _answers(talk, 'main')
    _start(engine)
    assert _call(engine, f'{mid}@1', 'updated')['changed']
    with engine.begin() as conn:
        messages_service.append(conn, session_id=sid, scope_id=None, platform='avibe', author='agent',
                                message_type='error', text='older release')
    payload = dict(text='reply', metadata=dict(held_revision=dict(message_id=mid, revision=1)))
    assert owner('POST', f'/api/sessions/{sid}/messages', payload=payload).status_code == 200
    assert history(engine, sid)[1:] == [('result', 'updated'), ('error', 'older release'), ('user', 'reply')]
