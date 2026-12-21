"""Deadlines for unconfirmed steers and unstarted Harness tasks."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.engine import Connection, Engine

from storage import message_deliveries as deliveries
from storage.agent_session_rows import reserve_write_lock
from storage.background_turn_runs import (
    _defer_queue_updated_from_connection,
    run_update_event_transaction,
    settle_agent_runs_for_turn_in_connection,
)
from storage.models import agent_runs, session_turns

STEER_GRACE = timedelta(minutes=1)
TASK_IDLE_LIMIT = timedelta(minutes=5)
STEER_UNCONFIRMED = deliveries.STEER_UNCONFIRMED
TASK_NOT_STARTED = "scheduled_input_expired"


def _retire(conn: Connection, row: dict[str, Any], run_ids: list[str], reason: str) -> None:
    # No synthetic Turn or negative receipt. Typed inputs keep their snapshot;
    # only Harness inputs have Runs and owe a failure notice.
    if not deliveries.record_definitive_attempt(
        conn, row["id"], expected_version=row["version"], expected_states=(row["state"],),
        outcome=reason, next_state="retired",
    ):
        raise RuntimeError("Retirement lost its Delivery")
    from storage.state_switches import quota_auto_continue_enabled

    if quota_auto_continue_enabled(conn):
        try:
            from storage.quota_continuations import record_closed

            with conn.begin_nested():
                record_closed(conn, row, run_ids, reason)
        except Exception:
            logging.getLogger(__name__).warning("Quota closure recording failed for Delivery=%s", row["id"])
    if run_ids:
        settle_agent_runs_for_turn_in_connection(
            conn, run_ids, ok=False, error=reason,
            delivery_failure={"reason": reason, "sent_time": row["current_attempt_opened_at"] or row["submitted_at"]},
        )
    _defer_queue_updated_from_connection(conn, row["session_id"])


def retire_unknown_steer(engine: Engine, observed: dict[str, Any], *, lost_runtime: bool) -> bool:
    """Only after one last UNKNOWN read of this exact attempt. Never split a batch."""
    from storage.background import _parse_iso_instant

    def eligible(conn: Connection) -> list[tuple[dict[str, Any], list[str]]]:
        turn = deliveries.get_turn(conn, observed["current_target_turn_id"])
        if not turn or turn["state"] != "terminal" or turn["session_id"] != observed["session_id"]:
            return []
        ended = _parse_iso_instant(turn["terminal_at"])
        if not (lost_runtime and turn["backend"] == "antigravity") and (
            not ended or datetime.now(timezone.utc) - ended < STEER_GRACE
        ):
            return []
        batch = deliveries.attempt_deliveries(conn, observed["current_attempt_id"])
        if not any(r["id"] == observed["id"] and r["version"] == observed["version"] for r in batch):
            return []
        result = []
        for row in batch:
            if (row["state"] != "reconciling_steer" or row["current_receipt_outcome"] != "unknown"
                    or row["current_target_turn_id"] != turn["id"] or row["session_id"] != turn["session_id"]):
                return []
            source = deliveries.delivery_payload(row).get("source")
            if source == "user":
                runs = []
            elif source == "harness":
                runs = deliveries.agent_run_ids_for_delivery(conn, row)
                if not runs:
                    return []
            else:
                return []
            result.append((row, runs))
        return result

    with engine.connect() as conn:
        if not eligible(conn):
            return False
    with run_update_event_transaction(engine) as conn:
        reserve_write_lock(conn)
        rows = eligible(conn)
        for row, runs in rows:
            _retire(conn, row, runs, STEER_UNCONFIRMED)
        return bool(rows)


def expire_idle_task(
    engine: Engine, run: Any, now: datetime, idle: dict[str, tuple[str | None, datetime]],
) -> bool:
    """Require continuous observed idle. A replacement can end before its predecessor."""
    session_id = run["session_id"]
    delivery_id = run["delivery_id"]

    def candidate(conn: Connection) -> dict[str, Any] | None:
        row = deliveries.get_delivery(conn, run["delivery_id"])
        if (not row or row["session_id"] != session_id or row["turn_id"]
                or row["state"] not in {"queued", "reserved", "pending_steer"}
                or deliveries.turn_carry(row) or deliveries.requires_explicit_start_retry(row)
                or deliveries.delivery_payload(row).get("source") != "harness"
                or deliveries.recovery_turns(conn, session_id)):
            idle.pop(delivery_id, None)
            return None
        from storage.quota_waits import pending_heads

        if session_id in pending_heads(conn, [session_id], now=now):
            idle.pop(delivery_id, None)
            return None
        # Even a Turn that began AND ended between scans resets the clock.
        # Use the newest identity, not its terminal_at (ends can be out of order).
        latest = conn.execute(select(session_turns.c.id).where(
            session_turns.c.session_id == session_id,
        ).order_by(session_turns.c.created_at.desc(), session_turns.c.id.desc()).limit(1)).scalar()
        previous = idle.get(delivery_id)
        if previous is None or previous[0] != latest:
            idle[delivery_id] = (latest, now)
            return None
        return row if now - previous[1] >= TASK_IDLE_LIMIT else None

    # A planned hold is not continuous idle, even for a long delay.
    from vibe.upgrade import restart_is_pending

    if restart_is_pending():
        idle.pop(delivery_id, None)
        return False
    with engine.connect() as conn:
        if not candidate(conn):
            return False
    with run_update_event_transaction(engine) as conn:
        reserve_write_lock(conn)
        row = candidate(conn)
        if not row or not conn.execute(select(agent_runs.c.id).where(
            agent_runs.c.id == run["id"], agent_runs.c.delivery_id == row["id"],
            agent_runs.c.status == "running", agent_runs.c.updated_at == run["updated_at"],
            agent_runs.c.cancel_requested == 0,
        )).first():
            return False
        _retire(conn, row, [run["id"]], TASK_NOT_STARTED)
        return True


def due_time(metadata: dict[str, Any], created_at: str) -> datetime:
    from storage.background import _parse_iso_instant, resolve_run_at, task_schedule_generation

    generation = task_schedule_generation(metadata)
    if generation:
        try:
            return resolve_run_at(generation["run_at"].replace("Z", "+00:00"), generation["timezone"])
        except (KeyError, ValueError):
            pass  # A damaged legacy schedule must not break the notice outbox.
    instant = _parse_iso_instant(created_at)
    if instant is None:
        raise ValueError("missing scheduler fire time")
    return instant.replace(second=0, microsecond=0)


def mark_restart_holds(conn: Connection, run_ids: list[str]) -> None:
    """Write the warning fact once, and never reset a Run's age or state."""
    metadata = agent_runs.c.metadata_json
    conn.execute(update(agent_runs).where(
        agent_runs.c.id.in_(run_ids), agent_runs.c.run_type == "scheduled",
        agent_runs.c.source_kind == "scheduler", agent_runs.c.status.in_(("queued", "running")),
        func.json_valid(metadata) == 1,
        func.coalesce(func.json_extract(metadata, "$.held_for_restart"), 0) != 1,
    ).values(metadata_json=func.json_set(metadata, "$.held_for_restart", func.json("true"))))


