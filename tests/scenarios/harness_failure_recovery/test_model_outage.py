"""HFR-490: a failed model route cannot turn its failure notices into work."""

import asyncio
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from core.handlers.model_hub.adapter import RawOutcomeKind
from core.handlers.model_hub.provenance import (
    BoundedProvenanceStore, TurnCorrelationRegistry, TurnOutcomeProjectionInput, TurnSupplyBlocker, TurnSupplyFacts,
)
from core.handlers.model_hub.service import ModelHubError
from core.internal_server import create_app
from core.message_dispatcher import ConsolidatedMessageDispatcher
from core.message_output import MessageOutput
from core.native_dispatch_phase import DISPATCH_PHASE_PREWRITE, set_dispatch_phase
from core.runtime_recovery import SessionDeliveryRecoveryHandler
from core.runtime_work import RuntimeWorkLane, RuntimeWorkSupervisor
from core.scheduled_tasks import ScheduledTaskService, ScheduledTaskStore, TaskExecutionStore
from core.services.agent_steering import SteerOutcome, result as steer_result
from core.session_turns import DeliveryRequest, SessionTurnManager
from storage import agent_events_service
from storage import message_deliveries as deliveries
from storage.models import agent_runs, agent_sessions, session_turns, state_meta
from tests import test_message_dispatcher_result_fallback as dispatcher_fixtures
from tests.test_model_hub_l3 import NOW, _canonicalize_fixed_test_routes, _outcome, _service, _source
from tests.test_scheduled_tasks import _avibe_controller_double, _make_avibe_session
from tests.test_session_delivery_fsm import _context


class ModelLine:
    """Model Hub's route view and the model's outcome, with no sleeps or live requests."""

    now = NOW
    retry_at = now + timedelta(seconds=60)
    recovered = False

    def __init__(self, tmp_path):
        self.source = _source("src_fixture01", "Fixture", status="cooldown", retry_at=self.retry_at.isoformat())
        self.source = replace(self.source, state=replace(self.source.state, detail_key="models.source.cooldown.rate_limited"))
        self.hub = _service(tmp_path, sources=[self.source])
        self.model_id = _canonicalize_fixed_test_routes(self.hub)["codex"]
        self.hub.now = lambda: self.now
        self.hub.recovery.now = self.hub.now

    async def fail_trial(self):
        self.hub.adapter.outcomes.append(_outcome(RawOutcomeKind.HTTP_ERROR, status=429, source_id=self.source.id))
        with pytest.raises(ModelHubError):
            await self.hub.resolve(backend="codex", model_id=self.model_id, request={})
        assert await self.hub.route_waits_for_recovery("codex", self.model_id)

    async def recover(self):
        outcome = _outcome(RawOutcomeKind.SUCCESS, status=200, source_id=self.source.id)
        self.hub.adapter.outcomes.append(replace(outcome, recovery_verified=True))
        await self.hub.resolve(backend="codex", model_id=self.model_id, request={})
        self.recovered = True


class _ScenarioSupervisor(RuntimeWorkSupervisor):
    """Real scanner/workers, with eligibility timers driven by the Hub fixture clock."""

    def __init__(self, line):
        super().__init__(reconcile_interval=3600, monotonic=line.hub.recovery.monotonic)
        self.line = line
        self.wakes = {}

    def _notify_after_on_loop(self, token, delay):
        if delay <= 0:
            super()._notify_after_on_loop(token, delay)
            return
        deadline = self.line.now + timedelta(seconds=delay)
        self.wakes[token] = min(deadline, self.wakes.get(token, deadline))

    def advance_by(self, delta: timedelta) -> None:
        self.line.now += delta
        # Fire overdue wakes before a worker can coalesce a new recheck
        # with a deadline the clock just passed.
        for token, deadline in list(self.wakes.items()):
            if deadline <= self.line.now:
                del self.wakes[token]
                self._fire_delayed_wake(token)

    def advance_to_wake(self):
        if self.wakes:
            token = min(self.wakes, key=self.wakes.__getitem__)
            self.line.now = max(self.line.now, self.wakes.pop(token))
            self._fire_delayed_wake(token)


@pytest.mark.asyncio
async def test_model_outage_does_not_turn_notices_into_work_or_lose_an_input(monkeypatch, tmp_path):
    """HFR-490: existing carry tests don't drive both Sessions and the real callback outbox."""
    await _exercise_outage(monkeypatch, tmp_path, idle_trial=False)


@pytest.mark.parametrize("trial_fails", [False, True], ids=["success", "temporary-failure"])
@pytest.mark.asyncio
async def test_oldest_held_input_is_the_trial_on_an_idle_route(monkeypatch, tmp_path, trial_fails):
    """HFR-491: a real supervisor must wake an idle Session at half-open, without a fresh input."""
    await _exercise_outage(monkeypatch, tmp_path, idle_trial=True, trial_fails=trial_fails)


@pytest.mark.asyncio
async def test_only_the_oldest_session_can_trial_a_shared_route(monkeypatch, tmp_path):
    """HFR-493: Session workers contend for one route slot, not one trial each."""
    await _exercise_outage(monkeypatch, tmp_path, idle_trial=True, peer=True)


@pytest.mark.asyncio
async def test_the_rest_of_a_chat_goes_although_the_end_of_its_turn_was_written_late(monkeypatch, tmp_path):
    """HFR-493: another writer held the database as the Turn ended. The lane looked while it still counted as running, and no
    alarm of another chat was left. The rest of this chat stood until the clock that looks every half minute."""
    await _exercise_outage(monkeypatch, tmp_path, idle_trial=True, peer=True, late_end=True)


@pytest.mark.asyncio
async def test_half_open_trial_crash_does_not_send_again(monkeypatch, tmp_path):
    """HFR-494: restart sees the native fence that the production trial handoff wrote."""
    await _exercise_outage(monkeypatch, tmp_path, idle_trial=True, lose_receipt=True)


@pytest.mark.asyncio
async def test_trial_with_an_action_is_not_carried_again(monkeypatch, tmp_path):
    """HFR-495: a later route refusal cannot replay a trial that already ran a tool."""
    await _exercise_outage(monkeypatch, tmp_path, idle_trial=True, trial_fails=True, prior_action=True)


@pytest.mark.parametrize("follower", ["queued-run", "scheduled", "scheduled-then-human"])
@pytest.mark.asyncio
async def test_held_delivery_scan_leaves_its_session_partition_free(monkeypatch, tmp_path, follower):
    """HFR-496: only fresh human input can pass retained work in the ordinary queue."""
    await _exercise_outage(monkeypatch, tmp_path, idle_trial=True, fresh_while_held=follower)


@pytest.mark.parametrize("exit_mode", ["ambiguous_raise", "no_receipt_return", "prewrite_raise"])
@pytest.mark.asyncio
async def test_live_outage_trial_without_native_receipt(monkeypatch, tmp_path, exit_mode):
    """HFR-497: an ended launch cannot wedge its Session and route, or send twice."""
    await _exercise_outage(monkeypatch, tmp_path, idle_trial=True, live_exit=exit_mode)


