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
from typing import Any, Callable, Literal

from sqlalchemy import select
from sqlalchemy.engine import Connection

from storage import agent_transcript, message_deliveries as deliveries
from storage.background import normalize_run_status
from storage.models import agent_runs, agent_sessions
from storage.turn_resume_checkpoints import get_in_connection, upsert_in_connection

logger = logging.getLogger(__name__)

#: The restart that would be the third in a row to cut a Turn with no committed model
#: response in between falls back to the restart notice.
RESTART_RESUME_LIMIT = 3
#: This process: a restart is counted once, however often its recovery retries.
PROCESS_TOKEN = secrets.token_hex(8)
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
        if turn.get("backend") != "vibey":
            return RestartResumeDecision("unavailable", "backend_has_no_lost_runtime_adapter")
        plan = restart_resume_plan(conn, turn)
        if plan == "rerun":
            return RestartResumeDecision("continue_native", "resume_from_committed_transcript")
        if plan == "wait":
            return RestartResumeDecision("wait", "accepted_steer_not_materialized")
        return RestartResumeDecision("unavailable", "vibey_resume_not_eligible")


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
    responded = agent_transcript.last_response(conn, str(turn["session_id"]))
    response_seq = responded.context_seq if responded is not None else None
    if streak and response_mark != response_seq:
        streak = 0
    return streak + 1, response_seq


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
    """How recovery settles an accepted Vibey Turn a restart cut.

    ``"unavailable"``: it keeps the restart notice (start not accepted, Stop or
    replacement requested, a Run cancelled or already ended, Session archived or
    system, Agent off Vibey, or the loop bound reached). Decided first: a steer still
    unsettled then settles against the ended Turn, as before a rerun existed.
    ``"wait"``: a Turn that would rerun has a steer still unsettled (its receipt could
    not be materialized yet); it stays open and recovery retries, so the steer joins
    the Turn before it reruns.
    ``"rerun"``: the Turn reruns in place from its committed transcript. One whose
    final response was committed ends there, as its live run would have. So does one that a Stop met after
    its work was done (``core.closing_slip``).
    """
    from core.closing_slip import came_back

    if (
        turn.get("backend") != "vibey"
        or turn.get("state") != "active"
        or turn.get("start_receipt_outcome") != "accepted"
    ):
        return "unavailable"
    session = conn.execute(
        select(agent_sessions.c.status, agent_sessions.c.visibility, agent_sessions.c.agent_backend).where(
            agent_sessions.c.id == turn["session_id"]
        )
    ).mappings().one_or_none()
    if (
        session is None
        or session["status"] != "active"
        or session["visibility"] == "system"
        or session["agent_backend"] != "vibey"
        or (stop_requested(conn, turn) and came_back(conn, str(turn["session_id"]), str(turn["id"])) is None)
        or _initial_run_ended(conn, str(turn["id"]))
    ):
        return "unavailable"
    cut = managed_cut(conn, turn)
    if cut and cut.get("phase") == "ready" and managed_cut_allows_resume(turn, cut):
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


MANAGED_CUT = "managed_restart_cut"


def managed_cut(conn: Connection, turn: dict[str, Any]) -> dict[str, Any] | None:
    checkpoint = get_in_connection(conn, str(turn["id"]))
    cut = (checkpoint or {}).get(MANAGED_CUT)
    return cut if isinstance(cut, dict) else None


def managed_cut_identity(turn: dict[str, Any]) -> list[Any]:
    return [turn.get(key) for key in ("start_attempt_id", "runtime_key", "runtime_turn_id", "native_turn_id")]


def record_managed_cut(conn: Connection, turn: dict[str, Any], cut: dict[str, Any] | None) -> None:
    upsert_in_connection(conn, {
        "turn_id": turn["id"], "session_id": turn["session_id"], "backend": "vibey", MANAGED_CUT: cut,
    })


def managed_cut_allows_resume(turn: dict[str, Any], cut: dict[str, Any]) -> bool:
    return cut.get("phase") in ("joined", "ready") and cut.get("owner") == managed_cut_identity(turn)


def managed_start_held(conn: Connection, turn: dict[str, Any]) -> bool:
    """A managed cutoff left an unproved initial start; no fresh dispatch may take it."""
    return turn["backend"] == "vibey" and turn["state"] == "starting" and managed_cut(conn, turn) is not None


def transcript_is_safe_to_continue(
    conn: Connection, turn: dict[str, Any], *, verify_shell: Callable[..., bool] | None = None,
) -> bool:
    """Only committed outcomes, including actual exits with no surviving owned job.

    The old owner verifies shell identity and group disappearance before writing
    its joined receipt. Recovery rechecks the transcript, not old or reused PIDs.
    An ordinary Watch handoff, synthetic result, or an open call is not proof.
    """
    from core.agent_core.agent.recovery import RECOVERED
    from core.agent_core.harness.projection import open_tool_calls
    from core.agent_core.messages import AssistantMessage, ToolResultMessage
    from core.agent_core.tools.base import CallInstance

    rows = agent_transcript.turn_context_entries(conn, str(turn["session_id"]), str(turn["id"]))
    if open_tool_calls(rows):
        return False
    calls: dict[str, CallInstance] = {}
    for row in rows:
        if isinstance(row.message, AssistantMessage):
            calls.update({call.id: CallInstance(row.session_id, row.row_id, row.context_seq, call.id)
                          for call in row.message.tool_calls})
        if row.kind != "tool_result":
            continue
        result = row.message
        details = row.payload.get("details", {})
        if not isinstance(result, ToolResultMessage) or not isinstance(details, dict) or details.get(RECOVERED):
            return False
        call = calls.pop(result.tool_call_id, None)
        if result.tool_name in {"bash", "powershell"}:
            job_id, exit_code = details.get("job_id"), details.get("exit_code")
            if (call is None or not isinstance(job_id, str) or type(exit_code) is not int or exit_code < 0
                    or details.get("watch_id") or (verify_shell is not None and not verify_shell(job_id, call, exit_code))):
                return False
        elif result.tool_name not in {"read", "write", "edit", "web_search", "web_fetch"}:
            return False
        elif result.is_error and result.tool_name in {"write", "edit"}:
            return False
    return True
