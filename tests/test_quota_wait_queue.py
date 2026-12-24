"""Quota waits with real Harness admission, dispatch, settlement and recovery."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from core.handlers.message_handler import MessageHandler
from core.internal_server import _build_session_context, create_app
from core.scheduled_tasks import ScheduledTaskService, ScheduledTaskStore, TaskExecutionStore
from core.session_turns import DeliveryRequest
from storage import message_deliveries as store, messages_service, quota_continuations as quota, quota_episode
from storage.models import agent_runs
from tests.test_harness_failure_visibility import _watch, _workbench_session
from tests.test_quota_episode import _fail, _manager, episode  # noqa: F401

CALLER = "ses_caller"
WAIT = "Fixture1 quota used up. This Session continues by itself when it is back."


class _Queue:
    def __init__(self, engine, asks, sid):
        self.engine, self.asks, self.sid = engine, asks, sid
        self.gate = _manager(engine)
        controller = self.gate.controller
        controller._session_id_from_context = lambda ctx: ctx.platform_specific["agent_session_id"]
        controller.command_handler = SimpleNamespace(handle_stop=AsyncMock(return_value=True))
        controller.platform_settings_managers = {"avibe": object()}
        controller.im_clients = controller.platform_clients = {"avibe": controller.im_client}
        controller.model_hub_service = SimpleNamespace(
            route_eligible_for_held_trial=AsyncMock(return_value=True), held_trial_matches_route=AsyncMock(return_value=True),
            held_notice_route=AsyncMock(return_value=None),
            _managed_recovery_route=AsyncMock(return_value=SimpleNamespace(backend="vibey", requested_model="fixture-model")),
        )
        create_app(controller)
        self.runs = TaskExecutionStore()
        self.service = ScheduledTaskService(controller, store=ScheduledTaskStore(), request_store=self.runs)
        controller.scheduled_task_service = self.service
        self.gate._run = self.start
        self.started = asyncio.Queue()
        self.turns = []

    async def start(self, session, context, text, *, logical_turn_id, **kwargs):
        token = "rt-" + logical_turn_id
        spec = context.platform_specific
        spec.update(agent_backend="vibey", agent_runtime_turn_token=token)
        await self.gate.schedule_native_start(context, backend="vibey", runtime_key="base", runtime_turn_id=token)
        kind = spec.get("task_trigger_kind") or "person"
        if kind != "person":
            meta = await MessageHandler.prepare_input_metadata(None, context, human=False)
            text = meta.render(text, SimpleNamespace(include_time_info=True, include_user_info=True, language="en"))
        self.turns.append((logical_turn_id, kind, text))
        self.started.put_nowait(context)

    async def person(self):
        request = DeliveryRequest(session_id=self.sid, priority="p3", content="Write the plan")
        await self.gate.deliver(request, context=_build_session_context(self.sid))
        await self.cut("person")

    async def fire(self, kind, prompt):
        meta = {"created_by": {"caller": {"session_id": CALLER}}}
        if kind == "watch":
            _watch(self.runs.sqlite_backend, "w1", session_id=self.sid, name="Build watch", metadata=meta)
            run = self.runs.enqueue_hook_send(session_id=self.sid, session_key="", session_policy="existing",
                                              run_type="watch", definition_id="w1", source_kind="watch", prompt=prompt,
                                              metadata={**meta, "watch_hook_outcome": "event"})
        else:
            run = self.runs.enqueue_agent_run(message=prompt, session_id=self.sid, session_policy="existing",
                                              agent_backend="vibey", source_kind="agent", source_actor=CALLER,
                                              callback_session_id=CALLER, callback_active=True, metadata={"callback_mode": "failure"})
        claimed = self.runs.claim(run.id)
        assert claimed
        await self.service._execute_claimed_request(claimed)
        return run.id

    async def cut(self, kind):
        context = await asyncio.wait_for(self.started.get(), 3)
        assert self.turns[-1][1] == kind
        await _fail(self.gate, context, 1)
        self.waiting(context.platform_specific["turn_token"])

    def waiting(self, tid):
        with self.engine.connect() as conn:
            owner = quota.pending(conn, self.sid)
            rows = messages_service.list_session_messages(conn, session_id=self.sid, types=messages_service.TRANSCRIPT_TYPES)["messages"]
            notice, = [row for row in rows if row["type"] == "notify"]
            assert notice["text"] == WAIT
            action = notice["content"]["quota_continuation"]
            assert (action["id"], action["cut_turn_id"]) == (owner["id"], tid)
            assert [p["message_id"] for p in self.asks] == [notice["id"]]
            assert store.get_turn(conn, tid)["terminal_at"] == quota_episode._read(conn, self.sid)["cut"]
            assert messages_service.get_inbox_session(conn, self.sid)["preview_text"] == WAIT
            assert messages_service.session_unread_summary(conn, self.sid)["unread_count"] == int(self.sid == "ses_main")

    def told(self):
        with self.engine.connect() as conn:
            return list(conn.scalars(select(agent_runs.c.source_actor).where(agent_runs.c.session_id == CALLER)))


@pytest.fixture(params=["ses_project", "ses_main"])
def queue(episode, request):
    _workbench_session(CALLER, project="proj_caller")
    return _Queue(*episode, request.param)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["watch", "agent_run"])
async def test_cut_during_wait_reuses_the_one_actionable_notice(queue, kind):
    await queue.person()
    rid = await queue.fire(kind, "Check the build")
    await queue.cut(kind)
    assert queue.runs.get_run(rid)["wait_state"] == "waiting_for_quota"
    assert queue.told() == ([f"quota-waiting:{rid}"] if kind == "agent_run" else [])
