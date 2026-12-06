"""Real service issuer and Alembic stamp; only enumerate test-owned processes."""
from contextlib import ExitStack, closing, nullcontext
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from config import paths
from storage import device_cutover as cut, migrations
from storage.importer import ensure_sqlite_state
from storage.mobile_store import mobile_store_path
from tests.fake_pid_helpers import fake_pid
from tests.test_device_cutover import released_empty_file  # noqa: F401
from tests.fixtures.device_moved_home import copy_released_empty_file
from tests.fixtures.device_handoff_entry import prior_install, settle_launch_files
from tests.fixtures.device_handoff_graph import cut_graph
from tests.fixtures.device_test_helpers import (
    assert_boundary_within_budget,
    measure_device_boundary,
    reap_child,
    start_until_ready,
)
from vibe import device_cutover_handoff as handoff, runtime
from vibe.device_storage_state import READY, UNUSABLE_KEY

pytestmark = pytest.mark.no_sqlite_template


def _seed_released_main(monkeypatch) -> None:
    """Create a real released (pre-cut) registry before handing the home to this build."""
    from core import device_channel_release
    from storage.db import dispose_cached_sqlite_engines
    from storage.importer import reset_ensured_sqlite_state

    with monkeypatch.context() as prior:
        prior.setattr(device_channel_release, 'SHIPS_V1', False)
        ensure_sqlite_state()
    dispose_cached_sqlite_engines()
    reset_ensured_sqlite_state()


def _phase(main: Path) -> str:
    with closing(sqlite3.connect(main.as_uri() + '?mode=ro', uri=True)) as db:
        return cut._phase(db)['phase']


def _install_worker_hook(monkeypatch, snippet: str) -> None:
    """Inject a test hook into the short-lived device worker child process."""
    real_popen = handoff.subprocess.Popen
    marker = 'from vibe.device_cutover_handoff import _worker;_worker()'

    def hooked(cmd, *args, **kwargs):
        args_list = list(cmd)
        idx = args_list.index('-c') + 1
        assert marker in args_list[idx], args_list[idx]
        args_list[idx] = args_list[idx].replace(marker, snippet + '\n' + marker, 1)
        return real_popen(args_list, *args, **kwargs)

    monkeypatch.setattr(handoff.subprocess, 'Popen', hooked)


@pytest.mark.parametrize('fresh', [True, False], ids=['absent-registry', 'existing-registry'])
def test_service_issues_on_real_exclusion_through_alembic_commit_and_pair(monkeypatch, tmp_path, fresh, tagged_device_seed):
    from config.v2_config import V2Config
    from core import device_channel_release
    from storage.device_migration_target import device_boundary
    import main as service

    main = paths.get_sqlite_state_path()
    if fresh:
        assert not os.path.lexists(main) and not os.path.lexists(main.parent / 'mobile' / 'mobile.sqlite3')
        monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
        revision = device_boundary(migrations._script_directory(migrations.alembic_config(main))).revision
        graph = nullcontext(revision)
    else:
        _seed_released_main(monkeypatch)
        copy_released_empty_file(tagged_device_seed, mobile_store_path(), tmp_path)
        graph = cut_graph(tmp_path)
    monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid()])
    with graph as revision:
        if fresh:
            try:
                with service._shipping_preparation() as prepare:
                    with pytest.raises(cut.CutoverNotReady):
                        handoff.current_guard()
                    prepare(V2Config.default())
                assert prepare.device_storage.state == 'ready'
                assert len(prepare.device_staged_generation) == 32
                assert _phase(main) == 'paired'
            finally:
                if runtime.current_process_owns_service_instance():
                    runtime.release_service_instance_lock()
        else:
            _check_guarded_issuer(monkeypatch, tmp_path, main, revision)
        with closing(sqlite3.connect(main.as_uri() + '?mode=ro', uri=True)) as db:
            db.execute('BEGIN')
            assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [(revision,)]
            source = cut.open_paired_source(db)
            assert (source.private is None) is fresh
            assert (source.baseline / 'main.sqlite3').is_file()
        _check_paired_restart(monkeypatch, main, fresh)


