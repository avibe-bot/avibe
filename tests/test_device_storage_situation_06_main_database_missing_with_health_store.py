"""Situation 06 (S29): missing or recovery-state main database with an existing Health store."""
from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from config import paths
from config.v2_config import V2Config
from core import device_channel_release
from storage.importer import repair_sqlite_state
from storage.sessions_service import RESERVATION_ABSENT, SQLiteSessionsService
from tests.fixtures.device_test_helpers import measure_device_boundary
from vibe import device_cutover_processes, runtime

pytestmark = pytest.mark.no_sqlite_template


def _crash_database(db_path: Path, *, wal: bool) -> None:
    """Leave a real SQLite hot journal or uncheckpointed WAL via abrupt process exit."""
    subprocess.run(
        [
            sys.executable,
            '-IB',
            '-c',
            (
                'import os, sqlite3, sys\n'
                'conn = sqlite3.connect(sys.argv[1])\n'
                'wal = sys.argv[2] == "wal"\n'
                'conn.execute("PRAGMA journal_mode=" + ("WAL" if wal else "DELETE"))\n'
                'conn.execute("PRAGMA wal_autocheckpoint=0")\n'
                'conn.execute("CREATE TABLE crash_fixture(data BLOB)")\n'
                'conn.commit()\n'
                'conn.execute("PRAGMA cache_size=1")\n'
                'conn.execute("BEGIN IMMEDIATE")\n'
                'conn.execute("UPDATE alembic_version SET version_num=\'uncommitted\'" if not wal else "SELECT 1")\n'
                'for _ in range(20):\n'
                '    conn.execute("INSERT INTO crash_fixture VALUES (zeroblob(8192))")\n'
                'if wal:\n'
                '    conn.commit()\n'
                'os._exit(0)\n'
            ),
            str(db_path),
            'wal' if wal else 'journal',
        ],
        check=True,
        timeout=30,
    )


def _seed_predecessor_main(cfg: V2Config, monkeypatch) -> Path:
    with monkeypatch.context() as prior:
        prior.setattr(device_channel_release, 'SHIPS_V1', False)
        repair_sqlite_state(primary_platform=cfg.platform, include_counts=False)
    return paths.get_sqlite_state_path()


