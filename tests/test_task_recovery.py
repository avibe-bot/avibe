"""Recovery through the real enqueue, claim and settlement paths; no external work."""
import asyncio
import json
import sqlite3
import threading
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select

from core import scheduled_tasks, task_recovery
from core.runtime_work import RuntimeWorkLane, RuntimeWorkSupervisor
from core.scheduled_tasks import ScheduledTaskService, ScheduledTaskStore, TaskExecutionStore
from core.scheduled_tasks_models import TaskExecutionResult, UnresolvableSessionTarget
from storage import background, task_clock
from storage.models import agent_runs, command_failure_incidents, task_clock as clocks
from storage.task_recovery import discover, recovery_load

BASE = datetime(2026, 11, 1, 4, 59, 30, tzinfo=timezone.utc)
FIRST = BASE + timedelta(seconds=30)
LATE = FIRST + timedelta(minutes=8, seconds=31)


@contextmanager
def _reads(engine):
    reads = []

    def record(conn, cursor, statement, params, *args):
        if statement.startswith('SELECT'):
            reads.append((statement, params))

    event.listen(engine, 'before_cursor_execute', record)
    try:
        yield reads
    finally:
        event.remove(engine, 'before_cursor_execute', record)


def _restart(service):
    owner = ScheduledTaskService(controller=service.controller, store=ScheduledTaskStore(), request_store=TaskExecutionStore())
    owner.store.load()
    owner.reconcile_jobs()
    return owner


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    monkeypatch.setattr(task_clock, 'utc_now_iso', lambda: BASE.isoformat())
    monkeypatch.setattr('core.scheduled_tasks_store._utc_now_iso', lambda: BASE.isoformat())
    return _restart(SimpleNamespace(controller=SimpleNamespace(platform_settings_managers={})))


def _add(service, *, policy=None, cron='* * * * *', zone='UTC', session=None):
    task = service.store.add_task(
        session_key='', prompt='task', schedule_type='cron' if cron else 'at', cron=cron,
        run_at=None if cron else FIRST.isoformat(), timezone_name=zone, session_id=session,
        session_policy='existing' if session else 'create_per_run', shell_command='never' if policy else None,
        metadata={'on_failure': policy, 'created_by': {'kind': 'caller_context', 'caller': {
            'session_key': 'avibe::channel::creator', 'session_id': 'creator',
        }}},
    )
    service.reconcile_jobs()
    return task


def _edit(store, task, *, command=False, cron=None):
    store.update_task(task.id, name=None, session_key='', prompt='replacement', schedule_type='cron',
                      session_policy='create_per_run', cron=cron or task.cron, run_at=None, timezone_name=task.timezone,
                      post_to=None, deliver_key=None, shell_command='never' if command else None,
                      update_command_fields=command)


async def _live(service, task, due):
    service._remember_cron_due(SimpleNamespace(job_id=task.id, scheduled_run_times=[due]))
    await service._run_task(task.id, expected_job_id=task.id)


async def _dispatch(service, monkeypatch):
    calls = []

    async def perform(task, **kwargs):
        calls.append((task.prompt, task.has_command))
        return TaskExecutionResult(error=None, session_key='', session_id=None)

    monkeypatch.setattr(service, '_execute_task', perform)
    request, = service.request_store.list_pending()
    claimed = service.request_store.claim(request.id)
    assert claimed
    await service._execute_claimed_request(claimed)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize('live', [False, True])
async def test_first_start_ignores_old_clock_and_preserves_later_debt(service, monkeypatch, live):
    task = _add(service, cron='0,1,2 * * * *')
    activation = FIRST + timedelta(days=3, minutes=1, seconds=30)
    monkeypatch.setattr(task_clock, 'utc_now_iso', lambda: activation.isoformat())
    await service.prepare_cron_clocks()
    await service._recovery.poll(activation + timedelta(seconds=1))
    backend = service.request_store.sqlite_backend
    assert not backend.list_runs()

    # A second start must not move the fence past the new outage.
    later = activation + timedelta(minutes=59)
    monkeypatch.setattr(task_clock, 'utc_now_iso', lambda: later.isoformat())
    owner = _restart(service)
    await owner.prepare_cron_clocks()
    if live:
        await _live(owner, task, later.replace(second=0))
    else:
        await owner._recovery.poll(later + timedelta(seconds=1))
    assert await _dispatch(owner, monkeypatch) == [('task', False)]
    row, = backend.list_runs()
    facts = row['metadata']['cron_fire']
    assert facts['first_due'] == (activation + timedelta(seconds=30)).isoformat()
    assert facts['missed_count'] == (1 if live else 2)


@pytest.mark.asyncio
@pytest.mark.parametrize('age', [1, 240, 299, 300, 301])
@pytest.mark.parametrize('busy', [False, True])
async def test_first_start_preserves_one_shot_grace(service, tmp_path, monkeypatch, age, busy):
    from apscheduler.events import EVENT_JOB_EXECUTED, EVENT_JOB_MISSED
    from apscheduler.executors import base as executor
    from core.bots import BotService
    from tests.test_ui_session_stream import _make_session

    with BotService() as bots:
        partner = bots.ensure_main_bot().session_id
    _, session = _make_session(tmp_path, agent_backend='vibey')
    tasks = [_add(service, cron=None, session=partner), _add(service, cron=None, session=session),
             _add(service, cron=None, policy='agent')]
    activation = FIRST + timedelta(seconds=age)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return activation.astimezone(tz)

    monkeypatch.setattr(executor, 'datetime', Clock)
    monkeypatch.setattr(task_clock, 'utc_now_iso', lambda: activation.isoformat())
    backend = service.request_store.sqlite_backend
    if busy:
        with backend.engine.connect() as writer:
            writer.exec_driver_sql('BEGIN IMMEDIATE')
            await service.prepare_cron_clocks()
            service.reconcile_jobs()
            assert not service._job_ids and service._recovery.seed_pending
    await service.prepare_cron_clocks()
    assert service._recovery.baseline == activation
    await service._recovery.poll(activation)
    assert not backend.list_runs()  # No catch-up for a date before first activation.
    for task in tasks:
        job = service.scheduler.get_job(service._job_ids[task.id])
        service.scheduler.remove_job(job.id)
        event, = await executor.run_coroutine_job(job, 'default', [job.trigger.run_date], 'test.first-start')
        assert event.code == (EVENT_JOB_EXECUTED if age <= 300 else EVENT_JOB_MISSED)
        if event.code == EVENT_JOB_MISSED:
            await service._handle_scheduler_event(event)
        row, = [run for run in backend.list_runs() if run['definition_id'] == task.id]
        current = service.store.refresh_task(task.id)
        assert not current.enabled and row['started_at'] is None
        if age <= 300:
            assert current.retirement_reason == 'schedule_consumed' and row['status'] == 'queued'
            assert not backend.owed_failure_notice(row['id']) and not row['metadata'].get('cron_fire')
        else:
            assert current.retirement_reason == 'schedule_missed' and row['status'] == 'failed'

    owner = _restart(service)
    await owner.prepare_cron_clocks()
    await owner._recovery.poll(LATE)
    assert not owner._job_ids and len(backend.list_runs()) == len(tasks)