def _check_guarded_issuer(monkeypatch, tmp_path, main, revision):
    try:
        with runtime.borrow_service_instance_lock(), runtime.service_database_preparation(), monkeypatch.context() as m:
            m.setattr(handoff.os, 'getppid', os.getpid)
            deadline = time.monotonic() + 30.0
            with handoff._move_scope(main, handoff._parent(deadline), deadline) as guard:
                assert handoff.current_guard() is guard
                # Same file via another parent spelling still is not the path
                # selected by this handoff. Neither guarded writer may open it.
                alias = tmp_path / 'registry-dir-alias'
                alias.symlink_to(main.parent, target_is_directory=True)
                with monkeypatch.context() as changed:
                    changed.setattr(paths, 'get_sqlite_state_path', lambda: alias / main.name)
                    changed.setattr(sqlite3, 'connect', lambda *a, **kw: pytest.fail('unbound registry open'))
                    with pytest.raises(cut.CutoverNotReady):
                        guard.connect_registry()
                    with pytest.raises(cut.CutoverNotReady):
                        cut.verify_sealed_source(guard=guard)
                with pytest.raises(RuntimeError, match='borrowed'):
                    runtime.release_service_instance_lock()
                ordinary = create_engine(migrations.sqlite_url(main), poolclass=NullPool)
                try:
                    with ordinary.begin() as conn:
                        conn.exec_driver_sql('BEGIN')
                        with pytest.raises(cut.CutoverNotReady):
                            cut.seal_schedule(conn, guard=guard)
                finally:
                    ordinary.dispose()
                migrations.run_migrations(main, revision=revision)
                assert _phase(main) == 'main'
                guard.require_live()
                cut.verify_sealed_source(guard=guard)
        assert runtime.current_process_owns_service_instance()
        with pytest.raises(cut.CutoverNotReady):
            guard.require_live()
        assert _phase(main) == 'paired'
    finally:
        runtime.release_service_instance_lock()


def _check_paired_restart(monkeypatch, main, fresh):
    from config.v2_config import V2Config
    import main as service

    def unexpected(*_, **__):
        pytest.fail('paired startup repeated discovery, a seal, or the private open')
    monkeypatch.setattr(handoff.processes, 'discover', unexpected)
    monkeypatch.setattr(cut, 'verify_sealed_source', unexpected)
    monkeypatch.setattr(cut, '_private_input', unexpected)
    if fresh:
        try:
            with service._shipping_preparation() as prepare:
                prepare(V2Config.default())
            assert prepare.device_storage.state == 'ready'
            assert len(prepare.device_staged_generation) == 32
            with pytest.raises(cut.CutoverNotReady):
                handoff.current_guard()
        finally:
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()
    else:
        runtime.acquire_service_instance_lock()
        try:
            with monkeypatch.context() as m:
                m.setattr(handoff.os, 'getppid', os.getpid)
                assert handoff._attempt(main.absolute(), time.monotonic() + 30.0, False) == READY
            with pytest.raises(cut.CutoverNotReady):
                handoff.current_guard()
        finally:
            runtime.release_service_instance_lock()


