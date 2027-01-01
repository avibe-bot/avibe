"""A dead preparing service must not leave optional work holding the next start's lock."""
import contextlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

import psutil
import pytest

from config import paths
from config.v2_config import V2Config
from core import device_channel_release
from storage.importer import repair_sqlite_state
from tests.process_helpers import process_exited
from vibe import device_cutover_handoff as handoff, runtime


_START = '''
import json, os, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import main
from config.v2_config import V2Config
from vibe import device_cutover_handoff as h, runtime
h.processes.psutil.pids = lambda: [os.getpid()]
point, mark = sys.argv[2:4]
if point:
    snippet = """
import os, sys, time
from pathlib import Path
from storage import device_cutover as cut, device_legacy_attach as stage, device_move_space as space
from vibe import device_cutover_handoff as h
from contextlib import contextmanager
point, mark = %r, %r
def pause(*args, **kwargs):
    target = Path(mark)
    partial = target.with_name(f'{target.name}.{os.getpid()}.partial')
    partial.write_text(f'{os.getpid()} {sys.argv[1]}' + chr(10), encoding='ascii')
    os.replace(partial, target)
    time.sleep(60)
if point == 'inspect': space.move_has_space = pause
elif point == 'verify': cut.verify_sealed_source = pause
elif point == 'stage': stage.stage_paired_start = pause
elif point == 'metadata':
    original = h._marker_writer
    @contextmanager
    def writer(*args, **kwargs):
        with original(*args, **kwargs) as db:
            pause()
            yield db
    h._marker_writer = writer
""" % (point, mark)
    spawn = h.subprocess.Popen
    def launch(argv, **kwargs):
        argv = list(argv)
        marker = 'from vibe.device_cutover_handoff import _worker;_worker()'
        assert marker in argv[3]
        argv[3] = argv[3].replace(marker, snippet + '\\n' + marker)
        return spawn(argv, **kwargs)
    h.subprocess.Popen = launch
try:
    with main._shipping_preparation() as prepare:
        prepare(V2Config.default())
    runtime.mark_service_instance_started()
    print(json.dumps([runtime.service_instance_started(os.getpid()), prepare.device_storage.state]), flush=True)
finally:
    runtime.release_service_instance_lock(verify_owner=True)
'''


def _read_mark(path: Path) -> tuple[int, float] | None:
    try:
        text = path.read_text(encoding='ascii')
    except (OSError, UnicodeDecodeError):
        return None
    if not text.endswith('\n') or '\n' in text[:-1]:
        return None
    parts = text[:-1].split()
    if len(parts) != 2:
        return None
    try:
        pid = int(parts[0])
        deadline = float(parts[1])
    except ValueError:
        return None
    if pid <= 0 or not math.isfinite(deadline):
        return None
    return pid, deadline


@pytest.mark.no_sqlite_template
def test_storage_worker_bypasses_windows_venv_redirector(tmp_path, monkeypatch):
    launcher = tmp_path / 'venv' / 'Scripts' / 'python.exe'
    base = tmp_path / 'python.exe'
    launcher.parent.mkdir(parents=True)
    launcher.touch()
    base.touch()
    (launcher.parent.parent / 'pyvenv.cfg').write_text(f'home = {base.parent}\n', encoding='utf-8')
    selected = SimpleNamespace(platform='win32', executable=str(launcher), _base_executable=str(base))
    monkeypatch.setattr(handoff, 'sys', selected)
    monkeypatch.setattr(runtime, 'sys', selected)
    monkeypatch.setattr(runtime, 'current_process_owns_service_instance', lambda: True)
    requests = []

    def capture(argv, **options):
        requests.append((argv, options))
        raise OSError('no process created')

    monkeypatch.setattr(handoff.subprocess, 'Popen', capture)
    state, reason = handoff._bounded_prepare((), False, time.monotonic() + 3)
    assert state.state == 'waiting' and reason.code == 'transient_io'
    (argv, options), = requests
    assert argv[:3] == [str(launcher), '-IB', '-c']
    assert options.get('executable') == str(base)
    assert options['env']['__PYVENV_LAUNCHER__'] == str(launcher)


