"""Owning startup consumers; use only test-owned files and processes, no listener."""
import asyncio
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from config import paths
from core import device_channel_release
from tests.fixtures.device_handoff_entry import fixture_birth, prior_install, runtime_overlay, settle_launch_files
from vibe import device_cutover_handoff as handoff, runtime

pytestmark = pytest.mark.no_sqlite_template


@pytest.mark.parametrize('flags,role', [
    (['-EusB', '-W', 'ignore', '-X', 'utf8', '-m', 'vibe.service_main'], 'service'),
    (['-sXutf8', '-c', 'from vibe.ui_server import run_ui_server; run_ui_server()'], 'ui'),
    (['main.py'], 'service'),  # Docker full, relative to the released working directory.
    (['-mvibe.service_main'], 'service'),
    (['-Im', 'vibe.service_main'], 'unknown'),  # Isolated: cwd is not an import root.
    (['-Bmvibe.service_main'], 'service'),
    (['-Im', 'main'], 'unknown'),
    (['-Bc\nfrom vibe.ui_server import run_ui_server\nrun_ui_server()'], 'ui'),
    (['-c', '\nfrom vibe.ui_server import run_ui_server\nrun_ui_server()\n'], 'ui'),
    (['-future', 'operand', '-m', 'vibe.service_main'], 'unknown'),
    (['-m', 'unrelated', '-m', 'vibe.service_main'], 'unknown'),
    (['tool.py', '-c', 'from vibe.ui_server import run_ui_server; run_ui_server()'], 'unknown'),
    (['/absolute/tool.py', '-c', 'from vibe.ui_server import run_ui_server; run_ui_server()'], 'unknown'),
    ([], None), (['-'], None), (['-m'], None), (['-c'], None),
    (['-c', 'pass', 'service_main.py'], 'unknown'),
])
def test_entry_boundary(flags, role, tmp_path, monkeypatch):
    pkg = prior_install(tmp_path)
    for name in ('__init__.py', 'service_main.py', 'ui_server.py'):
        (pkg/name).touch()
    (tmp_path/'tool.py').touch()
    (tmp_path/'main.py').touch()
    # This is a synthetic observation, not the candidate's interpreter state.
    proc = SimpleNamespace(pid=os.getpid(), cwd=lambda: str(tmp_path), environ=lambda: {},
                           create_time=fixture_birth)
    monkeypatch.chdir(tmp_path)  # /proc/<pid>/cwd on Linux must agree.
    flags = [str(tmp_path/'tool.py') if arg == '/absolute/tool.py' else arg for arg in flags]
    assert handoff.processes._role(proc, ['python', *flags]) == role


def test_dangling_registry_refusal_preserves_evidence_and_off_creates_only_the_target(tmp_path, monkeypatch):
    import main

    path = paths.get_sqlite_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    target = tmp_path/'volume'/'registry.sqlite'
    target.parent.mkdir()
    path.symlink_to(target)
    link_before = path.lstat()
    # This test exercises the protected-home refusal. Without protected data
    # the same spelling must follow the released preparation instead.
    private = path.parent / 'mobile' / 'mobile.sqlite3'
    private.parent.mkdir(mode=0o700)
    private.write_bytes(b'unreadable released store')
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    monkeypatch.setattr(handoff.processes, 'discover', lambda **_: pytest.fail('dangling link reached census'))
    journal = target.with_name(target.name+'-journal')
    for evidence in (False, True):
        if evidence:
            journal.write_bytes(b'test-owned recovery evidence')
            before = journal.stat()
        try:
            with pytest.raises(handoff.InvalidCutoverState, match='link target is missing'), main._shipping_preparation():
                pytest.fail('dangling registry admitted preparation')
            status = handoff.local_status()
            assert status['start_result'] == {'reason': 'registry_link_target_missing', 'path': str(path)}
        finally:
            runtime.release_service_instance_lock(verify_owner=True)
        assert path.readlink() == target and path.lstat().st_ino == link_before.st_ino
        assert set(target.parent.iterdir()) == ({journal} if evidence else set())
        if evidence:
            assert journal.stat().st_mtime_ns == before.st_mtime_ns
            assert journal.read_bytes() == b'test-owned recovery evidence'
    journal.unlink()  # End this test-owned evidence fixture before exercising OFF.
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', False)
    from core import managed_skills, process_diagnostics
    monkeypatch.setattr(main, 'observe_service_startup', lambda: None)
    monkeypatch.setattr(main, 'raise_open_file_limit', lambda: None)
    monkeypatch.setattr(main, 'setup_logging', lambda *_: None)
    monkeypatch.setattr(main, 'shutdown_service_logging', lambda: None)
    monkeypatch.setattr(main, 'start_macos_session_diagnostics', lambda *_: None)
    monkeypatch.setattr(process_diagnostics, 'log_process_snapshot', lambda *_: None)
    monkeypatch.setattr(managed_skills, 'prepare_builtin_skills', lambda: None)
    monkeypatch.setattr(main, 'load_config', lambda: SimpleNamespace(platform='avibe', runtime=SimpleNamespace(
        default_cwd=str(tmp_path), log_level='INFO')))
    monkeypatch.setattr(main, '_shipping_preparation', lambda: pytest.fail('OFF entered handoff'))
    class Prepared(BaseException):
        pass
    ordinary = main.prepare_sqlite_state
    def prepare(config):
        assert ordinary(config).db_path == target
        raise Prepared  # Stop before controller, background workers, or a listener.
    monkeypatch.setattr(main, 'prepare_sqlite_state', prepare)
    with pytest.raises(Prepared):
        main.main()
    assert path.readlink() == target and path.lstat().st_ino == link_before.st_ino
    with closing(sqlite3.connect(target.as_uri()+'?mode=ro', uri=True)) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchone()[0]


