"""Codex can report interruption while the Stop RPC is still waiting for its answer."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from core.controller import Controller
from core.native_dispatch_phase import mark_backend_dispatch_attempted
from core.scheduled_tasks import ScheduledTaskService, ScheduledTaskStore, TaskExecutionStore
from core.session_turns import SessionTurnManager
from modules.agents.codex.agent import CodexAgent
from modules.agents.codex.event_handler import CodexEventHandler
from modules.agents.codex.turn_state import CodexTurnRegistry
from storage import message_deliveries as store
from storage.background import SQLiteBackgroundTaskStore
from storage.models import agent_runs
from tests.test_quota_continuation import SID, _im_stop
from tests.test_session_delivery_fsm import _fsm_schema_template, _insert_queued_delivery_with_run, managers  # noqa: F401


@pytest.mark.parametrize('trigger', ['agent_run', 'scheduled'])
@pytest.mark.parametrize('notification_first', [True, False])
async def test_codex_stop_settles_the_waiting_run(managers, tmp_path, trigger, notification_first):
    manager, _, engine, _, _ = managers
    controller = manager.controller
    db = SQLiteBackgroundTaskStore(tmp_path / 'fsm.sqlite')
    requests = TaskExecutionStore(root=tmp_path / 'unused')
    definitions = ScheduledTaskStore(path=tmp_path / 'unused.json')
    requests._sqlite = definitions._sqlite = db
    controller.scheduled_task_service = ScheduledTaskService(controller=controller, store=definitions, request_store=requests)
    _insert_queued_delivery_with_run(engine, delivery_id='work', text='work', run_id='run', trigger=trigger,
                                     now='2026-08-01T00:00:00Z')
    with engine.begin() as conn:
        conn.execute(agent_runs.update().where(agent_runs.c.id == 'run').values(run_type=trigger))
    manager._run = SessionTurnManager._run.__get__(manager)
    controller.register_turn_sink = manager.register_turn_sink
    controller.get_turn_sink = manager.get_turn_sink
    controller.pop_turn_sink = manager.pop_turn_sink
    controller.mark_turn_complete = Controller.mark_turn_complete.__get__(controller)
    agent = object.__new__(CodexAgent)
    agent.controller = controller
    agent._turn_registry = CodexTurnRegistry()
    agent._event_handler = CodexEventHandler(agent)
    agent._session_mgr = SimpleNamespace(get_thread_id=lambda _: 'thread')
    agent._user_stopped_turn_ids = set()
    agent._remove_ack_reaction = AsyncMock()
    started = asyncio.Event()

    async def launch(ctx, text, **kwargs):
        mark_backend_dispatch_attempted(ctx)
        agent._turn_registry.register_turn('native', SimpleNamespace(base_session_id=SID, context=ctx))
        await manager.schedule_native_start(ctx, backend='codex', runtime_key=SID, runtime_turn_id='native')
        started.set()

    async def emit(ctx, kind, text, *, output, **kwargs):
        controller.mark_turn_complete(ctx, settled_by=output.settled_by)

    async def interrupted():
        await agent._event_handler._on_turn_completed({'turn': {'id': 'native', 'status': 'interrupted'}}, request)

    async def rpc(method, params):
        assert method == 'turn/interrupt'
        if notification_first:
            await interrupted()
        return {}

    async def stop(_, stop_request):
        return await agent.handle_stop(stop_request)

    controller.message_handler = SimpleNamespace(handle_scheduled_message=launch, handle_user_message=launch)
    controller.emit_agent_message = emit
    agent.transport_for_session = lambda _: SimpleNamespace(is_alive=True, send_request=rpc)
    _im_stop(manager, stop)
    try:
        assert await manager.drain_delivery_queue(SID)
        runner = manager.in_flight[SID].task
        await asyncio.wait_for(started.wait(), 2)
        request = agent._turn_registry.get_turn('native').request
        tid = request.context.platform_specific['turn_token']
        result = await manager.cancel(SID, person_stop=True, wait_for_interrupt=True)
        assert result['ok'], result
        if not notification_first:
            await interrupted()
        await asyncio.wait_for(runner, 3)
        agent._remove_ack_reaction.assert_awaited_once()
        with engine.connect() as conn:
            row = store.get_turn(conn, tid)
            status = conn.scalar(select(agent_runs.c.status).where(agent_runs.c.id == 'run'))
            assert (row['terminal_outcome'], row['settled_by'], status) == ('canceled', 'stopped', 'canceled')
            assert json.loads(row['terminal_evidence_json'])['ending']['cause'] == 'person_stop'
    finally:
        db.close()