@pytest.mark.no_sqlite_template
def test_mark_reader_accepts_only_whole_records(tmp_path):
    mark = tmp_path / 'inside'
    assert _read_mark(mark) is None
    for incomplete in ('', '123', '123 45.5', '123\n', '0 45.5\n', '-1 45.5\n',
                       'abc 45.5\n', '123 nan\n', '123 inf\n', '123 45.5 extra\n', '123\n45.5\n'):
        mark.write_text(incomplete, encoding='ascii')
        assert _read_mark(mark) is None
    mark.write_text('123 45.5\n', encoding='ascii')
    assert _read_mark(mark) == (123, 45.5)


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('point', ['inspect', 'verify', 'metadata', 'stage'])
def test_parent_death_releases_optional_lock_for_next_service(tmp_path, monkeypatch, released_device_data, point):
    home = tmp_path / 'instance'
    monkeypatch.setenv('AVIBE_HOME', str(home))
    with monkeypatch.context() as prior:
        prior.setattr(device_channel_release, 'SHIPS_V1', False)
        repair_sqlite_state(primary_platform=V2Config.default().platform, include_counts=False)
    released_device_data()
    registry = paths.get_sqlite_state_path()
    private = registry.parent / 'mobile/mobile.sqlite3'
    original = private.read_bytes()
    from storage.lock import MigrationFileLock, MigrationLockTimeout, migration_lock_path_for
    env = {k: os.environ[k] for k in ('PATH', 'SYSTEMROOT', 'TMPDIR', 'AVIBE_HOME') if k in os.environ}
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    args = [sys.executable, '-IB', '-c', _START, str(Path(__file__).resolve().parents[1])]
    mark = tmp_path / 'inside'
    with subprocess.Popen([*args, point, str(mark)], env=env, cwd=tmp_path, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as parent:
        child = None
        try:
            limit = time.monotonic() + 20
            while True:
                record = _read_mark(mark)
                if record is not None or parent.poll() is not None or time.monotonic() >= limit:
                    break
                time.sleep(.02)
            assert record is not None, 'worker did not reach the selected operation'
            assert not list(tmp_path.glob(f'{mark.name}.*.partial'))
            pid, deadline = record
            child = psutil.Process(pid)
            assert child.ppid() == parent.pid
            with pytest.raises(MigrationLockTimeout):
                with MigrationFileLock(migration_lock_path_for(registry), timeout_seconds=0):
                    pytest.fail('fault did not hold migration.lock')
            # Sealing legitimately changes the physical SQLite image. Compare the exact
            # private files immediately across owner death, before the next start can seal.
            images = {p: p.read_bytes() for p in private.parent.rglob('*.sqlite3') if p.is_file()}
            assert images
            if point in ('inspect', 'verify'):
                assert images[private] == original
            parent.kill()
            parent.wait(timeout=3)
            child.wait(timeout=min(3, max(0, deadline - time.monotonic())))
            assert {p: p.read_bytes() for p in private.parent.rglob('*.sqlite3') if p.is_file()} == images
            # Prove the next service can perform ordinary preparation itself, not just that the PID exited.
            result = subprocess.run([*args, '', ''], env=env, cwd=tmp_path, capture_output=True, text=True, timeout=15)
            assert result.returncode == 0, result.stderr
            ready, state = json.loads(result.stdout.splitlines()[-1])
            assert ready is True and state == 'ready'
        finally:
            if parent.poll() is None:
                parent.kill()
                parent.wait(timeout=3)
            if child is not None:
                with contextlib.suppress(psutil.NoSuchProcess):
                    if not process_exited(child):
                        child.kill()
                        child.wait(timeout=3)


def test_device_cutover_worker_fast_path_loads_no_orm_or_pydantic(tmp_path):
    """The short-lived device cutover child stays free of ORM, Alembic, and V2Config imports."""
    from storage.device_cutover import MAIN_TABLES, _SEALED_MAIN_COLUMNS
    from storage.models import metadata

    for table in MAIN_TABLES:
        assert _SEALED_MAIN_COLUMNS[table] == frozenset(metadata.tables[table].columns.keys())

    repo_root = str(Path(__file__).resolve().parents[1])
    probe = (
        "import json, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from vibe.device_cutover_handoff import _worker\n"
        "from storage import (\n"
        "    device_cutover,\n"
        "    device_empty_move,\n"
        "    device_detach,\n"
        "    device_pool_erase,\n"
        "    device_legacy_attach,\n"
        "    device_legacy_notice,\n"
        "    device_move_space,\n"
        "    device_health_address,\n"
        ")\n"
        "from vibe.binding_admission import reset_in_progress\n"
        "from vibe.runtime import ensure_dirs\n"
        "from storage.installed_head import unpatched_sealing_epochs\n"
        "assert unpatched_sealing_epochs() == (3, 4)\n"
        "forbidden = ('sqlalchemy', 'alembic', 'pydantic', 'config.v2_config', "
        "'storage.models', 'storage.db', 'storage.migrations')\n"
        "print(json.dumps([m for m in forbidden if m in sys.modules]))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-IB", "-c", probe, repo_root],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout.strip()) == []