def test_zero_byte_registry_starts_without_census_or_hold(tmp_path, monkeypatch):
    import main
    from vibe.device_update_hold import update_hold

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'zero'))
    path = paths.get_sqlite_state_path()
    path.parent.mkdir(parents=True)
    path.touch()
    inode = path.stat().st_ino
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    monkeypatch.setattr(handoff.processes, 'discover', lambda **_: pytest.fail('unexpected census'))
    try:
        with main._shipping_preparation() as prepare:
            assert prepare(SimpleNamespace(platform='avibe')).db_path == path
        assert handoff.cut_state() == 'paired' and path.stat().st_ino == inode
        assert not handoff._status_path().exists() and update_hold() is None
    finally:
        runtime.release_service_instance_lock(verify_owner=True)


@pytest.mark.parametrize('suffix', ['-journal', '-wal', '-shm', 'dangling-link'])
def test_missing_registry_and_unattributed_sidecar_start_as_off(monkeypatch, tmp_path, suffix):
    import main
    from vibe.device_update_hold import update_hold

    outcomes = []
    for shipping in (False, True):
        monkeypatch.setenv('AVIBE_HOME', str(tmp_path / str(shipping)))
        path = paths.get_sqlite_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        companion = path.with_name(path.name + suffix)
        if suffix == 'dangling-link':
            target = path.with_name('selected.sqlite')
            path.symlink_to(target)
        else:
            target = path
            companion.write_bytes(b'test-owned recovery evidence')
        monkeypatch.setattr(device_channel_release, 'SHIPS_V1', shipping)
        monkeypatch.setattr(handoff.processes, 'discover', lambda **_: pytest.fail('unexpected census'))
        config = SimpleNamespace(platform='avibe')
        if shipping:
            try:
                with main._shipping_preparation() as prepare:
                    assert prepare(config).db_path == target
            finally:
                runtime.release_service_instance_lock(verify_owner=True)
        else:
            assert main.prepare_sqlite_state(config).db_path == target
        assert not handoff._status_path().exists() and update_hold() is None
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261201_0106',)]
        outcomes.append(companion.read_bytes() if companion.exists() else None)
    assert outcomes[1] == outcomes[0]


