"""A phone already syncing must remain usable with the device channel disabled.

Use real old writers, including their signed pairing association in the main
registry. Compare OFF behavior on the two historical OFF builds. The guarded
channel-read and listener-replacement checks below still run this checkout.
"""
from __future__ import annotations

import atexit
from contextlib import closing, contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from zipfile import ZipFile

try:
    import fcntl
except ImportError:
    fcntl = None

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / 'tests/fixtures/released_health_phone.py'
CONTROL = 'e235353b85c7c543a088732d1300c5475a6b8ffe'
RELEASES = ('v3.2.9', 'gh-v3.2.10rc1', 'gh-v3.2.10rc2', 'gh-v3.2.10rc3', 'gh-v3.2.10rc4')
_SOURCE_CACHE_ROOT: tempfile.TemporaryDirectory[str] | None = None
_SOURCE_ARCHIVE_CACHE: dict[tuple[str, tuple[str, ...]], Path] = {}
_EXTRACTED_TREE_KEY: dict[str, tuple[str, tuple[str, ...]]] = {}
_PHONE_SEED_CACHE: dict[tuple[str, tuple[str, ...], str, str], Path] = {}
_CACHEABLE_PHONE_PRODUCER_PHASES = frozenset({
    'pair',
    'pair-local',
    'pair-ended',
    'pair-local-other-email',
    'pair-signed-null',
})
_PROBE_DIGEST_CACHE: tuple[str, str] | None = None


def _source_cache_dir() -> Path:
    global _SOURCE_CACHE_ROOT
    if _SOURCE_CACHE_ROOT is None or not Path(_SOURCE_CACHE_ROOT.name).is_dir():
        _SOURCE_CACHE_ROOT = tempfile.TemporaryDirectory(prefix='avibe-release-source-cache-')
        atexit.register(_SOURCE_CACHE_ROOT.cleanup)
    return Path(_SOURCE_CACHE_ROOT.name)


@contextmanager
def _shard_seed_lock(lock_path: Path):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def _shared_seed_cache_root(namespace: str) -> Path | None:
    if fcntl is None:
        return None
    raw = os.environ.get("AVIBE_CI_RELEASED_SEED_CACHE_DIR", "").strip()
    if not raw:
        return None
    base = Path(raw)
    if not base.is_dir():
        return None
    target = (base / namespace).resolve()
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    return target


def _make_files_read_only(root: Path) -> None:
    """Mark regular files read-only (keeping dirs writable) so hardlinked cache entries cannot be mutated."""
    if os.name != 'posix':
        return
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            target = os.path.join(dirpath, name)
            try:
                if not os.path.islink(target):
                    mode = os.stat(target).st_mode
                    os.chmod(target, mode & ~0o222)
            except OSError:
                pass


def _link_or_copy(src: str, dst: str) -> str:
    """Hardlink immutable archived source files on the same POSIX filesystem, falling back to copy2."""
    if os.name == 'posix' and not os.path.islink(src):
        try:
            if os.path.lexists(dst):
                if os.path.samefile(src, dst):
                    return dst
                os.unlink(dst)
            os.link(src, dst)
            return dst
        except OSError:
            pass
    return shutil.copy2(src, dst)


def _probe_digest() -> str:
    global _PROBE_DIGEST_CACHE
    resolved = os.path.realpath(PROBE)
    if _PROBE_DIGEST_CACHE is not None and _PROBE_DIGEST_CACHE[0] == resolved:
        return _PROBE_DIGEST_CACHE[1]
    digest = hashlib.sha256(Path(resolved).read_bytes()).hexdigest()[:16]
    _PROBE_DIGEST_CACHE = (resolved, digest)
    return digest


def _checkpoint_and_verify_pre_move_seed(home: Path) -> None:
    """Flush SQLite WAL frames and prove the cached home is a pre-move released seed, never a paired DB."""
    vibe_db = home / 'instance/state/vibe.sqlite'
    mobile_db = home / 'instance/state/mobile/mobile.sqlite3'
    for db_path in (vibe_db, mobile_db):
        if not db_path.is_file():
            continue
        if any(db_path.with_name(db_path.name + sfx).exists() for sfx in ('-wal', '-shm', '-journal')):
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    if vibe_db.is_file():
        with closing(sqlite3.connect(vibe_db.as_uri() + '?mode=ro', uri=True)) as conn:
            has_meta = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='state_meta'"
            ).fetchone()
            if has_meta:
                cut = conn.execute(
                    "SELECT 1 FROM state_meta WHERE key='device.storage.cut.v1'"
                ).fetchone()
                assert cut is None, 'refusing to cache a paired/cut database'


