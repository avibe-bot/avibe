"""Shared policy for settling a Turn an Avibe restart cut.

The Turn keeps its identity, accepted start, Deliveries, and Runs. This module
only decides and records recovery evidence; the Turn owner
(``core.session_turns``) writes. Backend adapters still own proof that their
native execution is safe to reattach or continue.
"""

from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.engine import Connection

from storage import agent_transcript, message_deliveries as deliveries
from storage.background import normalize_run_status
from storage.models import agent_runs, agent_sessions, agents
from storage.turn_resume_checkpoints import get_in_connection, upsert_in_connection

logger = logging.getLogger(__name__)

#: The restart that would be the third in a row to cut a Turn with no committed model
#: response in between falls back to the restart notice.
RESTART_RESUME_LIMIT = 3
#: This process: a restart is counted once, however often its recovery retries.
PROCESS_TOKEN = secrets.token_hex(8)
#: Whether the Avibe before this one went away as it started the Model Hub engine. Then no Turn is to blame for it. Such an
#: engine is soon given up and not started for long stretches, so a Turn that does take Avibe down is still counted.
engine_took_avibe_down = False
_PENDING_CONTROL_STATES = frozenset({"pending", "interrupting", "waiting_terminal", "reconciling"})

Plan = Literal["wait", "rerun", "unavailable"]
Disposition = Literal[
    "continue_native",
    "wait",
    "unavailable",
]


@dataclass(frozen=True)
class RestartResumeDecision:
    """One backend-neutral startup decision for an existing logical Turn."""

    disposition: Disposition
    reason: str


class RestartResumeCoordinator:
    """Choose recovery without taking ownership away from the durable Turn."""

    def record_reattached_identity(
        self,
        conn: Connection,
        turn: dict[str, Any],
        native_turn_id: str,
        native_session_id: str,
    ) -> None:
        backend = str(turn.get("backend") or "")
        if backend != "opencode":
            return
        try:
            with conn.begin_nested():
                checkpoint = get_in_connection(conn, str(turn["id"]))
                upsert_in_connection(
                    conn,
                    {
                        **(checkpoint or {}),
                        "turn_id": str(turn["id"]),
                        "session_id": str(turn["session_id"]),
                        "backend": backend,
                        "resume_kind": "attach_existing_poll",
                        "native_session_id": native_session_id,
                        "native_turn_id": native_turn_id,
                        "effects": (checkpoint or {}).get("effects", []),
                    },
                )
        except Exception:
            logger.warning(
                "Failed to record optional restart-resume evidence for Turn %s",
                turn["id"],
                exc_info=True,
            )

    def lost_runtime(
        self,
        conn: Connection,
        turn: dict[str, Any],
    ) -> RestartResumeDecision:
        if turn.get("backend") not in deliveries.RESTART_BACKENDS:
            return RestartResumeDecision("unavailable", "backend_has_no_lost_runtime_adapter")
        plan = restart_resume_plan(conn, turn)
        if plan == "rerun":
            return RestartResumeDecision("continue_native", "resume_from_committed_transcript")
        if plan == "wait":
            return RestartResumeDecision("wait", "accepted_steer_not_materialized")
        return RestartResumeDecision("unavailable", "restart_resume_not_eligible")


def restart_line(steps: tuple[str, ...] | None, at: datetime, running: frozenset[str] | None = frozenset()) -> str:
    from core.agent_input import format_harness_time

    fact = "Avibe stopped and cut this work off" + (" between two steps" if steps == () else "")
    fact += f"; it is back since {format_harness_time(at)}."
    if steps is None:
        fact += " Which step was running then is not known: a command may have taken effect."
    elif steps:
        if running and any(steps.count(name) != 1 for name in running):
            running = None
        for live in (False, True):
            group = [name for name in steps if (running is not None and name in running) == live]
            if len(group) == 1:
                verb = "is still running" if live else "was running then"
                fact += f" {group[0]} {verb}; it may have taken effect even if it is marked as aborted."
            elif group:
                names = ", ".join(group[:-1]) + " and " + group[-1]
                verb = "are still running" if live else "were running then"
                fact += f" {names} {verb}; they may have taken effect even if they are marked as aborted."
    if running is None and steps is not None:
        fact += " A command may still be running."
    return f"[Harness: {fact} This is not a new request: the work goes on from here]"


