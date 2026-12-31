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
    async def monitor(*paths, detached=()):
        roots = {str(p) for p in paths}
        monkeypatch.setattr(fm, '_in_use', lambda: roots)
        service = fm.FolderMonitor(SimpleNamespace(_get_lang=lambda: 'en', _t=lambda key, **kwargs: t(key, 'en', **kwargs)))
        # A mounted image was seen on another device before the test removed it.
        service.devices.update({str(path): '-1' for path in detached})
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
        launches.append(args[-2])
        if args[-2] == str(stuck):
            return SimpleNamespace(communicate=asyncio.Event().wait, kill=killed.set, returncode=None)
        return SimpleNamespace(communicate=lambda: asyncio.sleep(0, result=(b'', None)), returncode=10)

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
async def test_folder_missing_drive_neighbour_flicker_restart_and_recovery(start, tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr('core.web_push_notifications.push_folder_alert', lambda text, pending: pending() and not sent.append(text))
    missing = tmp_path / 'disk'
    other = tmp_path / 'ssd'
    async with start(missing, other, tmp_path, detached=(missing, other)) as service:
        await until(lambda: len(service.snapshot) == 2 and str(tmp_path) in service.known)
        assert not await service.blocked(str(tmp_path))
        assert await service.blocked(str(missing))
        assert {row['reason'] for row in service.snapshot} == {'missing'}
        missing.mkdir()
        await service.probe(str(missing))
        await until(lambda: len(service.snapshot) == 1)
        assert not sent
        service.devices[str(missing)] = '-1'
        missing.rmdir()
        await service.probe(str(missing))
        await until(lambda: len(service.snapshot) == 2)
        since = max(r['since'] for r in service.snapshot)
        monkeypatch.setattr(fm, 'time', SimpleNamespace(time=lambda: since + 11))
        service.wake.set()
        await until(lambda: len(service.alerted) == 2)
        assert sent == ["Avibe can't read “ssd +1” right now."]
        await asyncio.sleep(.05)
    async with start(missing, other, tmp_path, detached=(missing, other)) as service:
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
            monitor.devices[str(cwd)] = '-1'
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


@pytest.mark.asyncio
@pytest.mark.parametrize('silent_look', [1, 2])
async def test_watch_waits_while_its_folder_does_not_answer(tmp_path, monkeypatch, silent_look):
    """The first look before the start, or the second one after a start that failed: neither ends the Watch."""
    from core import watches
    from core.folder_health import FolderTimeout
    from core.task_execution_store import TaskExecutionStore

    store = watches.ManagedWatchStore(tmp_path / 'watches.json')
    watch = store.add_watch(name='wait', session_key='', session_id='ses-linked', command=['waiter'],
                            shell_command=None, prefix=None, message='event', cwd=str(tmp_path), mode='once',
                            timeout_seconds=5, lifetime_timeout_seconds=0, retry_exit_codes=[75],
                            retry_delay_seconds=.01, post_to=None, deliver_key=None)
    looks, starts = [], []

    async def look(root, operation):
        looks.append(1)
        if len(looks) == silent_look:
            raise FolderTimeout(str(root), started=False)
        return operation()

    async def cycle(*args, **kwargs):
        starts.append(1)
        if len(starts) == 1 and silent_look == 2:
            raise RuntimeError('did not start')
        return watches._CycleResult(exit_code=0, stdout='event', stderr='', timed_out=False)

    monkeypatch.setattr(watches, 'read_folder', look)
    monkeypatch.setattr(watches, 'FOLDER_SILENT_RETRY_SECONDS', .01, raising=False)
    ledger = TaskExecutionStore(tmp_path / 'runs')
    service = watches.ManagedWatchService(SimpleNamespace(), store=store, request_store=ledger,
                                          runtime_store=watches.WatchRuntimeStateStore(tmp_path / 'state'))
    monkeypatch.setattr(service, '_run_cycle', cycle)
    service._running = True
    await asyncio.wait_for(service._run_watch(watch.id), 5)
    assert len(starts) == silent_look
    assert store.get_watch(watch.id).last_exit_code == 0 and not store.get_watch(watch.id).last_error
    assert len(ledger.list_pending()) == 1


@pytest.mark.asyncio
async def test_task_defers_without_alert_while_a_write_flushes(start, tmp_path):
    """Do not occupy a shared start lane for the duration of a healthy flush."""
    import threading
    from core.folder_health import allow_processing_time, read_folder

    path = str(tmp_path)
    entered, release = threading.Event(), threading.Event()

    def flush():
        allow_processing_time(30, flushing=True)
        entered.set()
        release.wait(8)

    async with start(path) as service:
        # Its first round forgets folders nobody uses, so let that finish.
        await until(lambda: path in service.known and path not in service.probes)
        writer = asyncio.create_task(read_folder(path, flush))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            assert await asyncio.wait_for(service.blocked(path), 4)
            assert not service.probes  # deferred by the flush, not by a first look
            assert not writer.done() and folder_silence(path) is None
            assert not service.waiting and not service.silent
        finally:
            release.set()
            await writer
        assert not await service.blocked(path)


@pytest.mark.asyncio
async def test_deleted_folder_or_inconclusive_probe_does_not_hold_work(start, tmp_path, monkeypatch):
    path = str(tmp_path / 'deleted')
    async with start(path, tmp_path) as service:
        await until(lambda: path in service.known)
        assert not await service.blocked(path)
        assert folder_silence(path) is None
        for failure in ('signal', 'spawn'):
            async def failed(*args, **kwargs):
                if failure == 'spawn':
                    raise OSError('process limit')
                return SimpleNamespace(communicate=lambda: asyncio.sleep(0, result=(b'', None)), returncode=-9)
            with monkeypatch.context() as ctx:
                ctx.setattr(fm.asyncio, 'create_subprocess_exec', failed)
                service.known.discard(str(tmp_path))
                await service.probe(str(tmp_path))
                assert not await service.blocked(str(tmp_path))
        assert not service.snapshot


@pytest.mark.asyncio
async def test_folder_retry_rebuilds_group_and_does_not_repeat_on_return_to_use(start, tmp_path, monkeypatch):
    a, b = tmp_path / 'a', tmp_path / 'b'
    attempts = []

    def push(text, pending):
        attempts.append(text)
        if len(attempts) == 1:
            report_folder(str(b), None)
            assert not pending()
            return False
        return pending()

    monkeypatch.setattr('core.web_push_notifications.push_folder_alert', push)
    async with start(a, b, detached=(a, b)) as service:
        await until(lambda: len(service.snapshot) == 2)
        monkeypatch.setattr(fm, 'time', SimpleNamespace(time=lambda: max(r['since'] for r in service.snapshot) + 11))
        service.wake.set()
        await until(lambda: attempts and not service.sending)
        assert not service.alerted
        b.mkdir()
        service.next_alert = 0
        service.wake.set()
        await until(lambda: str(a) in service.alerted)
        assert attempts[-1] == "Avibe can't read “a” right now."
        service.live.discard(str(a))
        await service.publish()
        service.live.add(str(a))
        await service.publish()
        assert str(a) in service.alerted and len(attempts) == 2


@pytest.mark.asyncio
async def test_folder_nested_tool_failure_only_counts_if_project_probe_confirms(start, tmp_path):
    project = tmp_path / 'root'
    project.mkdir()
    nested = project / 'linked' / 'child'
    async with start(project, tmp_path) as service:
        await until(lambda: len(service.known) == 2 and not service.probes)
        service.known.clear()
        try:
            report_folder(nested, 'hang')
            await until(lambda: str(project) in service.known and not service.probes)
            assert not service.snapshot and not service.silent and str(tmp_path) not in service.known
            project.rmdir()
            service.devices[str(project)] = '-1'
            report_folder(nested, 'eintr')
            await until(lambda: service.snapshot)
            assert [r['folder'] for r in service.snapshot] == [str(project)]
        finally:
            report_folder(nested, None)


@pytest.mark.asyncio
async def test_folder_new_nested_session_outage_is_not_a_tool_report(start, tmp_path, monkeypatch):
    project = tmp_path / 'detached'
    async with start(tmp_path, detached=(project,)) as service:
        await until(lambda: str(tmp_path) in service.known and not service.probes)
        # A new Session is using a root below the already-known default directory.
        monkeypatch.setattr(fm, '_in_use', lambda: {str(tmp_path), str(project)})
        try:
            await service.probe(str(project))
            await until(lambda: service.snapshot and not service.probes)
            assert [r['folder'] for r in service.snapshot] == [str(project)]
            assert not await service.blocked(str(tmp_path))
            project.mkdir()
            await service.probe(str(project))
            await until(lambda: not service.snapshot)
        finally:
            report_folder(project, None)


@pytest.mark.asyncio
async def test_folder_long_read_does_not_hide_a_disconnected_neighbour(start, tmp_path, monkeypatch):
    import threading

    # An unfinished A1 read still owns its hang after a successful root probe.
    # It must neither join the push nor veto a different, confirmed outage.
    release = threading.Event()
    missing = tmp_path / 'disk'
    sent = []
    monkeypatch.setattr('core.web_push_notifications.push_folder_alert', lambda text, pending: pending() and not sent.append(text))
    async with start(tmp_path, missing, detached=(missing,)) as service:
        await until(lambda: len(service.snapshot) == 1 and not service.probes)
        try:
            with pytest.raises(TimeoutError):
                await fm.read_folder(tmp_path, lambda: release.wait(10), timeout=.05)
            await until(lambda: len(service.snapshot) == 2 and not service.probes)
            monkeypatch.setattr(fm, 'time', SimpleNamespace(time=lambda: 10**11))
            service.wake.set()
            await until(lambda: str(missing) in service.alerted)
            assert sent == ["Avibe can't read “disk” right now."]
            assert folder_silence(tmp_path) and service.next_alert > service.loop.time()
        finally:
            release.set()
            await until(lambda: not folder_silence(tmp_path))


@pytest.mark.asyncio
@pytest.mark.parametrize('result', ['denied', 'launch_failed'])
async def test_folder_report_alone_cannot_authorize_a_push(start, tmp_path, monkeypatch, result):
    attempts = []
    monkeypatch.setattr('core.web_push_notifications.push_folder_alert', lambda *args: attempts.append(args))
    async with start(tmp_path) as service:
        await until(lambda: str(tmp_path) in service.known and not service.probes)
        if result == 'denied':
            monkeypatch.setattr(fm, '_CHILD', 'import os\ndef deny(path): raise PermissionError()\nos.scandir = deny\n' + fm._CHILD)
        else:
            async def failed(*args, **kwargs):
                raise OSError('unavailable')
            monkeypatch.setattr(fm.asyncio, 'create_subprocess_exec', failed)
        # A tool took too long. Even past the grace period the monitor must
        # independently establish that the root itself fails to answer.
        observed = []
        sub = fm.bus.subscribe_callback(lambda kind, data: observed.append(data['silent_folders'])
                                        if kind == 'folders.changed' else None)
        try:
            report_folder(tmp_path, 'hang')
            monkeypatch.setattr(fm, 'time', SimpleNamespace(time=lambda: 10**11))
            await until(lambda: observed)
            await until(lambda: not service.probes)
            if result == 'denied':
                await until(lambda: not service.snapshot and not folder_silence(tmp_path))
                assert observed[0] and not observed[-1]
            else:
                await service.publish()
            await asyncio.sleep(.05)
            assert not attempts and not service.alerted
        finally:
            fm.bus.unsubscribe(sub)


def test_folder_in_use_uses_live_turn_partial_indexes(tmp_path, monkeypatch):
    from storage.db import create_sqlite_engine
    from storage.models import metadata

    db_path = tmp_path / 'vibe.sqlite'
    engine = create_sqlite_engine(db_path)
    metadata.create_all(engine)
    try:
        monkeypatch.setattr(fm, 'get_cached_sqlite_engine', lambda: engine)
        plans = []
        with engine.connect() as conn:
            # Capture the exact SQL _in_use runs by intercepting exec_driver_sql
            orig_connect = engine.connect

            class _Wrap:
                def __enter__(self):
                    self._c = orig_connect()
                    orig_exec = self._c.exec_driver_sql

                    def _exec(sql, *args, **kwargs):
                        plans.append([r[3] for r in orig_exec('EXPLAIN QUERY PLAN ' + sql, *args, **kwargs)])
                        return orig_exec(sql, *args, **kwargs)

                    self._c.exec_driver_sql = _exec
                    return self._c

                def __exit__(self, *exc):
                    return self._c.__exit__(*exc)

            monkeypatch.setattr(engine, 'connect', lambda: _Wrap())
            assert fm._in_use() == set()
        assert plans and any('uq_session_turns_live_session' in step for step in plans[0]), plans
        assert any('uq_session_turns_waiting_successor' in step for step in plans[0]), plans
        assert not any('ix_session_turns_vibey_interrupted' in step for step in plans[0]), plans
    finally:
        engine.dispose()
