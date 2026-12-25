"""A private answer finished before another input survives, even without an explicit reply."""
import itertools
import json

import pytest
from sqlalchemy import select

from storage import message_deliveries as store
from storage.agent_transcript import SQLiteTranscriptStore
from storage.background_turn_runs import run_update_event_transaction
from storage.models import agent_sessions
from tests.agent_core.fakes import assistant, user
from tests.test_avibe_rooms import reply
from tests.test_partner_topic_talk import accept, create, end, history, main_delivery, send, start, status, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401


async def _hear(engine, did, body):
    with engine.connect() as conn:
        mid = store.get_delivery(conn, did)['message_id']
    await SQLiteTranscriptStore(engine).consume_input('ses_main', mid, user(body))


def _steer(engine, delivery, tid, n):
    with run_update_event_transaction(engine) as conn:
        row = store.get_delivery(conn, delivery['id'])
        assert store.open_steer_attempt(conn, row['id'], expected_version=row['version'], turn_id=tid,
                                        attempt_id=f'att{n}', expected_native_turn_id='native')
        assert store.materialize_acceptance(conn, delivery_id=row['id'], expected_attempt_id=f'att{n}',
                                             turn_id=tid, evidence={'kind': 'accepted'})


STEPS = ('second', 'public', 'private_final', 'reply')
CASES = [case for n in range(1, len(STEPS) + 1) for case in itertools.permutations(STEPS, n)]


@pytest.mark.asyncio
@pytest.mark.parametrize('case', CASES, ids=['-'.join(case) for case in CASES])
async def test_steer_order(talk, case):  # noqa: F811
    engine, owner, wakes = talk
    sid = create(owner, 'main')
    send(owner, sid, 'Q1', 'one')
    tid = start(engine, wakes[:1])
    with engine.begin() as conn:
        accept(conn, tid)
    await _hear(engine, wakes[0]['id'], 'Q1')
    transcript = SQLiteTranscriptStore(engine)
    public = finished = False
    for n, step in enumerate(case):
        if step == 'second':
            send(owner, sid, 'Q2', 'two')
            _steer(engine, wakes[1], tid, n)
            await _hear(engine, wakes[1]['id'], 'Q2')
        elif step == 'public':
            direct = main_delivery(engine)
            _steer(engine, direct, tid, n)
            await _hear(engine, direct['id'], 'direct')
            public = True
        elif step == 'private_final':
            await transcript.append_response('ses_main', assistant('PUBLICTEXT mid' if public else 'PRIVATETEXT'),
                                             final=False, superseded=True, turn_id=tid)
            finished = not public
        else:
            assert (await reply(engine, 'avibe::channel::' + sid, 'REPLYTEXT', turn=tid))['ok']
    last = 'PUBLICTEXT end' if public else 'PRIVATETEXT end'
    await transcript.append_response('ses_main', assistant(last), final=True, turn_id=tid)
    assert end(engine, tid, text=last)
    texts = [text for kind, text in history(engine, sid) if kind != 'user']
    with engine.connect() as conn:
        meta = json.loads(conn.scalar(select(agent_sessions.c.metadata_json).where(agent_sessions.c.id == sid)))
    assert not meta.get('pending_inputs') and status(owner, sid) == 'idle'
    assert texts
    if finished and 'reply' not in case:
        assert 'PRIVATETEXT' in texts
        if 'second' not in case:
            assert not any('PUBLICTEXT' in text for text in texts)
