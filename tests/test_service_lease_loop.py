"""A slow ownership probe delays its own admission, not the controller."""
import asyncio
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from config import paths
from core.runtime_work import RuntimeWorkLane, RuntimeWorkSupervisor
from core.scheduled_tasks import ScheduledTaskService, ScheduledTaskStore
from core.task_execution_store import TaskExecutionStore
from core.watches import ManagedWatchService, ManagedWatchStore, WatchRuntimeStateStore, _CycleResult
from vibe import runtime


@pytest.fixture
def service_lock(tmp_path, monkeypatch):
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'service'))
    runtime.acquire_service_instance_lock()
    try:
        yield runtime.get_service_lock_path()
    finally:
        runtime.release_service_instance_lock(verify_owner=True)


def _watches(tmp_path, started):
    store = ManagedWatchStore(tmp_path / 'watches.json')
    watches = [store.add_watch(
        name=name, session_key='slack::channel::C123', command=['never-launched'], shell_command=None,
        prefix=None, cwd=None, mode='once', timeout_seconds=0, lifetime_timeout_seconds=0,
        retry_exit_codes=[75], retry_delay_seconds=1, post_to=None, deliver_key=None,
    ) for name in ('slow', 'other')]
    service = ManagedWatchService(SimpleNamespace(), store, TaskExecutionStore(tmp_path / 'requests'),
                                  WatchRuntimeStateStore(tmp_path / 'runtime.json'))

    async def cycle(watch, **kwargs):
        started.append(watch.name)
        return _CycleResult(0, 'done', '', False)

    service._run_cycle = cycle
    service._running = True
    return service, watches


@pytest.mark.asyncio
async def test_slow_watch_probe_leaves_loop_and_other_owners_free(service_lock, tmp_path, monkeypatch):
    started = []
    service, (slow, other) = _watches(tmp_path, started)
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()
    stat = os.stat
    first_probe = threading.Lock()
    on_loop = []
    owner = threading.get_ident()

    def parked(path, *args, **kwargs):
        if isinstance(path, (str, Path)) and Path(path) == service_lock:
            if threading.get_ident() == owner:
                on_loop.append(path)
            if threading.current_thread().name != 'service-lock' and first_probe.acquire(blocking=False):
                loop.call_soon_threadsafe(entered.set)
                release.wait(3)  # Bound the failure on a blocking implementation.
        return stat(path, *args, **kwargs)

    supervisor = RuntimeWorkSupervisor(reconcile_interval=3600)
    supervisor.register(RuntimeWorkLane.SESSION_DELIVERIES, SimpleNamespace(scan=lambda **kw: ([], False)))

    async def partner():
        started.append('partner')

    monkeypatch.setattr(os, 'stat', parked)
    first = asyncio.create_task(service._run_watch(slow.id))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert not on_loop, 'service lock stat ran on controller loop'
        await supervisor.activate()
        await asyncio.wait_for(asyncio.gather(
            service._run_watch(other.id),
            supervisor.run_in_partition(RuntimeWorkLane.SESSION_DELIVERIES, 'partner', partner),
        ), 2)
        assert sorted(started) == ['other', 'partner']
    finally:
        release.set()
        await first
        await supervisor.stop()
    assert not on_loop
    assert started[-1] == 'slow'


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['once', 'forever'])
@pytest.mark.parametrize('change', ['none', 'pause', 'rearm', 'external-rearm'])
async def test_completed_waiter_still_reports_once_across_pause(tmp_path, mode, change):
    """A waiter can advance its external cursor before the service sees its result."""
    from storage.importer import ensure_sqlite_state

    ensure_sqlite_state()
    store, runs = ManagedWatchStore(), TaskExecutionStore()
    watch = store.add_watch(
        name='cursor', session_key='slack::channel::C1', command=['unused'], shell_command=None,
        prefix=None, cwd=None, mode=mode, timeout_seconds=0, lifetime_timeout_seconds=0,
        retry_exit_codes=[75], retry_delay_seconds=1, post_to=None, deliver_key=None,
    )
    service = ManagedWatchService(SimpleNamespace(), store, runs, WatchRuntimeStateStore(tmp_path / 'rt.json'))
    writer = ManagedWatchStore() if change == 'external-rearm' else store

    async def finish(current, **kwargs):
        if change != 'none':
            writer.set_enabled(current.id, False)
        if change.endswith('rearm'):
            writer.set_enabled(current.id, True)
        service._running = False  # End the fixture after this result, before any next cycle.
        return _CycleResult(0, 'cursor advanced', '', False)

    service._run_cycle = finish
    service._running = True
    await service._run_watch(watch.id)
    [report] = runs.list_pending()
    assert 'cursor advanced' in report.prompt
    store.maybe_reload()
    assert store.get_watch(watch.id).enabled == (mode == 'forever' and change != 'pause')