def test_service_replays_notice_staging_after_pair_commit(tmp_path, monkeypatch, released_empty_file):
    """Real service preparation replays notice staging without repeating a completed seal."""
    from types import SimpleNamespace
    import main as service
    from storage import device_legacy_notice as notices
    from storage.models import agent_sessions
    from storage.db import get_cached_sqlite_engine
    from config.v2_config import V2Config
    from core.scheduled_tasks import ScheduledTaskService
    import asyncio

    _seed_released_main(monkeypatch)
    private = released_empty_file(phase='callback-request')
    with closing(sqlite3.connect(private.as_uri() + '?mode=ro', uri=True)) as db:
        (request_id, session_id), = db.execute(
            "SELECT id,callback_session FROM requests WHERE operation='health.connect'"
        ).fetchall()
        assert session_id == 'original'
    with get_cached_sqlite_engine().begin() as reg:
        reg.execute(agent_sessions.insert().values(id=session_id, agent_backend='fixture', agent_variant='fixture',
                    session_anchor='fixture', native_session_id=session_id, status='active', metadata_json='{}', created_at='2026-01-01', updated_at='2026-01-01'))
    monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid()])
    config = SimpleNamespace(platform='avibe')
    preparations = []

    def start():
        try:
            with service._shipping_preparation() as prepare:
                preparations.append(prepare)
                assert not hasattr(prepare, 'device_staged_generation')
                prepare(config)
        finally:
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()

    marker = tmp_path / 'notice-staged-and-interrupted'
    with monkeypatch.context() as first:
        _install_worker_hook(
            first,
            '\n'.join([
                'import sqlite3',
                'from contextlib import closing',
                'from pathlib import Path',
                'from config import paths',
                'from storage import device_cutover as _cut, device_legacy_notice as _notices',
                '_orig_stage = _notices.stage',
                'def _interrupted(source):',
                "    with closing(sqlite3.connect(paths.get_sqlite_state_path().as_uri() + '?mode=ro', uri=True)) as _db:",
                "        assert _cut._phase(_db)['phase'] == 'paired'",
                '    assert _orig_stage(source)',
                f"    Path({str(marker)!r}).write_text('interrupted', encoding='utf-8')",
                "    raise InterruptedError('after durable notice staging')",
                '_notices.stage = _interrupted',
            ]),
        )
        start()
    assert marker.read_text(encoding='utf-8') == 'interrupted'
    assert preparations[-1].device_storage.state == 'waiting'
    assert not hasattr(preparations[-1], 'device_staged_generation')

    with monkeypatch.context() as startup:
        _install_worker_hook(
            startup,
            '\n'.join([
                'from storage import device_cutover as _cut, device_legacy_notice as _notices',
                "def _forbid_seal(**_): raise AssertionError('replayed a seal')",
                "def _forbid_reconcile(*_): raise AssertionError('notice delivery blocked startup')",
                '_cut.verify_sealed_source = _forbid_seal',
                '_notices.reconcile = _forbid_reconcile',
            ]),
        )
        start()
        assert preparations[-1].device_storage.state == 'ready'
        first_generation = preparations[-1].device_staged_generation
        start()
        assert preparations[-1].device_storage.state == 'ready'
        assert len(first_generation) == 32 and preparations[-1].device_staged_generation != first_generation

    with closing(sqlite3.connect(paths.get_sqlite_state_path())) as db:
        db.execute('BEGIN')
        source = cut.open_paired_source(db)
        assert db.execute("SELECT count(*) FROM agent_runs WHERE source_kind='callback'").fetchone() == (0,)
    with source.mobile_store().transaction(read_only=True) as db:
        assert [tuple(row) for row in db.execute('SELECT cut,request,reason,settled FROM channel_legacy_notices')] == [
            (source.cut, request_id, 'health_ended_at_upgrade', 0)]
    scheduler = ScheduledTaskService.__new__(ScheduledTaskService)
    scheduler._run_runtime_sync = asyncio.to_thread
    runtime.acquire_service_instance_lock()
    try:
        with monkeypatch.context() as unavailable:
            def missing():
                raise FileNotFoundError('fixture: preference unavailable')
            unavailable.setattr(V2Config, 'load', missing)
            asyncio.run(scheduler._retry_device_notices())
            with source.mobile_store().transaction(read_only=True) as db:
                assert db.execute('SELECT settled FROM channel_legacy_notices').fetchone()[0] == 0
        # A new ordinary start must rediscover the same unsettled debt, even
        # though neither its worker nor the previous service can pass a flag.
        runtime.release_service_instance_lock()
        start()
        assert preparations[-1].device_storage.state == 'ready'
        scheduler = ScheduledTaskService.__new__(ScheduledTaskService)
        scheduler._run_runtime_sync = asyncio.to_thread
        runtime.acquire_service_instance_lock()
        monkeypatch.setattr(V2Config, 'load', lambda: SimpleNamespace(language='zh'))
        for _ in range(2):
            scheduler._device_notice_retry_after = 0
            asyncio.run(scheduler._retry_device_notices())
        with closing(sqlite3.connect(source.main)) as db:
            [(message,)] = db.execute("SELECT content_text FROM messages WHERE source='device_update'").fetchall()
            assert '健康' in message and request_id in message
            assert db.execute("SELECT count(*) FROM agent_runs WHERE source_kind='callback'").fetchone() == (0,)
        with source.mobile_store().transaction(read_only=True) as db:
            assert db.execute('SELECT settled FROM channel_legacy_notices').fetchone()[0] == 1
    finally:
        runtime.release_service_instance_lock()


def test_sealed_connection_admits_its_stamp_without_planning_a_successor(tmp_path, monkeypatch, released_device_data):
    from storage.device_migration_target import check_connection_cut

    released_device_data()
    main = paths.get_sqlite_state_path()
    _seed_released_main(monkeypatch)
    monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid()])
    with cut_graph(tmp_path) as revision:
        try:
            with runtime.borrow_service_instance_lock(), runtime.service_database_preparation(), monkeypatch.context() as m:
                m.setattr(handoff.os, 'getppid', os.getpid)
                deadline = time.monotonic() + 30.0
                with handoff._move_scope(main, handoff._parent(deadline), deadline) as guard:
                    migrations.run_migrations(main, revision=revision)
                    cut.verify_sealed_source(guard=guard)
        finally:
            runtime.release_service_instance_lock()
        successor = '20991231_9999'
        (tmp_path / 'alembic' / 'versions' / 'successor.py').write_text(
            f'revision = {successor!r}\ndown_revision = {revision!r}\n'
            'MIGRATION_COMPATIBILITY = "additive"\ndef upgrade(): pass\n')
        assert migrations._script_directory(migrations.alembic_config(main)).get_current_head() == successor
        monkeypatch.setattr(cut, 'open_paired_source', lambda *_: pytest.fail('connection consulted private files'))
        with closing(sqlite3.connect(main.as_uri() + '?mode=ro', uri=True)) as db:
            db.execute('BEGIN')
            assert check_connection_cut(db, main)
            assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [(revision,)]


