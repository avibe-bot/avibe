from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any, Mapping
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from config.v2_sessions import ActivePollInfo, SessionsStore
from core import restart_resume as restart_resume_mod
from core.restart_resume import OpenCodeOwnerIdentity, restart_streak
from core.session_turns import DeliveryRequest
from modules.agents.opencode import agent as opencode_agent_mod
from modules.agents.opencode.agent import OpenCodeAgent, _OpenCodeSteerState
from modules.agents.opencode.restart_resume import checkpoint as opencode_checkpoint
from modules.sessions_facade import SessionsFacade
from storage import message_deliveries
from storage.models import agent_sessions, runtime_records
from storage.sessions_service import SQLiteSessionsService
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


@pytest.mark.parametrize(
    "damaged_payload",
    [
        pytest.param("{", id="corrupt-json"),
        pytest.param(
            json.dumps(
                {
                    "version": 999,
                    "turn_id": "placeholder",
                    "session_id": "ses_fsm",
                    "backend": "codex",
                    "effects": [],
                }
            ),
            id="unsupported-version",
        ),
    ],
)
def test_optional_checkpoint_damage_is_repaired_without_a_retirement_fence(
    managers,
    damaged_payload: str,
) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    turn_id, _context_value = asyncio.run(_activate(manager))
    checkpoint = {
        "turn_id": turn_id,
        "session_id": "ses_fsm",
        "backend": "codex",
        "effects": [],
    }
    asyncio.run(manager.record_turn_resume_checkpoint(checkpoint))
    payload = damaged_payload.replace("placeholder", turn_id)
    with engine.begin() as conn:
        conn.execute(
            update(runtime_records)
            .where(runtime_records.c.record_type == "turn_resume_checkpoint")
            .where(runtime_records.c.record_key == turn_id)
            .values(payload_json=payload)
        )

    repaired = asyncio.run(manager.record_turn_resume_checkpoint(checkpoint))

    assert repaired["turn_id"] == turn_id
    assert SQLiteTurnResumeCheckpointStore(engine).get(turn_id) == repaired


def test_retirement_fence_keeps_damaged_checkpoint_from_progress_overwrite(
    managers,
) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    turn_id, _context_value = asyncio.run(_activate(manager))
    checkpoint = {
        "turn_id": turn_id,
        "session_id": "ses_fsm",
        "backend": "codex",
        "effects": [],
    }
    asyncio.run(manager.record_turn_resume_checkpoint(checkpoint))
    with engine.begin() as conn:
        conn.execute(
            update(runtime_records)
            .where(runtime_records.c.record_type == "turn_resume_checkpoint")
            .where(runtime_records.c.record_key == turn_id)
            .values(payload_json="{")
        )
        turn = message_deliveries.get_turn(conn, turn_id)
        assert turn is not None
        receipt = message_deliveries._start_receipt(turn)
        receipt["retirement_fenced_at"] = "2026-12-28T00:00:00+00:00"
        assert message_deliveries.cas_turn(
            conn,
            turn_id,
            expected_version=int(turn["version"]),
            expected_states=message_deliveries.TURN_OWNER_STATES,
            values={"start_receipt_json": json.dumps(receipt, sort_keys=True)},
        )

    with pytest.raises(
        ValueError,
        match="fenced retirement checkpoint cannot be replaced",
    ):
        asyncio.run(manager.record_turn_resume_checkpoint(checkpoint))
    with engine.connect() as conn:
        payload = conn.scalar(
            select(runtime_records.c.payload_json)
            .where(runtime_records.c.record_type == "turn_resume_checkpoint")
            .where(runtime_records.c.record_key == turn_id)
        )
    assert payload == "{"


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


def test_rejected_native_bind_keeps_the_existing_checkpoint_identity(
    managers,
) -> None:
    """A live identity that cannot bind keeps master settlement semantics and evidence."""

    manager, _other, engine, _engine_b, _starts = managers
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
    original_native_turn_id = "opencode:oc-original:generation-original"
    with engine.begin() as conn:
        turn = message_deliveries.get_turn(conn, turn_id)
        assert turn is not None
        bound = message_deliveries.bind_native_start(
            conn,
            turn_id,
            expected_version=int(turn["version"]),
            runtime_key="oc-original",
            runtime_turn_id=original_native_turn_id,
            native_turn_id=original_native_turn_id,
        )
        assert bound is not None
        assert message_deliveries.materialize_start_acceptance(
            conn,
            turn_id=turn_id,
            evidence={"kind": "native_start"},
        )
    asyncio.run(
        manager.record_turn_resume_checkpoint(
            {
                "turn_id": turn_id,
                "session_id": "ses_fsm",
                "backend": "opencode",
                "native_session_id": "oc-original",
                "native_turn_id": original_native_turn_id,
                "effects": [],
            }
        )
    )
    manager._active_identity = lambda _backend, _session, logical: (
        logical,
        "opencode:oc-different:generation-different",
    )

    assert asyncio.run(
        manager.recover_durable_delivery_state(
            "ses_fsm",
            service_restart=True,
        )
    ) == []

    with engine.connect() as conn:
        turn = message_deliveries.get_turn(conn, turn_id)
    checkpoint = SQLiteTurnResumeCheckpointStore(engine).get(turn_id)
    assert turn is not None and turn["state"] == "active"
    assert turn["native_turn_id"] == original_native_turn_id
    assert checkpoint is not None
    assert checkpoint["native_session_id"] == "oc-original"
    assert checkpoint["native_turn_id"] == original_native_turn_id


