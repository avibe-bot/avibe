"""Optional target continuity under Store's existing flock.

A released writer copies unknown JSON fields but replaces the inode. A hard
link pins the exact published file, even across inode reuse. Neither slot is
a source of pairing data. Never read a slot as state or restore from one.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import secrets


def _slots(path: Path) -> tuple[Path, Path]:
    return path.with_suffix('.witness-0'), path.with_suffix('.witness-1')


def _current(path: Path) -> Path | None:
    try:
        state = path.stat()
        if state.st_nlink < 2 or not state.st_ino:
            return None
        for slot in _slots(path):
            try:
                if os.path.samestat(state, slot.lstat()):
                    return slot
            except FileNotFoundError:
                continue
    except OSError:
        pass
    return None


def verified_revision(path: Path, row: dict) -> str | None:
    proof = row.get('target_revision')
    binding = row.get('binding')
    if not isinstance(proof, dict) or not isinstance(binding, dict):
        return None
    revision = proof.get('id')
    if (not isinstance(revision, str) or not re.fullmatch('[0-9a-f]{32}', revision)
            or not binding.get('binding_id') or not binding.get('bot')
            or type(row.get('generation')) is not int or type(proof.get('generation')) is not int
            or proof.get('generation') != row['generation']
            or proof.get('binding_id') != binding['binding_id'] or proof.get('bot') != binding['bot']):
        return None
    return revision if _current(path) is not None else None


def prepare(path: Path, row: dict) -> bool:
    """Retain only a proven revision for this exact target, even after downgrade."""
    binding = row.get('binding')
    if not binding:
        row.pop('target_revision', None)
        return False
    if verified_revision(path, row) is None:
        row['target_revision'] = {
            'id': secrets.token_hex(16), 'binding_id': binding['binding_id'],
            'generation': row['generation'], 'bot': binding['bot'],
        }
    return True


def stage(path: Path, temporary: str, directory: int) -> Path | None:
    """Keep the old witness until the replacement is durable. No post-write blessing."""
    first, second = _slots(path)
    slot = second if _current(path) == first else first
    try:
        slot.unlink(missing_ok=True)
        os.link(temporary, slot)
        os.fsync(directory)
        return slot
    except OSError:
        # The authoritative write can still proceed. A missing link disables
        # recovery until a later write assigns an entirely new revision.
        try:
            slot.unlink(missing_ok=True)
        except OSError:
            pass
        return None


def prune(path: Path, keep: Path | None) -> None:
    for slot in _slots(path):
        if slot != keep:
            try:
                slot.unlink(missing_ok=True)
            except OSError:
                pass