def test_dev_state_guard_handles_partially_initialized_migrations_module(monkeypatch, tmp_path):
    """A partially initialized storage.migrations entry falls back to the stdlib guard without AttributeError."""
    import types
    import storage
    from config import paths
    from storage import dev_state_guard

    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    default_home = tmp_path / "fake_user_home"
    default_home.mkdir()
    (default_home / paths.AVIBE_HOME_DIRNAME).symlink_to(home, target_is_directory=True)

    monkeypatch.setenv("AVIBE_HOME", str(home))
    monkeypatch.delenv(dev_state_guard.ALLOW_DEV_STATE_MIGRATION_ENV, raising=False)
    monkeypatch.setattr(dev_state_guard.Path, "home", classmethod(lambda cls: default_home))
    partial = types.ModuleType("storage.migrations")
    monkeypatch.setitem(sys.modules, "storage.migrations", partial)
    monkeypatch.setattr(storage, "migrations", partial, raising=False)
    with pytest.raises(dev_state_guard.UnsafeDefaultStateMigrationError):
        dev_state_guard.guard_source_checkout_default_state_bootstrap()


def test_legacy_attach_stage_paired_start_rejects_replaced_registry_before_writing(monkeypatch, tmp_path):
    """Swapping the registry pathname during stage_items must fail before writing receipts to the replacement."""
    import shutil
    import sqlite3
    from contextlib import closing
    from types import SimpleNamespace
    from config import paths
    from storage import device_legacy_attach
    from storage.db import create_sqlite_engine
    from storage.models import metadata
    from storage.registry_binding import IncompatibleDatabaseRevisionError

    home = tmp_path / "home"
    monkeypatch.setenv("AVIBE_HOME", str(home))
    reg_path = paths.get_sqlite_state_path()
    reg_path.parent.mkdir(parents=True, exist_ok=True)
    eng = create_sqlite_engine(reg_path)
    try:
        metadata.create_all(eng)
    finally:
        eng.dispose()
    replacement = tmp_path / "replacement.sqlite"
    shutil.copyfile(reg_path, replacement)

    class _FakeMobileStore:
        @contextlib.contextmanager
        def transaction(self):
            with closing(sqlite3.connect(":memory:")) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute(
                    "CREATE TABLE channel_legacy_items(cut TEXT, outcome TEXT, binding TEXT, instance TEXT, "
                    "subject TEXT, device TEXT, alias TEXT, since INTEGER)"
                )
                yield conn

    fake_source = SimpleNamespace(cut="cut-1", main=reg_path, private=None, mobile_store=lambda: _FakeMobileStore())
    monkeypatch.setattr("storage.device_cutover.open_paired_source", lambda _reg: fake_source)

    def swap_registry(_source):
        os.replace(replacement, reg_path)
        return True

    monkeypatch.setattr(device_legacy_attach, "stage_items", swap_registry)
    with pytest.raises(IncompatibleDatabaseRevisionError):
        device_legacy_attach.stage_paired_start(proof=None)

    with closing(sqlite3.connect(reg_path)) as conn:
        rows = conn.execute("SELECT key FROM state_meta WHERE key LIKE 'device.legacy.schedule.v1:%'").fetchall()
    assert rows == []