@pytest.mark.parametrize("blocked", ["model_changed", "unresolvable", "parked_ahead"])
@pytest.mark.asyncio
async def test_ineligible_oldest_outage_hold_does_not_block_peer(monkeypatch, tmp_path, blocked):
    """HFR-498: skip a switched head, retire an invalid head, and run the eligible peer."""
    await _exercise_outage(monkeypatch, tmp_path, idle_trial=True, peer=True, blocked=blocked)


@pytest.mark.parametrize("caller_cooling, separate_caller", [(False, False), (True, False), (False, True)])
@pytest.mark.asyncio
async def test_completed_outage_episode_wakes_caller_once(monkeypatch, tmp_path, caller_cooling, separate_caller):
    """HFR-499: one waking input per caller, coalesced without sharing others' Run refs."""
    await _exercise_outage(
        monkeypatch, tmp_path, idle_trial=True, peer=True, caller_cooling=caller_cooling, separate_caller=separate_caller,
    )


@pytest.mark.parametrize("case", ["idle", "restart", "busy-backlog", "ready-backlog", "bad-json", "bad-fields", "bad-authority"])
@pytest.mark.asyncio
async def test_supervised_outage_summary(monkeypatch, tmp_path, caplog, case):
    """HFR-499 / HFR-501: scheduler startup, not a manual flush, must wake the caller once."""
    caller, worker = [_make_avibe_session(monkeypatch, tmp_path, scope_native_id=name) for name in ("caller", "worker")]
    requests = TaskExecutionStore()
    sqlite = requests.sqlite_backend
    controller = _avibe_controller_double(gate=None, handle_scheduled_message=None)
    claimed = []
    sent = []
    backlog = case.endswith("backlog")
    callbacks_at_first_emit = []

    async def execute(request):
        claimed.append(request)
        sqlite.record_run_output(request.id, output_id="complete", text="ok", terminal_status="succeeded")

    async def emit(run, _notice, evidence):
        if not sent:
            callbacks_at_first_emit.extend(row["id"] for row in requests.list_runs() if row["source_kind"] == "callback")
        sent.append(run["id"])
        evidence.delivered_id = run["id"]
        evidence.send_returned = True
        return True

    def scheduler():
        controller.session_turns = SessionTurnManager(controller, build_context=_context)
        controller.session_turns._engine = sqlite.engine
        controller.runtime_work_supervisor = RuntimeWorkSupervisor(reconcile_interval=3600, lane_capacity=1 if backlog else 4)
        service = ScheduledTaskService(controller, ScheduledTaskStore(tmp_path / "tasks.json"), requests)
        controller.scheduled_task_service = service
        service._execute_claimed_request = execute
        service._emit_failure_notice = emit
        return service, controller.runtime_work_supervisor

    async def settled():
        # Observe a full supervisor pass, including the negative assertion while busy.
        lanes = [supervisor._registrations[lane] for lane in (RuntimeWorkLane.FAILURE_NOTICES, RuntimeWorkLane.REQUESTS)]
        while service._inflight_executions or any(
            lane.event.is_set() or lane.scan_started_at is not None or lane.workers for lane in lanes
        ):
            await asyncio.sleep(0.01)

    service, supervisor = scheduler()
    ids = [requests.enqueue_agent_run(session_id=worker, message=str(i), callback_session_id=caller).id for i in range(2)]
    for ref in ids:
        assert requests.claim(ref)
    with sqlite.engine.begin() as conn:
        # Use the terminal writer to produce the skipped callbacks and the pending key.
        controller.session_turns._record_turn_carry_notices(
            conn, worker, "episode", {"outage_runs": {ref: {} for ref in ids}},
        )
        last = deliveries.enqueue_queued(conn, scope_id=None, session_id=worker, text="last input")
        last = deliveries.cas_delivery(
            conn, last["id"], expected_version=last["version"], expected_states=("queued",), values={},
            history_event={"kind": "outage_trial", "turn_id": "last", "episode": "episode"},
        )
        batch = deliveries.claim_start_batch(conn, turn_id="last", session_id=worker, backend="codex",
                                             deliveries=[last], dispatch_text="last input")
        assert deliveries.bind_native_start(conn, "last", expected_version=batch["turn"]["version"], runtime_key="worker",
                                            runtime_turn_id="last", native_turn_id=None)
        deliveries.materialize_start_acceptance(conn, turn_id="last", evidence={})
    for ref in ids:
        failed = requests.get_run(ref)
        assert (failed["status"], failed["callback_status"]) == ("failed", "skipped")
    assert not sqlite.list_owed_failure_notices()
    ordinary = []
    if backlog:
        for i in range(3):
            ref = requests.enqueue_agent_run(session_id=worker, message=f"ordinary {i}").id
            assert requests.claim(ref)
            sqlite.record_run_output(ref, output_id="failure", text="", terminal_status="failed", error="boom")
            ordinary.append(ref)
        assert len(sqlite.list_owed_failure_notices()) == len(ordinary)
    try:
        if case != "ready-backlog":
            service.start()
            await supervisor.activate()
            await asyncio.wait_for(settled(), 5)
            assert sorted(sent) == sorted(ordinary)
            assert not claimed and not requests.list_pending()
            # A pending key whose trial is still live must not launch a flush
            # worker on every unrelated Run event. The terminal wake below
            # must still admit it immediately, even at capacity one.
            lane = supervisor._registrations[RuntimeWorkLane.FAILURE_NOTICES]
            assert lane.handler.scan(limit=1, occupied=frozenset(), cursor=None) == ([], False)
        if case == "restart":
            await service.stop()
            await supervisor.stop()
            service, supervisor = scheduler()
        with sqlite.engine.begin() as conn:
            assert deliveries.terminalize_turn(
                conn, "last", outcome="completed", settled_by="terminal_result", evidence_kind="terminal_result",
            )["changed"]
        if case.startswith("bad-"):
            # Corrupt a separate episode in the same ready batch, never the good row.
            poison_key = f"harness_outage_action:broken:{caller}"
            poison = {
                "bad-json": "{private-value",
                "bad-fields": json.dumps({"episode": "broken", "caller": caller, "run_ids": ["private-value"]}),
                "bad-authority": json.dumps({"episode": "broken", "caller": caller, "route": None,
                                             "run_ids": ["untrusted"], "turn_ids": ["broken"], "authorities": ["private-value"]}),
            }[case]
            with sqlite.engine.begin() as conn:
                conn.execute(state_meta.insert().values(key=poison_key, value_json=poison, updated_at=deliveries.turn_now_iso()))
        if case in {"restart", "ready-backlog"}:
            service.start()
            await supervisor.activate()
        else:
            supervisor.notify(RuntimeWorkLane.FAILURE_NOTICES)
        await asyncio.wait_for(settled(), 5)
        assert sorted(sent) == sorted(ordinary)
        assert [(run.session_id, run.metadata["outage_action_run_ids"]) for run in claimed] == [(caller, sorted(ids))]
        if case == "ready-backlog":
            assert callbacks_at_first_emit == [claimed[0].id]
        assert claimed[0].prompt == (
            f"These runs couldn't finish; retry them if you still need the results: {', '.join(sorted(ids))}"
        )
        if case == "restart":
            await service.stop()
            await supervisor.stop()
            service, supervisor = scheduler()
            service.start()
            await supervisor.activate()
        supervisor.notify(RuntimeWorkLane.FAILURE_NOTICES, reset_cursor=True)
        await asyncio.wait_for(settled(), 5)
        assert [row["id"] for row in requests.list_runs() if row["source_kind"] == "callback"] == [claimed[0].id]
        if case.startswith("bad-"):
            with sqlite.engine.connect() as conn:
                assert conn.scalar(select(state_meta.c.key).where(state_meta.c.key == poison_key)) is None
                bad_key = f"harness_outage_action_bad:broken:{caller}"
                assert conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == bad_key)) == poison
            assert caplog.text.count(poison_key) == 1
            assert "private-value" not in caplog.text
    finally:
        await service.stop()
        await supervisor.stop()


