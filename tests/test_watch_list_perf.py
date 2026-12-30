"""Query-plan, bounded-work, and parity contracts for Watch and Task listing.

Protects the storage/background optimizations that keep ``list_watches_page``,
``list_scheduled_tasks_page``, ``list_watches``, and ``count_watches`` bounded
when ``run_definitions`` and ``agent_runs`` accumulate tens of thousands of
retired rows and historical heartbeats.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import case, event, func

from core.watches import ManagedWatch, ManagedWatchStore
from storage import migrations
from storage.background import (
    SQLiteBackgroundTaskStore,
    TASK_RETIREMENT_SCHEDULE_CONSUMED,
    TASK_RETIREMENT_SCHEDULE_MISSED,
    TASK_SCHEDULE_CONSUMED_METADATA_KEY,
    definition_lifecycle_expression,
)
from storage.models import agent_runs, agent_sessions, run_definitions
from storage.pagination import PageRequest, page_result_from_limit_plus_one


pytestmark = pytest.mark.no_sqlite_template


def _populate_large_store(store: SQLiteBackgroundTaskStore) -> None:
    defs: list[dict[str, Any]] = []
    runs: list[dict[str, Any]] = []
    sessions: list[dict[str, Any]] = [
        {
            "id": "ses-alpha",
            "scope_id": None,
            "agent_name": "vibey",
            "agent_backend": "vibey",
            "agent_variant": "default",
            "session_anchor": "anchor-alpha",
            "native_session_id": "native-alpha",
            "title": "Alpha Session",
            "status": "active",
            "created_at": "2026-11-01T00:00:00+00:00",
            "updated_at": "2026-11-01T00:00:00+00:00",
            "metadata_json": "{}",
        },
        {
            "id": "ses-beta",
            "scope_id": None,
            "agent_name": "vibey",
            "agent_backend": "vibey",
            "agent_variant": "default",
            "session_anchor": "anchor-beta",
            "native_session_id": "native-beta",
            "title": "Beta Session",
            "status": "active",
            "created_at": "2026-11-01T00:00:00+00:00",
            "updated_at": "2026-11-01T00:00:00+00:00",
            "metadata_json": "{}",
        },
    ]

    # 30 enabled watches (0..29), including 1 running enabled watch
    for i in range(30):
        ts = f"2026-12-09T10:{i:02d}:00+00:00"
        wid = f"w-en-{i:03d}"
        defs.append(
            store._watch_values(
                {
                    "id": wid,
                    "name": f"Enabled Watch {i}",
                    "session_id": "ses-alpha" if i % 2 == 0 else "ses-beta",
                    "shell_command": f"echo watch-{i}",
                    "mode": "forever",
                    "enabled": True,
                    "created_at": ts,
                    "updated_at": ts,
                    "last_started_at": ts,
                    "last_event_at": ts if i % 3 == 0 else None,
                }
            )
        )
        runs.append(
            store._run_values(
                {
                    "id": f"runtime:{wid}",
                    "request_type": "watch_runtime",
                    "status": "running",
                    "definition_id": wid,
                    "pid": 10000 + i,
                    "created_at": ts,
                    "started_at": ts,
                    "updated_at": ts,
                    "metadata": {"running": True, "pid": 10000 + i},
                }
            )
        )

    # 120 paused (disabled, unretired) watches; 1 has an in-flight follow-up run
    for i in range(120):
        ts = f"2026-12-08T09:{i // 60:02d}:{i % 60:02d}+00:00"
        wid = f"w-paused-{i:03d}"
        defs.append(
            store._watch_values(
                {
                    "id": wid,
                    "name": f"Paused Watch {i}",
                    "session_id": "ses-alpha" if i < 5 else "ses-beta",
                    "shell_command": "true",
                    "mode": "forever",
                    "enabled": False,
                    "created_at": ts,
                    "updated_at": ts,
                }
            )
        )
        runs.append(
            store._run_values(
                {
                    "id": f"runtime:{wid}",
                    "request_type": "watch_runtime",
                    "status": "completed",
                    "definition_id": wid,
                    "pid": 20000 + i,
                    "created_at": ts,
                    "started_at": ts,
                    "updated_at": ts,
                    "metadata": {"running": False},
                }
            )
        )

    # 1200 retired watches (mix of successful once, failed once, quiet exit 64, and 1 with in-flight run)
    for i in range(1200):
        day = 1 + (i % 7)
        hour = (i // 60) % 24
        minute = i % 60
        ts = f"2026-12-0{day}T{hour:02d}:{minute:02d}:00+00:00"
        wid = f"w-ret-{i:04d}"
        failed = i % 25 == 0
        quiet = i % 10 == 1
        defs.append(
            store._watch_values(
                {
                    "id": wid,
                    "name": f"Retired Watch {i}",
                    "session_id": "ses-alpha" if i < 10 else None,
                    "shell_command": "true",
                    "mode": "once",
                    "enabled": False,
                    "created_at": ts,
                    "updated_at": ts,
                    "last_started_at": ts,
                    "last_finished_at": ts,
                    "retired_at": ts,
                    "last_exit_code": 1 if failed else (64 if quiet else 0),
                    "last_error": "boom" if failed else None,
                }
            )
        )
        runs.append(
            store._run_values(
                {
                    "id": f"runtime:{wid}",
                    "request_type": "watch_runtime",
                    "status": "completed",
                    "definition_id": wid,
                    "pid": 30000 + i,
                    "created_at": ts,
                    "started_at": ts,
                    "updated_at": ts,
                    "metadata": {"running": False},
                }
            )
        )

    # Deleted watch that must never surface
    defs.append(
        store._watch_values(
            {
                "id": "w-deleted",
                "name": "Deleted Watch",
                "shell_command": "true",
                "mode": "once",
                "enabled": True,
                "deleted_at": "2026-12-09T00:00:00+00:00",
                "created_at": "2026-12-09T00:00:00+00:00",
                "updated_at": "2026-12-09T00:00:00+00:00",
            }
        )
    )

    # In-flight watch runs: 1 enabled watch, 1 paused watch, 1 retired watch
    for run_id, wid in (
        ("run-w-en-0", "w-en-000"),
        ("run-w-paused-0", "w-paused-000"),
        ("run-w-ret-0", "w-ret-0000"),
    ):
        runs.append(
            store._run_values(
                {
                    "id": run_id,
                    "request_type": "watch",
                    "status": "running",
                    "definition_id": wid,
                    "created_at": "2026-12-09T11:00:00+00:00",
                    "started_at": "2026-12-09T11:00:01+00:00",
                    "updated_at": "2026-12-09T11:00:01+00:00",
                }
            )
        )

    # Corrupt/mismatched runtime row with non-watch_runtime run_type on PK runtime:<id>
    runs.append(
        store._run_values(
            {
                "id": "runtime:w-deleted",
                "request_type": "agent_run",
                "status": "succeeded",
                "definition_id": "w-deleted",
                "created_at": "2026-12-09T00:00:00+00:00",
                "updated_at": "2026-12-09T00:00:00+00:00",
            }
        )
    )

    # Scheduled tasks + 500 historical scheduler runs (so ix_who_runs_outgoing has real weight)
    for i in range(15):
        ts = f"2026-12-09T08:{i:02d}:00+00:00"
        defs.append(
            store._scheduled_task_values(
                {
                    "id": f"t-en-{i:03d}",
                    "name": f"Cron Task {i}",
                    "session_id": "ses-alpha" if i % 2 == 0 else "ses-beta",
                    "schedule_type": "cron",
                    "cron": "0 9 * * *",
                    "timezone": "UTC",
                    "prompt": f"hello {i}",
                    "enabled": True,
                    "created_at": ts,
                    "updated_at": ts,
                }
            )
        )

    for i in range(5):
        ts = f"2026-12-08T07:{i:02d}:00+00:00"
        defs.append(
            store._scheduled_task_values(
                {
                    "id": f"t-paused-{i:03d}",
                    "name": f"Paused Task {i}",
                    "session_id": "ses-alpha",
                    "schedule_type": "cron",
                    "cron": "0 9 * * *",
                    "timezone": "UTC",
                    "prompt": "paused",
                    "enabled": False,
                    "created_at": ts,
                    "updated_at": ts,
                }
            )
        )

    for i in range(500):
        ts = f"2026-12-0{(i % 7) + 1}T{(i // 60) % 24:02d}:{i % 60:02d}:00+00:00"
        tid = f"t-ret-{i:04d}"
        rid = f"run-sched-{i:04d}"
        failed = i % 20 == 0
        missed = i % 30 == 1
        reenabled_retired = i == 2
        generation = {
            "run_at": "2026-12-01T00:00:00+00:00",
            "timezone": "UTC",
            "updated_at": ts,
            "job_id": f"job-{i}",
            "retired_at": ts,
        }
        defs.append(
            store._scheduled_task_values(
                {
                    "id": tid,
                    "name": f"Retired Task {i}",
                    "session_id": "ses-alpha" if i < 10 else None,
                    "schedule_type": "at",
                    "run_at": "2026-12-01T00:00:00+00:00",
                    "timezone": "UTC",
                    "prompt": f"one-shot {i}",
                    "enabled": reenabled_retired,
                    "created_at": ts,
                    "updated_at": ts,
                    "retired_at": ts,
                    "retirement_reason": (
                        TASK_RETIREMENT_SCHEDULE_MISSED
                        if missed
                        else TASK_RETIREMENT_SCHEDULE_CONSUMED
                    ),
                    "last_run_id": None if missed else rid,
                    "last_run_at": None if missed else ts,
                    "last_exit_code": 1 if failed else 0,
                    "last_error": "failed" if failed else None,
                }
            )
        )
        if not missed:
            runs.append(
                store._run_values(
                    {
                        "id": rid,
                        "request_type": "scheduled",
                        "source_kind": "scheduler",
                        "status": "failed" if failed else "succeeded",
                        "definition_id": tid,
                        "created_at": ts,
                        "started_at": ts,
                        "completed_at": ts,
                        "updated_at": ts,
                        "exit_code": 1 if failed else 0,
                        "error": "failed" if failed else None,
                        "metadata": {TASK_SCHEDULE_CONSUMED_METADATA_KEY: generation},
                    }
                )
            )

    # One retired task with an in-flight run (must read running, not finished)
    runs.append(
        store._run_values(
            {
                "id": "run-sched-inflight",
                "request_type": "scheduled",
                "source_kind": "scheduler",
                "status": "queued",
                "definition_id": "t-ret-0003",
                "created_at": "2026-12-09T11:05:00+00:00",
                "updated_at": "2026-12-09T11:05:00+00:00",
            }
        )
    )

    with store.engine.begin() as conn:
        conn.execute(agent_sessions.insert(), sessions)
        conn.execute(run_definitions.insert(), defs)
        conn.execute(agent_runs.insert(), runs)
        conn.exec_driver_sql("ANALYZE")


def _seed_large_store(path: Path) -> SQLiteBackgroundTaskStore:
    migrations.run_migrations(path)
    store = SQLiteBackgroundTaskStore(path)
    _populate_large_store(store)
    return store


def _capture_plans(store: SQLiteBackgroundTaskStore, fn) -> tuple[Any, list[tuple[str, list[str]]]]:
    captured: list[tuple[str, Any]] = []

    def _record(_conn, _cursor, statement, parameters, _context, _executemany):
        captured.append((statement, parameters))

    event.listen(store.engine, "before_cursor_execute", _record)
    try:
        result = fn()
    finally:
        event.remove(store.engine, "before_cursor_execute", _record)

    plans: list[tuple[str, list[str]]] = []
    with sqlite3.connect(store.db_path) as raw:
        for statement, parameters in captured:
            details = [
                str(row[-1])
                for row in raw.execute("EXPLAIN QUERY PLAN " + statement, parameters)
            ]
            plans.append((statement, details))
    return result, plans


def test_watch_runtimes_and_schedule_consuming_runs_seek_primary_key(tmp_path: Path) -> None:
    store = _seed_large_store(tmp_path / "state.sqlite")
    try:
        with store.engine.connect() as conn:
            runtimes, rt_plans = _capture_plans(
                store,
                lambda: store._watch_runtimes(
                    conn, [f"w-en-{i:03d}" for i in range(20)] + ["w-deleted"]
                ),
            )
            consuming, sc_plans = _capture_plans(
                store,
                lambda: store._schedule_consuming_runs(
                    conn, [f"t-ret-{i:04d}" for i in range(20)]
                ),
            )

        assert len(runtimes) == 20
        # Non-watch_runtime row at PK runtime:w-deleted must still be filtered out.
        assert "w-deleted" not in runtimes
        assert rt_plans
        for _stmt, details in rt_plans:
            joined = "\n".join(details)
            assert "SEARCH agent_runs USING INDEX " in joined and "(id=?)" in joined, details
            assert "ix_agent_runs_type_status_created" not in joined, details

        assert len(consuming) > 0
        assert sc_plans
        for _stmt, details in sc_plans:
            joined = "\n".join(details)
            assert "SEARCH run_definitions USING INDEX sqlite_autoindex_run_definitions_1 (id=?)" in joined, details
            assert "SEARCH agent_runs USING INDEX " in joined and "(id=?)" in joined, details
            assert "ix_who_runs_outgoing" not in joined, details
    finally:
        store.close()


def test_enabled_first_watch_page_stays_within_enabled_index_slice(tmp_path: Path) -> None:
    store = _seed_large_store(tmp_path / "state.sqlite")
    try:
        page, plans = _capture_plans(
            store,
            lambda: store.list_watches_page(
                page_request=PageRequest(page=1, limit=20),
                enabled_first=True,
                include_successful_finished=False,
            ),
        )
        assert len(page.items) == 20
        assert page.has_more is True
        assert all(item["enabled"] for item in page.items)
        # 1 page query + 3 enrichment queries (+ optional in_flight_started_at if a running watch is on page 1)
        assert len(plans) <= 5, [p[0] for p in plans]
        page_plan = "\n".join(plans[0][1])
        assert "SEARCH run_definitions USING INDEX ix_run_definitions_live (definition_type=? AND enabled>?)" in page_plan, page_plan
        assert "SEARCH run_definitions USING INDEX sqlite_autoindex_run_definitions_1 (id=?)" in page_plan, page_plan
    finally:
        store.close()


def test_status_filtered_watch_pages_and_counts_use_bounding_indexes(tmp_path: Path) -> None:
    store = _seed_large_store(tmp_path / "state.sqlite")
    try:
        # status=running seeks primary key directly (3 live running watches)
        running_page, running_plans = _capture_plans(
            store,
            lambda: store.list_watches_page(
                page_request=PageRequest(page=1, limit=20),
                status="running",
            ),
        )
        assert {item["id"] for item in running_page.items} == {
            "w-en-000",
            "w-paused-000",
            "w-ret-0000",
        }
        running_page_plan = "\n".join(running_plans[2][1])
        assert "SEARCH run_definitions USING INDEX sqlite_autoindex_run_definitions_1 (id=?)" in running_page_plan, running_page_plan
        assert "ix_run_definitions_live" not in running_page_plan, running_page_plan
        assert "CORRELATED SCALAR SUBQUERY" not in running_page_plan, running_page_plan

        # status=waiting seeks enabled>0 slice
        waiting_page, waiting_plans = _capture_plans(
            store,
            lambda: store.list_watches_page(
                page_request=PageRequest(page=1, limit=20),
                status="waiting",
            ),
        )
        assert len(waiting_page.items) == 20
        waiting_page_plan = "\n".join(waiting_plans[2][1])
        assert "SEARCH run_definitions USING INDEX ix_run_definitions_live (definition_type=? AND enabled>?)" in waiting_page_plan, waiting_page_plan
        assert "CORRELATED SCALAR SUBQUERY" not in waiting_page_plan, waiting_page_plan

        # status=active uses MULTI-INDEX OR across enabled>0 and disabled in-flight PKs
        active_page, active_plans = _capture_plans(
            store,
            lambda: store.list_watches_page(
                page_request=PageRequest(page=1, limit=20),
                status="active",
            ),
        )
        assert len(active_page.items) == 20
        active_page_plan = "\n".join(active_plans[2][1])
        assert "MULTI-INDEX OR" in active_page_plan, active_page_plan
        assert "SEARCH run_definitions USING INDEX ix_run_definitions_live (definition_type=? AND enabled>?)" in active_page_plan, active_page_plan
        assert "CORRELATED SCALAR SUBQUERY" not in active_page_plan, active_page_plan

        # status=paused uses ix_definitions_armed_kind
        paused_page, paused_plans = _capture_plans(
            store,
            lambda: store.list_watches_page(
                page_request=PageRequest(page=1, limit=20),
                status="paused",
            ),
        )
        assert len(paused_page.items) == 20
        paused_page_plan = "\n".join(paused_plans[2][1])
        assert "SEARCH run_definitions USING INDEX ix_definitions_armed_kind" in paused_page_plan, paused_page_plan
        assert "CORRELATED SCALAR SUBQUERY" not in paused_page_plan, paused_page_plan

        # count_watches() uses ix_run_definitions_live + covering ix_definitions_armed_kind
        counts, count_plans = _capture_plans(store, lambda: store.count_watches())
        assert counts == {
            "total": 1350,
            "running": 3,
            "waiting": 29,
            "paused": 119,
            "finished": 1199,
        }
        all_count_details = "\n".join(detail for _stmt, details in count_plans for detail in details)
        assert "CORRELATED SCALAR SUBQUERY" not in all_count_details, all_count_details
        assert "COVERING INDEX ix_definitions_armed_kind" in all_count_details, all_count_details
    finally:
        store.close()


def _canonical_page(
    store: SQLiteBackgroundTaskStore,
    definition_type: str,
    *,
    status: str | None = None,
    query: str | None = None,
    session_id: str | None = None,
    page_request: PageRequest | None = None,
    newest_first: bool = True,
    include_successful_finished: bool = True,
    enabled_first: bool = False,
):
    stmt = store._definitions_query(
        definition_type,
        status=status,
        query=query,
        session_id=session_id,
        include_successful_finished=include_successful_finished,
        in_flight_ids=None,
    )
    if definition_type == "watch":
        activity = func.coalesce(
            run_definitions.c.last_event_at,
            run_definitions.c.last_started_at,
            run_definitions.c.updated_at,
            run_definitions.c.created_at,
            "",
        )
        converter = store._watch_from_row
    else:
        activity = func.coalesce(
            run_definitions.c.last_run_at,
            run_definitions.c.updated_at,
            run_definitions.c.created_at,
            "",
        )
        converter = store._scheduled_task_from_row
    if enabled_first:
        enabled_rank = case((run_definitions.c.enabled != 0, 0), else_=1)
        stmt = stmt.order_by(enabled_rank, activity.desc(), run_definitions.c.id.desc())
    elif newest_first:
        stmt = stmt.order_by(activity.desc(), run_definitions.c.id.desc())
    else:
        stmt = stmt.order_by(activity, run_definitions.c.id)
    if page_request is not None:
        stmt = stmt.offset(page_request.offset).limit(page_request.limit + 1)
    with store.engine.connect() as conn:
        rows = [converter(row) for row in conn.execute(stmt).mappings()]
        store._enrich_definitions(rows, conn, definition_type=definition_type)
    return page_result_from_limit_plus_one(rows, page_request)


def _canonical_counts(
    store: SQLiteBackgroundTaskStore,
    definition_type: str,
    *,
    query: str | None = None,
    session_id: str | None = None,
) -> dict[str, int]:
    lifecycle = definition_lifecycle_expression(definition_type)
    stmt = store._definitions_query(
        definition_type,
        query=query,
        session_id=session_id,
        columns=(lifecycle.label("lifecycle_state"), func.count()),
        in_flight_ids=None,
    ).group_by(lifecycle)
    counts = {"total": 0, "running": 0, "waiting": 0, "paused": 0, "finished": 0}
    with store.engine.connect() as conn:
        for state, count in conn.execute(stmt).all():
            val = int(count or 0)
            if state in counts:
                counts[state] += val
            counts["total"] += val
    return counts


def test_optimized_watch_and_task_queries_match_canonical_lifecycle_parity(tmp_path: Path) -> None:
    store = _seed_large_store(tmp_path / "state.sqlite")
    try:
        # Exercise enabled-only, straddling enabled->disabled boundary, disabled-only,
        # and past-end pages across every status and flag combination.
        watch_cases = [
            dict(page_request=PageRequest(page=1, limit=20)),
            dict(page_request=PageRequest(page=2, limit=20)),
            dict(page_request=PageRequest(page=1, limit=20), newest_first=False),
            dict(page_request=PageRequest(page=1, limit=20), enabled_first=True, include_successful_finished=False),
            dict(page_request=PageRequest(page=2, limit=20), enabled_first=True, include_successful_finished=False),
            dict(page_request=PageRequest(page=3, limit=20), enabled_first=True, include_successful_finished=False),
            dict(page_request=PageRequest(page=1, limit=20), enabled_first=True, include_successful_finished=True),
            dict(page_request=PageRequest(page=2, limit=20), enabled_first=True, include_successful_finished=True),
            dict(page_request=PageRequest(page=3, limit=20), enabled_first=True, include_successful_finished=True),
            dict(page_request=PageRequest(page=99, limit=20), enabled_first=True, include_successful_finished=False),
            dict(page_request=PageRequest(page=1, limit=20), status="all"),
            dict(page_request=PageRequest(page=1, limit=20), status="active"),
            dict(page_request=PageRequest(page=2, limit=20), status="active"),
            dict(page_request=PageRequest(page=1, limit=20), status="active", enabled_first=True),
            dict(page_request=PageRequest(page=2, limit=20), status="active", enabled_first=True),
            dict(page_request=PageRequest(page=1, limit=20), status="running"),
            dict(page_request=PageRequest(page=1, limit=20), status="running", enabled_first=True),
            dict(page_request=PageRequest(page=1, limit=20), status="waiting"),
            dict(page_request=PageRequest(page=1, limit=20), status="waiting", enabled_first=True),
            dict(page_request=PageRequest(page=3, limit=20), status="waiting", enabled_first=True),
            dict(page_request=PageRequest(page=1, limit=20), status="paused"),
            dict(page_request=PageRequest(page=1, limit=20), status="paused", enabled_first=True),
            dict(page_request=PageRequest(page=1, limit=20), status="finished"),
            dict(page_request=PageRequest(page=1, limit=20), status="finished", enabled_first=True),
            dict(page_request=PageRequest(page=1, limit=20), status="finished", include_successful_finished=False),
            dict(page_request=PageRequest(page=1, limit=20), query="Paused"),
            dict(page_request=PageRequest(page=1, limit=20), query="Watch 1", enabled_first=True, include_successful_finished=False),
            dict(page_request=PageRequest(page=1, limit=20), session_id="ses-alpha", enabled_first=True),
            dict(page_request=None, status="active"),
        ]
        for kw in watch_cases:
            assert store.list_watches_page(**kw) == _canonical_page(store, "watch", **kw), kw

        task_cases = [
            dict(page_request=PageRequest(page=1, limit=10)),
            dict(page_request=PageRequest(page=1, limit=10), newest_first=False),
            dict(page_request=PageRequest(page=1, limit=10), enabled_first=True, include_successful_finished=False),
            dict(page_request=PageRequest(page=2, limit=10), enabled_first=True, include_successful_finished=False),
            dict(page_request=PageRequest(page=3, limit=10), enabled_first=True, include_successful_finished=False),
            dict(page_request=PageRequest(page=1, limit=10), status="active"),
            dict(page_request=PageRequest(page=1, limit=10), status="active", enabled_first=True),
            dict(page_request=PageRequest(page=2, limit=10), status="active", enabled_first=True),
            dict(page_request=PageRequest(page=1, limit=10), status="running"),
            dict(page_request=PageRequest(page=1, limit=10), status="waiting"),
            dict(page_request=PageRequest(page=1, limit=10), status="paused"),
            dict(page_request=PageRequest(page=1, limit=10), status="paused", enabled_first=True),
            dict(page_request=PageRequest(page=1, limit=10), status="finished"),
            dict(page_request=PageRequest(page=1, limit=10), status="finished", enabled_first=True),
            dict(page_request=PageRequest(page=1, limit=10), session_id="ses-alpha", enabled_first=True),
            dict(page_request=None, status="active"),
        ]
        for kw in task_cases:
            assert store.list_scheduled_tasks_page(**kw) == _canonical_page(store, "scheduled", **kw), kw

        assert store.count_watches() == _canonical_counts(store, "watch")
        assert store.count_watches(query="Paused") == _canonical_counts(store, "watch", query="Paused")
        assert store.count_watches(session_id="ses-alpha") == _canonical_counts(store, "watch", session_id="ses-alpha")
        assert store.count_scheduled_tasks() == _canonical_counts(store, "scheduled")
        assert store.count_scheduled_tasks(session_id="ses-alpha") == _canonical_counts(
            store, "scheduled", session_id="ses-alpha"
        )

        # Unpaged list_watches(include_retired=False) keeps full enriched parity
        with store.engine.connect() as conn:
            canonical_resident = [
                store._watch_from_row(row)
                for row in conn.execute(
                    store._definitions_query(
                        "watch", include_retired=False, in_flight_ids=None
                    ).order_by(run_definitions.c.created_at, run_definitions.c.id)
                ).mappings()
            ]
            store._enrich_definitions(canonical_resident, conn, definition_type="watch")
        assert store.list_watches(include_retired=False) == canonical_resident
    finally:
        store.close()


def test_managed_watch_store_reload_skips_enrichment_and_matches_resident_watches() -> None:
    seed = SQLiteBackgroundTaskStore()
    try:
        _populate_large_store(seed)
        expected = [
            ManagedWatch.from_dict(item)
            for item in seed.list_watches(include_retired=False)
        ]
    finally:
        seed.close()

    watch_store = ManagedWatchStore()
    try:
        assert watch_store.sqlite_backend is not None
        loaded, plans = _capture_plans(
            watch_store.sqlite_backend,
            lambda: (watch_store.load(), watch_store.list_watches())[1],
        )
        assert loaded == expected
        # Single resident index scan plus lightweight definition_revisions token read;
        # no enrichment queries touching agent_runs/agent_sessions.
        assert len(plans) == 2, [p[0] for p in plans]
        plan_text = "\n".join(plans[0][1])
        assert (
            "SEARCH run_definitions USING INDEX ix_run_definitions_resident" in plan_text
            or "SEARCH run_definitions USING INDEX ix_definitions_armed_kind" in plan_text
        ), plan_text
        assert "retired_at IS NULL" in plans[0][0]
        assert "definition_revisions" in plans[1][0]
        assert all("agent_runs" not in p[0] and "agent_sessions" not in p[0] for p in plans)
    finally:
        if watch_store.sqlite_backend is not None:
            watch_store.sqlite_backend.close()


def test_count_watches_reads_all_components_from_one_sqlite_snapshot(tmp_path: Path) -> None:
    """Concurrent writes between count queries must never double-count a watch."""
    from storage import loop_writers

    path = tmp_path / "state.sqlite"
    migrations.run_migrations(path)
    store = SQLiteBackgroundTaskStore(path)
    writer = SQLiteBackgroundTaskStore(path)
    ts = "2026-12-09T10:00:00+00:00"
    try:
        with writer.engine.begin() as conn:
            conn.execute(
                run_definitions.insert(),
                [
                    store._watch_values(
                        {
                            "id": "w-race",
                            "name": "Race Watch",
                            "shell_command": "true",
                            "mode": "forever",
                            "enabled": True,
                            "created_at": ts,
                            "updated_at": ts,
                        }
                    )
                ],
            )
            conn.execute(
                agent_runs.insert(),
                [
                    store._run_values(
                        {
                            "id": "run-w-race",
                            "request_type": "watch",
                            "status": "running",
                            "definition_id": "w-race",
                            "created_at": ts,
                            "started_at": ts,
                            "updated_at": ts,
                        }
                    )
                ],
            )

        mutated = False

        def _disable_watch_mid_count(_conn, _cursor, statement, _parameters, _context, _executemany):
            nonlocal mutated
            # Fire immediately after _live_in_flight_definitions reads run_definitions by PK,
            # before the GROUP BY enabled / paused_base bucket queries run.
            if not mutated and "run_definitions.retired_at" in statement and "GROUP BY" not in statement:
                mutated = True
                assert writer.set_definition_enabled("w-race", False, definition_type="watch")

        event.listen(store.engine, "after_cursor_execute", _disable_watch_mid_count)
        loop_writers._totals.clear()
        loop_writers.bind_loop_thread()
        try:
            counts = store.count_watches()
        finally:
            loop_writers.unbind_loop_thread()
            event.remove(store.engine, "after_cursor_execute", _disable_watch_mid_count)

        assert mutated is True
        assert counts == {"total": 1, "running": 1, "waiting": 0, "paused": 0, "finished": 0}
        # Only the explicit concurrent writer commit should be counted; the read snapshot must not.
        assert all("count_watches" not in str(site) and "_sqlite_read_snapshot" not in str(site) for site in loop_writers._totals)
        # Subsequent read after snapshot rollback still sees exactly 1 running watch.
        assert store.count_watches() == {"total": 1, "running": 1, "waiting": 0, "paused": 0, "finished": 0}
    finally:
        writer.close()
        store.close()