def test_missing_main_with_released_health_rows_preserves_store_and_refuses(tmp_path, monkeypatch):
    import main
    from tests.test_device_legacy_cut import released_home
    from vibe.device_update_hold import update_hold

    released_home(tmp_path, 'v3.2.10', monkeypatch, 'released_health_phone.py', 'pair')
    path = paths.get_sqlite_state_path()
    private = path.parent / 'mobile' / 'mobile.sqlite3'
    with closing(sqlite3.connect(private.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT 1 FROM devices').fetchone()
        assert db.execute('SELECT 1 FROM health_days').fetchone()
    path.rename(tmp_path / 'saved-main.sqlite')
    companion = path.with_name(path.name + '-journal')
    companion.write_bytes(b'test-owned recovery evidence')
    before = private.stat().st_ino, private.read_bytes()
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    monkeypatch.setattr(handoff.processes, 'discover', lambda **_: pytest.fail('unexpected census'))
    try:
        with pytest.raises(handoff.InvalidCutoverState, match='recovery files'), main._shipping_preparation():
            pytest.fail('protected home reached ordinary preparation')
        assert handoff.local_status()['start_result'] == {'reason': 'registry_recovery_files_present', 'path': str(path)}
        assert update_hold()['reason'] == 'registry_recovery_files_present'
    finally:
        runtime.release_service_instance_lock(verify_owner=True)
    assert not path.exists() and companion.read_bytes() == b'test-owned recovery evidence'
    assert (private.stat().st_ino, private.read_bytes()) == before


@pytest.mark.parametrize('empty_main,suffix', [(False, '-journal'), (False, '-wal'), (True, '-shm'), (True, '-journal'), (True, '-wal')])
def test_recovery_files_refuse_before_config_or_census(tmp_path, monkeypatch, empty_main, suffix):
    import main

    path = paths.get_sqlite_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if empty_main:
        path.touch()
    companion = path.with_name(path.name + suffix)
    companion.write_bytes(b'recovery evidence')
    if not empty_main:
        # The released private store cannot be read; the missing registry
        # therefore retains its refusal. Zero-byte main is independently protected.
        private = path.parent / 'mobile' / 'mobile.sqlite3'
        private.parent.mkdir(mode=0o700)
        private.write_bytes(b'unreadable Health store')
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    monkeypatch.setattr(handoff.processes, 'discover', lambda **_: pytest.fail('unattributed sidecars reached census'))
    try:
        with pytest.raises(handoff.InvalidCutoverState, match='recovery files'), main._shipping_preparation():
            pytest.fail('unattributed recovery evidence reached config')
        status = handoff.local_status()
        assert status['start_result'] == {'reason': 'registry_recovery_files_present', 'path': str(path)}
    finally:
        runtime.release_service_instance_lock(verify_owner=True)
    assert path.exists() == empty_main and companion.read_bytes() == b'recovery evidence'


def test_unreadable_main_without_device_data_matches_off(tmp_path, monkeypatch):
    import main
    from vibe.device_update_hold import update_hold

    failures = []
    for shipping in (False, True):
        monkeypatch.setenv('AVIBE_HOME', str(tmp_path / str(shipping)))
        path = paths.get_sqlite_state_path()
        path.parent.mkdir(parents=True)
        data = b'not a SQLite registry' * 50
        path.write_bytes(data)
        monkeypatch.setattr(device_channel_release, 'SHIPS_V1', shipping)
        monkeypatch.setattr(handoff.processes, 'discover', lambda **_: pytest.fail('unexpected census'))
        with pytest.raises(Exception) as failure:
            if shipping:
                try:
                    with main._shipping_preparation() as prepare:
                        prepare(SimpleNamespace(platform='avibe'))
                finally:
                    runtime.release_service_instance_lock(verify_owner=True)
            else:
                main.prepare_sqlite_state(SimpleNamespace(platform='avibe'))
        failures.append((type(failure.value), str(failure.value)))
        assert path.read_bytes() == data and not handoff._status_path().exists() and update_hold() is None
    assert failures[0] == failures[1]


@pytest.mark.parametrize('release_during_read', [True, False], ids=['400ms-holder', 'ordinary-timeout'])
def test_exclusive_registry_holder_is_contention_not_a_phase(tmp_path, monkeypatch, release_during_read):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    import time
    import main

    config = SimpleNamespace(platform='avibe')
    path = main.prepare_sqlite_state(config).db_path
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    def incomplete(**_):
        raise handoff.processes.CoverageUnknown
    monkeypatch.setattr(handoff.processes, 'discover', incomplete)
    # Synchronize with the actual read, not candidate setup time.
    entered, locked, done = threading.Event(), threading.Event(), threading.Event()
    read = handoff._read_cut_state
    def observed(**kw):
        entered.set()
        return read(**kw)
    monkeypatch.setattr(handoff, '_read_cut_state', observed)
    def holder():
        with closing(sqlite3.connect(path)) as db:
            db.execute('PRAGMA journal_mode=DELETE')
            db.execute('BEGIN EXCLUSIVE')
            locked.set()
            assert entered.wait(10)
            if release_during_read:
                time.sleep(0.4)
            else:
                assert done.wait(10)
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(holder)
        try:
            assert locked.wait(5)
            if release_during_read:
                with main._shipping_preparation() as prepare:
                    assert prepare(config).db_path == path
            else:
                start = time.monotonic()
                with pytest.raises(sqlite3.OperationalError, match='database is locked'), main._shipping_preparation():
                    pytest.fail('locked registry admitted preparation')
                assert time.monotonic() - start >= 4.8
                from vibe.device_update_hold import update_hold
                assert not handoff._status_path().exists() and update_hold() is None
        finally:
            done.set()
            runtime.release_service_instance_lock(verify_owner=True)
        pending.result(timeout=5)


@pytest.mark.parametrize('phase,bad_receipt', [('predecessor', False), ('paired', False), ('paired', True), ('predecessor', True)])
def test_unguarded_registry_reread_reports_contention_after_exit(tmp_path, monkeypatch, phase, bad_receipt):
    """At the second read the previously observed phase does not establish availability."""
    import time

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'instance'))
    path = paths.get_sqlite_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    code = '''
import sqlite3, sys
from storage.device_cutover_admission import CutoverBusy
from vibe import runtime, device_cutover_handoff as h
runtime.acquire_service_instance_lock()
try:
    try:
        h._unguarded(sys.argv[1], 'coverage_unknown')
    except (sqlite3.OperationalError, CutoverBusy) as exc:
        if sys.argv[1] == 'paired':
            assert isinstance(exc, CutoverBusy) and isinstance(exc.__cause__, sqlite3.OperationalError)
        else:
            assert isinstance(exc, sqlite3.OperationalError)
    else:
        raise AssertionError('returned an outcome for a locked registry')
finally:
    runtime.release_service_instance_lock()
'''
    if bad_receipt:
        handoff._status_path().mkdir(parents=True)
    with closing(sqlite3.connect(path)) as holder:
        holder.execute('CREATE TABLE marker(x)')
        holder.execute('BEGIN EXCLUSIVE')
        started = time.time()
        with subprocess.Popen([sys.executable, '-c', code, phase], cwd=Path(__file__).resolve().parents[1]) as child:
            birth = runtime.process_start_token(child.pid)
            assert birth is not None and child.wait(timeout=30) == 0
        expected = None if bad_receipt else {'reason': 'registry_busy'}
        assert handoff.refused_start_result(pid=child.pid, writer_start=birth, since=started) == expected
        if bad_receipt:
            assert handoff._status_path().is_dir()
        assert not (path.parent / 'mobile').exists()