@pytest.mark.asyncio
async def test_busy_activation_does_not_replay_or_move_the_baseline(service, monkeypatch):
    _add(service, cron='0,10 * * * *')
    backend = service.request_store.sqlite_backend
    monkeypatch.setattr(task_clock, 'utc_now_iso', lambda: LATE.isoformat())
    with backend.engine.connect() as writer:
        writer.exec_driver_sql('BEGIN IMMEDIATE')
        await service.prepare_cron_clocks()
        await service._recovery.poll(LATE)
        assert not backend.list_runs()
    later = FIRST + timedelta(minutes=20)
    monkeypatch.setattr(task_clock, 'utc_now_iso', lambda: later.isoformat())
    await service.prepare_cron_clocks()
    owner = _restart(service)
    await owner.prepare_cron_clocks()
    await owner._recovery.poll(later)
    assert await _dispatch(owner, monkeypatch) == [('task', False)]
    row, = backend.list_runs()
    facts = row['metadata']['cron_fire']
    assert facts['first_due'] == (FIRST + timedelta(minutes=10)).isoformat()
    assert facts['missed_count'] == 1


@pytest.mark.asyncio
async def test_activation_read_failure_cannot_retire_a_valid_date(service, monkeypatch):
    task = _add(service, cron=None)
    await service.prepare_cron_clocks()
    owner = _restart(service)
    monkeypatch.setattr(task_clock, 'utc_now_iso', lambda: LATE.isoformat())
    with monkeypatch.context() as patch:
        def unreadable(*args):
            raise OSError('read failed')

        patch.setattr(task_clock, 'seed_cron_clocks', unreadable)
        with pytest.raises(OSError):
            await owner.prepare_cron_clocks()
        owner.reconcile_jobs()
        await owner._recovery.poll(LATE)
        assert not owner.request_store.sqlite_backend.list_runs()
        assert task.id not in owner._job_ids
    await owner.prepare_cron_clocks()
    await owner._recovery.poll(LATE)
    assert await _dispatch(owner, monkeypatch) == [('task', False)]


@pytest.mark.asyncio
async def test_another_activation_wins_while_writer_busy(service, monkeypatch):
    task = _add(service, cron=None)
    backend = service.request_store.sqlite_backend
    with backend.engine.connect() as writer:
        writer.exec_driver_sql('BEGIN IMMEDIATE')
        await service.prepare_cron_clocks()
        service.reconcile_jobs()
    monkeypatch.setattr(task_clock, 'utc_now_iso', lambda: LATE.isoformat())
    await _restart(service).prepare_cron_clocks()
    await service.prepare_cron_clocks()
    await service._recovery.poll(LATE)
    assert not backend.list_runs()
    assert task.id not in service._recovery.definitions


@pytest.mark.asyncio
async def test_existing_activation_does_not_cancel_busy_missing_seed_retry(service, monkeypatch):
    task = _add(service)
    await service.prepare_cron_clocks()
    engine = service.request_store.sqlite_backend.engine
    with engine.begin() as conn:
        conn.execute(clocks.delete())
    owner = _restart(service)
    monkeypatch.setattr(task_clock, 'utc_now_iso', lambda: LATE.isoformat())
    with engine.connect() as writer:
        writer.exec_driver_sql('BEGIN IMMEDIATE')
        await owner.prepare_cron_clocks()
    assert owner._recovery.seed_pending
    await owner.prepare_cron_clocks()
    with engine.connect() as conn:
        assert conn.scalar(select(clocks.c.through_utc).where(clocks.c.definition_id == task.id)) == LATE.isoformat()
    assert not owner._recovery.seed_pending


@pytest.mark.asyncio
@pytest.mark.parametrize('restart', [False, True])
async def test_fast_first_clock_cannot_suppress_new_work(service, monkeypatch, restart):
    monkeypatch.setattr(task_clock, 'utc_now_iso', lambda: LATE.isoformat())
    await service.prepare_cron_clocks()
    monkeypatch.setattr(task_clock, 'utc_now_iso', lambda: BASE.isoformat())
    if restart:
        service = _restart(service)
        await service.prepare_cron_clocks()
    await service._recovery.poll(BASE)
    task = _add(service, cron=None)
    await service._run_task(task.id, task.run_at, task.timezone, task.updated_at, service._job_ids[task.id])
    assert await _dispatch(service, monkeypatch) == [('task', False)]
    monkeypatch.setattr(task_clock, 'utc_now_iso', lambda: LATE.isoformat())
    owner = _restart(service)
    await owner.prepare_cron_clocks()
    assert owner._recovery.baseline == BASE


@pytest.mark.asyncio
async def test_older_writer_in_between_does_not_replay_covered_ticks(service, monkeypatch):
    task = _add(service, cron='0-3 * * * *')
    await service.prepare_cron_clocks()
    backend = service.request_store.sqlite_backend
    # A prior binary committed two scheduler Runs without touching task_clock.
    with backend.engine.begin() as conn:
        for minute in (0, 1):
            stamp = (FIRST + timedelta(minutes=minute, seconds=4)).isoformat()
            conn.exec_driver_sql("""INSERT INTO agent_runs
                (id,definition_id,run_type,source_kind,status,created_at,updated_at,metadata_json)
                VALUES (?,?,'scheduled','scheduler','succeeded',?,?,'{}')""",
                (f'old-{minute}', task.id, stamp, stamp))
        assert conn.scalar(select(clocks.c.through_utc)) == BASE.isoformat()
    owner = _restart(service)
    monkeypatch.setattr(task_clock, 'utc_now_iso', lambda: LATE.isoformat())
    await owner.prepare_cron_clocks()
    await owner._recovery.poll(FIRST + timedelta(minutes=1, seconds=40))
    assert not owner.request_store.list_pending()
    await owner._recovery.poll(LATE)
    assert await _dispatch(owner, monkeypatch) == [('task', False)]
    rows = backend.list_runs()
    assert len(rows) == 3
    facts, = [r['metadata']['cron_fire'] for r in rows if not r['id'].startswith('old-')]
    assert facts['first_due'] == (FIRST + timedelta(minutes=2)).isoformat()
    assert facts['missed_count'] == 2


@pytest.mark.asyncio
async def test_recovered_date_does_not_block_replacement_cron(service, monkeypatch):
    task = _add(service, cron=None)
    await service._recovery.poll(LATE)
    assert await _dispatch(service, monkeypatch) == [('task', False)]
    backend = service.request_store.sqlite_backend
    date, = backend.list_runs()
    assert date['metadata']['cron_fire']['first_due'] == FIRST.isoformat()

    monkeypatch.setattr(task_clock, 'utc_now_iso', lambda: LATE.isoformat())
    _edit(service.store, task, cron='10,11 * * * *')
    owner = _restart(service)
    await owner._recovery.poll(FIRST + timedelta(minutes=20))
    assert await _dispatch(owner, monkeypatch) == [('replacement', False)]
    cron, = [row for row in backend.list_runs() if row['id'] != date['id']]
    facts = cron['metadata']['cron_fire']
    assert facts['first_due'] == (FIRST + timedelta(minutes=10)).isoformat()
    assert facts['missed_count'] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('cut', ['lease', 'replaced', 'report'])
async def test_recovery_admission_rechecks_owner_after_wait(service, monkeypatch, cut):
    task = _add(service, session='owner', policy='agent' if cut == 'report' else None, cron='0 * * * *')
    recovery = service._recovery
    if cut == 'report':
        await recovery.poll(LATE)
        report, = service.request_store.list_pending()
    service._requires_service_lease = True
    service._running = True
    checks = []

    async def lease(active):
        assert active()
        checks.append(task.id)
        if cut == 'replaced':
            recovery.definitions.pop(task.id)
            return True
        return False

    monkeypatch.setattr('vibe.runtime.check_service_lease', lease)
    monkeypatch.setattr(service, '_owns_service_instance', lambda held=None: held is not False)
    if cut == 'report':
        assert await recovery.claim_report(report, None) is None
        assert service.request_store.list_pending()[0].id == report.id
    else:
        await recovery.poll(LATE)
        assert not service.request_store.sqlite_backend.list_runs()
    assert checks == [task.id]


