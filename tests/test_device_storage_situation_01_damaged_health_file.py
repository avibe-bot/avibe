"""Situation 01 (S1, S6): damaged, unreadable, unknown-format, or bad-sidecar Health file before cut."""
from contextlib import ExitStack, closing
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import time

import pytest

from config import paths
from config.v2_config import V2Config
from core import device_channel_release
from storage.importer import repair_sqlite_state
from storage.sessions_service import RESERVATION_ABSENT, SQLiteSessionsService
from tests.fixtures.device_test_helpers import measure_device_boundary
from vibe import device_cutover_processes, runtime


VARIANTS = [
    # S1: damaged Health file
    's1-truncated',
    's1-not-a-database',
    's1-corrupt-btree',
    # S1: unreadable or non-private / wrong-type Health file or parent
    's1-unreadable-mode',
    's1-non-private-mode',
    's1-symlink',
    's1-hardlink',
    's1-directory',
    's1-mobile-dir-is-file',
    's1-mobile-dir-is-symlink',
    # S1: zero/missing Health file with registration or sidecar
    's1-zero-registered',
    's1-missing-registered',
    's1-zero-with-sidecar',
    # S1: wrong or orphan sidecars / constructor lock
    's1-orphan-wal',
    's1-orphan-journal',
    's1-orphan-shm',
    's1-sidecar-directory',
    's1-sidecar-symlink',
    's1-sidecar-non-private',
    's1-sidecar-hardlink',
    's1-sidecar-unreadable',
    's1-lock-file-directory',
    # S6: unknown or future private format
    's6-future-user-version',
    's6-unknown-user-version-0',
    's6-sealed-user-version-3',
    's6-wrong-schema-renamed-table',
    's6-wrong-schema-extra-table',
    's6-wrong-schema-missing-index',
]


def _corrupt_devices_btree(private: Path) -> None:
    """Corrupt the data page of ``devices`` while keeping the SQLite header and schema readable."""
    with closing(sqlite3.connect(private)) as db:
        page_size = db.execute('PRAGMA page_size').fetchone()[0]
        rootpage = db.execute("SELECT rootpage FROM sqlite_schema WHERE type='table' AND name='devices'").fetchone()[0]
    assert rootpage >= 2
    raw = bytearray(private.read_bytes())
    offset = (rootpage - 1) * page_size
    assert offset + 64 <= len(raw)
    # Invalid B-tree page type plus corrupted cell pointers triggers quick_check failure.
    raw[offset:offset + 32] = b'\xff' * 32
    private.write_bytes(bytes(raw))
    with closing(sqlite3.connect(private.as_uri() + '?mode=ro', uri=True)) as db:
        try:
            check = db.execute('PRAGMA quick_check(1)').fetchone()
        except sqlite3.DatabaseError:
            check = None
        assert check != ('ok',), 'corrupted devices page unexpectedly passed quick_check'


