"""HFR-514: quota waits with real Harness admission, dispatch, settlement and recovery."""

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import re

import pytest
import pytest_asyncio
from sqlalchemy import select, update

from core import message_mirror, web_push_notifications as push
from core.handlers.message_handler import MessageHandler
from core.internal_server import _build_session_context, create_app
from core.message_output import terminal_turn_output
from core.scheduled_tasks import ScheduledTaskService, ScheduledTaskStore, TaskExecutionStore
from core.session_turns import DeliveryRequest
from storage import message_deliveries as store, messages_service, quota_continuations as quota, quota_episode, turn_speech
from storage.models import agent_runs
from tests.test_harness_failure_visibility import _watch, _workbench_session
from tests.test_late_harness_inputs import clock  # noqa: F401
from tests.test_quota_episode import _fail, _manager, episode  # noqa: F401
from vibe.authorization import instance_owner_context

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
        self.app = create_app(controller)
        self.wait_text = WAIT
        self.notices = 1
        self.debt = False
        self.runs = TaskExecutionStore()
        self.service = ScheduledTaskService(controller, store=ScheduledTaskStore(), request_store=self.runs)
        controller.scheduled_task_service = self.service
        self.gate._run = self.start
        self.started = asyncio.Queue()
        self.turns = []
        self.unread = int(self.sid == "ses_main")

    async def start(self, session, context, text, *, logical_turn_id, **kwargs):
        self.before_start = self.chat()
        with self.engine.connect() as conn:
            inbox = messages_service.get_inbox_session(conn, self.sid)
            self.before_preview = (inbox or {}).get("preview_text")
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
        elif kind in {"callback", "hook", "cli"}:
            run = self.runs.enqueue_agent_run(message=prompt, session_id=self.sid, session_policy="existing",
                                              agent_backend="vibey", source_kind=kind,
                                              source_actor=f"child-{len(self.turns)}:terminal:succeeded" if kind == "callback" else None)
        else:
            run = self.runs.enqueue_agent_run(message=prompt, session_id=self.sid, session_policy="existing",
                                              agent_backend="vibey", source_kind="agent", source_actor=CALLER,
                                              delivery_intent="queue" if kind == "queued" else "steer",
                                              callback_session_id=CALLER, metadata={"callback_mode": "failure"})
        claimed = self.runs.claim(run.id)
        assert claimed
        await self.service._execute_claimed_request(claimed)
        return run.id

    async def cut(self, kind, *, output=None):
        context = await asyncio.wait_for(self.started.get(), 3)
        assert self.turns[-1][1] == kind
        if output:
            message_mirror.persist_agent_message(context, "output", output, metadata={"turn_id": self.turns[-1][0]})
        await _fail(self.gate, context, 1)
        self.waiting(context.platform_specific["turn_token"])

    def waiting(self, tid):
        with self.engine.connect() as conn:
            owner = quota.pending(conn, self.sid)
            rows = messages_service.list_session_messages(conn, session_id=self.sid, types=messages_service.TRANSCRIPT_TYPES)["messages"]
            notices = [row for row in rows if row["type"] == "notify"]
            assert len(notices) == self.notices, [(row["type"], row["text"]) for row in rows]
            notice, = [row for row in notices if row["content"].get("quota_continuation")]
            assert notice == notices[-1] and notice["text"] == self.wait_text
            action = notice["content"]["quota_continuation"]
            assert (action["id"], action["cut_turn_id"]) == (owner["id"], tid)
            assert [p["message_id"] for p in self.asks] == ([] if self.debt else [notices[0]["id"]])
            assert store.get_turn(conn, tid)["terminal_at"] == quota_episode._read(conn, self.sid)["cut"]
            assert messages_service.get_inbox_session(conn, self.sid)["preview_text"] == self.wait_text
            assert messages_service.session_unread_summary(conn, self.sid)["unread_count"] == self.unread
            return action["id"]

    async def recover(self):
        observed, _ = self.gate.scan_runtime_delivery_recovery(limit=50, occupied=frozenset())
        head, = [item for item in observed if item.session_id == self.sid]
        if head.outage_route:
            await self.gate.recover_outage_head(head)
        else:
            await self.gate.recover_runtime_delivery_observation(head)

    async def reply(self, kind, reply):
        from core import speech
        from core.agent_core.tools.base import CallInstance
        from storage import rooms
        from storage.background import run_update_event_transaction

        context = await asyncio.wait_for(self.started.get(), 3)
        tid, trigger, body = self.turns[-1]
        assert trigger == kind
        with self.engine.connect() as conn:
            marked = turn_speech.marked(conn, tid)
        if marked:
            with run_update_event_transaction(self.engine) as conn:
                spoken = speech.speak(
                    conn,
                    CallInstance(session_id=self.sid, response_id=tid, response_seq=None, tool_call_id=f"call:{tid}"),
                    rooms.address_of(self.sid),
                    None,
                    reply,
                    f"reply:{tid}",
                )
            assert spoken.message_id
        self.gate.controller.model_hub_turn_gateway = None
        await self.gate.controller.emit_agent_message(context, "result", "" if marked else reply, output=terminal_turn_output())
        for _ in range(200):
            with self.engine.connect() as conn:
                if store.get_turn(conn, tid)["state"] == "terminal":
                    return body
            await asyncio.sleep(0.01)
        pytest.fail("result did not settle")

    def chat(self):
        with self.engine.connect() as conn:
            rows = messages_service.list_session_messages(
                conn, session_id=self.sid, types=messages_service.TRANSCRIPT_TYPES,
                authorization_context=instance_owner_context(),
            )["messages"]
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


