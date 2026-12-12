"""The first sweep must not discard registered snapshots after a recordless move."""
import asyncio
import os
from pathlib import Path
import time

import pytest
from sqlalchemy import event, select

from config import paths
from modules.agents.vibey.media import MediaSnapshots
from storage import media_service
from storage.db import create_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import media_objects
from storage.sessions_service import SQLiteSessionsService


@pytest.mark.parametrize('rename', [True, False])
def test_first_sweep_keeps_registered_names_even_after_recordless_rename(tmp_path, monkeypatch, rename):
    home = tmp_path / 'a'
    monkeypatch.setenv('AVIBE_HOME', str(home))
    ensure_sqlite_state()
    sessions = SQLiteSessionsService(paths.get_sqlite_state_path())
    relative = Path('state/agent_core/media')
    data = [b'\x89PNG\r\n\x1a\n' + bytes([n]) * 64 for n in (1, 2)]
    try:
        sid = sessions.reserve_standalone_agent_session(agent_backend='vibey', session_anchor='snapshot')
        media = MediaSnapshots(sessions.engine, home / relative)
        tokens = [asyncio.run(media.snapshot(blob, 'image/png', session_id=sid)) for blob in data]
        with sessions.engine.begin() as conn:
            # Revocation changes access, not whether the content was registered.
            conn.execute(media_objects.update().where(media_objects.c.token == tokens[1]).values(revoked_at='2026-01-01'))
            names = [Path(conn.scalar(select(media_objects.c.local_path).where(media_objects.c.token == token))).name
                     for token in tokens]
    finally:
        sessions.close()
    old = time.time() - 2 * 24 * 3600
    for name in names:
        os.utime(home / relative / name, (old, old))
    if rename:
        home = home.rename(tmp_path / 'b')
        monkeypatch.setenv('AVIBE_HOME', str(home))
    assert not (home / 'state/home-location.json').exists()
    engine = create_sqlite_engine()
    plans = []

    @event.listens_for(engine, 'before_cursor_execute')
    def capture(_conn, cursor, sql, params, _context, _many):
        if sql.lstrip().upper().startswith('SELECT') and 'media_objects' in sql:
            plans.extend(row[-1] for row in cursor.execute('EXPLAIN QUERY PLAN ' + sql, params))

    try:
        assert MediaSnapshots(engine, home / relative).sweep() == (0, 0)
        assert [(home / relative / name).read_bytes() for name in names] == data
        assert sum('SEARCH media_objects' in detail for detail in plans) == len(names)
        assert sum('SCAN media_objects' in detail for detail in plans) == int(rename)
    finally:
        engine.dispose()


def test_sweep_matches_a_whole_final_component_with_either_separator(tmp_path, monkeypatch):
    import base64

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'home'))
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    media = MediaSnapshots(engine, paths.get_state_dir() / 'agent_core/media')
    try:
        old = time.time() - 2 * 24 * 3600
        images = []
        for n in (1, 2):
            blob = b'\xff\xd8\xff\xe0' + bytes([n]) * 64
            image = asyncio.run(media.save_image(base64.b64encode(blob).decode()))
            path = Path(image.path)
            os.utime(path, (old, old))
            images.append(path)
            # The second path contains the complete content name but its final
            # component is longer. Neither path is the snapshot's local path.
            foreign = str(tmp_path / 'other') + '\\' + ('prefix-' if n == 2 else '') + path.name
            with engine.begin() as conn:
                media_service.register(conn, scope_id=None, session_id=None, kind='image', source='agent_reply',
                                       local_path=foreign)
        orphan_size = images[1].stat().st_size
        assert media.sweep() == (1, orphan_size)
        assert images[0].is_file() and not images[1].exists()
    finally:
        engine.dispose()
