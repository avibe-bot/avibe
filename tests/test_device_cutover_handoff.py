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
from tests.fixtures.device_handoff_entry import prior_install, runtime_overlay, settle_launch_files
from vibe import device_cutover_handoff as handoff, runtime

pytestmark = pytest.mark.no_sqlite_template


@pytest.fixture(autouse=True)
def shipping_candidate(monkeypatch):
    from core import device_channel_release
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)


def test_startup_classifies_authoritative_registry_without_creating_a_private_store():
    db_path = paths.get_sqlite_state_path()
    assert handoff.cut_state() == 'initial'
    assert not db_path.exists()
    db_path.parent.mkdir(exist_ok=True, parents=True)
    db_path.write_bytes(b'')
    assert handoff.cut_state() == 'initial'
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
        with pytest.raises(handoff.InvalidCutoverState):
            handoff.cut_state()  # A phase string is not a valid data receipt.
        info = db_path.stat()
        record = {'phase': 'main', 'cut': 'ab'*16, 'main_file': [info.st_dev,info.st_ino], 'file': None}
        db.execute("UPDATE state_meta SET value_json=? WHERE key='device.storage.cut.v1'", (json.dumps(record),))
        db.commit()
        db.execute('CREATE TABLE alembic_version(version_num TEXT PRIMARY KEY)')
        db.commit()
        with pytest.raises(handoff.InvalidCutoverState):
            handoff.cut_state()  # A receipt without the exact stamp and sealed tables is not a partial cut.
        db.execute("DELETE FROM state_meta WHERE key='compatibility_epoch'")
        db.commit()
        with pytest.raises(handoff.InvalidCutoverState):
            handoff.cut_state()  # a cut receipt cannot predate the epoch protocol
    assert not (db_path.parent / 'mobile').exists()


def test_cannot_enter_storage_behind_an_inaccessible_predecessor(monkeypatch, released_device_data):
    released_device_data()
    blocker = handoff.processes.Blocker(71, '1234.5', 'process command unreadable', 'argv_unavailable')
    def unknown(**_):
        raise handoff.processes.CoverageUnknown(blocker)
    monkeypatch.setattr(handoff.processes, 'discover', unknown)
    monkeypatch.setattr(handoff.admission, 'CutoverAdmissionGuard', lambda *_: pytest.fail('issued before exit'))
    try:
        with handoff.storage_start() as outcome:
            assert outcome == handoff.PreCutDeferred('coverage_unknown', blocker)
            assert runtime.current_process_owns_service_instance()
            with runtime.ui_start_exclusion(timeout_seconds=0), pytest.raises(handoff.DeviceNotReady) as refused:
                handoff.current_guard()
            assert refused.value.last_observed_blocker == blocker
    finally:
        runtime.release_service_instance_lock()
    status = handoff.local_status()
    assert (status['code'], status['reason'], status['writer_pid']) == (
        'device_channel_not_ready', 'coverage_unknown', os.getpid(),
    )
    assert status['last_observed_blocker'] == blocker.fields()
    assert not paths.get_sqlite_state_path().exists()


@pytest.mark.parametrize('shape', ['script', 'relative', 'directory-alias', 'module', 'checkout'])
def test_prior_service_worker_outlives_released_lock_and_missing_record(monkeypatch, tmp_path, shape, released_device_data):
    # The worker owns no record when the new startup takes service.lock. Only
    # an inert test-owned process runs; no controller or listener is started.
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'instance'))
    released_device_data()
    pkg = runtime_overlay(tmp_path / 'released')
    script = pkg.parent/'main.py' if shape == 'checkout' else pkg/'service_main.py'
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
    env = {key: os.environ[key] for key in ('PATH', 'HOME', 'SYSTEMROOT', 'AVIBE_HOME', 'TMPDIR') if key in os.environ}
    cwd = pkg.parent
    arg = str(script)
    if shape == 'relative':
        cwd = pkg/'subdir'
        cwd.mkdir()
        arg = '../service_main.py'
    elif shape == 'directory-alias':
        alias = tmp_path/'active-package'
        alias.symlink_to(pkg, target_is_directory=True)
        arg = str(alias/script.name)
    entry = ['-u', '-m', 'vibe.service_main'] if shape == 'module' else ['-BsO', '-X', 'utf8', arg]
    settle_launch_files()
    with subprocess.Popen([sys.executable, *entry], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                          cwd=cwd, env={**env, 'PYTHONPATH': str(root)}) as child:
        try:
            assert child.stdout.readline().strip() == 'held'
            assert {g.pid for g in handoff.previous_service()} == {child.pid}
            child.stdin.write('unlock\n')
            child.stdin.flush()
            assert child.stdout.readline().strip() == 'unlocked'
            assert not handoff.previous_service()
            monkeypatch.setattr(handoff.psutil, 'pids', lambda: [os.getpid(), child.pid])
            class BoundaryReached(Exception): pass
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
                        with handoff.storage_start():
                            assert child.poll() is not None
                            handoff.current_guard().require_live()
                            raise BoundaryReached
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
    path = paths.get_runtime_ui_pid_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('71')
    monkeypatch.setattr(handoff, 'previous_service', set)
    monkeypatch.setattr(handoff.processes, 'recorded_pids', set)
    seen = iter(({p}, {p, q}))
    def census(**_):
        result = next(seen)
        if result == {p}:
            path.write_text('72')
        return result
    monkeypatch.setattr(handoff.processes, 'discover', census)
    class Live:
        def status(self):
            return 'running'
    monkeypatch.setattr(handoff.psutil, 'Process', lambda pid: Live())
    monkeypatch.setattr(runtime, 'process_start_token', {71: p.start, 72: q.start}.get)
    assert handoff.stopped_generations() == {q}
    stable = {'ui': 72, 'service': None}
    monkeypatch.setattr(handoff, '_role_pids', lambda: stable)
    monkeypatch.setattr(runtime, 'process_start_token', lambda pid: 'new-occupant')
    assert handoff._stop_refusal(stable, {q}) is not None