def test_opencode_owner_identity_survives_two_controller_restarts(
    managers,
) -> None:
    """MESSAGE-DELIVERY-353: Python tasks cannot change the durable owner."""

    manager, _other, engine, _engine_b, _starts = managers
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
                content="keep running across two restarts",
            ),
            context=context,
        )
    )
    assert admitted.turn_id is not None
    turn_id = admitted.turn_id
    owner = OpenCodeOwnerIdentity.create("oc-survivor", "generation-survivor")
    with engine.begin() as conn:
        turn = message_deliveries.get_turn(conn, turn_id)
        assert turn is not None
        bound = message_deliveries.bind_native_start(
            conn,
            turn_id,
            expected_version=int(turn["version"]),
            runtime_key=owner.native_session_id,
            runtime_turn_id=owner.native_turn_id,
            native_turn_id=owner.native_turn_id,
        )
        assert bound is not None
        assert message_deliveries.materialize_start_acceptance(
            conn,
            turn_id=turn_id,
            evidence={"kind": "native_start"},
        )
    poll = ActivePollInfo(
        opencode_session_id=owner.native_session_id,
        base_session_id="ses_fsm",
        channel_id="channel",
        thread_id="thread",
        settings_key="avibe::ses_fsm",
        working_path="/tmp/work",
        processing_indicator={
            "delivery_start_attempt_id": str(bound["start_attempt_id"]),
            "opencode_generation_id": owner.generation_id,
            "opencode_native_steering": {
                "target_session_id": "ses_fsm",
                "logical_turn_id": turn_id,
            },
        },
    )
    projected = opencode_checkpoint(poll)
    assert projected is not None
    asyncio.run(manager.record_turn_resume_checkpoint(projected))

    generation = SimpleNamespace(generation_id=owner.generation_id)
    first_state = _OpenCodeSteerState(
        task=object(),
        base_session_id="ses_fsm",
        target_session_id="ses_fsm",
        logical_turn_id=turn_id,
        native_session_id=owner.native_session_id,
        directory="/tmp/work",
        agent=None,
        model=None,
        reasoning_effort=None,
        system=None,
        baseline_message_ids=set(),
        generation=generation,
    )
    second_state = _OpenCodeSteerState(
        task=object(),
        base_session_id="ses_fsm",
        target_session_id="ses_fsm",
        logical_turn_id=turn_id,
        native_session_id=owner.native_session_id,
        directory="/tmp/work",
        agent=None,
        model=None,
        reasoning_effort=None,
        system=None,
        baseline_message_ids=set(),
        generation=generation,
    )
    assert first_state.task is not second_state.task
    assert first_state.owner_identity == second_state.owner_identity == owner

    manager._active_identity = lambda backend, session, logical: (
        (logical, first_state.native_turn_id)
        if backend == "opencode"
        and session == "ses_fsm"
        and logical == turn_id
        else None
    )
    assert asyncio.run(
        manager.recover_durable_delivery_state(
            "ses_fsm",
            service_restart=True,
        )
    ) == ["ses_fsm"]

    gate = manager._gate_opencode_restart_poll(
        {
            "logical_turn_id": turn_id,
            "native_session_id": owner.native_session_id,
            "generation_id": owner.generation_id,
            "native_turn_id": second_state.native_turn_id,
            "base_session_id": "ses_fsm",
            "working_path": "/tmp/work",
            "poll_owner": list(OpenCodeAgent._poll_owner(poll)),
            "start_attempt_id": str(bound["start_attempt_id"]),
            "completed_exact_attempt": False,
        }
    )
    assert gate["action"] == "restore"
    checkpoint = SQLiteTurnResumeCheckpointStore(engine).get(turn_id)
    assert checkpoint is not None
    assert checkpoint["native_turn_id"] == owner.native_turn_id
    assert checkpoint["native_generation_id"] == owner.generation_id
    assert "retirement" not in checkpoint


def test_optional_checkpoint_damage_cannot_roll_back_a_valid_native_rebind(
    managers,
    monkeypatch,
) -> None:
    manager, _other, engine, _engine_b, _starts = managers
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
    original_native_turn_id = "opencode:oc-original:generation-original"
    with engine.begin() as conn:
        turn = message_deliveries.get_turn(conn, turn_id)
        assert turn is not None
        bound = message_deliveries.bind_native_start(
            conn,
            turn_id,
            expected_version=int(turn["version"]),
            runtime_key="oc-original",
            runtime_turn_id=original_native_turn_id,
            native_turn_id=original_native_turn_id,
        )
        assert bound is not None
        assert message_deliveries.materialize_start_acceptance(
            conn,
            turn_id=turn_id,
            evidence={"kind": "native_start"},
        )
    store = SQLiteTurnResumeCheckpointStore(engine)
    checkpoint = store.upsert(
        {
            "turn_id": turn_id,
            "session_id": "ses_fsm",
            "backend": "opencode",
            "native_session_id": "oc-original",
            "native_turn_id": original_native_turn_id,
            "effects": [],
        }
    )
    with engine.begin() as conn:
        conn.execute(
            update(runtime_records)
            .where(
                runtime_records.c.record_type == "turn_resume_checkpoint",
                runtime_records.c.record_key == turn_id,
            )
            .values(
                payload_json=json.dumps(
                    {**checkpoint, "observed_effect_count": float("inf")}
                )
            )
        )

    second_native_turn_id = "opencode:oc-original:generation-second"
    manager._active_identity = lambda _backend, _session, logical: (
        logical,
        second_native_turn_id,
    )
    assert asyncio.run(
        manager.recover_durable_delivery_state("ses_fsm", service_restart=True)
    ) == ["ses_fsm"]

    with engine.connect() as conn:
        turn = message_deliveries.get_turn(conn, turn_id)
    checkpoint = store.get(turn_id)
    assert turn is not None
    assert turn["native_turn_id"] == second_native_turn_id
    assert checkpoint is not None
    assert checkpoint["native_turn_id"] == second_native_turn_id
    assert "observed_effect_count" not in checkpoint

    def fail_optional_evidence(*_args, **_kwargs):
        raise ValueError("damaged optional checkpoint")

    monkeypatch.setattr(
        restart_resume_mod,
        "upsert_in_connection",
        fail_optional_evidence,
    )
    third_native_turn_id = "opencode:oc-original:generation-third"
    manager._active_identity = lambda _backend, _session, logical: (
        logical,
        third_native_turn_id,
    )
    assert asyncio.run(
        manager.recover_durable_delivery_state("ses_fsm", service_restart=True)
    ) == ["ses_fsm"]

    with engine.connect() as conn:
        turn = message_deliveries.get_turn(conn, turn_id)
    checkpoint = store.get(turn_id)
    assert turn is not None
    assert turn["native_turn_id"] == third_native_turn_id
    assert checkpoint is not None
    assert checkpoint["native_turn_id"] == second_native_turn_id


@pytest.mark.parametrize(
    "changed_field",
    [
        pytest.param("base_session_id", id="base-session"),
        pytest.param("started_at", id="started-at"),
        pytest.param("generation_id", id="generation"),
        pytest.param("start_attempt_id", id="start-attempt"),
        pytest.param("logical_turn_id", id="logical-turn"),
    ],
)
def test_retirement_poll_owner_survives_sqlite_roundtrip_with_optional_fields(
    tmp_path,
    changed_field: str,
) -> None:
    """MESSAGE-DELIVERY-353: exact owner comparison has one durable normalization."""

    service = SQLiteSessionsService(tmp_path / "sessions.sqlite")
    assert service.delete_active_poll_if_owner(
        "oc-legacy",
        ("", "", "", "", ""),
    )
    poll = ActivePollInfo(
        opencode_session_id="oc-legacy",
        base_session_id="ses-legacy",
        channel_id="channel",
        thread_id="thread",
        settings_key="avibe::ses-legacy",
        working_path="/tmp/work",
        started_at=0.0,
        processing_indicator={
            "opencode_native_steering": {
                "logical_turn_id": "turn-legacy",
            },
        },
    )
    service.upsert_active_poll(poll)
    raw_owner = OpenCodeAgent._poll_owner(
        ActivePollInfo.from_dict(
            service.read_active_polls("oc-legacy")["oc-legacy"]
        )
    )
    store = SQLiteTurnResumeCheckpointStore(service.engine)
    store.upsert(
        {
            "turn_id": "turn-legacy",
            "session_id": "ses-legacy",
            "backend": "opencode",
            "effects": [],
            "retirement": {
                "state": "requested",
                "identity": {
                    "native_session_id": "oc-legacy",
                    "poll_owner": list(raw_owner),
                },
                "attempt": {"disposition": "pending"},
            },
        }
    )
    checkpoint = store.get("turn-legacy")
    assert checkpoint is not None
    durable_owner = checkpoint["retirement"]["identity"]["poll_owner"]

    assert service.delete_active_poll_if_owner("oc-legacy", durable_owner)
    assert service.read_active_polls("oc-legacy") == {}

    successor = ActivePollInfo(
        opencode_session_id="oc-legacy",
        base_session_id="ses-legacy",
        channel_id="channel",
        thread_id="thread",
        settings_key="avibe::ses-legacy",
        working_path="/tmp/work",
        started_at=0.0,
        processing_indicator={
            "opencode_native_steering": {
                "logical_turn_id": "turn-legacy",
            },
        },
    )
    if changed_field == "base_session_id":
        successor.base_session_id = "ses-successor"
    elif changed_field == "started_at":
        successor.started_at = 1.0
    elif changed_field == "generation_id":
        successor.processing_indicator["opencode_generation_id"] = (
            "generation-successor"
        )
    elif changed_field == "start_attempt_id":
        successor.processing_indicator["delivery_start_attempt_id"] = (
            "attempt-successor"
        )
    else:
        successor.processing_indicator["opencode_native_steering"][
            "logical_turn_id"
        ] = "turn-successor"
    service.upsert_active_poll(successor)
    assert not service.delete_active_poll_if_owner("oc-legacy", durable_owner)
    assert "oc-legacy" in service.read_active_polls("oc-legacy")
    service.close()