def restart_streak(conn: Connection, turn: dict[str, Any]) -> tuple[int, int | None]:
    """The restarts in a row that have cut ``turn``, this one included, and the response mark.

    The mark is the context sequence of the Session's last committed model response.
    A response committed since the previous restart resets the streak to this one.
    """
    previous = deliveries.restart_receipt(turn)
    streak = int(previous.get("restart_streak") or 0)
    response_mark = previous.get("restart_response_seq")
    if streak and previous.get("restart_process") == PROCESS_TOKEN:
        # This process already counted this restart (its recovery is being retried).
        return streak, response_mark
    if turn.get("backend", "vibey") == "vibey":
        responded = agent_transcript.last_response(conn, str(turn["session_id"]))
        response_seq = responded.context_seq if responded is not None else None
    else:
        response_seq = deliveries.native_response_count(conn, turn)
    if streak and response_mark != response_seq:
        streak = 0
    return streak + (0 if engine_took_avibe_down else 1), response_seq


def _turn_runs(conn: Connection, turn_id: str) -> list[tuple[str, bool, bool]]:
    """``(run_id, live, cancel_requested)`` for each Run the Turn's accepted Deliveries own."""
    run_ids = deliveries.accepted_agent_run_ids_for_turn(conn, turn_id)
    if not run_ids:
        return []
    rows = conn.execute(
        select(agent_runs.c.id, agent_runs.c.status, agent_runs.c.cancel_requested).where(
            agent_runs.c.id.in_(run_ids)
        )
    ).mappings()
    return [
        (str(row["id"]), normalize_run_status(row["status"]) in {"queued", "running"}, bool(row["cancel_requested"]))
        for row in rows
    ]


def stop_requested(conn: Connection, turn: dict[str, Any]) -> bool:
    """Whether a stop was asked of ``turn`` and is not yet settled: a Stop or replacement
    control, or a cancel of one of its live Runs.

    The one rule for a Turn a restart cut: it never reruns, and T2 ends its surviving
    command, as the stop would have, instead of handing it to a Watch.
    """
    if turn.get("control_mode") or turn.get("control_state") in _PENDING_CONTROL_STATES:
        return True
    return any(live and cancel for _run_id, live, cancel in _turn_runs(conn, str(turn["id"])))


def _initial_run_ended(conn: Connection, turn_id: str) -> bool:
    """Whether a Run the Turn started for has ended.

    The runner refuses to dispatch a Turn whose initial Run already ended
    (``_turn_has_terminal_run``), so such a Turn keeps the notice instead.
    """
    runs = _turn_runs(conn, turn_id)
    if not runs:
        return False
    initial = {
        run_id
        for delivery in deliveries.initial_deliveries_for_turn(conn, turn_id)
        for run_id in deliveries.agent_run_ids_for_delivery(conn, delivery)
    }
    return any(not live and run_id in initial for run_id, live, _cancel in runs)