@pytest.mark.parametrize('churn', [False, True], ids=['stable-record', 'changing-publication'])
def test_supervisor_refusal_only_attributes_a_stable_published_birth(monkeypatch, churn):
    # One synthetic tokenless command, no real process selection or signals.
    pid = 72
    path = paths.get_runtime_pid_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(pid))
    if churn:
        census = handoff.processes.discover
        def republish(**kw):
            result = census(**kw)
            successor = path.with_name('publication.next')
            successor.write_text(str(pid))
            successor.replace(path)  # even the same number is a new publication
            return result
        monkeypatch.setattr(handoff.processes, 'discover', republish)
    monkeypatch.setattr(handoff, 'previous_service', set)
    monkeypatch.setattr(handoff.processes, 'recorded_pids', lambda: {pid})
    paths.get_vibe_remote_dir().mkdir(parents=True, exist_ok=True)
    paths.get_runtime_dir().mkdir(parents=True, exist_ok=True)
    proc = SimpleNamespace(status=lambda: 'sleeping', cmdline=lambda: ['sleep', '30'],
                           uids=lambda: SimpleNamespace(real=os.getuid(), effective=os.getuid()),
                           username=lambda: 'test-user')
    real_proc, real_start = handoff.psutil.Process, runtime.process_start_token
    monkeypatch.setattr(handoff.psutil, 'Process', lambda n=None: proc if n == pid else real_proc(n))
    monkeypatch.setattr(handoff.psutil, 'pids', lambda: [os.getpid(), pid])
    monkeypatch.setattr(runtime, 'process_start_token', lambda n: '1234.5' if n == pid else real_start(n))
    assert not handoff.processes.discover(recorded={pid}, retained=set())
    with pytest.raises(handoff.processes.CoverageUnknown) as refused:
        handoff.stopped_generations()
    status = handoff.local_status()
    assert status['reason'] == 'coverage_unknown'
    if churn:
        assert refused.value.blocker is None and 'last_observed_blocker' not in status
    else:
        assert refused.value.blocker == handoff.processes.Blocker(pid, '1234.5', 'process command unreadable', 'record_conflict')
        assert status['last_observed_blocker'] == refused.value.blocker.fields()


def test_contended_start_rechecks_state_in_canonical_lock_order(monkeypatch):
    # While the service drops its lock to wait for UI admission, another
    # candidate may finish pairing. The second attempt must not seal again.
    entered, released = threading.Event(), threading.Event()
    state = iter(('main', 'paired'))
    monkeypatch.setattr(handoff, 'cut_state', lambda: next(state))
    monkeypatch.setattr(handoff.processes, 'discover', lambda **_: pytest.fail('rediscovered for a paired registry'))
    monkeypatch.setattr(handoff.admission, 'CutoverAdmissionGuard', lambda *_: pytest.fail('issued on paired state'))
    def hold_ui():
        with runtime.ui_start_exclusion():
            entered.set()
            assert released.wait(5)
    release_service = runtime.release_service_instance_lock
    def release_before_waiting(**kw):
        release_service(**kw)
        released.set()
    monkeypatch.setattr(runtime, 'release_service_instance_lock', release_before_waiting)
    with ThreadPoolExecutor(1) as pool:
        holder = pool.submit(hold_ui)
        try:
            assert entered.wait(5)
            with handoff.storage_start():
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
                                                                    stop_finished, unknown, released_device_data):
    released_device_data()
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
    monkeypatch.setattr(handoff.processes, 'has_listener', lambda _: False)
    monkeypatch.setattr(handoff.processes, 'has_container_ui_supervisor', lambda g: g == p and container)
    monkeypatch.setattr(handoff.admission, 'CutoverAdmissionGuard', lambda *_: pytest.fail('unverified admission'))
    try:
        if unknown:
            with handoff.storage_start() as outcome:
                assert outcome == handoff.PreCutDeferred('coverage_unknown', p.blocker('respawning_ui'))
                with pytest.raises(handoff.DeviceNotReady):
                    handoff.current_guard()
            assert handoff.local_status()['reason'] == 'coverage_unknown'
            assert not p.exited()
        else:
            runtime.acquire_service_instance_lock()
            handoff._drain(set())
            assert p.exited()
    finally:
        runtime.release_service_instance_lock()


