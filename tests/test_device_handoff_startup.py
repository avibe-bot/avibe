"""Owning startup consumers; use only test-owned files and processes, no listener."""
import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from config import paths
from core import device_channel_release
from storage import device_cutover_admission as admission
from tests.fake_pid_helpers import fake_pid
from tests.fixtures.device_handoff_entry import fixture_birth, prior_install, runtime_overlay, settle_launch_files
from tests.fixtures.registry_positions import installed_head, seed_empty_predecessor
from tests.fixtures.device_test_helpers import measure_device_boundary, reap_child
from vibe import device_cutover_handoff as handoff, runtime
from vibe.device_storage_state import UNUSABLE_KEY

pytestmark = pytest.mark.no_sqlite_template


def _seed_predecessor_home(tmp_path):
    config = SimpleNamespace(platform='avibe')
    path = seed_empty_predecessor(paths.get_sqlite_state_path(), test_root=tmp_path)
    return config, path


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


def test_dangling_registry_starts_unusable_and_off_creates_only_the_target(tmp_path, monkeypatch):
    import main

    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    monkeypatch.setattr(handoff.processes, 'discover', lambda **_: pytest.fail('dangling link reached census'))
    for evidence in (False, True):
        monkeypatch.setenv('AVIBE_HOME', str(tmp_path / f'on-{evidence}'))
        path = paths.get_sqlite_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        target = tmp_path / f'volume-{evidence}' / 'registry.sqlite'
        target.parent.mkdir()
        path.symlink_to(target)
        link_before = path.lstat()
        private = path.parent / 'mobile' / 'mobile.sqlite3'
        private.parent.mkdir(mode=0o700)
        private.write_bytes(b'unreadable released store')
        private_before = (private.stat().st_ino, private.read_bytes())
        if evidence:
            target.with_name(target.name + '-journal').write_bytes(b'test-owned recovery evidence')
        try:
            with main._shipping_preparation() as prepare:
                assert prepare(SimpleNamespace(platform='avibe')).db_path == target
            assert prepare.device_storage.state == 'unusable'
            assert not getattr(prepare, 'device_staged_generation', None)
        finally:
            runtime.release_service_instance_lock(verify_owner=True)
        assert path.readlink() == target and path.lstat().st_ino == link_before.st_ino
        assert target.is_file() and target.stat().st_size > 0
        with closing(sqlite3.connect(target.as_uri() + '?mode=ro', uri=True)) as db:
            assert db.execute('SELECT version_num FROM alembic_version').fetchone()[0]
        assert (private.stat().st_ino, private.read_bytes()) == private_before
        assert not list(private.parent.glob('baseline-*'))

    # Release-gate control: with SHIPS_V1=False, main() never enters shipping preparation.
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'off'))
    path = paths.get_sqlite_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    target = tmp_path / 'volume-off' / 'registry.sqlite'
    target.parent.mkdir()
    path.symlink_to(target)
    link_before = path.lstat()
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', False)
    from core import managed_skills, process_diagnostics
    monkeypatch.setattr(main, 'observe_service_startup', lambda: None)
    monkeypatch.setattr(main, 'raise_open_file_limit', lambda: None)
    monkeypatch.setattr(main, 'setup_logging', lambda *_: None)
    monkeypatch.setattr(main, 'shutdown_service_logging', lambda *_: None)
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


def test_zero_byte_registry_starts_in_place_and_reaches_ready(tmp_path, monkeypatch):
    import main

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'zero'))
    path = paths.get_sqlite_state_path()
    path.parent.mkdir(parents=True)
    path.touch()
    inode = path.stat().st_ino
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid()])
    try:
        with main._shipping_preparation() as prepare:
            assert prepare(SimpleNamespace(platform='avibe')).db_path == path
        assert prepare.device_storage.state == 'ready'
        assert getattr(prepare, 'device_staged_generation', None)
        assert path.stat().st_ino == inode
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            cut = json.loads(db.execute(
                "SELECT value_json FROM state_meta WHERE key='device.storage.cut.v1'"
            ).fetchone()[0])
            assert cut['phase'] == 'paired'
    finally:
        runtime.release_service_instance_lock(verify_owner=True)


