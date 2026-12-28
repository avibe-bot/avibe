from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update

from core import restart_resume as restart_resume_mod
from core.restart_resume import PROCESS_TOKEN, restart_streak
from core.services.agent_steering import (
    RestartOwnerRetireOutcome,
    retire_result,
)
from core.session_turns import DeliveryRequest
from modules.agents.opencode.restart_resume import checkpoint as opencode_checkpoint
from storage import message_deliveries
from storage.models import agent_sessions, runtime_records
from storage.turn_resume_checkpoints import (
    MAX_EFFECTS,
    SQLiteTurnResumeCheckpointStore,
    get_in_connection,
    restart_effects,
)
from tests.test_session_delivery_fsm import (  # noqa: F401
    _activate,
    _context,
    _fsm_schema_template,
    managers,
)


def test_checkpoint_keeps_committed_effect_when_a_later_snapshot_is_ambiguous(
    managers,
) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    turn_id, _context = asyncio.run(_activate(manager))
    store = SQLiteTurnResumeCheckpointStore(engine)
    base = {
        "turn_id": turn_id,
        "session_id": "ses_fsm",
        "backend": "codex",
        "effects": [
            {
                "effect_id": "call-1",
                "tool": "shell",
                "state": "committed_success",
                "risk": "external_high",
                "result_summary": "pushed",
            }
        ],
    }
    store.upsert(base)
    store.upsert(
        {
            **base,
            "effects": [
                {
                    "effect_id": "call-1",
                    "tool": "shell",
                    "state": "started",
                    "risk": "external_high",
                }
            ],
        }
    )

    [effect] = store.get(turn_id)["effects"]
    assert effect["state"] == "committed_success"
    assert effect["result_summary"] == "pushed"


def test_terminal_turn_deletes_checkpoint_and_late_progress_cannot_restore_it(
    managers,
) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    turn_id, _context = asyncio.run(_activate(manager))
    checkpoint = {
        "turn_id": turn_id,
        "session_id": "ses_fsm",
        "backend": "codex",
        "effects": [],
    }
    asyncio.run(manager.record_turn_resume_checkpoint(checkpoint))
    assert SQLiteTurnResumeCheckpointStore(engine).get(turn_id) is not None

    with engine.begin() as conn:
        assert message_deliveries.terminalize_turn(
            conn,
            turn_id,
            outcome="completed",
            settled_by="terminal_result",
            evidence_kind="terminal_result",
        )["changed"]
        assert get_in_connection(conn, turn_id) is None

    assert asyncio.run(manager.record_turn_resume_checkpoint(checkpoint)) == {}
    assert SQLiteTurnResumeCheckpointStore(engine).get(turn_id) is None


def test_opencode_checkpoint_distinguishes_running_and_committed_effects() -> None:
    poll = type(
        "Poll",
        (),
        {
            "opencode_session_id": "oc-1",
            "base_session_id": "ses-1",
            "emitted_assistant_messages": ["msg-old"],
            "processing_indicator": {
                "delivery_start_attempt_id": "attempt-1",
                "opencode_generation_id": "generation-1",
                "opencode_protocol": "v2",
                "opencode_native_steering": {
                    "target_session_id": "ses-1",
                    "logical_turn_id": "turn-1",
                },
            },
        },
    )()
    projected = opencode_checkpoint(
        poll,
        [
            {
                "info": {"id": "msg-old", "role": "assistant", "time": {}},
                "parts": [
                    {
                        "id": "part-old",
                        "callID": "call-old",
                        "type": "tool",
                        "tool": "bash",
                        "state": {
                            "status": "completed",
                            "input": {"command": "git push origin old-turn"},
                            "output": "done",
                        },
                    }
                ],
            },
            {
                "info": {"id": "msg-running", "role": "assistant", "time": {}},
                "parts": [
                    {
                        "id": "part-write",
                        "callID": "call-write",
                        "type": "tool",
                        "tool": "write",
                        "state": {
                            "status": "running",
                            "input": {"file_path": "/tmp/result"},
                        },
                    },
                    {
                        "id": "part-push",
                        "callID": "call-push",
                        "type": "tool",
                        "tool": "bash",
                        "state": {
                            "status": "completed",
                            "input": {"command": "git push origin feature"},
                            "output": "done",
                        },
                    },
                ],
            }
        ],
        baseline_message_ids={"msg-old"},
    )

    assert projected is not None
    assert projected["native_turn_id"] == "opencode:oc-1:generation-1"
    effects = {item["native_call_id"]: item for item in projected["effects"]}
    assert "call-old" not in effects
    assert effects["call-write"]["state"] == "started"
    assert effects["call-write"]["risk"] == "local_change"
    assert effects["call-push"]["state"] == "committed_success"
    assert effects["call-push"]["risk"] == "external_high"
    restart_states = {
        item["native_call_id"]: item["state"] for item in restart_effects(projected)
    }
    assert restart_states == {
        "call-write": "started_unknown",
        "call-push": "committed_success",
    }