@pytest.mark.asyncio
async def test_shutdown_refusal_leaves_cron_due_for_recovery(service, monkeypatch):
    task = _add(service, cron='0 * * * *')
    backend = service.request_store.sqlite_backend
    await service.stop()
    await _live(service, task, FIRST)
    assert not backend.list_runs()
    with backend.engine.connect() as conn:
        assert conn.scalar(select(clocks.c.through_utc)) == BASE.isoformat()

    owner = _restart(service)
    await owner._recovery.poll(LATE)
    assert await _dispatch(owner, monkeypatch) == [('task', False)]
    await _restart(owner)._recovery.poll(LATE + timedelta(seconds=5))
    row, = backend.list_runs()
    assert row['status'] == 'succeeded'
    timing = row['metadata']['cron_fire']
    assert timing['through_utc'] == FIRST.isoformat() and timing['missed_count'] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('age,count', [(299, 0), (300, 0), (301, 5)])
async def test_oldest_decides_at_admission_not_claim(service, monkeypatch, age, count):
    task = _add(service, cron='0-4 * * * *')
    now = FIRST + timedelta(seconds=age)
    await service._recovery.poll(now)
    backend = service.request_store.sqlite_backend
    row, = backend.list_runs()
    assert bool(row['metadata'].get('scheduled_recovery')) == bool(count)
    assert row['metadata']['cron_fire']['after'] == BASE.isoformat()
    assert await _dispatch(service, monkeypatch) == [('task', False)]
    facts = backend.get_run(row['id'])['metadata']['cron_fire']
    assert facts.get('missed_count', 0) == count and bool(facts.get('notice')) == bool(count)
    assert facts['admitted'] == now.isoformat()
    with _reads(backend.engine) as reads:
        await service._recovery.poll(now + timedelta(seconds=1))
    assert not reads and task.id in service._recovery.due


@pytest.mark.asyncio
@pytest.mark.parametrize('date', [False, True])
async def test_restart_contenders_one_owner_even_after_claim(service, date):
    task = _add(service, cron=None if date else '* * * * *')
    a, b = _restart(service), _restart(service)
    owners = [(s, s._recovery.definitions[task.id]) for s in (a, b)]
    plans = [None if date else next(discover(s.request_store.sqlite_backend.engine, t, LATE)) for s, t in owners]
    assert sorted(await asyncio.gather(*(s._admit_recovered(t, p, True)
                                         for (s, t), p in zip(owners, plans)))) == [False, True]
    row, = a.request_store.sqlite_backend.list_runs()
    winner = a.request_store.claim(row['id'])
    assert winner and not b.request_store.claim(row['id'])
    a.request_store.complete(winner, ok=True)
    await _restart(service)._recovery.poll(LATE)
    assert [r['id'] for r in b.request_store.sqlite_backend.list_runs()] == [winner.id]


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['edit', 'pause', 'delete', 'resume'])
async def test_stale_poll_loses_even_when_expression_is_unchanged(service, action, monkeypatch):
    task = _add(service)
    fire = next(discover(service.request_store.sqlite_backend.engine, task, LATE))
    other = _restart(service).store
    monkeypatch.setattr(task_clock, 'utc_now_iso', lambda: LATE.isoformat())
    if action == 'edit':
        _edit(other, task)
    elif action == 'delete':
        assert other.remove_task(task.id)
    else:
        other.set_enabled(task.id, False)
        if action == 'resume':
            other.set_enabled(task.id, True)
    assert not await service._admit_recovered(task, fire, True)
    await _restart(service)._recovery.poll(LATE)
    assert not service.request_store.sqlite_backend.list_runs()


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['edit', 'pause', 'command'])
async def test_queued_cron_survives_edit_or_pause_not_kind_change(service, monkeypatch, action):
    task = _add(service)
    await _live(service, task, FIRST)
    if action == 'pause':
        service.store.set_enabled(task.id, False)
    else:
        _edit(service.store, task, command=action == 'command')
    assert await _dispatch(service, monkeypatch) == {'pause': [('task', False)], 'edit': [('replacement', False)],
                                                   'command': []}[action]


@pytest.mark.asyncio
async def test_callback_refresh_reinstalls_an_edited_cron(service):
    task = _add(service)
    _edit(_restart(service).store, task, cron='*/5 * * * *')
    await _live(service, task, FIRST)
    assert service._recovery.definitions[task.id].cron == '*/5 * * * *'
    assert str(service.scheduler.get_job(task.id).trigger.fields[-2]) == '*/5'


@pytest.mark.asyncio
@pytest.mark.parametrize('policy', [None, 'auto', 'none'])  # A stored none kept silent about a command that never began.
async def test_late_resume_is_not_recovered_or_silently_discarded(service, monkeypatch, policy):
    from apscheduler.events import EVENT_JOB_MISSED

    task = _add(service, policy=policy, cron=None)
    service.store.set_enabled(task.id, False)
    monkeypatch.setattr('core.scheduled_tasks_store._utc_now_iso', lambda: LATE.isoformat())
    service.store.set_enabled(task.id, True)
    service.reconcile_jobs()
    await service._recovery.poll(LATE)
    assert not service.request_store.sqlite_backend.list_runs()
    await service._handle_scheduler_event(SimpleNamespace(job_id=service._job_ids[task.id], code=EVENT_JOB_MISSED,
                                                         scheduled_run_time=FIRST, exception=None))
    row, = service.request_store.sqlite_backend.list_runs()
    assert row['status'] == 'failed' and row['metadata']['owed_failure_notice']['schedule_missed']


@pytest.mark.asyncio
@pytest.mark.parametrize('live', [True, False])
async def test_future_clock_reset_takes_no_fake_debt(service, live):
    task = _add(service)
    backend = service.request_store.sqlite_backend
    future = datetime.now(timezone.utc) + timedelta(days=365)
    with backend.engine.begin() as conn:
        conn.execute(clocks.update().values(through_utc=future.isoformat()))
        prior = conn.scalar(select(clocks.c.generation))
    if live:
        await _live(service, task, FIRST)
        row, = backend.list_runs()
        assert 'after' not in row['metadata']['cron_fire']
    else:
        await service._recovery.poll(future)
        await service._recovery.poll(FIRST)
        assert not backend.list_runs()
    with backend.engine.connect() as conn:
        clock = conn.execute(select(clocks)).one()
        assert clock.generation != prior and clock.through_utc == FIRST.isoformat()


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['read', 'write', 'evidence', 'resolver', 'cap', 'missing'])
async def test_ordinary_firing_survives_optional_fault_once(service, monkeypatch, fault):
    task = _add(service)
    backend = service.request_store.sqlite_backend
    due = LATE.replace(second=0)
    with backend.engine.begin() as conn:
        if fault == 'write':
            conn.exec_driver_sql("CREATE TRIGGER refuse BEFORE UPDATE ON task_clock BEGIN SELECT RAISE(ABORT,'no'); END")
        elif fault == 'missing':
            conn.execute(clocks.delete())

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError('injected')

    with monkeypatch.context() as patch:
        if fault == 'read':
            patch.setattr('storage.task_recovery.clock_row', fail)
        if fault == 'evidence':
            patch.setattr('storage.task_recovery.covered_through', fail)
        if fault == 'resolver':
            patch.setattr('core.task_recovery.resolve', fail)
        if fault == 'cap':
            patch.setattr('storage.task_recovery._LIMIT', 3)
        await _live(service, task, due)
        assert await _dispatch(service, monkeypatch) == [('task', False)]
    await _live(service, task, due.astimezone(timezone(timedelta(hours=8))))
    await _restart(service)._recovery.poll(LATE)
    row, = backend.list_runs()
    assert row['status'] == 'succeeded' and len(row['id']) == 32
    assert bool(row['metadata']['cron_fire'].get('notice')) == (fault == 'write')


