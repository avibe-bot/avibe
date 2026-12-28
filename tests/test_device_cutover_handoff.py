"""Candidate storage admission; no installed service, UI, or machine-wide inventory."""
from contextlib import ExitStack, closing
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
from config.v2_config import V2Config
from core import device_channel_release
from storage import device_cutover as cut
from tests.fixtures.registry_positions import seed_empty_predecessor
from tests.fake_pid_helpers import fake_pid
from tests.fixtures.device_handoff_entry import prior_install, runtime_overlay, settle_launch_files
from tests.fixtures.device_test_helpers import (
    CHILD_READY_TIMEOUT_SECONDS,
    measure_device_boundary,
    reap_child,
    start_until_ready,
)
from vibe import device_cutover_handoff as handoff, runtime
from vibe.device_storage_state import UNUSABLE_KEY

pytestmark = pytest.mark.no_sqlite_template


@pytest.fixture(autouse=True)
def shipping_candidate(monkeypatch):
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)


def _seed_predecessor(tmp_path, released_device_data):
    cfg = V2Config.default()
    seed_empty_predecessor(paths.get_sqlite_state_path(), test_root=tmp_path)
    released_device_data()
    return cfg


def test_startup_classifies_authoritative_registry_without_creating_a_private_store(monkeypatch):
    db_path = paths.get_sqlite_state_path()
    db_path.parent.mkdir(exist_ok=True, parents=True)
    monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid()])

    def check_unusable():
        runtime.acquire_service_instance_lock()
        try:
            with measure_device_boundary(label='cutover_handoff:unusable') as timing:
                state = handoff.prepare_device_storage()
            timing.assert_within_budget(context='cutover_handoff:unusable')
            assert state.state == 'unusable'
        finally:
            runtime.release_service_instance_lock()
        assert not (db_path.parent / 'mobile').exists()
        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.execute('DELETE FROM state_meta WHERE key=?', (UNUSABLE_KEY,))

    with closing(sqlite3.connect(db_path)) as db:
        db.execute('CREATE TABLE state_meta(key TEXT PRIMARY KEY, value_json TEXT, updated_at TEXT)')
        db.execute("INSERT INTO state_meta VALUES('compatibility_epoch', '4', CURRENT_TIMESTAMP)")
        db.commit()
    # Epoch 4 without a cut receipt is unusable and must not create private storage.
    check_unusable()

    with closing(sqlite3.connect(db_path)) as db:
        db.execute(
            "INSERT INTO state_meta VALUES('device.storage.cut.v1', ?, CURRENT_TIMESTAMP)",
            (json.dumps({'phase': 'main'}),),
        )
        db.commit()
    # A bare phase string is not a valid cut receipt.
    check_unusable()

    info = db_path.stat()
    record = {'phase': 'main', 'cut': 'ab' * 16, 'main_file': [info.st_dev, info.st_ino], 'file': None}
    with closing(sqlite3.connect(db_path)) as db:
        db.execute(
            "UPDATE state_meta SET value_json=? WHERE key='device.storage.cut.v1'",
            (json.dumps(record),),
        )
        db.execute('CREATE TABLE alembic_version(version_num TEXT PRIMARY KEY)')
        db.commit()
    # A receipt without the sealed tables is not a valid partial cut.
    check_unusable()

    with closing(sqlite3.connect(db_path)) as db:
        db.execute("DELETE FROM state_meta WHERE key='compatibility_epoch'")
        db.commit()
    # A cut receipt cannot predate the epoch protocol.
    check_unusable()
    assert not (db_path.parent / 'mobile').exists()