def test_checkpoint_bounds_a_long_tool_history_before_its_sqlite_write(
    managers,
) -> None:
    """MESSAGE-DELIVERY-352: a long tool history has a bounded durable write."""

    manager, _other, engine, _engine_b, _starts = managers
    turn_id, _context_value = asyncio.run(_activate(manager))
    effects = [
        {
            "effect_id": f"call-{index}",
            "tool": "shell",
            "state": "started" if index % 5 == 0 else "committed_success",
            "risk": "local_change",
            "input_summary": "i" * 1000,
            "result_summary": "r" * 1000,
        }
        for index in range(400)
    ]

    saved = asyncio.run(
        manager.record_turn_resume_checkpoint(
            {
                "turn_id": turn_id,
                "session_id": "ses_fsm",
                "backend": "codex",
                "effects": effects,
                "observed_effect_count": len(effects),
                "observed_started_effect_count": sum(
                    effect["state"] == "started" for effect in effects
                ),
                "observed_committed_effect_count": sum(
                    effect["state"] == "committed_success" for effect in effects
                ),
                "effects_digest": "digest-of-all-400-effects",
            }
        )
    )

    assert len(saved["effects"]) == MAX_EFFECTS
    assert saved["observed_effect_count"] == 400
    started = [
        effect["effect_id"] for effect in effects if effect["state"] == "started"
    ]
    assert [effect["effect_id"] for effect in saved["effects"]] == started[-MAX_EFFECTS:]
    assert saved["observed_started_effect_count"] == len(started)
    assert saved["effects_digest"] == "digest-of-all-400-effects"
    with engine.connect() as conn:
        payload_json = conn.scalar(
            select(runtime_records.c.payload_json).where(
                runtime_records.c.record_type == "turn_resume_checkpoint",
                runtime_records.c.record_key == turn_id,
            )
        )
    assert payload_json is not None
    assert len(payload_json.encode("utf-8")) < 25_000


def test_restart_budget_has_one_authoritative_record_after_upgrade(
    managers,
) -> None:
    """MESSAGE-DELIVERY-352: checkpoint progress cannot override the Turn budget."""

    manager, _other, engine, _engine_b, _starts = managers
    turn_id, _context_value = asyncio.run(_activate(manager))
    store = SQLiteTurnResumeCheckpointStore(engine)
    store.upsert(
        {
            "turn_id": turn_id,
            "session_id": "ses_fsm",
            "backend": "codex",
            "effects": [],
            "restart_observations": 99,
            "restart_process": "stale-checkpoint-process",
            "restart_response_seq": 99,
        }
    )
    checkpoint = store.get(turn_id)
    assert checkpoint is not None
    assert not {
        "restart_observations",
        "restart_process",
        "restart_progress_mark",
        "restart_response_seq",
    }.intersection(checkpoint)

    turn = {
        "id": turn_id,
        "session_id": "ses_fsm",
        "start_receipt_json": json.dumps(
            {
                "restart_streak": 2,
                "restart_process": "previous-runtime",
                "restart_response_seq": None,
            }
        ),
    }
    with engine.connect() as conn:
        assert restart_streak(conn, turn)[0] == 3


