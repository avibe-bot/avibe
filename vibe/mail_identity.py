"""Local Avibe mail identity. All file and helper operations are synchronous:
call via asyncio.to_thread from the controller loop.

The machine-sealed slot belongs to an origin and instance, not a credential
rotation. Epoch and device binding fence its *use*. Callers own the additional
owner, switch, hold, lease and directory checks around network operations.

Writers always acquire _registration_lock() BEFORE config_file_lock(). Never
hold config_file_lock() when calling create_candidate, install_candidate,
drop_candidate, clear_current or retire_foreign_slot.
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
from config.v2_config import V2Config
from vibe.system_secrets import remote_config_lock
from core import private_fs
from storage.db import get_cached_sqlite_engine
from storage.lock import MigrationFileLock
from vibe import mail_custody as custody
from vibe.account_session_revoke import pairing_epoch
from vibe.binding_admission import reset_in_progress

_MAX_STATE_BYTES = 16_384


class MailIdentityUnavailableError(RuntimeError):
    """No reliable, live mail identity. Never infer an empty slot from an error."""


class MailForeignSlotError(MailIdentityUnavailableError):
    """Valid nonempty state belongs to another pairing. Retiring it requires explicit consent."""

    def __init__(self, *, backend_origin: str, instance_id: str, key_id: str):
        super().__init__()
        self.backend_origin = backend_origin
        self.instance_id = instance_id
        self.key_id = key_id

    def __repr__(self) -> str:
        return "MailForeignSlotError()"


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
def _registration_lock(name='mail-key.lock'):
    path = get_state_dir() / name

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


def _slots(raw: bytes | None) -> tuple[custody.MailSlot | None, custody.MailSlot | None]:
    """Validate against the file's own binding before deciding whether it is foreign."""
    if raw is None:
        return None, None
    saved = custody.parse_document(raw)
    if (not isinstance(saved, dict)
            or saved.keys() != {"schema", "backend_origin", "instance_id", "current", "candidate"}
            or type(saved["schema"]) is not int or saved["schema"] != 1):
        raise MailIdentityUnavailableError()
    origin = custody.validate_backend_origin(saved["backend_origin"])
    instance = custody.validate_instance_id(saved["instance_id"])
    current = custody.MailSlot.from_wire(saved["current"]) if saved["current"] is not None else None
    candidate = custody.MailSlot.from_wire(saved["candidate"]) if saved["candidate"] is not None else None
    for slot in (current, candidate):
        if slot and (slot.backend_origin, slot.instance_id) != (origin, instance):
            raise MailIdentityUnavailableError()
    if current and candidate and current.key_id == candidate.key_id:
        raise MailIdentityUnavailableError()
    return current, candidate


def _foreign(scope: MailScope, slot: custody.MailSlot | None) -> bool:
    return slot is not None and (slot.backend_origin, slot.instance_id) != (scope.backend_origin, scope.instance_id)


def _snapshot(scope: MailScope, raw: bytes | None) -> MailKeySnapshot:
    current, candidate = _slots(raw)
    # An empty file has no key to lose. Its original bytes still participate in CAS.
    foreign = current or candidate
    if _foreign(scope, foreign):
        assert foreign is not None
        raise MailForeignSlotError(
            backend_origin=foreign.backend_origin,
            instance_id=foreign.instance_id,
            key_id=foreign.key_id,
        )
    binding = [scope.backend_origin, scope.instance_id, scope.pairing_epoch, scope.device_binding]
    revision = hashlib.sha256(json.dumps(binding, separators=(",", ":")).encode("ascii") + b"\0" + (raw or b"")).hexdigest()
    return MailKeySnapshot(scope, current, candidate, revision)


def _live(config: V2Config | None, *, db=None) -> tuple[MailScope, str]:
    # A supplied config is an additional guard, never authority to use an old pairing.
    if reset_in_progress():
        raise MailIdentityUnavailableError()
    live = V2Config.load()
    scope = _scope(live)
    if config is not None and _scope(config) != scope:
        raise MailStateConflictError()
    if _pairing_retired(binding=scope.device_binding, epoch=scope.pairing_epoch, db=db):
        raise MailIdentityUnavailableError()
    return scope, str(live.agents.avault.cli_path or "avault")


