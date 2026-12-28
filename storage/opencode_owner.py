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


def gate(conn: Connection, owner: dict[str, Any]) -> tuple[bool, bool]:
    """Under the delivery writer lock: block restore, and claim the first notice."""
    turn = deliveries.get_turn(conn, owner["turn"])
    if waiting(turn) or abandoned(conn, owner["native"]):
        return True, False
    if not turn or turn["backend"] != "opencode":
        return False, False
    if turn["state"] not in deliveries.TURN_OWNER_STATES:
        return True, False
    checkpoint = get_in_connection(conn, turn["id"]) or {}
    expected = checkpoint.get("native_turn_id")
    observed = native_id(owner["native"], owner["generation"])
    if (
        _matches_poll(_poll(conn, owner["native"]), owner)
        and observed
        and (not expected or expected == observed)
        and (not owner["attempt"] or owner["attempt"] == turn["start_attempt_id"])
    ):
        return False, False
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
