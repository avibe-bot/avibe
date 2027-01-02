"""Descriptor-free admission for file tools alongside this instance's SQLite connections."""
from __future__ import annotations

import errno
import os
import sys
from pathlib import Path
from typing import Literal

from config import paths

Store = Literal['state', 'device']


class DatabaseReadDenied(PermissionError):
    """A selected path is protected or its protected identity cannot be established."""


class LiveDatabaseRead(DatabaseReadDenied):
    def __init__(self, store: Store, path: Path):
        super().__init__(errno.EACCES, os.strerror(errno.EACCES), os.fspath(path))
        self.store = store


def is_link_resolution_loop(error: OSError) -> bool:
    # Windows reports ERROR_CANT_RESOLVE_FILENAME for a link cycle, with errno EINVAL.
    return error.errno == errno.ELOOP or getattr(error, 'winerror', None) == 1921


def _stat(path: Path, dir_fd: int | None = None) -> os.stat_result | None:
    try:
        return os.stat(path, dir_fd=dir_fd)
    except (FileNotFoundError, NotADirectoryError):
        return None


def _case_insensitive(database: Path) -> bool:
    """Only queried for a missing, case-variant name in the protected directory."""
    if sys.platform == 'darwin':
        # Darwin's <sys/unistd.h> _PC_CASE_SENSITIVE is not in Python's pathconf_names.
        sensitive = os.pathconf(database.parent, 11)
        if sensitive != -1:
            return sensitive == 0
    # Use the database name as a case witness in its own directory. No data
    # open, directory scan or temporary probe file. If the witness is missing
    # or ambiguous, conservatively reserve only the case-variant *absent* name.
    alternate = database.with_name(database.name.swapcase())
    if alternate.name != database.name:
        try:
            witness = database.lstat()
        except (FileNotFoundError, NotADirectoryError):
            return True
        try:
            changed = alternate.lstat()
        except (FileNotFoundError, NotADirectoryError):
            return False
        return os.path.samestat(witness, changed)
    return True


def _protected_store(selected: Path, target: os.stat_result | None, dir_fd: int | None) -> Store | None:
    # For a missing file there is no inode to compare. Compare its name in its
    # actual parent directory (including when a symlink names the missing file).
    missing = selected.resolve() if target is None and dir_fd is None else selected
    registry = paths.get_sqlite_state_path()
    databases: tuple[tuple[Store, Path], ...] = (
        ('state', registry), ('state', registry.resolve().with_name('archive.sqlite')),
        ('device', paths.get_mobile_sqlite_path()),
    )
    for store, database in databases:
        # SQLite may open the resolved main file; reserve both families of side names.
        resolved = database.resolve()
        # WindowsPath equality folds case even in a case-sensitive NTFS directory.
        bases = (database,) if str(database) == str(resolved) else (database, resolved)
        for base in bases:
            for suffix in ('', '-journal', '-wal', '-shm'):
                reserved = base.with_name(base.name + suffix)
                if target is not None:
                    other = _stat(reserved)
                    if other is not None and os.path.samestat(target, other):
                        return store
                elif dir_fd is None and (str(selected) == str(reserved) or str(missing) == str(reserved)):
                    return store  # The exact name is reserved even if its parent is missing.
                elif missing.name.casefold() == reserved.name.casefold():
                    parent = _stat(reserved.parent)
                    actual = os.fstat(dir_fd) if dir_fd is not None else _stat(missing.parent)
                    if parent is not None and actual is not None and os.path.samestat(parent, actual):
                        if missing.name == reserved.name or _case_insensitive(base):
                            return store
    return None


def require_non_database_file(path: str | Path, *, dir_fd: int | None = None) -> None:
    """Refuse before open: even closing an unread descriptor can cancel SQLite locks.

    This protects stable identities, while the checked name resolves to the same object
    through the open or mutation. It is not isolation from concurrent namespace changes. Never cache
    side-file identities: SQLite creates and retires them during normal operation.
    With dir_fd, pass the single entry name the caller will operate on.
    """
    selected = Path(path)
    try:
        target = _stat(selected, dir_fd)
    except OSError as exc:
        if is_link_resolution_loop(exc):
            raise  # Link-only metadata retains its cyclic-symlink semantics.
        raise DatabaseReadDenied(errno.EACCES, os.strerror(errno.EACCES), os.fspath(path)) from exc
    try:
        store = _protected_store(selected, target, dir_fd)
    except (OSError, RuntimeError) as exc:
        # A failed lookup isn't evidence that the protected inode doesn't exist.
        raise DatabaseReadDenied(errno.EACCES, os.strerror(errno.EACCES), os.fspath(path)) from exc
    if store is not None:
        raise LiveDatabaseRead(store, selected)


def read_non_database_bytes(path: str | Path) -> bytes:
    selected = Path(path)
    require_non_database_file(selected)
    return selected.read_bytes()
