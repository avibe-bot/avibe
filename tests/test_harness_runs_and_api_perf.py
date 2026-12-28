"""Query-plan, consolidation, and parity contracts for Harness runs/watches/tasks APIs.

Protects:
1. ``count_runs_by_status`` / ``count_runs`` using covering index
   ``ix_agent_runs_type_status_created`` (never non-covering
   ``ix_background_runs_status``) when ``exclude_run_type`` is active.
2. ``list_run_types`` using a recursive CTE loose index skip-scan over
   ``ix_agent_runs_type_status_created``.
3. ``list_runs_page`` using bounded index-ordered per-status seeks for
   ``run_type`` and multi-alias ``status`` filters without full-history temp
   B-tree sorts, with exact parity against canonical SQL ordering.
4. ``/api/harness/runs``, ``/api/harness/watches``, and ``/api/harness/tasks``
   eliminating redundant count queries and reusing read-only store opens once a
   DB inode has passed readiness checks.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from sqlalchemy import event

from storage import migrations
from storage.background import (
    SQLiteBackgroundTaskStore,
    definition_counts_from_rows,
)
from storage.importer import ensure_sqlite_state
from storage.models import agent_runs
from storage.pagination import PageRequest
from vibe import ui_server


pytestmark = pytest.mark.no_sqlite_template


def _seed_runs_ledger(path: Path) -> SQLiteBackgroundTaskStore:
    migrations.run_migrations(path)
    store = SQLiteBackgroundTaskStore(path)
    rows: list[dict[str, Any]] = []

    # Create the legacy status-only index present on upgraded production DBs so
    # planner regressions back to non-covering ``ix_background_runs_status``
    # reproduce directly in tests.
    with store.engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_background_runs_status ON agent_runs (status)"
        )

    # 800 agent_run rows across canonical + legacy status spellings, including
    # exact timestamp ties to exercise secondary ``id`` tie-breaking.
    for idx in range(800):
        day = 1 + (idx // 200)
        hour = (idx // 20) % 24
        minute = idx % 20
        ts = f"2026-12-0{day}T{hour:02d}:{minute:02d}:00+00:00"
        if idx % 25 == 0:
            raw_status = "failed"
        elif idx % 40 == 1:
            raw_status = "canceled"
        elif idx % 40 == 2:
            raw_status = "cancelled"
        elif idx % 50 == 3:
            raw_status = "completed"
        elif idx == 799:
            raw_status = "running"
        else:
            raw_status = "succeeded"
        rows.append(
            store._run_values(
                {
                    "id": f"run-agent-{idx:04d}",
                    "request_type": "agent_run",
                    "status": raw_status,
                    "created_at": ts,
                    "updated_at": ts,
                    "prompt": f"work {idx}",
                }
            )
        )
        # Preserve legacy spelling on disk (``_run_values`` normalizes status).
        rows[-1]["status"] = raw_status

    # Shared timestamp tie across succeeded and completed aliases.
    for rid, raw_status in (
        ("run-tie-a", "succeeded"),
        ("run-tie-b", "completed"),
        ("run-tie-c", "succeeded"),
    ):
        row = store._run_values(
            {
                "id": rid,
                "request_type": "agent_run",
                "status": "succeeded",
                "created_at": "2026-12-09T12:00:00+00:00",
                "updated_at": "2026-12-09T12:00:00+00:00",
                "prompt": "tie",
            }
        )
        row["status"] = raw_status
        rows.append(row)

    # 300 watch_runtime heartbeats + 120 watch + 80 scheduled + 2 rare task_run rows.
    for idx in range(300):
        ts = f"2026-12-0{(idx % 7) + 1}T{(idx // 60) % 24:02d}:{idx % 60:02d}:00+00:00"
        raw_status = "running" if idx < 5 else ("completed" if idx < 20 else "succeeded")
        row = store._run_values(
            {
                "id": f"runtime:w-{idx:04d}",
                "request_type": "watch_runtime",
                "status": "succeeded",
                "created_at": ts,
                "updated_at": ts,
            }
        )
        row["status"] = raw_status
        rows.append(row)

    for idx in range(120):
        ts = f"2026-12-0{(idx % 6) + 1}T08:{idx % 60:02d}:{idx // 60:02d}+00:00"
        rows.append(
            store._run_values(
                {
                    "id": f"run-watch-{idx:04d}",
                    "request_type": "watch",
                    "status": "failed" if idx % 10 == 0 else "succeeded",
                    "created_at": ts,
                    "updated_at": ts,
                }
            )
        )

    for idx in range(80):
        ts = f"2026-12-0{(idx % 5) + 1}T07:{idx % 60:02d}:00+00:00"
        rows.append(
            store._run_values(
                {
                    "id": f"run-sched-{idx:04d}",
                    "request_type": "scheduled",
                    "status": "succeeded",
                    "created_at": ts,
                    "updated_at": ts,
                }
            )
        )

    for idx in range(2):
        row = store._run_values(
            {
                "id": f"run-rare-{idx}",
                "request_type": "task_run",
                "status": "succeeded",
                "created_at": f"2026-12-01T00:0{idx}:00+00:00",
                "updated_at": f"2026-12-01T00:0{idx}:00+00:00",
            }
        )
        row["status"] = "completed"
        rows.append(row)

    with store.engine.begin() as conn:
        conn.execute(agent_runs.insert(), rows)
        conn.exec_driver_sql("ANALYZE")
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


def _canonical_run_page(
    store: SQLiteBackgroundTaskStore,
    *,
    status: str | None = None,
    run_type: str | None = None,
    exclude_run_type: list[str] | None = None,
    created_after: str | None = None,
    created_before: str | None = None,
    page_request: PageRequest,
    newest_first: bool = True,
) -> tuple[list[str], bool]:
    stmt = store._runs_query(
        status=status,
        run_type=run_type,
        exclude_run_type=exclude_run_type,
        created_after=created_after,
        created_before=created_before,
    )
    if newest_first:
        stmt = stmt.order_by(agent_runs.c.created_at.desc(), agent_runs.c.id.desc())
    else:
        stmt = stmt.order_by(agent_runs.c.created_at, agent_runs.c.id)
    stmt = stmt.offset(page_request.offset).limit(page_request.limit + 1)
    with store.engine.connect() as conn:
        ids = [row["id"] for row in conn.execute(stmt).mappings()]
    return ids[: page_request.limit], len(ids) > page_request.limit


def test_count_runs_by_status_and_count_runs_use_covering_index_with_exclude_run_type(
    tmp_path: Path,
) -> None:
    store = _seed_runs_ledger(tmp_path / "state.sqlite")
    try:
        counts, count_plans = _capture_plans(
            store,
            lambda: store.count_runs_by_status(exclude_run_type=["watch_runtime"]),
        )
        assert len(count_plans) == 1
        joined = "\n".join(count_plans[0][1])
        assert "COVERING INDEX ix_agent_runs_type_status_created" in joined, joined
        assert "ix_background_runs_status" not in joined, joined

        succeeded_total, scalar_plans = _capture_plans(
            store,
            lambda: store.count_runs(
                status="succeeded",
                exclude_run_type=["watch_runtime"],
            ),
        )
        assert succeeded_total == counts["succeeded"]
        assert len(scalar_plans) == 1
        scalar_joined = "\n".join(scalar_plans[0][1])
        assert "COVERING INDEX ix_agent_runs_type_status_created" in scalar_joined, scalar_joined
        assert "ix_background_runs_status" not in scalar_joined, scalar_joined

        # Short-circuit when run_type is also excluded: zero SQL queries.
        zero_counts, zero_plans = _capture_plans(
            store,
            lambda: store.count_runs_by_status(
                run_type="watch_runtime",
                exclude_run_type=["watch_runtime"],
            ),
        )
        assert zero_counts["all"] == 0
        assert zero_plans == []
        assert store.count_runs(run_type="watch_runtime", exclude_run_type=["watch_runtime"]) == 0

        # Canonical parity check against raw SQL.
        with sqlite3.connect(store.db_path) as raw:
            expected_all = raw.execute(
                "SELECT count(*) FROM agent_runs WHERE run_type IS NULL OR run_type != 'watch_runtime'"
            ).fetchone()[0]
            expected_succeeded = raw.execute(
                "SELECT count(*) FROM agent_runs "
                "WHERE status IN ('succeeded', 'completed') "
                "AND (run_type IS NULL OR run_type != 'watch_runtime')"
            ).fetchone()[0]
        # P1-2: literal status="all" must not collide with counts["all"].
        assert store.count_runs(status="all", exclude_run_type=["watch_runtime"]) == 0
        # P1-3: empty-string status/run_type normalize to unfiltered.
        assert store.count_runs(status="", exclude_run_type=["watch_runtime"]) == expected_all
        assert store.count_runs(run_type="", exclude_run_type=["watch_runtime"]) == expected_all
        assert store.count_runs_by_status(run_type="", exclude_run_type=["watch_runtime"]) == counts
        assert counts["all"] == expected_all
        assert counts["succeeded"] == expected_succeeded
    finally:
        store.close()


def test_list_run_types_uses_covering_skip_scan_and_matches_distinct(tmp_path: Path) -> None:
    empty_path = tmp_path / "empty.sqlite"
    migrations.run_migrations(empty_path)
    empty_store = SQLiteBackgroundTaskStore(empty_path)
    try:
        assert empty_store.list_run_types() == []
    finally:
        empty_store.close()

    store = _seed_runs_ledger(tmp_path / "state.sqlite")
    try:
        run_types, plans = _capture_plans(store, lambda: store.list_run_types())
        assert run_types == ["agent_run", "scheduled", "task_run", "watch", "watch_runtime"]
        assert len(plans) == 1
        joined = "\n".join(plans[0][1])
        assert "SEARCH agent_runs USING COVERING INDEX ix_agent_runs_type_status_created" in joined, joined
        assert "SCAN agent_runs" not in joined, joined
    finally:
        store.close()


def test_pending_drain_seeks_each_status_and_pages_timestamp_ties(tmp_path: Path) -> None:
    from core.task_execution_store import EXECUTION_RUN_TYPES

    store = SQLiteBackgroundTaskStore(tmp_path / "state.sqlite")
    try:
        with store.engine.begin() as conn:
            conn.exec_driver_sql(
                "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i < 10000) "
                "INSERT INTO agent_runs (id, run_type, status, created_at, updated_at, cancel_requested, metadata_json) "
                "SELECT 'r'||i, 'agent_run', 'completed', printf('%05d',i), 'now', 0, '{}' FROM n"
            )
            conn.exec_driver_sql("ANALYZE")
            # Stats from an idle ledger; id order differs from rowid and alias order.
            conn.exec_driver_sql(
                "INSERT INTO agent_runs (id, run_type, status, created_at, updated_at, cancel_requested, metadata_json) "
                "VALUES (?, ?, ?, '99999', 'now', 0, '{}')",
                [("d", "agent_run", "queued"), ("b", "task_run", "pending"),
                 ("a", "agent_run", "queued"), ("c", "watch_runtime", "pending")],
            )
        for after, types, limit, expected in (
            (None, tuple(EXECUTION_RUN_TYPES), 1, ["a"]),
            (("99999", "a"), tuple(EXECUTION_RUN_TYPES), 2, ["b", "d"]),
            (None, None, None, ["a", "b", "c", "d"]),
            (("99999", "b"), None, None, ["c", "d"]),
        ):
            rows, plans = _capture_plans(
                store, lambda: store.list_runs(status="pending", run_types=types, after=after, limit=limit)
            )
            assert [row["id"] for row in rows] == expected
            assert plans
            for _, details in plans:
                assert any("SEARCH agent_runs USING INDEX ix_agent_runs_status_created" in d for d in details), details
                # A per-timestamp tie sort is fine, a sort over the whole result is not.
                assert "USE TEMP B-TREE FOR ORDER BY" not in details
        assert store.list_runs(status="pending", limit=0) == []
    finally:
        store.close()


def test_list_runs_page_status_and_run_type_filters_avoid_full_table_sort_and_match_canonical(
    tmp_path: Path,
) -> None:
    store = _seed_runs_ledger(tmp_path / "state.sqlite")
    try:
        cases = [
            dict(status="succeeded", page_request=PageRequest(page=1, limit=15)),
            dict(status="succeeded", page_request=PageRequest(page=2, limit=15)),
            dict(status="succeeded", exclude_run_type=["watch_runtime"], page_request=PageRequest(page=1, limit=15)),
            dict(status="succeeded", newest_first=False, page_request=PageRequest(page=1, limit=15)),
            dict(status="canceled", page_request=PageRequest(page=1, limit=10)),
            dict(run_type="agent_run", page_request=PageRequest(page=1, limit=15)),
            dict(run_type="agent_run", page_request=PageRequest(page=2, limit=15)),
            dict(run_type="agent_run", newest_first=False, page_request=PageRequest(page=1, limit=15)),
            dict(run_type="agent_run", status="succeeded", page_request=PageRequest(page=1, limit=15)),
            dict(run_type="watch", page_request=PageRequest(page=1, limit=15)),
            dict(run_type="scheduled", page_request=PageRequest(page=1, limit=15)),
            dict(run_type="task_run", page_request=PageRequest(page=1, limit=10)),
            dict(
                run_type="agent_run",
                created_after="2026-12-02T00:00:00+00:00",
                created_before="2026-12-04T00:00:00+00:00",
                page_request=PageRequest(page=1, limit=15),
            ),
            dict(run_type="agent_run", page_request=PageRequest(page=99, limit=15)),
            # P1-3: empty-string filters normalize to unfiltered (matching _runs_query).
            dict(status="", page_request=PageRequest(page=1, limit=15)),
            dict(run_type="", page_request=PageRequest(page=1, limit=15)),
            dict(status="", run_type="", page_request=PageRequest(page=1, limit=15)),
        ]
        for kw in cases:
            got = store.list_runs_page(**kw)
            exp_ids, exp_has_more = _canonical_run_page(store, **kw)
            assert [row["id"] for row in got.items] == exp_ids, kw
            assert got.has_more is exp_has_more, kw

        # Excluded run_type short-circuits with zero SQL queries.
        empty_page, empty_plans = _capture_plans(
            store,
            lambda: store.list_runs_page(
                run_type="watch_runtime",
                exclude_run_type=["watch_runtime"],
                page_request=PageRequest(page=1, limit=10),
            ),
        )
        assert empty_page.items == []
        assert empty_page.has_more is False
        assert empty_plans == []

        # Verify query plans never fall back to ix_background_runs_status or
        # unconstrained (run_type=?) full-history sorting.
        _, agent_plans = _capture_plans(
            store,
            lambda: store.list_runs_page(
                run_type="agent_run",
                page_request=PageRequest(page=1, limit=15),
            ),
        )
        agent_plan_text = "\n".join(detail for _, details in agent_plans for detail in details)
        assert "ix_agent_runs_type_status_created (run_type=? AND status=?)" in agent_plan_text, agent_plan_text
        assert "ix_background_runs_status" not in agent_plan_text, agent_plan_text

        _, succ_plans = _capture_plans(
            store,
            lambda: store.list_runs_page(
                status="succeeded",
                exclude_run_type=["watch_runtime"],
                page_request=PageRequest(page=1, limit=15),
            ),
        )
        succ_plan_text = "\n".join(detail for _, details in succ_plans for detail in details)
        assert "ix_agent_runs_status_created (status=?)" in succ_plan_text, succ_plan_text
        assert "ix_background_runs_status" not in succ_plan_text, succ_plan_text
    finally:
        store.close()


def _seed_harness_pages():
    store = SQLiteBackgroundTaskStore()
    try:
        for i in range(4):
            store.upsert_scheduled_task(
                {
                    "id": f"task-{i}",
                    "name": f"Task {i}",
                    "prompt": "do work",
                    "schedule_type": "cron",
                    "cron": "0 * * * *",
                    "enabled": i < 2,
                    "created_at": f"2026-12-01T00:0{i}:00+00:00",
                    "updated_at": f"2026-12-01T00:0{i}:00+00:00",
                }
            )
        for i in range(5):
            store.upsert_watch(
                {
                    "id": f"watch-{i}",
                    "name": f"Watch {i}",
                    "shell_command": "true",
                    "enabled": i == 0,
                    "retired_at": None if i < 2 else f"2026-12-01T01:0{i}:00+00:00",
                    "created_at": f"2026-12-01T00:1{i}:00+00:00",
                    "updated_at": f"2026-12-01T00:1{i}:00+00:00",
                }
            )
        for rid, rtype, st, ts in (
            ("r-1", "agent_run", "succeeded", "2026-12-01T02:01:00+00:00"),
            ("r-2", "agent_run", "failed", "2026-12-01T02:02:00+00:00"),
            ("r-3", "watch_runtime", "running", "2026-12-01T02:03:00+00:00"),
            ("r-4", "watch", "completed", "2026-12-01T02:04:00+00:00"),
        ):
            with store.engine.begin() as conn:
                row = store._run_values(
                    {
                        "id": rid,
                        "request_type": rtype,
                        "status": "succeeded",
                        "created_at": ts,
                        "updated_at": ts,
                    }
                )
                row["status"] = st
                conn.execute(agent_runs.insert().values(**row))
        return store.count_scheduled_tasks(), store.count_watches()
    finally:
        store.close()


def test_harness_bootstrap_reuses_badges_and_skips_empty_run_pages(monkeypatch, tmp_path: Path) -> None:
    from storage import device_migration_target

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    monkeypatch.setattr(device_migration_target, "device_boundary", lambda _script: None)
    client = ui_server.app.test_client()
    open_store = ui_server._harness_store
    stores = []

    @contextmanager
    def observe_store(*, read_only=False):
        assert read_only is True
        with open_store(read_only=read_only) as store:
            spy = Mock(wraps=store)
            stores.append(spy)
            yield spy

    monkeypatch.setattr(ui_server, "_harness_store", observe_store)
    empty = client.get("/api/harness/bootstrap?tab=runs").get_json()
    assert empty["counts"]["runs"]["all"] == 0
    assert empty["page"] == {
        "runs": [], "counts": empty["counts"]["runs"], "run_types": [],
        "total": 0, "page": 1, "limit": 30, "has_more": False,
    }
    stores[-1].list_runs_page.assert_not_called()

    _seed_harness_pages()
    badges = client.get("/api/harness/counts").get_json()
    for tab, params, total, narrowed in [
        ("tasks", "page=1", 4, False),
        ("tasks", "status=paused", 2, False),
        ("tasks", "query=Task%203", 1, True),
        ("watches", "page=1", 5, False),
        ("watches", "status=active", 1, False),
        ("watches", "session_id=other", 0, True),
        ("runs", "page=1", 4, False),
        ("runs", "page=3", 4, False),
        ("runs", "status=completed", 2, False),
        ("runs", "status=all", 0, False),
        ("runs", "status=canceled", 0, False),
        ("runs", "exclude_run_type=watch_runtime&status=succeeded", 2, True),
        ("runs", "run_type=watch", 1, True),
        ("runs", "agent_name=other", 0, True),
        ("runs", "definition_id=other", 0, True),
        ("runs", "query=missing", 0, True),
    ]:
        page = client.get(f"/api/harness/{tab}?limit=2&{params}").get_json()
        assert page["total"] == total, params
        result = client.get(f"/api/harness/bootstrap?tab={tab}&limit=2&{params}")
        assert result.get_json() == {"counts": badges, "tab": tab, "page": page}, params
        store = stores[-1]
        assert store.count_scheduled_tasks.call_count == 1 + int(narrowed and tab == "tasks")
        assert store.count_watches.call_count == 1 + int(narrowed and tab == "watches")
        assert store.count_runs_by_status.call_count == 1 + int(narrowed and tab == "runs")
        assert store.count_runs.call_count == int(params == "status=all")
        if tab == "runs":
            assert store.list_runs_page.call_count == int(total > 0 and params != "page=3")
            assert page["run_types"] == ["agent_run", "watch", "watch_runtime"]
            if params == "page=3":
                assert page["page"] == 3 and not page["runs"] and not page["has_more"]

    detail = client.get("/api/harness/runs/r-1").get_json()
    assert detail["ok"] and detail["run"]["id"] == "r-1"
    missing = client.get("/api/harness/runs/missing")
    assert missing.status_code == 404
    assert missing.get_json() == {"ok": False, "code": "run_not_found"}


def test_harness_viewer_denied_before_store_access(monkeypatch, tmp_path: Path) -> None:
    from tests.ui_server_test_helpers import remote_peer, remote_session_cookie, save_config
    from vibe import remote_access

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = save_config(tmp_path)
    client = ui_server.app.test_client()
    client.set_cookie(
        remote_access.SESSION_COOKIE_NAME,
        remote_session_cookie(config, "viewer@example.com", "viewer-1", role="viewer", access_source="email"),
        domain="alex.avibe.bot",
    )
    store = Mock(wraps=ui_server._harness_store)
    monkeypatch.setattr(ui_server, "_harness_store", store)
    for path in ("/api/harness/bootstrap?tab=runs", "/api/harness/runs/missing"):
        response = client.get(path, base_url="https://alex.avibe.bot", environ_base=remote_peer())
        assert response.status_code == 403
        assert response.get_json()["error"] == "instance_access_forbidden"
    store.assert_not_called()


def test_harness_http_endpoints_consolidate_queries_and_preserve_contracts(
    monkeypatch, tmp_path: Path
) -> None:
    from storage import device_migration_target
    from storage.db import dispose_cached_sqlite_engines

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    with ui_server._HARNESS_READ_READY_LOCK:
        ui_server._HARNESS_READ_READY_INODES.clear()
    expected_task_counts, expected_watch_counts = _seed_harness_pages()

    # Track count_runs calls and read_only flags on GET routes.
    orig_count_runs = SQLiteBackgroundTaskStore.count_runs
    count_runs_calls: list[Any] = []

    def _spy_count_runs(self, *args, **kwargs):
        count_runs_calls.append(kwargs.get("status"))
        return orig_count_runs(self, *args, **kwargs)

    monkeypatch.setattr(SQLiteBackgroundTaskStore, "count_runs", _spy_count_runs)

    read_only_flags: list[bool] = []
    orig_init = SQLiteBackgroundTaskStore.__init__

    def _spy_init(self, *args, **kwargs):
        read_only_flags.append(bool(kwargs.get("read_only", False)))
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(SQLiteBackgroundTaskStore, "__init__", _spy_init)

    client = ui_server.app.test_client()

    # P1-1a: when SHIPS_V1 has an active device_boundary, memoization is skipped
    # so cutover admission is never bypassed.
    client.get("/api/harness/runs?exclude_run_type=watch_runtime&page=1&limit=2")
    client.get("/api/harness/runs?exclude_run_type=watch_runtime&page=1&limit=2")
    assert read_only_flags == [False, False]

    # P1-1b: with no active device_boundary, the second GET reuses
    # read_only=True, and dispose_cached_sqlite_engines() immediately
    # invalidates it (preventing stale-inode read_only opens after DB restore).
    monkeypatch.setattr(device_migration_target, "device_boundary", lambda _script: None)
    read_only_flags.clear()
    count_runs_calls.clear()

    # 1. GET /api/harness/runs derives total from counts without calling count_runs.
    runs_all = client.get("/api/harness/runs?exclude_run_type=watch_runtime&page=1&limit=2").get_json()
    assert runs_all["total"] == 3
    assert runs_all["counts"]["all"] == 3
    assert runs_all["counts"]["succeeded"] == 2
    assert runs_all["counts"]["failed"] == 1
    assert runs_all["has_more"] is True
    assert [r["id"] for r in runs_all["runs"]] == ["r-4", "r-2"]
    assert runs_all["run_types"] == ["agent_run", "watch", "watch_runtime"]

    runs_succ = client.get("/api/harness/runs?status=succeeded&exclude_run_type=watch_runtime&page=1&limit=5").get_json()
    assert runs_succ["total"] == 2
    assert [r["id"] for r in runs_succ["runs"]] == ["r-4", "r-1"]
    assert runs_succ["has_more"] is False
    assert count_runs_calls == []
    assert read_only_flags == [False, True]

    # Disposing cached engines clears storage.db._checked_sqlite_paths, so even
    # if the same file is replaced in-place / truncated, the next GET re-checks
    # readiness (read_only=False) rather than opening a broken DB read-only.
    dispose_cached_sqlite_engines()
    read_only_flags.clear()
    res_after_dispose = client.get("/api/harness/runs?status=succeeded&exclude_run_type=watch_runtime&page=1&limit=5")
    assert res_after_dispose.status_code == 200
    assert read_only_flags == [False]

    # P1-2: literal status="all" falls back to count_runs so it matches SQL
    # parity (0 matching rows) instead of colliding with counts["all"].
    count_runs_calls.clear()
    runs_literal_all = client.get("/api/harness/runs?status=all&exclude_run_type=watch_runtime&page=1&limit=5").get_json()
    assert runs_literal_all["total"] == 0
    assert runs_literal_all["runs"] == []
    assert runs_literal_all["counts"]["all"] == 3
    assert count_runs_calls == ["all"]

    # Zero-match status / past-end page skips list_runs_page altogether.
    orig_list_runs_page = SQLiteBackgroundTaskStore.list_runs_page
    list_calls = 0

    def _count_list_runs_page(self, *args, **kwargs):
        nonlocal list_calls
        list_calls += 1
        return orig_list_runs_page(self, *args, **kwargs)

    monkeypatch.setattr(SQLiteBackgroundTaskStore, "list_runs_page", _count_list_runs_page)
    count_runs_calls.clear()
    runs_empty = client.get("/api/harness/runs?status=canceled&exclude_run_type=watch_runtime&page=1&limit=5").get_json()
    assert runs_empty["total"] == 0
    assert runs_empty["runs"] == []
    assert runs_empty["has_more"] is False
    runs_past_end = client.get("/api/harness/runs?exclude_run_type=watch_runtime&page=5&limit=2").get_json()
    assert runs_past_end["total"] == 3
    assert runs_past_end["runs"] == []
    assert runs_past_end["has_more"] is False
    assert list_calls == 0
    assert count_runs_calls == []

    # 2. Unpaginated /api/harness/tasks and /api/harness/watches must not issue
    # redundant count_scheduled_tasks / count_watches queries.
    def _forbid_def_counts(self, *args, **kwargs):
        raise AssertionError("unpaginated harness list must derive counts from returned rows")

    monkeypatch.setattr(SQLiteBackgroundTaskStore, "count_scheduled_tasks", _forbid_def_counts)
    monkeypatch.setattr(SQLiteBackgroundTaskStore, "count_watches", _forbid_def_counts)

    unpaged_tasks = client.get("/api/harness/tasks").get_json()
    assert len(unpaged_tasks["tasks"]) == 4
    assert unpaged_tasks["counts"] == expected_task_counts
    assert unpaged_tasks["total"] == expected_task_counts["total"]
    assert unpaged_tasks["has_more"] is False
    assert definition_counts_from_rows(unpaged_tasks["tasks"]) == expected_task_counts

    unpaged_watches = client.get("/api/harness/watches").get_json()
    assert len(unpaged_watches["watches"]) == 5
    assert unpaged_watches["counts"] == expected_watch_counts
    assert unpaged_watches["total"] == expected_watch_counts["total"]
    assert unpaged_watches["has_more"] is False
    assert definition_counts_from_rows(unpaged_watches["watches"]) == expected_watch_counts
