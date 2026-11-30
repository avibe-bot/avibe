"""Candidate storage admission; no installed service, UI, or machine-wide inventory."""
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from config import paths
from vibe import device_cutover_handoff as handoff, runtime

pytestmark = pytest.mark.no_sqlite_template


def test_startup_classifies_authoritative_registry_without_creating_a_private_store():
    db_path = paths.get_sqlite_state_path()
    assert handoff.cut_state() == 'initial'
    assert not db_path.exists()
    db_path.parent.mkdir(exist_ok=True, parents=True)
    db_path.write_bytes(b'')
    with pytest.raises(handoff.InvalidCutoverState):
        handoff.cut_state()
    with closing(sqlite3.connect(db_path)) as db:
        db.execute('CREATE TABLE state_meta(key TEXT PRIMARY KEY, value_json TEXT)')
        db.execute("INSERT INTO state_meta VALUES('compatibility_epoch', '3')")
        db.commit()
        assert handoff.cut_state() == 'predecessor'
        db.execute("UPDATE state_meta SET value_json='4'")
        db.commit()
        with pytest.raises(handoff.InvalidCutoverState):
            handoff.cut_state()
        db.execute("INSERT INTO state_meta VALUES('device.storage.cut.v1', ?)", (json.dumps({'phase': 'main'}),))
        db.commit()
        assert handoff.cut_state() == 'main'
        db.execute('CREATE TABLE alembic_version(version_num TEXT PRIMARY KEY)')
        db.execute("DELETE FROM state_meta WHERE key='compatibility_epoch'")
        db.commit()
        with pytest.raises(handoff.InvalidCutoverState):
            handoff.cut_state()  # a cut receipt cannot predate the epoch protocol
    assert not (db_path.parent / 'mobile').exists()


def test_cannot_enter_storage_behind_an_inaccessible_predecessor(monkeypatch):
    def unknown(**_):
        raise handoff.processes.CoverageUnknown
    monkeypatch.setattr(handoff.processes, 'discover', unknown)
    monkeypatch.setattr(handoff, '_storage_scope', lambda *_: pytest.fail('issued from an incomplete inventory'))
    runtime.acquire_service_instance_lock()
    try:
        with pytest.raises(handoff.DeviceNotReady):
            with handoff.storage_start(set()):
                pytest.fail('performed database preparation')
    finally:
        runtime.release_service_instance_lock()
    status = handoff.local_status()
    assert (status['code'], status['reason'], status['writer_pid']) == (
        'device_channel_not_ready', 'coverage_unknown', os.getpid(),
    )
    assert not paths.get_sqlite_state_path().exists()


