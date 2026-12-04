"""The supported move needs two small free-space readings, never a rollback image."""
from contextlib import closing
import json
import os
import shutil
import sqlite3
from types import SimpleNamespace

import pytest

from config import paths
from config.v2_config import V2Config
from core import device_channel_release
from storage import device_move_space as floor, migrations
from storage.importer import ensure_sqlite_state
from tests.fixtures.device_fresh_paired import started_pair
from tests.fixtures.guarded_device_home import released_device_data  # noqa: F401
from vibe import device_cutover_handoff as handoff, device_update_hold, runtime


def copies(main):
    return {p.name: p.stat().st_ino for p in (main.parent/'backups').glob('avibe-sqlite-migration-*')}


def parent_home(tmp_path, monkeypatch):
    home = tmp_path/'home-item3'
    home.mkdir(mode=0o700)
    monkeypatch.setenv('AVIBE_HOME', str(home))
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', False)
    ensure_sqlite_state()
    return paths.get_sqlite_state_path()


@pytest.mark.parametrize('crossing', [False, True])
def test_ordinary_backup_before_move_is_not_omitted(tmp_path, monkeypatch, crossing):
    home = tmp_path/'older'
    monkeypatch.setenv('AVIBE_HOME', str(home))
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', False)
    main = paths.get_sqlite_state_path()
    main.parent.mkdir(parents=True)
    migrations.run_migrations(main, revision='20261201_0105')
    assert not copies(main)
    if crossing:
        monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
        with started_pair(monkeypatch, V2Config.default(), test_root=tmp_path):
            pass
    else:
        monkeypatch.setattr(floor, 'disk_usage', lambda _: pytest.fail('OFF ran the move floor'))
        migrations.run_migrations(main, revision='20261201_0106')
    manifests = [json.loads((main.parent/'backups'/name/'manifest.json').read_text()) for name in copies(main)]
    assert [(m['from_revisions'], m['to_revisions']) for m in manifests] == [(['20261201_0105'], ['20261201_0106'])]


@pytest.mark.no_sqlite_template
def test_single_start_from_released_alarm_retires_parent_copy_on_ready_pass(tmp_path, monkeypatch):
    from core.controller import Controller
    from tests.test_device_legacy_cut import released_home

    released_home(tmp_path, 'v3.2.10', monkeypatch, 'released_schedule_items.py', '--one-alarm',
                  prepare_candidate=False)
    main = paths.get_sqlite_state_path()
    with closing(sqlite3.connect(main.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261130_0104',)]
        assert db.execute('SELECT count(*) FROM system_schedule_operations').fetchone() == (1,)
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    with started_pair(monkeypatch, V2Config.default(), test_root=tmp_path):
        manifests = [json.loads((main.parent/'backups'/name/'manifest.json').read_text()) for name in copies(main)]
        assert any(m['from_revisions'] == ['20261130_0104'] and m['to_revisions'] == ['20261201_0106']
                   for m in manifests)
        runtime.mark_service_instance_started()
        Controller._run_sqlite_backup_expiry_pass(None, at_start=True)
        assert not copies(main)


@pytest.mark.parametrize('with_phone', [False, True])
def test_move_adds_no_copy_and_successor_adds_none(tmp_path, monkeypatch, released_device_data, with_phone):
    main = parent_home(tmp_path, monkeypatch)
    if with_phone:
        released_device_data(main)
    before = copies(main)
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    monkeypatch.setattr(floor, 'disk_usage', lambda p: SimpleNamespace(free=floor.MOVE_FLOOR))
    monkeypatch.setattr('storage.migration_space.plan_space', lambda *_a, **_k: pytest.fail('generic move admission'))
    with started_pair(monkeypatch, V2Config.default(), test_root=tmp_path):
        assert copies(main) == before
    graph = tmp_path/'graph'
    shutil.copytree(migrations.alembic_dir(), graph, ignore=shutil.ignore_patterns('__pycache__'))
    with closing(sqlite3.connect(main)) as db:
        cut = db.execute('SELECT version_num FROM alembic_version').fetchone()[0]
    (graph/'versions'/'successor.py').write_text(f"from alembic import op\nrevision='20991231_9999'\n"
        f"down_revision={cut!r}\nMIGRATION_COMPATIBILITY='additive'\ndef upgrade():\n"
        "    op.execute('CREATE TABLE item3_successor(id INTEGER)')\n")
    monkeypatch.setattr(migrations, 'alembic_dir', lambda: graph)
    migrations.run_migrations(main)
    with closing(sqlite3.connect(main)) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20991231_9999',)]
    assert copies(main) == before


@pytest.mark.parametrize('with_phone', [False, True])
@pytest.mark.parametrize('low_disk', ['main', 'health'])
def test_below_floor_at_real_start(tmp_path, monkeypatch, released_device_data, with_phone, low_disk):
    import main as service
    main = parent_home(tmp_path, monkeypatch)
    if with_phone:
        released_device_data(main)
    mobile = main.parent/'mobile'
    mobile.mkdir(exist_ok=True, mode=0o700)
    low = main.parent if low_disk == 'main' else mobile
    monkeypatch.setattr(floor, 'disk_usage', lambda p: SimpleNamespace(free=floor.MOVE_FLOOR - (p == low)))
    monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid()])
    if not with_phone:
        visible = handoff.processes.Generation(700000, '1234.5', 'service')
        monkeypatch.setattr(handoff.processes, 'discover', lambda **_: {visible})
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    backup = copies(main)
    try:
        with service._shipping_preparation() as prepare:
            prepare(V2Config.default())
        assert handoff.cut_state() == 'predecessor' and copies(main) == backup
        if with_phone:
            assert handoff.local_status()['reason'] == 'device_cut_space_short'
            assert device_update_hold.update_hold()['reason'] == 'device_cut_space_short'
        else:
            assert not handoff._status_path().exists() and device_update_hold.update_hold() is None
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()
    monkeypatch.setattr(floor, 'disk_usage', lambda _: SimpleNamespace(free=floor.MOVE_FLOOR))
    with started_pair(monkeypatch, V2Config.default(), test_root=tmp_path):
        assert copies(main) == backup
