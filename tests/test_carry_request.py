"""A replay must not leave the preceding work under an unrelated person's question."""
import asyncio
import json

import pytest
from sqlalchemy import event

from storage import carry_projection, message_deliveries as store
from storage.agent_transcript import SQLiteTranscriptStore
from storage.models import message_deliveries
from tests.test_agent_transcript import COMPACTION, _assistant, _session, _tool_result, _user
from tests.test_carry_continuation import accept, claim, dispatch, fail
from tests.test_delegation_safety_net import _accept, _start_turn, harness  # noqa: F401
from tests.test_quota_callers import callers  # noqa: F401


SID = 'sesB'


def asked(h):
    with h.engine.begin() as conn:
        source = store.message_snapshot(scope_id=None, session_id=SID, platform='avibe', author='user', source='user',
                                        message_type='user', text='Which project?')
        row = store.insert_delivery(conn, delivery_id='question', session_id=SID, priority='p1', state='queued',
                                    snapshot=source, dispatch_text='Which project?')
        _start_turn(conn, 'asked', [row])
    transcript = SQLiteTranscriptStore(h.engine)
    asyncio.run(transcript.consume_input(SID, 'question', _user('Which project?')))
    return transcript


def letter(h, transcript, sender):
    request = dispatch(h, sender)
    _accept(h, request, into_turn='asked', finish=False)
    mid = 'msg_' + request.id
    asyncio.run(transcript.consume_input(SID, mid, _user(request.prompt)))
    return mid


@pytest.mark.parametrize('kind', ['person', 'continuation', 'letter', 'reaction'])
def test_start_lot_distinguishes_returned_words_from_automatic_carries(callers, kind):
    """Both the recovery scan and the writer used to treat every carry as a letter."""
    from tests.test_delegation_safety_net import _send, _steer_turn

    h = callers
    if kind == 'continuation':
        letter(h, asked(h), 'sesA')
        fail(h, 'asked')
    else:
        source = _accept(h, dispatch(h), finish=False)
        if kind == 'letter':
            fail(h, source)
        else:
            with h.engine.begin() as conn:
                reaction = kind == 'reaction'
                snapshot = store.message_snapshot(
                    scope_id=None, session_id=SID, platform='avibe', author='user', source='user',
                    message_type='agent_initiated' if reaction else 'user', text='yes',
                    metadata={'reaction': True} if reaction else {},
                )
                row = store.insert_delivery(conn, delivery_id='mine', session_id=SID, priority='p1', state='queued',
                                            snapshot=snapshot, dispatch_text='yes')
                _steer_turn(conn, source, [row])
                store.terminalize_turn(conn, source, outcome='canceled', settled_by='stopped',
                                       evidence_kind='terminal_result', evidence={})

    _accept(h, _send(h, recipient='sesD'), queue_only=True)
    with h.engine.begin() as conn:
        with h.gate._runtime_start_owner_in_transaction(conn, 'sesD', 'vibey') as owner:
            assert h.gate._claim_fifo_batch_in_transaction(conn, owner=owner, session_id='sesD', backend='vibey')
        assert store.turn_carry(store.claimable_fifo_head(conn, SID))
    observations, _ = h.gate.scan_runtime_delivery_recovery(limit=10, occupied=frozenset())
    seen = next(item for item in observations if item.session_id == SID)
    with h.engine.begin() as conn:
        turn = claim(h, conn)
        priority = kind in ('person', 'continuation')
        assert (not seen.awaits_input, bool(turn)) == (priority, priority)
        if kind == 'continuation':
            assert store.get_turn(conn, turn)['dispatch_text'] == store.TURN_CARRY_LINES['continue']
        if not priority:
            assert store.claimable_fifo_head(conn, SID)['id'] == seen.delivery_id


def test_real_replay_keeps_only_requests_before_the_call(callers):
    h = callers
    transcript = asked(h)
    first = letter(h, transcript, 'sesA')
    response = asyncio.run(transcript.append_response(SID, _assistant('checking', call_id='check'),
                                                     final=False, turn_id='asked'))
    result = asyncio.run(transcript.append_tool_result(SID, _tool_result('check', 'done'), details={}, turn_id='asked'))
    later = letter(h, transcript, 'sesC')
    # A later steer was accepted, but no response followed it.
    plans = []

    def capture(conn, cursor, sql, params, context, many):
        if sql.startswith('SELECT max(context_seq) FROM messages') and '+session_id' in sql:
            plans.append([r[-1] for r in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + sql, params)])

    event.listen(h.engine, 'before_cursor_execute', capture)
    try:
        fail(h, 'asked', 'invalid_request')
    finally:
        event.remove(h.engine, 'before_cursor_execute', capture)
    with h.engine.begin() as conn:
        assert {r['id'] for r in store.list_queued(conn, SID)} == {first + '~carry', later + '~carry'}
        turn = claim(h, conn)
        body = store.get_turn(conn, turn)['dispatch_text']
    [replay] = accept(h, turn)
    asyncio.run(transcript.consume_input(SID, replay['message_id'], _user(body)))
    view = asyncio.run(SQLiteTranscriptStore(h.engine).load_for_run(SID))
    assert [r.row_id for r in view.entries] == ['question', first, response.row_id, result.row_id, replay['message_id']]
    assert len(plans) == 1 and any('SEARCH messages USING INDEX ix_messages_turn_id' in s for s in plans[0]), plans


