"""Cron admission, discovery and claim-time facts. Only admission holds the writer."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import NAMESPACE_URL, uuid4, uuid5
from zoneinfo import ZoneInfo

from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import func, literal_column, select, text, tuple_, update
from sqlalchemy.engine import Engine

from config.json_time import parse_iso_datetime, json_loads
from storage.harness_delivery import TASK_IDLE_LIMIT
from storage.models import agent_runs, session_turns, task_clock
from storage.task_clock import CLOCK_KEY, SKIP_KEY, _optional_write

logger = logging.getLogger(__name__)
_LIMIT = 1_000_000


def recovery_load(engine: Engine, now: datetime, sessions: list[str]):
    from storage.background import _status_query_values
    from storage.quota_waits import pending_heads

    with engine.connect() as conn:
        busy = set()
        for offset in range(0, len(sessions), 200):
            busy.update(conn.scalars(select(session_turns.c.session_id).where(
                session_turns.c.session_id.in_(sessions[offset:offset + 200]), text("state in ('starting', 'active')"),
            )))
        r = agent_runs.c
        slots = select(r.session_id, r.legacy_session_key, r.definition_id, r.metadata_json)
        cutoff = (now - timedelta(minutes=10)).isoformat()
        running = _status_query_values('running')
        rows = conn.execute(slots.where(
            r.run_type == 'scheduled', r.status.in_(_status_query_values('queued') + running), r.created_at > cutoff,
        ).union_all(slots.where(
            r.run_type == 'task_escalation', r.status.in_(running), r.started_at > cutoff,
        )))
        owners = []
        for row in rows:
            meta = json_loads(row.metadata_json, {})
            if isinstance(meta, dict) and meta.get('scheduled_recovery') is True:
                owners.append(row[:3])
        waiting = pending_heads(conn, [sid for sid, _, _ in owners if sid], now=now)
        return [owner for owner in owners if owner[0] not in waiting], busy


def run_id(key, due):
    instant = datetime.fromisoformat(due).astimezone(timezone.utc).isoformat()
    return uuid5(NAMESPACE_URL, f'avibe:cron:{key}:{instant}').hex


def clock_row(key):
    return select(task_clock).where(task_clock.c.definition_id == key)


def _move(clock, position, *, reset=False):
    c = task_clock.c
    stmt = update(task_clock).where(c.definition_id == clock.definition_id, c.generation == clock.generation,
                                    c.through_utc == clock.through_utc).values(through_utc=position)
    if reset:
        logger.info('Reset future cron clock definition_id=%s through=%s', clock.definition_id, clock.through_utc)
        stmt = stmt.values(generation=uuid4().hex)
    return stmt


@dataclass(frozen=True)
class CronFire:
    clock: object
    due: str
    facts: dict
    paced: bool
    command: bool
    next_due: datetime


def admit(conn, definition, key, due, now, fire):
    """An optional live stamp can fail; a speculative poll must win the exact compare."""
    if fire:
        return fire.facts if conn.execute(_move(fire.clock, due)).rowcount else None
    facts = dict(through_utc=due, live_due=due)
    with _optional_write(conn, key):
        clock = conn.execute(clock_row(key)).first()
        if clock and (clock.cron, clock.timezone) == (definition['cron'], definition['timezone']):
            floor = datetime.fromisoformat(clock.through_utc)
            reset = floor - datetime.fromisoformat(now) > TASK_IDLE_LIMIT
            if not reset and floor < datetime.fromisoformat(due):
                facts.update(after=clock.through_utc, generation=clock.generation, cron=clock.cron,
                             timezone=clock.timezone, due=due, admitted=now)
            if reset or floor < datetime.fromisoformat(due):
                conn.execute(_move(clock, due, reset=reset))
    return facts


def covered_through(engine, key, generation, floor, before=None):
    """Walk past manual tails; a later page can contain a newer due on an older owner."""
    from storage.background import _status_query_values

    r = agent_runs.c
    runs = select(r.id, r.source_kind, r.run_type, r.created_at, r.updated_at, r.metadata_json).where(r.definition_id == key)
    for kind in (None, 'scheduled', 'task_escalation'):
        if not kind:
            live = _status_query_values('queued') + _status_query_values('running')
            page = runs.where(func.unlikely(r.status.in_(live)),
                              literal_column('+agent_runs.run_type').in_(('scheduled', 'task_escalation')))
        else:
            page = runs.where(r.run_type == kind).order_by(r.updated_at.desc(), r.id.desc()).limit(64)
        while True:
            with engine.connect() as conn:
                rows = conn.execute(page).all()
            for row in rows:
                if row.source_kind != 'scheduler':
                    continue
                meta = json_loads(row.metadata_json, {})
                # Recovered dates share the timing envelope, not cron coverage.
                if not isinstance(meta, dict) or (row.run_type == 'scheduled' and meta.get('task_schedule_consumed')):
                    continue
                facts = meta.get(SKIP_KEY if row.run_type == 'task_escalation' else CLOCK_KEY)
                if isinstance(facts, dict) and facts.get('generation') in (None, generation):
                    try:
                        point = datetime.fromisoformat(facts.get('through_utc'))
                    except (TypeError, ValueError):
                        continue
                    if point.tzinfo is None:
                        continue
                elif row.run_type == 'scheduled' and facts is None:
                    point = parse_iso_datetime(row.created_at).replace(second=0, microsecond=0)
                else:
                    continue
                if point > floor and (before is None or point < before):
                    floor = point
            if not kind or len(rows) < 64 or parse_iso_datetime(rows[-1].updated_at) <= floor:
                break
            page = runs.where(r.run_type == kind, tuple_(r.updated_at, r.id) < (rows[-1].updated_at, rows[-1].id)
                              ).order_by(r.updated_at.desc(), r.id.desc()).limit(64)
            yield None
    return floor


def _next(trigger, after):
    candidate = trigger.get_next_fire_time(None, after + timedelta(microseconds=1))
    if candidate is None:
        return datetime.max.replace(tzinfo=timezone.utc)  # Dormant until the next schedule edit.
    tick = candidate.astimezone(timezone.utc)
    if tick <= after:
        raise ValueError('non-increasing cron instant')
    return tick


def resolve(engine, key, facts, command, baseline):
    """Count only at claim, except for a command which will never be claimed."""
    due, floor, now = (datetime.fromisoformat(facts[k]) for k in ('due', 'after', 'admitted'))
    # Live admission can have read a clock left by a record-only binary.
    floor = max(floor, baseline)
    trigger = CronTrigger.from_crontab(facts['cron'], timezone=ZoneInfo(facts['timezone']))
    first = _next(trigger, floor)
    if first < due:
        covered = yield from covered_through(engine, key, facts['generation'], floor, due)
        first = _next(trigger, covered)
    if now - first <= TASK_IDLE_LIMIT:
        return
    tick, count = first, 0
    while tick <= due and not (tick == due and facts['live_due']):
        if command and now - tick <= TASK_IDLE_LIMIT:
            break
        if count == _LIMIT:
            raise ValueError('cron resolution limit')
        last, count = tick, count + 1
        if count % 512 == 0:
            yield None
        tick = _next(trigger, tick)
    if count:
        yield dict(facts, first_due=first.isoformat(), latest_due=last.isoformat(), missed_count=count, notice=True)


def discover(engine, task, now, baseline=datetime.min.replace(tzinfo=timezone.utc)):
    with engine.connect() as conn:
        clock = conn.execute(clock_row(task.id)).first()
    if not clock or (clock.cron, clock.timezone) != (task.cron, task.timezone):
        return
    floor = datetime.fromisoformat(clock.through_utc)
    if floor - now > TASK_IDLE_LIMIT:
        with engine.begin() as conn:
            conn.execute(_move(clock, now.isoformat(), reset=True))
        return
    floor = max(floor, baseline)
    trigger = CronTrigger.from_crontab(clock.cron, timezone=ZoneInfo(clock.timezone))
    first = _next(trigger, floor)
    if first <= now:
        floor = yield from covered_through(engine, task.id, clock.generation, floor)
        first = _next(trigger, floor)
    if first > now:
        yield first
        return
    # Find the last instant without enumerating the outage before admission.
    last, high = first, now
    while high - last >= timedelta(minutes=1):
        mid = last + (high - last) / 2
        tick = _next(trigger, mid - timedelta(microseconds=1))
        if tick > now:
            high = mid
        else:
            last = tick
    if now - last <= timedelta(seconds=30):
        yield last + timedelta(seconds=31)
        return
    old = now - (last if task.has_command else first) > TASK_IDLE_LIMIT
    due = last.isoformat()
    facts = dict(after=floor.isoformat(), admitted=now.isoformat(), generation=clock.generation, cron=clock.cron,
                 timezone=clock.timezone, due=due, through_utc=due, live_due=None if old else due)
    yield CronFire(clock, due, facts, old and not task.has_command, task.has_command, _next(trigger, last))
