"""Quota wait facts, the automatic Task admission bound and idle observation."""
import asyncio
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from types import SimpleNamespace

import pytest
from apscheduler.events import EVENT_JOB_SUBMITTED, JobSubmissionEvent
from sqlalchemy import event, select

from core.scheduled_tasks import ScheduledTaskService, ScheduledTaskStore, TaskExecutionStore
from core.services.who import Roster
from storage import harness_delivery, message_deliveries as deliveries, quota_continuations as quota, quota_waits
from storage.background import SQLiteBackgroundTaskStore, TASK_SCHEDULE_CONSUMED_METADATA_KEY
from storage.models import agent_runs, state_meta
from storage.workbench_sessions_service import get_session
from tests.backend_failure_retry_helpers import seed_failed_notice
from tests.test_inbox_questions import OWNER
from tests.test_live_board import _bot, _turn
from tests.test_quota_continuation import SID, _cut, _evidence
from tests.test_session_delivery_fsm import (  # noqa: F401
    _activate, _fsm_schema_template, _insert_queued_delivery_with_run, managers,
)
from tests.test_sqlite_admission_reads import _IDENTITY, _fire, _reads, store  # noqa: F401
from tests.test_who import AT, db, session  # noqa: F401


def _enable(conn):
    conn.execute(state_meta.insert().values(key="experimental.quota_auto_continue", value_json='{"enabled":true}', updated_at=AT))


def test_wait_beats_generic_run_across_midnight_and_disappears_on_stop(db):
    _enable(db)
    sid = "ordinary"
    session(db, sid)
    bot = _bot(db, "team", "Team")
    now = datetime.now(timezone.utc) + timedelta(days=2)
    reset = (now + timedelta(seconds=1)).isoformat()
    for key in (sid, bot):
        _, turn, _ = seed_failed_notice(db, session_id=key, evidence=_evidence(reset_at=reset))
        db.execute(agent_runs.insert().values(id=key, status="running", run_type="scheduled", session_id=key,
                                              created_at=AT, updated_at=AT, metadata_json="{}"))
        expected = {"source": "Fixture", "since": turn["terminal_at"], "reset_at": reset}
        row = get_session(db, key, authorization_context=OWNER)
        assert row["agent_status"] == "waiting_for_quota" and row["waiting_for_quota"] == expected
        full = Roster(db, None, now).snapshot(all_rows=True)
        group = full["bots"] if key == bot else full["sessions"]["live"]
        shown, = [item for item in group if item["session_id"] == key]
        assert shown["state"] == "waiting_for_quota" and shown["waiting_for_quota"] == expected
        assert shown["state_since"] == turn["terminal_at"]
        assert "reset_at" not in quota_waits.pending_heads(db, [key], now=now + timedelta(seconds=1))[key]
    roster = Roster(db, None, now)
    assert roster.live_state(bot)[0] == "running"  # The board sees the underlying Run, not Who's overlay.
    db.execute(agent_runs.delete().where(agent_runs.c.id == bot))
    assert roster.live_state(bot) is None
    assert roster.bot(roster.bots[bot], detail=False, all_rows=False)["waiting_for_quota"] == expected
    _turn(db, bot, outcome=None, at=now)
    assert Roster(db, None, now).detail(bot)["state"] == "running"
    assert "waiting_for_quota" not in get_session(db, bot, authorization_context=OWNER)
    db.execute(state_meta.delete().where(state_meta.c.key == "experimental.quota_auto_continue"))
    assert "waiting_for_quota" not in get_session(db, sid, authorization_context=OWNER)
    assert Roster(db, None, now).detail(sid)["state"] == "running"
    _enable(db)
    owner = quota.pending(db, sid)
    assert deliveries.retire_not_written(db, sid, owner["id"], reason="quota_continuation_stopped")
    assert "waiting_for_quota" not in get_session(db, sid, authorization_context=OWNER)
    assert Roster(db, None, now).detail(sid)["state"] == "running"