@pytest.mark.parametrize('fault', ['stamp-abort', 'wrong-url', 'configuration'])
def test_guarded_service_preparation_reports_only_storage_failure_after_exit(tmp_path, monkeypatch, fault, released_device_data):
    from tests.test_device_health_release_compat import phone_env

    home = tmp_path / 'home'
    home.mkdir(mode=0o700)
    env = {**phone_env(home), 'TMPDIR': os.environ.get('TMPDIR', str(tmp_path))}
    monkeypatch.setenv('AVIBE_HOME', env['AVIBE_HOME'])
    released_device_data()
    _seed_released_main(monkeypatch)
    registry = paths.get_sqlite_state_path()
    private = registry.parent / 'mobile' / 'mobile.sqlite3'
    before_private = private.read_bytes()
    with closing(sqlite3.connect(registry)) as db, db:
        parent = db.execute('SELECT version_num FROM alembic_version').fetchone()
        if fault == 'stamp-abort':
            db.execute("CREATE TRIGGER abort_fixture BEFORE UPDATE ON alembic_version "
                       "BEGIN SELECT RAISE(ABORT, 'fixture stamp rejected'); END")
    code = '''
import os, sys
from pathlib import Path
from types import SimpleNamespace
import main
from sqlalchemy.exc import IntegrityError
from storage import migrations
from vibe import device_cutover_handoff as h, runtime
h.processes.psutil.pids = lambda: [os.getpid()]
fault, graph = sys.argv[1], Path(sys.argv[2])
config = SimpleNamespace(platform='avibe') if fault != 'configuration' else object()
if fault == 'wrong-url':
    upgrade = migrations.command.upgrade
    def redirected(cfg, revision):
        cfg.set_main_option('sqlalchemy.url', 'sqlite:///' + str(graph / 'unrelated.sqlite'))
        return upgrade(cfg, revision)
    migrations.command.upgrade = redirected
try:
    with main._shipping_preparation() as prepare:
        prepare(config)
    raise AssertionError('entered ordinary service after a failed preparation')
except (IntegrityError, migrations.IncompatibleDatabaseRevisionError, AttributeError) as exc:
    if fault == 'stamp-abort':
        assert isinstance(exc, IntegrityError) and 'fixture stamp rejected' in str(exc)
    elif fault == 'wrong-url':
        assert isinstance(exc, migrations.IncompatibleDatabaseRevisionError) and 'Registry URL changed' in str(exc)
    else:
        assert isinstance(exc, AttributeError) and 'platform' in str(exc)
finally:
    if runtime.current_process_owns_service_instance():
        runtime.release_service_instance_lock()
'''
    graph = tmp_path / 'graph'
    graph.mkdir()
    with subprocess.Popen([sys.executable, '-c', code, fault, str(graph)], cwd=Path(__file__).resolve().parents[1], env=env) as child:
        try:
            assert child.wait(timeout=45) == 0
        finally:
            reap_child(child, close_stdin=False)
    with closing(sqlite3.connect(registry)) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchone() == parent
        assert not db.execute('SELECT 1 FROM state_meta WHERE key=?', (cut.PHASE_KEY,)).fetchone()
    assert not (graph / 'unrelated.sqlite').exists()
    assert not list((registry.parent / 'mobile').glob('baseline-*'))
    assert private.read_bytes() == before_private


