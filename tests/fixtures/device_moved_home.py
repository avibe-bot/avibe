"""Copy only a released, pre-move seed. Each case gets its own witnessed files."""
from contextlib import closing
from functools import lru_cache
import shutil
import sqlite3
import time

import pytest


@pytest.fixture(scope='session')
def tagged_device_seed(tmp_path_factory):
    from tests.test_device_health_release_compat import run_phone, source

    root = tmp_path_factory.mktemp('release-device-seed')
    tree = root / 'release'
    tree.mkdir()
    source('v3.2.10', tree, 'tests/test_device_health_cleanup.py', 'tests/test_device_health_clear.py',
           required_sha='d65d94d61e15d8dc06d8971f85c49be150318d04')

    @lru_cache(maxsize=None)  # Finite phase allowlist below; never recreate a seed directory.
    def seed(phase):
        assert phase in ('pair', 'pair-signed-null', 'pair-signed-null-pending', 'pair-local', 'address-local', 'empty-file', 'callback-request', 'clear-enrollment', 'catalog-current',
                         'catalog-expired', 'audited-enrollment', 'notice-debt', 'index-reserved', 'index-committed',
                         'cancelled-callback', 'pair-expired-catalog', 'auth-personal-email', 'auth-personal-subject',
                         'auth-organization-email', 'auth-organization-subject')
        home = root / phase
        home.mkdir(mode=0o700)
        run_phone(tree, home, phase)  # tagged writer exits before copying
        instance = home / 'instance'
        with closing(sqlite3.connect((instance / 'state/vibe.sqlite').as_uri() + '?mode=ro', uri=True)) as db:
            assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261130_0104',)]
        return instance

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