@pytest.mark.parametrize('shipping,paired,ready', [(True, False, True), (True, False, False), (True, True, True), (False, False, True)])
def test_service_only_restart_promotes_only_when_owed_and_never_races_ui(monkeypatch, shipping, paired, ready):
    from core import device_channel_release
    from core.services import settings
    from vibe import desktop_backends, install_generations, restart_supervisor as supervisor

    # Drive one real restart job, substituting only the OS start/stop and
    # readiness observations. No port, live UI, installed runtime or host scan.
    events = []
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', shipping)
    def phase():
        assert shipping, 'OFF must not probe'
        return 'paired' if paired else 'main'
    monkeypatch.setattr(handoff, 'cut_state', phase)
    g = handoff.processes.Generation(71, 'released', 'ui')
    monkeypatch.setattr(handoff, 'stopped_generations', lambda: events.append('select') or {g})
    def exited(target):
        assert target == g and 'full-stop' in events and 'service-start' not in events
        events.append('exit-check')
        return events.count('exit-check') == 2
    monkeypatch.setattr(handoff.processes.Generation, 'exited', exited)
    def stop(*, stop_ui, **_):
        events.append('full-stop' if stop_ui else 'service-stop')
        return True, {}, 0, None, True, 0
    monkeypatch.setattr(supervisor, '_stop_runtime_for_restart', stop)
    monkeypatch.setattr(supervisor, '_wait_for_service_lock_release', lambda: True)
    monkeypatch.setattr(supervisor, '_read_recorded_pid', lambda: None)
    monkeypatch.setattr(supervisor, '_carry_desktop_identity', lambda: 'test')
    monkeypatch.setattr(supervisor, 'desktop_caller_provenance', frozenset)
    monkeypatch.setattr(runtime, 'desktop_provenance_refusal', lambda **_: None)
    monkeypatch.setattr(runtime, 'claim_desktop_runtime_start', lambda **_: None)
    monkeypatch.setattr(desktop_backends, 'reap_abandoned_desktop_backend_installs', lambda *_: True)
    monkeypatch.setattr(install_generations, 'collect_install_generations', lambda *_: None)
    config = SimpleNamespace(ui=SimpleNamespace(setup_port=1))
    monkeypatch.setattr(settings, 'load_config', lambda **_: config)
    monkeypatch.setattr(runtime, 'effective_ui_bind_host', lambda _: '127.0.0.1')
    monkeypatch.setattr(runtime, 'start_service', lambda **_: events.append('service-start') or 222)
    monkeypatch.setattr(runtime, 'start_ui', lambda *_, **__: events.append('ui-start') or 333)
    monkeypatch.setattr(runtime, 'claim_ready_service', lambda *_, **__: None)
    monkeypatch.setattr(runtime, 'pid_alive', lambda pid: pid in (222, 333))
    monkeypatch.setattr(runtime, 'service_pid_recorded', lambda pid: pid == 222)
    monkeypatch.setattr(runtime, 'wait_for_service_ready', lambda pid, **_: events.append('ready-check') or
                        (pid if ready else None))
    paths.get_logs_dir().mkdir(parents=True, exist_ok=True)
    rc = supervisor._run_restart_job(job_id='device-test', delay_seconds=0, vibe_path=None,
                                     trigger='test', scope='service')
    job = runtime.read_json(runtime.get_restart_status_path())
    ordinary = paired or not shipping
    assert job['scope'] == ('service' if ordinary else 'all')
    assert (rc == 0) is ready
    if ordinary:
        assert events == ['service-stop', 'service-start', 'ready-check']
    else:
        assert events == ['select', 'full-stop', 'exit-check', 'exit-check', 'service-start', 'ready-check',
                          *(['ui-start', 'ready-check'] if ready else [])]