def test_exit_between_status_and_birth_allows_same_start(tmp_path, monkeypatch, released_device_data):
    import main as service

    cfg = _seed_predecessor(tmp_path, released_device_data)
    # The script-shaped argument gets past the cheap argv filter. EOF is the
    # gate: the child cannot exit until _observe has read its live status.
    with subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()', 'main.py'],
                          stdin=subprocess.PIPE) as child:
        token = runtime.process_start_token
        def birth(pid):
            if pid == child.pid:
                child.stdin.close()
                assert child.wait(timeout=CHILD_READY_TIMEOUT_SECONDS) == 0
            return token(pid)

        monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid(), child.pid])
        monkeypatch.setattr(runtime, 'process_start_token', birth)
        try:
            with measure_device_boundary(label='cutover_handoff:exit-at-birth') as timing:
                with service._shipping_preparation() as prepare:
                    prepare(cfg)
            timing.assert_within_budget()
            assert child.returncode == 0
            assert timing.state_name == 'ready', f'exit at birth read: expected READY, got {timing.state_name}'
        finally:
            reap_child(child)
            runtime.release_service_instance_lock()


@pytest.mark.parametrize('outcome', ['readable', 'zombie', 'reused', 'reused-unreadable', 'still-unreadable',
                                    'structural', 'structural-quiet', 'environ-exit'])
