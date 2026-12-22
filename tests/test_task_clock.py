"""Scheduler coverage belongs to the admitting transaction, not completion or the mirror."""
from contextlib import closing
import sqlite3

import pytest
from alembic import command
from sqlalchemy import event, select

from core.scheduled_tasks_store import ScheduledTaskStore
from storage import migrations, task_clock as clock
from storage.models import agent_runs, task_clock
from tests.test_sqlite_admission_reads import _reads, store  # noqa: F401


BASE = "2026-11-01T04:59:15+00:00"


def at(minute):
    return f"2026-11-01T05:{minute:02d}:00+00:00"


def _clock(store, key="job"):
    with store.engine.connect() as conn:
        return conn.execute(select(task_clock).where(task_clock.c.definition_id == key)).one_or_none()


def _fire(store, minute, key="job"):
    return store.enqueue_definition_run(
        dict(id=f"{key}-{minute}", task_id=key, source_kind="scheduler", run_type="scheduled", status="queued",
             created_at=at(minute)), suppress_scheduler_successor=True, cron_due_at=at(minute),
        cron_fire=next(store.cron_fire_steps(key, at(minute)), None),
    )


@pytest.fixture
def armed(store, monkeypatch):
    monkeypatch.setattr(clock, "utc_now_iso", lambda: BASE)
    store.upsert_scheduled_task(dict(id="job", created_at=BASE, schedule_type="cron", cron="* * * * *"))
    return store


@pytest.mark.no_sqlite_template
def test_empty_additive_clock_survives_predecessor_writes_and_downgrade(tmp_path):
    path = tmp_path / "clock.sqlite"
    previous, revision = "20261222_0137", "20261223_0138"
    migrations.run_migrations(path, revision=previous)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("INSERT INTO run_definitions(id,definition_type,enabled,created_at,updated_at,metadata_json) "
                     "VALUES('old','scheduled',1,'before','before','{}')")
    migrations.run_migrations(path, revision=revision)
    with closing(sqlite3.connect(path)) as conn, conn:
        assert not conn.execute("SELECT * FROM task_clock").fetchall()
        conn.execute("UPDATE run_definitions SET updated_at='after' WHERE id='old'")
    command.downgrade(migrations.alembic_config(path), previous)
    with closing(sqlite3.connect(path)) as conn:
        assert not conn.execute("PRAGMA table_info(task_clock)").fetchall()
        assert conn.execute("SELECT updated_at FROM run_definitions WHERE id='old'").fetchone() == ("after",)


def test_startup_only_seeds_missing_enabled_cron_and_seeks_armed_definitions(armed, monkeypatch):
    store = armed
    old = _clock(store)
    with store.engine.begin() as conn:
        conn.exec_driver_sql("""INSERT INTO run_definitions
            (id,definition_type,schedule_type,cron,timezone,enabled,created_at,updated_at,metadata_json)
            VALUES (?,?,?,'* * * * *','UTC',?,'then','then','{}')""", [
            ("old", "scheduled", "cron", 1), ("paused", "scheduled", "cron", 0),
            ("date", "scheduled", "at", 1), ("watch", "watch", "cron", 1),
        ])
    monkeypatch.setattr(clock, "utc_now_iso", lambda: at(5))
    writes = []

    def capture(conn, cursor, statement, params, *args):
        if "INSERT" in statement:
            writes.append((statement, params))

    event.listen(store.engine, "before_cursor_execute", capture)
    try:
        clock.seed_cron_clocks(store.engine)
    finally:
        event.remove(store.engine, "before_cursor_execute", capture)
    assert _clock(store) == old and _clock(store, "old").through_utc == at(5)
    with store.engine.connect() as conn:
        assert set(conn.scalars(select(task_clock.c.definition_id))) == {"job", "old"}
        (sql, params), = writes
        plan = "\n".join(r[3] for r in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params))
        assert "SEARCH d USING INDEX" in plan and "SEARCH c USING INDEX" in plan, plan