@pytest.mark.asyncio
@pytest.mark.parametrize('poll_first', [True, False])
async def test_poll_and_live_cannot_double_after_clock_fault(service, monkeypatch, poll_first):
    task = _add(service)
    engine = service.request_store.sqlite_backend.engine
    now = FIRST + timedelta(seconds=31)
    await service._recovery.poll(now - timedelta(seconds=1))
    assert not service.request_store.list_pending()
    fire = next(discover(engine, task, now))
    if poll_first:
        assert await service._admit_recovered(task, fire, False)
    else:
        with engine.begin() as conn:
            conn.exec_driver_sql("CREATE TRIGGER refuse BEFORE UPDATE ON task_clock BEGIN SELECT RAISE(ABORT,'no'); END")
        await _live(service, task, FIRST)
        with engine.begin() as conn:
            conn.exec_driver_sql('DROP TRIGGER refuse')
    assert await _dispatch(service, monkeypatch) == [('task', False)]
    if poll_first:
        monkeypatch.setattr('storage.task_recovery.clock_row', lambda *_: pytest.fail('duplicate reached clock'))
        await _live(service, task, FIRST)
    else:
        assert not await service._admit_recovered(task, fire, False)
    assert len(service.request_store.sqlite_backend.list_runs()) == 1


@pytest.mark.asyncio
async def test_claim_uses_highest_evidence_even_behind_manual_tail(service, monkeypatch):
    task = _add(service)
    backend = service.request_store.sqlite_backend
    at = lambda minute: (FIRST + timedelta(minutes=minute)).isoformat()
    with backend.engine.begin() as conn:
        generation = conn.scalar(select(clocks.c.generation))
        conn.exec_driver_sql("""INSERT INTO agent_runs
            (id,definition_id,run_type,source_kind,status,created_at,updated_at,metadata_json)
            VALUES (?,?,'scheduled',?,'succeeded',?,?,?)""",
            [('later', task.id, 'scheduler', at(2), at(5),
              json.dumps({'cron_fire': {'generation': generation, 'through_utc': at(5)}})),
             ('older', task.id, 'scheduler', at(1), at(8), '{}')] + [
                (f'manual{i}', task.id, 'cli', at(6), at(6), '{}') for i in range(70)
            ])
    await _live(service, task, FIRST + timedelta(minutes=15))
    pending, = service.request_store.list_pending()
    with _reads(backend.engine) as reads:
        assert await _dispatch(service, monkeypatch) == [('task', False)]
    facts = backend.get_run(pending.id)['metadata']['cron_fire']
    assert facts['first_due'] == at(6) and facts['missed_count'] == 9
    with backend.engine.connect() as conn:
        queries = [(sql, args) for sql, args in reads if sql.startswith('SELECT agent_runs.id, agent_runs.source_kind')]
        assert len(queries) == 4
        for sql, args in queries:
            plan = '\n'.join(row[3] for row in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + sql, args))
            index = 'type_updated_id' if 'ORDER BY' in sql else 'status'
            assert 'SEARCH agent_runs USING INDEX ix_agent_runs_definition_' + index in plan, plan
            assert 'TEMP B-TREE' not in plan


@pytest.mark.asyncio
@pytest.mark.parametrize('policy,expected', [('none', 1), ('agent', 3), ('auto', 1)])
async def test_command_outages_are_incidents_not_executions(service, policy, expected, monkeypatch):
    _add(service, policy=policy, cron='0 * * * *')
    backend = service.request_store.sqlite_backend
    wakes = []
    monkeypatch.setattr(service, '_wake_runtime_work', lambda *lanes: wakes.extend(lanes))
    for i in range(3):
        now = FIRST + timedelta(hours=2 * i + 1, minutes=6)
        await service._recovery.poll(now)
        rows = backend.list_runs()
        failures = [row for row in rows if row['run_type'] == 'scheduled']
        assert len(failures) == i + 1
        for row in failures:
            assert row['started_at'] is None and row['status'] == 'failed'
            assert row['metadata']['cron_fire']['missed_count'] == 2 and row['error']
            assert not row['metadata'].get('owed_failure_notice')
        reports = [row for row in rows if row['run_type'] == 'task_escalation']
        assert len(reports) == (i + 1 if policy == 'agent' else int(i >= 1))
        for report in reports:
            assert report['session_id'] == 'creator'
            assert any(f['id'] == report['parent_run_id'] and f['metadata']['escalation_run_id'] == report['id']
                       for f in failures)
        await _restart(service)._recovery.poll(now)
        assert len(backend.list_runs()) == len(rows)
        with backend.engine.begin() as conn:
            conn.execute(agent_runs.update().where(agent_runs.c.run_type == 'task_escalation').values(status='succeeded'))
    assert len(reports) == expected
    assert wakes == [RuntimeWorkLane.REQUESTS, RuntimeWorkLane.FAILURE_NOTICES] * 3


@pytest.mark.asyncio
async def test_mixed_command_gap_records_only_expired_and_admits_latest_once(service, monkeypatch):
    _add(service, policy='none')
    await service._recovery.poll(LATE)
    backend = service.request_store.sqlite_backend
    queued, = backend.list_runs()
    assert queued['status'] == 'queued'
    assert await _dispatch(service, monkeypatch) == [('task', True)]
    rows = {row['status']: row for row in backend.list_runs()}
    assert set(rows) == {'failed', 'succeeded'}
    facts = rows['failed']['metadata']['cron_fire']
    assert facts['missed_count'] == 4
    assert facts['latest_due'] == (FIRST + timedelta(minutes=3)).isoformat()
    assert rows['succeeded']['metadata']['cron_fire']['live_due'] == LATE.replace(second=0).isoformat()


@pytest.mark.asyncio
@pytest.mark.parametrize('abort', ['cursor', 'report'])
async def test_outage_rolls_back_as_one_unit_then_retries(service, abort):
    _add(service, policy='auto', cron='0 * * * *')
    backend = service.request_store.sqlite_backend
    await service._recovery.poll(LATE)
    first, = backend.list_runs()
    now = LATE + timedelta(hours=1)
    target = ('UPDATE ON task_clock' if abort == 'cursor'
              else "INSERT ON agent_runs WHEN NEW.run_type = 'task_escalation'")
    with backend.engine.begin() as conn:
        conn.exec_driver_sql(f"CREATE TRIGGER refuse BEFORE {target} BEGIN SELECT RAISE(ABORT,'refused'); END")
    await _restart(service)._recovery.poll(now)
    assert backend.list_runs() == [first]
    with backend.engine.begin() as conn:
        assert conn.scalar(select(command_failure_incidents.c.fire_id)) == first['id']
        conn.exec_driver_sql('DROP TRIGGER refuse')
    await _restart(service)._recovery.poll(now)
    assert sorted(r['status'] for r in backend.list_runs()) == ['failed', 'failed', 'queued']


