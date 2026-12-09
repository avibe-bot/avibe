"""Copy only a released, pre-move seed. Each case gets its own witnessed files."""
from contextlib import closing
from functools import lru_cache
import shutil
import sqlite3
import time

import pytest


@pytest.fixture(scope='session')
def tagged_device_seed(tmp_path_factory):
    from pathlib import Path
    import tempfile
    from tests.test_device_health_release_compat import (
        _shard_seed_lock,
        _shared_seed_cache_root,
        run_phone,
        source,
    )

    root = tmp_path_factory.mktemp('release-device-seed')
    tree_dir: Path | None = None

    def _release_tree(base: Path, *, shared: bool) -> Path:
        nonlocal tree_dir
        if shared:
            entry = base / 'release'
            ready = base / 'release.ready'
            if not (ready.is_file() and entry.is_dir()):
                with _shard_seed_lock(base / 'release.lock'):
                    if not (ready.is_file() and entry.is_dir()):
                        staging = Path(tempfile.mkdtemp(prefix='.tmp-release-', dir=base))
                        try:
                            source('v3.2.10', staging, 'tests/test_device_health_cleanup.py', 'tests/test_device_health_clear.py',
                                   required_sha='d65d94d61e15d8dc06d8971f85c49be150318d04')
                            shutil.rmtree(entry, ignore_errors=True)
                            staging.rename(entry)
                            ready.write_text('ok\n', encoding='utf-8')
                        except BaseException:
                            shutil.rmtree(staging, ignore_errors=True)
                            raise
            return entry
        if tree_dir is None:
            tree = root / 'release'
            tree.mkdir()
            source('v3.2.10', tree, 'tests/test_device_health_cleanup.py', 'tests/test_device_health_clear.py',
                   required_sha='d65d94d61e15d8dc06d8971f85c49be150318d04')
            tree_dir = tree
        return tree_dir

    def _build_phase(home: Path, phase: str, release_tree: Path) -> Path:
        home = home.resolve()
        home.mkdir(mode=0o700, exist_ok=True)
        run_phone(release_tree, home, phase)  # tagged writer exits before copying
        instance = home / 'instance'
        with closing(sqlite3.connect((instance / 'state/vibe.sqlite').as_uri() + '?mode=ro', uri=True)) as db:
            assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261130_0104',)]
        return instance

    @lru_cache(maxsize=None)  # Finite phase allowlist below; never recreate a seed directory.
    def seed(phase):
        assert phase in ('pair', 'pair-signed-null', 'pair-signed-null-pending', 'pair-local', 'address-local', 'empty-file', 'callback-request', 'clear-enrollment', 'catalog-current',
                         'catalog-expired', 'audited-enrollment', 'notice-debt', 'index-reserved', 'index-committed',
                         'cancelled-callback', 'pair-expired-catalog', 'auth-personal-email', 'auth-personal-subject',
                         'auth-organization-email', 'auth-organization-subject')
        # Immutable pre-move v3.2.10 seeds (never paired DBs) can be shared across lanes in one shard.
        # Keep the pinned sibling ``release`` tree beside every shared phase so consumers deriving
        # ``seed(phase).parent.parent / 'release'`` (e.g. ``device_cleanup_home.py``) always find it.
        shared_root = _shared_seed_cache_root('tagged-v3.2.10-d65d94d61e15')
        if shared_root is not None:
            release_tree = _release_tree(shared_root, shared=True)
            entry = shared_root / phase
            ready = shared_root / f'{phase}.ready'
            if not (ready.is_file() and (entry / 'instance').is_dir()):
                with _shard_seed_lock(shared_root / f'{phase}.lock'):
                    if not (ready.is_file() and (entry / 'instance').is_dir()):
                        staging = Path(tempfile.mkdtemp(prefix=f'.tmp-{phase}-', dir=shared_root))
                        try:
                            _build_phase(staging, phase, release_tree)
                            shutil.rmtree(entry, ignore_errors=True)
                            staging.rename(entry)
                            ready.write_text('ok\n', encoding='utf-8')
                        except BaseException:
                            shutil.rmtree(staging, ignore_errors=True)
                            raise
            return entry / 'instance'
        return _build_phase(root / phase, phase, _release_tree(root, shared=False))

    return seed


def copy_released_empty_file(tagged_device_seed, dest, test_root):
    """Place a distinct, closed predecessor DB, never an already-witnessed store."""
    source = tagged_device_seed('empty-file') / 'state/mobile/mobile.sqlite3'
    assert dest.resolve().is_relative_to(test_root.resolve())
    assert not any(source.with_name(source.name + suffix).exists() for suffix in ('-wal', '-shm', '-journal'))
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with source.open('rb') as src, dest.open('xb') as dst:
        shutil.copyfileobj(src, dst)
    dest.chmod(0o600)
    assert not dest.samefile(source)


@pytest.fixture
def prepare_moved_device(tagged_device_seed, tmp_path, monkeypatch, request):
    from config import paths
    from config.v2_config import V2Config
    from tests.fixtures.device_fresh_paired import started_pair

    def prepare(phase, *, configure=None):
        seed = tagged_device_seed(phase)
        start = time.perf_counter()
        home = tmp_path / 'device-instance'
        # No hard links or copied cut receipts. A second preparation in one case fails.
        shutil.copytree(seed, home)
        monkeypatch.setenv('AVIBE_HOME', str(home))
        registry = paths.get_sqlite_state_path()
        assert registry.is_relative_to(home) and not registry.samefile(seed / 'state/vibe.sqlite')
        copied = time.perf_counter()
        config = configure() if configure is not None else V2Config.load()
        prepared = time.perf_counter()
        with started_pair(monkeypatch, config, test_root=tmp_path) as moved:
            assert moved.private is not None and moved.private.is_relative_to(home)
        request.node.user_properties.extend((('device_seed_copy_s', copied - start),
                                             ('device_move_s', time.perf_counter() - prepared)))
        return moved

    return prepare


@pytest.fixture
def moved_device_source(prepare_moved_device):
    return prepare_moved_device('pair')
