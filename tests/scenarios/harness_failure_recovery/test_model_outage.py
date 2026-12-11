"""HFR-490: a failed model route cannot turn its failure notices into work."""

import asyncio
from dataclasses import replace
from datetime import timedelta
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
from core.runtime_recovery import SessionDeliveryRecoveryHandler
from core.runtime_work import RuntimeWorkLane, RuntimeWorkSupervisor
from core.scheduled_tasks import ScheduledTaskService, ScheduledTaskStore, TaskExecutionStore
from core.services.agent_steering import SteerOutcome, result as steer_result
from core.session_turns import SessionTurnManager
from storage import agent_events_service
from storage import message_deliveries as deliveries
from storage.models import agent_sessions, messages, session_turns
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
        assert not await self.hub.route_eligible_for_held_trial("codex", self.model_id)

    async def recover(self):
        outcome = _outcome(RawOutcomeKind.SUCCESS, status=200, source_id=self.source.id)
        self.hub.adapter.outcomes.append(replace(outcome, recovery_verified=True))
        await self.hub.resolve(backend="codex", model_id=self.model_id, request={})
        self.recovered = True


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
async def test_half_open_trial_crash_does_not_send_again(monkeypatch, tmp_path):
    """HFR-494: restart sees the native fence that the production trial handoff wrote."""
    await _exercise_outage(monkeypatch, tmp_path, idle_trial=True, lose_receipt=True)


@pytest.mark.asyncio
async def test_trial_with_an_action_is_not_carried_again(monkeypatch, tmp_path):
    """HFR-495: a later route refusal cannot replay a trial that already ran a tool."""
    await _exercise_outage(monkeypatch, tmp_path, idle_trial=True, trial_fails=True, prior_action=True)


@pytest.mark.asyncio
async def test_held_delivery_scan_leaves_its_session_partition_free(monkeypatch, tmp_path):
    """HFR-496: a cooling held head must not rewind the real delivery supervisor over fresh work."""
    await _exercise_outage(monkeypatch, tmp_path, idle_trial=True, fresh_while_held=True)


