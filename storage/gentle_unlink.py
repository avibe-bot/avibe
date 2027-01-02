"""Remove large database/backup files incrementally at background disk priority.

On APFS, unlinking a multi-gigabyte copy-on-write clone in one ``unlink()`` call
updates hundreds of thousands of extent-refcount entries in a single filesystem
transaction, stalling every writer on the volume for seconds. Instead:

1. Rename the file to an obviously discarded ``.deleting.*`` name and sync the
   directory so it can never be mistaken for a live backup even if power fails
   mid-truncation.
2. Lower the calling thread's disk I/O priority (macOS ``IOPOL_THROTTLE``).
3. Truncate the file in bounded chunks with a short pause between steps so APFS
   commits small transactions and concurrent database writes stay responsive.
4. Unlink the zero-byte stub.
"""

from __future__ import annotations

import ctypes
import errno
import logging
import os
import stat
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

DELETING_PREFIX = ".deleting."
#: Files below this size unlink directly with zero overhead.
GENTLE_UNLINK_THRESHOLD_BYTES = 128 * 1024 * 1024
#: Truncate large files in 64 MiB increments so each APFS transaction stays small.
GENTLE_UNLINK_CHUNK_BYTES = 64 * 1024 * 1024
#: Brief breathing room between chunks for live database writers.
GENTLE_UNLINK_PAUSE_SECONDS = 0.025

# macOS <sys/resource.h> thread disk I/O throttling constants
_IOPOL_TYPE_DISK = 0
_IOPOL_SCOPE_THREAD = 1
_IOPOL_THROTTLE = 3
_DARWIN_LIBC = None


def _get_darwin_libc():
    global _DARWIN_LIBC
    if _DARWIN_LIBC is None and sys.platform == "darwin":
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        libc.getiopolicy_np.argtypes = [ctypes.c_int, ctypes.c_int]
        libc.getiopolicy_np.restype = ctypes.c_int
        libc.setiopolicy_np.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int]
        libc.setiopolicy_np.restype = ctypes.c_int
        _DARWIN_LIBC = libc
    return _DARWIN_LIBC


@contextmanager
def _background_disk_priority() -> Iterator[None]:
    """Best-effort thread-scoped background disk I/O priority (macOS IOPOL_THROTTLE)."""
    libc = _get_darwin_libc()
    prev = -1
    if libc is not None:
        try:
            prev = libc.getiopolicy_np(_IOPOL_TYPE_DISK, _IOPOL_SCOPE_THREAD)
            if prev >= 0:
                libc.setiopolicy_np(_IOPOL_TYPE_DISK, _IOPOL_SCOPE_THREAD, _IOPOL_THROTTLE)
        except Exception:
            prev = -1
    try:
        yield
    finally:
        if libc is not None and prev >= 0:
            try:
                libc.setiopolicy_np(_IOPOL_TYPE_DISK, _IOPOL_SCOPE_THREAD, prev)
            except Exception:
                pass


