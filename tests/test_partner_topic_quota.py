"""An unanswered owner input gets the cut's cause, not a shared-chat recovery action."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event, select

from core import partner_topics, web_push_notifications
from modules.agents.vibey.errors import error_text
from storage import message_deliveries as store, messages_service, quota_continuations, quota_notices
from storage.background import run_update_event_transaction
from storage.models import agent_sessions, messages
from tests.test_partner_topic_talk import (  # noqa: F401
    _start_topic, accept, create, main_delivery, send, start, status, talk,
)
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_quota_continuation import _evidence
from tests.test_vibey_agent import published  # noqa: F401
from vibe.i18n import t


def _finish(engine, tid, **facts):
    with run_update_event_transaction(engine) as conn:
        return store.terminalize_turn(
            conn, tid, outcome='failed', settled_by='result', evidence_kind='terminal_result',
            evidence={**_evidence(backend='vibey', **facts), 'result_text': 'private diagnostics',
                      'topic_buttons': ['not an answer']},
        )['changed']


@pytest.mark.parametrize('case', ['future', 'past', 'missing', 'malformed', 'no_source', 'rate_limit'])
def test_quota_error_live_and_reloaded_is_private_and_timeless(talk, management_http, published, monkeypatch, case):
    engine, owner, wakes = talk
    lang = 'zh' if case == 'future' else 'en'
    monkeypatch.setattr('vibe.ui_server._request_ui_language', lambda: lang)
    sid = create(owner, 'main')
    send(owner, sid)
    tid = start(engine, wakes)
    with engine.begin() as conn:
        assert accept(conn, tid)
    engine.dispose()
    reset = datetime.now(timezone.utc) + timedelta(hours=2)
    facts = {'future': {'reset_at': reset.isoformat()}, 'past': {'reset_at': '2000-01-01T00:00:00Z'},
             'missing': {}, 'malformed': {'reset_at': 'in two hours'}, 'no_source': {'source_label': '  '},
             'rate_limit': {'cause': 'rate_limit'}}[case]
    assert _finish(engine, tid, **facts) and not _finish(engine, tid, source_label='late')
    assert status(owner, sid) == 'idle'
    live, = [row for event, row in published if event == 'message.new' and row.get('session_id') == sid
             and row['type'] == 'error']
    url = f'/api/sessions/{sid}/messages'
    member = management_http('member')
    assert member('GET', url).status_code == 404
    assert not member('GET', '/api/sessions/ses_main/messages').get_json()['messages']
    with engine.connect() as conn:
        assert not quota_continuations.pending(conn, 'ses_main')
        stored = conn.execute(select(messages.c.content_text, messages.c.content_json).where(
            messages.c.id == live['id'])).one()
    expected = t('partnerTopic.quota', lang, source='Fixture')
    notice = {'source': 'Fixture', 'waiting': False}
    if case == 'future':
        notice['reset_at'] = reset.isoformat()
    if case in ('no_source', 'rate_limit'):
        expected, notice = error_text(None, lang), None
    assert stored.content_text == expected
    assert json.loads(stored.content_json).get('quota_notice') == notice
    _, reload = owner('GET', url).get_json()['messages']
    for row in (live, reload):
        assert row['text'] == expected and row['type'] == 'error'
        assert row['content'].get('quota_notice') == notice
        assert not {'quota_continuation', 'quick_replies'} & row['content'].keys()
        assert tid not in str(row) and 'private diagnostics' not in str(row)
    if case == 'future':
        original = quota_notices.future_reset
        monkeypatch.setattr(quota_notices, 'future_reset', lambda cut: original(cut, reset + timedelta(seconds=1)))
        assert 'reset_at' not in owner('GET', url).get_json()['messages'][-1]['content']['quota_notice']


@pytest.mark.asyncio
async def test_private_dispatcher_passes_the_exact_cut_before_silencing_the_main_chat(talk):
    from tests.test_quota_episode import _fail, _manager

    engine, owner, wakes = talk
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == 'ses_main').values(
            agent_backend='vibey', model='fixture-model'))
    sid = create(owner, 'main')
    send(owner, sid)
    gate = _manager(engine)
    context, _ = await _start_topic(gate, engine, 'ses_main', wakes[0])
    await _fail(gate, context, 7, wrote=True)
    _, answer = owner('GET', f'/api/sessions/{sid}/messages').get_json()['messages']
    assert answer['content']['quota_notice'] == {'source': 'Fixture7', 'waiting': False}
    assert not owner('GET', '/api/sessions/ses_main/messages').get_json()['messages']


@pytest.mark.asyncio
@pytest.mark.parametrize('person,lang', [(True, 'zh'), (True, 'en'), (False, 'en')])
async def test_only_person_stop_of_the_partner_turn_explains_the_interruption(talk, monkeypatch, person, lang):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from tests.test_quota_episode import _manager

    engine, owner, wakes = talk
    push = Mock()
    monkeypatch.setattr(web_push_notifications, 'maybe_notify_inbox_message', push)
    monkeypatch.setattr('vibe.ui_server._request_ui_language', lambda: lang)
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == 'ses_main').values(
            agent_backend='vibey', model='fixture-model'))
    sid = create(owner, 'main')
    send(owner, sid)
    gate = _manager(engine)
    gate.controller.command_handler = SimpleNamespace(handle_stop=AsyncMock(return_value=True))
    _, tid = await _start_topic(gate, engine, 'ses_main', wakes[0])
    assert (await gate.cancel('ses_main', person_stop=person))['ok']
    with run_update_event_transaction(engine) as conn:
        ended = store.terminalize_turn(conn, tid, outcome='canceled', settled_by='stopped', evidence_kind='terminal_result')
        turn = ended['turn']
        assert turn['terminal_outcome'] == 'canceled'
        assert ('ending' in json.loads(turn['terminal_evidence_json'])) is person
        assert not store.list_queued(conn, 'ses_main')
    _, row = owner('GET', f'/api/sessions/{sid}/messages').get_json()['messages']
    expected = t('partnerTopic.personStopped', lang) if person else error_text(None, lang)
    assert row['text'] == expected and expected != 'partnerTopic.personStopped'
    assert 'quota_notice' not in row['content'] and status(owner, sid) == 'idle'
    assert row['read_at'] is None
    assert owner('GET', f'/api/sessions/{sid}/bootstrap').get_json()['unread_count'] == 1
    assert sum(c.args[0]['session_id'] == sid for c in push.call_args_list) == int(not person)


def test_only_topic_agent_errors_are_unread_and_seek_the_topic_range(talk, management_http):
    engine, owner, wakes = talk
    sid = create(owner, 'main')
    send(owner, sid)
    tid = start(engine, wakes)
    with engine.begin() as conn:
        assert accept(conn, tid)
    assert _finish(engine, tid)
    with engine.begin() as conn:
        for target, author in [('ses_main', 'agent'), (sid, 'user')]:
            messages_service.append(conn, scope_id=None, session_id=target, author=author, platform='avibe',
                                    message_type='error', text='not an unread answer')
    _, answer, _ = owner('GET', f'/api/sessions/{sid}/messages').get_json()['messages']
    with engine.connect() as conn:
        statements = []
        event.listen(conn, 'before_cursor_execute', lambda _, __, sql, params, *a: statements.append((sql, params)))
        assert messages_service.unread_counts_by_session(conn, platform='avibe', topics=True) == {sid: 1}
        assert messages_service.unread_summary(conn, platform='avibe', topics=True) == ({}, {sid: 1})
        reads = [(sql, params) for sql, params in statements if 'error' in params]
        assert len(reads) == 2
        for sql, params in reads:
            plan = [r[-1] for r in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + sql, params).all()]
            assert any('ix_messages_unread_session' in s and 'session_id>? AND session_id<?' in s for s in plan), plan
            assert not any('SCAN messages' in s or 'TEMP B-TREE' in s for s in plan), plan
        assert messages_service.unread_counts(conn) == {}
        assert messages_service.unread_summary(conn) == ({}, {})
        assert messages_service.session_unread_summary(conn, sid, topics=True) == {
            'unread_count': 1, 'first_unread_message_id': answer['id']}
    assert owner('GET', f'/api/topic-list/row/{sid}').get_json()['row']['unread'] == 1
    assert sid not in management_http('member')('GET', '/api/inbox').text
    assert owner('POST', f'/api/sessions/{sid}/mark-read', payload={}).status_code == 200
    assert owner('GET', f'/api/sessions/{sid}/bootstrap').get_json()['first_unread_message_id'] is None
    assert owner('GET', f'/api/topic-list/row/{sid}').get_json()['row']['unread'] == 0


def test_quota_trial_keeps_the_private_retry_boundary(talk, management_http):
    from storage import turn_speech

    engine, owner, wakes = talk
    main = 'ses_main'
    sid = create(owner, 'main')
    with engine.begin() as conn:
        turn_speech.set_enabled(conn, main, True)
    send(owner, sid)
    tid = start(engine, [main_delivery(engine), wakes[0]])
    with engine.begin() as conn:
        assert len(accept(conn, tid)) == 2
    assert _finish(engine, tid)
    with engine.connect() as conn:
        trial = quota_continuations.pending(conn, main)
        assert trial and quota_continuations.latest_cut_turn_id(trial) == tid
    again = start(engine, [trial], tid='quota_trial')
    with engine.begin() as conn:
        assert accept(conn, again)
        notice = messages_service.append(conn, session_id=main, scope_id=None, platform='avibe', source='agent',
            author='agent', message_type='notify', text='failed', metadata={
                'event': 'backend_failure', 'failure_id': again, 'turn_id': again})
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
    assert _finish(engine, tid)
    with run_update_event_transaction(engine) as conn:
        assert store.materialize_acceptance(conn, delivery_id=did, expected_attempt_id='late',
                                            turn_id=tid, evidence={'kind': 'accepted'})
        turn = store.get_turn(conn, tid)
        assert quota_continuations.pending(conn, 'ses_main')
        partner_topics.settle(conn, turn, [store.get_delivery(conn, did)])  # Duplicate receipt.
    _, answer = owner('GET', f'/api/sessions/{sid}/messages').get_json()['messages']
    assert answer['content']['quota_notice'] == {'source': 'Fixture', 'waiting': False}
    assert 'quota_continuation' not in answer['content']
    assert status(owner, sid) == 'idle'


async def _first_word_then_work(engine, sid, tid):
    """`reply`, and another tool begun after it: his question is struck off, the result is still to come."""
    from storage.agent_transcript import SQLiteTranscriptStore
    from core.agent_core.messages import ToolCallBlock
    from tests.agent_core.fakes import assistant
    from tests.test_avibe_rooms import reply

    assert (await reply(engine, 'avibe::channel::' + sid, 'I am looking', turn=tid))['ok']
    await SQLiteTranscriptStore(engine).append_response(
        'ses_main', assistant('narration', calls=(ToolCallBlock('work', 'echo', {}),)), final=False, turn_id=tid)


@pytest.mark.asyncio
async def test_a_quota_cut_after_the_first_word_still_names_the_quota(talk, published, monkeypatch):
    engine, owner, wakes = talk
    monkeypatch.setattr('vibe.ui_server._request_ui_language', lambda: 'zh')
    sid = create(owner, 'main')
    send(owner, sid)
    tid = start(engine, wakes)
    with engine.begin() as conn:
        assert accept(conn, tid)
    from tests.test_partner_topic_talk import consume_topic
    await consume_topic(engine, wakes[0]['id'])
    await _first_word_then_work(engine, sid, tid)
    assert status(owner, sid) == 'idle'
    assert _finish(engine, tid) and not _finish(engine, tid)
    _, first, line = owner('GET', f'/api/sessions/{sid}/messages').get_json()['messages']
    assert first['text'] == 'I am looking' and line['text'] == t('partnerTopic.quota', 'zh', source='Fixture')
    assert line['type'] == 'error' and 'private diagnostics' not in str(line)


@pytest.mark.asyncio
@pytest.mark.parametrize('worked', [True, False])
async def test_his_stop_after_the_first_word_is_named_as_his(talk, monkeypatch, worked):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from tests.test_avibe_rooms import reply
    from tests.test_partner_topic_talk import consume_topic
    from tests.test_quota_episode import _manager

    engine, owner, wakes = talk
    monkeypatch.setattr('vibe.ui_server._request_ui_language', lambda: 'zh')
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == 'ses_main').values(
            agent_backend='vibey', model='fixture-model'))
    sid = create(owner, 'main')
    send(owner, sid)
    gate = _manager(engine)
    gate.controller.command_handler = SimpleNamespace(handle_stop=AsyncMock(return_value=True))
    _, tid = await _start_topic(gate, engine, 'ses_main', wakes[0])
    await consume_topic(engine, wakes[0]['id'])
    if worked:
        await _first_word_then_work(engine, sid, tid)
    else:
        assert (await reply(engine, 'avibe::channel::' + sid, 'I am looking', turn=tid))['ok']
    assert (await gate.cancel('ses_main', person_stop=True))['ok']
    with run_update_event_transaction(engine) as conn:
        store.terminalize_turn(conn, tid, outcome='canceled', settled_by='stopped', evidence_kind='terminal_result')
    texts = [row['text'] for row in owner('GET', f'/api/sessions/{sid}/messages').get_json()['messages']][1:]
    assert texts == ['I am looking', *([t('partnerTopic.personStopped', 'zh')] if worked else [])]
