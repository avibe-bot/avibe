"""Local Avibe mail identity. All file and helper operations are synchronous:
call via asyncio.to_thread from the controller loop.

The machine-sealed slot belongs to an origin and instance, not a credential
rotation. Epoch and device binding fence its *use*. Callers own the additional
owner, switch, hold, lease and directory checks around network operations.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from sqlite3 import Error as SQLiteError
from typing import Literal

from sqlalchemy.exc import SQLAlchemyError

from config.atomic_io import open_snapshot, replace_snapshot, write_atomic
from config.paths import get_state_dir
from config.v2_config import V2Config, config_file_lock
from core import private_fs
from storage.db import get_cached_sqlite_engine
from storage.lock import MigrationFileLock
from vibe import mail_custody as custody
from vibe.account_session_revoke import pairing_epoch
from vibe.binding_admission import reset_in_progress

_MAX_STATE_BYTES = 16_384


class MailIdentityUnavailableError(RuntimeError):
    """No reliable, live mail identity. Never infer an empty slot from an error."""


class MailStateConflictError(MailIdentityUnavailableError):
    """The caller must reconcile against a fresh snapshot before proceeding."""


class MailCandidateExistsError(MailStateConflictError):
    """Resolve the existing pending registration before generating another pair."""


@dataclass(frozen=True)
class MailScope:
    backend_origin: str
    instance_id: str
    pairing_epoch: str = field(repr=False)
    device_binding: str = field(repr=False)


@dataclass(frozen=True)
class MailKeySnapshot:
    scope: MailScope
    current: custody.MailSlot | None
    candidate: custody.MailSlot | None
    revision: str


def mail_key_path() -> Path:
    return get_state_dir() / "mail-key.json"


def _pairing_retired(*, binding: str, epoch: str, db=None) -> bool:
    from storage.device_registry import pairing_retired

    if db is not None:
        return pairing_retired(db, binding=binding, epoch=epoch)
    with get_cached_sqlite_engine(read_only=True, binding_read=True).connect() as conn:
        return pairing_retired(conn, binding=binding, epoch=epoch)


def _scope(config: V2Config) -> MailScope:
    from vibe.remote_access import device_binding

    cloud = config.remote_access.vibe_cloud
    epoch = pairing_epoch(config)
    if not cloud.runtime_credentials() or not epoch:
        raise MailIdentityUnavailableError()
    # Validate the original values, before runtime_credentials strips whitespace/slashes.
    origin = custody.canonicalize_backend_origin(cloud.backend_url)
    if cloud.backend_url not in (origin, origin + "/"):
        raise MailIdentityUnavailableError()
    return MailScope(origin, custody.validate_instance_id(cloud.instance_id), epoch, device_binding(config))


def _check_directory(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise MailIdentityUnavailableError()


def _private(path: Path, info: os.stat_result, fd: int | None = None) -> bool:
    return (
        stat.S_ISREG(info.st_mode) and info.st_nlink == 1
        and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        and (os.name == "nt" or info.st_uid == os.geteuid())
        and private_fs.is_private(path, info.st_mode, fd=fd)
    )


def _open_lock(path: Path):
    if os.name == "nt":
        fd = private_fs.windows_security().open_private_lock_file(path, allow_repair=False)
    else:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    return os.fdopen(fd, "r+", encoding="ascii")


@contextmanager
def _registration_lock():
    path = get_state_dir() / "mail-key.lock"

    def valid(handle):
        opened = os.fstat(handle.fileno())
        return os.path.samestat(opened, path.lstat()) and _private(path, opened, handle.fileno())

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _check_directory(path.parent)
        with MigrationFileLock(path, timeout_seconds=10, _handle_opener=_open_lock, _handle_validator=valid):
            yield
    except OSError:
        raise MailIdentityUnavailableError() from None


def _read_file() -> bytes | None:
    path = mail_key_path()
    try:
        _check_directory(path.parent)
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not _private(path, info) or info.st_size > _MAX_STATE_BYTES:
        raise MailIdentityUnavailableError()
    if os.name == "nt":
        handle = open_snapshot(path)
    else:
        handle = os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb")
    with handle:
        opened = os.fstat(handle.fileno())
        if not os.path.samestat(info, opened) or not _private(path, opened, handle.fileno()):
            raise MailIdentityUnavailableError()
        raw = handle.read(_MAX_STATE_BYTES + 1)
    if len(raw) > _MAX_STATE_BYTES or len(raw) != opened.st_size or not raw.isascii():
        raise MailIdentityUnavailableError()
    return raw


def _snapshot(scope: MailScope, raw: bytes | None) -> MailKeySnapshot:
    current = candidate = None
    if raw is not None:
        saved = custody.parse_document(raw)
        if (not isinstance(saved, dict)
                or saved.keys() != {"schema", "backend_origin", "instance_id", "current", "candidate"}
                or type(saved["schema"]) is not int or saved["schema"] != 1
                or (saved["backend_origin"], saved["instance_id"]) != (scope.backend_origin, scope.instance_id)):
            raise MailIdentityUnavailableError()
        if saved["current"] is not None:
            current = custody.MailSlot.from_wire(saved["current"])
        if saved["candidate"] is not None:
            candidate = custody.MailSlot.from_wire(saved["candidate"])
        for slot in (current, candidate):
            if slot and (slot.backend_origin, slot.instance_id) != (scope.backend_origin, scope.instance_id):
                raise MailIdentityUnavailableError()
        if current and candidate and current.key_id == candidate.key_id:
            raise MailIdentityUnavailableError()
    binding = [scope.backend_origin, scope.instance_id, scope.pairing_epoch, scope.device_binding]
    revision = hashlib.sha256(json.dumps(binding, separators=(",", ":")).encode("ascii") + b"\0" + (raw or b"")).hexdigest()
    return MailKeySnapshot(scope, current, candidate, revision)


def _live(config: V2Config | None, *, db=None) -> tuple[MailKeySnapshot, str]:
    # A supplied config is an additional guard, never authority to use an old pairing.
    if reset_in_progress():
        raise MailIdentityUnavailableError()
    live = V2Config.load()
    scope = _scope(live)
    if config is not None and _scope(config) != scope:
        raise MailStateConflictError()
    if _pairing_retired(binding=scope.device_binding, epoch=scope.pairing_epoch, db=db):
        raise MailIdentityUnavailableError()
    snapshot = _snapshot(scope, _read_file())
    if reset_in_progress():
        raise MailIdentityUnavailableError()
    return snapshot, str(live.agents.avault.cli_path or "avault")


@contextmanager
def _checked(config: V2Config | None, expected: MailKeySnapshot | None = None, *, active_only=False, db=None):
    """Serialize with pairing publication/reset; never hold this lock over avault I/O."""
    try:
        with config_file_lock():
            actual, helper = _live(config, db=db)
            if active_only:
                if (expected is None or actual.current is None
                        or actual.scope != expected.scope or actual.current != expected.current):
                    raise MailStateConflictError()
            elif expected is not None and actual != expected:
                raise MailStateConflictError()
            yield actual, helper
    except MailStateConflictError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError, SQLAlchemyError, SQLiteError):
        if expected is not None:
            raise MailStateConflictError() from None
        raise MailIdentityUnavailableError() from None


def _publish(
    expected: MailKeySnapshot, current: custody.MailSlot | None, candidate: custody.MailSlot | None,
) -> MailKeySnapshot:
    """Both writer locks are held. Check the unpublished state and the last disk snapshot."""
    path = mail_key_path()
    raw = json.dumps({
        "schema": 1, "backend_origin": expected.scope.backend_origin, "instance_id": expected.scope.instance_id,
        "current": current.to_wire() if current else None, "candidate": candidate.to_wire() if candidate else None,
    }, separators=(",", ":")).encode("ascii")
    if len(raw) > _MAX_STATE_BYTES:
        raise MailIdentityUnavailableError()
    updated = _snapshot(expected.scope, raw)

    def before_replace():
        if reset_in_progress() or _snapshot(expected.scope, _read_file()) != expected:
            raise MailStateConflictError()

    if os.name == "nt":
        # A generic mkstemp would inherit the shared state directory's ACL.
        fd, temporary = private_fs.windows_security().create_private_temporary_file(path)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            before_replace()
            replace_snapshot(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    else:
        write_atomic(path, raw, before_replace=before_replace)
    return updated


def read_snapshot(*, config: V2Config | None = None, db=None) -> MailKeySnapshot:
    """Read the live pairing and private slots; only an absent file means uninitialized."""
    with _checked(config, db=db) as (snapshot, _):
        return snapshot


def create_candidate(*, config: V2Config | None = None) -> MailKeySnapshot:
    """Save one candidate beside the current key before any registration attempt."""
    with _registration_lock():
        with _checked(config) as (snapshot, helper):
            if snapshot.candidate:
                raise MailCandidateExistsError()
        candidate = custody.provision(helper, backend_origin=snapshot.scope.backend_origin, instance_id=snapshot.scope.instance_id)
        with _checked(config, snapshot):
            return _publish(snapshot, snapshot.current, candidate)


def attest_snapshot(
    snapshot: MailKeySnapshot, *, target: Literal["current", "candidate"] = "candidate", config: V2Config | None = None,
) -> str:
    """Call immediately before each registration attempt, including retries. Never cache the proof."""
    if snapshot is None or target not in ("current", "candidate"):
        raise MailStateConflictError()
    with _checked(config, snapshot) as (saved, helper):
        slot = saved.current if target == "current" else saved.candidate
        if slot is None:
            raise MailStateConflictError()
    proof = custody.attest(helper, slot)
    with _checked(config, snapshot):
        return proof


def install_candidate(expected: MailKeySnapshot, *, config: V2Config | None = None) -> MailKeySnapshot:
    """Promote only the exact candidate confirmed by the directory."""
    if expected.candidate is None:
        raise MailStateConflictError()
    with _registration_lock(), _checked(config, expected):
        return _publish(expected, expected.candidate, None)


def drop_candidate(expected: MailKeySnapshot, *, config: V2Config | None = None) -> MailKeySnapshot:
    """Discard a definitively refused candidate, not an uncertain registration."""
    if expected.candidate is None:
        raise MailStateConflictError()
    with _registration_lock(), _checked(config, expected):
        return _publish(expected, expected.current, None)


def clear_current(expected: MailKeySnapshot, *, config: V2Config | None = None) -> MailKeySnapshot:
    """Explicit local retirement only. Ordinary mail switch-off retains the receive key."""
    if expected.current is None or expected.candidate is not None:
        raise MailStateConflictError()
    with _registration_lock(), _checked(config, expected):
        return _publish(expected, None, None)


def seal_letter(
    expected: MailKeySnapshot, *, recipient: custody.MailRecipient, letter_id: str, content: bytes,
    config: V2Config | None = None,
) -> str:
    with _checked(config, expected, active_only=True) as (saved, helper):
        slot = saved.current
    sealed = custody.seal(helper, slot=slot, recipient=recipient, letter_id=letter_id, content=content)
    with _checked(config, expected, active_only=True):
        return sealed


def open_letter(
    expected: MailKeySnapshot, *, addressed_key_id: object, letter: object = None,
    raw_letter_json: str | bytes | None = None, config: V2Config | None = None,
) -> custody.MailOpenResult:
    """Only the active key of a matched pull. Recheck the lease before disposition or release."""
    with _checked(config, expected, active_only=True) as (saved, helper):
        slot = saved.current
    if type(addressed_key_id) is not str or addressed_key_id != slot.key_id:
        raise custody.MailAddressingMismatchError()
    result = custody.open_letter(helper, slot=slot, addressed_key_id=addressed_key_id,
                                 letter=letter, raw_letter_json=raw_letter_json)
    with _checked(config, expected, active_only=True):
        return result