def test_pre_stop_registry_failure_belongs_to_supervisor_not_an_unlaunched_child(tmp_path, monkeypatch):
    from vibe import restart_supervisor as supervisor

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'instance'))
    paths.ensure_data_dirs()
    path = paths.get_sqlite_state_path()
    path.write_bytes(b'not a SQLite registry' * 50)
    handoff._status('registry_busy')
    receipt = handoff._status_path()
    before = (receipt.read_bytes(), receipt.stat().st_mtime_ns, path.read_bytes())
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)  # supervisor branch, not release proof
    def forbidden(*args, **kwargs):
        pytest.fail('supervisor reached runtime stop or launch after failed pre-stop check')
    monkeypatch.setattr(supervisor, '_stop_runtime_for_restart', forbidden)
    monkeypatch.setattr(supervisor, '_start_runtime_processes', forbidden)
    rc = supervisor._run_restart_job(job_id='prestop-registry', delay_seconds=0, vibe_path=None, trigger='test')
    status = runtime.read_json(runtime.get_restart_status_path())
    assert rc == 3 and status['ok'] is False and status['state'] == 'failed'
    assert status['job_id'] == 'prestop-registry' and status['new_pid'] is None
    # The supervisor owns both records: actionable status, technical cause in
    # the job log. Neither may be attributed to a service that never launched.
    assert str(path) in status['error']
    assert 'device storage startup check failed' in Path(status['log_path']).read_text()
    assert (receipt.read_bytes(), receipt.stat().st_mtime_ns, path.read_bytes()) == before


def test_starter_can_read_only_its_exited_childs_refusal(tmp_path, monkeypatch):
    import time

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'instance'))
    path = paths.get_sqlite_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(tmp_path / 'absent')
    private = path.parent / 'mobile' / 'mobile.sqlite3'
    private.parent.mkdir(mode=0o700)
    private.write_bytes(b'unreadable released store')
    code = '''
from core import device_channel_release
from vibe import runtime, device_cutover_handoff as h
import main
device_channel_release.SHIPS_V1 = True  # inherited handoff test only, not release proof
try:
    with main._shipping_preparation():
        raise AssertionError('entered startup')
except h.InvalidCutoverState:
    raise SystemExit(23)
finally:
    runtime.release_service_instance_lock()
'''
    started = time.time()
    with subprocess.Popen([sys.executable, '-c', code], cwd=Path(__file__).resolve().parents[1]) as child:
        birth = runtime.process_start_token(child.pid)
        assert birth is not None
        assert child.wait(timeout=20) == 23
    expected = {'reason': 'registry_link_target_missing', 'path': str(path)}
    assert handoff.local_status()['start_result'] == expected
    assert handoff.refused_start_result(pid=child.pid, writer_start=birth, since=started) == expected
    assert handoff.refused_start_result(pid=child.pid, writer_start='1234.5', since=started) is None
    assert handoff.refused_start_result(pid=os.getpid(), writer_start=birth, since=started) is None
    assert handoff.refused_start_result(pid=child.pid, writer_start=birth, since=time.time()) is None


@pytest.mark.skipif(os.name != 'posix', reason='POSIX receipt ownership and open flags')
@pytest.mark.parametrize('shape', ['symlink', 'hardlink', 'public-mode', 'oversized', 'fifo'])
def test_local_refusal_reader_rejects_nonprivate_or_nonregular_receipt(tmp_path, monkeypatch, shape):
    import time

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'instance'))
    since = time.time()
    birth = runtime.process_start_token(os.getpid())
    handoff._status('registry_phase_unknown')
    path = handoff._status_path()
    def read():
        return handoff.refused_start_result(pid=os.getpid(), writer_start=birth, since=since)
    assert read() == {'reason': 'registry_phase_unknown'}
    if shape == 'public-mode':
        path.chmod(0o644)
    elif shape == 'oversized':
        # Valid JSON with trailing whitespace: only the size rule rejects it.
        with path.open('ab') as stream:
            stream.write(b' ' * 4097)
    elif shape == 'hardlink':
        os.link(path, tmp_path / 'second-name')
    elif shape == 'symlink':
        other = path.rename(tmp_path / 'retained-receipt')
        path.symlink_to(other)
    else:
        path.unlink()
        os.mkfifo(path, 0o600)
        # A test regression must fail rather than wait for a FIFO peer.
        real_open = os.open
        def no_blocking_open(name, flags, *args, **kwargs):
            if os.fspath(name) == os.fspath(path):
                assert flags & os.O_NONBLOCK
            return real_open(name, flags, *args, **kwargs)
        monkeypatch.setattr(os, 'open', no_blocking_open)
    assert read() is None


