"""HFR-161/269/477: admission under the writer lock must not walk Run history."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import sqlite3
from threading import Barrier
from types import SimpleNamespace

import pytest
from sqlalchemy import event

from core.services.who import Roster
from core.watches import ManagedWatchService, ManagedWatchStore
from storage import background as bg
from tests.test_who import AT, NOW, session


@pytest.fixture
def store(tmp_path, sqlite_db_factory):
    backend = bg.SQLiteBackgroundTaskStore(sqlite_db_factory(tmp_path / "admission.sqlite"), track_changes=False)

    @event.listens_for(backend.engine, "checkout")
    def limit_variables(raw, record, proxy):
        if hasattr(raw, "setlimit"):  # Python 3.11+
            raw.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
            assert raw.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) == 999

    try:
        yield backend
    finally:
        event.remove(backend.engine, "checkout", limit_variables)


@contextmanager
def _reads(engine):
    reads = []

    def record(conn, cursor, sql, params, context, many):
        if sql.startswith("SELECT"):
            reads.append((sql, params))

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield reads
    finally:
        event.remove(engine, "before_cursor_execute", record)


def _fire(store, key, run_id, **identity):
    return store.enqueue_definition_run(
        dict(id=run_id, task_id=key, source_kind="scheduler", run_type="scheduled", status="queued", created_at=AT),
        suppress_scheduler_successor=True, **identity,
    )


def _watch(store, key):
    return store.upsert_watch_with_queued_run(
        dict(id=key, command=["true"], created_at=AT), expect=None,
        run_payload=dict(id=f"hook-{key}", task_id=key, run_type="watch", status="queued", created_at=AT),
    )


_IDENTITY = dict(expected_run_at=AT, expected_timezone="UTC", expected_updated_at=AT, expected_job_id="job")


def _capture(store):
    for key, schedule in (("cron", "cron"), ("once", "at")):
        store.upsert_scheduled_task(dict(id=key, created_at=AT, schedule_type=schedule, run_at=AT))
    with _reads(store.engine) as reads:
        assert _fire(store, "cron", "first")
        assert _fire(store, "once", "second", **_IDENTITY)
        assert _watch(store, "watch")
        keys = [f"peer{i}" for i in range(200)]
        assert store.existing_live_watch_ids(["watch", *keys[1:64]]) == {"watch"}
        with store.engine.connect() as conn:
            Roster(conn, None, NOW)._live_peer_ids(keys)
    cron, once, watch = [q for q in reads if q[0].startswith("SELECT agent_runs.id ") and "definition_id =" in q[0]]
    recovery, = [q for q in reads if q[0].startswith("SELECT run_definitions.id ") and "id IN (" in q[0]]
    peers, = [q for q in reads if q[0].startswith("SELECT DISTINCT") and "FROM agent_runs" in q[0]]
    turns = [q for q in reads if q[0].startswith("SELECT session_id FROM session_turns")]
    assert len(turns) == 2
    return cron, once, watch, recovery, peers, *turns


def _history(conn, size):
    conn.exec_driver_sql("DELETE FROM agent_runs")
    conn.exec_driver_sql("""INSERT INTO agent_runs
        (id,definition_id,source_kind,run_type,status,created_at,updated_at,metadata_json)
        VALUES (?,?,'scheduler','scheduled','succeeded',?,?, '{}')""",
        [(f"history{i}", ("cron", "once", "other")[i % 3], f"2026-01-01T00:00:00.{i:06}Z", AT) for i in range(size)])


@pytest.mark.parametrize("legacy", [False, True])
def test_bound_admission_plans_before_and_after_analyze(store, legacy):
    queries = _capture(store)
    with store.engine.begin() as conn:
        if legacy:
            conn.exec_driver_sql("CREATE INDEX ix_background_runs_status ON agent_runs(status)")
        _history(conn, 600)
        conn.exec_driver_sql("""INSERT INTO run_definitions(id,definition_type,enabled,created_at,updated_at,metadata_json)
            VALUES (?,'watch',1,?,?,'{}')""", [(f"w{i}", AT, AT) for i in range(600)])
        # SQLite 3.45 marks single-valued indexes low quality for the life
        # of the connection, so exercise the single-pair case last.
        for definitions, statuses in [(0, 0), (1, 2), (1, 3), (2, 3), (5, 3), (1, 1)]:
            if definitions:
                conn.exec_driver_sql("""UPDATE agent_runs SET definition_id='def'||(rowid % ?),
                    status=CASE rowid % ? WHEN 0 THEN 'succeeded' WHEN 1 THEN 'failed' ELSE 'canceled' END""",
                    (definitions, statuses))
                conn.exec_driver_sql("ANALYZE")
            plans = ["\n".join(r[3] for r in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params))
                     for sql, params in queries]
            both = "SEARCH agent_runs USING INDEX ix_agent_runs_definition_status (definition_id=? AND status=?)"
            status = "SEARCH agent_runs USING INDEX ix_agent_runs_status_created (status=?)"
            for plan in plans[:3]:
                # With just one distinct pair SQLite 3.45 refuses equality
                # on that index. A live-status seek still skips all history.
                assert both in plan or (definitions == statuses == 1 and status in plan), (definitions, statuses, plan)
            assert "SEARCH run_definitions USING INDEX sqlite_autoindex_run_definitions_1 (id=?)" in plans[3], plans[3]
            legacy_status = "SEARCH agent_runs USING INDEX ix_background_runs_status (status=?)"
            assert (legacy_status if legacy else status) in plans[4] or (
                definitions == statuses == 1 and status in plans[4]
            ), plans[4]
            for plan in plans[5:]:
                assert "SEARCH session_turns" in plan and "session_id=?" in plan, plan


def test_negative_scheduler_probe_has_bounded_vm_work(store):
    cron, once, *_ = _capture(store)
    with store.engine.begin() as conn:
        _history(conn, 10_000)
        raw = conn.connection.driver_connection
        # Abort after 1000 VM instructions. A source-only or definition-only
        # seek has thousands of matching rows even though none are live.
        raw.set_progress_handler(lambda: 1, 1000)
        try:
            for sql, params in (cron, once):
                assert conn.exec_driver_sql(sql, params).all() == []
        finally:
            raw.set_progress_handler(None, 0)


@pytest.mark.parametrize("missing", [False, True])
def test_admission_decisions(store, missing):
    with store.engine.begin() as conn:
        if missing:
            conn.exec_driver_sql("DROP INDEX ix_agent_runs_definition_status")
        _history(conn, 100)
        rows = []
        expected = {}
        for status in ("queued", "pending", "running", "processing"):
            for evidence in ("none", "delivery", "pid", "worker", "manual"):
                key = f"{status}-{evidence}"
                # None of these automatic Agent Runs has an accepted input, even with a PID.
                expected[key] = evidence == "manual"
                rows.append((key, key, status, "manual" if evidence == "manual" else "scheduler",
                             key if evidence == "delivery" else None, 42 if evidence == "pid" else None,
                             '{"command_worker":{}}' if evidence == "worker" else "{}"))
        session(conn, "session")
        conn.exec_driver_sql("""INSERT INTO message_deliveries
            (id,session_id,state,submitted_at,priority,snapshot_sha256,dispatch_sha256,updated_at)
            VALUES (?,'session','queued','now','p1','','','now')""", [(r[4],) for r in rows if r[4]])
        rows.append(("other", "unrelated", "queued", "scheduler", None, None, "{}"))
        conn.exec_driver_sql("""INSERT INTO agent_runs
            (id,definition_id,status,source_kind,delivery_id,pid,metadata_json,run_type,created_at,updated_at)
            VALUES (?,?,?,?,?,?,?,'scheduled','now','now')""", rows)
    for key in ("cron", *expected):
        assert store.upsert_scheduled_task(dict(id=key, schedule_type="cron", created_at=AT))
    assert _fire(store, "cron", "clean")
    for key, admitted in expected.items():
        assert (_fire(store, key, f"new-{key}") is not None) == admitted, key

    marker = {k.removeprefix("expected_"): v for k, v in _IDENTITY.items()}
    for mismatch in (None, *marker):
        key = f"at-{mismatch}"
        store.upsert_scheduled_task(dict(id=key, schedule_type="at", run_at=AT, created_at=AT))
        prior = {**marker, mismatch: "stale"} if mismatch else marker
        with store.engine.begin() as conn:
            conn.exec_driver_sql("""INSERT INTO agent_runs
                (id,definition_id,status,source_kind,metadata_json,run_type,created_at,updated_at)
                VALUES (?,?,'pending','scheduler',?,'scheduled','now','now')""",
                (key, key, json.dumps({bg.TASK_SCHEDULE_CONSUMED_METADATA_KEY: prior})))
        assert bool(_fire(store, key, f"new-{key}", **_IDENTITY)) == bool(mismatch)
        assert bool(store.get_scheduled_task(key)["retired_at"]) == bool(mismatch)

    for status in ("queued", "pending", "running", "processing", "succeeded"):
        for outcome in ("event", "retrying", "failure_retry", "different-type"):
            key = f"watch-{status}-{outcome}"
            with store.engine.begin() as conn:
                conn.exec_driver_sql("""INSERT INTO agent_runs
                    (id,definition_id,status,run_type,metadata_json,created_at,updated_at)
                    VALUES (?,?,?,?,?,'now','now')""", (key, key, status,
                        "scheduled" if outcome == "different-type" else "watch", json.dumps({"watch_hook_outcome": outcome})))
            assert _watch(store, key) == (outcome != "event" or status == "succeeded"), key


@pytest.mark.parametrize("due, expected", [("2026-11-29T20:01:00+08:00", "12:01"), (None, "11:55")])
def test_cron_writer_exhaustion_names_only_the_missed_tick(store, monkeypatch, caplog, due, expected):
    store.upsert_scheduled_task(dict(id="daily", schedule_type="cron", cron="* * * * *", prompt="private", created_at=AT))
    attempts = []

    def busy(conn):
        attempts.append(conn)
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(bg, "reserve_write_lock", busy)
        assert _fire(store, "daily", "miss", cron_due_at=due) is None
    assert len(attempts) == 3 and len(set(attempts)) == 1
    assert caplog.messages == [f"Missed cron firing: writer busy for definition_id=daily due_at=2026-11-29T{expected}:00+00:00"]
    assert "private" not in caplog.text and "locked" not in caplog.text
    assert store.get_run("miss") is None
    assert _fire(store, "daily", "next", cron_due_at="2026-11-29T12:02:00Z")


@pytest.mark.parametrize("failure", ["not_busy", "after_begin", "commit", "one_shot", "manual"])
def test_cron_writer_retry_never_replays_other_failures(store, monkeypatch, failure):
    from sqlalchemy.exc import OperationalError

    once = failure == "one_shot"
    store.upsert_scheduled_task(dict(id="daily", schedule_type="at" if once else "cron", run_at=AT, created_at=AT))
    reserve = bg.reserve_write_lock
    attempts = []

    def fail(conn):
        attempts.append(conn)
        if failure in ("after_begin", "commit"):
            reserve(conn)
            if failure == "commit":
                return
        raise sqlite3.OperationalError("disk I/O error" if failure == "not_busy" else "database is locked")

    commit = store.engine.dialect.do_commit

    def lost_ack(raw):
        commit(raw)
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(bg, "reserve_write_lock", fail)
        if failure == "commit":
            patch.setattr(store.engine.dialect, "do_commit", lost_ack)
        with pytest.raises((sqlite3.OperationalError, OperationalError)):
            if failure == "manual":
                store.enqueue_definition_run(dict(id="run", task_id="daily", source_kind="cli", run_type="scheduled",
                                                  status="queued", created_at=AT))
            else:
                _fire(store, "daily", "run", **(_IDENTITY if once else {}))
    assert len(attempts) == 1
    assert bool(store.get_run("run")) == (failure == "commit")


def test_concurrent_fires_reserve_one_successor(store):
    store.upsert_scheduled_task(dict(id="cron", schedule_type="cron", created_at=AT))
    gate = Barrier(2)

    def fire(key):
        gate.wait(timeout=5)
        return _fire(store, "cron", key)

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(result is not None for result in pool.map(fire, ("one", "two"))) == 1
    with store.engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM agent_runs WHERE definition_id='cron'").scalar_one() == 1


def test_recovery_only_reads_runtime_watch_ids(store, tmp_path):
    ids = [f"w{i}" for i in range(551)]
    with store.engine.begin() as conn:
        conn.exec_driver_sql("""INSERT INTO run_definitions
            (id,definition_type,retired_at,deleted_at,enabled,created_at,updated_at,metadata_json)
            VALUES (?,?,?,?,0,'now','now','{}')""", [
                (ids[0], "watch", None, None), (ids[200], "watch", AT, None), (ids[-1], "watch", None, None),
                (ids[1], "scheduled", None, None), (ids[2], "watch", None, AT), ("outside", "watch", None, None),
            ])
    assert store.existing_live_watch_ids(ids) == {ids[0], ids[200], ids[-1]}
    mirror = ManagedWatchStore(tmp_path / "watches.json")
    mirror._sqlite = store
    state = {"watches": {key: {"running": False} for key in ids}}
    service = ManagedWatchService(
        controller=SimpleNamespace(), store=mirror, request_store=SimpleNamespace(),
        runtime_store=SimpleNamespace(load_for_recovery=lambda: state),
    )
    with _reads(store.engine) as reads:
        assert service._inspect_stale_workers().recovered
        state["watches"] = {"bad": {}}
        assert not service._inspect_stale_workers().recovered
        state["watches"] = {}
        assert service._inspect_stale_workers().recovered
    batches = [p for sql, p in reads if "FROM run_definitions" in sql]
    assert all(len(params) <= 201 for params in batches)
    assert [key for params in batches for key in params if key != "watch"] == ids


@pytest.mark.parametrize("missing", [False, True])
def test_old_peers_outside_global_samples_match_keyed_live_state(store, missing):
    with store.engine.connect() as conn:
        if missing:
            conn.exec_driver_sql("DROP INDEX ix_agent_runs_status_created")
        session(conn, "caller")
        ids = [f"peer{i}" for i in range(551)]
        old = "2026-10-01T00:00:00Z"
        conn.exec_driver_sql("""INSERT INTO agent_sessions
            (id,agent_backend,agent_variant,session_anchor,native_session_id,status,metadata_json,created_at,updated_at,last_active_at)
            VALUES (?,'vibey','default',?,?,'active','{}',?,?,?)""", [(s, s, s, old, old, old) for s in ids])
        conn.exec_driver_sql("INSERT INTO session_delegations VALUES ('caller',?,'m','r','answered',NULL,'now')",
                             [(s,) for s in ids])
        conn.exec_driver_sql("""INSERT INTO session_turns
            (id,session_id,initial_delivery_id,state,backend,created_at,updated_at,
             start_attempt_id,dispatch_text,dispatch_sha256,start_receipt_outcome)
            VALUES (?,?,?,?,'vibey',?,?,?,?,?,?)""",
            [(s, s, s, state, AT, AT, attempt, attempt, attempt, receipt)
             for s, state, attempt, receipt in [(ids[0], "starting", "a", None), (ids[1], "active", "b", "accepted"),
                                                 (ids[2], "waiting", None, None), (ids[10], "waiting", None, None)]])
        # A full global sample must not hide the old peer whose only
        # qualifying work is a queued Watch. These are outside the peer set.
        conn.exec_driver_sql("""INSERT INTO agent_runs (id,session_id,run_type,status,metadata_json,created_at,updated_at)
            VALUES (?,?,'agent_run','queued','{}',?,?)""", [(f"busy{i}", f"busy{i}", AT, AT) for i in range(105)])
        conn.exec_driver_sql("""INSERT INTO agent_runs (id,session_id,run_type,status,metadata_json,created_at,updated_at)
            VALUES (?,?,?,?,?,'now','now')""", [(s, s, kind, status, meta) for s, kind, status, meta in [
                (ids[2], "agent_run", "running", "{}"), (ids[3], "scheduled", "pending", "{}"),
                (ids[4], "task_run", "processing", "{}"), (ids[5], "watch", "queued", "{}"),
                (ids[6], "watch_runtime", "running", "{}"), (ids[7], "scheduled", "running", '{"command":{}}'),
                (ids[8], "task_run", "queued", '{"command":{}}'), (ids[9], "agent_run", "failed", "{}"),
                (ids[-1], "hook_send", "running", "{}"), ("other", "watch", "running", "{}"),
            ]])
        roster = Roster(conn, "caller", NOW)
        with _reads(conn) as live_reads:
            assert roster._live_peer_ids(ids) == {*ids[:6], ids[10], ids[-1]}
        live_batches = [p for sql, p in live_reads if "+session_id IN" in sql]
        assert len(live_batches) == 3 and all(len(chunk) <= 200 for chunk in live_batches)
        with _reads(conn) as reads:
            rows = roster.everyone()["sessions"]["yours"]
        assert {row["session_id"]: row["state"] for row in rows} == {
            ids[0]: "running", ids[1]: "running", ids[2]: "running", ids[3]: "queued",
            ids[4]: "running", ids[5]: "queued", ids[10]: "queued", ids[-1]: "running",
        }
        batches = [p for sql, p in reads if "+session_id IN" in sql]
        assert all(len(chunk) <= 200 for chunk in batches)
        assert not any(ids[11] in p for _, p in reads)
