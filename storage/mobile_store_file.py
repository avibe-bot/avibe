"""Admit the Health database without opening its inode outside SQLite."""
from __future__ import annotations

import errno
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile

from core.mobile_health_contract import MobileError


def _private_mode(info: os.stat_result, mode: int) -> bool:
    # On Windows chmod only controls the read-only attribute, not the ACL.
    if os.name == 'nt':
        return bool(info.st_mode & stat.S_IWRITE)
    return stat.S_IMODE(info.st_mode) == mode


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
    if _private_mode(info, mode):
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
    if not os.path.samestat(info, after) or not _private_mode(after, mode):
        raise MobileError('private_storage_unavailable', 503)


def prepare_lock_directory(lock_path: Path, *, existing_only: bool) -> os.stat_result:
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
        if os.name == 'nt':
            os.rename(staged, path)  # Windows rename never replaces.
        else:
            # An exclusive rename (unlike link + unlink) cannot strand a
            # two-link database that the next constructor must refuse.
            import ctypes
            libc = ctypes.CDLL(None, use_errno=True)
            src, dst = os.fsencode(staged), os.fsencode(path.absolute())
            if sys.platform == 'darwin':
                result = libc.renamex_np(src, dst, 0x4)  # RENAME_EXCL
            elif sys.platform.startswith('linux') and hasattr(libc, 'renameat2'):
                result = libc.renameat2(-1, src, -1, dst, 1)  # absolute names; RENAME_NOREPLACE
            else:
                raise OSError('Exclusive publication unavailable')
            if result != 0:
                err = ctypes.get_errno()
                raise OSError(err, os.strerror(err))
    finally:
        Path(staged).unlink(missing_ok=True)


def prepare_database(path: Path, parent: os.stat_result, *, existing_only: bool) -> None:
    """Called under the constructor lock, before entering SQLite."""
    try:
        current = path.parent.lstat()
        _validate(current, 0o700)
        if not os.path.samestat(parent, current) or not _private_mode(current, 0o700):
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
