"""Cron bookkeeping only. No enumeration, recovery or Run-history reads."""
from __future__ import annotations

import logging
from contextlib import contextmanager
from datetime import datetime
from typing import Any

from sqlalchemy import func, select, text, update
from sqlalchemy.engine import Connection, Engine

from config.json_time import json_dumps, json_loads, utc_now_iso
from storage.db import _is_sqlite_busy
from storage.models import agent_runs, state_meta, task_clock

logger = logging.getLogger(__name__)
CLOCK_KEY = "cron_fire"
SKIP_KEY = "cron_command_skip"

_ARMED = """FROM run_definitions d
WHERE d.definition_type='scheduled' AND d.enabled=1 AND d.deleted_at IS NULL AND d.retired_at IS NULL
AND d.schedule_type='cron' AND d.cron IS NOT NULL AND d.timezone IS NOT NULL"""
_RESET = """INSERT OR REPLACE INTO task_clock(definition_id, generation, cron, timezone, through_utc)
SELECT d.id, hex(randomblob(16)), d.cron, d.timezone, :now """ + _ARMED
_MISSING = """ AND NOT EXISTS (
                SELECT 1 FROM task_clock c WHERE c.definition_id=d.id AND c.cron=d.cron AND c.timezone=d.timezone
            )"""


def reset_cron_clock(conn: Connection, definition_id: str) -> None:
    conn.execute(text(_RESET + " AND d.id=:id"), {"now": utc_now_iso(), "id": definition_id})


_START = 'task_recovery.started_at'


def recovery_start(engine: Engine, fallback: datetime) -> datetime:
    with engine.connect() as conn:
        stamp = conn.scalar(select(state_meta.c.updated_at).where(state_meta.c.key == _START))
    return min(datetime.fromisoformat(stamp), fallback) if stamp else fallback


def seed_cron_clocks(engine: Engine, activation: str | None = None) -> tuple[str | None, bool]:
    """Seed missing clocks and latch the first recovery startup, not the migration date."""
    # The common restart must not join the writer queue. Even on the first
    # start give up immediately on contention, not after SQLite's busy timeout.
    with engine.begin() as conn:
        read = select(state_meta.c.updated_at).where(state_meta.c.key == _START)
        baseline = conn.scalar(read)
        now = utc_now_iso()
        future = baseline is not None and datetime.fromisoformat(baseline) > datetime.fromisoformat(now)
        missing = conn.execute(text("SELECT 1 " + _ARMED + _MISSING + " LIMIT 1")).first()
        if not missing and baseline is not None and not future:
            return baseline, True
        previous = int(conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one())
        try:
            conn.exec_driver_sql("PRAGMA busy_timeout=0")
            if missing:
                conn.execute(text(_RESET + _MISSING), {"now": activation or utc_now_iso()})
            if future:
                conn.execute(update(state_meta).where(state_meta.c.key == _START, state_meta.c.updated_at == baseline)
                             .values(updated_at=now))
                baseline = conn.scalar(read)
            elif baseline is None:
                conn.execute(state_meta.insert().prefix_with('OR IGNORE').values(
                    key=_START, value_json='true', updated_at=activation or now,
                ))
                baseline = conn.scalar(read)
            return baseline, True
        except Exception as exc:
            if conn.invalidated or not _is_sqlite_busy(exc):
                raise
            logger.warning("Cron clock seed deferred: writer busy")
            return now if future else baseline, False
        finally:
            if not conn.invalidated:
                try:
                    conn.exec_driver_sql(f"PRAGMA busy_timeout={previous}")
                except Exception:
                    conn.invalidate()
                    raise


@contextmanager
def _optional_write(conn: Connection, definition_id: str):
    try:
        with conn.begin_nested():
            yield
    except Exception:
        # Never mistake loss of the enclosing writer for a local statement fault.
        if conn.invalidated or not conn.connection.dbapi_connection.in_transaction:
            raise
        logger.warning("Cron clock write failed for definition_id=%s", definition_id)


def remove_cron_clock(conn: Connection, definition_id: str) -> None:
    with _optional_write(conn, definition_id):
        conn.execute(task_clock.delete().where(task_clock.c.definition_id == definition_id))


def record_fire(conn: Connection, definition, definition_id: str, due: str, metadata: dict[str, Any], *,
                blocked: bool = False, escalation: bool = False) -> bool:
    """The caller holds the enqueue writer. Only a compatible owner can cover a refusal."""
    key = SKIP_KEY if escalation else CLOCK_KEY
    prior = metadata.get(key) if blocked else None
    expected = prior.get("generation") if isinstance(prior, dict) else None
    if blocked and not escalation and not expected:
        return False
    c = task_clock.c
    conditions = [
        c.definition_id == definition_id, c.cron == definition["cron"], c.timezone == definition["timezone"],
        func.julianday(c.through_utc) < func.julianday(due),
    ]
    if blocked and not escalation:
        conditions.append(c.generation == expected)
    statement = update(task_clock).where(*conditions).values(through_utc=due).returning(c.generation)
    generation = None
    with _optional_write(conn, definition_id):
        generation = conn.execute(statement).scalar_one_or_none()
        if generation is None and (blocked or conn.scalar(select(c.generation).where(c.definition_id == definition_id))):
            return False  # Already covered, before the reset, or a different owner.
        # A missing clock after a busy seed leaves the live due unversioned.
    if blocked and not generation:
        # The optional UPDATE failed. Do not attach a new generation's skip
        # to an incompatible Run. The read is needed only on this fault path.
        with _optional_write(conn, definition_id):
            generation = conn.execute(select(c.generation).where(*conditions)).scalar_one_or_none()
        if not generation:
            return False
    if blocked and expected == generation:
        # A previous fault can leave the blocker ahead of the table.
        previous = prior.get("through_utc")
        if isinstance(previous, str) and datetime.fromisoformat(previous) >= datetime.fromisoformat(due):
            return False
        prior["through_utc"] = due
    else:
        facts = {"through_utc": due}
        if generation:
            facts["generation"] = generation
        if not blocked:
            facts["live_due"] = due
        metadata[key] = facts
    return True


def cover_blocker(conn: Connection, definition, definition_id: str, due: str, blocker: str, *, command: bool) -> None:
    r = agent_runs.c
    row = conn.execute(select(r.run_type, r.metadata_json).where(r.id == blocker)).one()
    escalation = command and row.run_type == "task_escalation"
    if row.run_type != "scheduled" and not escalation:
        return
    metadata = json_loads(row.metadata_json, {})
    if isinstance(metadata, dict) and record_fire(
        conn, definition, definition_id, due, metadata, blocked=True, escalation=escalation,
    ):
        conn.execute(update(agent_runs).where(r.id == blocker).values(metadata_json=json_dumps(metadata)))
