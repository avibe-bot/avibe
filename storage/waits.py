"""A single, read-only projection of scheduled Tasks and Watches for Harness."""

from __future__ import annotations

import json
import re

from sqlalchemy import and_, case, func, or_, select

from storage import background as bg
from storage.agent_session_rows import hidden_bot_session_ids
from storage.models import agent_runs, agent_sessions, run_definitions
from storage.pagination import PageRequest

GROUPS = ("waiting", "paused", "finished", "problem")
d = run_definitions.c
s = agent_sessions.c


def _owner_id():
    creator = case((d.definition_type == "scheduled", bg.definition_owner_session_id_expression()))
    live = select(s.id).where(s.id == creator, s.status != "archived").correlate(run_definitions).scalar_subquery()
    return func.coalesce(live, func.nullif(bg.definition_binding_column(d.session_id), ""))


def _bots(conn):
    from core.bots import list_visible_bots_in

    return {bot.session_id: bot for bot in list_visible_bots_in(conn)}


def _owners(conn, ids, bots):
    if not ids:
        return {}
    hidden_bots = hidden_bot_session_ids(conn, can_read=True)
    sid = _owner_id()
    stmt = select(d.id, sid, s.title, s.status).select_from(
        run_definitions.outerjoin(agent_sessions, s.id == sid)
    ).where(d.id.in_(ids))
    result = {}
    for key, session_id, title, status in conn.execute(stmt):
        bot = bots.get(session_id)
        deleted = bool(session_id and (not status or status == "archived"))
        hidden = deleted or (session_id in hidden_bots and not bot)
        result[key] = dict(session_id=session_id, title=None if hidden else title,
                           handle=bot.handle if bot and not hidden else None, deleted=deleted)
    return result


def _matches(store, query, bots, *, conn=None):
    pattern = bg._like_contains_pattern(query)
    matches = [sid for sid, bot in bots.items() if query.casefold() in bot.display_name.casefold()
               or query.casefold() in bot.handle.casefold()]
    hidden_bots = hidden_bot_session_ids(conn, can_read=True) if conn is not None else set()
    not_hidden_bot = s.id.not_in(sorted(hidden_bots)) if hidden_bots else True
    names = select(s.id).where(s.status != "archived", or_(
        s.id.in_(matches),
        and_(s.title.like(pattern, escape=bg._LIKE_ESCAPE),
             or_(not_hidden_bot, s.id.in_(bots))),
    ))
    return or_(
        _owner_id().in_(names),
        *(d.id.in_(store._definitions_query(kind, columns=d.id, query=query)) for kind in ("scheduled", "watch")),
    )


def _in_ids(ids):
    # History matches and tripped Watches can exceed SQLite's bind limit.
    return d.id.in_(select(func.json_each(json.dumps(list(ids))).table_valued("value").c.value))


def _lifecycle(flying):
    task, watch = (bg.definition_lifecycle_expression(k, in_flight_ids=flying) for k in ("scheduled", "watch"))
    state = case((d.definition_type == "watch", watch), else_=task)
    # Only this list treats an unmarked completed once cycle as terminal. It
    # isn't proof of retirement for a supervisor or a resume decision.
    legacy = and_(d.definition_type == "watch", func.coalesce(func.nullif(d.mode, ""), "once") == "once",
                  func.nullif(d.last_finished_at, "").is_not(None), state == "paused")
    return case((legacy, "finished"), else_=state)


def add_wait_detail(store, row: dict | None) -> None:
    if row:
        with store.engine.connect() as conn, bg._sqlite_read_snapshot(conn):
            key = row["id"]
            row["owner"] = _owners(conn, [key], _bots(conn)).get(
                key, dict(session_id=None, title=None, handle=None, deleted=False))
        state = row["lifecycle_state"]
        if state == "paused" and row.get("mode") == "once" and row.get("last_finished_at"):
            state = "finished"
        row["wait_group"] = "waiting" if state == "running" else state


def _self_paused():
    meta = case((func.json_valid(d.metadata_json), d.metadata_json), else_="{}")
    return or_(
        and_(d.definition_type == "scheduled", func.trim(func.coalesce(bg.definition_binding_column(d.session_id), "")) == "",
             func.json_extract(meta, "$.orphaned_task_owner.reason_code") == bg.TASK_OWNER_UNAVAILABLE_REASON_CODE,
             func.trim(func.json_extract(meta, "$.orphaned_task_owner.owner_session_id")) != ""),
        and_(d.definition_type == "watch", func.json_extract(meta, "$.watch_circuit_breaker.status") == "tripped"),
    )


def _enrich(store, conn, records):
    rows = []
    for kind, decode in (("scheduled", store._scheduled_task_from_row), ("watch", store._watch_from_row)):
        batch = [decode(r) for r in records if r["definition_type"] == kind]
        if batch:
            store._enrich_definitions(batch, conn, definition_type=kind)
            for row in batch:
                row["kind"] = "task" if kind == "scheduled" else "watch"
            rows.extend(batch)
    return rows