@pytest.mark.asyncio
@pytest.mark.parametrize('during_recovery', [False, True])
async def test_stop_abandons_only_the_lease_read(service_lock, tmp_path, monkeypatch, during_recovery):
    service, _ = _watches(tmp_path, [])
    service._running = False
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()
    recover = service._inspect_stale_workers
    recovered = []

    def block():
        loop.call_soon_threadsafe(entered.set)
        release.wait(5)

    def inspect():
        recovered.append(True)
        if during_recovery:
            block()
        return recover()

    original = runtime.current_process_owns_service_instance

    def ownership(*, cached=False):
        if not cached and not during_recovery and not release.is_set():
            block()
        return original(cached=cached)

    monkeypatch.setattr(runtime, 'current_process_owns_service_instance', ownership)
    monkeypatch.setattr(service, '_inspect_stale_workers', inspect)
    service.start()
    await asyncio.wait_for(entered.wait(), 2)
    stop = asyncio.create_task(service.stop())
    try:
        if during_recovery:
            await asyncio.sleep(0.25)
            assert not stop.done()
        else:
            await asyncio.wait_for(asyncio.shield(stop), 1)
    finally:
        release.set()
        await stop
    assert recovered == ([True] if during_recovery else [])


@pytest.mark.skipif(os.name == 'nt', reason='Windows disallows replacing an open lock file')
@pytest.mark.asyncio
async def test_replaced_lock_fences_cron_and_waiter_before_next_poll(service_lock, tmp_path):
    starts = []
    service, (first, other) = _watches(tmp_path, starts)
    store = ScheduledTaskStore(tmp_path / 'tasks.json')
    task = store.add_task(session_key='', prompt='', schedule_type='cron', cron='0 11 * * *',
                          timezone_name='UTC', command=['never-launched'])
    runs = TaskExecutionStore(tmp_path / 'cron-runs')
    scheduler = ScheduledTaskService(SimpleNamespace(platform_settings_managers={}), store=store, request_store=runs)
    scheduler._running = True
    scheduler._job_ids[task.id] = task.id
    await scheduler._run_task(task.id, expected_job_id=task.id)
    assert len(runs.list_pending()) == 1
    assert runs.claim(runs.list_pending()[0].id)
    await service._run_watch(first.id)
    assert starts == ['slow']
    service_lock.unlink()
    service_lock.touch()
    await scheduler._run_task(task.id, expected_job_id=task.id)
    await service._run_watch(other.id)
    assert not scheduler._running and not service._running
    assert not runs.list_pending()
    assert starts == ['slow']
    async def observed_loss():
        while runtime.current_process_owns_service_instance(cached=True):
            await asyncio.sleep(0.02)

    await asyncio.wait_for(observed_loss(), 2)


def test_current_home_record_uses_the_locked_target_not_the_selected_link(tmp_path, monkeypatch):
    from config import home_record

    target = tmp_path.resolve() / 'physical'
    target.mkdir()
    link = tmp_path / 'selected'
    link.symlink_to(target, target_is_directory=True)
    monkeypatch.setenv('AVIBE_HOME', str(link))
    home_record.note_service_home()
    expected = home_record.current_home_record()
    assert expected['current'] == {'selected': str(link), 'physical': str(target)}
    runtime.acquire_service_instance_lock()
    try:
        resolve = Path.resolve

        def check(path, *args, **kwargs):
            assert path != link, 'controller rediscovered AVIBE_HOME through its selected spelling'
            return resolve(path, *args, **kwargs)

        with monkeypatch.context() as pinned:
            pinned.setattr(Path, 'resolve', check)
            assert home_record.current_home_record() == expected
            assert home_record.current_home_record(tmp_path) is None
            pinned.setenv('AVIBE_HOME', str(tmp_path))
            assert home_record.current_home_record() is None
    finally:
        runtime.release_service_instance_lock(verify_owner=True)
    assert home_record.current_home_record() == expected


def test_service_paths_are_pinned_only_for_the_owning_home(service_lock, tmp_path, monkeypatch):
    root = service_lock.parent.parent
    with monkeypatch.context() as pinned:
        def unexpected(*args, **kwargs):
            raise AssertionError('rediscovered the service home')

        pinned.setattr(paths, '_expand_path', unexpected)
        assert paths.get_runtime_dir() == root / 'runtime'
        assert paths.get_state_dir() == root / 'state'
        assert runtime.current_process_owns_service_instance(cached=True)
        pinned.setattr(runtime, '_SERVICE_INSTANCE_LOCK_OWNER_PID', os.getpid() + 1)
        assert not runtime.current_process_owns_service_instance(cached=True)
    with monkeypatch.context() as changed:
        changed.setenv('AVIBE_HOME', str(tmp_path / 'other'))
        assert paths.get_state_dir() == tmp_path.resolve() / 'other' / 'state'
    runtime.release_service_instance_lock()
    assert not runtime.current_process_owns_service_instance(cached=True)
    monkeypatch.setattr(paths, '_expand_path', lambda _: tmp_path / 'relocated')
    assert paths.get_state_dir() == tmp_path / 'relocated' / 'state'
