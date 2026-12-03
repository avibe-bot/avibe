"""Admit the Health database without disturbing SQLite's locks."""
from __future__ import annotations

from contextlib import contextmanager, suppress
import errno
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile

from core.mobile_health_contract import MobileError
from storage.lock import MigrationFileLock


@contextmanager
def store_file_admission(path: Path, *, existing_only: bool):
    if os.name == 'nt':
        # SQLite's Windows VFS uses LockFileEx on its own handle. Closing a
        # separate handle cannot cancel those locks. Keep released admission:
        # the actual O_RDWR open checks data access against the Windows ACL.
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path.parent.is_symlink() or not path.parent.is_dir():
            raise MobileError("private_storage_unavailable", 503)
        path.parent.chmod(0o700)
        with MigrationFileLock(path.with_suffix(".migration.lock")):
            try:
                if path.is_symlink():
                    raise MobileError("private_storage_unavailable", 503)
                fd = os.open(path, (0 if existing_only else os.O_CREAT) | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
                try:
                    if not stat.S_ISREG(os.fstat(fd).st_mode) or os.fstat(fd).st_nlink != 1:
                        raise MobileError("private_storage_unavailable", 503)
                    if hasattr(os, "fchmod"):
                        os.fchmod(fd, 0o600)
                    else:
                        # Windows Python before 3.13 lacks descriptor chmod.
                        path.chmod(0o600)
                finally:
                    os.close(fd)
            except OSError:
                raise MobileError("private_storage_unavailable", 503) from None
            yield
        return

    lock_path = path.with_suffix('.migration.lock')
    parent = _prepare_lock_directory(lock_path, existing_only=existing_only)
    with MigrationFileLock(lock_path):
        _prepare_database(path, parent, existing_only=existing_only)
        yield


def _validate(info: os.stat_result, mode: int) -> None:
    if mode == 0o700:
        valid = stat.S_ISDIR(info.st_mode) and (not hasattr(os, 'geteuid') or info.st_uid == os.geteuid())
    else:
        valid = stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not valid:
        raise MobileError('private_storage_unavailable', 503)


def _require_existing_access(path: Path, info: os.stat_result) -> None:
    # The released O_RDWR open preceded any chmod. Preserve its early refusal
    # for locked/read-only or otherwise inaccessible stores, even at mode 0600.
    _validate(info, 0o600)
    effective = os.access in os.supports_effective_ids
    if hasattr(os, 'geteuid') and (
        info.st_uid != os.geteuid() or
        (not effective and (os.getuid() != os.geteuid() or os.getgid() != os.getegid()))
    ):
        raise MobileError('private_storage_unavailable', 503)
    if not os.access(path, os.R_OK | os.W_OK, effective_ids=effective,
                     follow_symlinks=os.access not in os.supports_follow_symlinks):
        raise MobileError('private_storage_unavailable', 503)


def _ensure_mode(path: Path, info: os.stat_result, mode: int) -> None:
    _validate(info, mode)
    if stat.S_IMODE(info.st_mode) == mode:
        return
    if sys.platform.startswith('linux'):
        # Older libc/Python combinations lack no-follow chmod, or implement it
        # by opening the file. Isolate the rare repair from SQLite's POSIX locks.
        subprocess.run([sys.executable, '-IS', '-c', '''
import os, stat, sys
path, dev, ino, mode = sys.argv[1:]
mode = int(mode)
fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
info = os.fstat(fd)
if ((info.st_dev, info.st_ino) != (int(dev), int(ino)) or
    not (stat.S_ISDIR(info.st_mode) if mode == 0o700 else stat.S_ISREG(info.st_mode) and info.st_nlink == 1)):
    sys.exit(1)
# Only the kernel reference to this checked inode, never the supplied name.
# O_PATH also works under a restrictive umask on first creation.
os.chmod(f'/proc/self/fd/{fd}', mode)
''', path, str(info.st_dev), str(info.st_ino), str(mode)], check=True, stderr=subprocess.DEVNULL)
    else:
        os.chmod(path, mode, follow_symlinks=False)
    after = path.lstat()
    _validate(after, mode)
    if not os.path.samestat(info, after) or stat.S_IMODE(after.st_mode) != mode:
        raise MobileError('private_storage_unavailable', 503)


def _prepare_lock_directory(lock_path: Path, *, existing_only: bool) -> os.stat_result:
    path = lock_path.parent
    try:
        if not existing_only:
            path.mkdir(parents=True, mode=0o700, exist_ok=True)
        info = path.lstat()
        _ensure_mode(path, info, 0o700)
        # The lock's ordinary file handle must not alias a database either.
        try:
            lock = lock_path.lstat()
        except FileNotFoundError:
            pass
        else:
            _validate(lock, 0o600)
        return info
    except (OSError, NotImplementedError, subprocess.SubprocessError):
        raise MobileError('private_storage_unavailable', 503) from None


class UnsupportedPublication(OSError):
    """The required no-replace operation is unavailable, not a space deficit."""


def rename_exclusive(staged: Path, path: Path) -> None:
    """Publish without replacement or a two-link interval, even on process death."""
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    src, dst = os.fsencode(staged.absolute()), os.fsencode(path.absolute())
    if sys.platform == 'darwin':
        result = libc.renamex_np(src, dst, 0x4)  # RENAME_EXCL
    elif sys.platform.startswith('linux') and hasattr(libc, 'renameat2'):
        result = libc.renameat2(-1, src, -1, dst, 1)  # absolute names; RENAME_NOREPLACE
    else:
        raise UnsupportedPublication('Exclusive publication unavailable')
    if result != 0:
        err = ctypes.get_errno()
        if err in (errno.EOPNOTSUPP, errno.ENOTSUP, errno.ENOSYS, errno.EINVAL):
            raise UnsupportedPublication(err, os.strerror(err))
        raise OSError(err, os.strerror(err))


# Windows rename is no-replace. The released Windows store constructor uses
# its own O_CREAT path; POSIX file publication keeps the same primitive.
if sys.platform == 'win32':
    rename_exclusive = os.rename


def _clean_stale_publication_probe(old: Path) -> None:
    # Called under the constructor lock. Never follow links (including Windows
    # junctions), unlink files, or recurse into an unknown directory shape.
    def plain_dir(p):
        st = p.lstat()
        return (stat.S_ISDIR(st.st_mode) and not getattr(st,'st_file_attributes',0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                and (not hasattr(os,'geteuid') or st.st_uid==os.geteuid()))
    suffix = old.name.removeprefix('.publication-check-')
    if len(suffix)!=8 or any(c not in 'abcdefghijklmnopqrstuvwxyz0123456789_' for c in suffix) or not plain_dir(old):
        return
    entries=list(old.iterdir())
    if all(p.name in ('src','dst') and plain_dir(p) and not any(p.iterdir()) for p in entries):
        for p in entries:
            p.rmdir()
        old.rmdir()


def require_directory_publication(parent: Path) -> None:
    """Exercise the actual filesystem before the issuer commits either seal."""
    # Leftovers are housekeeping, not evidence of present publication support.
    # Keep even enumeration failures separate from the mandatory fresh probe.
    with suppress(OSError):
        for old in parent.glob('.publication-check-*'):
            with suppress(OSError):
                _clean_stale_publication_probe(old)
    with tempfile.TemporaryDirectory(dir=parent, prefix='.publication-check-') as tmp:
        src, dst = Path(tmp) / 'src', Path(tmp) / 'dst'
        src.mkdir()
        rename_exclusive(src, dst)
        existing = dst.stat()
        src.mkdir()
        try:
            rename_exclusive(src, dst)
        except OSError as exc:
            if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY) or not os.path.samestat(existing, dst.stat()):
                raise
        else:
            raise UnsupportedPublication('Directory publication does not preserve existing destinations')


def _create(path: Path) -> None:
    # A scheduling hint can open the final name without the constructor lock.
    # On Linux, creating a regular node is exclusive and returns no fd at all.
    if sys.platform.startswith('linux'):
        try:
            os.mknod(path, stat.S_IFREG | 0o600)
            return
        except OSError as error:
            if error.errno not in (errno.EPERM, errno.ENOSYS, errno.ENOTSUP):
                raise
            # Some container profiles disallow even regular-file mknod.
    fd, staged = tempfile.mkstemp(dir=path.parent)
    try:
        os.close(fd)
        rename_exclusive(Path(staged), path)
    finally:
        Path(staged).unlink(missing_ok=True)


def _prepare_database(path: Path, parent: os.stat_result, *, existing_only: bool) -> None:
    """Called under the constructor lock, before entering SQLite."""
    try:
        current = path.parent.lstat()
        _validate(current, 0o700)
        if not os.path.samestat(parent, current) or stat.S_IMODE(current.st_mode) != 0o700:
            raise MobileError('private_storage_unavailable', 503)
        try:
            info = path.lstat()
        except FileNotFoundError:
            if existing_only:
                raise
            _create(path)
            info = path.lstat()
        else:
            _require_existing_access(path, info)
        _ensure_mode(path, info, 0o600)
    except (OSError, NotImplementedError, subprocess.SubprocessError):
        raise MobileError('private_storage_unavailable', 503) from None