@pytest.mark.parametrize('mode', ['rewritten', 'fresh', 'missing', 'companion', 'released-republication'])
def test_ordinary_supervisor_retires_only_published_generations(tmp_path, monkeypatch, mode, released_device_data):
    """The incumbent writers publish themselves. Stop real inert children; never start a runtime."""
    from contextlib import ExitStack
    import socket

    from tests.fixtures.device_handoff_entry import released_publishers
    from vibe import desktop_backends, restart_supervisor as supervisor

    tree = tmp_path/'released'
    pkg = released_publishers(tree)
    home = tmp_path/'instance'
    monkeypatch.setenv('AVIBE_HOME', str(home))
    released_device_data()
    repo = Path(__file__).resolve().parents[1]
    env = {k: os.environ[k] for k in ('HOME', 'PATH', 'SYSTEMROOT', 'TMPDIR') if k in os.environ}
    env.update(AVIBE_HOME=str(home), PYTHONPATH=os.pathsep.join(map(str, (tree, repo))), PYTHONDONTWRITEBYTECODE='1')
    # Age only a distinct retiring generation's installation. Never wait between
    # installing the published targets and launching them or after rewriting them.
    survivor_tree = tmp_path/'retiring'
    if mode == 'rewritten':
        prior = prior_install(survivor_tree)
        (prior/'__init__.py').write_text('')
        (prior/'ui_server.py').write_text('import sys\ndef run_ui_server():\n print("retiring",flush=True)\n sys.stdin.readline()\n')
        settle_launch_files()
    service_entry = tree/'main.py' if mode != 'fresh' else pkg/'service_main.py'
    service_entry.write_text('from vibe import runtime\nimport sys\nruntime.acquire_service_instance_lock()\n'
                             'print("held", flush=True)\nsys.stdin.readline()\n')
    ui_entry = pkg/'ui_server.py'
    ui_entry.write_text('from vibe import runtime\nimport socket,sys\n'
                        'def run_ui_server(host, port):\n'
                        + ('    assert sys.stdin.readline() == "published\\n"\n' if mode == 'released-republication' else '')
                        + '    runtime.register_ui_start()\n'
                        '    with socket.socket() as s:\n        s.bind((host,port))\n        s.listen()\n'
                        '        print("listening",flush=True)\n        sys.stdin.readline()\n')
    with socket.socket() as reservation:
        reservation.bind(('127.0.0.1', 0))
        port = reservation.getsockname()[1]
    with ExitStack() as stack:
        def spawn(argv, expected, cwd=tree, before_ready=None):
            child = stack.enter_context(subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE,
                                                        stdout=subprocess.PIPE, text=True))
            stack.callback(child.stdin.close)
            if before_ready:
                before_ready(child)
            assert child.stdout.readline().strip() == expected
            return child
        survivor = (spawn([sys.executable, '-c', 'from vibe.ui_server import run_ui_server; run_ui_server()'],
                          'retiring', survivor_tree) if mode == 'rewritten' else None)
        service = spawn([sys.executable, str(service_entry)], 'held')
        parent_record = None
        def newer_launcher(child):
            nonlocal parent_record
            path = paths.get_runtime_ui_pid_path()
            runtime._write_runtime_pid(path, child.pid)
            parent_record = runtime._RuntimePidRecord.read(path)
            assert parent_record.start_token == runtime.process_start_token(child.pid)
            child.stdin.write('published\n')
            child.stdin.flush()
        ui = spawn(runtime.ui_server_argv(sys.executable, '127.0.0.1', port), 'listening',
                   before_ready=newer_launcher if mode == 'released-republication' else None)
        if mode == 'fresh':
            # A supervisor need not be the page server's parent. No elevated
            # helper, health request or global socket inventory can stand in.
            subprocess.run([sys.executable, '-c',
                            'import psutil,sys; from vibe.device_cutover_processes import owns_released_ui_endpoint; '
                            'p=psutil.Process(int(sys.argv[1])); assert owns_released_ui_endpoint(p,p.cmdline())', str(ui.pid)],
                           cwd=repo, env={**env, 'PYTHONPATH': str(repo)}, check=True, timeout=10)
        roles = handoff._publications()
        assert (roles['service'].pid, roles['ui'].pid) == (service.pid, ui.pid)
        assert all(r.start_token is None for r in roles.values())
        endpoint_checks = []
        if parent_record:
            current = roles['ui']
            assert current.pid == parent_record.pid and current.stamp != parent_record.stamp
            assert json.loads(current.path.with_suffix('.pid.json').read_text()) == [
                {'pid': ui.pid, 'stamp': parent_record.stamp, 'start_token': parent_record.start_token}]
            owns = handoff.processes.owns_released_ui_endpoint
            def check_endpoint(proc, argv):
                endpoint_checks.append(proc.pid)
                return owns(proc, argv)
            monkeypatch.setattr(handoff.processes, 'owns_released_ui_endpoint', check_endpoint)
        else:
            assert all(not r.path.with_suffix('.pid.json').exists() for r in roles.values())
        births = {r.pid: runtime.process_start_token(r.pid) for r in roles.values()}
        assert handoff.previous_service() == {handoff.processes.Generation(service.pid, births[service.pid], 'service')}
        if mode == 'rewritten':
            for entry in (service_entry, ui_entry):
                replacement = entry.with_suffix('.next')
                replacement.write_text('# replaced while serving\n' + entry.read_text())
                replacement.replace(entry)
        elif mode == 'missing':
            service_entry.unlink()
        elif mode == 'companion':
            for r in roles.values():
                runtime._write_runtime_pid(r.path, r.pid)
            monkeypatch.setattr(handoff, '_held_service_publication', lambda *_: pytest.fail('not a T1 selection'))
            monkeypatch.setattr(handoff.processes, 'owns_released_ui_endpoint', lambda *_: pytest.fail('not a T3 selection'))
        children = [service.pid, ui.pid] + ([survivor.pid] if survivor else [])
        monkeypatch.setattr(handoff.psutil, 'pids', lambda: [os.getpid(), *children])
        monkeypatch.setattr(runtime, 'extra_service_process_pids', lambda **_: [])
        with pytest.raises(handoff.processes.CoverageUnknown):
            handoff.processes.discover(recorded=set(children), retained=set())  # no stop fallback for admission
        real_stop = runtime.stop_pid
        stopped = set()
        def own_stop(pid, *args, process=None, **kw):
            assert pid in births and process is not None and process.pid == pid
            assert runtime.process_start_token(pid) == births[pid]
            stopped.add(pid)
            return real_stop(pid, *args, process=process, **kw)
        monkeypatch.setattr(runtime, 'stop_pid', own_stop)
        monkeypatch.setattr(supervisor, '_carry_desktop_identity', lambda: 'test')
        monkeypatch.setattr(supervisor, 'desktop_caller_provenance', frozenset)
        monkeypatch.setattr(desktop_backends, 'reap_abandoned_desktop_backend_installs', lambda *_: True)
        class Restarted(BaseException): pass
        def candidate(**_):
            assert set(births) == stopped and all(c.wait(timeout=2) is not None for c in (service, ui))
            if parent_record:
                assert endpoint_checks.count(ui.pid) >= 2
            if survivor:
                # This same, unrecorded generation was present in stop selection.
                assert survivor.poll() is None
                another, reason = survivor, 'waiting_for_previous_ui'
                monkeypatch.setattr(handoff, '_DRAIN_SECONDS', 0.5)
            else:
                another = spawn([sys.executable, '-c', 'from vibe.ui_server import run_ui_server; '
                                 'import sys; print("pending", flush=True); sys.stdin.readline(); sys.exit(); run_ui_server()'], 'pending')
                children.append(another.pid)
                reason = 'coverage_unknown'
            try:
                with handoff.storage_start() as result:
                    assert isinstance(result, handoff.PreCutDeferred) and result.reason == reason
                    assert result.last_observed_blocker.pid == another.pid
                    assert not paths.get_sqlite_state_path().exists()
            finally:
                runtime.release_service_instance_lock()
            raise Restarted
        monkeypatch.setattr(supervisor, '_start_runtime_processes', candidate)
        paths.get_logs_dir().mkdir(parents=True, exist_ok=True)
        with pytest.raises(Restarted):
            supervisor._run_restart_job(job_id='published-stop', delay_seconds=0, vibe_path=None, trigger='test')


