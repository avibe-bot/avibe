"""Folder loss is recoverable infrastructure, not a Watch or Task failure."""
import asyncio
import contextlib
import json
from types import SimpleNamespace

import pytest

from core import folder_monitor as fm
from core.folder_health import folder_silence, report_folder
from vibe.i18n import t


async def until(predicate, timeout=5):
    async def wait():
        while not predicate():
            await asyncio.sleep(.01)
    await asyncio.wait_for(wait(), timeout)


@pytest.fixture
def start(monkeypatch):
    store = {}
    monkeypatch.setattr(fm, 'get_state_meta', store.get)
    monkeypatch.setattr(fm, 'set_state_meta', store.__setitem__)

    @contextlib.asynccontextmanager
    async def monitor(*paths):
        roots = {str(p) for p in paths}
        monkeypatch.setattr(fm, '_in_use', lambda: roots)
        service = fm.FolderMonitor(SimpleNamespace(_t=lambda key, **kwargs: t(key, 'en', **kwargs)))
        try:
            yield service
        finally:
            service.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await service.task
            for path in roots:
                report_folder(path, None)
    return monitor


@pytest.mark.asyncio
async def test_folder_child_deadline_does_not_wait_for_kill_or_duplicate(start, tmp_path, monkeypatch):
    stuck = tmp_path / 'stuck'
    launches = []
    killed = asyncio.Event()

    async def launch(*args, **kwargs):
        launches.append(args[-1])
        if args[-1] == str(stuck):
            return SimpleNamespace(wait=asyncio.Event().wait, kill=killed.set, returncode=None)
        return SimpleNamespace(wait=lambda: asyncio.sleep(0, result=10), returncode=10)

    monkeypatch.setattr(fm.asyncio, 'create_subprocess_exec', launch)
    async with start(stuck, tmp_path) as service:
        await until(lambda: folder_silence(tmp_path))
        assert folder_silence(tmp_path).reason == 'eintr'
        assert not killed.is_set()
        await asyncio.wait_for(killed.wait(), 4)
        await until(lambda: folder_silence(stuck))
        assert folder_silence(stuck).reason == 'hang'
        await service.probe(str(stuck))
        assert launches.count(str(stuck)) == 1


@pytest.mark.asyncio
async def test_folder_missing_neighbour_flicker_restart_and_recovery(start, tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr('core.web_push_notifications.push_folder_alert', lambda text, pending: sent.append(text))
    missing = tmp_path / 'disk'
    other = tmp_path / 'ssd'
    async with start(missing, other, tmp_path) as service:
        await until(lambda: len(service.snapshot) == 2 and str(tmp_path) in service.known)
        assert not await service.blocked(str(tmp_path))
        assert await service.blocked(str(missing))
        assert {row['reason'] for row in service.snapshot} == {'missing'}
        missing.mkdir()
        await service.probe(str(missing))
        await until(lambda: len(service.snapshot) == 1)
        assert not sent
        missing.rmdir()
        await service.probe(str(missing))
        await until(lambda: len(service.snapshot) == 2)
        since = max(r['since'] for r in service.snapshot)
        monkeypatch.setattr(fm, 'time', SimpleNamespace(time=lambda: since + 11))
        service.wake.set()
        await until(lambda: len(service.alerted) == 2)
        assert sent == ["Avibe can't read “ssd +1” right now."]
        await asyncio.sleep(.05)
    async with start(missing, other, tmp_path) as service:
        await until(lambda: len(service.snapshot) == 2)
        assert max(r['since'] for r in service.snapshot) == since
        missing.mkdir()
        other.mkdir()
        await asyncio.gather(service.probe(str(missing)), service.probe(str(other)))
        await until(lambda: not service.alerted and not service.snapshot)
        assert not await service.blocked(str(missing))
        assert len(sent) == 1


@pytest.mark.asyncio
async def test_folder_eintr_mac_projection_and_owner_only_stream(start, tmp_path, monkeypatch):
    from vibe import inbox_bridge, ui_server
    from vibe.authorization import instance_owner_context

    monkeypatch.setattr(fm, 'sys', SimpleNamespace(platform='darwin', executable=fm.sys.executable))
    monkeypatch.setattr(fm, '_CHILD', 'raise SystemExit(10)')
    async with start(tmp_path) as service:
        await until(lambda: service.snapshot)
        assert service.snapshot == [dict(folder=str(tmp_path), since=folder_silence(tmp_path).since,
                                         reason='macos_prompt_possible')]
        monkeypatch.setattr(inbox_bridge, 'silent_folders', service.snapshot)
        assert 'silent_folders' not in ui_server._workbench_event_connected_frame(1)
        frame = ui_server._workbench_event_connected_frame(1, folder_owner=True)
        assert json.loads(frame.split('data: ')[1])['silent_folders'] == service.snapshot
        visible = ui_server._workbench_event_visible_to_context
        assert visible(instance_owner_context(), 'folders.changed', '{}')
        assert not visible(SimpleNamespace(can_change_owner_machine_settings=False), 'folders.changed', '{}')


@pytest.mark.asyncio
@pytest.mark.parametrize('code', [4, 126])
async def test_folder_watch_resumes_same_activation_without_failure(start, tmp_path, monkeypatch, code):
    from core.watches import ManagedWatchService, ManagedWatchStore, WatchRuntimeStateStore, _CycleResult
    from core.task_execution_store import TaskExecutionStore

    cwd = tmp_path / 'project'
    cwd.mkdir()
    store = ManagedWatchStore(tmp_path / 'watches.json')
    ledger = TaskExecutionStore(tmp_path / 'runs')
    watch = store.add_watch(name='wait', session_key='', session_id='ses-linked', command=['waiter'],
                            shell_command=None, prefix=None, message='event', cwd=str(cwd), mode='once',
                            timeout_seconds=5, lifetime_timeout_seconds=0, retry_exit_codes=[75],
                            retry_delay_seconds=.01, post_to=None, deliver_key=None)
    calls = []

    async def cycle(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            cwd.rmdir()
        return _CycleResult(exit_code=code, stdout='', stderr='', timed_out=False)

    async with start(cwd) as monitor:
        service = ManagedWatchService(SimpleNamespace(folder_monitor=monitor), store=store,
                                      request_store=ledger, runtime_store=WatchRuntimeStateStore(tmp_path / 'state'))
        monkeypatch.setattr(service, '_run_cycle', cycle)
        service._running = True
        job = asyncio.create_task(service._run_watch(watch.id))
        try:
            await until(lambda: folder_silence(cwd))
            await asyncio.sleep(1.1)
            assert len(calls) == 1 and not ledger.list_pending()
            assert store.get_watch(watch.id).enabled and store.get_watch(watch.id).last_exit_code is None
            cwd.mkdir()
            await monitor.probe(str(cwd))
            await asyncio.wait_for(job, 4)
            assert len(calls) == 2
            assert not store.get_watch(watch.id).enabled
            assert store.get_watch(watch.id).last_exit_code == code
            assert len(ledger.list_pending()) == 1
        finally:
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)