@pytest.mark.parametrize('live_main', ['paired', 'missing', 'readable-pre-cut'])
def test_pre_cut_rollback_point_cannot_overwrite_a_physically_paired_home(tmp_path, monkeypatch, live_main, tagged_device_seed):
    """Offline restore barrier on physical seals; not proof of the release cut."""
    from storage import backups
    from storage.db import dispose_cached_sqlite_engines

    main = paths.get_sqlite_state_path()
    _seed_released_main(monkeypatch)
    # This rollback point predates the cut. The cut itself no longer takes one.
    point = backups.create_sqlite_migration_backup(main, to_revisions=['20261201_0106'])
    backups.begin_sqlite_backup_migration(main, point)
    copy_released_empty_file(tagged_device_seed, mobile_store_path(), tmp_path)
    monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid()])
    with cut_graph(tmp_path) as revision:
        try:
            with runtime.borrow_service_instance_lock(), runtime.service_database_preparation(), monkeypatch.context() as m:
                m.setattr(handoff.os, 'getppid', os.getpid)
                deadline = time.monotonic() + 30.0
                with handoff._move_scope(main, handoff._parent(deadline), deadline) as guard:
                    migrations.run_migrations(main, revision=revision)
                    cut.verify_sealed_source(guard=guard)
            with closing(sqlite3.connect(main)) as db:
                db.execute('BEGIN')
                assert cut.read_compatibility_epoch(db) == 4
                source = cut.open_paired_source(db)
                assert source.private is not None
                assert (source.baseline / 'private.sqlite3').is_file()
        finally:
            runtime.release_service_instance_lock()
        dispose_cached_sqlite_engines(main)
        manifest = point / 'manifest.json'
        image = point / 'vibe.sqlite'
        with closing(sqlite3.connect(image)) as db:
            assert cut.read_compatibility_epoch(db) == 3
        backup_bytes = image.read_bytes()
        baseline_manifest = (source.baseline / 'manifest').read_bytes()
        if live_main != 'paired':
            main.rename(main.with_suffix('.retained'))
        if live_main == 'readable-pre-cut':
            main.write_bytes(backup_bytes)
            with closing(sqlite3.connect(main.as_uri() + '?mode=ro', uri=True)) as db:
                assert cut.read_compatibility_epoch(db) == 3
        with pytest.raises(migrations.IncompatibleDatabaseRevisionError, match='device update has already begun') as refused:
            backups.restore_sqlite_backup(point, main)
        assert 'No database was replaced.' in str(refused.value)
        assert image.read_bytes() == backup_bytes
        assert (source.baseline / 'manifest').read_bytes() == baseline_manifest
        assert json.loads(manifest.read_text())['expiry_lifecycle']['phase'] == 'restoring'
        assert not (point / backups.REPLACED_DATABASE_NAME).exists()
        if live_main == 'missing':
            assert not os.path.lexists(main)
        elif live_main == 'readable-pre-cut':
            assert main.read_bytes() == backup_bytes
        else:
            with closing(sqlite3.connect(main)) as db:
                db.execute('BEGIN')
                assert cut.open_paired_source(db) == source


