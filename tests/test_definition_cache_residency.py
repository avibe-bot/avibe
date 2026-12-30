"""Resident mirrors are live work, not a second copy of definition history.

Lifecycle suites cover retirement outcomes. These tests protect the distinct
storage/caching boundary: history never gets hydrated by a reload, yet retired
rows remain addressable and mutable without being cached again.
"""
from __future__ import annotations

import asyncio
import sqlite3
from importlib import import_module

import pytest
from sqlalchemy import event, select, update

from core.scheduled_tasks import ScheduledTaskStore
from core.watches import ManagedWatchStore, WatchRuntimeStateStore
from storage.background import SQLiteBackgroundTaskStore
from storage.models import run_definitions
from vibe import cli


@pytest.mark.parametrize("kind", ["watch", "scheduled"])
def test_mirror_skips_unrelated_writes_but_observes_body_only_edits(kind, monkeypatch):
    from storage.db import get_cached_sqlite_engine

    db = SQLiteBackgroundTaskStore()
    encode = db._watch_values if kind == "watch" else db._scheduled_task_values
    stamp = "2026-11-01T00:00:00+00:00"
    values = encode({"id": "paused", "enabled": False, "name": "old", "mode": "once",
                     "schedule_type": "at", "run_at": stamp, "timezone": "UTC",
                     "created_at": stamp, "updated_at": stamp, "shell_command": "true"})
    with db.engine.begin() as conn:
        conn.execute(run_definitions.insert(), values)
    store = ManagedWatchStore() if kind == "watch" else ScheduledTaskStore()
    get = store.get_watch if kind == "watch" else store.get_task
    engine = get_cached_sqlite_engine(synchronous_full=True)
    reads = []

    def trace(_conn, _cursor, sql, *_):
        if "FROM run_definitions" in sql:
            reads.append(sql)

    event.listen(db.engine, "before_cursor_execute", trace)
    try:
        for i in range(10):
            with engine.begin() as conn:
                conn.exec_driver_sql("INSERT INTO state_meta(key, value_json, updated_at) VALUES (?, '1', ?)",
                                     (f"unrelated-{i}", stamp))
            assert not store.maybe_reload()
        assert not reads
        with sqlite3.connect(db.db_path) as raw:
            raw.execute("UPDATE state_meta SET value_json = '3' WHERE key = 'unrelated-1'")
        raw.close()
        assert not store.maybe_reload()
        assert not reads  # external unrelated commit skips full run_definitions scan via definition_revisions
        statement = "UPDATE run_definitions SET name = ? WHERE id = 'paused'"
        for name in ("first", "again"):
            with engine.begin() as conn:
                conn.exec_driver_sql(statement, (name,))
            assert store.maybe_reload()
            assert get("paused").name == name
        # An unknown writer immediately followed by a known unrelated commit
        # must not get swallowed by the local writer's data_version advance.
        with sqlite3.connect(db.db_path) as raw:
            raw.execute(statement, ("external",))
        raw.close()
        with engine.begin() as conn:
            conn.exec_driver_sql("UPDATE state_meta SET value_json = '2' WHERE key = 'unrelated-1'")
        assert store.maybe_reload()
        assert get("paused").name == "external"

        # Inject an external commit after the pooled COMMIT but before the
        # probe samples it. Both changes can coalesce into a single bump.
        probe = store.sqlite_backend._probe
        sample = probe.clean_version
        raced = []

        def race(*, require_clean=True):
            if not require_clean:
                with sqlite3.connect(db.db_path) as writer:
                    writer.execute(statement, ("raced",))
                writer.close()
                raced.append(True)
            return sample(require_clean=require_clean)

        monkeypatch.setattr(probe, "clean_version", race)
        with engine.begin() as conn:
            conn.exec_driver_sql("UPDATE state_meta SET value_json = '4' WHERE key = 'unrelated-1'")
        assert raced and store.maybe_reload()
        assert get("paused").name == "raced"
    finally:
        event.remove(db.engine, "before_cursor_execute", trace)
        store.sqlite_backend.close()
        db.close()