@pytest.mark.parametrize('suffix', ['-journal', '-wal', '-shm', 'dangling-link'])
def test_missing_registry_and_unattributed_sidecar_start_as_off(monkeypatch, tmp_path, suffix):
    import main

    outcomes = []
    monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid()])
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
        config = SimpleNamespace(platform='avibe')
        if shipping:
            if suffix == 'dangling-link':
                link = path.lstat()
                assert not target.exists() and path.readlink() == target
                ordinary = main.prepare_sqlite_state
                created = []
                def observe_target(config):
                    result = ordinary(config)
                    created.append(target.stat())  # After creation, before private admission.
                    return result
                monkeypatch.setattr(main, 'prepare_sqlite_state', observe_target)
            try:
                with main._shipping_preparation() as prepare:
                    assert prepare(config).db_path == target
            finally:
                runtime.release_service_instance_lock(verify_owner=True)
            assert prepare.device_storage.state == 'ready'
            assert getattr(prepare, 'device_staged_generation', None)
            if suffix == 'dangling-link':
                target_at_admission, = created
                assert os.path.samestat(path.lstat(), link) and path.readlink() == target
                assert os.path.samestat(path.stat(), target_at_admission) and path.samefile(target)
            expected_version = [(installed_head(),)]
        else:
            assert main.prepare_sqlite_state(config).db_path == target
            expected_version = [('20261201_0106',)]
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            assert db.execute('SELECT version_num FROM alembic_version').fetchall() == expected_version
        outcomes.append(companion.read_bytes() if companion.exists() else None)
    assert outcomes[1] == outcomes[0]


@pytest.mark.parametrize('suffix', ['-shm', '-wal'])
def test_recovery_files_refuse_before_config_or_census(tmp_path, monkeypatch, suffix):
    import main
    from storage import migrations

    path = paths.get_sqlite_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    companion = path.with_name(path.name + suffix)
    companion.write_bytes(b'recovery evidence')
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    monkeypatch.setattr(handoff.processes, 'discover', lambda **_: pytest.fail('unattributed sidecars reached census'))
    try:
        with main._shipping_preparation() as prepare:
            with pytest.raises(migrations.IncompatibleDatabaseRevisionError, match='SQLite recovery files present'):
                prepare(SimpleNamespace(platform='avibe'))
    finally:
        runtime.release_service_instance_lock(verify_owner=True)
    assert path.exists() and path.stat().st_size == 0 and companion.read_bytes() == b'recovery evidence'


def test_unreadable_main_without_device_data_matches_off(tmp_path, monkeypatch):
    import main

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
        assert path.read_bytes() == data
    assert failures[0] == failures[1]


@pytest.mark.parametrize('release_during_read', [True, False], ids=['400ms-holder', 'ordinary-timeout'])
def test_exclusive_registry_holder_is_contention_not_a_phase(tmp_path, monkeypatch, release_during_read):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    import main
    from storage import migrations

    config, path = _seed_predecessor_home(tmp_path)
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    def incomplete(**_):
        raise handoff.processes.CoverageUnknown
    monkeypatch.setattr(handoff.processes, 'discover', incomplete)
    # Synchronize with the actual read, not candidate setup time.
    entered, locked, done = threading.Event(), threading.Event(), threading.Event()
    real_preflight = migrations.preflight_database
    def observed(*args, **kwargs):
        entered.set()
        return real_preflight(*args, **kwargs)
    monkeypatch.setattr(migrations, 'preflight_database', observed)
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
                assert prepare.device_storage.state == 'waiting'
                with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
                    assert db.execute('SELECT 1 FROM state_meta WHERE key=?', (UNUSABLE_KEY,)).fetchone() is None
            else:
                start = time.monotonic()
                with main._shipping_preparation() as prepare:
                    with pytest.raises(sqlite3.OperationalError, match='database is locked'):
                        prepare(config)
                assert time.monotonic() - start >= 4.8
        finally:
            done.set()
            runtime.release_service_instance_lock(verify_owner=True)
        pending.result(timeout=5)


