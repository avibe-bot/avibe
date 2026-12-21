"""Quota wait facts, the automatic Task admission bound and idle observation."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest
from apscheduler.events import EVENT_JOB_SUBMITTED, JobSubmissionEvent
from sqlalchemy import select

from core.scheduled_tasks import ScheduledTaskService, ScheduledTaskStore, TaskExecutionStore
from core.services.who import Roster
from storage import harness_delivery, message_deliveries as deliveries, quota_continuations as quota, quota_waits
from storage.background import SQLiteBackgroundTaskStore
from storage.models import agent_runs, state_meta
from storage.workbench_sessions_service import get_session
from tests.backend_failure_retry_helpers import seed_failed_notice
from tests.test_inbox_questions import OWNER
from tests.test_live_board import _bot, _turn
from tests.test_quota_continuation import SID, _cut, _evidence
from tests.test_session_delivery_fsm import (  # noqa: F401
    _activate, _fsm_schema_template, _insert_queued_delivery_with_run, managers,
)
from tests.test_sqlite_admission_reads import _fire, _reads, store  # noqa: F401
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
    _turn(db, bot, outcome=None, at=now)
    assert Roster(db, None, now).live_state(bot)[0] == "running"
    assert "waiting_for_quota" not in get_session(db, bot, authorization_context=OWNER)
    db.execute(state_meta.delete().where(state_meta.c.key == "experimental.quota_auto_continue"))
    assert "waiting_for_quota" not in get_session(db, sid, authorization_context=OWNER)
    assert Roster(db, None, now).live_state(sid)[0] == "running"
    _enable(db)
    owner = quota.pending(db, sid)
    assert deliveries.retire_not_written(db, sid, owner["id"], reason="quota_continuation_stopped")
    assert "waiting_for_quota" not in get_session(db, sid, authorization_context=OWNER)
    assert Roster(db, None, now).live_state(sid)[0] == "running"


def test_wait_resets_idle_until_stop(managers):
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
        ticks = json.loads(raw)["quota_skipped_ticks"]
        assert [tick["due_at"] for tick in ticks] == ["2026-11-29T12:01:00+00:00", "2026-11-29T12:02:00+00:00"]
        assert all(tick["cron"] == "* * * * *" and tick["generation"] for tick in ticks)
        conn.execute(agent_runs.update().where(agent_runs.c.id == "first").values(delivery_id=inputs[0]["id"]))
    assert _fire(restarted, "daily", "follower")
    assert _fire(restarted, "daily", "extra") is None
    restarted.engine.dispose()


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
    ticks = store.get_run("agent")["metadata"]["quota_skipped_ticks"]
    assert len(ticks) == 2 and ticks[0]["generation"] != ticks[1]["generation"]
    with store.engine.begin() as conn:
        conn.execute(state_meta.delete().where(state_meta.c.key == "experimental.quota_auto_continue"))
    assert _fire(store, "agent", "off")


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
    tick, = requests._sqlite.get_run(first.id)["metadata"]["quota_skipped_ticks"]
    assert tick["due_at"] == due.isoformat()
    assert requests.enqueue_task_run(task.id, task=task, source_kind="manual")
