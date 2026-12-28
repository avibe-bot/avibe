from __future__ import annotations

import asyncio

from modules.agents.opencode.restart_resume import checkpoint as opencode_checkpoint
from storage import message_deliveries
from storage.turn_resume_checkpoints import (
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