@pytest.mark.asyncio
async def test_trial_restart_before_fence_can_launch_the_original_claim(monkeypatch, tmp_path):
    """HFR-500: a process cut before the native fence does not consume the held input."""
    await _exercise_outage(monkeypatch, tmp_path, idle_trial=True, before_fence=True)


@pytest.mark.asyncio
async def test_verified_release_keeps_the_episode_across_restart(monkeypatch, tmp_path):
    """HFR-501: multiple released Sessions interrupted by a restart still owe one caller summary."""
    await _exercise_outage(monkeypatch, tmp_path, idle_trial=True, peer=True, caller_cooling=False, verified_release=True)


@pytest.mark.parametrize("remote_summary", [True, "mixed"], ids=["revoked", "mixed-principal"])
@pytest.mark.asyncio
async def test_remote_outage_summary_rechecks_caller_access(monkeypatch, tmp_path, remote_summary):
    """HFR-502: a remote-caused summary cannot wake a caller outside the source authority."""
    await _exercise_outage(monkeypatch, tmp_path, idle_trial=True, peer=True, caller_cooling=False, remote_summary=remote_summary)


@pytest.mark.asyncio
async def test_reparked_summary_uses_latest_route(monkeypatch, tmp_path):
    """HFR-503: an outage notice parked again follows its newest hold, not the old route."""
    sid = _make_avibe_session(monkeypatch, tmp_path, scope_native_id="summary-switch", agent_backend="codex", agent_name="codex")
    with TaskExecutionStore().sqlite_backend.engine.begin() as conn:
        row = deliveries.enqueue_queued(conn, scope_id=None, session_id=sid, text="summary")
        deliveries.park_outage_action_delivery(conn, row["id"], ("codex", "A"), state="queued")
        current = deliveries.get_delivery(conn, row["id"])
        deliveries.cas_delivery(conn, row["id"], expected_version=current["version"], expected_states=("queued",),
                                values={}, history_event={"kind": deliveries.TURN_CARRY_RELEASE_KIND})
        deliveries.park_outage_action_delivery(conn, row["id"], ("codex", "B"), state="queued")
        current = deliveries.get_delivery(conn, row["id"])
        assert deliveries.outage_route(conn, current) == ("codex", "B")


@pytest.mark.parametrize("blocked_peer", ["explicit_retry", "parked_ahead"])
@pytest.mark.asyncio
async def test_unreleasable_hold_does_not_pin_outage_summary(monkeypatch, tmp_path, blocked_peer):
    """HFR-504: a hold that needs external input cannot withhold the caller's action summary."""
    await _exercise_outage(monkeypatch, tmp_path, idle_trial=True, peer=True, caller_cooling=False, blocked_peer=blocked_peer)


@pytest.mark.usefixtures("the_old_way")
@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["cut", "facts_error", "reserve_error"])
async def test_quota_cut_after_output_is_one_new_input_not_a_replay(monkeypatch, tmp_path, caplog, mode):
    """HFR-514: the ordinary unprocessed-outage path misses a streamed quota cut."""
    from core.agent_input import AgentInputMetadata, harness_label
    from core.handlers.model_hub.provenance import QuotaCutEvidence

    sid = _make_avibe_session(monkeypatch, tmp_path, scope_native_id="held-quota", agent_backend="codex", agent_name="codex")
    line = ModelLine(tmp_path)
    engine = TaskExecutionStore().sqlite_backend.engine
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == sid).values(model=line.model_id))
    controller = _avibe_controller_double(gate=None, handle_scheduled_message=None)
    controller.model_hub_service = line.hub
    controller.scheduled_task_service = ScheduledTaskService(controller, ScheduledTaskStore(tmp_path / "tasks.json"), TaskExecutionStore())
    controller._session_id_from_context = lambda ctx: ctx.platform_specific["agent_session_id"]
    controller._get_session_key = lambda ctx: f"avibe::{ctx.channel_id}"
    controller.set_agent_status = lambda *_args: None
    gate = SessionTurnManager(controller, build_context=_context)
    gate._engine = engine
    controller.session_turns = gate
    gate._active_identity = lambda _backend, _sid, turn: (turn, f"native-{turn}")
    starts = []

    async def model_turn(session_id, context, text, *, logical_turn_id, **kwargs):
        starts.append((context, text))
        context.platform_specific["agent_runtime_turn_token"] = f"runtime-{logical_turn_id}"
        gate.on_native_start(context, backend="codex", runtime_key=f"runtime-{sid}", runtime_turn_id=f"runtime-{logical_turn_id}")

    monkeypatch.setattr(gate, "_run", model_turn)
    admitted = await gate.deliver(DeliveryRequest(session_id=sid, priority="p3", content="one external effect"), context=_context(sid))
    turn_id = admitted.turn_id
    correlation = TurnCorrelationRegistry(BoundedProvenanceStore(tmp_path / "hub-provenance.json"))
    token = correlation.credentials("codex", turn_id, turn_id)
    assert correlation.begin_gateway_request(backend="codex", token=token, requested_model_id=line.model_id) == turn_id
    correlation.record_turn_outcome(turn_id, TurnOutcomeProjectionInput(
        "exhausted", "final_supply_state", TurnSupplyFacts(
            "codex", line.model_id, "waiting", retry_at=line.retry_at.isoformat(),
            blockers=(TurnSupplyBlocker("Fixture", "cooldown", line.source.id),),
        ), quota_cut=QuotaCutEvidence(line.model_id, line.source.id, "Fixture", stream_started=True),
    ))
    from storage import quota_continuations as quota
    from storage.session_delegations import RECEIPT_ELIGIBLE_EVIDENCE_KEY

    async def emit():
        emitter = dispatcher_fixtures.MessageDispatcherResultFallbackTests()._terminal_lifecycle_controller()
        emitter.config.language = "zh"
        emitter.model_hub_turn_gateway = SimpleNamespace(correlation=correlation)
        dispatcher = ConsolidatedMessageDispatcher(emitter)
        dispatcher._collapse_status_bubble = AsyncMock()
        dispatcher._clear_consolidated_state = AsyncMock()
        context = _context(sid)
        context.platform = "slack"
        context.platform_specific.update(turn_token=turn_id, agent_runtime_turn_key=f"runtime-{sid}",
                                         agent_runtime_turn_token=f"runtime-{turn_id}")
        await dispatcher.emit_agent_message(context, "result", "fixture failure", is_error=True, terminal_error="fixture failure",
                                            output=MessageOutput(completes_turn=True))
        return emitter.session_turns.on_terminal_result.call_args.kwargs["terminal_evidence"], emitter.im_client.sent_messages

    # Compare with the same failure without quota evidence, including the actual notice.
    with patch.object(correlation, "quota_cut_facts", return_value=None):
        baseline, notice = await emit()
    assert len(notice) == 1 and "fixture failure" in notice[0][1]
    assert "quota_cut" not in baseline and "ending" not in baseline
    if mode == "facts_error":
        def broken_lookup(*args, **kwargs):
            raise RuntimeError("private payload")
        monkeypatch.setattr(correlation, "quota_cut_facts", broken_lookup)
    if mode == "reserve_error":
        reserve = quota.reserve
        written = []

        def broken_reserve(conn, *args):
            owner = reserve(conn, *args)
            written.append((owner, deliveries.outage_route_state(conn, ("codex", line.model_id))))
            raise RuntimeError("private payload")
        monkeypatch.setattr(quota, "reserve", broken_reserve)
    evidence, sent = await emit()
    assert sent == notice
    if mode != "cut":
        monkeypatch.setattr(quota, "wake", lambda *_: pytest.fail("unexpected wake"))
    gate._terminalize_durable_turn(turn_id, "failed", settled_by="terminal_result", evidence_kind="terminal_result", evidence=evidence)
    if mode == "reserve_error":
        (owner, route_state), = written
        assert owner and route_state  # Both existed before rollback.
    if mode != "cut":
        with engine.connect() as conn:
            settled = deliveries.get_turn(conn, turn_id)
            assert (settled["state"], settled["terminal_outcome"], settled["settled_by"]) == ("terminal", "failed", "terminal_result")
            assert json.loads(settled["terminal_evidence_json"]) == {**baseline, RECEIPT_ELIGIBLE_EVIDENCE_KEY: True}
            assert not deliveries.get_delivery_by_dedupe(conn, f"quota:{sid}")
            assert not deliveries.outage_route_state(conn, ("codex", line.model_id))
        assert not gate.scan_runtime_delivery_recovery(limit=10, occupied=frozenset())[0]
        warnings = [r for r in caplog.records if r.message.startswith("Quota ")]
        assert len(warnings) == 1
        assert all(r.levelname == "WARNING" and turn_id in r.message and not r.exc_info for r in warnings)
        assert "private payload" not in caplog.text
        return
    with engine.connect() as conn:
        terminal = deliveries.get_turn(conn, turn_id)
        assert json.loads(terminal["terminal_evidence_json"])["ending"]["notice_language"] == "zh"
    observed, = gate.scan_runtime_delivery_recovery(limit=10, occupied=frozenset())[0]
    assert not await gate.recover_outage_head(observed)
    assert len(starts) == 1
    line.now = line.retry_at + timedelta(seconds=1)
    with patch.object(deliveries, "turn_now_iso", return_value=(datetime.now(timezone.utc) + timedelta(minutes=6)).isoformat()):
        assert await gate.recover_outage_head(observed)
    assert not await gate.recover_outage_head(observed)
    assert len(starts) == 2
    context, body = starts[-1]
    spec = context.platform_specific
    assert not spec["vibey_resume"] and spec["delivery_source"] == "harness"
    wire = AgentInputMetadata(harness_source=harness_label(spec)).render(body, None)
    assert wire.startswith("[Harness: continuation after a quota stop, 20")
    assert "the quota of Fixture ran out" in wire and "one external effect" not in wire
    with engine.connect() as conn:
        assert not deliveries.get_delivery_by_dedupe(conn, f"quota:{sid}")
        accepted = deliveries.get_delivery(conn, observed.delivery_id)
        assert deliveries.execution_delivery_payload(conn, accepted)["text"] == "Continued by itself"