def source(revision, dest, *extra_paths, required_sha=None, product_only=False):
    git = shutil.which('git')
    if required_sha is not None:
        tag = f'refs/tags/{revision}'
        resolved = (subprocess.run([git, 'rev-parse', '--verify', f'{tag}^{{commit}}'], cwd=ROOT,
                                   capture_output=True, text=True) if git else None)
        if not resolved or resolved.returncode or resolved.stdout.strip() != required_sha:
            pytest.fail(f'Require {tag} at {required_sha}; run: git fetch --no-tags --depth=1 origin {tag}:{tag}',
                        pytrace=False)
        commit_sha = required_sha  # Archive the verified object, not the mutable name.
    else:
        resolved = (subprocess.run([git, 'rev-parse', '--verify', '--quiet', f'{revision}^{{commit}}'], cwd=ROOT,
                                   capture_output=True, text=True) if git else None)
        if not resolved or resolved.returncode or not resolved.stdout.strip():
            pytest.skip('requires local release history; required in the full-history release guard')
        commit_sha = resolved.stdout.strip()
    # Releases before the mobile entry points shipped do not have their test modules.
    test_paths = () if product_only else ('tests/__init__.py', 'tests/ui_server_test_helpers.py',
                                         'tests/test_mobile_health.py', 'tests/test_instance_device_registry.py',
                                         'tests/test_remote_access_vibe_cloud.py')
    archive_paths = (
        'config', 'core', 'vibe', 'storage', 'modules', 'main.py', 'pyproject.toml', *test_paths, *extra_paths,
    )
    cache_key = (commit_sha, archive_paths)
    cached = _SOURCE_ARCHIVE_CACHE.get(cache_key)
    if cached is None or not cached.is_dir():
        shared_root = _shared_seed_cache_root('git-archives')
        if shared_root is not None:
            digest = hashlib.sha256(json.dumps([commit_sha, list(archive_paths)]).encode()).hexdigest()[:24]
            shared_entry = shared_root / digest
            ready_marker = shared_root / f'{digest}.ready'
            if not (ready_marker.is_file() and shared_entry.is_dir()):
                with _shard_seed_lock(shared_root / f'{digest}.lock'):
                    if not (ready_marker.is_file() and shared_entry.is_dir()):
                        staging = Path(tempfile.mkdtemp(prefix=f'.tmp-{digest}-', dir=shared_root))
                        try:
                            raw = subprocess.run(
                                [git, 'archive', '--format=zip', commit_sha, *archive_paths],
                                cwd=ROOT,
                                capture_output=True,
                                check=True,
                            ).stdout
                            with ZipFile(io.BytesIO(raw)) as bundle:
                                bundle.extractall(staging)
                            _make_files_read_only(staging)
                            shutil.rmtree(shared_entry, ignore_errors=True)
                            staging.rename(shared_entry)
                            ready_marker.write_text('ok\n', encoding='utf-8')
                        except BaseException:
                            shutil.rmtree(staging, ignore_errors=True)
                            raise
            _SOURCE_ARCHIVE_CACHE[cache_key] = shared_entry
            cached = shared_entry
        else:
            raw = subprocess.run(
                [git, 'archive', '--format=zip', commit_sha, *archive_paths],
                cwd=ROOT,
                capture_output=True,
                check=True,
            ).stdout
            staging = Path(tempfile.mkdtemp(dir=_source_cache_dir()))
            # Preserve ZipFile extraction semantics so archived symlinks remain regular text files inside dest.
            with ZipFile(io.BytesIO(raw)) as bundle:
                bundle.extractall(staging)
            _make_files_read_only(staging)
            _SOURCE_ARCHIVE_CACHE[cache_key] = staging
            cached = staging
    shutil.copytree(cached, dest, copy_function=_link_or_copy, dirs_exist_ok=True)
    _EXTRACTED_TREE_KEY[os.path.realpath(dest)] = cache_key
    return dest


@pytest.fixture(scope='module')
def control(tmp_path_factory):
    return source(CONTROL, tmp_path_factory.mktemp('pre-slice-master'))


@pytest.fixture(scope='module')
def off_release(tmp_path_factory):
    return source('gh-v3.2.11rc6', tmp_path_factory.mktemp('released-off'))


def phone_env(home):
    return {**{k: os.environ[k] for k in ('PATH', 'SYSTEMROOT') if k in os.environ},
           'HOME': str(home), 'TMPDIR': os.environ.get('TMPDIR', str(home)), 'USERPROFILE': str(home), 'AVIBE_HOME': str(home / 'instance'),
           **{f'XDG_{k}_HOME': str(home / k.lower()) for k in ('CACHE', 'CONFIG', 'STATE', 'DATA')},
           'CLAUDE_CONFIG_DIR': str(home / '.claude'), 'CODEX_HOME': str(home / '.codex')}


