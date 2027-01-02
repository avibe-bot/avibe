"""The queue retains per-letter ownership; only the new, shared fact enters context."""
import asyncio

import pytest
from sqlalchemy import select

from storage import message_deliveries as store
from storage.agent_transcript import SQLiteTranscriptStore
from storage.models import messages
from tests.test_agent_transcript import COMPACTION, _assistant, _user
from tests.test_delegation_safety_net import _accept, harness  # noqa: F401
from tests.test_quota_callers import accept, callers, cut, dispatch, finish, claim as quota_claim  # noqa: F401
from tests.test_session_delivery_fsm import _Controller, _context


FACT = 'An earlier Turn ended with a failure. Its messages and work so far stand above; go on with whatever is still open.'


def fail(h, turn, kind='stalled'):
    with h.engine.begin() as conn:
        store.terminalize_turn(conn, turn, outcome='failed', settled_by='terminal_result', evidence_kind='terminal_result',
                               evidence={'output_provenance': {'error_kind': kind}, 'settles_run': True})


def claim(h, conn):
    with h.gate._runtime_start_owner_in_transaction(conn, 'sesB', 'vibey') as owner:
        return h.gate._claim_fifo_batch_in_transaction(conn, owner=owner, session_id='sesB', backend='vibey')


def failed_pair(h):
    first = dispatch(h)
    second = h.requests.enqueue_agent_run(
        message='Check the other report', session_id='sesB', session_policy='existing', agent_backend='vibey',
        source_kind='agent', source_actor='sesC', callback_session_id='sesC', metadata={'callback_mode': 'failure'},
    )
    turn = _accept(h, first, finish=False)
    _accept(h, second, into_turn=turn, finish=False)
    transcript = SQLiteTranscriptStore(h.engine)
    for request in (first, second):
        asyncio.run(transcript.consume_input('sesB', 'msg_' + request.id, _user(request.prompt)))
    fail(h, turn)
    return first, second


def test_failed_letters_stay_in_context_across_restart_and_share_one_successor(callers):
    h = callers
    first, second = failed_pair(h)
    transcript = SQLiteTranscriptStore(h.engine)
    expected = ['msg_' + request.id for request in (first, second)]
    assert [r.row_id for r in asyncio.run(transcript.load_for_run('sesB')).entries if r.kind == 'input'] == expected
    with pytest.raises(RuntimeError, match='simulated crash'):
        with h.engine.begin() as conn:
            assert claim(h, conn)
            raise RuntimeError('simulated crash')
    with h.engine.begin() as conn:
        turn = claim(h, conn)
        assert turn and not claim(h, conn)
        rows = store.initial_deliveries_for_turn(conn, turn)
        assert len(rows) == 2
        saved = store.get_turn(conn, turn)
    ctx = _context('sesB')
    _, body = h.gate._prepare_turn_dispatch(ctx, saved, rows)
    assert body == FACT and not ctx.platform_specific['harness_hints']
    accepted = accept(h, turn)
    assert len({r['message_id'] for r in accepted}) == 1
    mid = accepted[0]['message_id']
    with h.engine.connect() as conn:
        assert conn.scalar(select(messages.c.content_text).where(messages.c.id == mid)) == FACT
    asyncio.run(transcript.consume_input('sesB', mid, _user(body)))
    assert [r.row_id for r in asyncio.run(transcript.load_for_run('sesB')).entries if r.kind == 'input'] == expected + [mid]
    finish(h, turn)
    for request in (first, second):
        assert h.requests.get_run(request.id)['status'] == 'succeeded'


def test_only_read_letters_share_the_continuation_and_unread_steers_go_first(callers):
    """Consumption alone used to fold an unanswered steer into a low-priority continuation."""
    h = callers
    first, read, unread = (dispatch(h, sender) for sender in ('sesA', 'sesC', 'sesD'))
    turn = _accept(h, first, finish=False)
    transcript = SQLiteTranscriptStore(h.engine)
    for run in (first, read, unread):
        if run != first:
            _accept(h, run, into_turn=turn, finish=False)
        entry = asyncio.run(transcript.consume_input('sesB', 'msg_' + run.id, _user(run.prompt)))
        if run == read:
            boundary = entry.context_seq
    with h.engine.begin() as conn:
        table = store.message_deliveries
        conn.execute(table.update().where(table.c.turn_role == 'steer').values(priority='p1'))
        store.terminalize_turn(conn, turn, outcome='failed', settled_by='terminal_result', evidence_kind='terminal_result',
                               evidence={'output_provenance': {'error_kind': 'stalled', 'read_through': boundary}})
        head = store.claimable_fifo_head(conn, 'sesB')
        assert head['id'] == 'msg_' + unread.id + '~carry' and head['priority'] == 'p1'
        assert store.turn_carry(head)['unread'] and 'context_input' not in store.turn_carry(head)
        retry = claim(h, conn)
        assert store.get_turn(conn, retry)['dispatch_text'] == unread.prompt
    accept(h, retry)
    finish(h, retry)
    with h.engine.begin() as conn:
        continued = claim(h, conn)
        assert store.get_turn(conn, continued)['dispatch_text'] == FACT
        assert {r['id'] for r in store.initial_deliveries_for_turn(conn, continued)} == {
            'msg_' + r.id + '~carry' for r in (first, read)
        }