@pytest.mark.parametrize('kind', ['stale-editor', 'listening-editor', 'service-child', 'other-unknown', 'birth-mismatch'])
def test_stop_refuses_unwitnessed_or_conflicting_publication(tmp_path, monkeypatch, kind):
    """A decimal PID is not a role, even if the editor listens or a service launched it."""
    from contextlib import ExitStack
    from tests.fixtures.device_handoff_entry import released_publishers

    tree = tmp_path/'released'
    pkg = released_publishers(tree)
    home = tmp_path/'instance'
    monkeypatch.setenv('AVIBE_HOME', str(home))
    repo = Path(__file__).resolve().parents[1]
    env = {k: os.environ[k] for k in ('HOME', 'PATH', 'SYSTEMROOT', 'TMPDIR') if k in os.environ}
    env.update(AVIBE_HOME=str(home), PYTHONPATH=os.pathsep.join(map(str, (tree, repo))), PYTHONDONTWRITEBYTECODE='1')
    editor = tree/'editor.py'
    editor.write_text('import os,socket,sys\ns=socket.socket()\n'
                      + ('' if kind == 'stale-editor' else 's.bind(("127.0.0.1",0)); s.listen()\n')
                      + 'print(os.getpid(),flush=True); sys.stdin.readline()\n')
    entry = tree/'main.py'
    entry.write_text('from vibe import runtime\nimport sys,subprocess\nruntime.acquire_service_instance_lock()\n'
                     + ('with subprocess.Popen([sys.executable,"editor.py"],stdin=subprocess.PIPE) as c:\n'
                        ' sys.stdin.readline(); c.stdin.close()\n' if kind == 'service-child' else
                        'print("held",flush=True); sys.stdin.readline()\n'))
    if kind == 'birth-mismatch':
        settle_launch_files()  # Even a fresh ordinary role must not override a mismatched writer birth.
    with ExitStack() as stack:
        def spawn(argv):
            child = stack.enter_context(subprocess.Popen(argv, cwd=tree, env=env, stdin=subprocess.PIPE,
                                                        stdout=subprocess.PIPE, text=True))
            stack.callback(child.stdin.close)
            return child
        service = spawn([sys.executable, str(entry)])
        message = service.stdout.readline().strip()
        if kind == 'service-child':
            pid = int(message)
            assert handoff.psutil.Process(pid).ppid() == service.pid
        else:
            assert message == 'held'
            if kind == 'birth-mismatch':
                pid = service.pid
            else:
                args = ([sys.executable, '-c', 'from vibe.ui_server import run_ui_server; run_ui_server()']
                        if kind == 'other-unknown' else [sys.executable, str(editor)])
                if kind == 'other-unknown':
                    (pkg/'ui_server.py').write_text('import os,sys\ndef run_ui_server():\n print(os.getpid(),flush=True); sys.stdin.readline()\n')
                other = spawn(args)
                pid = int(other.stdout.readline().strip())
                assert pid == other.pid
        live = runtime.process_start_token(pid)
        if kind == 'birth-mismatch':
            path = paths.get_runtime_pid_path()
            with monkeypatch.context() as publishing:
                publishing.setattr(runtime, 'process_start_token', lambda _: '1.234')
                runtime._write_runtime_pid(path, pid)
            assert runtime._RuntimePidRecord.read(path).start_token == '1.234'
        elif kind != 'other-unknown':
            paths.get_runtime_ui_pid_path().write_text(str(pid))
        monkeypatch.setattr(handoff.psutil, 'pids', lambda: [os.getpid(), service.pid, pid])
        monkeypatch.setattr(runtime, 'stop_pid', lambda *a, **kw: pytest.fail('selection must refuse'))
        with pytest.raises(handoff.processes.CoverageUnknown) as refused:
            handoff.stopped_generations()
        assert refused.value.blocker.pid == pid and refused.value.blocker.start == live
        if kind != 'other-unknown':
            assert refused.value.blocker.reason == 'record_conflict'
        assert handoff.psutil.Process(pid).is_running() and service.poll() is None


