"""A stopped or broken Turn is history. Only its projection can remain outstanding."""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Connection, Engine

from core.agent_input import format_harness_time
from core.input_admission import HarnessFact
from storage import message_deliveries as store
from storage.optional_step import StepFailed, optional_step
from storage.agent_session_rows import reserve_write_lock
from storage.context_boundary import latest as latest_return
from storage.models import session_turns, state_meta

Row = dict[str, Any]
#: How ``AgentService`` names a backend it found dead in the middle of a Turn.
BACKEND_EXITED = "backend_runtime_exited_before_terminal"


def fact(at: str) -> HarnessFact:
    stamp = format_harness_time(datetime.fromisoformat(at.replace("Z", "+00:00")).astimezone())
    return HarnessFact(f"[Stopped by the person at {stamp}, before this Turn finished.]", display_key=None)


def cut_cause(evidence: Row) -> str | None:
    """What a backend proved about an ending that no one asked for."""
    known = evidence.get("output_provenance") or {}
    if known.get("process_ended") is True or str(evidence.get("terminal_error") or "").startswith(BACKEND_EXITED):
        return "process_ended"
    return "connection_lost" if known.get("connection_lost") is True else None


def _line(turn: Row, ending: Row) -> str:
    if ending["cause"] == "person_stop":
        return fact(ending["at"]).model_text
    stamp = format_harness_time(datetime.fromisoformat(ending["at"].replace("Z", "+00:00")).astimezone())
    if ending["cause"] == "connection_lost":
        return f"[The connection to the model was lost at {stamp}, before this Turn finished.]"
    from modules.agents.catalog import display_name_for_backend
    from storage.configured_assistants import configured_id

    name = "assistant" if configured_id(turn["backend"]) else display_name_for_backend(turn["backend"])
    return f"[The {name} process ended at {stamp}, before this Turn finished.]"


def _spoken(conn: Connection, turn: Row | None) -> bool:
    """The input that starts ``turn`` already says how the last one ended: a carry, a quota wait, most Retries."""
    return turn is not None and any(
        store.is_quota_row(row) or store.turn_carry(row)
        or store.failure_retry_binding(row) and (row["dispatch_text"] or "").strip() != "continue"
        for row in store.initial_deliveries_for_turn(conn, turn["id"])
    )


def _key(session_id: str) -> str:
    return f"pending_stop:{session_id}"


def _pending(conn: Connection, session_id: str) -> Row:
    value = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == _key(session_id)))
    try:
        record = json.loads(value) if value else None
    except (ValueError, TypeError, RecursionError):
        return {}
    if not isinstance(record, dict) or not isinstance(record.get("turn_id"), str):
        return {}
    return record


def clear(conn: Connection, session_id: str) -> None:
    conn.execute(state_meta.delete().where(state_meta.c.key == _key(session_id)))


_LAST_ACCEPTED = (
    select(session_turns.c.id)
    .where(session_turns.c.start_receipt_outcome == "accepted")
    .order_by(session_turns.c.started_at.desc(), session_turns.c.id.desc()).limit(1)
)


def _branch(conn: Connection, sid: str) -> str | None:
    # A return, including one to the same saved version, starts a new branch.
    boundary = latest_return(conn, [(sid, None)])
    return boundary.event_id if boundary else None


def record(conn: Connection, turn: Row) -> None:
    """Inside the winning terminal transaction. Keep a pointer, never a second copy of history."""
    sid = turn["session_id"]
    evidence = json.loads(turn["terminal_evidence_json"])
    stopped = (evidence.get("ending") or {}).get("cause") == "person_stop"
    if turn["backend"] == "vibey":
        from storage.agent_transcript import append_shown_half, append_stop_fact

        if not stopped:  # A Stop leaves the person no half, so the model gets none to continue.
            try:
                with optional_step(conn):
                    append_shown_half(conn, turn)
            except StepFailed:
                # The line on how it ended must not go with the half.
                logging.getLogger(__name__).warning("Could not keep the half answer for Turn=%s", turn["id"])
        elif append_stop_fact(conn, turn, fact(turn["terminal_at"]).model_text):
            return
    if not stopped and "cut" not in evidence:
        return
    pointer = {"turn_id": turn["id"], "backend": turn["backend"], "branch": _branch(conn, sid)}
    values = dict(value_json=json.dumps(pointer), updated_at=turn["terminal_at"])
    conn.execute(insert(state_meta).values(key=_key(sid), **values).on_conflict_do_update(index_elements=["key"], set_=values))


#: The quiet word a reader sees where a person's Stop ended a Turn. The row holds no sentence: each page words it
#: in its reader's language. ``vibe/message_types.json`` does not list it yet, so no page, search, Inbox or push reads it.
STOPPED_TYPE = "turn_stopped"