def test_command_doubt_at_start(monkeypatch, released_device_data, outcome, tmp_path, caplog):
    import main as service

    marker = 'PRIVATE-census-marker@example.invalid'
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / marker))
    caplog.set_level('INFO', logger=handoff.__name__)
    quiet = outcome == 'structural-quiet'
    structural = outcome.startswith('structural')
    cfg = _seed_predecessor(tmp_path, (lambda: None) if quiet else released_device_data)
    private = paths.get_state_dir() / 'mobile' / 'mobile.sqlite3'
    before = None if quiet else private.read_bytes()
    psutil = handoff.processes.psutil
    pid = fake_pid()
    process, token = psutil.Process, runtime.process_start_token
    owner = process().username()
    reads = []
    births = []
    statuses = []

    def command():
        reads.append(time.monotonic())
        if outcome == 'environ-exit':
            return ['python', 'main.py']
        if structural:
            return ['helper', '-c', 'pass', 'main.py', marker]  # Stable argv, unresolved script argument.
        if outcome in ('readable', 'reused') and len(reads) > 1:
            return ['python', '-m', 'vibe.log_sink']
        raise psutil.AccessDenied(pid)

    def status():
        statuses.append(None)
        zombie = (outcome == 'zombie' and len(statuses) > 1) or (outcome == 'environ-exit' and len(reads) > 2)
        return psutil.STATUS_ZOMBIE if zombie else psutil.STATUS_RUNNING

    def birth(p):
        if p != pid:
            return token(p)
        births.append(None)
        return '5678.0' if outcome.startswith('reused') and len(births) > 1 else '1234.5'

    def environ():
        if outcome == 'environ-exit':
            raise psutil.AccessDenied(pid)
        return {'USER': owner, 'PRIVATE': marker}  # Read succeeded; no evidence of the home.

    if outcome == 'environ-exit':
        # Known service launch; only its home observation fails.
        monkeypatch.setattr(handoff.processes, '_role', lambda *a, **kw: 'service')
    proc = SimpleNamespace(cmdline=command, status=status, username=lambda: owner, environ=environ,
                           uids=lambda: SimpleNamespace(real=os.getuid(), effective=os.getuid()))
    monkeypatch.setattr(psutil, 'Process', lambda p=None: proc if p == pid else process(p))
    # Omission from a later pid listing is not an exit witness.
    monkeypatch.setattr(psutil, 'pids', lambda: [os.getpid()] if reads else [os.getpid(), pid])
    monkeypatch.setattr(runtime, 'process_start_token', birth)
    decisions = []
    drained = handoff._drained
    def observe_deadline(previous, deadline, **kwargs):
        began = time.monotonic()
        result = drained(previous, deadline, **kwargs)
        decisions.append((result, time.monotonic() - began))
        return result
    monkeypatch.setattr(handoff, '_drained', observe_deadline)
    try:
        with measure_device_boundary(label=f'cutover_handoff:{outcome}') as timing:
            with service._shipping_preparation() as prepare:
                prepare(cfg)
        timing.assert_within_budget()
        (clear, census_elapsed), = decisions
        ordinary_boundary = timing.boundary_elapsed - census_elapsed  # Worker spawn / storage is not settling time.
        blocked = structural or outcome.endswith('unreadable')
        assert clear is not blocked
        line, = [r.getMessage() for r in caplog.records if r.getMessage().startswith('device_storage_start ')]
        assert marker not in line and '1234.5' not in line
        if blocked:
            expected = (f'reason=entry_unresolved pid={pid} label="process main.py"' if structural else
                        f'reason=argv_unavailable pid={pid} label="process command unreadable" settle=exhausted')
            assert line.endswith(expected)
        else:
            assert 'reason=' not in line and 'pid=' not in line
        if not blocked:
            assert prepare.device_storage.state == 'ready'
            assert len(reads) == {'zombie': 1, 'environ-exit': 3}.get(outcome, 2)
        else:
            assert prepare.device_storage.state == 'waiting' and prepare.device_storage.quiet is quiet
            assert not getattr(prepare, 'device_staged_generation', None)
            if structural:
                assert len(reads) == 2  # Two argv reads in one observation; no later scan.
                assert timing.boundary_elapsed < ordinary_boundary + handoff._EXIT_SETTLE / 2
            else:
                assert len(reads) >= 2 and census_elapsed >= handoff._EXIT_SETTLE
                assert timing.boundary_elapsed < ordinary_boundary + 2 * handoff._EXIT_SETTLE
        assert runtime.current_process_owns_service_instance()
        with pytest.raises(cut.CutoverNotReady):
            handoff.current_guard()
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()
    with closing(sqlite3.connect(paths.get_sqlite_state_path().as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT 1 FROM state_meta WHERE key=?', (UNUSABLE_KEY,)).fetchone() is None
        if blocked:
            assert cut._phase(db)['phase'] == 'uninspected'
            assert not private.exists() if quiet else private.read_bytes() == before
            assert not list(private.parent.glob('baseline-*'))


def test_retirement_does_not_spend_the_exit_settle_allowance(monkeypatch):
    now, races, delays = [0.], [], []
    def sleep(dt):
        delays.append(dt)
        now[0] += dt

    service = handoff.processes.Generation(fake_pid(), '1.0', 'service')
    def scan(**_):
        if not races or (len(races) == 1 and now[0] >= 1.5):
            races.append(now[0])
            blocker = handoff.processes.Blocker(fake_pid(len(races)), '2.0', 'process command unreadable', 'argv_unavailable')
            raise handoff.processes.CoverageUnknown(blocker)
        return {service} if now[0] < 2.0 else set()

    monkeypatch.setattr(handoff, 'time', SimpleNamespace(monotonic=lambda: now[0], sleep=sleep))
    monkeypatch.setattr(handoff.processes, 'recorded_pids', set)
    monkeypatch.setattr(handoff.processes, 'discover', scan)
    assert handoff._drained({service}, deadline=8.)
    assert len(races) == 2 and races[1] - races[0] >= 1.5 and now[0] >= 2.
    assert sum(dt for dt in delays if dt < .1) < handoff._EXIT_SETTLE


@pytest.mark.parametrize('shape', ['script', 'relative', 'directory-alias', 'module', 'checkout'])
def test_prior_service_worker_outlives_released_lock_and_missing_record(monkeypatch, tmp_path, shape, released_device_data):
    # The worker owns no record when the new startup takes service.lock. Only
    # an inert test-owned process runs; no controller or listener is started.
    import main as service

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'instance'))
    cfg = _seed_predecessor(tmp_path, released_device_data)
    private = paths.get_state_dir() / 'mobile' / 'mobile.sqlite3'
    before = private.read_bytes()
    pkg = runtime_overlay(tmp_path / 'released')
    script = pkg.parent / 'main.py' if shape == 'checkout' else pkg / 'service_main.py'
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
        cwd = pkg / 'subdir'
        cwd.mkdir()
        arg = '../service_main.py'
    elif shape == 'directory-alias':
        alias = tmp_path / 'active-package'
        alias.symlink_to(pkg, target_is_directory=True)
        arg = str(alias / script.name)
    entry = ['-u', '-m', 'vibe.service_main'] if shape == 'module' else ['-BsO', '-X', 'utf8', arg]
    settle_launch_files()
    with subprocess.Popen(
        [sys.executable, *entry], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        cwd=cwd, env={**env, 'PYTHONPATH': str(root)},
    ) as child:
        try:
            assert child.stdout.readline().strip() == 'held'
            assert {g.pid for g in handoff.previous_service()} == {child.pid}
            child.stdin.write('unlock\n')
            child.stdin.flush()
            assert child.stdout.readline().strip() == 'unlocked'
            assert not handoff.previous_service()
            monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid(), child.pid])
            seen = threading.Event()
            real_discover = handoff.processes.discover

            def observed_discover(**kwargs):
                found = real_discover(**kwargs)
                if any(g.pid == child.pid and g.role == 'service' for g in found):
                    seen.set()
                return found

            monkeypatch.setattr(handoff.processes, 'discover', observed_discover)
            inspected = set()
            real_observe = handoff.processes._observe

            def scoped_observe(pid, *args, **kwargs):
                inspected.add(pid)
                return real_observe(pid, *args, **kwargs)

            monkeypatch.setattr(handoff.processes, '_observe', scoped_observe)

            def let_worker_finish():
                try:
                    assert seen.wait(timeout=CHILD_READY_TIMEOUT_SECONDS)
                    assert private.read_bytes() == before
                    assert not list(private.parent.glob('baseline-*'))
                finally:
                    # End the worker but do not reap it from this thread: reap_child
                    # swaps the process-global psutil.pids back to the host's while
                    # it waits, and the census polling on the main thread would then
                    # classify every process on the machine (another test's page
                    # server reads as unplaced and turns this start into WAITING).
                    # The outer finally reaps it once the census is over.
                    child.stdin.close()

            try:
                with ThreadPoolExecutor(1) as pool:
                    finished = pool.submit(let_worker_finish)
                    with measure_device_boundary(label=f'cutover_handoff[{shape}]:start1') as first_timing:
                        with service._shipping_preparation() as prepare:
                            prepare(cfg)
                    assert child.poll() is not None
                    finished.result(timeout=CHILD_READY_TIMEOUT_SECONDS)

                def _run_ready(attempt: int):
                    if attempt == 1:
                        return prepare, first_timing
                    if runtime.current_process_owns_service_instance():
                        runtime.release_service_instance_lock()
                    with measure_device_boundary(label=f'cutover_handoff[{shape}]:start{attempt}') as retry_timing:
                        with service._shipping_preparation() as retry_prepare:
                            retry_prepare(cfg)
                    return retry_prepare, retry_timing

                prepare, _ = start_until_ready(
                    _run_ready,
                    label=f'cutover_handoff[{shape}]',
                    registry=paths.get_sqlite_state_path(),
                    private_path=private,
                    on_budget_exhausted=lambda _p, _t, _a: runtime.release_service_instance_lock(),
                )
                assert prepare.device_storage.state == 'ready'
                assert len(prepare.device_staged_generation) == 32
                with closing(sqlite3.connect(paths.get_sqlite_state_path().as_uri() + '?mode=ro', uri=True)) as db:
                    assert cut._phase(db)['phase'] == 'paired'
                # The census only ever inspected the process this test started.
                assert inspected == {child.pid}
            finally:
                if runtime.current_process_owns_service_instance():
                    runtime.release_service_instance_lock()
        finally:
            reap_child(child)


