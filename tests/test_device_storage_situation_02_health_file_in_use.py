"""Situation 02 (S2): Health file in use by another program at the moment of the move.

Product decision (service-first-pr-brief.md, paragraphs b and c; inventory S2):
when the private Health file or its constructor lock is in use during the move
(before main seal, on an existing empty private file, or after main/private seal),
the service still starts within the 10-second budget with device storage in
'waiting' (devices off meanwhile) and leaves the Health file untouched; on the
next start after the contender releases it, the move succeeds ('ready') without
replacing the file or losing Health data.
"""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

import pytest

from config import paths
from config.v2_config import V2Config
from core import device_channel_release
from storage.importer import repair_sqlite_state
from storage.sessions_service import RESERVATION_ABSENT, SQLiteSessionsService
from tests.fixtures.device_moved_home import copy_released_empty_file
from tests.fixtures.device_test_helpers import (
    BoundaryMeasurement,
    assert_boundary_within_budget,
    reap_child,
    record_boundary_timing,
    start_until_ready,
)
from tests.test_device_health_release_compat import phone_env, source
from vibe.device_storage_state import UNUSABLE_KEY

RC1 = 'gh-v3.2.12rc1'
RC1_COMMIT = '9fa6a36faa4aa14722533ab80045738b3ccbad82'

_HOLDER_SCRIPT = '''import sqlite3, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
mode, target = sys.argv[2], Path(sys.argv[3])
if mode == 'constructor-lock':
    from storage.lock import MigrationFileLock
    with MigrationFileLock(target.with_suffix('.migration.lock'), timeout_seconds=0):
        print('held', flush=True)
        sys.stdin.readline()
elif mode == 'sqlite-writer':
    db = sqlite3.connect(target.as_uri() + '?mode=rw', uri=True, timeout=0, isolation_level=None)
    try:
        db.execute('BEGIN IMMEDIATE')
        print('held', flush=True)
        sys.stdin.readline()
    finally:
        db.rollback()
        db.close()
elif mode == 'sqlite-reader':
    db = sqlite3.connect(target.as_uri() + '?mode=ro', uri=True, timeout=0, isolation_level=None)
    try:
        db.execute('BEGIN')
        db.execute('SELECT count(*) FROM sqlite_schema').fetchone()
        print('held', flush=True)
        sys.stdin.readline()
    finally:
        db.close()
else:
    raise AssertionError(f'unknown holder mode: {mode}')
'''

_START_SCRIPT = '''import json, os, sys
sys.path.insert(0, sys.argv[1])
from config.v2_config import V2Config
import main
from tests.fixtures.device_test_helpers import measure_device_boundary
from vibe import device_cutover_processes, runtime

device_cutover_processes.psutil.pids = lambda: [os.getpid()]
try:
    with measure_device_boundary() as timing:
        with main._shipping_preparation() as prepare:
            prepare(V2Config.load())
    runtime.mark_service_instance_started()
    assert runtime.service_instance_started(os.getpid())
    print(json.dumps({
        'boundary_elapsed': timing.boundary_elapsed,
        'budget': timing.budget,
        'whole_elapsed': timing.whole_elapsed,
        'state': prepare.device_storage.state,
        'quiet': prepare.device_storage.quiet,
        'staged': bool(getattr(prepare, 'device_staged_generation', None)),
    }), flush=True)
finally:
    if runtime.current_process_owns_service_instance():
        runtime.release_service_instance_lock()
'''

_RC1_INTERRUPT_SCRIPT = '''import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import main
from config.v2_config import V2Config
from storage import device_cutover as cut
from vibe import device_cutover_handoff as h, runtime

assert Path(main.__file__).resolve().is_relative_to(Path(sys.argv[1]))
assert Path(os.environ['AVIBE_HOME']).parent == Path.cwd()
h.processes.psutil.pids = lambda: [os.getpid()]
if sys.argv[2] == 'after-main-seal':
    cut.verify_sealed_source = lambda **kwargs: os._exit(71)
elif sys.argv[2] == 'after-private-seal':
    cut._publish_pair = lambda *args, **kwargs: os._exit(72)
else:
    raise AssertionError(f'unknown stage: {sys.argv[2]}')
with main._shipping_preparation() as prepare:
    prepare(V2Config.load())
runtime.release_service_instance_lock()
'''


@pytest.fixture(scope='module')
def rc1_code(tmp_path_factory):
    return source(RC1, tmp_path_factory.mktemp('situation-02-rc1'), required_sha=RC1_COMMIT, product_only=True)