def test_intent_changes_generation_but_completion_and_a_repeated_resume_do_not(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    tasks = ScheduledTaskStore()
    task = tasks.add_task(session_key="", prompt="a", schedule_type="cron", cron="* * * * *", timezone_name="UTC")
    store = tasks.sqlite_backend
    try:
        initial = _clock(store, task.id)
        assert tasks.mark_task_result(task.id, error=None)
        assert store.set_definition_enabled(task.id, True)
        assert _clock(store, task.id) == initial
        tasks.set_enabled(task.id, False)
        assert _clock(store, task.id) is None
        tasks.set_enabled(task.id, True)
        resumed = _clock(store, task.id)
        assert resumed.generation != initial.generation
        tasks.update_task(task.id, name=None, session_key="", prompt="b", schedule_type="cron", post_to=None,
                          deliver_key=None, cron=task.cron, run_at=None, timezone_name="America/New_York")
        edited = _clock(store, task.id)
        assert edited.generation != resumed.generation and edited.timezone == "America/New_York"
        assert store.set_definition_enabled(task.id, False) and store.set_definition_enabled(task.id, True)
        assert _clock(store, task.id).generation != edited.generation
    finally:
        store.close()


@pytest.mark.parametrize("quota", [True, False])
def test_same_generation_folds_only_outage_ticks_not_live_skips(armed, quota):
    if quota:
        from tests.test_quota_waits import _enable

        with armed.engine.begin() as conn:
            _enable(conn)
    assert _fire(armed, 0)
    assert not _fire(armed, 1)
    assert not _fire(armed, 4)
    assert not _fire(armed, 6)
    assert not _fire(armed, 6)
    row = _clock(armed)
    assert row.through_utc == at(6)
    meta = armed.get_run("job-0")["metadata"]
    assert meta["cron_fire"] == dict(generation=row.generation, live_due=at(0), through_utc=at(6),
                                     first_due=at(2), latest_due=at(5), missed_count=3)
    if quota:
        assert meta["quota_skipped_ticks"]["count"] == 3


def test_old_generation_cannot_cover_a_tick_but_a_command_escalation_is_a_skip(armed):
    assert _fire(armed, 0)
    armed.upsert_scheduled_task(dict(id="job", created_at=BASE, schedule_type="cron", cron="* * * * *", prompt="new"))
    assert not _fire(armed, 3)
    assert _clock(armed).through_utc == BASE
    armed.upsert_scheduled_task(dict(id="job", created_at=BASE, schedule_type="cron", cron="* * * * *",
                                     shell_command="true", metadata={"on_failure": "agent"}))
    assert not _fire(armed, 1)
    assert _clock(armed).through_utc == BASE  # The old scheduled Run is NOT an escalation.
    with armed.engine.begin() as conn:
        conn.execute(agent_runs.update().values(run_type="task_escalation"))
    assert not _fire(armed, 3)
    assert _clock(armed).through_utc == at(3)
    assert not armed.get_run("job-3")
    skip = armed.get_run("job-0")["metadata"]["cron_command_skip"]
    assert (skip["first_due"], skip["latest_due"], skip["missed_count"]) == (at(0), at(2), 3)


@pytest.mark.parametrize(("expr", "start", "due", "first", "last", "count"), [
    ("30 1 * * *", BASE, "2026-11-02T06:30:00+00:00", at(30), "2026-11-01T06:30:00+00:00", 2),
    ("30 2 * * *", "2026-03-08T06:00:00+00:00", "2026-03-09T06:30:00+00:00",
     "2026-03-08T07:30:00+00:00", "2026-03-08T07:30:00+00:00", 1),
])
def test_live_fire_records_apscheduler_gap_and_both_overlap_instants(store, monkeypatch, expr, start, due, first, last, count):
    monkeypatch.setattr(clock, "utc_now_iso", lambda: start)
    store.upsert_scheduled_task(dict(id="job", created_at=start, schedule_type="cron", cron=expr,
                                     timezone="America/New_York"))
    row = store.enqueue_definition_run(
        dict(id="live", task_id="job", source_kind="scheduler", run_type="scheduled", status="queued", created_at=due),
        suppress_scheduler_successor=True, cron_due_at=due, cron_fire=next(store.cron_fire_steps("job", due)),
    )
    assert row["metadata"]["cron_fire"] == dict(generation=_clock(store).generation, live_due=due, through_utc=due,
                                                first_due=first, latest_due=last, missed_count=count)


def test_long_gap_yields_without_holding_a_snapshot_and_counts_exactly(armed):
    steps = armed.cron_fire_steps("job", "2026-11-02T05:00:00+00:00")
    assert next(steps) is None
    with armed.engine.begin() as conn:
        conn.exec_driver_sql("UPDATE run_definitions SET last_error=NULL WHERE id='job'")
    assert next(steps) is None
    fire = next(steps)
    assert fire.missed == {"first_due": at(0), "latest_due": "2026-11-02T04:59:00+00:00", "missed_count": 1440}


def test_refused_insert_does_not_advance_coverage(armed):
    from sqlalchemy.exc import IntegrityError

    with armed.engine.begin() as conn:
        conn.exec_driver_sql("CREATE TRIGGER fail BEFORE INSERT ON agent_runs BEGIN SELECT raise(abort,'rejected'); END")
    with pytest.raises(IntegrityError, match="rejected"):
        _fire(armed, 2)
    assert _clock(armed).through_utc == BASE and not armed.get_run("job-2")


def test_cursor_failure_cannot_lose_live_run_or_count_it_again(armed):
    with armed.engine.begin() as conn:
        conn.exec_driver_sql("CREATE TRIGGER fault BEFORE UPDATE ON task_clock BEGIN SELECT raise(abort,'fault'); END")
    assert _fire(armed, 0)
    assert _clock(armed).through_utc == BASE
    with armed.engine.begin() as conn:
        conn.exec_driver_sql("DROP TRIGGER fault")
        conn.execute(agent_runs.update().values(status="succeeded"))
    assert _fire(armed, 2)
    facts = armed.get_run("job-2")["metadata"]["cron_fire"]
    assert facts["first_due"] == facts["latest_due"] == at(1) and facts["missed_count"] == 1
    assert _clock(armed).through_utc == at(2)


@pytest.mark.parametrize("quota", [True, False])
@pytest.mark.parametrize("restart", [True, False])
def test_failed_clock_update_repairs_from_blocker_even_when_skip_has_no_new_run(armed, quota, restart, monkeypatch):
    if quota:
        from tests.test_quota_waits import _enable

        with armed.engine.begin() as conn:
            _enable(conn)
    assert _fire(armed, 0)
    assert not _fire(armed, 1)  # The blocker was created BEFORE the current cursor.
    with armed.engine.begin() as conn:
        conn.exec_driver_sql("CREATE TRIGGER fault BEFORE UPDATE ON task_clock BEGIN SELECT raise(abort,'fault'); END")
    assert not _fire(armed, 2)
    assert _clock(armed).through_utc == at(1)
    assert armed.get_run("job-0")["metadata"]["cron_fire"]["through_utc"] == at(2)
    with armed.engine.begin() as conn:
        conn.exec_driver_sql("DROP TRIGGER fault")
        conn.execute(agent_runs.update().values(status="succeeded"))
    if restart:
        monkeypatch.setattr(clock, "utc_now_iso", lambda: at(3))
        clock.seed_cron_clocks(armed.engine)
        assert _clock(armed).through_utc == at(2)  # No in-process hint is visible to startup.
    assert _fire(armed, 3)
    assert "missed_count" not in armed.get_run("job-3")["metadata"]["cron_fire"]


def test_predecessor_schedule_change_cannot_spend_stale_cursor_before_seed(armed):
    with armed.engine.begin() as conn:
        conn.exec_driver_sql("UPDATE run_definitions SET cron='*/5 * * * *' WHERE id='job'")
    assert _fire(armed, 5)
    assert "cron_fire" not in armed.get_run("job-5")["metadata"]
    assert _clock(armed).through_utc == BASE


def test_legacy_scheduler_run_beneath_manual_tail_repairs_gap_in_indexed_pages(armed, monkeypatch):
    with armed.engine.begin() as conn:
        conn.exec_driver_sql("""INSERT INTO agent_runs
            (id,definition_id,run_type,source_kind,status,created_at,updated_at,metadata_json)
            VALUES (?,'job','scheduled',?,'succeeded',?,'then','{}')""",
            [("old", "scheduler", at(2))] + [(f"manual{i}", "cli", at(3)) for i in range(70)])
    monkeypatch.setattr(clock, "utc_now_iso", lambda: at(5))
    with _reads(armed.engine) as reads:
        clock.seed_cron_clocks(armed.engine)
    assert _clock(armed).through_utc == at(2)
    with _reads(armed.engine) as live:
        assert _fire(armed, 5)
    assert not any("ORDER BY agent_runs.created_at DESC" in sql for sql, _ in live)
    facts = armed.get_run("job-5")["metadata"]["cron_fire"]
    assert (facts["first_due"], facts["latest_due"], facts["missed_count"]) == (at(3), at(4), 2)
    pages = [(sql, args) for sql, args in reads if "ORDER BY agent_runs.created_at DESC" in sql]
    assert len(pages) == 2
    with armed.engine.connect() as conn:
        for sql, params in pages:
            plan = "\n".join(r[3] for r in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params))
            assert "SEARCH agent_runs USING INDEX ix_agent_runs_definition_streak" in plan, plan
            assert "TEMP B-TREE" not in plan
