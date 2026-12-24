"""An unanswered owner input gets the cut's cause, not a shared-chat recovery action."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from core import partner_topics
from modules.agents.vibey.errors import error_text
from storage import message_deliveries as store, quota_continuations, quota_notices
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
    expected = t('modelHub.recovery.quota', lang, source='Fixture')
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
