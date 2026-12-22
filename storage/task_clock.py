"""Cron coverage. A completed Task and a covered scheduler instant are different facts."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import case, select, text, tuple_, update
from sqlalchemy.engine import Connection, Engine

from config.json_time import json_dumps, json_loads, utc_now_iso
from storage.models import agent_runs, task_clock

logger = logging.getLogger(__name__)
CLOCK_KEY = "cron_fire"

# Re-read the post-image inside the intent writer. Never copy a cursor from a
# mutable definition, nor advance one because a Run happened to finish.
_RESET = """INSERT OR REPLACE INTO task_clock(definition_id, generation, cron, timezone, through_utc)
SELECT d.id, hex(randomblob(16)), d.cron, d.timezone, :now FROM run_definitions d
WHERE d.definition_type='scheduled' AND d.enabled=1 AND d.deleted_at IS NULL AND d.retired_at IS NULL
AND d.schedule_type='cron' AND d.cron IS NOT NULL AND d.timezone IS NOT NULL"""


def reset_cron_clock(conn: Connection, definition_id: str) -> None:
    conn.execute(text(_RESET + " AND d.id=:id"), {"now": utc_now_iso(), "id": definition_id})


def seed_cron_clocks(engine: Engine) -> None:
    """First observation, including schedules created/changed by a previous binary."""
    with engine.begin() as conn:
        conn.execute(text(_RESET + """ AND NOT EXISTS (
            SELECT 1 FROM task_clock c WHERE c.definition_id=d.id AND c.cron=d.cron AND c.timezone=d.timezone
        )"""), {"now": utc_now_iso()})


def _latest_coverage(engine: Engine, clock: Any, floor: datetime) -> datetime:
    """Only on a gap. A downgrade (or failed cursor write) can leave a newer Run.

    Limit BEFORE filtering: an arbitrary number of manual Runs may follow the
    scheduler Run. Release the snapshot between keyset pages, never hold a writer.
    """
    r = agent_runs.c
    # Don't load manual payloads. The planner must walk the chronological
    # index, not filter by source before applying the page bound.
    evidence = case(((r.source_kind == "scheduler") & (r.run_type == "scheduled"), r.metadata_json))
    page = select(r.created_at, r.id, evidence.label("metadata_json")).where(
        r.definition_id == clock.definition_id, r.created_at >= clock.through_utc,
    ).order_by(r.created_at.desc(), r.id.desc()).limit(64)
    stmt = page
    while True:
        with engine.connect() as conn:
            rows = conn.execute(stmt).all()
        for row in rows:
            if row.metadata_json is None:
                continue
            metadata = json_loads(row.metadata_json, {})
            facts = metadata.get(CLOCK_KEY) if isinstance(metadata, dict) else None
            if isinstance(facts, dict) and facts.get("generation") == clock.generation:
                return max(floor, _instant(facts["through_utc"]))
            if not facts and not (isinstance(metadata, dict) and metadata.get("task_schedule_consumed")):
                return max(floor, _instant(row.created_at).replace(second=0, microsecond=0))
        if len(rows) < 64:
            return floor
        stmt = page.where(tuple_(r.created_at, r.id) < (rows[-1].created_at, rows[-1].id))


def _instant(value: str) -> datetime:
    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if instant.tzinfo is None:
        raise ValueError("expected an absolute scheduler instant")
    return instant.astimezone(timezone.utc)


@dataclass(frozen=True)
class CronFire:
    generation: str
    previous: str
    due: str
    missed: dict[str, Any] | None

    def facts(self) -> dict[str, Any]:
        return {"generation": self.generation, "through_utc": self.due, "live_due": self.due, **(self.missed or {})}


def plan_live_fire(engine: Engine, definition_id: str, due_at: str) -> CronFire | None:
    """Off-loop, before taking the writer. Count only the instants BEFORE the live tick."""
    with engine.connect() as conn:
        clock = conn.execute(select(task_clock).where(task_clock.c.definition_id == definition_id)).first()
    if not clock:
        return None
    due, floor = _instant(due_at), _instant(clock.through_utc)
    if due <= floor:
        return None
    trigger = CronTrigger.from_crontab(clock.cron, timezone=ZoneInfo(clock.timezone))
    tick = trigger.get_next_fire_time(None, floor + timedelta(microseconds=1))
    if tick and tick.astimezone(timezone.utc) < due:
        floor = _latest_coverage(engine, clock, floor)
        tick = trigger.get_next_fire_time(None, floor + timedelta(microseconds=1))
    first: datetime | None = None
    last: datetime | None = None
    count = 0
    while tick and tick.astimezone(timezone.utc) < due:
        current = tick.astimezone(timezone.utc)
        if last is not None and current <= last:
            raise ValueError("cron did not advance")
        first, last, count = first or current, current, count + 1
        tick = trigger.get_next_fire_time(tick, due)
    if not tick or tick.astimezone(timezone.utc) != due:
        return None
    missed = None if first is None or last is None else {
        "first_due": first.isoformat(), "latest_due": last.isoformat(), "missed_count": count,
    }
    return CronFire(clock.generation, clock.through_utc, due.isoformat(), missed)


def advance(conn: Connection, definition_id: str, fire: CronFire, *, blocker: str | None = None,
            command: bool = False) -> bool:
    """Return whether to stamp the plan. A CAS miss invalidates the facts;
    a failed optional write leaves the Run as evidence for later repair.
    """
    try:
        with conn.begin_nested():
            folded = None
            if blocker and not command:
                row = conn.execute(select(agent_runs.c.run_type, agent_runs.c.metadata_json).where(
                    agent_runs.c.id == blocker,
                )).one()
                metadata = json_loads(row.metadata_json, {})
                facts = metadata.get(CLOCK_KEY) if isinstance(metadata, dict) else None
                if (row.run_type != "scheduled" or not isinstance(facts, dict)
                        or facts.get("generation") != fire.generation):
                    # E.g. an already-consumed date replaced by this cron. It
                    # will fail its own generation check, not cover this fire.
                    return False
                facts["through_utc"] = fire.due
                if fire.missed:
                    facts.setdefault("first_due", fire.missed["first_due"])
                    facts["latest_due"] = fire.missed["latest_due"]
                    facts["missed_count"] = facts.get("missed_count", 0) + fire.missed["missed_count"]
                folded = json_dumps(metadata)
            # A command blocked by its own escalation is a skip, never
            # another missed command that would itself cause an escalation.
            c = task_clock.c
            changed = conn.execute(update(task_clock).where(
                c.definition_id == definition_id, c.generation == fire.generation, c.through_utc == fire.previous,
            ).values(through_utc=fire.due))
            if not changed.rowcount:
                return False
            if folded is not None:
                conn.execute(update(agent_runs).where(agent_runs.c.id == blocker).values(metadata_json=folded))
    except Exception:
        if conn.invalidated or not conn.connection.dbapi_connection.in_transaction:
            raise
        logger.warning("Cron coverage write failed for definition_id=%s", definition_id)
    return True