def test_corrupt_registry_does_not_replace_an_ordinary_stop_failure_with_a_stale_refusal(tmp_path, monkeypatch):
    from vibe import restart_supervisor as supervisor

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'instance'))
    paths.ensure_data_dirs()
    path = paths.get_sqlite_state_path()
    path.write_bytes(b'not a SQLite registry' * 50)
    before = path.read_bytes()
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)  # supervisor branch, not release proof
    stops = []
    def failed_stop(*, stop_ui, **kwargs):
        stops.append(stop_ui)
        raise OSError('fixture stop failure')
    monkeypatch.setattr(supervisor, '_stop_runtime_for_restart', failed_stop)
    monkeypatch.setattr(supervisor, '_start_runtime_processes', lambda **kw: pytest.fail('launched after stop failure'))
    rc = supervisor._run_restart_job(job_id='prestop-registry', delay_seconds=0, vibe_path=None, trigger='test', scope='service')
    status = runtime.read_json(runtime.get_restart_status_path())
    assert stops == [False]
    assert rc == 2 and status['ok'] is False and status['state'] == 'failed'
    assert status['job_id'] == 'prestop-registry' and status['new_pid'] is None
    assert status['error'] == 'stop runtime failed: fixture stop failure'
    assert path.read_bytes() == before


def test_deferred_first_create_death_resumes_real_preparation_in_place(tmp_path, monkeypatch, released_device_data):
    import main
    from tests.test_device_health_release_compat import phone_env

    home = tmp_path/'first-create'
    home.mkdir()
    env = phone_env(home)
    monkeypatch.setenv('AVIBE_HOME', env['AVIBE_HOME'])
    released_device_data()
    path = paths.get_sqlite_state_path()
    private = path.parent / 'mobile' / 'mobile.sqlite3'
    before_health = private.read_bytes()
    # Only a pre-existing file has an identity that must survive the crash.
    path.touch(exist_ok=False)
    original = path.stat()
    code = '''
from types import SimpleNamespace
import os, main
from sqlalchemy import event
from sqlalchemy.engine import Engine
from core import device_channel_release
device_channel_release.SHIPS_V1 = True
@event.listens_for(Engine, 'after_cursor_execute')
def die(conn, cursor, sql, *rest):
    if sql.lstrip().upper().startswith('CREATE TABLE'):
        os._exit(71)
with main._shipping_preparation() as prepare:
    prepare(SimpleNamespace(platform='avibe'))
'''
    result = subprocess.run([sys.executable, '-c', code], env=env, cwd=Path(__file__).resolve().parents[1], timeout=30)
    assert result.returncode == 71
    before = path.stat()
    assert os.path.samestat(original, before) and before.st_size > 0
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == []
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid()])
    try:
        with main._shipping_preparation() as prepare:
            assert prepare(SimpleNamespace(platform='avibe')).db_path == path
        assert os.path.samestat(before, path.stat())
        # Missing main + existing Health store must remain UNUSABLE without adopting the orphan Health file.
        assert prepare.device_storage.state == 'unusable'
        assert not getattr(prepare, 'device_staged_generation', None)
        assert private.read_bytes() == before_health
        assert not list(private.parent.glob('baseline-*'))
    finally:
        runtime.release_service_instance_lock()