def test_historical_master_health_refresh_controls(tmp_path):
    """Pre-cut, additive channel enabled: run the two original assertions, not a switch-off proof."""
    tree, home = tmp_path / 'master', tmp_path / 'home'
    tree.mkdir()
    home.mkdir(mode=0o700)
    source('1a889e4a82de6ab83cc1ea39f780e1076877b6bf', tree, 'tests', 'scripts')
    module = 'tests/test_device_link_read_proof.py::'
    subprocess.run([sys.executable, '-B', '-m', 'pytest', '-q', '--basetemp', str(tmp_path / 'historical-pytest'),
                    module + 'test_unstaged_slot_still_commits_health_get_transfer',
                    module + 'test_refused_observation_factory_does_not_abort_live_health'],
                   cwd=tree, env=phone_env(home), check=True, timeout=120)


def _run_phone_uncached(tree, home, phase):
    subprocess.run([sys.executable, '-IB', str(PROBE), str(tree), str(home), phase],
                   cwd=home, env=phone_env(home), timeout=90, check=True)


def run_phone(tree, home, phase):
    # No real caller, credentials, IPC routes, CLI profiles or service. An
    # isolated interpreter imports product code only from the selected tree.
    home_path = Path(home)
    tree_key = _EXTRACTED_TREE_KEY.get(os.path.realpath(tree))
    if (
        os.environ.get('CI_UNIT_TEST_NO_RELEASED_SEED_CACHE') != '1'
        and phase in _CACHEABLE_PHONE_PRODUCER_PHASES
        and tree_key is not None
        and home_path.is_dir()
        and not any(home_path.iterdir())
    ):
        commit_sha, archive_paths = tree_key
        probe_digest = _probe_digest()
        seed_key = (commit_sha, archive_paths, phase, probe_digest)
        cached = _PHONE_SEED_CACHE.get(seed_key)
        if cached is None or not cached.is_dir():
            shared_root = _shared_seed_cache_root('released-phone-seeds')
            if shared_root is not None:
                digest = hashlib.sha256(
                    json.dumps([commit_sha, list(archive_paths), phase, probe_digest]).encode()
                ).hexdigest()[:24]
                entry = shared_root / digest
                ready = shared_root / f'{digest}.ready'
                if not (ready.is_file() and entry.is_dir()):
                    with _shard_seed_lock(shared_root / f'{digest}.lock'):
                        if not (ready.is_file() and entry.is_dir()):
                            staging = Path(tempfile.mkdtemp(prefix=f'.tmp-{digest}-', dir=shared_root)).resolve()
                            staging.chmod(0o700)
                            try:
                                _run_phone_uncached(tree, staging, phase)
                                _checkpoint_and_verify_pre_move_seed(staging)
                                shutil.rmtree(entry, ignore_errors=True)
                                staging.rename(entry)
                                ready.write_text('ok\n', encoding='utf-8')
                            except BaseException:
                                shutil.rmtree(staging, ignore_errors=True)
                                raise
                _PHONE_SEED_CACHE[seed_key] = entry
                cached = entry
            else:
                staging = Path(tempfile.mkdtemp(prefix='phone-seed-', dir=_source_cache_dir())).resolve()
                staging.chmod(0o700)
                try:
                    _run_phone_uncached(tree, staging, phase)
                    _checkpoint_and_verify_pre_move_seed(staging)
                except BaseException:
                    shutil.rmtree(staging, ignore_errors=True)
                    raise
                _PHONE_SEED_CACHE[seed_key] = staging
                cached = staging
        # Always byte-copy (never hardlink) writable pre-move home seeds into each test's isolated home.
        shutil.copytree(cached, home_path, dirs_exist_ok=True)
        home_path.chmod(0o700)
        return
    _run_phone_uncached(tree, home, phase)


@pytest.mark.parametrize('release', RELEASES)
def test_released_phone_continues_on_the_same_pairing(tmp_path, control, release, off_release):
    producer = tmp_path / 'src'
    producer.mkdir()
    original = tmp_path / 'original'
    original.mkdir(mode=0o700)
    run_phone(source(release, producer), original, 'pair')
    outputs = []
    for tree, name in ((control, 'control'), (off_release, 'released-off')):
        home = tmp_path / name
        shutil.copytree(original, home)
        run_phone(tree, home, 'resume-tagged-off' if tree == off_release else 'resume-control')
        outputs.append(json.loads((home / 'observed.json').read_text()))
    assert outputs[0] == outputs[1]