@pytest.mark.parametrize('mode', ['rewritten', 'fresh', 'missing', 'companion', 'released-republication'])
def test_ordinary_supervisor_retires_only_published_generations(tmp_path, monkeypatch, mode, released_device_data):
    """The incumbent writers publish themselves. Stop real inert children; never start a runtime."""
    import socket
    import main as service

    from tests.fixtures.device_handoff_entry import released_publishers
    from vibe import desktop_backends, restart_supervisor as supervisor

    tree = tmp_path / 'released'
    pkg = released_publishers(tree)
    home = tmp_path / 'instance'
    monkeypatch.setenv('AVIBE_HOME', str(home))
    cfg = _seed_predecessor(tmp_path, released_device_data)
    private = paths.get_state_dir() / 'mobile' / 'mobile.sqlite3'
    before = private.read_bytes()
    repo = Path(__file__).resolve().parents[1]
    env = {k: os.environ[k] for k in ('HOME', 'PATH', 'SYSTEMROOT', 'TMPDIR') if k in os.environ}
    env.update(AVIBE_HOME=str(home), PYTHONPATH=os.pathsep.join(map(str, (tree, repo))), PYTHONDONTWRITEBYTECODE='1')
    # Age only a distinct retiring generation's installation. Never wait between
    # installing the published targets and launching them or after rewriting them.
    survivor_tree = tmp_path / 'retiring'
    if mode == 'rewritten':
        prior = prior_install(survivor_tree)
        (prior / '__init__.py').write_text('')
        (prior / 'ui_server.py').write_text('import sys\ndef run_ui_server():\n print("retiring",flush=True)\n sys.stdin.readline()\n')
        settle_launch_files()
    service_entry = tree / 'main.py' if mode != 'fresh' else pkg / 'service_main.py'
    service_entry.write_text('from vibe import runtime\nimport sys\nruntime.acquire_service_instance_lock()\n'
                             'print("held", flush=True)\nsys.stdin.readline()\n')
    ui_entry = pkg / 'ui_server.py'
    ui_entry.write_text('from vibe import runtime\nimport errno,socket,sys\n'
                        'def run_ui_server(host, port):\n'
                        + ('    assert sys.stdin.readline() == "published\\n"\n' if mode == 'released-republication' else '')
                        + '    with socket.socket() as s:\n'
                        '        try:\n'
                        '            s.bind((host,port))\n'
                        '            s.listen()\n'
                        '        except OSError as exc:\n'
                        '            if exc.errno == errno.EADDRINUSE:\n'
                        '                print("addr-in-use",flush=True)\n'
                        '                return\n'
                        '            raise\n'
                        '        runtime.register_ui_start()\n'
                        '        print("listening",flush=True)\n'
                        '        sys.stdin.readline()\n')
    with ExitStack() as stack:
        def spawn(argv, expected, cwd=tree):
            child = stack.enter_context(subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE,
                                                        stdout=subprocess.PIPE, text=True))
            stack.callback(reap_child, child)
            assert child.stdout.readline().strip() == expected
            return child
        survivor = (spawn([sys.executable, '-c', 'from vibe.ui_server import run_ui_server; run_ui_server()'],
                          'retiring', survivor_tree) if mode == 'rewritten' else None)
        service_child = spawn([sys.executable, str(service_entry)], 'held')
        parent_record = None

        def newer_launcher(child):
            nonlocal parent_record
            path = paths.get_runtime_ui_pid_path()
            runtime._write_runtime_pid(path, child.pid)
            parent_record = runtime._RuntimePidRecord.read(path)
            assert parent_record.start_token == runtime.process_start_token(child.pid)
            child.stdin.write('published\n')
            child.stdin.flush()

        ui = None
        for _ in range(5):
            with socket.socket() as reservation:
                reservation.bind(('127.0.0.1', 0))
                port = reservation.getsockname()[1]
            parent_record = None
            candidate_ui = stack.enter_context(
                subprocess.Popen(
                    runtime.ui_server_argv(sys.executable, '127.0.0.1', port),
                    cwd=tree, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                )
            )
            stack.callback(reap_child, candidate_ui)
            if mode == 'released-republication':
                newer_launcher(candidate_ui)
            line = candidate_ui.stdout.readline().strip()
            if line == 'listening':
                ui = candidate_ui
                break
            assert line == 'addr-in-use', f'unexpected ui child output: {line!r}'
            reap_child(candidate_ui)
            ui_pid_path = paths.get_runtime_ui_pid_path()
            ui_pid_path.unlink(missing_ok=True)
            ui_pid_path.with_suffix('.pid.json').unlink(missing_ok=True)
        assert ui is not None, 'ui child hit EADDRINUSE on every port attempt'
        if mode == 'fresh':
            # A supervisor need not be the page server's parent. No elevated
            # helper, health request or global socket inventory can stand in.
            subprocess.run([sys.executable, '-c',
                            'import psutil,sys; from vibe.device_cutover_processes import owns_released_ui_endpoint; '
                            'p=psutil.Process(int(sys.argv[1])); assert owns_released_ui_endpoint(p,p.cmdline())', str(ui.pid)],
                           cwd=repo, env={**env, 'PYTHONPATH': str(repo)}, check=True, timeout=10)
        roles = {
            'service': runtime._RuntimePidRecord.read(paths.get_runtime_pid_path()),
            'ui': runtime._RuntimePidRecord.read(paths.get_runtime_ui_pid_path()),
        }
        assert (roles['service'].pid, roles['ui'].pid) == (service_child.pid, ui.pid)
        assert all(r.start_token is None for r in roles.values())
        if parent_record:
            current = roles['ui']
            assert current.pid == parent_record.pid and current.stamp != parent_record.stamp
            assert json.loads(current.path.with_suffix('.pid.json').read_text()) == [
                {'pid': ui.pid, 'stamp': parent_record.stamp, 'start_token': parent_record.start_token}]
        else:
            assert all(not r.path.with_suffix('.pid.json').exists() for r in roles.values())
        births = {r.pid: runtime.process_start_token(r.pid) for r in roles.values()}
        assert handoff.previous_service() == {handoff.processes.Generation(service_child.pid, births[service_child.pid], 'service')}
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
        children = [service_child.pid, ui.pid] + ([survivor.pid] if survivor else [])
        monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid(), *children])
        monkeypatch.setattr(runtime, 'extra_service_process_pids', lambda **_: [])
        with pytest.raises(handoff.processes.CoverageUnknown):
            handoff.processes.discover(recorded=set(children), retained=set())
        real_stop = runtime.stop_pid
        stopped = set()

        def own_stop(pid, *args, process=None, **kw):
            assert pid in births
            if (fd := kw.get('pidfd')) is not None:
                assert sys.platform == 'linux' and pid == service_child.pid
                assert f'Pid:\t{pid}' in Path(f'/proc/self/fdinfo/{fd}').read_text().splitlines()
            else:
                assert process is not None and process.pid == pid
            assert runtime.process_start_token(pid) == births[pid]
            stopped.add(pid)
            return real_stop(pid, *args, process=process, **kw)

        monkeypatch.setattr(runtime, 'stop_pid', own_stop)
        monkeypatch.setattr(supervisor, '_carry_desktop_identity', lambda: 'test')
        monkeypatch.setattr(supervisor, 'desktop_caller_provenance', frozenset)
        monkeypatch.setattr(desktop_backends, 'reap_abandoned_desktop_backend_installs', lambda *_: True)

        class Restarted(BaseException):
            pass

        def candidate(**_):
            assert set(births) == stopped and all(c.wait(timeout=CHILD_READY_TIMEOUT_SECONDS) is not None for c in (service_child, ui))
            if survivor:
                assert survivor.poll() is None
            else:
                another = spawn([sys.executable, '-c', 'from vibe.ui_server import run_ui_server; '
                                 'import sys; print("pending", flush=True); sys.stdin.readline(); sys.exit(); run_ui_server()'], 'pending')
                children.append(another.pid)
            try:
                with measure_device_boundary(label=f'cutover_handoff[{mode}]:candidate') as timing:
                    with service._shipping_preparation() as prepare:
                        prepare(cfg)
                timing.assert_within_budget(context=f'cutover_handoff[{mode}]:candidate')
                assert prepare.device_storage.state == 'waiting'
                assert not getattr(prepare, 'device_staged_generation', None)
                assert private.read_bytes() == before
                assert not list(private.parent.glob('baseline-*'))
            finally:
                if runtime.current_process_owns_service_instance():
                    runtime.release_service_instance_lock()
            raise Restarted

        monkeypatch.setattr(supervisor, '_start_runtime_processes', candidate)
        paths.get_logs_dir().mkdir(parents=True, exist_ok=True)
        with pytest.raises(Restarted):
            supervisor._run_restart_job(job_id='published-stop', delay_seconds=0, vibe_path=None, trigger='test')