def test_sessions_facade_delegates_exact_poll_cleanup_once(tmp_path) -> None:
    """MESSAGE-DELIVERY-353: production wrappers add no owner comparison."""

    store = SessionsStore(tmp_path / "sessions.json")
    facade = SessionsFacade(store)
    store.state.active_polls["oc-owner"] = {
        "base_session_id": "different-cache-owner",
    }
    delegated = Mock(return_value=True)
    store._service.delete_active_poll_if_owner = delegated
    expected_owner = ("ses", "", "generation", "", "turn")

    assert facade.remove_active_poll_if_owner("oc-owner", expected_owner)

    delegated.assert_called_once_with(
        "oc-owner",
        expected_owner,
        stopped=False,
    )
    assert "oc-owner" not in store.state.active_polls
    store.close()


def test_active_retirement_uses_the_production_sessions_facade(
    tmp_path,
    monkeypatch,
) -> None:
    """MESSAGE-DELIVERY-353: active abort reads through the real facade."""

    store = SessionsStore(tmp_path / "sessions.json")
    facade = SessionsFacade(store)
    poll = ActivePollInfo(
        opencode_session_id="oc-owner",
        base_session_id="ses-owner",
        channel_id="channel",
        thread_id="thread",
        settings_key="avibe::ses-owner",
        working_path="/tmp/work",
        processing_indicator={
            "opencode_generation_id": "generation-owner",
            "opencode_native_steering": {
                "target_session_id": "ses-owner",
                "logical_turn_id": "turn-owner",
            },
        },
    )
    store.add_active_poll(poll)
    owner = OpenCodeOwnerIdentity.create(
        poll.opencode_session_id,
        poll.processing_indicator["opencode_generation_id"],
    )
    checkpoint = {
        "retirement": {
            "identity": {
                "logical_turn_id": "turn-owner",
                "native_session_id": owner.native_session_id,
                "native_turn_id": owner.native_turn_id,
                "generation_id": owner.generation_id,
                "base_session_id": "ses-owner",
                "working_path": poll.working_path,
                "poll_owner": list(OpenCodeAgent._poll_owner(poll)),
            },
        },
    }
    server = SimpleNamespace(
        abort_session=AsyncMock(return_value=True),
    )
    agent = OpenCodeAgent.__new__(OpenCodeAgent)
    agent.sessions = facade
    agent._ensure_adopted = AsyncMock()
    agent._runtime = SimpleNamespace(
        generation=lambda _generation_id: server,
    )
    monkeypatch.setattr(
        opencode_agent_mod,
        "other_runtimes_live_records",
        lambda: [],
    )
    before_abort = AsyncMock(return_value=True)

    receipt = asyncio.run(
        agent.retire_persisted_restart_owner(
            checkpoint,
            before_abort=before_abort,
        )
    )

    assert getattr(receipt.outcome, "value", receipt.outcome) == "unknown"
    assert receipt.reason == "native_interrupt_accepted_cleanup_pending"
    before_abort.assert_awaited_once()
    server.abort_session.assert_awaited_once_with(
        poll.opencode_session_id,
        poll.working_path,
    )
    store.close()


def test_passive_confirmation_uses_the_production_sessions_facade(
    tmp_path,
    monkeypatch,
) -> None:
    """MESSAGE-DELIVERY-353: the real facade completes exact owner cleanup."""

    store = SessionsStore(tmp_path / "sessions.json")
    facade = SessionsFacade(store)
    poll = ActivePollInfo(
        opencode_session_id="oc-owner",
        base_session_id="ses-owner",
        channel_id="channel",
        thread_id="thread",
        settings_key="avibe::ses-owner",
        working_path="/tmp/work",
        processing_indicator={
            "opencode_generation_id": "generation-owner",
            "opencode_native_steering": {
                "target_session_id": "ses-owner",
                "logical_turn_id": "turn-owner",
            },
        },
    )
    store.add_active_poll(poll)
    owner = OpenCodeOwnerIdentity.create(
        poll.opencode_session_id,
        poll.processing_indicator["opencode_generation_id"],
    )
    checkpoint_store = SQLiteTurnResumeCheckpointStore(store._service.engine)
    checkpoint_store.upsert(
        {
            "turn_id": "turn-owner",
            "session_id": "ses-owner",
            "backend": "opencode",
            "native_session_id": owner.native_session_id,
            "native_turn_id": owner.native_turn_id,
            "native_generation_id": owner.generation_id,
            "effects": [],
            "retirement": {
                "state": "requested",
                "identity": {
                    "logical_turn_id": "turn-owner",
                    "native_session_id": owner.native_session_id,
                    "native_turn_id": owner.native_turn_id,
                    "generation_id": owner.generation_id,
                    "base_session_id": "ses-owner",
                    "working_path": poll.working_path,
                    "poll_owner": list(OpenCodeAgent._poll_owner(poll)),
                },
                "attempt": {"disposition": "pending"},
            },
        }
    )
    checkpoint = checkpoint_store.get("turn-owner")
    assert checkpoint is not None

    agent = OpenCodeAgent.__new__(OpenCodeAgent)
    agent.sessions = facade
    agent._poll_loop = SimpleNamespace(remove_restored_ack=AsyncMock())
    agent._active_requests = {}
    agent._steering_states = {}
    agent._ensure_adopted = AsyncMock()
    agent._runtime = SimpleNamespace(
        retirement_generation=lambda _generation_id: ("gone", None)
    )
    monkeypatch.setattr(
        opencode_agent_mod,
        "other_runtimes_live_records",
        lambda: [],
    )

    receipt = asyncio.run(
        agent.confirm_persisted_restart_owner(checkpoint)
    )

    assert getattr(receipt.outcome, "value", receipt.outcome) == "retired"
    assert facade.get_active_poll(poll.opencode_session_id) is None
    store.close()