def test_old_peer_with_only_a_wait_survives_both_who_filters(db):
    _enable(db)
    session(db, "caller")
    session(db, SID)
    seed_failed_notice(db, session_id=SID, evidence=_evidence())
    db.exec_driver_sql("INSERT INTO session_delegations VALUES ('caller',?,'m','r','answered',NULL,'now')", (SID,))
    now = datetime.now(timezone.utc) + timedelta(days=3)
    cutoff = (now - timedelta(days=1)).isoformat()
    db.exec_driver_sql("UPDATE agent_sessions SET last_active_at=?, created_at=? WHERE id=?", (AT, AT, SID))
    roster = Roster(db, "caller", now)
    assert roster._live_peer_ids([SID]) == {SID}
    assert [r["id"] for r in roster.dispatch_peers("caller", active_since=cutoff)] == [SID]
    assert roster.detail(SID)["state"] == "waiting_for_quota"
    db.execute(state_meta.delete().where(state_meta.c.key == "experimental.quota_auto_continue"))
    assert not roster._live_peer_ids([SID])
    assert not list(roster.dispatch_peers("caller", active_since=cutoff))


@pytest.mark.parametrize("path", ["detail", "live", "window", "peers"])
def test_who_wait_view_failure_does_not_hide_base_rows(db, path, monkeypatch, caplog):
    _enable(db)
    session(db, "caller")
    session(db, SID)
    db.exec_driver_sql("INSERT INTO session_delegations VALUES ('caller',?,'m','r','answered',NULL,'now')", (SID,))
    now = datetime.now(timezone.utc)
    _turn(db, SID, outcome=None, at=now)
    roster = Roster(db, "caller", now)

    def fail(*args, **kwargs):
        raise RuntimeError("private view failure")

    if path == "window":
        monkeypatch.setattr(quota_waits, "candidates", fail)
        assert SID in roster._activity_sets(AT)[2]
    elif path == "peers":
        query = roster.query
        monkeypatch.setattr(roster, "query", lambda sql, *args: fail() if "dedupe_key" in sql else query(sql, *args))
        assert [row["id"] for row in roster.dispatch_peers("caller", active_since=AT)] == [SID]
    else:
        monkeypatch.setattr(quota_waits, "pending_heads", fail)
        if path == "live":
            assert roster._live_peer_ids([SID]) == {SID}
        else:
            assert roster.detail(SID)["state"] == "running"
    assert caplog.text.count("Quota wait view unavailable") == 1 and "private view failure" not in caplog.text


def test_failed_owner_lookup_cannot_reserve_a_second_wait(managers, monkeypatch, caplog):
    gate, _, engine, _, _ = managers
    with engine.begin() as conn:
        _enable(conn)
    first, _ = asyncio.run(_activate(gate))
    _cut(gate, first)
    with engine.connect() as conn:
        before = quota.pending(conn, SID)
    assert before
    second, _ = asyncio.run(_activate(gate, text="new message"))
    with monkeypatch.context() as fault:
        def unavailable(*args, **kwargs):
            raise RuntimeError("unknown wait")

        fault.setattr(quota, "pending", unavailable)
        fault.setattr(quota, "reserve_input", lambda *a, **k: pytest.fail("reserved without confirming absence"))
        _cut(gate, second)
    with engine.connect() as conn:
        assert quota.pending(conn, SID) == before
        assert deliveries.get_turn(conn, second)["terminal_outcome"] == "failed"
    assert f"Quota continuation reservation failed for Turn={second}" in caplog.text
    assert "unknown wait" not in caplog.text


def test_archive_ends_the_quota_wait_before_a_late_stop(managers):
    from storage.workbench_sessions_service import archive_session, restore_session

    manager, _, engine, _, _ = managers
    with engine.begin() as conn:
        _enable(conn)
    turn, _ = asyncio.run(_activate(manager))
    _cut(manager, turn)
    with engine.begin() as conn:
        assert SID in quota_waits.pending_heads(conn, [SID])
        waiting = quota.pending(conn, SID)['id']
        archived = archive_session(conn, SID)
        assert archived['archive_turn_id'] is None
        assert deliveries.get_delivery(conn, waiting)['state'] == 'retired'
    with engine.begin() as conn:
        assert restore_session(conn, SID)['status'] == 'active'
        assert SID not in quota_waits.pending_heads(conn, [SID])


