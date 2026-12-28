from __future__ import annotations

import asyncio
import json

from sqlalchemy import select

from core.restart_resume import restart_streak
from modules.agents.opencode.restart_resume import checkpoint as opencode_checkpoint
from storage import message_deliveries
from storage.models import runtime_records
from storage.turn_resume_checkpoints import (
    MAX_EFFECTS,
    SQLiteTurnResumeCheckpointStore,
    get_in_connection,
    restart_effects,
)
from tests.test_session_delivery_fsm import (  # noqa: F401
    _activate,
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
