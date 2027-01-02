"""Run-update event deferral, turn-run connection helpers, and enqueue primitives.

Extracted from ``storage.background`` to keep the SQLite background store modular
while preserving exact SQL statements, transaction boundaries, and dynamic
monkeypatch seams on ``storage.background``.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Iterable, Optional, Sequence

from sqlalchemy import Integer, and_, cast, func, insert, or_, select, update

from storage.agent_session_rows import require_runnable_session
from storage.models import agent_runs, agent_sessions, agents, run_definitions, runtime_records

if TYPE_CHECKING:
    from storage.background import DefinitionWriteExpectation

logger = logging.getLogger(__name__)


def _background():
    from storage import background

    return background


_DEFERRED_RUN_EVENT_ROWS_KEY = "avibe.deferred_run_event_rows"
_DEFERRED_QUEUE_UPDATED_SESSION_IDS_KEY = "avibe.deferred_queue_updated_session_ids"
_DEFERRED_QUOTA_STOPS = "avibe.deferred_quota_stops"


def defer_quota_stop(conn: Any, row: Any) -> bool:
    """Run cancel already retired the group; refresh its linked ending after commit."""
    from storage import message_deliveries

    wait = message_deliveries._json_object(row["metadata_json"]).get("quota_wait")
    if not isinstance(wait, dict) or not isinstance(wait.get("leader"), str):
        return False
    conn.info.setdefault(_DEFERRED_QUOTA_STOPS, set()).add(wait["leader"])
    return True


def _publish_run_rows_updated(rows: list[Any]) -> None:
    bg = _background()
    if not rows:
        return
    try:
        from core.inbox_events import (
            RUNS_UPDATED_EVENT,
            RunUpdateHint,
            bus,
            is_controller_process,
            run_updated_payload,
        )
    except Exception:
        logger.debug("failed to import run event publisher", exc_info=True)
        return
    for raw_row in rows:
        if raw_row is None:
            continue
        row = dict(raw_row)
        run_id = str(row.get("id") or "").strip()
        if not run_id:
            continue
        try:
            status = bg.normalize_run_status(row.get("status"))
            is_terminal = status in bg.TERMINAL_RUN_STATUSES
            metadata = bg._json_loads(row.get("metadata_json"), {})
            command = metadata.get(bg.COMMAND_SNAPSHOT_METADATA_KEY) if isinstance(metadata, dict) else None
            command_cron = command.get("cron") if isinstance(command, dict) else None
            has_callback_cols = (
                "callback_session_id" in row
                and "callback_status" in row
                and "completed_at" in row
            )
            has_pending_callback = (
                not has_callback_cols
                or bool(
                    is_terminal
                    and str(row.get("callback_session_id") or "").strip()
                    and str(row.get("callback_status") or "").strip() == "pending"
                    and row.get("completed_at") is not None
                )
            )
            has_notice_col = "metadata_json" in row
            notice = metadata.get(bg.OWED_FAILURE_NOTICE_KEY) if isinstance(metadata, dict) else None
            has_outage_summary = isinstance(metadata, dict) and bool(metadata.get("outage_action_summary"))
            has_owed_failure_notice = (
                not has_notice_col
                or bool(
                    is_terminal
                    and (
                        (
                            isinstance(notice, dict)
                            and str(notice.get("state") or "").strip() == "pending"
                        )
                        or has_outage_summary
                    )
                )
            )
            source_session_id = None
            if row.get("source_kind") == "agent":
                source_session_id = row.get("source_actor")
            elif row.get("source_kind") == "callback" and isinstance(metadata, dict):
                source_session_id = metadata.get("source_session_id")
            payload = RunUpdateHint(
                run_updated_payload(
                    run_id=run_id,
                    status=status,
                    run_type=row.get("run_type"),
                    session_id=row.get("session_id"),
                    definition_id=row.get("definition_id"),
                    updated_at=row.get("updated_at"),
                    started_at=row.get("started_at") if is_terminal else None,
                    completed_at=row.get("completed_at") if is_terminal else None,
                    cancel_requested=bool(row.get("cancel_requested")),
                    command_cron=(
                        command_cron
                        if row.get("run_type") == "scheduled" and isinstance(command_cron, str)
                        else None
                    ),
                ),
                has_pending_callback=has_pending_callback,
                has_owed_failure_notice=has_owed_failure_notice,
                source_session_id=source_session_id if isinstance(source_session_id, str) else None,
            )
            bus.publish(RUNS_UPDATED_EVENT, payload)
            if not is_controller_process():
                try:
                    from vibe import internal_client

                    internal_client.publish_event_sync(RUNS_UPDATED_EVENT, payload, timeout=1.5)
                except Exception:
                    logger.debug("failed to bridge runs.updated for %s", run_id, exc_info=True)
        except Exception:
            logger.debug("failed to publish runs.updated for %s", run_id, exc_info=True)


def _publish_queue_updated(session_id: str) -> None:
    normalized_session_id = str(session_id or "").strip()
    if not normalized_session_id:
        return
    try:
        from core.inbox_events import (
            QUEUE_UPDATED_EVENT,
            bus,
            is_controller_process,
        )
    except Exception:
        logger.debug("failed to import queue event publisher", exc_info=True)
        return
    payload = {"session_id": normalized_session_id}
    try:
        bus.publish(QUEUE_UPDATED_EVENT, payload)
        if not is_controller_process():
            try:
                from vibe import internal_client

                internal_client.publish_event_sync(
                    QUEUE_UPDATED_EVENT,
                    payload,
                    timeout=1.5,
                )
            except Exception:
                logger.debug(
                    "failed to bridge queue.updated for %s",
                    normalized_session_id,
                    exc_info=True,
                )
    except Exception:
        logger.debug(
            "failed to publish queue.updated for %s",
            normalized_session_id,
            exc_info=True,
        )


def _defer_queue_updated_from_connection(conn: Any, session_id: str) -> None:
    normalized_session_id = str(session_id or "").strip()
    if not normalized_session_id:
        return
    pending = conn.info.setdefault(_DEFERRED_QUEUE_UPDATED_SESSION_IDS_KEY, set())
    pending.add(normalized_session_id)


def _pop_deferred_queue_updated_session_ids_from_connection(conn: Any) -> list[str]:
    pending = conn.info.pop(_DEFERRED_QUEUE_UPDATED_SESSION_IDS_KEY, set())
    if not isinstance(pending, set):
        return []
    return sorted(str(session_id) for session_id in pending if session_id)


def _defer_run_rows_updated_from_connection(conn: Any, rows: list[Any]) -> None:
    if not rows:
        return
    pending = conn.info.setdefault(_DEFERRED_RUN_EVENT_ROWS_KEY, {})
    for raw_row in rows:
        if raw_row is None:
            continue
        row = dict(raw_row)
        run_id = str(row.get("id") or "").strip()
        if run_id:
            pending[run_id] = row


def pop_deferred_run_event_rows_from_connection(conn: Any) -> list[dict[str, Any]]:
    pending = conn.info.pop(_DEFERRED_RUN_EVENT_ROWS_KEY, {})
    if not isinstance(pending, dict):
        return []
    return [dict(row) for row in pending.values() if row is not None]


@contextmanager
def run_update_event_transaction(engine: Any):
    """Commit DB writes before publishing deferred ``runs.updated`` snapshots."""
    bg = _background()

    pending_rows: list[dict[str, Any]] = []
    from core import revision_events, speech

    pending_queue_session_ids: list[str] = []
    with engine.begin() as conn:
        changes = conn.info[revision_events.PENDING] = {}
        words = conn.info[speech.SPOKEN] = []
        try:
            yield conn
            pending_rows = bg.pop_deferred_run_event_rows_from_connection(conn)
            pending_queue_session_ids = (
                bg._pop_deferred_queue_updated_session_ids_from_connection(conn)
            )
        except Exception:
            conn.info.pop(_DEFERRED_RUN_EVENT_ROWS_KEY, None)
            conn.info.pop(_DEFERRED_QUEUE_UPDATED_SESSION_IDS_KEY, None)
            raise
        finally:
            conn.info.pop(revision_events.PENDING, None)
            conn.info.pop(speech.SPOKEN, None)
            quota_stops = conn.info.pop(_DEFERRED_QUOTA_STOPS, ())
    for word in words:
        speech.publish(engine, word)
    for (sid, mid), flags in changes.items():
        revision_events.publish(engine, sid, mid, **flags)
    bg._publish_run_rows_updated(pending_rows)
    if quota_stops:
        from storage import quota_notices

        for leader in quota_stops:
            quota_notices.publish(engine, leader, retired_only=True)
    for session_id in pending_queue_session_ids:
        bg._publish_queue_updated(session_id)


def _retry_run_update_write(engine: Any, write: Any, *, retry_busy: bool = True) -> Any:
    """Retry a pure outbox transaction; publish its committed snapshots once."""
    bg = _background()

    def attempt():
        with engine.begin() as conn:
            try:
                result = write(conn)
                rows = bg.pop_deferred_run_event_rows_from_connection(conn)
                sessions = bg._pop_deferred_queue_updated_session_ids_from_connection(conn)
            finally:
                # Connection.info survives pool reuse. A failed attempt must not
                # leak events from a transaction that rolled back into its retry.
                conn.info.pop(_DEFERRED_RUN_EVENT_ROWS_KEY, None)
                conn.info.pop(_DEFERRED_QUEUE_UPDATED_SESSION_IDS_KEY, None)
        return result, rows, sessions

    result, rows, sessions = bg.retry_sqlite_write(attempt) if retry_busy else attempt()
    bg._publish_run_rows_updated(rows)
    for session_id in sessions:
        bg._publish_queue_updated(session_id)
    return result


def _run_rows_for_ids(conn: Any, run_ids: list[str]) -> list[Any]:
    normalized_ids: list[str] = []
    seen: set[str] = set()
    for raw_run_id in run_ids:
        run_id = str(raw_run_id or "").strip()
        if not run_id or run_id in seen:
            continue
        seen.add(run_id)
        normalized_ids.append(run_id)
    if not normalized_ids:
        return []
    return list(conn.execute(select(agent_runs).where(agent_runs.c.id.in_(normalized_ids))).mappings())


def _defer_run_ids_updated_from_connection(conn: Any, run_ids: list[str]) -> None:
    bg = _background()
    bg._defer_run_rows_updated_from_connection(conn, bg._run_rows_for_ids(conn, run_ids))


def cancel_not_requested() -> Any:
    """SQL for "still nobody has asked to cancel this run", evaluated by SQLite.

    The SQL twin of the Python read ``bool(row["cancel_requested"])`` that every
    guarded terminal writer branches on, and normalized to agree with it —
    ``coalesce`` because a NULL column reads as "not requested" on the Python side and
    NULL is not false here, ``CAST`` because JSON-free but untyped storage means a
    text ``'0'`` must not read as truthy. Same relationship, and the same reason, as
    ``notice_write_expectation`` and ``owed_notice_state_unchanged``.

    WHY IT BELONGS IN THE TERMINAL ``WHERE``. ``cancel_run`` is a separate
    transaction. It can land between a guarded writer's snapshot SELECT and that
    writer's UPDATE — pysqlite starts no transaction for the read, so the snapshot is
    genuinely older than the write — and ``cancel_requested`` is the ONLY signal
    distinguishing "this run failed" from "the user pressed Stop". A writer that reads
    it in Python and then does not re-assert it overwrites the Stop with ``failed``
    and, worse, stamps an owed failure notice: the user is told their task broke
    because they cancelled it.

    A FILTER on a row already located by primary key, so no query plan depends on its
    text.
    """

    return cast(func.coalesce(agent_runs.c.cancel_requested, 0), Integer) == 0


def _cancel_aware_terminal_status(
    row: Any,
    requested_status: Any,
) -> tuple[str, list[Any]]:
    """Decide one terminal status and return the CAS guards for that snapshot."""
    bg = _background()

    status = bg.normalize_run_status(requested_status)
    cancel_requested = bool(row["cancel_requested"])
    if cancel_requested and status == "failed":
        status = "canceled"
    guards = [
        agent_runs.c.status.in_(
            bg._status_query_values("queued") + bg._status_query_values("running")
        ),
        # Failure policy and worker ownership can change without a status
        # change. Never settle from, or write back, the superseded document.
        agent_runs.c.metadata_json.is_(row["metadata_json"]),
    ]
    if not cancel_requested:
        guards.append(bg.cancel_not_requested())
    return status, guards


def _turn_participant_terminal_write(
    conn: Any, row: Any, *, run_id: str, ok: bool, error: Optional[str], now: str,
    delivery_failure: Optional[dict[str, Any]] = None,
) -> Optional[tuple[dict[str, Any], list[Any]]]:
    """Build one Turn participant's guarded terminal write.

    ``None`` means "write nothing": the row was already settled by another actor.
    Without that skip the UPDATE rewrites a row wholesale — a ``record_run_output``
    success that landed first becomes ``failed`` — because the write carries no status
    predicate of its own.

    The two branches guard DIFFERENTLY, and that asymmetry is the point:

    * the ``canceled`` branch is reached because the snapshot ALREADY saw the cancel,
      so it keeps ``canceled`` in its status list and falls through — a
      cancel-requested row goes on being normalized to ``canceled`` exactly as before,
      and a second cancel landing under it changes nothing it would write;
    * the ``succeeded``/``failed`` branch is reached because the snapshot saw NO
      cancel, so it re-asserts that (``cancel_not_requested``) and DROPS ``canceled``
      from its status list. Both halves are needed: the status predicate stops the
      write landing on a row already flipped to ``canceled`` by ``cancel_run`` (which
      does that for a queued row), and the ``cancel_requested`` predicate stops it
      landing on a RUNNING row where ``cancel_run`` set only the flag.
    """
    bg = _background()

    status = bg.normalize_run_status(row["status"])
    if status in bg.TERMINAL_RUN_STATUSES and status != "canceled":
        return None
    values: dict[str, Any] = {"updated_at": now}
    nonterminal = bg._status_query_values("queued") + bg._status_query_values("running")
    if bool(row["cancel_requested"]) or status == "canceled":
        values["status"] = "canceled"
        values["completed_at"] = now
        predicates = [agent_runs.c.status.in_(nonterminal + bg._status_query_values("canceled"))]
    else:
        values["status"] = "succeeded" if ok else "failed"
        values["completed_at"] = now
        if error is not None:
            values["error"] = error
        predicates = [agent_runs.c.status.in_(nonterminal), bg.cancel_not_requested()]
    bg._merge_owed_failure_notice(
        values,
        conn=conn,
        run_id=run_id,
        run_type=row["run_type"],
        status=values["status"],
        source_kind=row["source_kind"],
        parent_run_id=row["parent_run_id"],
        row_metadata_json=row["metadata_json"],
        extra_metadata={"delivery_failure": delivery_failure} if delivery_failure and values["status"] == "failed" else None,
        now=now,
    )
    predicates.append(agent_runs.c.metadata_json.is_(row["metadata_json"]))
    return values, predicates


def settle_agent_runs_for_turn_in_connection(
    conn: Any,
    run_ids: list[str],
    *,
    ok: bool,
    error: Optional[str] = None,
    completed_at: Optional[str] = None,
    delivery_failure: Optional[dict[str, Any]] = None,
) -> list[str]:
    bg = _background()
    normalized_run_ids: list[str] = []
    seen: set[str] = set()
    for raw_run_id in run_ids:
        run_id = str(raw_run_id or "").strip()
        if not run_id or run_id in seen:
            continue
        seen.add(run_id)
        normalized_run_ids.append(run_id)
    if not normalized_run_ids:
        return []
    rows = {
        row["id"]: row
        for row in conn.execute(select(agent_runs).where(agent_runs.c.id.in_(normalized_run_ids))).mappings()
    }
    now = completed_at or bg._utc_now_iso()
    completed_ids: list[str] = []
    for run_id in normalized_run_ids:
        row = rows.get(run_id)
        # ONE re-read on a refused write, never a loop. A refusal means the row moved
        # under the batch snapshot, so the decision has to be made again from what the
        # row NOW says — otherwise a run the user cancelled mid-flight is simply left
        # ``running`` and nothing ever settles it, which trades a wrong status for a
        # zombie. The retry is bounded at one because its own snapshot already sees the
        # cancel: a second racing writer would have to land inside the retry itself,
        # and this runs on the Workbench completion path where an unbounded retry is
        # its own outage.
        for final_attempt in (False, True):
            if row is None:
                break
            plan = _turn_participant_terminal_write(
                conn, row, run_id=run_id, ok=ok, error=error, now=now, delivery_failure=delivery_failure
            )
            if plan is None:
                break
            values, predicates = plan
            result = conn.execute(
                update(agent_runs).where(agent_runs.c.id == run_id).where(*predicates).values(**values)
            )
            if result.rowcount:
                completed_ids.append(run_id)
                break
            if final_attempt:
                break
            row = (
                conn.execute(select(agent_runs).where(agent_runs.c.id == run_id).limit(1))
                .mappings()
                .first()
            )
    bg._defer_run_ids_updated_from_connection(conn, completed_ids)
    return completed_ids


def claim_agent_runs_for_turn_in_connection(
    conn: Any,
    run_ids: list[str],
    *,
    started_at: Optional[str] = None,
) -> list[str]:
    bg = _background()
    normalized_run_ids: list[str] = []
    seen: set[str] = set()
    for raw_run_id in run_ids:
        run_id = str(raw_run_id or "").strip()
        if not run_id or run_id in seen:
            continue
        seen.add(run_id)
        normalized_run_ids.append(run_id)
    eligible_run_ids, stale_run_ids = inspect_agent_runs_for_turn_in_connection(
        conn, normalized_run_ids
    )
    if stale_run_ids or eligible_run_ids != normalized_run_ids:
        return []
    if not normalized_run_ids:
        return []
    now = started_at or bg._utc_now_iso()
    changed_run_ids: list[str] = []
    for run_id in normalized_run_ids:
        row = conn.execute(
            select(agent_runs.c.status)
            .where(agent_runs.c.id == run_id)
            .limit(1)
        ).mappings().one()
        if bg.normalize_run_status(row["status"]) == "running":
            continue
        result = conn.execute(
            update(agent_runs)
            .where(agent_runs.c.id == run_id)
            .where(agent_runs.c.status.in_(bg._status_query_values("queued")))
            .where(agent_runs.c.delivery_id.is_not(None))
            .values(
                status="running",
                started_at=now,
                updated_at=now,
            )
        )
        if not result.rowcount:
            raise RuntimeError(f"failed to claim Delivery-owned agent run {run_id}")
        changed_run_ids.append(run_id)
    bg._defer_run_ids_updated_from_connection(conn, changed_run_ids)
    return normalized_run_ids


def attach_agent_run_delivery_in_connection(
    conn: Any,
    run_id: str,
    *,
    session_id: str,
    delivery_id: str,
    delivery_outcome: Optional[dict[str, Any]] = None,
) -> bool:
    """Bind one Agent Run to its one durable input Delivery."""
    bg = _background()

    normalized_run_id = str(run_id or "").strip()
    normalized_session_id = str(session_id or "").strip()
    normalized_delivery_id = str(delivery_id or "").strip()
    require_runnable_session(normalized_session_id)
    if not normalized_run_id or not normalized_session_id or not normalized_delivery_id:
        return False
    row = conn.execute(
        select(agent_runs)
        .where(agent_runs.c.id == normalized_run_id)
        .limit(1)
    ).mappings().first()
    if row is None:
        return False
    metadata = bg._json_loads(row["metadata_json"], {})
    if not isinstance(metadata, dict):
        metadata = {}
    from storage.quota_callers import stale_wait

    if bool(row["cancel_requested"]) or stale_wait(conn, row):
        return False
    existing_session_id = str(row["session_id"] or "").strip()
    session_policy = str(row["session_policy"] or "").strip()
    can_adopt_session = not existing_session_id and session_policy == "create_per_run"
    if existing_session_id != normalized_session_id and not can_adopt_session:
        return False
    existing_delivery_id = str(row["delivery_id"] or "").strip()
    if (
        existing_delivery_id == normalized_delivery_id
        and existing_session_id == normalized_session_id
    ):
        return True
    if existing_delivery_id:
        return False
    if delivery_outcome is not None:
        metadata["delivery_outcome"] = dict(delivery_outcome)
    now = bg._utc_now_iso()
    result = conn.execute(
        update(agent_runs)
        .where(agent_runs.c.id == normalized_run_id)
        .where(
            or_(
                agent_runs.c.session_id == normalized_session_id,
                and_(
                    agent_runs.c.session_policy == "create_per_run",
                    or_(
                        agent_runs.c.session_id.is_(None),
                        agent_runs.c.session_id == "",
                    ),
                ),
            )
        )
        .where(
            agent_runs.c.status.in_(
                bg._status_query_values("running") + bg._status_query_values("queued")
            )
        )
        .where(agent_runs.c.cancel_requested == 0)
        .where(agent_runs.c.delivery_id.is_(None))
        .values(
            session_id=normalized_session_id,
            delivery_id=normalized_delivery_id,
            updated_at=now,
            metadata_json=bg._json_dumps(metadata),
        )
    )
    if not result.rowcount:
        return False
    bg._defer_run_ids_updated_from_connection(conn, [normalized_run_id])
    return True


def apply_live_agent_run_cancellation_in_connection(
    conn: Any,
    run_id: str,
    *,
    session_id: str,
    detach: bool,
    suppress_callback: bool = False,
    updated_at: Optional[str] = None,
    stopped_by: Optional[str] = None,
) -> str:
    """Record one live Run cancellation inside the Turn owner's transaction.

    ``detach`` is true when the check made under the same SQLite writer
    reservation proves the Run's input never reached the live Turn. A detached
    Run becomes terminal, retires its exact input when the Delivery state proves
    no native side effect, and suppresses its callback before any terminal
    writer or callback drain can run; a Run inside the Turn only records the
    cancellation request before P0 Stop.
    """
    bg = _background()

    normalized_run_id = str(run_id or "").strip()
    normalized_session_id = str(session_id or "").strip()
    if not normalized_run_id or not normalized_session_id:
        return "missing_run_identity"
    row = conn.execute(
        select(agent_runs)
        .where(agent_runs.c.id == normalized_run_id)
        .limit(1)
    ).mappings().first()
    if row is None:
        return "run_not_found"
    if str(row["session_id"] or "").strip() != normalized_session_id:
        return "run_session_mismatch"
    status = bg.normalize_run_status(row["status"])
    if status in bg.TERMINAL_RUN_STATUSES:
        return "run_already_terminal"
    if status not in {"queued", "running"}:
        return "run_not_cancelable"

    now = updated_at or bg._utc_now_iso()
    values: dict[str, Any] = {
        "cancel_requested": 1,
        "cancel_requested_at": row["cancel_requested_at"] or now,
        "updated_at": now,
    }
    if detach:
        delivery_id = str(row["delivery_id"] or "").strip()
        if delivery_id:
            from storage import message_deliveries as delivery_store

            if delivery_store.retire_for_run_cancellation(
                conn,
                normalized_session_id,
                delivery_id,
                inline_return=normalized_run_id if suppress_callback else None,
                stopped_by=stopped_by,
            ):
                bg._defer_queue_updated_from_connection(conn, normalized_session_id)
                if defer_quota_stop(conn, row):
                    return "run_detached"  # Group retirement already committed its outcome.
        values.update(status="canceled", completed_at=now)
    callback_session_id = str(row["callback_session_id"] or "").strip()
    callback_status = str(row["callback_status"] or "").strip()
    if (detach or suppress_callback) and callback_session_id and callback_status not in {"sent", "skipped"}:
        values.update(
            callback_status="skipped",
            callback_error=None,
            callback_completed_at=now,
        )
    result = conn.execute(
        update(agent_runs)
        .where(agent_runs.c.id == normalized_run_id)
        .where(agent_runs.c.session_id == normalized_session_id)
        .where(
            agent_runs.c.status.in_(
                bg._status_query_values("queued") + bg._status_query_values("running")
            )
        )
        .values(**values)
    )
    if not result.rowcount:
        return "run_transition_lost"
    bg._defer_run_ids_updated_from_connection(conn, [normalized_run_id])
    return "run_detached" if detach else "cancel_requested"


def agent_run_cancellation_won_in_connection(conn: Any, run_id: str) -> bool:
    """Whether cancellation already owns a refused queue handoff."""
    bg = _background()

    normalized_run_id = str(run_id or "").strip()
    if not normalized_run_id:
        return False
    row = conn.execute(
        select(agent_runs.c.status, agent_runs.c.cancel_requested)
        .where(agent_runs.c.id == normalized_run_id)
        .limit(1)
    ).mappings().first()
    if row is None:
        return False
    return bool(row["cancel_requested"]) or bg.normalize_run_status(
        row["status"]
    ) == "canceled"


def cancel_queued_agent_run_delivery_in_connection(
    conn: Any,
    run_id: str,
    *,
    session_id: str,
    delivery_id: str,
) -> bool:
    """Cancel a nonterminal Run only while it owns the exact queued Delivery."""
    bg = _background()

    normalized_run_id = str(run_id or "").strip()
    normalized_session_id = str(session_id or "").strip()
    normalized_delivery_id = str(delivery_id or "").strip()
    if not normalized_run_id or not normalized_session_id or not normalized_delivery_id:
        return False
    row = conn.execute(
        select(agent_runs)
        .where(agent_runs.c.id == normalized_run_id)
        .limit(1)
    ).mappings().first()
    if row is None:
        return True
    if (
        bg.normalize_run_status(row["status"]) not in {"queued", "running"}
        or str(row["session_id"] or "").strip() != normalized_session_id
        or str(row["delivery_id"] or "").strip() != normalized_delivery_id
    ):
        return False
    return cancel_bound_run(conn, normalized_run_id, normalized_session_id, normalized_delivery_id)


def cancel_bound_run(conn: Any, run_id: str, session_id: str, delivery_id: str | None, *, withdraw=False) -> bool:
    """CAS against the observed binding (including not yet bound). Keep the failure callback armed."""
    bg = _background()
    now = bg._utc_now_iso()
    transition = conn.execute(
        update(agent_runs)
        .where(agent_runs.c.id == run_id)
        .where(agent_runs.c.session_id == session_id)
        .where(agent_runs.c.delivery_id == delivery_id)
        .where(
            agent_runs.c.status.in_(
                bg._status_query_values("queued") + bg._status_query_values("running")
            )
        )
        .values(
            status="canceled",
            cancel_requested=1,
            cancel_requested_at=now,
            completed_at=now,
            updated_at=now,
            **(dict(prompt=None, message=None, message_payload_json=None,
                    metadata_json=func.json_set(agent_runs.c.metadata_json, '$.withdrawn', 1)) if withdraw else {}),
        )
    )
    if not transition.rowcount:
        return False
    updated = conn.execute(
        select(agent_runs)
        .where(agent_runs.c.id == run_id)
        .limit(1)
    ).mappings().one()
    bg._defer_run_rows_updated_from_connection(conn, [updated])
    return True


def cancel_agent_runs_for_retired_deliveries_in_connection(
    conn: Any,
    *,
    session_id: str,
    delivery_ids: list[str],
) -> list[str]:
    """Terminal-cancel every nonterminal Run whose exact Delivery was retired."""
    bg = _background()

    normalized_session_id = str(session_id or "").strip()
    normalized_delivery_ids = list(
        dict.fromkeys(
            str(delivery_id or "").strip()
            for delivery_id in delivery_ids
            if str(delivery_id or "").strip()
        )
    )
    if not normalized_session_id or not normalized_delivery_ids:
        return []
    active_statuses = bg._status_query_values("queued") + bg._status_query_values("running")
    run_ids = list(
        conn.execute(
            select(agent_runs.c.id)
            .where(agent_runs.c.session_id == normalized_session_id)
            .where(agent_runs.c.delivery_id.in_(normalized_delivery_ids))
            .where(agent_runs.c.status.in_(active_statuses))
        ).scalars()
    )
    if not run_ids:
        return []
    now = bg._utc_now_iso()
    transition = conn.execute(
        update(agent_runs)
        .where(agent_runs.c.id.in_(run_ids))
        .where(agent_runs.c.session_id == normalized_session_id)
        .where(agent_runs.c.delivery_id.in_(normalized_delivery_ids))
        .where(agent_runs.c.status.in_(active_statuses))
        .values(
            status="canceled",
            cancel_requested=1,
            cancel_requested_at=now,
            completed_at=now,
            updated_at=now,
        )
    )
    if transition.rowcount != len(run_ids):
        raise RuntimeError("Delivery retirement lost an exact Agent Run transition")
    bg._defer_run_ids_updated_from_connection(conn, run_ids)
    return run_ids


def record_agent_run_delivery_outcome_in_connection(
    conn: Any,
    run_id: str,
    outcome: dict[str, Any],
) -> bool:
    """Merge the observed delivery transition without changing Run ownership."""
    bg = _background()

    normalized_run_id = str(run_id or "").strip()
    if not normalized_run_id:
        return False
    result = conn.execute(
        update(agent_runs)
        .where(agent_runs.c.id == normalized_run_id)
        .where(func.json_valid(agent_runs.c.metadata_json) == 1)
        .values(
            updated_at=bg._utc_now_iso(),
            metadata_json=func.json_set(
                agent_runs.c.metadata_json,
                "$.delivery_outcome",
                func.json(bg._json_dumps(dict(outcome))),
            ),
        )
    )
    if not result.rowcount:
        return False
    bg._defer_run_ids_updated_from_connection(conn, [normalized_run_id])
    return True


def inspect_agent_runs_for_turn_in_connection(
    conn: Any, run_ids: list[str]
) -> tuple[list[str], list[str]]:
    bg = _background()
    normalized_run_ids: list[str] = []
    seen: set[str] = set()
    for raw_run_id in run_ids:
        run_id = str(raw_run_id or "").strip()
        if not run_id or run_id in seen:
            continue
        seen.add(run_id)
        normalized_run_ids.append(run_id)
    if not normalized_run_ids:
        return [], []
    rows = {
        row["id"]: row
        for row in conn.execute(select(agent_runs).where(agent_runs.c.id.in_(normalized_run_ids))).mappings()
    }
    eligible_run_ids: list[str] = []
    stale_run_ids: list[str] = []
    cancel_requested_run_ids: list[str] = []
    for run_id in normalized_run_ids:
        row = rows.get(run_id)
        if row is None:
            stale_run_ids.append(run_id)
            continue
        from storage.quota_callers import stale_wait

        if bool(row["cancel_requested"]) or stale_wait(conn, row):
            if bg.normalize_run_status(row["status"]) == "queued":
                cancel_requested_run_ids.append(run_id)
            stale_run_ids.append(run_id)
            continue
        status = bg.normalize_run_status(row["status"])
        if status not in {"queued", "running"} or not str(
            row["delivery_id"] or ""
        ).strip():
            stale_run_ids.append(run_id)
            continue
        eligible_run_ids.append(run_id)
    if cancel_requested_run_ids:
        now = bg._utc_now_iso()
        conn.execute(
            update(agent_runs)
            .where(agent_runs.c.id.in_(cancel_requested_run_ids))
            .where(agent_runs.c.status.in_(bg._status_query_values("queued")))
            .values(status="canceled", completed_at=now, updated_at=now)
        )
        bg._defer_run_ids_updated_from_connection(conn, cancel_requested_run_ids)
    return eligible_run_ids, stale_run_ids


def upsert_definition_in_connection(
    conn: Any,
    values: dict[str, Any],
    *,
    expect: DefinitionWriteExpectation | None,
    definition_type: str,
    extra_predicates: Sequence[Any] = (),
) -> bool:
    """The one full-row ``run_definitions`` write, guarded, in a CALLER'S transaction.

    Separated from ``_upsert_definition`` so a guarded stamp and the durable effect it
    authorises can be committed together (HFR-269). ``False`` means the write was
    refused and the caller's transaction must not persist anything that depended on
    it.
    """
    require_runnable_session(values.get("session_id"))
    require_runnable_session(values.get("callback_session_id"))
    bg = _background()

    existing = conn.execute(
        select(run_definitions.c.id).where(run_definitions.c.id == values["id"]).limit(1)
    ).scalar_one_or_none()
    if not existing:
        conn.execute(insert(run_definitions).values(**values))
        return True
    stmt = update(run_definitions).where(run_definitions.c.id == values["id"])
    if expect is not None:
        # RE-ASSERT what the payload was decided from. The read that produced it
        # reserves nothing -- it happened in the caller, one layer and possibly many
        # statements ago, and even the ``existing`` SELECT above takes no write lock
        # (pysqlite emits no ``BEGIN`` for a bare SELECT), so the lock is first taken
        # here.
        stmt = stmt.where(*bg.definition_state_unchanged(expect))
    if extra_predicates:
        stmt = stmt.where(*extra_predicates)
    result = conn.execute(stmt.values(**values))
    if result.rowcount:
        return True
    # LOST. Nothing was written, so nothing may be reported as written: the counters
    # and the ledger a reclaim credited stay true, and the caller decides what to tell
    # the user (``DefinitionWriteConflict`` for a user action, a ``False`` return for a
    # best-effort runtime stamp).
    logger.warning(
        "Refused a stale full-row write for %s %s: its Session binding, enabled "
        "state, deletion, reclaim snapshot or Agent binding revision changed after "
        "the payload was read",
        definition_type,
        values["id"],
    )
    return False


def _capture_run_backend(conn: Any, values: dict[str, Any]) -> Optional[str]:
    """Resolve the immutable backend identity for a newly persisted Run."""
    bg = _background()

    explicit = str(values.get("agent_backend") or "").strip()
    if explicit:
        return explicit

    session_id = str(values.get("session_id") or "").strip()
    if session_id:
        session_backend = conn.execute(
            select(agent_sessions.c.agent_backend)
            .where(agent_sessions.c.id == session_id)
            .limit(1)
        ).scalar_one_or_none()
        cleaned_session_backend = str(session_backend or "").strip()
        if cleaned_session_backend:
            return cleaned_session_backend

    agent_id = str(values.get("agent_id") or "").strip()
    agent_name = str(values.get("agent_name") or "").strip()
    agent_backend = None
    if agent_id:
        agent_backend = conn.execute(
            select(agents.c.backend).where(agents.c.id == agent_id).limit(1)
        ).scalar_one_or_none()
    elif agent_name:
        identity = bg._resolve_agent_identity_by_name(conn, agent_name)
        agent_backend = (identity or {}).get("backend")
    cleaned_agent_backend = str(agent_backend or "").strip()
    if cleaned_agent_backend:
        return cleaned_agent_backend

    from modules.agents.catalog import AGENT_BACKENDS

    return agent_name if agent_name in AGENT_BACKENDS else None


def enqueue_run_in_connection(conn: Any, values: dict[str, Any]) -> None:
    """Write one ``agent_runs`` outbox row in a CALLER'S transaction.

    The event snapshot is deferred to the transaction, so subscribers are told about
    a run only once the row they would read is committed.
    """
    require_runnable_session(values.get("session_id"))
    require_runnable_session(values.get("callback_session_id"))
    from storage.archive_writes import rehydrate

    # Restore before the upsert decision: _overtakes compares physical rowids.
    rehydrate(conn, values.get('session_id'))
    bg = _background()

    existing = conn.execute(
        select(agent_runs.c.id, agent_runs.c.agent_backend)
        .where(agent_runs.c.id == values["id"])
        .limit(1)
    ).mappings().first()
    existing_backend = str((existing or {}).get("agent_backend") or "").strip()
    values["agent_backend"] = existing_backend or _capture_run_backend(conn, values)
    if existing:
        # Existing rows may still carry the legacy duplicate. New-write
        # normalization uses NULL for ``message``, but an upsert must not rewrite
        # that historical value while settling or refreshing the row.
        update_values = dict(values)
        if update_values.get("message") is None:
            update_values.pop("message", None)
        conn.execute(update(agent_runs).where(agent_runs.c.id == values["id"]).values(**update_values))
    else:
        conn.execute(insert(agent_runs).values(**values))
    bg._defer_run_ids_updated_from_connection(conn, [values["id"]])



def _runs_blocked_by_live_activities(
    conn: Any, run_ids: Sequence[str], session_ids: Iterable[str]
) -> set[str]:
    """The Runs among ``run_ids`` that a durable, still-active, attached Activity owns.

    The durable twin of ``SessionActivityRegistry.has_blocking_run_activity``: the
    registry persists an Activity before it changes its own state, so its ``active``
    rows are exactly the Activities it holds open. Only the Turn's Sessions are read,
    by ``ix_runtime_records_scope_anchor`` (an Activity row has no scope). Read under
    the caller's writer.
    """
    bg = _background()

    from storage.session_activities import ACTIVITY_RECORD_TYPE

    sessions = sorted({session_id for session_id in session_ids if session_id})
    if not sessions:
        return set()
    wanted = set(run_ids)
    blocked: set[str] = set()
    # ``record_type`` is checked here, not in SQL: as a term it would let the planner
    # prefer ``ix_runtime_records_type_scope_expiry``, which matches every Activity row.
    for batch in bg._id_batches(sessions):
        for record_type, payload_json in conn.execute(
            select(runtime_records.c.record_type, runtime_records.c.payload_json)
            .where(runtime_records.c.scope_id.is_(None))
            .where(runtime_records.c.session_anchor.in_(batch))
        ):
            if record_type != ACTIVITY_RECORD_TYPE:
                continue
            payload = bg._json_loads(payload_json, {})
            if not isinstance(payload, dict):
                continue
            activity = payload.get("activity")
            if payload.get("phase") != "active" or not isinstance(activity, dict) or activity.get("detached_from_run"):
                continue
            owners = {str(activity.get("run_id") or "").strip()}
            metadata = activity.get("metadata")
            if isinstance(metadata, dict) and isinstance(metadata.get("run_ids"), list):
                owners.update(str(value or "").strip() for value in metadata["run_ids"])
            blocked |= owners & wanted
    return blocked
