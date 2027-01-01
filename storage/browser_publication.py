"""The publication witness lives outside the SQLite image it protects."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from sqlalchemy import select

from config.atomic_io import open_snapshot, read_snapshot, write_atomic
from config.paths import get_sqlite_state_path, get_state_dir
from core.browser_publication_contract import MAX_SEQUENCE, Attempt, Claim, Registration, binding_id, sequence
from core.mobile_health_contract import MobileError
from storage import browser_channel_lifecycle as lifecycle
from storage.lock import MigrationFileLock
from storage.models import state_meta

PAIRING_REQUIRED = "browser_publication_pairing_required"
VERIFICATION_PENDING = "browser_publication_verification_pending"
_FAILED_CHECKPOINT_PREFIX = "browser_account_channel.publication_checkpoint_failed:"
_V2_MARKER = "browser_account_channel.publication.v2"
_MAX_JOURNAL_BYTES = 16 * 1024


@dataclass(frozen=True)
class Incarnation:
    decision: lifecycle.Transition
    number: int
    incarnation: str

    @classmethod
    def read(cls, value):
        if (not isinstance(value, dict) or value.keys() != cls.__dataclass_fields__.keys()
                or not lifecycle.valid_id(value["incarnation"])):
            raise ValueError("Invalid publication incarnation")
        decision = lifecycle.parse_transition(value["decision"])
        if decision.phase != "on":
            raise ValueError("Invalid publication incarnation decision")
        return cls(decision, sequence(value["number"]), value["incarnation"])

    def matches(self, record):
        # The active bit belongs to the admission fence, not the immutable
        # incarnation record. A clean stop cannot rewrite the witness of a PUT.
        return (record is not None and (record["decision"], record["number"], record["incarnation"])
                == (self.decision.id, self.number, self.incarnation))


@dataclass(frozen=True)
class Legacy:
    scope: tuple[str, str, str]
    number: int
    incarnation: str
    restore: str | None
    phase: str
    account_binding: str | None


@dataclass(frozen=True)
class Journal:
    stamp: Incarnation | None
    restore: str | None
    high: int
    replaced_binding: str | None = None
    custody_digest: str | None = None
    ack: Registration | None = None
    put: Attempt | None = None
    claim: Claim | None = None
    proposed: Incarnation | None = None
    conflict: bool = False

    @classmethod
    def read(cls, value):
        if (value.keys() != cls.__dataclass_fields__.keys()
                or (value["restore"] is not None and not lifecycle.valid_id(value["restore"]))
                or type(value["conflict"]) is not bool
                or (value["custody_digest"] is not None and
                    (not isinstance(value["custody_digest"], str)
                     or not re.fullmatch(r"[0-9a-f]{64}", value["custody_digest"])))):
            raise ValueError("Invalid browser publication journal")
        value["high"] = sequence(value["high"])
        for name, parse in (("stamp", Incarnation.read), ("proposed", Incarnation.read),
                            ("replaced_binding", binding_id), ("ack", Registration.read), ("put", Attempt.read),
                            ("claim", Claim.read)):
            if value[name] is not None:
                value[name] = parse(value[name])
        result = cls(**value)
        if result.custody_digest is None and any((result.ack, result.put, result.claim)):
            raise ValueError("Publication evidence lacks a pinned custody slot")
        if result.stamp is None:
            if result.proposed is None or any((result.ack, result.put, result.claim, result.conflict)):
                raise ValueError("Publication evidence has no incarnation")
        elif result.stamp.number > result.high:
            raise ValueError("Publication incarnation exceeds the reservation")
        if result.proposed and (result.proposed.number != result.high
                                or (result.stamp and result.stamp.number >= result.high)):
            raise ValueError("Invalid publication reservation")
        max_number = (result.high - 1 if result.proposed else result.high) if result.stamp else 0
        ack, put, claim = result.ack, result.put, result.claim
        if any(item and (item.publication is None or item.publication.controller_generation > max_number)
               for item in (ack, put)):
            raise ValueError("Publication evidence exceeds the reservation")
        if put and put.binding_id is None:
            put.first_payload()
            if claim or (ack and not put.matches(ack)):
                raise ValueError("Mismatched initial publication")
        elif put:
            if not ack or (put.binding_id, put.public_key, put.key_version) != (ack.binding_id, ack.public_key, ack.key_version):
                raise ValueError("Publication attempt changed its key or binding")
            if not claim and not put.matches(ack) and put.publication.pair <= ack.publication.pair:
                raise ValueError("Publication attempt did not advance its predecessor")
        if claim:
            expected = claim.expected
            if (not ack or claim.controller_generation > max_number
                    or (expected.binding_id, expected.public_key, expected.key_version)
                    != (ack.binding_id, ack.public_key, ack.key_version)):
                raise ValueError("Invalid journaled publication claim")
            if put and not (expected.publication.pair < put.publication.pair < (claim.controller_generation, 1)):
                raise ValueError("Publication attempt did not precede the claim")
            if ack not in (expected, claim.result()) and not (put and put.matches(ack)):
                raise ValueError("Publication acknowledgment did not follow the claim predecessor")
        return result


def _path(database: Path | None = None) -> Path:
    return (get_sqlite_state_path() if database is None else database).with_name("browser-publication.json")


def _journal_path(database: Path | None = None) -> Path:
    return _path(database).with_name("browser-publication-v2.json")


def registration_lock(*, timeout_seconds: float = 10) -> MigrationFileLock:
    return MigrationFileLock(get_state_dir() / "browser-channel-registration.lock", timeout_seconds=timeout_seconds)


def _attempt_path(scope) -> Path:
    epoch = scope[2]
    if not re.fullmatch(r"[0-9a-f]{64}", epoch):
        raise ValueError("Invalid browser pairing epoch")
    return _path().with_name(f"browser-publication-{epoch}.pending")


def _exists(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _restore_path(database):
    return database.with_name(f"{database.name}.browser-restore")


def note_restore(database: Path) -> None:
    """Invalidate existing publication continuity before replacing its SQLite image."""
    if any(_exists(path) for path in (_path(database), _journal_path(database), database.with_name("browser-channel-key.json"))):
        write_atomic(_restore_path(database), secrets.token_hex(16), require_directory_sync=True)


def _restore_stamp():
    try:
        stamp = read_snapshot(_restore_path(get_sqlite_state_path()), encoding="ascii")
    except FileNotFoundError:
        return None
    if not lifecycle.valid_id(stamp):
        raise ValueError("Invalid browser publication restore marker")
    return stamp


def _document(path):
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or (os.name != "nt" and stat.S_IMODE(info.st_mode) != 0o600):
            raise ValueError("Invalid browser publication journal file")
        with open_snapshot(path) as handle:
            if not os.path.samestat(info, os.fstat(handle.fileno())):
                raise ValueError("Browser publication journal changed while opening")
            encoded = handle.read(_MAX_JOURNAL_BYTES + 1)
    except FileNotFoundError:
        return None
    if len(encoded) > _MAX_JOURNAL_BYTES:
        raise ValueError("Browser publication journal exceeds its size limit")
    value = json.loads(encoded, object_pairs_hook=_unique_fields)
    if not isinstance(value, dict):
        raise ValueError("Invalid browser publication journal")
    return value


def _legacy(value):
    if value is None:
        return None
    if (value.keys() != Legacy.__dataclass_fields__.keys() or not isinstance(value["scope"], list)
            or len(value["scope"]) != 3 or not all(isinstance(part, str) and part for part in value["scope"])
            or not lifecycle.valid_id(value["incarnation"])
            or (value["restore"] is not None and not lifecycle.valid_id(value["restore"]))
            or value["phase"] not in ("ready", "blocked", "repaired")):
        raise ValueError("Invalid legacy browser publication checkpoint")
    _ = sequence(value["number"])
    if value["account_binding"] is not None:
        binding_id(value["account_binding"])
    value["scope"] = tuple(value["scope"])
    return Legacy(**value)


def _unique_fields(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("Duplicate publication fields")
    return result


def _digest(document):
    raw = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("ascii")
    return hashlib.sha256(raw).hexdigest()


def _blocked(journal, document):
    # v1 treats incarnation as an opaque 32-character ID. Bind it to the
    # entire journal, including changes within the same Controller lifetime.
    stamp = journal.stamp or journal.proposed
    binding = journal.ack.binding_id if journal.ack else journal.replaced_binding
    return Legacy(stamp.decision.scope, journal.high, _digest(document)[:32], journal.restore, "blocked", binding)


def _read(*, staged=False, pending=False) -> Journal | Legacy | None:
    witness = _legacy(_document(_path()))
    document = _document(_journal_path())
    if document is None:
        return witness
    if (witness is None or witness.phase != "blocked" or type(document.get("version")) is not int
            or document["version"] != 2):
        raise ValueError("Missing or invalid browser publication witness")
    prepare = document.pop("prepare", None)
    journal = Journal.read({k: v for k, v in document.items() if k != "version"})
    if prepare is not None:
        # Only a preparation can name the previous witness. A committed
        # document must never accept a rollback to that witness.
        if (not isinstance(prepare, dict) or prepare.keys() != {"previous", "checksum"}
                or prepare["checksum"] != _digest([prepare["previous"], document])
                or not isinstance(prepare["previous"], str) or not re.fullmatch(r"[0-9a-f]{64}", prepare["previous"])):
            raise ValueError("Invalid browser publication preparation")
        if not (staged or (pending and (journal.put or journal.claim))):
            raise ValueError("Unconfirmed browser publication preparation")
        if prepare["previous"] == _digest(asdict(witness)):
            return journal
    if witness != _blocked(journal, document):
        raise ValueError("Browser publication files disagree")
    return journal


def _write_witness(witness):
    write_atomic(_path(), json.dumps(asdict(witness), separators=(",", ":")), require_directory_sync=True)


def store(journal: Journal) -> Journal:
    # Fence an old reader before installing any v2 evidence. For updates,
    # preserve the intent in a preparation before changing the witness. The
    # final strict write removes the temporary predecessor before any send.
    witness = _legacy(_document(_path()))
    if _exists(_journal_path()):
        _read(staged=True)  # Never overwrite unrelated files, even during recovery.
    document = {"version": 2, **asdict(journal)}
    blocked = _blocked(journal, document)
    if witness is not None and witness != blocked:
        if witness.phase != "blocked":
            witness = replace(witness, phase="blocked")
            _write_witness(witness)
        previous = _digest(asdict(witness))
        prepare = {"previous": previous, "checksum": _digest([previous, document])}
        write_atomic(_journal_path(), json.dumps({**document, "prepare": prepare}, separators=(",", ":")),
                     require_directory_sync=True)
    # A previous witness replacement may have failed its directory sync.
    _write_witness(blocked)
    write_atomic(_journal_path(), json.dumps(document, separators=(",", ":")), require_directory_sync=True)
    return journal


def _has_v2(db):
    return db.scalar(select(state_meta.c.key).where(state_meta.c.key == _V2_MARKER)) is not None


def _checkpoint_failed(db, scope):
    return db.scalar(select(state_meta.c.key).where(
        state_meta.c.key == _FAILED_CHECKPOINT_PREFIX + scope[2],
    )) is not None


def _same_pairing_allowed(db, stamp, decision):
    if stamp.decision == decision:
        return not lifecycle.is_retired(db, decision.scope)
    return lifecycle.publication_predecessor(db, decision, decision.scope) == stamp.decision


def _confirmed_stage(journal):
    proposed = journal.proposed
    if journal.stamp and journal.stamp.decision.scope[2] != proposed.decision.scope[2]:
        old_binding = journal.ack.binding_id if journal.ack else journal.replaced_binding
        return Journal(proposed, journal.restore, journal.high, replaced_binding=old_binding)
    return replace(journal, stamp=proposed, proposed=None)


def _replace_pairing(db, scope, target):
    return (scope[1] != target[1] and scope[2] != target[2]
            and lifecycle.is_retired(db, scope))


def _legacy_matches_prior(journal: Legacy, prior) -> bool:
    return prior is not None and (journal.number, journal.incarnation) == (prior["number"], prior["incarnation"])


def _aligned_journal(journal: Journal, prior) -> Journal | None:
    """Interpret both crash boundaries without changing the durable reservation."""
    if journal.proposed is not None:
        if journal.proposed.matches(prior):
            journal = _confirmed_stage(journal)
        elif (journal.stamp is None and prior is None) or (journal.stamp and journal.stamp.matches(prior)):
            journal = replace(journal, proposed=None)  # Skip its already reserved number.
        else:
            return None
    elif journal.stamp is None or not journal.stamp.matches(prior):
        return None
    return journal


def _recover_local(db, prior, decision, *, existing_key, scope):
    restore = _restore_stamp()
    journal = _read(staged=True)
    has_v2 = _has_v2(db)
    if has_v2 and not isinstance(journal, Journal):
        return None
    if isinstance(journal, Journal) and prior is not None and not has_v2:
        # The first migration may have staged a legacy replacement before
        # committing the v2 marker and proposed Controller together.
        if journal.proposed is None or journal.stamp is None or not journal.stamp.matches(prior):
            return None
    if _checkpoint_failed(db, scope) or _exists(_attempt_path(scope)):
        return None
    if journal is None:
        return Journal(None, restore, 0) if prior is None and not existing_key and restore is None else None
    if restore != journal.restore:
        return None
    if isinstance(journal, Legacy):
        if (journal.phase == "blocked" and journal.account_binding is None and journal.scope == scope
                and prior is None and not has_v2 and not existing_key):
            # The very first start was cut off between the witness and the first journal. No Controller was admitted and no
            # key was made, and nothing is sent before both: the account knows of no publication. Skip the reserved number.
            return Journal(None, restore, journal.number)
        # A released boolean marker/receipt has no fingerprint. Only a proven
        # retirement to a new epoch can start over with legacy state.
        if not _legacy_matches_prior(journal, prior) or not _replace_pairing(db, journal.scope, scope):
            return None
        stamp = Incarnation(lifecycle.Transition(prior["decision"], "on", journal.scope),
                            prior["number"], prior["incarnation"])
        return Journal(stamp, restore, max(prior["number"], journal.number), replaced_binding=journal.account_binding)
    journal = _aligned_journal(journal, prior)
    if journal is None:
        return None
    stamp = journal.stamp
    if stamp is None:
        return journal if not existing_key else None
    if _replace_pairing(db, stamp.decision.scope, scope):
        return journal  # Explicitly replaced binding: reset only after SQLite commits.
    if decision is None or decision.scope[::2] != scope[::2]:
        return None
    return journal if _same_pairing_allowed(db, stamp, decision) else None


def reserve(db, prior, decision, *, existing_key: bool) -> Journal | None:
    """Stage, but do not admit any network activity until the SQLite commit."""
    try:
        current = _recover_local(db, prior, decision, existing_key=existing_key, scope=decision.scope)
    except (ValueError, RecursionError):
        return None  # Never overwrite damaged evidence or treat it as a new installation.
    if current is None:
        return None
    number = max(current.high, prior["number"] if prior else 0) + 1
    if number > MAX_SEQUENCE:
        raise ValueError("Browser Controller sequence exhausted")
    proposed = Incarnation(decision, number, secrets.token_hex(16))
    reservation = store(replace(current, proposed=proposed, high=number))
    if not _has_v2(db):
        lifecycle._write_meta(db, _V2_MARKER, True)
    return reservation


def finalize(reservation: Journal) -> None:
    if _read() != reservation:
        raise ValueError("Browser publication reservation changed before finalization")
    store(_confirmed_stage(reservation))


def require(lifetime, *, db=None) -> Journal:
    try:
        current = _read(pending=True)
        if (isinstance(current, Journal) and current.proposed is None and not current.conflict
                and current.stamp == Incarnation(lifetime.decision, lifetime.number, lifetime.incarnation)
                and current.restore == _restore_stamp()
                and not _exists(_attempt_path(lifetime.scope))
                and (db is None or (_has_v2(db) and not _checkpoint_failed(db, lifetime.scope)))):
            return current
    except (OSError, ValueError, RecursionError):
        pass
    raise MobileError(PAIRING_REQUIRED, 503)


def requires_pairing(db, scope):
    """Assess the requested scope before an owner can persist On, without settling evidence."""
    from vibe.browser_channel_identity import custody_intact

    try:
        decision = lifecycle.read(db)
        if decision is not None and decision.phase == "off":
            decision = lifecycle.publication_predecessor(db, decision, scope)
        prior = lifecycle.controller_record(db)
        recovered = _recover_local(db, prior, decision, scope=scope,
                                   existing_key=_exists(get_state_dir() / "browser-channel-key.json"))
        if recovered is None:
            return True
        if recovered.stamp is not None and _replace_pairing(db, recovered.stamp.decision.scope, scope):
            recovered = Journal(None, recovered.restore, recovered.high)  # Preview the new epoch, never inherit custody.
        return recovered.conflict or not custody_intact(db, recovered, scope[2])
    except (OSError, ValueError, RecursionError, MobileError):
        return True


def verifying_pairing(scope):
    """The current Controller is still proving ownership of its generation."""
    try:
        current = _read()
        return (isinstance(current, Journal) and current.stamp is not None and current.stamp.decision.scope == scope
                and (current.proposed is not None or current.ack is None or current.put is not None or current.claim is not None
                     or current.ack.publication.controller_generation != current.high))
    except (OSError, ValueError, RecursionError):
        return False