@pytest.mark.parametrize(('when', 'registry_shape'), [
    pytest.param('in-census', 'installed', id='in-census'),
    pytest.param('before-repair', 'installed', id='before-repair'),
    pytest.param('before-repair', 'table', id='before-repair-table-successor'),
    pytest.param('before-repair', 'column', id='before-repair-column-successor'),
    pytest.param('before-repair', 'index', id='before-repair-index-only-successor'),
    pytest.param('after-repair', 'installed', id='after-repair'),
], indirect=['registry_shape'])
def test_lost_physical_service_lock_waits_and_preserves_successor(tmp_path, monkeypatch, when, registry_shape, released_device_data):
    import main

    from storage import migrations
    from tests.fixtures.registry_positions import assert_refusal_preserved_database, parent_should_refuse, sqlite_file_snapshot

    config, path = _seed_predecessor_home(tmp_path)
    released_device_data()
    private = path.parent / 'mobile' / 'mobile.sqlite3'
    before_health = sqlite_file_snapshot(private)
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    refused = when == 'before-repair' and parent_should_refuse(registry_shape)
    before_registry = sqlite_file_snapshot(path) if refused else None
    if refused:
        assert set(before_registry) == {path.name}
    lock = runtime.get_service_lock_path()
    pid = paths.get_runtime_pid_path()
    successor_pid = str(fake_pid())
    def replace():
        lock.rename(lock.with_suffix('.displaced'))
        lock.write_text('successor-generation')
        pid.write_text(successor_pid)
    def observe_census(**_):
        if when == 'in-census':
            replace()
            return set()
        raise handoff.processes.CoverageUnknown
    monkeypatch.setattr(handoff.processes, 'discover', observe_census)
    real_prepare = main.prepare_sqlite_state
    def repair(cfg):
        report = real_prepare(cfg)
        if when == 'after-repair':
            replace()
        return report
    monkeypatch.setattr(main, 'prepare_sqlite_state', repair)
    try:
        with main._shipping_preparation() as prepare:
            if when == 'before-repair':
                replace()
            if refused:
                with pytest.raises(migrations.ServiceUpdatePending) as pending:
                    prepare(config)
                assert_refusal_preserved_database(path, before_registry)
                assert pending.value.code == 'service_update_pending'
                assert not hasattr(prepare, 'device_storage')
            else:
                assert prepare(config).db_path == path
                assert prepare.device_storage.state == 'waiting'
        assert not runtime.current_process_owns_service_instance()
        assert not getattr(prepare, 'device_staged_generation', None)
    finally:
        runtime.release_service_instance_lock(verify_owner=True)
    assert pid.read_text() == successor_pid and lock.read_text() == 'successor-generation'
    assert sqlite_file_snapshot(private) == before_health
    assert not list(private.parent.glob('baseline-*'))
    if when == 'before-repair':
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261201_0106',)]


@pytest.mark.parametrize('cut_evidence', [False, True], ids=['compatible-pre-cut', 'sealed-name'])
def test_deferred_prepare_on_unfamiliar_additive_revision(monkeypatch, cut_evidence):
    import main
    from storage import device_cutover as cut, importer, migrations
    from tests.test_sqlite_migration_preflight import _snapshot

    registry = paths.get_sqlite_state_path()
    with monkeypatch.context() as prior:
        prior.setattr(device_channel_release, 'SHIPS_V1', False)
        importer.ensure_sqlite_state()
    with closing(sqlite3.connect(registry)) as db, db:
        db.execute("UPDATE alembic_version SET version_num='20990101_0003'")
        db.execute('ALTER TABLE agents ADD COLUMN future_optional TEXT')
        db.execute('ALTER TABLE device_channel_digests ADD COLUMN secure_issued_at INTEGER')
        db.execute('ALTER TABLE message_deliveries ADD COLUMN room_id TEXT')
        db.execute('ALTER TABLE agent_sessions ADD COLUMN marked_unread_at TEXT')
        for column in (
            'aaguid VARCHAR(36)', 'provider_id VARCHAR(64)', 'probe_salt TEXT', 'probe_fp VARCHAR(64)',
            'status VARCHAR(32)', 'last_verified_at VARCHAR', 'verified_surfaces_json TEXT', 'user_handle TEXT',
        ):
            db.execute(f'ALTER TABLE vault_auth_factors ADD COLUMN {column}')
        for column in (
            "scope VARCHAR NOT NULL DEFAULT 'turn'", 'last_busy_at INTEGER', 'last_turn_id VARCHAR',
        ):
            db.execute(f'ALTER TABLE live_activity_trackings ADD COLUMN {column}')
        db.execute('ALTER TABLE device_activity_events ADD COLUMN detail TEXT')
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
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    with monkeypatch.context() as m:
        m.setattr(sqlite3, 'connect', observe)
        m.setattr(sqlite3.dbapi2, 'connect', observe)
        report = main.prepare_sqlite_state(SimpleNamespace(platform='avibe'))
        assert report.db_path == registry and not report.imported
        assert not ddl and _snapshot(registry) == before
        try:
            with main._shipping_preparation() as prepare:
                report = prepare(SimpleNamespace(platform='avibe'))
                assert report.db_path == registry and not report.imported
            assert prepare.device_storage.state == 'unusable'
            assert not getattr(prepare, 'device_staged_generation', None)
        finally:
            runtime.release_service_instance_lock(verify_owner=True)
    assert not ddl
    # Incompatible newer breaking epoch stays refused (paragraph j).
    from storage.compatibility import COMPATIBILITY_EPOCH_KEY
    with closing(sqlite3.connect(registry)) as db, db:
        cur = db.execute("UPDATE state_meta SET value_json='99' WHERE key=?", (COMPATIBILITY_EPOCH_KEY,))
        assert cur.rowcount == 1
    breaking_before = _snapshot(registry)
    with monkeypatch.context() as m:
        m.setattr(sqlite3, 'connect', observe)
        m.setattr(sqlite3.dbapi2, 'connect', observe)
        try:
            with main._shipping_preparation() as prepare:
                with pytest.raises(migrations.IncompatibleDatabaseRevisionError):
                    prepare(SimpleNamespace(platform='avibe'))
        finally:
            runtime.release_service_instance_lock(verify_owner=True)
    assert not ddl and _snapshot(registry) == breaking_before