def test_wait_resets_idle_until_stop(managers, monkeypatch):
    gate, _, engine, other, _ = managers
    with engine.begin() as conn:
        _enable(conn)
    turn, _ = asyncio.run(_activate(gate))
    _cut(gate, turn)
    now = datetime.now(timezone.utc)
    _insert_queued_delivery_with_run(engine, delivery_id="follower", text="job", now=now.isoformat(),
                                     run_id="fire", run_status="running", trigger="scheduled")
    with engine.begin() as conn:
        conn.execute(agent_runs.update().where(agent_runs.c.id == "fire").values(run_type="scheduled", source_kind="scheduler"))
        run = conn.execute(select(agent_runs).where(agent_runs.c.id == "fire")).mappings().one()
    with _reads(engine) as reads, engine.connect() as conn:
        assert quota_waits.candidates(conn, 10) == [SID]
        assert SID in quota_waits.pending_heads(conn, [SID, "unrelated"])
        plans = ["\n".join(r[3] for r in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, args))
                 for sql, args in reads if "FROM message_deliveries" in sql]
        assert len(plans) == 2
        assert all("SEARCH message_deliveries" in p and "dedupe_key" in p for p in plans), plans
        assert "SEARCH session_turns" in plans[1] and "session_id=?" in plans[1], plans
    idle = {"follower": (turn, now - timedelta(hours=1))}
    with monkeypatch.context() as fault:
        def unavailable(*args, **kwargs):
            raise RuntimeError("unknown wait")

        fault.setattr(quota_waits, "pending_heads", unavailable)
        with pytest.raises(RuntimeError, match="unknown wait"):
            harness_delivery.expire_idle_task(other, run, now, idle)
    assert not harness_delivery.expire_idle_task(other, run, now, idle)
    assert not idle
    assert not harness_delivery.expire_idle_task(other, run, now + timedelta(minutes=8), idle)
    assert asyncio.run(gate.cancel(SID))["ok"]
    assert not harness_delivery.expire_idle_task(other, run, now + timedelta(minutes=9), idle)
    assert harness_delivery.expire_idle_task(other, run, now + timedelta(minutes=14), idle)


@pytest.mark.parametrize("policy", ["existing", "create_per_run"])
def test_cron_fence_survives_pid_delivery_and_restart_and_records_due_once(store, policy):
    with store.engine.begin() as conn:
        _enable(conn)
        session(conn, SID)
    store.upsert_scheduled_task(dict(id="daily", session_id=SID, session_policy=policy, schedule_type="cron",
                                     cron="* * * * *", timezone="UTC", prompt="job", created_at=AT))
    assert _fire(store, "daily", "first")
    with store.engine.begin() as conn:
        conn.execute(agent_runs.update().where(agent_runs.c.id == "first").values(status="running", pid=123))
    due = "2026-11-29T20:01:00+08:00"
    with _reads(store.engine) as reads:
        assert _fire(store, "daily", "late", cron_due_at=due) is None
    with store.engine.begin() as conn:
        sql, args = next(q for q in reads if "FROM agent_runs" in q[0] and "definition_id =" in q[0])
        plan = "\n".join(row[3] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, args))
        assert "(definition_id=? AND status=?)" in plan and "(id=?)" in plan, plan
        _, _, inputs = seed_failed_notice(conn, session_id=SID, evidence=_evidence())
        hold = quota.pending(conn, SID)
        conn.execute(agent_runs.update().where(agent_runs.c.id == "first").values(delivery_id=hold["id"], session_id=SID))
    restarted = SQLiteBackgroundTaskStore(store.db_path, track_changes=False)
    assert _fire(restarted, "daily", "dup", cron_due_at=due) is None
    assert _fire(restarted, "daily", "next", cron_due_at="2026-11-29T12:02:00Z") is None
    with store.engine.begin() as conn:
        raw, = conn.scalars(select(agent_runs.c.metadata_json))
        history = json.loads(raw)["quota_skipped_ticks"]
        assert history["count"] == 2
        ticks = history["samples"]
        assert [tick["due_at"] for tick in ticks] == ["2026-11-29T12:01:00+00:00", "2026-11-29T12:02:00+00:00"]
        assert all(tick["cron"] == "* * * * *" and tick["generation"] for tick in ticks)
        conn.execute(agent_runs.update().where(agent_runs.c.id == "first").values(delivery_id=inputs[0]["id"]))
    assert _fire(restarted, "daily", "follower")
    assert _fire(restarted, "daily", "extra") is None
    restarted.engine.dispose()


