"""Physical bindings held by the short-lived device move after earlier generations have drained."""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
import os
import sqlite3
import stat
import threading
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy import Connection

from config import paths
from storage.registry_binding import RegistryBinding
from storage.lock import MigrationFileLock, _acquire_file_lock, _release_file_lock, migration_lock_path_for
from vibe import runtime


class CutoverNotReady(RuntimeError):
    """No serving, projection or downgrade without complete evidence."""


class StoredDeviceDefect(CutoverNotReady):
    """A positive diagnosis about persisted device data, not a failed attempt to read it."""


class CutoverBusy(CutoverNotReady):
    """Verification was not completed because another writer holds storage."""


def sqlite_contention(exc):
    """BUSY or LOCKED prevented this check; neither is a format diagnosis."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, 'sqlite_errorcode', None)
    if code is not None:
        return code & 0xff in (5, 6)
    return str(exc).split(':', 1)[0] in ('database is locked', 'database table is locked', 'database schema is locked')


def sqlite_corruption(exc):
    """SQLite's primary result is authoritative; Python 3.10 exposes only its message."""
    if not isinstance(exc, sqlite3.Error):
        return False
    code = getattr(exc, 'sqlite_errorcode', None)
    if code is not None:
        return code & 0xff in (11, 26)  # SQLITE_CORRUPT, SQLITE_NOTADB
    return str(exc) in ('database disk image is malformed', 'file is not a database')


def transient_storage_error(exc):
    """Only known damage is a format verdict; failed I/O can succeed on retry."""
    if isinstance(exc, OSError):
        return not isinstance(exc, (FileNotFoundError, NotADirectoryError, IsADirectoryError))
    if isinstance(exc, sqlite3.Error):
        if sqlite_corruption(exc):
            return False
        code = getattr(exc, 'sqlite_errorcode', None)
        if (code is None or code & 0xff == 1) and str(exc).startswith(('no such table:', 'no such column:')):
            return False
        return True
    return False


def _reject():
    # Admission describes this attempt, not the contents of a person's store.
    raise CutoverBusy('Device storage requires a live, exclusive restart handoff.')


def _inode(path, *, directory=False):
    info = path.stat() if directory else path.lstat()
    if not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
        _reject()
    return info.st_dev, info.st_ino


def _location():
    main = paths.get_sqlite_state_path()
    resolved = main.resolve(strict=True)
    if not main.parent.samefile(resolved.parent):
        _reject()
    return (_inode(paths.get_vibe_remote_dir(), directory=True), _inode(paths.get_runtime_dir(), directory=True),
            _inode(runtime.get_service_lock_path()), _inode(resolved))


class CutoverUILease:
    """Fresh OS acquisition of the released gate, never a borrowed ordinary RLock.

    A candidate takes this before discovery. No published MigrationFileLock
    object (including an inherited or adopted one) refers to this descriptor.
    Each acquisition has a fresh token bound to its actual open handle.
    """
    def __init__(self):
        self._held = None

    def acquire(self):
        if self._held is not None:
            raise RuntimeError('cutover UI lease already held')
        path = paths.get_runtime_dir() / 'ui-start.lock'

        def matches(file):
            info = path.lstat()
            return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and os.path.samestat(info, os.fstat(file.fileno()))

        file = _acquire_file_lock(path, time.monotonic(), handle_validator=matches)
        self._held = ((os.getpid(), threading.current_thread()), file, object())

    def held_acquisition(self, path):
        held = self._held
        if held is not None and held[0] == (os.getpid(), threading.current_thread()) and _inode(path) == _handle_inode(held[1]):
            return held[2]
        return None

    def release(self):
        held = self._held
        if held is None:
            return
        if held[0] != (os.getpid(), threading.current_thread()):
            raise RuntimeError('only the UI borrower may end its scope')
        self._held = None
        _release_file_lock(held[1])

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *_):
        self.release()


def _handle_inode(file):
    info = os.fstat(file.fileno())
    return info.st_dev, info.st_ino


@dataclass(frozen=True, eq=False)
class CutoverAdmissionGuard:
    """Borrowed only. No public factory, serializable proof or caller-supplied checker."""
    _service: tuple[int, str]
    _deadline: float
    _holder: tuple
    _location: tuple
    _registry: RegistryBinding
    _registries: set = field(default_factory=set, repr=False)
    # Only this uninterrupted handoff may veto a path swap before the SQLite open.
    _private_pins: dict = field(default_factory=dict, repr=False)

    def require_live(self) -> None:
        # Do not ask a supplied object to attest to itself. Only the handoff's
        # completed discovery can place this exact binding in the active scope.
        try:
            if (type(self) is not CutoverAdmissionGuard or _completed_handoff.get() is not self
                    or self._holder != (os.getpid(), threading.current_thread())
                    or time.monotonic() >= self._deadline
                    or self._registry.original != paths.get_sqlite_state_path().expanduser().absolute()
                    or self._registry.identity != self._location[-1]
                    or self._location != _location()):
                _reject()
            from vibe.device_cutover_handoff import _parent
            if _parent(self._deadline) != self._service:
                _reject()
        except (OSError, ValueError, AttributeError, TypeError, IndexError):
            _reject()

    def connect_registry(self) -> sqlite3.Connection:
        """SQLAlchemy creator for the migration connection only, never a serving opener.

        Bind the *new driver connection*, not just PRAGMA database_list's
        pathname (a pooled handle could predate replacement at that name).
        The migration owner holds the ordinary registry migration exclusion.
        """
        db = self._open_registry()
        self._registries.add(db)
        return db

    def _open_registry(self, **options) -> sqlite3.Connection:
        # Both guarded main writers borrow this exact selection. Only the
        # Alembic creator registers its driver as eligible for seal_schedule.
        self.require_live()
        with MigrationFileLock(migration_lock_path_for(self._registry.path), timeout_seconds=0):
            self.require_live()
            db = self._registry.open_writer(sqlite3.connect, timeout=0, **options)
            try:
                self.require_live()
                return db
            except BaseException:
                db.close()
                raise

    def require_registry(self, conn: Connection) -> sqlite3.Connection:
        from sqlalchemy import Connection as _SAConnection

        self.require_live()
        if not isinstance(conn, _SAConnection) or conn.closed or conn.invalidated or not conn.in_transaction():
            _reject()
        db = conn.connection.driver_connection
        if db not in self._registries or not db.in_transaction:
            _reject()
        return db


# Serving code never binds a guard. A scope belongs only to the move worker.
_completed_handoff: ContextVar[CutoverAdmissionGuard | None] = ContextVar('completed_cutover_handoff', default=None)