def _prepare_variant(variant: str, reg: Path, private: Path, tmp_path: Path, stack: ExitStack):
    """Apply the S1/S6 fault on the unmoved home and return a verifier that artifacts stayed untouched."""
    mobile_dir = private.parent

    if variant == 's1-truncated':
        private.write_bytes(private.read_bytes()[:100])
        before = private.read_bytes()
        return lambda: private.read_bytes() == before

    if variant == 's1-not-a-database':
        private.write_bytes(b'corrupted-health-database-bytes')
        before = private.read_bytes()
        return lambda: private.read_bytes() == before

    if variant == 's1-corrupt-btree':
        _corrupt_devices_btree(private)
        before = private.read_bytes()
        return lambda: private.read_bytes() == before

    if variant == 's1-unreadable-mode':
        before = private.read_bytes()
        os.chmod(private, 0o000)
        stack.callback(lambda: os.chmod(private, 0o600) if private.exists() else None)
        def verify_unreadable():
            assert stat.S_IMODE(private.lstat().st_mode) == 0o000
            os.chmod(private, 0o600)
            try:
                assert private.read_bytes() == before
            finally:
                os.chmod(private, 0o000)
            return True
        return verify_unreadable

    if variant == 's1-non-private-mode':
        before = private.read_bytes()
        os.chmod(private, 0o644)
        return lambda: stat.S_IMODE(private.lstat().st_mode) == 0o644 and private.read_bytes() == before

    if variant == 's1-symlink':
        target = tmp_path / 'external-health.sqlite3'
        before = private.read_bytes()
        private.rename(target)
        private.symlink_to(target)
        return lambda: private.is_symlink() and os.readlink(private) == str(target) and target.read_bytes() == before

    if variant == 's1-hardlink':
        before = private.read_bytes()
        alias = mobile_dir / 'mobile-alias.sqlite3'
        os.link(private, alias)
        return lambda: private.lstat().st_nlink == 2 and private.read_bytes() == before

    if variant == 's1-directory':
        private.unlink()
        private.mkdir(mode=0o700)
        return lambda: stat.S_ISDIR(private.lstat().st_mode)

    if variant == 's1-mobile-dir-is-file':
        shutil.rmtree(mobile_dir)
        mobile_dir.write_bytes(b'not-a-mobile-directory')
        os.chmod(mobile_dir, 0o600)
        return lambda: stat.S_ISREG(mobile_dir.lstat().st_mode) and mobile_dir.read_bytes() == b'not-a-mobile-directory'

    if variant == 's1-mobile-dir-is-symlink':
        target_dir = tmp_path / 'elsewhere-mobile'
        mobile_dir.rename(target_dir)
        before = (target_dir / 'mobile.sqlite3').read_bytes()
        mobile_dir.symlink_to(target_dir)
        return lambda: mobile_dir.is_symlink() and (target_dir / 'mobile.sqlite3').read_bytes() == before

    if variant == 's1-zero-registered':
        with closing(sqlite3.connect(reg)) as db, db:
            db.execute("INSERT INTO state_meta(key,value_json,updated_at) VALUES('device_channel_queue_incarnation_v1','\"fixture\"','0')")
        private.write_bytes(b'')
        return lambda: private.is_file() and private.read_bytes() == b''

    if variant == 's1-missing-registered':
        with closing(sqlite3.connect(reg)) as db, db:
            db.execute("INSERT INTO state_meta(key,value_json,updated_at) VALUES('device_channel_queue_incarnation_v1','\"fixture\"','0')")
        private.unlink()
        return lambda: not os.path.lexists(private) and mobile_dir.is_dir()

    if variant == 's1-zero-with-sidecar':
        private.write_bytes(b'')
        wal = private.with_name(private.name + '-wal')
        wal.write_bytes(b'orphan-wal-bytes')
        os.chmod(wal, 0o600)
        return lambda: private.is_file() and private.read_bytes() == b'' and wal.read_bytes() == b'orphan-wal-bytes'

    if variant in ('s1-orphan-wal', 's1-orphan-journal', 's1-orphan-shm'):
        suffix = '-' + variant.rsplit('-', 1)[1]
        private.unlink()
        sidecar = private.with_name(private.name + suffix)
        payload = f'orphan{suffix}-bytes'.encode()
        sidecar.write_bytes(payload)
        os.chmod(sidecar, 0o600)
        return lambda: not os.path.lexists(private) and sidecar.read_bytes() == payload

    if variant == 's1-sidecar-directory':
        before = private.read_bytes()
        journal = private.with_name(private.name + '-journal')
        journal.mkdir(mode=0o700)
        return lambda: stat.S_ISDIR(journal.lstat().st_mode) and private.read_bytes() == before

    if variant == 's1-sidecar-symlink':
        before = private.read_bytes()
        target = tmp_path / 'external-wal'
        target.write_bytes(b'wal-target')
        wal = private.with_name(private.name + '-wal')
        wal.symlink_to(target)
        return lambda: wal.is_symlink() and target.read_bytes() == b'wal-target' and private.read_bytes() == before

    if variant == 's1-sidecar-non-private':
        before = private.read_bytes()
        wal = private.with_name(private.name + '-wal')
        wal.write_bytes(b'non-private-wal')
        os.chmod(wal, 0o644)
        return lambda: stat.S_IMODE(wal.lstat().st_mode) == 0o644 and wal.read_bytes() == b'non-private-wal' and private.read_bytes() == before

    if variant == 's1-sidecar-hardlink':
        before = private.read_bytes()
        wal = private.with_name(private.name + '-wal')
        wal.write_bytes(b'hardlinked-wal')
        os.chmod(wal, 0o600)
        alias = mobile_dir / 'wal-alias'
        os.link(wal, alias)
        return lambda: wal.lstat().st_nlink == 2 and wal.read_bytes() == b'hardlinked-wal' and private.read_bytes() == before

    if variant == 's1-sidecar-unreadable':
        before = private.read_bytes()
        wal = private.with_name(private.name + '-wal')
        wal.write_bytes(b'unreadable-wal')
        os.chmod(wal, 0o000)
        stack.callback(lambda: os.chmod(wal, 0o600) if wal.exists() else None)
        def verify_sidecar_unreadable():
            assert stat.S_IMODE(wal.lstat().st_mode) == 0o000
            os.chmod(wal, 0o600)
            try:
                assert wal.read_bytes() == b'unreadable-wal'
            finally:
                os.chmod(wal, 0o000)
            return private.read_bytes() == before
        return verify_sidecar_unreadable

    if variant == 's1-lock-file-directory':
        before = private.read_bytes()
        lock = private.with_suffix('.migration.lock')
        lock.unlink(missing_ok=True)
        lock.mkdir(mode=0o700)
        return lambda: stat.S_ISDIR(lock.lstat().st_mode) and private.read_bytes() == before

    if variant == 's6-future-user-version':
        with closing(sqlite3.connect(private)) as db, db:
            db.execute('PRAGMA user_version = 9')
        before = private.read_bytes()
        return lambda: private.read_bytes() == before

    if variant == 's6-unknown-user-version-0':
        private.unlink()
        with closing(sqlite3.connect(private)) as db, db:
            db.execute('CREATE TABLE foreign_data(id INTEGER PRIMARY KEY)')
            db.execute('PRAGMA user_version = 0')
        os.chmod(private, 0o600)
        before = private.read_bytes()
        return lambda: private.read_bytes() == before

    if variant == 's6-sealed-user-version-3':
        with closing(sqlite3.connect(private)) as db, db:
            db.execute('PRAGMA user_version = 3')
        before = private.read_bytes()
        return lambda: private.read_bytes() == before

    if variant == 's6-wrong-schema-renamed-table':
        with closing(sqlite3.connect(private)) as db, db:
            db.execute('ALTER TABLE requests RENAME TO other')
        before = private.read_bytes()
        return lambda: private.read_bytes() == before

    if variant == 's6-wrong-schema-extra-table':
        with closing(sqlite3.connect(private)) as db, db:
            db.execute('CREATE TABLE future_metrics(id INTEGER PRIMARY KEY)')
        before = private.read_bytes()
        return lambda: private.read_bytes() == before

    if variant == 's6-wrong-schema-missing-index':
        with closing(sqlite3.connect(private)) as db, db:
            db.execute('DROP INDEX requests_device_queue')
        before = private.read_bytes()
        return lambda: private.read_bytes() == before

    raise ValueError(f'Unknown variant: {variant}')


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('variant', VARIANTS)
def test_damaged_or_unknown_health_file_before_cut_starts_service_unusable(
    tmp_path, monkeypatch, released_device_data, variant,
):
    """Service starts within 10s, answers UNUSABLE, preserves old bytes, and skips move on restart.

    Contract: paragraph b (rows S1, S6) — before the move completes, a damaged, unreadable,
    unknown/future-format, or bad-sidecar Health file never blocks startup; the boundary returns
    'unusable', leaves old bytes untouched, keeps device features off, and records the state so
    subsequent starts skip the move until Clear.
    """
    import main

    instance = tmp_path / 'instance'
    monkeypatch.setenv('AVIBE_HOME', str(instance))
    monkeypatch.delenv('AVIBE_SESSION_ID', raising=False)
    monkeypatch.setattr(device_cutover_processes.psutil, 'pids', lambda: [os.getpid()])

    cfg = V2Config.default()
    cfg.save()
    reg = paths.get_sqlite_state_path()
    private = paths.get_mobile_sqlite_path()
    assert reg.resolve().is_relative_to(tmp_path.resolve())
    assert private.resolve().is_relative_to(tmp_path.resolve())

    # Build a real unmoved released home (pre-cut revision 20261201_0106) with Health data.
    with monkeypatch.context() as prior:
        prior.setattr(device_channel_release, 'SHIPS_V1', False)
        repair_sqlite_state(primary_platform=cfg.platform, include_counts=False)
    released_device_data()
    with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261201_0106',)]

    with ExitStack() as stack:
        verify_untouched = _prepare_variant(variant, reg, private, tmp_path, stack)

        # First real start as service-lock owner.
        try:
            with measure_device_boundary(label=f's01[{variant}]:start1', record=True) as timing:
                with main._shipping_preparation() as prepare:
                    prepare(cfg)
            timing.assert_within_budget(context=f's01[{variant}]:start1')
            assert prepare.device_storage.state == 'unusable'
            assert not getattr(prepare, 'device_staged_generation', None)
            runtime.mark_service_instance_started()
            assert runtime.service_instance_started(os.getpid())
        finally:
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()

        with closing(SQLiteSessionsService(reg)) as sessions:
            assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT
        assert verify_untouched()

        # Second start without Clear must not attempt the move again.
        def fail_if_move_retried(**kwargs):
            pytest.fail(f'second start re-attempted device move for {variant}')

        monkeypatch.setattr(device_cutover_processes, 'discover', fail_if_move_retried)
        try:
            with measure_device_boundary(label=f's01[{variant}]:start2', record=True) as timing_again:
                with main._shipping_preparation() as second:
                    second(cfg)
            timing_again.assert_within_budget(context=f's01[{variant}]:start2')
            assert second.device_storage.state == 'unusable'
            assert not getattr(second, 'device_staged_generation', None)
            runtime.mark_service_instance_started()
            assert runtime.service_instance_started(os.getpid())
        finally:
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()

        with closing(SQLiteSessionsService(reg)) as sessions:
            assert sessions.classify_reserved_agent_session('missing') == RESERVATION_ABSENT
        assert verify_untouched()