def _seed_foreign_retirement_fence(
    manager,
    engine,
    *,
    owner_runtime_id: str,
) -> tuple[str, dict[str, object]]:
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
                content="keep the exact retirement owner",
            ),
            context=context,
        )
    )
    assert admitted.turn_id is not None
    turn_id = admitted.turn_id
    SQLiteTurnResumeCheckpointStore(engine).upsert(
        {
            "turn_id": turn_id,
            "session_id": "ses_fsm",
            "backend": "opencode",
            "native_session_id": "oc-original",
            "native_turn_id": "opencode:oc-original:generation-original",
            "effects": [],
        }
    )
    poll = {
        "logical_turn_id": turn_id,
        "native_session_id": "oc-foreign",
        "generation_id": "generation-foreign",
        "native_turn_id": "opencode:oc-foreign:generation-foreign",
        "base_session_id": "ses_fsm",
        "working_path": "/tmp/work",
        "poll_owner": (
            "ses_fsm",
            1.0,
            "generation-foreign",
            None,
            turn_id,
        ),
    }
    manager._restart_retirement_runtime_id = lambda: owner_runtime_id
    result = manager._gate_opencode_restart_poll(poll)
    assert result["action"] == "fenced"
    return turn_id, poll


def test_proven_retirement_reports_failure_before_resuming_the_queue(
    managers,
) -> None:
    """MESSAGE-DELIVERY-353: failed retirement reports before queue resume."""

    manager, _restarted, engine, _engine_b, _starts = managers
    turn_id, _poll = _seed_foreign_retirement_fence(
        manager,
        engine,
        owner_runtime_id="desktop-current",
    )
    checkpoint = SQLiteTurnResumeCheckpointStore(engine).get(turn_id)
    with engine.connect() as conn:
        turn = message_deliveries.get_turn(conn, turn_id)
    assert checkpoint is not None
    assert turn is not None

    events: list[str] = []
    manager.accepted_agent_run_ids_for_turn = Mock(
        side_effect=lambda _turn_id: events.append("runs") or [],
    )
    manager._turn_origin_native_message_id = Mock(
        side_effect=lambda _turn_id: events.append("origin") or "native-message",
    )

    async def terminalize(*_args, **_kwargs):
        events.append("terminal")
        return {
            "changed": True,
            "successor_turn_id": "",
            "defer_queue_resume": False,
            "browser_wait_prompt": False,
        }

    async def report(*_args, **_kwargs):
        events.append("report")

    async def resume(*_args, **_kwargs):
        events.append("resume")

    manager._terminalize_durable_turn_async = AsyncMock(side_effect=terminalize)
    manager._report_interrupted_turn = AsyncMock(side_effect=report)
    manager._resume_post_terminal = AsyncMock(side_effect=resume)

    changed = asyncio.run(
        manager._settle_proven_restart_retirement(turn, checkpoint)
    )

    assert changed
    assert events == ["runs", "origin", "terminal", "report", "resume"]
    manager._report_interrupted_turn.assert_awaited_once_with(
        "ses_fsm",
        "native-message",
        turn_id,
        "opencode",
    )


def test_proven_retirement_stop_stays_silent_without_reading_failure_attribution(
    managers,
    monkeypatch,
) -> None:
    """MESSAGE-DELIVERY-353: an explicit Stop owns the terminal outcome."""

    manager, _restarted, engine, _engine_b, _starts = managers
    turn_id, _poll = _seed_foreign_retirement_fence(
        manager,
        engine,
        owner_runtime_id="desktop-current",
    )
    checkpoint = SQLiteTurnResumeCheckpointStore(engine).get(turn_id)
    with engine.connect() as conn:
        turn = message_deliveries.get_turn(conn, turn_id)
    assert checkpoint is not None
    assert turn is not None

    monkeypatch.setattr(
        message_deliveries,
        "pending_control_for_turn",
        lambda *_args, **_kwargs: {"mode": "stop"},
    )
    manager.accepted_agent_run_ids_for_turn = Mock(
        side_effect=AssertionError("Stop must not read Agent Run attribution"),
    )
    manager._turn_origin_native_message_id = Mock(
        side_effect=AssertionError("Stop must not read message attribution"),
    )
    manager._terminalize_durable_turn_async = AsyncMock(
        return_value={
            "changed": True,
            "successor_turn_id": "",
            "defer_queue_resume": True,
            "browser_wait_prompt": False,
        }
    )
    manager._report_interrupted_turn = AsyncMock()

    changed = asyncio.run(
        manager._settle_proven_restart_retirement(turn, checkpoint)
    )

    assert changed
    manager._terminalize_durable_turn_async.assert_awaited_once()
    assert manager._terminalize_durable_turn_async.await_args.args[1] == "canceled"
    manager.accepted_agent_run_ids_for_turn.assert_not_called()
    manager._turn_origin_native_message_id.assert_not_called()
    manager._report_interrupted_turn.assert_not_awaited()


def test_proven_retirement_agent_run_owner_suppresses_duplicate_failure_report(
    managers,
) -> None:
    """MESSAGE-DELIVERY-353: an owning Agent Run reports its own failure."""

    manager, _restarted, engine, _engine_b, _starts = managers
    turn_id, _poll = _seed_foreign_retirement_fence(
        manager,
        engine,
        owner_runtime_id="desktop-current",
    )
    checkpoint = SQLiteTurnResumeCheckpointStore(engine).get(turn_id)
    with engine.connect() as conn:
        turn = message_deliveries.get_turn(conn, turn_id)
    assert checkpoint is not None
    assert turn is not None

    manager.accepted_agent_run_ids_for_turn = Mock(return_value=["run-1"])
    manager._turn_origin_native_message_id = Mock(
        side_effect=AssertionError("Run-owned failures do not need IM attribution"),
    )
    manager._terminalize_durable_turn_async = AsyncMock(
        return_value={
            "changed": True,
            "successor_turn_id": "",
            "defer_queue_resume": True,
            "browser_wait_prompt": False,
        }
    )
    manager._report_interrupted_turn = AsyncMock()

    changed = asyncio.run(
        manager._settle_proven_restart_retirement(turn, checkpoint)
    )

    assert changed
    manager.accepted_agent_run_ids_for_turn.assert_called_once_with(turn_id)
    manager._turn_origin_native_message_id.assert_not_called()
    manager._report_interrupted_turn.assert_not_awaited()