def test_context_carries_park_after_three_and_never_replay_the_fact(callers):
    h = callers
    requests = failed_pair(h)
    transcript = SQLiteTranscriptStore(h.engine)
    for i in range(3):
        with h.engine.begin() as conn:
            turn = claim(h, conn)
            assert store.get_turn(conn, turn)['dispatch_text'] == FACT
        group = accept(h, turn)
        assert len(group) == 2
        asyncio.run(transcript.consume_input('sesB', group[0]['message_id'], _user(FACT)))
        fail(h, turn, 'network')
    with h.engine.begin() as conn:
        assert not claim(h, conn)
        parked = store.list_queued(conn, 'sesB')
        assert len(parked) == 2
        assert {p['id'] for p in parked} == {'msg_' + r.id + '~carry' * 4 for r in requests}
        assert {p['dispatch_text'] for p in parked} == {r.prompt for r in requests}
        store.release_parked_inputs(conn, 'sesB', turn_id='external')
        replay = claim(h, conn)
        body = store.get_turn(conn, replay)['dispatch_text']
        assert body == FACT  # Parked or not: they have been read and worked on.
    letter = accept(h, replay)[0]
    asyncio.run(transcript.consume_input('sesB', letter['message_id'], _user(body)))
    view = asyncio.run(transcript.load_for_run('sesB'))
    assert [r.message.content[-1].text for r in view.entries if r.kind == 'input'] == [*(r.prompt for r in requests), FACT]


def test_a_failed_fact_cannot_restore_a_canceled_members_original_text(callers):
    from storage.models import agent_runs

    h = callers
    first, second = failed_pair(h)
    with h.engine.begin() as conn:
        turn = claim(h, conn)
    group = accept(h, turn)
    transcript = SQLiteTranscriptStore(h.engine)
    asyncio.run(transcript.consume_input('sesB', group[0]['message_id'], _user(FACT)))
    with h.engine.begin() as conn:
        conn.execute(agent_runs.update().where(agent_runs.c.id == second.id).values(cancel_requested=1))
    fail(h, turn)
    visible = asyncio.run(transcript.load_for_run('sesB')).entries
    assert [r.row_id for r in visible if r.kind == 'input'] == ['msg_' + first.id, 'msg_' + second.id]
    with h.engine.begin() as conn:
        assert [r['id'] for r in store.list_queued(conn, 'sesB')] == ['msg_' + first.id + '~carry~carry']


def test_an_unresolvable_member_cannot_join_a_claim_from_another_sender(callers, monkeypatch):
    h = callers
    failed_pair(h)
    with h.engine.begin() as conn:
        first, second = store.list_queued(conn, 'sesB')
        check = h.gate._has_resolvable_delivery_input
        monkeypatch.setattr(h.gate, '_has_resolvable_delivery_input', lambda c, r: r['id'] != second['id'] and check(c, r))
        turn = claim(h, conn)
        assert [r['id'] for r in store.initial_deliveries_for_turn(conn, turn)] == [first['id']]
        assert store.get_delivery(conn, second['id'])['state'] == 'queued'


@pytest.mark.parametrize('cancel', [0, 1])
def test_cancel_does_not_bring_back_the_canceled_caller_or_block_the_other(callers, cancel):
    h = callers
    pair = failed_pair(h)
    from types import SimpleNamespace
    from vibe.cli_data_runs import _runs_cancel

    sender = ('sesA', 'sesC')[cancel]
    caller = SimpleNamespace(stores=SimpleNamespace(request_store=h.requests, session_turns=h.gate),
                             caller_env={'AVIBE_SESSION_ID': sender})
    command = _runs_cancel(SimpleNamespace(run_id=pair[cancel].id), caller)
    result = asyncio.run(command()) if callable(command) else command
    assert result['cancel_code'] == 'run_canceled_without_live_stop'
    with h.engine.begin() as conn:
        turn = claim(h, conn)
        assert store.get_turn(conn, turn)['dispatch_text'] == FACT
    accept(h, turn)
    view = asyncio.run(SQLiteTranscriptStore(h.engine).load_for_run('sesB'))
    assert [r.message.content[-1].text for r in view.entries if r.kind == 'input'] == [pair[1 - cancel].prompt]
    with h.engine.connect() as conn:
        assert store.accepted_agent_run_ids_for_turn(conn, turn) == [pair[1 - cancel].id]
    finish(h, turn)
    assert h.requests.get_run(pair[cancel].id)['status'] == 'canceled'