@pytest.mark.parametrize('loss', ['absent', 'substituted'])
def test_completed_cut_restarts_without_using_unavailable_private_store(tmp_path, monkeypatch, loss, tagged_device_seed):
    """Paired home with absent/substituted private store or damaged baseline starts service with devices unusable."""
    import main as service
    from types import SimpleNamespace
    from storage.db import dispose_cached_sqlite_engines
    from storage.device_migration_target import device_boundary
    from storage.importer import reset_ensured_sqlite_state
    from storage.sessions_service import RESERVATION_ABSENT, SQLiteSessionsService

    main = paths.get_sqlite_state_path()
    _seed_released_main(monkeypatch)
    private = mobile_store_path()
    copy_released_empty_file(tagged_device_seed, private, tmp_path)
    monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid()])
    revision = device_boundary(migrations._script_directory(migrations.alembic_config(main))).revision
    try:
        with service._shipping_preparation() as prepare:
            prepare(SimpleNamespace(platform='avibe'))
        assert prepare.device_storage.state == 'ready'
        assert len(prepare.device_staged_generation) == 32
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()

    private.rename(private.with_suffix('.original'))
    if loss == 'substituted':
        with closing(sqlite3.connect(private)) as unrelated:
            unrelated.execute('CREATE TABLE foreign_store(id)')
        private.chmod(0o600)
    sidecar = private.with_name(private.name + '-wal')
    sidecar.write_bytes(b'unrelated bytes')
    before = private.read_bytes() if private.exists() else None

    def forbidden(*_, **__):
        pytest.fail('ordinary restart attempted census, reseal, or private recovery')

    monkeypatch.setattr(handoff.processes, 'discover', forbidden)
    monkeypatch.setattr(cut, 'verify_sealed_source', forbidden)
    monkeypatch.setattr(cut, '_private_input', forbidden)

    for _ in range(2):
        dispose_cached_sqlite_engines()
        reset_ensured_sqlite_state()
        try:
            with service._shipping_preparation() as prepare:
                prepare(SimpleNamespace(platform='avibe'))
            assert prepare.device_storage.state == 'unusable'
            assert not getattr(prepare, 'device_staged_generation', None)
            from sqlalchemy import event
            from sqlalchemy.engine import Engine

            attempts, observed = [], []

            def observe(connection, _record):
                def authorize(action, table, *_):
                    if action == sqlite3.SQLITE_CREATE_TABLE and table in cut.MAIN_TABLES:
                        attempts.append(table)  # survives rollback and catches attempted DDL
                    return sqlite3.SQLITE_OK
                connection.set_authorizer(authorize)
                observed.append(True)

            event.listen(Engine, 'connect', observe)
            try:
                with closing(SQLiteSessionsService(main)) as sessions:
                    assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT
            finally:
                event.remove(Engine, 'connect', observe)
            assert observed and not attempts
            with closing(sqlite3.connect(main)) as db:
                db.execute('BEGIN')
                assert cut.require_completed_main(db) is None
                with pytest.raises(cut.CutoverNotReady):
                    cut.open_paired_source(db)
                assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [(revision,)]
            assert (private.read_bytes() if private.exists() else None) == before
            assert sidecar.read_bytes() == b'unrelated bytes'
        finally:
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()

    # Damaged baseline bytes keep the service starting and leave device storage
    # unusable without modifying the baseline bytes.
    [baseline] = private.parent.glob('baseline-*')
    (baseline / 'main.sqlite3').write_bytes(b'damaged baseline')
    with closing(sqlite3.connect(main)) as db, db:
        db.execute('DELETE FROM state_meta WHERE key=?', (UNUSABLE_KEY,))
    dispose_cached_sqlite_engines()
    reset_ensured_sqlite_state()
    try:
        with service._shipping_preparation() as prepare:
            prepare(SimpleNamespace(platform='avibe'))
        assert prepare.device_storage.state == 'unusable'
        assert not getattr(prepare, 'device_staged_generation', None)
        assert (baseline / 'main.sqlite3').read_bytes() == b'damaged baseline'
        with closing(sqlite3.connect(main.as_uri() + '?mode=ro', uri=True)) as db:
            assert db.execute('SELECT value_json FROM state_meta WHERE key=?', (UNUSABLE_KEY,)).fetchone() == ('true',)
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()

    # Whole private directory positively missing: startup backup pruning and cold
    # service start succeed without recreating any private file.
    private.parent.rename(private.parent.with_name('retained-mobile'))
    with closing(sqlite3.connect(main)) as db, db:
        db.execute('DELETE FROM state_meta WHERE key=?', (UNUSABLE_KEY,))
    from storage import backups
    from tests.test_state_backups import _completed_sqlite_backup

    root = main.parent / 'backups'
    if root.exists():
        root.rename(tmp_path / 'earlier-fixture-backups')
    root.mkdir()
    point = _completed_sqlite_backup(root, 1)  # ordinary count retention keeps the sole copy
    with monkeypatch.context() as pruner:
        pruner.setattr(cut, '_legacy_path', forbidden)
        pruner.setattr(cut, '_baseline_contents', forbidden)
        assert backups.prune_sqlite_startup_backups(main) == 'ok'
    assert not (point / 'vibe.sqlite').exists()
    assert not os.path.lexists(private.parent)
    dispose_cached_sqlite_engines()
    reset_ensured_sqlite_state()
    try:
        with service._shipping_preparation() as prepare:
            prepare(SimpleNamespace(platform='avibe'))
        assert prepare.device_storage.state == 'unusable'
        assert not getattr(prepare, 'device_staged_generation', None)
        assert not os.path.lexists(private.parent)
        with closing(sqlite3.connect(main)) as db:
            db.execute('BEGIN')
            cut.require_completed_main(db)
            with pytest.raises(cut.CutoverNotReady):
                cut.open_paired_source(db)
            assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [(revision,)]
        assert not os.path.lexists(private.parent)
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()


