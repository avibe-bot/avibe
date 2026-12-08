"""The supported move needs two small free-space readings, never a rollback image."""
from contextlib import closing
import json
import os
import shutil
import sqlite3
from types import SimpleNamespace

import pytest

from config import paths
from tests.fixtures.registry_positions import installed_head
from config.v2_config import V2Config
from core import device_channel_release
from storage import device_cutover as cut, device_move_space as floor, migrations
from storage.importer import ensure_sqlite_state
from storage.sessions_service import RESERVATION_ABSENT, SQLiteSessionsService
from tests.fixtures.device_fresh_paired import started_pair
from tests.fixtures.device_test_helpers import measure_device_boundary
from tests.fixtures.guarded_device_home import released_device_data  # noqa: F401
from vibe import device_cutover_handoff as handoff, runtime
from vibe.device_storage_state import UNUSABLE_KEY


def _install_worker_hook(monkeypatch, snippet: str) -> None:
    real_popen = handoff.subprocess.Popen
    marker = 'from vibe.device_cutover_handoff import _worker;_worker()'

    def hooked(cmd, *args, **kwargs):
        args_list = list(cmd)
        idx = args_list.index('-c') + 1
        assert marker in args_list[idx], args_list[idx]
        args_list[idx] = args_list[idx].replace(marker, snippet + '\n' + marker, 1)
        return real_popen(args_list, *args, **kwargs)

    monkeypatch.setattr(handoff.subprocess, 'Popen', hooked)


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


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('with_phone', [False, True])
def test_move_adds_no_copy_and_successor_adds_none(tmp_path, monkeypatch, released_device_data, with_phone):
    main = parent_home(tmp_path, monkeypatch)
    if with_phone:
        released_device_data(main)
    before = copies(main)
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    monkeypatch.setattr(floor, 'disk_usage', lambda p: SimpleNamespace(free=floor.MOVE_FLOOR))
    _install_worker_hook(
        monkeypatch,
        'from types import SimpleNamespace\n'
        'from storage import device_move_space as _f\n'
        '_f.disk_usage = lambda _p: SimpleNamespace(free=_f.MOVE_FLOOR)',
    )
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


@pytest.mark.no_sqlite_template
def test_large_health_store_waits_before_staging(tmp_path, monkeypatch, released_device_data):
    import main as service

    main = parent_home(tmp_path, monkeypatch)
    released_device_data(main)
    private = main.parent / 'mobile' / 'mobile.sqlite3'
    before = private.stat().st_ino, private.read_bytes()
    marker = tmp_path / 'space-checked'
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    _install_worker_hook(monkeypatch, '\n'.join([
        'from pathlib import Path',
        'from types import SimpleNamespace',
        'from storage import device_move_space as _f',
        '_f._health_bytes = lambda p: 2 * _f.MOVE_FLOOR',
        'def _usage(p):',
        f'    Path({str(marker)!r}).touch()',
        '    return SimpleNamespace(free=_f.MOVE_FLOOR + 1)',
        '_f.disk_usage = _usage',
    ]))
    try:
        with service._shipping_preparation() as prepare:
            prepare(V2Config.default())
        assert marker.exists()
        assert prepare.device_storage.state == 'waiting'
        assert not getattr(prepare, 'device_staged_generation', None)
        assert (private.stat().st_ino, private.read_bytes()) == before
        with closing(sqlite3.connect(main)) as db:
            receipt = cut._phase(db)
            assert receipt['phase'] == 'uninspected' and 'stage' not in receipt
            assert not list(main.parent.rglob('.pair-*'))
            assert not list(main.parent.rglob('baseline-*'))
            db.execute('CREATE TABLE ordinary_write_probe(id INTEGER)')
            db.execute('INSERT INTO ordinary_write_probe VALUES (1)')
            db.commit()
        with closing(sqlite3.connect(main)) as db:
            assert db.execute('SELECT id FROM ordinary_write_probe').fetchall() == [(1,)]
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('with_phone', [False, True])
@pytest.mark.parametrize('low_disk', ['main', 'health'])
def test_below_floor_at_real_start(tmp_path, monkeypatch, released_device_data, with_phone, low_disk):
    import main as service
    main = parent_home(tmp_path, monkeypatch)
    if with_phone:
        released_device_data(main)
    mobile = main.parent/'mobile'
    mobile.mkdir(exist_ok=True, mode=0o700)
    private = mobile/'mobile.sqlite3'
    before_private = (private.stat().st_ino, private.read_bytes()) if with_phone else None
    low = main.parent if low_disk == 'main' else mobile
    marker = tmp_path/'low-space-checked'
    monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid()])
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    backup = copies(main)
    with monkeypatch.context() as short:
        short.setattr(handoff.processes, 'discover', lambda **_: pytest.fail('low space reached census'))
        _install_worker_hook(
            short,
            '\n'.join([
                'from pathlib import Path',
                'from types import SimpleNamespace',
                'from storage import device_move_space as _f',
                f'_low = Path({str(low)!r})',
                f'_marker = Path({str(marker)!r})',
                'def _usage(p):',
                "    _marker.write_text('checked', encoding='utf-8')",
                '    return SimpleNamespace(free=_f.MOVE_FLOOR - (Path(p) == _low))',
                '_f.disk_usage = _usage',
            ]),
        )
        try:
            with measure_device_boundary(label=f'move_storage[phone={with_phone}]') as timing:
                with service._shipping_preparation() as prepare:
                    prepare(V2Config.default())
            runtime.mark_service_instance_started()
            timing.assert_within_budget(context=f'move_storage[phone={with_phone}]')
            assert runtime.service_instance_started(os.getpid())
            assert marker.read_text(encoding='utf-8') == 'checked'
            assert prepare.device_storage.state == 'waiting'
            assert prepare.device_storage.quiet is (not with_phone)
            assert not getattr(prepare, 'device_staged_generation', None)
            with closing(SQLiteSessionsService(main)) as sessions:
                assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT
            with closing(sqlite3.connect(main.as_uri() + '?mode=ro', uri=True)) as db:
                assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [(installed_head(),)]
                assert cut._phase(db)['phase'] == 'uninspected'
                assert db.execute('SELECT 1 FROM state_meta WHERE key=?', (UNUSABLE_KEY,)).fetchone() is None
            if with_phone:
                assert (private.stat().st_ino, private.read_bytes()) == before_private
            assert copies(main) == backup
        finally:
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()
    _install_worker_hook(
        monkeypatch,
        'from types import SimpleNamespace\n'
        'from storage import device_move_space as _f\n'
        '_f.disk_usage = lambda _p: SimpleNamespace(free=_f.MOVE_FLOOR)',
    )
    with started_pair(monkeypatch, V2Config.default(), test_root=tmp_path) as source:
        assert copies(main) == backup
        if with_phone:
            assert source.private == private and source.file_identity[1] == before_private[0]
        else:
            assert source.existing_store() is None
