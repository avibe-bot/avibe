"""Situation 03: Health folder deleted while expected (S9) or only partly left (S8, partial).

Service-first expectations:
- Paragraph b (S9 first case): before the main tables are moved, a registered Health store
  whose folder is gone cannot self-heal -> boundary returns 'unusable' and records it so
  later starts skip straight to serving until Clear.
- Paragraph c (S9 second case): after the main tables are moved (phase 'main' or 'sealed',
  receipt file=true) and the Health folder is gone -> boundary returns 'unusable', the
  service starts, and a new main database connection works.
- Paragraphs a & d (S8 control and partial loss): on a paired home, whole-folder absence or
  any partial loss / ambiguous remnant / unreadable Health directory -> boundary returns
  'unusable', the service starts, devices stay off, and whatever remains on disk is untouched.
"""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys

import pytest

from config import paths
from config.v2_config import V2Config
from core import device_channel_release
import main as service_main
from storage import device_cutover as cut
from storage.importer import repair_sqlite_state
from storage.sessions_service import RESERVATION_ABSENT, SQLiteSessionsService
from tests.fixtures.device_fresh_paired import started_pair
from tests.fixtures.device_moved_home import copy_released_empty_file
from tests.fixtures.device_test_helpers import assert_boundary_within_budget, record_boundary_timing
from vibe import runtime
from vibe.device_storage_state import UNUSABLE_KEY

_REPO_ROOT = Path(service_main.__file__).resolve().parent

_PARTIAL_SETUP_SCRIPT = '''import os, sys, time
sys.path.insert(0, sys.argv[1])
from config import paths
from storage import device_cutover as cut
from vibe import device_cutover_handoff as handoff
stop_at = sys.argv[2]
target_fn = '_commit_private' if stop_at == 'main' else '_publish_pair'
def interrupt(*args, **kwargs):
    os._exit(71)
setattr(cut, target_fn, interrupt)
reg = paths.get_sqlite_state_path().absolute()
deadline = time.monotonic() + 30.0
parent = handoff._parent(deadline)
with handoff._move_scope(reg, parent, deadline) as guard:
    cut.verify_sealed_source(guard=guard)
'''

_REAL_START_SCRIPT = '''import json, os, sys
sys.path.insert(0, sys.argv[1])
import main
from config.v2_config import V2Config
from tests.fixtures.device_test_helpers import measure_device_boundary
from vibe import device_cutover_processes, runtime
device_cutover_processes.psutil.pids = lambda: [os.getpid()]
try:
    with measure_device_boundary() as timing:
        with main._shipping_preparation() as prepare:
            prepare(V2Config.default())
    runtime.mark_service_instance_started()
    assert runtime.service_instance_started(os.getpid())
    print(json.dumps({
        'state': prepare.device_storage.state,
        'quiet': prepare.device_storage.quiet,
        'staged': bool(getattr(prepare, 'device_staged_generation', None)),
        'boundary_elapsed': timing.boundary_elapsed,
        'budget': timing.budget,
        'whole_elapsed': timing.whole_elapsed,
    }), flush=True)
finally:
    if runtime.current_process_owns_service_instance():
        runtime.release_service_instance_lock()
'''


def _child_env(instance: Path) -> dict[str, str]:
    env = {
        key: os.environ[key]
        for key in ('HOME', 'PATH', 'SYSTEMROOT', 'TMPDIR')
        if key in os.environ
    }
    env['AVIBE_HOME'] = str(instance)
    return env


