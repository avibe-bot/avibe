"""A response, not consumption alone, lets a non-transient failure continue steers together."""
import asyncio
import json
import signal
import subprocess
import sys

import pytest
from sqlalchemy import select

from core.scheduled_tasks_models import TaskExecutionRequest
from storage import message_deliveries as store
from storage.models import agent_runs, message_deliveries, messages
from tests.test_agent_transcript import COMPACTION, _assistant, _user
from tests.test_carry_continuation import FACT, claim
from tests.test_carry_request import SID, asked
from tests.test_delegation_safety_net import _accept, harness  # noqa: F401
from tests.test_quota_callers import accept, callers, finish  # noqa: F401


def _steers(h, *, last_unanswered=True, delegated=False, unanswered_first=False, all_callbacks=False):
    transcript = asked(h)
    runs = []
    for n in range(5 if last_unanswered else 4):
        if n == 2 and not all_callbacks:
            run = TaskExecutionRequest(id='fire', request_type='scheduled', session_key='avibe::project::sesB',
                                       session_policy='existing', session_id=SID, agent_backend='vibey',
                                       source_kind='scheduler', prompt='scheduled report',
                                       metadata={'created_by': {'caller': {'session_id': SID}}})
            h.requests.enqueue(run)
        else:
            sender = ('sesA', 'sesC', 'ses_main', 'sesD', 'sesA' if unanswered_first else 'sesC')[n]
            callback = sender if n == 0 or all_callbacks else None
            metadata = {'callback_mode': 'failure'} if callback else {}
            if all_callbacks and n:
                metadata['no_reply'] = True
            run = h.requests.enqueue_agent_run(
                message=f'letter {n}', session_id=SID, session_policy='existing', agent_backend='vibey',
                source_kind='agent', source_actor=sender, callback_session_id=callback, metadata=metadata,
            )
        spec = {'task_trigger_kind': run.request_type, 'task_execution_id': run.id,
                'source_kind': run.source_kind, 'source_actor': run.source_actor}
        if delegated and n == 3:
            spec['message_metadata'] = {'resource_user_context': {'user_id': 'other'}}
        _accept(h, run, into_turn='asked', finish=False, provenance={run.id: {'platform_specific': spec}})
        # Use distinct FIFO seconds. A letter submitted earlier can reach the model later.
        with h.engine.begin() as conn:
            second = 0 if unanswered_first and n == 4 else n + 1
            conn.execute(message_deliveries.update().where(message_deliveries.c.id == 'msg_' + run.id).values(
                submitted_at=f'2026-11-08T00:00:0{second}Z'))
        asyncio.run(transcript.consume_input(SID, 'msg_' + run.id, _user(run.prompt)))
        runs.append(run)
        if n == 3:
            asyncio.run(transcript.append_response(SID, _assistant('checked four'), final=False, turn_id='asked'))
    return transcript, runs


def _fail(h, turn, kind):
    return h.gate._terminalize_durable_turn(
        turn, 'failed', settled_by='terminal_result', evidence_kind='terminal_result', resume_successors=False,
        evidence={'output_provenance': {'error_kind': kind, 'turn_id': turn}, 'settles_run': True},
    )['changed']


def _take(h, transcript, runs, body):
    with h.engine.begin() as conn:
        turn = claim(h, conn)
        assert store.get_turn(conn, turn)['dispatch_text'] == body
    group = accept(h, turn)
    with h.engine.connect() as conn:
        assert store.accepted_agent_run_ids_for_turn(conn, turn) == [r.id for r in runs]
    mid, = {r['message_id'] for r in group}
    asyncio.run(transcript.consume_input(SID, mid, _user(body)))
    return turn


@pytest.mark.parametrize('case', ['fifo', 'checkpoint', 'authority'])
def test_only_the_four_before_the_response_can_share_a_turn(callers, case):
    h = callers
    transcript, runs = _steers(h, delegated=case == 'authority')
    assert _fail(h, 'asked', 'invalid_request')
    if case == 'checkpoint':
        # The same claim would have continued before compaction. Roll it back, then move the floor.
        with h.engine.connect() as conn:
            assert store.get_turn(conn, claim(h, conn))['dispatch_text'] == FACT
        asyncio.run(transcript.append_payload(SID, 'compaction', {
            **COMPACTION, 'first_kept_seq': 6, 'summarized_to_seq': 5, 'checkpoint': 'earlier',
        }))
    count = {'fifo': 4, 'checkpoint': 0, 'authority': 3}[case]
    if count:
        finish(h, _take(h, transcript, runs[:count], FACT))
    for run in runs[count:]:
        finish(h, _take(h, transcript, [run], run.prompt))
    with h.engine.begin() as conn:
        assert not store.list_queued(conn, SID) and not claim(h, conn)
    assert [h.requests.get_run(r.id)['status'] for r in runs] == ['succeeded'] * 5