@pytest.mark.parametrize('shape', ['bound-null', 'malformed-stale', 'duplicate', 'bound-null-at-recheck'])
def test_stop_never_downgrades_unverifiable_companions(monkeypatch, shape):
    path = paths.get_runtime_ui_pid_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    pid = os.getpid()  # Read this test process's birth; this test never calls any stop primitive.
    path.write_text(str(pid))
    birth = runtime.process_start_token(pid)
    stamp = runtime._RuntimePidRecord.read(path).stamp
    item = {'pid': pid, 'stamp': stamp, 'start_token': birth}
    invalid = {'bound-null': [{**item, 'start_token': None}],
               'malformed-stale': [{'pid': pid, 'stamp': 'not a file stamp'}],
               'duplicate': [item, {**item, 'start_token': '1.234'}],
               'bound-null-at-recheck': [{**item, 'start_token': None}]}[shape]
    companion = path.with_suffix('.pid.json')
    if shape != 'bound-null-at-recheck':
        companion.write_text(json.dumps(invalid))
    selected = []
    def census(**_):
        assert shape == 'bound-null-at-recheck'
        selected.append(pid)
        # Keep the numeric publication unchanged: only the bound evidence changes.
        companion.write_text(json.dumps(invalid))
        return {handoff.processes.Generation(pid, birth, 'ui')}
    monkeypatch.setattr(handoff.processes, 'discover', census)
    monkeypatch.setattr(handoff.processes, 'owns_released_ui_endpoint', lambda *_: pytest.fail('not numeric-only'))
    with pytest.raises(handoff.processes.CoverageUnknown):
        handoff.stopped_generations()
    assert selected == ([pid] if shape == 'bound-null-at-recheck' else [])


@pytest.mark.parametrize('state', ['free', 'io-error', 'wrong-holder', 'wrong-birth', 'contended'])
def test_service_stop_witness_requires_positive_contention_and_matching_holder(monkeypatch, state):
    path = runtime.get_service_lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    pid, birth = 701, '1234.5'
    path.write_text(json.dumps({'pid': pid + (state == 'wrong-holder'), 'start_token': '999' if state == 'wrong-birth' else birth}))
    with path.open('r+') as holder:
        if state != 'free':
            assert runtime._take_lock_file(holder)
        if state == 'io-error':
            def denied(_):
                raise OSError('lock inspection failed')
            monkeypatch.setattr(runtime, '_take_lock_file', denied)
        assert handoff._held_service_publication(pid, birth) is (state == 'contended')