@contextmanager
def _locked_state(config: V2Config | None, *, db=None, writing=False):
    """Serialize with pairing publication/reset; never hold this lock over avault I/O."""
    try:
        with remote_config_lock(expected=config, before_lock=_registration_lock if writing else None):
            scope, helper = _live(config, db=db)
            raw = _read_file()
            if reset_in_progress():
                raise MailIdentityUnavailableError()
            yield scope, helper, raw
    except MailIdentityUnavailableError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError, SQLAlchemyError, SQLiteError):
        raise MailIdentityUnavailableError() from None


@contextmanager
def _checked(config: V2Config | None, expected: MailKeySnapshot | None = None, *, active_only=False, db=None, writing=False):
    try:
        with _locked_state(config, db=db, writing=writing) as (scope, helper, raw):
            actual = _snapshot(scope, raw)
            if active_only:
                if (expected is None or actual.current is None
                        or actual.scope != expected.scope or actual.current != expected.current):
                    raise MailStateConflictError()
            elif expected is not None and actual != expected:
                raise MailStateConflictError()
            yield actual, helper, raw
    except MailStateConflictError:
        raise
    except MailIdentityUnavailableError:
        if expected is not None:
            raise MailStateConflictError() from None
        raise


def _publish(
    scope: MailScope, previous: bytes | None, current: custody.MailSlot | None, candidate: custody.MailSlot | None,
) -> MailKeySnapshot:
    """Both writer locks are held. Check the unpublished state and the last disk snapshot."""
    path = mail_key_path()
    raw = json.dumps({
        "schema": 1, "backend_origin": scope.backend_origin, "instance_id": scope.instance_id,
        "current": current.to_wire() if current else None, "candidate": candidate.to_wire() if candidate else None,
    }, separators=(",", ":")).encode("ascii")
    if len(raw) > _MAX_STATE_BYTES:
        raise MailIdentityUnavailableError()
    updated = _snapshot(scope, raw)

    def before_replace():
        if reset_in_progress() or _read_file() != previous:
            raise MailStateConflictError()

    if os.name == "nt":
        # A generic mkstemp would inherit the shared state directory's ACL.
        fd, temporary = private_fs.windows_security().create_private_temporary_file(path)
        descriptor: int | None = fd
        try:
            with os.fdopen(fd, "wb") as stream:
                descriptor = None
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            before_replace()
            replace_snapshot(temporary, path)
        finally:
            if descriptor is not None:
                os.close(descriptor)
            temporary.unlink(missing_ok=True)
    else:
        write_atomic(path, raw, before_replace=before_replace)
    return updated


def read_snapshot(*, config: V2Config | None = None, db=None) -> MailKeySnapshot:
    """Read the live pairing and private slots. An absent or valid empty file has no identity."""
    with _checked(config, db=db) as (snapshot, _, _):
        return snapshot


def retire_foreign_slot(*, config: V2Config | None = None) -> MailKeySnapshot:
    """Only after consent to lose held letters for another binding.

    Pass ``config`` to tie consent to one live pairing. Call outside config_file_lock().
    """
    with _locked_state(config, writing=True) as (scope, _, raw):
        current, candidate = _slots(raw)
        if not _foreign(scope, current or candidate):
            raise MailStateConflictError()
        return _publish(scope, raw, None, None)


_HANDOVER = 'mail.receive-key-handover.v1'


def _verified_registration(reg, slot):
    # Written by remember() only after the live owner and the relay's registered
    # key agreed. A Health observation by itself says nothing about a mail key.
    from core import mail_friends, mail_handover
    from storage.device_health_source import valid_digest

    address = dict(backend_origin=slot.backend_origin, local_instance_id=slot.instance_id)
    row = mail_friends._entry(reg, address, mail_handover.KIND, '')
    fact = json.loads(row.payload_json) if row else {}
    # The retained key can predate several pairings. Its own registration
    # identifies the issuing epoch and owner, not the last settings change.
    if fact.get('key_id') == slot.key_id and valid_digest(fact.get('epoch')) and valid_digest(fact.get('owner')):
        return fact['epoch'], fact['owner']
    return None