def test_retirement_fence_precedes_legacy_not_active_recovery(
    managers,
) -> None:
    """MESSAGE-DELIVERY-354: not_active is intent until exact proof exists."""

    manager, restarted, engine, _engine_b, _starts = managers
    turn_id, _poll = _seed_foreign_retirement_fence(
        manager,
        engine,
        owner_runtime_id="desktop-current",
    )
    with engine.begin() as conn:
        turn = message_deliveries.get_turn(conn, turn_id)
        assert turn is not None
        assert message_deliveries.cas_turn(
            conn,
            turn_id,
            expected_version=int(turn["version"]),
            expected_states=message_deliveries.TURN_OWNER_STATES,
            values={
                "control_mode": "stop_only",
                "control_state": "waiting_terminal",
                "control_receipt_outcome": "not_active",
            },
        )

    ensured: list[tuple[str, bool]] = []
    restarted._gate_opencode_restart_poll = lambda _poll: {
        "action": "fenced",
        "turn_id": turn_id,
        "abort": False,
    }
    restarted._ensure_restart_retirement_task = (
        lambda observed_turn_id, *, active_abort=False: ensured.append(
            (observed_turn_id, active_abort)
        )
    )

    asyncio.run(
        restarted.recover_durable_delivery_state(
            "ses_fsm",
            service_restart=True,
        )
    )

    with engine.connect() as conn:
        turn = message_deliveries.get_turn(conn, turn_id)
    assert turn is not None
    assert turn["state"] in message_deliveries.TURN_OWNER_STATES
    assert ensured == [(turn_id, False)]


def test_backend_refresh_does_not_settle_a_fenced_retirement_turn(
    managers,
) -> None:
    """MESSAGE-DELIVERY-354: refresh leaves proof-gated retirement to its owner."""

    manager, restarted, engine, _engine_b, _starts = managers
    turn_id, _poll = _seed_foreign_retirement_fence(
        manager,
        engine,
        owner_runtime_id="desktop-current",
    )
    ensured: list[tuple[str, bool]] = []
    restarted._ensure_restart_retirement_task = (
        lambda observed_turn_id, *, active_abort=False: ensured.append(
            (observed_turn_id, active_abort)
        )
    )

    released = asyncio.run(
        restarted.release_for_backend_refresh(
            backend="opencode",
            base_session_ids={"ses_fsm"},
        )
    )

    with engine.connect() as conn:
        turn = message_deliveries.get_turn(conn, turn_id)
    assert released == 0
    assert turn is not None
    assert turn["state"] in message_deliveries.TURN_OWNER_STATES
    assert ensured == [(turn_id, False)]


def test_foreign_retirement_owner_does_not_claim_restart_budget_or_abort(
    managers,
    monkeypatch,
) -> None:
    """MESSAGE-DELIVERY-354: ownership is checked before the shared restart claim."""

    manager, foreign_manager, engine, engine_b, _starts = managers
    import core.restart_resume as restart_resume

    monkeypatch.setattr(restart_resume, "PROCESS_TOKEN", "process-foreign")
    turn_id, poll = _seed_foreign_retirement_fence(
        foreign_manager,
        engine_b,
        owner_runtime_id="desktop-other",
    )
    with engine.connect() as conn:
        before = message_deliveries.get_turn(conn, turn_id)
    assert before is not None

    monkeypatch.setattr(restart_resume, "PROCESS_TOKEN", "process-current")
    manager._restart_retirement_runtime_id = lambda: "desktop-current"
    manager._restart_retirement_foreign_records = lambda: [
        {
            "desktop_runtime_id": "desktop-other",
            "generation_id": "unrelated-live-generation",
        }
    ]
    result = manager._gate_opencode_restart_poll(poll)

    assert result["action"] == "foreign"
    assert result["abort"] is False
    with engine.connect() as conn:
        after = message_deliveries.get_turn(conn, turn_id)
    assert after is not None
    before_receipt = json.loads(before["start_receipt_json"])
    after_receipt = json.loads(after["start_receipt_json"])
    assert after_receipt.get("restart_streak", 0) == before_receipt.get(
        "restart_streak",
        0,
    )
    checkpoint = SQLiteTurnResumeCheckpointStore(engine).get(turn_id)
    assert checkpoint is not None
    assert checkpoint["retirement"]["attempt"]["last_process"] == "process-foreign"

    manager._restart_retirement_foreign_records = lambda: []
    takeover = manager._gate_opencode_restart_poll(poll)
    repeated = manager._gate_opencode_restart_poll(poll)
    assert takeover["action"] == repeated["action"] == "fenced"
    with engine.connect() as conn:
        claimed = message_deliveries.get_turn(conn, turn_id)
    assert claimed is not None
    claimed_receipt = json.loads(claimed["start_receipt_json"])
    assert claimed_receipt["restart_streak"] == (
        before_receipt.get("restart_streak", 0) + 1
    )


@pytest.mark.parametrize(
    ("invoke_native_callback", "next_runtime_may_abort"),
    [
        pytest.param(False, True, id="precondition-failed-before-native-call"),
        pytest.param(True, False, id="native-call-may-have-started"),
    ],
)
def test_abort_invocation_callback_controls_durable_cross_restart_retry(
    managers,
    monkeypatch,
    invoke_native_callback: bool,
    next_runtime_may_abort: bool,
) -> None:
    """MESSAGE-DELIVERY-353: pending can retry; durable unknown cannot abort again."""

    manager, first_runtime, engine, engine_b, _starts = managers
    import core.restart_resume as restart_resume

    monkeypatch.setattr(restart_resume, "PROCESS_TOKEN", "process-first")
    turn_id, poll = _seed_foreign_retirement_fence(
        first_runtime,
        engine_b,
        owner_runtime_id="desktop-first",
    )
    checkpoint = SQLiteTurnResumeCheckpointStore(engine).get(turn_id)
    assert checkpoint is not None
    assert checkpoint["retirement"]["attempt"]["disposition"] == "pending"
    expected_identity = checkpoint["retirement"]["identity"]

    if invoke_native_callback:
        assert first_runtime._claim_restart_abort_invocation(
            turn_id,
            expected_identity,
        )
        checkpoint = SQLiteTurnResumeCheckpointStore(engine).get(turn_id)
        assert checkpoint is not None
        assert checkpoint["retirement"]["attempt"]["disposition"] == "unknown"

    monkeypatch.setattr(restart_resume, "PROCESS_TOKEN", "process-next")
    manager._restart_retirement_runtime_id = lambda: "desktop-next"
    manager._restart_retirement_foreign_records = lambda: []
    resumed = manager._gate_opencode_restart_poll(poll)

    assert resumed["action"] == "fenced"
    assert resumed["abort"] is next_runtime_may_abort
    with engine.connect() as conn:
        turn = message_deliveries.get_turn(conn, turn_id)
    assert turn is not None
    assert json.loads(turn["start_receipt_json"])["restart_streak"] == 2