async def _exercise_outage(
    monkeypatch, tmp_path, *, idle_trial, trial_fails=False, peer=False,
    lose_receipt=False, prior_action=False, fresh_while_held=False, live_exit=None, blocked=None, caller_cooling=None,
    separate_caller=False, before_fence=False, verified_release=False, remote_summary=False, blocked_peer=None, late_end=False,
):
    sender, recipient = [
        _make_avibe_session(monkeypatch, tmp_path, scope_native_id=name,
                            agent_backend="codex", agent_name="codex")
        for name in ("outage-sender", "outage-recipient")
    ]
    peer_recipient = _make_avibe_session(
        monkeypatch, tmp_path, scope_native_id="outage-peer", agent_backend="codex", agent_name="codex",
    ) if peer else None
    peer_sender = _make_avibe_session(
        monkeypatch, tmp_path, scope_native_id="outage-other-caller", agent_backend="codex", agent_name="codex",
    ) if separate_caller else sender
    requests = TaskExecutionStore()
    sqlite = requests.sqlite_backend
    line = ModelLine(tmp_path)
    monkeypatch.setattr(deliveries, "utc_now_iso", lambda: line.now.isoformat())
    monkeypatch.setattr(deliveries, "turn_now_iso", lambda: line.now.isoformat().replace("+00:00", "Z"))
    with sqlite.engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id.in_([sender, recipient, peer_recipient])).values(
            model=line.model_id,
        ))
        if caller_cooling is False:
            conn.execute(agent_sessions.update().where(agent_sessions.c.id.in_([sender, peer_sender])).values(model="healthy-caller-model"))
    controller = _avibe_controller_double(gate=None, handle_scheduled_message=None)
    controller.model_hub_service = line.hub
    correlation = TurnCorrelationRegistry(BoundedProvenanceStore(tmp_path / "hub-provenance.json"))
    emitter_controller = dispatcher_fixtures.MessageDispatcherResultFallbackTests()._terminal_lifecycle_controller()
    emitter_controller.model_hub_turn_gateway = SimpleNamespace(correlation=correlation)
    dispatcher = ConsolidatedMessageDispatcher(emitter_controller)
    dispatcher._collapse_status_bubble = AsyncMock()
    dispatcher._clear_consolidated_state = AsyncMock()
    controller._get_session_key = lambda ctx: f"avibe::{ctx.channel_id}"
    controller._session_id_from_context = lambda ctx: ctx.platform_specific.get("agent_session_id")
    controller.set_agent_status = lambda *_args: None
    gate = SessionTurnManager(controller, build_context=_context)
    gate._engine = sqlite.engine
    controller.session_turns = gate
    if hasattr(gate, "record_verified_outage_recovery"):
        line.hub.on_verified_route_inference = gate.record_verified_outage_recovery
    create_app(controller)
    service = ScheduledTaskService(controller, ScheduledTaskStore(tmp_path / "tasks.json"), requests)
    controller.scheduled_task_service = service
    gate._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
    gate._active_identity = lambda _backend, _sid, turn: (turn, f"native-{turn}")
    started = []
    claimed = []
    async def until(condition, description, *, drive_wakes=False):
        async def observe():
            while not condition():
                if drive_wakes:
                    supervisor.advance_to_wake()
                await asyncio.sleep(0.01)

        try:
            await asyncio.wait_for(observe(), timeout=20)  # Hang guard, not a latency assertion.
        except TimeoutError:
            pytest.fail(f"outage scenario did not reach {description}; starts: {started!r}")

    def has_started(sid, text):
        return any(current == sid and prompt == text for current, _, prompt in started[len(initial):])

    async def model_turn(sid, context, text, *, logical_turn_id, **_kwargs):
        started.append((sid, logical_turn_id, text))
        if lose_receipt and len(started) == 2:
            raise asyncio.CancelledError  # Process death after the native write.
        if caller_cooling is not None and not verified_release and text in {"original event", "peer event"} and len(started) > 2:
            raise OSError("ended trial with no proof of acceptance")
        if live_exit and len(started) == 2:
            if live_exit == "no_receipt_return":
                return
            if live_exit == "prewrite_raise":
                set_dispatch_phase(context, DISPATCH_PHASE_PREWRITE)
            raise OSError("launch ended without a native receipt")
        context.platform_specific["agent_runtime_turn_token"] = f"runtime-{logical_turn_id}"
        controller.session_turns.on_native_start(context, backend="codex", runtime_key=f"runtime-{sid}",
                                              runtime_turn_id=f"runtime-{logical_turn_id}")

    monkeypatch.setattr(gate, "_run", model_turn)
    monkeypatch.setattr(service, "_spawn_execution", lambda request, _key: claimed.append(request))

    async def dispatch_pending():
        for pending in requests.list_pending():
            await service._process_pending_request(pending)
        while claimed:
            request = claimed.pop(0)
            await service._execute_agent_run(
                session_key=request.session_key, post_to=None, deliver_key=None,
                message=request.prompt, execution_id=request.id, session_id=request.session_id,
                metadata={**(request.metadata or {}), "source_kind": request.source_kind, "source_actor": request.source_actor},
            )
        for projection in list(gate.in_flight.values()):
            await projection.task

    async def finish_new_turns(*, skip_peer=False):
        for sid, turn_id, _ in started[:]:
            if skip_peer and sid == peer_recipient:
                continue
            with sqlite.engine.connect() as conn:
                turn = deliveries.get_turn(conn, turn_id)
                if turn["state"] == "terminal":
                    continue
                assert turn["state"] == "active", turn
                run_ids = deliveries.accepted_agent_run_ids_for_turn(conn, turn_id)
            error = None if line.recovered else "Automatic recovery has ended. Try again or choose another model."
            metadata = {}
            if error:
                token = correlation.credentials("codex", turn_id, turn_id)
                assert correlation.begin_gateway_request(
                    backend="codex", token=token, requested_model_id=line.model_id,
                ) == turn_id
                correlation.record_turn_outcome(turn_id, TurnOutcomeProjectionInput(
                    "exhausted", "final_supply_state", TurnSupplyFacts(
                        "codex", line.model_id, "waiting", retry_at=line.retry_at.isoformat(),
                        blockers=(TurnSupplyBlocker("Fixture", "cooldown", line.source.id),),
                    ),
                ))
                metadata["error_kind"] = "rate_limit"
            context = _context(sid)
            context.platform = "slack"  # The fake renderer has no real platform I/O.
            context.platform_specific.update({
                "turn_token": turn_id, "agent_runtime_turn_key": f"runtime-{sid}",
                "agent_runtime_turn_token": f"runtime-{turn_id}", "accepted_agent_run_ids": run_ids,
            })
            with patch("core.message_dispatcher.SQLiteBackgroundTaskStore", return_value=sqlite):
                await dispatcher.emit_agent_message(
                    context, "result", "", is_error=error is not None, terminal_error=error,
                    output=MessageOutput(completes_turn=True, metadata=metadata),
                )
            # Step the post-delivery boundary explicitly to count deterministic queue drains.
            evidence = emitter_controller.session_turns.on_terminal_result.call_args.kwargs["terminal_evidence"]
            gate._terminalize_durable_turn(
                turn_id, "failed" if error else "completed", settled_by="terminal_result",
                evidence_kind="terminal_result", resume_successors=False,
                evidence=evidence,
            )
            if not late_end:
                await gate._join_session_terminal(sid)  # A busy database writes the end later; the steps below count on it.

    first = requests.enqueue_agent_run(session_id=recipient, message="original event", callback_session_id=sender)
    await dispatch_pending()
    collateral = None
    if not live_exit and caller_cooling is None:
        collateral = requests.enqueue_agent_run(session_id=recipient, message="steered event", callback_session_id=sender)
        await dispatch_pending()
    if peer:
        line.now += timedelta(seconds=1)
        peer_run = requests.enqueue_agent_run(session_id=peer_recipient, message="peer event", callback_session_id=peer_sender)
        await dispatch_pending()
    # Unrelated work really failed. Its legitimate notice must still be recorded, but it
    # is not a second input that should hit the sender's already-failing model line.
    for index in range(2 if caller_cooling is None else 0):
        failed = requests.enqueue_agent_run(session_id=recipient, message=f"failed operation {index}",
                                            callback_session_id=sender)
        assert requests.claim(failed.id)
        sqlite.record_run_output(failed.id, output_id="failed", text="", terminal_status="failed", error="failed")
    await finish_new_turns()
    for _ in range(6):
        await service._drain_callbacks()
        await dispatch_pending()
        for sid in (recipient, sender):
            await gate.drain_delivery_queue(sid)
        for projection in list(gate.in_flight.values()):
            await projection.task
        await finish_new_turns()
    def metrics():
        with sqlite.engine.connect() as conn:
            count = len(conn.execute(select(session_turns.c.id).where(session_turns.c.terminal_outcome == "failed")).all())
            lost = sum(
                requests.get_run(item.id)["status"] == "failed"
                for item in (first, collateral) if item is not None
            )
        return count, lost

    assert metrics() == (2 if peer else 1, 0), "(failed Turns, lost real inputs) before recovery"
    assert len([item for item in requests.list_pending() if item.session_id == sender]) == (2 if caller_cooling is None else 0)
    initial = ["original event", "peer event"] if peer else ["original event"]
    if fresh_while_held:
        line.now += timedelta(seconds=1)
        if fresh_while_held == "queued-run":
            later = requests.enqueue_agent_run(session_id=recipient, message="later work", delivery_intent="queue")
            await dispatch_pending()  # Idle P3 admission itself must not claim past the outage.
            later_id = requests.get_run(later.id)["delivery_id"]
        else:
            with sqlite.engine.begin() as conn:
                later_id = deliveries.enqueue_queued(
                    conn, scope_id=None, session_id=recipient, text="later work", source="harness", author="harness",
                    metadata={"scheduled_provenance": {"platform_specific": {"trigger_kind": "scheduled"}}},
                )["id"]
                if fresh_while_held == "scheduled-then-human":
                    line.now += timedelta(seconds=1)
                    deliveries.enqueue_queued(conn, scope_id=None, session_id=recipient, text="fresh user input")
        with sqlite.engine.connect() as conn:
            assert deliveries.get_delivery(conn, later_id)["state"] == "queued"
            if fresh_while_held == "queued-run":
                assert deliveries.run_waits_for_outage_recovery(conn, first.id)
                assert not deliveries.run_waits_for_outage_recovery(conn, later.id), "FIFO delay is not an outage hold"
    else:
        line.now = line.retry_at
    await dispatch_pending()
    assert [text for _, _, text in started] == initial  # Eligibility for a retry is not recovery.

    if blocked == "model_changed":
        with sqlite.engine.begin() as conn:
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == recipient).values(model="a-different-model"))
    if blocked == "unresolvable":
        old_id = requests.get_run(first.id)["delivery_id"]
        check = gate._has_resolvable_delivery_input
        monkeypatch.setattr(gate, "_has_resolvable_delivery_input", lambda conn, row: row["id"] != old_id and check(conn, row))
    if blocked == "parked_ahead" or blocked_peer == "parked_ahead":
        with sqlite.engine.begin() as conn:
            parked = deliveries.enqueue_queued(conn, scope_id=None,
                                               session_id=peer_recipient if blocked_peer else recipient, text="old generic hold",
                                               now=(line.now - timedelta(hours=1)).isoformat())
            deliveries.cas_delivery(conn, parked["id"], expected_version=parked["version"], expected_states=("queued",),
                                    values={}, history_event={"kind": deliveries.TURN_CARRY_HISTORY_KIND,
                                                             "source_turn_id": "missing", "wait_for_input": True})
            assert not deliveries.run_waits_for_outage_recovery(conn, peer_run.id if blocked_peer else first.id)
        await line.recover()
    if blocked_peer == "explicit_retry":
        with sqlite.engine.begin() as conn:
            held = deliveries.get_delivery(conn, requests.get_run(peer_run.id)["delivery_id"])
            deliveries.cas_delivery(
                conn, held["id"], expected_version=held["version"], expected_states=("queued",), values={},
                history_event={"kind": "start", "outcome": "not_written", "receipt": {"requires_explicit_retry": True}},
            )
            assert not deliveries.run_waits_for_outage_recovery(conn, peer_run.id)
        await line.recover()
    if verified_release:
        await line.recover()
    authority = {"sub": "test-remote-member", "vibe_instance_role": "member"}
    if remote_summary:
        with sqlite.engine.begin() as conn:
            conn.execute(agent_runs.update().where(agent_runs.c.id.in_([first.id, peer_run.id])).values(
                metadata_json=json.dumps({"resource_user_context": authority}),
            ))
            if remote_summary == "mixed":
                conn.execute(agent_runs.update().where(agent_runs.c.id == peer_run.id).values(
                    metadata_json=json.dumps({"resource_user_context": {**authority, "sub": "other-member"}}),
                ))
    def route_state():
        with sqlite.engine.connect() as conn:
            return deliveries.outage_route_state(conn, ("codex", line.model_id))

    if idle_trial:
        episode = route_state()["episode"]
        # Register the production scan/worker: manually calling its worker can
        # mask a held head that dominates a partition or never gets a future wake.
        supervisor = _ScenarioSupervisor(line)
        controller.runtime_work_supervisor = supervisor
        handler = SessionDeliveryRecoveryHandler(gate)
        peer_checked = asyncio.Event()
        if peer:
            process = handler.process

            async def observe_process(item):
                if verified_release and item.partition_key == peer_recipient:
                    # Leave this observation for the restarted supervisor.
                    # stop() joins workers, so do not park a worker on a latch.
                    return True
                result = await process(item)
                if item.partition_key == peer_recipient:
                    peer_checked.set()
                return result

            monkeypatch.setattr(handler, "process", observe_process)
        supervisor.register(RuntimeWorkLane.SESSION_DELIVERIES, handler)
        before_native = asyncio.Event()
        if before_fence and hasattr(gate, "_fence_outage_trial_native_start"):
            fence_seen = asyncio.get_running_loop()

            def lose_process_at_fence(*_args):
                fence_seen.call_soon_threadsafe(before_native.set)
                raise asyncio.CancelledError

            monkeypatch.setattr(gate, "_fence_outage_trial_native_start", lose_process_at_fence)
        try:
            await supervisor.activate()
            if before_fence:
                await until(before_native.is_set, "the pre-write fence")
                await supervisor.stop()
                controller.runtime_work_supervisor = None
                restarted = SessionTurnManager(controller, build_context=_context)
                restarted._engine = sqlite.engine
                restarted._active_identity = lambda *_args: None
                restarted._run = model_turn
                controller.session_turns = restarted
                await restarted.recover_durable_delivery_state(service_restart=True)
                with sqlite.engine.connect() as conn:
                    owner = deliveries.active_turn(conn, recipient)
                    assert owner["state"] == "starting" and owner["start_receipt_outcome"] is None
                assert [text for _, _, text in started] == initial
                supervisor = _ScenarioSupervisor(line)
                controller.runtime_work_supervisor = supervisor
                supervisor.register(RuntimeWorkLane.SESSION_DELIVERIES, SessionDeliveryRecoveryHandler(restarted))
                await supervisor.activate()
                await until(lambda: has_started(recipient, "original event"), "the restored trial")
                assert started[-1] == (recipient, owner["id"], "original event")
                return
            if fresh_while_held:
                await until(lambda: bool(supervisor.wakes), "the cooling head's recheck")
                expected = [*initial]
                if fresh_while_held == "scheduled-then-human":
                    await until(lambda: len(started) > len(initial), "a human message past the held queue")
                    expected.append("fresh user input")
                else:
                    lane = supervisor._registrations[RuntimeWorkLane.SESSION_DELIVERIES]
                    await until(lambda: not (lane.event.is_set() or lane.workers or lane.scan_started_at is not None),
                                "the deferred delivery scan")
                assert [text for _, _, text in started] == expected
                assert not line.hub.adapter.invocations
                assert metrics() == (1, 0)
                line.now = line.retry_at
                await line.recover()
                await finish_new_turns()
                for text in ("original event", "steered event", "later work"):
                    supervisor.notify(RuntimeWorkLane.SESSION_DELIVERIES, reset_cursor=True)
                    await until(lambda: has_started(recipient, text), text, drive_wakes=True)
                    expected.append(text)
                    assert [prompt for _, _, prompt in started] == expected
                    await finish_new_turns()
                with sqlite.engine.connect() as conn:
                    assert deliveries.get_delivery(conn, later_id)["state"] == "accepted"
                return
            await until(lambda: len(started) > len(initial), "the first recovery launch")
            if blocked == "parked_ahead":
                await until(lambda: has_started(peer_recipient, "peer event"), "the unblocked peer", drive_wakes=True)
                assert "old generic hold" not in [text for _, _, text in started]
                return
            if blocked:
                if blocked == "model_changed":
                    assert (started[len(initial)][0], started[len(initial)][2]) == (peer_recipient, "peer event")
                    def switched_hold_unparked():
                        with sqlite.engine.connect() as conn:
                            stale = deliveries.get_delivery(conn, requests.get_run(first.id)["delivery_id"])
                            return stale["state"] == "queued" and deliveries.outage_route(conn, stale) is None

                    await until(switched_hold_unparked, "the switched hold to leave its old route")
                    with sqlite.engine.connect() as conn:
                        assert not deliveries.run_waits_for_outage_recovery(conn, first.id)
                    with sqlite.engine.begin() as conn:
                        deliveries.enqueue_queued(conn, scope_id=None, session_id=recipient, text="work on switched model")
                    supervisor.notify(RuntimeWorkLane.SESSION_DELIVERIES, reset_cursor=True)
                    await until(lambda: has_started(recipient, "work on switched model"), "fresh switched-Session input")
                    assert [text for sid, _, text in started if sid == recipient] == ["original event", "work on switched model"]
                    return
                assert started[len(initial)][2] == "steered event"
                with sqlite.engine.connect() as conn:
                    old = deliveries.get_delivery(conn, requests.get_run(first.id)["delivery_id"])
                assert old["state"] == "retired"
                return
            if caller_cooling is None or verified_release or blocked_peer:
                if peer and not blocked_peer and not verified_release:
                    await until(peer_checked.is_set, "the peer's first admission check")
                assert [text for _, _, text in started] == [*initial, "original event"]
            if collateral is not None:
                assert requests.get_run(collateral.id)["status"] in {"queued", "running"}
            if blocked_peer:
                await until(lambda: requests.get_run(first.id)["status"] == "failed", "the first Run to fail")
                assert gate.flush_outage_action_summaries()
                assert [run.metadata["outage_action_run_ids"] for run in requests.list_pending()] == [[first.id]]
                with sqlite.engine.connect() as conn:
                    held = deliveries.get_delivery(conn, requests.get_run(peer_run.id)["delivery_id"])
                    assert held["state"] == "queued"
                    assert deliveries.outage_route(conn, held) == ("codex", line.model_id)
                    if blocked_peer == "explicit_retry":
                        assert deliveries.requires_explicit_start_retry(held)
                    else:
                        assert not deliveries.is_session_outage_head(conn, held)
                assert not gate.flush_outage_action_summaries()
                return
            if verified_release:
                await supervisor.stop()
                controller.runtime_work_supervisor = None
                restarted = SessionTurnManager(controller, build_context=_context)
                restarted._engine = sqlite.engine
                restarted._active_identity = lambda *_args: None
                controller.session_turns = restarted
                await restarted.recover_durable_delivery_state(service_restart=True)
                other = SessionDeliveryRecoveryHandler(restarted)
                supervisor = _ScenarioSupervisor(line)
                controller.runtime_work_supervisor = supervisor
                restarted._run = model_turn
                supervisor.register(RuntimeWorkLane.SESSION_DELIVERIES, other)
                await supervisor.activate()
                await until(lambda: has_started(peer_recipient, "peer event"), "the peer after verified-release restart", drive_wakes=True)
                assert not restarted.flush_outage_action_summaries(), "peer still owns part of the episode"
                await supervisor.stop()
                controller.runtime_work_supervisor = None
                await restarted.recover_durable_delivery_state(service_restart=True)
                assert restarted.flush_outage_action_summaries()
                assert not restarted.flush_outage_action_summaries()
                assert [run.metadata["outage_action_run_ids"] for run in requests.list_pending()] == [sorted([first.id, peer_run.id])]
                return
            if caller_cooling is not None:
                await until(lambda: requests.get_run(first.id)["status"] == "failed", "the first Run to fail")
                # A peer can defer after the first Run settles. Advance only to
                # a registered deadline, including a wake registered later.
                await until(lambda: requests.get_run(peer_run.id)["status"] == "failed",
                            "the peer Run to fail", drive_wakes=True)
                assert sorted((sid, text) for sid, _, text in started[len(initial):]) == sorted([
                    (recipient, "original event"), (peer_recipient, "peer event"),
                ])
                drain = getattr(service, "_drain_outage_action_summaries", None)
                if drain is not None:
                    await drain()
                refs = {sender: [first.id]}
                refs.setdefault(peer_sender, []).append(peer_run.id)
                expected = {sid: f"These runs couldn't finish; retry them if you still need the results: {', '.join(sorted(ids))}"
                            for sid, ids in refs.items()}
                if remote_summary == "mixed":
                    assert not requests.list_pending()
                    assert all(requests.get_run(item.id)["callback_status"] == "skipped" for item in (first, peer_run))
                    assert not gate.flush_outage_action_summaries()
                    return
                assert sorted((run.session_id, run.prompt) for run in requests.list_pending()) == sorted(expected.items())
                if remote_summary:
                    from storage import project_access_service, resource_access_service

                    run = next(run for run in requests.list_pending() if run.session_id == sender)
                    assert run.metadata["resource_user_context"] == authority
                    denial = []

                    def deny_caller(_conn, _context, session_id, **_kwargs):
                        denial.append(session_id)
                        return False

                    monkeypatch.setattr(resource_access_service, "resource_user_context_from_metadata",
                                        lambda metadata: SimpleNamespace(can_chat=True) if metadata.get("resource_user_context") else None)
                    monkeypatch.setattr(project_access_service, "can_chat_session", deny_caller)
                    await dispatch_pending()
                    assert denial == [sender]
                    assert not any(sid == sender for sid, _, _ in started)
                    return
                if caller_cooling:
                    await line.fail_trial()  # Caller shares a route whose Hub retry just failed elsewhere.
                await dispatch_pending()
                if caller_cooling:
                    assert not any(sid == sender for sid, _, _ in started)
                    run = next(run for run in requests.list_runs() if run.get("prompt") == expected[sender])
                    with sqlite.engine.connect() as conn:
                        assert deliveries.outage_route(conn, deliveries.get_delivery(conn, run["delivery_id"])) == ("codex", line.model_id)
                    supervisor.advance_by(timedelta(minutes=1))
                    await line.recover()  # Qualifying success elsewhere; no notice ran during cooling.
                await until(lambda: all(has_started(caller, prompt) for caller, prompt in expected.items()),
                            "the caller summaries", drive_wakes=caller_cooling)
                assert sorted((sid, text) for sid, _, text in started if sid in refs) == sorted(expected.items())
                await drain()
                await dispatch_pending()
                assert sorted((sid, text) for sid, _, text in started if sid in refs) == sorted(expected.items())
                return
            if live_exit:
                trial_id = started[-1][1]
                with sqlite.engine.begin() as conn:
                    deliveries.enqueue_queued(conn, scope_id=None, session_id=recipient, text="fresh after trial")
                supervisor.notify(RuntimeWorkLane.SESSION_DELIVERIES, reset_cursor=True)
                await until(lambda: has_started(recipient, "fresh after trial"), "fresh input after the trial")
                with sqlite.engine.connect() as conn:
                    trial = deliveries.get_turn(conn, trial_id)
                    row = deliveries.get_delivery(conn, requests.get_run(first.id)["delivery_id"])
                    assert not deliveries.outage_trial_slots(conn, ("codex", line.model_id), verified=False)
                assert trial["state"] == "terminal"
                assert started[-1][2] == "fresh after trial"
                assert row["state"] == ("queued" if live_exit == "prewrite_raise" else "retired")
                assert gate.flush_outage_action_summaries() is (live_exit != "prewrite_raise")
                assert not gate.flush_outage_action_summaries()
                summaries = [run.prompt for run in requests.list_pending() if "retry them" in run.prompt]
                assert summaries == ([] if live_exit == "prewrite_raise" else [
                    f"These runs couldn't finish; retry them if you still need the results: {first.id}",
                ])
                return
            if lose_receipt:
                await supervisor.stop()
                controller.runtime_work_supervisor = None
                restarted = SessionTurnManager(controller, build_context=_context)
                restarted._engine = sqlite.engine
                restarted._active_identity = lambda *_args: None
                restarted._run = model_turn
                controller.session_turns = restarted
                line.hub.on_verified_route_inference = restarted.record_verified_outage_recovery
                for _ in range(2):
                    await restarted.recover_durable_delivery_state(service_restart=True)
                assert [text for _, _, text in started] == [*initial, "original event"]
                trial_run = requests.get_run(first.id)
                assert trial_run["status"] == "failed"
                with sqlite.engine.connect() as conn:
                    row = deliveries.get_delivery(conn, trial_run["delivery_id"])
                assert row["dispatch_text"] == "original event" and row["state"] == "retired"
                assert not restarted.flush_outage_action_summaries(), "a sibling is still held in this episode"
                await line.recover()
                assert not restarted.flush_outage_action_summaries(), "verified release still belongs to the episode"
                observations, _ = restarted.scan_runtime_delivery_recovery(limit=10, occupied=frozenset())
                held = next(item for item in observations if item.session_id == recipient)
                assert await restarted.recover_outage_head(held)
                await finish_new_turns()
                assert restarted.flush_outage_action_summaries()
                assert not restarted.flush_outage_action_summaries()
                assert [run.prompt for run in requests.list_pending() if run.session_id == sender and "retry them" in run.prompt] == [
                    f"Your messages are back in the queue. These runs couldn't finish; retry them if you still need the results: {first.id}"
                ]
                return
            line.now += timedelta(seconds=1)
            if trial_fails:
                await line.fail_trial()
                if prior_action:
                    with sqlite.engine.begin() as conn:
                        agent_events_service.append(
                            conn, scope_id=None, session_id=recipient, turn_id=started[-1][1],
                            platform="avibe", event_type="tool_call", text="tool executed",
                        )
                await finish_new_turns()
                await service._drain_callbacks()
                if prior_action:
                    assert metrics() == (2, 1)
                    with sqlite.engine.connect() as conn:
                        row = deliveries.get_delivery(conn, requests.get_run(first.id)["delivery_id"])
                        assert row["state"] == "accepted"
                    assert not gate.flush_outage_action_summaries(), "no notice while the sibling is held"
                    line.now += timedelta(minutes=1)
                    await line.recover()
                    await until(lambda: has_started(recipient, "steered event"), "the remaining steered input", drive_wakes=True)
                    await finish_new_turns()
                    assert gate.has_pending_outage_action_summaries()
                    assert not route_state().get("closed"), "the summary drain still owns this episode"
                    assert gate.flush_outage_action_summaries()
                    assert route_state()["closed"]
                    assert [run.prompt for run in requests.list_pending() if run.session_id == sender and "retry them" in run.prompt] == [
                        f"Your messages are back in the queue. These runs couldn't finish; retry them if you still need the results: {first.id}"
                    ]
                    return
                assert metrics() == (2, 0)
                assert all(requests.get_run(run.id)["status"] in {"queued", "running"} for run in (first, collateral))
                assert len([item for item in requests.list_pending() if item.session_id == sender]) == 2
                assert [text for _, _, text in started] == ["original event", "original event"]
                return
            with sqlite.engine.connect() as conn:
                assert not deliveries.run_waits_for_outage_recovery(conn, first.id), "already trialing"
                assert deliveries.run_waits_for_outage_recovery(conn, collateral.id)
            await line.recover()
            assert not route_state().get("closed"), "verification is not delivery"
            if late_end:
                await until(lambda: has_started(peer_recipient, "peer event"), "the peer", drive_wakes=True)
                end = gate._terminalize_durable_turn
                with closing(sqlite3.connect(sqlite.engine.url.database, isolation_level=None)) as writer:
                    def late(*args, **kwargs):
                        writer.execute("BEGIN IMMEDIATE")
                        return end(*args, **{**kwargs, "resume_successors": True})

                    monkeypatch.setattr(gate, "_terminalize_durable_turn", late)
                    await finish_new_turns(skip_peer=True)
                    monkeypatch.setattr(gate, "_terminalize_durable_turn", end)
                    supervisor.notify(RuntimeWorkLane.SESSION_DELIVERIES, reset_cursor=True)
                    await asyncio.sleep(0.1)
                    supervisor.wakes.clear()
                    assert not has_started(recipient, "steered event")
                await until(lambda: has_started(recipient, "steered event"), "the rest of the chat")
                return
            with sqlite.engine.connect() as conn:
                assert not deliveries.run_waits_for_outage_recovery(conn, collateral.id), "verified before claim"
            await finish_new_turns(skip_peer=True)
            assert not route_state().get("closed"), "the steered input still belongs to this episode"
            supervisor.notify(RuntimeWorkLane.SESSION_DELIVERIES, reset_cursor=True)
            await until(lambda: has_started(recipient, "steered event"), "the released steered input", drive_wakes=True)
            await finish_new_turns(skip_peer=True)
            assert [text for sid, _, text in started[len(initial):] if sid == recipient] == ["original event", "steered event"]
            if peer:
                await until(lambda: has_started(peer_recipient, "peer event"), "the released peer input", drive_wakes=True)
                assert not route_state().get("closed"), "a verified peer trial is still live"
                await finish_new_turns()
                assert [text for sid, _, text in started[len(initial):] if sid == peer_recipient] == ["peer event"]
                assert requests.get_run(peer_run.id)["status"] == "succeeded"
            assert len(line.hub.adapter.invocations) == 1
            assert requests.get_run(first.id)["status"] == requests.get_run(collateral.id)["status"] == "succeeded"
            assert not gate.has_pending_outage_action_summaries()
            recovered = route_state()
            assert recovered["episode"] == episode and recovered.get("closed")
        finally:
            await supervisor.stop()
        if not peer:
            # HFR-491: a separate outage hours later must not inherit successful Runs.
            controller.runtime_work_supervisor = None
            line.now += timedelta(hours=3)
            line.retry_at = line.now + timedelta(minutes=1)
            line.recovered = False
            later = requests.enqueue_agent_run(session_id=recipient, message="later event", callback_session_id=sender)
            await dispatch_pending()
            await finish_new_turns()
            current = route_state()
            assert current["episode"] != episode and not current.get("closed")
            assert current["retained"] == {sender: [later.id]}
        return

    # A qualifying inference elsewhere on the route verifies the same queued inputs.
    line.now += timedelta(seconds=1)
    await line.recover()
    supervisor = _ScenarioSupervisor(line)
    controller.runtime_work_supervisor = supervisor
    supervisor.register(RuntimeWorkLane.SESSION_DELIVERIES, SessionDeliveryRecoveryHandler(gate))
    try:
        await supervisor.activate()
        for prompt in ("original event", "steered event"):
            await until(lambda: has_started(recipient, prompt), f"the released {prompt}", drive_wakes=True)
            await finish_new_turns()
            supervisor.notify(RuntimeWorkLane.SESSION_DELIVERIES, reset_cursor=True)
    finally:
        await supervisor.stop()
    assert requests.get_run(first.id)["status"] == requests.get_run(collateral.id)["status"] == "succeeded"
    delivered = [text for sid, _, text in started[1:] if sid == recipient]
    assert delivered == ["original event", "steered event"]
    assert not await gate.drain_delivery_queue(recipient)