@pytest.mark.parametrize('compact', [False, True])
def test_a_same_sender_replay_cannot_swallow_the_continuation(callers, compact):
    h = callers
    transcript, runs = _steers(h, unanswered_first=True)
    assert _fail(h, 'asked', 'refusal')
    if not compact:
        finish(h, _take(h, transcript, runs[-1:], 'letter 4'))
        finish(h, _take(h, transcript, runs[:-1], FACT))
        return
    with h.engine.connect() as conn:
        assert store.get_turn(conn, claim(h, conn))['dispatch_text'] == 'letter 4'
    # Without a valid continuation, the same sender's two adjacent letters still batch normally.
    asyncio.run(transcript.append_payload(SID, 'compaction', {
        **COMPACTION, 'first_kept_seq': 6, 'summarized_to_seq': 5, 'checkpoint': 'earlier',
    }))
    with h.engine.begin() as conn:
        assert store.get_turn(conn, claim(h, conn))['dispatch_text'] == 'letter 4\n\n---\n\nletter 0'


@pytest.mark.parametrize('ending,all_callbacks', [
    (('refusal',), False), (('refusal',), True), (('overloaded', 'safety'), True), (('overloaded', 'completed'), True),
])
def test_only_a_waiter_hears_of_a_spent_continuation(callers, ending, all_callbacks):
    h = callers
    transcript, runs = _steers(h, last_unanswered=False, all_callbacks=all_callbacks)
    assert _fail(h, 'asked', 'invalid_request')
    for kind in ending:
        turn = _take(h, transcript, runs, FACT)
        if kind == 'completed':
            finish(h, turn)
        else:
            assert _fail(h, turn, kind)
            assert not _fail(h, turn, kind)
    for _ in range(2):
        h.gate._reconcile_terminal_agent_runs()
    asyncio.run(h.service._drain_callbacks())
    asyncio.run(h.gate.recover_durable_delivery_state(SID, service_restart=True))
    asyncio.run(h.service._drain_callbacks())
    success = ending[-1] == 'completed'
    inputs = [e.message.content[-1].text for e in asyncio.run(transcript.load_for_run(SID)).entries if e.kind == 'input']
    assert inputs == ['Which project?', *(r.prompt for r in runs), FACT]
    assert [h.requests.get_run(r.id)['status'] for r in runs] == ['succeeded' if success else 'failed'] * 4
    with h.engine.begin() as conn:
        assert not store.list_queued(conn, SID) and not claim(h, conn)
        notices = conn.execute(select(agent_runs).where(agent_runs.c.source_kind == 'callback')).mappings().all()
        assert not conn.scalar(select(messages.c.id).where(messages.c.metadata_json.contains('turn_carry_exhausted')))
    assert [(n['session_id'], n['parent_run_id']) for n in notices] == ([] if success else [('sesA', runs[0].id)])
    if not success:
        assert json.loads(notices[0]['metadata_json'])['turn_carry_run_ids'] == [runs[0].id]
        assert h.requests.get_run(runs[0].id)['callback_run_id'] == notices[0]['id']
        if all_callbacks:
            assert [h.requests.get_run(r.id)['callback_status'] for r in runs] == ['sent', 'skipped', 'skipped', 'skipped']


@pytest.mark.skipif(sys.platform == 'win32', reason='SIGKILL')
def test_killed_after_commit_recovers_exactly_one_continuation(callers):
    h = callers
    transcript, runs = _steers(h, last_unanswered=False)
    killed = subprocess.run([sys.executable, '-c', '''
import os, signal, sys
from pathlib import Path
from storage.db import create_sqlite_engine
from storage.message_deliveries import terminalize_turn
with create_sqlite_engine(Path(sys.argv[1])).begin() as conn:
    assert terminalize_turn(conn, 'asked', outcome='failed', settled_by='terminal_result', evidence_kind='terminal_result',
                            evidence={'output_provenance': {'error_kind': 'unknown'}, 'settles_run': True})['changed']
os.kill(os.getpid(), signal.SIGKILL)
''', h.engine.url.database], timeout=30)
    assert killed.returncode == -signal.SIGKILL
    starts = []

    async def capture(_session, _context, text, **kwargs):
        starts.append((kwargs['logical_turn_id'], text))

    h.gate._active_identity = lambda *_: None
    h.gate._run = capture
    asyncio.run(h.gate.recover_durable_delivery_state(SID, service_restart=True))
    (turn, body), = starts
    assert body == FACT
    accept(h, turn)
    with h.engine.connect() as conn:
        assert store.accepted_agent_run_ids_for_turn(conn, turn) == [r.id for r in runs]
    finish(h, turn)
    asyncio.run(h.gate.recover_durable_delivery_state(SID, service_restart=True))
    assert starts == [(turn, FACT)]
    with h.engine.connect() as conn:
        assert not store.list_queued(conn, SID)
    assert [e.row_id for e in asyncio.run(transcript.load_for_run(SID)).entries if e.kind == 'input'] == [
        'question', *('msg_' + r.id for r in runs)]
