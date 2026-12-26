"""HFR-012: a canceled OpenCode poll and its Stop reporter share one Turn sink."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from core.backend_failure import emit_backend_failure
from core.controller import Controller
from core.message_dispatcher import ConsolidatedMessageDispatcher
from core.native_dispatch_phase import mark_backend_dispatch_attempted
from core.scheduled_tasks import ScheduledTaskService, ScheduledTaskStore, TaskExecutionStore
from core.services.agent_steering import SteerOutcome, result as steer_result
from core.session_turns import DeliveryRequest, SessionTurnManager
from modules.agents.base import AgentRequest
from storage import message_deliveries as store, person_stop
from storage.background import SQLiteBackgroundTaskStore
from storage.models import agent_runs, agent_sessions
from tests.test_opencode_stop_receipt import _agent
from tests.test_person_stop import _fact
from tests.test_person_stop_row import _rows
from tests.test_quota_continuation import SID, _im_stop
from tests.test_session_delivery_fsm import (  # noqa: F401
    _context, _fsm_schema_template, _insert_queued_delivery_with_run, managers,
)
from tests.test_turn_input_handoff import _run, _run_delivery


@pytest.mark.parametrize('trigger,first', [
    ('agent_run', 'poll'), ('scheduled', 'poll'), ('agent_run', 'stop'), ('scheduled', 'stop'),
    ('agent_run', 'agent'), ('agent_run', 'shutdown'), ('agent_run', 'unrequested'), ('agent_run', 'error'),
])
async def test_opencode_stop_settles_the_waiting_run(managers, tmp_path, monkeypatch, trigger, first):
    manager, _, engine, _, starts = managers
    manager._probe_stop_writer = AsyncMock(return_value=None)
    manager._active_identity = lambda _backend, _sid, logical: (logical, 'native')
    controller = manager.controller

    def task_store():
        return SQLiteBackgroundTaskStore(tmp_path / 'fsm.sqlite')

    monkeypatch.setattr('core.message_dispatcher.SQLiteBackgroundTaskStore', task_store)
    db = task_store()
    requests = TaskExecutionStore(root=tmp_path / 'unused')
    definitions = ScheduledTaskStore(path=tmp_path / 'unused.json')
    requests._sqlite = definitions._sqlite = db
    controller.scheduled_task_service = ScheduledTaskService(controller=controller, store=definitions, request_store=requests)
    _insert_queued_delivery_with_run(engine, delivery_id='work', text='work', run_id='run', trigger=trigger,
                                     now='2026-08-01T00:00:00Z')
    with engine.begin() as conn:
        conn.execute(agent_runs.update().where(agent_runs.c.id == 'run').values(run_type=trigger))
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == SID).values(agent_backend='opencode'))
    original_run = manager._run
    manager._run = SessionTurnManager._run.__get__(manager)
    controller.resolve_agent_for_context = lambda _: 'opencode'
    controller.register_turn_sink = manager.register_turn_sink
    controller.get_turn_sink = manager.get_turn_sink
    controller.pop_turn_sink = manager.pop_turn_sink
    controller.mark_turn_complete = Controller.mark_turn_complete.__get__(controller)
    dispatcher = ConsolidatedMessageDispatcher(controller)
    started, reported = asyncio.Event(), asyncio.Event()
    order = []
    agent = _agent()
    agent.controller = controller
    agent.sessions.get_active_poll = lambda _: None
    agent._session_manager.get_request_session = lambda _: ('native', '/work', 'route')
    agent._session_manager.pop_request_session = lambda _: order.append('poll')
    failed = asyncio.Event()

    async def abort(*_):
        if first == 'error':
            # A real terminal error wins while the abort RPC is unresolved.
            failed.set()
            await agent._active_requests[SID]
        return True

    agent._session_generations[SID] = SimpleNamespace(abort_session=abort)

    class Lock(asyncio.Lock):
        async def __aenter__(self):
            # Let Stop report first by pausing only the request's final lock acquisition.
            if first == 'stop' and started.is_set() and asyncio.current_task() is owner:
                await asyncio.wait_for(reported.wait(), 3)
            return await super().__aenter__()

    lock = Lock()
    agent._session_manager.get_session_lock = lambda _: lock

    async def poll(request):
        await manager.schedule_native_start(request.context, backend='opencode', runtime_key=SID, runtime_turn_id='native')
        started.set()
        try:
            await failed.wait()
        except asyncio.CancelledError:
            agent.consume_user_stop_intent(SID)  # The poll's reaction consumes this before release.
            raise
        await emit_backend_failure(controller, request.context, 'opencode', 'Provider unavailable', request=request)

    async def launch(ctx, text, **kwargs):
        nonlocal owner
        owner = asyncio.current_task()
        mark_backend_dispatch_attempted(ctx)
        await agent.handle_message(AgentRequest(ctx, text, text, '/work', SID, SID, SID))

    async def emit(ctx, kind, text, *, output, **kwargs):
        if kind == 'result':
            order.append('error' if kwargs.get('is_error') else 'stop')
            if kwargs.get('is_error'):
                manager.on_terminal_result(ctx, is_error=True, settled_by='terminal_result')
            await dispatcher._record_agent_run_terminal_result(
                ctx, text, None, is_error=bool(kwargs.get('is_error')), output_semantics=output,
            )
            controller.mark_turn_complete(ctx, settled_by=output.settled_by or 'terminal_result')
            if kwargs.get('is_error'):
                manager.on_terminal_delivery_complete(ctx)
            reported.set()

    owner = None
    agent._process_message = poll
    controller.message_handler = SimpleNamespace(handle_scheduled_message=launch, handle_user_message=launch)
    controller.emit_agent_message = emit
    _im_stop(manager, lambda _, request: agent.handle_stop(request))
    try:
        assert await manager.drain_delivery_queue(SID)
        turn = manager.in_flight[SID]
        await asyncio.wait_for(started.wait(), 3)
        manager._run = original_run  # Capture the next launch, not another blocking poll.
        if first in {'poll', 'stop'}:
            manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
            joined = await manager.deliver(DeliveryRequest(
                SID, 'p1', 'joined report', source='harness', author='harness', message_type='harness',
            ), context=_context())
            assert joined.state == 'accepted'
            _run(engine, 'joined', joined.delivery_id)

        if first == 'shutdown':
            agent._settling_request_tasks = set()
            await agent._cancel_active_requests()
        elif first == 'unrequested':
            agent._active_requests[SID].cancel()
        else:
            options = {'agent_run_id': 'run'} if first == 'agent' else {'person_stop': True}
            result = await manager.cancel(SID, wait_for_interrupt=True, **options)
            if first != 'error':
                assert result['ok']
        await asyncio.wait_for(turn.task, 3)
        with engine.connect() as conn:
            row = store.get_turn(conn, turn.logical_turn_id)
            status = conn.scalar(select(agent_runs.c.status).where(agent_runs.c.id == 'run'))
            if first in {'shutdown', 'unrequested', 'error'}:
                assert not _rows(conn) and status == 'failed'
                if first == 'error':
                    assert order == ['error', 'poll']
                    assert (row['terminal_outcome'], row['settled_by']) == ('failed', 'terminal_result')
                else:
                    assert order == ['poll'] and row['settled_by'] == 'no_terminal_result'
                return
            assert order == (['stop', 'poll'] if first == 'stop' else ['poll', 'stop'])
            assert (row['terminal_outcome'], row['settled_by'], status) == ('canceled', 'stopped', 'canceled')
            assert len(_rows(conn)) == int(first != 'agent')
            if first != 'agent':
                assert _run_delivery(conn, 'joined') == joined.delivery_id + '~carry'
        if first == 'agent':
            await manager.deliver(DeliveryRequest(SID, 'p3', 'next'), context=_context())
        assert [text for _, text in starts] == ['next' if first == 'agent' else 'joined report']
        assert person_stop.native_context(engine, SID, starts[0][0], 'opencode') == (
            None if first == 'agent' else _fact(row)
        )
    finally:
        db.close()
