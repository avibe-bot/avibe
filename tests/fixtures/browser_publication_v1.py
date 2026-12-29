"""Frozen v1 reader/writer excerpt from d890c3fad9, storage/browser_publication.py.

Keep this independent of the production codec. Only the startup and admission
paths are retained; no account or network functions are needed.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from sqlalchemy import select
from config.atomic_io import read_snapshot, write_atomic
from config.paths import get_sqlite_state_path
from core.mobile_health_contract import MobileError
from storage.models import state_meta

PAIRING_REQUIRED = "browser_publication_pairing_required"
_FAILED_CHECKPOINT_PREFIX = "browser_account_channel.publication_checkpoint_failed:"


@dataclass(frozen=True)
class Checkpoint:
    scope: tuple[str, str, str]
    number: int
    incarnation: str
    restore: str | None
    phase: str
    account_binding: str | None


def _path(database: Path | None = None) -> Path:
    return (get_sqlite_state_path() if database is None else database).with_name("browser-publication.json")



def _restore_path(database):
    return database.with_name(f"{database.name}.browser-restore")



def _restore_stamp():
    from storage.browser_channel_lifecycle import valid_id

    try:
        stamp = read_snapshot(_restore_path(get_sqlite_state_path()), encoding="ascii")
    except FileNotFoundError:
        return None
    if not valid_id(stamp):
        raise ValueError("Invalid browser publication restore marker")
    return stamp


def _read():
    from storage.browser_channel_lifecycle import valid_id

    try:
        value = json.loads(read_snapshot(_path()))
    except FileNotFoundError:
        return None
    if (not isinstance(value, dict) or value.keys() != Checkpoint.__dataclass_fields__.keys()
            or not isinstance(value["scope"], list) or len(value["scope"]) != 3
            or not all(isinstance(part, str) and part for part in value["scope"])
            or type(value["number"]) is not int or not 1 <= value["number"] < 1 << 53
            or not valid_id(value["incarnation"])
            or (value["restore"] is not None and not valid_id(value["restore"]))
            or value["phase"] not in ("ready", "blocked", "repaired")
            or (value["account_binding"] is not None and
                (not isinstance(value["account_binding"], str) or not 1 <= len(value["account_binding"]) <= 256))):
        raise ValueError("Invalid browser publication checkpoint")
    value["scope"] = tuple(value["scope"])
    return Checkpoint(**value)


def _write(checkpoint):
    write_atomic(_path(), json.dumps(asdict(checkpoint), separators=(",", ":")))


def _checkpoint_failed(db, scope):
    return db.scalar(select(state_meta.c.key).where(
        state_meta.c.key == _FAILED_CHECKPOINT_PREFIX + scope[2],
    )) is not None



def start(db, prior, lifetime, *, existing_key: bool):
    """Reserve this lifetime's sequence without inferring a watermark from the account."""
    from storage.browser_channel_lifecycle import is_retired

    restore = _restore_stamp()
    try:
        previous = _read()
    except ValueError:
        # Preserve an anchor for explicit re-pairing even if the witness is damaged.
        previous = None
        existing_key = True
    if previous is not None and previous.scope != lifetime.scope:
        if (previous.scope[1] == lifetime.scope[1] or previous.scope[2] == lifetime.scope[2]
                or not is_retired(db, previous.scope)):
            return  # Do not overwrite the anchor with an unproved scope.
        # The new device secret may now be used for one binding. Keep the
        # previous account binding until the paired account endpoint confirms.
        phase, account_binding = "repaired", previous.account_binding
    elif previous is not None:
        matches = (prior is not None and prior["number"] == previous.number
                   and prior["incarnation"] == previous.incarnation and restore == previous.restore)
        phase = previous.phase if matches else "blocked"
        account_binding = previous.account_binding
    else:
        phase = "blocked" if prior is not None or existing_key or restore is not None else "ready"
        account_binding = None
    if _checkpoint_failed(db, lifetime.scope):
        phase = "blocked"
    _write(Checkpoint(lifetime.scope, lifetime.number, lifetime.incarnation, restore, phase, account_binding))


def require(lifetime, *, db=None):
    try:
        current = _read()
        if (current is not None and current.phase != "blocked"
                and (db is None or not _checkpoint_failed(db, lifetime.scope))
                and (current.scope, current.number, current.incarnation, current.restore) ==
                (lifetime.scope, lifetime.number, lifetime.incarnation, _restore_stamp())):
            return current
    except (OSError, ValueError):
        pass
    raise MobileError(PAIRING_REQUIRED, 503)