def _run_real_start(instance: Path, tmp_path: Path, *, label: str = 's03') -> dict:
    assert instance.resolve().is_relative_to(tmp_path.resolve())
    proc = subprocess.run(
        [sys.executable, '-IB', '-c', _REAL_START_SCRIPT, str(_REPO_ROOT)],
        cwd=tmp_path,
        env=_child_env(instance),
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert proc.returncode == 0, (
        f'real start failed (exit {proc.returncode}): '
        f'stdout={proc.stdout!r} stderr={proc.stderr!r}'
    )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert lines, f'no start output; stderr={proc.stderr!r}'
    payload = json.loads(lines[-1])
    record_boundary_timing(
        label=label,
        state=payload['state'],
        boundary_elapsed=payload['boundary_elapsed'],
        budget=payload['budget'],
        whole_elapsed=payload['whole_elapsed'],
    )
    assert_boundary_within_budget(
        payload['boundary_elapsed'],
        budget=payload['budget'],
        whole_elapsed=payload['whole_elapsed'],
        state=payload['state'],
        context=label,
    )
    return payload


def _snapshot_tree(root: Path) -> dict[str, tuple[str, bytes | str | None]]:
    """Capture every file's bytes, directory, and symlink target without following links."""
    snapshot: dict[str, tuple[str, bytes | str | None]] = {}

    def walk(directory: Path) -> None:
        for entry in sorted(directory.iterdir(), key=lambda p: p.name):
            rel = entry.relative_to(root).as_posix()
            mode = entry.lstat().st_mode
            if stat.S_ISLNK(mode):
                snapshot[rel] = ('symlink', os.readlink(entry))
            elif stat.S_ISDIR(mode):
                snapshot[rel] = ('dir', None)
                walk(entry)
            else:
                snapshot[rel] = ('file', entry.read_bytes())

    walk(root)
    return snapshot


def _prepare_pre_cut_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, instance: Path) -> Path:
    monkeypatch.setenv('AVIBE_HOME', str(instance))
    reg = paths.get_sqlite_state_path()
    assert reg.resolve().is_relative_to(tmp_path.resolve())
    with monkeypatch.context() as prior:
        prior.setattr(device_channel_release, 'SHIPS_V1', False)
        repair_sqlite_state(primary_platform=V2Config.default().platform, include_counts=False)
    with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261201_0106',)]
    return reg