@pytest.mark.parametrize(
    "rejection_case",
    [
        pytest.param("second-call", id="second-call"),
        pytest.param("last-process-changed", id="last-process-changed"),
        pytest.param("identity-changed", id="identity-changed"),
        pytest.param("turn-terminal", id="turn-terminal"),
    ],
)
def test_abort_invocation_claim_revalidates_process_identity_and_turn_owner(
    managers,
    monkeypatch,
    rejection_case: str,
) -> None:
    """MESSAGE-DELIVERY-353: the callback is the one per-process abort CAS."""

    manager, first_runtime, engine, engine_b, _starts = managers
    import core.restart_resume as restart_resume

    monkeypatch.setattr(restart_resume, "PROCESS_TOKEN", "process-first")
    turn_id, _poll = _seed_foreign_retirement_fence(
        first_runtime,
        engine_b,
        owner_runtime_id="desktop-first",
    )
    store = SQLiteTurnResumeCheckpointStore(engine)
    checkpoint = store.get(turn_id)
    assert checkpoint is not None
    expected_identity = checkpoint["retirement"]["identity"]
    if rejection_case == "second-call":
        assert first_runtime._claim_restart_abort_invocation(
            turn_id,
            expected_identity,
        )
    elif rejection_case in {"last-process-changed", "identity-changed"}:
        retirement = dict(checkpoint["retirement"])
        if rejection_case == "last-process-changed":
            retirement["attempt"] = {
                **retirement["attempt"],
                "last_process": "another-process",
            }
        else:
            retirement["identity"] = {
                **retirement["identity"],
                "generation_id": "generation-rebound",
            }
        with engine.begin() as conn:
            conn.execute(
                update(runtime_records)
                .where(
                    runtime_records.c.record_type == "turn_resume_checkpoint",
                    runtime_records.c.record_key == turn_id,
                )
                .values(
                    payload_json=json.dumps(
                        {**checkpoint, "retirement": retirement}
                    )
                )
            )
    else:
        with engine.begin() as conn:
            assert message_deliveries.terminalize_turn(
                conn,
                turn_id,
                outcome="canceled",
                settled_by="test",
                evidence_kind="test",
            )["changed"]

    assert (
        first_runtime._claim_restart_abort_invocation(
            turn_id,
            expected_identity,
        )
        is False
    )


def test_refused_abort_retries_only_in_a_later_runtime_process(
    managers,
    monkeypatch,
) -> None:
    """MESSAGE-DELIVERY-353: refused is retryable once per later Runtime."""

    manager, first_runtime, engine, engine_b, _starts = managers
    import core.restart_resume as restart_resume

    monkeypatch.setattr(restart_resume, "PROCESS_TOKEN", "process-first")
    turn_id, poll = _seed_foreign_retirement_fence(
        first_runtime,
        engine_b,
        owner_runtime_id="desktop-first",
    )
    store = SQLiteTurnResumeCheckpointStore(engine)
    checkpoint = store.get(turn_id)
    assert checkpoint is not None
    retirement = dict(checkpoint["retirement"])
    retirement["attempt"] = {
        **retirement["attempt"],
        "disposition": "refused",
    }
    store.upsert({**checkpoint, "retirement": retirement})

    same_runtime = first_runtime._gate_opencode_restart_poll(poll)
    assert same_runtime["action"] == "fenced"
    assert same_runtime["abort"] is False

    monkeypatch.setattr(restart_resume, "PROCESS_TOKEN", "process-next")
    manager._restart_retirement_runtime_id = lambda: "desktop-next"
    manager._restart_retirement_foreign_records = lambda: []
    next_runtime = manager._gate_opencode_restart_poll(poll)
    repeated = manager._gate_opencode_restart_poll(poll)
    assert next_runtime["abort"] is True
    assert repeated["abort"] is False


@pytest.mark.parametrize(
    "busy_stage",
    [
        "snapshot",
        "manual_claim",
        "pending_control",
        "disposition_update",
        "proven_write",
        "turn_cas",
    ],
)
def test_passive_retirement_retries_after_one_database_busy_error(
    managers,
    monkeypatch,
    busy_stage: str,
) -> None:
    """MESSAGE-DELIVERY-354: every DB touch retries and settles exactly once."""

    manager, _other, _engine, _engine_b, _starts = managers
    manager.RESTART_OWNER_PASSIVE_DELAYS = (0.001,)
    turn_id = "turn-busy-once"
    state = {"value": "requested"}
    failed: set[str] = set()
    settled: list[str] = []

    def maybe_busy(stage: str) -> None:
        if busy_stage == stage and stage not in failed:
            failed.add(stage)
            raise OperationalError(
                stage,
                {},
                RuntimeError("database is locked"),
            )

    def checkpoint() -> dict[str, object]:
        return {
            "turn_id": turn_id,
            "session_id": "ses_fsm",
            "backend": "opencode",
            "effects": [],
            "retirement": {
                "state": state["value"],
                "identity": {"logical_turn_id": turn_id},
                "attempt": {
                    "last_process": "process-test",
                    "disposition": "unknown",
                },
            },
        }

    def snapshot(_turn_id: str):
        maybe_busy("snapshot")
        if state["value"] == "terminal":
            return None
        return (
            {"id": turn_id, "session_id": "ses_fsm", "state": "active"},
            checkpoint(),
            "valid",
        )

    def claim_manual(_turn_id: str, *, force: bool = False) -> bool:
        del force
        maybe_busy("manual_claim")
        return False

    def pending_control(*_args, **_kwargs):
        maybe_busy("pending_control")
        return None

    def update(_turn_id: str, _receipt) -> bool:
        maybe_busy("disposition_update")
        return True

    def mark_proven(
        _turn_id: str,
        _checkpoint: dict[str, object],
        *,
        read_status: str,
        reason: str | None,
    ) -> bool:
        del read_status, reason
        maybe_busy("proven_write")
        state["value"] = "proven"
        return True

    async def settle(_turn, _checkpoint) -> bool:
        maybe_busy("turn_cas")
        settled.append(turn_id)
        state["value"] = "terminal"
        return True

    manager._restart_retirement_snapshot = snapshot
    manager._claim_restart_retirement_manual = claim_manual
    manager._restart_retirement_pending_control = pending_control
    manager._update_restart_retirement = update
    manager._mark_restart_retirement_proven = mark_proven
    manager._settle_proven_restart_retirement = settle
    monkeypatch.setattr(message_deliveries, "pending_control_for_turn", pending_control)
    manager._restart_retirement_abort_pending = (
        {turn_id} if busy_stage == "disposition_update" else set()
    )
    manager._restart_retirement_tasks = {}
    abort = AsyncMock(
        return_value=SimpleNamespace(
            outcome="unknown",
            reason="native_interrupt_timed_out",
            details={"abort_invoked": True},
        )
    )
    confirm = AsyncMock(
        side_effect=(
            [
                SimpleNamespace(
                    outcome="unknown",
                    reason="native_owner_still_active",
                    details={},
                ),
                SimpleNamespace(
                    outcome="retired",
                    reason="native_owner_confirmed_gone",
                    details={},
                ),
            ]
            if busy_stage == "disposition_update"
            else None
        ),
        return_value=SimpleNamespace(
            outcome="retired",
            reason="native_owner_confirmed_gone",
            details={},
        ),
    )
    manager.controller.agent_service = SimpleNamespace(
        agents={
            "opencode": SimpleNamespace(
                retire_persisted_restart_owner=abort,
                confirm_persisted_restart_owner=confirm,
            )
        }
    )
    manager._report_interrupted_turn = AsyncMock()

    async def run_with_timeout() -> None:
        await asyncio.wait_for(
            manager._run_restart_retirement(turn_id),
            timeout=1,
        )

    asyncio.run(run_with_timeout())

    assert failed == {busy_stage}
    assert settled == [turn_id]
    assert abort.await_count == (1 if busy_stage == "disposition_update" else 0)


