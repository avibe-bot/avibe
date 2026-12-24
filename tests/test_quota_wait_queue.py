"""HFR-514: quota waits with real Harness admission, dispatch, settlement and recovery."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select, update

from core.handlers.message_handler import MessageHandler
from core.internal_server import _build_session_context, create_app
from core.message_output import terminal_turn_output
from core.scheduled_tasks import ScheduledTaskService, ScheduledTaskStore, TaskExecutionStore
from core.session_turns import DeliveryRequest
from storage import message_deliveries as store, messages_service, quota_continuations as quota, quota_episode
from storage.models import agent_runs
from tests.test_harness_failure_visibility import _watch, _workbench_session
from tests.test_late_harness_inputs import clock  # noqa: F401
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
        self.unread = int(self.sid == "ses_main")

    async def start(self, session, context, text, *, logical_turn_id, **kwargs):
        self.before_start = self.chat()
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
        if kind in ("scheduled", "manual"):
            task = self.service.store.add_task(name=prompt, session_key="", session_id=self.sid, prompt=prompt,
                                               schedule_type="cron", cron="0 5 * * *", timezone_name="UTC", metadata=meta)
            run = self.runs.enqueue_task_run(task.id, task=task, source_kind="scheduler" if kind == "scheduled" else "cli")
            with self.engine.begin() as conn:
                conn.execute(update(agent_runs).where(agent_runs.c.id == run.id).values(created_at="2026-11-29T11:30:05Z"))
        elif kind == "watch":
            _watch(self.runs.sqlite_backend, "w1", session_id=self.sid, name="Build watch", metadata=meta)
            run = self.runs.enqueue_hook_send(session_id=self.sid, session_key="", session_policy="existing",
                                              run_type="watch", definition_id="w1", source_kind="watch", prompt=prompt,
                                              metadata={**meta, "watch_hook_outcome": "event"})
        else:
            run = self.runs.enqueue_agent_run(message=prompt, session_id=self.sid, session_policy="existing",
                                              agent_backend="vibey", source_kind="agent", source_actor=CALLER,
                                              delivery_intent="queue" if kind == "queued" else "steer",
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
            assert messages_service.session_unread_summary(conn, self.sid)["unread_count"] == self.unread

    async def recover(self):
        observed, _ = self.gate.scan_runtime_delivery_recovery(limit=50, occupied=frozenset())
        head, = [item for item in observed if item.session_id == self.sid]
        if head.outage_route:
            await self.gate.recover_outage_head(head)
        else:
            await self.gate.recover_runtime_delivery_observation(head)

    async def reply(self, kind, reply):
        context = await asyncio.wait_for(self.started.get(), 3)
        tid, trigger, body = self.turns[-1]
        assert trigger == kind
        self.gate.controller.model_hub_turn_gateway = None
        await self.gate.controller.emit_agent_message(context, "result", reply, output=terminal_turn_output())
        for _ in range(200):
            with self.engine.connect() as conn:
                if store.get_turn(conn, tid)["state"] == "terminal":
                    return body
            await asyncio.sleep(0.01)
        pytest.fail("result did not settle")

    def chat(self):
        with self.engine.connect() as conn:
            rows = messages_service.list_session_messages(conn, session_id=self.sid, types=messages_service.TRANSCRIPT_TYPES)["messages"]
            return [(row["type"], row["text"]) for row in rows]

    def queued(self, *ids):
        with self.engine.connect() as conn:
            rows = store.list_queued(conn, self.sid)
            assert [r["id"] for r in rows] == [self.runs.get_run(rid)["delivery_id"] for rid in ids]
            assert not store.claimable_fifo_head(conn, self.sid)
        for rid in ids:
            run = self.runs.get_run(rid)
            assert run["status"] == "running" and not run.get("wait_state")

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


@pytest_asyncio.fixture
async def blocked(queue, monkeypatch):
    # The two Tasks arrive in the same second after the first cut. No sleep
    # or reliance on crossing a clock boundary to reproduce the queue order.
    monkeypatch.setattr(store, "utc_now_iso", lambda: "2026-11-29T11:29:00Z")
    await queue.person()
    monkeypatch.setattr(store, "utc_now_iso", lambda: "2026-11-29T11:30:00Z")
    monkeypatch.setattr(store, "quota_trial_deferred", lambda *args: False)
    return queue


@pytest.mark.asyncio
async def test_trials_do_not_consume_tasks_queued_behind_a_wait(blocked, clock):
    q = blocked
    daily = await q.fire("scheduled", "Daily report")
    manual = await q.fire("manual", "Manual check")
    q.waiting(q.turns[0][0])
    q.queued(daily, manual)
    for _ in range(3):
        await q.recover()
        await q.cut("quota_continuation")
        q.queued(daily, manual)
    assert [kind for _, kind, _ in q.turns] == ["person"] + ["quota_continuation"] * 3
    assert q.chat() == [("user", "Write the plan"), ("notify", WAIT)]
    await q.recover()
    await q.reply("quota_continuation", "Plan ready")
    scheduled = await q.reply("scheduled", "Report ready")
    by_hand = await q.reply("scheduled", "Check ready")
    assert scheduled.endswith("Daily report") and by_hand.endswith("Manual check")
    hint = "[Scheduled for 2026-11-29T11:30:00+00:00; delivered 40 minutes late: check that it still applies before acting.]"
    assert scheduled.count(hint) == 1 and "delivered " not in by_hand
    assert len(q.turns) == len({tid for tid, _, _ in q.turns}) == 7
    assert [text for kind, text in q.chat() if kind == "result"] == ["Plan ready", "Report ready", "Check ready"]
    for rid, answer in ((daily, "Report ready"), (manual, "Check ready")):
        run = q.runs.get_run(rid)
        assert (run["status"], run["result_text"]) == ("succeeded", answer)
    q.queued()


@pytest.mark.asyncio
async def test_queued_dispatch_is_not_itself_cut_or_reported_to_its_caller(blocked):
    q = blocked
    rid = await q.fire("queued", "Review")
    await q.recover()
    await q.cut("quota_continuation")
    q.queued(rid)
    assert q.told() == []
    await q.recover()
    await q.reply("quota_continuation", "Plan ready")
    await q.reply("agent_run", "Review ready")
    assert q.runs.get_run(rid)["result_text"] == "Review ready"
    assert f"quota-waiting:{rid}" not in q.told()


@pytest.mark.asyncio
async def test_stop_releases_only_untried_work_and_does_not_rearm_the_alert(blocked):
    q = blocked
    rid = await q.fire("scheduled", "Daily report")
    await q.recover()
    await q.cut("quota_continuation")
    q.queued(rid)
    with q.engine.begin() as conn:
        old = quota.pending(conn, q.sid)["id"]
        messages_service.mark_session_read(conn, q.sid)
    q.unread = 0
    assert (await q.gate.cancel(q.sid, person_stop=True))["ok"]
    # The drain may already be running by the time cancel returns. Observe
    # both sides of the Task's native start, not the race with the caller.
    with q.engine.connect() as conn:
        assert not quota.pending(conn, q.sid)
        assert store.get_delivery(conn, old)["state"] == "retired"
    await q.gate.drain_delivery_queue(q.sid)
    await q.cut("scheduled")
    assert q.before_start == [("user", "Write the plan"), ("notify", "quota failure")]
    assert q.chat() == [("user", "Write the plan"), ("notify", WAIT), ("harness", "Daily report")]
    with q.engine.connect() as conn:
        new = quota.pending(conn, q.sid)
        assert new["id"] != old and quota.cuts(new)[0]["episode_turn_id"] == q.turns[-1][0]
    assert q.runs.get_run(rid)["wait_state"] == "waiting_for_quota"
    await q.recover()
    await q.reply("quota_continuation", "Report ready")
    assert q.runs.get_run(rid)["result_text"] == "Report ready"
    assert [kind for _, kind, _ in q.turns] == ["person", "quota_continuation", "scheduled", "quota_continuation"]
    with q.engine.connect() as conn:
        assert not quota.pending(conn, q.sid)
        assert store.get_delivery(conn, old)["state"] == "retired"