@pytest.mark.parametrize('actor', ['session:sesA', 'session:sesC', 'person', None, 'queue', 'archive', 'invalid'])
def test_retirement_masks_the_request_but_not_in_a_preexisting_fork(callers, actor):
    h = callers
    transcript = asked(h)
    mid = letter(h, transcript, 'sesA')
    response = asyncio.run(transcript.append_response(SID, _assistant('noted'), final=False, turn_id='asked'))
    fail(h, 'asked', 'invalid_request')
    original = asyncio.run(transcript.load_for_run(SID)).entries[1].message
    with h.engine.begin() as conn:
        bound = response.context_seq
        mask = carry_projection.fork_mask(conn, SID, bound)
        assert mask == []
        _session(conn, 'branch', None, {'fork_source_session_id': SID, 'fork_source_context_seq': bound,
                                       'fork_source_carry_mask': mask})
        child = mid + '~carry'
        if actor == 'invalid':
            assert store.retire_not_written(conn, SID, child, reason='invalid_input_before_fifo_claim')
        elif actor == 'queue':
            assert store.retire_queued_with_run(conn, SID, child)
        elif actor == 'archive':
            assert child in store.retire_for_archive(conn, SID)['delivery_ids']
        else:
            assert store.retire_for_run_cancellation(conn, SID, child, stopped_by=actor)
        assert carry_projection.fork_mask(conn, SID, bound) == [mid]
    entries = asyncio.run(transcript.load_for_run(SID)).entries
    assert [r.row_id for r in entries] == ['question', mid, response.row_id]
    assert entries[1].message == _user('[A message was here. It was withdrawn after the work below had begun.]')
    fork = asyncio.run(transcript.load_for_preview('branch')).entries
    assert [r.row_id for r in fork] == ['question', mid, response.row_id]
    assert fork[1].message == original


def test_sender_withdrawal_without_a_later_response_leaves_no_note(callers):
    transcript = asked(callers)
    mid = letter(callers, transcript, 'sesA')
    fail(callers, 'asked', 'invalid_request')
    with callers.engine.begin() as conn:
        assert store.retire_for_run_cancellation(conn, SID, mid + '~carry', stopped_by='session:sesA')
    assert [r.row_id for r in asyncio.run(transcript.load_for_run(SID)).entries] == ['question']


@pytest.mark.parametrize('released', [False, True])
def test_checkpoint_keeps_the_projection_it_was_written_against(callers, released):
    h = callers
    transcript = asked(h)
    mid = letter(h, transcript, 'sesA')
    asyncio.run(transcript.append_response(SID, _assistant('noted'), final=False, turn_id='asked'))
    fail(h, 'asked', 'invalid_request')
    with h.engine.begin() as conn:
        if released:
            # This released writer replayed even an answered steer after invalid_request.
            child = mid + '~carry'
            history = json.loads(store.get_delivery(conn, child)['delivery_history_json'])
            for item in history['events']:
                item.pop('keep_request', None)
                item.pop('context_input', None)
                item.pop('answered_steer', None)
            conn.execute(message_deliveries.update().where(message_deliveries.c.id == child).values(
                delivery_history_json=json.dumps(history)))
        assert carry_projection.fork_mask(conn, SID, 3) == ([mid] if released else [])
        stamp = carry_projection.read_projection(conn, [(SID, None)]).identity
        assert bool(stamp) == released
    checkpoint = asyncio.run(transcript.append_payload(SID, 'compaction', {
        **COMPACTION, 'first_kept_seq': 2, 'summarized_to_seq': 1, 'checkpoint': 'earlier',
        **({'carry_projection': stamp} if stamp else {}),
    }))
    with h.engine.begin() as conn:
        turn = claim(h, conn)
    accept(h, turn)
    view = asyncio.run(SQLiteTranscriptStore(h.engine).load_for_run(SID))
    assert view.carry_projection == stamp
    assert checkpoint.row_id in {r.row_id for r in view.entries}