def test_published_child_can_register_while_deferred_service_prepares_and_runs(monkeypatch, tmp_path, released_device_data):
    import main
    from core.controller import Controller
    from tests.test_service_readiness import _install_runtime_ready_dependencies
    from vibe import restart_supervisor

    config, reg_path = _seed_predecessor_home(tmp_path)
    released_device_data()
    private = reg_path.parent / 'mobile' / 'mobile.sqlite3'
    before_health = private.read_bytes()
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    monkeypatch.setattr(restart_supervisor, 'schedule_restart', lambda **_: pytest.fail('recursively scheduled'))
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
            monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid(), child.pid])
            discover = handoff.processes.discover
            def discover_under_gate(**kw):
                child.stdin.write('register\n')
                child.stdin.flush()
                return discover(**kw)
            monkeypatch.setattr(handoff.processes, 'discover', discover_under_gate)
            with main._shipping_preparation() as prepare:
                with runtime.ui_start_exclusion(timeout_seconds=1), pytest.raises(admission.CutoverNotReady):
                    handoff.current_guard()
                report = prepare(config)
                assert report.db_path == paths.get_sqlite_state_path()
                assert prepare.device_storage.state == 'waiting'
                assert not getattr(prepare, 'device_staged_generation', None)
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
                assert db.execute('SELECT version_num FROM alembic_version').fetchone()[0] == installed_head()
            assert private.read_bytes() == before_health
            assert not list(report.db_path.parent.glob('mobile/baseline-*'))
        finally:
            runtime.release_service_instance_lock()
            reap_child(child)


@pytest.mark.parametrize('source', [False, True], ids=['installed', 'source-only'])
def test_candidate_restart_uses_exact_code_not_ambient_import_path(monkeypatch, tmp_path, source):
    from vibe import restart_supervisor as supervisor

    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    checkout = tmp_path/'checkout'
    (checkout/'vibe').mkdir(parents=True)
    (checkout/'pyproject.toml').touch()
    (checkout/'vibe/__init__.py').touch()
    (checkout/'vibe/_fast_cli.py').write_text('def main():\n    print(__file__)\n')
    monkeypatch.setattr(runtime, 'get_project_root', lambda: checkout)
    monkeypatch.setattr(supervisor, 'outside_desktop_session', lambda: False)
    monkeypatch.setattr(supervisor, '_read_recorded_pid', lambda: None)
    monkeypatch.setattr(supervisor, 'desktop_caller_provenance', frozenset)
    monkeypatch.setattr(supervisor, 'get_restart_environment', lambda **_: {'PYTHONPATH': '/not-the-checkout'})
    calls = []
    with monkeypatch.context() as m:
        m.setattr(supervisor.subprocess, 'Popen', lambda argv, **kw: calls.append((argv, kw)) or SimpleNamespace(pid=fake_pid()))
        supervisor.schedule_restart(trigger='device-storage-handoff', scope='all', python_executable=sys.executable,
                                    source_checkout=checkout if source else None)
    (argv, kw), = calls
    assert argv[0] == sys.executable and 'PYTHONPATH' not in kw['env'] and 'PYTHONHOME' not in kw['env']
    if source:
        # Run only the isolated test CLI, never a supervisor or a real restart.
        assert argv[1] == '-I' and str(checkout) in argv and kw['cwd'] != str(checkout)
        result = subprocess.run(argv, cwd=kw['cwd'], env=kw['env'], check=True, capture_output=True, text=True,
                                timeout=5)
        assert Path(result.stdout.strip()) == checkout/'vibe/_fast_cli.py'
    else:
        assert argv[1:4] == ['-c', 'from vibe._fast_cli import main; main()', '__restart-supervisor']
        assert str(checkout) not in argv


