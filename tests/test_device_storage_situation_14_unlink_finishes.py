"""Situation 14 (S31): authorized unlink finishes even when old Health storage cannot be opened or purged."""
from __future__ import annotations

from contextlib import closing
import ipaddress
import json
import os
import shutil
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from config import paths
from config.v2_config import RemoteAccessConfig, V2Config, config_file_lock
from storage import device_pool_erase
from storage.device_cutover import open_paired_source, require_completed_main
from storage.sessions_service import RESERVATION_ABSENT, SQLiteSessionsService
from tests.fixtures.device_test_helpers import (
    BoundaryMeasurement,
    measure_device_boundary,
    reap_child,
    start_until_ready,
)
from tests.test_pairing_recovery import _response
from tests.test_remote_access_vibe_cloud import _config
from vibe import (
    binding_admission as gate,
    binding_reset as reset,
    desktop_local_instance as local,
    device_cutover_processes,
    direct_certificates,
    remote_access as remote,
    runtime,
)
from vibe.device_storage_state import RESTAGE_KEY, UNUSABLE_KEY


def _restore_writable(root: Path) -> None:
    if not os.path.lexists(root):
        return
    try:
        if root.is_dir() and not root.is_symlink():
            root.chmod(0o700)
            for child in root.rglob('*'):
                if child.is_symlink():
                    continue
                child.chmod(0o700 if child.is_dir() else 0o600)
        elif not root.is_symlink():
            root.chmod(0o600)
    except OSError:
        pass


def _seed_former_health_day(private_path: Path) -> str:
    with closing(sqlite3.connect(private_path.as_uri() + '?mode=rw', uri=True)) as db, db:
        device_id = db.execute('SELECT id FROM devices LIMIT 1').fetchone()[0]
        db.execute(
            'INSERT INTO health_days(device_id, metric, day, item, received_at) VALUES(?,?,?,?,?)',
            (device_id, 'steps', '2026-11-01', '{"count": 4321}', '2026-11-01T00:00:00Z'),
        )
    return device_id


def _run_real_start(config: V2Config, *, label: str = 's14') -> tuple[str, str | None, BoundaryMeasurement]:
    import main

    with measure_device_boundary(label=label, record=True) as timing:
        with main._shipping_preparation() as prepare:
            prepare(config)
    runtime.mark_service_instance_started()
    assert runtime.service_instance_started(os.getpid())
    return prepare.device_storage.state, getattr(prepare, 'device_staged_generation', None), timing


def _run_real_start_until_ready(
    config: V2Config, *, label: str, registry: Path, private_path: Path | None = None,
) -> tuple[str, str | None, BoundaryMeasurement]:
    def _attempt(n: int):
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()
        state, generation, timing = _run_real_start(config, label=f'{label}[{n}]')
        return (state, generation), timing

    def _check_waiting(pair, _timing, _n):
        assert runtime.service_instance_started(os.getpid())
        assert not pair[1]
        runtime.release_service_instance_lock()

    (state, generation), timing = start_until_ready(
        _attempt,
        label=label,
        registry=registry,
        private_path=private_path,
        on_budget_exhausted=_check_waiting,
    )
    return state, generation, timing