def _refused_opencode_identity_case(manager, engine):
    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == "ses_fsm")
            .values(agent_name="opencode", agent_backend="opencode")
        )
    context = _context()
    context.platform_specific["agent_session_target"]["agent_backend"] = "opencode"
    admitted = asyncio.run(
        manager.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p3",
                content="perform one effect",
            ),
            context=context,
        )
    )
    assert admitted.turn_id is not None
    turn_id = admitted.turn_id
    native_turn_id = "opencode:oc-live:generation-live"
    context.platform_specific["turn_token"] = turn_id
    context.platform_specific["agent_runtime_turn_token"] = f"runtime-{turn_id}"
    manager._active_identity = lambda _backend, _session, logical: (
        logical,
        native_turn_id,
    )
    manager.on_native_start(
        context,
        backend="opencode",
        runtime_key="oc-live",
        runtime_turn_id=native_turn_id,
    )
    asyncio.run(
        manager.record_turn_resume_checkpoint(
            {
                "turn_id": turn_id,
                "session_id": "ses_fsm",
                "backend": "opencode",
                "native_session_id": "oc-different",
                "native_turn_id": "opencode:oc-different:generation-old",
                "effects": [
                    {
                        "effect_id": "effect-write",
                        "tool": "write",
                        "state": "started",
                        "risk": "local_change",
                        "input_summary": '{"file_path":"/tmp/result"}',
                    }
                ],
            }
        )
    )
    queued_context = _context()
    queued_context.platform_specific["agent_session_target"][
        "agent_backend"
    ] = "opencode"
    queued = asyncio.run(
        manager.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p3",
                content="queued after recovery",
            ),
            context=queued_context,
        )
    )
    assert queued.state == "queued"
    return turn_id, native_turn_id, queued


@pytest.mark.parametrize("pending_stop", [False, True])
def test_refused_live_identity_settles_turn_and_releases_queued_input(
    managers,
    pending_stop,
) -> None:
    """MESSAGE-DELIVERY-351: failed reattachment settles or honors Stop."""

    manager, _other, engine, _engine_b, starts = managers
    turn_id, native_turn_id, queued = _refused_opencode_identity_case(
        manager,
        engine,
    )
    if pending_stop:
        with engine.begin() as conn:
            turn = message_deliveries.get_turn(conn, turn_id)
            assert turn is not None
            assert message_deliveries.cas_turn(
                conn,
                turn_id,
                expected_version=int(turn["version"]),
                expected_states=("active",),
                values={
                    "control_mode": "stop_only",
                    "control_state": "pending",
                    "control_attempt_id": message_deliveries.new_attempt_id(),
                    "control_expected_native_turn_id": native_turn_id,
                },
            )
        manager._run_pending_interrupt = AsyncMock(return_value=False)
    manager._retire_restart_owner = AsyncMock(
        return_value=retire_result(
            RestartOwnerRetireOutcome.RETIRED,
            reason="test_owner_retired",
        )
    )
    manager._report_interrupted_turn = AsyncMock()

    assert asyncio.run(
        manager.recover_durable_delivery_state(
            "ses_fsm",
            service_restart=True,
        )
    ) == ["ses_fsm"]

    with engine.connect() as conn:
        terminal = message_deliveries.get_turn(conn, turn_id)
        queued_row = message_deliveries.get_delivery(conn, str(queued.delivery_id))
    assert terminal is not None and terminal["state"] == "terminal"
    assert terminal["terminal_outcome"] == ("canceled" if pending_stop else "failed")
    assert queued_row is not None and queued_row["state"] == "claimed"
    assert starts[-1][1] == "queued after recovery"
    if pending_stop:
        manager._run_pending_interrupt.assert_awaited_once_with("ses_fsm", turn_id)
        manager._report_interrupted_turn.assert_not_awaited()
    else:
        assert (
            manager._report_interrupted_turn.await_args.kwargs["message_key"]
            == "turn.interrupted.resumeIdentityMismatch"
        )
        assert manager._report_interrupted_turn.await_args.kwargs["notice_name"].startswith(
            "write:"
        )
    manager._retire_restart_owner.assert_awaited_once_with(
        "opencode",
        "ses_fsm",
        turn_id,
        native_turn_id,
    )