@pytest.mark.asyncio
async def test_ten_callbacks_in_one_bot_outage_share_one_line_and_each_get_one_answer(episode, monkeypatch):
    q = _Queue(*episode, "ses_main")
    monkeypatch.setattr(store, "quota_trial_deferred", lambda *args: False)
    await q.person()
    ids = []
    for n in range(10):
        ids.append(await q.fire("callback", f"Child {n} finished"))
        await q.cut("agent_run")
    assert len(set(ids)) == 10 and len(q.asks) == 1
    assert all(q.runs.get_run(rid)["wait_state"] == "waiting_for_quota" for rid in ids)
    await q.recover()
    await q.reply("quota_continuation", "All ten done")
    assert [text for kind, text in q.chat() if kind == "result"] == ["All ten done"]
    for rid in ids:
        run = q.runs.get_run(rid)
        assert (run["status"], run["result_text"]) == ("succeeded", "")
    q.queued()


@pytest.mark.asyncio
@pytest.mark.parametrize("source,output", [("hook", None), ("cli", None), *[
    (source, "Half an answer") for source in ("callback", "hook", "agent_run", "watch")]])
async def test_only_empty_automatic_joins_reuse_the_line(queue, source, output):
    await queue.person()
    await queue.fire(source, "Check the build")
    queue.notices = 1 if not output and source == "hook" else 2
    await queue.cut("watch" if source == "watch" else "agent_run", output=output)
    if output:
        assert queue.chat()[-2:] == [("output", output), ("notify", WAIT)]
    assert sum(text == WAIT for _, text in queue.chat()) == 1


@pytest_asyncio.fixture
async def blocked(queue, monkeypatch):
    # The two Tasks arrive in the same second after the first cut. No sleep
    # or reliance on crossing a clock boundary to reproduce the queue order.
    monkeypatch.setattr(store, "utc_now_iso", lambda: "2026-11-29T11:29:00Z")
    await queue.person()
    monkeypatch.setattr(store, "utc_now_iso", lambda: "2026-11-29T11:30:00Z")
    monkeypatch.setattr(store, "quota_trial_deferred", lambda *args: False)
    return queue