def _fsync_dir_best_effort(directory: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(directory, flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def retire_for_deletion(path: Path, *, threshold_bytes: int | None = None) -> Path | None:
    """Unlink small/non-exclusive files immediately; rename large regular files to ``.deleting.*``.

    Safe to call under a short directory lock or during service stop: small files
    disappear at once, while multi-hundred-MiB backups vanish from listings in
    one rename and wait for :func:`sweep_deleting_files` outside the lock.
    """
    limit = GENTLE_UNLINK_THRESHOLD_BYTES if threshold_bytes is None else threshold_bytes
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    if info.st_nlink != 1 or info.st_size < limit:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return None
    if path.name.startswith(DELETING_PREFIX):
        return path
    discard = path.with_name(f"{DELETING_PREFIX}{path.name}.{os.getpid()}.{os.urandom(4).hex()}")
    try:
        os.replace(path, discard)
    except FileNotFoundError:
        return None
    return discard


def _truncate_fd_in_chunks(fd: int, *, chunk_bytes: int, pause_seconds: float) -> None:
    info = os.fstat(fd)
    # Never truncate a multiply-linked inode: doing so would destroy another hard link's data.
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return
    remaining = info.st_size
    if remaining <= 0:
        return
    with _background_disk_priority():
        while remaining > 0:
            remaining = max(0, remaining - chunk_bytes)
            os.ftruncate(fd, remaining)
            if remaining > 0 and pause_seconds > 0:
                time.sleep(pause_seconds)


def gentle_unlink(
    path: Path,
    *,
    threshold_bytes: int | None = None,
    chunk_bytes: int | None = None,
    pause_seconds: float | None = None,
    rename_first: bool = True,
    nonblocking: bool = False,
) -> bool:
    """Remove ``path`` gently if it is a large regular file. Returns True if removed."""
    limit = GENTLE_UNLINK_THRESHOLD_BYTES if threshold_bytes is None else threshold_bytes
    chunk = GENTLE_UNLINK_CHUNK_BYTES if chunk_bytes is None else chunk_bytes
    pause = GENTLE_UNLINK_PAUSE_SECONDS if pause_seconds is None else pause_seconds
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False

    if stat.S_ISLNK(info.st_mode):
        try:
            path.unlink()
        except FileNotFoundError:
            return False
        return True

    if not stat.S_ISREG(info.st_mode):
        return False

    if info.st_nlink != 1 or info.st_size < limit or chunk <= 0:
        try:
            path.unlink()
        except FileNotFoundError:
            return False
        return True

    target = path
    if rename_first and not path.name.startswith(DELETING_PREFIX):
        discard = path.with_name(f"{DELETING_PREFIX}{path.name}.{os.getpid()}.{time.time_ns()}")
        try:
            os.replace(path, discard)
        except FileNotFoundError:
            return False
        _fsync_dir_best_effort(path.parent)
        target = discard

    flags = os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags)
    except FileNotFoundError:
        return False
    except OSError as exc:
        if exc.errno in {errno.EACCES, errno.EPERM, errno.EROFS}:
            try:
                os.chmod(target, info.st_mode | stat.S_IWUSR)
                fd = os.open(target, flags)
            except OSError:
                try:
                    target.unlink()
                except FileNotFoundError:
                    return False
                return True
        else:
            raise

    try:
        if nonblocking and fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
        _truncate_fd_in_chunks(fd, chunk_bytes=chunk, pause_seconds=pause)
        try:
            target.unlink()
        except FileNotFoundError:
            return False
    finally:
        os.close(fd)
    return True


def gentle_unlink_at(
    dir_fd: int,
    name: str,
    *,
    threshold_bytes: int | None = None,
    chunk_bytes: int | None = None,
    pause_seconds: float | None = None,
) -> bool:
    """TOCTOU-safe ``dir_fd`` variant for already-retired backup directories."""
    limit = GENTLE_UNLINK_THRESHOLD_BYTES if threshold_bytes is None else threshold_bytes
    chunk = GENTLE_UNLINK_CHUNK_BYTES if chunk_bytes is None else chunk_bytes
    pause = GENTLE_UNLINK_PAUSE_SECONDS if pause_seconds is None else pause_seconds
    try:
        info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False

    if not stat.S_ISREG(info.st_mode):
        return False

    if info.st_nlink == 1 and info.st_size >= limit and chunk > 0:
        flags = os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(name, flags, dir_fd=dir_fd)
        except FileNotFoundError:
            return False
        except OSError:
            fd = None
        if fd is not None:
            try:
                _truncate_fd_in_chunks(fd, chunk_bytes=chunk, pause_seconds=pause)
            finally:
                os.close(fd)

    try:
        os.unlink(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return False
    return True


def sweep_deleting_files(
    directory: Path,
    *,
    threshold_bytes: int | None = None,
    chunk_bytes: int | None = None,
    pause_seconds: float | None = None,
) -> int:
    """Finish deleting any ``.deleting.*`` files left behind by an interrupted removal."""
    if not directory.is_dir():
        return 0
    removed = 0
    try:
        entries = list(directory.iterdir())
    except OSError:
        return 0
    for entry in entries:
        if not entry.name.startswith(DELETING_PREFIX):
            continue
        try:
            info = os.lstat(entry)
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        try:
            if gentle_unlink(
                entry,
                threshold_bytes=threshold_bytes,
                chunk_bytes=chunk_bytes,
                pause_seconds=pause_seconds,
                rename_first=False,
                nonblocking=True,
            ):
                removed += 1
        except OSError:
            logger.warning("Could not finish removing discarded file %s", entry, exc_info=True)
    return removed
