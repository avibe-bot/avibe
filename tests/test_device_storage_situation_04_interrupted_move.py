"""Situation 04 (S22, S23, S24, S28): interrupted device move or malformed cut record.

Product decision (service-first-pr-brief.md, paragraph c; plus paragraph e for bounded waits):
After the main database tables are moved to the breaking revision (20261201_0107, epoch 4),
the main database is consistent for everything that is not a device. The service must start
within the 10-second device budget, answer non-device queries (including on new connections,
S28), and allow later main-database revisions to migrate over an unfinished or malformed
Health side. Device storage answers:
- 'waiting' while completion can still be retried at a later start (S22, S23 locks/I/O);
- 'unusable' when completion can never finish or the cut record is malformed (S23 permanent
  damage/mismatch, S9 second case, S24), leaving existing bytes untouched until Clear;
- 'ready' once a retryable interruption finishes on a subsequent start.
"""
from __future__ import annotations

from contextlib import ExitStack, closing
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
from tests.fixtures.registry_positions import installed_head, seed_empty_predecessor
from storage import device_cutover as cut, migrations
from storage.db import dispose_cached_sqlite_engines, get_cached_sqlite_engine
from storage.lock import migration_lock_path_for
from storage.sessions_service import RESERVATION_ABSENT, SQLiteSessionsService
from tests.fixtures.device_handoff_entry import prior_install
from tests.fixtures.device_test_helpers import (
    BoundaryMeasurement,
    measure_device_boundary,
    reap_child,
    register_owned_process,
    start_until_ready,
)
from vibe import device_cutover_handoff as handoff, device_cutover_processes, runtime
from vibe.device_storage_state import UNUSABLE_KEY

pytestmark = pytest.mark.reap_processes

_ROOT = Path(__file__).resolve().parents[1]


def _clean_env() -> dict[str, str]:
    return {
        key: os.environ[key]
        for key in ('HOME', 'AVIBE_HOME', 'PATH', 'SYSTEMROOT', 'TMPDIR')
        if key in os.environ
    }


def _assert_home_isolated(tmp_path: Path) -> Path:
    reg = paths.get_sqlite_state_path()
    assert reg.resolve().is_relative_to(tmp_path.resolve())
    return reg


def _init_precut_home(tmp_path: Path, monkeypatch, released_device_data, *, with_health: bool = True) -> tuple[V2Config, Path, Path]:
    instance = tmp_path / 'instance'
    monkeypatch.setenv('AVIBE_HOME', str(instance))
    monkeypatch.delenv('AVIBE_SESSION_ID', raising=False)
    monkeypatch.setattr(device_cutover_processes.psutil, 'pids', lambda: [os.getpid()])
    cfg = V2Config.default()
    cfg.save()
    reg = _assert_home_isolated(tmp_path)
    seed_empty_predecessor(reg, test_root=tmp_path)
    if with_health:
        released_device_data()
    private = reg.parent / 'mobile' / 'mobile.sqlite3'
    assert private.is_file() is with_health
    return cfg, reg, private


def _advance_main_to_uninspected(cfg: V2Config, reg: Path) -> dict:
    from tests.fixtures.registry_positions import prepare_uninspected_main
    return prepare_uninspected_main(cfg, reg)


def _interrupt_verify_at(stage_point: str, reg: Path) -> dict:
    """Run real verify_sealed_source in a child of the lock owner and os._exit at the chosen boundary."""
    code = '''import os, sys, time
sys.path.insert(0, sys.argv[1])
from config import paths
from storage import device_cutover as cut, mobile_store_file
from vibe import device_cutover_handoff as h
stop = sys.argv[2]
if stop == 'after-main':
    cut._commit_private = lambda *a, **kw: os._exit(71)
elif stop == 'after-sealed':
    cut._publish_pair = lambda *a, **kw: os._exit(71)
elif stop == 'after-anchor':
    orig_rename = mobile_store_file.rename_exclusive
    def stop_publish(src, dst):
        if src.name.startswith('.pair-'):
            os._exit(71)
        return orig_rename(src, dst)
    mobile_store_file.rename_exclusive = stop_publish
main_path = paths.get_sqlite_state_path().absolute()
deadline = time.monotonic() + 30.0
parent = h._parent(deadline)
with h._move_scope(main_path, parent, deadline) as guard:
    cut.verify_sealed_source(guard=guard)
raise AssertionError('did not interrupt at ' + stop)
'''
    runtime.acquire_service_instance_lock()
    try:
        proc = subprocess.run(
            [sys.executable, '-IB', '-c', code, str(_ROOT), stage_point],
            cwd=reg.parent,
            env=_clean_env(),
            timeout=30,
        )
    finally:
        runtime.release_service_instance_lock()
    assert proc.returncode == 71
    with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
        return cut._phase(db)