def _run_service_start(root: Path, cwd: Path, env: dict[str, str], *, label: str) -> dict:
    proc = subprocess.run(
        [sys.executable, '-IB', '-c', _START_SCRIPT, str(root)],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert proc.returncode == 0, f'service start failed ({proc.returncode}): {proc.stderr}'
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
    return payload


def _run_service_start_until_ready(
    root: Path, cwd: Path, env: dict[str, str], *, label: str, reg: Path, private: Path,
) -> dict:
    def _attempt(n: int):
        payload = _run_service_start(root, cwd, env, label=f'{label}[{n}]')
        return payload, BoundaryMeasurement(
            budget=payload['budget'],
            boundary_elapsed=payload['boundary_elapsed'],
            whole_elapsed=payload['whole_elapsed'],
            state=payload['state'],
        )

    def _check_waiting(payload, _timing, _n):
        assert payload['staged'] is False
        with closing(SQLiteSessionsService(reg)) as sessions:
            assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT

    payload, _ = start_until_ready(
        _attempt,
        label=label,
        registry=reg,
        private_path=private,
        on_budget_exhausted=_check_waiting,
    )
    return payload


def _read_cut_meta(reg: Path) -> tuple[dict | None, bool]:
    with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
        cut_row = db.execute("SELECT value_json FROM state_meta WHERE key='device.storage.cut.v1'").fetchone()
        unusable = db.execute('SELECT 1 FROM state_meta WHERE key=?', (UNUSABLE_KEY,)).fetchone() is not None
    return (json.loads(cut_row[0]) if cut_row else None), unusable


def _file_identity(path: Path) -> tuple[int, int]:
    st = path.lstat()
    return st.st_dev, st.st_ino


def _build_home(stage: str, tmp_path: Path, monkeypatch, released_device_data, tagged_device_seed, rc1_code):
    home = tmp_path / 'home'
    home.mkdir(mode=0o700)
    instance = home / 'instance'
    env = phone_env(home)
    monkeypatch.setenv('AVIBE_HOME', str(instance))
    reg = paths.get_sqlite_state_path()
    private = reg.parent / 'mobile' / 'mobile.sqlite3'
    assert reg.resolve().is_relative_to(tmp_path.resolve())
    assert private.resolve().is_relative_to(tmp_path.resolve())

    if stage in ('after-main-seal', 'after-private-seal'):
        shutil.copytree(tagged_device_seed('pair'), instance)
        expected_exit = 71 if stage == 'after-main-seal' else 72
        interrupted = subprocess.run(
            [sys.executable, '-IB', '-c', _RC1_INTERRUPT_SCRIPT, str(rc1_code), stage],
            cwd=home,
            env=env,
            timeout=45,
        )
        assert interrupted.returncode == expected_exit
        receipt, unusable = _read_cut_meta(reg)
        expected_phase = 'main' if stage == 'after-main-seal' else 'sealed'
        assert receipt is not None and receipt['phase'] == expected_phase and receipt['file'] is True
        assert not unusable
        assert not list(private.parent.glob('baseline-*'))
        table = 'health_days' if stage == 'after-main-seal' else 'device_private_health_days'
        with closing(sqlite3.connect(private.as_uri() + '?mode=ro', uri=True)) as db:
            rows = db.execute(f'SELECT * FROM {table} ORDER BY device_id, day').fetchall()
        assert len(rows) == 1
        return home, env, reg, private, ('health_days', rows, expected_phase)

    cfg = V2Config.default()
    cfg.save()
    with monkeypatch.context() as prior:
        prior.setattr(device_channel_release, 'SHIPS_V1', False)
        repair_sqlite_state(primary_platform=cfg.platform, include_counts=False)
    if stage == 'empty-file':
        copy_released_empty_file(tagged_device_seed, private, tmp_path)
        expected_rows = []
    else:
        released_device_data()
        if stage == 'pre-cut-wal':
            with closing(sqlite3.connect(private)) as db:
                assert db.execute('PRAGMA journal_mode=WAL').fetchone() == ('wal',)
            assert not private.with_name(private.name + '-wal').exists()
            assert not private.with_name(private.name + '-shm').exists()
        with closing(sqlite3.connect(private.as_uri() + '?mode=ro', uri=True)) as db:
            expected_rows = db.execute('SELECT id FROM devices ORDER BY id').fetchall()
        assert len(expected_rows) == 1
    with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261201_0106',)]
    return home, env, reg, private, ('devices', expected_rows, None)


_CASES = [
    ('pre-cut', 'constructor-lock'),
    ('pre-cut', 'sqlite-writer'),
    ('pre-cut', 'sqlite-reader'),
    ('pre-cut-wal', 'sqlite-writer'),
    ('empty-file', 'constructor-lock'),
    ('empty-file', 'sqlite-writer'),
    ('after-main-seal', 'constructor-lock'),
    ('after-main-seal', 'sqlite-writer'),
    ('after-private-seal', 'constructor-lock'),
    ('after-private-seal', 'sqlite-writer'),
]


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize(
    ('stage', 'holder_mode'),
    _CASES,
    ids=[f'{stage}-{mode}' for stage, mode in _CASES],
)
def test_health_file_in_use_starts_waiting_and_moves_on_next_start(
    tmp_path,
    monkeypatch,
    released_device_data,
    tagged_device_seed,
    rc1_code,
    stage,
    holder_mode,
):
    """S2 (paragraphs b and c): contention yields 'waiting' under 10s, then 'ready' on next start."""
    import main

    root = Path(main.__file__).resolve().parent
    home, env, reg, private, (check_kind, expected_rows, initial_phase) = _build_home(
        stage, tmp_path, monkeypatch, released_device_data, tagged_device_seed, rc1_code,
    )
    before_bytes = private.read_bytes()
    before_id = _file_identity(private)

    with subprocess.Popen(
        [sys.executable, '-IB', '-c', _HOLDER_SCRIPT, str(root), holder_mode, str(private)],
        cwd=home,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as holder:
        try:
            assert holder.stdout.readline().strip() == 'held', holder.stderr.read()
            first = _run_service_start(root, home, env, label=f's02[{stage}-{holder_mode}]:blocked')
            assert holder.poll() is None
            assert_boundary_within_budget(
                first['boundary_elapsed'],
                budget=first['budget'],
                whole_elapsed=first['whole_elapsed'],
                state=first['state'],
                context=f's02[{stage}-{holder_mode}]:blocked',
            )
            assert first['state'] == 'waiting'
            assert first['staged'] is False
            with closing(SQLiteSessionsService(reg)) as sessions:
                assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT
            assert private.read_bytes() == before_bytes
            assert _file_identity(private) == before_id
            receipt, unusable = _read_cut_meta(reg)
            assert not unusable
            assert not list(private.parent.glob('baseline-*'))
            if initial_phase is not None:
                assert receipt is not None and receipt['phase'] == initial_phase
        finally:
            reap_child(holder)

    second = _run_service_start_until_ready(
        root, home, env, label=f's02[{stage}-{holder_mode}]:ready', reg=reg, private=private,
    )
    assert second['state'] == 'ready'
    assert second['staged'] is True
    with closing(SQLiteSessionsService(reg)) as sessions:
        assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT
    assert _file_identity(private) == before_id
    receipt, unusable = _read_cut_meta(reg)
    assert not unusable and receipt is not None and receipt['phase'] == 'paired'
    with closing(sqlite3.connect(private.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT cut FROM device_private_seal').fetchall() == [(receipt['cut'],)]
        if check_kind == 'health_days':
            assert db.execute('SELECT * FROM device_private_health_days ORDER BY device_id, day').fetchall() == expected_rows
        else:
            assert db.execute('SELECT id FROM device_private_devices ORDER BY id').fetchall() == expected_rows


@pytest.mark.no_sqlite_template
def test_closed_wal_with_leftover_shm_moves_without_contention(tmp_path, monkeypatch, released_device_data):
    """S2 negative control (paragraph b): valid WAL with leftover -shm and no holder reaches 'ready'."""
    import main

    root = Path(main.__file__).resolve().parent
    home = tmp_path / 'home'
    home.mkdir(mode=0o700)
    instance = home / 'instance'
    env = phone_env(home)
    monkeypatch.setenv('AVIBE_HOME', str(instance))
    reg = paths.get_sqlite_state_path()
    private = reg.parent / 'mobile' / 'mobile.sqlite3'
    assert reg.resolve().is_relative_to(tmp_path.resolve())
    assert private.resolve().is_relative_to(tmp_path.resolve())

    cfg = V2Config.default()
    cfg.save()
    with monkeypatch.context() as prior:
        prior.setattr(device_channel_release, 'SHIPS_V1', False)
        repair_sqlite_state(primary_platform=cfg.platform, include_counts=False)
    released_device_data()
    shm = private.with_name(private.name + '-shm')
    with closing(sqlite3.connect(private)) as db:
        assert db.execute('PRAGMA journal_mode=WAL').fetchone() == ('wal',)
        expected_devices = db.execute('SELECT id FROM devices ORDER BY id').fetchall()
        shm_bytes = shm.read_bytes()
    assert len(expected_devices) == 1
    assert not private.with_name(private.name + '-wal').exists() and not shm.exists()
    shm.touch(mode=0o600, exist_ok=False)
    shm.write_bytes(shm_bytes)

    result = _run_service_start_until_ready(
        root, home, env, label='s02[closed-wal-shm]:ready', reg=reg, private=private,
    )
    assert result['state'] == 'ready'
    assert result['staged'] is True
    with closing(SQLiteSessionsService(reg)) as sessions:
        assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT
    with closing(sqlite3.connect(private.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT id FROM device_private_devices ORDER BY id').fetchall() == expected_devices
