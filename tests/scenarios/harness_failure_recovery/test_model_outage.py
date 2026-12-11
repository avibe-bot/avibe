"""HFR-490: a failed model route cannot turn its failure notices into work."""

from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from core.handlers.model_hub.provenance import (
    BoundedProvenanceStore, TurnCorrelationRegistry, TurnOutcomeProjectionInput, TurnSupplyBlocker, TurnSupplyFacts,
)
from core.internal_server import create_app
from core.message_dispatcher import ConsolidatedMessageDispatcher
from core.message_output import MessageOutput
from core.scheduled_tasks import ScheduledTaskService, ScheduledTaskStore, TaskExecutionStore
from core.services.agent_steering import SteerOutcome, result as steer_result
from core.session_turns import SessionTurnManager
from storage import message_deliveries as deliveries
from storage.models import agent_sessions, session_turns
from tests import test_message_dispatcher_result_fallback as dispatcher_fixtures
from tests.test_model_hub_l3 import NOW, _service, _source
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
        self.hub.now = lambda: self.now
        self.hub.recovery.now = self.hub.now

    def recover(self):
        self.recovered = True
        self.hub.recovery.succeeded(self.source)


@pytest.mark.asyncio
async def test_model_outage_does_not_turn_notices_into_work_or_lose_an_input(monkeypatch, tmp_path):
    """HFR-490: existing carry tests don't drive both Sessions and the real callback outbox."""
    sender, recipient = [
        _make_avibe_session(monkeypatch, tmp_path, scope_native_id=name,
                            agent_backend="codex", agent_name="codex")
        for name in ("outage-sender", "outage-recipient")
    ]
    requests = TaskExecutionStore()
    sqlite = requests.sqlite_backend
    line = ModelLine(tmp_path)
    monkeypatch.setattr(deliveries, "utc_now_iso", lambda: line.now.isoformat())
    with sqlite.engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id.in_([sender, recipient])).values(
            model="shared-model",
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
    create_app(controller)
    service = ScheduledTaskService(controller, ScheduledTaskStore(tmp_path / "tasks.json"), requests)
    controller.scheduled_task_service = service
    gate._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
    gate._active_identity = lambda _backend, _sid, turn: (turn, f"native-{turn}")
    started = []
    claimed = []

    async def model_turn(sid, context, text, *, logical_turn_id, **_kwargs):
        started.append((sid, logical_turn_id, text))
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
                    backend="codex", token=token, requested_model_id="shared-model",
                ) == turn_id
                correlation.record_turn_outcome(turn_id, TurnOutcomeProjectionInput(
                    "exhausted", "final_supply_state", TurnSupplyFacts(
                        "codex", "shared-model", "waiting", retry_at=line.retry_at.isoformat(),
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

    assert metrics() == (1, 0), "(failed Turns, lost real inputs) before recovery"
    assert len([item for item in requests.list_pending() if item.session_id == sender]) == 2
    line.now = line.retry_at
    await dispatch_pending()
    assert len(started) == 1  # Eligibility for a retry is not recovery.

    # PR 1 resumes carried work via the existing fresh-work path. Idle automatic
    # queue release and a single coalesced notice are deliberately not tested here.
    line.recover()
    requests.enqueue_agent_run(session_id=recipient, message="fresh event")
    await dispatch_pending()
    await finish_new_turns()
    await gate.drain_delivery_queue(recipient)
    for projection in list(gate.in_flight.values()):
        await projection.task
    await finish_new_turns()
    assert requests.get_run(first.id)["status"] == requests.get_run(collateral.id)["status"] == "succeeded"
    delivered = [text for sid, _, text in started[1:] if sid == recipient]
    assert delivered == ["fresh event", "original event\n\n---\n\nsteered event"]
    assert not await gate.drain_delivery_queue(recipient)
