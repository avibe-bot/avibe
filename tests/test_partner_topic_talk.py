"""A topic is a private transcript; its Bot's one Session owns every Turn."""
import json
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from core.agent_core.ai.provider import Done
from core.agent_core.messages import ToolCallBlock
from core.agent_input import harness_source
from core.im_reply import has_bound_room
from core import web_push_notifications
from modules.agents.base import AgentRequest
from storage import message_deliveries as store, topic_list_setting
from storage.background import run_update_event_transaction
from storage.db import get_cached_sqlite_engine
from storage.models import agent_sessions, messages, message_deliveries
from tests.agent_core.fakes import assistant
from tests.test_avibe_rooms import reply
from tests.test_partner_topics import partner, management_http, _assert_inert  # noqa: F401
from tests.test_vibey_agent import _Harness, _as_agent, _context, published  # noqa: F401
from vibe import internal_client


@pytest.fixture
def talk(partner, management_http, monkeypatch):
    engine = get_cached_sqlite_engine()
    owner = management_http('owner')
    with engine.begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': True})
    wakes = []

    async def wake(payload, **kwargs):
        with engine.connect() as conn:
            row = store.get_delivery(conn, payload['user_message_id'])
            assert row['session_id'] == payload['session_id']
            wakes.append(row)
        return {'status_code': 202, 'body': {'ok': True}}

    monkeypatch.setattr(internal_client, 'dispatch_async', wake)
    return engine, owner, wakes


def create(owner, handle='research'):
    result = owner('POST', '/api/sessions', payload={'partner': handle, 'project_id': None})
    assert result.status_code in (200, 201), result.text
    topic = result.get_json()
    assert topic['partner'] == handle and topic['id'].startswith('top')
    return topic['id']


def send(owner, sid, text='A question', key='one'):
    response = owner('POST', f'/api/sessions/{sid}/messages', payload={
        'text': text, 'metadata': {'client_message_id': key}})
    assert response.status_code in (200, 202), response.text
    row = response.get_json()
    assert row['session_id'] == sid and row['text'] == text and row['type'] == 'user'
    return row


def status(owner, sid):
    return owner('GET', f'/api/sessions/{sid}').get_json()['agent_status']


def history(engine, sid):
    with engine.connect() as conn:
        _assert_inert(conn, sid)
        return [tuple(r) for r in conn.execute(select(messages.c.type, messages.c.content_text).where(
            messages.c.session_id == sid).order_by(messages.c.created_at, messages.c.id))]


def start(engine, rows, tid='turn_topic'):
    with engine.begin() as conn:
        store.claim_start_batch(conn, turn_id=tid, session_id=rows[0]['session_id'], backend='vibey',
                                deliveries=rows, dispatch_text=rows[0]['dispatch_text'])
    return tid


def accept(conn, tid):
    assert store.bind_native_start(conn, tid, expected_version=store.get_turn(conn, tid)['version'],
                                   runtime_key='runtime', runtime_turn_id=tid, native_turn_id='native')
    return store.materialize_start_acceptance(conn, turn_id=tid, evidence={'kind': 'accepted'})


def end(engine, tid, outcome='completed', text='final'):
    with run_update_event_transaction(engine) as conn:
        return store.terminalize_turn(conn, tid, outcome=outcome, settled_by='done', evidence_kind='result',
                                      evidence={'result_text': text})['changed']