def test_locked_read_retries_only_within_one_budget(monkeypatch):
    # SQLITE_LOCKED may return before SQLite spends the BUSY timeout. Preserve
    # the original error and don't restart a full timeout on every attempt.
    clock, budgets = [0.0], []
    error = sqlite3.OperationalError('database table is locked')
    def locked(*, timeout):
        budgets.append(timeout)
        clock[0] += 1
        raise error
    monkeypatch.setattr(handoff, 'time', SimpleNamespace(monotonic=lambda: clock[0],
                        sleep=lambda n: clock.__setitem__(0, clock[0]+n)))
    monkeypatch.setattr(handoff, '_read_cut_state', locked)
    with pytest.raises(sqlite3.OperationalError) as caught:
        handoff._startup_phase()
    assert caught.value is error and len(budgets) == 5
    assert budgets[0] == 5 and all(a > b for a, b in zip(budgets, budgets[1:]))


@pytest.mark.parametrize('phase', ['hot-journal', 'initial'])
def test_drained_registry_refusal_survives_child_exit(tmp_path, monkeypatch, phase, released_device_data):
    import time
    from tests.test_migration_space import _crashed_database, protected_bytes

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'instance'))
    path = _crashed_database(tmp_path, wal=False) if phase == 'hot-journal' else paths.get_sqlite_state_path()
    if phase == 'initial':
        released_device_data(path)
    path.parent.mkdir(exist_ok=True, parents=True)
    before = protected_bytes(path)
    code = '''
import os, sys
from pathlib import Path
from config import paths
from storage import migration_space, migrations
from types import SimpleNamespace
from vibe import device_cutover_handoff as h, runtime
phase, path = sys.argv[1], Path(sys.argv[2])
paths.get_sqlite_state_path = lambda: path
h.processes.psutil.pids = lambda: [os.getpid()]
from core import device_channel_release
device_channel_release.SHIPS_V1 = True  # inherited handoff contract, not switched-release evidence
if phase == 'hot-journal':
    assert h.cut_state() == 'registry_recovery'
    migration_space.shutil.disk_usage = lambda _: SimpleNamespace(free=1)
    expected = migration_space.InsufficientMigrationSpaceError
else:
    assert h.cut_state() == 'initial'
    expected = PermissionError
    def refuse_stage(staged, **kwargs):
        assert staged.parent.parent == path.parent and staged.parent.name.startswith('.handoff-')
        raise PermissionError('cannot write staged registry')
    migrations.run_migrations = refuse_stage
try:
    with h.storage_start():
        raise AssertionError('failed registry operation admitted service startup')
except expected:
    pass
finally:
    runtime.release_service_instance_lock()
'''
    since = time.time()
    with subprocess.Popen([sys.executable, '-c', code, phase, str(path)], cwd=Path(__file__).resolve().parents[1]) as child:
        birth = runtime.process_start_token(child.pid)
        assert birth is not None and child.wait(timeout=30) == 0
    assert handoff.refused_start_result(pid=child.pid, writer_start=birth, since=since) == {'reason': 'registry_phase_unknown'}
    assert protected_bytes(path) == before
    assert not list(path.parent.glob('.handoff-*'))


def test_hot_registry_with_incomplete_coverage_is_not_pre_cut_or_partial(tmp_path, monkeypatch):
    import main
    from tests.test_migration_space import _crashed_database, protected_bytes

    crashed = _crashed_database(tmp_path, wal=False)
    monkeypatch.setattr(paths, 'get_sqlite_state_path', lambda: crashed)
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    def incomplete(**_):
        raise handoff.processes.CoverageUnknown
    monkeypatch.setattr(handoff.processes, 'discover', incomplete)
    before = protected_bytes(crashed)
    assert handoff.cut_state() == 'registry_recovery'
    try:
        with pytest.raises(handoff.InvalidCutoverState), main._shipping_preparation():
            pytest.fail('a hot journal admitted ordinary preparation')
        assert handoff.local_status()['reason'] == 'registry_phase_unknown'
        assert protected_bytes(crashed) == before
    finally:
        runtime.release_service_instance_lock()


def test_deferred_first_create_death_resumes_real_preparation_in_place(tmp_path, monkeypatch, released_device_data):
    import main
    from tests.test_device_health_release_compat import phone_env

    home = tmp_path/'first-create'
    home.mkdir()
    env = phone_env(home)
    monkeypatch.setenv('AVIBE_HOME', env['AVIBE_HOME'])
    released_device_data()
    code = '''
from types import SimpleNamespace
import os, main
from sqlalchemy import event
from sqlalchemy.engine import Engine
from core import device_channel_release
from vibe import device_cutover_handoff as h
device_channel_release.SHIPS_V1 = True
def incomplete(**_): raise h.processes.CoverageUnknown
h.processes.discover = incomplete
@event.listens_for(Engine, 'after_cursor_execute')
def die(conn, cursor, sql, *rest):
    if sql.lstrip().upper().startswith('CREATE TABLE'):
        os._exit(71)
with main._shipping_preparation() as prepare:
    prepare(SimpleNamespace(platform='avibe'))
'''
    result = subprocess.run([sys.executable, '-c', code], env=env, cwd=Path(__file__).resolve().parents[1], timeout=30)
    assert result.returncode == 71
    path = paths.get_sqlite_state_path()
    before = path.stat()
    assert before.st_size > 0
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == []
    assert handoff.cut_state() == 'uninitialized'
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    monkeypatch.setattr(handoff.processes, 'discover', lambda **_: pytest.fail('not a cut admission'))
    try:
        with main._shipping_preparation() as prepare:
            assert prepare(SimpleNamespace(platform='avibe')).db_path == path
        assert os.path.samestat(before, path.stat())
        assert handoff.cut_state() == 'predecessor'
    finally:
        runtime.release_service_instance_lock()


