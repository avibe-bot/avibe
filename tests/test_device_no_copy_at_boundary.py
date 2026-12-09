"""Starting from the boundary parent must not budget or create a main copy."""
from contextlib import closing
import os
import sqlite3
from types import SimpleNamespace

import pytest

from config.v2_config import V2Config
from core import device_channel_release
from storage import migration_space
from tests.fixtures.registry_positions import installed_head
from tests.fixtures.device_test_helpers import measure_device_boundary, start_until_ready
from tests.test_device_move_storage import copies, parent_home
from vibe import device_cutover_processes, runtime


@pytest.mark.no_sqlite_template
def test_large_parent_without_room_for_a_copy_starts_without_a_new_backup(tmp_path, monkeypatch):
    import main
    registry = parent_home(tmp_path, monkeypatch)
    with closing(sqlite3.connect(registry)) as db, db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchone() == ('20261201_0106',)
        # Scale the space relationship, not the actual workstation's file size.
        db.execute('CREATE TABLE chat_archive_fixture(body BLOB)')
        db.execute('INSERT INTO chat_archive_fixture VALUES(zeroblob(8388608))')
    free = 1024 * 1024
    assert registry.stat().st_size > free
    monkeypatch.setattr(migration_space.shutil, 'disk_usage', lambda path: SimpleNamespace(free=free))
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    monkeypatch.setattr(device_cutover_processes.psutil, 'pids', lambda: [os.getpid()])
    before = copies(registry)
    try:
        def _run_ready(n: int):
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()
            with measure_device_boundary(label=f'no_copy_at_boundary[{n}]') as t:
                with main._shipping_preparation() as p:
                    p(V2Config.default())
            runtime.mark_service_instance_started()
            return p, t

        start_until_ready(
            _run_ready,
            label='no_copy_at_boundary',
            registry=registry,
            on_budget_exhausted=lambda _p, _t, _n: runtime.release_service_instance_lock(),
        )
        assert runtime.service_instance_started(os.getpid())
        with closing(sqlite3.connect(registry)) as db:
            assert db.execute('SELECT version_num FROM alembic_version').fetchone() == (installed_head(),)
            assert db.execute('SELECT name FROM sqlite_schema WHERE type=\'table\' AND name IN (?,?) ORDER BY name',
                              ('device_sealed_system_schedule_attempts', 'device_sealed_system_schedule_operations')).fetchall() == [
                ('device_sealed_system_schedule_attempts',), ('device_sealed_system_schedule_operations',)]
            assert db.execute('SELECT length(body) FROM chat_archive_fixture').fetchone() == (8388608,)
        assert copies(registry) == before
    finally:
        runtime.release_service_instance_lock()