def mark(conn: Connection, turn: Row, inputs: list[Row]) -> None:
    """Leave one row where the Turn ended, inside the winning terminal transaction.

    A partner that speaks by sending tells what happens to it in its main chat only, whatever rooms the Turn had.
    For any other, that chat has other readers than a private topic, and a Turn that took a topic's input leaves none.
    """
    speaks = json.loads(turn["terminal_evidence_json"]).get("speaks_by_send") is True
    if not speaks and any(row["id"].startswith(store.TOPIC_INPUT) for row in inputs):
        return
    from storage import messages_service

    # Not ``turn_id``: readers of a Turn's own rows look that key up without asking for a type.
    messages_service.append(
        conn, scope_id=None, session_id=turn["session_id"], platform="avibe", author="system", source="system",
        message_type=STOPPED_TYPE, metadata={"stopped_turn_id": turn["id"]}, read_on_insert=True,
    )


def _source(conn: Connection, sid: str, pending: Row) -> Row | None:
    # Neither the same Session nor the same backend proves that the stopped
    # Turn still ends its history after recovery.
    # Exclude later accepted work, not no-writes or the current starting Turn.
    if (pending.get("branch") != _branch(conn, sid)
            or conn.scalar(_LAST_ACCEPTED.where(session_turns.c.session_id == sid)) != pending["turn_id"]):
        return None
    turn = store.get_turn(conn, pending["turn_id"])
    if not turn or turn["session_id"] != sid or turn["backend"] != pending["backend"]:
        return None
    evidence = json.loads(turn["terminal_evidence_json"])
    for key, causes in (("ending", ("person_stop",)), ("cut", ("connection_lost", "process_ended"))):
        ending = evidence.get(key)
        if any(ending == {"cause": cause, "at": turn["terminal_at"], "turn_id": turn["id"]} for cause in causes):
            return {**turn, "line": _line(turn, ending), "asked": key == "ending"}
    return None


def finish_vibey(engine: Engine, session_id: str, *, starting: bool) -> None:
    """After T2 and T3, before any successor input. The ordinary read path takes no writer lock."""
    from storage.agent_transcript import append_stop_fact

    with engine.connect() as conn:
        if _pending(conn, session_id).get("backend") != "vibey":
            return
    with engine.begin() as conn:
        reserve_write_lock(conn)
        pending = _pending(conn, session_id)
        if pending.get("backend") != "vibey":
            return
        try:
            with optional_step(conn):
                turn = _source(conn, session_id, pending)
                if turn and not turn["asked"]:
                    # Its line waits for the next input, which may say it itself.
                    if not starting:
                        return
                    if _spoken(conn, store.active_turn(conn, session_id)):
                        turn = None
                if turn and not append_stop_fact(conn, turn, turn["line"], tools_settled=True):
                    # Startup T2 can precede steer reconciliation. Retry at the
                    # next admission, never after the successor's real input.
                    if not starting:
                        return
                    logging.getLogger(__name__).warning("Stop context still outstanding for Turn=%s", turn["id"])
        except StepFailed:
            logging.getLogger(__name__).warning("Could not project pending Stop for Session=%s", session_id)
        clear(conn, session_id)


def native_context(engine: Engine, session_id: str, turn_id: str, backend: str) -> str | None:
    """Bind the prefix to this exact start. A no-write can bind it again; an unknown write cannot."""
    with engine.connect() as conn:
        if _pending(conn, session_id).get("backend") != backend:
            return None
    with engine.begin() as conn:
        reserve_write_lock(conn)
        pending = _pending(conn, session_id)
        successor = store.get_turn(conn, turn_id)
        if (not successor or successor["state"] != "starting"
                or successor["session_id"] != session_id
                or successor["backend"] != backend or pending.get("backend") != backend):
            return None
        turn = _source(conn, session_id, pending)
        if not turn or not turn["asked"] and _spoken(conn, successor):
            clear(conn, session_id)
            return None
        bound = pending.get("successor")
        if bound and bound != turn_id:
            prior = store.get_turn(conn, bound)
            if not prior or prior["terminal_outcome"] != "not_written":
                return None
        pending.update(successor=turn_id, attempt=successor["start_attempt_id"])
        conn.execute(state_meta.update().where(state_meta.c.key == _key(session_id)).values(
            value_json=json.dumps(pending), updated_at=store.turn_now_iso(),
        ))
        return turn["line"]


def accepted(conn: Connection, turn: Row) -> None:
    try:
        with optional_step(conn):
            pending = _pending(conn, turn["session_id"])
            if pending.get("successor") == turn["id"] and pending.get("attempt") == turn["start_attempt_id"]:
                clear(conn, turn["session_id"])
    except StepFailed:
        logging.getLogger(__name__).warning("Could not clear Stop context for Turn=%s", turn["id"])