def _build_interrupted_empty_move(cfg: V2Config, reg: Path, *, phase: str) -> dict:
    """Build a real interrupted empty_move home at phase='main' or phase='sealed'."""
    record = _advance_main_to_uninspected(cfg, reg)
    mobile = reg.parent / 'mobile'
    cut.ensure_private_directory(mobile)
    pub = cut._publication_fields(mobile)
    updated = {'cut': record['cut'], 'phase': 'main', 'empty_move': True, 'file': None, **pub}
    with closing(sqlite3.connect(reg)) as db, db:
        cut._record(db, updated)
    if phase == 'main':
        return updated
    assert phase == 'sealed'
    code = '''import os, sys
sys.path.insert(0, sys.argv[1])
from config import paths
from storage import device_cutover as cut, device_empty_move as empty
cut.open_verified_image = lambda **kw: os._exit(71)
empty.resume_empty(paths.get_sqlite_state_path())
raise AssertionError('empty resume did not interrupt')
'''
    proc = subprocess.run(
        [sys.executable, '-IB', '-c', code, str(_ROOT)],
        cwd=reg.parent,
        env=_clean_env(),
        timeout=30,
    )
    assert proc.returncode == 71
    with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
        sealed = cut._phase(db)
    assert sealed['phase'] == 'sealed' and sealed.get('empty_move') is True and sealed['file'] is None
    return sealed


def _run_real_start(cfg: V2Config, reg: Path, *, label: str = 's04') -> tuple[str, BoundaryMeasurement]:
    """Run the real service start entry as service-lock owner and return (state, boundary timing)."""
    import main

    try:
        with measure_device_boundary(label=label, record=True) as timing:
            with main._shipping_preparation() as prepare:
                prepare(cfg)
        runtime.mark_service_instance_started()
        assert runtime.service_instance_started(os.getpid())
        state = prepare.device_storage.state
        assert bool(getattr(prepare, 'device_staged_generation', None)) is (state == 'ready')
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()
    with closing(SQLiteSessionsService(reg)) as sessions:
        assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT
    return state, timing


def _run_real_start_until_ready(
    cfg: V2Config, reg: Path, *, label: str, private_path: Path | None = None,
) -> tuple[str, BoundaryMeasurement]:
    return start_until_ready(
        lambda attempt: _run_real_start(cfg, reg, label=f'{label}[{attempt}]'),
        label=label,
        registry=reg,
        private_path=private_path,
    )