def _check_partial_recovery_states(root, tmp_path, env):
    """Busy lock returns waiting and missing promised private returns unusable, preserving bytes."""
    from storage.lock import MigrationFileLock

    private = paths.get_state_dir() / 'mobile' / 'mobile.sqlite3'
    contents = private.read_bytes()
    with closing(sqlite3.connect(paths.get_sqlite_state_path())) as db:
        receipt = cut._phase(db)
    assert receipt['phase'] == 'main' and receipt['file'] is True
    code = '''
import json, os, sys
from types import SimpleNamespace
import main
from tests.fixtures.device_test_helpers import measure_device_boundary
from vibe import device_cutover_handoff as h, runtime
h.processes.psutil.pids = lambda: [os.getpid()]
try:
    with measure_device_boundary() as timing:
        with main._shipping_preparation() as prepare:
            prepare(SimpleNamespace(platform='avibe'))
    print(json.dumps({
        'state': prepare.device_storage.state,
        'staged': getattr(prepare, 'device_staged_generation', None),
        'boundary_elapsed': timing.boundary_elapsed,
        'budget': timing.budget,
        'whole_elapsed': timing.whole_elapsed,
    }), flush=True)
finally:
    if runtime.current_process_owns_service_instance():
        runtime.release_service_instance_lock()
'''
    for case, expected_state in [('busy', 'waiting'), ('missing', 'unusable')]:
        with ExitStack() as stack:
            if case == 'missing':
                retained = private.rename(tmp_path / 'retained-private')
                stack.callback(retained.rename, private)
            else:
                stack.enter_context(MigrationFileLock(private.with_suffix('.migration.lock'), timeout_seconds=0))
            completed = subprocess.run(
                [sys.executable, '-c', code],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=45,
            )
            assert completed.returncode == 0, completed.stderr or completed.stdout
            outcome = json.loads(completed.stdout.strip().splitlines()[-1])
            assert outcome['state'] == expected_state
            assert outcome['staged'] is None
            assert_boundary_within_budget(
                outcome['boundary_elapsed'],
                budget=outcome['budget'],
                whole_elapsed=outcome['whole_elapsed'],
                state=outcome['state'],
                context=f'handoff_issuer[{case}]',
            )
            with closing(sqlite3.connect(paths.get_sqlite_state_path())) as db:
                assert cut._phase(db) == receipt
                unusable = db.execute('SELECT value_json FROM state_meta WHERE key=?', (UNUSABLE_KEY,)).fetchone()
                assert (unusable is not None) is (case == 'missing')
            assert not list(private.parent.glob('baseline-*'))
            if case == 'missing':
                assert not os.path.lexists(private)
        assert private.read_bytes() == contents
    with closing(sqlite3.connect(paths.get_sqlite_state_path())) as db, db:
        db.execute('DELETE FROM state_meta WHERE key=?', (UNUSABLE_KEY,))


