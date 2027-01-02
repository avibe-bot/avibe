"""Physical SQLite registry selection, shared with raw openers that never load the ORM."""
from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path


@dataclass
class _MissingSelection:
    original: Path
    target: Path
    created: tuple[int, int] | None = None


_missing_selection = ContextVar('_missing_selection', default=None)


@contextmanager
def ordinary_missing_registry(path):
    """Let ordinary preparation initialize only this selected, still-absent target."""
    original = path.expanduser().absolute()
    selection = _MissingSelection(original, original.resolve())
    try:
        selection.target.stat()
    except FileNotFoundError:
        pass
    else:
        raise IncompatibleDatabaseRevisionError('Registry appeared before ordinary preparation')
    token = _missing_selection.set(selection)
    try:
        yield
    finally:
        _missing_selection.reset(token)


class IncompatibleDatabaseRevisionError(RuntimeError):
    """The selected database cannot safely be opened by this reader/writer."""


class RegistryPathError(RuntimeError):
    """Typed diagnostic, never permission to remove or repair a file."""

    def __init__(self, reason: str, path: Path, detail: str):
        super().__init__(detail)
        self.reason = reason
        self.path = path


def inspect_registry_path(path: Path, *, require_link_target: bool) -> Path:
    return _inspect_registry(path, require_link_target=require_link_target)[0]


def _inspect_registry(path: Path, *, require_link_target: bool) -> tuple[Path, os.stat_result | None]:
    path = path.expanduser()
    resolved = path.resolve()
    if resolved.name == 'vibe.sqlite' and os.path.lexists(resolved.with_name('.archive-restore.json')):
        raise RegistryPathError('archive_restore_pending', path, 'Interrupted archive restore; retry the same offline restore')
    ordinary = _missing_selection.get() if require_link_target else None
    selected = (ordinary is not None and resolved == ordinary.target
                and path.absolute() in (ordinary.original, ordinary.target))
    try:
        info = path.stat()
    except FileNotFoundError:
        info = None
        if require_link_target and not selected and any(part.is_symlink() and not part.exists() for part in (path, *path.parents)):
            raise RegistryPathError('registry_link_target_missing', path, 'Registry link target is missing') from None
    if selected and (ordinary.created is None if info is None else ordinary.created == (info.st_dev, info.st_ino)):
        # Only the absence observed at entry or the inode exclusively created
        # from it; never relax the check for a pre-existing zero-byte database.
        return resolved, info
    if require_link_target and (info is None or not info.st_size):
        # An existing empty DB may own a first-transaction rollback journal.
        suffixes = ('-wal', '-shm', '-journal') if info is None else ('-wal', '-shm')
        recovery = sorted({p.name + s for p in (path, resolved) for s in suffixes if os.path.lexists(str(p) + s)})
        if recovery:
            raise RegistryPathError(
                'registry_recovery_files_present', path,
                f"Cannot initialize {path.name}: SQLite recovery files present ({', '.join(recovery)}). "
                'Stop all Avibe processes and preserve the state directory. Recover the matching database and its '
                'files together, or set the directory aside and select a new empty home for an intentional reset.'
            )
    return resolved, info


class RegistryBinding:
    """One selection, including the first observed identity. Never reselect on checkout."""

    def __init__(self, original: Path):
        self.original = original.expanduser().absolute()
        self.path, info = self._inspect()
        self.identity = (info.st_dev, info.st_ino) if info is not None else None
        self._state_lock = threading.Lock()
        self._retired = False

    def _inspect(self):
        try:
            return _inspect_registry(self.original, require_link_target=True)
        except RegistryPathError as exc:
            raise IncompatibleDatabaseRevisionError(str(exc)) from exc

    def check(self):
        path, info = self._inspect()
        identity = (info.st_dev, info.st_ino) if info is not None else None
        if path != self.path or identity != self.identity:
            raise IncompatibleDatabaseRevisionError('Registry path or identity changed since selection')
        return info

    def open_writer(self, connect, *, allow_create=False, **kwargs):
        if self.identity is None:
            if not allow_create:
                raise IncompatibleDatabaseRevisionError('Registry was not present at selection')
            from storage.lock import MigrationFileLock, migration_lock_path_for

            with MigrationFileLock(migration_lock_path_for(self.path), timeout_seconds=None):
                with self._state_lock:
                    if self._retired:
                        raise IncompatibleDatabaseRevisionError('Registry path or identity changed since selection')
                    self.check()
                    if self.identity is None:
                        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                        try:
                            info = os.fstat(fd)
                            self.identity = info.st_dev, info.st_ino
                            ordinary = _missing_selection.get()
                            if ordinary is not None and ordinary.target == self.path and ordinary.created is None:
                                ordinary.created = self.identity
                        finally:
                            os.close(fd)
        self.check()
        return connect(self.path.as_uri() + '?mode=rw', **{**kwargs, 'uri': True})