@contextmanager
def _fail_cron_read(store, policy, *, persistent=False, lose_writer=False, occupied=False):
    with store.engine.begin() as conn:
        _enable(conn)
        session(conn, SID)
    store.upsert_scheduled_task(dict(id="daily", session_id=SID, session_policy=policy, schedule_type="cron",
                                     cron="* * * * *", prompt="private task", created_at=AT))
    if occupied:
        assert _fire(store, "daily", "prior")
        with store.engine.begin() as conn:
            conn.execute(agent_runs.update().where(agent_runs.c.id == "prior").values(status="running", pid=123))
    attempts = []
    restored = []

    def before_begin(conn):
        conn.exec_driver_sql("PRAGMA busy_timeout = 321")

    def fail(conn, cursor, sql, params, *rest):
        if "FROM agent_runs" not in sql or "definition_id =" not in sql or "FROM message_deliveries" not in sql:
            return
        raw = cursor.connection
        attempts.append((conn.get_transaction(), raw.in_transaction, raw.execute("PRAGMA busy_timeout").fetchone()[0]))
        if lose_writer:
            raw.rollback()
        if len(attempts) == 1:
            raise sqlite3.OperationalError("database is locked")
        if persistent:
            raise sqlite3.OperationalError("private failure")

    def before_commit(conn):
        restored.append(conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one())

    event.listen(store.engine, "begin", before_begin)
    event.listen(store.engine, "before_cursor_execute", fail)
    event.listen(store.engine, "commit", before_commit)
    try:
        yield
    finally:
        event.remove(store.engine, "begin", before_begin)
        event.remove(store.engine, "before_cursor_execute", fail)
        event.remove(store.engine, "commit", before_commit)
    assert len(attempts) == (1 if lose_writer else 2)
    assert all(tx is attempts[0][0] and active and timeout <= 20 for tx, active, timeout in attempts)
    assert restored == [321]


@pytest.mark.parametrize("policy", ["existing", "create_per_run"])
@pytest.mark.parametrize("persistent", [False, True])
def test_hfr_161_cron_blocker_read_retries_once(store, policy, persistent, caplog):
    with _fail_cron_read(store, policy, persistent=persistent):
        result = _fire(store, "daily", "first", cron_due_at="2026-11-29T20:01:00+08:00")
    assert bool(result) is not persistent
    if persistent:
        assert caplog.messages == ["Missed cron firing: blocker read failed for definition_id=daily due_at=2026-11-29T12:01:00+00:00"]
        assert "private" not in caplog.text
        assert _fire(store, "daily", "next", cron_due_at="2026-11-29T12:02:00Z")
    else:
        assert not caplog.messages
    with store.engine.connect() as conn:
        assert list(conn.scalars(select(agent_runs.c.id))) == ["next" if persistent else "first"]


def test_cron_blocker_retry_records_one_skip_instead_of_a_second_run(store):
    with _fail_cron_read(store, "existing", occupied=True):
        assert _fire(store, "daily", "blocked", cron_due_at="2026-11-29T20:01:00+08:00") is None
    history = store.get_run("prior")["metadata"]["quota_skipped_ticks"]
    assert history["count"] == 1 and history["last_due_at"] == "2026-11-29T12:01:00+00:00"
    assert store.get_run("blocked") is None


