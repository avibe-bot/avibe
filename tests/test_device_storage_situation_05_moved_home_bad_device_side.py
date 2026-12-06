"""Situation 05: moved home with damaged proof copies (S3), unreadable Health file (S4), or failed carry-over (S5)."""
from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import sqlite3
import stat

import httpx
import pytest

from config import paths
from config.v2_config import V2Config
from core import device_channel_release
from storage import device_cutover as cut
from storage.db import dispose_cached_sqlite_engines
from storage.importer import repair_sqlite_state, reset_ensured_sqlite_state
from storage.sessions_service import RESERVATION_ABSENT, SQLiteSessionsService
from tests.fixtures.device_serving_origin import serving_prepared_origin
from tests.fixtures.device_test_helpers import (
    BoundaryMeasurement,
    measure_device_boundary,
    start_until_ready,
)
from vibe import device_cutover_processes, runtime
from vibe.device_storage_state import RESTAGE_KEY

CASES = [
    # S3: damaged proof copies under state/mobile/baseline-<cut>/ (paragraph d -> unusable)
    ('s3_damaged_main_image', 'health'),
    ('s3_damaged_private_image', 'health'),
    ('s3_damaged_manifest', 'health'),
    ('s3_missing_baseline_image', 'health'),
    ('s3_extra_baseline_entry', 'health'),
    ('s3_wrong_baseline_mode', 'health'),
    # S4: live Health / device file has become unreadable bytes (paragraph d -> unusable)
    ('s4_health_file_notadb', 'health'),
    ('s4_health_file_truncated', 'health'),
    ('s4_health_file_unreadable_mode', 'health'),
    ('s4_late_device_store_notadb', 'alarm'),
    # S5: carry-over of old alarms and Health requests fails after pairing (paragraph d -> unusable)
    ('s5_alarm_mismatched_staged_cut', 'alarm'),
    ('s5_alarm_conflicting_main_receipt', 'alarm'),
    ('s5_alarm_damaged_staged_table', 'alarm'),
    ('s5_health_malformed_request_id', 'health'),
    ('s5_health_unknown_request_state', 'health'),
]


def _snapshot_tree(root: Path) -> list[tuple]:
    entries = []
    if not root.exists():
        return entries
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        filenames.sort()
        base = Path(dirpath)
        for name in dirnames:
            path = base / name
            st = path.lstat()
            entries.append((str(path.relative_to(root)), 'dir', stat.S_IMODE(st.st_mode)))
        for name in filenames:
            path = base / name
            st = path.lstat()
            mode = stat.S_IMODE(st.st_mode)
            if os.access(path, os.R_OK):
                entries.append((str(path.relative_to(root)), 'file', mode, path.read_bytes()))
            else:
                entries.append((str(path.relative_to(root)), 'unreadable', mode, st.st_ino, st.st_size, st.st_mtime_ns))
    return entries


def _cold_start(cfg: V2Config, *, label: str = 's05', record: bool = True) -> tuple[object, BoundaryMeasurement]:
    import main

    dispose_cached_sqlite_engines()
    reset_ensured_sqlite_state()
    with measure_device_boundary(label=label, record=record) as timing:
        with main._shipping_preparation() as prepare:
            prepare(cfg)
    return prepare, timing


def _cold_start_until_ready(
    cfg: V2Config, *, label: str, reg: Path, private_path: Path | None = None,
) -> tuple[object, BoundaryMeasurement]:
    def _attempt(n: int):
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()
        return _cold_start(cfg, label=f'{label}[{n}]', record=True)

    def _check_waiting(prepare, _timing, _n):
        assert runtime.current_process_owns_service_instance()
        assert not getattr(prepare, 'device_staged_generation', None)
        runtime.release_service_instance_lock()

    return start_until_ready(
        _attempt,
        label=label,
        registry=reg,
        private_path=private_path,
        on_budget_exhausted=_check_waiting,
    )


def _phase_record(reg: Path) -> dict:
    with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
        raw = db.execute("SELECT value_json FROM state_meta WHERE key='device.storage.cut.v1'").fetchone()
    assert raw is not None
    return json.loads(raw[0])