@pytest.mark.parametrize('fault', ['before-proof', 'during-bootstrap', 'after-main', 'after-private'])
def test_dead_holder_never_leaves_admission_for_the_next_start(monkeypatch, tmp_path, fault, released_device_data):
    # No listeners, signals, or machine-wide process inventory on a developer
    # host. A dying test process exercises real SQLite and both kernel locks.
    from types import SimpleNamespace
    import main as service
    from tests.test_device_health_release_compat import phone_env

    home = tmp_path / 'home'
    home.mkdir(mode=0o700)
    env = {**phone_env(home), 'TMPDIR': os.environ.get('TMPDIR', str(tmp_path))}
    monkeypatch.setenv('AVIBE_HOME', env['AVIBE_HOME'])
    if fault != 'during-bootstrap':
        _seed_released_main(monkeypatch)
        released_device_data()
    code = '''
import os, sys
from types import SimpleNamespace
import main
from vibe import device_cutover_handoff as handoff
fault = sys.argv[1]
handoff.processes.psutil.pids = lambda: [os.getpid()]
if fault == 'before-proof':
    handoff.processes.discover = lambda **kw: os._exit(71)
elif fault == 'during-bootstrap':
    from sqlalchemy import event
    from sqlalchemy.engine import Engine
    @event.listens_for(Engine, 'after_cursor_execute')
    def die_during_ddl(conn, cursor, sql, *rest):
        if sql.lstrip().upper().startswith('CREATE TABLE'):
            os._exit(71)
elif fault in ('after-main', 'after-private'):
    real_popen = handoff.subprocess.Popen
    marker = 'from vibe.device_cutover_handoff import _worker;_worker()'
    if fault == 'after-main':
        hook = (
            'import os\\n'
            'from storage import device_cutover as _cut\\n'
            '_cut._commit_private = lambda *a, **kw: os._exit(71)\\n'
        )
    else:
        hook = (
            'import os\\n'
            'from storage import device_cutover as _cut\\n'
            '_orig_commit = _cut._commit_private\\n'
            'def _interrupted(*a, **kw):\\n'
            '    _orig_commit(*a, **kw)\\n'
            '    os._exit(71)\\n'
            '_cut._commit_private = _interrupted\\n'
        )
    def hooked(cmd, *args, **kwargs):
        args_list = list(cmd)
        idx = args_list.index('-c') + 1
        args_list[idx] = args_list[idx].replace(marker, hook + marker, 1)
        return real_popen(args_list, *args, **kwargs)
    handoff.subprocess.Popen = hooked
with main._shipping_preparation() as prepare:
    prepare(SimpleNamespace(platform='avibe'))
if fault in ('after-main', 'after-private'):
    os._exit(71)
raise AssertionError('did not die at the selected boundary')
'''
    root = Path(__file__).resolve().parents[1]
    assert subprocess.run([sys.executable, '-c', code, fault], cwd=root, env=env, timeout=40).returncode == 71
    main_path = paths.get_sqlite_state_path()
    if fault == 'during-bootstrap':
        # The interrupted DDL never stamped a revision or wrote a cut receipt.
        if main_path.exists() and main_path.stat().st_size > 0:
            with closing(sqlite3.connect(main_path.as_uri() + '?mode=ro', uri=True)) as db:
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
                assert 'state_meta' not in tables
                if 'alembic_version' in tables:
                    assert db.execute('SELECT version_num FROM alembic_version').fetchall() == []
        expected_phase = None
    elif fault == 'before-proof':
        expected_phase = 'uninspected'
        assert _phase(main_path) == expected_phase
    else:
        expected_phase = 'main'
        assert _phase(main_path) == expected_phase

    if fault == 'after-main':
        _check_partial_recovery_states(root, tmp_path, env)
        blocker = handoff.processes.Blocker(fake_pid(), '987.25', 'python module main', 'origin_unresolved')

        def incomplete(**_):
            raise handoff.processes.CoverageUnknown(blocker)

        with monkeypatch.context() as m:
            # The child committed the main seal and exited before pairing. A new
            # non-device connection must work without recreating sealed tables.
            from sqlalchemy import event
            from sqlalchemy.engine import Engine
            from storage.sessions_service import RESERVATION_ABSENT, SQLiteSessionsService

            attempted = []

            def observe_ddl(conn, _record):
                def authorize(action, name, *_):
                    if action == sqlite3.SQLITE_CREATE_TABLE and name in cut.MAIN_TABLES:
                        attempted.append(name)
                    return sqlite3.SQLITE_OK
                conn.set_authorizer(authorize)

            event.listen(Engine, 'connect', observe_ddl, insert=True)
            try:
                with closing(SQLiteSessionsService(main_path)) as sessions:
                    assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT
            finally:
                event.remove(Engine, 'connect', observe_ddl)
            assert not attempted
            with closing(sqlite3.connect(main_path)) as db:
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
                assert set(cut.MAIN_TABLES).isdisjoint(tables)
                assert {cut.PREFIX + name for name in cut.MAIN_TABLES} <= tables
            m.setattr(handoff.processes, 'discover', incomplete)
            try:
                with service._shipping_preparation() as prepare:
                    prepare(SimpleNamespace(platform='avibe'))
                assert prepare.device_storage.state == 'waiting'
                assert not getattr(prepare, 'device_staged_generation', None)
                assert _phase(main_path) == 'main'
            finally:
                if runtime.current_process_owns_service_instance():
                    runtime.release_service_instance_lock()

    # Recovery always gets a fresh proof; while a prior UI is live it waits
    # without touching private storage, and finishes once that UI exits.
    pkg = prior_install(tmp_path / 'retiree')
    (pkg / '__init__.py').touch()
    (pkg / 'ui_server.py').write_text('def run_ui_server():\n    pass\n')
    settle_launch_files()
    private = paths.get_state_dir() / 'mobile' / 'mobile.sqlite3'
    private_before = private.read_bytes() if private.exists() else None
    with subprocess.Popen(
        [sys.executable, '-c', 'from vibe.ui_server import run_ui_server; '
         'run_ui_server(); import sys; print("draining", flush=True); sys.stdin.readline()'],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, cwd=pkg.parent, env=env,
    ) as p:
        monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [p.pid, os.getpid()])
        assert p.stdout.readline().strip() == 'draining'
        try:
            with service._shipping_preparation() as prepare:
                prepare(SimpleNamespace(platform='avibe'))
            assert prepare.device_storage.state == 'waiting'
            assert not getattr(prepare, 'device_staged_generation', None)
            assert not list(paths.get_state_dir().glob('mobile/baseline-*'))
            assert (private.read_bytes() if private.exists() else None) == private_before
            if expected_phase is not None:
                assert _phase(main_path) == expected_phase
        finally:
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()
            reap_child(p)

    # Prior UI has exited: the next ordinary start finishes recovery cleanly.
    monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid()])
    try:
        def _run_ready(n: int):
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()
            with measure_device_boundary(label=f'handoff_issuer[{fault}]:ready[{n}]') as t:
                with service._shipping_preparation() as p:
                    p(SimpleNamespace(platform='avibe'))
            return p, t

        prepare, _ = start_until_ready(
            _run_ready,
            label=f'handoff_issuer[{fault}]:ready',
            registry=main_path,
            private_path=private,
            on_budget_exhausted=lambda _p, _t, _n: runtime.release_service_instance_lock(),
        )
        assert prepare.device_storage.state == 'ready'
        assert len(prepare.device_staged_generation) == 32
        assert _phase(main_path) == 'paired'
        with closing(sqlite3.connect(main_path.as_uri() + '?mode=ro', uri=True)) as db:
            db.execute('BEGIN')
            assert (cut.open_paired_source(db).private is None) is (fault == 'during-bootstrap')
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()
