from __future__ import annotations

import asyncio
import json

from sqlalchemy import select, update

from core import restart_resume as restart_resume_mod
from core.restart_resume import restart_streak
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
                    {
                        "id": "part-streaming-push",
                        "callID": "call-streaming-push",
                        "type": "tool",
                        "tool": "shell",
                        "state": {
                            "status": "running",
                            "input": "git push origin streaming-feature",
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
    assert effects["call-streaming-push"]["state"] == "started"
    assert effects["call-streaming-push"]["risk"] == "external_high"
    restart_states = {
        item["native_call_id"]: item["state"] for item in restart_effects(projected)
    }
    assert restart_states == {
        "call-write": "started_unknown",
        "call-push": "committed_success",
        "call-streaming-push": "started_unknown",
    }


def test_checkpoint_skips_non_object_effects_across_write_read_and_merge(
    managers,
) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    turn_id, _context_value = asyncio.run(_activate(manager))
    store = SQLiteTurnResumeCheckpointStore(engine)
    base = {
        "turn_id": turn_id,
        "session_id": "ses_fsm",
        "backend": "opencode",
    }
    first = {
        "effect_id": "call-1",
        "tool": "shell",
        "state": "started",
        "risk": "local_change",
    }
    saved = store.upsert({**base, "effects": ["broken", 17, None, first]})
    assert saved["effects"] == [first]

    second = {
        "effect_id": "call-2",
        "tool": "write",
        "state": "committed_success",
        "risk": "local_change",
    }
    malformed_persisted = {
        **saved,
        "effects": ["broken-persisted", {"unexpected": "shape"}, first, second],
    }
    with engine.begin() as conn:
        conn.execute(
            update(runtime_records)
            .where(
                runtime_records.c.record_type == "turn_resume_checkpoint",
                runtime_records.c.record_key == turn_id,
            )
            .values(payload_json=json.dumps(malformed_persisted))
        )

    decoded = store.get(turn_id)
    assert decoded is not None
    assert decoded["effects"] == [first, second]

    third = {
        "effect_id": "call-3",
        "tool": "read",
        "state": "committed_success",
        "risk": "read_only",
    }
    merged = store.upsert({**base, "effects": [False, third]})
    assert merged["effects"] == [first, second, third]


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
    monkeypatch,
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
        # It only waited for an engine that took Avibe down when it was tried: no Turn is to blame for that.
        monkeypatch.setattr("core.restart_resume.engine_took_avibe_down", True)
        assert restart_streak(conn, turn)[0] == 2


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