def _next(row):
    instant = bg._parse_iso_instant(row["next_run_at"])
    start = bg._parse_iso_instant(row["waiting_since"])
    return (instant is None, instant, start is None, start, row["id"])


def _present(row, owner, problems):
    name = (row.get("name") or "").strip()
    if not name:
        text = row.get("message") or row.get("shell_command") or " ".join(row.get("command") or [])
        name = re.split(r"(?<=[.!?])\s|(?<=[。！？])|\n", text.strip(), maxsplit=1)[0][:160]
    return {
        **{k: row[k] for k in ("id", "kind", "lifecycle_state", "health", "consecutive_failures",
                                "next_run_at", "waiting_since")},
        "owner": owner,
        "name": name,
        "is_command": bool(row.get("command") or row.get("shell_command")),
        "runtime": {"running": row.get("process_alive")},
        "problem": row["id"] in problems,
        "finished_at": (row["lifecycle_finished_at"] or row.get("retired_at"))
        if row["lifecycle_state"] == "finished" else None,
    }


def _live_records(conn, projection, filters, state, flying, *, filtered: bool, kind: str | None = None):
    if filtered or flying is None:
        kind_filter = (d.definition_type == kind,) if kind is not None else ()
        query = projection.where(*filters, *kind_filter, state.in_(("waiting", "running")))
        if flying is not None:
            query = query.where(or_(d.enabled != 0, d.id.in_(flying)))
        return conn.execute(query).mappings().all()
    # Unfiltered reads split enabled definitions (``ix_run_definitions_live``)
    # from disabled/retired in-flight definitions (primary key lookup, filtering
    # kind/enabled in Python so SQLite never abandons the PK for
    # ``ix_run_definitions_live``) so retired history is never scanned.
    kind_pred = d.definition_type == kind if kind is not None else d.definition_type.in_(("scheduled", "watch"))
    enabled_q = projection.where(
        d.deleted_at.is_(None), kind_pred, d.enabled > 0, state.in_(("waiting", "running")),
    )
    rows = list(conn.execute(enabled_q).mappings().all())
    if flying:
        kinds = (kind,) if kind is not None else ("scheduled", "watch")
        fly_rows = conn.execute(projection.where(d.id.in_(flying))).mappings().all()
        rows.extend(
            r for r in fly_rows
            if r["deleted_at"] is None
            and r["definition_type"] in kinds
            and int(r["enabled"] or 0) <= 0
            and r["lifecycle_state"] in ("waiting", "running")
        )
    return rows


def _active(store, conn, projection, filters, state, flying, *, full: bool, filtered: bool):
    # Only the waiting page needs every next fire for its cross-kind sort.
    # Counts need the same Watch waiter verdict, but not every CronTrigger.
    if full:
        raw = _live_records(conn, projection, filters, state, flying, filtered=filtered)
        rows = _enrich(store, conn, raw)
        return rows, len(rows), {r["id"] for r in rows if r["health"] == "failing"}
    if filtered or flying is None:
        sched_q = select(d.id).where(*filters, d.definition_type == "scheduled", state.in_(("waiting", "running")))
        if flying is not None:
            sched_q = sched_q.where(or_(d.enabled != 0, d.id.in_(flying)))
        ids = list(conn.scalars(sched_q).all())
    else:
        ids = list(conn.scalars(
            select(d.id).where(
                d.deleted_at.is_(None),
                d.definition_type == "scheduled",
                d.enabled > 0,
                state.in_(("waiting", "running")),
            )
        ).all())
        if flying:
            fly_sched = conn.execute(
                select(d.id, d.definition_type, d.deleted_at, d.enabled, state.label("lifecycle_state")).where(d.id.in_(flying))
            ).mappings().all()
            ids.extend(
                r["id"] for r in fly_sched
                if r["deleted_at"] is None
                and r["definition_type"] == "scheduled"
                and int(r["enabled"] or 0) <= 0
                and r["lifecycle_state"] in ("waiting", "running")
            )
    health = store.definition_health_batch(ids, conn=conn)
    failed = {key for key, value in health.items() if value["health"] == "failing"}
    raw_watches = _live_records(conn, projection, filters, state, flying, filtered=filtered, kind="watch")
    watches = _enrich(store, conn, raw_watches)
    failed.update(r["id"] for r in watches if r["health"] == "failing")
    return [], len(ids) + len(watches), failed


def _history_order():
    run = agent_runs.c
    ended = select(case((run.source_kind == "scheduler", run.completed_at))).where(
        run.id == d.last_run_id, run.definition_id == d.id, func.json_valid(run.metadata_json) == 1,
        *bg.task_schedule_generation_matches_definition()).scalar_subquery()
    return func.coalesce(case((d.definition_type == "watch", func.nullif(d.last_finished_at, "")),
                              (d.retirement_reason == bg.TASK_RETIREMENT_SCHEDULE_CONSUMED, func.nullif(ended, ""))),
                         d.retired_at)