def test_refused_owner_retirement_retries_before_settling(
    managers,
) -> None:
    """MESSAGE-DELIVERY-353: a refused abort keeps ownership until a later confirmation."""

    manager, _other, engine, _engine_b, starts = managers
    turn_id, native_turn_id, queued = _refused_opencode_identity_case(
        manager,
        engine,
    )
    manager.RESTART_OWNER_RETIRE_RETRY_DELAYS = ()
    attempts = 0

    async def retire(*_args):
        nonlocal attempts
        attempts += 1
        with engine.connect() as conn:
            turn = message_deliveries.get_turn(conn, turn_id)
            queued_row = message_deliveries.get_delivery(
                conn,
                str(queued.delivery_id),
            )
        assert turn is not None and turn["state"] == "active"
        assert queued_row is not None and queued_row["state"] == "queued"
        if attempts == 1:
            return retire_result(
                RestartOwnerRetireOutcome.REFUSED,
                reason="native_interrupt_refused",
            )
        return retire_result(
            RestartOwnerRetireOutcome.RETIRED,
            reason="native_interrupt_and_poll_retirement_confirmed",
        )

    manager._retire_restart_owner = AsyncMock(side_effect=retire)
    manager._report_interrupted_turn = AsyncMock()

    assert asyncio.run(
        manager.recover_durable_delivery_state(
            "ses_fsm",
            service_restart=True,
        )
    ) == ["ses_fsm"]

    with engine.connect() as conn:
        terminal = message_deliveries.get_turn(conn, turn_id)
    assert terminal is not None and terminal["state"] == "terminal"
    receipt = json.loads(terminal["start_receipt_json"])
    assert receipt["restart_streak"] == 2
    assert receipt["restart_process"] == PROCESS_TOKEN
    assert manager._retire_restart_owner.await_count == 2
    assert starts[-1][1] == "queued after recovery"


def test_unconfirmed_owner_retirement_exhausts_shared_budget_and_holds_queue(
    managers,
    monkeypatch,
) -> None:
    """MESSAGE-DELIVERY-354: an unconfirmed owner becomes a bounded manual hold."""

    manager, _other, engine, _engine_b, starts = managers
    turn_id, native_turn_id, queued = _refused_opencode_identity_case(
        manager,
        engine,
    )
    manager.RESTART_OWNER_RETIRE_RETRY_DELAYS = ()
    manager._retire_restart_owner = AsyncMock(
        return_value=retire_result(
            RestartOwnerRetireOutcome.UNKNOWN,
            reason="native_interrupt_timed_out",
        )
    )
    manager._report_interrupted_turn = AsyncMock()

    assert asyncio.run(
        manager.recover_durable_delivery_state(
            "ses_fsm",
            service_restart=True,
        )
    ) == ["ses_fsm"]

    with engine.connect() as conn:
        owned = message_deliveries.get_turn(conn, turn_id)
        queued_row = message_deliveries.get_delivery(
            conn,
            str(queued.delivery_id),
        )
    checkpoint = SQLiteTurnResumeCheckpointStore(engine).get(turn_id)
    assert owned is not None and owned["state"] == "active"
    assert queued_row is not None and queued_row["state"] == "queued"
    assert checkpoint is not None and checkpoint["manual_required"] is True
    assert checkpoint["manual_reason"] == "native_session_identity_changed"
    receipt = json.loads(owned["start_receipt_json"])
    assert receipt["restart_streak"] == 3
    assert receipt["restart_process"] == PROCESS_TOKEN
    assert manager._retire_restart_owner.await_count == 2
    assert starts[-1][1] == "perform one effect"
    assert (
        manager._report_interrupted_turn.await_args.kwargs["message_key"]
        == "turn.interrupted.resumeRetirementUnconfirmed"
    )
    assert manager._report_interrupted_turn.await_args.kwargs[
        "notice_name"
    ].startswith("write:")

    manager._report_interrupted_turn.reset_mock()
    assert asyncio.run(
        manager.recover_durable_delivery_state(
            "ses_fsm",
            service_restart=True,
        )
    ) == ["ses_fsm"]
    assert manager._retire_restart_owner.await_count == 2
    manager._report_interrupted_turn.assert_not_awaited()

    monkeypatch.setattr(restart_resume_mod, "PROCESS_TOKEN", "next-runtime")
    assert asyncio.run(
        manager.recover_durable_delivery_state(
            "ses_fsm",
            service_restart=True,
        )
    ) == ["ses_fsm"]
    assert manager._retire_restart_owner.await_count == 2
    manager._report_interrupted_turn.assert_not_awaited()

    async def stop_held_turn(context) -> bool:
        assert context.platform_specific["turn_token"] == turn_id
        assert await manager.terminalize_turn(turn_id, outcome="canceled")
        return True

    manager.controller.command_handler.handle_stop = AsyncMock(
        side_effect=stop_held_turn
    )
    async def stop_and_wait() -> dict:
        stopped = await manager.cancel(
            "ses_fsm",
            person_stop=True,
            wait_for_interrupt=True,
        )
        for _attempt in range(100):
            with engine.connect() as conn:
                current = message_deliveries.get_turn(conn, turn_id)
            if current is not None and current["state"] == "terminal":
                return stopped
            await asyncio.sleep(0.01)
        return stopped

    stopped = asyncio.run(stop_and_wait())
    assert stopped["ok"] is True
    with engine.connect() as conn:
        terminal = message_deliveries.get_turn(conn, turn_id)
        released = message_deliveries.get_delivery(
            conn,
            str(queued.delivery_id),
        )
    assert terminal is not None and terminal["state"] == "terminal"
    assert terminal["terminal_outcome"] == "canceled"
    assert released is not None and released["state"] == "claimed"
    assert starts[-1][1] == "queued after recovery"
    assert native_turn_id == "opencode:oc-live:generation-live"