@pytest.mark.parametrize("kind,total,retired", [("watch", 3800, 3500), ("scheduled", 4000, 3500)])
def test_reload_excludes_retirement_history_without_changing_by_id_or_lists(kind, total, retired):
    db = SQLiteBackgroundTaskStore()
    stamp = "2026-11-01T00:00:00+00:00"
    encode = db._watch_values if kind == "watch" else db._scheduled_task_values
    rows = [encode({
        "id": f"{kind}-{i}", "enabled": i >= retired, "mode": "once",
        "schedule_type": "at", "run_at": "2030-01-01T00:00:00+00:00", "timezone": "UTC",
        "retired_at": stamp if i < retired else None, "created_at": stamp, "updated_at": stamp,
        "last_finished_at": stamp if i < retired else None,
        "last_exit_code": 64 if i < retired else None, "shell_command": "true",
    }) for i in range(total)]
    with db.engine.begin() as conn:
        conn.execute(run_definitions.insert(), rows)
        # Paused definitions are still resident; they are not retirement history.
        conn.execute(update(run_definitions).where(run_definitions.c.id == f"{kind}-{retired}").values(enabled=0))
    store = ManagedWatchStore() if kind == "watch" else ScheduledTaskStore()
    resident = store.list_watches if kind == "watch" else store.list_tasks
    get = store.get_watch if kind == "watch" else store.get_task
    list_all = db.list_watches if kind == "watch" else db.list_scheduled_tasks
    get_projected = db.get_watch if kind == "watch" else db.get_scheduled_task
    statements = []

    def capture(_conn, _cursor, statement, parameters, _context, _executemany):
        if statement.startswith("SELECT"):
            statements.append((statement, parameters))

    event.listen(store.sqlite_backend.engine, "before_cursor_execute", capture)
    try:
        # Exercise data_version too: ordinary external writes must take the same
        # bounded path as startup/recovery reloads, not a separate all-history path.
        store.maybe_reload()
        statements.clear()
        with db.engine.begin() as conn:
            conn.execute(update(run_definitions).where(run_definitions.c.id == f"{kind}-{retired}").values(name="paused"))
        assert store.maybe_reload()
        assert len(resident()) == total - retired
        assert {item.id for item in resident()} == {f"{kind}-{i}" for i in range(retired, total)}
        run_def_statements = [(s, p) for s, p in statements if "FROM run_definitions" in s]
        assert run_def_statements
        statement, parameters = run_def_statements[0]
        with db.engine.connect() as conn:
            plan = "\n".join(row[3] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters))
        assert "SEARCH run_definitions USING INDEX ix_run_definitions_resident" in plan
        assert "USE TEMP B-TREE" not in plan
        assert "retired_at IS NULL" in statement

        historical = f"{kind}-0"
        before = get_projected(historical)
        assert before["lifecycle_state"] == "finished"
        statements.clear()
        assert get(historical).retired_at == stamp
        # Cache-only callers on the controller loop may miss on a retired row.
        # Its fallback must stay one indexed record read, not UI/Run enrichment.
        assert len(statements) == 1
        statement, parameters = statements[0]
        with db.engine.connect() as conn:
            plan = "\n".join(row[3] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters))
        assert "SEARCH run_definitions USING INDEX sqlite_autoindex_run_definitions_1 (id=?)" in plan
        if kind == "scheduled":
            assert "SEARCH agent_runs USING INDEX sqlite_autoindex_agent_runs_1 (id=?) LEFT-JOIN" in plan
        else:
            assert "agent_runs" not in statement
        assert len(resident()) == total - retired
        assert len(list_all()) == total
        assert get_projected(historical) == before
        # A disabled/retired definition can still be paused or removed. Neither
        # a read nor a write may put it back into the resident mirror.
        assert store.set_enabled(historical, False).retired_at == stamp
        assert len(resident()) == total - retired
        remove = store.remove_watch if kind == "watch" else store.remove_task
        assert remove(historical)
        assert get_projected(historical) is None
        assert get_projected(historical, include_removed=True)["lifecycle_state"] == "removed"
    finally:
        store.sqlite_backend.close()
        db.close()


@pytest.mark.parametrize("mutation", ["pause", "release"])
def test_local_watch_publication_cannot_hide_external_restore(mutation):
    store = ManagedWatchStore()
    db = store.sqlite_backend
    try:
        values = db._watch_values({
            "id": "restored", "enabled": True, "mode": "once", "shell_command": "true",
            "metadata": {"watch_target": {"kind": "job", "job_id": "local-job"}} if mutation == "release" else {},
            "created_at": "2026-11-01T00:00:00Z", "updated_at": "2026-11-01T00:00:00Z",
        })
        with db.engine.begin() as conn:
            conn.execute(run_definitions.insert(), values)
        assert store.maybe_reload()
        watch = store.get_watch("restored")
        assert watch.enabled
        if mutation == "pause":
            store.set_enabled(watch.id, False)
            assert not store.get_watch(watch.id).enabled
        else:
            store.release_job_watch(watch.id, released_at="2026-12-01T00:00:00Z")
            assert store.get_watch(watch.id).job_target["released_at"]
        with db.engine.begin() as conn:
            conn.execute(update(run_definitions).where(run_definitions.c.id == watch.id).values(**values))
        assert store.maybe_reload()
        restored = store.get_watch(watch.id)
        assert restored.enabled
        if mutation == "release":
            assert not restored.job_target.get("released_at")
    finally:
        db.close()