def test_local_wait_status_expires_with_its_writer_and_never_enters_shared_status(monkeypatch):
    from core import device_channel_release
    from vibe import cli

    paths.get_runtime_dir().mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    # Stub service resolution, not the shared renderer: no machine-wide inventory.
    resolved = SimpleNamespace(owner_pid=None, extra_pids=[], running=False, state='stopped')
    monkeypatch.setattr(runtime, 'resolve_service_state', lambda **_: resolved)
    monkeypatch.setattr(runtime, 'service_start_failure', lambda: None)
    monkeypatch.setattr(cli, '_render_status', runtime.render_status)
    shown = []
    monkeypatch.setattr(cli, '_print_cli_payload', lambda _kind, **data: shown.append(data))
    # Blocker and writer are distinct: use a child we own, never a numeric PID
    # that might belong to somebody else on this machine. Connection to stdin
    # keeps that exact generation alive until the Popen context closes it.
    with subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.buffer.read(1)'], stdin=subprocess.PIPE) as child:
        birth = runtime.process_start_token(child.pid)
        assert handoff.processes.valid_birth(birth)
        handoff._status('waiting_for_previous_ui', handoff.processes.Generation(child.pid, birth, 'ui', 'python page server'))
        assert 'device_upgrade' not in json.loads(runtime.render_status())
        assert cli.cmd_status() == 0
        assert shown[-1]['device_upgrade']['start'] == birth
        assert shown[-1]['device_upgrade']['start_result'] == {
            'reason': 'waiting_for_previous_ui', 'pid': child.pid, 'label': 'python page server',
        }
    assert handoff.local_status()['start_result'] == {'reason': 'waiting_for_previous_ui'}
    # Treat the record as input: neither unknown fields nor malformed diagnostics escape.
    path = handoff._status_path()
    record = json.loads(path.read_text())
    record['unrelated'] = record['code'] = record['start'] = 'not-for-display'
    record['last_observed_blocker']['raw_argument'] = 'not-for-display'
    path.write_text(json.dumps(record))
    assert 'not-for-display' not in json.dumps(handoff.local_status())
    for field, invalid in (('pid', True), ('start', 'raw-name'), ('label', '/secret/main.py'), ('reason', ['oops'])):
        bad = {**record, 'last_observed_blocker': {**record['last_observed_blocker'], field: invalid}}
        path.write_text(json.dumps(bad))
        status = handoff.local_status()
        assert 'last_observed_blocker' not in status and 'pid' not in status and 'start' not in status
    monkeypatch.setattr(runtime, 'process_start_token', lambda _pid: 'different-writer')
    assert cli.cmd_status() == 0
    assert 'device_upgrade' not in shown[-1]


@pytest.mark.parametrize(('reason', 'evidence', 'start_reason'), [
    ('coverage_unknown', None, 'coverage_unknown'),
    ('coverage_unknown', 'origin_unresolved', 'coverage_unknown'),
    ('coverage_unknown', 'respawning_ui', 'coverage_unknown_process'),
    ('coverage_unknown', 'record_conflict', 'record_conflict'),
    ('partial_cut_waiting_for_recovery', None, 'partial_cut_waiting_for_recovery'),
    ('partial_cut_waiting_for_recovery', 'awaiting_exit', 'partial_cut_waiting_for_process'),
    ('partial_cut_waiting_for_recovery', 'record_conflict', 'partial_cut_record_conflict'),
])
def test_local_start_reason_distinguishes_conflict_from_a_previous_process(monkeypatch, reason, evidence, start_reason):
    paths.get_runtime_dir().mkdir(parents=True, exist_ok=True)
    # Use this test's real process birth; the changed-birth case models PID reuse.
    pid = os.getpid()
    birth = runtime.process_start_token(pid)
    assert handoff.processes.valid_birth(birth)
    blocker = handoff.processes.Blocker(pid, birth, 'python page server', evidence) if evidence else None
    handoff._status(reason, blocker=blocker)
    shown = handoff.local_status()
    expected = {'reason': start_reason}
    if evidence in ('awaiting_exit', 'respawning_ui'):
        expected.update(pid=blocker.pid, label=blocker.label)
        monkeypatch.setattr(runtime, 'process_start_token', lambda _: '1234.5')
        assert handoff.local_status()['start_result'] == {'reason': reason}
    assert shown['start_result'] == expected
    assert shown.get('last_observed_blocker') == (blocker.fields() if blocker else None)
    assert shown['reason'] == reason


def test_repeated_owed_restart_requests_join_one_job_but_not_a_different_target(monkeypatch, tmp_path):
    from core import device_channel_release
    from vibe import restart_supervisor as supervisor

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path/'instance'))
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    monkeypatch.setattr(supervisor, 'outside_desktop_session', lambda: False)
    monkeypatch.setattr(supervisor, '_read_recorded_pid', lambda: None)
    monkeypatch.setattr(supervisor, 'get_restart_environment', lambda **_: {})
    monkeypatch.setattr(supervisor, 'desktop_caller_provenance', frozenset)
    spawned = []
    def spawn(argv, **kwargs):
        spawned.append(argv)
        return SimpleNamespace(pid=24)
    monkeypatch.setattr(supervisor.subprocess, 'Popen', spawn)
    barrier = threading.Barrier(2)
    def submit(scope):
        barrier.wait(timeout=5)
        return supervisor.schedule_restart(trigger='test', scope=scope, python_executable=sys.executable)
    with ThreadPoolExecutor(2) as pool:
        a, b = pool.map(submit, ('all','service'))
    assert a['job_id'] == b['job_id'] and a['scope'] == b['scope'] == 'all'
    assert len(spawned) == 1
    other = supervisor.schedule_restart(trigger='test', scope='service', python_executable=str(tmp_path/'other-python'))
    assert other['job_id'] != a['job_id'] and len(spawned) == 2