@pytest.mark.parametrize('compact', [False, True])
def test_an_unknown_shared_start_rechecks_each_original_after_restart(callers, compact):
    from core.session_turns import SessionTurnManager

    h = callers
    pair = failed_pair(h)
    transcript = SQLiteTranscriptStore(h.engine)
    with h.engine.begin() as conn:
        lost = claim(h, conn)
        assert store.get_turn(conn, lost)['dispatch_text'] == FACT
    if compact:
        asyncio.run(transcript.append_payload('sesB', 'compaction', {
            **COMPACTION, 'first_kept_seq': 2, 'summarized_to_seq': 1, 'checkpoint': 'earlier',
        }))

    starts = []

    async def capture(_session, _context_value, text, **kwargs):
        starts.append((kwargs['logical_turn_id'], text))

    h.gate = SessionTurnManager(_Controller(), build_context=_context)
    h.gate._engine = h.engine
    h.gate.controller.scheduled_task_service = h.service
    h.gate._active_identity = lambda *_: None
    h.gate._run = capture
    asyncio.run(h.gate.recover_durable_delivery_state('sesB', service_restart=True))
    with h.engine.connect() as conn:
        assert store.get_turn(conn, lost)['start_receipt_outcome'] == 'unknown'
    prompts = {r.id: r.prompt for r in pair}
    for index in range(2 if compact else 1):
        if index:
            asyncio.run(h.gate.drain_delivery_queue('sesB'))
        [(turn, body)] = starts
        starts.clear()
        assert turn != lost
        if not compact:
            view = asyncio.run(transcript.load_for_run('sesB'))
            assert [r.message.content[-1].text for r in view.entries if r.kind == 'input'] == [r.prompt for r in pair]
            assert body == FACT
        else:
            assert body in prompts.values()
        accepted = accept(h, turn)
        with h.engine.connect() as conn:
            ids = store.accepted_agent_run_ids_for_turn(conn, turn)
        if compact:
            [rid] = ids
            assert body == prompts.pop(rid)
        else:
            assert set(ids) == set(prompts)
        asyncio.run(transcript.consume_input('sesB', accepted[0]['message_id'], _user(body)))
        finish(h, turn)
    assert all(h.requests.get_run(r.id)['status'] == 'succeeded' for r in pair)


def test_compaction_between_failure_and_claim_uses_original_envelopes(callers):
    h = callers
    pair = failed_pair(h)
    transcript = SQLiteTranscriptStore(h.engine)
    asyncio.run(transcript.append_payload('sesB', 'compaction', {
        **COMPACTION, 'first_kept_seq': 2, 'summarized_to_seq': 1, 'checkpoint': 'earlier',
    }))
    with h.engine.begin() as conn:
        turn = claim(h, conn)
        assert store.get_turn(conn, turn)['dispatch_text'] in {r.prompt for r in pair}
    assert len(accept(h, turn)) == 1


def test_quota_after_continuation_owns_both_runs_through_two_empty_attempts(callers):
    h = callers
    pair = failed_pair(h)
    with h.engine.begin() as conn:
        turn = claim(h, conn)
    accept(h, turn)
    for _ in range(3):
        cut(h, turn)
        with h.engine.begin() as conn:
            assert not claim(h, conn)
        turn = quota_claim(h)
        with h.engine.connect() as conn:
            row = store.get_turn(conn, turn)
            assert row['initial_delivery_id'].startswith('~quota_')
            assert FACT not in row['dispatch_text'] and 'Please work' not in row['dispatch_text']
        accept(h, turn)
    finish(h, turn)
    assert [h.requests.get_run(r.id)['status'] for r in pair] == ['succeeded'] * 2