def test_cron_blocker_read_cannot_retry_without_the_writer(store, caplog):
    with _fail_cron_read(store, "existing", lose_writer=True):
        assert _fire(store, "daily", "lost", cron_due_at="2026-11-29T12:01:00Z") is None
    assert len(caplog.messages) == 1 and "definition_id=daily" in caplog.text
    assert store.get_run("lost") is None


def test_cron_blocker_retry_stops_before_an_ambiguous_commit(store, monkeypatch):
    from sqlalchemy.exc import OperationalError

    commit = store.engine.dialect.do_commit

    def lost_ack(dbapi_conn):
        commit(dbapi_conn)
        raise sqlite3.OperationalError("database is locked")

    with _fail_cron_read(store, "existing"):
        monkeypatch.setattr(store.engine.dialect, "do_commit", lost_ack)
        with pytest.raises(OperationalError, match="database is locked"):
            _fire(store, "daily", "only", cron_due_at="2026-11-29T12:01:00Z")
    with store.engine.connect() as conn:
        assert list(conn.scalars(select(agent_runs.c.id))) == ["only"]
        assert "quota_skipped_ticks" not in json.loads(conn.scalar(select(agent_runs.c.metadata_json)))


def test_only_automatic_agent_ticks_take_the_extended_slot(store):
    with store.engine.begin() as conn:
        _enable(conn)
    for key, extra in (("agent", {}), ("command", {"shell_command": "true"})):
        store.upsert_scheduled_task(dict(id=key, schedule_type="cron", cron="* * * * *", created_at=AT, **extra))
        assert _fire(store, key, key)
        with store.engine.begin() as conn:
            conn.execute(agent_runs.update().where(agent_runs.c.id == key).values(status="running", pid=123))
    assert _fire(store, "command", "another-command")
    assert _fire(store, "agent", "another-agent") is None
    assert _fire(store, "agent", "same-tick") is None
    with store.engine.begin() as conn:
        conn.exec_driver_sql("UPDATE run_definitions SET updated_at='2026-11-29T11:55:10Z' WHERE id='agent'")
    assert _fire(store, "agent", "edited") is None
    history = store.get_run("agent")["metadata"]["quota_skipped_ticks"]
    assert history["count"] == 2
    ticks = history["samples"]
    assert len(ticks) == 2 and ticks[0]["generation"] != ticks[1]["generation"]
    with store.engine.begin() as conn:
        conn.execute(state_meta.delete().where(state_meta.c.key == "experimental.quota_auto_continue"))
    assert _fire(store, "agent", "off")