# One placeholder for the model sentence while the experiment is off by default.
_LATE_INPUT = "input={position} {kind}={origin} delivered={delivered} delay={seconds}s"


def late_task_hints(
    conn: Connection, run_ids: list[str], *, trigger: str = "scheduled", delivery_ids: list[str] | None = None,
) -> list[str]:
    """Use the original clock fire or dispatch, not the latest Delivery attempt."""
    from storage.background import _parse_iso_instant, task_schedule_generation
    from storage.state_switches import quota_auto_continue_enabled

    enabled = quota_auto_continue_enabled(conn)
    if not enabled and trigger != "scheduled":
        return []
    sources = {"scheduled": ("scheduler",), "watch": ("watch",), "agent_run": ("agent", "cli")}
    c = agent_runs.c
    stmt = select(c.id, c.delivery_id, c.source_kind, c.run_type, c.metadata_json, c.created_at).where(c.id.in_(run_ids))
    if not enabled:
        stmt = stmt.where(c.run_type == "scheduled", c.source_kind == "scheduler").order_by(c.created_at, c.id)
    try:
        rows = {row.id: row for row in conn.execute(stmt)}
    except Exception:
        if not enabled:
            raise
        logging.getLogger(__name__).warning("Late timing lookup failed for Run=%s", run_ids[0] if run_ids else None)
        return []
    # Labels and bodies follow Delivery FIFO. Include the ordinal even for equal
    # timestamps: the ordinary report-hint renderer deduplicates identical lines.
    positions = {key: i for i, key in enumerate(delivery_ids or (), 1)}
    now = datetime.now(timezone.utc)
    result = []
    for index, key in enumerate(run_ids if enabled else rows, 1):
        row = rows.get(key)
        if not row or row.run_type != trigger or row.source_kind not in sources.get(trigger, ()):
            continue
        if positions and row.delivery_id not in positions:
            continue
        scheduled = trigger == "scheduled"
        try:
            facts = json.loads(row.metadata_json) if scheduled else {}
            if not isinstance(facts, dict):
                facts = {}
            if scheduled:
                submitted = None
                if enabled and not task_schedule_generation(facts):
                    submitted = _parse_iso_instant(facts.get("quota_cron_due_at"))
                due = submitted or due_time(facts, row.created_at)
            else:
                due = _parse_iso_instant(row.created_at)
                if due is None:
                    continue
            delay = now - due
            if enabled and delay > TASK_IDLE_LIMIT:
                result.append(_LATE_INPUT.format(
                    position=positions.get(row.delivery_id, index), kind="due" if scheduled else "written",
                    origin=due.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    delivered=now.strftime("%Y-%m-%dT%H:%M:%SZ"), seconds=int(delay.total_seconds()),
                ))
                continue
        except (ValueError, TypeError, KeyError, OverflowError):
            # A missing/legacy timestamp must never prevent dispatch.
            continue
        if delay > TASK_IDLE_LIMIT or facts.get("held_for_restart") is True:
            seconds = max(0, int(delay.total_seconds()))
            elapsed = f"{seconds // 60} minutes" if seconds >= 120 else ("1 second" if seconds == 1 else f"{seconds} seconds")
            result.append(f"Scheduled for {due.isoformat()}; delivered {elapsed} late: "
                          "check that it still applies before acting.")
    return result
