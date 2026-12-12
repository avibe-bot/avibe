"""Compare stored media to the public mapper. Set AVIBE_TEST_HOME_RELOCATION_100K=1
on a dedicated Linux runner to include the producer-seeded 100,000-row benchmark.
"""
import os
import platform
import sys
from time import monotonic

import pytest
from sqlalchemy import select

from config import paths
from config.home_record import note_service_home, rebase_into_home
from config.v2_config import V2Config
from storage import media_service
from storage.db import create_sqlite_engine
from storage.home_relocation import relocate_home_stores
from storage.importer import ensure_sqlite_state
from storage.models import media_objects
from storage.sessions_service import SQLiteSessionsService


@pytest.mark.parametrize('count', [32, pytest.param(100_000, marks=pytest.mark.skipif(
    os.environ.get('AVIBE_TEST_HOME_RELOCATION_100K') != '1' or sys.platform != 'linux', reason='opt-in Linux benchmark'))])
def test_registered_media_relocation(tmp_path, monkeypatch, count, capsys):
    old, new = tmp_path / 'old%_', tmp_path / 'new home'
    monkeypatch.setenv('AVIBE_HOME', str(old))
    ensure_sqlite_state()
    cfg = V2Config.default()
    cfg.save()
    note_service_home()
    sessions = SQLiteSessionsService(paths.get_sqlite_state_path())
    variants = [str(old / 'attachments/a%_λ'), str(old) + '/./inside', str(old) + '/../outside',
                str(new / 'present'), str(old) + '-suffix', str(old) + '//sub']
    started = monotonic()
    try:
        sid = sessions.reserve_standalone_agent_session(agent_backend='vibey', session_anchor='media')
        with sessions.engine.begin() as conn:
            for n in range(count):
                prefix = variants[n] if n < len(variants) else variants[0]
                media_service.register(conn, scope_id=None, session_id=sid, kind='file', source='agent_reply',
                                       local_path=f'{prefix}/{n}.dat')
    finally:
        sessions.close()
    seed_time = monotonic() - started
    old.rename(new)
    monkeypatch.setenv('AVIBE_HOME', str(new))
    note_service_home()
    started = monotonic()
    relocate_home_stores(cfg)
    elapsed = monotonic() - started
    if count == 100_000:
        with capsys.disabled():
            print(f'home relocation: {count} rows, seed={seed_time:.3f}s, pass={elapsed:.3f}s, '
                  f'{count / elapsed:.0f} rows/s; {platform.system()} {platform.machine()}, '
                  f'{os.environ.get("RUNNER_ENVIRONMENT", "runner")} {os.environ.get("ImageOS", "")}')
    # Expected values come from the move, not from the SQLite update or mapper.
    expected = [str(new / 'attachments/a%_λ/0.dat'), str(new / 'inside/1.dat'),
                f'{old}/../outside/2.dat', f'{new}/present/3.dat', f'{old}-suffix/4.dat', str(new / 'sub/5.dat')]
    for n, p in enumerate(variants):
        source = f'{p}/{n}.dat'
        mapped = rebase_into_home(source)
        assert (str(mapped) if mapped is not None else source) == expected[n]
    engine = create_sqlite_engine()
    try:
        with engine.connect() as conn:
            actual = set(conn.execute(select(media_objects.c.local_path)).scalars())
        assert len(actual) == count
        assert set(expected) <= actual
        assert all(str(new / f'attachments/a%_λ/{n}.dat') in actual for n in range(len(variants), count))
    finally:
        engine.dispose()
