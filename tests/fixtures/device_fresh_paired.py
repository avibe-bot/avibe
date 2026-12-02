"""Function-scoped fresh home paired by the installed service migration graph."""
from contextlib import closing
import os
import sqlite3

import pytest

from config import paths
from config.v2_config import V2Config
from core import device_channel_release
from storage.device_cutover import open_paired_source, require_completed_main
from vibe import device_cutover_handoff as handoff, runtime


@pytest.fixture
def fresh_paired_home(tmp_path, monkeypatch):
    """Start storage, not a listener or controller. Never clone a paired database."""
    import main as service

    home = tmp_path / 'fresh-paired-instance'
    home.mkdir(mode=0o700)
    monkeypatch.setenv('AVIBE_HOME', str(home))
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    registry = paths.get_sqlite_state_path()
    assert registry.is_relative_to(home) and not os.path.lexists(registry)
    assert not runtime.current_process_owns_service_instance()
    try:
        # As in test_service_issues_on_real_exclusion_through_alembic_commit_and_pair:
        # no other process owns this new home. Do not enumerate the live host.
        with monkeypatch.context() as census:
            census.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid()])
            with service._shipping_preparation() as prepare:
                prepare(V2Config.default())
        with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as conn:
            conn.execute('BEGIN')
            require_completed_main(conn)
            source = open_paired_source(conn)
            assert source.existing_store() is None  # never-linked, witnessed empty; no private creation
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()
    return home