@pytest.mark.asyncio
async def test_scripted_reply_lands_only_once_and_only_in_owner_inbox(talk, partner, management_http, tmp_path,
                                                                    published, monkeypatch):
    engine, owner, wakes = talk
    bot, bots = partner
    push = Mock()
    monkeypatch.setattr(web_push_notifications, 'maybe_notify_inbox_message', push)
    sid = create(owner)
    question = send(owner, sid)
    assert send(owner, sid)['id'] == question['id']
    assert status(owner, sid) == 'running'
    delivery, = wakes
    assert delivery['session_id'] == bot.session_id and delivery['priority'] == 'p1'
    spec = store.scheduled_delivery_provenance(store.delivery_payload(delivery))['platform_specific']
    room = 'avibe::channel::' + sid
    assert f'IM avibe room={room} topic="A question" audience=owner-only' in harness_source(spec)
    tid = start(engine, wakes)
    call = ToolCallBlock('post', 'reply', {'room': room, 'text': 'Here it is.'})
    scripts = [[Done(assistant('', calls=(call,)))], [Done(assistant('<silent>sent</silent>'))]]
    h = _Harness(engine, tmp_path, 'avibe', scripts, session_id=bot.session_id)
    h.controller.vibe_agent_store = bots.store
    context = _context('avibe', bot.session_id, turn_id=tid, delivery_id=delivery['id'])
    context.platform_specific.update(spec)
    body = delivery['dispatch_text']
    request = AgentRequest(context=context, message=body, user_message=body, working_path=str(bot.directory),
                           base_session_id=bot.session_id, composite_session_id=bot.session_id,
                           session_key='avibe::' + bot.session_id, vibe_agent_model='test-model')
    await h.agent.handle_message(_as_agent(request, bot.agent))
    assert status(owner, sid) == 'idle'
    assert end(engine, tid) and not end(engine, tid)
    assert history(engine, sid) == [('user', 'A question'), ('result', 'Here it is.')]
    assert any(e == 'message.new' and row.get('session_id') == sid for e, row in published)
    assert any(e == 'inbox.session.updated' and row.get('session_id') == sid for e, row in published)
    assert [c.args[0]['text'] for c in push.call_args_list if c.args[0]['session_id'] == sid] == ['Here it is.']
    inbox = owner('GET', '/api/inbox?category=bot').get_json()
    assert inbox['unread_by_session'][sid] == 1 and inbox['unread_by_category']['bot'] >= 1
    assert sid not in management_http('member')('GET', '/api/inbox').text


@pytest.mark.parametrize('outcome,text,kind', [('completed', 'visible', 'result'), ('completed', '', 'error'),
                                               ('failed', 'private failure', 'error')])
def test_restart_terminal_covers_each_unanswered_room_once(talk, outcome, text, kind):
    engine, owner, wakes = talk
    rooms = [create(owner), create(owner)]
    for sid in rooms:
        send(owner, sid)
    tid = start(engine, wakes)
    with engine.begin() as conn:
        assert len(accept(conn, tid)) == 2
    engine.dispose()  # nothing in a live tool or adapter can supply the destination
    assert end(engine, tid, outcome, text) and not end(engine, tid, outcome, text)
    for sid in rooms:
        question, answer = history(engine, sid)
        assert answer[0] == kind and answer[1] and 'private failure' not in answer[1]
        if kind == 'result':
            assert answer[1] == text
        assert status(owner, sid) == 'idle'


@pytest.mark.asyncio
async def test_duplicate_tool_after_archive_and_disable_and_owner_only(talk, management_http):
    engine, owner, wakes = talk
    sid = create(owner, 'main')
    url = f'/api/sessions/{sid}'
    member = management_http('member')
    assert member('POST', '/api/sessions', payload={'partner': 'main'}).status_code == 403
    assert member('POST', url + '/messages', payload={'text': 'no'}).status_code == 404
    assert owner('POST', url + '/messages', payload={'text': 'no', 'content': {'attachments': [{}]}}).status_code == 400
    assert not wakes and has_bound_room(engine, 'ses_main')
    send(owner, sid)
    tid = start(engine, wakes)
    with engine.begin() as conn:
        assert accept(conn, tid)
    assert owner('DELETE', url).status_code == 200
    assert owner('POST', url + '/messages', payload={'text': 'no'}).status_code == 409
    with engine.begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': False})
    assert not has_bound_room(engine, 'ses_main')
    assert owner('POST', url + '/messages', payload={'text': 'no'}).status_code >= 400
    assert (await reply(engine, 'avibe::channel::' + sid, turn=tid))['ok']
    end(engine, tid)
    assert history(engine, sid) == [('user', 'A question'), ('result', 'yes')]
    assert sid not in owner('GET', '/api/inbox').text


def test_admission_failure_rolls_back_title_and_input(talk, monkeypatch):
    engine, owner, wakes = talk
    sid = create(owner)
    from sqlalchemy import event
    from sqlalchemy.exc import IntegrityError

    def reject(conn, cursor, statement, params, context, many):
        if statement.startswith('INSERT INTO message_deliveries'):
            raise IntegrityError(statement, (), RuntimeError('fixture'))

    event.listen(engine, 'before_cursor_execute', reject)
    try:
        try:
            assert owner('POST', f'/api/sessions/{sid}/messages', payload={'text': 'lost'}).status_code >= 400
        except IntegrityError:
            pass
    finally:
        event.remove(engine, 'before_cursor_execute', reject)
    assert not wakes and not history(engine, sid)
    with engine.connect() as conn:
        assert not conn.scalar(select(agent_sessions.c.title).where(agent_sessions.c.id == sid))
        assert not conn.scalar(select(message_deliveries.c.id))
