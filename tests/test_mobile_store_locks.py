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
from storage.mobile_store import MobileStore


@pytest.mark.skipif(os.name != 'posix', reason='Unix process-owned record locks')
@pytest.mark.parametrize('reader', [True, False], ids=['reader', 'writer'])
def test_constructor_preserves_open_transaction_exclusion(tmp_path, monkeypatch, reader):
    path = tmp_path / 'private' / 'mobile.sqlite3'
    store = MobileStore(path)
    if not reader:
        path.chmod(0o640)  # Exercise the repair path as well as the already-private fast path.
    # A different PID asks SQLite for the conflicting lock. No SQL writes.
    def observer():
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
        return subprocess.run([sys.executable, '-I', '-c', probe, path.as_uri() + '?mode=rw',
                               'BEGIN EXCLUSIVE' if reader else 'BEGIN IMMEDIATE'],
                              check=True, capture_output=True, text=True, timeout=10).stdout.strip()

    with ThreadPoolExecutor(max_workers=1) as worker, store.transaction(read_only=reader) as held:
        held.execute('SELECT count(*) FROM devices').fetchone()  # BEGIN alone doesn't lock a read snapshot.
        assert observer() == 'busy'
        # Probe after file admission, before SQLite can reacquire a lock on
        # behalf of the new connection and hide a momentary loss of exclusion.
        transaction = MobileStore.transaction

        def observe_then_open(self):
            assert observer() == 'busy'
            return transaction(self, timeout=0)

        monkeypatch.setattr(MobileStore, 'transaction', observe_then_open)
        try:
            worker.submit(MobileStore, path, existing_only=True).result(timeout=10)
        except sqlite3.OperationalError as exc:
            # Normal migration admission can contend with the held transaction.
            assert str(exc) == 'database is locked'
        assert observer() == 'busy'
    assert observer() == 'free'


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
        return MobileStore(path).path.stat()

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
    MobileStore(path)
    with pytest.raises(MobileError, match='private_storage_unavailable') as caught:
        MobileStore(path, existing_only=True)
    flags = os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
    assert calls == [(os.O_CREAT | flags, 0o600), (flags, 0o600)] and caught.value.status == 503


@pytest.mark.skipif(os.name != 'posix', reason='POSIX permission bits')
def test_existing_store_refusals_and_private_mode_repair(tmp_path):
    path = tmp_path / 'private' / 'mobile.sqlite3'
    with pytest.raises(MobileError, match='private_storage_unavailable'):
        MobileStore(path, existing_only=True)
    assert not path.parent.exists()
    MobileStore(path)
    path.chmod(0o640)
    alias = path.with_suffix('.alias')
    os.link(path, alias)
    with pytest.raises(MobileError, match='private_storage_unavailable'):
        MobileStore(path)
    assert stat.S_IMODE(alias.stat().st_mode) == 0o640
    alias.unlink()
    before = path.stat()
    MobileStore(path, existing_only=True)
    after = path.stat()
    assert os.path.samestat(before, after) and stat.S_IMODE(after.st_mode) == 0o600
    lock = path.with_suffix('.migration.lock')
    lock.unlink()
    lock.symlink_to(path)
    with pytest.raises(MobileError, match='private_storage_unavailable'):
        MobileStore(path)
    lock.unlink()
    path.unlink()
    path.mkdir()
    with pytest.raises(MobileError, match='private_storage_unavailable'):
        MobileStore(path)


@pytest.mark.parametrize('restriction', ['locked', 'read_only', 'write_only', 'no_access', 'foreign_owner'])
def test_existing_store_requires_owner_read_write_access(tmp_path, monkeypatch, restriction):
    path = tmp_path / 'private' / 'mobile.sqlite3'
    MobileStore(path)
    original = path.stat()
    try:
        if restriction == 'locked':
            if sys.platform != 'darwin':
                pytest.skip('macOS Finder lock')
            os.chflags(path, original.st_flags | stat.UF_IMMUTABLE)
        elif restriction == 'foreign_owner':
            if not hasattr(os, 'geteuid'):
                pytest.skip('POSIX file ownership')
            # Unprivileged CI cannot chown. Isolate ownership from access:
            # the actual inode remains 0600 and accessible to this process.
            lstat = Path.lstat

            def metadata(candidate):
                info = lstat(candidate)
                if candidate == path:
                    fields = list(info)
                    fields[stat.ST_UID] += 1
                    return os.stat_result(fields)
                return info

            monkeypatch.setattr(Path, 'lstat', metadata)
        else:
            if os.name != 'posix':
                pytest.skip('POSIX permission bits')
            path.chmod({'read_only': 0o400, 'write_only': 0o200, 'no_access': 0}[restriction])
            if os.access(path, os.R_OK | os.W_OK):
                pytest.skip('process can bypass mode bits')
        before = path.stat()
        with pytest.raises(MobileError, match='private_storage_unavailable') as caught:
            MobileStore(path, existing_only=True)
        assert caught.value.status == 503 and path.stat().st_mode == before.st_mode
    finally:
        if restriction == 'locked' and sys.platform == 'darwin':
            os.chflags(path, original.st_flags)
        path.chmod(stat.S_IMODE(original.st_mode))