@pytest.mark.parametrize('kind', ['stale-editor', 'listening-editor', 'service-child', 'other-unknown', 'birth-mismatch'])
def test_stop_refuses_unwitnessed_or_conflicting_publication(tmp_path, monkeypatch, kind):
    """A decimal PID is not a role, even if the editor listens or a service launched it."""
    from tests.fixtures.device_handoff_entry import released_publishers

    tree = tmp_path / 'released'
    pkg = released_publishers(tree)
    home = tmp_path / 'instance'
    monkeypatch.setenv('AVIBE_HOME', str(home))
    repo = Path(__file__).resolve().parents[1]
    env = {k: os.environ[k] for k in ('HOME', 'PATH', 'SYSTEMROOT', 'TMPDIR') if k in os.environ}
    env.update(AVIBE_HOME=str(home), PYTHONPATH=os.pathsep.join(map(str, (tree, repo))), PYTHONDONTWRITEBYTECODE='1')
    editor = tree / 'editor.py'
    editor.write_text('import os,socket,sys\ns=socket.socket()\n'
                      + ('' if kind == 'stale-editor' else 's.bind(("127.0.0.1",0)); s.listen()\n')
                      + 'print(os.getpid(),flush=True); sys.stdin.readline()\n')
    entry = tree / 'main.py'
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
            stack.callback(reap_child, child)
            return child
        service = spawn([sys.executable, str(entry)])
        message = service.stdout.readline().strip()
        if kind == 'service-child':
            pid = int(message)
            assert handoff.processes.psutil.Process(pid).ppid() == service.pid
        else:
            assert message == 'held'
            if kind == 'birth-mismatch':
                pid = service.pid
            else:
                args = ([sys.executable, '-c', 'from vibe.ui_server import run_ui_server; run_ui_server()']
                        if kind == 'other-unknown' else [sys.executable, str(editor)])
                if kind == 'other-unknown':
                    (pkg / 'ui_server.py').write_text('import os,sys\ndef run_ui_server():\n print(os.getpid(),flush=True); sys.stdin.readline()\n')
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
        monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid(), service.pid, pid])
        monkeypatch.setattr(runtime, 'stop_pid', lambda *a, **kw: pytest.fail('stop must not signal an unwitnessed or conflicting target'))
        if kind == 'birth-mismatch':
            runtime.stop_service()
        elif kind == 'other-unknown':
            with pytest.raises(handoff.processes.CoverageUnknown) as refused:
                handoff.processes.discover(retained=handoff.previous_service(), recorded=handoff.processes.recorded_pids())
            assert refused.value.blocker.pid == pid and refused.value.blocker.start == live
        else:
            runtime.stop_process(paths.get_runtime_ui_pid_path())
        assert handoff.processes.psutil.Process(pid).is_running() and service.poll() is None