@pytest.mark.parametrize(
    ('role', 'serving'),
    [('ui', False), ('ui', True), ('service', False)],
    ids=['older-ui-quiet', 'older-ui-serving', 'older-service-deadline'],
)
def test_unpublished_ui_never_turns_timeout_into_permission(tmp_path, monkeypatch, role, serving, released_device_data):
    import main
    from vibe import restart_supervisor as supervisor

    config, path = _seed_predecessor_home(tmp_path)
    released_device_data()
    private = path.parent / 'mobile' / 'mobile.sqlite3'
    before_health = private.read_bytes()
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    with subprocess.Popen(
        [sys.executable, '-I', '-c', 'import sys; print("live", flush=True); sys.stdin.readline()'],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as child:
        try:
            assert child.stdout.readline().strip() == 'live'
            birth = runtime.process_start_token(child.pid)
            assert birth
            previous = handoff.processes.Generation(child.pid, birth, role)
            restarts = []
            # _bounded_prepare reserves 0.1s and _drained halves the remaining budget,
            # so 0.65s keeps the drain floor comfortably above 0.2s even for a fast child.
            monkeypatch.setattr(handoff, '_BUDGET', 0.65)
            monkeypatch.setattr(handoff.processes, 'discover', lambda **_: {previous})
            monkeypatch.setattr(handoff.processes, 'has_listener', lambda _: serving)
            monkeypatch.setattr(supervisor, 'schedule_restart', lambda **kw: restarts.append(kw))
            with measure_device_boundary(label=f'handoff_startup[{role}-serving-{serving}]') as timing:
                with main._shipping_preparation() as prepare:
                    prepare(config)
                    with runtime.ui_start_exclusion(timeout_seconds=0), pytest.raises(admission.CutoverNotReady):
                        handoff.current_guard()
            assert prepare.device_storage.state == 'waiting'
            assert not getattr(prepare, 'device_staged_generation', None)
            assert not restarts
            assert private.read_bytes() == before_health
            assert not list(private.parent.glob('baseline-*'))
            if role == 'service':
                assert timing.boundary_elapsed is not None and timing.boundary_elapsed >= 0.2
        finally:
            runtime.release_service_instance_lock()
            reap_child(child)
    # Never infer permission from a dead or non-owning service.
    with pytest.raises(admission.CutoverBusy):
        handoff._parent(time.monotonic() + 5.0)


def test_sealing_uses_bounded_preparation_not_readiness(tmp_path, monkeypatch, released_device_data):
    import main
    from storage import importer

    config, _ = _seed_predecessor_home(tmp_path)
    released_device_data()
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid()])
    clock = [0.0]
    pid = os.getpid()
    observed = []
    real_repair = importer.repair_sqlite_state
    def verify(*args, **kwargs):
        observed.append(True)
        assert runtime.service_instance_migrating(pid) and not runtime.service_instance_started(pid)
        # Drive the real readiness waiter past its normal timeout during
        # preparation, stopping at the unchanged hard cap, never by a readiness claim.
        monkeypatch.setattr(runtime, '_wait_for_scoped_service_pid', lambda *_: pid)
        monkeypatch.setattr(runtime, 'time', SimpleNamespace(monotonic=lambda: clock[0],
                            sleep=lambda _: clock.__setitem__(0, clock[0]+60)))
        try:
            assert runtime.wait_for_service_ready(pid, timeout=120) is None
            assert clock[0] == runtime.SERVICE_MIGRATION_TIMEOUT_SECONDS
        finally:
            monkeypatch.setattr(runtime, 'time', time)
        return real_repair(*args, **kwargs)
    monkeypatch.setattr(importer, 'repair_sqlite_state', verify)
    try:
        with main._shipping_preparation() as prepare:
            prepare(config)
            assert not runtime.service_instance_migrating(pid)
            assert not runtime.service_instance_started(pid)
            assert prepare.device_storage.state == 'ready'
            assert getattr(prepare, 'device_staged_generation', None)
        assert observed == [True]
        assert not runtime.service_instance_started(pid) and not runtime.service_instance_migrating(pid)
    finally:
        runtime.release_service_instance_lock()
