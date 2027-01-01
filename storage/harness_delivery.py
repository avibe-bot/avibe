"""Deadlines for unconfirmed steers and unstarted Harness tasks."""
from __future__ import annotations

import json
import logging
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, literal_column, select, update
from sqlalchemy.engine import Connection, Engine

from storage import message_deliveries as deliveries
from storage.optional_step import StepFailed, optional_step
from storage.agent_session_rows import reserve_write_lock
from storage.background_turn_runs import (
    _defer_queue_updated_from_connection,
    run_update_event_transaction,
    settle_agent_runs_for_turn_in_connection,
)
from storage.models import agent_runs, message_deliveries, session_turns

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
    try:
        with optional_step(conn):
            from storage.quota_continuations import record_closed

            record_closed(conn, row, run_ids, reason)
    except StepFailed:
        logging.getLogger(__name__).warning("Quota closure recording failed for Delivery=%s", row["id"])
    if run_ids:
        settle_agent_runs_for_turn_in_connection(
            conn, run_ids, ok=False, error=reason,
            delivery_failure={"reason": reason, "sent_time": (row["current_attempt_opened_at"] or row["submitted_at"])[:19] + "Z"},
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


def _overtakes(conn: Connection, run) -> int:
    if run.source_kind != "agent" or not (run.source_actor or "").strip():
        return 0
    # The pair index ends in rowid: stored later even if the clock went backwards.
    # Bound candidates BEFORE filtering, including canceled or never accepted Runs.
    # Unary + keeps SQLite on ID seeks, not state or Session scans after ANALYZE.
    seqs = conn.exec_driver_sql("""SELECT coalesce(m.context_seq, 0) FROM (
        SELECT delivery_id, session_id, run_type, cancel_requested, status
        FROM agent_runs INDEXED BY ix_agent_runs_source_session
        WHERE source_kind='agent' AND session_id=? AND source_actor=? AND rowid>?
        ORDER BY rowid DESC LIMIT 64) b
        CROSS JOIN message_deliveries d ON d.id=b.delivery_id AND +d.session_id=b.session_id
        CROSS JOIN messages m ON m.id=d.message_id AND +m.session_id=b.session_id
        CROSS JOIN session_turns t ON t.id=d.turn_id AND +t.session_id=b.session_id
        CROSS JOIN agent_sessions s ON s.id=b.session_id AND +s.agent_backend=t.backend
        WHERE b.run_type='agent_run' AND b.cancel_requested=0
        AND b.status IN ('running','processing','succeeded','completed','failed')
        AND +d.state='accepted' AND d.turn_id IS NOT ?
        AND coalesce(m.context_seq, 0) > coalesce((SELECT max(context_seq) FROM agent_events
            INDEXED BY ix_agent_events_session_type_context_seq
            WHERE session_id=? AND event_type='context_return'), -1)""",
        (run.session_id, run.source_actor, run.position, run.target, run.session_id)).scalars().all()
    if not seqs:
        return 0
    from core.agent_core.harness.projection import is_reset_payload
    # Stop at a reset, not a summary. Don't claim evidence beyond the bounded read.
    cuts = conn.exec_driver_sql("""SELECT context_seq, content_json
        FROM agent_events INDEXED BY ix_agent_events_session_type_context_seq
        WHERE session_id=? AND event_type='context_compaction' AND context_seq>?
        ORDER BY context_seq DESC LIMIT 9""", (run.session_id, min(seqs)))
    for index, (seq, payload) in enumerate(cuts):
        if index == 8 or is_reset_payload(seq, json.loads(payload)):
            return sum(s > seq for s in seqs)
    return len(seqs)


def reworded(metadata: dict, *, by: str | None) -> None:
    """Whose words a Task has now, for the line it comes back under (``whose_note``). ``by``: None at a terminal, which can be
    the user himself."""
    metadata["words"] = {"by": by, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


#: In the facts of a Run of a Watch: its text brings the note of whoever set it, and not only what its command printed, or a notice of Avibe's own.
WITH_ITS_NOTE = "with_its_note"


def whose_note(conn: Connection, run_ids: list[str], receiver: str) -> dict[str, str]:
    """Who wrote the words of each Task or Watch that comes back, and when, said in its line: a note is nobody's consent.

    A small model took "delete the old drafts", which it had written itself, for the yes the user had not given yet
    (Product, 2026-12-27). The Session that set it is on record with it; one set at a terminal names nobody. The Run took a
    copy along with the words, so a change made since says nothing about these. What a Session waits for says so itself
    (``storage.matters.whose``). Of a Watch that is said of the note alone, where one went along (``WITH_ITS_NOTE``): what its command
    printed can be the user's own yes, or a stranger's, and stands below a line of its own (``core.watches.PRINTED``).
    """
    from storage.rooms import address_of

    result = {}
    for run_id, kind, metadata, created_at in conn.exec_driver_sql("""
        SELECT r.id, r.run_type, r.metadata_json, d.created_at
        FROM json_each(?) j CROSS JOIN agent_runs r ON r.id = j.value LEFT JOIN run_definitions d ON d.id = r.definition_id
        WHERE (r.run_type, r.source_kind) IN (VALUES ('scheduled', 'scheduler'), ('watch', 'watch'))""", (json.dumps(run_ids),)):
        try:
            facts = json.loads(metadata)
            words = facts.get("words") or {"by": (facts.get("created_by") or {}).get("caller", {}).get("session_id"), "at": created_at}
            if not words["by"] or kind == "watch" and facts.get(WITH_ITS_NOTE) is not True:
                continue
            when = ""
            with suppress(Exception):  # Without a time that can be read, the writer alone.
                when = f" {datetime.fromisoformat(words['at'].replace('Z', '+00:00')).astimezone():%m-%d %H:%M}"
            by = f"by {'you' if words['by'] == receiver else address_of(words['by'], conn=conn)}{when}"
            result[run_id] = f"noted {by}" if kind == "watch" else f"written {by}, not by the user"
        except Exception:
            # What nobody can read must never keep a Task from starting.
            logging.getLogger(__name__).warning("The writer of Run=%s could not be read", run_id, exc_info=True)
    return result


def late_facts(
    conn: Connection, run_ids: list[str], *, trigger: str = "scheduled", warn_for: set[str] | None = None,
) -> dict[str, str]:
    """What the line of an input says of each Run that comes late, or after newer ones: its time here, and how late.

    A Task keeps its due time; a Watch or dispatch keeps its original Run time.
    """
    from core.agent_input import _mention, _token
    from storage.background import _parse_iso_instant

    now = datetime.now(timezone.utc)
    c = agent_runs.c
    scheduled = trigger == "scheduled"
    if scheduled:
        rows = conn.execute(select(c.id, c.metadata_json, c.created_at).where(
            c.id.in_(run_ids), c.run_type == "scheduled", c.source_kind == "scheduler",
        ).order_by(c.created_at, c.id))
    else:
        if trigger not in ("watch", "agent_run") or not run_ids:
            return {}
        from storage.background_failure_notices import WATCH_HOOK_OUTCOME_EVENT, WATCH_HOOK_OUTCOME_METADATA_KEY

        sources = ("watch",) if trigger == "watch" else ("agent", "cli")
        stmt = select(c.id, c.created_at, c.run_type, c.source_kind, c.metadata_json).where(c.id.in_(run_ids))
        if trigger == "agent_run":
            d = message_deliveries.c
            stmt = stmt.join(message_deliveries, d.id == c.delivery_id).add_columns(
                c.source_actor, c.session_id, d.session_id.label("receiver"),
                literal_column("agent_runs.rowid").label("position"),
                func.coalesce(d.turn_id, d.current_target_turn_id).label("target"))
        written = {}
        senders = set()
        try:
            for row in conn.execute(stmt):
                if trigger == "agent_run":
                    if row.receiver != row.session_id:
                        continue
                    senders.add((row.source_kind, row.source_actor))
                if row.run_type != trigger or row.source_kind not in sources:
                    continue
                if trigger == "watch":
                    # Only a detected event, not a waiter failure, repair or retry notice.
                    try:
                        hook = json.loads(row.metadata_json)
                    except (ValueError, TypeError):
                        continue
                    if not isinstance(hook, dict) or hook.get(WATCH_HOOK_OUTCOME_METADATA_KEY) != WATCH_HOOK_OUTCOME_EVENT:
                        continue
                written[row.id] = row
        except Exception:
            logging.getLogger(__name__).warning("Late timing lookup failed for Run=%s", run_ids[0])
            return {}
        # Delivery FIFO, not timestamp order. Only the same Run is a duplicate.
        rows = ((key, written[key], written[key].created_at) for key in dict.fromkeys(run_ids) if key in written)

    result = {}
    for run_id, metadata, created_at in rows:
        try:
            facts = json.loads(metadata) if scheduled else {}
            if scheduled:
                from storage.missed_task_lines import render_agent_missed_line

                missed_line = render_agent_missed_line(facts, now=now, on_time_limit=TASK_IDLE_LIMIT)
                if missed_line is not None:
                    result[run_id] = missed_line
                    continue
            due = due_time(facts, created_at) if scheduled else _parse_iso_instant(created_at)
            if due is None:
                continue
            delay = now - due
            here = due.astimezone()
            when = f"{'due' if scheduled else 'written'} {here:{'%H:%M' if here.date() == now.astimezone().date() else '%m-%d %H:%M'}}"
        except Exception:
            # A missing/legacy timestamp must never prevent dispatch.
            continue
        if trigger == "agent_run":
            try:
                if count := _overtakes(conn, metadata):
                    noun = "message" if count == 1 else "messages"
                    sender = "this sender"
                    if len(senders) > 1:
                        # A shadowed Bot handle must keep the Session address captured at admission.
                        saved = deliveries._json_object(metadata.metadata_json).get("message_sender")
                        sender = _token(saved) or _mention(_token(metadata.source_actor))
                    result[run_id] = f"{when}, before {count} newer {noun} from {sender} that you already have"
                    continue
            except Exception:
                pass  # Missing evidence of an overtake must not hide a known delay.
        if delay > TASK_IDLE_LIMIT or (isinstance(facts, dict) and facts.get("held_for_restart") is True):
            seconds = max(0, int(delay.total_seconds()))
            elapsed = f"{seconds // 60} minutes" if seconds >= 120 else ("1 second" if seconds == 1 else f"{seconds} seconds")
            result[run_id] = f"{when}, {elapsed} late"
            if warn_for is not None:
                warn_for.add(run_id)  # Only an ordinary delay warrants the separate late instruction.
    return result
