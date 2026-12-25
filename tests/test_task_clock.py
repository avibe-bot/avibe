"""Only an admitted cron callback or a compatible blocker owns a tick."""
from contextlib import closing
from datetime import datetime
import sqlite3
from types import SimpleNamespace

import pytest
from alembic import command
from sqlalchemy import event, select
from sqlalchemy.exc import DBAPIError

from core.scheduled_tasks import ScheduledTaskService, ScheduledTaskStore, TaskExecutionStore
from storage import migrations, task_clock as clock
from storage.background import SQLiteBackgroundTaskStore
from storage.models import agent_runs, run_definitions, state_meta, task_clock
from storage.session_reclaim import reclaim_bound_definitions


BASE = "2026-11-01T04:59:15+00:00"


def at(minute):
    return f"2026-11-01T05:{minute:02d}:00+00:00"


def _clock(store, key="job"):
    with store.engine.connect() as conn:
        return conn.execute(select(task_clock).where(task_clock.c.definition_id == key)).one_or_none()


def _fire(store, minute):
    return store.enqueue_definition_run(
        dict(id=f"job-{minute}", task_id="job", source_kind="scheduler", run_type="scheduled", status="queued",
             created_at=at(minute)), suppress_scheduler_successor=True, cron_due_at=at(minute),
    )


@pytest.fixture
def armed(tmp_path, sqlite_db_factory, monkeypatch):
    store = SQLiteBackgroundTaskStore(sqlite_db_factory(tmp_path / "clock.sqlite"), track_changes=False)
    monkeypatch.setattr(clock, "utc_now_iso", lambda: BASE)
    store.upsert_scheduled_task(dict(id="job", created_at=BASE, schedule_type="cron", cron="* * * * *"))
    try:
        yield store
    finally:
        store.close()


