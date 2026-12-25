"""A partner's Turn ends once in its main chat. A topic holds only words."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from core import partner_topics, web_push_notifications
from core.backend_failure_retry import notice_retryable
from storage import message_deliveries as store, messages_service, quota_continuations
from storage.background import run_update_event_transaction
from storage.models import agent_sessions, messages
from tests.test_partner_topic_steer_order import _steer
from tests.test_partner_topic_talk import (  # noqa: F401
    _start_topic, accept, accept_with_topic_steer, create, history, main_delivery, send, start, status, talk,
)
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_person_stop import _stop
from tests.test_quota_continuation import _evidence
from tests.test_vibey_agent import published  # noqa: F401


@pytest.mark.parametrize('ending', ['failure', 'stop', 'quota'])
@pytest.mark.parametrize('rooms', ['topic', 'topic_and_main', 'main_and_topic', 'two_topics'])
def test_only_one_content_free_ending_in_main(talk, management_http, published, ending, rooms, monkeypatch):
    from unittest.mock import Mock
    from storage import quota_episode

    push = Mock(return_value=True)
    monkeypatch.setattr('core.web_push_notifications.maybe_notify_inbox_message', push)

    engine, owner, wakes = talk
    with engine.begin() as conn:
        # A different sender in main must never inherit a topic notification.
        _earlier_member(conn)
    topics = [create(owner, 'main') for _ in range(2 if rooms == 'two_topics' else 1)]
    questions = [send(owner, sid, 'PrivateQuestion') for sid in topics]
    rows = list(wakes)
    if 'main' in rooms:
        rows.insert(0 if rooms.startswith('main') else 1, main_delivery(engine))
    tid = start(engine, rows[:1])
    with engine.begin() as conn:
        assert accept(conn, tid)
    for n, delivery in enumerate(rows[1:]):
        _steer(engine, delivery, tid, n)
    published.clear()
    reset = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    with run_update_event_transaction(engine) as conn:
        if ending == 'stop':
            _stop(conn, tid)
        else:
            evidence = _evidence(backend='vibey', reset_at=reset) if ending == 'quota' else {}
            evidence.update(result_text='PrivateResult', terminal_error='PrivateDiagnostic', topic_buttons=['PrivateButton'],
                            output_provenance={'error_kind': 'overloaded', 'turn_failure_notification': {'failure_id': 'failure:123'}})
            result = store.terminalize_turn(conn, tid, outcome='failed', settled_by='result',
                                            evidence_kind='terminal_result', evidence=evidence)
        assert not store.terminalize_turn(conn, tid, outcome='failed', settled_by='late', evidence_kind='late')['changed']
    if ending != 'stop':
        quota_episode.publish(engine, 'ses_main', result['quota_effect'])
    member = management_http('member')
    for sid in topics:
        assert history(engine, sid) == [('user', 'PrivateQuestion')]
        assert status(owner, sid) == 'idle'
        assert owner('GET', f'/api/sessions/{sid}/bootstrap').get_json()['unread_count'] == 0
        assert member('GET', f'/api/sessions/{sid}/messages').status_code == 404
        with engine.connect() as conn:
            assert not json.loads(conn.scalar(select(agent_sessions.c.metadata_json).where(
                agent_sessions.c.id == sid))).get('pending_inputs')
    assert not [r for e, r in published if r.get('session_id') in topics and e != 'session.status']
    shared = member('GET', '/api/sessions/ses_main/messages').get_json()['messages']
    live = [r for event, r in published if event == 'message.new' and r.get('session_id') == 'ses_main']
    assert not any(word in str((shared, live)) for word in ['Private', '_web_push_', *topics, *(q['id'] for q in questions)])
    with engine.connect() as conn:
        lines = conn.execute(select(messages.c.type).where(
            messages.c.session_id == 'ses_main', messages.c.type.in_(['turn_stopped', 'notify']))).all()
        if 'main' not in rooms:
            assert not quota_continuations.pending(conn, 'ses_main')
    if ending == 'stop':
        assert not lines and not live and not push.called
        return
    assert [line.type for line in lines] == ['notify']
    notice, = [r for r in shared if r['type'] == 'notify']
    assert [r['id'] for r in live] == [notice['id']]
    assert notice['metadata']['failure_id'] == 'failure:123'
    assert [call.args[0]['id'] for call in push.call_args_list] == [notice['id']]
    with engine.connect() as conn:
        assert messages_service.session_unread_summary(conn, 'ses_main')['unread_count'] == 1
        _assert_topic_sender(conn, questions[0], notice)
    if ending == 'failure':
        assert notice['text'] == 'The model provider is overloaded. Try again in a moment.'
    assert notice_retryable(notice) == ('main' in rooms)
    if 'main' not in rooms:
        assert 'turn_id' not in notice['metadata']
    if ending == 'quota':
        assert notice['content']['quota_notice']['source'] == 'Fixture'
        if 'main' not in rooms:
            assert notice['content']['quota_notice'] == {'source': 'Fixture', 'waiting': False, 'reset_at': reset}


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['topic', 'mixed', 'steering', 'marked'])
async def test_live_failure_never_mirrors_diagnostic_even_with_shared_input(talk, management_http, published, case):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from dataclasses import replace
    from core.backend_failure import emit_backend_failure
    from core.message_output import terminal_turn_output
    from storage import turn_speech
    from tests.test_quota_episode import _accept, _manager

    engine, owner, wakes = talk
    sid = create(owner, 'main')
    gate = _manager(engine)
    recovery = AsyncMock(return_value=False)
    gate.controller.agent_auth_service = SimpleNamespace(maybe_emit_auth_recovery_message=recovery)
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == 'ses_main').values(
            agent_backend='vibey', model='fixture-model'))
        if case == 'marked':
            turn_speech.set_enabled(conn, 'ses_main', True)
            _earlier_member(conn)
    if case == 'steering':
        context, tid = await _accept(gate, 'ses_main', 'public question')
        send(owner, sid, 'PrivateQuestion')
        steer = wakes[0]
        context.platform_specific.pop('agent_session_id', None)
    else:
        question = send(owner, sid, 'PrivateQuestion')
        context, tid = await _start_topic(gate, engine, 'ses_main', wakes[0])
        if case == 'marked':
            context.platform_specific['speaks_by_send'] = True
        steer = main_delivery(engine) if case == 'mixed' else None
    if steer:
        with run_update_event_transaction(engine) as conn:
            native = store.get_turn(conn, tid)['native_turn_id']
            assert store.open_steer_attempt(conn, steer['id'], expected_version=steer['version'], turn_id=tid,
                                            attempt_id='steer', expected_native_turn_id=native)
            if case == 'mixed':
                assert store.materialize_acceptance(conn, delivery_id=steer['id'], expected_attempt_id='steer',
                                                    turn_id=tid, evidence={'kind': 'accepted'})
    output = replace(terminal_turn_output(), metadata={'error_kind': 'overloaded'})
    display = 'The model provider is overloaded. Try again in a moment.' if case == 'marked' else 'PrivateQuestion'
    await emit_backend_failure(gate.controller, context, 'vibey', 'PrivateDiagnostic', display_text=display, output=output)
    recovery.assert_not_awaited()
    for _ in range(150):
        if any(e == 'message.new' and r.get('type') == 'notify' for e, r in published):
            break
        await asyncio.sleep(0.01)
    live = [r for e, r in published if e == 'message.new' and r.get('session_id') == 'ses_main' and r['type'] == 'notify']
    shared = management_http('member')('GET', '/api/sessions/ses_main/messages').get_json()['messages']
    notice, = [r for r in shared if r['type'] == 'notify']
    assert [r['id'] for r in live] == [notice['id']]
    assert 'Private' not in str((live, shared)) and sid not in str((live, shared))
    assert notice['text'] == 'The model provider is overloaded. Try again in a moment.'
    assert notice_retryable(notice) == (case != 'topic')
    if case == 'marked':
        assert notice['metadata']['retry_owner_only'] is True
        assert question['id'] not in str((live, shared)) and '_web_push_' not in str((live, shared))
        with engine.connect() as conn:
            _assert_topic_sender(conn, question, notice)
            assert messages_service.session_unread_summary(conn, 'ses_main')['unread_count'] == 1


def test_old_topic_errors_are_not_unread(talk):
    engine, owner, _ = talk
    sid = create(owner, 'main')
    with engine.begin() as conn:
        messages_service.append(conn, scope_id=None, session_id=sid, author='agent', platform='avibe',
                                message_type='error', text='older release')
        assert messages_service.unread_counts_by_session(conn, topics=True) == {}
        assert messages_service.unread_summary(conn, topics=True) == ({}, {})
    assert owner('GET', f'/api/topic-list/row/{sid}').get_json()['row']['unread'] == 0


def _earlier_member(conn):
    messages_service.append(conn, session_id='ses_main', scope_id=None, platform='avibe', author='user',
                            message_type='user', text='Earlier', metadata={'_web_push_user_key': 'remote:member-1'})


def _assert_topic_sender(conn, question, notice):
    original = conn.scalar(select(messages.c.metadata_json).where(messages.c.id == question['id']))
    assert web_push_notifications._web_push_user_keys_for_message(conn, notice['id']) == [json.loads(original)['_web_push_user_key']]


def _failure(conn, tid):
    return messages_service.append(conn, session_id='ses_main', scope_id=None, platform='avibe', source='agent',
        author='agent', message_type='notify', text='failed', metadata={
            'backend': 'vibey', 'event': 'backend_failure', 'failure_id': 'turn:' + tid, 'turn_id': tid})


@pytest.mark.parametrize('way', ['retry', 'quota'])
def test_retry_or_quota_trial_keeps_the_private_sender_and_retry_boundary(talk, management_http, way):
    from storage import turn_speech

    engine, owner, wakes = talk
    main = 'ses_main'
    sid = create(owner, 'main')
    with engine.begin() as conn:
        turn_speech.set_enabled(conn, main, True)
        _earlier_member(conn)
    question = send(owner, sid)
    if way == 'retry':
        tid = start(engine, wakes)
        with engine.begin() as conn:
            assert accept(conn, tid)
            first = _failure(conn, tid)
        with run_update_event_transaction(engine) as conn:
            assert store.terminalize_turn(conn, tid, outcome='failed', settled_by='terminal_result',
                                          evidence_kind='terminal_result')['changed']
        assert owner('POST', f'/api/sessions/{main}/messages', payload={'retry_for': first['id']}).status_code in (200, 202)
        trial = wakes[-1]
    else:
        tid = accept_with_topic_steer(engine, main_delivery(engine), wakes[0])
        with run_update_event_transaction(engine) as conn:
            assert store.terminalize_turn(conn, tid, outcome='failed', settled_by='result', evidence_kind='terminal_result',
                                          evidence=_evidence(backend='vibey'))['changed']
        with engine.connect() as conn:
            trial = quota_continuations.pending(conn, main)
            assert trial and quota_continuations.latest_cut_turn_id(trial) == tid
    again = start(engine, [trial], tid='again')
    with engine.begin() as conn:
        assert accept(conn, again)
        before = messages_service.session_unread_summary(conn, main)['unread_count']
        notice = _failure(conn, again)
        _assert_topic_sender(conn, question, notice)
        assert messages_service.session_unread_summary(conn, main)['unread_count'] == before + 1
        assert notice['metadata']['retry_owner_only'] is True
        assert store.terminalize_turn(conn, again, outcome='failed', settled_by='result', evidence_kind='terminal_result')['changed']
    denied = management_http('member')('POST', f'/api/sessions/{main}/messages', payload={'retry_for': notice['id']})
    assert denied.status_code == 409


def test_topic_steer_settling_after_a_main_chat_cut_never_borrows_its_wait(talk):
    engine, owner, wakes = talk
    sid = create(owner, 'main')
    tid = start(engine, [main_delivery(engine)])
    with engine.begin() as conn:
        assert accept(conn, tid)
    send(owner, sid)
    did = wakes[0]['id']
    with engine.begin() as conn:
        assert store.open_steer_attempt(conn, did, expected_version=store.get_delivery(conn, did)['version'],
                                        turn_id=tid, attempt_id='late', expected_native_turn_id='native')
    with run_update_event_transaction(engine) as conn:
        assert store.terminalize_turn(conn, tid, outcome='failed', settled_by='result', evidence_kind='terminal_result',
                                      evidence=_evidence(backend='vibey'))['changed']
        assert store.materialize_acceptance(conn, delivery_id=did, expected_attempt_id='late',
                                            turn_id=tid, evidence={'kind': 'accepted'})
        assert quota_continuations.pending(conn, 'ses_main')
        partner_topics.settle(conn, store.get_turn(conn, tid), [store.get_delivery(conn, did)])
    assert len(history(engine, sid)) == 1 and status(owner, sid) == 'idle'