def test_pending_stop_runs_immediately_when_retirement_budget_is_exhausted(
    managers,
) -> None:
    """MESSAGE-DELIVERY-354: an existing Stop runs at the retirement limit."""

    manager, _other, engine, _engine_b, starts = managers
    turn_id, _native_turn_id, queued = _refused_opencode_identity_case(
        manager,
        engine,
    )
    with engine.begin() as conn:
        turn = message_deliveries.get_turn(conn, turn_id)
        assert turn is not None
        assert message_deliveries.cas_turn(
            conn,
            turn_id,
            expected_version=int(turn["version"]),
            expected_states=("active",),
            values={
                "control_mode": "stop_only",
                "control_state": "pending",
                "control_attempt_id": message_deliveries.new_attempt_id(),
            },
        )
    manager.RESTART_OWNER_RETIRE_RETRY_DELAYS = ()
    manager._retire_restart_owner = AsyncMock(
        return_value=retire_result(
            RestartOwnerRetireOutcome.UNKNOWN,
            reason="native_interrupt_timed_out",
        )
    )

    async def accept_pending_stop(_session_id: str, pending_turn_id: str) -> bool:
        with engine.begin() as conn:
            current = message_deliveries.get_turn(conn, pending_turn_id)
            assert current is not None
            assert message_deliveries.cas_turn(
                conn,
                pending_turn_id,
                expected_version=int(current["version"]),
                expected_states=("active",),
                values={
                    "control_state": "waiting_terminal",
                    "control_receipt_outcome": "accepted",
                },
            )
        return True

    manager._run_pending_interrupt = AsyncMock(side_effect=accept_pending_stop)
    manager._report_interrupted_turn = AsyncMock()

    assert asyncio.run(
        manager.recover_durable_delivery_state(
            "ses_fsm",
            service_restart=True,
        )
    ) == ["ses_fsm"]

    manager._run_pending_interrupt.assert_awaited_once_with("ses_fsm", turn_id)
    manager._report_interrupted_turn.assert_not_awaited()
    with engine.connect() as conn:
        owned = message_deliveries.get_turn(conn, turn_id)
        queued_row = message_deliveries.get_delivery(
            conn,
            str(queued.delivery_id),
        )
    checkpoint = SQLiteTurnResumeCheckpointStore(engine).get(turn_id)
    assert owned is not None and owned["state"] == "active"
    assert queued_row is not None and queued_row["state"] == "queued"
    assert checkpoint is not None and not checkpoint.get("manual_required")
    assert manager._retire_restart_owner.await_count == 2
    assert starts[-1][1] == "perform one effect"