@pytest.mark.parametrize('when', ['in-census', 'before-repair', 'after-repair'])
def test_lost_physical_service_lock_refuses_start_and_preserves_successor(monkeypatch, when, released_device_data):
    import main

    released_device_data()
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    lock = runtime.get_service_lock_path()
    pid = paths.get_runtime_pid_path()
    def replace():
        lock.rename(lock.with_suffix('.displaced'))
        lock.write_text('successor-generation')
        pid.write_text('900001')
    def incomplete(**_):
        if when == 'in-census':
            replace()
        raise handoff.processes.CoverageUnknown
    monkeypatch.setattr(handoff.processes, 'discover', incomplete)
    def repair(_):
        assert when == 'after-repair'
        replace()
    monkeypatch.setattr(main, 'prepare_sqlite_state', repair)
    try:
        with pytest.raises(runtime.ServiceAlreadyRunningError), main._shipping_preparation() as prepare:
            if when == 'before-repair':
                replace()
            prepare(SimpleNamespace(platform='avibe'))
        assert not runtime.current_process_owns_service_instance()
    finally:
        runtime.release_service_instance_lock(verify_owner=True)
    assert pid.read_text() == '900001' and lock.read_text() == 'successor-generation'
    assert not paths.get_sqlite_state_path().exists()


def test_busy_installer_does_not_seed_or_hold_up_deferred_service(monkeypatch, released_device_data):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    from vibe import restart_supervisor as supervisor, upgrade

    released_device_data()
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    old = handoff.processes.Generation(700000, 'released', 'ui')
    monkeypatch.setattr(handoff.processes, 'discover', lambda **_: {old})
    monkeypatch.setattr(handoff.processes, 'has_listener', lambda _: True)
    monkeypatch.setattr(handoff, '_active_supervisor', lambda: None)
    monkeypatch.setattr(supervisor, 'outside_desktop_session', lambda: False)
    monkeypatch.setattr(supervisor, '_schedule_restart_locked', lambda **_: pytest.fail('seeded while installing'))
    acquired, done = threading.Event(), threading.Event()
    def install():
        with upgrade.atomic_upgrade_lock():
            acquired.set()
            assert done.wait(3), 'candidate waited on the installer'
    with ThreadPoolExecutor(1) as pool:
        installing = pool.submit(install)
        try:
            assert acquired.wait(3)
            with handoff.storage_start() as outcome:
                assert outcome == handoff.PreCutDeferred('installer_busy')
                assert runtime.current_process_owns_service_instance()
                assert not runtime.get_restart_status_path().exists()
                with runtime.ui_start_exclusion(timeout_seconds=0):
                    outcome.before_preparation()
        finally:
            done.set()
            runtime.release_service_instance_lock()
        installing.result(timeout=3)


@pytest.mark.parametrize('cut_evidence', [False, True], ids=['compatible-pre-cut', 'sealed-name'])
def test_deferred_prepare_on_unfamiliar_additive_revision(monkeypatch, cut_evidence):
    import main
    from storage import device_cutover as cut, importer, migrations
    from tests.test_sqlite_migration_preflight import _snapshot

    registry = paths.get_sqlite_state_path()
    importer.ensure_sqlite_state()
    with closing(sqlite3.connect(registry)) as db, db:
        db.execute("UPDATE alembic_version SET version_num='20990101_0003'")
        db.execute('ALTER TABLE agents ADD COLUMN future_optional TEXT')
        if cut_evidence:
            db.execute(f'CREATE TABLE {cut.PREFIX + cut.MAIN_TABLES[0]} (id INTEGER)')
    before = _snapshot(registry)
    ddl = []
    original = sqlite3.connect
    def observe(name, *args, **kwargs):
        assert '/mobile/' not in str(name), 'private open on ordinary compatible preparation'
        conn = original(name, *args, **kwargs)
        def authorize(op, name, *_):
            if op in (sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_DROP_TABLE,
                      sqlite3.SQLITE_DROP_INDEX, sqlite3.SQLITE_ALTER_TABLE):
                ddl.append((op, name))
            return sqlite3.SQLITE_OK
        conn.set_authorizer(authorize)
        return conn
    runtime.acquire_service_instance_lock()
    try:
        with monkeypatch.context() as m:
            m.setattr(sqlite3, 'connect', observe)
            m.setattr(sqlite3.dbapi2, 'connect', observe)
            handoff._status('installer_busy')
            outcome = handoff.PreCutDeferred('installer_busy')
            if cut_evidence:
                with pytest.raises(migrations.IncompatibleDatabaseRevisionError):
                    outcome.before_preparation()
                assert handoff.local_status()['start_result'] == {'reason': 'registry_phase_unknown'}
            else:
                outcome.before_preparation()
                report = main.prepare_sqlite_state(SimpleNamespace(platform='avibe'))
                assert report.db_path == registry and not report.imported
                assert handoff.local_status()['reason'] == 'installer_busy'
    finally:
        runtime.release_service_instance_lock()
    assert not ddl and _snapshot(registry) == before