def next_owned_waits(store, conn, session_id: str, limit: int) -> tuple[list[dict], int]:
    """A card needs only this owner's active definitions, in its roster snapshot."""
    records = []
    for kind in ("scheduled", "watch"):
        flying = bg._live_in_flight_definitions(conn, kind)
        stmt = store._definitions_query(
            kind, session_id=session_id, status="active",
            in_flight_ids=None if flying is None else [row[0] for row in flying],
        )
        records.extend(conn.execute(stmt).mappings())
    rows = sorted(_enrich(store, conn, records), key=_next)
    if not rows:
        return [], 0
    page = rows[:limit]
    owners = _owners(conn, [r["id"] for r in page], _bots(conn))
    failed = {r["id"] for r in page if r["health"] == "failing"}
    return [_present(r, owners[r["id"]], failed) for r in page], len(rows)


def read_waits(store, *, group: str = "waiting", page: PageRequest | None = None,
               owner: str = "", query: str = "") -> dict:
    with store.engine.connect() as conn, bg._sqlite_read_snapshot(conn):
        flying = bg._in_flight_definition_ids(conn)
        state = _lifecycle(flying)
        filters = [d.deleted_at.is_(None), d.definition_type.in_(("scheduled", "watch"))]
        bots = _bots(conn) if page or query else {}
        total = None
        if owner:
            filters.append(or_(
                and_(d.definition_type == "scheduled", bg.scheduled_definition_owned_by_session_expression(owner)),
                and_(d.definition_type == "watch", bg.definition_bound_to_session_expression(owner)),
            ))
        if query:
            filters.append(_matches(store, query, bots, conn=conn))
        filtered = bool(owner or query)
        if filtered:
            # Evaluate the full-text and provenance predicates only once per snapshot.
            matches = conn.scalars(select(d.id).where(*filters)).all()
            total = len(matches)
            if not total:
                if page is None:
                    return {"ok": True, "counts": dict(waiting=0, problem=0)}
                return dict(ok=True, counts=dict.fromkeys(GROUPS, 0), total=0, page=page.page,
                            limit=page.limit, has_more=False, waits=[])
            filters = [_in_ids(matches)]
        projection = select(run_definitions, state.label("lifecycle_state"))
        records = projection.where(*filters)
        active, waiting, failed = _active(
            store, conn, projection, filters, state, flying,
            full=page is not None and group == "waiting",
            filtered=filtered,
        )
        # Only watches and one-shot ``at`` tasks are ever retired; cron tasks
        # never carry ``retired_at``. Narrowing unfiltered paused lookups with
        # ``retired_at IS NULL`` lets SQLite use ``ix_definitions_armed_kind``
        # instead of scanning retired history.
        paused_filters = (*filters, d.enabled == 0, d.retired_at.is_(None), state == "paused")
        stopped = select(d.id).where(*paused_filters, _self_paused())
        auto = set(conn.scalars(stopped))
        problems = auto | failed
        counts = dict(waiting=waiting, problem=len(problems))
        if page is None:
            return {"ok": True, "counts": counts}
        paused = conn.scalar(select(func.count()).where(*paused_filters))
        if total is None:
            total = conn.scalar(select(func.count()).where(*filters))
        counts.update(paused=paused, finished=total - paused - waiting)
        first = page.offset
        if group == "waiting":
            rows = sorted(active, key=_next)[first:first + page.limit]
        else:
            # Sort narrow keys; never materialize command/message history for pagination.
            order = _history_order() if group == "finished" else d.updated_at
            if group == "problem":
                if not problems:
                    keys = []
                else:
                    # ``problems`` already contains only matching live definitions;
                    # join ``json_each`` directly on the primary key so SQLite never
                    # scans ``ix_run_definitions_live`` over retired definitions.
                    prob_ids = func.json_each(json.dumps(list(problems))).table_valued("value").alias("prob_ids")
                    stmt = select(d.id).select_from(prob_ids.join(run_definitions, d.id == prob_ids.c.value))
                    keys = conn.scalars(stmt.order_by(func.julianday(order).desc(), d.id).offset(first).limit(page.limit)).all()
            else:
                if group == "paused":
                    stmt = select(d.id).where(*paused_filters)
                else:
                    stmt = records.with_only_columns(d.id).where(state == group)
                keys = conn.scalars(stmt.order_by(func.julianday(order).desc(), d.id).offset(first).limit(page.limit)).all()
            batch = conn.execute(projection.where(d.id.in_(keys))).mappings().all() if keys else []
            indexed = {r["id"]: r for r in _enrich(store, conn, batch)}
            rows = [indexed[key] for key in keys]
        owners = _owners(conn, [r["id"] for r in rows], bots)
        return dict(ok=True, counts=counts, total=counts[group], page=page.page, limit=page.limit,
                    has_more=first + len(rows) < counts[group],
                    waits=[dict(_present(r, owners[r["id"]], problems), lifecycle_detail=r["lifecycle_detail"])
                           for r in rows])