def test_skips_keep_first_and_last_four_and_total_without_inheriting_definition_history(store):
    with store.engine.begin() as conn:
        _enable(conn)
    store.upsert_scheduled_task(dict(id="every", schedule_type="cron", cron="* * * * *", created_at=AT))
    with store.engine.begin() as conn:
        conn.exec_driver_sql("UPDATE run_definitions SET metadata_json=? WHERE id='every'",
                             (json.dumps({"quota_skipped_ticks": {"count": 99}, "other": 1}),))
    assert _fire(store, "every", "first")
    fresh = store.get_run("first")["metadata"]
    assert fresh["other"] == 1 and "quota_skipped_ticks" not in fresh
    start = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)
    due = [(start + timedelta(minutes=i)).isoformat() for i in range(13)]
    for i, at in enumerate([*due, due[-1], due[0], due[6]]):
        assert _fire(store, "every", f"skip{i}", cron_due_at=at) is None
    history = store.get_run("first")["metadata"]["quota_skipped_ticks"]
    assert history["count"] == 13
    assert (history["first_due_at"], history["last_due_at"]) == (due[0], due[-1])
    assert [t["due_at"] for t in history["samples"]] == due[:4] + due[-4:]


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("prior", ["task_escalation", "retired", "missing"])
def test_cron_preserves_original_guard_without_pinning_dead_links(store, enabled, prior):
    store.upsert_scheduled_task(dict(id="daily", schedule_type="cron", cron="* * * * *", created_at=AT))
    assert _fire(store, "daily", "prior")
    with store.engine.begin() as conn:
        _enable(conn)
        if prior == "task_escalation":
            changes = dict(run_type=prior)
        else:
            delivery_id = None
            if prior == "retired":
                session(conn, SID)
                seed_failed_notice(conn, session_id=SID, evidence=_evidence())
                delivery_id = quota.pending(conn, SID)["id"]
                assert deliveries.retire_not_written(conn, SID, delivery_id, reason="quota_continuation_stopped")
            changes = dict(status="running", pid=123, delivery_id=delivery_id)
        conn.execute(agent_runs.update().where(agent_runs.c.id == "prior").values(**changes))
        if not enabled:
            conn.execute(state_meta.delete().where(state_meta.c.key == "experimental.quota_auto_continue"))
    if prior == "missing":
        # Simulate a dangling reference on a separate fixture connection only.
        with closing(sqlite3.connect(store.db_path)) as raw, raw:
            raw.execute("PRAGMA foreign_keys=OFF")
            raw.execute("UPDATE agent_runs SET delivery_id='gone' WHERE id='prior'")
    assert bool(_fire(store, "daily", "next")) == (prior != "task_escalation")
    assert "quota_skipped_ticks" not in store.get_run("prior")["metadata"]


def test_one_shot_does_not_share_the_cron_slot_with_an_older_generation(store):
    store.upsert_scheduled_task(dict(id="once", schedule_type="at", run_at=AT, created_at=AT))
    with store.engine.begin() as conn:
        _enable(conn)
        marker = {k.removeprefix("expected_"): v for k, v in _IDENTITY.items()}
        marker["job_id"] = "older-job"
        conn.exec_driver_sql("""INSERT INTO agent_runs
            (id,definition_id,status,source_kind,metadata_json,run_type,created_at,updated_at)
            VALUES ('prior','once','queued','scheduler',?,'scheduled','now','now')""",
            (json.dumps({TASK_SCHEDULE_CONSUMED_METADATA_KEY: marker}),))
    assert _fire(store, "once", "current", **_IDENTITY)
    assert store.get_scheduled_task("once")["retired_at"]
    assert "quota_skipped_ticks" not in store.get_run("prior")["metadata"]


def test_registered_cron_records_submitted_time_not_callback_wall_clock(tmp_path, monkeypatch):
    """HFR-161: the enqueue fence alone cannot see the scheduler's intended time."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    tasks = ScheduledTaskStore()
    task = tasks.add_task(session_key="", prompt="digest", schedule_type="cron", cron="0 11 * * *",
                          timezone_name="UTC", session_policy="create_per_run")
    requests = TaskExecutionStore()
    service = ScheduledTaskService(SimpleNamespace(platform_settings_managers={}), store=tasks, request_store=requests)
    with requests._sqlite.engine.begin() as conn:
        _enable(conn)
    service.reconcile_jobs()
    job = service.scheduler.get_job(task.id)
    first = requests.enqueue_task_run(task.id, task=task, source_kind="scheduler", suppress_scheduler_successor=True)
    assert requests.claim(first.id) and requests.mark_execution_started(first.id)
    due = datetime(2026, 10, 4, 11, tzinfo=timezone.utc)
    service.scheduler._dispatch_event(JobSubmissionEvent(EVENT_JOB_SUBMITTED, job.id, "default", [due]))
    asyncio.run(job.func(*job.args))
    assert not requests.list_pending()
    tick, = requests._sqlite.get_run(first.id)["metadata"]["quota_skipped_ticks"]["samples"]
    assert tick["due_at"] == due.isoformat()
    assert requests.enqueue_task_run(task.id, task=task, source_kind="manual")