def handover_pending(config: V2Config, foreign: MailForeignSlotError) -> bool:
    """Only defer a held-key decision the background worker can actually make."""
    from core import device_channel_release
    from storage.device_pool_erase import _get

    receipt = config.remote_access.vibe_cloud._health_handover
    if not device_channel_release.SHIPS_V1 or not receipt:
        return False
    prior, successor, publication = receipt.split(':')
    if not prior or prior == 'foreign':
        return False
    with _locked_state(config) as (scope, _, raw):
        if scope.pairing_epoch != successor or scope.backend_origin != foreign.backend_origin:
            return False
        current, candidate = _slots(raw)
        if candidate:
            return False  # An unfinished registration cannot be retired automatically.
        if not current or current.key_id != foreign.key_id:
            return True  # The worker already replaced the file since read_snapshot.
        with get_cached_sqlite_engine().connect() as reg:
            return (_get(reg, _HANDOVER + '.checked') != publication
                    and _verified_registration(reg, current) is not None)


def finish_handover() -> bool | None:
    """Forget replay admissions only *after* retiring their exact foreign receive key."""
    from storage.db import try_admitted_sqlite_writer
    from storage.device_pool_erase import _get, _remove, _set
    from storage.models import mail_decisions

    from core import mail_handover
    from storage.mobile_read_proof import _scope as pairing_scope, suspend_elapsed

    cfg = V2Config.load()
    receipt = cfg.remote_access.vibe_cloud._health_handover
    if not receipt:
        return
    prior, successor, publication = receipt.split(':')
    if prior == 'foreign':
        return
    done = _HANDOVER + '.checked'
    with get_cached_sqlite_engine().connect() as reg:
        order = _get(reg, _HANDOVER)
        if not order and (not prior or _get(reg, done) == publication):
            return
    expected = pairing_scope(cfg, health=False)
    if not expected or expected[1] != successor:
        return
    with _locked_state(cfg) as (scope, _, raw):
        old, candidate = _slots(raw)
    if candidate:
        return  # An unfinished registration is not a reason to lose a key.
    # When the key has gone, only its journaled replay decisions remain. If
    # it is still there, even an interrupted attempt needs fresh owner proof
    # against the current pairing. Never inherit a superseded verdict.
    deciding = not order or (old and old.key_id == order['key'])
    if deciding:
        if not _foreign(scope, old) or old.backend_origin != scope.backend_origin:
            with try_admitted_sqlite_writer() as reg:
                if _get(reg, _HANDOVER) == order:
                    _remove(reg, _HANDOVER)
                    _set(reg, done, publication)
            return
        if order and (old.instance_id != order['instance'] or old.backend_origin != order['origin']):
            return
        with get_cached_sqlite_engine().connect() as reg:
            registration = _verified_registration(reg, old)
        if registration is None:
            return
        _, owner = registration
        started = suspend_elapsed()
        subject = mail_handover._owner(cfg)  # Same representation as remember().
    # Same lock order as candidate creation, including its out-of-process step.
    with _registration_lock('mail-provision.lock'), _locked_state(cfg, writing=True) as (scope, _, current_raw):
        live = V2Config.load()
        if (current_raw != raw or live.remote_access.vibe_cloud._health_handover != receipt
                or pairing_scope(live, health=False) != expected):
            return
        if deciding:
            with try_admitted_sqlite_writer() as reg:
                if (_get(reg, _HANDOVER) != order or _verified_registration(reg, old) != registration
                        or not 0 <= suspend_elapsed() - started < 180):
                    return
                if subject == owner:
                    _remove(reg, _HANDOVER)
                    _set(reg, done, publication)
                    return True
                order = dict(instance=old.instance_id, key=old.key_id, publication=publication,
                             origin=scope.backend_origin)
                _set(reg, _HANDOVER, order)
            _publish(scope, raw, None, None)
        with try_admitted_sqlite_writer() as reg:
            if _get(reg, _HANDOVER) != order:
                return
            reg.execute(mail_decisions.delete().where(
                mail_decisions.c.backend_origin == order['origin'],
                mail_decisions.c.local_instance_id == order['instance'],
                mail_decisions.c.recipient_key_id == order['key']))
            _set(reg, done, order['publication'])
            _remove(reg, _HANDOVER)
        return True


def create_candidate(*, config: V2Config | None = None) -> MailKeySnapshot:
    """Save one candidate before registration. Call outside config_file_lock()."""
    # Serialize only competing provisioners across IPC. The publisher lock
    # and config lock are both free; recheck the complete snapshot afterwards.
    with _registration_lock('mail-provision.lock'):
        with _checked(config, writing=True) as (snapshot, helper, _):
            if snapshot.candidate:
                raise MailCandidateExistsError()
        candidate = custody.provision(helper, backend_origin=snapshot.scope.backend_origin, instance_id=snapshot.scope.instance_id)
        with _checked(config, snapshot, writing=True) as (_, _, raw):
            return _publish(snapshot.scope, raw, snapshot.current, candidate)