@pytest.mark.no_sqlite_template
def test_new_registry_does_not_adopt_health_written_afterwards(tmp_path, monkeypatch, released_device_data):
    """Paragraph j: a later released writer is not evidence this registry owned its store."""
    from storage.importer import repair_sqlite_state

    home = tmp_path / 'instance'
    monkeypatch.setenv('AVIBE_HOME', str(home))
    monkeypatch.setattr(device_cutover_processes.psutil, 'pids', lambda: [os.getpid()])
    config = _config()
    config.save()
    registry = paths.get_sqlite_state_path()
    assert registry.resolve().is_relative_to(tmp_path.resolve())
    repair_sqlite_state(primary_platform=config.platform, include_counts=False)
    with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute("SELECT value_json FROM state_meta WHERE key='device.storage.new-registry.v1'").fetchone()
    released_device_data(kind='health')
    private = registry.parent / 'mobile' / 'mobile.sqlite3'
    assert _seed_former_health_day(private)
    before = private.read_bytes()
    try:
        state, generation, timing = _run_real_start(config, label='s14[new-registry]')
        timing.assert_within_budget(context='s14[new-registry]')
        assert state == 'unusable' and not generation
        assert private.read_bytes() == before
        with closing(SQLiteSessionsService(registry)) as sessions:
            assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize(
    'variant',
    [
        'unmoved-predecessor',
        'corrupt-store',
        'unreadable-mode',
        'locked-by-writer',
        'frozen-queue-mismatch',
        'ambiguous-artifacts',
        'cannot-be-purged',
    ],
)
def test_unlink_finishes_unblocks_pairing_and_starts_ready_without_serving_old_store(
    tmp_path, monkeypatch, tagged_device_seed, variant
):
    """Paragraph i / S31: unlink puts unopenable or unpurgeable Health data out of use, unblocks pairing, and next start is ready."""
    home = tmp_path / 'instance'
    monkeypatch.setenv('AVIBE_HOME', str(home))
    registry = paths.get_sqlite_state_path()
    assert registry.resolve().is_relative_to(tmp_path.resolve())

    # Copy the released writer's complete paired home, not just its Health file.
    # This preserves the order of a real upgrade: main, phone link, acknowledged day.
    shutil.copytree(tagged_device_seed('pair'), home, dirs_exist_ok=True)
    cfg = _config()
    cfg.remote_access = RemoteAccessConfig()
    cfg.save()
    monkeypatch.setattr(
        remote,
        '_resolve_pairing_backend_addresses',
        lambda host, port: (ipaddress.ip_address('93.184.216.34'),),
    )
    calls = []

    def redeem(url, payload, **kwargs):
        calls.append((url, payload['pairing_key']))
        return _response('inst_B' if payload['pairing_key'] == 'key_B' else 'inst_A')

    monkeypatch.setattr(remote, '_json_request', redeem)
    monkeypatch.setattr(remote, 'start', lambda config: {'ok': True, 'running': True})
    monkeypatch.setattr(
        remote,
        'status',
        lambda config=None, **kwargs: {'ok': True, 'paired': True, 'running': True},
    )
    monkeypatch.setattr(remote, '_report_runtime_status_async', lambda *args, **kwargs: None)
    monkeypatch.setattr(remote, 'stop', lambda _: {'ok': True})
    monkeypatch.setattr(remote, '_stop_direct_lifecycle_before_pairing_discard', lambda _: None)
    monkeypatch.setattr(direct_certificates, 'discard_direct_certificates', lambda: None)
    monkeypatch.setattr(device_cutover_processes.psutil, 'pids', lambda: [os.getpid()])

    from tests.fixtures.registry_positions import parent_writer_context
    with parent_writer_context(monkeypatch, tmp_path):
        assert remote.pair('key_A', 'https://backend.test')['ok']
        cfg = V2Config.load()
        cfg.remote_access.vibe_cloud.enabled = False
        cfg.save()
        local.ensure_installation_id()

    mobile_dir = registry.parent / 'mobile'
    private_path = mobile_dir / 'mobile.sqlite3'
    with closing(sqlite3.connect(private_path.as_uri() + '?mode=ro', uri=True)) as db:
        former_device, = db.execute('SELECT device_id FROM health_days').fetchone()
    assert former_device

    locker = None
    locked_dir = None
    try:
        if variant != 'unmoved-predecessor':
            try:
                state, generation, _ = _run_real_start_until_ready(
                    V2Config.load(), label=f's14[{variant}]:initial', registry=registry, private_path=private_path,
                )
                assert state == 'ready' and generation
            finally:
                if runtime.current_process_owns_service_instance():
                    runtime.release_service_instance_lock()

        if variant == 'corrupt-store':
            private_path.write_bytes(b'corrupt former Health store bytes')
            try:
                state, generation, timing = _run_real_start(V2Config.load(), label=f's14[{variant}]:corrupt')
                timing.assert_within_budget(context=f's14[{variant}]:corrupt')
                assert state == 'unusable' and not generation
            finally:
                if runtime.current_process_owns_service_instance():
                    runtime.release_service_instance_lock()
            with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
                assert db.execute('SELECT value_json FROM state_meta WHERE key=?', (UNUSABLE_KEY,)).fetchone()
        elif variant == 'unreadable-mode':
            if hasattr(os, 'geteuid') and os.geteuid() == 0:
                pytest.skip('root ignores chmod 0o000')
            private_path.chmod(0o000)
            with pytest.raises(PermissionError):
                private_path.read_bytes()
        elif variant == 'locked-by-writer':
            hold_script = (
                'import sqlite3, sys\n'
                'conn = sqlite3.connect(sys.argv[1], isolation_level=None)\n'
                'conn.execute("BEGIN EXCLUSIVE")\n'
                'print("locked", flush=True)\n'
                'sys.stdin.readline()\n'
                'conn.close()\n'
            )
            env = {k: os.environ[k] for k in ('HOME', 'AVIBE_HOME', 'PATH', 'SYSTEMROOT', 'TMPDIR') if k in os.environ}
            locker = subprocess.Popen(
                [sys.executable, '-IB', '-c', hold_script, str(private_path)],
                cwd=tmp_path,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            )
            assert locker.stdout.readline().strip() == 'locked'
            with pytest.raises(sqlite3.OperationalError):
                with closing(sqlite3.connect(private_path.as_uri() + '?mode=rw', uri=True, timeout=0)) as probe:
                    probe.execute('BEGIN IMMEDIATE')
        elif variant == 'frozen-queue-mismatch':
            stale_intent = {
                'nonce': 'a' * 32,
                'file': 'b' * 32,
                'queue': 'c' * 32,
                'caller': 'binding-reset',
                'session': None,
                'at': '2026-11-01T00:00:00+00:00',
            }
            with closing(sqlite3.connect(registry.as_uri() + '?mode=rw', uri=True)) as db, db:
                db.execute(
                    'INSERT OR REPLACE INTO state_meta(key, value_json, updated_at) VALUES(?,?,CURRENT_TIMESTAMP)',
                    ('device_channel_queue_incarnation_v1', json.dumps({'incarnation': 'd' * 32})),
                )
                db.execute(
                    'INSERT OR REPLACE INTO state_meta(key, value_json, updated_at) VALUES(?,?,CURRENT_TIMESTAMP)',
                    ('device.health.erase-root.v1', json.dumps(stale_intent)),
                )
        elif variant == 'ambiguous-artifacts':
            # Hand-deleted private DB leaving an orphan WAL sidecar and broken baseline.
            private_path.unlink()
            (mobile_dir / 'mobile.sqlite3-wal').write_bytes(b'orphan wal bytes')
            for baseline in mobile_dir.glob('baseline-*'):
                (baseline / 'manifest').unlink(missing_ok=True)
        elif variant == 'cannot-be-purged':
            if hasattr(os, 'geteuid') and os.geteuid() == 0:
                pytest.skip('root ignores directory mode 0o500')
            locked_dir = mobile_dir / 'locked'
            locked_dir.mkdir(mode=0o700)
            (locked_dir / 'held').write_bytes(b'former owner quarantined bytes')
            locked_dir.chmod(0o500)

        with gate.admitted('reset'), config_file_lock():
            reset._seal(V2Config.load())

        assert gate.reset_in_progress()
        assert remote.pair('key_B', 'https://backend.test')['error'] == 'operation_in_progress'
        assert len(calls) == 1

        if variant == 'unmoved-predecessor':
            from tests.fixtures.registry_positions import parent_missing_application_schema, prepare_uninspected_main
            if parent_missing_application_schema(registry):
                # Retry only after the service owner has prepared the ordinary registry;
                # private Health has never been staged, opened for serving, or detached.
                assert remote._drive_pending_pairing() == (True, 60)
                assert reset._read()['phase'] == 'retire' and gate.reset_in_progress()
                assert private_path.is_file() and len(calls) == 1
                prepare_uninspected_main(V2Config.load(), registry)
        assert remote._drive_pending_pairing() == (True, 1)
        assert not gate.reset_in_progress()
        assert not V2Config.load().remote_access.vibe_cloud.instance_id
        assert local._installation_id() is None
        assert not os.path.lexists(mobile_dir)

        retired_dir = None
        if variant == 'cannot-be-purged':
            with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
                retired_rows = db.execute(
                    'SELECT key, value_json FROM state_meta WHERE key GLOB ?',
                    (device_pool_erase.RETIRED + '*',),
                ).fetchall()
            assert len(retired_rows) == 1
            retired_token = json.loads(retired_rows[0][1])['token']
            retired_dir = registry.parent / ('.device-retired-' + retired_token)
            assert retired_dir.is_dir()
            assert (retired_dir / 'locked' / 'held').read_bytes() == b'former owner quarantined bytes'

        assert remote.pair('key_B', 'https://backend.test')['ok']
        assert V2Config.load().remote_access.vibe_cloud.instance_id == 'inst_B'
        assert len(calls) == 2

        try:
            state, generation, _ = _run_real_start_until_ready(
                V2Config.load(), label=f's14[{variant}]:post-unlink', registry=registry,
            )
            assert state == 'ready'
            assert generation
        finally:
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()

        with closing(SQLiteSessionsService(registry)) as sessions:
            assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT

        # Security boundary (paragraph i): next owner is never served former owner's data.
        with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
            db.execute('BEGIN')
            require_completed_main(db)
            source = open_paired_source(db)
            assert source.private is None
            assert source.existing_store() is None
            # An empty paired generation installs a directory sentinel at the old filename, never a SQLite file.
            assert private_path.is_dir() and not private_path.is_file()
            for key in (UNUSABLE_KEY, RESTAGE_KEY, 'device.health.erase-root.v1', 'device_channel_queue_incarnation_v1'):
                assert db.execute('SELECT 1 FROM state_meta WHERE key=?', (key,)).fetchone() is None
            for table in ('device_channel_links', 'device_health_links', 'device_sealed_system_schedule_operations'):
                assert db.execute(f'SELECT count(*) FROM {table}').fetchone() == (0,)

        with source.mobile_store(create=True).transaction(read_only=True) as next_db:
            assert next_db.execute('SELECT count(*) FROM devices').fetchone()[0] == 0
            assert next_db.execute('SELECT count(*) FROM health_days').fetchone()[0] == 0

        if variant == 'cannot-be-purged':
            assert retired_dir is not None and retired_dir.is_dir()
            _restore_writable(retired_dir)
            device_pool_erase.cleanup()
            assert not os.path.lexists(retired_dir)
            with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
                assert db.execute(
                    'SELECT 1 FROM state_meta WHERE key GLOB ?', (device_pool_erase.RETIRED + '*',)
                ).fetchone() is None
    finally:
        reap_child(locker)
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()
        _restore_writable(mobile_dir)
        for leftover in registry.parent.glob('.device-retired-*'):
            _restore_writable(leftover)
