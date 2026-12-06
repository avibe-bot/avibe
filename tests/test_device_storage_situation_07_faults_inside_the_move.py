"""Situation 07: faults inside the guarded move give up for this start; service starts, devices off."""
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
from tests.fixtures.control_files import complete
from tests.fixtures.device_test_helpers import assert_boundary_within_budget, record_boundary_timing
from vibe.device_storage_state import UNUSABLE_KEY

_POSIX_ONLY = pytest.mark.skipif(os.name != 'posix', reason='POSIX directory symlink or open-lock rename')
_NON_ROOT = pytest.mark.skipif(
    hasattr(os, 'geteuid') and os.geteuid() == 0,
    reason='root bypasses read-only file permissions',
)

_START_RUNNER = r'''import json
import os
from pathlib import Path
import sys
import time

root = sys.argv[1]
variant = sys.argv[2]
meta = json.loads(sys.argv[3])
sys.path.insert(0, root)

import main
from config.v2_config import V2Config
from tests.fixtures.device_test_helpers import measure_device_boundary
from vibe import device_cutover_handoff as handoff, runtime


def _install_worker_hook(snippet: str) -> None:
    real_popen = handoff.subprocess.Popen
    marker = 'from vibe.device_cutover_handoff import _worker;_worker()'

    def hooked(cmd, *args, **kwargs):
        args_list = list(cmd)
        idx = args_list.index('-c') + 1
        assert marker in args_list[idx], args_list[idx]
        args_list[idx] = args_list[idx].replace(marker, snippet + '\n' + marker, 1)
        return real_popen(args_list, *args, **kwargs)

    handoff.subprocess.Popen = hooked


if variant != 'lost-lock-during-census':
    # These rows test faults *inside* the move, not host process discovery.
    # Keep the real census, limit its inventory to this process, and observe its actual answer.
    handoff.processes.psutil.pids = lambda: [os.getpid()]

if variant == 'changed-folder-identity':
    census = {'scan': 'not reached', 'admission': 'not reached'}
    discover = handoff.processes.discover
    def observed_discover(**kw):
        try:
            live = discover(**kw)
        except handoff.processes.CoverageUnknown as exc:
            census['scan'] = exc.blocker.fields() if exc.blocker else 'coverage unknown (no blocker supplied)'
            raise
        census['scan'] = sorted((g.role, g.pid) for g in live)
        return live
    handoff.processes.discover = observed_discover
    drained = handoff._drained
    def observed_drain(previous, deadline, **kwargs):
        census['admission'] = 'entered'
        allowed = drained(previous, deadline, **kwargs)
        census['admission'] = 'clear' if allowed else 'wait'
        return allowed
    handoff._drained = observed_drain
    _install_worker_hook(
        '\n'.join([
            'import os',
            'from pathlib import Path',
            'from storage import device_cutover as _c',
            '_orig = _c._constructor',
            f"_link = Path({meta['home_link']!r})",
            f"_target = Path({meta['home_b']!r})",
            'def _swap(p):',
            "    _tmp = _link.with_name(_link.name + '.next')",
            '    _tmp.symlink_to(_target)',
            '    os.replace(_tmp, _link)',
            '    return _orig(p)',
            '_c._constructor = _swap',
        ])
    )
elif variant == 'lost-lock-during-census':
    def _displace_on_census(**_):
        lock = runtime.get_service_lock_path()
        lock.rename(lock.with_suffix('.displaced'))
        lock.write_text('successor', encoding='utf-8')
        return set()

    handoff.processes.discover = _displace_on_census
elif variant == 'lost-lock-inside-guard':
    _install_worker_hook(
        '\n'.join([
            'from pathlib import Path',
            'from storage import device_cutover as _c',
            '_orig = _c._constructor',
            f"_lock = Path({meta['service_lock']!r})",
            'def _displace(p):',
            "    _lock.rename(_lock.with_suffix('.displaced'))",
            "    _lock.write_text('successor', encoding='utf-8')",
            '    return _orig(p)',
            '_c._constructor = _displace',
        ])
    )
elif variant == 'unreadable-free-space':
    _install_worker_hook(
        '\n'.join([
            'from pathlib import Path',
            'from storage import device_move_space as _s',
            'from tests.fixtures.control_files import publish as _publish',
            f"_marker = Path({meta['fault_marker']!r})",
            'def _fail(_p):',
            "    _publish(_marker, 'fired')",
            "    raise OSError('statvfs failed')",
            '_s.disk_usage = _fail',
        ])
    )

try:
    with measure_device_boundary() as timing:
        with main._shipping_preparation() as prepare:
            prepare(V2Config.default())
    runtime.mark_service_instance_started()
    lock_path = runtime.get_service_lock_path()
    displaced = lock_path.with_suffix('.displaced')
    if variant in ('lost-lock-during-census', 'lost-lock-inside-guard'):
        started_ok = json.loads(displaced.read_text(encoding='utf-8')).get('phase') == 'running'
    else:
        started_ok = runtime.service_instance_started(os.getpid())
    result = {
        'state': prepare.device_storage.state,
        'staged': getattr(prepare, 'device_staged_generation', None),
        'boundary_elapsed': timing.boundary_elapsed,
        'budget': timing.budget,
        'whole_elapsed': timing.whole_elapsed,
        'started': started_ok,
    }
    if variant == 'changed-folder-identity':
        result['census'] = census
finally:
    runtime.release_service_instance_lock(verify_owner=True)

print(json.dumps(result), flush=True)
'''


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize(
    'variant',
    [
        pytest.param('changed-folder-identity', marks=_POSIX_ONLY),
        pytest.param('lost-lock-during-census', marks=_POSIX_ONLY),
        pytest.param('lost-lock-inside-guard', marks=_POSIX_ONLY),
        pytest.param('failed-disk-write', marks=_NON_ROOT),
        'unreadable-free-space',
    ],
)
def test_faults_inside_the_guarded_move_start_service_and_leave_devices_waiting(
    tmp_path, monkeypatch, released_device_data, variant
):
    """Service starts within budget and answers 'waiting' when a fault hits inside the guarded move.

    Contract: service-first-pr-brief.md paragraphs a and b; inventory rows S30 (changed folder
    identity, lost service lock, failed disk write) and S10's error case (unreadable free-space
    answer). Each variant is a transient fault of this start, so the boundary must return
    'waiting' (not 'unusable'), leave the old Health file untouched, and keep non-device work
    serving.
    """
    import main

    meta: dict[str, str] = {}
    if variant == 'changed-folder-identity':
        shared_state = tmp_path / 'shared-state'
        shared_runtime = tmp_path / 'shared-runtime'
        shared_state.mkdir(mode=0o700)
        shared_runtime.mkdir(mode=0o700)
        home_a = tmp_path / 'home-a'
        home_b = tmp_path / 'home-b'
        home_a.mkdir(mode=0o700)
        home_b.mkdir(mode=0o700)
        for directory in (home_a, home_b):
            (directory / 'state').symlink_to(shared_state)
            (directory / 'runtime').symlink_to(shared_runtime)
        home = tmp_path / 'instance'
        home.symlink_to(home_a)
        meta['home_link'] = str(home)
        meta['home_b'] = str(home_b)
    else:
        home = tmp_path / 'instance'

    monkeypatch.setenv('AVIBE_HOME', str(home))
    registry = paths.get_sqlite_state_path()
    assert registry.resolve().is_relative_to(tmp_path.resolve())

    cfg = V2Config.default()
    with monkeypatch.context() as prior:
        prior.setattr(device_channel_release, 'SHIPS_V1', False)
        repair_sqlite_state(primary_platform=cfg.platform, include_counts=False)
    released_device_data()

    with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261201_0106',)]

    private = registry.parent / 'mobile' / 'mobile.sqlite3'
    assert private.is_file()
    before = private.read_bytes()

    ro_lock: Path | None = None
    if variant == 'failed-disk-write':
        ro_lock = private.with_suffix('.migration.lock')
        ro_lock.touch()
        ro_lock.chmod(0o400)
    elif variant == 'lost-lock-inside-guard':
        meta['service_lock'] = str(paths.get_runtime_dir() / 'service.lock')
    elif variant == 'unreadable-free-space':
        meta['fault_marker'] = str(tmp_path / 'disk-usage-fired')

    root = Path(main.__file__).resolve().parent
    env = {
        key: os.environ[key]
        for key in ('HOME', 'AVIBE_HOME', 'PATH', 'SYSTEMROOT', 'TMPDIR')
        if key in os.environ
    }
    try:
        completed = subprocess.run(
            [sys.executable, '-IB', '-c', _START_RUNNER, str(root), variant, json.dumps(meta)],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=45,
        )
    finally:
        if ro_lock is not None and ro_lock.exists():
            ro_lock.chmod(0o600)

    assert completed.returncode == 0, completed.stderr or completed.stdout
    outcome = json.loads(completed.stdout.strip().splitlines()[-1])
    record_boundary_timing(
        label=f's07[{variant}]',
        state=outcome['state'],
        boundary_elapsed=outcome['boundary_elapsed'],
        budget=outcome['budget'],
        whole_elapsed=outcome['whole_elapsed'],
    )

    if variant == 'changed-folder-identity':
        assert home.resolve() == Path(meta['home_b']).resolve(), (
            f"constructor swap not reached: state={outcome['state']}, census={outcome['census']}, "
            f"boundary={outcome['boundary_elapsed']:.3f}s; no finer worker return reason is exposed"
        )
    elif variant in ('lost-lock-during-census', 'lost-lock-inside-guard'):
        assert (paths.get_runtime_dir() / 'service.lock').read_text(encoding='utf-8') == 'successor'
    elif variant == 'unreadable-free-space':
        assert complete(Path(meta['fault_marker'])) == 'fired\n'

    assert outcome['started'] is True
    assert_boundary_within_budget(
        outcome['boundary_elapsed'],
        budget=outcome['budget'],
        whole_elapsed=outcome['whole_elapsed'],
        state=outcome['state'],
        context=f's07[{variant}]',
    )
    assert outcome['staged'] is None
    assert outcome['state'] == 'waiting'

    with closing(SQLiteSessionsService(registry)) as sessions:
        assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT

    assert private.read_bytes() == before
    with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT value_json FROM state_meta WHERE key=?', (UNUSABLE_KEY,)).fetchone() is None