def test_deferred_preparation_rejects_registered_cut_before_repair(monkeypatch, tmp_path, released_device_data):
    import main
    from tests.fixtures.device_handoff_graph import cut_graph

    released_device_data()
    def unavailable(**_):
        raise handoff.processes.CoverageUnknown
    monkeypatch.setattr(handoff.processes, 'discover', unavailable)
    monkeypatch.setattr(main, 'prepare_sqlite_state', lambda *_: pytest.fail('entered ordinary repair at cut head'))
    try:
        # Exercise a graph whose bare target really is the break. The normal
        # fixture now declares its boundary and correctly stops at the parent.
        with cut_graph(tmp_path, declares_device_boundary=False), main._shipping_preparation() as prepare:
            with pytest.raises(handoff.InvalidCutoverState, match='pre-cut migration fence'):
                prepare(SimpleNamespace(platform='avibe'))
            assert handoff.local_status()['start_result'] == {'reason': 'registry_phase_unknown'}
        assert not paths.get_sqlite_state_path().exists()
    finally:
        runtime.release_service_instance_lock()


def test_published_child_can_register_while_deferred_service_prepares_and_runs(monkeypatch, tmp_path, released_device_data):
    import main
    from core.controller import Controller
    from tests.test_service_readiness import _install_runtime_ready_dependencies
    from vibe import restart_supervisor

    released_device_data()
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    monkeypatch.setattr(restart_supervisor, 'schedule_restart', lambda **_: pytest.fail('recursively scheduled'))
    monkeypatch.setattr(handoff, '_active_supervisor', lambda: {'stage_durations': {'wait_service_lock_release_seconds': 0}})
    # A released supervisor published the child immediately after service spawn.
    # This child uses the real registration lock, but never constructs a server.
    pkg = runtime_overlay(tmp_path)
    (pkg/'ui_server.py').write_text('from vibe.runtime import register_ui_start as run_ui_server\n')
    env = {k: os.environ[k] for k in ('HOME', 'AVIBE_HOME', 'PATH', 'TMPDIR') if k in os.environ}
    env['PYTHONPATH'] = str(Path(__file__).resolve().parents[1])
    code = ('from vibe.ui_server import run_ui_server; import sys; print("born",flush=True); sys.stdin.readline(); '
            'run_ui_server(); print("registered",flush=True); sys.stdin.readline()')
    settle_launch_files()
    with subprocess.Popen([sys.executable, '-u', '-c', code], cwd=tmp_path, env=env, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as child:
        try:
            assert child.stdout.readline().strip() == 'born'
            pid_path = paths.get_runtime_ui_pid_path()
            with runtime.ui_start_exclusion(timeout_seconds=0):
                pid_path.write_text(str(child.pid))
            monkeypatch.setattr(handoff.psutil, 'pids', lambda: [os.getpid(), child.pid])
            discover = handoff.processes.discover
            def discover_under_gate(**kw):
                child.stdin.write('register\n')
                child.stdin.flush()
                return discover(**kw)
            monkeypatch.setattr(handoff.processes, 'discover', discover_under_gate)
            with main._shipping_preparation() as prepare:
                assert handoff.local_status()['reason'] == 'waiting_for_previous_ui'
                with runtime.ui_start_exclusion(timeout_seconds=1), pytest.raises(handoff.DeviceNotReady):
                    handoff.current_guard()
                report = prepare(SimpleNamespace(platform='avibe'))
                assert report.db_path == paths.get_sqlite_state_path()
                assert not runtime.service_instance_started(os.getpid())
            # Drive the controller's actual readiness callback through the real
            # runtime publication. Stop just *after* it, before any background
            # maintenance, transports, discovery, or Web watchdog can start.
            controller = Controller.__new__(Controller)
            controller._im_run_exception = None
            events = []
            _install_runtime_ready_dependencies(controller, events)
            class ReadyReached(BaseException):
                pass
            def phase(name, _):
                if name == 'ready':
                    assert runtime.service_instance_started(os.getpid())
                    raise ReadyReached
            controller._log_startup_phase = phase
            with pytest.raises(ReadyReached):
                asyncio.run(controller._on_runtime_ready())
            assert events == ['restore polls', 'recover owners']
            assert child.stdout.readline().strip() == 'registered'
            with closing(sqlite3.connect(report.db_path)) as db:
                assert db.execute('SELECT version_num FROM alembic_version').fetchone()[0]
            assert handoff.local_status()['code'] == 'device_channel_not_ready'
            assert not list(report.db_path.parent.glob('mobile/baseline-*'))
        finally:
            runtime.release_service_instance_lock()
            child.stdin.close()
            child.wait(timeout=5)


@pytest.mark.parametrize('source', [False, True], ids=['installed', 'source-only'])
def test_candidate_restart_uses_exact_code_not_ambient_import_path(monkeypatch, tmp_path, source):
    from vibe import restart_supervisor as supervisor

    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    checkout = tmp_path/'checkout'
    (checkout/'vibe').mkdir(parents=True)
    (checkout/'pyproject.toml').touch()
    (checkout/'vibe/__init__.py').touch()
    (checkout/'vibe/cli.py').write_text('def main():\n    print(__file__)\n')
    monkeypatch.setattr(runtime, 'get_project_root', lambda: checkout)
    monkeypatch.setattr(supervisor, 'outside_desktop_session', lambda: False)
    monkeypatch.setattr(supervisor, '_read_recorded_pid', lambda: None)
    monkeypatch.setattr(supervisor, 'desktop_caller_provenance', frozenset)
    monkeypatch.setattr(supervisor, 'get_restart_environment', lambda **_: {'PYTHONPATH': '/not-the-checkout'})
    calls = []
    with monkeypatch.context() as m:
        m.setattr(supervisor.subprocess, 'Popen', lambda argv, **kw: calls.append((argv, kw)) or SimpleNamespace(pid=24))
        supervisor.schedule_restart(trigger='device-storage-handoff', scope='all', python_executable=sys.executable,
                                    source_checkout=checkout if source else None)
    (argv, kw), = calls
    assert argv[0] == sys.executable and 'PYTHONPATH' not in kw['env'] and 'PYTHONHOME' not in kw['env']
    if source:
        # Run only the isolated test CLI, never a supervisor or a real restart.
        assert argv[1] == '-I' and str(checkout) in argv and kw['cwd'] != str(checkout)
        result = subprocess.run(argv, cwd=kw['cwd'], env=kw['env'], check=True, capture_output=True, text=True,
                                timeout=5)
        assert Path(result.stdout.strip()) == checkout/'vibe/cli.py'
    else:
        assert argv[1:4] == ['-c', 'from vibe.cli import main; main()', '__restart-supervisor']
        assert str(checkout) not in argv


@pytest.mark.parametrize('serving', [False, True], ids=['retiree-deadline', 'unrecorded-serving'])
def test_unpublished_ui_never_turns_timeout_into_permission(monkeypatch, serving, released_device_data):
    from vibe import restart_supervisor as supervisor

    released_device_data()
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    previous = handoff.processes.Generation(700000, 'old-generation', 'ui')
    clock, restarts = [0.0], []
    def tick(seconds):
        clock[0] += seconds
        assert clock[0] < 2, 'candidate did not release UI admission'
    monkeypatch.setattr(handoff, '_DRAIN_SECONDS', 1)
    monkeypatch.setattr(handoff, 'time', SimpleNamespace(monotonic=lambda: clock[0], sleep=tick))
    monkeypatch.setattr(handoff.processes, 'discover', lambda **_: {previous})
    monkeypatch.setattr(handoff.processes.Generation, 'exited', lambda _: False)
    monkeypatch.setattr(handoff.processes, 'has_listener', lambda _: serving)
    monkeypatch.setattr(handoff, '_active_supervisor', lambda: None)
    monkeypatch.setattr(supervisor, 'schedule_restart', lambda **kw: restarts.append(kw))
    try:
        with handoff.storage_start() as outcome:
            assert outcome == handoff.PreCutDeferred('waiting_for_previous_ui', previous.blocker('awaiting_exit'))
            with runtime.ui_start_exclusion(timeout_seconds=0), pytest.raises(handoff.DeviceNotReady):
                handoff.current_guard()
            assert not paths.get_sqlite_state_path().exists()
        assert (clock[0] == 0 and len(restarts) == 1) if serving else (clock[0] >= 1 and not restarts)
    finally:
        runtime.release_service_instance_lock()


@pytest.mark.parametrize('owed_phase', ['predecessor', 'main'])
def test_sealing_uses_bounded_preparation_not_readiness(monkeypatch, owed_phase):
    from storage import device_cutover as cut
    from storage.importer import ensure_sqlite_state

    ensure_sqlite_state()
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    monkeypatch.setattr(handoff, 'cut_state', lambda: owed_phase)
    monkeypatch.setattr(handoff.psutil, 'pids', lambda: [os.getpid()])
    clock = [0.0]
    pid = os.getpid()
    def verify(*, guard):
        guard.require_live()
        assert runtime.service_instance_migrating(pid) and not runtime.service_instance_started(pid)
        # Drive the real readiness waiter past its normal timeout during the
        # copy, stopping at the unchanged hard cap, never by a readiness claim.
        monkeypatch.setattr(runtime, '_wait_for_scoped_service_pid', lambda *_: pid)
        monkeypatch.setattr(runtime, 'time', SimpleNamespace(monotonic=lambda: clock[0],
                            sleep=lambda _: clock.__setitem__(0, clock[0]+60)))
        try:
            assert runtime.wait_for_service_ready(pid, timeout=120) is None
            assert clock[0] == runtime.SERVICE_MIGRATION_TIMEOUT_SECONDS
        finally:
            import time
            monkeypatch.setattr(runtime, 'time', time)
    monkeypatch.setattr(cut, 'verify_sealed_source', verify)
    try:
        with handoff.storage_start():
            assert not runtime.service_instance_migrating(pid)
        assert not runtime.service_instance_started(pid) and not runtime.service_instance_migrating(pid)
    finally:
        runtime.release_service_instance_lock()
