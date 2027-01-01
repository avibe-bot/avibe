"""Durable OpenCode owner identity and the release boundary for refused restores."""

import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.engine import Connection

from config.json_time import utc_now_iso
from storage import message_deliveries as deliveries
from storage.agent_session_rows import encode_session_value
from storage.models import agent_sessions, runtime_records
from storage.turn_resume_checkpoints import get_in_connection


ABANDONED = "opencode_abandoned_session"


def native_id(session: str, generation: str | None) -> str:
    return f"opencode:{session}:{generation}" if session and generation else ""


def poll_owner(poll: dict[str, Any]) -> dict[str, Any]:
    snapshot = poll.get("processing_indicator") or {}
    steering = snapshot.get("opencode_native_steering") or {}
    return {
        "native": poll["opencode_session_id"],
        "generation": snapshot.get("opencode_generation_id") or "",
        "turn": steering.get("logical_turn_id") or "",
        "attempt": snapshot.get("delivery_start_attempt_id") or "",
        **({"wire_attempt": snapshot["opencode_attempt"]} if "opencode_attempt" in snapshot else {}),
        "base": poll["base_session_id"],
        "started": poll.get("started_at", 0),
        "protocol": snapshot.get("opencode_protocol") or "v1",
        "directory": poll["working_path"],
    }


def waiting(turn: dict[str, Any] | None) -> dict[str, Any] | None:
    if turn and turn["backend"] == "opencode" and turn["state"] in deliveries.TURN_OWNER_STATES:
        return deliveries._start_receipt(turn).get("opencode_owner_wait")
    return None


def reusable(native: str):
    return (
        ~select(runtime_records.c.id)
        .where(
            runtime_records.c.record_type == ABANDONED,
            runtime_records.c.record_key == native,
        )
        .exists()
    )


def abandoned(conn: Connection, native: str) -> bool:
    return not conn.scalar(select(reusable(native)))


def _poll(conn: Connection, native: str):
    return conn.execute(
        select(runtime_records.c.id, runtime_records.c.payload_json).where(
            runtime_records.c.record_type == "active_poll",
            runtime_records.c.record_key == native,
        )
    ).first()


def gate(conn: Connection, owner: dict[str, Any], *, write: bool = True) -> tuple[bool, bool]:
    """Only a new mismatch needs the writer. Recheck it under that lock."""
    turn = deliveries.get_turn(conn, owner["turn"])
    if waiting(turn):
        return True, not deliveries._start_receipt(turn).get("opencode_wait_notified")
    if abandoned(conn, owner["native"]):
        return True, False
    if not turn or turn["backend"] != "opencode":
        return False, False
    if turn["state"] not in deliveries.TURN_OWNER_STATES:
        return True, False
    checkpoint = get_in_connection(conn, turn["id"]) or {}
    expected = checkpoint.get("native_turn_id")
    observed = native_id(owner["native"], owner["generation"])
    # #6753 used id(task), a decimal process-local number, in this position.
    prefix = f"opencode:{owner['native']}:"
    if isinstance(expected, str) and expected.startswith(prefix) and expected[len(prefix):].isdecimal():
        expected = None
    if (
        matches_poll(conn, owner)
        and observed
        and (not expected or expected == observed)
        and (not owner["attempt"] or owner["attempt"] == turn["start_attempt_id"])
    ):
        return False, False
    if not write:
        return True, False
    receipt = deliveries._start_receipt(turn)
    receipt["opencode_owner_wait"] = owner
    values = {"start_receipt_json": json.dumps(receipt, sort_keys=True)}
    if turn["state"] == "starting" and not turn["start_receipt_outcome"]:
        values["start_receipt_outcome"] = "unknown"
    saved = deliveries.cas_turn(
        conn,
        turn["id"],
        expected_version=turn["version"],
        expected_states=deliveries.TURN_OWNER_STATES,
        values=values,
    )
    return True, saved is not None


def owns_cut(conn: Connection, turn: dict[str, Any], owner: dict[str, Any], interrupted: str | None) -> bool:
    """Poll, accepted execution and checkpoint must name one generation."""
    route = deliveries.recorded_execution(turn)
    checkpoint = get_in_connection(conn, turn["id"]) or {}
    native = native_id(owner["native"], owner["generation"])
    return bool(
        native and turn["backend"] == "opencode" and turn["id"] == owner["turn"]
        and turn["start_attempt_id"] == owner["attempt"] and not waiting(turn)
        and interrupted == checkpoint.get("native_turn_id") == native
        and checkpoint.get("native_session_id") == route.get("thread_id") == owner["native"]
        and route.get("opencode_generation") == owner["generation"]
        and route.get("opencode_attempt") == owner.get("wire_attempt", owner["attempt"])
        and not deliveries.acp_result_recorded(conn, turn)
        and route.get("opencode_protocol") == owner["protocol"] and route.get("cwd") == owner["directory"]
        and not abandoned(conn, owner["native"]) and matches_poll(conn, owner)
    )


def mark_notified(conn: Connection, turn_id: str) -> None:
    turn = deliveries.get_turn(conn, turn_id)
    if not waiting(turn):
        return
    receipt = deliveries._start_receipt(turn)
    receipt["opencode_wait_notified"] = True
    deliveries.cas_turn(
        conn, turn_id, expected_version=turn["version"], expected_states=deliveries.TURN_OWNER_STATES,
        values={"start_receipt_json": json.dumps(receipt, sort_keys=True)},
    )


def matches_poll(conn: Connection, owner: dict[str, Any]) -> bool:
    return _matches_poll(_poll(conn, owner["native"]), owner)


def _matches_poll(row, owner: dict[str, Any]) -> bool:
    if not row:
        return False
    try:
        return poll_owner(json.loads(row.payload_json)) == owner
    except (ValueError, TypeError, KeyError, AttributeError):
        return False


def release(conn: Connection, owner: dict[str, Any], *, isolate: bool) -> bool:
    """Run in the terminal transaction, before any successor can be claimed."""
    native = owner["native"]
    row = _poll(conn, native)
    if _matches_poll(row, owner):
        conn.execute(
            runtime_records.delete().where(
                runtime_records.c.id == row.id,
                runtime_records.c.payload_json == row.payload_json,
            )
        )
    elif not isolate:
        return False
    if isolate:
        now = utc_now_iso()
        if not abandoned(conn, native):
            conn.execute(
                runtime_records.insert().values(
                    id=f"runtime::{ABANDONED}::{native}",
                    record_type=ABANDONED,
                    record_key=native,
                    payload_json=json.dumps({"turn": owner["turn"]}),
                    created_at=now,
                    updated_at=now,
                )
            )
        conn.execute(
            agent_sessions.update()
            .where(
                agent_sessions.c.agent_backend == "opencode",
                agent_sessions.c.native_session_id == encode_session_value(native),
            )
            .values(native_session_id="", updated_at=now)
        )
    return True
