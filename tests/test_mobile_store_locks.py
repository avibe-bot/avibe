"""File admission must preserve other Health connections' SQLite locks."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from core.mobile_health_contract import MobileError
from storage.mobile_store_file import store_file_admission


def admit_file(path, *, existing_only=False):
    """Exercise only file admission, not the retired Health constructor."""
    with store_file_admission(path, existing_only=existing_only):
        return path.stat()


def lock_observer(path, reader):
    # A different PID asks SQLite for the conflicting lock. No SQL writes.
    probe = '''
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1], uri=True, timeout=0)
try:
    conn.execute(sys.argv[2])
except sqlite3.OperationalError as exc:
    if str(exc) != 'database is locked':
        raise
    print('busy')
else:
    print('free')
finally:
    conn.close()
'''
    return subprocess.run([sys.executable, '-IB', '-c', probe, path.as_uri() + '?mode=rw',
                           'BEGIN EXCLUSIVE' if reader else 'BEGIN IMMEDIATE'],
                          check=True, capture_output=True, text=True, timeout=10).stdout.strip()


@pytest.mark.skipif(os.name != 'posix', reason='Unix process-owned record locks')
@pytest.mark.parametrize('reader', [True, False], ids=['reader', 'writer'])
def test_file_admission_preserves_open_transaction_exclusion(tmp_path, reader):
    path = tmp_path / 'private' / 'mobile.sqlite3'
    admit_file(path)
    with closing(sqlite3.connect(path)) as db:
        db.execute('CREATE TABLE fixture(value)')
    if not reader:
        path.chmod(0o640)
    def observer():
        return lock_observer(path, reader)
    with closing(sqlite3.connect(path)) as held:
        held.execute('BEGIN' if reader else 'BEGIN IMMEDIATE')
        held.execute('SELECT count(*) FROM fixture').fetchone()
        assert observer() == 'busy'
        # Probe inside admission, before another SQLite connection could mask a lost lock.
        with store_file_admission(path, existing_only=True):
            assert observer() == 'busy'
        assert observer() == 'busy'
    assert observer() == 'free'


@pytest.mark.skipif(os.name != 'posix', reason='Unix process-owned record locks')
@pytest.mark.parametrize('reader', [True, False], ids=['reader', 'writer'])
def test_paired_handle_selection_preserves_live_sqlite_lock(moved_device_source, reader):
    from storage.device_cutover import open_paired_source
    source = moved_device_source
    store = source.mobile_store()
    # BEGIN EXCLUSIVE conflicts with a reader in rollback-journal mode.
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute('PRAGMA journal_mode=DELETE').fetchone() == ('delete',)
    with store.transaction(read_only=reader) as held:
        assert held.execute('SELECT 1 FROM devices LIMIT 1').fetchone()
        assert lock_observer(store.path, reader) == 'busy'
        with closing(sqlite3.connect(source.main.as_uri() + '?mode=ro', uri=True)) as reg:
            reg.execute('BEGIN')
            selected = open_paired_source(reg).existing_store()
            assert selected.cut == store.cut and selected.path == store.path
        assert lock_observer(store.path, reader) == 'busy'
    assert lock_observer(store.path, reader) == 'free'


@pytest.mark.skipif(os.name != 'posix', reason='Unix process-owned record locks')
def test_first_construction_publishes_only_after_raw_close(tmp_path, monkeypatch):
    path = tmp_path / 'private' / 'mobile.sqlite3'
    start = threading.Barrier(3)
    # A polling hint reader need not take the constructor lock. Inspect the
    # exact pre-close boundary as well: scheduling luck must not hide a window.
    close = os.close

    def checked_close(fd):
        try:
            try:
                public = path.lstat()
            except FileNotFoundError:
                return
            assert not os.path.samestat(public, os.fstat(fd)), 'raw descriptor still open after publication'
        finally:
            close(fd)

    monkeypatch.setattr(os, 'close', checked_close)

    def construct():
        start.wait(timeout=10)
        return admit_file(path)

    with ThreadPoolExecutor(max_workers=2) as workers:
        constructors = [workers.submit(construct) for _ in range(2)]
        start.wait(timeout=10)
        deadline = time.monotonic() + 10
        while not path.exists():
            assert time.monotonic() < deadline
            time.sleep(0.001)
        public = path.stat()
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as hint:
            hint.execute('PRAGMA user_version').fetchone()
        assert all(os.path.samestat(public, call.result(timeout=10)) for call in constructors)


def test_lazy_moved_store_closes_and_syncs_before_publication(tmp_path, monkeypatch):
    from config.v2_config import V2Config
    from storage import device_cutover as cutover
    from tests.fixtures.device_fresh_paired import started_pair

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'instance'))
    with started_pair(monkeypatch, V2Config.default(), test_root=tmp_path) as source:
        assert source.existing_store() is None
        public = source.main.parent / 'mobile' / 'device-v1.sqlite3'
        marker = public.with_name('mobile.sqlite3') / source.cut
        connect, sync, rename = cutover._connect, cutover._fsync_file, Path.rename
        writers, synced, published = [], [], []

        def observe_connect(path, mode):
            db = connect(path, mode)
            if path.name == public.name and path != public and mode == 'rw':
                writers.append(db)
            return db

        def observe_sync(path):
            if path.name == public.name and path != public:
                writer, = writers
                with pytest.raises(sqlite3.ProgrammingError, match='closed'):
                    writer.execute('SELECT 1')
                assert not public.exists()
                sync(path)
                synced.append(path)
            else:
                sync(path)

        def observe_rename(path, target):
            if target != public:
                return rename(path, target)
            assert synced == [path] and source.existing_store() is None
            # While the publisher holds the constructor lock, a second thread
            # must fail, not open the stage or wait until publication finishes.
            with ThreadPoolExecutor(max_workers=1) as worker:
                competing = worker.submit(source.mobile_store, create=True)
                with pytest.raises(cutover.CutoverNotReady):
                    competing.result(timeout=5)
            inode = path.stat()
            result = rename(path, target)
            assert os.path.samestat(inode, public.stat()) and marker.read_bytes() == b''
            with closing(connect(public, 'ro')) as hint:
                assert hint.execute(f'SELECT cut FROM {cutover.PRIVATE_SEAL}').fetchall() == [(source.cut,)]
            with pytest.raises(cutover.CutoverNotReady):
                source.existing_store()  # Visible, but not witnessed or admitted yet.
            published.append(inode)
            return result

        monkeypatch.setattr(cutover, '_connect', observe_connect)
        monkeypatch.setattr(cutover, '_fsync_file', observe_sync)
        monkeypatch.setattr(Path, 'rename', observe_rename)
        created = source.mobile_store(create=True)
        inode, = published
        assert marker.read_bytes() == b'lazy'
        for store in (created, source.existing_store(), source.mobile_store(create=True)):
            assert store.path == public and os.path.samestat(inode, store.path.stat())


def test_windows_keeps_released_read_write_open_for_admission(tmp_path, monkeypatch):
    # Exercise the Windows branch on every host, without pretending Unix has
    # NTFS ACLs. Denial at the data open must still be a constructor 503.
    from storage import mobile_store_file

    path = tmp_path / 'private' / 'mobile.sqlite3'
    windows = SimpleNamespace(**vars(os))
    windows.name = 'nt'
    calls = []

    def data_open(target, flags, mode):
        assert target == path
        calls.append((flags, mode))
        if len(calls) == 2:
            raise PermissionError('data access denied')
        return os.open(target, flags, mode)

    windows.open = data_open
    monkeypatch.setattr(mobile_store_file, 'os', windows)
    admit_file(path)
    with pytest.raises(MobileError, match='private_storage_unavailable') as caught:
        admit_file(path, existing_only=True)
    flags = os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
    assert calls == [(os.O_CREAT | flags, 0o600), (flags, 0o600)] and caught.value.status == 503


@pytest.mark.skipif(os.name != 'posix', reason='POSIX permission bits')
def test_existing_store_refusals_and_private_mode_repair(tmp_path):
    path = tmp_path / 'private' / 'mobile.sqlite3'
    with pytest.raises(MobileError, match='private_storage_unavailable'):
        admit_file(path, existing_only=True)
    assert not path.parent.exists()
    admit_file(path)
    path.chmod(0o640)
    alias = path.with_suffix('.alias')
    os.link(path, alias)
    with pytest.raises(MobileError, match='private_storage_unavailable'):
        admit_file(path)
    assert stat.S_IMODE(alias.stat().st_mode) == 0o640
    alias.unlink()
    before = path.stat()
    admit_file(path, existing_only=True)
    after = path.stat()
    assert os.path.samestat(before, after) and stat.S_IMODE(after.st_mode) == 0o600
    lock = path.with_suffix('.migration.lock')
    lock.unlink()
    lock.symlink_to(path)
    with pytest.raises(MobileError, match='private_storage_unavailable'):
        admit_file(path)
    lock.unlink()
    path.unlink()
    path.mkdir()
    with pytest.raises(MobileError, match='private_storage_unavailable'):
        admit_file(path)


@pytest.mark.parametrize('restriction', ['locked', 'read_only', 'write_only', 'no_access'])
def test_moved_store_refuses_restricted_write_without_repair(moved_device_source, restriction):
    from storage.device_cutover import CutoverNotReady
    source = moved_device_source
    path = source.private
    original = path.stat()
    try:
        if restriction == 'locked':
            if sys.platform != 'darwin':
                pytest.skip('macOS Finder lock')
            os.chflags(path, original.st_flags | stat.UF_IMMUTABLE)
        else:
            if os.name != 'posix':
                pytest.skip('POSIX permission bits')
            path.chmod({'read_only': 0o400, 'write_only': 0o200, 'no_access': 0}[restriction])
            if os.access(path, os.R_OK | os.W_OK):
                pytest.skip('process can bypass mode bits')
        before = path.stat()
        # A Finder lock need not stop a reader. Check the actual write and
        # rollback; opening a handle alone is not a write-permission check.
        if restriction == 'locked':
            with pytest.raises(sqlite3.OperationalError):
                with source.mobile_store().transaction() as db:
                    db.execute('CREATE TABLE must_not_commit(value)')
        else:
            with pytest.raises(CutoverNotReady):
                source.mobile_store()
        assert path.stat().st_mode == before.st_mode
    finally:
        if restriction == 'locked' and sys.platform == 'darwin':
            os.chflags(path, original.st_flags)
        path.chmod(stat.S_IMODE(original.st_mode))
    with source.mobile_store().transaction(read_only=True) as db:
        assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='must_not_commit'").fetchone()
