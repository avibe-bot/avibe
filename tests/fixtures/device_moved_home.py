"""Copy only a released, pre-move seed. Each case gets its own witnessed files."""
from contextlib import closing
import shutil
import sqlite3
import time

import pytest

from config import paths
from config.v2_config import V2Config
from tests.fixtures.device_fresh_paired import started_pair
from tests.test_device_health_release_compat import run_phone, source


@pytest.fixture(scope='session')
def tagged_device_seed(tmp_path_factory):
    root = tmp_path_factory.mktemp('release-device-seed')
    tree, home = root / 'release', root / 'producer'
    tree.mkdir()
    home.mkdir(mode=0o700)
    source('v3.2.10', tree)
    run_phone(tree, home, 'pair')  # tagged writer exits before anyone copies its original
    instance = home / 'instance'
    with closing(sqlite3.connect((instance / 'state/vibe.sqlite').as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261130_0104',)]
    return instance


@pytest.fixture
def moved_device_source(tagged_device_seed, tmp_path, monkeypatch, request):
    start = time.perf_counter()
    home = tmp_path / 'device-instance'
    # No hard links: writes to a test home must not change the session seed.
    shutil.copytree(tagged_device_seed, home)
    monkeypatch.setenv('AVIBE_HOME', str(home))
    registry = paths.get_sqlite_state_path()
    assert registry.is_relative_to(home) and not registry.samefile(tagged_device_seed / 'state/vibe.sqlite')
    copied = time.perf_counter()
    with started_pair(monkeypatch, V2Config.load(), test_root=tmp_path) as moved:
        assert moved.private is not None and moved.private.is_relative_to(home)
        request.node.user_properties.extend((('device_seed_copy_s', copied - start),
                                             ('device_move_s', time.perf_counter() - copied)))
    return moved
