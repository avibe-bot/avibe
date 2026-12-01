"""Physical SQLite registry selection, shared with raw openers that never load the ORM."""
from __future__ import annotations

import os
from pathlib import Path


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
    try:
        info = path.stat()
    except FileNotFoundError:
        info = None
        if require_link_target and any(part.is_symlink() and not part.exists() for part in (path, *path.parents)):
            raise RegistryPathError('registry_link_target_missing', path, 'Registry link target is missing') from None
    resolved = path.resolve()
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
                self.check()
                if self.identity is None:
                    fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    try:
                        info = os.fstat(fd)
                        self.identity = info.st_dev, info.st_ino
                    finally:
                        os.close(fd)
        self.check()
        return connect(self.path.as_uri() + '?mode=rw', **{**kwargs, 'uri': True})