def test_prior_service_worker_outlives_released_lock_and_missing_record(monkeypatch, tmp_path):
    # The worker owns no record when the new startup takes service.lock. Only
    # an inert test-owned process runs; no controller or listener is started.
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'instance'))
    script = tmp_path / 'released' / 'vibe' / 'service_main.py'
    script.parent.mkdir(parents=True)
    script.write_text('''from vibe import runtime
import sys
runtime.acquire_service_instance_lock()
print('held', flush=True)
sys.stdin.readline()
runtime.release_service_instance_lock()
print('unlocked', flush=True)
sys.stdin.readline()
''')
    root = Path(__file__).resolve().parents[1]
    env = {key: os.environ[key] for key in ('PATH', 'HOME', 'SYSTEMROOT', 'AVIBE_HOME') if key in os.environ}
    with subprocess.Popen([sys.executable, str(script)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                          cwd=tmp_path, env={**env, 'PYTHONPATH': str(root)}) as child:
        try:
            assert child.stdout.readline().strip() == 'held'
            assert {g.pid for g in handoff.previous_service()} == {child.pid}
            child.stdin.write('unlock\n')
            child.stdin.flush()
            assert child.stdout.readline().strip() == 'unlocked'
            assert not handoff.previous_service()
            monkeypatch.setattr(handoff.psutil, 'pids', lambda: [os.getpid(), child.pid])
            runtime.acquire_service_instance_lock()
            class BoundaryReached(Exception): pass
            def at_storage(_gate):
                assert child.poll() is not None
                raise BoundaryReached
            monkeypatch.setattr(handoff, '_storage_scope', at_storage)
            def let_worker_finish():
                try:
                    deadline = time.monotonic() + 5
                    while (handoff.local_status() or {}).get('reason') != 'waiting_for_previous_service':
                        assert time.monotonic() < deadline
                        time.sleep(0.01)
                    assert not paths.get_sqlite_state_path().exists()
                finally:
                    child.stdin.close()
                    child.wait(timeout=5)
            try:
                with ThreadPoolExecutor(1) as pool:
                    finished = pool.submit(let_worker_finish)
                    with pytest.raises(BoundaryReached):
                        with handoff.storage_start(set()):
                            pytest.fail('reached a migration instead of the storage boundary')
                    finished.result(timeout=5)
            finally:
                runtime.release_service_instance_lock()
        finally:
            if child.poll() is None:
                if not child.stdin.closed:
                    child.stdin.close()
                child.wait(timeout=5)


def test_promoted_stop_rediscovers_when_record_changes_and_rejects_pid_reuse(monkeypatch):
    # These are two synthetic selections, never signal targets. A changed
    # publication requires another inventory even if the old target is live.
    p = handoff.processes.Generation(71, 'p-generation', 'ui')
    q = handoff.processes.Generation(72, 'q-generation', 'ui')
    records = iter((71, 72, 72, 72))
    monkeypatch.setattr(handoff, '_role_pids', lambda: {'ui': next(records), 'service': None})
    monkeypatch.setattr(handoff, 'previous_service', set)
    monkeypatch.setattr(handoff.processes, 'recorded_pids', set)
    seen = iter(({p}, {p, q}))
    monkeypatch.setattr(handoff.processes, 'discover', lambda **_: next(seen))
    class Live:
        def status(self):
            return 'running'
    monkeypatch.setattr(handoff.psutil, 'Process', lambda pid: Live())
    monkeypatch.setattr(runtime, 'process_start_token', {71: p.start, 72: q.start}.get)
    assert handoff.stopped_generations() == {q}
    stable = {'ui': 72, 'service': None}
    monkeypatch.setattr(handoff, '_role_pids', lambda: stable)
    monkeypatch.setattr(runtime, 'process_start_token', lambda pid: 'new-occupant')
    assert not handoff._unchanged_stop(stable, {q})


def test_contended_start_rechecks_state_in_canonical_lock_order(monkeypatch):
    # While the service drops its lock to wait for UI admission, another
    # candidate may finish pairing. The second attempt must not seal again.
    entered, released = threading.Event(), threading.Event()
    state = iter(('main', 'paired'))
    monkeypatch.setattr(handoff, 'cut_state', lambda: next(state))
    monkeypatch.setattr(handoff.processes, 'discover', lambda **_: pytest.fail('rediscovered for a paired registry'))
    monkeypatch.setattr(handoff, '_storage_scope', lambda _: pytest.fail('resealed a paired registry'))
    def hold_ui():
        with runtime.ui_start_exclusion():
            entered.set()
            assert released.wait(5)
    release_service = runtime.release_service_instance_lock
    def release_before_waiting():
        release_service()
        released.set()
    monkeypatch.setattr(runtime, 'release_service_instance_lock', release_before_waiting)
    with ThreadPoolExecutor(1) as pool:
        holder = pool.submit(hold_ui)
        try:
            assert entered.wait(5)
            runtime.acquire_service_instance_lock()
            with handoff.storage_start(set()):
                assert released.is_set() and runtime.current_process_owns_service_instance()
                with pytest.raises(handoff.DeviceNotReady):
                    handoff.current_guard()
        finally:
            released.set()
            release_service()
        holder.result(timeout=5)


@pytest.mark.parametrize('published,container,stop_finished,unknown', [
    (False, False, True, False),  # stale runtime status still names retiring P
    (True, False, False, False),  # ordinary full job still stopping its known target
    (True, True, True, True),     # independent container has republished after stop
])
def test_active_job_waits_for_known_retiree_not_a_respawning_source(monkeypatch, published, container,
                                                                    stop_finished, unknown):
    p = handoff.processes.Generation(71, 'P', 'ui')
    clock = [0]
    def tick(_):
        clock[0] += 1
        assert clock[0] < 10
    monkeypatch.setattr(handoff, 'time', SimpleNamespace(monotonic=lambda: clock[0], sleep=tick))
    monkeypatch.setattr(handoff.processes.Generation, 'exited', lambda _: clock[0] >= 4)
    monkeypatch.setattr(handoff.processes, 'discover', lambda **_: set() if p.exited() else {p})
    monkeypatch.setattr(handoff.processes, 'recorded_pids', lambda: {p.pid})
    monkeypatch.setattr(handoff, '_role_pids', lambda: {'ui': p.pid if published else None, 'service': None})
    job = {'stage_durations': {'wait_service_lock_release_seconds': 0} if stop_finished else {}}
    monkeypatch.setattr(handoff, '_active_supervisor', lambda: job)
    monkeypatch.setattr(handoff.processes, 'has_container_ui_supervisor', lambda g: g == p and container)
    monkeypatch.setattr(handoff, '_storage_scope', lambda _: pytest.fail('unverified storage admission'))
    runtime.acquire_service_instance_lock()
    try:
        if unknown:
            with pytest.raises(handoff.DeviceNotReady):
                with handoff.storage_start(set()):
                    pytest.fail('started private work behind a respawning listener')
            assert handoff.local_status()['reason'] == 'coverage_unknown'
            assert not p.exited()
        else:
            handoff._drain(set())
            assert p.exited()
    finally:
        runtime.release_service_instance_lock()


def test_off_fresh_interpreter_never_imports_handoff_or_reads_handoff_status(tmp_path):
    # Stop the real service entry at config load; stop the real supervisor at
    # its normal operations. This checks runtime behavior, not source spelling.
    code = '''
import sys
from unittest.mock import patch
from contextlib import ExitStack
class Forbidden:
    def find_spec(self, fullname, *args):
        if fullname.startswith('vibe.device_cutover'):
            raise AssertionError('off build imported handoff work: ' + fullname)
sys.meta_path.insert(0, Forbidden())
from core import device_channel_release
assert not device_channel_release.SHIPS_V1
import main
from vibe import cli, restart_supervisor as supervisor
class Stop(BaseException): pass
with ExitStack() as stack:
    stack.enter_context(patch.object(main, 'observe_service_startup'))
    stack.enter_context(patch.object(main, 'raise_open_file_limit'))
    stack.enter_context(patch.object(main, 'load_config', side_effect=Stop))
    try: main.main()
    except Stop: pass
    else: raise AssertionError('normal config entry not reached')
    stack.enter_context(patch.object(cli, '_render_status', return_value='{}'))
    emitted = stack.enter_context(patch.object(cli, '_print_cli_payload'))
    cli.cmd_status()
    emitted.assert_called_once_with('service_status')
    stack.enter_context(patch.object(supervisor.runtime, 'desktop_provenance_refusal', return_value=None))
    stack.enter_context(patch.object(supervisor, '_carry_desktop_identity', return_value='test'))
    stack.enter_context(patch.object(supervisor, '_read_recorded_pid', return_value=None))
    stop = stack.enter_context(patch.object(supervisor, '_stop_runtime_for_restart', side_effect=Stop))
    for scope in ('service', 'all'):
        try: supervisor._run_restart_job(job_id='test', delay_seconds=0, vibe_path=None, trigger='test', scope=scope)
        except Stop: pass
        else: raise AssertionError('normal stop entry not reached')
        assert stop.call_args.kwargs['stop_ui'] is (scope == 'all')
# The real Alembic online environment also takes the original off path.
from alembic import command
from storage.migrations import alembic_config
from config import paths
path = paths.get_sqlite_state_path()
path.parent.mkdir(parents=True, exist_ok=True)
command.stamp(alembic_config(path), 'base')
'''
    home = tmp_path / 'subprocess-home'
    home.mkdir()
    env = {name: os.environ[name] for name in ('PATH', 'SYSTEMROOT') if name in os.environ}
    env.update(HOME=str(home), USERPROFILE=str(home), AVIBE_HOME=str(home / 'instance'),
               XDG_CONFIG_HOME=str(home / 'config'), XDG_DATA_HOME=str(home / 'data'),
               XDG_STATE_HOME=str(home / 'state'), XDG_CACHE_HOME=str(home / 'cache'))
    subprocess.run([sys.executable, '-c', code], check=True, env=env,
                   cwd=Path(__file__).resolve().parents[1], timeout=30)
    assert not (home / 'instance/runtime/device-handoff.json').exists()
    assert not (home / 'instance/runtime/ui-start.lock').exists()