def test_watch_retirement_evicts_immediately_and_resume_republishes():
    store = ManagedWatchStore()
    try:
        watch = store.add_watch(
            name=None, session_key="", command=[], shell_command="true", prefix=None, cwd=None,
            mode="once", timeout_seconds=60, lifetime_timeout_seconds=0,
            retry_exit_codes=[75], retry_delay_seconds=30, post_to=None, deliver_key=None,
        )
        assert store.mark_cycle_result(watch.id, exit_code=64, error=None, disable=True)
        assert store.list_watches() == []
        assert store.get_watch(watch.id).last_exit_code == 64
        assert store.set_enabled(watch.id, True).retired_at is None
        assert [item.id for item in store.list_watches()] == [watch.id]
    finally:
        store.sqlite_backend.close()


@pytest.mark.asyncio
async def test_startup_observes_only_the_named_watch_without_reloading_either_mirror(monkeypatch):
    store, runtime = ManagedWatchStore(), WatchRuntimeStateStore()
    writer = SQLiteBackgroundTaskStore()
    try:
        watch = store.add_watch(
            name=None, session_key="", command=[], shell_command="true", prefix=None, cwd=None,
            mode="once", timeout_seconds=60, lifetime_timeout_seconds=0,
            retry_exit_codes=[75], retry_delay_seconds=30, post_to=None, deliver_key=None,
        )
        monkeypatch.setattr(store, "maybe_reload", lambda: pytest.fail("startup reloaded the definition mirror"))
        monkeypatch.setattr(runtime, "load", lambda: pytest.fail("startup loaded every runtime"))
        observed = []
        read_watch = store.sqlite_backend.get_watch

        def read_one(watch_id):
            observed.append(watch_id)
            return read_watch(watch_id)

        monkeypatch.setattr(store.sqlite_backend, "get_watch", read_one)

        async def finish():
            await asyncio.sleep(0.02)
            with writer.engine.begin() as conn:
                conn.execute(update(run_definitions).where(run_definitions.c.id == watch.id).values(
                    enabled=0, retired_at="2026-11-01", last_finished_at="2026-11-01", last_exit_code=64,
                ))

        finishing = asyncio.create_task(finish())
        observed_watch, _ = await cli._wait_for_watch_startup(
            store, runtime, watch.id, timeout_seconds=2, poll_interval_seconds=0.01,
        )
        await finishing
        assert observed_watch.last_exit_code == 64
        assert len(observed) >= 2 and set(observed) == {watch.id}
    finally:
        store.sqlite_backend.close()
        runtime._sqlite.close()
        writer.close()


def test_resident_index_upgrade_and_downgrade_preserve_retirement(monkeypatch):
    revision = import_module("storage.alembic.versions.20261107_0074_resident_definitions_index")
    db = SQLiteBackgroundTaskStore()
    try:
        db.upsert_watch({
            "id": "retired", "enabled": False, "retired_at": "2026-11-01", "mode": "once",
            "created_at": "2026-11-01", "updated_at": "2026-11-01",
        })
        with db.engine.begin() as conn:
            monkeypatch.setattr(revision.op, "get_bind", lambda: conn)
            before = dict(conn.execute(select(run_definitions)).mappings().one())
            revision.downgrade()
            assert not conn.exec_driver_sql("SELECT 1 FROM sqlite_master WHERE name='ix_run_definitions_resident'").first()
            revision.upgrade()
            assert conn.exec_driver_sql("SELECT 1 FROM sqlite_master WHERE name='ix_run_definitions_resident'").first()
            assert dict(conn.execute(select(run_definitions)).mappings().one()) == before
    finally:
        db.close()


def test_partial_key_compare_does_not_advance_revision_past_sibling_edit(monkeypatch):
    """A partial-key compare must not advance the shared revision over a concurrent sibling edit."""
    store = ManagedWatchStore()
    writer = SQLiteBackgroundTaskStore()
    try:
        watch_a = store.add_watch(
            name="A", session_key="", command=[], shell_command="true", prefix=None, cwd=None,
            mode="once", timeout_seconds=60, lifetime_timeout_seconds=0,
            retry_exit_codes=[75], retry_delay_seconds=30, post_to=None, deliver_key=None,
        )
        watch_b = store.add_watch(
            name="B", session_key="", command=[], shell_command="true", prefix=None, cwd=None,
            mode="once", timeout_seconds=60, lifetime_timeout_seconds=0,
            retry_exit_codes=[75], retry_delay_seconds=30, post_to=None, deliver_key=None,
        )
        store.load()
        baseline = store._resident_rows
        assert baseline is not None and baseline.revision is not None
        initial_rev = baseline.revision

        # Simulate another process editing watch_b after changed_keys() returned
        # a local key set {watch_a.id} but before resident_changed opens its snapshot.
        with sqlite3.connect(writer.db_path) as raw:
            raw.execute("UPDATE run_definitions SET name = 'B-external' WHERE id = ?", (watch_b.id,))
        raw.close()
        monkeypatch.setattr(store.sqlite_backend._probe, "changed_keys", lambda: frozenset({watch_a.id}))
        assert store.sqlite_backend.resident_changed("watch", baseline) is False
        assert baseline.revision == initial_rev

        # On the subsequent ambiguous-commit check (changed_keys -> None), the revision
        # fast path must see the revision delta and detect watch_b's external edit.
        monkeypatch.setattr(store.sqlite_backend._probe, "changed_keys", lambda: None)
        assert store.sqlite_backend.resident_changed("watch", baseline) is True
    finally:
        store.sqlite_backend.close()
        writer.close()


