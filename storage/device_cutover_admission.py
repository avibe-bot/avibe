"""Storage consumer of a completed, in-process restart handoff. No production issuer.

The handoff owns discovery under ui_start_exclusion, not storage. Only its
owning thread can finish or use the resulting scope. An inert binding by
itself (including one taken before discovery) grants no permission to seal.
"""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
import os
import sqlite3
import stat
import threading

from sqlalchemy import Connection

from config import paths
from storage.lock import MigrationFileLock, migration_lock_path_for
from vibe import runtime


class CutoverNotReady(RuntimeError):
    """No serving, projection or downgrade without complete evidence."""


def _reject():
    raise CutoverNotReady('Device storage requires a live, exclusive restart handoff.')


def _inode(path, *, directory=False):
    info = path.stat() if directory else path.lstat()
    if not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
        _reject()
    return info.st_dev, info.st_ino


def _location():
    return (_inode(paths.get_vibe_remote_dir(), directory=True), _inode(paths.get_runtime_dir(), directory=True),
            _inode(runtime.get_service_lock_path()), _inode(paths.get_sqlite_state_path()))


@dataclass(frozen=True, eq=False)
class CutoverAdmissionGuard:
    """Borrowed only. No public factory, serializable proof or caller-supplied checker."""
    _gate: MigrationFileLock
    _acquisition: object
    _service_borrow: object
    _holder: tuple
    _location: tuple
    _registries: set = field(default_factory=set, repr=False)

    def require_live(self) -> None:
        # Do not ask a supplied object to attest to itself. Only the handoff's
        # completed discovery can place this exact binding in the active scope.
        try:
            if (type(self) is not CutoverAdmissionGuard or _completed_handoff.get() is not self
                    or self._holder[:2] != (os.getpid(), threading.current_thread())
                    or not self._holder[2] or self._holder[2] != runtime.process_start_token(os.getpid())
                    or self._location != _location() or not runtime.service_borrow_is_live(self._service_borrow)
                    or type(self._gate) is not MigrationFileLock or self._acquisition is None
                    or self._gate.held_acquisition(paths.get_runtime_dir() / 'ui-start.lock') is not self._acquisition):
                _reject()
        except (OSError, ValueError, AttributeError, TypeError, IndexError):
            _reject()

    def connect_registry(self) -> sqlite3.Connection:
        """SQLAlchemy creator for the migration connection only, never a serving opener.

        Bind the *new driver connection*, not just PRAGMA database_list's
        pathname (a pooled handle could predate replacement at that name).
        The migration owner holds the ordinary registry migration exclusion.
        """
        self.require_live()
        main = paths.get_sqlite_state_path()
        with MigrationFileLock(migration_lock_path_for(main), timeout_seconds=0):
            self.require_live()
            db = sqlite3.connect(main.as_uri() + '?mode=rw', uri=True, timeout=0)
            try:
                self.require_live()
                self._registries.add(db)
                return db
            except BaseException:
                db.close()
                raise

    def require_registry(self, conn: Connection) -> sqlite3.Connection:
        self.require_live()
        if not isinstance(conn, Connection) or conn.closed or conn.invalidated or not conn.in_transaction():
            _reject()
        db = conn.connection.driver_connection
        if db not in self._registries or not db.in_transaction:
            _reject()
        return db


# Intentionally never set by this release. The future trusted handoff issuer
# binds exactly one guard *after* reconciliation under the same acquisition.
_completed_handoff: ContextVar[CutoverAdmissionGuard | None] = ContextVar('completed_cutover_handoff', default=None)