def test_original_v328_phone_off_matches_master_on_two_copies(tmp_path, off_release):
    """Private schema v1 predates binding tickets; exercise the calls it supported."""
    from tests.test_device_cutover_released import args
    old, master, original = (tmp_path/name for name in ('v328','master','original'))
    for path in (old,master,original):
        path.mkdir(mode=0o700)
    source('v3.2.8',old)
    source('d0192ae0236bb5599174ebccb1a24f11c057de15',master)
    subprocess.run(args(old,original,'v1-producer'),cwd=original,env=phone_env(original),check=True,timeout=90)
    outputs = []
    for tree,name in ((master,'control'),(off_release,'released-off')):
        home = tmp_path/name
        shutil.copytree(original,home)
        role = 'v1-off-read' if tree == off_release else 'v1-control-read'
        subprocess.run(args(tree,home,role),cwd=home,env=phone_env(home),check=True,timeout=90)
        outputs.append(json.loads((home/'observed.json').read_text()))
    assert outputs[0] == outputs[1]


def test_service_start_does_not_replace_a_released_ui_listener(tmp_path, monkeypatch):
    """S3 needs listener identity/readiness, not just acquisition of the service lock."""
    from vibe import runtime

    tree = tmp_path / 'release'
    tree.mkdir()
    source('gh-v3.2.10rc4', tree, 'tests/test_instance_address.py')
    home = tmp_path / 'home'
    home.mkdir(mode=0o700)
    env = phone_env(home)
    monkeypatch.setenv('AVIBE_HOME', env['AVIBE_HOME'])
    assert runtime.get_service_lock_path().resolve().is_relative_to(home.resolve())
    assert not runtime.current_process_owns_service_instance()
    worker = ROOT / 'tests/fixtures/released_health_listener.py'
    # The pipe is the test transport. No listening socket or controller starts.
    with subprocess.Popen([sys.executable, '-IB', str(worker), str(tree), 'released'], stdin=subprocess.PIPE,
                          cwd=home, env=env) as old:
        try:
            deadline = time.monotonic() + 60
            while not (home / 'serving').exists():
                assert old.poll() is None and time.monotonic() < deadline, 'released UI failed to serve'
                time.sleep(0.05)
            runtime.acquire_service_instance_lock()
            try:
                assert runtime.current_process_owns_service_instance()
                old.communicate(input=b'probe\n', timeout=30)
                assert old.returncode == 0
                observations = json.loads((home / 'observed.json').read_text())
                assert observations == [[old.pid, 401, 401], [old.pid, 401, 401]]
                # Explicitly hand the same two synthetic addresses to the new UI.
                # This controlled replacement is not a production readiness gate.
                subprocess.run([sys.executable, '-IB', str(worker), str(ROOT), 'switched'],
                               cwd=home, env=env, check=True, timeout=60)
                pid, active, former = json.loads((home / 'replacement.json').read_text())
                assert pid != old.pid and (active, former) == (426, 426)
            finally:
                runtime.release_service_instance_lock()
        finally:
            from tests.fixtures.device_test_helpers import reap_child

            reap_child(old)


def test_pre_adoption_live_read_matches_released_command(tmp_path, control, monkeypatch):
    from contextlib import closing
    import sqlite3

    from config.v2_config import V2Config
    from tests.fixtures.device_fresh_paired import started_pair

    def reads(db):
        return [tuple(r) for r in db.execute("SELECT * FROM accesses WHERE operation='health.read' ORDER BY id")]

    producer = tmp_path / 'producer'
    original = tmp_path / 'produced'
    producer.mkdir()
    original.mkdir(mode=0o700)
    run_phone(source(RELEASES[-1],producer),original,'pair')
    outputs = []
    for tree, phase in ((control,'legacy-read'),(ROOT,'channel-read')):
        home = tmp_path / phase
        shutil.copytree(original,home)
        if phase == 'channel-read':
            # The reader forbids all child processes. The service, not the
            # reader, must stage this exact copy with its real bounded worker.
            private = home / 'instance/state/mobile/mobile.sqlite3'
            with closing(sqlite3.connect(private.as_uri() + '?mode=ro', uri=True)) as db:
                before = reads(db)
            with monkeypatch.context() as service:
                for key, value in phone_env(home).items():
                    service.setenv(key, value)
                with started_pair(service, V2Config.load(), test_root=home) as paired:
                    with paired.mobile_store().transaction(read_only=True) as db:
                        assert reads(db) == before
        run_phone(tree,home,phase)
        outputs.append(json.loads((home / 'observed.json').read_text()))
    # Only the new reader names the person. Keep the entire released payload
    # and its audit comparison exact, including days, freshness and caller.
    assert outputs[1][0].pop('person') == {'id': 'hp_e327edd7ce3a81b5d7268cd2', 'name': 'owner', 'self': True}
    assert outputs[0] == outputs[1]