@pytest.mark.parametrize('conflict', [False, True], ids=['verified-selection', 'stable-record-conflict'])
def test_direct_candidate_abandons_gate_before_request_and_never_uses_stop_receipt(monkeypatch, conflict, released_device_data):
    from vibe import restart_supervisor as supervisor

    released_device_data()
    # No real process or signal: the stop boundary sees the original role/birth
    # selection, but can take the gate and cannot borrow a storage grant.
    ui = handoff.processes.Generation(71, 'old-ui', 'ui')
    # The conflict path rediscovers on all three attempts. Advance time per read,
    # rather than imposing a separate limit on the number of clock samples.
    from itertools import count
    tick = count()
    monkeypatch.setattr(handoff, 'time', SimpleNamespace(monotonic=lambda: next(tick), sleep=lambda _: None))
    records = {'ui': ui.pid, 'service': 72 if conflict else os.getpid()}
    monkeypatch.setattr(handoff, '_role_pids', lambda: records.copy())
    monkeypatch.setattr(handoff.processes, 'recorded_pids', lambda: set(records.values()) - {os.getpid()})
    monkeypatch.setattr(handoff.processes, 'discover', lambda **_: {ui})
    monkeypatch.setattr(handoff.processes.Generation, 'exited', lambda _: False)
    monkeypatch.setattr(handoff, '_active_supervisor', lambda: None)
    # No OS lookup ever touches the synthetic pid. Other identities are real.
    proc, start = handoff.psutil.Process, runtime.process_start_token
    births = {ui.pid: ui.start, 72: '1234.5'}
    monkeypatch.setattr(handoff.psutil, 'Process', lambda pid=None: SimpleNamespace(status=lambda: 'sleeping')
                        if pid in births else proc(pid))
    monkeypatch.setattr(runtime, 'process_start_token', lambda pid: births[pid] if pid in births else start(pid))
    requested = []
    def schedule(*, trigger, scope, **_):
        with runtime.ui_start_exclusion(timeout_seconds=0), pytest.raises(handoff.DeviceNotReady):
            handoff.current_guard()
        requested.append((trigger,scope))
    monkeypatch.setattr(supervisor, 'schedule_restart', schedule)
    try:
        with handoff.storage_start() as outcome:
            if conflict:
                blocker = handoff.processes.Blocker(72, '1234.5', 'process command unreadable', 'record_conflict')
                assert outcome == handoff.PreCutDeferred('coverage_unknown', blocker)
                assert handoff.local_status()['last_observed_blocker'] == blocker.fields()
            else:
                assert outcome == handoff.PreCutDeferred('waiting_for_previous_ui', ui.blocker('awaiting_exit'))
            assert runtime.current_process_owns_service_instance()
            with pytest.raises(handoff.DeviceNotReady) as refused:
                handoff.current_guard()
            assert refused.value.last_observed_blocker == outcome.last_observed_blocker
        assert requested == ([] if conflict else [('device-storage-handoff','all')])
        assert not paths.get_sqlite_state_path().exists()
    finally:
        runtime.release_service_instance_lock()


def test_off_fresh_interpreter_never_imports_handoff_or_reads_handoff_status(tmp_path):
    # Stop the real service at database preparation, before controller startup.
    code = '''
import sys
from unittest.mock import patch
from contextlib import ExitStack
class Forbidden:
    def find_spec(self, fullname, *args):
        if fullname.startswith(('vibe.device_cutover','storage.device_evidence_','storage.device_cut_space')):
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
    from types import SimpleNamespace
    cfg = SimpleNamespace(platform='avibe', runtime=SimpleNamespace(log_level='INFO', default_cwd='.'))
    stack.enter_context(patch.object(main, 'load_config', return_value=cfg))
    stack.enter_context(patch.object(main, 'setup_logging'))
    stack.enter_context(patch.object(main, 'start_macos_session_diagnostics'))
    stack.enter_context(patch('core.managed_skills.prepare_builtin_skills'))
    stack.enter_context(patch('core.process_diagnostics.log_process_snapshot'))
    repair = stack.enter_context(patch('storage.importer.repair_sqlite_state', side_effect=Stop))
    try: main.main()
    except Stop: pass
    else: raise AssertionError('ordinary database preparation not reached')
    repair.assert_called_once_with(primary_platform='avibe', include_counts=False)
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
    env = {name: os.environ[name] for name in ('PATH', 'SYSTEMROOT', 'TMPDIR') if name in os.environ}
    env.update(HOME=str(home), USERPROFILE=str(home), AVIBE_HOME=str(home / 'instance'),
               XDG_CONFIG_HOME=str(home / 'config'), XDG_DATA_HOME=str(home / 'data'),
               XDG_STATE_HOME=str(home / 'state'), XDG_CACHE_HOME=str(home / 'cache'))
    from tests.test_device_health_release_compat import source
    tree = tmp_path / 'off-release'
    tree.mkdir()
    source('gh-v3.2.11rc6', tree)
    subprocess.run([sys.executable, '-c', code], check=True, env=env,
                   cwd=tree, timeout=30)
    assert not (home / 'instance/runtime/device-handoff.json').exists()
    assert not (home / 'instance/runtime/ui-start.lock').exists()
