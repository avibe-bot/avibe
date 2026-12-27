"""Publication continuity lives outside the SQLite image it protects.

The Controller's ordinary singleton and the existing config writer serialize
changes to this witness. It is written before the accompanying SQLite commit;
a crash between the two leaves a mismatch, never evidence to reuse a sequence.
"""

from __future__ import annotations

import json
import re
import secrets
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from config.atomic_io import read_snapshot, write_atomic
from config.paths import get_sqlite_state_path, get_state_dir
from core.mobile_health_contract import MobileError
from storage.lock import MigrationFileLock, MigrationLockTimeout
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


def registration_lock(*, timeout_seconds: float = 10) -> MigrationFileLock:
    return MigrationFileLock(get_state_dir() / "browser-channel-registration.lock", timeout_seconds=timeout_seconds)


def _attempt_path(scope) -> Path:
    epoch = scope[2]
    if not re.fullmatch(r"[0-9a-f]{64}", epoch):
        raise ValueError("Invalid browser pairing epoch")
    return _path().with_name(f"browser-publication-{epoch}.pending")


def _attempt_pending(path: Path) -> bool:
    try:
        path.stat()
    except FileNotFoundError:
        return False
    return True


def begin_attempt(scope) -> Path:
    """Reserve a PUT under the registration lock, before it can reach the account."""
    path = _attempt_path(scope)
    if _attempt_pending(path):
        raise MobileError(PAIRING_REQUIRED, 503)
    # Kept on an ordering refusal, including when neither the checkpoint nor
    # the SQLite latch can be updated. A process crash also leaves it in place.
    write_atomic(path, b"pending\n", require_directory_sync=True)
    return path


def _attempt_abandoned(scope) -> bool:
    path = _attempt_path(scope)
    if not _attempt_pending(path):
        return False
    try:
        with registration_lock(timeout_seconds=0):
            return _attempt_pending(path)
    except MigrationLockTimeout:
        return False  # A sender still holds the reservation.


def _restore_path(database):
    return database.with_name(f"{database.name}.browser-restore")


def note_restore(database: Path) -> None:
    """Invalidate existing publication continuity before replacing its SQLite image."""
    for evidence in (_path(database), database.with_name("browser-channel-key.json")):
        try:
            evidence.lstat()
        except FileNotFoundError:
            continue
        write_atomic(_restore_path(database), secrets.token_hex(16))
        return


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


def _record_checkpoint_failure(db, scope):
    # The primary witness lives outside every SQLite backup. If its write
    # fails, retain the refusal in this live SQLite image as well; the restore
    # path independently invalidates that witness before an offline swap.
    db.execute(insert(state_meta).values(
        key=_FAILED_CHECKPOINT_PREFIX + scope[2], value_json="true", updated_at=str(int(time.time())),
    ).on_conflict_do_nothing(index_elements=[state_meta.c.key]))


def record_checkpoint_failure(scope):
    """Commit the refusal for the captured scope without acquiring config locks."""
    from storage.device_channel_registry import settings_writer

    with settings_writer() as writer:
        _record_checkpoint_failure(writer, scope)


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


def block_scope(scope, *, db=None):
    """A definitive refusal is binding-wide, while the PUT lock is still held.

    A successor can reserve its lifetime while this sender waits on the HTTP
    reply, but cannot publish until the lock is released. Mark that successor
    too on the same binding. An old response cannot mark a different pairing.
    """
    try:
        current = _read()
        if current is not None:
            if current.scope == scope and current.phase != "blocked":
                _write(replace(current, phase="blocked"))
            return
    except (OSError, ValueError):
        pass
    if db is not None:
        _record_checkpoint_failure(db, scope)
    else:
        record_checkpoint_failure(scope)


def confirm(db, lifetime, binding):
    current = require(lifetime, db=db)
    if current.phase == "repaired" and current.account_binding == binding:
        # The caller commits the fallback latch before returning the refusal.
        block_scope(lifetime.scope, db=db)
        return False
    updated = replace(current, phase="ready", account_binding=binding)
    if updated != current:
        _write(updated)
    return True


def requires_pairing(db, scope):
    """Owner readback only; an unattempted first activation has no checkpoint."""
    from storage.browser_channel_lifecycle import controller_record, is_retired

    try:
        if _checkpoint_failed(db, scope) or _attempt_abandoned(scope):
            return True
        current, restore = _read(), _restore_stamp()
        prior = controller_record(db)
        if current is None:
            return prior is not None or restore is not None
        if current.scope != scope:
            return (current.scope[1] == scope[1] or current.scope[2] == scope[2]
                    or not is_retired(db, current.scope))
        return (current.phase == "blocked" or current.restore != restore or prior is None
                or (current.number, current.incarnation) != (prior["number"], prior["incarnation"]))
    except (OSError, ValueError):
        return True


def verifying_pairing(scope):
    """A replacement pairing is not ready until the account service confirms it."""
    try:
        current = _read()
        return current is not None and current.scope == scope and current.phase == "repaired"
    except (OSError, ValueError):
        return False
