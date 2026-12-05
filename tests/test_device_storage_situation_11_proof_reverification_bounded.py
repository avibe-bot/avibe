"""Situation 11 (S3): a moved home must not re-verify its proof copies at every start, and must stay within the 10-second start budget."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from config import paths
from config.v2_config import V2Config
from core import device_channel_release
from storage.importer import repair_sqlite_state
from storage.sessions_service import RESERVATION_ABSENT, SQLiteSessionsService
from tests.fixtures.device_test_helpers import (
    BoundaryMeasurement,
    record_boundary_timing,
    start_until_ready,
)
from vibe.device_storage_state import BASELINE_KEY


_START_RUNNER = '''import json
import os
import subprocess
import sys
import time
from pathlib import Path

root = sys.argv[1]
isolate_pids = sys.argv[2] == '1'
log_path = sys.argv[3]
sys.path.insert(0, root)

import main
from config.v2_config import V2Config
from tests.fixtures.device_test_helpers import measure_device_boundary
from vibe import device_cutover_handoff as handoff, device_cutover_processes as processes, runtime

if isolate_pids:
    processes.psutil.pids = lambda: [os.getpid()]

if log_path:
    orig_popen = handoff.subprocess.Popen
    observer = (
        f"\\nimport json as _j, os as _o\\n"
        f"from storage import device_cutover as _c, device_verified_image as _v\\n"
        f"_log = {log_path!r}\\n"
        f"def _rec(entry):\\n"
        f"    with open(_log, 'a', encoding='utf-8') as _f:\\n"
        f"        _f.write(_j.dumps(entry) + '\\\\n')\\n"
        f"_orig_vp = _c._verify_pair\\n"
        f"def _obs_vp(*a, **kw):\\n"
        f"    _rec({{'op': 'verify_pair', 'dir': str(a[0])}})\\n"
        f"    return _orig_vp(*a, **kw)\\n"
        f"_c._verify_pair = _obs_vp\\n"
        f"_orig_sha = _v._sha256\\n"
        f"def _obs_sha(stream):\\n"
        f"    st = _o.fstat(stream.fileno())\\n"
        f"    _rec({{'op': 'sha256', 'dev': st.st_dev, 'ino': st.st_ino, 'size': st.st_size}})\\n"
        f"    return _orig_sha(stream)\\n"
        f"_v._sha256 = _obs_sha\\n"
    )

    def observed_popen(cmd, *args, **kwargs):
        if isinstance(cmd, list) and len(cmd) >= 4 and cmd[2] == '-c' and '_worker()' in cmd[3]:
            cmd = list(cmd)
            cmd[3] = cmd[3].replace(
                'from vibe.device_cutover_handoff import _worker;',
                'from vibe.device_cutover_handoff import _worker;' + observer,
            )
        return orig_popen(cmd, *args, **kwargs)

    handoff.subprocess.Popen = observed_popen

cfg = V2Config.load()
started_flag = False
state = None
try:
    with measure_device_boundary() as timing:
        with main._shipping_preparation() as prepare:
            prepare(cfg)
            state = prepare.device_storage.state
    runtime.mark_service_instance_started()
    started_flag = runtime.service_instance_started(os.getpid())
finally:
    if runtime.current_process_owns_service_instance():
        runtime.release_service_instance_lock()

print(json.dumps({
    'state': state,
    'boundary_elapsed': timing.boundary_elapsed,
    'budget': timing.budget,
    'whole_elapsed': timing.whole_elapsed,
    'started': started_flag,
}), flush=True)
'''


def _run_service_start(
    root: Path, cwd: Path, env: dict[str, str], *, label: str, isolate_pids: bool = False,
    log_path: Path | None = None,
) -> tuple[dict, BoundaryMeasurement]:
    proc = subprocess.run(
        [sys.executable, '-IB', '-c', _START_RUNNER, str(root), '1' if isolate_pids else '0',
         str(log_path) if log_path is not None else ''],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert proc.returncode == 0, f'service start failed ({proc.returncode}): {proc.stderr or proc.stdout}'
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    payload = json.loads(lines[-1])
    record_boundary_timing(
        label=label,
        state=payload['state'],
        boundary_elapsed=payload['boundary_elapsed'],
        budget=payload['budget'],
        whole_elapsed=payload['whole_elapsed'],
    )
    return payload, BoundaryMeasurement(
        budget=payload['budget'],
        boundary_elapsed=payload['boundary_elapsed'],
        whole_elapsed=payload['whole_elapsed'],
        state=payload['state'],
    )


def _run_service_start_until_ready(
    root: Path, cwd: Path, env: dict[str, str], *, label: str, reg: Path,
    isolate_pids: bool = False, log_path: Path | None = None,
) -> dict:
    def _attempt(n: int):
        return _run_service_start(
            root, cwd, env, label=f'{label}[{n}]', isolate_pids=isolate_pids, log_path=log_path,
        )

    payload, _ = start_until_ready(
        _attempt,
        label=label,
        registry=reg,
        private_path=reg.parent / 'mobile' / 'mobile.sqlite3',
        on_budget_exhausted=lambda p, _t, _n: assert_started(p),
    )
    return payload


def assert_started(payload: dict) -> None:
    assert payload['started'] is True


def _read_events(log_path: Path) -> list[dict]:
    if not log_path.exists():
        return []
    return [json.loads(line) for line in log_path.read_text(encoding='utf-8').splitlines() if line.strip()]


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize(
    'variant,expected_images',
    [
        ('populated-health', {'main.sqlite3', 'private.sqlite3'}),
        ('witnessed-empty', {'main.sqlite3'}),
        ('populated-schedule', {'main.sqlite3'}),
    ],
    ids=['populated-health', 'witnessed-empty', 'populated-schedule'],
)
def test_moved_home_does_not_reverify_proof_copies_on_subsequent_start(
    tmp_path, monkeypatch, released_device_data, variant, expected_images
):
    """Paragraphs a, d, and e (inventory row S3): cached proof verification stays bounded and skips re-verifying unchanged proof copies across starts.

    Expected boundary answer for a healthy moved home: 'ready', returned within the
    10-second start budget, with non-device queries answering, proof copies untouched,
    and no proof-copy re-verification or full-image re-hashing on a cached subsequent
    service start in a fresh process.
    """
    import main

    home = tmp_path / 'instance'
    monkeypatch.setenv('AVIBE_HOME', str(home))
    reg = paths.get_sqlite_state_path()
    assert reg.resolve().is_relative_to(tmp_path.resolve())

    cfg = V2Config.default()
    cfg.save()
    with monkeypatch.context() as prior:
        prior.setattr(device_channel_release, 'SHIPS_V1', False)
        repair_sqlite_state(primary_platform=cfg.platform, include_counts=False)
    if variant == 'populated-health':
        released_device_data(kind='health')
    elif variant == 'populated-schedule':
        released_device_data(kind='alarm')

    with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261201_0106',)]

    root = Path(main.__file__).resolve().parent
    env = {k: os.environ[k] for k in ('HOME', 'AVIBE_HOME', 'PATH', 'SYSTEMROOT', 'TMPDIR') if k in os.environ}

    # Start 0: move the released home to the paired generation.
    log0 = tmp_path / 'start0-events.jsonl'
    start0 = _run_service_start_until_ready(
        root, tmp_path, env, label=f's11[{variant}]:start0', reg=reg, isolate_pids=True, log_path=log0,
    )
    assert start0['started'] is True and start0['state'] == 'ready'

    with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261201_0107',)]
        cut_record = json.loads(
            db.execute("SELECT value_json FROM state_meta WHERE key='device.storage.cut.v1'").fetchone()[0]
        )
        assert cut_record['phase'] == 'paired'

    baseline = reg.parent / 'mobile' / ('baseline-' + cut_record['cut'])
    assert baseline.is_dir()
    assert {p.name for p in baseline.iterdir()} == expected_images | {'manifest'}

    image_ids = {
        (p.lstat().st_dev, p.lstat().st_ino): p.name
        for p in (baseline / name for name in expected_images)
    }

    events0 = _read_events(log0)
    assert any(e['op'] == 'verify_pair' for e in events0), 'observer must detect real proof verification'
    hashed0 = {image_ids[(e['dev'], e['ino'])] for e in events0 if e['op'] == 'sha256' and (e['dev'], e['ino']) in image_ids}
    assert hashed0 == expected_images

    # Start 1: first paired start ensures the persistent baseline verification cache is populated.
    start1 = _run_service_start_until_ready(
        root, tmp_path, env, label=f's11[{variant}]:start1', reg=reg,
    )
    assert start1['started'] is True and start1['state'] == 'ready'

    with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT value_json FROM state_meta WHERE key=?', (BASELINE_KEY,)).fetchone() is not None

    proof_before = {p.name: p.read_bytes() for p in baseline.iterdir()}
    live_private = (
        reg.parent / 'mobile' / 'mobile.sqlite3'
        if variant == 'populated-health'
        else reg.parent / 'mobile' / 'device-v1.sqlite3'
        if variant == 'populated-schedule'
        else None
    )
    live_before = live_private.read_bytes() if live_private is not None else None

    # Start 2: subsequent paired start in a fresh service process with unchanged proof copies.
    log2 = tmp_path / 'start2-events.jsonl'
    start2 = _run_service_start_until_ready(
        root, tmp_path, env, label=f's11[{variant}]:start2', reg=reg, log_path=log2,
    )
    assert start2['started'] is True
    assert start2['state'] == 'ready'

    with closing(SQLiteSessionsService(reg)) as sessions:
        assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT

    assert {p.name: p.read_bytes() for p in baseline.iterdir()} == proof_before
    if live_private is not None:
        assert live_private.read_bytes() == live_before

    events2 = _read_events(log2)
    reverified = [
        e['op'] if e['op'] == 'verify_pair' else f"sha256:{image_ids[(e['dev'], e['ino'])]}"
        for e in events2
        if e['op'] == 'verify_pair' or (e['op'] == 'sha256' and (e['dev'], e['ino']) in image_ids)
    ]
    assert reverified == [], f'cached paired start still re-verified proof copies: {reverified}'