@pytest.mark.usefixtures("the_old_way")
def test_unanswered_person_question_keeps_its_place_and_is_never_quoted_to_the_senders(callers):
    from storage import messages_service
    from storage.session_delegations import turn_took_person_input
    from tests.test_delegation_safety_net import _start_turn

    h = callers
    transcript = SQLiteTranscriptStore(h.engine)
    question = 'What is the answer?'
    with h.engine.begin() as conn:
        source = store.message_snapshot(scope_id=None, session_id='sesB', platform='avibe', author='user', source='user',
                                        message_type='user', text=question)
        row = store.insert_delivery(conn, delivery_id='question', session_id='sesB', priority='p1', state='queued',
                                    snapshot=source, dispatch_text=question)
        _start_turn(conn, 'asked', [row])
    asyncio.run(transcript.consume_input('sesB', 'question', _user(question)))
    for request in (dispatch(h), dispatch(h, 'sesC')):
        _accept(h, request, into_turn='asked', finish=False)
        asyncio.run(transcript.consume_input('sesB', 'msg_' + request.id, _user(request.prompt)))
    with h.engine.begin() as conn:
        messages_service.append(conn, session_id='sesB', scope_id=None, platform='avibe', author='agent',
                                source='agent', message_type='notify', text='Failed', metadata={'turn_id': 'asked'})
    fail(h, 'asked')
    with h.engine.begin() as conn:
        turn = claim(h, conn)
    members = accept(h, turn)
    asyncio.run(transcript.consume_input('sesB', members[0]['message_id'], _user(FACT)))
    view = asyncio.run(transcript.load_for_run('sesB'))
    assert [e.row_id for e in view.entries if e.kind == 'input'].count('question') == 1
    asyncio.run(transcript.append_response('sesB', _assistant('42'), final=True, turn_id=turn))
    with h.engine.connect() as conn:
        assert turn_took_person_input(conn, turn)
        for body in (question, 'Failed', '42'):
            assert conn.execute(select(messages.c.session_id, messages.c.platform).where(
                messages.c.content_text == body)).all() == [('sesB', 'avibe')]
    finish(h, turn)


@pytest.mark.parametrize('stop', [False, True])
def test_a_person_goes_first_and_a_stop_never_starts_another_continuation(callers, stop):
    h = callers
    failed_pair(h)
    with h.engine.begin() as conn:
        person = store.message_snapshot(scope_id=None, session_id='sesB', platform='avibe', author='user', source='user',
                                        message_type='user', text='new question')
        store.insert_delivery(conn, delivery_id='person', session_id='sesB', priority='p1', state='queued',
                              snapshot=person, dispatch_text='new question')
        turn = claim(h, conn)
        assert store.get_turn(conn, turn)['dispatch_text'] == 'new question'
    assert len(accept(h, turn)) == 1
    finish(h, turn)
    with h.engine.begin() as conn:
        turn = claim(h, conn)
        assert store.get_turn(conn, turn)['dispatch_text'] == FACT
    if not stop:
        h.gate._terminalize_durable_turn(turn, 'not_written', settled_by='pre_write_failure', evidence_kind='fixture')
        with h.engine.begin() as conn:
            turn = claim(h, conn)
            assert store.get_turn(conn, turn)['dispatch_text'] == FACT
    assert len(accept(h, turn)) == 2
    if stop:
        with h.engine.begin() as conn:
            store.terminalize_turn(conn, turn, outcome='canceled', settled_by='stopped', evidence_kind='terminal_result')
    else:
        finish(h, turn)
    with h.engine.begin() as conn:
        assert not claim(h, conn)


@pytest.mark.parametrize('settled_by,outcome', [
    ('backend_refresh', 'canceled'), ('backend_refresh', 'failed'), ('backend_disabled', 'canceled'),
])
def test_refresh_returns_only_the_joined_letter_even_with_provider_evidence(callers, settled_by, outcome):
    h = callers
    starter, report = dispatch(h), dispatch(h, 'sesC')
    turn = _accept(h, starter, finish=False)
    _accept(h, report, into_turn=turn, finish=False)
    with h.engine.begin() as conn:
        assert store.terminalize_turn(
            conn, turn, outcome=outcome, settled_by=settled_by, evidence_kind='terminal_result',
            evidence={'output_provenance': {'error_kind': 'stalled', 'turn_id': turn}},
        )['changed']
        queued = store.list_queued(conn, 'sesB')
        if settled_by == 'backend_disabled':
            assert not queued
            return
        letter, = queued
        assert letter['metadata']['turn_carry'] == 'refreshed'
        assert store.turn_carry_line(queued) == (
            'An earlier Turn was cut short when its Agent restarted. The messages below may already have been handled.'
        )
        successor = claim(h, conn)
    accept(h, successor)
    with h.engine.connect() as conn:
        assert store.accepted_agent_run_ids_for_turn(conn, successor) == [report.id]


def test_unconsumed_letter_returns_once_with_truthful_line(callers):
    h = callers
    run = dispatch(h)
    turn = _accept(h, run, finish=False)
    fail(h, turn)
    with h.engine.begin() as conn:
        queued = store.list_queued(conn, 'sesB')
        assert store.turn_carry_line(queued) == (
            'An earlier Turn ended with an error. The messages below may already have been handled.'
        )
        assert store.get_turn(conn, claim(h, conn))['dispatch_text'] == run.prompt