def _spawn_lock_holder(lock_path: Path, cwd: Path) -> subprocess.Popen:
    code = '''import sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from storage.lock import MigrationFileLock
with MigrationFileLock(Path(sys.argv[2]), timeout_seconds=0):
    print('held', flush=True)
    sys.stdin.readline()
'''
    posix = os.name != 'nt'
    proc = subprocess.Popen(
        [sys.executable, '-IB', '-c', code, str(_ROOT), str(lock_path)],
        cwd=cwd,
        env=_clean_env(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=posix,
    )
    register_owned_process(proc, founded_group=posix)
    assert proc.stdout.readline().strip() == 'held'
    return proc


def _spawn_unknown_process(tmp_path: Path) -> subprocess.Popen:
    tree = tmp_path / 'retiring-install'
    prior_install(tree)
    entry = tree / 'main.py'
    entry.write_text('import sys\nprint("ready", flush=True)\nsys.stdin.readline()\n', encoding='utf-8')
    posix = os.name != 'nt'
    proc = subprocess.Popen(
        [sys.executable, '-B', str(entry)],
        cwd=tree,
        env=_clean_env(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=posix,
    )
    register_owned_process(proc, founded_group=posix)
    assert proc.stdout.readline().strip() == 'ready'
    entry.unlink()
    return proc


def _spawn_prior_ui_process() -> subprocess.Popen:
    code = (
        'from vibe.ui_server import run_ui_server; '
        'import sys; print("ready", flush=True); sys.stdin.readline(); sys.exit(); '
        'run_ui_server()'
    )
    posix = os.name != 'nt'
    proc = subprocess.Popen(
        [sys.executable, '-B', '-c', code],
        cwd=_ROOT,
        env=_clean_env(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=posix,
    )
    register_owned_process(proc, founded_group=posix)
    assert proc.stdout.readline().strip() == 'ready'
    return proc


def _spawn_prior_service_holder(cwd: Path) -> subprocess.Popen:
    """Acquire the service lock then drop the OS flock while staying alive, leaving its record behind."""
    code = '''import sys
sys.path.insert(0, sys.argv[1])
from vibe import runtime
runtime.acquire_service_instance_lock()
handle = runtime._SERVICE_INSTANCE_LOCK_HANDLE
runtime._SERVICE_INSTANCE_LOCK_HANDLE = None
runtime._SERVICE_INSTANCE_LOCK_OWNER_PID = None
runtime._unlock_file(handle)
handle.close()
print('released', flush=True)
sys.stdin.readline()
'''
    posix = os.name != 'nt'
    proc = subprocess.Popen(
        [sys.executable, '-IB', '-c', code, str(_ROOT)],
        cwd=cwd,
        env=_clean_env(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=posix,
    )
    register_owned_process(proc, founded_group=posix)
    assert proc.stdout.readline().strip() == 'released'
    return proc


def _stop_child(proc: subprocess.Popen) -> None:
    reap_child(proc)


def _install_successor_graph(tmp_path: Path, monkeypatch) -> Path:
    graph = tmp_path / 'successor-alembic'
    shutil.copytree(migrations.alembic_dir(), graph, ignore=shutil.ignore_patterns('__pycache__'))
    (graph / 'versions' / '20991231_9999_later_main_table.py').write_text(
        "from alembic import op\n"
        "revision = '20991231_9999'\n"
        f"down_revision = {installed_head()!r}\n"
        "branch_labels = None\n"
        "depends_on = None\n"
        "MIGRATION_COMPATIBILITY = 'additive'\n"
        "def upgrade():\n"
        "    op.execute('CREATE TABLE later_main_table(id INTEGER PRIMARY KEY)')\n"
        "def downgrade():\n"
        "    op.execute('DROP TABLE later_main_table')\n",
        encoding='utf-8',
    )
    monkeypatch.setattr(migrations, 'alembic_dir', lambda: graph)
    return graph


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize(
    'variant',
    [
        's22-uninspected-unknown-process',
        's22-main-unknown-process',
        's22-sealed-unknown-process',
        's22-main-live-prior-ui',
        's22-main-live-prior-service',
        's22-main-constructor-lock',
        's23-sealed-constructor-lock',
        's23-sealed-readonly-lock-file',
    ],
)
def test_interrupted_move_blocked_returns_waiting_and_retries_to_ready(
    tmp_path, monkeypatch, released_device_data, variant
):
    """Paragraph c & e (S22, S23): retryable interruption returns 'waiting' <10s, then 'ready' on retry."""
    cfg, reg, private = _init_precut_home(tmp_path, monkeypatch, released_device_data, with_health=True)
    _advance_main_to_uninspected(cfg, reg)
    if variant.startswith(('s22-main-',)):
        record = _interrupt_verify_at('after-main', reg)
        assert record['phase'] == 'main' and record['file'] is True
    elif variant.startswith(('s22-sealed-', 's23-sealed-')):
        record = _interrupt_verify_at('after-sealed', reg)
        assert record['phase'] == 'sealed' and record['file'] is True

    before = private.read_bytes()
    mobile_dir = private.parent

    with ExitStack() as stack:
        child = None
        if variant.endswith('-unknown-process'):
            child = _spawn_unknown_process(tmp_path)
            stack.callback(_stop_child, child)
            monkeypatch.setattr(device_cutover_processes.psutil, 'pids', lambda: [os.getpid(), child.pid])
            with pytest.raises(device_cutover_processes.CoverageUnknown):
                device_cutover_processes.discover(retained=set(), recorded=set())
        elif variant == 's22-main-live-prior-ui':
            child = _spawn_prior_ui_process()
            stack.callback(_stop_child, child)
            monkeypatch.setattr(device_cutover_processes.psutil, 'pids', lambda: [os.getpid(), child.pid])
            discovered = device_cutover_processes.discover(retained=set(), recorded=set())
            assert any(g.pid == child.pid and g.role == 'ui' for g in discovered)
        elif variant == 's22-main-live-prior-service':
            child = _spawn_prior_service_holder(tmp_path)
            stack.callback(_stop_child, child)
            monkeypatch.setattr(device_cutover_processes.psutil, 'pids', lambda: [os.getpid(), child.pid])
            assert any(g.pid == child.pid and g.role == 'service' for g in handoff.previous_service())
        elif variant.endswith('-constructor-lock'):
            child = _spawn_lock_holder(private.with_suffix('.migration.lock'), tmp_path)
            stack.callback(_stop_child, child)
        elif variant == 's23-sealed-readonly-lock-file':
            lock_file = private.with_suffix('.migration.lock')
            lock_file.touch(mode=0o600, exist_ok=True)
            os.chmod(lock_file, 0o400)
            stack.callback(os.chmod, lock_file, 0o600)

        state, timing = _run_real_start(cfg, reg, label=f's04[{variant}]:blocked')
        assert state == 'waiting'
        timing.assert_within_budget(context=f's04[{variant}]:blocked')
        assert private.read_bytes() == before
        with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
            assert not db.execute('SELECT 1 FROM state_meta WHERE key=?', (UNUSABLE_KEY,)).fetchone()

    # Blocker cleared: next start retries the unfinished Health side and reaches ready.
    monkeypatch.setattr(device_cutover_processes.psutil, 'pids', lambda: [os.getpid()])
    state2, _ = _run_real_start_until_ready(cfg, reg, label=f's04[{variant}]:ready', private_path=private)
    assert state2 == 'ready'
    with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
        assert cut._phase(db)['phase'] == 'paired'


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('phase', ['main', 'sealed'], ids=['s23-empty-main', 's23-empty-sealed'])
def test_interrupted_empty_move_lock_is_bounded_and_resumes(tmp_path, monkeypatch, released_device_data, phase):
    """Paragraph c & e (S23): interrupted empty move never waits unboundedly on migration.lock and resumes."""
    cfg, reg, _ = _init_precut_home(tmp_path, monkeypatch, released_device_data, with_health=False)
    _build_interrupted_empty_move(cfg, reg, phase=phase)

    holder = _spawn_lock_holder(migration_lock_path_for(reg), tmp_path)
    try:
        runtime.acquire_service_instance_lock()
        try:
            with measure_device_boundary(label=f's04[empty-{phase}]:locked', record=True) as timing:
                state = handoff.prepare_device_storage().state
            runtime.mark_service_instance_started()
            assert runtime.service_instance_started(os.getpid())
        finally:
            runtime.release_service_instance_lock()
        assert state == 'waiting'
        timing.assert_within_budget(context=f's04[empty-{phase}]:locked')
        assert holder.poll() is None
    finally:
        _stop_child(holder)

    with closing(SQLiteSessionsService(reg)) as sessions:
        assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT

    # Once the lock is free, a real start resumes and finishes the empty move.
    state2, _ = _run_real_start_until_ready(cfg, reg, label=f's04[empty-{phase}]:ready')
    assert state2 == 'ready'
    with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
        assert cut._phase(db)['phase'] == 'paired'


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize(
    'variant',
    [
        's23-missing-promised-private-main',
        's23-missing-promised-private-sealed',
        's23-main-corrupt-private',
        's23-mixed-generation-private',
        's23-damaged-anchored-stage',
        's23-invalid-persisted-stage-name',
        's23-unanchored-baseline-publication',
        's23-empty-corrupt-sentinel',
    ],
)
def test_interrupted_move_unrecoverable_returns_unusable(
    tmp_path, monkeypatch, released_device_data, variant
):
    """Paragraph c (S23, S9 second case): unrecoverable half-way state starts, <10s, stays 'unusable'."""
    is_empty = variant == 's23-empty-corrupt-sentinel'
    cfg, reg, private = _init_precut_home(tmp_path, monkeypatch, released_device_data, with_health=not is_empty)
    before_bytes: bytes | None = None
    watched_path: Path | None = None

    if is_empty:
        record = _build_interrupted_empty_move(cfg, reg, phase='sealed')
        marker = private / record['cut']
        marker.write_bytes(b'corrupt-marker')
        watched_path = marker
        before_bytes = marker.read_bytes()
    else:
        _advance_main_to_uninspected(cfg, reg)
        if variant in ('s23-missing-promised-private-main', 's23-main-corrupt-private'):
            record = _interrupt_verify_at('after-main', reg)
            assert record['phase'] == 'main' and record['file'] is True
            if variant == 's23-missing-promised-private-main':
                private.unlink()
            else:
                private.write_bytes(b'corrupt health bytes')
                watched_path, before_bytes = private, private.read_bytes()
        elif variant == 's23-damaged-anchored-stage':
            record = _interrupt_verify_at('after-anchor', reg)
            assert record['phase'] == 'sealed' and 'manifest' in record and 'stage' in record
            staged_manifest = private.parent / record['stage'] / 'manifest'
            staged_manifest.write_bytes(staged_manifest.read_bytes() + b' ')
            watched_path, before_bytes = private, private.read_bytes()
        else:
            record = _interrupt_verify_at('after-sealed', reg)
            assert record['phase'] == 'sealed' and record['file'] is True
            if variant == 's23-missing-promised-private-sealed':
                private.unlink()
            elif variant == 's23-mixed-generation-private':
                with closing(sqlite3.connect(private)) as db, db:
                    db.execute(f'UPDATE {cut.PRIVATE_SEAL} SET cut=?', ('f' * 32,))
                watched_path, before_bytes = private, private.read_bytes()
            elif variant == 's23-invalid-persisted-stage-name':
                with closing(sqlite3.connect(reg)) as db, db:
                    cut._record(db, {**record, 'stage': 'invalid-stage'})
                watched_path, before_bytes = private, private.read_bytes()
            elif variant == 's23-unanchored-baseline-publication':
                stage = private.parent / ('.pair-' + record['cut'] + '-leftover')
                stage.mkdir(mode=0o700)
                baseline = private.parent / ('baseline-' + record['cut'])
                baseline.mkdir(mode=0o700)
                with closing(sqlite3.connect(reg)) as db, db:
                    cut._record(db, {**record, 'stage': stage.name})
                watched_path, before_bytes = private, private.read_bytes()

    state, timing = _run_real_start(cfg, reg, label=f's04[{variant}]:start1')
    assert state == 'unusable'
    timing.assert_within_budget(context=f's04[{variant}]:start1')
    if watched_path is not None:
        assert watched_path.read_bytes() == before_bytes
    else:
        assert not private.exists()

    # Subsequent start stays unusable until Clear.
    state2, timing2 = _run_real_start(cfg, reg, label=f's04[{variant}]:start2')
    assert state2 == 'unusable'
    timing2.assert_within_budget(context=f's04[{variant}]:start2')
    if watched_path is not None:
        assert watched_path.read_bytes() == before_bytes
    else:
        assert not private.exists()


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize(
    'variant',
    [
        's24-missing-receipt-at-cut-epoch',
        's24-invalid-json',
        's24-oversized-json',
        's24-bad-cut-field',
        's24-bad-phase-field',
        's24-bad-file-field',
        's24-paired-bad-manifest',
        's24-sealed-view-not-table-paired',
        's24-sealed-view-not-table-main',
        's24-missing-sealed-table',
        's24-precut-stray-receipt',
        's24-precut-partial-sealed-table',
    ],
)
def test_malformed_cut_record_in_main_returns_unusable(
    tmp_path, monkeypatch, released_device_data, variant
):
    """Paragraph c (S24): malformed cut record or sealed namespace starts, <10s, returns 'unusable'."""
    cfg, reg, private = _init_precut_home(tmp_path, monkeypatch, released_device_data, with_health=True)

    if variant == 's24-precut-stray-receipt':
        with closing(sqlite3.connect(reg)) as db, db:
            db.execute(
                "INSERT INTO state_meta(key,value_json,updated_at) VALUES(?, ?, CURRENT_TIMESTAMP)",
                (cut.PHASE_KEY, '{malformed-precut'),
            )
    elif variant == 's24-precut-partial-sealed-table':
        with closing(sqlite3.connect(reg)) as db, db:
            db.execute('ALTER TABLE system_schedule_attempts RENAME TO device_sealed_system_schedule_attempts')
    elif variant == 's24-sealed-view-not-table-paired':
        state0, _ = _run_real_start_until_ready(cfg, reg, label=f's04[{variant}]:setup', private_path=private)
        assert state0 == 'ready'
        with closing(sqlite3.connect(reg)) as db, db:
            sealed_name = cut.PREFIX + cut.MAIN_TABLES[0]
            db.execute(f'ALTER TABLE {sealed_name} RENAME TO retained_schedule_ops')
            db.execute(f'CREATE VIEW {sealed_name} AS SELECT * FROM retained_schedule_ops')
    else:
        record = _advance_main_to_uninspected(cfg, reg)
        if variant == 's24-sealed-view-not-table-main':
            record = _interrupt_verify_at('after-main', reg)
            with closing(sqlite3.connect(reg)) as db, db:
                sealed_name = cut.PREFIX + cut.MAIN_TABLES[0]
                db.execute(f'ALTER TABLE {sealed_name} RENAME TO retained_schedule_ops')
                db.execute(f'CREATE VIEW {sealed_name} AS SELECT * FROM retained_schedule_ops')
        elif variant == 's24-missing-receipt-at-cut-epoch':
            with closing(sqlite3.connect(reg)) as db, db:
                db.execute('DELETE FROM state_meta WHERE key=?', (cut.PHASE_KEY,))
        elif variant == 's24-invalid-json':
            with closing(sqlite3.connect(reg)) as db, db:
                db.execute('UPDATE state_meta SET value_json=? WHERE key=?', ('{not valid json', cut.PHASE_KEY))
        elif variant == 's24-oversized-json':
            oversized = json.dumps({'cut': record['cut'], 'phase': 'main', 'file': True, 'pad': 'x' * 1200})
            assert len(oversized.encode('utf-8')) > 1024
            with closing(sqlite3.connect(reg)) as db, db:
                db.execute('UPDATE state_meta SET value_json=? WHERE key=?', (oversized, cut.PHASE_KEY))
        elif variant == 's24-bad-cut-field':
            with closing(sqlite3.connect(reg)) as db, db:
                cut._record(db, {'cut': 'not-32-hex', 'phase': 'main', 'file': True})
        elif variant == 's24-bad-phase-field':
            with closing(sqlite3.connect(reg)) as db, db:
                cut._record(db, {'cut': record['cut'], 'phase': 'bogus', 'file': True})
        elif variant == 's24-bad-file-field':
            with closing(sqlite3.connect(reg)) as db, db:
                cut._record(db, {'cut': record['cut'], 'phase': 'main', 'file': 'yes'})
        elif variant == 's24-paired-bad-manifest':
            with closing(sqlite3.connect(reg)) as db, db:
                cut._record(db, {'cut': record['cut'], 'phase': 'paired', 'file': True, 'manifest': 'not-a-digest'})
        elif variant == 's24-missing-sealed-table':
            with closing(sqlite3.connect(reg)) as db, db:
                db.execute(f'DROP TABLE {cut.PREFIX}{cut.MAIN_TABLES[0]}')

    before = private.read_bytes()
    state, timing = _run_real_start(cfg, reg, label=f's04[{variant}]:start1')
    assert state == 'unusable'
    timing.assert_within_budget(context=f's04[{variant}]:start1')
    assert private.read_bytes() == before

    # Stays unusable on a subsequent start until Clear.
    state2, timing2 = _run_real_start(cfg, reg, label=f's04[{variant}]:start2')
    assert state2 == 'unusable'
    timing2.assert_within_budget(context=f's04[{variant}]:start2')
    assert private.read_bytes() == before


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('read_only', [False, True], ids=['rw', 'ro'])
@pytest.mark.parametrize(
    'state_kind',
    [
        's22-uninspected',
        's22-main',
        's22-sealed',
        's24-missing-receipt',
        's24-invalid-json',
        's24-precut-partial-sealed-table',
    ],
)
def test_new_connection_on_half_moved_or_malformed_home_works(
    tmp_path, monkeypatch, released_device_data, state_kind, read_only
):
    """Paragraph c (S28): a new SQLite connection works on half-moved and malformed-record homes."""
    cfg, reg, _ = _init_precut_home(tmp_path, monkeypatch, released_device_data, with_health=True)
    if state_kind == 's24-precut-partial-sealed-table':
        with closing(sqlite3.connect(reg)) as db, db:
            db.execute('ALTER TABLE system_schedule_attempts RENAME TO device_sealed_system_schedule_attempts')
    else:
        _advance_main_to_uninspected(cfg, reg)
        if state_kind == 's22-main':
            _interrupt_verify_at('after-main', reg)
        elif state_kind == 's22-sealed':
            _interrupt_verify_at('after-sealed', reg)
        elif state_kind == 's24-missing-receipt':
            with closing(sqlite3.connect(reg)) as db, db:
                db.execute('DELETE FROM state_meta WHERE key=?', (cut.PHASE_KEY,))
        elif state_kind == 's24-invalid-json':
            with closing(sqlite3.connect(reg)) as db, db:
                db.execute('UPDATE state_meta SET value_json=? WHERE key=?', ('{broken', cut.PHASE_KEY))

    # The optional namespace is not itself grounds to deny general queries. A missing
    # ordinary successor table/column, however, refuses before either query is issued.
    from contextlib import nullcontext
    from tests.fixtures.registry_positions import ordinary_parent_open
    def admission():
        return ordinary_parent_open(reg) if state_kind == 's24-precut-partial-sealed-table' else nullcontext()
    with admission():
        engine = get_cached_sqlite_engine(reg, read_only=read_only)
        try:
            with engine.connect() as conn:
                assert conn.exec_driver_sql('SELECT 1').scalar_one() == 1
            engine.dispose()
            with engine.connect() as conn:
                assert conn.exec_driver_sql('SELECT 1').scalar_one() == 1
        finally:
            dispose_cached_sqlite_engines(reg)

    with admission(), closing(SQLiteSessionsService(reg)) as sessions:
        assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize(
    'variant',
    [
        's22-main-file-blocked-then-ready',
        's23-empty-main-later-revision',
        's24-malformed-receipt-later-revision',
    ],
)
def test_later_main_revision_migrates_over_unfinished_or_malformed_device_cut(
    tmp_path, monkeypatch, released_device_data, variant
):
    """Paragraph c (S22, S23, S24): a later main-DB revision migrates over an unfinished or malformed Health side."""
    is_empty = variant == 's23-empty-main-later-revision'
    cfg, reg, private = _init_precut_home(tmp_path, monkeypatch, released_device_data, with_health=not is_empty)
    if is_empty:
        _build_interrupted_empty_move(cfg, reg, phase='main')
    else:
        _advance_main_to_uninspected(cfg, reg)
        if variant == 's22-main-file-blocked-then-ready':
            record = _interrupt_verify_at('after-main', reg)
            assert record['phase'] == 'main' and record['file'] is True
        else:
            with closing(sqlite3.connect(reg)) as db, db:
                db.execute('UPDATE state_meta SET value_json=? WHERE key=?', ('{malformed', cut.PHASE_KEY))

    before = private.read_bytes() if not is_empty else None
    _install_successor_graph(tmp_path, monkeypatch)

    if variant == 's22-main-file-blocked-then-ready':
        child = _spawn_unknown_process(tmp_path)
        try:
            monkeypatch.setattr(device_cutover_processes.psutil, 'pids', lambda: [os.getpid(), child.pid])
            state, timing = _run_real_start(cfg, reg, label=f's04[{variant}]:blocked')
            assert state == 'waiting'
            timing.assert_within_budget(context=f's04[{variant}]:blocked')
            assert private.read_bytes() == before
        finally:
            _stop_child(child)
        with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
            assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20991231_9999',)]
            assert db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='later_main_table'").fetchone()

        # Once the blocker clears, device storage finishes even after the later revision migrated.
        monkeypatch.setattr(device_cutover_processes.psutil, 'pids', lambda: [os.getpid()])
        state2, _ = _run_real_start_until_ready(cfg, reg, label=f's04[{variant}]:ready', private_path=private)
        assert state2 == 'ready'
        with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
            assert cut._phase(db)['phase'] == 'paired'
        return

    if is_empty:
        state, _ = _run_real_start_until_ready(cfg, reg, label=f's04[{variant}]:ready')
    else:
        state, timing = _run_real_start(cfg, reg, label=f's04[{variant}]:unusable')
        timing.assert_within_budget(context=f's04[{variant}]:unusable')
    with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20991231_9999',)]
        assert db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='later_main_table'").fetchone()

    if is_empty:
        # Healthy interrupted empty move should still finish after an additive main revision.
        assert state == 'ready'
    else:
        assert state == 'unusable'
        assert private.read_bytes() == before