def test_pending_abort_retries_in_process_without_spending_force_stop_claim(
    managers,
    monkeypatch,
) -> None:
    """MESSAGE-DELIVERY-353: preflight retry remains active until native abort."""

    manager, _other, _engine, _engine_b, _starts = managers
    manager.RESTART_OWNER_PASSIVE_DELAYS = (0.001,)
    turn_id = "turn-retry-preflight"
    state = {"value": "requested"}
    settled: list[str] = []
    force_stop_claims: list[str] = []
    update_attempts = 0

    def checkpoint() -> dict[str, object]:
        return {
            "turn_id": turn_id,
            "session_id": "ses_fsm",
            "backend": "opencode",
            "effects": [],
            "retirement": {
                "state": state["value"],
                "identity": {"logical_turn_id": turn_id},
                "attempt": {
                    "last_process": "process-test",
                    "disposition": "pending",
                },
            },
        }

    def snapshot(_turn_id: str):
        if state["value"] == "terminal":
            return None
        return (
            {"id": turn_id, "session_id": "ses_fsm", "state": "active"},
            checkpoint(),
            "valid",
        )

    def mark_proven(
        _turn_id: str,
        _checkpoint: dict[str, object],
        *,
        read_status: str,
        reason: str | None,
    ) -> bool:
        del read_status, reason
        state["value"] = "proven"
        return True

    async def settle(_turn, _checkpoint) -> bool:
        settled.append(turn_id)
        state["value"] = "terminal"
        return True

    def claim_force_stop(
        observed_turn_id: str,
        expected_identity: Mapping[str, Any],
    ) -> bool:
        force_stop_claims.append(observed_turn_id)
        assert expected_identity == {"logical_turn_id": turn_id}
        return True

    def update_retirement(_turn_id: str, _observation) -> bool:
        nonlocal update_attempts
        update_attempts += 1
        if update_attempts == 1:
            raise OperationalError(
                "BEGIN IMMEDIATE",
                {},
                RuntimeError("database is locked"),
            )
        return True

    manager._restart_retirement_snapshot = snapshot
    manager._claim_restart_retirement_manual = lambda *_args, **_kwargs: False
    manager._claim_restart_retirement_force_stop = claim_force_stop
    manager._update_restart_retirement = update_retirement
    manager._mark_restart_retirement_proven = mark_proven
    manager._settle_proven_restart_retirement = settle
    monkeypatch.setattr(
        message_deliveries,
        "pending_control_for_turn",
        lambda *_args, **_kwargs: {"mode": "stop_only"},
    )
    manager._restart_retirement_abort_pending = {turn_id}
    manager._restart_retirement_tasks = {}
    abort = AsyncMock(
        side_effect=[
            SimpleNamespace(
                outcome="unknown",
                reason="active_poll_unreadable",
                details={"abort_invoked": False},
            ),
            SimpleNamespace(
                outcome="unknown",
                reason="native_interrupt_timed_out",
                details={"abort_invoked": True},
            ),
        ]
    )
    confirm_results = iter(
        [
            SimpleNamespace(
                outcome="unknown",
                reason="native_owner_still_active",
                details={},
            ),
            SimpleNamespace(
                outcome="unknown",
                reason="native_owner_still_active",
                details={},
            ),
            SimpleNamespace(
                outcome="retired",
                reason="native_owner_confirmed_gone",
                details={},
            ),
        ]
    )

    async def confirm_owner(
        _checkpoint,
        *,
        allow_force_stop: bool,
        before_force_stop=None,
    ):
        result = next(confirm_results)
        if allow_force_stop:
            assert callable(before_force_stop)
            assert await before_force_stop()
        else:
            assert before_force_stop is None
        return result

    confirm = AsyncMock(side_effect=confirm_owner)
    manager.controller.agent_service = SimpleNamespace(
        agents={
            "opencode": SimpleNamespace(
                retire_persisted_restart_owner=abort,
                confirm_persisted_restart_owner=confirm,
            )
        }
    )
    manager._report_interrupted_turn = AsyncMock()

    asyncio.run(
        asyncio.wait_for(
            manager._run_restart_retirement(turn_id),
            timeout=1,
        )
    )

    assert abort.await_count == 2
    assert confirm.await_count == 3
    confirm_checkpoint = confirm.await_args_list[-1].args[0]
    assert confirm_checkpoint["turn_id"] == turn_id
    assert confirm.await_args_list[0].kwargs == {"allow_force_stop": False}
    assert confirm.await_args_list[1].kwargs == {"allow_force_stop": False}
    assert confirm.await_args_list[2].kwargs["allow_force_stop"] is True
    assert callable(confirm.await_args_list[2].kwargs["before_force_stop"])
    assert force_stop_claims == [turn_id]
    assert update_attempts == 3
    assert settled == [turn_id]


def test_active_abort_yields_to_dead_generation_proof_in_the_same_process(
    managers,
    monkeypatch,
) -> None:
    """MESSAGE-DELIVERY-353: proof remains available before an abort is invoked."""

    manager, _other, _engine, _engine_b, _starts = managers
    manager.RESTART_OWNER_PASSIVE_DELAYS = (0.001,)
    turn_id = "turn-dead-before-abort"
    state = {"value": "requested"}
    settled: list[str] = []

    def checkpoint() -> dict[str, object]:
        return {
            "turn_id": turn_id,
            "session_id": "ses_fsm",
            "backend": "opencode",
            "effects": [],
            "retirement": {
                "state": state["value"],
                "identity": {"logical_turn_id": turn_id},
                "attempt": {
                    "last_process": "process-test",
                    "disposition": "pending",
                },
            },
        }

    def snapshot(_turn_id: str):
        if state["value"] == "terminal":
            return None
        return (
            {"id": turn_id, "session_id": "ses_fsm", "state": "active"},
            checkpoint(),
            "valid",
        )

    def mark_proven(
        _turn_id: str,
        _checkpoint: dict[str, object],
        *,
        read_status: str,
        reason: str | None,
    ) -> bool:
        del read_status, reason
        state["value"] = "proven"
        return True

    async def settle(_turn, _checkpoint) -> bool:
        settled.append(turn_id)
        state["value"] = "terminal"
        return True

    manager._restart_retirement_snapshot = snapshot
    manager._claim_restart_retirement_manual = lambda *_args, **_kwargs: False
    manager._update_restart_retirement = lambda *_args, **_kwargs: True
    manager._mark_restart_retirement_proven = mark_proven
    manager._settle_proven_restart_retirement = settle
    monkeypatch.setattr(
        message_deliveries,
        "pending_control_for_turn",
        lambda *_args, **_kwargs: None,
    )
    manager._restart_retirement_abort_pending = {turn_id}
    manager._restart_retirement_tasks = {}
    abort = AsyncMock(
        return_value=SimpleNamespace(
            outcome="unknown",
            reason="original_generation_lost_before_abort",
            details={"abort_invoked": False},
        )
    )
    confirm = AsyncMock(
        side_effect=[
            SimpleNamespace(
                outcome="unknown",
                reason="native_owner_still_active",
                details={},
            ),
            SimpleNamespace(
                outcome="retired",
                reason="original_generation_confirmed_gone",
                details={},
            ),
        ]
    )
    manager.controller.agent_service = SimpleNamespace(
        agents={
            "opencode": SimpleNamespace(
                retire_persisted_restart_owner=abort,
                confirm_persisted_restart_owner=confirm,
            )
        }
    )
    manager._report_interrupted_turn = AsyncMock()

    asyncio.run(
        asyncio.wait_for(
            manager._run_restart_retirement(turn_id),
            timeout=1,
        )
    )

    abort.assert_awaited_once()
    assert confirm.await_count == 2
    assert all(
        call.kwargs == {"allow_force_stop": False}
        for call in confirm.await_args_list
    )
    assert settled == [turn_id]