def test_insert_or_replace_invalidates_replaced_resident_kind_under_default_sqlite():
    """External INSERT OR REPLACE with default recursive_triggers=OFF must bump the replaced kind."""
    watch_store = ManagedWatchStore()
    task_store = ScheduledTaskStore()
    try:
        watch = watch_store.add_watch(
            name="W", session_key="", command=[], shell_command="true", prefix=None, cwd=None,
            mode="once", timeout_seconds=60, lifetime_timeout_seconds=0,
            retry_exit_codes=[75], retry_delay_seconds=30, post_to=None, deliver_key=None,
        )
        watch_store.load()
        task_store.load()
        db_path = watch_store.sqlite_backend.db_path
        # Case 1: external INSERT OR REPLACE turns a resident watch into a retired row.
        with sqlite3.connect(db_path) as raw:
            assert raw.execute("PRAGMA recursive_triggers").fetchone()[0] == 0
            row = dict(zip(
                [col[0] for col in raw.execute("SELECT * FROM run_definitions WHERE id = ?", (watch.id,)).description],
                raw.execute("SELECT * FROM run_definitions WHERE id = ?", (watch.id,)).fetchone(),
            ))
            row["retired_at"] = "2026-12-30T00:00:05Z"
            cols = ", ".join(row.keys())
            placeholders = ", ".join("?" for _ in row)
            raw.execute(f"INSERT OR REPLACE INTO run_definitions ({cols}) VALUES ({placeholders})", tuple(row.values()))
        raw.close()
        assert watch_store.maybe_reload() is True
        assert watch_store.list_watches() == []

        # Case 2: external INSERT OR REPLACE turns a resident watch into a resident scheduled task.
        watch2 = watch_store.add_watch(
            name="W2", session_key="", command=[], shell_command="true", prefix=None, cwd=None,
            mode="once", timeout_seconds=60, lifetime_timeout_seconds=0,
            retry_exit_codes=[75], retry_delay_seconds=30, post_to=None, deliver_key=None,
        )
        watch_store.load()
        task_store.load()
        with sqlite3.connect(db_path) as raw:
            row2 = dict(zip(
                [col[0] for col in raw.execute("SELECT * FROM run_definitions WHERE id = ?", (watch2.id,)).description],
                raw.execute("SELECT * FROM run_definitions WHERE id = ?", (watch2.id,)).fetchone(),
            ))
            row2["definition_type"] = "scheduled"
            cols = ", ".join(row2.keys())
            placeholders = ", ".join("?" for _ in row2)
            raw.execute(f"INSERT OR REPLACE INTO run_definitions ({cols}) VALUES ({placeholders})", tuple(row2.values()))
        raw.close()
        assert watch_store.maybe_reload() is True
        assert watch_store.list_watches() == []
        assert task_store.maybe_reload() is True

        # Case 3: external UPDATE OR REPLACE displaces a resident watch via another row's PK collision.
        watch3 = watch_store.add_watch(
            name="W3", session_key="", command=[], shell_command="true", prefix=None, cwd=None,
            mode="once", timeout_seconds=60, lifetime_timeout_seconds=0,
            retry_exit_codes=[75], retry_delay_seconds=30, post_to=None, deliver_key=None,
        )
        task3 = task_store.add_task(
            name="T3", session_key="", prompt="hi", schedule_type="cron", cron="0 * * * *", run_at=None, timezone_name="UTC",
        )
        watch_store.load()
        task_store.load()
        with sqlite3.connect(db_path) as raw:
            assert raw.execute("PRAGMA recursive_triggers").fetchone()[0] == 0
            raw.execute("UPDATE OR REPLACE run_definitions SET id = ? WHERE id = ?", (watch3.id, task3.id))
        raw.close()
        assert watch_store.maybe_reload() is True
        assert watch_store.list_watches() == []
        assert task_store.maybe_reload() is True
    finally:
        watch_store.sqlite_backend.close()
        task_store.sqlite_backend.close()
