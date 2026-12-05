"""Detach this home's private directory entry, not the target of a link.

The registry records the directory identity and a fresh random name *before*
rename. A retry can recognize either side of that rename; it may never erase a
sibling merely because its name has a familiar prefix. Nothing here opens a
Health database. Call the mutation methods under the registry writer.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import secrets
import shutil
import stat

from storage.backups import _fsync_directory
from storage.mobile_store_file import rename_exclusive


class DetachUnavailable(OSError):
    pass


def _identity(path):
    try:
        entry = path.lstat()
    except FileNotFoundError:
        return None
    return (entry.st_dev, entry.st_ino, stat.S_IFMT(entry.st_mode))


def owned_parent(home_state: Path, registry: Path) -> Path:
    """Allow whole-home aliases, not a registry with a second private sibling."""
    parent = home_state.resolve(strict=True)
    main = registry.resolve(strict=True)
    if not parent.samefile(main.parent) or main.stat().st_nlink != 1:
        raise DetachUnavailable('Cannot identify a single home for device storage')
    return parent


@dataclass(frozen=True)
class Detachment:
    token: str
    parent_id: tuple[int, int, int]
    entry_id: tuple[int, int, int] | None

    @classmethod
    def capture(cls, parent: Path):
        return cls(secrets.token_hex(16), _identity(parent), _identity(parent / 'mobile'))

    def to_record(self):
        return {'token': self.token, 'parent': self.parent_id, 'entry': self.entry_id}

    @classmethod
    def from_record(cls, data):
        def valid_id(value):
            return isinstance(value, list) and len(value) == 3 and all(type(i) is int and i >= 0 for i in value)
        if not (isinstance(data, dict) and set(data) == {'token', 'parent', 'entry'}
                and isinstance(data['token'], str) and re.fullmatch('[0-9a-f]{32}', data['token'])
                and valid_id(data['parent']) and (data['entry'] is None or valid_id(data['entry']))):
            raise DetachUnavailable('Invalid device detach receipt')
        return cls(data['token'], tuple(data['parent']), tuple(data['entry']) if data['entry'] else None)

    def _target(self, parent):
        if _identity(parent) != self.parent_id:
            raise DetachUnavailable('The home for device storage changed')
        return parent / ('.device-retired-' + self.token)

    def detach(self, parent: Path):
        """Return only when the old entry is absent from every released store path."""
        retired = self._target(parent)
        live = parent / 'mobile'
        found = _identity(retired)
        if found is not None:
            if found != self.entry_id or _identity(live) is not None:
                # We have not committed the generation fence. A replacement at
                # the released name is not part of the authorized rename.
                raise DetachUnavailable('The detached device directory changed')
        elif _identity(live) != self.entry_id:
            raise DetachUnavailable('The live device directory changed')
        elif self.entry_id is not None:
            rename_exclusive(live, retired)
            if _identity(retired) != self.entry_id:
                raise DetachUnavailable('The device directory changed during detach')
        _fsync_directory(parent)

    def purge(self, parent: Path):
        """Unlink only the witnessed entry. Never follow a link or edit file bytes."""
        retired = self._target(parent)
        actual = _identity(retired)
        if actual is None:
            return
        if actual != self.entry_id:
            raise DetachUnavailable('The detached device directory changed')
        attrs = getattr(retired.lstat(), 'st_file_attributes', 0)
        if stat.S_ISDIR(actual[2]) and attrs & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0):
            retired.rmdir()  # Directory junction: remove its name, never its contents.
        elif stat.S_ISDIR(actual[2]):
            shutil.rmtree(retired)
        else:
            retired.unlink()
        _fsync_directory(parent)