def _prepare_partial_file_true_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tagged_device_seed,
    instance: Path,
    *,
    stop_at_phase: str,
) -> Path:
    """Create a real partial cut (phase 'main' or 'sealed', file=True) with no registry links."""
    reg = _prepare_pre_cut_home(tmp_path, monkeypatch, instance)
    mobile_dir = reg.parent / 'mobile'
    copy_released_empty_file(tagged_device_seed, mobile_dir / 'mobile.sqlite3', tmp_path)

    runtime.acquire_service_instance_lock()
    try:
        service_main.prepare_sqlite_state(V2Config.default())
        setup_proc = subprocess.run(
            [sys.executable, '-IB', '-c', _PARTIAL_SETUP_SCRIPT, str(_REPO_ROOT), stop_at_phase],
            cwd=tmp_path,
            env=_child_env(instance),
            capture_output=True,
            text=True,
            timeout=25,
        )
        assert setup_proc.returncode == 71, (
            f'partial setup exited {setup_proc.returncode}: '
            f'stdout={setup_proc.stdout!r} stderr={setup_proc.stderr!r}'
        )
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()

    with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261201_0107',)]
        receipt = cut._phase(db)
        assert receipt['phase'] == stop_at_phase
        assert receipt['file'] is True
        assert not cut._registered(db)
    return reg


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize(
    'variant',
    [
        's9-before-main-health-link',
        's9-before-main-queue-incarnation',
        's9-before-main-health-source',
        's9-after-main-phase-main-file-true',
        's9-after-main-phase-sealed-file-true',
    ],
)
def test_s9_health_folder_deleted_while_expected_starts_unusable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tagged_device_seed,
    variant: str,
) -> None:
    """S9 (paragraphs b and c): deleting the Health folder while expected yields 'unusable'.

    - S9 first case (paragraph b): pre-cut home with device_health_links, queue incarnation,
      or device.health.source.v1:* in the main database and state/mobile/ deleted by hand.
    - S9 second case (paragraph c): partial cut (phase 'main' or 'sealed', receipt file=true)
      with state/mobile/ deleted by hand.
    """
    instance = tmp_path / 'instance'
    expected_link_rows = None
    expected_meta_key = None

    if variant == 's9-before-main-health-link':
        shutil.copytree(tagged_device_seed('pair'), instance)
        monkeypatch.setenv('AVIBE_HOME', str(instance))
        reg = paths.get_sqlite_state_path()
        assert reg.resolve().is_relative_to(tmp_path.resolve())
        with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
            expected_link_rows = db.execute('SELECT * FROM device_health_links').fetchall()
            assert expected_link_rows
    elif variant in ('s9-before-main-queue-incarnation', 's9-before-main-health-source'):
        reg = _prepare_pre_cut_home(tmp_path, monkeypatch, instance)
        copy_released_empty_file(tagged_device_seed, reg.parent / 'mobile/mobile.sqlite3', tmp_path)
        expected_meta_key = (
            'device_channel_queue_incarnation_v1'
            if variant == 's9-before-main-queue-incarnation'
            else 'device.health.source.v1:slot-1'
        )
        meta_val = '"fixture-incarnation"' if expected_meta_key.startswith('device_channel') else '{"source":"fixture"}'
        with closing(sqlite3.connect(reg)) as db, db:
            db.execute(
                'INSERT INTO state_meta(key, value_json, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)',
                (expected_meta_key, meta_val),
            )
            assert db.execute('SELECT count(*) FROM device_health_links').fetchone() == (0,)
    elif variant == 's9-after-main-phase-main-file-true':
        reg = _prepare_partial_file_true_home(
            tmp_path, monkeypatch, tagged_device_seed, instance, stop_at_phase='main'
        )
    else:
        assert variant == 's9-after-main-phase-sealed-file-true'
        reg = _prepare_partial_file_true_home(
            tmp_path, monkeypatch, tagged_device_seed, instance, stop_at_phase='sealed'
        )

    mobile_dir = reg.parent / 'mobile'
    assert mobile_dir.resolve().is_relative_to(tmp_path.resolve())
    assert mobile_dir.is_dir()
    shutil.rmtree(mobile_dir)
    assert not os.path.lexists(mobile_dir)

    result = _run_real_start(instance, tmp_path, label=f's03[{variant}]:start1')
    assert result['state'] == 'unusable'
    assert result['staged'] is False

    # A new non-device connection must work on the home (including S9 second case / S28).
    with closing(SQLiteSessionsService(reg)) as sessions:
        assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT

    # The deleted private DB must not be silently recreated, and existing registry expectations stay intact.
    assert not os.path.lexists(mobile_dir / 'mobile.sqlite3')
    assert not mobile_dir.exists() or not list(mobile_dir.glob('baseline-*'))
    with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT value_json FROM state_meta WHERE key=?', (UNUSABLE_KEY,)).fetchone() is not None
        if expected_link_rows is not None:
            assert db.execute('SELECT * FROM device_health_links').fetchall() == expected_link_rows
        if expected_meta_key is not None:
            assert db.execute('SELECT 1 FROM state_meta WHERE key=?', (expected_meta_key,)).fetchone() is not None

    # A second start skips straight to serving with 'unusable' recorded (paragraph b).
    second = _run_real_start(instance, tmp_path, label=f's03[{variant}]:start2')
    assert second['state'] == 'unusable'
    assert second['staged'] is False


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize(
    'variant',
    [
        's8-whole-folder-gone',
        's8-partial-baseline-missing-original-left',
        's8-partial-baseline-missing-orphan-sidecar',
        's8-partial-baseline-missing-lazy-db-left',
        's8-partial-baseline-missing-empty-sentinel-left',
        's8-partial-baseline-missing-wrong-marker',
        's8-partial-baseline-missing-symlink',
        's8-partial-unreadable-mobile-dir',
        's8-partial-baseline-entry-missing',
        's8-partial-live-deleted-baseline-left',
    ],
)
def test_s8_paired_health_folder_missing_or_partial_starts_unusable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tagged_device_seed,
    variant: str,
) -> None:
    """S8 control and partial loss (paragraphs a and d): paired home starts with 'unusable'.

    Covers whole-folder deletion (control) and every partial-loss layout from S8: missing
    baseline with original file, orphan sidecar, lazy DB, intact empty sentinel, wrong marker,
    or symlink; unreadable mobile directory; missing baseline member; and missing live DB
    with baseline left. Whatever remains on disk is left untouched.
    """
    if variant == 's8-partial-unreadable-mobile-dir' and os.name == 'nt':
        pytest.skip('POSIX directory mode 0o000 is not applicable on Windows')

    instance = tmp_path / 'instance'
    witnessed_empty = variant in (
        's8-partial-baseline-missing-lazy-db-left',
        's8-partial-baseline-missing-empty-sentinel-left',
        's8-partial-baseline-missing-wrong-marker',
    )

    if witnessed_empty:
        instance.mkdir(mode=0o700)
        monkeypatch.setenv('AVIBE_HOME', str(instance))
        config = V2Config.default()
    else:
        shutil.copytree(tagged_device_seed('pair'), instance)
        monkeypatch.setenv('AVIBE_HOME', str(instance))
        config = V2Config.load()

    reg = paths.get_sqlite_state_path()
    assert reg.resolve().is_relative_to(tmp_path.resolve())

    with started_pair(monkeypatch, config, test_root=tmp_path) as source:
        baseline = source.baseline
        mobile_dir = reg.parent / 'mobile'
        old = mobile_dir / 'mobile.sqlite3'
        assert baseline.resolve().is_relative_to(tmp_path.resolve())
        assert mobile_dir.resolve().is_relative_to(tmp_path.resolve())
        if variant == 's8-partial-baseline-missing-lazy-db-left':
            lazy = source.mobile_store(create=True)
            assert lazy.path.name == 'device-v1.sqlite3' and lazy.path.is_file()
        cut_id = source.cut

    before_tree = None
    unreadable_applied = False
    try:
        if variant == 's8-whole-folder-gone':
            shutil.rmtree(mobile_dir)
            assert not os.path.lexists(mobile_dir)
        elif variant == 's8-partial-baseline-missing-original-left':
            shutil.rmtree(baseline)
            assert old.is_file()
        elif variant == 's8-partial-baseline-missing-orphan-sidecar':
            shutil.rmtree(baseline)
            old.unlink()
            sidecar = old.with_name(old.name + '-journal')
            sidecar.write_bytes(b'orphan-journal-bytes')
            sidecar.chmod(0o600)
        elif variant == 's8-partial-baseline-missing-lazy-db-left':
            shutil.rmtree(baseline)
            assert (mobile_dir / 'device-v1.sqlite3').is_file()
        elif variant == 's8-partial-baseline-missing-empty-sentinel-left':
            shutil.rmtree(baseline)
            assert (old / cut_id).is_file() and (old / cut_id).read_bytes() == b''
        elif variant == 's8-partial-baseline-missing-wrong-marker':
            shutil.rmtree(baseline)
            marker = old / cut_id
            marker.write_bytes(b'wrong-marker')
            marker.chmod(0o600)
        elif variant == 's8-partial-baseline-missing-symlink':
            shutil.rmtree(baseline)
            old.unlink()
            old.symlink_to(old.with_suffix('.missing'))
        elif variant == 's8-partial-unreadable-mobile-dir':
            before_tree = _snapshot_tree(mobile_dir)
            os.chmod(mobile_dir, 0o000)
            unreadable_applied = True
        elif variant == 's8-partial-baseline-entry-missing':
            (baseline / 'private.sqlite3').unlink()
            assert (baseline / 'manifest').is_file() and old.is_file()
        else:
            assert variant == 's8-partial-live-deleted-baseline-left'
            old.unlink()
            assert baseline.is_dir()

        if before_tree is None and os.path.lexists(mobile_dir):
            before_tree = _snapshot_tree(mobile_dir)

        result = _run_real_start(instance, tmp_path, label=f's03[{variant}]')
    finally:
        if unreadable_applied:
            os.chmod(mobile_dir, 0o700)

    assert result['state'] == 'unusable'
    assert result['staged'] is False

    with closing(SQLiteSessionsService(reg)) as sessions:
        assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT

    if variant == 's8-whole-folder-gone':
        assert not os.path.lexists(mobile_dir)
    else:
        assert _snapshot_tree(mobile_dir) == before_tree