def restart_resume_plan(conn: Connection, turn: dict[str, Any]) -> Plan:
    """How recovery settles an accepted Turn a restart cut.

    ``"unavailable"``: it keeps the restart notice (start not accepted, Stop or
    replacement requested, a Run cancelled or already ended, Session archived or
    system, Agent or native route unavailable, or the loop bound reached). Decided first: a steer still
    unsettled then settles against the ended Turn, as before a rerun existed.
    ``"wait"``: a Turn that would rerun has a steer still unsettled (its receipt could
    not be materialized yet); it stays open and recovery retries, so the steer joins
    the Turn before it reruns.
    ``"rerun"``: the Turn reruns in place from its committed transcript. One whose
    final response was committed ends there, as its live run would have. So does one that a Stop met after
    its work was done (``core.closing_slip``).
    """
    from core.closing_slip import came_back

    backend = turn.get("backend")
    if (
        backend not in deliveries.RESTART_BACKENDS
        or turn.get("state") != "active"
        or turn.get("start_receipt_outcome") != "accepted"
    ):
        return "unavailable"
    session = conn.execute(
        select(agent_sessions.c.status, agent_sessions.c.visibility, agent_sessions.c.agent_backend,
               agent_sessions.c.agent_id, agent_sessions.c.native_session_id, agent_sessions.c.workdir).where(
            agent_sessions.c.id == turn["session_id"]
        )
    ).mappings().one_or_none()
    if (
        session is None
        or session["status"] != "active"
        or session["visibility"] == "system"
        or session["agent_backend"] != backend
        or (stop_requested(conn, turn) and (backend != "vibey" or came_back(conn, str(turn["session_id"]), str(turn["id"])) is None))
        or _initial_run_ended(conn, str(turn["id"]))
    ):
        return "unavailable"
    if backend != "vibey":
        route = deliveries.recorded_execution(turn)
        if backend == "claude" and (not route.get("claude_input") or not route.get("claude_writer")
                                    or not route.get("permission_mode") or not isinstance(route.get("disallowed_tools"), list)):
            return "unavailable"
        if (not all(isinstance(route.get(key), str) and route[key].strip() for key in ("agent_id", "model", "cwd", "thread_id"))
                or route.get("channel") not in ("direct", "native_cli", "hub")
                or session["agent_id"] != route["agent_id"]
                or session["native_session_id"] != route["thread_id"]
                or (session["workdir"] and session["workdir"] != route["cwd"])
                or not conn.scalar(select(agents.c.id).where(
                    agents.c.id == session["agent_id"], agents.c.enabled == 1,
                    agents.c.archived_at.is_(None), agents.c.backend == backend,
                ))
                or deliveries.native_restart_superseded(conn, turn)):
            return "unavailable"
    dispatch = resume_dispatch(conn, turn)
    if dispatch and resume_dispatch_ready(turn, dispatch):
        # Rotation already charged this restart. Losing a process with no
        # successor dispatch does not cut another execution.
        streak = int(deliveries.restart_receipt(turn).get("restart_streak") or 0)
    else:
        streak, _ = restart_streak(conn, turn)
    if streak >= RESTART_RESUME_LIMIT:
        return "unavailable"
    if deliveries.turn_has_unresolved_steer(conn, str(turn["id"])):
        return "wait"
    return "rerun"


RESUME_DISPATCH = "vibey_resume_dispatch"


def resume_dispatch(conn: Connection, turn: dict[str, Any]) -> dict[str, Any] | None:
    checkpoint = get_in_connection(conn, str(turn["id"]))
    receipt = (checkpoint or {}).get(RESUME_DISPATCH)
    return receipt if isinstance(receipt, dict) else None


def resume_dispatch_identity(turn: dict[str, Any]) -> list[Any]:
    return [turn.get(key) for key in ("start_attempt_id", "runtime_key", "runtime_turn_id", "native_turn_id")]


def record_resume_dispatch(conn: Connection, turn: dict[str, Any], receipt: dict[str, Any]) -> None:
    upsert_in_connection(conn, {
        "turn_id": turn["id"], "session_id": turn["session_id"], "backend": turn["backend"], RESUME_DISPATCH: receipt,
    })


def resume_dispatch_ready(turn: dict[str, Any], receipt: dict[str, Any]) -> bool:
    return receipt.get("phase") == "ready" and receipt.get("owner") == resume_dispatch_identity(turn)
