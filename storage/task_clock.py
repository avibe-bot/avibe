"""Cron coverage. A completed Task and a covered scheduler instant are different facts."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator
from zoneinfo import ZoneInfo

from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import case, select, text, tuple_, update
from sqlalchemy.engine import Connection, Engine

from config.json_time import json_dumps, json_loads, utc_now_iso
from storage.db import retry_sqlite_write
from storage.models import agent_runs, run_definitions, task_clock

logger = logging.getLogger(__name__)
CLOCK_KEY = "cron_fire"
_SKIP_KEY = "cron_command_skip"

# Re-read the post-image inside the intent writer. Never copy a cursor from a
# mutable definition, nor advance one because a Run happened to finish.
_RESET = """INSERT OR REPLACE INTO task_clock(definition_id, generation, cron, timezone, through_utc)
SELECT d.id, hex(randomblob(16)), d.cron, d.timezone, :now FROM run_definitions d
WHERE d.definition_type='scheduled' AND d.enabled=1 AND d.deleted_at IS NULL AND d.retired_at IS NULL
AND d.schedule_type='cron' AND d.cron IS NOT NULL AND d.timezone IS NOT NULL"""


def reset_cron_clock(conn: Connection, definition_id: str) -> None:
    conn.execute(text(_RESET + " AND d.id=:id"), {"now": utc_now_iso(), "id": definition_id})


def remove_cron_clock(conn: Connection, definition_id: str) -> None:
    conn.execute(task_clock.delete().where(task_clock.c.definition_id == definition_id))


def _instant(value: str) -> datetime:
    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if instant.tzinfo is None:
        raise ValueError("expected an absolute scheduler instant")
    return instant.astimezone(timezone.utc)


def _armed_clocks():
    d, c = run_definitions.c, task_clock.c
    return select(task_clock).join(run_definitions, d.id == c.definition_id).where(
        d.definition_type == "scheduled", d.enabled == 1, d.retired_at.is_(None), d.deleted_at.is_(None),
        d.schedule_type == "cron", d.cron == c.cron, d.timezone == c.timezone,
    )


def _advance_statement(clock, due: str):
    c = task_clock.c
    return update(task_clock).where(
        c.definition_id == clock.definition_id, c.generation == clock.generation, c.through_utc == clock.through_utc,
    ).values(through_utc=due)


def seed_cron_clocks(engine: Engine) -> None:
    """Off-loop, before starting the scheduler. Only startup checks for old writers."""
    def seed():
        with engine.begin() as conn:
            conn.execute(text(_RESET + """ AND NOT EXISTS (
                SELECT 1 FROM task_clock c WHERE c.definition_id=d.id AND c.cron=d.cron AND c.timezone=d.timezone
            )"""), {"now": utc_now_iso()})

    retry_sqlite_write(seed)
    with engine.connect() as conn:
        clocks = conn.execute(_armed_clocks()).all()
    now = _instant(utc_now_iso()).replace(second=0, microsecond=0)
    for clock in clocks:
        try:
            floor = _instant(clock.through_utc)
            if floor >= now:
                continue
            newer = _latest_coverage(engine, clock, floor)
            if newer > floor:
                with engine.begin() as conn:
                    conn.execute(_advance_statement(clock, newer.isoformat()))
        except Exception:
            logger.warning("Could not restore cron coverage for definition_id=%s", clock.definition_id)


def _evidence(row, clock) -> datetime | None:
    metadata = json_loads(row.metadata_json, {})
    if not isinstance(metadata, dict):
        return None
    key = _SKIP_KEY if row.run_type == "task_escalation" else CLOCK_KEY
    facts = metadata.get(key)
    if isinstance(facts, dict) and facts.get("generation") == clock.generation:
        return _instant(facts["through_utc"])
    if row.run_type == "scheduled" and not facts and not metadata.get("task_schedule_consumed"):
        # A predecessor did not retain nominal due, only the enqueue minute.
        return _instant(row.created_at).replace(second=0, microsecond=0)
    return None


def _latest_coverage(engine: Engine, clock, floor: datetime) -> datetime:
    """Predecessor reconciliation only, never on a firing or a periodic pass.

    Limit BEFORE filtering: an arbitrary number of manual Runs may follow the
    scheduler Run. Release the snapshot between keyset pages, never hold a writer.
    A blocked tick extends an existing Run's coverage, not its creation time.
    Seek through the latest scheduler owner even when it predates the clock.
    """
    r = agent_runs.c
    evidence = case(((r.source_kind == "scheduler") & r.run_type.in_(("scheduled", "task_escalation")), r.metadata_json))
    page = select(r.created_at, r.id, r.run_type, evidence.label("metadata_json")).where(
        r.definition_id == clock.definition_id,
    ).order_by(r.created_at.desc(), r.id.desc()).limit(64)
    stmt = page
    while True:
        with engine.connect() as conn:
            rows = conn.execute(stmt).all()
        for row in rows:
            if row.metadata_json is None:
                continue
            if (due := _evidence(row, clock)) is not None:
                return max(floor, due)
            if row.run_type == "scheduled" and _instant(row.created_at) < floor:
                # The preceding generation cannot have owned a later tick.
                return floor
        if len(rows) < 64:
            return floor
        stmt = page.where(tuple_(r.created_at, r.id) < (rows[-1].created_at, rows[-1].id))


@dataclass(frozen=True)
class CronFire:
    clock: Any
    due: str
    missed: dict[str, Any]
    repairs: dict[str, str]

    def facts(self) -> dict[str, Any]:
        return {"generation": self.clock.generation, "through_utc": self.due, "live_due": self.due, **self.missed}

    def advance(self, conn: Connection, run_id: str) -> bool:
        """Commit evidence on the Run even if the optional clock UPDATE fails.

        The hint names a PK, not a decision: it can point to a rolled-back Run.
        Recheck generation and position before attributing anything to a Run.
        """
        key = self.clock.definition_id
        try:
            with conn.begin_nested():
                return bool(conn.execute(_advance_statement(self.clock, self.due)).rowcount)
        except Exception:
            if conn.invalidated or not conn.connection.dbapi_connection.in_transaction:
                raise
            logger.warning("Cron coverage write failed for definition_id=%s", key)
            try:
                current = conn.execute(_armed_clocks().where(task_clock.c.definition_id == key)).first()
            except Exception:
                if conn.invalidated or not conn.connection.dbapi_connection.in_transaction:
                    raise
                return False
            if current != self.clock:
                return False
            self.repairs[key] = run_id
            return True

    def fold(self, conn: Connection, run_id: str, metadata: dict, *, escalation: bool = False) -> bool:
        """The blocker update itself is mandatory and outside the optional savepoint."""
        key = _SKIP_KEY if escalation else CLOCK_KEY
        facts = metadata.get(key)
        if escalation and (not isinstance(facts, dict) or facts.get("generation") != self.clock.generation):
            # A command's own unstarted failure report must not cause another
            # failure report. Preserve older outage evidence separately.
            facts = {"generation": self.clock.generation}
        if not isinstance(facts, dict) or facts.get("generation") != self.clock.generation:
            return False  # e.g. a consumed date replaced by this cron
        if not self.advance(conn, run_id):
            return False
        facts["through_utc"] = self.due
        if self.missed:
            facts.setdefault("first_due", self.missed["first_due"])
            facts["latest_due"] = self.missed["latest_due"]
            facts["missed_count"] = facts.get("missed_count", 0) + self.missed["missed_count"]
        metadata[key] = facts
        return True

    def cover_blocker(self, conn: Connection, blocker: str, *, command: bool) -> None:
        r = agent_runs.c
        row = conn.execute(select(r.run_type, r.metadata_json).where(r.id == blocker)).one()
        escalation = command and row.run_type == "task_escalation"
        if row.run_type != "scheduled" and not escalation:
            return
        metadata = json_loads(row.metadata_json, {})
        if isinstance(metadata, dict) and self.fold(conn, blocker, metadata, escalation=escalation):
            conn.execute(update(agent_runs).where(r.id == blocker).values(metadata_json=json_dumps(metadata)))


def live_fire_steps(engine: Engine, definition_id: str, due_at: str, repairs: dict[str, str]) -> Iterator[CronFire | None]:
    """Yield between worker slices; no writer or read snapshot spans a yield."""
    with engine.connect() as conn:
        clock = conn.execute(_armed_clocks().where(task_clock.c.definition_id == definition_id)).first()
        if not clock:
            return
        due, floor = _instant(due_at), _instant(clock.through_utc)
        if run_id := repairs.get(definition_id):
            r = agent_runs.c
            row = conn.execute(select(r.created_at, r.run_type, r.metadata_json).where(
                r.id == run_id, r.definition_id == definition_id, r.source_kind == "scheduler",
            )).first()
            if row and (covered := _evidence(row, clock)) is not None and covered > floor:
                floor = covered
            elif repairs.get(definition_id) == run_id:
                repairs.pop(definition_id, None)
    if due <= floor:
        return
    trigger = CronTrigger.from_crontab(clock.cron, timezone=ZoneInfo(clock.timezone))
    tick = trigger.get_next_fire_time(None, floor + timedelta(microseconds=1))
    first = last = None
    count = 0
    while tick and tick.astimezone(timezone.utc) < due:
        current = tick.astimezone(timezone.utc)
        if last is not None and current <= last:
            raise ValueError("cron did not advance")
        first, last, count = first or current, current, count + 1
        tick = trigger.get_next_fire_time(tick, due)
        if count % 512 == 0:
            yield None
    if not tick or tick.astimezone(timezone.utc) != due:
        return
    missed = {} if first is None or last is None else {
        "first_due": first.isoformat(), "latest_due": last.isoformat(), "missed_count": count,
    }
    yield CronFire(clock, due.isoformat(), missed, repairs)