def test_running_passive_retirement_consumes_later_abort_authorization(
    managers,
    monkeypatch,
) -> None:
    """MESSAGE-DELIVERY-353: a live worker consumes a later gate authorization."""

    manager, _other, _engine, _engine_b, _starts = managers
    manager.RESTART_OWNER_PASSIVE_DELAYS = (0.001,)
    turn_id = "turn-late-abort-authorization"
    state = {"value": "requested"}

    def checkpoint() -> dict[str, object]:
        return {
            "turn_id": turn_id,
            "session_id": "ses_fsm",
            "backend": "opencode",
            "effects": [],
            "retirement": {
                "state": state["value"],
                "identity": {"logical_turn_id": turn_id},
                "attempt": {
                    "last_process": "process-test",
                    "disposition": "pending",
                },
            },
        }

    def snapshot(_turn_id: str):
        if state["value"] == "terminal":
            return None
        return (
            {"id": turn_id, "session_id": "ses_fsm", "state": "active"},
            checkpoint(),
            "valid",
        )

    manager._restart_retirement_snapshot = snapshot
    manager._claim_restart_retirement_manual = lambda *_args, **_kwargs: False
    manager._update_restart_retirement = lambda *_args, **_kwargs: True
    monkeypatch.setattr(
        message_deliveries,
        "pending_control_for_turn",
        lambda *_args, **_kwargs: None,
    )
    manager._restart_retirement_abort_pending = set()
    manager._restart_retirement_tasks = {}
    first_confirmation_started = asyncio.Event()
    release_first_confirmation = asyncio.Event()
    confirmation_count = 0

    async def confirm_owner(
        _checkpoint,
        *,
        allow_force_stop: bool,
        before_force_stop=None,
    ):
        nonlocal confirmation_count
        confirmation_count += 1
        assert not allow_force_stop
        assert before_force_stop is None
        if confirmation_count == 1:
            first_confirmation_started.set()
            await release_first_confirmation.wait()
            return SimpleNamespace(
                outcome="unknown",
                reason="native_status_unreadable",
                details={},
            )
        return SimpleNamespace(
            outcome="unknown",
            reason="native_owner_still_active",
            details={},
        )

    async def retire_owner(*_args, **_kwargs):
        state["value"] = "terminal"
        return SimpleNamespace(
            outcome="unknown",
            reason="native_interrupt_timed_out",
            details={"abort_invoked": True},
        )

    abort = AsyncMock(side_effect=retire_owner)
    manager.controller.agent_service = SimpleNamespace(
        agents={
            "opencode": SimpleNamespace(
                retire_persisted_restart_owner=abort,
                confirm_persisted_restart_owner=confirm_owner,
            )
        }
    )
    manager._report_interrupted_turn = AsyncMock()

    async def exercise() -> None:
        manager._ensure_restart_retirement_task(turn_id)
        worker = manager._restart_retirement_tasks[turn_id]
        await first_confirmation_started.wait()
        manager._ensure_restart_retirement_task(turn_id, active_abort=True)
        assert manager._restart_retirement_tasks[turn_id] is worker
        release_first_confirmation.set()
        await asyncio.wait_for(worker, timeout=1)

    asyncio.run(exercise())

    abort.assert_awaited_once()
    assert confirmation_count == 2
    assert turn_id not in manager._restart_retirement_abort_pending


def test_active_abort_waits_when_confirmation_does_not_prove_a_live_owner(
    managers,
    monkeypatch,
) -> None:
    """MESSAGE-DELIVERY-353: unreadable proof cannot authorize native abort."""

    manager, _other, _engine, _engine_b, _starts = managers
    manager.RESTART_OWNER_PASSIVE_DELAYS = (0.001,)
    turn_id = "turn-unreadable-before-abort"
    state = {"value": "requested"}
    settled: list[str] = []

    def checkpoint() -> dict[str, object]:
        return {
            "turn_id": turn_id,
            "session_id": "ses_fsm",
            "backend": "opencode",
            "effects": [],
            "retirement": {
                "state": state["value"],
                "identity": {"logical_turn_id": turn_id},
                "attempt": {
                    "last_process": "process-test",
                    "disposition": "pending",
                },
            },
        }

    def snapshot(_turn_id: str):
        if state["value"] == "terminal":
            return None
        return (
            {"id": turn_id, "session_id": "ses_fsm", "state": "active"},
            checkpoint(),
            "valid",
        )

    def mark_proven(
        _turn_id: str,
        _checkpoint: dict[str, object],
        *,
        read_status: str,
        reason: str | None,
    ) -> bool:
        del read_status, reason
        state["value"] = "proven"
        return True

    async def settle(_turn, _checkpoint) -> bool:
        settled.append(turn_id)
        state["value"] = "terminal"
        return True

    manager._restart_retirement_snapshot = snapshot
    manager._claim_restart_retirement_manual = lambda *_args, **_kwargs: False
    manager._update_restart_retirement = lambda *_args, **_kwargs: True
    manager._mark_restart_retirement_proven = mark_proven
    manager._settle_proven_restart_retirement = settle
    monkeypatch.setattr(
        message_deliveries,
        "pending_control_for_turn",
        lambda *_args, **_kwargs: None,
    )
    manager._restart_retirement_abort_pending = {turn_id}
    manager._restart_retirement_tasks = {}
    abort = AsyncMock()
    confirm = AsyncMock(
        side_effect=[
            SimpleNamespace(
                outcome="unknown",
                reason="native_status_unreadable",
                details={},
            ),
            SimpleNamespace(
                outcome="retired",
                reason="original_generation_confirmed_gone",
                details={},
            ),
        ]
    )
    manager.controller.agent_service = SimpleNamespace(
        agents={
            "opencode": SimpleNamespace(
                retire_persisted_restart_owner=abort,
                confirm_persisted_restart_owner=confirm,
            )
        }
    )
    manager._report_interrupted_turn = AsyncMock()

    asyncio.run(
        asyncio.wait_for(
            manager._run_restart_retirement(turn_id),
            timeout=1,
        )
    )

    abort.assert_not_awaited()
    assert confirm.await_count == 2
    assert all(
        call.kwargs == {"allow_force_stop": False}
        for call in confirm.await_args_list
    )
    assert settled == [turn_id]