def _setup_faulted_moved_home(tmp_path: Path, monkeypatch, released_device_data, case: str, seed_kind: str):
    if case in ('s3_wrong_baseline_mode', 's4_health_file_unreadable_mode'):
        if os.name == 'nt' or (hasattr(os, 'geteuid') and os.geteuid() == 0):
            pytest.skip('POSIX non-root mode enforcement required')

    instance = tmp_path / 'instance'
    monkeypatch.setenv('AVIBE_HOME', str(instance))
    monkeypatch.delenv('AVIBE_SESSION_ID', raising=False)
    # No other Avibe process owns this temporary home; do not enumerate live desktop processes.
    monkeypatch.setattr(device_cutover_processes.psutil, 'pids', lambda: [os.getpid()])

    cfg = V2Config.default()
    cfg.save()
    reg = paths.get_sqlite_state_path()
    mobile_dir = reg.parent / 'mobile'
    assert reg.resolve().is_relative_to(tmp_path.resolve())
    assert mobile_dir.resolve().is_relative_to(tmp_path.resolve())

    with monkeypatch.context() as prior:
        prior.setattr(device_channel_release, 'SHIPS_V1', False)
        repair_sqlite_state(primary_platform=cfg.platform, include_counts=False)
    released_device_data(kind=seed_kind)

    private = mobile_dir / 'mobile.sqlite3'
    if case in ('s5_health_malformed_request_id', 's5_health_unknown_request_state'):
        with closing(sqlite3.connect(private)) as db, db:
            if case == 's5_health_malformed_request_id':
                db.execute("UPDATE requests SET id='bad-request-id'")
            else:
                db.execute("UPDATE requests SET state='unexpected'")
        # Move commits phase='paired' with the real released request frozen into baseline-<cut>/private.sqlite3,
        # then fails carry-over inside stage_paired_start().
        try:
            first, first_timing = _cold_start(cfg, label=f's05[{case}]:setup-unusable')
            first_timing.assert_within_budget(context=f's05[{case}]:setup-unusable')
            assert _phase_record(reg)['phase'] == 'paired'
            assert first.device_storage.state == 'unusable'
            assert not getattr(first, 'device_staged_generation', None)
        finally:
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()
        return cfg, reg, mobile_dir

    # Perform the initial move cleanly to reach a real paired home.
    try:
        first, _ = _cold_start_until_ready(cfg, label=f's05[{case}]:setup-move', reg=reg, private_path=private)
        assert first.device_storage.state == 'ready'
        assert first.device_staged_generation
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()

    # For S3 cases, run one clean paired start first so the verified baseline fingerprint is cached.
    if case.startswith('s3_'):
        try:
            cached_run, _ = _cold_start_until_ready(cfg, label=f's05[{case}]:setup-cached', reg=reg, private_path=private)
            assert cached_run.device_storage.state == 'ready'
        finally:
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()

    record = _phase_record(reg)
    assert record['phase'] == 'paired'
    [baseline] = list(mobile_dir.glob('baseline-*'))
    late_store = mobile_dir / 'device-v1.sqlite3'
    other_cut = ('1' if record['cut'][0] == '0' else '0') + record['cut'][1:]

    if case == 's3_damaged_main_image':
        (baseline / 'main.sqlite3').write_bytes(b'damaged main proof image')
    elif case == 's3_damaged_private_image':
        (baseline / 'private.sqlite3').write_bytes(b'damaged private proof image')
    elif case == 's3_damaged_manifest':
        (baseline / 'manifest').write_bytes(b'not a valid manifest')
    elif case == 's3_missing_baseline_image':
        (baseline / 'private.sqlite3').unlink()
    elif case == 's3_extra_baseline_entry':
        stray = baseline / 'unexpected.txt'
        stray.write_bytes(b'extra entry')
        stray.chmod(0o600)
    elif case == 's3_wrong_baseline_mode':
        baseline.chmod(0o755)
    elif case == 's4_health_file_notadb':
        private.write_bytes(b'not a Health database')
    elif case == 's4_health_file_truncated':
        private.write_bytes(private.read_bytes()[:512])
    elif case == 's4_health_file_unreadable_mode':
        private.chmod(0o000)
    elif case == 's4_late_device_store_notadb':
        assert late_store.is_file()
        late_store.write_bytes(b'not a late device database')
    elif case == 's5_alarm_mismatched_staged_cut':
        with closing(sqlite3.connect(late_store)) as db, db:
            updated = db.execute('UPDATE channel_legacy_items SET cut=?', (other_cut,)).rowcount
            assert updated == 1
    elif case == 's5_alarm_conflicting_main_receipt':
        with closing(sqlite3.connect(reg)) as db, db:
            updated = db.execute(
                "UPDATE state_meta SET value_json=? WHERE key='device.legacy.schedule.v1:no-targets'",
                (json.dumps(other_cut),),
            ).rowcount
            assert updated == 1
    elif case == 's5_alarm_damaged_staged_table':
        with closing(sqlite3.connect(late_store)) as db, db:
            db.execute('DROP TABLE channel_legacy_items')
            db.execute('CREATE TABLE channel_legacy_items(id TEXT PRIMARY KEY)')
    else:
        raise AssertionError(f'unhandled case {case}')

    return cfg, reg, mobile_dir


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize(('case', 'seed_kind'), CASES, ids=[c for c, _ in CASES])
def test_moved_home_with_bad_device_side_starts_unusable_and_clears(
    tmp_path, monkeypatch, released_device_data, case, seed_kind
):
    """Paragraph d (S3, S4, S5) and paragraph h (Clear): service starts within 10s, boundary returns 'unusable',
    old device bytes stay untouched until Clear, non-device lookup works, and Clear restores a fresh empty store.
    """
    cfg, reg, mobile_dir = _setup_faulted_moved_home(tmp_path, monkeypatch, released_device_data, case, seed_kind)
    before = _snapshot_tree(mobile_dir)
    assert before

    with ExitStack() as stack:
        def release():
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()

        stack.callback(release)
        prepare, timing = _cold_start(cfg, label=f's05[{case}]:faulted')
        timing.assert_within_budget(context=f's05[{case}]:faulted')
        runtime.mark_service_instance_started()
        assert runtime.service_instance_started(os.getpid())
        assert prepare.device_storage.state == 'unusable'
        assert not getattr(prepare, 'device_staged_generation', None)

        with closing(SQLiteSessionsService(reg)) as sessions:
            assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT

        assert _snapshot_tree(mobile_dir) == before

        origin, _ = stack.enter_context(serving_prepared_origin(monkeypatch, prepare))
        with httpx.Client(base_url=origin, trust_env=False) as browser:
            page = browser.get('/api/devices', headers={'Accept-Language': 'en'})
            assert page.status_code == 200, page.text
            body = page.json()
            assert body['device_storage']['state'] == 'unusable'
            assert 'next' in body['device_storage']
            assert body['device_clear_action'] == {'method': 'POST', 'path': '/api/devices/storage/clear'}

            token = browser.get('/api/csrf-token').json()['csrf_token']
            headers = {'Origin': origin, 'X-Vibe-CSRF-Token': token}
            cleared = browser.post('/api/devices/storage/clear', json={}, headers=headers)
            assert cleared.status_code == 200, cleared.text
            assert cleared.json() == {'ok': True, 'purged': True}

            after_page = browser.get('/api/devices', headers={'Accept-Language': 'en'}).json()
            assert after_page['device_storage']['state'] == 'waiting'
            assert after_page['device_clear_action'] is None

        assert not mobile_dir.exists()
        assert not list(reg.parent.glob('.device-retired-*'))
        with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
            for table in (
                'device_health_links',
                'device_sealed_system_schedule_operations',
                'device_sealed_system_schedule_attempts',
            ):
                assert not db.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone()
            assert not db.execute(
                "SELECT 1 FROM state_meta WHERE key GLOB 'device.storage.retired.v1:*' "
                "OR key IN ('device.storage.unusable.v1', 'device.storage.clear-cleanup.v1') "
                "OR key GLOB 'device.legacy.*' OR key GLOB 'device.health.*'"
            ).fetchone()

    # After Clear, the next ordinary start reaches ready with a fresh empty device store.
    try:
        restarted, _ = _cold_start_until_ready(cfg, label=f's05[{case}]:post-clear', reg=reg)
        assert restarted.device_storage.state == 'ready'
        assert restarted.device_staged_generation
        runtime.mark_service_instance_started()
        assert runtime.service_instance_started(os.getpid())
        with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
            db.execute('BEGIN')
            assert cut.open_paired_source(db).existing_store() is None
            assert not db.execute('SELECT 1 FROM state_meta WHERE key=?', (RESTAGE_KEY,)).fetchone()
        with closing(SQLiteSessionsService(reg)) as sessions:
            assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()