def attest_snapshot(
    snapshot: MailKeySnapshot, *, target: Literal["current", "candidate"] = "candidate", config: V2Config | None = None,
) -> str:
    """Call immediately before each registration attempt, including retries. Never cache the proof."""
    if snapshot is None or target not in ("current", "candidate"):
        raise MailStateConflictError()
    with _checked(config, snapshot) as (saved, helper, _):
        slot = saved.current if target == "current" else saved.candidate
        if slot is None:
            raise MailStateConflictError()
    proof = custody.attest(helper, slot)
    with _checked(config, snapshot):
        return proof


def install_candidate(expected: MailKeySnapshot, *, config: V2Config | None = None) -> MailKeySnapshot:
    """Promote only the exact directory-confirmed candidate. Call outside config_file_lock()."""
    if expected.candidate is None:
        raise MailStateConflictError()
    with _checked(config, expected, writing=True) as (_, _, raw):
        return _publish(expected.scope, raw, expected.candidate, None)


def drop_candidate(expected: MailKeySnapshot, *, config: V2Config | None = None) -> MailKeySnapshot:
    """Discard only after a definitive refusal. Call outside config_file_lock()."""
    if expected.candidate is None:
        raise MailStateConflictError()
    with _checked(config, expected, writing=True) as (_, _, raw):
        return _publish(expected.scope, raw, expected.current, None)


def clear_current(expected: MailKeySnapshot, *, config: V2Config | None = None) -> MailKeySnapshot:
    """Explicit retirement, not ordinary switch-off. Call outside config_file_lock()."""
    if expected.current is None or expected.candidate is not None:
        raise MailStateConflictError()
    with _checked(config, expected, writing=True) as (_, _, raw):
        return _publish(expected.scope, raw, None, None)


def seal_letter(
    expected: MailKeySnapshot, *, recipient: custody.MailRecipient, letter_id: str, content: bytes,
    config: V2Config | None = None,
) -> str:
    with _checked(config, expected, active_only=True) as (saved, helper, _):
        slot = saved.current
    sealed = custody.seal(helper, slot=slot, recipient=recipient, letter_id=letter_id, content=content)
    with _checked(config, expected, active_only=True):
        return sealed


def seal_piece(
    expected: MailKeySnapshot, *, recipient: custody.MailRecipient | None, piece, data: bytes, config: V2Config | None = None,
) -> bytes:
    """One piece of a file (``vibe.mail_pieces``), by the same rule as a letter: the active key, before and after."""
    from vibe import mail_pieces

    with _checked(config, expected, active_only=True) as (saved, helper, _):
        slot = saved.current
    sealed = mail_pieces.seal(helper, slot=slot, recipient=recipient, piece=piece, data=data)
    with _checked(config, expected, active_only=True):
        return sealed


def open_piece(
    expected: MailKeySnapshot, *, sender: custody.MailRecipient, piece, sealed: bytes, config: V2Config | None = None,
) -> bytes | None:
    """One piece of a file that came, only from the very pair that signed its letter. None: it is not that piece."""
    from vibe import mail_pieces

    with _checked(config, expected, active_only=True) as (saved, helper, _):
        slot = saved.current
    data = mail_pieces.open_piece(helper, slot=slot, sender=sender, piece=piece, sealed=sealed)
    with _checked(config, expected, active_only=True):
        return data


def open_letter(
    expected: MailKeySnapshot, *, addressed_key_id: object, letter: object = custody._UNSET,
    raw_letter_json: str | bytes | None = None, config: V2Config | None = None,
) -> custody.MailOpenResult:
    """Only the active key of a matched pull. Recheck the lease before disposition or release."""
    custody._validate_letter_args(letter, raw_letter_json)
    with _checked(config, expected, active_only=True) as (saved, helper, _):
        slot = saved.current
    if type(addressed_key_id) is not str or addressed_key_id != slot.key_id:
        raise custody.MailAddressingMismatchError()
    result = custody.open_letter(helper, slot=slot, addressed_key_id=addressed_key_id,
                                 letter=letter, raw_letter_json=raw_letter_json)
    with _checked(config, expected, active_only=True):
        return result