async def _exercise_outage(
    monkeypatch, tmp_path, *, idle_trial, trial_fails=False, peer=False,
    lose_receipt=False, prior_action=False, fresh_while_held=False,
):
    sender, recipient = [
        _make_avibe_session(monkeypatch, tmp_path, scope_native_id=name,
                            agent_backend="codex", agent_name="codex")
        for name in ("outage-sender", "outage-recipient")
    ]
    peer_recipient = _make_avibe_session(
        monkeypatch, tmp_path, scope_native_id="outage-peer", agent_backend="codex", agent_name="codex",
    ) if peer else None
    requests = TaskExecutionStore()
    sqlite = requests.sqlite_backend
    line = ModelLine(tmp_path)
    monkeypatch.setattr(deliveries, "utc_now_iso", lambda: line.now.isoformat())
    monkeypatch.setattr(deliveries, "turn_now_iso", lambda: line.now.isoformat())
    with sqlite.engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id.in_([sender, recipient, peer_recipient])).values(
            model=line.model_id,
        ))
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
    line.hub.on_verified_route_inference = gate.record_verified_outage_recovery
    create_app(controller)
    service = ScheduledTaskService(controller, ScheduledTaskStore(tmp_path / "tasks.json"), requests)
    controller.scheduled_task_service = service
    gate._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
    gate._active_identity = lambda _backend, _sid, turn: (turn, f"native-{turn}")
    started = []
    claimed = []
    started_turn = asyncio.Event()

    async def model_turn(sid, context, text, *, logical_turn_id, **_kwargs):
        started.append((sid, logical_turn_id, text))
        started_turn.set()
        if lose_receipt and len(started) == 2:
            raise OSError("native accepted the held input, but its reply was lost")
        context.platform_specific["agent_runtime_turn_token"] = f"runtime-{logical_turn_id}"
        gate.on_native_start(context, backend="codex", runtime_key=f"runtime-{sid}",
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
                metadata=request.metadata,
            )
        for projection in list(gate.in_flight.values()):
            await projection.task

    async def finish_new_turns():
        for sid, turn_id, _ in started[:]:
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

    first = requests.enqueue_agent_run(session_id=recipient, message="original event", callback_session_id=sender)
    await dispatch_pending()
    collateral = requests.enqueue_agent_run(session_id=recipient, message="steered event", callback_session_id=sender)
    await dispatch_pending()
    if peer:
        line.now += timedelta(seconds=1)
        peer_run = requests.enqueue_agent_run(session_id=peer_recipient, message="peer event", callback_session_id=sender)
        await dispatch_pending()
    # Unrelated work really failed. Its legitimate notice must still be recorded, but it
    # is not a second input that should hit the sender's already-failing model line.
    for index in range(2):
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
                for item in (first, collateral)
            )
        return count, lost

    assert metrics() == (2 if peer else 1, 0), "(failed Turns, lost real inputs) before recovery"
    assert len([item for item in requests.list_pending() if item.session_id == sender]) == 2
    initial = ["original event", "peer event"] if peer else ["original event"]
    if fresh_while_held:
        line.now += timedelta(seconds=1)
        with sqlite.engine.begin() as conn:
            deliveries.enqueue_queued(conn, scope_id=None, session_id=recipient, text="fresh user input")
    else:
        line.now = line.retry_at
    await dispatch_pending()
    assert [text for _, _, text in started] == initial  # Eligibility for a retry is not recovery.

    started_turn.clear()
    if idle_trial:
        # Register the production scan/worker: manually calling its worker can
        # mask a held head that dominates a partition or never gets a future wake.
        supervisor = RuntimeWorkSupervisor(reconcile_interval=3600, monotonic=line.hub.recovery.monotonic)
        controller.runtime_work_supervisor = supervisor
        handler = SessionDeliveryRecoveryHandler(gate)
        peer_checked = asyncio.Event()
        if peer:
            process = handler.process

            async def observe_process(item):
                result = await process(item)
                if item.partition_key == peer_recipient:
                    peer_checked.set()
                return result

            monkeypatch.setattr(handler, "process", observe_process)
        token = supervisor.register(RuntimeWorkLane.SESSION_DELIVERIES, handler)
        try:
            await supervisor.activate()
            try:
                await asyncio.wait_for(started_turn.wait(), timeout=1)
            except TimeoutError:
                pytest.fail(f"half-open idle route did not launch its held input; starts: {started!r}")
            if fresh_while_held:
                assert [text for _, _, text in started] == [*initial, "fresh user input"]
                assert not line.hub.adapter.invocations
                assert metrics() == (1, 0)
                return
            if peer:
                await asyncio.wait_for(peer_checked.wait(), timeout=1)
            assert [text for _, _, text in started] == [*initial, "original event"]
            assert requests.get_run(collateral.id)["status"] in {"queued", "running"}
            if lose_receipt:
                await supervisor.stop()
                restarted = SessionTurnManager(controller, build_context=_context)
                restarted._engine = sqlite.engine
                restarted._active_identity = lambda *_args: None
                restarted._run = model_turn
                controller.session_turns = restarted
                for _ in range(2):
                    await restarted.recover_durable_delivery_state(service_restart=True)
                assert [text for _, _, text in started] == [*initial, "original event"]
                trial_run = requests.get_run(first.id)
                assert trial_run["status"] == "failed"
                with sqlite.engine.connect() as conn:
                    row = deliveries.get_delivery(conn, trial_run["delivery_id"])
                    assert row["dispatch_text"] == "original event" and row["state"] == "retired"
                    summaries = conn.scalars(select(messages.c.content_text).where(
                        messages.c.session_id == sender, messages.c.type == "notify",
                    )).all()
                assert summaries == [f"These runs couldn't finish; retry them if you still need the results: {first.id}"]
                return
            started_turn.clear()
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
                        assert conn.scalars(select(messages.c.content_text).where(
                            messages.c.session_id == sender, messages.c.type == "notify",
                        )).all() == [f"These runs couldn't finish; retry them if you still need the results: {first.id}"]
                    return
                assert metrics() == (2, 0)
                assert all(requests.get_run(run.id)["status"] in {"queued", "running"} for run in (first, collateral))
                assert len([item for item in requests.list_pending() if item.session_id == sender]) == 2
                assert [text for _, _, text in started] == ["original event", "original event"]
                return
            await line.recover()
            await finish_new_turns()
            supervisor.notify(RuntimeWorkLane.SESSION_DELIVERIES, reset_cursor=True)
            await asyncio.wait_for(started_turn.wait(), timeout=1)
            started_turn.clear()
            await finish_new_turns()
            expected = [*initial, "original event", "steered event"]
            if peer:
                line.now += timedelta(seconds=5)
                supervisor._fire_delayed_wake(token)
                await asyncio.wait_for(started_turn.wait(), timeout=1)
                await finish_new_turns()
                expected.append("peer event")
                assert requests.get_run(peer_run.id)["status"] == "succeeded"
            assert [text for _, _, text in started] == expected
            assert len(line.hub.adapter.invocations) == 1
            assert requests.get_run(first.id)["status"] == requests.get_run(collateral.id)["status"] == "succeeded"
        finally:
            await supervisor.stop()
        return

    # A qualifying inference elsewhere on the route verifies the same queued inputs.
    line.now += timedelta(seconds=1)
    await line.recover()
    supervisor = RuntimeWorkSupervisor(reconcile_interval=3600, monotonic=line.hub.recovery.monotonic)
    controller.runtime_work_supervisor = supervisor
    supervisor.register(RuntimeWorkLane.SESSION_DELIVERIES, SessionDeliveryRecoveryHandler(gate))
    try:
        await supervisor.activate()
        for _ in range(2):
            await asyncio.wait_for(started_turn.wait(), timeout=1)
            started_turn.clear()
            await finish_new_turns()
            supervisor.notify(RuntimeWorkLane.SESSION_DELIVERIES, reset_cursor=True)
    finally:
        await supervisor.stop()
    assert requests.get_run(first.id)["status"] == requests.get_run(collateral.id)["status"] == "succeeded"
    delivered = [text for sid, _, text in started[1:] if sid == recipient]
    assert delivered == ["original event", "steered event"]
    assert not await gate.drain_delivery_queue(recipient)
