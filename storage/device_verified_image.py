"""Open a published historical SQLite image, never a live registry or private store."""
from __future__ import annotations

from collections import OrderedDict
from contextlib import ExitStack, closing, contextmanager
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import stat
from threading import Lock
from typing import Iterator, Literal

from core.private_fs import is_private
from storage.device_cutover_admission import (
    CutoverBusy, CutoverNotReady, StoredDeviceDefect, sqlite_corruption, transient_storage_error,
)

_LIMIT = 32
_verified: OrderedDict[tuple, None] = OrderedDict()
_lock = Lock()


def _refuse():
    raise CutoverNotReady('Historical device evidence could not be verified.')


def _fingerprint(info):
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        _refuse()
    # A Windows path stat and a descriptor stat need not use the same clock for ctime.
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, (0 if os.name == 'nt' else info.st_ctime_ns)


def _sha256(stream):
    digest = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b''):
        digest.update(block)
    return digest.hexdigest()


@contextmanager
def open_verified_image(*, role: Literal['main', 'private'], expected_sha256: str,
                        path: Path) -> Iterator[sqlite3.Connection]:
    """Borrow a fresh read transaction. Enter before taking any live registry writer.

    Only successful byte verification is cached, not connections. This is not
    continuous bit-rot detection or a defense against a hostile filesystem.
    """
    if role not in ('main', 'private') or not isinstance(expected_sha256, str) or not re.fullmatch('[0-9a-f]{64}', expected_sha256):
        _refuse()
    path = path.absolute()
    with ExitStack() as resources:
        try:
            info = path.lstat()
            identity = _fingerprint(info)
            if not is_private(path, info.st_mode):
                _refuse()
            flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0)
            image = resources.enter_context(os.fdopen(os.open(path, flags), 'rb'))

            if os.name == 'nt':
                from core.agent_core.tools.windows_files import change_time_ns
                changed = change_time_ns(image.fileno())
            else:
                changed = None

            def check():
                if (changed is not None and change_time_ns(image.fileno()) != changed
                        or _fingerprint(os.fstat(image.fileno())) != identity or _fingerprint(path.lstat()) != identity):
                    raise CutoverBusy('Historical device evidence changed during verification.')

            key = role, expected_sha256, identity if changed is None else (*identity, changed)
            with _lock:
                check()
                if key not in _verified:
                    digest = _sha256(image)
                    check()
                    if not info.st_size or digest != expected_sha256:
                        raise StoredDeviceDefect('Historical device image does not match its sealed digest.')
                    _verified[key] = None
                    if len(_verified) > _LIMIT:
                        _verified.popitem(last=False)
                _verified.move_to_end(key)
            db = resources.enter_context(closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True, timeout=0)))
            db.row_factory = sqlite3.Row
            db.execute('BEGIN')
            db.execute('SELECT rootpage FROM sqlite_schema LIMIT 1').fetchone()  # pin a physical read
            check()
        except (OSError, ValueError, sqlite3.Error) as exc:
            if sqlite_corruption(exc):
                raise StoredDeviceDefect('Historical device database is corrupt.') from exc
            if transient_storage_error(exc):
                raise CutoverBusy('Historical device evidence could not be read on this attempt.') from exc
            raise CutoverNotReady('Historical device evidence could not be verified.') from exc
        yield db