@pytest.mark.parametrize(
    'variant',
    [
        'missing-main',
        'missing-main-journal',
        'missing-main-wal',
        'missing-main-shm',
        'missing-main-journal-unreadable-health',
        'dangling-link-in-state',
        'dangling-link-external',
        'dangling-link-external-journal',
        'zero-byte-main',
        'zero-byte-main-journal',
    ],
)
def test_missing_or_empty_main_with_health_store_starts_and_leaves_health_unusable(
    tmp_path, monkeypatch, released_device_data, variant
):
    """Paragraph j, S29: where a home without Health starts a new main DB, start and leave Health untouched/unusable."""
    import main

    instance = tmp_path / 'instance'
    monkeypatch.setenv('AVIBE_HOME', str(instance))
    monkeypatch.delenv('AVIBE_SESSION_ID', raising=False)
    monkeypatch.setattr(device_cutover_processes.psutil, 'pids', lambda: [os.getpid()])

    cfg = V2Config.default()
    reg = paths.get_sqlite_state_path()
    assert reg.resolve().is_relative_to(tmp_path.resolve())

    if variant == 'missing-main-journal-unreadable-health':
        private = reg.parent / 'mobile' / 'mobile.sqlite3'
        private.parent.mkdir(parents=True, mode=0o700)
        private.write_bytes(b'unreadable Health store')
    else:
        released_device_data()
        private = reg.parent / 'mobile' / 'mobile.sqlite3'

    assert private.resolve().is_relative_to(tmp_path.resolve()) and private.is_file()
    before_bytes = private.read_bytes()
    before_ino = private.stat().st_ino

    symlink_target: Path | None = None
    if variant == 'missing-main':
        assert not reg.exists()
    elif variant == 'missing-main-journal':
        _seed_predecessor_main(cfg, monkeypatch)
        _crash_database(reg, wal=False)
        assert reg.with_name(reg.name + '-journal').is_file()
        reg.unlink()
    elif variant == 'missing-main-wal':
        _seed_predecessor_main(cfg, monkeypatch)
        _crash_database(reg, wal=True)
        assert reg.with_name(reg.name + '-wal').is_file()
        reg.unlink()
        shm = reg.with_name(reg.name + '-shm')
        if shm.exists():
            shm.unlink()
    elif variant == 'missing-main-shm':
        reg.parent.mkdir(parents=True, exist_ok=True)
        reg.with_name(reg.name + '-shm').write_bytes(b'recovery evidence')
    elif variant == 'missing-main-journal-unreadable-health':
        reg.parent.mkdir(parents=True, exist_ok=True)
        reg.with_name(reg.name + '-journal').write_bytes(b'recovery evidence')
    elif variant == 'dangling-link-in-state':
        symlink_target = reg.with_name('selected.sqlite')
        reg.symlink_to(symlink_target)
    elif variant in ('dangling-link-external', 'dangling-link-external-journal'):
        symlink_target = tmp_path / 'volume' / 'registry.sqlite'
        symlink_target.parent.mkdir(parents=True, exist_ok=True)
        reg.symlink_to(symlink_target)
        if variant == 'dangling-link-external-journal':
            symlink_target.with_name(symlink_target.name + '-journal').write_bytes(b'recovery evidence')
    elif variant == 'zero-byte-main':
        reg.parent.mkdir(parents=True, exist_ok=True)
        reg.touch()
        assert reg.stat().st_size == 0
    elif variant == 'zero-byte-main-journal':
        reg.parent.mkdir(parents=True, exist_ok=True)
        reg.touch()
        reg.with_name(reg.name + '-journal').write_bytes(b'recovery evidence')
        assert reg.stat().st_size == 0
    else:
        raise AssertionError(f'unhandled variant: {variant}')

    try:
        with measure_device_boundary(label=f's06[{variant}]', record=True) as timing:
            with main._shipping_preparation() as prepare:
                prepare(cfg)
        runtime.mark_service_instance_started()

        timing.assert_within_budget(context=f's06[{variant}]')
        assert runtime.service_instance_started(os.getpid())
        assert prepare.device_storage.state == 'unusable'
        assert not getattr(prepare, 'device_staged_generation', None)

        if symlink_target is not None:
            assert reg.is_symlink() and reg.readlink() == symlink_target
            assert symlink_target.is_file() and symlink_target.stat().st_size > 0
        else:
            assert reg.is_file() and reg.stat().st_size > 0

        with closing(SQLiteSessionsService(reg)) as sessions:
            assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT

        assert private.read_bytes() == before_bytes
        assert private.stat().st_ino == before_ino
        assert not list(private.parent.glob('baseline-*'))
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()


def test_hot_journal_main_with_health_store_and_incomplete_coverage_recovers_and_waits(
    tmp_path, monkeypatch, released_device_data
):
    """Paragraphs b, e, j, S29: existing main with hot rollback journal recovers ordinarily; Health waits untouched."""
    import main

    instance = tmp_path / 'instance'
    monkeypatch.setenv('AVIBE_HOME', str(instance))
    monkeypatch.delenv('AVIBE_SESSION_ID', raising=False)
    monkeypatch.setattr(device_cutover_processes.psutil, 'pids', lambda: [os.getpid()])

    cfg = V2Config.default()
    reg = paths.get_sqlite_state_path()
    assert reg.resolve().is_relative_to(tmp_path.resolve())

    _seed_predecessor_main(cfg, monkeypatch)
    _crash_database(reg, wal=False)
    assert reg.with_name(reg.name + '-journal').is_file()

    released_device_data()
    private = reg.parent / 'mobile' / 'mobile.sqlite3'
    assert private.resolve().is_relative_to(tmp_path.resolve()) and private.is_file()
    before_bytes = private.read_bytes()
    before_ino = private.stat().st_ino

    def unavailable(**_):
        raise device_cutover_processes.CoverageUnknown()

    monkeypatch.setattr(device_cutover_processes, 'discover', unavailable)

    try:
        with measure_device_boundary(label='s06[hot-journal-waiting]', record=True) as timing:
            with main._shipping_preparation() as prepare:
                prepare(cfg)
        runtime.mark_service_instance_started()

        timing.assert_within_budget(context='s06[hot-journal-waiting]')
        assert runtime.service_instance_started(os.getpid())
        assert prepare.device_storage.state == 'waiting'
        assert not getattr(prepare, 'device_staged_generation', None)

        with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
            assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261201_0107',)]

        with closing(SQLiteSessionsService(reg)) as sessions:
            assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT

        assert private.read_bytes() == before_bytes
        assert private.stat().st_ino == before_ino
        assert not list(private.parent.glob('baseline-*'))
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()