@pytest.mark.no_sqlite_template
def test_empty_additive_clock_survives_predecessor_writes_and_downgrade(tmp_path):
    path = tmp_path / "clock.sqlite"
    previous, revision = "20261224_0139", "20261225_0140"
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
        assert "task_clock" not in {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
        assert conn.execute("SELECT updated_at FROM run_definitions WHERE id='old'").fetchone() == ("after",)


@pytest.mark.asyncio
async def test_service_seeds_once_then_stamps_real_callback_without_history_lookup(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    tasks = ScheduledTaskStore()
    task = tasks.add_task(session_key="", prompt="digest", schedule_type="cron", cron="* * * * *", timezone_name="UTC")
    service = ScheduledTaskService(controller=SimpleNamespace(platform_settings_managers={}),
                                   store=tasks, request_store=TaskExecutionStore())
    service.reconcile_jobs()
    backend = tasks.sqlite_backend
    with backend.engine.begin() as conn:
        conn.execute(task_clock.delete())
    monkeypatch.setattr(clock, "utc_now_iso", lambda: BASE)
    statements = []

    def capture(conn, cursor, statement, params, *args):
        statements.append((statement, params))

    event.listen(backend.engine, "before_cursor_execute", capture)
    try:
        await service.prepare_cron_clocks()
        seeded = _clock(backend, task.id)
        assert seeded.through_utc == BASE
        from core import scheduled_tasks

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.fromisoformat(at(0)).astimezone(tz)

        monkeypatch.setattr(scheduled_tasks, 'datetime', Clock)
        service._remember_cron_due(SimpleNamespace(job_id=task.id, scheduled_run_times=[datetime.fromisoformat(at(0))]))
        await service._run_task(task.id, expected_job_id=task.id)
        monkeypatch.setattr(clock, "utc_now_iso", lambda: at(6))
        await service.prepare_cron_clocks()
    finally:
        event.remove(backend.engine, "before_cursor_execute", capture)
    assert _clock(backend, task.id).through_utc == at(0)
    row, = backend.list_runs()
    assert row['metadata']['cron_fire'] == dict(generation=seeded.generation, live_due=at(0), through_utc=at(0),
                                                after=BASE, cron='* * * * *', timezone='UTC', due=at(0),
                                                admitted=row['created_at'])
    assert sum(sql.startswith("INSERT OR REPLACE INTO task_clock") for sql, _ in statements) == 1
    assert not any("ORDER BY agent_runs" in sql for sql, _ in statements)
    with backend.engine.connect() as conn:
        for prefix, expected in (("SELECT 1 FROM run_definitions d", "SEARCH d USING INDEX ix_definitions_armed_kind"),
                                 ("INSERT OR REPLACE INTO task_clock", "SEARCH d USING INDEX ix_definitions_armed_kind"),
                                 ("UPDATE task_clock", "SEARCH task_clock USING INDEX")):
            sql, params = next(pair for pair in statements if pair[0].startswith(prefix))
            plan = "\n".join(r[3] for r in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params))
            assert expected in plan, plan


def test_busy_seed_yields_the_writer_and_the_live_run_keeps_its_due(armed):
    with armed.engine.begin() as conn:
        conn.execute(task_clock.delete())
    attempts = []

    def on_insert(conn, cursor, statement, params, *args):
        if statement.startswith("INSERT OR REPLACE INTO task_clock"):
            attempts.append(cursor.connection.execute("PRAGMA busy_timeout").fetchone()[0])
            # Do not let a regression actually hold up the test for 15 seconds.
            cursor.connection.execute("PRAGMA busy_timeout=0")

    with armed.engine.connect() as reader, armed.engine.connect() as writer:
        before = reader.exec_driver_sql("PRAGMA busy_timeout").scalar_one()
        reader.close()
        writer.exec_driver_sql("BEGIN IMMEDIATE")
        event.listen(armed.engine, "before_cursor_execute", on_insert)
        try:
            clock.seed_cron_clocks(armed.engine)
        finally:
            event.remove(armed.engine, "before_cursor_execute", on_insert)
        assert attempts == [0]
        with armed.engine.connect() as check:
            assert check.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == before
    assert _clock(armed) is None and _fire(armed, 1)
    assert armed.get_run("job-1")["metadata"]["cron_fire"] == dict(live_due=at(1), through_utc=at(1))
    clock.seed_cron_clocks(armed.engine)
    assert _clock(armed).through_utc == BASE


def test_result_does_not_rearm_but_resume_and_schedule_edit_do(tmp_path, monkeypatch):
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
        for kind in ("at", "cron"):
            tasks.update_task(task.id, name=None, session_key="", prompt="b", schedule_type=kind, post_to=None,
                              deliver_key=None, cron=task.cron if kind == "cron" else None,
                              run_at=at(5) if kind == "at" else None, timezone_name="America/New_York")
            if kind == "at":
                assert _clock(store, task.id) is None
        edited = _clock(store, task.id)
        assert edited.generation != resumed.generation and edited.timezone == "America/New_York"
        assert store.set_definition_enabled(task.id, False) and store.set_definition_enabled(task.id, True)
        assert _clock(store, task.id).generation != edited.generation
    finally:
        store.close()


@pytest.mark.parametrize("first,second", [(0, 2), (2, 0)])
def test_out_of_order_callbacks_and_backward_clock_never_rewind(armed, first, second):
    assert _fire(armed, first)
    with armed.engine.begin() as conn:
        conn.execute(agent_runs.update().values(status="succeeded"))
    assert _fire(armed, second)
    assert _clock(armed).through_utc == at(2)
    assert armed.get_run("job-2")["metadata"]["cron_fire"]["live_due"] == at(2)


def test_edit_after_callback_does_not_spend_new_generation(armed, monkeypatch):
    before = _clock(armed)
    monkeypatch.setattr(clock, "utc_now_iso", lambda: "2026-11-01T01:01:00-04:00")
    armed.upsert_scheduled_task(dict(id="job", created_at=BASE, schedule_type="cron", cron="* * * * *", prompt="new"))
    edited = _clock(armed)
    assert edited.generation != before.generation
    assert _fire(armed, 0)
    assert _clock(armed) == edited
    assert 'after' not in armed.get_run('job-0')['metadata']['cron_fire']


def _fault(store, operation="UPDATE", action="ABORT"):
    with store.engine.begin() as conn:
        conn.exec_driver_sql(f"CREATE TRIGGER fault BEFORE {operation} ON task_clock BEGIN SELECT raise({action},'fault'); END")


@pytest.mark.parametrize("fault", [True, False])
def test_same_generation_skip_extends_only_the_blocker(armed, fault):
    # Exercise the quota sample and clock extension in the same metadata write.
    with armed.engine.begin() as conn:
        conn.execute(state_meta.insert().values(
            key="experimental.quota_auto_continue", value_json='{"enabled":true}', updated_at=BASE,
        ))
    assert _fire(armed, 0)
    if fault:
        _fault(armed)
    assert not _fire(armed, 2)
    row = _clock(armed)
    assert row.through_utc == at(0 if fault else 2)
    metadata = armed.get_run("job-0")["metadata"]
    assert metadata['cron_fire'] == dict(generation=row.generation, live_due=at(0), through_utc=at(2),
                                         after=BASE, admitted=at(0), due=at(0), cron='* * * * *', timezone='UTC')
    assert metadata["quota_skipped_ticks"]["count"] == 1


def test_old_generation_cannot_cover_a_tick_but_a_command_escalation_is_a_skip(armed):
    assert _fire(armed, 0)
    armed.upsert_scheduled_task(dict(id="job", created_at=BASE, schedule_type="cron", cron="* * * * *", prompt="new"))
    assert not _fire(armed, 3)
    assert _clock(armed).through_utc == BASE
    armed.upsert_scheduled_task(dict(id="job", created_at=BASE, schedule_type="cron", cron="* * * * *",
                                     shell_command="true", metadata={"on_failure": "agent"}))
    assert not _fire(armed, 1)
    assert _clock(armed).through_utc == BASE
    with armed.engine.begin() as conn:
        conn.execute(agent_runs.update().values(run_type="task_escalation"))
    assert not _fire(armed, 3)
    row = _clock(armed)
    assert row.through_utc == at(3)
    assert armed.get_run("job-0")["metadata"]["cron_command_skip"] == dict(generation=row.generation, through_utc=at(3))


def test_refused_insert_does_not_advance_coverage(armed):
    with armed.engine.begin() as conn:
        conn.exec_driver_sql("CREATE TRIGGER fail BEFORE INSERT ON agent_runs BEGIN SELECT raise(abort,'rejected'); END")
    with pytest.raises(DBAPIError, match="rejected"):
        _fire(armed, 2)
    assert _clock(armed).through_utc == BASE and not armed.get_run("job-2")


def test_failed_clock_write_keeps_the_observed_debt_on_the_live_run(armed):
    _fault(armed)
    assert _fire(armed, 2)
    assert _clock(armed).through_utc == BASE
    facts = armed.get_run('job-2')['metadata']['cron_fire']
    assert facts['through_utc'] == facts['live_due'] == at(2) and facts['after'] == BASE


@pytest.mark.parametrize("operation", ["UPDATE", "DELETE"])
def test_outer_rollback_cannot_report_success(armed, operation):
    _fault(armed, operation, "ROLLBACK")
    with pytest.raises(DBAPIError):
        if operation == "UPDATE":
            _fire(armed, 1)
        else:
            armed.set_definition_enabled("job", False)
    with armed.engine.connect() as conn:
        assert conn.scalar(select(run_definitions.c.enabled).where(run_definitions.c.id == "job"))
    assert not armed.get_run("job-1") and _clock(armed).through_utc == BASE


@pytest.mark.parametrize("action", ["pause", "delete", "reclaim"])
@pytest.mark.parametrize("fault", [True, False])
def test_teardown_is_not_vetoed_by_optional_clock_cleanup(armed, action, fault):
    if fault:
        _fault(armed, "DELETE")
    if action == "reclaim":
        with armed.engine.begin() as conn:
            conn.execute(run_definitions.update().where(run_definitions.c.id == "job").values(
                session_id="target", session_policy="existing"))
            assert reclaim_bound_definitions(conn, "target", mode="pause")["paused"] == 1
    elif action == "pause":
        assert armed.set_definition_enabled("job", False)
    else:
        assert armed.remove_task("job")
    with armed.engine.connect() as conn:
        row = conn.execute(select(run_definitions).where(run_definitions.c.id == "job")).one()
        assert row.deleted_at if action == "delete" else not row.enabled
    assert (_clock(armed) is not None) == fault