@pytest.mark.usefixtures("the_old_way")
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
    assert re.search(r'^\[Harness: Task .*, due (?:\d\d-\d\d )?\d\d:\d\d, 40 minutes late', scheduled, re.M) and " late" not in by_hand
    assert len(q.turns) == len({tid for tid, _, _ in q.turns}) == 7
    assert [text for kind, text in q.chat() if kind == "result"] == ["Plan ready", "Report ready", "Check ready"]
    for rid, answer, speaks_by_send in ((daily, "Report ready", q.sid == "ses_main"), (manual, "Check ready", False)):
        run = q.runs.get_run(rid)
        assert (run["status"], run["result_text"]) == ("succeeded", "" if speaks_by_send else answer)
    q.queued()


@pytest.mark.usefixtures("the_old_way")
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
    assert q.runs.get_run(rid)["result_text"] == ("" if q.sid == "ses_main" else "Review ready")
    assert f"quota-waiting:{rid}" not in q.told()


@pytest.mark.asyncio
@pytest.mark.parametrize("language,plain,waiting", [
    ("en", "Fixture1 quota used up.", WAIT),
    ("zh", "Fixture1 额度已用完。", "Fixture1 额度已用完，恢复后自动继续。"),
])
async def test_stopped_wait_never_acquires_the_next_tasks_button(queue, monkeypatch, language, plain, waiting):
    q = queue
    q.gate.controller.config.language = language
    q.wait_text = waiting
    monkeypatch.setattr(store, "quota_trial_deferred", lambda *args: False)
    await q.person()
    daily = await q.fire("scheduled", "Daily report")
    manual = await q.fire("manual", "Manual check")
    await q.recover()
    await q.cut("quota_continuation")
    q.queued(daily, manual)
    assert q.chat() == [("user", "Write the plan"), ("notify", waiting)]
    old = q.waiting(q.turns[-1][0])
    with q.engine.begin() as conn:
        messages_service.mark_session_read(conn, q.sid)
    q.unread = 0
    assert (await q.gate.cancel(q.sid, person_stop=True))["ok"]
    stopped = [("user", "Write the plan"), ("notify", plain)]
    for i, (rid, prompt) in enumerate(((daily, "Daily report"), (manual, "Manual check"))):
        # The drain can beat the Stop response. Capture the transcript on
        # both sides of native acceptance, then re-read after reopening.
        q.notices += 1
        await q.gate.drain_delivery_queue(q.sid)
        await q.cut("scheduled")
        assert q.before_start == stopped
        assert q.before_preview == stopped[-1][1]
        q.engine.dispose()
        action = q.waiting(q.turns[-1][0])
        assert action != old
        assert q.chat() == stopped + [("harness", prompt), ("notify", waiting)]
        assert q.runs.get_run(rid)["wait_state"] == "waiting_for_quota"
        if i == 0:
            q.queued(manual)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=q.app), base_url="http://test") as client:
                result = await client.post("/internal/quota-continuations/cancel", json={"session_id": q.sid, "id": action})
                assert result.json() == {"ok": True, "status": "canceled"}
            stopped += [("harness", prompt), ("notify", plain)]
            old = action
    assert not quota.cancel_queued(q.engine, q.sid, old)
    q.waiting(q.turns[-1][0])
    await q.recover()
    await q.reply("quota_continuation", "Check ready")
    assert q.runs.get_run(daily)["status"] == "canceled"
    assert q.runs.get_run(manual)["result_text"] == "Check ready"
    assert len(q.asks) == 2 and q.asks[-1]["body"] == "Check ready"
    assert [kind for _, kind, _ in q.turns] == ["person", "quota_continuation", "scheduled", "scheduled", "quota_continuation"]
    label = "已自动继续" if language == "zh" else "Continued by itself"
    assert q.chat() == stopped + [("harness", "Manual check"), ("notify", plain),
                                  ("harness", label), ("result", "Check ready")]
    with q.engine.connect() as conn:
        assert not quota.pending(conn, q.sid)
        assert store.get_delivery(conn, old)["state"] == "retired"