@pytest.mark.asyncio
@pytest.mark.parametrize('policy', [None, 'agent'])
async def test_unstarted_owner_covers_interval_without_folding_or_reporting(service, policy):
    task = _add(service, policy=policy, cron='0 * * * *')
    if policy:
        await service._recovery.poll(LATE)
    else:
        await _live(service, task, FIRST)
    backend = service.request_store.sqlite_backend
    prior = backend.list_runs()
    now = LATE + timedelta(hours=1)
    await _restart(service)._recovery.poll(now)
    assert len(backend.list_runs()) == len(prior)
    assert all(not r['metadata'].get('cron_fire', {}).get('notice') for r in backend.list_runs() if not policy)
    with backend.engine.begin() as conn:
        conn.execute(agent_runs.update().where(agent_runs.c.status == 'queued').values(status='succeeded'))
    await _restart(service)._recovery.poll(now)
    assert len(backend.list_runs()) == len(prior)


@pytest.mark.asyncio
async def test_restart_fence_survives_writer_retry_and_does_not_end_pass(service, monkeypatch):
    old = _add(service, cron='0 * * * *')
    recent = _add(service, cron='8 * * * *')
    service._recovery.sync([old, recent])
    reserve = background.reserve_write_lock
    events = []

    def busy_once(conn):
        events.append('writer')
        if events.count('writer') == 1:
            raise sqlite3.OperationalError('database is locked')
        reserve(conn)

    with monkeypatch.context() as patch:
        patch.setattr(task_recovery, 'scheduled_restart_pending', lambda: True)
        patch.setattr('core.scheduled_restart.scheduled_restart_pending', lambda: events.append('fence') or True)
        patch.setattr(background, 'reserve_write_lock', busy_once)
        await service._recovery.poll(LATE)
    assert events == ['fence', 'writer', 'writer']
    row, = service.request_store.sqlite_backend.list_runs()
    assert row['definition_id'] == recent.id and row['metadata']['held_for_restart']
    await _restart(service)._recovery.poll(LATE)
    assert len(service.request_store.sqlite_backend.list_runs()) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('start,cron,first,last', [
    ('2026-11-01T04:59:30', '30 1 * * *', '2026-11-01T05:30:00', '2026-11-01T06:30:00'),
    ('2026-03-08T05:59:30', '30 2 * * *', '2026-03-08T07:30:00', '2026-03-09T06:30:00'),
])
async def test_same_trigger_across_gap_and_fold(service, monkeypatch, start, cron, first, last):
    monkeypatch.setattr(task_clock, 'utc_now_iso', lambda: start + '+00:00')
    _add(service, cron=cron, zone='America/New_York')
    now = datetime.fromisoformat(last + '+00:00') + timedelta(hours=1)
    await service._recovery.poll(now)
    assert await _dispatch(service, monkeypatch) == [('task', False)]
    row, = service.request_store.sqlite_backend.list_runs()
    facts = row['metadata']['cron_fire']
    assert (facts['first_due'], facts['latest_due'], facts['missed_count']) == (first + '+00:00', last + '+00:00', 2)


@pytest.mark.asyncio
async def test_suspend_resamples_utc_without_monotonic_progress(service, monkeypatch):
    """Eight minutes asleep: next poll (~5 s awake plus the pass) reaches dispatch,
    not just enqueue waiting on a pre-suspend REQUESTS timer."""
    _add(service, cron='0 * * * *', session='pinned')
    wall = BASE
    loop = asyncio.get_running_loop()
    frozen = loop.time()
    clock = SimpleNamespace(monotonic=lambda: frozen)
    supervisor = RuntimeWorkSupervisor(reconcile_interval=3600, monotonic=clock.monotonic)
    service.controller.runtime_work_supervisor = supervisor
    lane = RuntimeWorkLane.REQUESTS
    handler = scheduled_tasks._ScheduledRuntimeWorkHandler(service, lane)
    service._runtime_work_tokens[lane] = supervisor.register(lane, handler)
    scanned, dispatched = asyncio.Event(), asyncio.Event()
    scan = handler.scan
    sleeps, calls = [], []

    def observe_scan(**kwargs):
        page = scan(**kwargs)
        loop.call_soon_threadsafe(scanned.set)
        return page

    async def dispatch(**kwargs):
        calls.append(kwargs['execution_id'])
        dispatched.set()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return wall.astimezone(tz)

    async def wake(delay):
        nonlocal wall
        sleeps.append(delay)
        if len(sleeps) == 1:
            wall += timedelta(minutes=8)
        else:
            await dispatched.wait()
            await asyncio.gather(*list(service._inflight_executions.values()))
            service._running = False

    service._running = True
    monkeypatch.setattr(handler, 'scan', observe_scan)
    monkeypatch.setattr(service, '_execute_request', dispatch)
    monkeypatch.setattr(scheduled_tasks, 'time', clock)
    monkeypatch.setattr(task_recovery, 'datetime', Clock)
    monkeypatch.setattr(task_recovery, 'asyncio', SimpleNamespace(sleep=wake))
    # Only an external guard can cancel a stuck test when loop time stands still.
    guard = threading.Timer(5, loop.call_soon_threadsafe, args=(asyncio.current_task().cancel,))
    guard.start()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(loop, 'time', clock.monotonic)
            await supervisor.activate()
            await scanned.wait()
            await service._recovery.run()
            await service._recovery.poll(wall)
    finally:
        guard.cancel()
        await supervisor.stop()
    assert sleeps == [5, 5]
    row, = service.request_store.sqlite_backend.list_runs()
    assert calls == [row['id']] and row['status'] == 'succeeded'
    assert row['metadata']['cron_fire']['missed_count'] == 1


