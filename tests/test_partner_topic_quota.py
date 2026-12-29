"""A partner's Turn ends once in its main chat. A topic holds only words."""
import json

import pytest
from sqlalchemy import select

from core import web_push_notifications
from core.backend_failure_retry import notice_retryable
from storage import message_deliveries as store, messages_service, quota_continuations
from storage.background import run_update_event_transaction
from storage.models import agent_sessions, messages
from tests.test_partner_topic_talk import (  # noqa: F401
    _start_topic, accept, accept_with_topic_steer, create, history, local_owner, main_delivery, send, start, status, talk,
)
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_quota_continuation import _evidence
from tests.test_vibey_agent import published  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['topic', 'mixed', 'steering'])
async def test_live_failure_never_mirrors_diagnostic_even_with_shared_input(talk, management_http, published, case):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from dataclasses import replace
    from core.backend_failure import emit_backend_failure
    from core.message_output import terminal_turn_output
    from tests.test_quota_episode import _accept, _manager

    engine, owner, wakes = talk
    sid = create(owner, 'main')
    gate = _manager(engine)
    recovery = AsyncMock(return_value=False)
    gate.controller.agent_auth_service = SimpleNamespace(maybe_emit_auth_recovery_message=recovery)
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == 'ses_main').values(
            agent_backend='vibey', model='fixture-model'))
        _earlier_member(conn)
    owner = local_owner()
    if case == 'steering':
        context, tid = await _accept(gate, 'ses_main', 'public question')
        send(owner, sid, 'PrivateQuestion')
        steer = wakes[0]
    else:
        question = send(owner, sid, 'PrivateQuestion')
        context, tid = await _start_topic(gate, engine, 'ses_main', wakes[0])
        steer = main_delivery(engine) if case == 'mixed' else None
    if steer:
        with run_update_event_transaction(engine) as conn:
            native = store.get_turn(conn, tid)['native_turn_id']
            assert store.open_steer_attempt(conn, steer['id'], expected_version=steer['version'], turn_id=tid,
                                            attempt_id='steer', expected_native_turn_id=native)
            if case == 'mixed':
                assert store.materialize_acceptance(conn, delivery_id=steer['id'], expected_attempt_id='steer',
                                                    turn_id=tid, evidence={'kind': 'accepted'})
    context.platform_specific['speaks_by_send'] = True
    output = replace(terminal_turn_output(), metadata={'error_kind': 'overloaded'})
    display = 'The model provider is overloaded. Try again in a moment.'
    await emit_backend_failure(gate.controller, context, 'vibey', 'PrivateDiagnostic', display_text=display, output=output)
    recovery.assert_not_awaited()
    for _ in range(150):
        if any(e == 'message.new' and r.get('type') == 'notify' for e, r in published):
            break
        await asyncio.sleep(0.01)
    live = [
        r for e, r in published
        if e == 'message.new' and r.get('session_id') == 'ses_main' and r['type'] == 'notify'
        and (r.get('metadata') or {}).get('event') != 'topic_opened'
    ]
    shared = [
        r for r in management_http('member')('GET', '/api/sessions/ses_main/messages').get_json()['messages']
        if (r.get('metadata') or {}).get('event') != 'topic_opened'
    ]
    notice, = [r for r in shared if r['type'] == 'notify']
    assert [r['id'] for r in live] == [notice['id']]
    assert 'Private' not in str((live, shared)) and sid not in str((live, shared))
    assert notice['text'] == 'The model provider is overloaded. Try again in a moment.'
    assert notice_retryable(notice)
    if case == 'topic':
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
    engine, owner, wakes = talk
    main = 'ses_main'
    sid = create(owner, 'main')
    with engine.begin() as conn:
        _earlier_member(conn)
    question = send(owner if way == 'retry' else local_owner(), sid)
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
    retry = {'retry_for': notice['id']}
    assert management_http('viewer')('POST', f'/api/sessions/{main}/messages', payload=retry).status_code == 403
    assert management_http('member')('POST', f'/api/sessions/{main}/messages', payload=retry).status_code == 202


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
    assert len(history(engine, sid)) == 1 and status(owner, sid) == 'idle'


def _asked_by_a_script(conn, delivery_id):
    conn.exec_driver_sql("INSERT INTO agent_runs (id, run_type, status, session_id, delivery_id, source_kind, created_at, updated_at, metadata_json) "
                         "VALUES ('run_script', 'agent_run', 'running', 'ses_main', ?, 'cli', 'n', 'n', '{}')", (delivery_id,))


def test_words_said_in_a_topic_are_answered_there_whoever_waits_beside_them(talk):
    """A script reads the final message, but a topic cannot be answered by one. Behind a used-up quota that is still so."""
    from storage import turn_speech

    engine, owner, wakes = talk
    send(local_owner(), create(owner, 'main'))
    script = main_delivery(engine)

    def speaks(*ids):
        with engine.connect() as conn:
            return turn_speech.snapshot(conn, 'ses_main', 'vibey', delivery_ids=list(ids)) != '{}'

    with engine.begin() as conn:
        _asked_by_a_script(conn, script['id'])
    assert not speaks(script['id'])
    assert speaks(script['id'], wakes[0]['id']) and speaks(wakes[0]['id'], script['id'])
    # The Turn both shared, as an earlier version still let them, is cut: what waits is private, and goes on speaking.
    with engine.begin() as conn:
        conn.exec_driver_sql("DELETE FROM agent_runs WHERE id='run_script'")
    tid = accept_with_topic_steer(engine, script, wakes[0])
    with run_update_event_transaction(engine) as conn:
        assert store.terminalize_turn(conn, tid, outcome='failed', settled_by='result', evidence_kind='terminal_result',
                                      evidence=_evidence(backend='vibey'))['changed']
    with engine.begin() as conn:
        waits = quota_continuations.pending(conn, 'ses_main')
        assert waits and any(cut.get('retry_owner_only') for cut in quota_continuations.cuts(waits))
        _asked_by_a_script(conn, waits['id'])
    assert speaks(waits['id'])
    with run_update_event_transaction(engine) as conn:
        assert quota_continuations.render(conn, store.get_delivery(conn, waits['id']), 'en'), 'It must not be given up.'
