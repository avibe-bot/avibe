"""Retry of an unwritten FIFO head must release, not duplicate, its followers."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import update

from core.backend_failure_retry import RetryUnavailable, admission_denial, workspace_notice_retry_available
from core.run_settlement import SETTLED_BY_NO_TERMINAL_RESULT
from core.session_turns import DeliveryRequest
from storage import message_deliveries as store, quota_continuations
from storage.agent_session_rows import reserve_write_lock
from storage.models import message_deliveries
from tests.backend_failure_retry_helpers import reserve_failure_retry, seed_failed_notice
from tests.test_quota_continuation import _claim, _evidence, _observe
from tests.test_quota_retry_completion import _accept
from tests.test_session_delivery_fsm import _context, _fsm_schema_template, managers  # noqa: F401
from tests.test_turn_input_handoff import _complete_started, _notice

SID = 'ses_fsm'


async def _submit(manager, text, *, kind='original'):
    request = DeliveryRequest(session_id=SID, priority='p3', content=text, message_kind=kind)
    return await manager.deliver(request, context=_context())


async def _hold(managers, followers, *, kind='original'):
    manager, _, engine, _, starts = managers
    head = await _submit(manager, 'first', kind=kind)
    manager._settle_durable_prewrite_failure(
        head.turn_id, outcome=SETTLED_BY_NO_TERMINAL_RESULT,
        failure_evidence={'reason': 'codex_resume_unavailable', 'requires_explicit_retry': True},
    )
    with engine.begin() as conn:
        assert store.requires_explicit_start_retry(store.get_delivery(conn, head.delivery_id))
        notice = _notice(conn, head.turn_id)
    ids = [head.delivery_id]
    starts.clear()
    for text in followers:
        item = await _submit(manager, text)
        assert item.state == 'queued'
        ids.append(item.delivery_id)
    assert not starts
    return notice, ids


def _press(engine, notice):
    with engine.begin() as conn:
        reserve_write_lock(conn)
        return reserve_failure_retry(conn, notice)


@pytest.mark.asyncio
@pytest.mark.parametrize('followers,mode', [(['second'], 'direct'), (['second', 'third'], 'direct'),
                                            (['second', 'third'], 'restart'), (['second'], 'concurrent')])
async def test_held_retry_reuses_the_head_and_drains_once(managers, followers, mode):
    """MESSAGE-DELIVERY-027/031: validate both the press and the eventual native claim."""
    manager, other, engine, engine_b, starts = managers
    notice, ids = await _hold(managers, followers)
    if mode == 'restart':
        manager = other
        await manager.recover_durable_delivery_state(SID)
        assert not starts
    if mode == 'concurrent':
        with ThreadPoolExecutor(max_workers=2) as pool:
            retries = list(pool.map(lambda db: _press(db, notice), [engine, engine_b]))
    else:
        retries = [_press(engine, notice)]
    assert all(row['id'] == ids[0] for row in retries)
    with engine.connect() as conn:
        assert admission_denial(conn, retries[0]) is None
        assert workspace_notice_retry_available(conn, notice, SID, notice['metadata']['turn_id'])
    await asyncio.gather(*(gate.deliver(gate._request_from_delivery(row), context=_context())
                           for gate, row in zip((manager, other), retries)))
    assert len(starts) == 1
    tid, text = starts[0]
    assert text.splitlines() == ['first', *followers]
    with engine.begin() as conn:
        assert [row['id'] for row in store.deliveries_for_turn(conn, tid)] == ids
        _accept(conn, tid)
        _complete_started(conn, tid)
        assert all(store.get_delivery(conn, did)['state'] == 'accepted' for did in ids)
        assert not store.list_queued(conn, SID)
    assert not await manager.drain_delivery_queue(SID)
    assert len(starts) == 1


@pytest.mark.asyncio
async def test_stopped_input_does_not_block_a_later_failure_retry(managers):
    """MESSAGE-DELIVERY-022/027: a stopped message is not ahead of a failed start."""
    manager, _, engine, _, starts = managers
    stopped = await _submit(manager, 'stopped')
    manager._active_identity = lambda *_: None
    assert (await manager.cancel(SID, person_stop=True))['ok']
    notice, ids = await _hold(managers, [])
    retry = _press(engine, notice)
    await manager.deliver(manager._request_from_delivery(retry), context=_context())
    assert [text for _, text in starts] == ['first']
    with engine.connect() as conn:
        assert store.get_delivery(conn, ids[0])['turn_id'] == starts[0][0]
        assert [item['id'] for item in store.list_queued(conn, SID)] == [stopped.delivery_id]


@pytest.mark.asyncio
async def test_retry_of_a_held_quick_reply_runs_before_the_next_ordinary_turn(managers):
    manager, _, engine, _, starts = managers
    notice, ids = await _hold(managers, ['second', 'third'], kind='quick_reply')
    retry = _press(engine, notice)
    manager.begin_backend_drain('codex')
    result = await manager.deliver(manager._request_from_delivery(retry), context=_context())
    assert result.state == 'queued' and not starts
    await manager.end_backend_drain('codex')
    assert [text for _, text in starts] == ['first']
    tid = starts[0][0]
    with engine.begin() as conn:
        _accept(conn, tid)
    terminal = manager._terminalize_durable_turn(tid, 'completed', settled_by='result', evidence_kind='terminal_result')
    await manager._start_persisted_turn(terminal['successor_turn_id'])
    assert [text for _, text in starts] == ['first', 'second\nthird']
    with engine.begin() as conn:
        _accept(conn, starts[-1][0])
        _complete_started(conn, starts[-1][0])
        assert [store.get_delivery(conn, did)['turn_id'] for did in ids] == [tid, starts[-1][0], starts[-1][0]]
        assert not store.list_queued(conn, SID)


@pytest.mark.parametrize('between', [False, True])
def test_retry_checks_the_whole_batch_again_at_admission(managers, between):
    """MESSAGE-DELIVERY-028: a later submission is safe, one between retained siblings is not."""
    _, _, engine, _, _ = managers
    with engine.begin() as conn:
        notice, _, originals = seed_failed_notice(conn, session_id=SID, not_written=True, texts=['a', 'b'])
        retry = reserve_failure_retry(conn, notice)
        when = '2026-01-01T00:00:0{}+00:00'
        for row, at in zip(originals, [1, 3]):
            conn.execute(update(message_deliveries).where(message_deliveries.c.id == row['id'])
                         .values(submitted_at=when.format(at)))
        store.enqueue_queued(conn, scope_id=None, session_id=SID, text='another', now=when.format(2 if between else 4))
        assert admission_denial(conn, retry) == ('retry_pending_input' if between else None)


@pytest.mark.asyncio
async def test_send_now_claim_wins_over_a_late_press(managers):
    manager, _, engine, _, starts = managers
    notice, ids = await _hold(managers, ['second'])
    assert (await manager.send_now(SID, expected_delivery_id=ids[0]))['status'] == 'claimed'
    with pytest.raises(RetryUnavailable, match='retry_original_unavailable'):
        _press(engine, notice)
    assert len(starts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('removed', [0, 1])
async def test_removing_one_retained_input_before_drain_preserves_the_other(managers, removed):
    manager, _, engine, _, starts = managers
    with engine.begin() as conn:
        notice, _, inputs = seed_failed_notice(conn, session_id=SID, not_written=True, texts=['one', 'two'])
    manager.begin_backend_drain('codex')
    retry = _press(engine, notice)
    result = await manager.deliver(manager._request_from_delivery(retry), context=_context())
    assert result.state == 'queued' and not starts
    with engine.begin() as conn:
        assert store.retire_queued(conn, SID, inputs[removed]['id'])
    await manager.end_backend_drain('codex')
    kept = inputs[1 - removed]
    assert [text for _, text in starts] == [kept['dispatch_text']]
    with engine.begin() as conn:
        tid = starts[0][0]
        _accept(conn, tid)
        _complete_started(conn, tid)
        assert store.get_delivery(conn, kept['id'])['state'] == 'accepted'
        assert store.get_delivery(conn, inputs[removed]['id'])['state'] == 'retired'


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['completed', 'not_written', 'quota_cut'])
async def test_held_retry_leaves_the_parked_quota_wait_to_its_owner(managers, outcome):
    manager, _, engine, _, starts = managers
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=SID, evidence=_evidence())
        wait = quota_continuations.pending(conn, SID)
        assert wait and store.waiting_for_external_input(wait)
    notice, ids = await _hold(managers, [])
    retry = _press(engine, notice)
    await manager.deliver(manager._request_from_delivery(retry), context=_context())
    assert [text for _, text in starts] == ['first']
    tid = starts[0][0]
    with engine.connect() as conn:
        assert quota_continuations.pending(conn, SID) == wait
    if outcome == 'completed':
        with engine.begin() as conn:
            _accept(conn, tid)
            _complete_started(conn, tid)
            assert store.get_delivery(conn, ids[0])['state'] == 'accepted'
        # A later completed Turn supersedes the old wait only at trial selection.
        assert _claim(manager, _observe(manager)) is None
        with engine.connect() as conn:
            retired = store.get_delivery(conn, wait['id'])
            assert retired['state'] == 'retired' and 'quota_ending_superseded' in retired['delivery_history_json']
        assert len(starts) == 1
        return

    if outcome == 'not_written':
        manager._settle_durable_prewrite_failure(
            tid, outcome=SETTLED_BY_NO_TERMINAL_RESULT,
            failure_evidence={'reason': 'codex_resume_unavailable', 'requires_explicit_retry': True},
        )
    else:
        with engine.begin() as conn:
            _accept(conn, tid)
            store.terminalize_turn(conn, tid, outcome='failed', settled_by='result',
                                   evidence_kind='terminal_result', evidence=_evidence())
            assert quota_continuations.cuts(quota_continuations.pending(conn, SID))[-1]['cut_turn_id'] == tid

    # A second no-write or another quota cut leaves the original wait in charge.
    trial = _claim(manager, _observe(manager))
    assert trial and trial != tid
    manager._outage_binding_matches = AsyncMock(return_value=True)
    manager.controller.model_hub_service = Mock(route_eligible_for_held_trial=AsyncMock(return_value=True))
    capture = manager._run

    async def accept_trial(*args, **kwargs):
        await capture(*args, **kwargs)
        # A guarded start needs its receipt before the adapter returns.
        with engine.begin() as conn:
            _accept(conn, kwargs['logical_turn_id'])

    manager._run = accept_trial
    await manager._start_persisted_turn(trial, read_owner_off_loop=True)
    assert [turn for turn, _ in starts] == [tid, trial]
    with engine.begin() as conn:
        _complete_started(conn, trial)
        assert store.get_delivery(conn, wait['id'])['turn_id'] == trial
        assert quota_continuations.pending(conn, SID) is None
    assert not await manager.drain_delivery_queue(SID)
    assert len(starts) == 2


@pytest.mark.parametrize('other', ['earlier', 'higher_priority', 'reserved', 'pending_steer', 'steering',
                                   'reconciling_steer', 'claimed', 'live', 'accepted_failure'])
def test_retry_does_not_bypass_other_owners(managers, other):
    _, _, engine, _, _ = managers
    with engine.begin() as conn:
        if other == 'earlier':
            store.enqueue_queued(conn, scope_id=None, session_id=SID, text='before')
        notice, turn, _ = seed_failed_notice(conn, session_id=SID, not_written=other != 'accepted_failure')
        row = store.enqueue_queued(conn, scope_id=None, session_id=SID, text='after')
        if other in ('claimed', 'live'):
            store.claim_start_batch(conn, turn_id='live', session_id=SID, backend='codex', deliveries=[row],
                                    dispatch_text='after')
            if other == 'live':
                _accept(conn, 'live')
        elif other in ('reserved', 'higher_priority'):
            change = {'state': 'reserved'} if other == 'reserved' else {'priority': 'p1'}
            conn.execute(update(message_deliveries).where(message_deliveries.c.id == row['id']).values(**change))
        elif 'steer' in other:
            conn.execute(update(message_deliveries).where(message_deliveries.c.id == row['id']).values(
                state=other, current_attempt_id='attempt', current_attempt_kind='steer', current_target_turn_id=turn['id'],
                current_expected_native_turn_id=None if other == 'pending_steer' else 'native',
                current_receipt_outcome='unknown' if other == 'reconciling_steer' else None,
            ))
        with pytest.raises(RetryUnavailable, match='retry_pending_input|retry_stale|retry_busy'):
            reserve_failure_retry(conn, notice)