@pytest.mark.asyncio
async def test_hundred_overdue_crons_rotate_without_replanning_behind_full_slots(service, monkeypatch):
    recovery = service._recovery
    sample = _add(service)
    from dataclasses import replace
    plan = replace(next(discover(service.request_store.sqlite_backend.engine, sample, LATE)),
                   next_due=LATE + timedelta(hours=1))
    tasks = [SimpleNamespace(id=str(i), session_id=f's{i // 2}', session_key='', schedule_type='cron',
                             has_command=False, enabled=True, retired_at=None, updated_at='') for i in range(100)]
    recovery.sync(tasks)
    admitted, occupied, planned = [], [], []

    def due(engine, task, now, baseline):
        planned.append(task.id)
        yield plan

    async def admit(task, fire, paced):
        assert paced
        admitted.append(task.id)
        return True

    monkeypatch.setattr(task_recovery, 'discover', due)
    monkeypatch.setattr(service, '_admit_recovered', admit)
    monkeypatch.setattr(recovery, '_load', lambda *_: (occupied.copy(), {'s0'}, False))
    monkeypatch.setattr(task_recovery, 'monotonic', lambda: recovery.previous.timestamp())
    monkeypatch.setattr(service, '_canonical_session_lock', lambda sid, key: sid)
    await recovery.poll(LATE)
    assert admitted == ['2', '4']
    occupied.extend(['s1', 's2'])
    planned.clear()
    await recovery.poll(LATE + timedelta(seconds=5))
    assert not planned and len(admitted) == 2
    occupied.clear()
    for i in range(2, 64):
        before = len(admitted)
        await recovery.poll(LATE + timedelta(seconds=5 * i + 25))
        batch = admitted[before:]
        if i == 2:
            assert batch == ['5', '6']  # Continue after 4, not back at 3.
        assert len(batch) <= 2 and len({int(k) // 2 for k in batch}) == len(batch)
    assert set(admitted) == {str(i) for i in range(2, 100)}
    await recovery.poll(LATE + timedelta(minutes=10))
    assert len(admitted) == 99
    await recovery.poll(LATE + timedelta(minutes=11))
    assert len(set(admitted)) == 100


@pytest.mark.asyncio
async def test_counting_a_later_outage_leaves_request_capacity_free(service, monkeypatch):
    for i in range(9):
        _add(service, session=f'owner{i}', policy='agent', cron='0 * * * *')
    resolve = service._recovery.resolve
    counting, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def barrier(*args):
        nonlocal calls
        calls += 1
        if calls == 9:
            counting.set()
            await release.wait()
        return await resolve(*args)

    spawned = []
    monkeypatch.setattr(service._recovery, 'resolve', barrier)
    monkeypatch.setattr(service, '_claim_activation', lambda request: (True, None))
    monkeypatch.setattr(service, '_spawn_execution', lambda request, key: spawned.append(request.id))
    attempts = []
    poll = asyncio.create_task(service._recovery.poll(LATE))
    try:
        await asyncio.wait_for(counting.wait(), 3)
        reports = service.request_store.list_pending()
        assert len(reports) == 8
        attempts = [asyncio.create_task(service._process_pending_request(item)) for item in reports]
        await asyncio.sleep(0)
        assert not service._request_capacity_reservations
        assert all(attempt.done() and attempt.result() for attempt in attempts) and not spawned
        assert {row.id for row in service.request_store.list_pending()} == {row.id for row in reports}
        live = service.request_store.enqueue_agent_run(session_id='other', message='normal')
        assert await service._process_pending_request(live)
        assert spawned == [live.id]
    finally:
        release.set()
        await poll
        await asyncio.gather(*attempts)


@pytest.mark.asyncio
async def test_night_off_reports_share_task_pacing_across_eight_sessions(service, monkeypatch):
    backend = service.request_store.sqlite_backend
    for i in range(8):
        _add(service, session=f'owner{i}', policy='agent', cron='0 * * * *')
    _add(service, session='owner0')
    wall = FIRST + timedelta(hours=8, minutes=8, seconds=31)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return wall.astimezone(tz)

    monkeypatch.setattr(task_recovery, 'datetime', Clock)
    monkeypatch.setattr(task_recovery, 'monotonic', lambda: wall.timestamp())
    monkeypatch.setattr('core.task_execution_store._utc_now_iso', lambda: wall.isoformat())
    await service._recovery.poll(wall)
    initial = backend.list_runs()
    assert sum(row['status'] == 'failed' and row['started_at'] is None for row in initial) == 8
    assert sum(row['run_type'] == 'task_escalation' for row in initial) == 8
    spawned = []

    async def race(owner):
        monkeypatch.setattr(owner, '_spawn_execution', lambda request, key: spawned.append(request))
        monkeypatch.setattr(owner, '_claim_activation', lambda request: (True, None))
        pending = [row for row in owner.request_store.list_pending() if row.request_type == 'task_escalation']
        await asyncio.gather(*(owner._process_pending_request(row) for row in pending))
        active = [row for row in backend.list_runs() if row['status'] in ('running', 'queued')
                  and (row['run_type'] == 'scheduled' or row['status'] == 'running')]
        assert len(active) <= 2 and len({row['session_id'] for row in active}) == len(active)

    await race(service)
    first, = spawned
    assert first.session_id != 'owner0'
    with backend.engine.begin() as conn:
        conn.execute(agent_runs.update().where(agent_runs.c.id == first.id).values(status='succeeded'))
    await race(service)
    assert len(spawned) == 1  # A free slot alone does not lift the five-second bound.
    wall += timedelta(seconds=5)
    await race(service)
    assert len(spawned) == 2
    wall += timedelta(seconds=5)
    owner = _restart(service)
    await race(owner)
    assert len(spawned) == 2  # One running report plus one unfinished Agent Task.
    for expected in (4, 6, 8):
        with backend.engine.begin() as conn:
            conn.execute(agent_runs.update().where((agent_runs.c.status == 'running') |
                         (agent_runs.c.run_type == 'scheduled')).values(status='succeeded'))
        wall += timedelta(seconds=5)
        await race(owner)
        assert len(spawned) == expected
    assert len({request.session_id for request in spawned}) == 8


@pytest.mark.asyncio
async def test_restarted_slots_ignore_quota_and_age_out_with_indexed_load(service, monkeypatch):
    _add(service, session='pinned')
    await service._recovery.poll(LATE)
    backend = service.request_store.sqlite_backend
    row, = backend.list_runs()
    created = datetime.fromisoformat(row['created_at'])
    with _reads(backend.engine) as reads:
        assert [owner[0] for owner in recovery_load(backend.engine, created, ['pinned'])[0]] == ['pinned']
    with backend.engine.connect() as conn:
        for table, index in [('agent_runs', 'ix_agent_runs_type_status_created'), ('session_turns', 'uq_session_turns_live_session')]:
            sql, args = next(pair for pair in reads if 'FROM ' + table in pair[0])
            plan = '\n'.join(r[3] for r in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + sql, args))
            assert f'SEARCH {table} USING INDEX {index}' in plan, plan
            assert 'TEMP B-TREE' not in plan
    assert not recovery_load(backend.engine, created + timedelta(minutes=10), ['pinned'])[0]
    monkeypatch.setattr('storage.quota_waits.pending_heads', lambda *a, **kw: {'pinned': {}})
    assert not recovery_load(backend.engine, created, ['pinned'])[0]


@pytest.mark.asyncio
async def test_missing_clock_waits_thirty_seconds_and_missing_date_job_is_safe(service):
    backend = service.request_store.sqlite_backend
    task = _add(service)
    date = _add(service, cron=None)
    service._job_ids.pop(date.id)
    with backend.engine.begin() as conn:
        conn.execute(clocks.delete())
    await service._recovery.poll(LATE)
    with _reads(backend.engine) as reads:
        await service._recovery.poll(LATE + timedelta(seconds=29))
    assert not reads and not backend.list_runs()
    await _live(service, task, FIRST)
    assert len(backend.list_runs()) == 1


@pytest.mark.asyncio
async def test_command_record_is_idempotent_and_expired_cap_never_runs_shell(service, monkeypatch):
    task = _add(service, policy='agent', cron='0 * * * *')
    backend = service.request_store.sqlite_backend
    with monkeypatch.context() as patch:
        patch.setattr('storage.task_recovery._LIMIT', 1)
        await service._recovery.poll(LATE + timedelta(hours=2))
    assert not backend.list_runs()
    await _live(service, task, FIRST + timedelta(hours=5))
    record, attempts = backend.record_cron_miss, []

    def twice(payload, miss):
        attempts.append(miss['id'])
        record(payload, miss)
        record(payload, miss)

    monkeypatch.setattr(backend, 'record_cron_miss', twice)
    assert await _dispatch(service, monkeypatch) == [('task', True)]
    rows = backend.list_runs()
    assert sorted(r['status'] for r in rows) == ['failed', 'queued', 'succeeded']
    assert [r['id'] for r in rows if r['status'] == 'failed'] == attempts


@pytest.mark.asyncio
@pytest.mark.parametrize('live', [True, False])
async def test_repeated_hour_advances_new_clock_without_another_run(service, monkeypatch, live):
    task = _add(service, cron='0 * * * *')
    backend = service.request_store.sqlite_backend
    await _live(service, task, FIRST)
    await _dispatch(service, monkeypatch)
    await service._recovery.poll(FIRST - timedelta(hours=1))
    if live:
        await _live(service, task, FIRST)
    await service._recovery.poll(FIRST + timedelta(seconds=31))
    with backend.engine.connect() as conn:
        assert conn.scalar(select(clocks.c.through_utc)) == FIRST.isoformat()
    assert len(backend.list_runs()) == 1
    await service._recovery.poll(FIRST + timedelta(minutes=2))
    with _reads(backend.engine) as reads:
        await service._recovery.poll(FIRST + timedelta(minutes=3))
    assert not reads
    await _live(service, task, FIRST + timedelta(hours=1))
    assert await _dispatch(service, monkeypatch) == [('task', False)]
    assert not any(row['metadata']['cron_fire'].get('notice') for row in backend.list_runs())


@pytest.mark.asyncio
async def test_first_idle_pass_reads_only_clocks_even_for_impossible_date(service, caplog):
    _add(service, cron='0 0 30 2 *')
    _add(service, cron='0 * * * *')
    engine = service.request_store.sqlite_backend.engine
    with _reads(engine) as reads:
        await service._recovery.poll(BASE)
        await service._recovery.poll(BASE + timedelta(seconds=5))
    assert not caplog.messages
    assert len(reads) == 2 and all('FROM task_clock' in sql for sql, _ in reads)


@pytest.mark.asyncio
async def test_malformed_run_metadata_does_not_block_recovery(service):
    task = _add(service)
    backend = service.request_store.sqlite_backend
    with backend.engine.begin() as conn:
        conn.exec_driver_sql("""INSERT INTO agent_runs
            (id,definition_id,run_type,source_kind,status,created_at,updated_at,metadata_json)
            VALUES (?,?,'scheduled','scheduler',?,?,?,?)""", [
                ('bad-slot', 'other', 'queued', LATE.isoformat(), LATE.isoformat(), '[]'),
                ('bad-owner', task.id, 'succeeded', FIRST.isoformat(), FIRST.isoformat(), '[]'),
                ('bad-facts', task.id, 'succeeded', FIRST.isoformat(), FIRST.isoformat(), '{"cron_fire":[1]}'),
                ('missing', task.id, 'succeeded', FIRST.isoformat(), FIRST.isoformat(), '{"cron_fire":{}}'),
                ('invalid', task.id, 'succeeded', FIRST.isoformat(), FIRST.isoformat(), '{"cron_fire":{"through_utc":"?"}}'),
                ('naive', task.id, 'succeeded', FIRST.isoformat(), FIRST.isoformat(), '{"cron_fire":{"through_utc":"2026-11-01"}}'),
            ])
    await service._recovery.poll(LATE)
    with backend.engine.connect() as conn:
        assert conn.scalar(select(agent_runs.c.id).where(
            agent_runs.c.definition_id == task.id, agent_runs.c.status == 'queued',
        ))


@pytest.mark.asyncio
async def test_result_only_does_not_reinstall_jobs(service, monkeypatch):
    task = _add(service)
    other = _restart(service)
    assert other.store.mark_task_result(task.id, error=None, disable_one_shot=False)
    monkeypatch.setattr(service, 'reconcile_jobs', lambda: pytest.fail('reconciled a result'))
    await _live(service, task, FIRST)
    assert service.request_store.list_pending()


@pytest.mark.asyncio
async def test_skip_during_claim_count_preserves_extended_coverage(service, monkeypatch):
    task = _add(service)
    await _live(service, task, LATE.replace(second=0))
    resolve = service._recovery.resolve
    later = FIRST + timedelta(minutes=9)

    async def skip(*args):
        facts = await resolve(*args)
        await _live(service, task, later)
        return facts

    monkeypatch.setattr(service._recovery, 'resolve', skip)
    assert await _dispatch(service, monkeypatch) == [('task', False)]
    row, = service.request_store.sqlite_backend.list_runs()
    facts = row['metadata']['cron_fire']
    assert facts['missed_count'] == 8 and facts['through_utc'] == later.isoformat()


@pytest.mark.asyncio
@pytest.mark.parametrize('cut', ['queued', 'claimed', 'marked'])
async def test_restart_before_task_delivery_runs_original_due_once(service, monkeypatch, cut):
    """Clock coverage must not hide the original Run at any cut before its first Delivery."""
    task = _add(service, cron='0 * * * *')
    await service.prepare_cron_clocks()
    await _live(service, task, FIRST)
    pending, = service.request_store.list_pending()
    if cut != 'queued':
        claimed = service.request_store.claim(pending.id)
        assert claimed
        if cut == 'marked':
            _, marked = await service._mark_execution_started_for_claimed_request(claimed)
            assert marked
    owner = _restart(service)
    owner.recover_processing_requests()
    await owner.prepare_cron_clocks()
    await owner._recovery.poll(LATE)
    row, = owner.request_store.sqlite_backend.list_runs()
    assert row['id'] == pending.id and row['status'] == 'queued'
    assert owner.request_store.sqlite_backend.owed_failure_notice(pending.id) is None
    assert await _dispatch(owner, monkeypatch) == [('task', False)]
    await owner._recovery.poll(LATE)
    row, = owner.request_store.sqlite_backend.list_runs()
    assert row['id'] == pending.id and row['status'] == 'succeeded'


@pytest.mark.asyncio
@pytest.mark.parametrize('cut', ['command', 'canceled', 'legacy', 'direct'])
async def test_restart_never_requeues_an_interrupted_command_or_uncertain_agent(service, cut):
    """A missing Delivery is normal during command execution and on legacy direct dispatch."""
    task = _add(service, cron='0 * * * *', policy='agent' if cut == 'command' else None)
    await service.prepare_cron_clocks()
    await _live(service, task, FIRST)
    store = service.request_store
    pending, = store.list_pending()
    claimed = store.claim(pending.id)
    if cut == 'legacy':
        assert store.mark_execution_started(claimed.id)  # a previous writer has no admission proof
    else:
        _, marked = await service._mark_execution_started_for_claimed_request(claimed)
        assert marked
        if cut == 'canceled':
            assert store.cancel_run(claimed.id)
        else:
            assert store.record_task_execution_snapshot(claimed, task)
    for _ in range(2):
        owner = _restart(service)
        owner.recover_processing_requests()
        await owner.prepare_cron_clocks()
        await owner._recovery.poll(LATE)
        row, = store.sqlite_backend.list_runs()
        assert row['id'] == pending.id and not owner.request_store.list_pending()
        assert row['status'] == ('canceled' if cut == 'canceled' else 'failed')
        notice = store.sqlite_backend.owed_failure_notice(pending.id)
        if cut == 'canceled':
            assert notice is None
        else:
            assert notice['state'] == 'pending' and row['metadata']['interrupt_reason'] == 'restarted'


@pytest.mark.asyncio
async def test_restart_mid_resolution_requeues_bare_claim(service, monkeypatch):
    task = _add(service)
    await _live(service, task, FIRST + timedelta(minutes=600))
    request, = service.request_store.list_pending()
    claimed = service.request_store.claim(request.id)
    run = service._run_runtime_sync

    async def crash(operation, *args, **kwargs):
        step = await run(operation, *args, **kwargs)
        if operation is next and step is None:
            raise asyncio.CancelledError
        return step

    monkeypatch.setattr(service, '_run_runtime_sync', crash)
    with pytest.raises(asyncio.CancelledError):
        await service._execute_claimed_request(claimed)
    owner = _restart(service)
    owner.request_store.recover_processing()
    assert [r.id for r in owner.request_store.list_pending()] == [request.id]
    assert await _dispatch(owner, monkeypatch) == [('task', False)]
    row, = owner.request_store.sqlite_backend.list_runs()
    assert row['metadata']['cron_fire']['missed_count'] == 600


@pytest.mark.asyncio
async def test_auto_outage_incident_clears_on_settled_success(service):
    task = _add(service, policy='auto', cron='0 * * * *')
    backend = service.request_store.sqlite_backend
    await service._recovery.poll(LATE)
    await _live(service, task, FIRST + timedelta(hours=1))
    pending, = service.request_store.list_pending()
    claimed = service.request_store.claim(pending.id)
    assert service.store.mark_task_result(task.id, error=None, exit_code=0, records_command_outcome=True,
                                          repeat_failure_key='', expected_uncanceled_run_id=claimed.id)
    with backend.engine.connect() as conn:
        assert conn.scalar(select(command_failure_incidents.c.recovery_fire_id)) == claimed.id
    service.request_store.complete(claimed, ok=True, exit_code=0)
    await service._recovery.poll(LATE + timedelta(hours=2))
    assert sorted(r['status'] for r in backend.list_runs()) == ['failed', 'failed', 'succeeded']


@pytest.mark.asyncio
async def test_missing_target_never_redirects_recovery(service, monkeypatch):
    task = _add(service, session='gone')
    await service._recovery.poll(LATE)
    row, = service.request_store.sqlite_backend.list_runs()
    attempts = []

    async def missing(**kwargs):
        attempts.append(kwargs['session_id'])
        raise UnresolvableSessionTarget('missing', session_id='gone', reason='deleted')

    monkeypatch.setattr(service, '_execute_request', missing)
    monkeypatch.setattr(service, '_reserve_runtime_session', lambda **kw: pytest.fail('redirected to new session'))
    claimed = service.request_store.claim(row['id'])
    assert claimed
    await service._execute_claimed_request(claimed)
    settled = service.request_store.sqlite_backend.get_run(row['id'])
    assert settled['status'] == 'failed' and settled['error']
    assert attempts == ['gone'] and service.store.get_task(task.id).session_id == 'gone'
    assert settled['metadata']['failure_code'] == 'unresolvable_target'


@pytest.mark.parametrize('cut', ['reserved', 'vibey', 'codex'])
def test_restart_keeps_one_scheduled_delivery_before_later_catch_up(service, tmp_path, monkeypatch, cut):
    """Only the Delivery can resume D. A later poll must not race it, replace D, or lose D+1..3."""
    from core import internal_server
    from core.message_dispatcher import ConsolidatedMessageDispatcher
    from core.session_turns import SessionTurnManager
    from storage import message_deliveries
    from tests.backend_failure_retry_helpers import previous_process
    from tests.scenario_harness.message_delivery import MessageDeliveryController
    from tests.test_internal_server import _bind_test_native_start
    from tests.test_session_delivery_fsm import _context
    from tests.test_ui_session_stream import _make_session

    backend = 'codex' if cut == 'codex' else 'vibey'
    _, sid = _make_session(tmp_path, agent_backend=backend)
    engine = service.request_store.sqlite_backend.engine
    controller = MessageDeliveryController(platform='avibe')
    controller.scheduled_task_service = service
    service.controller = controller
    controller.emit_agent_message = ConsolidatedMessageDispatcher(controller).emit_agent_message
    controller._session_id_from_context = lambda ctx: ctx.platform_specific['agent_session_id']
    manager = controller.session_turns = SessionTurnManager(controller)
    manager._engine = engine
    internal_server.create_app(controller)

    def context(session_id):
        ctx = _context(session_id)
        ctx.platform_specific['agent_session_target']['agent_backend'] = backend
        return ctx

    manager.bind_context(context)
    started = []

    async def accept(_sid, ctx, _text, **kwargs):
        started.append(ctx)
        _bind_test_native_start(engine, ctx)

    manager._run = accept
    task = _add(service, cron='0,1,2,3 * * * *', session=sid)
    asyncio.run(service.prepare_cron_clocks())
    asyncio.run(_live(service, task, FIRST))
    requests = service.request_store
    pending, = requests.list_pending()
    claimed = requests.claim(pending.id)
    _, marked = asyncio.run(service._mark_execution_started_for_claimed_request(claimed))
    assert marked and requests.record_task_execution_snapshot(claimed, task, delivery_gate=True)
    ctx = context(sid)
    ctx.platform_specific.update(task_execution_id=pending.id, task_trigger_kind='scheduled', task_definition_id=task.id)

    class PowerCut(BaseException):
        pass

    async def cut_after_commit(*args, **kwargs):
        raise PowerCut

    with monkeypatch.context() as local:
        if cut == 'reserved':
            local.setattr(manager, 'deliver', cut_after_commit)
        with pytest.raises(PowerCut) if cut == 'reserved' else nullcontext():
            asyncio.run(controller.session_turn_gate.submit_scheduled(sid, ctx, 'task'))
    delivery_id = requests.get_run(pending.id)['delivery_id']
    assert delivery_id
    with engine.connect() as conn:
        original = message_deliveries.get_delivery(conn, delivery_id)
    if cut == 'reserved':
        assert original['state'] == 'reserved' and not started
    elif cut == 'vibey':
        previous_process('tool')(engine, sid, original['turn_id'])
    manager._active_identity = lambda *_: None
    owner = _restart(service)
    controller.scheduled_task_service = owner
    asyncio.run(manager.recover_durable_delivery_state(sid, service_restart=True))
    owner.recover_processing_requests()
    asyncio.run(owner.prepare_cron_clocks())
    asyncio.run(owner._recovery.poll(LATE))
    assert len(started) == (2 if cut == 'vibey' else 1)
    if cut == 'vibey':
        assert started[-1].platform_specific['vibey_resume'] is True
        assert started[-1].platform_specific['turn_token'] == original['turn_id']
    if cut != 'codex':
        assert not owner.request_store.list_pending()
        assert requests.get_run(pending.id)['status'] == 'running'
        assert requests.sqlite_backend.owed_failure_notice(pending.id) is None
        asyncio.run(controller.emit_agent_message(started[-1], 'result', 'done'))
        asyncio.run(owner._recovery.poll(LATE + timedelta(seconds=31)))
    first = requests.get_run(pending.id)
    assert first['status'] == ('failed' if cut == 'codex' else 'succeeded')
    assert first['delivery_id'] == delivery_id
    assert asyncio.run(_dispatch(owner, monkeypatch)) == [('task', False)]
    asyncio.run(owner._recovery.poll(LATE + timedelta(seconds=62)))
    later, = [row for row in requests.sqlite_backend.list_runs() if row['id'] != pending.id and row['run_type'] == 'scheduled']
    facts = later['metadata']['cron_fire']
    assert later['status'] == 'succeeded' and facts['missed_count'] == 3
    assert datetime.fromisoformat(facts['first_due']) == FIRST + timedelta(minutes=1)
    assert datetime.fromisoformat(facts['latest_due']) == FIRST + timedelta(minutes=3)