@pytest.mark.asyncio
async def test_only_the_second_stop_can_interrupt_the_task_released_by_the_first(queue, monkeypatch):
    q = queue
    await q.person()
    rid = await q.fire("scheduled", "Daily report")
    q.queued(rid)
    check = q.gate._cancel_durable_owner
    interrupt = q.gate.controller.command_handler.handle_stop

    async def start_before_check(*args, **kwargs):
        assert kwargs["canceled_wait"]
        await q.gate.drain_delivery_queue(q.sid)
        await asyncio.wait_for(q.started.get(), 3)
        with q.engine.connect() as conn:
            assert store.active_turn(conn, q.sid)["state"] == "active"
        return await check(*args, **kwargs)

    with monkeypatch.context() as race:
        race.setattr(q.gate, "_cancel_durable_owner", start_before_check)
        first = await q.gate.cancel(q.sid, person_stop=True)
    interrupt.assert_not_awaited()
    assert first["status"] == "canceled"
    tid, kind, _ = q.turns[-1]
    assert kind == "scheduled" and q.runs.get_run(rid)["status"] == "running"
    with q.engine.connect() as conn:
        assert not store.get_turn(conn, tid)["control_mode"]
    assert (await q.gate.cancel(q.sid, person_stop=True))["ok"]
    interrupt.assert_awaited_once()
    with q.engine.connect() as conn:
        assert store.get_turn(conn, tid)["control_receipt_outcome"] == "accepted"


@pytest.mark.asyncio
async def test_stop_still_interrupts_the_continuation_that_won_the_claim(queue, monkeypatch):
    q = queue
    await q.person()
    monkeypatch.setattr(store, "quota_trial_deferred", lambda *args: False)
    retire = quota.cancel_queued
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()

    def wait_for_trial(*args, **kwargs):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return retire(*args, **kwargs)

    monkeypatch.setattr(quota, "cancel_queued", wait_for_trial)
    press = asyncio.create_task(q.gate.cancel(q.sid, person_stop=True))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await q.recover()
        await asyncio.wait_for(q.started.get(), 3)
    finally:
        release.set()
    assert (await press)["ok"]
    q.gate.controller.command_handler.handle_stop.assert_awaited_once()
    tid, kind, _ = q.turns[-1]
    assert kind == "quota_continuation"
    with q.engine.connect() as conn:
        assert store.get_turn(conn, tid)["control_receipt_outcome"] == "accepted"


@pytest.mark.asyncio
async def test_run_cancellation_retires_the_request_not_the_outage(queue):
    q = queue
    await q.person()
    rid = await q.fire("watch", "Build event")
    await q.cut("watch")
    assert q.runs.cancel_run(rid)
    with q.engine.connect() as conn:
        assert not quota.pending(conn, q.sid)
    q.notices = 2
    await q.fire("scheduled", "Next task")
    await q.cut("scheduled")
    assert q.chat()[-2:] == [("harness", "Next task"), ("notify", WAIT)]


@pytest.mark.asyncio
async def test_first_push_stays_owed_through_stop_busy_drain_and_next_task(queue, monkeypatch):
    q = queue
    q.debt = True
    with monkeypatch.context() as fault:
        def refused(*args):
            raise RuntimeError("handover unavailable")

        fault.setattr(push, "maybe_notify_inbox_message", refused)
        await q.person()
        rid = await q.fire("scheduled", "Daily report")
        q.queued(rid)
        assert (await q.gate.cancel(q.sid, person_stop=True))["ok"]
        q.notices = 2
        await q.gate.drain_delivery_queue(q.sid)
        await q.cut("scheduled")
    with q.engine.connect() as blocker:
        blocker.exec_driver_sql("BEGIN IMMEDIATE")
        await asyncio.to_thread(quota_episode.drain, q.engine, "", 0)
        assert not q.asks and quota_episode._read(blocker, q.sid)["push"] == "owed"
        blocker.rollback()
    for _ in range(2):
        await asyncio.to_thread(quota_episode.drain, q.engine, "", 0)
    q.debt = False
    q.waiting(q.turns[-1][0])
