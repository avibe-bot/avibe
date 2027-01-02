"""CRUD + resolve + grants + audit over the vault tables.

Data layer for Vaults, sibling to ``storage/messages_service.py`` etc.: functions take
a SQLAlchemy ``Connection`` and never open their own engine. This module owns the
metadata invariants around stored envelopes, approval requests, grants, and audit
rows so future vault behavior lands here rather than in callers.

Secret values and key material never live here. Standard-tier values are sealed by
``avault`` before this layer stores them. Protected-tier values arrive already
encrypted by the browser; this layer only stores the opaque ciphertext + wrap
metadata. Grants persist metadata only; protected delivery material is owned by
the resident avault agent, not by Python.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shlex
import threading
import uuid
from collections.abc import Iterable
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache, wraps
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import and_, case, func, or_, select, tuple_
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError, OperationalError

from storage import vault_crypto, vault_sources, vault_webauthn
from storage import (
    messages_service,
    rooms,
    vault_arbitrary,
    vault_bitcoin,
    vault_hd,
    vault_passkey_change as rotation,
    vault_policy,
    vault_protected_hd,
    vault_setup,
    vault_signatures,
    vault_solana,
    vault_standard_reveal,
    vault_standard_upgrade,
)
from storage.lock import LockHolderState, MigrationFileLock, probe_lock_holder, remove_unheld_lock
from storage.models import (
    agent_sessions,
    scopes,
    state_meta,
    vault_audit,
    vault_audit_access_snapshots,
    vault_auth_factors,
    vault_grants,
    vault_operation_challenges,
    vault_requests,
    vault_secrets,
    vault_standard_upgrade_staged,
    vault_temporary_lifetimes,
    message_deliveries,
    messages,
    session_turns,
)
from storage.vault_addresses import derive_addresses
from storage.vault_crypto import Sealed
from storage.vault_temporary import MAX_TEMPORARY_MINUTES, MIN_TEMPORARY_MINUTES

_TEMPORARY_PROVISION_TYPE = "temporary_provision"
_PROVISION_TYPES = ("provision", _TEMPORARY_PROVISION_TYPE)
_TEMPORARY_FIELDS_MARKER = "temporary_v1"

logger = logging.getLogger(__name__)

SKILL_TAG_PREFIX = "skill:"
VAULT_SETTINGS_META_KEY = "vault_settings"
PASSKEY_SETTINGS_KEY = "vault.settings.v1"
WAL_CLEANUP_OWED_META_KEY = "vault.wal_cleanup_owed.v1"
WAL_CLEANUP_GENERATION_META_KEY = "vault.wal_cleanup_generation.v1"
PROTECTED_VAULT_ESTABLISHMENT_LOCK_META_KEY = "vault_protected_establishment_lock"
WEBAUTHN_USER_HANDLE_META_KEY = "vault.webauthn_user_handle.v1"
WEBAUTHN_USER_HANDLE_BYTES = 32
_WEBAUTHN_USER_NAME_DOMAIN = b"avibe:vault:webauthn-user-name:v1:"
DEFAULT_UNLOCK_WINDOW_SECONDS = 600
UNLOCK_WINDOW_OPTIONS_SECONDS = (300, 600, 1800)
GRANT_DURATION_ONE_TIME = "one-time"
ONE_TIME_GRANT_TTL_SECONDS = 60
DEFAULT_GRANT_TTL_SECONDS = 300
GRANT_TTL_OPTIONS_SECONDS = (300, 1800, 3600)
# What older builds accept in `last_grant_ttl` besides 300 and one-time, and the key that holds the
# real remembered choice now (see _stored_vault_settings).
LEGACY_MAX_GRANT_TTL_SECONDS = 900
LAST_GRANT_DURATION_KEY = "last_grant_duration"
GRANT_DURATION_ERROR = "grant duration must be one-time, " + ", ".join(
    str(ttl) for ttl in GRANT_TTL_OPTIONS_SECONDS[:-1]
) + f", or {GRANT_TTL_OPTIONS_SECONDS[-1]} seconds"
LAST_GRANT_TTL_OPTIONS = (GRANT_DURATION_ONE_TIME, *GRANT_TTL_OPTIONS_SECONDS)
DEFAULT_AUTHZ_CHALLENGE_TTL_SECONDS = 120
# A first-time setup opens a browser Passkey ceremony before the root/factor POST. Keep that
# registration proof alive for the whole setup flow without changing fresh-UV authorization windows.
FIRST_SETUP_REGISTRATION_TTL_SECONDS = 30 * 60
DEFAULT_REQUEST_TTL_SECONDS = 30 * 60
DEFAULT_PROVISION_REQUEST_TTL_SECONDS = 7 * 24 * 60 * 60
AUTH_FACTOR_REGISTRATION_AUTHZ_OPERATION = "authorize_webauthn_factor_registration"
GRANT_PURPOSES = {"run", "fetch", "inject", "totp"}
VALID_FIELD_TYPES = frozenset({"secret", "totp"})
SUPPORTED_SIGNATURE_SCHEMES = {
    "ecdsa-secp256k1-recoverable",
    "ecdsa-secp256k1-der",
    "schnorr-secp256k1-bip340",
    "schnorr-secp256k1-bip341-keypath",
    vault_solana.SCHEME,
}
REQUEST_AUDIENCE_AGENT = "agent"
REQUEST_AUDIENCE_UI = "ui"
REQUEST_AUDIENCES = {REQUEST_AUDIENCE_AGENT, REQUEST_AUDIENCE_UI}
_AUDIT_ACCESS_SNAPSHOT_KEY = "_resource_access_snapshot"
_REMOTE_AUDIT_MIN_BATCH_SIZE = 25
_REMOTE_AUDIT_MAX_BATCH_SIZE = 200
PROVISION_SPEC_FORBIDDEN_KEYS = {
    "value",
    "sealed",
    "envelope",
    "blind_box",
    "ciphertext",
    "nonce",
    "wrap_meta",
    "private_key",
    "secret",
}
PROVISION_SPEC_ALLOWED_KEYS = {
    "kind",
    "protection",
    "description",
    "tags",
    "policy",
    "links",
    "fields",
    "default_field",
    "field_types",
    "generate",
}
PROVISION_FIELD_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
MAX_SECRET_FIELDS = 128
MAX_PROTECTED_SECRET_FIELDS = 128


def max_fields_for_protection(protection: str | None) -> int:
    """Return the per-secret field cap (128 for both Standard and Protected secrets)."""
    return MAX_PROTECTED_SECRET_FIELDS if str(protection or "").strip().lower() == "protected" else MAX_SECRET_FIELDS
PROVISION_SPEC_ALLOWED_POLICY_KEYS = {"allowed_hosts", "auth"}
PROVISION_SPEC_ALLOWED_AUTH_KEYS = {"type", "name"}
FETCH_AUTH_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
FETCH_AUTH_QUERY_NAME_RE = re.compile(r"^[A-Za-z0-9._~-]+$")
FORBIDDEN_FETCH_AUTH_HEADER_NAMES = frozenset({"host"})
_UNSET = object()


@dataclass(frozen=True)
class DeliveryIdentity:
    """Value-free pre-handoff identity retained for post-delivery bookkeeping."""

    secret_id: str
    name: str
    field: str
    access_snapshot: dict[str, Any] | None
    expires_at: str | None = None
    provision_request_id: str | None = None


@dataclass(frozen=True)
class CapturedDelivery:
    """One coherent opaque envelope and its non-secret authorization evidence."""

    envelope: Sealed | vault_sources.SourceInput
    identity: DeliveryIdentity
    metadata: dict[str, Any]


@dataclass(frozen=True)
class GrantApproval:
    grant_id: str
    members: list[str]
    session_id: str | None
    source_selector: dict[str, Any]
    purpose: str
    one_shot: bool
    ttl_cap_seconds: int


@dataclass(frozen=True)
class RequestGrantOption:
    grant_id: str
    members: list[str]
    source_selector: dict[str, Any]
    purpose: str
    one_shot: bool
    ttl_cap_seconds: int


@dataclass(frozen=True)
class GrantReadiness:
    active: bool
    persisted_agent_ready: bool
    runtime_agent_ready: bool
    standard_ready: bool
    delivery_ready: bool
    delivery_status: str


@dataclass(frozen=True)
class CardHydrationPolicy:
    audience: str
    include_protected_unlock_material: bool


class VaultServiceError(Exception):
    """Base class for vault data-layer errors."""


class SourceError(VaultServiceError):
    """Project only known codes and a bounded retry hint, never provider text."""

    def __init__(self, code: str, retry_after_secs: int | None = None, *, operation: str = "", entry_name: str = ""):
        from vibe.i18n import t

        self.code = code if code in vault_sources.CODES else "failed"
        self.retry_after_secs = retry_after_secs if type(retry_after_secs) is int and 0 <= retry_after_secs <= 2**31 - 1 else None
        self.message_args = {}
        key = self.code
        if key == "limit" and self.retry_after_secs is not None:
            key = "limit_time"
            self.message_args["time"] = (datetime.now() + timedelta(seconds=self.retry_after_secs)).strftime("%H:%M")
        elif key == "token_refused" and operation != "source.connect":
            key = "revoked"
        elif key == "too_large" and operation in {"source.list", "source.status"}:
            key = "list_too_large"
        elif key == "wrong_kind" and operation == "totp":
            key = "not_totp"
        elif key == "wrong_kind" and operation in {"run", "fetch", "deliver.run", "deliver.fetch"}:
            key = "use_totp"
        elif key == "not_to_file" and entry_name:
            self.message_args["entry_name"] = entry_name
        self.message_key = "vault.onepassword." + key
        message = t(self.message_key, "en", **self.message_args)
        super().__init__(f"{entry_name}: {message}" if entry_name else message)


class InvalidSecretNameError(VaultServiceError):
    pass


class SecretExistsError(VaultServiceError):
    pass


class InvalidFieldNameError(VaultServiceError):
    pass


class FieldExistsError(VaultServiceError):
    pass


class FieldNotFoundError(VaultServiceError):
    pass


class TooManyFieldsError(VaultServiceError):
    pass


class FieldsNotSupportedError(VaultServiceError):
    pass


class FieldsCorruptError(VaultServiceError):
    pass


class RecordMismatchError(VaultServiceError):
    pass


class SecretConflictError(VaultServiceError):
    pass


class SecretNameCaseConflictError(VaultServiceError):
    def __init__(self, name: str, existing_name: str):
        self.name = name
        self.existing_name = existing_name
        super().__init__(f"secret name {name!r} conflicts with existing name {existing_name!r}")


class SecretNotFoundError(VaultServiceError):
    pass


class SecretExpiredError(VaultServiceError):
    code = "secret_expired"

    def __init__(self, name: str, secret_id: str | None = None):
        super().__init__(f"temporary secret '{name}' expired")
        self.secret_id = secret_id


class TemporarySecretImmutableError(VaultServiceError):
    code = "temporary_secret_immutable"


class TemporarySecretDeliveryError(VaultServiceError):
    code = "temporary_secret_delivery_forbidden"


class TemporarySecretReleaseError(VaultServiceError):
    code = "temporary_secret_release_forbidden"


class VaultSecretAccessError(VaultServiceError):
    """Raised when the current caller cannot use a Vault secret."""


class RequestNotFoundError(VaultServiceError):
    pass


class InvalidRequestError(VaultServiceError):
    pass


class SigningPolicyDowngradeUnavailableError(InvalidRequestError):
    """Metadata alone cannot lower ask-before-signing."""


class VaultPasskeyChangeError(VaultServiceError):
    def __init__(self, reason: str, status: int = 409):
        super().__init__(reason)
        self.reason = reason
        self.status = status


class VaultPasskeyResetError(VaultServiceError):
    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


class SigningPolicyError(VaultServiceError):
    """Stable public failure contract for the dedicated policy ceremony."""

    def __init__(self, code: str, message: str, *, status: int = 409):
        super().__init__(message)
        self.code = f"vault_policy_{code}"
        self.status = status


class StandardRevealError(VaultServiceError):
    """Stable public failure contract for Standard-tier owner view & copy."""

    def __init__(self, code: str, message: str, *, status: int = 409):
        super().__init__(message)
        self.code = f"vault_standard_reveal_{code}"
        self.status = status


class StandardUpgradeError(VaultServiceError):
    """Stable public failure contract for Standard-to-Protected conversion."""

    def __init__(self, code: str, message: str, *, status: int = 409):
        super().__init__(message)
        self.code = f"vault_standard_upgrade_{code}"
        self.status = status


class InvalidSigningKeyError(InvalidRequestError):
    pass


class ProtectedBitcoinUnsupportedError(InvalidSigningKeyError):
    code = "protected_bitcoin_unsupported"


class ProtectedArbitraryUnsupportedError(InvalidSigningKeyError):
    code = "protected_arbitrary_unsupported"


class ProtectedBitcoinTypeMismatchError(InvalidSigningKeyError):
    code = "protected_bitcoin_type_mismatch"


class ProtectedBitcoinCohortChangedError(InvalidSigningKeyError):
    code = "protected_bitcoin_cohort_changed"


class InvalidHdWalletError(InvalidSigningKeyError):
    code = "invalid_hd_wallet"


class HdBitcoinTypesStateChangedError(InvalidRequestError):
    code = "hd_bitcoin_types_state_changed"


class HdBitcoinTypesIntegrityError(InvalidRequestError):
    code = "hd_bitcoin_types_integrity_failed"


class InvalidSigningContextError(InvalidRequestError):
    pass


class InvalidSignInputError(InvalidRequestError):
    """The request carries the wrong signing input for its scheme."""


class ProtectedSolanaUnsupportedError(InvalidRequestError):
    """Protected Solana signing waits for a sandbox that can show the transaction."""


class UnsupportedProtectionError(VaultServiceError):
    """A caller attempted the wrong delivery path for a protection tier."""


class KeypairNotValueDeliverableError(VaultServiceError):
    """A signing key was requested through a value-delivery path."""


class InvalidGrantError(VaultServiceError):
    pass


class GrantNotFoundError(VaultServiceError):
    pass


class GrantNotActiveError(VaultServiceError):
    pass


class NotGrantableError(VaultServiceError):
    pass


class VaultAlreadyInitializedError(VaultServiceError):
    pass


class SecretNotProtectedError(VaultServiceError):
    pass


class ProtectedAuthRequiredError(VaultServiceError):
    pass


class ProtectedAuthzSetupRequiredError(VaultServiceError):
    pass


class InvalidProtectedAuthzError(VaultServiceError):
    pass


class VaultGrantRuntimeCache:
    """Process-local grant delivery readiness tracker.

    This intentionally stores no DEKs, plaintext, or browser-unwrapped key material.
    The resident avault agent owns the actual DEK cache; this cache only remembers
    which persisted grant rows should be deliverable through that agent process.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._members_by_grant: dict[str, set[str]] = {}
        self._expires_at_by_grant: dict[str, datetime] = {}
        self._timers_by_grant: dict[str, threading.Timer] = {}

    def put(self, grant_id: str, members: list[str] | set[str], *, expires_at: str | None = None) -> None:
        expires_at_dt = _parse_iso_datetime(expires_at)
        with self._lock:
            self._drop_locked(grant_id)
            if expires_at_dt is not None and expires_at_dt <= datetime.now(timezone.utc):
                return
            self._members_by_grant[grant_id] = set(members)
            if expires_at_dt is not None:
                self._expires_at_by_grant[grant_id] = expires_at_dt
                delay = max(0.0, (expires_at_dt - datetime.now(timezone.utc)).total_seconds())
                timer = threading.Timer(delay, self.drop, args=(grant_id,))
                timer.daemon = True
                self._timers_by_grant[grant_id] = timer
                timer.start()

    def has(self, grant_id: str, secret_name: str) -> bool:
        with self._lock:
            self._drop_if_expired_locked(grant_id)
            return secret_name in self._members_by_grant.get(grant_id, set())

    def get(self, grant_id: str, secret_name: str) -> str | None:
        """No Python-owned protected key material is available from this cache."""
        with self._lock:
            self._drop_if_expired_locked(grant_id)
            return None

    def covered_names(self, grant_id: str) -> list[str]:
        with self._lock:
            self._drop_if_expired_locked(grant_id)
            return sorted(self._members_by_grant.get(grant_id, set()))

    def drop(self, grant_id: str) -> None:
        with self._lock:
            self._drop_locked(grant_id)

    def clear(self) -> None:
        with self._lock:
            for timer in self._timers_by_grant.values():
                timer.cancel()
            self._members_by_grant.clear()
            self._expires_at_by_grant.clear()
            self._timers_by_grant.clear()

    def _drop_locked(self, grant_id: str) -> None:
        self._members_by_grant.pop(grant_id, None)
        self._expires_at_by_grant.pop(grant_id, None)
        timer = self._timers_by_grant.pop(grant_id, None)
        if timer is not None:
            timer.cancel()

    def _drop_if_expired_locked(self, grant_id: str) -> None:
        expires_at = self._expires_at_by_grant.get(grant_id)
        if expires_at is not None and expires_at <= datetime.now(timezone.utc):
            self._drop_locked(grant_id)


GRANT_RUNTIME_CACHE = VaultGrantRuntimeCache()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _request_expiry(ttl_seconds: int = DEFAULT_REQUEST_TTL_SECONDS) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)).isoformat()


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _next_updated_at(previous: str | None = None) -> str:
    current = datetime.now(timezone.utc)
    previous_dt = _parse_iso_datetime(previous)
    if previous_dt is not None and current <= previous_dt:
        current = previous_dt + timedelta(microseconds=1)
    return current.isoformat()


def _id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _default_vault_settings() -> dict[str, Any]:
    return {
        "unlock_window_seconds": DEFAULT_UNLOCK_WINDOW_SECONDS,
        "strict_approvals": False,
        "last_grant_ttl": DEFAULT_GRANT_TTL_SECONDS,
    }


def _normalize_unlock_window_seconds(value: Any) -> int:
    try:
        seconds = int(value)
    except (TypeError, ValueError) as exc:
        raise VaultServiceError("unlock_window_seconds must be one of 300, 600, or 1800") from exc
    if seconds not in UNLOCK_WINDOW_OPTIONS_SECONDS:
        raise VaultServiceError("unlock_window_seconds must be one of 300, 600, or 1800")
    return seconds


def normalize_grant_duration(
    value: Any | None,
    *,
    default: Any | None = None,
    one_shot: bool = False,
) -> dict[str, Any]:
    """Validate a requested grant duration.

    An explicit ``value`` must be one of today's options. A ``default`` (a remembered choice or a
    card's default, neither chosen now) is read tolerantly: a retired (15 minutes) or unknown value
    becomes the 5-minute default, never a longer one or an error. A ``one_shot`` approval is always
    one-time: the agent gets a single delivery, so a timed request for it is answered with one-time.
    """
    if one_shot:
        return {
            "last_grant_ttl": GRANT_DURATION_ONE_TIME,
            "ttl_seconds": ONE_TIME_GRANT_TTL_SECONDS,
            "one_shot": True,
        }
    if value is None:
        try:
            return normalize_grant_duration(DEFAULT_GRANT_TTL_SECONDS if default is None else default)
        except InvalidGrantError:
            return normalize_grant_duration(DEFAULT_GRANT_TTL_SECONDS)
    raw = value
    if isinstance(raw, str):
        normalized = raw.strip().lower().replace("_", "-")
        if normalized == GRANT_DURATION_ONE_TIME:
            return {
                "last_grant_ttl": GRANT_DURATION_ONE_TIME,
                "ttl_seconds": ONE_TIME_GRANT_TTL_SECONDS,
                "one_shot": True,
            }
        try:
            raw = int(normalized)
        except ValueError as exc:
            raise InvalidGrantError(GRANT_DURATION_ERROR) from exc
    try:
        ttl = int(raw)
    except (TypeError, ValueError) as exc:
        raise InvalidGrantError(GRANT_DURATION_ERROR) from exc
    if ttl not in GRANT_TTL_OPTIONS_SECONDS:
        raise InvalidGrantError(GRANT_DURATION_ERROR)
    return {"last_grant_ttl": ttl, "ttl_seconds": ttl, "one_shot": False}


def _normalize_last_grant_ttl(value: Any) -> str | int:
    return normalize_grant_duration(value)["last_grant_ttl"]


def _normalize_strict_approvals(value: Any) -> bool:
    if type(value) is not bool:
        raise VaultServiceError("strict_approvals must be a boolean")
    return value


def _legacy_copy_of(choice: str | int) -> str | int:
    """The value kept under ``last_grant_ttl`` for a choice, which every older build reads."""
    return choice if choice in (GRANT_DURATION_ONE_TIME, DEFAULT_GRANT_TTL_SECONDS) else LEGACY_MAX_GRANT_TTL_SECONDS


def _valid_stored_choice(value: Any) -> str | int | None:
    if value is None:
        return None
    try:
        return normalize_grant_duration(value)["last_grant_ttl"]
    except InvalidGrantError:
        return None


def _stored_last_grant_choice(raw: dict[str, Any]) -> str | int:
    """The remembered choice from a stored settings object, read tolerantly.

    ``last_grant_duration`` is the choice and ``last_grant_ttl`` its copy for older builds. When an older
    build changed the copy and left the choice behind, the copy is newer, so the choice only counts
    while the copy still matches it. A value that is retired (15 minutes) or unknown reads as the
    5-minute default: it only seeds the card, which the approver confirms, and never becomes a
    longer grant by itself.
    """
    choice = _valid_stored_choice(raw.get(LAST_GRANT_DURATION_KEY))
    legacy = raw.get("last_grant_ttl")
    if choice is not None and (legacy is None or legacy == _legacy_copy_of(choice)):
        return choice
    return _valid_stored_choice(legacy) or DEFAULT_GRANT_TTL_SECONDS


def _normalize_vault_settings(raw: Any) -> dict[str, Any]:
    settings = _default_vault_settings()
    if isinstance(raw, dict):
        if "unlock_window_seconds" in raw:
            settings["unlock_window_seconds"] = _normalize_unlock_window_seconds(raw["unlock_window_seconds"])
        if "strict_approvals" in raw:
            settings["strict_approvals"] = _normalize_strict_approvals(raw["strict_approvals"])
        settings["last_grant_ttl"] = _stored_last_grant_choice(raw)
    return settings


def _stored_vault_settings(settings: dict[str, Any]) -> dict[str, Any]:
    """The settings as stored: the new choice under its own key, and under ``last_grant_ttl`` a value
    every older build still reads (they refuse any other), so a rollback never leaves the settings
    unreadable. The 30-minute and 1-hour choices keep the 15-minute value there."""
    choice = settings["last_grant_ttl"]
    return {**settings, "last_grant_ttl": _legacy_copy_of(choice), LAST_GRANT_DURATION_KEY: choice}


def get_vault_settings(conn: Connection) -> dict[str, Any]:
    raw = conn.execute(
        select(state_meta.c.value_json).where(state_meta.c.key == VAULT_SETTINGS_META_KEY)
    ).scalar_one_or_none()
    return _normalize_vault_settings(_loads(raw))


@contextmanager
def _secure_delete(conn: Connection):
    # INSERTs and metadata-only updates can move adjacent records during a
    # B-tree split. Secure the write from the start, not just the final DELETE:
    # SQLite cannot reach already freed copies retroactively at cutover.
    previous = conn.exec_driver_sql("PRAGMA secure_delete").scalar_one()
    if previous == 1:
        yield
        return
    conn.exec_driver_sql("PRAGMA secure_delete = ON")
    try:
        yield
    finally:
        # SQLite spells its third mode FAST, not a numeric boolean.
        try:
            conn.exec_driver_sql("PRAGMA secure_delete = FAST" if previous == 2 else "PRAGMA secure_delete = OFF")
        except Exception:
            conn.invalidate()
            raise


def _secure_vault_write(operation):
    """Scope secure deletion to a Vault operation, never to the pooled connection."""
    @wraps(operation)
    def guarded(conn: Connection, *args, **kwargs):
        with _secure_delete(conn):
            return operation(conn, *args, **kwargs)

    return guarded


@_secure_vault_write
def save_vault_settings(conn: Connection, payload: dict[str, Any], *, user_context: Any = None) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise VaultServiceError("vault settings payload must be an object")
    # Instance-wide protection is management-only; approvers may still remember a grant TTL.
    # Check the whole payload before writing so mixed updates cannot partially succeed.
    if "unlock_window_seconds" in payload or "strict_approvals" in payload:
        context = resolve_resource_access_context(user_context)
        if not context.can_manage_instance:
            raise VaultSecretAccessError("Vault settings access is not permitted.")
    if "single_key_notice_dismissed" in payload:
        require_instance_owner_access(user_context=user_context)
        if not isinstance(payload["single_key_notice_dismissed"], bool):
            raise VaultServiceError("invalid single_key_notice_dismissed")
        _reserve_vault_setup(conn)
    current = get_vault_settings(conn)
    updates: dict[str, Any] = {}
    if "unlock_window_seconds" in payload:
        updates["unlock_window_seconds"] = _normalize_unlock_window_seconds(payload["unlock_window_seconds"])
    if "strict_approvals" in payload:
        updates["strict_approvals"] = _normalize_strict_approvals(payload["strict_approvals"])
    if "last_grant_ttl" in payload:
        updates["last_grant_ttl"] = _normalize_last_grant_ttl(payload["last_grant_ttl"])
    if "single_key_notice_dismissed" in payload:
        value = {**_passkey_settings(conn), "single_key_notice_dismissed": payload["single_key_notice_dismissed"]}
        _save_rotation_meta(conn, PASSKEY_SETTINGS_KEY, value)
        if not updates:
            return current
    next_settings = {**current, **updates}
    value_json = json.dumps(_stored_vault_settings(next_settings), sort_keys=True)
    now = _now()
    stmt = sqlite_insert(state_meta).values(
        key=VAULT_SETTINGS_META_KEY,
        value_json=value_json,
        updated_at=now,
    )
    conn.execute(
        stmt.on_conflict_do_update(
            index_elements=[state_meta.c.key],
            set_={
                "value_json": value_json,
                "updated_at": now,
            },
        )
    )
    return next_settings


def vault_session_policy(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    normalized = _normalize_vault_settings(settings or {})
    return {
        "windowSeconds": normalized["unlock_window_seconds"],
        "strictApprovals": normalized["strict_approvals"],
        "parentValueSealAllowed": True,
    }


def _secret_name_case_key(name: str) -> str:
    # Secret names are ASCII shell identifiers, so SQL lower() and Python lower()
    # have the same case-folding behavior for the enforced domain.
    return name.lower()


def _find_secret_name_case_insensitive(conn: Connection, name: str) -> str | None:
    return conn.execute(
        select(vault_secrets.c.name)
        .where(func.lower(vault_secrets.c.name) == _secret_name_case_key(name))
        .limit(1)
    ).scalar_one_or_none()


def _find_pending_provision_name_case_insensitive(conn: Connection, name: str) -> str | None:
    _expire_pending_requests(conn, provision_name=name)
    return conn.execute(
        select(vault_requests.c.secret_name)
        .where(
            vault_requests.c.request_type.in_(_PROVISION_TYPES),
            vault_requests.c.status == "pending",
            func.lower(vault_requests.c.secret_name) == _secret_name_case_key(name),
        )
        .order_by(vault_requests.c.created_at.desc(), vault_requests.c.id.desc())
        .limit(1)
    ).scalar_one_or_none()


def _preflight_secret_create_name(
    conn: Connection,
    *,
    name: str,
    provision_request_id: str | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    existing_name = _find_secret_name_case_insensitive(conn, name)
    if existing_name and vault_sources.relinquish(conn, name):
        existing_name = None
    existing_secret = existing_name == name
    if existing_name is not None and existing_name != name:
        raise SecretNameCaseConflictError(name, existing_name)
    provision_row: dict[str, Any] | None = None
    if provision_request_id:
        provision_row = _load_request_row(conn, provision_request_id)
        if provision_row.get("request_type") not in _PROVISION_TYPES:
            raise InvalidRequestError("secret create must complete a provision request")
        if provision_row.get("secret_name") != name:
            raise InvalidRequestError("provision request secret name does not match")
        if provision_row.get("status") == "expired":
            raise InvalidRequestError("provision request has expired")
        if provision_row.get("status") == "fulfilled" and existing_secret:
            raise SecretExistsError(name)
        if provision_row.get("status") != "pending":
            raise InvalidRequestError("provision request is not pending")
    pending_name = _find_pending_provision_name_case_insensitive(conn, name)
    if pending_name is not None and pending_name != name:
        raise SecretNameCaseConflictError(name, pending_name)
    pending_temporary = _pending_temporary_request_id(conn, name)
    if pending_temporary is not None and pending_temporary != provision_request_id:
        raise InvalidRequestError("temporary secret must be saved through its request")
    if existing_secret:
        raise SecretExistsError(name)
    return provision_row, bool(existing_secret)


def _pending_temporary_request_id(conn: Connection, name: str) -> str | None:
    return conn.execute(select(vault_requests.c.id).where(
        vault_requests.c.secret_name == name,
        vault_requests.c.request_type == _TEMPORARY_PROVISION_TYPE,
        vault_requests.c.status == "pending",
    ).limit(1)).scalar_one_or_none()


def is_temporary_provision(conn: Connection, request_id: str) -> bool:
    return conn.execute(select(vault_requests.c.request_type).where(
        vault_requests.c.id == request_id,
    )).scalar_one_or_none() == _TEMPORARY_PROVISION_TYPE


def _requested_temporary_minutes(row: dict[str, Any]) -> int:
    delivery = _loads(row.get("delivery"))
    minutes = delivery.get("temporary_minutes") if isinstance(delivery, dict) else None
    if type(minutes) is not int or not MIN_TEMPORARY_MINUTES <= minutes <= MAX_TEMPORARY_MINUTES:
        raise InvalidRequestError("temporary request has invalid lifetime")
    return minutes


def preflight_secret_create(
    conn: Connection,
    *,
    name: str,
    provision_request_id: str | None = None,
) -> None:
    """Validate name/request conflicts before a caller performs expensive sealing."""

    if not vault_crypto.is_valid_secret_name(name):
        raise InvalidSecretNameError(name)
    _preflight_secret_create_name(conn, name=name, provision_request_id=provision_request_id)


def _loads(raw: str | None) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def read_wal_cleanup_owed(conn: Connection, *, for_update: bool = False) -> dict | None:
    # Legacy sqlite3 does not BEGIN on SELECT. Serialize read/modify/write
    # across controller and UI, including first insert and once-only warnings.
    if for_update and not conn.connection.driver_connection.in_transaction:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
    raw = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == WAL_CLEANUP_OWED_META_KEY))
    try:
        state = _loads(raw)
    except RecursionError:
        return None
    if not isinstance(state, dict) or type(state.get("v")) is not int or state["v"] != 1:
        return None
    if type(state.get("generation")) is not int or state["generation"] < 1:
        return None
    names = state.get("secrets")
    if not isinstance(names, list) or (not names and state.get("passkey") is not True) or not all(
        isinstance(n, str) and vault_crypto.is_valid_secret_name(n) for n in names
    ):
        return None
    if type(state.get("attempt_count")) is not int or state["attempt_count"] < 0:
        return None
    if not all(isinstance(state.get(k), bool) for k in ("last_busy", "warned_at_24h")):
        return None
    # Never forward unvalidated metadata strings into logs or operator output.
    for key in ("owed_since", "last_attempt_at"):
        value = state.get(key)
        if key == "last_attempt_at" and value is None:
            state[key] = None
            continue
        try:
            parsed = _parse_iso_datetime(value) if isinstance(value, str) else None
        except OverflowError:
            return None
        if parsed is None:
            return None
        state[key] = parsed.isoformat()
    state["secrets"] = list(dict.fromkeys(names))
    return state


@_secure_vault_write
def _save_wal_cleanup_meta(conn: Connection, key: str, value: dict | int) -> None:
    values = {"value_json": json.dumps(value), "updated_at": _now()}
    stmt = sqlite_insert(state_meta).values(key=key, **values)
    conn.execute(stmt.on_conflict_do_update(index_elements=[state_meta.c.key], set_=values))


def mark_wal_cleanup_owed(conn: Connection, secret_name: str | None, *, now: datetime | None = None) -> dict:
    """A passkey cutover (None) needs a checkpoint even in an empty Vault."""
    state = read_wal_cleanup_owed(conn, for_update=True)
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    if state is None:
        # Keep the counter across full clears: another checkpoint can still be
        # in flight when the next debt record is created, even for the same name.
        last = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == WAL_CLEANUP_GENERATION_META_KEY))
        generation = 0 if last is None else _loads(last)
        if type(generation) is not int or generation < 0:
            raise VaultServiceError("Invalid Vault WAL cleanup generation")
        state = {
            "v": 1, "generation": generation, "secrets": [], "owed_since": stamp,
            "attempt_count": 0, "warned_at_24h": False,
        }
    state["generation"] += 1
    _save_wal_cleanup_meta(conn, WAL_CLEANUP_GENERATION_META_KEY, state["generation"])
    if secret_name is None:
        state["passkey"] = True
    elif secret_name not in state["secrets"]:
        state["secrets"].append(secret_name)
    state.update(last_busy=True, last_attempt_at=stamp)
    _save_wal_cleanup_meta(conn, WAL_CLEANUP_OWED_META_KEY, state)
    return state


def record_wal_cleanup_attempt(
    conn: Connection, *, busy: bool, now: datetime | None = None,
) -> tuple[dict | None, bool]:
    state = read_wal_cleanup_owed(conn, for_update=True)
    if not state:
        return None, False
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    state["attempt_count"] += 1
    state.update(last_attempt_at=current.isoformat(), last_busy=busy)
    age = current - datetime.fromisoformat(state["owed_since"])
    should_warn = not state["warned_at_24h"] and age >= timedelta(days=1)
    if should_warn:
        state["warned_at_24h"] = True
    _save_wal_cleanup_meta(conn, WAL_CLEANUP_OWED_META_KEY, state)
    return state, should_warn


@_secure_vault_write
def clear_wal_cleanup_owed(conn: Connection, *, secret_names: Iterable[str] | None = None) -> list[str]:
    state = read_wal_cleanup_owed(conn, for_update=True)
    if not state:
        return []
    names = state["secrets"]
    verified = set(names if secret_names is None else secret_names)
    cleared = [n for n in names if n in verified]
    if state.pop("passkey", False) or cleared:
        state["secrets"] = [n for n in names if n not in verified]
        if state["secrets"]:
            _save_wal_cleanup_meta(conn, WAL_CLEANUP_OWED_META_KEY, state)
        else:
            conn.execute(state_meta.delete().where(state_meta.c.key == WAL_CLEANUP_OWED_META_KEY))
    return cleared


def wal_cleanup_owed_diagnostics(conn: Connection, *, now: datetime | None = None) -> dict:
    state = read_wal_cleanup_owed(conn) or {}
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    since = state.get("owed_since")
    return {
        "pending": bool(state),
        "secret_count": len(state.get("secrets", [])),
        "owed_since": since,
        "age_seconds": max(0, int((current - datetime.fromisoformat(since)).total_seconds())) if since else None,
        "attempt_count": state.get("attempt_count", 0),
        "last_attempt_at": state.get("last_attempt_at"),
        "last_busy": state.get("last_busy"),
    }


def _public_meta(raw: str | None) -> dict[str, Any]:
    payload = _loads(raw)
    return payload if isinstance(payload, dict) else {}


def _validate_field_name(name: Any, *, field: str = "field") -> str:
    if not isinstance(name, str) or not PROVISION_FIELD_NAME_RE.fullmatch(name):
        raise InvalidFieldNameError(f"{field} must match ^[a-z][a-z0-9_]{{0,63}}$")
    return name


def _default_field_name(row: dict[str, Any] | None = None, value: Any = None) -> str:
    if row is not None and row.get("kind") == "keypair":
        return "value"
    candidate = value
    if candidate is None and row is not None:
        candidate = _public_meta(row.get("public_meta")).get("default_field")
    try:
        return _validate_field_name(candidate or "value", field="default_field")
    except InvalidFieldNameError:
        return "value"


@lru_cache(maxsize=512)
def _warn_corrupt_fields(name: str, secret_id: str, updated_at: str) -> None:
    """Bounded warning cache: repeated reads of one damaged revision stay quiet."""
    logger.warning("Vault secret %s has corrupt fields; extra records and field mutations are unavailable", name)


def _extra_field_rows(row: dict[str, Any] | None, *, strict: bool = False) -> list[dict[str, Any]]:
    """Read the complete optional section, never a lossy partial projection.

    Default-record reads remain available when extras are corrupt. Any caller
    that writes fields or needs an extra record must fail closed instead.
    """
    raw_fields = row.get("fields") if row else None
    if row and _is_temporary(row):
        raw_fields = _temporary_metadata(row).get("fields")
    if raw_fields is None:
        return []
    try:
        raw = json.loads(raw_fields)
        if not isinstance(raw, list) or len(raw) >= MAX_SECRET_FIELDS:
            raise ValueError("invalid field array")
        seen = {_default_field_name(row)}
        if row.get("kind") == "keypair" and raw:
            raise ValueError("keypair has extra fields")
        for item in raw:
            if not isinstance(item, dict):
                raise ValueError("invalid field entry")
            name = _validate_field_name(item.get("name"))
            if name in seen:
                raise ValueError("duplicate field label")
            if not all(isinstance(item.get(key), str) and item[key] for key in ("ciphertext", "nonce", "wrap_meta", "created_at", "updated_at")):
                raise ValueError("incomplete field envelope")
            seen.add(name)
        return [dict(item) for item in raw]
    except (TypeError, ValueError, InvalidFieldNameError):
        # Neither malformed serialized values nor exception details are safe to log.
        _warn_corrupt_fields(str(row.get("name") or ""), str(row.get("id") or ""), str(row.get("updated_at") or ""))
        if strict:
            raise FieldsCorruptError(f"secret {row.get('name')!r} has corrupt fields; existing data was preserved") from None
        return []


def secret_field_names(row: dict[str, Any]) -> list[str]:
    if vault_sources.is_source(row):
        return [e["field"] for e in vault_sources.entries(row)]
    return [_default_field_name(row), *[str(item["name"]) for item in _extra_field_rows(row, strict=False)]]


def record_name_for_field(secret_name: str, field_name: str, *, default_field: str = "value") -> str:
    return secret_name if field_name == default_field else f"{secret_name}.{field_name}"


def _record_entries(row: dict[str, Any], *, strict: bool = False) -> list[dict[str, Any]]:
    if vault_sources.is_source(row):
        return vault_sources.entries(row, strict=strict)
    default_field = _default_field_name(row)
    entries = [
        {
            "name": row["name"],
            "field": default_field,
            "envelope": _row_sealed(row),
            "kind": row.get("kind"),
            "protection": row.get("protection"),
        }
    ]
    for field in _extra_field_rows(row, strict=strict):
        entries.append(
            {
                "name": record_name_for_field(str(row["name"]), str(field["name"]), default_field=default_field),
                "field": str(field["name"]),
                "envelope": Sealed(
                    ciphertext=field["ciphertext"], nonce=field["nonce"], wrap_meta=field["wrap_meta"]
                ),
                "kind": row.get("kind"),
                "protection": row.get("protection"),
            }
        )
    return entries


def _check_file_delivery(row: dict[str, Any], mode: str | None) -> None:
    # After ACL checks, before even enumerating fields: an uncached or code-only
    # reference must reject the whole file, not disappear from a bulk selection.
    if mode == "inject" and vault_sources.is_source(row):
        raise SourceError("not_to_file", entry_name=row["name"])


def _resolve_record_ref(
    conn: Connection, ref: str, *, user_context: Any = None, delivery_mode: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    raw = str(ref or "").strip()
    parts = raw.split(".", 1)
    secret_name = parts[0]
    if not vault_crypto.is_valid_secret_name(secret_name):
        raise InvalidSecretNameError(secret_name)
    try:
        row = require_secret_access(conn, secret_name, user_context=user_context)
    except SecretNotFoundError:
        if delivery_mode in {"run", "fetch"} and _latest_delete_was_expiry(conn, secret_name, user_context):
            raise SecretExpiredError(secret_name) from None
        raise
    if delivery_mode is not None:
        _check_temporary_delivery(row, delivery_mode)
    field_ref = parts[1] if len(parts) == 2 else None
    if vault_sources.is_source(row):
        _check_file_delivery(row, delivery_mode)
        if delivery_mode in {"envelope", "reveal"}:
            raise SourceError("wrong_kind")
        selected = _public_meta(row["public_meta"]).get("default_field") if field_ref is None else _validate_field_name(field_ref)
        for entry in vault_sources.entries(row, strict=True):
            if entry["field"] == selected:
                if delivery_mode in {"run", "fetch", "totp"} and (
                    (field_type_for(row, selected) == "totp") != (delivery_mode == "totp")
                ):
                    raise SourceError("wrong_kind", operation=delivery_mode)
                return row, entry
        raise FieldNotFoundError(f"{secret_name}; fields: {', '.join(secret_field_names(row))}")
    default_field = _default_field_name(row)
    if field_ref is not None and row.get("kind") == "keypair":
        raise FieldsNotSupportedError(f"{secret_name} does not support fields")
    if field_ref is None or field_ref == default_field:
        field_name = default_field
    else:
        _validate_field_name(field_ref)
        if field_ref not in {str(item["name"]) for item in _extra_field_rows(row, strict=True)}:
            raise FieldNotFoundError(f"field {field_ref!r} not found on {secret_name}; fields: {', '.join(secret_field_names(row))}")
        field_name = field_ref
    entry = next(item for item in _record_entries(row) if item["field"] == field_name)
    if delivery_mode == "fetch" and field_type_for(row, field_name) == "totp":
        raise InvalidRequestError(
            f"field '{secret_name}.{field_name}' is a TOTP 2FA secret and cannot be delivered via vault fetch; use 'vibe vault totp' instead"
        )
    return row, entry


def validate_field_name(value: Any, *, field: str = "field") -> str:
    return _validate_field_name(value, field=field)


def validate_field_type(value: Any, *, field: str = "field_type") -> str:
    if not isinstance(value, str):
        raise InvalidRequestError(f"{field} must be a string ('secret' or 'totp')")
    normalized = value.strip().lower()
    if normalized not in VALID_FIELD_TYPES:
        raise InvalidRequestError(f"{field} must be 'secret' or 'totp'")
    return normalized


def _normalize_field_types(raw: Any, *, allowed_fields: set[str]) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise InvalidRequestError("field_types must be an object mapping field names to 'secret' or 'totp'")
    normalized: dict[str, str] = {}
    for raw_field, raw_type in raw.items():
        field_name = _validate_field_name(raw_field, field="field_types key")
        if field_name not in allowed_fields:
            raise FieldNotFoundError(f"field_types references unknown field {field_name!r}")
        field_type = validate_field_type(raw_type, field=f"field_types[{field_name!r}]")
        if field_type != "secret":
            normalized[field_name] = field_type
    return normalized


def _field_types_from_meta(public_meta: dict[str, Any], *, allowed_fields: set[str] | None = None) -> dict[str, str]:
    raw = public_meta.get("field_types")
    if not isinstance(raw, dict):
        return {}
    result: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or value != "totp":
            continue
        if allowed_fields is not None and key not in allowed_fields:
            continue
        result[key] = "totp"
    return result


def field_type_for(row_or_meta: dict[str, Any], field_name: str) -> str:
    if isinstance(row_or_meta.get("field_types"), dict):
        return "totp" if row_or_meta["field_types"].get(field_name) == "totp" else "secret"
    public_meta = _public_meta(row_or_meta.get("public_meta"))
    return "totp" if _field_types_from_meta(public_meta).get(field_name) == "totp" else "secret"


def _set_field_type(public_meta: dict[str, Any], field_name: str, field_type: str) -> None:
    existing = _field_types_from_meta(public_meta)
    if field_type == "totp":
        existing[field_name] = "totp"
    else:
        existing.pop(field_name, None)
    if existing:
        public_meta["field_types"] = existing
    else:
        public_meta.pop("field_types", None)


def _move_field_type(public_meta: dict[str, Any], old: str, new: str) -> None:
    if old == new:
        return
    existing = _field_types_from_meta(public_meta)
    if old in existing:
        existing[new] = existing.pop(old)
        public_meta["field_types"] = existing


def _clear_field_type(public_meta: dict[str, Any], field_name: str) -> None:
    existing = _field_types_from_meta(public_meta)
    if field_name in existing:
        existing.pop(field_name, None)
        if existing:
            public_meta["field_types"] = existing
        else:
            public_meta.pop("field_types", None)


def resolve_totp_record_ref(
    conn: Connection,
    ref: str,
    *,
    user_context: Any = None,
    delivery_mode: str = "totp",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Resolve `NAME` or `NAME.field` strictly to a field marked `field_type == 'totp'`."""
    raw = str(ref or "").strip()
    parts = raw.split(".")
    if not raw or len(parts) > 2 or not vault_crypto.is_valid_secret_name(parts[0]):
        raise InvalidSecretNameError(ref)
    secret_name = parts[0]
    field_ref = parts[1] if len(parts) == 2 else None
    if field_ref is not None:
        row, entry = _resolve_record_ref(conn, raw, user_context=user_context, delivery_mode=delivery_mode)
        _reject_keypair_value_delivery(row, secret_name)
        field_name = str(entry["field"])
        if field_type_for(row, field_name) != "totp":
            raise InvalidRequestError(f"field '{secret_name}.{field_name}' is not configured as a TOTP field")
        return row, entry
    row = require_secret_access(conn, secret_name, user_context=user_context)
    if delivery_mode is not None:
        _check_temporary_delivery(row, delivery_mode)
    _reject_keypair_value_delivery(row, secret_name)
    entries = _record_entries(row, strict=True)
    totp_entries = [entry for entry in entries if field_type_for(row, str(entry["field"])) == "totp"]
    if not totp_entries:
        if vault_sources.is_source(row):
            raise SourceError("wrong_kind", operation="totp")
        raise InvalidRequestError(f"secret '{secret_name}' has no TOTP field")
    if len(totp_entries) > 1:
        names = ", ".join(str(item["field"]) for item in totp_entries)
        raise InvalidRequestError(
            f"secret '{secret_name}' has multiple TOTP fields ({names}); specify {secret_name}.<field>"
        )
    return row, totp_entries[0]


def secret_record_names(secret: dict[str, Any]) -> list[str]:
    name = str(secret.get("name") or "")
    default_field = str(secret.get("default_field") or _default_field_name(secret))
    raw_fields = secret.get("fields")
    fields = raw_fields if isinstance(raw_fields, list) else [default_field]
    result = [name]
    for raw_field in fields:
        field = str(raw_field)
        if field != default_field:
            result.append(f"{name}.{field}")
    return result


def scoped_protected_record_names(
    secret: dict[str, Any],
    *,
    purpose: str,
    source_selector: dict[str, Any] | None = None,
) -> list[str]:
    """Return the protected record names eligible for DEK release under this grant.

    For `purpose == "totp"`, restrict release strictly to the requested TOTP
    record(s) named in `source_selector["env"]` so sibling fields on a
    multi-field secret (e.g. `password`) never have their DEKs released to
    resident `avault`.
    """
    secret_name = str(secret.get("name") or "")
    if isinstance(secret.get("fields"), list):
        default_field = str(secret.get("default_field") or _default_field_name(secret))
        raw_fields = [str(f) for f in secret["fields"]]
        all_records = secret_record_names(secret)
        record_field_pairs = [
            (secret_name if f == default_field else f"{secret_name}.{f}", f)
            for f in raw_fields
        ]
    else:
        default_field = _default_field_name(secret)
        entries = _record_entries(secret)
        all_records = [str(entry["name"]) for entry in entries]
        record_field_pairs = [(str(entry["name"]), str(entry["field"])) for entry in entries]
    if purpose != "totp":
        return all_records
    if not isinstance(source_selector, dict):
        return []
    env_specs = source_selector.get("env")
    if not isinstance(env_specs, list) or not env_specs:
        return []
    allowed = {
        rec_name
        for rec_name, fname in record_field_pairs
        if field_type_for(secret, fname) == "totp"
    }
    selected: list[str] = []
    for raw_spec in env_specs:
        if not isinstance(raw_spec, str):
            continue
        spec = raw_spec.split("=", 1)[-1].strip()
        if not spec:
            continue
        if spec == secret_name or spec == f"{secret_name}.{default_field}":
            canonical = secret_name
        else:
            canonical = spec
        if canonical in allowed and canonical not in selected:
            selected.append(canonical)
    return selected


def get_secret_record_meta(
    conn: Connection, ref: str, *, user_context: Any = None, delivery_mode: str | None = None,
    include_temporary_binding: bool = False,
) -> dict[str, Any]:
    row, entry = _resolve_record_ref(conn, ref, user_context=user_context, delivery_mode=delivery_mode)
    payload = _meta_payload(row)
    if include_temporary_binding and _is_temporary(row):
        payload["temporary_request_id"] = row["temporary_request_id"]
    payload["record_name"] = str(entry["name"])
    payload["field"] = str(entry["field"])
    payload["field_type"] = field_type_for(row, str(entry["field"]))
    return payload


def require_secret_management(conn: Connection, name: str, *, user_context: Any = None) -> dict[str, Any]:
    return _require_editable(_require_secret_resource_management(
        conn, _require_row(conn, name), resolve_resource_access_context(user_context),
    ))


def _require_editable(row: dict[str, Any], *, metadata_only: bool = False) -> dict[str, Any]:
    if not metadata_only:
        vault_sources.require_local(row)
    if _is_temporary(row):
        raise TemporarySecretImmutableError(f"temporary secret '{row['name']}' cannot be edited")
    return row


def _reject_provision_spec_secret_fields(value: Any, *, path: str = "spec") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key) in PROVISION_SPEC_FORBIDDEN_KEYS:
                raise VaultServiceError(f"{path}.{key} is not allowed in vault request spec")
            _reject_provision_spec_secret_fields(item, path=f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _reject_provision_spec_secret_fields(item, path=f"{path}[{index}]")


def _string_list(value: Any, *, field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise VaultServiceError(f"{field} must be an array of strings")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise VaultServiceError(f"{field} must be an array of strings")
        stripped = item.strip()
        if stripped:
            out.append(stripped)
    return out


def _normalize_tag(value: str, *, field: str = "tag") -> str:
    tag = value.strip()
    if not tag:
        raise VaultServiceError(f"{field} must be a non-empty string")
    if any(ch.isspace() for ch in tag):
        raise VaultServiceError(f"{field} must not contain whitespace")
    return tag


def skill_tag(skill: str) -> str:
    skill_name = _normalize_tag(skill, field="skill")
    if skill_name.startswith(SKILL_TAG_PREFIX):
        return skill_name
    return f"{SKILL_TAG_PREFIX}{skill_name}"


def _normalize_tags(tags: list[str] | None) -> list[str]:
    return list(dict.fromkeys(_normalize_tag(tag) for tag in (tags or []) if isinstance(tag, str) and tag.strip()))


def _row_tags(row: dict[str, Any]) -> list[str]:
    raw = _loads(row.get("tags")) or []
    if not isinstance(raw, list):
        return []
    return [str(tag) for tag in raw if isinstance(tag, str) and tag]


def _normalize_allowed_host(value: str, *, field: str) -> str:
    raw = value.strip().lower()
    if not raw:
        raise VaultServiceError(f"{field} must contain non-empty host strings")
    leading_dot = raw.startswith(".")
    hostish = raw[1:] if leading_dot else raw
    if "://" in hostish:
        host = urlsplit(hostish).hostname or ""
    elif hostish.startswith("[") or "/" in hostish or "?" in hostish or "#" in hostish or hostish.count(":") == 1:
        host = urlsplit(f"//{hostish}").hostname or ""
    else:
        host = hostish
    if not host or any(ch.isspace() for ch in host) or "/" in host or "*" in host:
        raise VaultServiceError(f"{field} entries must be hostnames, URLs, or host:port values")
    return f".{host}" if leading_dot else host


def _allowed_host_list(value: Any, *, field: str) -> list[str]:
    return list(dict.fromkeys(_normalize_allowed_host(item, field=field) for item in _string_list(value, field=field)))


def _optional_string(value: Any, *, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise VaultServiceError(f"{field} must be a string")
    stripped = value.strip()
    return stripped or None


def _validate_fetch_auth_name(auth_type: str, auth_name: str, *, field: str) -> None:
    if auth_type == "header":
        if auth_name.strip().lower() in FORBIDDEN_FETCH_AUTH_HEADER_NAMES:
            raise VaultServiceError(f"{field} cannot be {auth_name!r}")
        if not FETCH_AUTH_HEADER_NAME_RE.fullmatch(auth_name):
            raise VaultServiceError(f"{field} must be a valid HTTP header name")
    elif auth_type == "query" and not FETCH_AUTH_QUERY_NAME_RE.fullmatch(auth_name):
        raise VaultServiceError(f"{field} must be a valid query parameter name")


def _normalize_fetch_policy(policy: Any, *, field: str = "policy", allowed_extra_keys: set[str] | None = None) -> dict[str, Any]:
    if policy is None:
        return {}
    if not isinstance(policy, dict):
        raise VaultServiceError(f"{field} must be an object")
    extra_policy_keys = set(policy) - PROVISION_SPEC_ALLOWED_POLICY_KEYS - (allowed_extra_keys or set())
    if extra_policy_keys:
        raise VaultServiceError(f"unsupported {field} fields: {', '.join(sorted(extra_policy_keys))}")
    normalized_policy: dict[str, Any] = {}
    allowed_hosts = _allowed_host_list(policy.get("allowed_hosts"), field=f"{field}.allowed_hosts") if "allowed_hosts" in policy else []
    if allowed_hosts:
        normalized_policy["allowed_hosts"] = allowed_hosts
    auth = policy.get("auth")
    if auth is not None:
        if not isinstance(auth, dict):
            raise VaultServiceError(f"{field}.auth must be an object")
        extra_auth_keys = set(auth) - PROVISION_SPEC_ALLOWED_AUTH_KEYS
        if extra_auth_keys:
            raise VaultServiceError(f"unsupported {field}.auth fields: {', '.join(sorted(extra_auth_keys))}")
        raw_auth_type = auth.get("type") or "bearer"
        if not isinstance(raw_auth_type, str):
            raise VaultServiceError(f"{field}.auth.type must be a string")
        auth_type = raw_auth_type.strip().lower()
        if auth_type not in {"bearer", "header", "query"}:
            raise VaultServiceError(f"{field}.auth.type must be bearer, header, or query")
        normalized_auth: dict[str, Any] = {"type": auth_type}
        auth_name = _optional_string(auth.get("name"), field=f"{field}.auth.name") if "name" in auth else None
        if auth_type in {"header", "query"}:
            if not auth_name:
                raise VaultServiceError(f"{field}.auth.name is required for header/query auth")
            _validate_fetch_auth_name(auth_type, auth_name, field=f"{field}.auth.name")
            normalized_auth["name"] = auth_name
        elif auth_name:
            normalized_auth["name"] = auth_name
        normalized_policy["auth"] = normalized_auth
    return normalized_policy


def _stored_fetch_policy_visible_snapshot(policy: dict[str, Any]) -> dict[str, Any]:
    """Best-effort comparable view of persisted fetch policy.

    Older or hand-edited rows may contain auth names that the current write path
    rejects. Do not normalize the old value here; edits must still be able to
    replace an unsafe legacy policy with a valid one.
    """

    snapshot: dict[str, Any] = {}
    allowed_hosts = policy.get("allowed_hosts")
    if allowed_hosts:
        snapshot["allowed_hosts"] = allowed_hosts
    auth = policy.get("auth")
    if auth is not None:
        snapshot["auth"] = auth
    return snapshot


# Password characters a generator recipe may ask for (the browser generator's PASSWORD_LENGTH).
GENERATE_PASSWORD_LENGTH = (8, 100)


def normalize_generate_recipe(recipe: Any) -> dict[str, Any]:
    """Validate a value-free generation hint; this never generates or saves a value."""
    if not isinstance(recipe, dict):
        raise VaultServiceError("generate must be an object")
    recipe_type = recipe.get("type")
    if not isinstance(recipe_type, str) or recipe_type not in {"password", "hex", "base64"}:
        raise VaultServiceError("generate.type must be 'password', 'hex', or 'base64'")
    allowed = {"type", "field"} | (
        {"length", "digits", "symbols", "no_lookalikes"} if recipe_type == "password" else {"bytes"}
    )
    if set(recipe) - allowed:
        raise VaultServiceError("unsupported options for generate.type")
    normalized: dict[str, Any] = {"type": recipe_type}
    if recipe_type == "password":
        length = recipe.get("length", 24)
        low, high = GENERATE_PASSWORD_LENGTH
        if type(length) is not int or not low <= length <= high:
            raise VaultServiceError(f"generate.length must be an integer from {low} to {high}")
        normalized["length"] = length
        for key, default in (("digits", True), ("symbols", True), ("no_lookalikes", False)):
            value = recipe.get(key, default)
            if type(value) is not bool:
                raise VaultServiceError(f"generate.{key} must be a boolean")
            normalized[key] = value
    else:
        count = recipe.get("bytes", 32)
        if type(count) is not int or not 16 <= count <= 64:
            raise VaultServiceError("generate.bytes must be an integer from 16 to 64")
        normalized["bytes"] = count
    if "field" in recipe:
        normalized["field"] = _validate_field_name(recipe["field"], field="generate.field")
    return normalized


def normalize_provision_spec(spec: Any) -> dict[str, Any]:
    """Return non-secret creation hints for a provision request.

    The request spec is agent-provided metadata only. It can pre-fill the browser
    form and propose skill links, but it must never carry plaintext or sealed
    value material.
    """

    if spec is None:
        return {}
    if not isinstance(spec, dict):
        raise VaultServiceError("vault request spec must be a JSON object")
    _reject_provision_spec_secret_fields(spec)
    extra_keys = set(spec) - PROVISION_SPEC_ALLOWED_KEYS
    if extra_keys:
        raise VaultServiceError(f"unsupported vault request spec fields: {', '.join(sorted(extra_keys))}")

    normalized: dict[str, Any] = {}
    kind = spec.get("kind")
    if kind is not None:
        if not isinstance(kind, str):
            raise VaultServiceError("spec.kind must be a string")
        kind = kind.strip().lower()
        if kind != "static":
            raise VaultServiceError("spec.kind currently supports only 'static' for provision requests")
        normalized["kind"] = kind

    protection = spec.get("protection")
    if protection is not None:
        if not isinstance(protection, str):
            raise VaultServiceError("spec.protection must be a string")
        protection = protection.strip().lower()
        if protection not in {"standard", "protected"}:
            raise VaultServiceError("spec.protection must be 'standard' or 'protected'")
        normalized["protection"] = protection

    description = _optional_string(spec.get("description"), field="spec.description") if "description" in spec else None
    if description:
        normalized["description"] = description

    tags = _string_list(spec.get("tags"), field="spec.tags") if "tags" in spec else []
    tags = _normalize_tags(tags)

    if "fields" in spec:
        raw_fields = spec.get("fields")
        if not isinstance(raw_fields, list):
            raise VaultServiceError("spec.fields must be an array of field names")
        fields = [_validate_field_name(item, field="spec.fields") for item in raw_fields]
        if len(fields) != len(set(fields)):
            raise VaultServiceError("spec.fields must contain unique field names")
        if not fields:
            raise VaultServiceError("spec.fields must contain at least one field")
        spec_max_fields = max_fields_for_protection(normalized.get("protection"))
        if len(fields) > spec_max_fields:
            raise TooManyFieldsError(f"a vault secret can have at most {spec_max_fields} fields")
        normalized["fields"] = fields
        default_field = spec.get("default_field", fields[0])
        default_field = _validate_field_name(default_field, field="spec.default_field")
        if default_field not in fields:
            raise VaultServiceError("spec.default_field must be one of spec.fields")
        normalized["default_field"] = default_field
        if "field_types" in spec:
            normalized_field_types = _normalize_field_types(spec.get("field_types"), allowed_fields=set(fields))
            if normalized_field_types:
                normalized["field_types"] = normalized_field_types
    elif "default_field" in spec:
        raise VaultServiceError("spec.default_field requires spec.fields")
    elif "field_types" in spec:
        raise VaultServiceError("spec.field_types requires spec.fields")
    if "policy" in spec:
        normalized_policy = _normalize_fetch_policy(spec.get("policy"), field="spec.policy")
        if normalized_policy:
            normalized["policy"] = normalized_policy

    links = spec.get("links")
    if links is not None:
        if not isinstance(links, dict):
            raise VaultServiceError("spec.links must be an object")
        extra_link_keys = set(links) - {"skills"}
        if extra_link_keys:
            raise VaultServiceError(f"unsupported spec.links fields: {', '.join(sorted(extra_link_keys))}")
        skills = _string_list(links.get("skills"), field="spec.links.skills") if "skills" in links else []
        if skills:
            normalized_skills = list(dict.fromkeys(_normalize_tag(skill, field="spec.links.skills") for skill in skills))
            tags = list(dict.fromkeys([*tags, *(skill_tag(skill) for skill in normalized_skills)]))
            normalized["links"] = {"skills": normalized_skills}

    if "generate" in spec:
        normalized["generate"] = normalize_generate_recipe(spec["generate"])

    if tags:
        normalized["tags"] = tags

    return normalized


def _generated_metadata(row: dict[str, Any]) -> list[dict[str, Any]]:
    from storage.vault_generation import generated_metadata

    return generated_metadata(row)


def _clear_generated_field(meta: dict[str, Any], field: str) -> None:
    from storage.vault_generation import clear_generated_field

    clear_generated_field(meta, field)


def _move_generated_field(meta: dict[str, Any], old: str, new: str) -> None:
    from storage.vault_generation import move_generated_field

    move_generated_field(meta, old, new)


def _meta_payload(row: dict[str, Any], *, cleanup_names: set[str] | None = None) -> dict[str, Any]:
    """Masked, value-free metadata for a secret row."""
    public_meta = _public_meta(row.get("public_meta"))
    kind = row.get("kind")
    protection = row.get("protection")
    payload = {
        **_field_metadata(row),
        "tags": _row_tags(row),
        "kind": kind,
        "protection": protection,
        "signer_kind": row.get("signer_kind"),
        "source": row.get("source"),
        "access_grantable": _secret_agent_access_grantable(row),
        "per_use_sign": _secret_agent_per_use_signable(row),
        "description": public_meta.get("description"),
        # Policy is non-secret (allowed hosts, auth scheme name) — safe to surface.
        "policy": _loads(row.get("policy")) or {},
        "last_used_at": row.get("last_used_at"),
        "use_count": row.get("use_count"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }
    if protection == "protected" and cleanup_names and row["name"] in cleanup_names:
        payload["wal_cleanup_pending"] = True
    if _is_temporary(row):
        payload.update(temporary=True, expires_at=row["temporary_expires_at"])
    generated = _generated_metadata(row)
    if generated:
        payload["generated"] = generated
    pubkey_pin = public_meta.get("avault_pubkey_pin")
    if isinstance(pubkey_pin, dict):
        payload["avault_pubkey_pin"] = {
            key: value
            for key, value in pubkey_pin.items()
            if key in {"public_key", "fingerprint", "attested_at", "attestation"}
        }
    if row.get("signer_kind") == vault_hd.SIGNER_KIND:
        payload["account_limit"] = vault_hd.ACCOUNT_LIMIT
        try:
            payload["accounts"] = _hd_public_accounts(row)
            if public_meta.get("bitcoin_profile") == vault_hd.BITCOIN_PROFILE:
                payload["bitcoin_profile"] = vault_hd.BITCOIN_PROFILE
        except ValueError:
            # Corrupt/unknown metadata must not hide a row or prevent deletion.
            payload["accounts"] = []
            payload["per_use_sign"] = False
    signing_public_key = public_meta.get("signing_public_key")
    if isinstance(signing_public_key, dict):
        # Surface derived receive addresses instead of the raw public key: agents and the
        # UI identify a signing key by address, not hex. Derivation is a pure function of the
        # (public) key; a malformed/legacy key degrades to no addresses, never a hard error.
        public_key = signing_public_key.get("public_key")
        # The curve says which chain family the key belongs to. It is reported as stored,
        # so a key whose public key is damaged is still recognizable; an unknown or
        # missing curve is not guessed.
        if signing_public_key.get("curve") in {"secp256k1", vault_solana.CURVE}:
            payload["signing_curve"] = signing_public_key["curve"]
        try:
            if vault_solana.is_ed25519_key(signing_public_key):
                # An Ed25519 key is a Solana identity only, never an EVM or Bitcoin one.
                payload["signing_addresses"] = {
                    "solana": vault_solana.address(vault_solana.require_public_key(signing_public_key))
                }
            elif isinstance(public_key, str) and signing_public_key.get("curve") == "secp256k1":
                payload["signing_addresses"] = derive_addresses(public_key)
                if protection == "protected":
                    from vibe import vault_sandbox_release

                    support = vault_sandbox_release.current_support()
                    types = list(support.ordinary_input_types) if support is not None else []
                    payload["bitcoin_address_types"] = types
                    for address_type, field in (("p2pkh", "btc_legacy"), ("p2wpkh", "btc_segwit"), ("p2tr", "btc_taproot")):
                        if address_type not in types:
                            payload["signing_addresses"][field] = None
                else:
                    payload["bitcoin_address_types"] = list(vault_hd.BITCOIN_TYPES)
        except Exception:
            logger.warning("failed to derive signing addresses for secret %r", row.get("name"))
    return payload


def _has_temporary_fields(row: dict[str, Any]) -> bool:
    raw = row.get("fields")
    return isinstance(raw, str) and raw.startswith('{"temporary_v1":')


def _is_temporary(row: dict[str, Any]) -> bool:
    return row.get("temporary_request_id") is not None or _has_temporary_fields(row)


_TEMPORARY_PARENT_METADATA = ("tags", "public_meta", "policy")


def _temporary_bundle(row: dict[str, Any]) -> dict[str, Any]:
    stored = _loads(row.get("fields"))
    bundle = stored.get(_TEMPORARY_FIELDS_MARKER) if isinstance(stored, dict) else None
    return bundle if isinstance(bundle, dict) else {}


def _temporary_parent_matches(row: dict[str, Any]) -> bool:
    return (
        bool(row.get("temporary_request_id"))
        and row.get("temporary_parent_updated_at") == row.get("updated_at")
        and row.get("kind") == "static" and row.get("protection") == "standard"
        and all(row.get(key) is None for key in ("ciphertext", "nonce", "wrap_meta"))
        and _has_temporary_fields(row)
        # Released metadata writers intentionally do not advance updated_at.
        and _temporary_bundle(row).get("parent_metadata") == [row.get(key) for key in _TEMPORARY_PARENT_METADATA]
    )


def _temporary_metadata(row: dict[str, Any]) -> dict[str, Any]:
    return _temporary_bundle(row) if _temporary_parent_matches(row) else {}


def _row_sealed(row: dict[str, Any]) -> Sealed:
    vault_sources.require_local(row)
    if _is_temporary(row):
        payload = _temporary_metadata(row)
        if not all(isinstance(payload.get(key), str) and payload[key] for key in ("ciphertext", "nonce", "wrap_meta")):
            raise FieldsCorruptError(f"secret {row['name']!r} has a corrupt temporary envelope")
        row = payload
    return Sealed(ciphertext=row["ciphertext"], nonce=row["nonce"], wrap_meta=row["wrap_meta"])


def _protected_unlock_material(row: dict[str, Any]) -> dict[str, Any] | None:
    """Return the default record's opaque protected unlock material.

    This single-object shape is still used by signing and reveal cards. Grant
    options use ``_protected_unlock_material_records`` so every record is
    covered without changing this legacy surface.
    """
    if row.get("protection") != "protected":
        return None
    if row.get("kind") in (None, "static"):
        if not _secret_access_requestable(row):
            return None
    elif row.get("kind") != "keypair" or not _secret_agent_per_use_signable(row):
        return None
    return {
        "name": str(row["name"]),
        "kind": row.get("kind"),
        "envelope": {
            "ciphertext": row["ciphertext"],
            "nonce": row["nonce"],
            "wrap_meta": row["wrap_meta"],
        },
    }


def _protected_unlock_material_records(row: dict[str, Any]) -> list[dict[str, Any]]:
    if row.get("protection") != "protected":
        return []
    if row.get("kind") not in (None, "static") or not _secret_access_requestable(row):
        return []
    materials: list[dict[str, Any]] = []
    for entry in _record_entries(row):
        envelope = entry["envelope"]
        materials.append(
            {
                "name": entry["name"],
                "field": entry["field"],
                "kind": row.get("kind"),
                "envelope": {
                    "ciphertext": envelope.ciphertext,
                    "nonce": envelope.nonce,
                    "wrap_meta": envelope.wrap_meta,
                },
            }
        )
    return materials


def _member_version(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": row["name"],
        "secret_id": row.get("id"),
        "updated_at": row.get("updated_at"),
        "created_at": row.get("created_at"),
    }


def _member_version_matches(row: dict[str, Any], version: dict[str, Any]) -> bool:
    return (
        row.get("name") == version.get("name")
        and row.get("id") == version.get("secret_id")
        and row.get("updated_at") == version.get("updated_at")
    )


def _normalize_request_audience(audience: str | None) -> str:
    return audience if audience in REQUEST_AUDIENCES else REQUEST_AUDIENCE_UI


def _request_audience_from_requester(requester: Any) -> str:
    if not isinstance(requester, dict):
        return REQUEST_AUDIENCE_UI
    source = str(requester.get("source") or "").strip()
    if source in {"agent-cli", "cli"} or requester.get("backend") or requester.get("native_session_id"):
        return REQUEST_AUDIENCE_AGENT
    return REQUEST_AUDIENCE_UI


def _requester_with_authorization(conn: Connection, requester: Any, context: Any) -> Any:
    """Record the authority a request was actually made under, in the requester JSON.

    Every request passes here before it is stored, so a card stands in a topic only for who may read that topic.

    A request outlives the call that created it: it is decided later, and its
    auto-resume turn is dispatched later still. The rest of the requester object
    is descriptive provenance the caller supplies, so a deferred consumer cannot
    trust it — the snapshot written here comes from the resolved context, and any
    copy the caller sent is dropped first by the same helper Runs and Harness
    definitions use.

    A local caller keeps the historical shape exactly: no key, and a request that
    had no requester at all still stores NULL.
    """

    from storage import resource_access_service

    if not isinstance(requester, dict):
        if not bool(getattr(context, "is_remote", False)):
            return requester
        requester = {}
    if "topic" in requester and rooms.card_topic(conn, context, requester.get("session_id"), requester["topic"]) is None:
        raise InvalidRequestError("The request names no open topic of its Session.")
    return resource_access_service.metadata_with_resource_user_context(requester, context)


def _require_request_session_authority(conn: Connection, session_id: Any, context: Any) -> None:
    """Hold a request to the session its approval would resume.

    A request is decided later, and deciding it resumes the session the
    requester named — so that session is an effect of the request, not a label
    on it. A requester who could not start a turn there has to be refused before
    the pending row exists; otherwise the refusal arrives only after a person
    has been asked to approve, and the request sits in their queue meanwhile.

    Only a session that exists is an effect. A request naming no session, or an
    id no session answers to, resumes nothing and stays as useful as it has
    always been — refusing those would be a new rule about request shape rather
    than about authority. Roles that manage the runtime already reach every
    session, so they are not asked.

    A topic is no Session, whoever names it: it is where a request is shown, and
    ``requester.topic`` is the one way to ask for that.
    """

    identity = str(session_id or "").strip()
    if rooms.place(conn, identity).topic:
        raise InvalidRequestError("A topic is where a request is shown. It is made by its partner's Session.")
    if not identity or bool(getattr(context, "can_manage_instance", False)):
        return
    known = conn.execute(
        select(agent_sessions.c.id).where(agent_sessions.c.id == identity).limit(1)
    ).first()
    if known is None:
        return

    from core.vibe_agents import VibeAgentAccessError
    from storage.workbench_sessions_service import require_session_turn_authority
    from vibe.authorization import InstanceAuthorizationError

    try:
        require_session_turn_authority(conn, identity, authorization_context=context)
    except (LookupError, InstanceAuthorizationError, VibeAgentAccessError) as exc:
        raise VaultSecretAccessError("Vault request session access is not permitted.") from exc


def request_authorization_snapshot(row: dict[str, Any]) -> dict[str, Any] | None:
    """The trusted authority stored with a request, for its deferred consumers."""

    from storage.resource_access_service import RESOURCE_USER_CONTEXT_METADATA_KEY

    requester, _ = _request_json_payloads(row)
    if not isinstance(requester, dict):
        return None
    snapshot = requester.get(RESOURCE_USER_CONTEXT_METADATA_KEY)
    return dict(snapshot) if isinstance(snapshot, dict) else None


def _public_requester_payload(requester: Any) -> Any:
    """Strip the internal authority snapshot from an outward requester view."""

    from storage.resource_access_service import RESOURCE_USER_CONTEXT_METADATA_KEY

    if not isinstance(requester, dict):
        return requester
    # A copy: the row's own payload stays intact for the internal consumers that
    # read it after this projection has been handed out.
    public = dict(requester)
    public.pop(RESOURCE_USER_CONTEXT_METADATA_KEY, None)
    # The card's place is told to who may read that topic, as ``session``.
    public.pop("topic", None)
    if isinstance(public.get("message_id"), str):  # The id a page knows the message by, in every room.
        public["message_id"] = rooms.shown_id(public["message_id"])
    return public


def _card_hydration_policy(audience: str | None) -> CardHydrationPolicy:
    normalized = _normalize_request_audience(audience)
    return CardHydrationPolicy(
        audience=normalized,
        include_protected_unlock_material=normalized == REQUEST_AUDIENCE_UI,
    )


ACTIVE_GRANT_STATES = {"active", "reserved"}
ACTIVE_GRANT_STATUSES = ACTIVE_GRANT_STATES


def _grant_is_active(row: dict[str, Any]) -> bool:
    if row.get("status") not in ACTIVE_GRANT_STATES:
        return False
    expires_at = _parse_iso_datetime(row.get("expires_at"))
    return expires_at is None or expires_at > datetime.now(timezone.utc)


def grant_row_has_resident_agent_ready(row: dict[str, Any]) -> bool:
    if not _grant_is_active(row):
        return False
    try:
        return int(row.get("agent_ready") or 0) == 1
    except (TypeError, ValueError):
        return False


def _grant_members_are_standard_secrets(conn: Connection, members: list[str]) -> bool:
    if not members:
        return False
    rows = conn.execute(
        select(vault_secrets.c.name, vault_secrets.c.protection).where(vault_secrets.c.name.in_(members))
    ).mappings()
    protection_by_name = {str(item["name"]): item.get("protection") for item in rows}
    return set(protection_by_name) == set(members) and all(
        protection == "standard" for protection in protection_by_name.values()
    )


def _grant_readiness(
    conn: Connection,
    row: dict[str, Any],
    *,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
    members: list[str] | None = None,
) -> GrantReadiness:
    members = _grant_member_names(row) if members is None else members
    active = _grant_is_active(row)
    persisted_agent_ready = active and grant_row_has_resident_agent_ready(row)
    if persisted_agent_ready and members:
        cache.put(str(row["id"]), members, expires_at=row.get("expires_at"))
    runtime_members = cache.covered_names(str(row["id"])) if active else []
    runtime_agent_ready = persisted_agent_ready and bool(members) and set(members).issubset(set(runtime_members))
    standard_ready = active and _grant_members_are_standard_secrets(conn, members)
    delivery_ready = standard_ready or runtime_agent_ready
    delivery_status = (
        "standard_ready"
        if standard_ready
        else ("agent_cache_ready" if runtime_agent_ready else "agent_cache_unverified")
    )
    return GrantReadiness(
        active=active,
        persisted_agent_ready=persisted_agent_ready,
        runtime_agent_ready=runtime_agent_ready,
        standard_ready=standard_ready,
        delivery_ready=delivery_ready,
        delivery_status=delivery_status,
    )


def _grant_row_payload(
    conn: Connection,
    row: dict[str, Any],
    *,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
) -> dict[str, Any]:
    members = _grant_member_names(row)
    readiness = _grant_readiness(conn, row, cache=cache, members=members)
    grant_id = row["id"]
    runtime_members = cache.covered_names(grant_id) if readiness.active else []
    return {
        "id": grant_id,
        "source_selector": _loads(row.get("source_selector")) or {},
        "session_id": row.get("session_id"),
        "purpose": row.get("purpose"),
        "status": row.get("status"),
        "request_id": row.get("request_id"),
        "created_at": row.get("created_at"),
        "expires_at": row.get("expires_at"),
        "revoked_at": row.get("revoked_at"),
        "member_snapshot": members,
        "member_count": len(members),
        "runtime_member_count": len(runtime_members),
        "delivery_ready": readiness.delivery_ready,
        "delivery_status": readiness.delivery_status,
        "one_shot": bool(int(row.get("one_shot") or 0)),
    }


def _clear_grant_agent_ready(conn: Connection, grant_id: str) -> None:
    conn.execute(
        vault_grants.update()
        .where(vault_grants.c.id == grant_id)
        .values(agent_ready=0, agent_ready_at=None)
    )


def _grant_member_names(row: dict[str, Any]) -> list[str]:
    members = _loads(row.get("member_snapshot")) or []
    if not isinstance(members, list):
        return []
    return [str(name) for name in members if isinstance(name, str) and name]


def _grant_payload(conn: Connection, row: dict[str, Any], *, cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE) -> dict[str, Any]:
    return _grant_row_payload(conn, dict(row), cache=cache)


def _unique_grant_release_refs(rows: list[dict[str, Any]]) -> list[dict[str, str]]:
    seen: set[str] = set()
    refs: list[dict[str, str]] = []
    for row in rows:
        key = str(row.get("id") or "")
        if not key:
            continue
        if key in seen:
            continue
        seen.add(key)
        refs.append({"grant_id": key})
    return refs


def _field_metadata(row: dict[str, Any]) -> dict[str, Any]:
    if vault_sources.is_source(row):
        return vault_sources.field_metadata(row)
    default_field = _default_field_name(row)
    payload: dict[str, Any] = {"name": str(row["name"]), "kind": str(row.get("kind") or "static"), "default_field": default_field, "fields": [default_field]}
    try:
        payload["fields"].extend(item["name"] for item in _extra_field_rows(row, strict=True))
    except FieldsCorruptError:
        payload["fields_state"] = "corrupt"
    field_types = _field_types_from_meta(_public_meta(row.get("public_meta")), allowed_fields=set(payload["fields"]))
    if field_types:
        payload["field_types"] = field_types
    return payload


def _hydrate_card_delete_metadata(conn: Connection, row: dict[str, Any], card: dict[str, Any]) -> dict[str, Any]:
    card = dict(card)
    secret_name = row.get("secret_name")
    if not secret_name:
        return card
    secret_row = conn.execute(select(vault_secrets).where(vault_secrets.c.name == secret_name)).mappings().first()
    if secret_row is not None:
        card.pop("fields_state", None)
        card.update(_field_metadata(dict(secret_row)))
    return card


def _hydrate_card_unlock_material(
    conn: Connection, row: dict[str, Any], card: dict[str, Any], *, signing_row: dict[str, Any] | None = None,
) -> dict[str, Any]:
    card = dict(card)
    card.pop("secret_unlock_material", None)
    secret_name = row.get("secret_name")
    if secret_name:
        secret_row = signing_row if signing_row is not None else conn.execute(select(vault_secrets).where(vault_secrets.c.name == secret_name)).mappings().first()
        if secret_row is not None:
            material = _protected_unlock_material(dict(secret_row))
            if material is not None:
                card["secret_unlock_material"] = material
    hydrated_options: list[dict[str, Any]] = []
    for option in card.get("grant_options") or []:
        if not isinstance(option, dict):
            continue
        option_payload = dict(option)
        option_payload.pop("unlock_material", None)
        versions = option_payload.get("member_versions") or []
        materials: list[dict[str, Any]] = []
        if isinstance(versions, list):
            names = [item.get("name") for item in versions if isinstance(item, dict) and isinstance(item.get("name"), str)]
            current_rows = {
                current["name"]: dict(current)
                for current in conn.execute(select(vault_secrets).where(vault_secrets.c.name.in_(names))).mappings()
            }
            snapshots = {
                str(item["name"]): item for item in option_payload.get("member_fields") or []
                if isinstance(item, dict) and isinstance(item.get("name"), str)
            }
            # Labels are display metadata, not the frozen authorization member set.
            # In particular, a default rename deliberately preserves this request.
            option_payload["member_fields"] = [
                _field_metadata(current_rows[name]) if name in current_rows else snapshots[name]
                for name in option_payload.get("member_snapshot") or names
                if name in current_rows or name in snapshots
            ]
            option_purpose = str(option_payload.get("purpose") or "run")
            option_selector = option_payload.get("source_selector") if isinstance(option_payload.get("source_selector"), dict) else None
            for version in versions:
                if not isinstance(version, dict):
                    continue
                current = current_rows.get(version.get("name"))
                if current is None or not _member_version_matches(current, version):
                    continue
                records = _protected_unlock_material_records(current)
                if option_purpose == "totp":
                    scoped_names = set(
                        scoped_protected_record_names(current, purpose=option_purpose, source_selector=option_selector)
                    )
                    records = [item for item in records if str(item.get("name") or "") in scoped_names]
                materials.extend(records)
        if materials:
            option_payload["unlock_material"] = materials
        hydrated_options.append(option_payload)
    if hydrated_options:
        card["grant_options"] = hydrated_options
    return card


def _request_session_summary(conn: Connection, session_id: str | None) -> dict[str, Any] | None:
    """Resolve the request's originating session into UI-facing display metadata."""
    if not session_id:
        return None
    row = conn.execute(
        select(
            agent_sessions.c.id,
            agent_sessions.c.scope_id,
            agent_sessions.c.title,
            scopes.c.platform,
            scopes.c.scope_type,
            scopes.c.native_id,
            scopes.c.display_name,
        )
        .select_from(agent_sessions.join(scopes, scopes.c.id == agent_sessions.c.scope_id, isouter=True))
        .where(agent_sessions.c.id == session_id)
        .limit(1)
    ).mappings().first()
    if row is None:
        return {
            "id": session_id,
            "title": None,
            "label": session_id,
            "platform": None,
            "scope_kind": None,
            "is_workbench": False,
        }
    platform = str(row["platform"] or "").strip()
    scope_kind = str(row["scope_type"] or "").strip()
    is_workbench = row["scope_id"] is None or platform == "avibe" or scope_kind == "project"
    title = row["title"]
    label = title if is_workbench else (row["display_name"] or row["native_id"] or title or session_id)
    return {
        "id": row["id"],
        "title": title,
        "label": label,
        "platform": platform or None,
        "scope_kind": scope_kind or None,
        "is_workbench": is_workbench,
    }


def request_stands_in(conn: Connection, request_id: str, *, user_context: Any = None) -> str | None:
    """Where the card of a partner's request stands, in the words of an address."""
    row = _load_request_row(conn, request_id)
    requester, _ = _request_json_payloads(row)
    topic = requester.get("topic") if isinstance(requester, dict) else None
    return rooms.card_stands_in(conn, resolve_resource_access_context(user_context), _request_session_id(row), topic)


def _request_room(conn: Connection, session_id: str | None, topic: Any, user_context: Any) -> str | None:
    """Where a request's card stands: the topic its partner named, for who reads that topic, else its Session.

    Never an authority: who may decide, whose grant it becomes and who is woken stay with the Session.
    One stored with a topic in the Session's field, before that was refused, stands with the partner: nobody asked
    whether it may stand there.
    """
    return rooms.card_topic(conn, resolve_resource_access_context(user_context), session_id, topic) or rooms.queue_of(conn, session_id)


def _began_elsewhere(
    conn: Connection, requester: dict[str, Any], room: str | None, session_id: str | None, user_context: Any
) -> bool:
    """The Turn that asked began in another room, or with a report this reader's chat leaves out: so no message there is to
    hang the card on.

    Of every request, with a topic named or not: so it says where the page has to look, and nothing of topics.
    """
    begun, turn_id = (value if isinstance(value := requester.get(key), str) else "" for key in ("message_id", "turn_id"))
    if begun and (first := conn.execute(select(messages.c.session_id, messages.c.type).where(messages.c.id == begun)).first()):
        return first.session_id != room or messages_service.left_out(
            conn, room, first.type, resolve_resource_access_context(user_context)
        )
    topics = rooms.topics_of_turn(conn, turn_id) if turn_id and not begun else []
    return room not in (topics or [session_id])


def _request_row_payload(
    row: dict[str, Any],
    *,
    conn: Connection | None = None,
    audience: str | None = REQUEST_AUDIENCE_UI,
    room: str | None = None,
    user_context: Any = None,
) -> dict[str, Any]:
    requester = _loads(row.get("requester"))
    delivery = _loads(row.get("delivery"))
    card = delivery.get("card") if isinstance(delivery, dict) else None
    new_bitcoin = _is_new_bitcoin_delivery(delivery)
    signing_row = None
    if new_bitcoin and row.get("status") == "pending" and conn is not None:
        signing_row = _require_current_protected_bitcoin_identity(conn, row, delivery)
    policy = _card_hydration_policy(audience)
    if (
        conn is not None
        and isinstance(card, dict)
        and row.get("request_type") == "delete"
        and row.get("status") == "pending"
        and policy.audience == REQUEST_AUDIENCE_UI
    ):
        card = _hydrate_card_delete_metadata(conn, row, card)
    elif (
        policy.include_protected_unlock_material
        and row.get("status") == "pending"
        and row.get("request_type") != "delete"
        and conn is not None
        and isinstance(card, dict)
    ):
        card = _hydrate_card_unlock_material(conn, row, card, signing_row=signing_row)
    payload = {
        "id": row["id"],
        "request_type": "provision" if row["request_type"] == _TEMPORARY_PROVISION_TYPE else row["request_type"],
        "secret_name": row.get("secret_name"),
        "requester": _public_requester_payload(requester),
        "delivery": delivery if isinstance(delivery, dict) else delivery,
        "status": row.get("status"),
        "message_id": row.get("message_id"),
        "created_at": row.get("created_at"),
        "decided_at": row.get("decided_at"),
        "expires_at": row.get("expires_at"),
        "card": card if isinstance(card, dict) else None,
    }
    if row["request_type"] == _TEMPORARY_PROVISION_TYPE:
        payload.update(temporary=True, temporary_minutes=_requested_temporary_minutes(row))
    # Advisory only: do not parse, mutate or add to the signed operation context.
    # The same conditional copy applies to nonce, blockhash and opaque messages.
    if (
        row.get("request_type") == "sign"
        and row.get("status") == "pending"
        and isinstance(delivery, dict)
        and delivery.get("scheme") == vault_solana.SCHEME
    ):
        payload["solana_lifetime_hint"] = vault_solana.APPROVAL_LIFETIME_HINT
    if policy.audience == REQUEST_AUDIENCE_UI and conn is not None:
        room = room or _request_session_id(row)
        payload["session"] = _request_session_summary(conn, room)
        if isinstance(requester, dict) and _began_elsewhere(
            conn, payload["requester"], room, _request_session_id(row), user_context
        ):
            payload["from_elsewhere"] = True
    if new_bitcoin:
        try:
            vault_bitcoin.preflight_ecdsa_operation(payload)
        except vault_bitcoin.BitcoinContextError as exc:
            raise InvalidRequestError(str(exc)) from exc
    return payload


def _request_json_payloads(row: dict[str, Any]) -> tuple[Any, Any]:
    return _loads(row.get("requester")), _loads(row.get("delivery"))


def _request_waiter(delivery: Any) -> dict[str, Any]:
    if not isinstance(delivery, dict):
        return {}
    waiter = delivery.get("waiter")
    return waiter if isinstance(waiter, dict) else {}


# --- Approval continuation ownership ---------------------------------------------------------
#
# An approved request continues exactly one way: a synchronous CLI waiter consumes it in the
# command that asked, or the daemon resumes the requesting Session with a callback turn. Both
# sides decide inside a write-reserved transaction on the CURRENT row and land their decision
# with an update conditional on the ``delivery`` text they read, so neither can act on a
# decision the other has already made. A new waiter proves it is alive by holding an OS lock
# beside the database it waits in; the OS drops that lock when the process ends, however it
# ends. See docs/plans/2026-10-17-vault-continuation-ownership.md for the state shape.

#: ``waiter.liveness`` for a waiter whose owner holds its lock at ``request_waiter_lock_path``.
WAITER_LIVENESS_LOCK = "lock"
_WAITER_ID_PATTERN = re.compile(r"vw_[0-9a-f]{12}")


class ContinuationClaimedError(InvalidRequestError):
    """The request's continuation already belongs to someone else; the caller must not deliver."""


def new_request_waiter_id() -> str:
    return _id("vw")


def request_waiter_lock_path(db_path: str | Path, waiter_id: str) -> Path:
    """The waiter's ownership lock, beside the database whose request it waits on."""

    if not _WAITER_ID_PATTERN.fullmatch(str(waiter_id or "")):
        raise InvalidRequestError("invalid request waiter id")
    return Path(db_path).expanduser().resolve().parent / "vault-waiters" / f"{waiter_id}.lock"


def _database_file(connectable: Any) -> Path | None:
    database = connectable.engine.url.database
    if not database or database == ":memory:" or str(database).startswith("file:"):
        return None
    return Path(database)


def acquire_request_waiter_lock(engine: Any, waiter_id: str) -> MigrationFileLock:
    """Take a new waiter's ownership lock; raises ``OSError`` when it cannot be held."""

    db_path = _database_file(engine)
    if db_path is None:
        raise OSError("the vault database has no file to anchor a waiter lock beside")
    lock = MigrationFileLock(request_waiter_lock_path(db_path, waiter_id), timeout_seconds=0)
    lock.acquire()
    return lock


def release_request_waiter_lock(lock: MigrationFileLock, *, discard: bool) -> None:
    """Release a waiter's lock; ``discard`` once the waiter is terminal in the database.

    A waiter that leaves without a terminal commit must not discard: its row still says
    ``active``, and only a lock that can now be taken tells the daemon its owner is gone.
    """

    try:
        if discard:
            try:
                lock.lock_path.unlink()
            except OSError:
                pass
    finally:
        lock.release()


def discard_request_waiter_lock(connectable: Any, waiter_id: str) -> bool:
    """Remove a terminal waiter's lock file if no live process holds it."""

    db_path = _database_file(connectable)
    if db_path is None:
        return False
    try:
        path = request_waiter_lock_path(db_path, waiter_id)
    except InvalidRequestError:
        return False
    return remove_unheld_lock(path)


def _waiter_lock_state(conn: Connection | None, waiter: dict[str, Any]) -> LockHolderState:
    db_path = _database_file(conn) if conn is not None else None
    if db_path is None:
        return "unknown"
    try:
        path = request_waiter_lock_path(db_path, str(waiter.get("id") or ""))
    except InvalidRequestError:
        return "unknown"
    return probe_lock_holder(path)


def _waiter_presumed_live(conn: Connection | None, waiter: dict[str, Any]) -> bool:
    """Whether an armed waiter must still be treated as owning its request's continuation.

    A lock waiter is live while its lock is held and gone once the lock is free. A missing
    lock or a failed look proves nothing, so the waiter keeps its own declared wait bound.
    A waiter without ``liveness`` is a released row shape and keeps its recorded deadline.
    """

    if waiter.get("status") != "active":
        return False
    deadline = _parse_iso_datetime(waiter.get("deadline_at"))
    within_declared_wait = deadline is not None and deadline > datetime.now(timezone.utc)
    if waiter.get("liveness") != WAITER_LIVENESS_LOCK:
        return within_declared_wait
    state = _waiter_lock_state(conn, waiter)
    if state == "held":
        return True
    if state == "free":
        return False
    return within_declared_wait


def _request_waiter_live(conn: Connection | None, row: dict[str, Any]) -> bool:
    _, delivery = _request_json_payloads(row)
    return _waiter_presumed_live(conn, _request_waiter(delivery))


def _grant_owner_waiter_live(conn: Connection, grants: list[dict[str, Any]]) -> bool:
    request_ids = [
        str(grant.get("request_id") or "")
        for grant in grants
        if isinstance(grant, dict) and str(grant.get("request_id") or "")
    ]
    if not request_ids:
        return False
    with conn.execute(select(vault_requests).where(vault_requests.c.id.in_(request_ids))) as result:
        return any(_request_waiter_live(conn, dict(row)) for row in result.mappings())


def _request_continuation_claimed(delivery: dict[str, Any]) -> bool:
    continuation = delivery.get("continuation")
    return isinstance(continuation, dict) and continuation.get("owner") == "callback"


def _skip_sibling_callbacks_for_completed_waiter(conn: Connection, request_id: str) -> None:
    grant_rows = [
        dict(row)
        for row in conn.execute(select(vault_grants).where(vault_grants.c.request_id == request_id)).mappings()
    ]
    if not grant_rows:
        return
    sibling_ids: set[str] = set()
    for grant in grant_rows:
        session_id = str(grant.get("session_id") or "")
        purpose = str(grant.get("purpose") or "")
        member_set = {str(name) for name in (_loads(grant.get("member_snapshot")) or []) if str(name)}
        if not session_id or not purpose or not member_set:
            continue
        rows = conn.execute(
            select(vault_requests).where(
                vault_requests.c.id != request_id,
                vault_requests.c.request_type == "access",
                vault_requests.c.status == "approved",
                vault_requests.c.callback_status == "pending",
            )
        ).mappings()
        for row in rows:
            row_dict = dict(row)
            _, sibling_delivery = _request_json_payloads(row_dict)
            if isinstance(sibling_delivery, dict) and _request_continuation_claimed(sibling_delivery):
                # Its callback already owns its continuation; skipping now would drop that turn.
                continue
            try:
                option = _request_grant_option(row_dict)
            except InvalidRequestError:
                continue
            if (
                _request_session_id(row_dict) == session_id
                and option.purpose == purpose
                and _request_members_are_subset(row_dict, member_set)
            ):
                sibling_ids.add(str(row_dict["id"]))
    if sibling_ids:
        conn.execute(
            vault_requests.update()
            .where(vault_requests.c.id.in_(sorted(sibling_ids)), vault_requests.c.callback_status == "pending")
            .values(callback_status="skipped")
        )


def _reserve_request_row(conn: Connection, request_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Take SQLite's write lock, then read the request this transaction will decide on."""

    from storage.agent_session_rows import reserve_write_lock

    reserve_write_lock(conn)
    row = conn.execute(select(vault_requests).where(vault_requests.c.id == request_id)).mappings().first()
    if row is None:
        raise RequestNotFoundError(request_id)
    row_dict = dict(row)
    _, delivery = _request_json_payloads(row_dict)
    return row_dict, dict(delivery) if isinstance(delivery, dict) else {}


def _land_request_delivery(conn: Connection, row: dict[str, Any], delivery: dict[str, Any], *conditions: Any) -> bool:
    """Write ``delivery`` only over the text this decision read; True when it landed."""

    read = row.get("delivery")
    unchanged = vault_requests.c.delivery.is_(None) if read is None else vault_requests.c.delivery == read
    result = conn.execute(
        vault_requests.update()
        .where(vault_requests.c.id == row["id"], unchanged, *conditions)
        .values(delivery=json.dumps(delivery))
    )
    return result.rowcount == 1


def _callback_not_sent() -> Any:
    # A released daemon records a delivered callback only as ``sent``; never continue past it.
    return or_(vault_requests.c.callback_status.is_(None), vault_requests.c.callback_status != "sent")


def _transition_own_waiter(
    conn: Connection,
    request_id: str,
    *,
    waiter_id: str,
    status: str,
    stamp: str,
    exclusive: bool,
) -> dict[str, Any]:
    row, delivery = _reserve_request_row(conn, request_id)
    current = _request_waiter(delivery)
    if current.get("id") != waiter_id:
        raise InvalidRequestError("request waiter id does not match")
    if current.get("status") != "active" or (
        exclusive and (_request_continuation_claimed(delivery) or row.get("callback_status") == "sent")
    ):
        raise ContinuationClaimedError(f"vault request {request_id} continues through its callback")
    now = _now()
    delivery["waiter"] = {**current, "status": status, "updated_at": now, stamp: now}
    conditions = (_callback_not_sent(),) if exclusive else ()
    if not _land_request_delivery(conn, row, delivery, *conditions):
        raise ContinuationClaimedError(f"vault request {request_id} continues through its callback")
    updated = conn.execute(select(vault_requests).where(vault_requests.c.id == request_id)).mappings().one()
    return _request_row_payload(dict(updated), conn=conn, audience=REQUEST_AUDIENCE_AGENT)


def arm_request_waiter(
    conn: Connection,
    request_id: str,
    *,
    waiter_id: str,
    deadline_at: str,
    liveness: str | None = None,
) -> dict[str, Any]:
    """Make a synchronous CLI waiter the request's continuation owner.

    Raises ``ContinuationClaimedError`` once the callback owns the request (the caller must
    not wait or deliver) and ``InvalidRequestError`` when the request already has a waiter.
    """

    row, delivery = _reserve_request_row(conn, request_id)
    if _request_waiter(delivery):
        raise InvalidRequestError("request waiter id does not match")
    if _request_continuation_claimed(delivery) or row.get("callback_status") == "sent":
        raise ContinuationClaimedError(f"vault request {request_id} continues through its callback")
    waiter = {"id": waiter_id, "status": "active", "deadline_at": deadline_at, "updated_at": _now()}
    if liveness:
        waiter["liveness"] = liveness
    delivery["waiter"] = waiter
    if not _land_request_delivery(conn, row, delivery, _callback_not_sent()):
        raise ContinuationClaimedError(f"vault request {request_id} continues through its callback")
    updated = conn.execute(select(vault_requests).where(vault_requests.c.id == request_id)).mappings().one()
    return _request_row_payload(dict(updated), conn=conn, audience=REQUEST_AUDIENCE_AGENT)


def complete_request_waiter(conn: Connection, request_id: str, *, waiter_id: str) -> dict[str, Any]:
    """Consume the request's outcome in the waiting command; only then may it deliver."""

    payload = _transition_own_waiter(
        conn, request_id, waiter_id=waiter_id, status="completed", stamp="completed_at", exclusive=True
    )
    _skip_sibling_callbacks_for_completed_waiter(conn, request_id)
    return payload


def timeout_request_waiter(conn: Connection, request_id: str, *, waiter_id: str) -> dict[str, Any]:
    """Hand an unconsumed request back to its callback when the waiter stops waiting."""

    return _transition_own_waiter(
        conn, request_id, waiter_id=waiter_id, status="timed_out", stamp="timed_out_at", exclusive=False
    )


def _request_session_id(row: dict[str, Any]) -> str | None:
    requester, delivery = _request_json_payloads(row)
    for payload in (requester, delivery):
        if isinstance(payload, dict) and payload.get("session_id"):
            return str(payload["session_id"])
    card = delivery.get("card") if isinstance(delivery, dict) else None
    if isinstance(card, dict) and card.get("session_id"):
        return str(card["session_id"])
    return None


def _expire_pending_request_rows(
    conn: Connection,
    rows: list[dict[str, Any]],
    *,
    reason: str = "request-expired",
    delivery_extra: dict[str, Any] | None = None,
    callback_status: str = "pending",
) -> int:
    now = _now()
    expired = 0
    for row in rows:
        result = conn.execute(
            vault_requests.update()
            .where(vault_requests.c.id == row["id"], vault_requests.c.status == "pending")
            .values(status="expired", decided_at=now, callback_status=callback_status)
        )
        if result.rowcount != 1:
            continue
        delivery = {"request_type": row.get("request_type")}
        if delivery_extra:
            delivery.update(delivery_extra)
        audit(
            conn,
            reason,
            secret_name=row.get("secret_name"),
            delivery=delivery,
            request_id=row["id"],
        )
        expired += 1
    return expired


class RequestNotYoursError(VaultServiceError):
    """An Agent asked to withdraw a Vault request another Session made."""


def withdraw_request(conn: Connection, request_id: str, *, session_id: str | None) -> dict[str, Any]:
    """End a pending Vault request of the calling Session, as if it had expired.

    A request belongs to the Session it records (``requester.session_id``): the one it was made in,
    or the one a ``--session-id`` made it for, whose conversation shows its card and gets its outcome.
    Any kind (provide, access, sign, delete) and either tier: only the request row ends, so its card
    leaves the pending list and a later approval is refused as on an expired request. A request that
    is not pending (being signed, decided or expired) stays as it is. The Session withdrew it itself,
    so it is not woken with the outcome. Only the row's small columns are read, never its payload.
    """
    # The Session the request belongs to, in ``_request_session_id``'s order and typing, read as
    # typed scalars (``_summary_request_session_id``) so a signing payload is never loaded.
    session_columns = []
    for label, column, path in (
        ("requester", vault_requests.c.requester, "$.session_id"),
        ("delivery", vault_requests.c.delivery, "$.session_id"),
        ("card", vault_requests.c.delivery, "$.card.session_id"),
    ):
        safe = _safe_request_json(column)
        session_columns += [
            func.json_type(safe, path).label(f"_session_{label}_type"),
            func.json_quote(func.json_extract(safe, path)).label(f"_session_{label}_json"),
        ]
    row = conn.execute(
        select(
            vault_requests.c.id, vault_requests.c.status, vault_requests.c.expires_at,
            vault_requests.c.request_type, vault_requests.c.secret_name, *session_columns,
        ).where(vault_requests.c.id == request_id)
    ).mappings().first()
    if row is None:
        raise RequestNotFoundError(request_id)
    row = dict(row)
    owner = _summary_request_session_id(row)
    if not session_id or not owner or owner != str(session_id):
        raise RequestNotYoursError(request_id)
    if row.get("status") != "pending":
        raise InvalidRequestError(f"request is {row.get('status')}, not pending")
    outcome = {
        "id": row["id"], "status": "expired",
        "request_type": row.get("request_type"), "secret_name": row.get("secret_name"),
    }
    expires_at = _parse_iso_datetime(row.get("expires_at"))
    if expires_at is not None and expires_at <= datetime.now(timezone.utc):
        # Already past its deadline: it expires as any overdue request does, and that is committed;
        # the caller reports it was not withdrawn.
        if _expire_pending_request_rows(conn, [row]) != 1:
            raise InvalidRequestError("request is not pending")
        return {**outcome, "withdrawn": False}
    withdrawn = _expire_pending_request_rows(
        conn, [row], reason="request-withdrawn", delivery_extra={"session_id": str(session_id)},
        callback_status="skipped",
    )
    if withdrawn != 1:
        raise InvalidRequestError("request is not pending")
    return {**outcome, "withdrawn": True}


def _expire_request_if_due(conn: Connection, row: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    expires_at = _parse_iso_datetime(row.get("expires_at"))
    if row.get("status") != "pending" or expires_at is None or expires_at > datetime.now(timezone.utc):
        return row, False
    expired = _expire_pending_request_rows(conn, [row])
    updated = conn.execute(select(vault_requests).where(vault_requests.c.id == row["id"])).mappings().one()
    return dict(updated), expired == 1


def _load_request_row(conn: Connection, request_id: str) -> dict[str, Any]:
    row = conn.execute(select(vault_requests).where(vault_requests.c.id == request_id)).mappings().first()
    if row is None:
        raise RequestNotFoundError(request_id)
    row_dict, _ = _expire_request_if_due(conn, dict(row))
    return row_dict


def _load_request_for_transition(
    conn: Connection,
    request_id: str,
    *,
    request_type: str | None,
    allowed_statuses: set[str],
    wrong_type_message: str,
    wrong_status_message: str,
    expired_message: str,
) -> dict[str, Any]:
    row = _load_request_row(conn, request_id)
    if request_type is not None and row.get("request_type") != request_type:
        raise InvalidRequestError(wrong_type_message)
    if row.get("status") == "expired":
        raise InvalidRequestError(expired_message)
    if row.get("status") not in allowed_statuses:
        raise InvalidRequestError(wrong_status_message)
    return row


def _expire_pending_requests(conn: Connection, *, provision_name: str | None = None, as_of: datetime | None = None) -> None:
    # Expiry only needs metadata. In particular, never bring a NEW proof corpus
    # into Python through the formerly full-row refresh after each transition.
    query = select(
        vault_requests.c.id, vault_requests.c.request_type, vault_requests.c.secret_name,
        vault_requests.c.status, vault_requests.c.expires_at,
    ).where(vault_requests.c.status == "pending")
    if provision_name is not None:
        query = query.where(
            vault_requests.c.request_type.in_(_PROVISION_TYPES),
            func.lower(vault_requests.c.secret_name) == _secret_name_case_key(provision_name),
        )
    for batch in conn.execute(query).mappings().partitions(128):
        for row in batch:
            expiry = _parse_iso_datetime(row["expires_at"])
            # Keep the original per-row clock/transition semantics, including
            # a deadline crossed while an earlier row is being considered.
            if expiry is not None and expiry <= (as_of or datetime.now(timezone.utc)):
                _expire_pending_request_rows(conn, [dict(row)])


def _payload_session_id(payload: Any) -> str | None:
    if isinstance(payload, dict) and payload.get("session_id"):
        return str(payload["session_id"])
    return None


# --- Auto-resume callbacks (P4) -------------------------------------------------------------
#
# When a request reaches a terminal state its transition also sets ``callback_status="pending"``.
# The daemon sweep (``core.scheduled_tasks``) drains these: ``claim_request_callback`` decides on
# the current row whether a synchronous waiter or the callback owns the continuation, the sweep
# enqueues one callback turn to the requesting session — the same entry Agent Run / watch /
# scheduled tasks use — or mirrors a waiter-consumed outcome, then marks the row ``sent`` /
# ``skipped``. The atomic ``WHERE status='pending'`` claim on every transition keeps a re-resolve
# from re-arming ``callback_status``.


@dataclass(frozen=True)
class PendingRequestCallback:
    """A resolved request's auto-resume plan: wake ``session_id`` with ``message``."""

    request_id: str
    session_id: str
    message: str


def _request_callback_disabled(row: dict[str, Any]) -> bool:
    requester, _ = _request_json_payloads(row)
    return bool(isinstance(requester, dict) and requester.get("callback_disabled"))


def has_named_field_shape(metadata: dict[str, Any]) -> bool:
    """Whether provision guidance needs a field-aware hint instead of legacy NAME."""
    if str(metadata.get("kind") or "static") == "keypair":
        return False
    default_field = str(metadata.get("default_field") or "value")
    fields = list(metadata.get("fields") or [default_field])
    return metadata.get("fields_state") == "corrupt" or fields != ["value"] or default_field != "value"


def provision_field_hint(metadata: dict[str, Any]) -> str:
    """Value-free current-field usage shared by synchronous and async provision replies."""
    name = str(metadata["name"])
    fields = list(metadata.get("fields") or [metadata.get("default_field") or "value"])
    default_field = str(metadata.get("default_field") or fields[0])
    labels = ", ".join(str(field) for field in fields)
    usage = (
        f" Current fields: {labels}. Default alias: `{name}.{default_field}`."
        f" Select a field with `vibe vault run --env {name}.{fields[-1]} -- <command>`."
    )
    if metadata.get("fields_state") == "corrupt":
        return usage + " Extra fields are unavailable because their stored metadata is corrupt."
    return usage + " Tag and skill selectors deliver every field."


def temporary_provision_usage(metadata: dict[str, Any], request_id: str) -> str:
    """Continuation command carries the request identity as well as the human name."""
    name = str(metadata["name"])
    if has_named_field_shape(metadata):
        fields = ", ".join(str(field) for field in metadata["fields"])
        detail = f" Fields: {fields}; select one with --env {name}.FIELD."
    else:
        detail = ""
    return f" Use `vibe vault run --provision-request-id {request_id} --env {name} -- <command>`.{detail}"


def _build_request_callback_message(row: dict[str, Any]) -> str:
    """Agent-facing text delivered to the requesting session when a request resolves."""
    request_type = str(row.get("request_type") or "")
    if request_type == _TEMPORARY_PROVISION_TYPE:
        request_type = "provision"
    status = str(row.get("status") or "")
    request_id = str(row.get("id") or "").strip()
    name = str(row.get("secret_name") or "").strip()
    label = f" '{name}'" if name else ""
    subject = {
        "provision": f"vault request for the secret{label}",
        "access": f"vault access request{label}",
        "sign": f"signature request{label}",
        "delete": f"vault delete request{label}",
    }.get(request_type, f"vault request{label}")

    if status in {"approved", "fulfilled"}:
        if request_type == "delete":
            return f"The user approved deleting the secret{label}; it has been deleted. Continue the task."
        if request_type == "provision":
            current = row.get("provision_secret")
            if row.get("request_type") == _TEMPORARY_PROVISION_TYPE:
                if not isinstance(current, dict):
                    return f"The temporary secret for Vault request {request_id} is no longer available. Do not use a replacement by name."
                usage = temporary_provision_usage(current, request_id)
            elif name and isinstance(current, dict) and has_named_field_shape(current):
                usage = provision_field_hint(current)
            else:
                usage = f" You can use it, e.g. `vibe vault run --env {name} -- <command>`." if name else ""
            return f"The user provided your {subject}; the secret is now available.{usage} Continue the task."
        if request_type == "access":
            _, delivery = _request_json_payloads(row)
            pins = delivery.get("temporary_provision_request_ids") if isinstance(delivery, dict) else None
            if isinstance(pins, list) and pins and all(isinstance(pin, str) and re.fullmatch(r"vrq_[0-9a-f]+", pin) for pin in pins):
                flags = " ".join(f"--provision-request-id {pin}" for pin in pins)
                mode = delivery.get("mode")
                if mode in {"run", "fetch"}:
                    return (f"The user approved your {subject}; the grant is ready. "
                            f"Repeat the original `vibe vault {mode}` command with `{flags}`. "
                            "If the temporary secret is no longer available, do not use a replacement by name.")
            return f"The user approved your {subject}; the grant is ready. Continue the task."
        if request_type == "sign":
            # The public signature is the deliverable — the agent needs it to continue. It's stored
            # in the request; retrieving it by id returns immediately (the request is already done).
            retrieve = f" Retrieve the signature result with: vibe vault await {request_id}." if request_id else ""
            return (
                f"The user approved and completed your {subject}.{retrieve} "
                "Do not rerun `vibe vault sign`; use the returned signature and continue the task."
            )
        return f"The user approved your {subject}. Continue the task."
    if status == "denied":
        if request_type == "delete":
            return f"The user declined deleting the secret{label}. Do not retry — keep the secret and ask the user if needed."
        return f"The user declined your {subject}. Do not retry — adjust your approach or ask the user how to proceed."
    if status == "failed":
        # 'failed' is a signing error (transient/crypto/browser), NOT a user decision — retry is fine.
        return f"Your {subject} could not be completed due to a signing error (not a user decision). You may retry if it still makes sense."
    if status == "expired":
        return f"Your {subject} expired without a decision. Re-request it if you still need it, or continue without."
    return ""


def resolve_request_callback(row: dict[str, Any]) -> PendingRequestCallback | None:
    """Plan the auto-resume callback for a resolved request, or ``None`` to skip.

    Skipped when the requester opted out (``--no-callback``), the request has no originating
    session, or the terminal state maps to no message.
    """
    request_id = str(row.get("id") or "").strip()
    if not request_id or _request_callback_disabled(row):
        return None
    session_id = _request_session_id(row)
    if not session_id:
        return None
    message = _build_request_callback_message(row)
    if not message.strip():
        return None
    return PendingRequestCallback(request_id=request_id, session_id=session_id, message=message)


def _request_covering_grant_payloads(
    conn: Connection,
    row: dict[str, Any],
    *,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
) -> list[dict[str, Any]]:
    request_members = set(_request_member_names(row))
    session_id = _request_session_id(row)
    if not request_members or not session_id:
        return []
    try:
        purpose = _request_grant_option(row).purpose
    except InvalidRequestError:
        return []

    expire_grants(conn, cache=cache)
    rows = conn.execute(
        select(vault_grants)
        .where(
            vault_grants.c.status.in_(ACTIVE_GRANT_STATES),
            vault_grants.c.session_id == session_id,
            vault_grants.c.purpose == purpose,
        )
        .order_by(vault_grants.c.created_at.desc(), vault_grants.c.id.desc())
    ).mappings()
    grants: list[dict[str, Any]] = []
    for grant_row in rows:
        grant = dict(grant_row)
        grant_members = {str(name) for name in (_loads(grant.get("member_snapshot")) or []) if str(name)}
        if request_members.issubset(grant_members):
            grants.append(_grant_payload(conn, grant, cache=cache))
    return grants


def request_callback_ready(conn: Connection, row: dict[str, Any]) -> bool:
    """Whether a resolved request's callback may be delivered yet (vs. deferred to a later sweep).

    An approved *access* request is only usable once a covering grant is delivery-ready: for a
    protected secret the DEKs are relayed to the resident agent AFTER approval, so resuming the
    agent before then would hand it a grant whose ``delivery_ready`` is still false. Sibling access
    requests approved by the same grant do not own ``vault_grants.request_id``, so readiness follows
    the active grant for the request's session/purpose whose member snapshot covers the request's
    members. Every other terminal state (provision/sign/deny/expire, and standard grants which are
    ready on approval) is deliverable immediately; no active covering grant does not block forever.
    A live synchronous waiter, on this request or on the covering grant's request, also defers it.
    """
    if _request_waiter_live(conn, row):
        return False
    if str(row.get("request_type") or "") == "access" and str(row.get("status") or "") == "approved":
        grants = _request_covering_grant_payloads(conn, row)
        if grants and _grant_owner_waiter_live(conn, grants):
            return False
        if grants and not any(grant.get("delivery_ready") for grant in grants):
            return False
    return True


def request_callback_consumed_by_waiter(row: dict[str, Any]) -> bool:
    """Whether the terminal result already returned through a synchronous CLI waiter."""

    _, delivery = _request_json_payloads(row)
    return str(_request_waiter(delivery).get("status") or "") == "completed"


def expire_overdue_requests(conn: Connection) -> None:
    """Flip any overdue pending requests to ``expired`` (arming their callback) proactively.

    Expiry is otherwise lazy (only on request reads), so an unattended timed-out request would
    never auto-resume its session until some unrelated read happened to touch it. The callback
    sweep calls this first so overdue requests are expired and picked up in the same pass.
    """
    _expire_pending_requests(conn)


def earliest_pending_request_expiry(conn: Connection) -> datetime | None:
    """Return the next durable request-expiry deadline, if one exists."""

    expires_at = conn.execute(
        select(vault_requests.c.expires_at)
        .where(
            vault_requests.c.status == "pending",
            vault_requests.c.expires_at.is_not(None),
        )
        .order_by(vault_requests.c.expires_at)
        .limit(1)
    ).scalar_one_or_none()
    return _parse_iso_datetime(str(expires_at) if expires_at is not None else None)


def list_pending_request_callbacks(
    conn: Connection,
    *,
    limit: int | None = None,
    after: tuple[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Terminal requests owed an auto-resume callback (``callback_status='pending'``)."""
    query = (
        select(vault_requests)
        .where(vault_requests.c.callback_status == "pending")
    )
    if after is not None:
        query = query.where(
            tuple_(vault_requests.c.decided_at, vault_requests.c.id)
            > tuple_(str(after[0]), str(after[1]))
        )
    query = query.order_by(vault_requests.c.decided_at, vault_requests.c.id)
    if limit is not None:
        query = query.limit(limit)
    rows = [dict(row) for row in conn.execute(query).mappings()]
    for row in rows:
        _attach_provision_projection(conn, row)
    return rows


def _require_temporary_provision_row(conn: Connection, request_id: str, names: set[str]) -> dict[str, Any]:
    secret = conn.execute(_select_vault_secret_states().where(
        vault_temporary_lifetimes.c.request_id == request_id,
        vault_secrets.c.name.in_(names),
    )).mappings().first()
    if secret is None or not _temporary_parent_matches(secret):
        raise SecretNotFoundError("temporary secret for this provision request")
    return _require_secret_resource_access(conn, dict(secret), resolve_resource_access_context())


def get_temporary_provision_secret(conn: Connection, request_id: str, name: str) -> dict[str, Any] | None:
    """Metadata for the one row a fulfilled request created; do not resolve by name."""
    try:
        row = _require_temporary_provision_row(conn, request_id, {name})
    except SecretNotFoundError:
        return None
    return None if _temporary_is_due(row) else _meta_payload(row)


def require_temporary_provision_deliveries(conn: Connection, request_ids: list[str], refs: list[str], *, mode: str) -> None:
    """A continuation can only use the exact live row made by each request."""
    names = {ref.split(".", 1)[0] for ref in refs}
    for request_id in dict.fromkeys(request_ids):
        _check_temporary_delivery(_require_temporary_provision_row(conn, request_id, names), mode)


def _attach_provision_projection(conn: Connection, row: dict[str, Any]) -> None:
    if row.get("request_type") not in _PROVISION_TYPES or row.get("status") != "fulfilled":
        return
    if row["request_type"] == _TEMPORARY_PROVISION_TYPE:
        current = get_temporary_provision_secret(conn, row["id"], row["secret_name"])
        if current is not None:
            row["provision_secret"] = current
        return
    # Transient callback projection: use the user's actual current fields,
    # never the requested hints and never any envelope/value material.
    secret = conn.execute(
        _select_vault_secret_states().where(vault_secrets.c.name == row.get("secret_name"))
    ).mappings().first()
    if secret is not None:
        current = _field_metadata(dict(secret))
        if has_named_field_shape(current):
            row["provision_secret"] = current


@dataclass(frozen=True)
class RequestCallbackClaim:
    """What one callback pass may do for a request, decided on its current row.

    ``defer`` leaves it for a later pass, ``settled`` means it needs nothing more, ``mirror``
    records a waiter-consumed outcome in the transcript, and ``deliver`` enqueues the callback
    Run ``run_id``. ``released_waiter_id`` names a dead owner's lock that is now safe to remove.
    """

    action: str
    row: dict[str, Any] | None = None
    plan: PendingRequestCallback | None = None
    run_id: str | None = None
    released_waiter_id: str | None = None


def claim_request_callback(conn: Connection, request_id: str) -> RequestCallbackClaim:
    """Decide, on the current row, whether the Session callback owns this request's continuation.

    The callback claims the request before anything is enqueued, recording the Run id it will
    use, so a waiter arriving later is refused and a pass interrupted between enqueue and the
    ``sent`` mark resumes with the same Run instead of choosing again.
    """

    try:
        row, delivery = _reserve_request_row(conn, request_id)
    except RequestNotFoundError:
        return RequestCallbackClaim("settled")
    if row.get("callback_status") != "pending":
        return RequestCallbackClaim("settled", row)
    _attach_provision_projection(conn, row)
    plan = resolve_request_callback(row)
    if plan is None:
        mark_request_callback(conn, request_id, status="skipped")
        return RequestCallbackClaim("settled", row)
    if _request_continuation_claimed(delivery):
        run_id = str(delivery["continuation"].get("run_id") or "") or None
        return RequestCallbackClaim("deliver", row, plan, run_id=run_id)
    if request_callback_consumed_by_waiter(row):
        return RequestCallbackClaim("mirror", row, plan)
    if not request_callback_ready(conn, row):
        return RequestCallbackClaim("defer", row)
    waiter = _request_waiter(delivery)
    waiter_armed = waiter.get("status") == "active"
    now = _now()
    if waiter_armed:
        # Gone, or past its declared wait with no proof either way: abandoning it in this same
        # write is what refuses that waiter's completion.
        delivery["waiter"] = {**waiter, "status": "abandoned", "updated_at": now, "abandoned_at": now}
    run_id = uuid.uuid4().hex[:12]
    delivery["continuation"] = {"owner": "callback", "run_id": run_id, "claimed_at": now}
    if not _land_request_delivery(conn, row, delivery, vault_requests.c.callback_status == "pending"):
        return RequestCallbackClaim("defer", row)
    released = str(waiter.get("id") or "") if waiter_armed and waiter.get("liveness") == WAITER_LIVENESS_LOCK else None
    return RequestCallbackClaim("deliver", row, plan, run_id=run_id, released_waiter_id=released or None)


def mark_request_callback(conn: Connection, request_id: str, *, status: str) -> bool:
    """Record the outcome of an owed auto-resume callback (``sent`` / ``skipped`` / ``failed``).

    Only a still-pending callback is marked, so a skip decided elsewhere is never overwritten.
    """
    result = conn.execute(
        vault_requests.update()
        .where(vault_requests.c.id == request_id, vault_requests.c.callback_status == "pending")
        .values(callback_status=status)
    )
    return result.rowcount == 1


def _request_card(row: dict[str, Any]) -> dict[str, Any]:
    _, delivery = _request_json_payloads(row)
    card = delivery.get("card") if isinstance(delivery, dict) else None
    return card if isinstance(card, dict) else {}


def _request_member_names(row: dict[str, Any]) -> list[str]:
    card = _request_card(row)
    members: list[str] = []
    options = card.get("grant_options") if isinstance(card, dict) else None
    if isinstance(options, list):
        for option in options:
            if not isinstance(option, dict):
                continue
            snapshot = option.get("member_snapshot")
            if isinstance(snapshot, list):
                members.extend(str(name) for name in snapshot if isinstance(name, str) and name)
    if not members and row.get("secret_name"):
        members.append(str(row["secret_name"]))
    return sorted(set(members))


def _require_request_secret_access(
    conn: Connection,
    row: dict[str, Any],
    *,
    user_context: Any = None,
    management: bool = False,
) -> None:
    """Authorize a request before hydrating or mutating its member secrets."""

    context = resolve_resource_access_context(user_context)
    if context.has_role("member"):
        return
    member_names = _request_member_names(row)
    if not member_names:
        raise VaultSecretAccessError("Vault secret access is not permitted.")
    secret_rows = {
        str(secret_row["name"]): dict(secret_row)
        for secret_row in conn.execute(select(vault_secrets).where(vault_secrets.c.name.in_(member_names))).mappings()
    }
    if set(secret_rows) != set(member_names):
        # Provision requests legitimately precede the secret. Only the paired
        # instance owner may inspect or decide those owner-level requests.
        if (
            context.is_instance_owner
            and row.get("request_type") in _PROVISION_TYPES
        ):
            return
        raise VaultSecretAccessError("Vault secret access is not permitted.")
    require = _require_secret_resource_management if management else _require_secret_resource_access
    for name in member_names:
        require(conn, secret_rows[name], context)


def _request_covers_any_member(row: dict[str, Any], members: set[str]) -> bool:
    if not members:
        return False
    return bool(set(_request_member_names(row)) & members)


def _request_members_are_subset(row: dict[str, Any], members: set[str]) -> bool:
    request_members = set(_request_member_names(row))
    return bool(request_members) and request_members.issubset(members)


def _ttl_cap_from_grant_option(option: dict[str, Any], selector: dict[str, Any]) -> int:
    raw_options = option.get("ttl_options_seconds")
    ttl_options: list[int] = []
    if isinstance(raw_options, list):
        for raw in raw_options:
            try:
                value = int(raw)
            except (TypeError, ValueError):
                continue
            if value > 0:
                ttl_options.append(value)
    # A card issued before the options changed lists fewer; it still allows today's longest.
    return max([*ttl_options, *GRANT_TTL_OPTIONS_SECONDS])


def _request_grant_option(row: dict[str, Any]) -> RequestGrantOption:
    card = _request_card(row)
    options = card.get("grant_options") if isinstance(card, dict) else None
    if not isinstance(options, list) or len(options) != 1 or not isinstance(options[0], dict):
        raise InvalidRequestError("grant approval request is missing a grant option")
    option = options[0]
    grant_id = str(option.get("grant_id") or "").strip()
    if not grant_id:
        raise InvalidRequestError("grant approval request is missing a grant id")
    snapshot = option.get("member_snapshot")
    if not isinstance(snapshot, list):
        raise InvalidRequestError("grant approval request has an invalid member snapshot")
    members = [str(name) for name in snapshot if isinstance(name, str) and name]
    selector = _source_selector_payload(option.get("source_selector") if isinstance(option.get("source_selector"), dict) else {})
    purpose = str(option.get("purpose") or "run")
    if purpose not in GRANT_PURPOSES:
        raise InvalidRequestError("grant approval request has an invalid purpose")
    return RequestGrantOption(
        grant_id=grant_id,
        members=members,
        source_selector=selector,
        purpose=purpose,
        one_shot=bool(option.get("one_shot")),
        ttl_cap_seconds=_ttl_cap_from_grant_option(option, selector),
    )


def _secret_policy(row: dict[str, Any]) -> dict[str, Any]:
    return _loads(row.get("policy")) or {}


def _secret_always_ask(row: dict[str, Any]) -> bool:
    return bool(_secret_policy(row).get("always_ask"))


def _require_signing_policy_transition(current: bool, requested: Any) -> None:
    """The staged editor may raise confirmation, never lower it through metadata."""
    if type(requested) is not bool:
        raise InvalidRequestError("always_ask must be a boolean")
    if current and not requested:
        raise SigningPolicyDowngradeUnavailableError("Turning off ask-before-signing requires fresh Passkey authorization")


def _signing_policy_transition(
    conn: Connection, row: dict[str, Any], requested: Any, *, account: int | None = None,
    proof: dict[str, Any] | None = None, rp_id: str | None = None, origin: str | None = None,
) -> dict[str, Any]:
    """One transition owner: metadata may raise; lowering verifies the proof here.

    The result is an updated storage-owned policy/account, not a caller-selected
    bypass. Callers persist it and their audit in the same transaction.
    """
    if row.get("signer_kind") == vault_hd.SIGNER_KIND:
        try:
            settings = dict(vault_hd.selected_account(_public_meta(row.get("public_meta")), vault_hd.derivation("evm", account)))
        except ValueError as exc:
            raise InvalidRequestError(str(exc)) from exc
    elif row.get("kind") == "keypair" and row.get("signer_kind") in (None, "local") and account is None:
        settings = dict(_secret_policy(row))
    else:
        raise InvalidRequestError("unsupported signing policy target")
    current = bool(settings.get("always_ask"))
    if proof is None:
        _require_signing_policy_transition(current, requested)
    else:
        if requested is not False or not rp_id or not origin:
            raise SigningPolicyError("state_changed", "Signing policy target changed")
        _verify_signing_policy_downgrade(conn, row, account, proof, rp_id=rp_id, origin=origin)
    if current != requested:
        settings["always_ask"] = requested
        settings[vault_policy.REVISION_KEY] = secrets.token_hex(16)
    return settings


def _envelope_allows_record_kind(sealed: Sealed, kind: str) -> bool:
    """A generic operation may use only its explicit kind or an untyped legacy envelope."""
    try:
        wrap = json.loads(sealed.wrap_meta)
    except (ValueError, TypeError):
        return True  # Preserve opaque legacy envelopes; custody still validates their format.
    except RecursionError:
        return False
    if not isinstance(wrap, dict) or "record_meta" not in wrap:
        return True
    record = wrap["record_meta"]
    return isinstance(record, dict) and record.get("kind") == kind


def _secret_access_requestable(row: dict[str, Any]) -> bool:
    if vault_sources.is_source(row):
        return row.get("protection") == "standard" and row.get("kind") == "static" and not vault_sources.gone(row)
    if row.get("kind") not in (None, "static") or row.get("signer_kind") == vault_hd.SIGNER_KIND:
        return False
    try:
        return all(_envelope_allows_record_kind(entry["envelope"], "static") for entry in _record_entries(row))
    except VaultServiceError:
        return False


def _secret_access_grantable(row: dict[str, Any]) -> bool:
    if not _secret_access_requestable(row):
        return False
    if _secret_always_ask(row):
        return False
    return True


def _secret_agent_access_grantable(row: dict[str, Any]) -> bool:
    return _secret_access_grantable(row)


def _secret_agent_per_use_signable(row: dict[str, Any]) -> bool:
    if row.get("kind") == "keypair" and row.get("signer_kind") == vault_hd.SIGNER_KIND:
        try:
            _hd_stored_accounts(row)
            return True
        except ValueError:
            return False
    if row.get("kind") != "keypair" or row.get("signer_kind") not in (None, "local"):
        return False
    if not _envelope_allows_record_kind(_row_sealed(row), "keypair"):
        return False
    if row.get("protection") != "protected":
        return True
    signing_public_key = _public_meta(row.get("public_meta")).get("signing_public_key")
    if not isinstance(signing_public_key, dict):
        return False
    if signing_public_key.get("curve") == "secp256k1":
        return (
            isinstance(signing_public_key.get("public_key"), str)
            and bool(signing_public_key.get("public_key"))
        )
    if signing_public_key.get("curve") == vault_solana.CURVE:
        try:
            vault_solana.require_public_key(signing_public_key)
        except vault_solana.SolanaSigningError:
            return False
        return True
    return False


def sign_headless_allowed(row: dict[str, Any], *, derivation: dict[str, Any] | None = None) -> bool:
    """A standard local keypair with no ``always_ask`` policy signs per-use without approval.

    Mirrors the standard *access* headless fast path (``protection == "standard"`` and not
    always_ask). Protected keys always sign in the browser under approval; a standard key
    whose policy sets ``always_ask`` is opted back into per-use approval (the reserved toggle).
    """
    if row.get("signer_kind") == vault_hd.SIGNER_KIND:
        _row_signing_public_key(row, derivation=derivation)
        if row.get("protection") != "standard":
            return False
        return not (_secret_always_ask(row) or vault_hd.selected_account(_public_meta(row.get("public_meta")), derivation)["always_ask"])
    if derivation is not None:
        raise InvalidRequestError("chain/account are only valid for an HD seed wallet")
    if row.get("kind") != "keypair" or (row.get("signer_kind") or "local") != "local":
        return False
    if row.get("protection") != "standard":
        return False
    return not _secret_always_ask(row)


def sign_needs_approval(
    conn: Connection, name: str, *, derivation: dict[str, Any] | None = None, user_context: Any = None,
) -> bool:
    """True when the selected key/account needs a per-use approval."""
    return not sign_headless_allowed(require_secret_access(conn, name, user_context=user_context), derivation=derivation)


def _hd_stored_accounts(row: dict[str, Any]) -> list[dict[str, Any]]:
    if row.get("kind") != "keypair" or row.get("signer_kind") != vault_hd.SIGNER_KIND:
        raise ValueError("HD wallets require a keypair row")
    meta = _public_meta(row.get("public_meta"))
    if row.get("protection") == "protected":
        return vault_protected_hd.stored_accounts(row["name"], _row_sealed(row), meta)
    if row.get("protection") != "standard":
        raise ValueError("invalid HD protection tier")
    # Refuse a protected envelope retagged by an old client, without changing
    # standard envelope-field validation/binding precedence on existing callers.
    try:
        wrap = json.loads(row["wrap_meta"])
        if not isinstance(wrap, dict) or wrap.get("scheme") != vault_hd.WRAP_SCHEME:
            raise ValueError("HD signing record does not match its custody tier")
    except (TypeError, ValueError) as exc:
        raise ValueError("HD signing record does not match its custody tier") from exc
    return vault_hd.stored_accounts(meta)


def _hd_public_accounts(row: dict[str, Any]) -> list[dict[str, Any]]:
    _hd_stored_accounts(row)
    meta = _public_meta(row.get("public_meta"))
    if row.get("protection") == "protected":
        return vault_protected_hd.public_accounts(row["name"], _row_sealed(row), meta)
    return vault_hd.public_accounts(meta)


def _row_signing_public_key(
    row: dict[str, Any], *, derivation: dict[str, Any] | None = None, scheme: str | None = None,
    signing_context: Any = None,
) -> dict[str, Any] | None:
    meta = _public_meta(row.get("public_meta"))
    if row.get("signer_kind") == vault_hd.SIGNER_KIND:
        try:
            _hd_stored_accounts(row)
            selection = vault_hd.validate_derivation(derivation)
            # Only the secure window signs these contexts; a Standard wallet keeps the one scheme avault knows for its chain.
            allowed = (vault_protected_hd.allowed_schemes(selection, signing_context)
                       if row.get("protection") == "protected" else (vault_hd.signing_scheme(selection),))
            if scheme is not None and scheme not in allowed:
                raise ValueError("signature scheme does not match the HD chain")
            if row.get("protection") == "protected":
                return vault_protected_hd.signing_public_key(row["name"], _row_sealed(row), meta, selection)
            return vault_hd.signing_public_key(meta, selection)
        except ValueError as exc:
            raise InvalidHdWalletError(str(exc)) from exc
    if derivation is not None:
        raise InvalidRequestError("chain/account are only valid for an HD seed wallet")
    if not _envelope_allows_record_kind(_row_sealed(row), "keypair"):
        raise InvalidSigningKeyError("ordinary signing requires a keypair or legacy-keypair envelope")
    key = meta.get("signing_public_key")
    return key if isinstance(key, dict) else None


def require_compressed_signing_public_key(signing_key: Any) -> str:
    """Check the pinned public point before an approval is persisted or a key is used."""
    from cryptography.hazmat.primitives.asymmetric import ec

    message = "signing requires a pinned compressed secp256k1 public key"
    public_key = signing_key.get("public_key") if isinstance(signing_key, dict) else None
    if not isinstance(public_key, str) or signing_key.get("curve") != "secp256k1":
        raise InvalidSigningKeyError(message)
    try:
        encoded = bytes.fromhex(public_key)
        if len(public_key) != 66 or len(encoded) != 33 or encoded[0] not in {2, 3}:
            raise ValueError("not a compressed public key")
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256K1(), encoded)
    except ValueError as exc:
        raise InvalidSigningKeyError(message) from exc
    return public_key.lower()


def normalize_sign_input(scheme: str, *, digest: Any, message_hex: Any) -> tuple[str | None, str | None]:
    """Return ``(digest, message_hex)`` with exactly the one input ``scheme`` signs.

    Ed25519 signs the exact message bytes and secp256k1 schemes sign a 32-byte
    digest. Accepting the other input would let a digest stand in for a message.
    """
    if scheme not in SUPPORTED_SIGNATURE_SCHEMES:
        raise InvalidRequestError(f"unsupported signature scheme: {scheme}")
    if scheme == vault_solana.SCHEME:
        if digest is not None:
            raise InvalidSignInputError(
                "ed25519 signs the exact message bytes, not a digest; pass message_hex (--message-hex) instead of digest"
            )
        if message_hex is None:
            raise InvalidSignInputError("ed25519 requires message_hex (--message-hex): the exact message bytes as hex")
        try:
            return None, vault_solana.normalize_message_hex(message_hex)
        except vault_solana.SolanaSigningError as exc:
            raise InvalidSignInputError(str(exc)) from exc
    if message_hex is not None:
        raise InvalidSignInputError(
            f"{scheme} signs a 32-byte digest; pass digest (--digest) instead of message_hex, "
            "or use scheme ed25519 for a Solana key"
        )
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise InvalidRequestError("signing digest must be exactly 32 lowercase hexadecimal bytes")
    return digest, None


def validate_signing_pairing(
    signing_context: Any,
    *,
    scheme: str,
    message_hex: str | None,
    signing_key: Any,
    protected: bool = False,
) -> None:
    """The scheme, the key's curve and the context kind must name one key family.

    One preflight for service, API, CLI and persisted callers, run before a
    request is stored or a key is used.
    """
    exact_message = scheme == vault_solana.SCHEME
    if vault_solana.is_ed25519_key(signing_key) != exact_message:
        raise InvalidSigningKeyError(
            "ed25519 signing requires a Solana Ed25519 key"
            if exact_message else
            f"{scheme} cannot sign with a Solana Ed25519 key; use scheme ed25519 with message_hex (--message-hex)"
        )
    context_kind = signing_context.get("kind") if isinstance(signing_context, dict) else None
    if not exact_message:
        if (
            context_kind in (vault_solana.CONTEXT_KIND, vault_arbitrary.SOLANA_OFFCHAIN_CONTEXT_KIND)
            or (context_kind == vault_arbitrary.ARBITRARY_CONTENT_CONTEXT_KIND and signing_context.get("hashAlgorithm") == "raw-ed25519")
        ):
            raise InvalidSigningContextError(f"a {context_kind} signing_context requires scheme ed25519")
        return
    try:
        vault_solana.require_public_key(signing_key)
    except vault_solana.SolanaSigningError as exc:
        raise InvalidSigningKeyError(str(exc)) from exc
    if protected and signing_context is None:
        raise InvalidSigningContextError("protected Solana signing requires a verifiable signing_context")
    if signing_context is not None:
        if vault_arbitrary.is_arbitrary_or_message_context(signing_context):
            if context_kind == vault_arbitrary.RAW_DIGEST_CONTEXT_KIND:
                raise InvalidSigningContextError("ed25519 signs exact raw message bytes and does not support raw-digest-v1")
            if context_kind not in (vault_arbitrary.SOLANA_OFFCHAIN_CONTEXT_KIND, vault_arbitrary.ARBITRARY_CONTENT_CONTEXT_KIND):
                raise InvalidSigningContextError(f"{context_kind} cannot be used with scheme ed25519")
            if context_kind == vault_arbitrary.ARBITRARY_CONTENT_CONTEXT_KIND and signing_context.get("hashAlgorithm") != "raw-ed25519":
                raise InvalidSigningContextError("ed25519 arbitrary content requires hashAlgorithm 'raw-ed25519'")
            return
        try:
            vault_solana.validate_context(signing_context, message_hex=message_hex or "")
        except vault_solana.SolanaSigningError as exc:
            raise InvalidSigningContextError(str(exc)) from exc


def validate_arbitrary_signing_context(
    signing_context: Any,
    *,
    scheme: str,
    digest: str | None,
    message_hex: str | None,
    signing_key: Any,
    protected: bool = False,
) -> None:
    """Validate any of the 5 A/B/C contexts and verify pinned sandbox support when protected."""
    if not vault_arbitrary.is_arbitrary_or_message_context(signing_context):
        return
    if protected:
        try:
            vault_arbitrary.require_sandbox_support()
        except vault_arbitrary.ArbitrarySigningError as exc:
            raise ProtectedArbitraryUnsupportedError(str(exc)) from exc
    try:
        vault_arbitrary.validate_context(
            signing_context,
            scheme=scheme,
            digest=digest,
            message_hex=message_hex,
            signing_key=signing_key,
        )
    except vault_arbitrary.ArbitrarySigningError as exc:
        raise InvalidSigningContextError(str(exc)) from exc


def sign_audit_delivery(scheme: str, *, digest: str | None, message_hex: str | None) -> dict[str, Any]:
    """Identify what was signed in the audit trail without copying a whole message into it."""
    if message_hex is None:
        return {"scheme": scheme, "digest": digest}
    return {
        "scheme": scheme,
        "message_sha256": hashlib.sha256(bytes.fromhex(message_hex)).hexdigest(),
        "message_bytes": len(message_hex) // 2,
    }


def protected_hd_bitcoin_return_scripts(
    row: dict[str, Any], derivation: dict[str, Any] | None,
) -> set[bytes] | None:
    """Project returns only after the owning full-table and enabled-index check."""
    if row.get("signer_kind") != vault_hd.SIGNER_KIND or row.get("protection") != "protected":
        return None
    try:
        selection = vault_protected_hd.selection(derivation)
        if selection["chain"] != "bitcoin" or selection["address_type"] == "p2tr":
            return None
        account = vault_protected_hd.selected_account(row["name"], _row_sealed(row), _public_meta(row.get("public_meta")), selection)
        return set(vault_bitcoin.hd_account_return_scripts(account).values())
    except ValueError as exc:
        raise InvalidHdWalletError(str(exc)) from exc


def validate_bitcoin_signing_context(
    signing_context: Any,
    *,
    digest: str,
    scheme: str,
    signing_key: Any,
    protected: bool = False,
    return_scripts: set[bytes] | None = None,
) -> None:
    """One preflight for typed Bitcoin, including headless and persisted callers.

    Standard digest/agent-operation callers remain compatible. Protected keypath
    requests cannot use that exception to omit or replace their typed context.
    """
    if vault_bitcoin.needs_ecdsa_preflight(signing_context):
        try:
            vault_bitcoin.preflight_ecdsa_context(signing_context)
            if scheme != vault_bitcoin.ECDSA_SCHEME:
                raise ProtectedBitcoinTypeMismatchError("new Bitcoin contexts require ecdsa-secp256k1-der")
            vault_bitcoin.validate_ecdsa_context(
                signing_context, expected_digest=digest,
                public_key=require_compressed_signing_public_key(signing_key), return_scripts=return_scripts,
            )
        except vault_bitcoin.BitcoinTypeMismatchError as exc:
            raise ProtectedBitcoinTypeMismatchError(str(exc)) from exc
        except vault_bitcoin.BitcoinContextError as exc:
            raise InvalidSigningContextError(str(exc)) from exc
        return
    if not isinstance(signing_context, dict) or signing_context.get("kind") != vault_bitcoin.BITCOIN_CONTEXT_KIND:
        if vault_arbitrary.is_arbitrary_or_message_context(signing_context):
            return
        if protected and scheme == vault_bitcoin.BITCOIN_SCHEME:
            raise InvalidSigningContextError(
                "protected Bitcoin signing requires a verifiable signing_context"
                if signing_context is None else
                "schnorr-secp256k1-bip341-keypath requires a bitcoin-taproot-keypath-v1 signing_context"
            )
        return
    public_key = require_compressed_signing_public_key(signing_key)
    try:
        vault_bitcoin.validate_scheme_pairing(
            signing_context, expected_digest=digest, scheme=scheme, compressed_public_key=public_key,
        )
    except vault_bitcoin.BitcoinContextError as exc:
        raise InvalidSigningContextError(str(exc)) from exc


def _is_new_bitcoin_delivery(delivery: Any) -> bool:
    if type(delivery) is not dict:
        return False
    if any(key in delivery for key in ("bitcoin_identity", "bitcoin_cohort")) or vault_bitcoin.needs_ecdsa_preflight(delivery.get("signing_context")):
        return True
    operation = delivery.get("operation_context")
    release = operation.get("release") if type(operation) is dict else None
    return type(release) is dict and vault_bitcoin.needs_ecdsa_preflight(release.get("signingContext"))


def validate_new_bitcoin_selection(
    row: dict[str, Any], signing_context: Any, *, scheme: str, derivation: dict[str, Any] | None,
) -> None:
    """New-kind pairing refusals precede ordinary/HD key lookup and custody."""
    if not vault_bitcoin.needs_ecdsa_preflight(signing_context):
        return
    if scheme != vault_bitcoin.ECDSA_SCHEME:
        raise ProtectedBitcoinTypeMismatchError("new Bitcoin contexts require ecdsa-secp256k1-der")
    if row.get("kind") != "keypair" or row.get("protection") != "protected":
        raise ProtectedBitcoinUnsupportedError("new Bitcoin typed contexts require a protected signing key")
    if row.get("signer_kind") == vault_hd.SIGNER_KIND:
        if (derivation is None or derivation.get("chain") != "bitcoin"
                or derivation.get("address_type") != signing_context.get("addressType")):
            raise ProtectedBitcoinTypeMismatchError("new Bitcoin context must match its explicit HD Bitcoin selector")
    elif derivation is not None:
        raise ProtectedBitcoinTypeMismatchError("ordinary Bitcoin requests must not have HD selectors")


def _capture_protected_bitcoin_identity(
    row: dict[str, Any], signing_context: dict[str, Any], *, derivation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Capture initial saved authority; never derive it from a late release/name."""
    from vibe import vault_sandbox_release

    signer = "local" if row.get("signer_kind") is None else row["signer_kind"]
    if type(signing_context) is not dict or type(signing_context.get("kind")) is not str or signing_context["kind"] not in vault_bitcoin.ECDSA_CONTEXT_TYPES:
        raise InvalidSigningContextError("protected Bitcoin request is missing its typed signing context")
    if row.get("kind") != "keypair" or row.get("protection") != "protected":
        raise InvalidSigningContextError("new Bitcoin typed contexts require a protected signing key")
    if signer == vault_hd.SIGNER_KIND:
        validate_new_bitcoin_selection(row, signing_context, scheme=vault_bitcoin.ECDSA_SCHEME, derivation=derivation)
    elif signer == "local":
        if derivation is not None:
            raise ProtectedBitcoinTypeMismatchError("ordinary Bitcoin requests must not have HD selectors")
    else:
        raise ProtectedBitcoinUnsupportedError("unsupported protected Bitcoin signer")
    support = vault_sandbox_release.current_support()
    if support is None:
        raise ProtectedBitcoinUnsupportedError("the trusted sandbox pin does not support this protected Bitcoin type")
    types = support.hd_input_types if signer == vault_hd.SIGNER_KIND else support.ordinary_input_types
    if signing_context.get("addressType") not in types:
        raise ProtectedBitcoinUnsupportedError("the trusted sandbox pin does not support this protected Bitcoin type")
    point = require_compressed_signing_public_key(_row_signing_public_key(row, derivation=derivation))
    envelope = {key: row.get(key) for key in ("ciphertext", "nonce", "wrap_meta")}
    if not all(type(value) is str and value for value in envelope.values()):
        raise InvalidRequestError("protected Bitcoin requires a complete stored envelope")
    try:
        vault_bitcoin._bounded_json_size(envelope, maximum=vault_bitcoin.MAX_NON_PROOF_BYTES)
    except vault_bitcoin.BitcoinContextError as exc:
        raise InvalidRequestError(str(exc)) from exc
    raw_envelope = json.dumps(
        [envelope["ciphertext"], envelope["nonce"], envelope["wrap_meta"]],
        separators=(",", ":"), ensure_ascii=True,
    ).encode("utf-8")
    return {
        "signing_key": {"secret_id": row["id"], "public_key": point, "envelope_sha256": hashlib.sha256(raw_envelope).hexdigest()},
        "bitcoin_identity": {"kind": "keypair", "protection": "protected", "signer_kind": signer},
        "bitcoin_cohort": support.cohort,
    }


def _require_current_protected_bitcoin_identity(
    conn: Connection, request_row: dict[str, Any], delivery: dict[str, Any], *, require_release: bool = False,
) -> dict[str, Any]:
    from storage import resource_access_service
    from vibe import vault_sandbox_release
    from vibe.authorization import default_authorization_context

    try:
        vault_bitcoin.preflight_ecdsa_operation({"delivery": delivery})
    except vault_bitcoin.BitcoinContextError as exc:
        raise InvalidRequestError(str(exc)) from exc
    if request_row.get("request_type") != "sign" or request_row.get("status") != "pending":
        raise InvalidRequestError("protected Bitcoin request is not pending")
    name = request_row.get("secret_name")
    current = _require_row(conn, name)
    captured_key = delivery.get("signing_key")
    if type(captured_key) is not dict or set(captured_key) != {"secret_id", "public_key", "envelope_sha256"} or current["id"] != captured_key.get("secret_id"):
        raise InvalidRequestError("protected Bitcoin saved signing identity changed")
    requester = _loads(request_row.get("requester"))
    original_context = resource_access_service.resource_user_context_from_metadata(requester)
    if original_context is None:
        if resource_access_service.metadata_has_remote_resource_context(requester):
            raise VaultSecretAccessError("original Vault requester authority is no longer available")
        original_context = default_authorization_context()
    _require_secret_resource_access(conn, current, original_context)
    session_id = requester.get("session_id") if isinstance(requester, dict) else None
    _require_request_session_authority(conn, session_id, original_context)
    support = vault_sandbox_release.current_support()
    if support is None or delivery.get("bitcoin_cohort") != support.cohort:
        raise ProtectedBitcoinCohortChangedError("protected Bitcoin sandbox cohort changed; recreate after updating")
    captured = _capture_protected_bitcoin_identity(current, delivery.get("signing_context"), derivation=delivery.get("derivation"))
    if any(delivery.get(key) != value for key, value in captured.items()):
        raise InvalidRequestError("protected Bitcoin saved signing identity changed")
    validate_bitcoin_signing_context(
        delivery.get("signing_context"), digest=delivery.get("digest"), scheme=delivery.get("scheme"),
        signing_key=_row_signing_public_key(current, derivation=delivery.get("derivation")), protected=True,
        return_scripts=protected_hd_bitcoin_return_scripts(current, delivery.get("derivation")),
    )
    operation = delivery.get("operation_context")
    if operation is not None or require_release:
        expected_release = {
            "name": name, "scheme": vault_bitcoin.ECDSA_SCHEME, "digest": delivery.get("digest"),
            "publicKey": captured_key["public_key"], "signingContext": delivery.get("signing_context"),
            "signingKey": captured_key,
            "sandboxCohort": {key: delivery["bitcoin_cohort"][key] for key in ("buildHash", "manifestHash")},
            **({"derivation": delivery.get("derivation")} if current.get("signer_kind") == vault_hd.SIGNER_KIND else {}),
        }
        if type(operation) is not dict or operation.get("release") != expected_release or operation.get("requestId") != request_row["id"] or operation.get("purpose") != "sign" or type(operation.get("v")) is not int or operation["v"] != 2:
            raise InvalidRequestError("protected Bitcoin release does not match its initial signing capture")
    return current


def _validate_persisted_signing_context(conn: Connection, name: str, delivery: dict[str, Any], *, require_snapshot: bool = False) -> None:
    """Re-check a stored sign request against the key as it is now, before it is claimed or settled."""
    context = delivery.get("signing_context")
    scheme = delivery.get("scheme")
    row = _require_row(conn, name)
    selection = delivery.get("derivation")
    signing_key = _row_signing_public_key(row, derivation=selection, scheme=scheme, signing_context=context)
    protected = row.get("protection") == "protected"
    if row.get("signer_kind") == vault_hd.SIGNER_KIND:
        if delivery.get("signing_key") != hd_signing_binding(row, selection):
            raise InvalidRequestError("HD signing record does not match the sign request")
        if protected:
            try:
                vault_protected_hd.validate_context(selection, context, digest=delivery.get("digest"), message_hex=delivery.get("message_hex"))
            except ValueError as exc:
                raise InvalidSigningContextError(str(exc)) from exc
            operation = delivery.get("operation_context")
            if operation is not None or require_snapshot:
                expected_release = {
                    "name": name, "scheme": scheme, "publicKey": signing_key["public_key"],
                    "derivation": selection, "signingKey": delivery["signing_key"], "signingContext": context,
                    **({"messageHex": delivery.get("message_hex")} if scheme == vault_solana.SCHEME else {"digest": delivery.get("digest")}),
                    **({"sandboxCohort": {key: delivery["bitcoin_cohort"][key] for key in ("buildHash", "manifestHash")}}
                       if _is_new_bitcoin_delivery(delivery) else {}),
                }
                if (not isinstance(operation, dict) or operation.get("purpose") != "sign"
                        or operation.get("release") != expected_release):
                    raise InvalidRequestError("protected HD signed snapshot does not match the sign request")
    validate_signing_pairing(
        context, scheme=scheme, message_hex=delivery.get("message_hex"), signing_key=signing_key, protected=protected,
    )
    validate_arbitrary_signing_context(
        context, scheme=scheme, digest=delivery.get("digest"), message_hex=delivery.get("message_hex"),
        signing_key=signing_key, protected=protected,
    )
    if scheme == vault_solana.SCHEME and row.get("signer_kind") != vault_hd.SIGNER_KIND and (protected or "signing_key" in delivery):
        pinned = delivery.get("signing_key")
        if (
            not protected
            or row.get("kind") != "keypair"
            or row.get("signer_kind") not in (None, "local")
            or not isinstance(pinned, dict)
            or pinned != {"secret_id": row["id"], "public_key": vault_solana.require_public_key(signing_key)}
        ):
            raise InvalidRequestError("protected signing record does not match the sign request")
    if scheme != vault_bitcoin.BITCOIN_SCHEME and not vault_bitcoin.needs_ecdsa_preflight(context) and not (
        isinstance(context, dict) and context.get("kind") == vault_bitcoin.BITCOIN_CONTEXT_KIND
    ):
        return
    validate_bitcoin_signing_context(
        context, digest=delivery.get("digest"), scheme=scheme, signing_key=signing_key, protected=protected,
        return_scripts=protected_hd_bitcoin_return_scripts(row, selection) if vault_bitcoin.needs_ecdsa_preflight(context) else None,
    )


def _require_matching_sign_request(
    delivery: dict[str, Any], *, scheme: str, digest: str | None, message_hex: str | None,
    signing_context: dict[str, Any] | None = None, derivation: dict[str, Any] | None = None,
) -> None:
    digest, message_hex = normalize_sign_input(scheme, digest=digest, message_hex=message_hex)
    if (
        delivery.get("derivation") != derivation
        or delivery.get("scheme") != scheme
        or delivery.get("digest") != digest
        or delivery.get("message_hex") != message_hex
    ):
        raise InvalidRequestError("signature payload does not match the sign request")
    if (signing_context is not None or "signing_key" in delivery) and delivery.get("signing_context") != signing_context:
        raise InvalidRequestError("signature payload does not match the sign request")


def _reject_unsignable_keypair(row: dict[str, Any], name: str) -> None:
    if not _secret_agent_per_use_signable(row):
        raise InvalidRequestError(f"{name} is not per-use signable")


def _reject_keypair_value_delivery(row: dict[str, Any], name: str) -> None:
    if not _secret_access_requestable(row):
        raise KeypairNotValueDeliverableError(f"{name} is not a static value; use vault_sign for a signing key")


def _audit_reference_secret_names(
    conn: Connection,
    *,
    secret_name: str | None,
    request_id: str | None,
    grant_id: str | None,
) -> list[str]:
    names = {str(secret_name)} if secret_name else set()
    if request_id:
        new_bitcoin = _new_bitcoin_list_predicate()
        request_row = conn.execute(select(
            vault_requests.c.secret_name,
            case((new_bitcoin, None), else_=vault_requests.c.delivery).label("delivery"),
        ).where(vault_requests.c.id == request_id)).mappings().first()
        if request_row is not None:
            names.update(_request_member_names(dict(request_row)))
    if grant_id:
        grant_row = conn.execute(select(vault_grants).where(vault_grants.c.id == grant_id)).mappings().first()
        if grant_row is not None:
            names.update(_grant_member_names(dict(grant_row)))
    return sorted(name for name in names if name)


def _build_audit_access_snapshot(conn: Connection, names: list[str]) -> dict[str, Any] | None:
    from storage import resource_access_service

    normalized_names = sorted({str(name) for name in names if str(name)})
    if not normalized_names:
        return None
    secret_rows = {
        str(row["name"]): dict(row)
        for row in conn.execute(select(vault_secrets).where(vault_secrets.c.name.in_(normalized_names))).mappings()
    }
    resources: list[dict[str, Any]] = []
    for name in normalized_names:
        secret_row = secret_rows.get(name)
        if secret_row is None:
            continue
        resource_id = str(secret_row.get("id") or "")
        if not resource_id:
            continue
        resources.append(
            {
                "name": name,
                "resource_id": resource_id,
                "policy": resource_access_service.get_resource_policy(
                    "vault_secret",
                    resource_id,
                    connection=conn,
                ),
            }
        )
    return {"version": 1, "resources": resources} if resources else None


def _audit_public_row(row: dict[str, Any]) -> dict[str, Any]:
    payload = dict(row)
    delivery = _loads(payload.get("delivery"))
    if isinstance(delivery, dict) and _AUDIT_ACCESS_SNAPSHOT_KEY in delivery:
        delivery.pop(_AUDIT_ACCESS_SNAPSHOT_KEY, None)
        payload["delivery"] = json.dumps(delivery) if delivery else None
    return payload


def audit(
    conn: Connection,
    event: str,
    *,
    secret_name: str | None = None,
    requester: Any = None,
    delivery: Any = None,
    request_id: str | None = None,
    grant_id: str | None = None,
    access_snapshot: dict[str, Any] | None = None,
) -> None:
    """Append one audit row. Callers pass only non-secret summaries."""
    snapshot = access_snapshot or _build_audit_access_snapshot(
        conn,
        _audit_reference_secret_names(
            conn,
            secret_name=secret_name,
            request_id=request_id,
            grant_id=grant_id,
        ),
    )
    stored_delivery = delivery
    if snapshot is not None and (delivery is None or isinstance(delivery, dict)):
        stored_delivery = dict(delivery or {})
        stored_delivery[_AUDIT_ACCESS_SNAPSHOT_KEY] = snapshot
        if event in {"proxied", "delivered"}:
            from storage.compatibility import permits_compact_writes
            from storage.vault_snapshots import intern

            if permits_compact_writes(conn):
                stored_delivery[_AUDIT_ACCESS_SNAPSHOT_KEY] = {"ref": intern(conn, snapshot)}
    # The audit trail is a non-secret summary, and callers now hand it the same
    # requester payload the request row stores. That payload may carry the
    # internal authorization snapshot, which belongs to the request's deferred
    # consumers rather than to a log surface, so it is dropped here once for
    # every event instead of at each call site.
    stored_requester = _public_requester_payload(requester)
    conn.execute(
        vault_audit.insert().values(
            id=_id("vau"),
            ts=_now(),
            event=event,
            secret_name=secret_name,
            requester=json.dumps(stored_requester) if stored_requester is not None else None,
            delivery=json.dumps(stored_delivery) if stored_delivery is not None else None,
            request_id=request_id,
            grant_id=grant_id,
        )
    )


def _select_vault_secret_states():
    side = vault_temporary_lifetimes.c
    return select(
        vault_secrets,
        side.request_id.label("temporary_request_id"),
        side.expires_at.label("temporary_expires_at"),
        side.parent_updated_at.label("temporary_parent_updated_at"),
    ).select_from(vault_secrets.outerjoin(vault_temporary_lifetimes, vault_secrets.c.id == side.secret_id))


def _require_row(conn: Connection, name: str) -> dict[str, Any]:
    row = conn.execute(_select_vault_secret_states().where(vault_secrets.c.name == name)).mappings().first()
    if row is None or vault_sources.gone(row):
        raise SecretNotFoundError(name)
    return dict(row)


def resolve_resource_access_context(user_context: Any = None):
    """Resolve request context for Vault ACL checks."""

    from storage import resource_access_service

    return resource_access_service.resolve_resource_access_context(user_context)


def _require_secret_resource_access(conn: Connection, row: dict[str, Any], user_context: Any) -> dict[str, Any]:
    """Return a secret row only when the caller may use its ACL resource."""

    from storage import resource_access_service

    resource_id = str(row.get("id") or "")
    if not resource_id or not resource_access_service.can_use_resource(
        user_context,
        "vault_secret",
        resource_id,
        connection=conn,
    ):
        raise VaultSecretAccessError("Vault secret access is not permitted.")
    return row


def _require_secret_resource_management(conn: Connection, row: dict[str, Any], user_context: Any) -> dict[str, Any]:
    """Return a secret row only when the caller may change its ACL resource."""

    from storage import resource_access_service

    context = resolve_resource_access_context(user_context)
    if not context.can_manage_instance:
        raise VaultSecretAccessError("Vault secret access is not permitted.")
    resource_id = str(row.get("id") or "")
    if not resource_id or not resource_access_service.can_manage_resource_acl(
        context,
        "vault_secret",
        resource_id,
        connection=conn,
    ):
        raise VaultSecretAccessError("Vault secret access is not permitted.")
    return row


def require_secret_create_access(*, user_context: Any = None):
    context = resolve_resource_access_context(user_context)
    if context.has_role("member"):
        return context
    raise VaultSecretAccessError("Vault secret access is not permitted.")


def require_instance_owner_access(*, user_context: Any = None):
    """Require the instance Owner (Passkey holder) for root-key and tier-upgrade operations."""
    context = resolve_resource_access_context(user_context)
    if context.is_instance_owner:
        return context
    raise VaultSecretAccessError("Only the instance owner can perform this Vault action.")


def require_secret_access(conn: Connection, name: str, *, user_context: Any = None) -> dict[str, Any]:
    """Look up a secret by name and require access to its id-backed ACL resource."""

    return _require_secret_resource_access(conn, _require_row(conn, name), resolve_resource_access_context(user_context))


def _require_secret_names_access(
    conn: Connection,
    names: list[str],
    *,
    user_context: Any = None,
    management: bool = False,
) -> None:
    context = resolve_resource_access_context(user_context)
    if context.has_role("member"):
        return
    member_names = sorted({str(name) for name in names if str(name)})
    if not member_names:
        raise VaultSecretAccessError("Vault secret access is not permitted.")
    secret_rows = {
        str(row["name"]): dict(row)
        for row in conn.execute(select(vault_secrets).where(vault_secrets.c.name.in_(member_names))).mappings()
    }
    if set(secret_rows) != set(member_names):
        raise VaultSecretAccessError("Vault secret access is not permitted.")
    require = _require_secret_resource_management if management else _require_secret_resource_access
    for name in member_names:
        require(conn, secret_rows[name], context)


def _require_grant_secret_access(
    conn: Connection,
    row: dict[str, Any],
    *,
    user_context: Any = None,
    management: bool = False,
) -> None:
    _require_secret_names_access(
        conn,
        _grant_member_names(row),
        user_context=user_context,
        management=management,
    )


def _register_created_secret_resource_policy(conn: Connection, secret_id: str, user_context: Any) -> None:
    """Register remote organization-created Vault secrets as private resources."""

    from storage import resource_access_service

    if not user_context.subject:
        return
    resource_access_service.ensure_resource_policy(
        conn,
        resource_kind="vault_secret",
        resource_id=secret_id,
        organization_id=user_context.organization_id,
        owner_user_id=user_context.subject,
        owner_email=user_context.email,
        access_level="private",
        created_by_user_id=user_context.subject,
        updated_by_user_id=user_context.subject,
    )


def _reserve_vault_setup(conn: Connection) -> None:
    """The shared first-write owner for setup, registration and protected create."""
    statement = sqlite_insert(state_meta).values(
        key=PROTECTED_VAULT_ESTABLISHMENT_LOCK_META_KEY, value_json="{}", updated_at=_now(),
    )
    conn.execute(statement.on_conflict_do_update(
        index_elements=[state_meta.c.key], set_={"updated_at": statement.excluded.updated_at},
    ))


def _vault_setup_row(conn: Connection):
    # Presence, not decodability, determines whether setup blocks a fresh enrollment.
    return conn.execute(select(state_meta.c.value_json).where(state_meta.c.key == vault_setup.META_KEY)).first()


def _read_vault_setup(conn: Connection) -> dict[str, Any] | None:
    row = _vault_setup_row(conn)
    return _parse_vault_setup(row.value_json) if row is not None else None


def _parse_vault_setup(raw: str) -> dict[str, Any]:
    try:
        stored = json.loads(raw)
        if (
            not isinstance(stored, dict)
            or type(stored.get("v")) is not int
            or stored["v"] != 1
            or not isinstance(stored.get("wrap_meta"), str)
        ):
            raise ValueError("invalid durable Vault setup")
        vault_setup.base_wrap_meta(stored["wrap_meta"])
        return stored
    except (ValueError, TypeError, RecursionError) as exc:
        raise SigningPolicyError("factor_unavailable", "Stored shared Vault setup is not usable") from exc


def _require_protected_current_root(conn: Connection, wrap_meta: str, fields: list[dict[str, Any]]) -> None:
    """Bind every record to the reserved root, without enrolling or promoting it.

    Legacy factorless custody remains usable. The policy proof codec is not the
    root codec: HD permits finite extension numbers and deeper bounded JSON.
    """
    raw = conn.execute(select(state_meta.c.value_json).where(state_meta.c.key == vault_setup.META_KEY)).scalar_one_or_none()
    try:
        if raw is not None:
            setup = json.loads(raw)
            if not isinstance(setup, dict) or type(setup.get("v")) is not int or setup["v"] != 1:
                raise ValueError("invalid durable Vault setup")
            current = setup.get("wrap_meta")
            vault_protected_hd.root_meta(current)
        else:
            current = _legacy_protected_vmk_wrap_meta(conn)
            if current is not None:
                vault_protected_hd.root_meta(current)
    except (ValueError, TypeError, RecursionError) as exc:
        raise SigningPolicyError("factor_unavailable", "Stored shared Vault root is not usable") from exc
    if current is None:
        if _has_any_webauthn_factor(conn):
            raise SigningPolicyError("factor_unavailable", "The existing authorization factor has no shared Vault root")
        raise ProtectedAuthzSetupRequiredError("protected creation requires the existing shared Vault root")
    try:
        matches = vault_protected_hd.same_root(current, wrap_meta) and all(
            vault_protected_hd.same_root(current, field["wrap_meta"]) for field in fields
        )
    except (ValueError, TypeError, RecursionError):
        matches = False
    if not matches:
        raise VaultAlreadyInitializedError("a different shared Vault root is already established")


def _persist_vault_setup(conn: Connection, base: dict[str, Any], **creation: Any) -> dict[str, Any]:
    stored = {"v": 1, "wrap_meta": json.dumps(base, ensure_ascii=False), "created_at": _now(), **creation}
    conn.execute(state_meta.insert().values(key=vault_setup.META_KEY, value_json=json.dumps(stored), updated_at=_now()))
    return stored


def _preserve_legacy_vault_setup(conn: Connection) -> dict[str, Any] | None:
    """Keep a valid old root before deleting records, without declaring enrollment.

    A factorless root stays factorless. Discovery/read does not promote; writers
    hold the setup reservation and never replace an already durable root.
    """
    try:
        stored = _read_vault_setup(conn)
    except SigningPolicyError:
        # An unreadable durable root must not reset enrollment or turn ordinary
        # item deletion into a repair ceremony. Leave that root untouched.
        return None
    if stored is not None:
        return stored
    raw = _legacy_protected_vmk_wrap_meta(conn)
    if raw is None:
        return None
    try:
        base = vault_setup.base_wrap_meta(raw)
    except vault_setup.SetupMetadataError:
        return None  # Old/corrupt envelopes remain untouched; deletion stays ordinary.
    return _persist_vault_setup(conn, base, factor_id=None, registration_sha256=None, source="legacy-record")


def _establish_vault_setup(
    conn: Connection, wrap_meta: Any, registration: dict[str, Any] | None, *, rp_id: str, origin: str,
) -> dict[str, Any]:
    """Called only after the first-write reservation, within the caller's transaction."""
    try:
        base = vault_setup.base_wrap_meta(wrap_meta)
        if base.get("rp_id", rp_id) != rp_id:
            raise vault_setup.SetupMetadataError("shared root RP does not match registration")
    except vault_setup.SetupMetadataError as exc:
        raise InvalidProtectedAuthzError(str(exc)) from exc
    existing = _read_vault_setup(conn)
    if existing is not None:
        if vault_policy.canonical_json(base) != vault_policy.canonical_json(vault_setup.base_wrap_meta(existing["wrap_meta"])):
            raise VaultAlreadyInitializedError("a different shared Vault root is already established")
        # Same-root reuse needs a matching, active verifiable factor, never just
        # an opaque root/credential ID. Legacy custody itself remains unaffected.
        factors = _usable_webauthn_factor_rows(conn, rp_id=rp_id)
        matching = [factor for factor in factors if vault_webauthn.b64decode(factor["credential_id"]) in vault_setup.credential_ids(base)]
        if not matching:
            raise SigningPolicyError("factor_unavailable", "The existing shared root has no active matching authorization factor")
        try:
            for factor in matching:
                vault_webauthn.validate_stored_public_key(factor["public_key"], factor["alg"])
        except (ValueError, TypeError) as exc:
            raise SigningPolicyError("factor_unavailable", "The existing shared root factor is not usable") from exc
        if registration is not None and (not isinstance(registration, dict)
                or vault_setup.registration_digest(registration) != existing.get("registration_sha256")):
            raise VaultAlreadyInitializedError("setup retry does not match the committed registration")
        return existing
    if _legacy_protected_vmk_wrap_meta(conn) is not None:
        raise VaultAlreadyInitializedError("a protected Vault root already exists; unlock it instead of re-initializing")
    if _has_any_webauthn_factor(conn):
        raise SigningPolicyError("factor_unavailable", "Attaching a root to an existing authorization factor is not supported; no new credential was enrolled")
    if not isinstance(registration, dict):
        raise ProtectedAuthzSetupRequiredError("shared Vault setup requires a Passkey registration")
    credential = registration.get("credential")
    try:
        vault_setup.validate_copies(base["copies"])
        credential_id = vault_webauthn.b64decode(credential["rawId"]) if isinstance(credential, dict) else b""
        if len(base["copies"]) != 1 or not credential_id or credential_id not in vault_setup.credential_ids(base):
            raise InvalidProtectedAuthzError("Passkey wrap copy does not match the registration credential")
        registration_sha256 = vault_setup.registration_digest(registration)
    except (ValueError, TypeError, KeyError) as exc:
        raise InvalidProtectedAuthzError("invalid setup credential binding") from exc
    result = register_webauthn_factor(conn, registration, rp_id=rp_id, origin=origin, establishment=True)
    stored = _persist_vault_setup(conn, base, factor_id=result["factor"]["id"], registration_sha256=registration_sha256,
                                 source="setup", challenge_id=registration["challenge_id"])
    audit(conn, "vault-setup-established", delivery={"factor_id": result["factor"]["id"]})
    return stored


@_secure_vault_write
def complete_vault_setup(
    conn: Connection, payload: dict[str, Any], *, rp_id: str, origin: str, user_context: Any = None,
) -> dict[str, Any]:
    if not isinstance(payload, dict) or set(payload) != {"wrap_meta", "authz_factor_registration"}:
        raise InvalidRequestError("setup requires wrap_meta and authz_factor_registration only")
    require_instance_owner_access(user_context=user_context)
    _reserve_vault_setup(conn)
    with conn.begin_nested():
        new_setup = _vault_setup_row(conn) is None
        stored = _establish_vault_setup(conn, payload["wrap_meta"], payload["authz_factor_registration"], rp_id=rp_id, origin=origin)
        if new_setup:
            _save_rotation_meta(conn, PASSKEY_SETTINGS_KEY, {**_passkey_settings(conn), "single_key_notice_dismissed": True})
        return {"ok": True, "exists": True, "wrap_meta": stored["wrap_meta"]}


def _protected_item_count(conn: Connection) -> int:
    return conn.execute(
        select(func.count()).select_from(vault_secrets).where(vault_secrets.c.protection == "protected")
    ).scalar_one()


def _standard_upgrade_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _conversion_in_flight(conn: Connection, cutoff: str) -> bool:
    staged = vault_standard_upgrade_staged.c
    if conn.execute(select(staged.verify_challenge_id).where(staged.expires_at > cutoff).limit(1)).first():
        return True
    # Only post-rebox commits block reset. Earlier challenges are invalidated by reset itself.
    challenge = vault_operation_challenges.c
    return conn.execute(select(challenge.id).where(
        challenge.consumed_at.is_(None), challenge.expires_at > cutoff,
        challenge.operation.in_((vault_standard_upgrade.COMMIT_OPERATION, vault_standard_upgrade.KEY_COMMIT_OPERATION)),
    ).limit(1)).first() is not None


def _read_rotation(conn: Connection) -> dict | None:
    raw = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == rotation.META_KEY))
    return _loads(raw)


def _clear_rotation(conn: Connection) -> None:
    conn.execute(state_meta.delete().where(state_meta.c.key == rotation.META_KEY))
    conn.execute(vault_operation_challenges.delete().where(
        vault_operation_challenges.c.operation.in_((rotation.AUTHORIZE, rotation.REGISTER, rotation.VERIFY)),
        vault_operation_challenges.c.consumed_at.is_(None),
    ))


def purge_expired_passkey_change(conn: Connection) -> None:
    # Ordinary status reads stay read-only. Re-check after obtaining SQLite's
    # writer: a different tab may already have replaced the expired slot.
    state = _read_rotation(conn)
    if state and state["expires_at"] <= _standard_upgrade_now_iso():
        with _secure_delete(conn):
            _reserve_vault_setup(conn)
            state = _read_rotation(conn)
            if state and state["expires_at"] <= _standard_upgrade_now_iso():
                _clear_rotation(conn)


def _reserve_upgrade_target(conn: Connection, name: str) -> None:
    _reserve_signing_policy_target(conn, name)
    state = _read_rotation(conn)
    if state and state["expires_at"] > _standard_upgrade_now_iso():
        raise StandardUpgradeError("passkey_change_in_flight", "passkey_change_in_flight")


def _paired_setup(conn: Connection) -> dict | None:
    """Only a durable custody map can identify a discarded slot whose label is gone."""
    row = _vault_setup_row(conn)
    stored = _loads(row.value_json) if row else None
    if not isinstance(stored, dict) or "custody_factor_ids" not in stored:
        return None
    ids = stored["custody_factor_ids"]
    if (type(stored.get("v")) is not int or stored["v"] != 1 or stored.get("source") != "setup"
            or not isinstance(ids, list) or len(ids) != 2 or not all(isinstance(i, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", i) for i in ids)
            or ids[0] == ids[1] or stored.get("factor_id") not in ids or not isinstance(stored.get("wrap_meta"), str)
            or not isinstance(stored.get("registration_sha256"), str) or not stored["registration_sha256"]):
        raise ValueError("invalid paired setup")
    return stored


def _paired_rotation_root(conn: Connection, setup: dict, rp_id: str, count: int, target: str | None) -> _StandardUpgradeRootState:
    ids = setup["custody_factor_ids"]
    raw = setup["wrap_meta"]
    base = _parse_json_no_duplicate_keys(raw)
    if not isinstance(base, dict) or vault_setup.RECORD_FIELDS.intersection(base):
        raise ValueError("invalid paired base")
    active = {row["id"]: row for row in _usable_webauthn_factor_rows(conn, rp_id=rp_id)}
    if not all(fid in active for fid in ids):
        raise ValueError("missing custody factor")
    factors = [{"factorId": fid, "credentialId": active[fid]["credential_id"]} for fid in ids]
    # Status can offer a change if either direction works. A named target must
    # never authorize its own removal. The entire old base still binds Tap 1.
    for index, fid in enumerate(ids):
        if fid == target:
            continue
        try:
            surviving = rotation.surviving_base(base, index)
            rotation.validate_base(surviving, rp_id)
            if surviving["copies"][0]["credential_id"] != active[fid]["credential_id"]:
                continue
            vault_webauthn.validate_stored_public_key(active[fid]["public_key"], active[fid]["alg"])
            unanimous = _collect_unanimous_protected_root(conn, rp_id=rp_id, survivor_index=index)
            if count and (not unanimous or unanimous[1] != vault_policy.canonical_json(surviving)):
                continue
        except (ValueError, TypeError, StandardUpgradeError):
            continue
        return _StandardUpgradeRootState(raw, factors, False, vault_policy.canonical_json(base), vault_policy.identity_hash(base))
    raise ValueError("no usable surviving copy")


def _rotation_root(conn: Connection, rp_id: str, count: int, target: str | None = None) -> _StandardUpgradeRootState:
    from vibe import vault_sandbox_release

    if not vault_sandbox_release.supports_passkey_change():
        raise VaultPasskeyChangeError("sandbox_unsupported")
    if _conversion_in_flight(conn, _standard_upgrade_now_iso()):
        raise VaultPasskeyChangeError("conversion_in_flight")
    try:
        paired = _paired_setup(conn)
        if paired:
            return _paired_rotation_root(conn, paired, rp_id, count, target)
        root = _resolve_standard_upgrade_root_and_factors(conn, rp_id=rp_id)
        base = json.loads(root.canonical_base_json)
        rotation.validate_base(base, rp_id)
        if len(root.factors) != len(base["copies"]) or any(
            not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", f["factorId"]) for f in root.factors
        ):
            raise VaultPasskeyChangeError("factor_unavailable")
        if not root.requires_root_attestation:
            # The conversion resolver checks unanimity only for unproven roots.
            stored = _read_vault_setup(conn)
            unanimous = _collect_unanimous_protected_root(conn, rp_id=rp_id)
            if ((count and (not unanimous or unanimous[1] != root.canonical_base_json))
                    or stored["factor_id"] not in {f["factorId"] for f in root.factors}):
                raise VaultPasskeyChangeError("factor_unavailable")
        return root
    except StandardUpgradeError as exc:
        missing = (exc.code == "vault_standard_upgrade_legacy_registration_missing"
                   and (_read_vault_setup(conn) or {}).get("source") != "setup")
        raise VaultPasskeyChangeError("legacy_registration_missing" if missing else "factor_unavailable") from exc
    except (ValueError, TypeError, RecursionError) as exc:
        raise VaultPasskeyChangeError("factor_unavailable") from exc


def _passkey_settings(conn: Connection) -> dict:
    value = _loads(conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == PASSKEY_SETTINGS_KEY)))
    if not isinstance(value, dict):
        return {}
    drift = value.get("drifted_since")
    if not isinstance(drift, dict):
        value.pop("drifted_since", None)
    else:
        value["drifted_since"] = {
            fid: ts for fid, ts in drift.items()
            if isinstance(ts, str) and ts.endswith(("+00:00", "Z")) and _parse_iso_datetime(ts)
        }
    return value


def _save_passkey_drift(conn: Connection, settings: dict, drift: dict[str, str]) -> None:
    if settings.get("drifted_since", {}) == drift:
        return
    if drift:
        settings["drifted_since"] = drift
    else:
        settings.pop("drifted_since", None)
    _save_rotation_meta(conn, PASSKEY_SETTINGS_KEY, settings)


def _prune_passkey_drift(conn: Connection, survivor: str | None = None) -> None:
    settings = _passkey_settings(conn)
    drift = settings.get("drifted_since", {})
    _save_passkey_drift(conn, settings, {fid: ts for fid, ts in drift.items() if fid == survivor})


def _verified_surface(value: Any) -> bool:
    fields = {"device_class": _PASSKEY_DIAGNOSTIC_DEVICE_CLASSES, "source_surface": _PASSKEY_DIAGNOSTIC_SOURCE_SURFACES,
              "browser_family": _PASSKEY_DIAGNOSTIC_BROWSER_FAMILIES}
    return (isinstance(value, dict) and value.keys() == fields.keys()
            and all(isinstance(value[k], str) and value[k] in choices for k, choices in fields.items()))


def _verified_surfaces(row) -> list[dict]:
    saved = _loads(row["verified_surfaces_json"])
    return [s for s in saved[-32:] if _verified_surface(s)] if isinstance(saved, list) else []


def _passkey_summary(row, drift: dict[str, str]) -> dict:
    surfaces = _verified_surfaces(row)
    provider = row["provider_id"] if row["aaguid"] else None
    try:
        name_tag = _webauthn_name_tag(_decode_persisted_webauthn_user_handle(row["user_handle"]))
    except InvalidProtectedAuthzError:
        name_tag = None  # Legacy or unreadable handles have no reliable display hint.
    return {
        "name_tag": name_tag,
        "id": row["id"], "created_at": row["created_at"], "last_verified_at": row["last_verified_at"],
        "provider_id": provider, "independence": "unverified" if provider in (None, "unknown") else "verified",
        "status": row["status"] or "active", "is_legacy": row["aaguid"] is None,
        "drifted_at": drift.get(row["id"]) if row["status"] == "drifted" else None,
        "verified_browser_count": len({s["browser_family"] for s in surfaces}),
        "verified_device_count": len({s["device_class"] for s in surfaces}),
    }


def _rollback_pending(conn: Connection) -> bool:
    return conn.scalar(select(state_meta.c.key).where(state_meta.c.key == rotation.REVOKE_ROLLBACK)) is not None


@_secure_vault_write
def _clear_revoke_rollback(conn: Connection, *, superseded: dict | None = None) -> bool:
    deleted = conn.execute(state_meta.delete().where(state_meta.c.key == rotation.REVOKE_ROLLBACK))
    if deleted.rowcount:
        mark_wal_cleanup_owed(conn, None)
        if superseded:
            audit(conn, "vault-passkey-revoke-rollback-superseded", delivery=superseded)
        else:
            audit(conn, "vault-passkey-revoke-rollback-cleared", delivery={})
    return bool(deleted.rowcount)


def _expire_superseded_rollback(conn: Connection, rp_id: str) -> None:
    # An older binary can rotate the root without knowing about the rollback
    # slot. Never infer supersession from missing setup or unusable custody.
    def mismatch() -> tuple[str, str] | None:
        raw = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == rotation.REVOKE_ROLLBACK))
        if not isinstance(raw, str):
            return None
        try:
            expected = _parse_json_no_duplicate_keys(raw, max_bytes=rotation.MAX_ROLLBACK_BYTES)["new_root_sha256"]
            if not rotation.TAG.fullmatch(expected):
                return None
            setup = _read_vault_setup(conn)
            if not setup:
                return None
            base = _parse_json_no_duplicate_keys(setup["wrap_meta"])
            rotation.validate_base(base, rp_id)
            active = vault_policy.identity_hash(base)
            return (expected, active) if active != expected else None
        except (KeyError, TypeError, ValueError, RecursionError, SigningPolicyError):
            return None

    # Keep ordinary status reads read-only. Recheck both sides under the same
    # writer reservation as the delete and audit, before opening a read snapshot.
    if not mismatch():
        return
    with _secure_delete(conn):
        _reserve_vault_setup(conn)
        changed = mismatch()
        if not changed:
            return
        expected, active = changed
        try:
            root = _rotation_root(conn, rp_id, _protected_item_count(conn))
        except (VaultPasskeyChangeError, SigningPolicyError):
            return
        if not root.requires_root_attestation and root.root_sha256 == active:
            _clear_revoke_rollback(conn, superseded={"old_new_root_sha256": expected, "active_root_sha256": active})


def _verify_revoke_open(conn: Connection, payload: dict) -> None:
    raw = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == rotation.REVOKE_ROLLBACK))
    if raw is None:
        return  # Another tab already confirmed the opened root.
    try:
        backup = json.loads(raw)
        setup = _read_vault_setup(conn)
        if not setup or not isinstance(backup, dict):
            raise ValueError("unavailable root")
        active = vault_policy.identity_hash(vault_setup.base_wrap_meta(setup["wrap_meta"]))
        commitment = hashlib.sha256(bytes.fromhex(payload["rollback_clear_proof"])).hexdigest()
        if (payload["factor_id"] != backup["surviving_factor_id"] or setup.get("factor_id") != payload["factor_id"]
                or active != backup["new_root_sha256"] or active != payload.get("root_sha256", active)
                or not hmac.compare_digest(commitment, backup["clear_token_sha256"])):
            raise ValueError("invalid rollback proof")
    except (KeyError, ValueError, TypeError, SigningPolicyError) as exc:
        raise VaultPasskeyChangeError("proof_mismatch", 403) from exc
    _clear_revoke_rollback(conn)


def _prune_revoke_headers(conn: Connection, secret_id: str, fields: list[str] | None = None) -> None:
    raw = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == rotation.REVOKE_ROLLBACK))
    if raw is None:
        return
    try:
        if not isinstance(raw, str):
            raise ValueError("invalid rollback encoding")
        backup = _parse_json_no_duplicate_keys(raw, max_bytes=rotation.MAX_ROLLBACK_BYTES)
        headers = backup["old_dek_headers"]
        if not isinstance(headers, dict):
            raise ValueError("invalid rollback headers")
    except (KeyError, TypeError, ValueError, RecursionError):
        # Preserve the slot and custody guard. Damage to recovery metadata must
        # not block a live record edit or put any of the damaged bytes in audit.
        audit(conn, "vault-passkey-revoke-rollback-unreadable", delivery={})
        return
    prefix = secret_id + ":"
    keys = [prefix + field for field in fields] if fields is not None else [k for k in headers if k.startswith(prefix)]
    previous = len(headers)
    for key in keys:
        headers.pop(key, None)
    if len(headers) != previous:
        _save_rotation_meta(conn, rotation.REVOKE_ROLLBACK, backup)
        mark_wal_cleanup_owed(conn, None)


@_secure_vault_write
def record_passkey_status(conn: Connection, action: str, payload: Any, *, user_context: Any = None) -> dict:
    require_instance_owner_access(user_context=user_context)
    if not isinstance(payload, dict) or not isinstance(payload.get("factor_id"), str) or not payload["factor_id"]:
        raise VaultPasskeyChangeError("invalid_request", 400)
    surface = {k: v for k, v in payload.items() if k not in ("factor_id", "probe_fp", "root_sha256", "rollback_clear_proof")}
    if action == "verified":
        if not _verified_surface(surface) or any(
            k in payload and (not isinstance(payload[k], str) or not rotation.TAG.fullmatch(payload[k]))
            for k in ("probe_fp", "root_sha256", "rollback_clear_proof")
        ):
            raise VaultPasskeyChangeError("invalid_request", 400)
    elif action != "drifted" or set(payload) != {"factor_id"}:
        raise VaultPasskeyChangeError("invalid_request", 400)
    _reserve_vault_setup(conn)
    c = vault_auth_factors.c
    factor = conn.execute(select(vault_auth_factors).where(
        c.id == payload["factor_id"], c.kind == "webauthn", c.disabled_at.is_(None),
    )).mappings().first()
    if not factor:
        if "rollback_clear_proof" in payload and _rollback_pending(conn):
            raise VaultPasskeyChangeError("proof_mismatch", 403)
        raise VaultPasskeyChangeError("factor_unavailable", 404)
    now = _now()
    changes = {"updated_at": now, "status": "drifted"}
    if action == "verified":
        surfaces = [s for s in _verified_surfaces(factor) if s != surface] + [surface]
        changes.update(status="active", last_verified_at=now, verified_surfaces_json=json.dumps(surfaces[-32:]))
        if "probe_fp" in payload:
            changes["probe_fp"] = payload["probe_fp"]
        if "rollback_clear_proof" in payload:
            _verify_revoke_open(conn, payload)
    # Assertions and repeat reports both move updated_at, not the onset of drift.
    settings = _passkey_settings(conn)
    drift = dict(settings.get("drifted_since", {}))
    if action == "verified":
        drift.pop(factor["id"], None)
    elif factor["status"] != "drifted" or factor["id"] not in drift:
        drift[factor["id"]] = now
    _save_passkey_drift(conn, settings, drift)
    conn.execute(vault_auth_factors.update().where(c.id == factor["id"]).values(**changes))
    return {"ok": True, "key": _passkey_summary({**factor, **changes}, drift)}


def get_vault_passkey_status(
    conn: Connection, *, user_context: Any = None, owner_session_ok: bool | None = None,
) -> dict[str, Any]:
    context = resolve_resource_access_context(user_context)
    if not context.can_manage_instance:
        raise VaultSecretAccessError("Vault settings access is not permitted.")
    is_owner = context.is_instance_owner and (owner_session_ok is None or owner_session_ok is True)
    if is_owner:
        purge_expired_passkey_change(conn)
        _expire_superseded_rollback(conn, "sandbox.avibe.bot")
    # Pin one read snapshot even on SQLite connections where SELECT alone doesn't begin a transaction.
    with conn.begin_nested():
        protected_count = _protected_item_count(conn)
        setup = _vault_setup_row(conn)
        configured = setup is not None or protected_count > 0 or _has_any_webauthn_factor(conn)
        factors = _usable_webauthn_factor_rows(conn, rp_id="sandbox.avibe.bot")
        active_count = len(factors)
        # An older registration-only factor does not necessarily have a VMK copy.
        legacy = configured
        try:
            paired = _paired_setup(conn)
            stored = paired or (_parse_vault_setup(setup.value_json) if setup else None)
            if stored:
                legacy = stored.get("source") != "setup"
            raw = stored["wrap_meta"] if stored else _legacy_protected_vmk_wrap_meta(conn)
            if paired:
                ids = paired["custody_factor_ids"]
                factors = sorted((f for f in factors if f["id"] in ids), key=lambda f: ids.index(f["id"]))
            elif raw:
                copies = vault_setup.base_wrap_meta(raw)["copies"]
                ids = [item.get("credential_id") for item in copies]
                factors = sorted((f for f in factors if f["credential_id"] in ids), key=lambda f: ids.index(f["credential_id"]))
            else:
                factors = []
        except (SigningPolicyError, ValueError, TypeError):
            factors = []
        status = {"configured": configured, "protected_count": protected_count, "key_count": len(factors),
                  "is_owner": is_owner, "can_change": False, "can_add": False, "can_reset": False}
        if not is_owner:
            return status
        staged = _read_rotation(conn)
        pending = _rollback_pending(conn)
        change_reason = "revoke_rollback_pending" if pending else None
        if not pending:
            try:
                _rotation_root(conn, "sandbox.avibe.bot", protected_count)
            except VaultPasskeyChangeError as exc:
                change_reason = exc.reason if configured else "no_protected_items"
        add_reason = change_reason or ("max_keys" if len(factors) == 2 else None)
        reason = None
        if configured:
            if protected_count:
                reason = "protected_items_exist"
            elif staged:
                reason = "passkey_change_in_flight"
            elif _conversion_in_flight(conn, _standard_upgrade_now_iso()):
                reason = "conversion_in_flight"
        settings = _passkey_settings(conn)
        drift = settings.get("drifted_since", {})
        return {
            **status, "keys": [_passkey_summary(f, drift) for f in factors], "max_keys": 2,
            "extra_authz_factor_count": active_count - len(factors), "revoke_rollback_pending": pending,
            "can_add": add_reason is None, "add_blocked_reason": add_reason,
            "single_key_notice_dismissed": configured and settings.get("single_key_notice_dismissed") is True,
            "can_reset": configured and reason is None, "reset_blocked_reason": reason,
            "can_change": change_reason is None, "change_blocked_reason": change_reason,
            "staged_change_state": staged["state"] if staged else None, "legacy": legacy,
        }


@_secure_vault_write
def reset_vault_passkey(conn: Connection, *, user_context: Any = None) -> dict[str, Any]:
    """Forget enrollment only under the same writer reservation as setup and Protected writes."""
    require_instance_owner_access(user_context=user_context)
    _reserve_vault_setup(conn)
    purge_expired_passkey_change(conn)
    if _read_rotation(conn):
        raise VaultPasskeyResetError("passkey_change_in_flight", "passkey_change_in_flight")
    with conn.begin_nested():
        cutoff = _standard_upgrade_now_iso()
        purge_expired_standard_upgrade_staged(conn, now_iso=cutoff)
        if _protected_item_count(conn):
            raise VaultPasskeyResetError(
                "protected_items_exist", "This vault still has Protected items, so the passkey can't be reset."
            )
        if _conversion_in_flight(conn, cutoff):
            raise VaultPasskeyResetError(
                "conversion_in_flight", "A move to Protected is in progress. Finish or cancel it before resetting the passkey."
            )
        if _vault_setup_row(conn) is None and not _has_any_webauthn_factor(conn):
            raise VaultPasskeyResetError("not_configured", "No passkey is set up for this vault.")

        cleared_rollback = _clear_revoke_rollback(conn)
        setup = conn.execute(state_meta.delete().where(state_meta.c.key == vault_setup.META_KEY))
        factors = conn.execute(vault_auth_factors.delete().where(vault_auth_factors.c.kind == "webauthn"))
        if not cleared_rollback and (setup.rowcount > 0 or factors.rowcount > 0):
            mark_wal_cleanup_owed(conn, None)
        _prune_passkey_drift(conn)
        challenges = conn.execute(
            vault_operation_challenges.delete().where(vault_operation_challenges.c.consumed_at.is_(None))
        )
        handle = conn.execute(state_meta.delete().where(state_meta.c.key == WEBAUTHN_USER_HANDLE_META_KEY))
        audit(conn, "vault-passkey-reset", delivery={
            "had_setup_row": setup.rowcount > 0,
            "removed_factor_count": factors.rowcount,
            "cleared_open_challenge_count": challenges.rowcount,
            "cleared_user_handle": handle.rowcount > 0, "cleared_revoke_rollback": cleared_rollback,
        })
        return {
            "ok": True, "reset": True,
            "passkey": get_vault_passkey_status(conn, user_context=user_context, owner_session_ok=True),
        }


def _new_challenge() -> tuple[str, str]:
    challenge = secrets.token_bytes(32)
    return vault_webauthn.b64encode(challenge), vault_webauthn.challenge_hash(challenge)


def _challenge_expiry(ttl_seconds: int = DEFAULT_AUTHZ_CHALLENGE_TTL_SECONDS) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)).isoformat()


def _stored_json_list(raw: str | None) -> list[str]:
    value = _loads(raw)
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if isinstance(item, str) and item]


def _factor_payload(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "kind": row.get("kind"),
        "label": row.get("label"),
        "rp_id": row.get("rp_id"),
        "credential_id": row.get("credential_id"),
        "alg": row.get("alg"),
        "transports": _stored_json_list(row.get("transports")),
        "created_at": row.get("created_at"),
        "last_used_at": row.get("last_used_at"),
    }


def _usable_webauthn_factor_rows(conn: Connection, *, rp_id: str) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in conn.execute(
            select(vault_auth_factors).where(
                vault_auth_factors.c.kind == "webauthn",
                vault_auth_factors.c.rp_id == rp_id,
                vault_auth_factors.c.disabled_at.is_(None),
            )
        ).mappings()
    ]


def _parse_persisted_webauthn_user_handle(raw: object) -> bytes:
    if not isinstance(raw, str):
        raise InvalidProtectedAuthzError("persisted WebAuthn user handle is invalid")
    try:
        value = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise InvalidProtectedAuthzError("persisted WebAuthn user handle is invalid") from exc
    return _decode_persisted_webauthn_user_handle(value)


def _decode_persisted_webauthn_user_handle(value: object) -> bytes:
    if not isinstance(value, str):
        raise InvalidProtectedAuthzError("persisted WebAuthn user handle is invalid")
    try:
        decoded = vault_webauthn.decode_user_handle(value)
    except vault_webauthn.WebAuthnVerificationError as exc:
        raise InvalidProtectedAuthzError("persisted WebAuthn user handle is invalid") from exc
    if len(decoded) != WEBAUTHN_USER_HANDLE_BYTES or vault_webauthn.b64encode(decoded) != value:
        raise InvalidProtectedAuthzError("persisted WebAuthn user handle is invalid")
    return decoded


def _read_persisted_webauthn_user_handle(conn: Connection) -> bytes | None:
    raw = conn.execute(
        select(state_meta.c.value_json).where(state_meta.c.key == WEBAUTHN_USER_HANDLE_META_KEY)
    ).scalar_one_or_none()
    if raw is None:
        return None
    return _parse_persisted_webauthn_user_handle(raw)


@_secure_vault_write
def _load_or_create_webauthn_user_handle(conn: Connection) -> bytes:
    candidate = vault_webauthn.b64encode(secrets.token_bytes(WEBAUTHN_USER_HANDLE_BYTES))
    statement = sqlite_insert(state_meta).values(
        key=WEBAUTHN_USER_HANDLE_META_KEY,
        value_json=json.dumps(candidate),
        updated_at=_now(),
    )
    # This is deliberately the first database operation in registration-options creation:
    # concurrent first callers must serialize on the state_meta key before any factor snapshot.
    conn.execute(statement.on_conflict_do_nothing(index_elements=[state_meta.c.key]))
    persisted = _read_persisted_webauthn_user_handle(conn)
    if persisted is None:
        raise InvalidProtectedAuthzError("WebAuthn user handle could not be initialized")
    return persisted


def _webauthn_name_tag(user_handle: bytes) -> str:
    return hashlib.sha256(_WEBAUTHN_USER_NAME_DOMAIN + user_handle).hexdigest()[:4]


def _webauthn_user(user_handle: bytes, instance_label: str | None) -> dict[str, str]:
    """Password managers may group by (rpId, name). Only the opaque id is an identity."""
    clean = re.sub(r"[^a-zA-Z0-9]+", "-", instance_label or "").strip("-").lower()
    label = clean[:24].rstrip("-") or "local"
    # Truncation must not turn a long test address into a production name.
    is_test_instance = (label == "test" or label.startswith("test-") or label.endswith("-test")
                        or clean.endswith("-test") or os.environ.get("AVIBE_VAULT_TEST_INSTANCE") == "1")
    if is_test_instance:
        prefix = f"avibe-{label}" if label == "test" or label.startswith("test-") else f"avibe-test-{label}"
        display_name = f"Avibe Test · {label}"
    else:
        prefix = f"avibe-vault-{label}"
        display_name = f"Avibe Vault · {label}"
    day = datetime.now().astimezone().strftime("%Y%m%d")
    return {"id": vault_webauthn.b64encode(user_handle), "name": f"{prefix}-{day}-{_webauthn_name_tag(user_handle)}",
            "displayName": display_name}


def _webauthn_assertion_user_handle_aliases(conn: Connection, payload: dict[str, Any], factor) -> tuple[bytes, ...]:
    if factor["user_handle"] is not None:
        return (_decode_persisted_webauthn_user_handle(factor["user_handle"]),)
    # Released sandbox clients serialized AuthenticatorAssertionResponse.userHandle with
    # bytesToBase64; pre-3.2.6 registration options therefore used these legacy bytes.
    aliases = [vault_webauthn.LEGACY_WEBAUTHN_USER_HANDLE]
    assertion = payload.get("assertion")
    response = assertion.get("response") if isinstance(assertion, dict) else None
    if not isinstance(response, dict) or response.get("userHandle") is None:
        # A pre-upgrade pending assertion may have no instance handle yet. Do not create one
        # merely to verify the historical credential or a null userHandle response.
        return tuple(aliases)
    current = _read_persisted_webauthn_user_handle(conn)
    if current is not None:
        aliases.append(current)
    return tuple(aliases)


def _has_any_webauthn_factor(conn: Connection) -> bool:
    return (
        conn.execute(
            select(vault_auth_factors.c.id)
            .where(
                vault_auth_factors.c.kind == "webauthn",
            )
            .limit(1)
        ).first()
        is not None
    )


def list_webauthn_auth_factors(conn: Connection, *, rp_id: str | None = None) -> list[dict[str, Any]]:
    stmt = select(vault_auth_factors).where(
        vault_auth_factors.c.kind == "webauthn",
        vault_auth_factors.c.disabled_at.is_(None),
    )
    if rp_id:
        stmt = stmt.where(vault_auth_factors.c.rp_id == rp_id)
    return [_factor_payload(dict(row)) for row in conn.execute(stmt).mappings()]


def _challenge_row(conn: Connection, challenge_id: str, *, operation: str) -> dict[str, Any]:
    row = conn.execute(
        select(vault_operation_challenges).where(
            vault_operation_challenges.c.id == challenge_id,
            vault_operation_challenges.c.operation == operation,
        )
    ).mappings().first()
    if row is None:
        raise InvalidProtectedAuthzError("protected operation challenge was not found")
    return dict(row)


def _reject_unusable_challenge(row: dict[str, Any]) -> None:
    if row.get("consumed_at"):
        raise InvalidProtectedAuthzError("protected operation challenge was already used")
    expires_at = _parse_iso_datetime(row.get("expires_at"))
    if expires_at is None or expires_at <= datetime.now(timezone.utc):
        raise InvalidProtectedAuthzError("protected operation challenge expired")


def _consume_challenge(conn: Connection, challenge_id: str, *, factor_id: str) -> None:
    result = conn.execute(
        vault_operation_challenges.update()
        .where(vault_operation_challenges.c.id == challenge_id, vault_operation_challenges.c.consumed_at.is_(None))
        .values(consumed_at=_now(), factor_id=factor_id)
    )
    if result.rowcount != 1:
        raise InvalidProtectedAuthzError("protected operation challenge was already used")


def _create_webauthn_assertion_challenge(
    conn: Connection,
    *,
    operation: str,
    rp_id: str,
    origin: str,
    factors: list[dict[str, Any]],
    ttl_seconds: int,
) -> dict[str, Any]:
    challenge, challenge_digest = _new_challenge()
    challenge_id = _id("vop")
    expires_at = _challenge_expiry(ttl_seconds)
    conn.execute(
        vault_operation_challenges.insert().values(
            id=challenge_id,
            operation=operation,
            secret_name=None,
            secret_id=None,
            secret_updated_at=None,
            challenge_hash=challenge_digest,
            rp_id=rp_id,
            origin=origin,
            expires_at=expires_at,
            created_at=_now(),
        )
    )
    allow_credentials = []
    for factor in factors:
        credential: dict[str, Any] = {
            "type": "public-key",
            "id": factor["credential_id"],
            "factor_id": factor["id"],
        }
        transports = _stored_json_list(factor.get("transports"))
        if transports:
            credential["transports"] = transports
        allow_credentials.append(credential)
    return {
        "challenge_id": challenge_id,
        "expires_at": expires_at,
        "webauthn": {
            "challenge": challenge,
            "rpId": rp_id,
            "userVerification": "required",
            "allowCredentials": allow_credentials,
        },
    }


@_secure_vault_write
def _verify_webauthn_operation_authz(
    conn: Connection,
    payload: dict[str, Any] | None,
    *,
    operation: str,
    required_rp_id: str | None = None,
    required_origin: str | None = None,
) -> tuple[str, dict[str, Any]]:
    if not isinstance(payload, dict):
        raise ProtectedAuthRequiredError("protected operation requires WebAuthn authorization")
    if payload.get("kind") != "webauthn":
        raise InvalidProtectedAuthzError("protected operation requires WebAuthn authorization")
    challenge_id = str(payload.get("challenge_id") or "").strip()
    factor_id = str(payload.get("factor_id") or "").strip()
    if not challenge_id or not factor_id:
        raise InvalidProtectedAuthzError("protected operation authorization is incomplete")
    challenge = _challenge_row(conn, challenge_id, operation=operation)
    _reject_unusable_challenge(challenge)
    if required_rp_id is not None and challenge.get("rp_id") != required_rp_id:
        raise InvalidProtectedAuthzError("protected operation authorization RP mismatch")
    if required_origin is not None and challenge.get("origin") != required_origin:
        raise InvalidProtectedAuthzError("protected operation authorization origin mismatch")
    factor = conn.execute(
        select(vault_auth_factors).where(
            vault_auth_factors.c.id == factor_id,
            vault_auth_factors.c.kind == "webauthn",
            vault_auth_factors.c.disabled_at.is_(None),
        )
    ).mappings().first()
    if factor is None:
        raise InvalidProtectedAuthzError("protected operation authorization factor was not found")
    factor = dict(factor)
    if factor.get("rp_id") != challenge.get("rp_id"):
        raise InvalidProtectedAuthzError("protected operation authorization factor RP mismatch")
    assertion = payload.get("assertion")
    expected_user_handles = _webauthn_assertion_user_handle_aliases(conn, payload, factor)
    try:
        result = vault_webauthn.verify_assertion(
            assertion if isinstance(assertion, dict) else {},
            credential_id=str(factor["credential_id"]),
            public_key=str(factor["public_key"]),
            alg=int(factor["alg"]),
            stored_sign_count=int(factor.get("sign_count") or 0),
            expected_challenge_hash=str(challenge["challenge_hash"]),
            expected_origin=str(challenge["origin"]),
            rp_id=str(challenge["rp_id"]),
            expected_user_handles=expected_user_handles,
        )
    except vault_webauthn.WebAuthnVerificationError as exc:
        raise InvalidProtectedAuthzError(str(exc)) from exc
    now = _now()
    next_sign_count = max(int(factor.get("sign_count") or 0), result.sign_count)
    conn.execute(
        vault_auth_factors.update()
        .where(vault_auth_factors.c.id == factor_id)
        .values(sign_count=next_sign_count, last_used_at=now, updated_at=now)
    )
    _consume_challenge(conn, challenge_id, factor_id=factor_id)
    return factor_id, challenge


@_secure_vault_write
def _reserve_signing_policy_target(conn: Connection, name: str) -> None:
    # First access: reserve SQLite's writer before any target/factor snapshot.
    conn.execute(vault_secrets.update().where(vault_secrets.c.name == name).values(updated_at=vault_secrets.c.updated_at))


def _signing_policy_factors(conn: Connection, *, rp_id: str) -> list[dict[str, str]]:
    factors = _usable_webauthn_factor_rows(conn, rp_id=rp_id)
    if not factors:
        history = conn.execute(select(vault_auth_factors.c.id).limit(1)).first()
        root = latest_protected_vmk_wrap_meta(conn)
        if history is None and root is None:
            raise SigningPolicyError("setup_required", "Set up a Vault Passkey before changing this policy")
        if history is None and root is not None:
            raise SigningPolicyError("legacy_registration_missing", "This Vault Passkey has no verifiable registration; existing Vault access is unchanged")
        raise SigningPolicyError("factor_unavailable", "No active Vault authorization factor is available for this origin")
    descriptors = []
    for factor in factors:
        try:
            vault_policy.credential_bytes(factor["credential_id"])
        except vault_policy.PolicyContextError as exc:
            raise SigningPolicyError("context_unsupported", str(exc)) from exc
        try:
            vault_webauthn.validate_stored_public_key(factor["public_key"], factor["alg"])
            if type(factor.get("sign_count")) is not int or factor["sign_count"] < 0:
                raise vault_webauthn.WebAuthnVerificationError("invalid stored signature counter")
        except (vault_webauthn.WebAuthnVerificationError, ValueError, TypeError) as exc:
            raise SigningPolicyError("factor_unavailable", "Stored authorization factor is not usable") from exc
        descriptors.append({"factorId": factor["id"], "credentialId": factor["credential_id"]})
    return sorted(descriptors, key=lambda factor: factor["factorId"])


def create_signing_policy_challenge(
    conn: Connection, name: str, payload: dict[str, Any], *, rp_id: str, origin: str,
    user_context: Any = None,
) -> dict[str, Any]:
    """Issue a public exact-target context; no VMK, PRF or custody operation."""
    if (not isinstance(payload, dict) or set(payload) not in ({"always_ask"}, {"always_ask", "account"})
            or payload.get("always_ask") is not False
            or "account" in payload and (type(payload["account"]) is not int or not 0 <= payload["account"] < 20)):
        raise InvalidRequestError("policy challenge requires always_ask:false and an optional integer account")
    _reserve_signing_policy_target(conn, name)
    row = _require_editable(_require_secret_resource_management(conn, _require_row(conn, name), user_context))
    if (row.get("signer_kind") == vault_hd.SIGNER_KIND) != ("account" in payload):
        raise InvalidRequestError("account is required only for an HD policy target")
    try:
        target, current, revision = vault_policy.target_state(row, payload.get("account"))
    except vault_policy.PolicyContextError as exc:
        raise SigningPolicyError("context_unsupported", str(exc)) from exc
    if not current:
        raise SigningPolicyError("state_changed", "Ask-before-signing is no longer enabled")
    factors = _signing_policy_factors(conn, rp_id=rp_id)
    now = datetime.now(timezone.utc)
    context = {
        "v": 1, "purpose": vault_policy.PURPOSE, "challengeId": _id("vop"),
        "nonce": vault_webauthn.b64encode(secrets.token_bytes(32)),
        "expiresAt": (now + timedelta(seconds=vault_policy.TTL_SECONDS)).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "rpId": rp_id, "origin": origin, "target": target,
        "change": {"field": "always_ask", "from": True, "to": False, "revision": revision}, "factors": factors,
    }
    try:
        digest = vault_webauthn.challenge_hash(vault_policy.challenge_bytes(context))
    except vault_policy.PolicyContextError as exc:
        raise SigningPolicyError("context_unsupported", str(exc)) from exc
    conn.execute(vault_operation_challenges.insert().values(
        id=context["challengeId"], operation=vault_policy.OPERATION, secret_name=name, secret_id=row["id"],
        secret_updated_at=row["updated_at"], challenge_hash=digest, rp_id=rp_id, origin=origin,
        expires_at=context["expiresAt"], created_at=now.isoformat(),
    ))
    return {"ok": True, "context": context}


def _verify_signing_policy_downgrade(
    conn: Connection, row: dict[str, Any], account: int | None, proof: dict[str, Any], *, rp_id: str, origin: str,
) -> None:
    context, authorization = proof["context"], proof["authorization"]
    try:
        digest = vault_webauthn.challenge_hash(vault_policy.challenge_bytes(context))
    except vault_policy.PolicyContextError as exc:
        raise InvalidRequestError(str(exc)) from exc
    if (not isinstance(authorization, dict)
            or set(authorization) != {"kind", "challenge_id", "factor_id", "assertion"}
            or authorization.get("kind") != "webauthn"
            or authorization.get("challenge_id") != context["challengeId"]
            or not isinstance(authorization.get("factor_id"), str)):
        raise SigningPolicyError("authz_invalid", "Invalid signing policy authorization", status=403)
    try:
        challenge = _challenge_row(conn, context["challengeId"], operation=vault_policy.OPERATION)
    except InvalidProtectedAuthzError as exc:
        raise SigningPolicyError("authz_invalid", str(exc), status=403) from exc
    if challenge["consumed_at"] is not None:
        raise SigningPolicyError("authz_used", "This policy authorization was already used")
    expires_at = _parse_iso_datetime(challenge["expires_at"])
    if expires_at is None or expires_at <= datetime.now(timezone.utc):
        raise SigningPolicyError("authz_expired", "This policy authorization expired")
    if (challenge["rp_id"] != rp_id or context["rpId"] != rp_id
            or challenge["origin"] != origin or context["origin"] != origin
            or challenge["expires_at"] != context["expiresAt"] or challenge["challenge_hash"] != digest):
        raise SigningPolicyError("authz_invalid", "Policy context does not match the issued authorization", status=403)
    try:
        target, current, revision = vault_policy.target_state(row, account)
    except vault_policy.PolicyContextError as exc:
        raise SigningPolicyError("state_changed", "Signing policy target changed") from exc
    if (target != context["target"] or not current or revision != context["change"]["revision"]
            or challenge["secret_name"] != row["name"] or challenge["secret_id"] != row["id"]
            or challenge["secret_updated_at"] != row["updated_at"]):
        raise SigningPolicyError("state_changed", "Signing policy target changed")
    descriptor = next((factor for factor in context["factors"] if factor["factorId"] == authorization["factor_id"]), None)
    factor = conn.execute(select(vault_auth_factors).where(vault_auth_factors.c.id == authorization["factor_id"])).mappings().first()
    assertion = authorization.get("assertion")
    try:
        if (descriptor is None or factor is None or factor["kind"] != "webauthn"
                or factor["disabled_at"] is not None or factor["rp_id"] != rp_id
                or not isinstance(assertion, dict) or assertion.get("type") != "public-key"
                or vault_policy.credential_bytes(descriptor["credentialId"]) != vault_policy.credential_bytes(factor["credential_id"])
                or vault_webauthn.b64decode(str(assertion.get("rawId") or "")) != vault_policy.credential_bytes(descriptor["credentialId"])):
            raise InvalidProtectedAuthzError("Authorization factor is not in the frozen eligible set")
        _verify_webauthn_operation_authz(conn, authorization, operation=vault_policy.OPERATION,
                                       required_rp_id=rp_id, required_origin=origin)
    except (vault_policy.PolicyContextError, vault_webauthn.WebAuthnVerificationError,
            InvalidProtectedAuthzError, ProtectedAuthRequiredError, ValueError, TypeError) as exc:
        raise SigningPolicyError("authz_invalid", "Passkey authorization could not be verified", status=403) from exc
    if expires_at <= datetime.now(timezone.utc):
        raise SigningPolicyError("authz_expired", "This policy authorization expired during verification")


@_secure_vault_write
def complete_signing_policy_downgrade(
    conn: Connection, name: str, payload: dict[str, Any], *, rp_id: str, origin: str,
    user_context: Any = None,
) -> dict[str, Any]:
    """Atomically verify, lower, rotate revision, consume proof and audit.

    A savepoint protects callers that catch a failure inside their transaction.
    The outer caller still owns commit; it must not return success before then.
    """
    if not isinstance(payload, dict) or set(payload) - {"context", "authorization"} or "context" not in payload:
        raise InvalidRequestError("policy completion requires context and authorization only")
    try:
        context = vault_policy.validate_context(payload["context"])
    except vault_policy.PolicyContextError as exc:
        raise InvalidRequestError(str(exc)) from exc
    if payload.get("authorization") is None:
        raise SigningPolicyError("authz_required", "Fresh Passkey authorization is required")
    _reserve_signing_policy_target(conn, name)
    with conn.begin_nested():
        row = _require_editable(_require_secret_resource_management(conn, _require_row(conn, name), user_context))
        account = context["target"]["account"]
        # Route binding is checked independently of the supplied context digest.
        if context["target"]["name"] != name or context["target"]["secretId"] != row["id"]:
            raise SigningPolicyError("state_changed", "Signing policy target changed")
        # Verify even for a now-false target so reuse reports the consumed proof.
        settings = _signing_policy_transition(conn, row, False, account=account, proof=payload, rp_id=rp_id, origin=origin)
        if row.get("signer_kind") == vault_hd.SIGNER_KIND:
            meta = _public_meta(row.get("public_meta"))
            vault_hd.stored_accounts(meta)[account].update(settings)
            values = {"public_meta": json.dumps(meta), "updated_at": _next_updated_at(row["updated_at"])}
        else:
            values = {"policy": json.dumps(settings)}
        conn.execute(vault_secrets.update().where(vault_secrets.c.id == row["id"]).values(**values))
        audit(conn, "signing-policy-lowered", secret_name=name, delivery={
            "account": account, "from": True, "to": False,
            "challenge_id": context["challengeId"], "factor_id": payload["authorization"]["factor_id"],
        })
        return {"ok": True, "secret": _meta_payload(_require_row(conn, name))}


def _require_standard_reveal_entries(
    row: dict[str, Any],
    requested_fields: list[str] | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Validate that a secret is an eligible Standard-tier static record and select non-TOTP fields.

    Refuses Protected records, keypairs / HD seeds, temporary secrets, and TOTP fields
    fail-closed before any challenge is issued and again before ``avault rebox`` is called.
    """
    if str(row.get("protection") or "") != "standard":
        raise StandardRevealError("tier_unsupported", "Only Standard-tier entries use this reveal flow", status=400)
    if vault_sources.is_source(row):
        raise StandardRevealError("wrong_kind", str(SourceError("wrong_kind")), status=400)
    if str(row.get("kind") or "") != "static":
        raise StandardRevealError("kind_unsupported", "Signing keys cannot be revealed", status=400)
    if _is_temporary(row):
        raise StandardRevealError("temporary_unsupported", "Temporary entries cannot be revealed", status=400)

    entries = _record_entries(row, strict=True)
    by_field = {str(entry["field"]): entry for entry in entries}
    if requested_fields is not None:
        if (
            not isinstance(requested_fields, list)
            or not 1 <= len(requested_fields) <= vault_standard_reveal.MAX_FIELDS
        ):
            raise InvalidRequestError("fields must contain 1 to 128 field names")
        selected_fields: list[str] = []
        seen: set[str] = set()
        for raw_field in requested_fields:
            if not isinstance(raw_field, str) or not raw_field:
                raise InvalidRequestError("field name must be a nonempty string")
            if raw_field in seen:
                raise InvalidRequestError("duplicate field name in reveal request")
            if raw_field not in by_field:
                raise FieldNotFoundError(f"unknown field {raw_field!r}")
            if field_type_for(row, raw_field) == "totp":
                raise StandardRevealError("totp_not_revealable", "2FA seed fields cannot be revealed here", status=400)
            seen.add(raw_field)
            selected_fields.append(raw_field)
        ordered = [by_field[f] for f in by_field if f in seen]
        return sorted(selected_fields), ordered

    non_totp = [entry for entry in entries if field_type_for(row, str(entry["field"])) != "totp"]
    if not non_totp:
        raise StandardRevealError("totp_not_revealable", "2FA seed entries cannot be revealed here", status=400)
    return sorted(str(entry["field"]) for entry in non_totp), non_totp


def _standard_reveal_factors(conn: Connection, *, rp_id: str) -> list[dict[str, str]]:
    try:
        return _signing_policy_factors(conn, rp_id=rp_id)
    except SigningPolicyError as exc:
        short = exc.code.removeprefix("vault_policy_")
        raise StandardRevealError(short, str(exc), status=exc.status) from exc


def create_standard_reveal_challenge(
    conn: Connection,
    name: str,
    payload: dict[str, Any],
    *,
    rp_id: str,
    origin: str,
    user_context: Any = None,
) -> dict[str, Any]:
    """Issue a single-use Passkey authorization context for Standard-tier owner view & copy."""
    if (
        not isinstance(payload, dict)
        or set(payload) - {"recipient_public_key", "fields"}
        or "recipient_public_key" not in payload
    ):
        raise InvalidRequestError("standard reveal challenge requires recipient_public_key and optional fields")
    try:
        _, _, pubkey_sha256 = vault_standard_reveal.validate_recipient_public_key(payload.get("recipient_public_key"))
    except vault_standard_reveal.StandardRevealContextError as exc:
        raise InvalidRequestError(str(exc)) from exc
    requested_fields = payload.get("fields")
    if requested_fields is not None and not isinstance(requested_fields, list):
        raise InvalidRequestError("fields must be a list of field names")

    _reserve_signing_policy_target(conn, name)
    row = _require_secret_resource_management(conn, _require_row(conn, name), user_context)
    sorted_fields, _ = _require_standard_reveal_entries(row, requested_fields)
    factors = _standard_reveal_factors(conn, rp_id=rp_id)

    now = datetime.now(timezone.utc)
    context = {
        "v": 1,
        "purpose": vault_standard_reveal.PURPOSE,
        "challengeId": _id("vop"),
        "nonce": vault_webauthn.b64encode(secrets.token_bytes(32)),
        "expiresAt": (now + timedelta(seconds=vault_standard_reveal.TTL_SECONDS))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z"),
        "rpId": rp_id,
        "origin": origin,
        "target": {
            "secretId": str(row["id"]),
            "name": str(row["name"]),
            "fields": sorted_fields,
        },
        "recipientPublicKeySha256": pubkey_sha256,
        "factors": factors,
    }
    try:
        digest = vault_webauthn.challenge_hash(vault_standard_reveal.challenge_bytes(context))
    except vault_standard_reveal.StandardRevealContextError as exc:
        raise StandardRevealError("context_unsupported", str(exc)) from exc
    conn.execute(
        vault_operation_challenges.insert().values(
            id=context["challengeId"],
            operation=vault_standard_reveal.OPERATION,
            secret_name=name,
            secret_id=row["id"],
            secret_updated_at=row["updated_at"],
            challenge_hash=digest,
            rp_id=rp_id,
            origin=origin,
            expires_at=context["expiresAt"],
            created_at=now.isoformat(),
        )
    )
    return {"ok": True, "context": context}


def verify_standard_reveal_authorization(
    conn: Connection,
    name: str,
    payload: dict[str, Any],
    *,
    rp_id: str,
    origin: str,
    user_context: Any = None,
) -> dict[str, Any]:
    """Atomically verify and consume the single-use Passkey assertion and return verified envelopes.

    Does NOT decrypt or invoke ``avault``. Re-checks tier, kind, and non-TOTP field eligibility
    before consuming the challenge and returning envelopes to the caller for ``avault rebox``.
    """
    if not isinstance(payload, dict) or set(payload) != {"context", "authorization", "recipient_public_key"}:
        raise InvalidRequestError("standard reveal requires context, authorization, and recipient_public_key")
    try:
        context = vault_standard_reveal.validate_context(payload["context"])
        recipient_pubkey_b64, _, pubkey_sha256 = vault_standard_reveal.validate_recipient_public_key(
            payload["recipient_public_key"]
        )
        digest = vault_webauthn.challenge_hash(vault_standard_reveal.challenge_bytes(context))
    except vault_standard_reveal.StandardRevealContextError as exc:
        raise InvalidRequestError(str(exc)) from exc

    if pubkey_sha256 != context["recipientPublicKeySha256"]:
        raise StandardRevealError(
            "authz_invalid", "Viewer public key does not match the authorized request", status=403
        )

    authorization = payload.get("authorization")
    if (
        not isinstance(authorization, dict)
        or set(authorization) != {"kind", "challenge_id", "factor_id", "assertion"}
        or authorization.get("kind") != "webauthn"
        or authorization.get("challenge_id") != context["challengeId"]
        or not isinstance(authorization.get("factor_id"), str)
    ):
        raise StandardRevealError("authz_invalid", "Invalid standard reveal authorization", status=403)

    _reserve_signing_policy_target(conn, name)
    with conn.begin_nested():
        row = _require_secret_resource_management(conn, _require_row(conn, name), user_context)
        if context["target"]["name"] != name or context["target"]["secretId"] != str(row["id"]):
            raise StandardRevealError("state_changed", "Secret changed before reveal completed")
        sorted_fields, entries = _require_standard_reveal_entries(row, context["target"]["fields"])
        if sorted_fields != context["target"]["fields"]:
            raise StandardRevealError("state_changed", "Secret fields changed before reveal completed")

        try:
            challenge = _challenge_row(conn, context["challengeId"], operation=vault_standard_reveal.OPERATION)
        except InvalidProtectedAuthzError as exc:
            raise StandardRevealError("authz_invalid", str(exc), status=403) from exc
        if challenge["consumed_at"] is not None:
            raise StandardRevealError("authz_used", "This reveal authorization was already used")
        expires_at = _parse_iso_datetime(challenge["expires_at"])
        if expires_at is None or expires_at <= datetime.now(timezone.utc):
            raise StandardRevealError("authz_expired", "This reveal authorization expired")
        if (
            challenge["rp_id"] != rp_id
            or context["rpId"] != rp_id
            or challenge["origin"] != origin
            or context["origin"] != origin
            or challenge["expires_at"] != context["expiresAt"]
            or challenge["challenge_hash"] != digest
        ):
            raise StandardRevealError(
                "authz_invalid", "Reveal context does not match the issued authorization", status=403
            )
        if (
            challenge["secret_name"] != row["name"]
            or challenge["secret_id"] != row["id"]
            or challenge["secret_updated_at"] != row["updated_at"]
        ):
            raise StandardRevealError("state_changed", "Secret changed before reveal completed")

        descriptor = next((f for f in context["factors"] if f["factorId"] == authorization["factor_id"]), None)
        factor = conn.execute(
            select(vault_auth_factors).where(vault_auth_factors.c.id == authorization["factor_id"])
        ).mappings().first()
        assertion = authorization.get("assertion")
        try:
            if (
                descriptor is None
                or factor is None
                or factor["kind"] != "webauthn"
                or factor["disabled_at"] is not None
                or factor["rp_id"] != rp_id
                or not isinstance(assertion, dict)
                or assertion.get("type") != "public-key"
                or vault_policy.credential_bytes(descriptor["credentialId"])
                != vault_policy.credential_bytes(factor["credential_id"])
                or vault_webauthn.b64decode(str(assertion.get("rawId") or ""))
                != vault_policy.credential_bytes(descriptor["credentialId"])
            ):
                raise InvalidProtectedAuthzError("Authorization factor is not in the frozen eligible set")
            _verify_webauthn_operation_authz(
                conn,
                authorization,
                operation=vault_standard_reveal.OPERATION,
                required_rp_id=rp_id,
                required_origin=origin,
            )
        except (
            vault_policy.PolicyContextError,
            vault_webauthn.WebAuthnVerificationError,
            InvalidProtectedAuthzError,
            ProtectedAuthRequiredError,
            ValueError,
            TypeError,
        ) as exc:
            raise StandardRevealError(
                "authz_invalid", "Passkey authorization could not be verified", status=403
            ) from exc
        if expires_at <= datetime.now(timezone.utc):
            raise StandardRevealError("authz_expired", "This reveal authorization expired during verification")

        return {
            "request_id": context["challengeId"],
            "factor_id": authorization["factor_id"],
            "secret": str(row["name"]),
            "default_field": _default_field_name(row),
            "recipient_public_key": recipient_pubkey_b64,
            "fields": [str(entry["field"]) for entry in entries],
            "entries": entries,
        }


@_secure_vault_write
def record_standard_reveal_use(
    conn: Connection,
    name: str,
    *,
    fields: list[str],
    challenge_id: str,
    factor_id: str,
) -> None:
    """Bump usage counter and write a value-free ``revealed`` audit row after ``avault rebox`` succeeds."""
    conn.execute(
        vault_secrets.update()
        .where(vault_secrets.c.name == name)
        .values(last_used_at=_now(), use_count=vault_secrets.c.use_count + 1)
    )
    audit(
        conn,
        "revealed",
        secret_name=name,
        delivery={
            "tier": "standard",
            "fields": list(fields),
            "challenge_id": challenge_id,
            "factor_id": factor_id,
        },
        request_id=challenge_id,
    )


def _resolve_owner_session_binding(context: Any, explicit_binding: str | None) -> str:
    if isinstance(explicit_binding, str) and explicit_binding.strip():
        return explicit_binding.strip()
    return (
        f"ctx:{int(bool(getattr(context, 'is_remote', False)))}:"
        f"{getattr(context, 'subject', None) or ''}:"
        f"{getattr(context, 'claims_issued_at', None) or ''}:"
        f"{getattr(context, 'instance_access_source', None) or ''}"
    )


def _require_standard_upgrade_entries(
    conn: Connection,
    row: dict[str, Any],
) -> tuple[list[str], list[dict[str, Any]]]:
    """Validate that a secret is an eligible Standard static/TOTP record and return all fields."""
    if vault_sources.is_source(row):
        raise StandardUpgradeError("wrong_kind", str(SourceError("wrong_kind")), status=400)
    protection = str(row.get("protection") or "")
    if protection == "protected":
        raise StandardUpgradeError("already_protected", "This secret is already Protected", status=409)
    if protection != "standard":
        raise StandardUpgradeError("tier_unsupported", "Only Standard secrets can be moved to Protected", status=400)
    if str(row.get("kind") or "") != "static":
        raise StandardUpgradeError("kind_unsupported", "Signing keys cannot be moved to Protected", status=400)
    if _is_temporary(row):
        raise StandardUpgradeError("temporary_unsupported", "Temporary secrets cannot be moved to Protected", status=400)
    temp_side = conn.execute(
        select(vault_temporary_lifetimes.c.secret_id).where(vault_temporary_lifetimes.c.secret_id == row["id"])
    ).scalar_one_or_none()
    if temp_side is not None:
        raise StandardUpgradeError("temporary_unsupported", "Temporary secrets cannot be moved to Protected", status=400)

    entries = _record_entries(row, strict=True)
    if not 1 <= len(entries) <= MAX_PROTECTED_SECRET_FIELDS:
        raise StandardUpgradeError(
            "too_many_fields",
            f"Secrets with more than {MAX_PROTECTED_SECRET_FIELDS} fields cannot be moved to Protected",
            status=400,
        )
    sorted_fields = sorted(str(entry["field"]) for entry in entries)
    return sorted_fields, entries


_LEGACY_ATTESTED_CHALLENGE_RE = re.compile(r"^(?:vuc|vfy)_[A-Za-z0-9_-]{8,64}$")


@dataclass(frozen=True)
class _StandardUpgradeRootState:
    wrap_meta: str
    factors: list[dict[str, str]]
    requires_root_attestation: bool
    canonical_base_json: str
    root_sha256: str
    attested_from: str | None = None


def _collect_unanimous_protected_root(
    conn: Connection,
    *,
    rp_id: str,
    survivor_index: int | None = None,
) -> tuple[str, str, dict[str, Any]] | None:
    """Return the single unanimous Protected root across all Protected records, or None if none exist.

    Inspects every Protected row's primary `wrap_meta` and every extra field's `wrap_meta`
    (using strict `_extra_field_rows` validation). Refuses fail-closed if any Protected record
    has missing/corrupt root or field metadata, a mismatched `rp_id`, or if Protected records
    disagree on their base root.
    """
    rows = [
        dict(row)
        for row in conn.execute(
            select(
                vault_secrets.c.id,
                vault_secrets.c.name,
                vault_secrets.c.kind,
                vault_secrets.c.protection,
                vault_secrets.c.wrap_meta,
                vault_secrets.c.fields,
                vault_secrets.c.public_meta,
                vault_secrets.c.updated_at,
            ).where(vault_secrets.c.protection == "protected")
        ).mappings()
    ]
    if not rows:
        return None
    canonical_root: str | None = None
    first_base: dict[str, Any] | None = None
    for row in rows:
        if _has_temporary_fields(row):
            raise StandardUpgradeError(
                "factor_unavailable",
                "Stored Protected records have unreadable field metadata",
                status=409,
            )
        try:
            extra_fields = _extra_field_rows(row, strict=True)
        except FieldsCorruptError as exc:
            raise StandardUpgradeError(
                "factor_unavailable",
                "Stored Protected records have unreadable field metadata",
                status=409,
            ) from exc
        raw_metas: list[Any] = [row.get("wrap_meta"), *(item.get("wrap_meta") for item in extra_fields)]
        for raw_meta in raw_metas:
            if not isinstance(raw_meta, str) or not raw_meta.strip():
                raise StandardUpgradeError(
                    "factor_unavailable",
                    "Stored Protected records lack usable Vault root metadata",
                    status=409,
                )
            try:
                if survivor_index is None:
                    base = vault_setup.base_wrap_meta(raw_meta)
                    vault_protected_hd.root_meta(raw_meta)
                else:
                    base = rotation.surviving_base(_parse_json_no_duplicate_keys(raw_meta), survivor_index)
                if base.get("rp_id", rp_id) != rp_id:
                    raise vault_setup.SetupMetadataError("shared root RP does not match active RP")
                canonical = vault_policy.canonical_json(base)
            except (ValueError, TypeError, vault_setup.SetupMetadataError, vault_policy.PolicyContextError) as exc:
                raise StandardUpgradeError(
                    "factor_unavailable",
                    "Stored Protected records have unusable Vault root metadata",
                    status=409,
                ) from exc
            if canonical_root is None:
                canonical_root = canonical
                first_base = base
            elif canonical != canonical_root:
                raise StandardUpgradeError(
                    "factor_unavailable",
                    "Stored Protected records do not share a single Vault root",
                    status=409,
                )
    assert canonical_root is not None and first_base is not None
    return json.dumps(first_base, ensure_ascii=False), canonical_root, first_base


def _resolve_standard_upgrade_matching_factors(
    conn: Connection,
    *,
    rp_id: str,
    root_cred_ids: set[bytes],
    allow_setup_required: bool,
) -> list[dict[str, str]]:
    if not _has_any_webauthn_factor(conn):
        if allow_setup_required:
            raise StandardUpgradeError(
                "setup_required",
                "Set up your Vault Passkey before moving secrets to Protected",
                status=409,
            )
        raise StandardUpgradeError(
            "legacy_registration_missing",
            "This Vault's Passkey is from an older version without a server-verifiable registration",
            status=409,
        )
    try:
        factors = _signing_policy_factors(conn, rp_id=rp_id)
    except SigningPolicyError as exc:
        short = exc.code.removeprefix("vault_policy_")
        if short == "setup_required":
            if allow_setup_required:
                raise StandardUpgradeError(
                    "setup_required",
                    "Set up your Vault Passkey before moving secrets to Protected",
                    status=409,
                ) from exc
            raise StandardUpgradeError(
                "factor_unavailable",
                "Stored shared Vault root has no active matching authorization factor",
                status=409,
            ) from exc
        raise StandardUpgradeError(short, str(exc), status=exc.status) from exc
    matching_factors = [
        factor
        for factor in factors
        if vault_webauthn.b64decode(factor["credentialId"]) in root_cred_ids
    ]
    if not matching_factors:
        raise StandardUpgradeError(
            "factor_unavailable",
            "Stored shared Vault root has no active matching authorization factor",
            status=409,
        )
    return matching_factors


def _resolve_standard_upgrade_root_and_factors(
    conn: Connection,
    *,
    rp_id: str,
) -> _StandardUpgradeRootState:
    """Resolve the active Passkey Vault root and matching factors for Standard->Protected conversion.

    - Proven roots (`source="setup"` with `factor_id` + `registration_sha256`, or `source="legacy-attested"`
      with real registered `factor_id` for this root + valid `attested_challenge_id` + `attested_from`)
      proceed directly.
    - Pre-v3.2.6 legacy roots (`source="legacy-record"`, or no `vault.setup.v1` row with a single
      unanimous root across all Protected records) are eligible for one-time Owner Passkey attestation
      (`requires_root_attestation=True`) ONLY when an active, server-verifiable factor matches the
      root's `credential_id` and every Protected record agrees on that single root. Live hardware
      Passkey UV + CTAP2 PRF + AES-GCM VMK unwrap in the pinned sandbox proves the Owner's Passkey
      opens that exact root, and promotion to `source="legacy-attested"` is written atomically only
      inside `/commit` with compare-and-set.
    - Pre-v3.0.5rc5 factorless vaults, orphaned factors without Protected records, disabled/mismatched
      factors, conflicting multi-root records, and corrupt setup rows fail closed.
    """
    try:
        setup = _read_vault_setup(conn)
    except SigningPolicyError as exc:
        short = exc.code.removeprefix("vault_policy_")
        raise StandardUpgradeError(short, str(exc), status=exc.status) from exc

    if setup is None:
        unanimous = _collect_unanimous_protected_root(conn, rp_id=rp_id)
        if unanimous is None:
            if _has_any_webauthn_factor(conn):
                raise StandardUpgradeError(
                    "factor_unavailable",
                    "The existing authorization factor has no durable shared Vault setup root",
                    status=409,
                )
            raise StandardUpgradeError(
                "setup_required",
                "Set up your Vault Passkey before moving secrets to Protected",
                status=409,
            )
        wrap_meta, canonical_base_json, base = unanimous
        matching_factors = _resolve_standard_upgrade_matching_factors(
            conn,
            rp_id=rp_id,
            root_cred_ids=vault_setup.credential_ids(base),
            allow_setup_required=False,
        )
        return _StandardUpgradeRootState(
            wrap_meta=wrap_meta,
            factors=matching_factors,
            requires_root_attestation=True,
            canonical_base_json=canonical_base_json,
            root_sha256=hashlib.sha256(canonical_base_json.encode("utf-8")).hexdigest(),
            attested_from="legacy-secret",
        )

    wrap_meta = str(setup["wrap_meta"])
    try:
        base = vault_setup.base_wrap_meta(wrap_meta)
        vault_protected_hd.root_meta(wrap_meta)
        if base.get("rp_id", rp_id) != rp_id:
            raise vault_setup.SetupMetadataError("shared root RP does not match active RP")
        canonical_base_json = vault_policy.canonical_json(base)
        root_cred_ids = vault_setup.credential_ids(base)
    except (ValueError, TypeError, vault_setup.SetupMetadataError, vault_policy.PolicyContextError) as exc:
        raise StandardUpgradeError("factor_unavailable", "Stored shared Vault root is not usable", status=409) from exc

    source = setup.get("source")
    if source == "setup":
        if (
            not isinstance(setup.get("factor_id"), str)
            or not setup["factor_id"].strip()
            or not isinstance(setup.get("registration_sha256"), str)
            or not setup["registration_sha256"].strip()
        ):
            raise StandardUpgradeError(
                "factor_unavailable",
                "Stored shared Vault root lacks authenticated Passkey setup provenance",
                status=409,
            )
        requires_attestation = False
        attested_from = None
    elif source == "legacy-attested":
        attested_factor_id = setup.get("factor_id")
        attested_challenge_id = setup.get("attested_challenge_id")
        attested_from_val = setup.get("attested_from")
        if (
            not isinstance(attested_factor_id, str)
            or not attested_factor_id.strip()
            or not isinstance(attested_challenge_id, str)
            or _LEGACY_ATTESTED_CHALLENGE_RE.fullmatch(attested_challenge_id) is None
            or not isinstance(attested_from_val, str)
            or attested_from_val not in {"legacy-record", "legacy-secret"}
        ):
            raise StandardUpgradeError(
                "factor_unavailable",
                "Stored shared Vault root lacks valid legacy attestation metadata",
                status=409,
            )
        # Historical attestation evidence must correspond to a real registered factor for this root.
        hist_factor = conn.execute(
            select(vault_auth_factors).where(
                vault_auth_factors.c.id == attested_factor_id,
                vault_auth_factors.c.kind == "webauthn",
                vault_auth_factors.c.rp_id == rp_id,
            )
        ).mappings().first()
        try:
            hist_cred_matches = (
                hist_factor is not None
                and vault_webauthn.b64decode(str(hist_factor["credential_id"])) in root_cred_ids
            )
        except (ValueError, TypeError, vault_webauthn.WebAuthnVerificationError):
            hist_cred_matches = False
        if not hist_cred_matches:
            raise StandardUpgradeError(
                "factor_unavailable",
                "Stored shared Vault root references an unknown attestation factor",
                status=409,
            )
        requires_attestation = False
        attested_from = None
    elif source == "legacy-record":
        unanimous = _collect_unanimous_protected_root(conn, rp_id=rp_id)
        if unanimous is not None and unanimous[1] != canonical_base_json:
            raise StandardUpgradeError(
                "factor_unavailable",
                "Stored Protected records conflict with the preserved Vault root",
                status=409,
            )
        requires_attestation = True
        attested_from = "legacy-record"
    else:
        raise StandardUpgradeError(
            "factor_unavailable",
            "Stored shared Vault root lacks authenticated Passkey setup provenance",
            status=409,
        )

    matching_factors = _resolve_standard_upgrade_matching_factors(
        conn,
        rp_id=rp_id,
        root_cred_ids=root_cred_ids,
        allow_setup_required=False,
    )
    return _StandardUpgradeRootState(
        wrap_meta=wrap_meta,
        factors=matching_factors,
        requires_root_attestation=requires_attestation,
        canonical_base_json=canonical_base_json,
        root_sha256=hashlib.sha256(canonical_base_json.encode("utf-8")).hexdigest(),
        attested_from=attested_from,
    )


def _assert_standard_upgrade_root_continuity(
    conn: Connection,
    *,
    root_state: _StandardUpgradeRootState,
    issued_root_sha256: str,
    issued_requires_attestation: bool,
    rp_id: str,
    factor_id: str | None = None,
    check_legacy_unanimity: bool = False,
) -> None:
    """Enforce root continuity, attestation-intent continuity, exact factor validity, and legacy unanimity."""
    if root_state.root_sha256 != issued_root_sha256:
        raise StandardUpgradeError(
            "root_mismatch",
            "Active Vault root changed after conversion was authorized",
            status=409,
        )
    if not issued_requires_attestation and root_state.requires_root_attestation:
        raise StandardUpgradeError(
            "root_mismatch",
            "Vault root provenance changed after conversion was authorized",
            status=409,
        )
    valid_factor_ids = {str(item["factorId"]) for item in root_state.factors}
    if not isinstance(factor_id, str) or not factor_id.strip() or factor_id not in valid_factor_ids:
        raise StandardUpgradeError(
            "factor_unavailable",
            "Verified authorization factor is no longer active for this Vault root",
            status=409,
        )
    if check_legacy_unanimity and issued_requires_attestation:
        unanimous = _collect_unanimous_protected_root(conn, rp_id=rp_id)
        if unanimous is not None and unanimous[1] != root_state.canonical_base_json:
            raise StandardUpgradeError(
                "factor_unavailable",
                "Stored Protected records conflict with the authorized legacy Vault root",
                status=409,
            )


def _require_standard_upgrade_root_and_factors(
    conn: Connection,
    *,
    rp_id: str,
) -> tuple[str, list[dict[str, str]]]:
    state = _resolve_standard_upgrade_root_and_factors(conn, rp_id=rp_id)
    return state.wrap_meta, state.factors


def _promote_legacy_vault_setup_on_commit(
    conn: Connection,
    *,
    root_state: _StandardUpgradeRootState,
    factor_id: str | None,
    attested_challenge_id: str,
    attested_by_operation: str,
    now: str,
) -> None:
    """Atomically record Owner-attested provenance for an eligible legacy root inside `/commit`."""
    if not root_state.requires_root_attestation:
        return
    valid_factor_ids = {str(item["factorId"]) for item in root_state.factors}
    if not isinstance(factor_id, str) or not factor_id.strip() or factor_id not in valid_factor_ids:
        raise StandardUpgradeError(
            "factor_unavailable",
            "Verified authorization factor is no longer active for this Vault root",
            status=409,
        )
    _reserve_vault_setup(conn)
    try:
        existing = _read_vault_setup(conn)
    except SigningPolicyError as exc:
        short = exc.code.removeprefix("vault_policy_")
        raise StandardUpgradeError(short, str(exc), status=exc.status) from exc

    if existing is not None:
        try:
            existing_canonical = vault_policy.canonical_json(vault_setup.base_wrap_meta(existing["wrap_meta"]))
        except (ValueError, TypeError, vault_setup.SetupMetadataError, vault_policy.PolicyContextError) as exc:
            raise StandardUpgradeError("factor_unavailable", "Stored shared Vault root is not usable", status=409) from exc
        if existing_canonical != root_state.canonical_base_json:
            raise StandardUpgradeError(
                "root_mismatch",
                "Vault root changed before conversion committed",
                status=409,
            )
        if existing.get("source") in {"setup", "legacy-attested"}:
            return
        if existing.get("source") != "legacy-record":
            raise StandardUpgradeError(
                "factor_unavailable",
                "Stored shared Vault root lacks valid provenance state",
                status=409,
            )

    stored = {
        "v": 1,
        "wrap_meta": root_state.wrap_meta,
        "created_at": str(existing.get("created_at") or now) if existing else now,
        "factor_id": factor_id,
        "registration_sha256": None,
        "source": "legacy-attested",
        "attested_challenge_id": attested_challenge_id,
        "attested_at": now,
        "attested_from": root_state.attested_from,
        "attested_by_operation": attested_by_operation,
    }
    encoded = json.dumps(stored)
    if existing is None:
        conn.execute(
            state_meta.insert().values(
                key=vault_setup.META_KEY,
                value_json=encoded,
                updated_at=now,
            )
        )
    else:
        conn.execute(
            state_meta.update()
            .where(state_meta.c.key == vault_setup.META_KEY)
            .values(value_json=encoded, updated_at=now)
        )
    audit(
        conn,
        "vault-setup-legacy-attested",
        delivery={
            "factor_id": factor_id,
            "attested_challenge_id": attested_challenge_id,
            "attested_from": root_state.attested_from,
            "attested_by_operation": attested_by_operation,
        },
        request_id=attested_challenge_id,
    )


def _standard_upgrade_key_state_hash(row: dict[str, Any]) -> str:
    """Canonical SHA-256 over mutable Standard signing-key state (catches signs and metadata/policy edits without updated_at bumps)."""
    snapshot = {
        "v": 1,
        "id": str(row["id"]),
        "name": str(row["name"]),
        "protection": str(row.get("protection") or ""),
        "kind": str(row.get("kind") or ""),
        "signer_kind": row.get("signer_kind"),
        "updated_at": str(row["updated_at"]),
        "use_count": int(row.get("use_count") or 0),
        "last_used_at": row.get("last_used_at"),
        "description": row.get("description"),
        "tags": row.get("tags"),
        "policy": row.get("policy"),
        "public_meta": row.get("public_meta"),
        "ciphertext": row.get("ciphertext"),
        "nonce": row.get("nonce"),
        "wrap_meta": row.get("wrap_meta"),
    }
    return hashlib.sha256(vault_policy.canonical_json(snapshot).encode("utf-8")).hexdigest()


def _standard_upgrade_static_stamp(updated_at: str, root_sha256: str, requires_attestation: bool) -> str:
    return f"s1:{updated_at}|{root_sha256}|{'1' if requires_attestation else '0'}"


def _parse_standard_upgrade_static_stamp(raw: Any) -> tuple[str, str, bool] | None:
    if not isinstance(raw, str) or not raw.startswith("s1:"):
        return None
    parts = raw[3:].split("|")
    if len(parts) != 3 or not parts[0] or not parts[1] or parts[2] not in {"0", "1"}:
        return None
    return parts[0], parts[1], parts[2] == "1"


def _standard_upgrade_key_challenge_stamp(
    row: dict[str, Any],
    session_binding: str,
    root_sha256: str,
    requires_attestation: bool,
) -> str:
    return (
        f"k2:{row['updated_at']}|{_standard_upgrade_key_state_hash(row)}|"
        f"{session_binding}|{root_sha256}|{'1' if requires_attestation else '0'}"
    )


def _standard_upgrade_key_stage_stamp(
    row: dict[str, Any],
    root_sha256: str,
    requires_attestation: bool,
) -> str:
    return (
        f"k2:{row['updated_at']}|{_standard_upgrade_key_state_hash(row)}|"
        f"{root_sha256}|{'1' if requires_attestation else '0'}"
    )


def _parse_standard_upgrade_key_challenge_stamp(raw: Any) -> tuple[str, str, str, str, bool] | None:
    if not isinstance(raw, str) or not raw.startswith("k2:"):
        return None
    parts = raw[3:].split("|")
    if len(parts) != 5 or not all(parts[:4]) or parts[4] not in {"0", "1"}:
        return None
    return parts[0], parts[1], parts[2], parts[3], parts[4] == "1"


def _parse_standard_upgrade_key_stage_stamp(raw: Any) -> tuple[str, str, str, bool] | None:
    if not isinstance(raw, str) or not raw.startswith("k2:"):
        return None
    parts = raw[3:].split("|")
    if len(parts) != 4 or not all(parts[:3]) or parts[3] not in {"0", "1"}:
        return None
    return parts[0], parts[1], parts[2], parts[3] == "1"


def purge_expired_standard_upgrade_staged(
    conn: Connection,
    *,
    verify_challenge_id: str | None = None,
    verify_challenge_ids: list[str] | None = None,
    now_iso: str | None = None,
) -> int:
    """Purge expired staged conversion rows under PRAGMA secure_delete = ON."""
    cutoff = now_iso or _standard_upgrade_now_iso()
    with _secure_delete(conn):
        stmt = vault_standard_upgrade_staged.delete().where(
            vault_standard_upgrade_staged.c.expires_at <= cutoff
        )
        if verify_challenge_id is not None:
            stmt = stmt.where(vault_standard_upgrade_staged.c.verify_challenge_id == verify_challenge_id)
        if verify_challenge_ids is not None:
            if not verify_challenge_ids:
                return 0
            stmt = stmt.where(vault_standard_upgrade_staged.c.verify_challenge_id.in_(verify_challenge_ids))
        res = conn.execute(stmt)
        return int(res.rowcount or 0)


def _purge_expired_standard_upgrade_staged(conn: Connection, *, now_iso: str | None = None) -> int:
    return purge_expired_standard_upgrade_staged(conn, now_iso=now_iso)


def _require_standard_upgrade_key_target(
    conn: Connection,
    row: dict[str, Any],
) -> dict[str, Any]:
    """Validate that a secret is an eligible Standard signing key (local or hd-seed) and return its public identity."""
    protection = str(row.get("protection") or "")
    if protection == "protected":
        raise StandardUpgradeError("already_protected", "This secret is already Protected", status=409)
    if protection != "standard":
        raise StandardUpgradeError("tier_unsupported", "Only Standard secrets can be moved to Protected", status=400)
    if str(row.get("kind") or "") != "keypair":
        raise StandardUpgradeError("kind_unsupported", "Only signing keys can use key upgrade", status=400)
    if _is_temporary(row):
        raise StandardUpgradeError("temporary_unsupported", "Temporary keys cannot be moved to Protected", status=400)
    temp_side = conn.execute(
        select(vault_temporary_lifetimes.c.secret_id).where(vault_temporary_lifetimes.c.secret_id == row["id"])
    ).scalar_one_or_none()
    if temp_side is not None:
        raise StandardUpgradeError("temporary_unsupported", "Temporary keys cannot be moved to Protected", status=400)

    signer_kind = row.get("signer_kind")
    public_meta = _public_meta(row.get("public_meta"))
    if signer_kind in (None, "local"):
        spk = public_meta.get("signing_public_key")
        if not isinstance(spk, dict):
            raise StandardUpgradeError("key_invalid", "Signing key is missing public key metadata", status=400)
        curve = spk.get("curve")
        raw_pk = spk.get("public_key")
        if curve == "secp256k1":
            try:
                pk_hex = vault_hd._public_key(raw_pk, "evm")
                addrs = derive_addresses(pk_hex)
            except ValueError as exc:
                raise StandardUpgradeError("key_invalid", "Signing key public key is invalid", status=400) from exc
            return {
                "mode": "keypair-secp256k1",
                "expected_public_key": pk_hex,
                "expected_public_summary": pk_hex,
                "target": {
                    "secretId": str(row["id"]),
                    "name": str(row["name"]),
                    "mode": "keypair-secp256k1",
                    "expectedPublicKey": pk_hex,
                    "addresses": {
                        "eth": addrs["eth"],
                        "btc_legacy": addrs["btc_legacy"],
                        "btc_segwit": addrs["btc_segwit"],
                        "btc_taproot": addrs["btc_taproot"],
                    },
                },
            }
        if curve == vault_solana.CURVE:
            try:
                pk_hex = vault_hd._public_key(raw_pk, "solana")
                sol_addr = vault_solana.address(pk_hex)
            except (ValueError, vault_solana.SolanaSigningError) as exc:
                raise StandardUpgradeError("key_invalid", "Signing key public key is invalid", status=400) from exc
            return {
                "mode": "keypair-ed25519",
                "expected_public_key": pk_hex,
                "expected_public_summary": pk_hex,
                "target": {
                    "secretId": str(row["id"]),
                    "name": str(row["name"]),
                    "mode": "keypair-ed25519",
                    "expectedPublicKey": pk_hex,
                    "addresses": {"solana": sol_addr},
                },
            }
        raise StandardUpgradeError("key_invalid", "Signing key curve is unsupported", status=400)

    if signer_kind == vault_hd.SIGNER_KIND:
        try:
            accounts = vault_hd.stored_accounts(public_meta)
        except ValueError as exc:
            raise StandardUpgradeError("wallet_invalid", "Wallet public account table is invalid", status=400) from exc
        enabled_count = sum(1 for item in accounts if item["enabled"])
        if not 1 <= enabled_count <= vault_hd.ACCOUNT_LIMIT:
            raise StandardUpgradeError("wallet_invalid", "Wallet has no enabled accounts", status=400)
        acct0 = accounts[0]
        expected_account0 = {
            "evm": acct0["evm"],
            "bitcoin": acct0["bitcoin"],
            "solana": acct0["solana"],
        }
        eth_addr = derive_addresses(acct0["evm"])["eth"]
        btc_taproot = derive_addresses(acct0["bitcoin"])["btc_taproot"]
        sol_addr = vault_solana.address(acct0["solana"])
        return {
            "mode": "hd-seed",
            "expected_account0": expected_account0,
            "expected_public_summary": {**expected_account0, "enabledAccountCount": enabled_count},
            "enabled_account_count": enabled_count,
            "has_bitcoin_profile": public_meta.get("bitcoin_profile") == vault_hd.BITCOIN_PROFILE,
            "accounts": accounts,
            "target": {
                "secretId": str(row["id"]),
                "name": str(row["name"]),
                "mode": "hd-seed",
                "enabledAccountCount": enabled_count,
                "expectedAccount0": expected_account0,
                "account0Addresses": {
                    "eth": eth_addr,
                    "btc_taproot": btc_taproot,
                    "solana": sol_addr,
                },
            },
        }

    raise StandardUpgradeError(
        "signer_unsupported",
        "External or MPC keys cannot be moved to Protected because the private key is not on this machine",
        status=400,
    )


def create_standard_upgrade_challenge(
    conn: Connection,
    name: str,
    payload: dict[str, Any],
    *,
    rp_id: str,
    origin: str,
    user_context: Any = None,
    owner_session_binding: str | None = None,
) -> dict[str, Any]:
    """Issue a single-use Owner Passkey authorization context for Standard-to-Protected conversion."""
    owner_ctx = require_instance_owner_access(user_context=user_context)
    if not isinstance(payload, dict) or set(payload) != {"recipient_public_key"}:
        raise InvalidRequestError("standard upgrade challenge requires recipient_public_key only")
    try:
        _, _, pubkey_sha256 = vault_standard_upgrade.validate_recipient_public_key(payload.get("recipient_public_key"))
    except vault_standard_upgrade.StandardUpgradeContextError as exc:
        raise InvalidRequestError(str(exc)) from exc

    _reserve_upgrade_target(conn, name)
    row = _require_row(conn, name)
    if str(row.get("kind") or "") == "keypair":
        _purge_expired_standard_upgrade_staged(conn)
        key_info = _require_standard_upgrade_key_target(conn, row)
        root_state = _resolve_standard_upgrade_root_and_factors(conn, rp_id=rp_id)
        wrap_meta, factors = root_state.wrap_meta, root_state.factors

        now = datetime.now(timezone.utc)
        context = {
            "v": 1,
            "purpose": vault_standard_upgrade.KEY_PURPOSE,
            "challengeId": _id("vop"),
            "nonce": vault_webauthn.b64encode(secrets.token_bytes(32)),
            "expiresAt": (now + timedelta(seconds=vault_standard_upgrade.TTL_SECONDS))
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
            "rpId": rp_id,
            "origin": origin,
            "target": key_info["target"],
            "recipientPublicKeySha256": pubkey_sha256,
            "factors": factors,
        }
        try:
            digest = vault_webauthn.challenge_hash(vault_standard_upgrade.key_challenge_bytes(context))
        except vault_standard_upgrade.StandardUpgradeContextError as exc:
            raise StandardUpgradeError("context_unsupported", str(exc)) from exc
        session_binding = _resolve_owner_session_binding(owner_ctx, owner_session_binding)
        conn.execute(
            vault_operation_challenges.insert().values(
                id=context["challengeId"],
                operation=vault_standard_upgrade.KEY_OPERATION,
                secret_name=str(row["name"]),
                secret_id=row["id"],
                secret_updated_at=_standard_upgrade_key_challenge_stamp(
                    row, session_binding, root_state.root_sha256, root_state.requires_root_attestation
                ),
                challenge_hash=digest,
                rp_id=rp_id,
                origin=origin,
                expires_at=context["expiresAt"],
                created_at=now.isoformat(),
            )
        )
        result: dict[str, Any] = {
            "ok": True,
            "upgrade_kind": "keypair",
            "mode": key_info["mode"],
            "context": context,
            "wrap_meta": wrap_meta,
        }
        if root_state.requires_root_attestation:
            result["requires_root_attestation"] = True
        return result

    sorted_fields, _ = _require_standard_upgrade_entries(conn, row)
    root_state = _resolve_standard_upgrade_root_and_factors(conn, rp_id=rp_id)
    wrap_meta, factors = root_state.wrap_meta, root_state.factors

    now = datetime.now(timezone.utc)
    context = {
        "v": 1,
        "purpose": vault_standard_upgrade.PURPOSE,
        "challengeId": _id("vop"),
        "nonce": vault_webauthn.b64encode(secrets.token_bytes(32)),
        "expiresAt": (now + timedelta(seconds=vault_standard_upgrade.TTL_SECONDS))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z"),
        "rpId": rp_id,
        "origin": origin,
        "target": {
            "secretId": str(row["id"]),
            "name": str(row["name"]),
            "fields": sorted_fields,
        },
        "recipientPublicKeySha256": pubkey_sha256,
        "factors": factors,
    }
    try:
        digest = vault_webauthn.challenge_hash(vault_standard_upgrade.challenge_bytes(context))
    except vault_standard_upgrade.StandardUpgradeContextError as exc:
        raise StandardUpgradeError("context_unsupported", str(exc)) from exc
    conn.execute(
        vault_operation_challenges.insert().values(
            id=context["challengeId"],
            operation=vault_standard_upgrade.OPERATION,
            secret_name=str(row["name"]),
            secret_id=row["id"],
            secret_updated_at=_standard_upgrade_static_stamp(
                str(row["updated_at"]), root_state.root_sha256, root_state.requires_root_attestation
            ),
            challenge_hash=digest,
            rp_id=rp_id,
            origin=origin,
            expires_at=context["expiresAt"],
            created_at=now.isoformat(),
        )
    )
    result = {"ok": True, "context": context, "wrap_meta": wrap_meta}
    if root_state.requires_root_attestation:
        result["requires_root_attestation"] = True
    return result


def _verify_standard_upgrade_key_authorization(
    conn: Connection,
    name: str,
    payload: dict[str, Any],
    *,
    rp_id: str,
    origin: str,
    owner_ctx: Any,
    owner_session_binding: str | None = None,
) -> dict[str, Any]:
    try:
        context = vault_standard_upgrade.validate_key_context(payload["context"])
        recipient_pubkey_b64, _, pubkey_sha256 = vault_standard_upgrade.validate_recipient_public_key(
            payload["recipient_public_key"]
        )
        digest = vault_webauthn.challenge_hash(vault_standard_upgrade.key_challenge_bytes(context))
    except vault_standard_upgrade.StandardUpgradeContextError as exc:
        raise InvalidRequestError(str(exc)) from exc

    if pubkey_sha256 != context["recipientPublicKeySha256"]:
        raise StandardUpgradeError(
            "authz_invalid", "Recipient public key does not match the authorized request", status=403
        )

    authorization = payload.get("authorization")
    if (
        not isinstance(authorization, dict)
        or set(authorization) != {"kind", "challenge_id", "factor_id", "assertion"}
        or authorization.get("kind") != "webauthn"
        or authorization.get("challenge_id") != context["challengeId"]
        or not isinstance(authorization.get("factor_id"), str)
    ):
        raise StandardUpgradeError("authz_invalid", "Invalid standard upgrade authorization", status=403)

    session_binding = _resolve_owner_session_binding(owner_ctx, owner_session_binding)
    _reserve_upgrade_target(conn, name)
    with conn.begin_nested():
        row = _require_row(conn, name)
        key_info = _require_standard_upgrade_key_target(conn, row)
        if context["target"] != key_info["target"]:
            raise StandardUpgradeError("state_changed", "Signing key changed before conversion completed")
        root_state = _resolve_standard_upgrade_root_and_factors(conn, rp_id=rp_id)
        wrap_meta = root_state.wrap_meta

        try:
            challenge = _challenge_row(conn, context["challengeId"], operation=vault_standard_upgrade.KEY_OPERATION)
        except InvalidProtectedAuthzError as exc:
            raise StandardUpgradeError("authz_invalid", str(exc), status=403) from exc
        if challenge["consumed_at"] is not None:
            raise StandardUpgradeError("authz_used", "This conversion authorization was already used")
        expires_at = _parse_iso_datetime(challenge["expires_at"])
        if expires_at is None or expires_at <= datetime.now(timezone.utc):
            raise StandardUpgradeError("authz_expired", "This conversion authorization expired")
        if (
            challenge["rp_id"] != rp_id
            or context["rpId"] != rp_id
            or challenge["origin"] != origin
            or context["origin"] != origin
            or challenge["expires_at"] != context["expiresAt"]
            or challenge["challenge_hash"] != digest
        ):
            raise StandardUpgradeError(
                "authz_invalid", "Conversion context does not match the issued authorization", status=403
            )
        if challenge["secret_name"] != row["name"] or challenge["secret_id"] != row["id"]:
            raise StandardUpgradeError("state_changed", "Signing key changed before conversion completed")
        parsed_stamp = _parse_standard_upgrade_key_challenge_stamp(challenge["secret_updated_at"])
        live_state_hash = _standard_upgrade_key_state_hash(row)
        if parsed_stamp is None:
            raise StandardUpgradeError("authz_invalid", "Conversion challenge stamp is invalid", status=403)
        issued_updated_at, issued_state_hash, issued_session_binding, issued_root_sha256, issued_requires_attestation = parsed_stamp
        if not hmac.compare_digest(issued_session_binding, session_binding):
            raise StandardUpgradeError(
                "authz_invalid", "Conversion challenge does not match this session", status=403
            )
        if issued_updated_at != str(row["updated_at"]) or not hmac.compare_digest(issued_state_hash, live_state_hash):
            raise StandardUpgradeError("state_changed", "Signing key changed or was used before conversion completed")
        _assert_standard_upgrade_root_continuity(
            conn,
            root_state=root_state,
            issued_root_sha256=issued_root_sha256,
            issued_requires_attestation=issued_requires_attestation,
            rp_id=rp_id,
            factor_id=authorization["factor_id"],
            check_legacy_unanimity=True,
        )

        descriptor = next((f for f in context["factors"] if f["factorId"] == authorization["factor_id"]), None)
        factor = conn.execute(
            select(vault_auth_factors).where(vault_auth_factors.c.id == authorization["factor_id"])
        ).mappings().first()
        assertion = authorization.get("assertion")
        try:
            if (
                descriptor is None
                or factor is None
                or factor["kind"] != "webauthn"
                or factor["disabled_at"] is not None
                or factor["rp_id"] != rp_id
                or not isinstance(assertion, dict)
                or assertion.get("type") != "public-key"
                or vault_policy.credential_bytes(descriptor["credentialId"])
                != vault_policy.credential_bytes(factor["credential_id"])
                or vault_webauthn.b64decode(str(assertion.get("rawId") or ""))
                != vault_policy.credential_bytes(descriptor["credentialId"])
            ):
                raise InvalidProtectedAuthzError("Authorization factor is not in the frozen eligible set")
            _verify_webauthn_operation_authz(
                conn,
                authorization,
                operation=vault_standard_upgrade.KEY_OPERATION,
                required_rp_id=rp_id,
                required_origin=origin,
            )
        except (
            vault_policy.PolicyContextError,
            vault_webauthn.WebAuthnVerificationError,
            InvalidProtectedAuthzError,
            ProtectedAuthRequiredError,
            ValueError,
            TypeError,
        ) as exc:
            raise StandardUpgradeError(
                "authz_invalid", "Passkey authorization could not be verified", status=403
            ) from exc
        if expires_at <= datetime.now(timezone.utc):
            raise StandardUpgradeError("authz_expired", "This conversion authorization expired during verification")

        commit_now = datetime.now(timezone.utc)
        commit_id = _id("vuc")
        commit_token = f"{commit_id}.{secrets.token_urlsafe(32)}"
        commit_expires_at = (
            (commit_now + timedelta(seconds=vault_standard_upgrade.COMMIT_TTL_SECONDS))
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )
        commit_hash = vault_standard_upgrade.key_commit_binding_hash(
            commit_token=commit_token,
            secret_id=str(row["id"]),
            secret_updated_at=str(row["updated_at"]),
            secret_use_count=int(row["use_count"] or 0),
            secret_last_used_at=row.get("last_used_at"),
            mode=key_info["mode"],
            expected_public_summary=key_info["expected_public_summary"],
            recipient_pubkey_sha256=pubkey_sha256,
            owner_session_binding=session_binding,
            rp_id=rp_id,
            origin=origin,
            secret_state_hash=live_state_hash,
            root_sha256=issued_root_sha256,
            requires_root_attestation=issued_requires_attestation,
        )
        conn.execute(
            vault_operation_challenges.insert().values(
                id=commit_id,
                operation=vault_standard_upgrade.KEY_COMMIT_OPERATION,
                secret_name=str(row["name"]),
                secret_id=row["id"],
                secret_updated_at=_standard_upgrade_key_stage_stamp(
                    row, issued_root_sha256, issued_requires_attestation
                ),
                challenge_hash=commit_hash,
                rp_id=rp_id,
                origin=origin,
                expires_at=commit_expires_at,
                factor_id=authorization["factor_id"],
                created_at=commit_now.isoformat(),
            )
        )
        return {
            "upgrade_kind": "keypair",
            "mode": key_info["mode"],
            "request_id": context["challengeId"],
            "factor_id": authorization["factor_id"],
            "secret": str(row["name"]),
            "recipient_public_key": recipient_pubkey_b64,
            "recipient_public_key_sha256": pubkey_sha256,
            "wrap_meta": wrap_meta,
            "commit_token": commit_token,
            "envelope": _row_sealed(row),
            "expected_public_key": key_info.get("expected_public_key"),
            "expected_account0": key_info.get("expected_account0"),
        }


def verify_standard_upgrade_authorization(
    conn: Connection,
    name: str,
    payload: dict[str, Any],
    *,
    rp_id: str,
    origin: str,
    user_context: Any = None,
    owner_session_binding: str | None = None,
) -> dict[str, Any]:
    """Atomically verify and consume the Passkey assertion and issue a single-use bound commit token.

    Does NOT decrypt, invoke ``avault``, or mutate the secret row. Re-checks Owner role,
    tier, kind, non-temporary status, and exact field list (or key identity) before returning
    envelopes for ``avault rebox`` / ``avault rebox-key`` and a single-use bound ``commit_token``.
    """
    owner_ctx = require_instance_owner_access(user_context=user_context)
    if not isinstance(payload, dict) or set(payload) != {"context", "authorization", "recipient_public_key"}:
        raise InvalidRequestError("standard upgrade rebox requires context, authorization, and recipient_public_key")
    raw_ctx = payload.get("context")
    if isinstance(raw_ctx, dict) and raw_ctx.get("purpose") == vault_standard_upgrade.KEY_PURPOSE:
        return _verify_standard_upgrade_key_authorization(
            conn,
            name,
            payload,
            rp_id=rp_id,
            origin=origin,
            owner_ctx=owner_ctx,
            owner_session_binding=owner_session_binding,
        )
    try:
        context = vault_standard_upgrade.validate_context(payload["context"])
        recipient_pubkey_b64, _, pubkey_sha256 = vault_standard_upgrade.validate_recipient_public_key(
            payload["recipient_public_key"]
        )
        digest = vault_webauthn.challenge_hash(vault_standard_upgrade.challenge_bytes(context))
    except vault_standard_upgrade.StandardUpgradeContextError as exc:
        raise InvalidRequestError(str(exc)) from exc

    if pubkey_sha256 != context["recipientPublicKeySha256"]:
        raise StandardUpgradeError(
            "authz_invalid", "Recipient public key does not match the authorized request", status=403
        )

    authorization = payload.get("authorization")
    if (
        not isinstance(authorization, dict)
        or set(authorization) != {"kind", "challenge_id", "factor_id", "assertion"}
        or authorization.get("kind") != "webauthn"
        or authorization.get("challenge_id") != context["challengeId"]
        or not isinstance(authorization.get("factor_id"), str)
    ):
        raise StandardUpgradeError("authz_invalid", "Invalid standard upgrade authorization", status=403)

    session_binding = _resolve_owner_session_binding(owner_ctx, owner_session_binding)
    _reserve_upgrade_target(conn, name)
    with conn.begin_nested():
        row = _require_row(conn, name)
        if context["target"]["name"] != name or context["target"]["secretId"] != str(row["id"]):
            raise StandardUpgradeError("state_changed", "Secret changed before conversion completed")
        sorted_fields, entries = _require_standard_upgrade_entries(conn, row)
        if sorted_fields != context["target"]["fields"]:
            raise StandardUpgradeError("state_changed", "Secret fields changed before conversion completed")
        root_state = _resolve_standard_upgrade_root_and_factors(conn, rp_id=rp_id)
        wrap_meta = root_state.wrap_meta

        try:
            challenge = _challenge_row(conn, context["challengeId"], operation=vault_standard_upgrade.OPERATION)
        except InvalidProtectedAuthzError as exc:
            raise StandardUpgradeError("authz_invalid", str(exc), status=403) from exc
        if challenge["consumed_at"] is not None:
            raise StandardUpgradeError("authz_used", "This conversion authorization was already used")
        expires_at = _parse_iso_datetime(challenge["expires_at"])
        if expires_at is None or expires_at <= datetime.now(timezone.utc):
            raise StandardUpgradeError("authz_expired", "This conversion authorization expired")
        if (
            challenge["rp_id"] != rp_id
            or context["rpId"] != rp_id
            or challenge["origin"] != origin
            or context["origin"] != origin
            or challenge["expires_at"] != context["expiresAt"]
            or challenge["challenge_hash"] != digest
        ):
            raise StandardUpgradeError(
                "authz_invalid", "Conversion context does not match the issued authorization", status=403
            )
        parsed_static_stamp = _parse_standard_upgrade_static_stamp(challenge["secret_updated_at"])
        if parsed_static_stamp is None:
            raise StandardUpgradeError("authz_invalid", "Conversion challenge stamp is invalid", status=403)
        issued_updated_at, issued_root_sha256, issued_requires_attestation = parsed_static_stamp
        if (
            challenge["secret_name"] != row["name"]
            or challenge["secret_id"] != row["id"]
            or issued_updated_at != str(row["updated_at"])
        ):
            raise StandardUpgradeError("state_changed", "Secret changed before conversion completed")
        _assert_standard_upgrade_root_continuity(
            conn,
            root_state=root_state,
            issued_root_sha256=issued_root_sha256,
            issued_requires_attestation=issued_requires_attestation,
            rp_id=rp_id,
            factor_id=authorization["factor_id"],
            check_legacy_unanimity=True,
        )

        descriptor = next((f for f in context["factors"] if f["factorId"] == authorization["factor_id"]), None)
        factor = conn.execute(
            select(vault_auth_factors).where(vault_auth_factors.c.id == authorization["factor_id"])
        ).mappings().first()
        assertion = authorization.get("assertion")
        try:
            if (
                descriptor is None
                or factor is None
                or factor["kind"] != "webauthn"
                or factor["disabled_at"] is not None
                or factor["rp_id"] != rp_id
                or not isinstance(assertion, dict)
                or assertion.get("type") != "public-key"
                or vault_policy.credential_bytes(descriptor["credentialId"])
                != vault_policy.credential_bytes(factor["credential_id"])
                or vault_webauthn.b64decode(str(assertion.get("rawId") or ""))
                != vault_policy.credential_bytes(descriptor["credentialId"])
            ):
                raise InvalidProtectedAuthzError("Authorization factor is not in the frozen eligible set")
            _verify_webauthn_operation_authz(
                conn,
                authorization,
                operation=vault_standard_upgrade.OPERATION,
                required_rp_id=rp_id,
                required_origin=origin,
            )
        except (
            vault_policy.PolicyContextError,
            vault_webauthn.WebAuthnVerificationError,
            InvalidProtectedAuthzError,
            ProtectedAuthRequiredError,
            ValueError,
            TypeError,
        ) as exc:
            raise StandardUpgradeError(
                "authz_invalid", "Passkey authorization could not be verified", status=403
            ) from exc
        if expires_at <= datetime.now(timezone.utc):
            raise StandardUpgradeError("authz_expired", "This conversion authorization expired during verification")

        commit_now = datetime.now(timezone.utc)
        commit_id = _id("vuc")
        commit_token = f"{commit_id}.{secrets.token_urlsafe(32)}"
        commit_expires_at = (
            (commit_now + timedelta(seconds=vault_standard_upgrade.COMMIT_TTL_SECONDS))
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )
        commit_hash = vault_standard_upgrade.commit_binding_hash(
            commit_token=commit_token,
            secret_id=str(row["id"]),
            secret_updated_at=str(row["updated_at"]),
            fields=sorted_fields,
            recipient_pubkey_sha256=pubkey_sha256,
            owner_session_binding=session_binding,
            rp_id=rp_id,
            origin=origin,
            root_sha256=issued_root_sha256,
            requires_root_attestation=issued_requires_attestation,
        )
        conn.execute(
            vault_operation_challenges.insert().values(
                id=commit_id,
                operation=vault_standard_upgrade.COMMIT_OPERATION,
                secret_name=str(row["name"]),
                secret_id=row["id"],
                secret_updated_at=_standard_upgrade_static_stamp(
                    str(row["updated_at"]), issued_root_sha256, issued_requires_attestation
                ),
                challenge_hash=commit_hash,
                rp_id=rp_id,
                origin=origin,
                expires_at=commit_expires_at,
                factor_id=authorization["factor_id"],
                created_at=commit_now.isoformat(),
            )
        )
        return {
            "request_id": context["challengeId"],
            "factor_id": authorization["factor_id"],
            "secret": str(row["name"]),
            "default_field": _default_field_name(row),
            "recipient_public_key": recipient_pubkey_b64,
            "recipient_public_key_sha256": pubkey_sha256,
            "wrap_meta": wrap_meta,
            "commit_token": commit_token,
            "fields": sorted_fields,
            "entries": entries,
        }


def _decode_canonical_b64(value: Any, *, exact_len: int | None = None, min_len: int | None = None) -> bytes:
    if not isinstance(value, str) or not value:
        raise StandardUpgradeError("envelope_invalid", "Protected envelope field must be a non-empty base64 string", status=400)
    try:
        raw = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise StandardUpgradeError("envelope_invalid", "Protected envelope field is not valid base64", status=400) from exc
    if base64.b64encode(raw).decode("ascii") != value:
        raise StandardUpgradeError("envelope_invalid", "Protected envelope field is not canonical base64", status=400)
    if exact_len is not None and len(raw) != exact_len:
        raise StandardUpgradeError("envelope_invalid", "Protected envelope field length is invalid", status=400)
    if min_len is not None and len(raw) < min_len:
        raise StandardUpgradeError("envelope_invalid", "Protected envelope field length is invalid", status=400)
    return raw


def _parse_json_no_duplicate_keys(raw: str, *, max_bytes: int = vault_protected_hd.MAX_WRAP_BYTES) -> Any:
    if len(raw.encode("utf-8")) > max_bytes:
        raise ValueError("JSON payload exceeds maximum allowed size")

    def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj: dict[str, Any] = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError(f"duplicate JSON key: {key}")
            obj[key] = value
        return obj

    return json.loads(raw, object_pairs_hook=_reject_duplicates)


def _validate_protected_upgrade_envelope(
    conn: Connection,
    *,
    current_root_wrap_meta: str,
    record_name: str,
    raw_envelope: Any,
    old_ciphertexts: set[bytes],
) -> Sealed:
    """Validate one Protected replacement envelope against the active VMK root and AES-GCM record schema.

    Requires the complete Protected record wrapper (`scheme == "machine-aesgcm-v1"`, 12-byte
    `dek_nonce`, 48-byte `wrapped_dek`, and exact `record_meta == {"kind": "static"}` matching
    `vault-sandbox`'s `packProtectedRecord`), rejects duplicate JSON keys or extra properties,
    rejects reused Standard ciphertext independently of nonce, and persists only a validated
    reconstruction built from the authenticated durable root plus the four validated record fields.
    """
    _ = (conn, record_name)
    if not isinstance(raw_envelope, dict) or set(raw_envelope) != {"ciphertext", "nonce", "wrap_meta"}:
        raise StandardUpgradeError("envelope_invalid", "Protected envelope must contain ciphertext, nonce, and wrap_meta", status=400)
    ciphertext = raw_envelope.get("ciphertext")
    nonce = raw_envelope.get("nonce")
    wrap_meta = raw_envelope.get("wrap_meta")
    if not all(isinstance(v, str) and v for v in (ciphertext, nonce, wrap_meta)):
        raise StandardUpgradeError("envelope_invalid", "Protected envelope fields must be non-empty strings", status=400)
    ct_bytes = _decode_canonical_b64(ciphertext, min_len=16)
    _decode_canonical_b64(nonce, exact_len=12)
    if ct_bytes in old_ciphertexts:
        raise StandardUpgradeError("envelope_invalid", "Replacement envelope matches previous Standard ciphertext", status=400)
    try:
        parsed_wrap = _parse_json_no_duplicate_keys(wrap_meta)
    except (ValueError, TypeError, RecursionError) as exc:
        raise StandardUpgradeError("envelope_invalid", "Protected envelope wrap_meta is not valid JSON", status=400) from exc
    if not isinstance(parsed_wrap, dict):
        raise StandardUpgradeError("envelope_invalid", "Protected envelope wrap_meta must be a JSON object", status=400)
    if parsed_wrap.get("scheme") != "machine-aesgcm-v1":
        raise StandardUpgradeError("envelope_invalid", "Protected envelope wrap_meta scheme is missing or unsupported", status=400)
    dek_nonce = parsed_wrap.get("dek_nonce")
    wrapped_dek = parsed_wrap.get("wrapped_dek")
    _decode_canonical_b64(dek_nonce, exact_len=12)
    _decode_canonical_b64(wrapped_dek, exact_len=48)
    record_meta = parsed_wrap.get("record_meta")
    if not isinstance(record_meta, dict) or set(record_meta) != {"kind"} or record_meta.get("kind") != "static":
        raise StandardUpgradeError("envelope_invalid", "Protected envelope record_meta must be exact static metadata", status=400)
    try:
        if not vault_protected_hd.same_root(current_root_wrap_meta, wrap_meta):
            raise StandardUpgradeError("root_mismatch", "Protected envelope does not match the active Vault root", status=409)
        current_root_base = vault_protected_hd.root_meta(current_root_wrap_meta)
    except StandardUpgradeError:
        raise
    except ValueError as exc:
        raise StandardUpgradeError("envelope_invalid", "Protected envelope wrap_meta is not a valid Passkey root envelope", status=400) from exc
    canonical_wrap_meta = json.dumps(
        {
            **current_root_base,
            "scheme": "machine-aesgcm-v1",
            "record_meta": {"kind": "static"},
            "dek_nonce": dek_nonce,
            "wrapped_dek": wrapped_dek,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return Sealed(ciphertext=ciphertext, nonce=nonce, wrap_meta=canonical_wrap_meta)


@_secure_vault_write
def commit_standard_upgrade(
    conn: Connection,
    name: str,
    payload: dict[str, Any],
    *,
    rp_id: str,
    origin: str,
    user_context: Any = None,
    owner_session_binding: str | None = None,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
) -> dict[str, Any]:
    """Atomically replace Standard envelopes in place with verified Protected envelopes.

    Security invariants enforced inside one atomic SQLite transaction:
    - Instance Owner only, bound to the exact commit_token, Owner session, recipient key digest,
      secret id, and updated_at issued during WebAuthn rebox authorization.
    - PRAGMA secure_delete = ON zeroes overwritten Standard ciphertext bytes in active SQLite pages.
    - Single-row in-place UPDATE preserves id, name, tags, public_meta (incl. TOTP field_types),
      and policy verbatim (incl. always_ask — never weakened).
    - All active grants and pending requests referencing this secret are expired in the same transaction.
    - Pre-commit verification confirms 0 Standard rows, 0 residual decoded Standard ciphertexts,
      0 active grants, and 0 pending requests before recording ``verified_standard_row_removed: True``.
    """
    owner_ctx = require_instance_owner_access(user_context=user_context)
    if not isinstance(payload, dict) or set(payload) != {"commit_token", "recipient_public_key_sha256", "envelopes"}:
        raise InvalidRequestError("standard upgrade commit requires commit_token, recipient_public_key_sha256, and envelopes")
    try:
        commit_id, _ = vault_standard_upgrade.parse_commit_token(payload.get("commit_token"))
        pubkey_sha256 = vault_standard_upgrade.validate_recipient_public_key_sha256(
            payload.get("recipient_public_key_sha256")
        )
    except vault_standard_upgrade.StandardUpgradeContextError as exc:
        raise InvalidRequestError(str(exc)) from exc
    raw_envelopes = payload.get("envelopes")
    if not isinstance(raw_envelopes, list) or not 1 <= len(raw_envelopes) <= MAX_PROTECTED_SECRET_FIELDS:
        raise InvalidRequestError(f"envelopes must contain 1 to {MAX_PROTECTED_SECRET_FIELDS} items")

    session_binding = _resolve_owner_session_binding(owner_ctx, owner_session_binding)
    _reserve_upgrade_target(conn, name)
    with conn.begin_nested():
        row = _require_row(conn, name)
        sorted_fields, old_entries = _require_standard_upgrade_entries(conn, row)
        root_state = _resolve_standard_upgrade_root_and_factors(conn, rp_id=rp_id)
        current_root_wrap_meta = root_state.wrap_meta

        try:
            commit_row = _challenge_row(conn, commit_id, operation=vault_standard_upgrade.COMMIT_OPERATION)
        except InvalidProtectedAuthzError as exc:
            raise StandardUpgradeError("commit_invalid", str(exc), status=403) from exc
        if commit_row["consumed_at"] is not None:
            raise StandardUpgradeError("commit_used", "This conversion commit token was already used")
        expires_at = _parse_iso_datetime(commit_row["expires_at"])
        if expires_at is None or expires_at <= datetime.now(timezone.utc):
            raise StandardUpgradeError("commit_expired", "This conversion commit token expired")
        parsed_commit_stamp = _parse_standard_upgrade_static_stamp(commit_row["secret_updated_at"])
        if parsed_commit_stamp is None:
            raise StandardUpgradeError("commit_invalid", "Conversion commit stamp is invalid", status=403)
        issued_updated_at, issued_root_sha256, issued_requires_attestation = parsed_commit_stamp
        if (
            commit_row["rp_id"] != rp_id
            or commit_row["origin"] != origin
            or commit_row["secret_name"] != row["name"]
            or commit_row["secret_id"] != row["id"]
            or issued_updated_at != str(row["updated_at"])
        ):
            raise StandardUpgradeError("state_changed", "Secret changed before conversion committed")

        expected_commit_hash = vault_standard_upgrade.commit_binding_hash(
            commit_token=str(payload["commit_token"]),
            secret_id=str(row["id"]),
            secret_updated_at=str(row["updated_at"]),
            fields=sorted_fields,
            recipient_pubkey_sha256=pubkey_sha256,
            owner_session_binding=session_binding,
            rp_id=rp_id,
            origin=origin,
            root_sha256=issued_root_sha256,
            requires_root_attestation=issued_requires_attestation,
        )
        if not hmac.compare_digest(str(commit_row["challenge_hash"]), expected_commit_hash):
            raise StandardUpgradeError(
                "commit_invalid", "Conversion commit token does not match this session or key binding", status=403
            )
        _assert_standard_upgrade_root_continuity(
            conn,
            root_state=root_state,
            issued_root_sha256=issued_root_sha256,
            issued_requires_attestation=issued_requires_attestation,
            rp_id=rp_id,
            factor_id=commit_row.get("factor_id"),
            check_legacy_unanimity=True,
        )

        now = _now()
        consumed = conn.execute(
            vault_operation_challenges.update()
            .where(
                vault_operation_challenges.c.id == commit_id,
                vault_operation_challenges.c.operation == vault_standard_upgrade.COMMIT_OPERATION,
                vault_operation_challenges.c.consumed_at.is_(None),
            )
            .values(consumed_at=now)
        )
        if int(consumed.rowcount or 0) != 1:
            raise StandardUpgradeError("commit_used", "This conversion commit token was already used")

        old_ciphertexts: set[bytes] = set()
        for entry in old_entries:
            raw_old_ct = str(entry["envelope"].ciphertext or "")
            try:
                old_ciphertexts.add(base64.b64decode(raw_old_ct, validate=True))
            except (ValueError, binascii.Error):
                old_ciphertexts.add(raw_old_ct.encode("utf-8"))
        default_field = _default_field_name(row)
        expected_by_field = {str(entry["field"]): str(entry["name"]) for entry in old_entries}
        old_extra_created_at: dict[str, str] = {}
        raw_old_fields = _loads(row.get("fields"))
        if isinstance(raw_old_fields, list):
            for item in raw_old_fields:
                if isinstance(item, dict) and isinstance(item.get("name"), str):
                    old_extra_created_at[item["name"]] = str(item.get("created_at") or row["created_at"])

        if len(raw_envelopes) != len(expected_by_field):
            raise StandardUpgradeError("fields_mismatch", "Replacement envelope count does not match secret fields", status=400)
        sealed_by_field: dict[str, Sealed] = {}
        for item in raw_envelopes:
            if not isinstance(item, dict) or set(item) != {"field", "name", "envelope"}:
                raise StandardUpgradeError("envelope_invalid", "Each replacement item must have field, name, and envelope", status=400)
            field_name = item.get("field")
            record_name = item.get("name")
            if not isinstance(field_name, str) or field_name not in expected_by_field or field_name in sealed_by_field:
                raise StandardUpgradeError("fields_mismatch", "Replacement fields do not match secret fields", status=400)
            if record_name != expected_by_field[field_name]:
                raise StandardUpgradeError("fields_mismatch", "Replacement record name does not match target field", status=400)
            sealed_by_field[field_name] = _validate_protected_upgrade_envelope(
                conn,
                current_root_wrap_meta=current_root_wrap_meta,
                record_name=str(record_name),
                raw_envelope=item.get("envelope"),
                old_ciphertexts=old_ciphertexts,
            )

        default_sealed = sealed_by_field[default_field]
        ordered_extra_fields = [
            str(entry["field"]) for entry in old_entries if str(entry["field"]) != default_field
        ]
        new_fields_payload = [
            {
                "name": field_name,
                "ciphertext": sealed_by_field[field_name].ciphertext,
                "nonce": sealed_by_field[field_name].nonce,
                "wrap_meta": sealed_by_field[field_name].wrap_meta,
                "created_at": old_extra_created_at.get(field_name, str(row["created_at"])),
                "updated_at": now,
            }
            for field_name in ordered_extra_fields
        ]
        stored_fields_json = json.dumps(new_fields_payload) if new_fields_payload else None

        updated = conn.execute(
            vault_secrets.update()
            .where(
                vault_secrets.c.id == row["id"],
                vault_secrets.c.protection == "standard",
                vault_secrets.c.updated_at == row["updated_at"],
            )
            .values(
                protection="protected",
                ciphertext=default_sealed.ciphertext,
                nonce=default_sealed.nonce,
                wrap_meta=default_sealed.wrap_meta,
                fields=stored_fields_json,
                updated_at=now,
            )
        )
        if int(updated.rowcount or 0) != 1:
            raise StandardUpgradeError("state_changed", "Secret changed before conversion committed")

        active_grant_rows = active_grant_rows_for_secret(conn, str(row["name"]))
        release_scopes = agent_release_scopes_after_rows(conn, active_grant_rows, cache=cache)
        expired_grants = _expire_grant_rows(
            conn,
            active_grant_rows,
            cache=cache,
            reason="grant-expired-protection-upgraded",
        )
        expired_requests = _expire_pending_requests_for_secret(
            conn,
            str(row["name"]),
            reason="request-expired-protection-upgraded",
        )

        # Pre-commit verification (Requirement #5): confirm 0 Standard copies,
        # 0 residual old ciphertext fingerprints, 0 active grants, and 0 pending requests.
        matching_rows = [
            dict(r)
            for r in conn.execute(
                select(vault_secrets).where(
                    or_(
                        vault_secrets.c.id == row["id"],
                        func.lower(vault_secrets.c.name) == str(row["name"]).lower(),
                    )
                )
            ).mappings()
        ]
        if len(matching_rows) != 1 or matching_rows[0]["protection"] != "protected":
            raise StandardUpgradeError("verification_failed", "Pre-commit verification failed: Standard copy still present", status=500)
        reloaded = matching_rows[0]
        reloaded_entries = _record_entries(reloaded, strict=True)
        if sorted(str(e["field"]) for e in reloaded_entries) != sorted_fields:
            raise StandardUpgradeError("verification_failed", "Pre-commit verification failed: upgraded field set mismatch", status=500)
        for entry in reloaded_entries:
            env = entry["envelope"]
            expected = sealed_by_field[str(entry["field"])]
            reloaded_ct_bytes = _decode_canonical_b64(env.ciphertext, min_len=16)
            if (
                env.ciphertext != expected.ciphertext
                or env.nonce != expected.nonce
                or env.wrap_meta != expected.wrap_meta
                or reloaded_ct_bytes in old_ciphertexts
            ):
                raise StandardUpgradeError("verification_failed", "Pre-commit verification failed: residual Standard envelope", status=500)
        if active_grant_rows_for_secret(conn, str(row["name"])):
            raise StandardUpgradeError("verification_failed", "Pre-commit verification failed: active grant still present", status=500)
        remaining_pending = [
            dict(r)
            for r in conn.execute(
                select(vault_requests).where(
                    vault_requests.c.status == "pending",
                    vault_requests.c.request_type.in_(("access", "sign")),
                )
            ).mappings()
            if r.get("secret_name") == row["name"] or _request_covers_any_member(dict(r), {str(row["name"])})
        ]
        if remaining_pending:
            raise StandardUpgradeError("verification_failed", "Pre-commit verification failed: pending request still present", status=500)

        _promote_legacy_vault_setup_on_commit(
            conn,
            root_state=root_state,
            factor_id=commit_row.get("factor_id"),
            attested_challenge_id=commit_id,
            attested_by_operation=vault_standard_upgrade.COMMIT_OPERATION,
            now=now,
        )

        audit(
            conn,
            "protection-upgraded",
            secret_name=str(row["name"]),
            delivery={
                "from": "standard",
                "to": "protected",
                "field_count": len(sorted_fields),
                "verified_standard_row_removed": True,
                "grants_expired": expired_grants,
                "requests_expired": expired_requests,
                "factor_id": commit_row["factor_id"],
                "commit_id": commit_id,
            },
            request_id=commit_id,
        )
        return {
            "ok": True,
            "secret": _meta_payload(reloaded),
            "verified_standard_row_removed": True,
            "grants_expired": expired_grants,
            "requests_expired": expired_requests,
            "release_scopes": release_scopes,
        }


def _validate_protected_upgrade_key_envelope(
    *,
    current_root_wrap_meta: str,
    record_name: str,
    key_info: dict[str, Any],
    raw_envelope: Any,
    old_ciphertext_bytes: bytes,
    derived_hd_accounts: list[dict[str, Any]] | None = None,
) -> tuple[Sealed, Any]:
    """Validate one Protected replacement envelope for a signing key or HD wallet.

    Reconstructs canonical ``wrap_meta`` from the authenticated durable Passkey root plus exact
    validated ``record_meta``, ``dek_nonce``, and ``wrapped_dek``. Returns ``(sealed, expected_public)``
    where ``expected_public`` is the compressed/ed25519 public key hex (local) or the verified 20x5
    HD public table (hd-seed).
    """
    if not isinstance(raw_envelope, dict) or set(raw_envelope) != {"ciphertext", "nonce", "wrap_meta"}:
        raise StandardUpgradeError("envelope_invalid", "Protected envelope must contain ciphertext, nonce, and wrap_meta", status=400)
    ciphertext = raw_envelope.get("ciphertext")
    nonce = raw_envelope.get("nonce")
    wrap_meta = raw_envelope.get("wrap_meta")
    if not all(isinstance(v, str) and v for v in (ciphertext, nonce, wrap_meta)):
        raise StandardUpgradeError("envelope_invalid", "Protected envelope fields must be non-empty strings", status=400)
    ct_bytes = _decode_canonical_b64(ciphertext, min_len=16)
    _decode_canonical_b64(nonce, exact_len=12)
    if ct_bytes == old_ciphertext_bytes:
        raise StandardUpgradeError("envelope_invalid", "Replacement envelope matches previous Standard ciphertext", status=400)
    try:
        parsed_wrap = _parse_json_no_duplicate_keys(wrap_meta)
    except (ValueError, TypeError, RecursionError) as exc:
        raise StandardUpgradeError("envelope_invalid", "Protected envelope wrap_meta is not valid JSON", status=400) from exc
    if not isinstance(parsed_wrap, dict):
        raise StandardUpgradeError("envelope_invalid", "Protected envelope wrap_meta must be a JSON object", status=400)
    if parsed_wrap.get("scheme") != "machine-aesgcm-v1":
        raise StandardUpgradeError("envelope_invalid", "Protected envelope wrap_meta scheme is missing or unsupported", status=400)
    dek_nonce = parsed_wrap.get("dek_nonce")
    wrapped_dek = parsed_wrap.get("wrapped_dek")
    _decode_canonical_b64(dek_nonce, exact_len=12)
    _decode_canonical_b64(wrapped_dek, exact_len=48)
    try:
        if not vault_protected_hd.same_root(current_root_wrap_meta, wrap_meta):
            raise StandardUpgradeError("root_mismatch", "Protected envelope does not match the active Vault root", status=409)
        current_root_base = vault_protected_hd.root_meta(current_root_wrap_meta)
    except StandardUpgradeError:
        raise
    except ValueError as exc:
        raise StandardUpgradeError("envelope_invalid", "Protected envelope wrap_meta is not a valid Passkey root envelope", status=400) from exc

    mode = key_info["mode"]
    raw_rm = parsed_wrap.get("record_meta")
    if mode == "keypair-secp256k1":
        if len(ct_bytes) != 48:
            raise StandardUpgradeError("envelope_invalid", "Protected secp256k1 envelope ciphertext must be exactly 48 bytes", status=400)
        expected_pk = str(key_info["expected_public_key"])
        if (
            not isinstance(raw_rm, dict)
            or set(raw_rm) != {"kind", "public_key"}
            or raw_rm.get("kind") != "keypair"
            or raw_rm.get("public_key") != expected_pk
        ):
            raise StandardUpgradeError("envelope_invalid", "Protected secp256k1 envelope record_meta mismatch", status=400)
        canonical_rm: dict[str, Any] = {"kind": "keypair", "public_key": expected_pk}
        expected_public: Any = expected_pk
    elif mode == "keypair-ed25519":
        if len(ct_bytes) != 48:
            raise StandardUpgradeError("envelope_invalid", "Protected ed25519 envelope ciphertext must be exactly 48 bytes", status=400)
        expected_pk = str(key_info["expected_public_key"])
        if (
            not isinstance(raw_rm, dict)
            or set(raw_rm) != {"kind", "public_key", "curve"}
            or raw_rm.get("kind") != "keypair"
            or raw_rm.get("curve") != "ed25519"
            or raw_rm.get("public_key") != expected_pk
        ):
            raise StandardUpgradeError("envelope_invalid", "Protected ed25519 envelope record_meta mismatch", status=400)
        canonical_rm = {"kind": "keypair", "public_key": expected_pk, "curve": "ed25519"}
        expected_public = expected_pk
    elif mode == "hd-seed":
        if len(ct_bytes) != 112:
            raise StandardUpgradeError("envelope_invalid", "Converted Protected HD envelope ciphertext must be exactly 112 bytes", status=400)
        candidate_sealed = Sealed(ciphertext=ciphertext, nonce=nonce, wrap_meta=wrap_meta)
        try:
            env_table = vault_protected_hd.envelope_table(record_name, candidate_sealed)
        except ValueError as exc:
            raise StandardUpgradeError("envelope_invalid", f"Protected HD envelope is invalid: {exc}", status=400) from exc
        stored_accounts = key_info["accounts"]
        has_profile = bool(key_info["has_bitcoin_profile"])
        if not has_profile:
            if not isinstance(derived_hd_accounts, list) or len(derived_hd_accounts) != vault_hd.ACCOUNT_LIMIT:
                raise StandardUpgradeError(
                    "envelope_invalid",
                    "Legacy 3-key HD wallet requires avault-derived 5-key table cross-check before staging",
                    status=400,
                )
            try:
                derived_table = vault_protected_hd.public_table(derived_hd_accounts)
            except ValueError as exc:
                raise StandardUpgradeError("envelope_invalid", "avault-derived HD table is invalid", status=400) from exc
            if env_table != derived_table:
                raise StandardUpgradeError("envelope_invalid", "Protected HD accounts disagree with avault-derived public keys", status=400)
        for idx, (env_row, old_row) in enumerate(zip(env_table, stored_accounts, strict=True)):
            for field in ("evm", "bitcoin", "solana"):
                if env_row[field] != old_row[field]:
                    raise StandardUpgradeError("envelope_invalid", f"Protected HD account {idx} disagrees with stored {field} public key", status=400)
            if has_profile:
                for field in ("bitcoin_p2pkh", "bitcoin_p2wpkh"):
                    if env_row[field] != old_row[field]:
                        raise StandardUpgradeError("envelope_invalid", f"Protected HD account {idx} disagrees with stored {field} public key", status=400)
        canonical_rm = {
            "kind": vault_hd.SIGNER_KIND,
            "profile": vault_hd.BITCOIN_PROFILE,
            "accounts": env_table,
        }
        expected_public = env_table
    else:
        raise StandardUpgradeError("kind_unsupported", "Unsupported key upgrade mode", status=400)

    canonical_wrap_meta = json.dumps(
        {
            **current_root_base,
            "scheme": "machine-aesgcm-v1",
            "record_meta": canonical_rm,
            "dek_nonce": dek_nonce,
            "wrapped_dek": wrapped_dek,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return Sealed(ciphertext=ciphertext, nonce=nonce, wrap_meta=canonical_wrap_meta), expected_public


@_secure_vault_write
def stage_standard_upgrade_key(
    conn: Connection,
    name: str,
    payload: dict[str, Any],
    *,
    rp_id: str,
    origin: str,
    user_context: Any = None,
    owner_session_binding: str | None = None,
    derived_hd_accounts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Phase 1 -> Phase 2 staging for signing-key / HD-wallet conversion (Design Note v2 A2).

    Consumes the single-use Phase 1 ``commit_token``, validates the candidate Protected envelope,
    reconstructs canonical ``wrap_meta`` ONCE, persists the verbatim staged bytes to
    ``vault_standard_upgrade_staged`` (5-minute TTL), mints a fresh ``proof_nonce`` AFTER
    persistence, and returns ``verify_context`` + ``staged_envelope`` for Sandbox Instance 2.
    ``vault_secrets`` is NOT touched by a single byte.
    """
    owner_ctx = require_instance_owner_access(user_context=user_context)
    if not isinstance(payload, dict) or set(payload) != {"commit_token", "recipient_public_key_sha256", "envelope"}:
        raise InvalidRequestError("standard upgrade stage requires commit_token, recipient_public_key_sha256, and envelope")
    try:
        commit_id, _ = vault_standard_upgrade.parse_commit_token(payload.get("commit_token"))
        pubkey_sha256 = vault_standard_upgrade.validate_recipient_public_key_sha256(
            payload.get("recipient_public_key_sha256")
        )
    except vault_standard_upgrade.StandardUpgradeContextError as exc:
        raise InvalidRequestError(str(exc)) from exc

    session_binding = _resolve_owner_session_binding(owner_ctx, owner_session_binding)
    _reserve_upgrade_target(conn, name)
    with conn.begin_nested():
        _purge_expired_standard_upgrade_staged(conn)
        row = _require_row(conn, name)
        key_info = _require_standard_upgrade_key_target(conn, row)
        root_state = _resolve_standard_upgrade_root_and_factors(conn, rp_id=rp_id)
        current_root_wrap_meta = root_state.wrap_meta

        try:
            commit_row = _challenge_row(conn, commit_id, operation=vault_standard_upgrade.KEY_COMMIT_OPERATION)
        except InvalidProtectedAuthzError as exc:
            raise StandardUpgradeError("commit_invalid", str(exc), status=403) from exc
        if commit_row["consumed_at"] is not None:
            raise StandardUpgradeError("commit_used", "This conversion commit token was already used")
        expires_at = _parse_iso_datetime(commit_row["expires_at"])
        if expires_at is None or expires_at <= datetime.now(timezone.utc):
            raise StandardUpgradeError("commit_expired", "This conversion commit token expired")
        parsed_stage_stamp = _parse_standard_upgrade_key_stage_stamp(commit_row["secret_updated_at"])
        if parsed_stage_stamp is None:
            raise StandardUpgradeError("commit_invalid", "Conversion commit stamp is invalid", status=403)
        issued_updated_at, issued_state_hash, issued_root_sha256, issued_requires_attestation = parsed_stage_stamp
        live_state_hash = _standard_upgrade_key_state_hash(row)
        live_stage_stamp = _standard_upgrade_key_stage_stamp(row, issued_root_sha256, issued_requires_attestation)
        if (
            commit_row["rp_id"] != rp_id
            or commit_row["origin"] != origin
            or commit_row["secret_name"] != row["name"]
            or commit_row["secret_id"] != row["id"]
            or issued_updated_at != str(row["updated_at"])
            or not hmac.compare_digest(issued_state_hash, live_state_hash)
        ):
            raise StandardUpgradeError("state_changed", "Signing key changed or was used before conversion staged")

        expected_commit_hash = vault_standard_upgrade.key_commit_binding_hash(
            commit_token=str(payload["commit_token"]),
            secret_id=str(row["id"]),
            secret_updated_at=str(row["updated_at"]),
            secret_use_count=int(row["use_count"] or 0),
            secret_last_used_at=row.get("last_used_at"),
            mode=key_info["mode"],
            expected_public_summary=key_info["expected_public_summary"],
            recipient_pubkey_sha256=pubkey_sha256,
            owner_session_binding=session_binding,
            rp_id=rp_id,
            origin=origin,
            secret_state_hash=live_state_hash,
            root_sha256=issued_root_sha256,
            requires_root_attestation=issued_requires_attestation,
        )
        if not hmac.compare_digest(str(commit_row["challenge_hash"]), expected_commit_hash):
            raise StandardUpgradeError(
                "commit_invalid", "Conversion commit token does not match this session, key state, or key binding", status=403
            )
        _assert_standard_upgrade_root_continuity(
            conn,
            root_state=root_state,
            issued_root_sha256=issued_root_sha256,
            issued_requires_attestation=issued_requires_attestation,
            rp_id=rp_id,
            factor_id=commit_row.get("factor_id"),
            check_legacy_unanimity=True,
        )

        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        consumed = conn.execute(
            vault_operation_challenges.update()
            .where(
                vault_operation_challenges.c.id == commit_id,
                vault_operation_challenges.c.operation == vault_standard_upgrade.KEY_COMMIT_OPERATION,
                vault_operation_challenges.c.consumed_at.is_(None),
            )
            .values(consumed_at=now)
        )
        if int(consumed.rowcount or 0) != 1:
            raise StandardUpgradeError("commit_used", "This conversion commit token was already used")

        raw_old_ct = str(row.get("ciphertext") or "")
        try:
            old_ct_bytes = base64.b64decode(raw_old_ct, validate=True)
        except (ValueError, binascii.Error):
            old_ct_bytes = raw_old_ct.encode("utf-8")

        staged_sealed, expected_public = _validate_protected_upgrade_key_envelope(
            current_root_wrap_meta=current_root_wrap_meta,
            record_name=str(row["name"]),
            key_info=key_info,
            raw_envelope=payload.get("envelope"),
            old_ciphertext_bytes=old_ct_bytes,
            derived_hd_accounts=derived_hd_accounts,
        )
        staged_sha = vault_standard_upgrade.compute_staged_envelope_sha256(
            ciphertext=staged_sealed.ciphertext,
            nonce=staged_sealed.nonce,
            wrap_meta=staged_sealed.wrap_meta,
        )
        enabled_count = key_info.get("enabled_account_count")
        slots = vault_standard_upgrade.expected_verify_slots(key_info["mode"], enabled_count)
        verify_challenge_id = _id("vfy")
        proof_nonce = secrets.token_hex(32)
        stage_expires_at = (
            (now_dt + timedelta(seconds=vault_standard_upgrade.STAGE_TTL_SECONDS))
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )

        # Remove any previous uncompleted staged attempt for this secret before inserting the new one.
        conn.execute(
            vault_standard_upgrade_staged.delete().where(
                vault_standard_upgrade_staged.c.secret_id == row["id"]
            )
        )
        conn.execute(
            vault_standard_upgrade_staged.insert().values(
                verify_challenge_id=verify_challenge_id,
                commit_id=commit_id,
                secret_id=row["id"],
                secret_name=str(row["name"]),
                mode=key_info["mode"],
                secret_updated_at=live_stage_stamp,
                secret_use_count=int(row["use_count"] or 0),
                secret_last_used_at=row.get("last_used_at"),
                ciphertext=staged_sealed.ciphertext,
                nonce=staged_sealed.nonce,
                wrap_meta=staged_sealed.wrap_meta,
                staged_envelope_sha256=staged_sha,
                proof_nonce=proof_nonce,
                slots_json=json.dumps(slots, separators=(",", ":")),
                expected_public_json=json.dumps(expected_public, separators=(",", ":")),
                enabled_account_count=enabled_count,
                owner_session_binding=session_binding,
                rp_id=rp_id,
                origin=origin,
                factor_id=commit_row["factor_id"],
                expires_at=stage_expires_at,
                created_at=now,
            )
        )

        verify_context: dict[str, Any] = {
            "v": 1,
            "purpose": vault_standard_upgrade.KEY_VERIFY_PURPOSE,
            "verifyChallengeId": verify_challenge_id,
            "secretId": str(row["id"]),
            "name": str(row["name"]),
            "mode": key_info["mode"],
            "proofNonce": proof_nonce,
            "stagedEnvelopeSha256": staged_sha,
            "expiresAt": stage_expires_at,
            "rpId": rp_id,
            "origin": origin,
            "slots": slots,
        }
        if key_info["mode"] == "hd-seed":
            verify_context["expectedAccounts"] = expected_public
            verify_context["enabledAccountCount"] = enabled_count
        else:
            verify_context["expectedPublicKey"] = expected_public

        return {
            "ok": True,
            "verify_context": verify_context,
            "staged_envelope": {
                "ciphertext": staged_sealed.ciphertext,
                "nonce": staged_sealed.nonce,
                "wrap_meta": staged_sealed.wrap_meta,
            },
        }


@_secure_vault_write
def cancel_standard_upgrade_key(
    conn: Connection,
    name: str,
    payload: dict[str, Any] | None = None,
    *,
    user_context: Any = None,
    owner_session_binding: str | None = None,
) -> dict[str, Any]:
    """Immediately delete pending staged ciphertext when the owner closes Step 2 without finishing."""
    owner_ctx = require_instance_owner_access(user_context=user_context)
    if not isinstance(payload, dict):
        raise InvalidRequestError("standard upgrade cancel payload must be a JSON object")
    if set(payload) != {"verify_challenge_id"}:
        raise InvalidRequestError("standard upgrade cancel requires verify_challenge_id only")
    try:
        verify_id = vault_standard_upgrade.parse_verify_challenge_id(payload.get("verify_challenge_id"))
    except vault_standard_upgrade.StandardUpgradeContextError as exc:
        raise InvalidRequestError(str(exc)) from exc
    session_binding = _resolve_owner_session_binding(owner_ctx, owner_session_binding)
    with conn.begin_nested():
        _purge_expired_standard_upgrade_staged(conn)
        stmt = vault_standard_upgrade_staged.delete().where(
            vault_standard_upgrade_staged.c.secret_name == name,
            vault_standard_upgrade_staged.c.owner_session_binding == session_binding,
            vault_standard_upgrade_staged.c.verify_challenge_id == verify_id,
        )
        res = conn.execute(stmt)
    return {"ok": True, "cancelled": int(res.rowcount or 0)}


def _assert_key_upgrade_proof_scheme(signature: dict[str, Any], expected_scheme: str, slot: str) -> None:
    if "scheme" in signature:
        if not isinstance(signature["scheme"], str) or signature["scheme"] != expected_scheme:
            raise ValueError(f"unexpected signature scheme for slot {slot}")


def _verify_key_upgrade_proof_slot(
    *,
    slot: str,
    msg: bytes,
    signature: Any,
    mode: str,
    old_local_pk_hex: str | None,
    old_hd_accounts: list[dict[str, Any]] | None,
    verified_hd_table: list[dict[str, Any]] | None,
) -> None:
    """Verify one B1/B2 proof signature against pre-conversion OLD public keys (Guardrail #3)."""
    if not isinstance(signature, dict) or set(signature) - {"signature", "recovery_id", "scheme"}:
        raise ValueError(f"invalid signature shape for slot {slot}")
    raw_sig = signature.get("signature")
    if not isinstance(raw_sig, str) or not raw_sig or len(raw_sig) % 2:
        raise ValueError(f"invalid signature hex for slot {slot}")
    digest = hashlib.sha256(msg).digest()
    if mode == "keypair-secp256k1":
        assert old_local_pk_hex is not None
        pk_bytes = bytes.fromhex(old_local_pk_hex)
        if slot == "local:secp256k1:ecdsa":
            _assert_key_upgrade_proof_scheme(signature, "ecdsa-secp256k1-recoverable", slot)
            vault_signatures.verify_ecdsa(
                public_key_bytes=pk_bytes,
                digest_bytes=digest,
                scheme="ecdsa-secp256k1-recoverable",
                signature=signature,
            )
            return
        if slot == "local:secp256k1:taproot":
            _assert_key_upgrade_proof_scheme(signature, "schnorr-secp256k1-bip341-keypath", slot)
            if signature.get("recovery_id") is not None:
                raise ValueError("Taproot Schnorr signature must not include recovery_id")
            vault_signatures.verify_taproot(
                public_key_bytes=pk_bytes,
                digest_bytes=digest,
                signature=signature,
            )
            return
        raise ValueError(f"unexpected secp256k1 slot {slot}")

    if mode == "keypair-ed25519":
        assert old_local_pk_hex is not None
        if slot != "local:ed25519":
            raise ValueError(f"unexpected ed25519 slot {slot}")
        _assert_key_upgrade_proof_scheme(signature, "ed25519", slot)
        if signature.get("recovery_id") is not None:
            raise ValueError("Ed25519 signature must not include recovery_id")
        vault_solana.verify_signature(old_local_pk_hex, msg.hex(), raw_sig)
        return

    assert old_hd_accounts is not None and verified_hd_table is not None
    parts = slot.split(":")
    if len(parts) not in (3, 4) or parts[0] != "hd":
        raise ValueError(f"unexpected hd slot {slot}")
    acct_idx = int(parts[1])
    if not 0 <= acct_idx < vault_hd.ACCOUNT_LIMIT:
        raise ValueError(f"hd account out of range in slot {slot}")
    old_row = old_hd_accounts[acct_idx]
    v1_row = verified_hd_table[acct_idx]
    if len(parts) == 3 and parts[2] == "evm":
        _assert_key_upgrade_proof_scheme(signature, "ecdsa-secp256k1-recoverable", slot)
        vault_signatures.verify_ecdsa(
            public_key_bytes=bytes.fromhex(old_row["evm"]),
            digest_bytes=digest,
            scheme="ecdsa-secp256k1-recoverable",
            signature=signature,
        )
        return
    if len(parts) == 3 and parts[2] == "solana":
        _assert_key_upgrade_proof_scheme(signature, "ed25519", slot)
        if signature.get("recovery_id") is not None:
            raise ValueError("Ed25519 signature must not include recovery_id")
        vault_solana.verify_signature(old_row["solana"], msg.hex(), raw_sig)
        return
    if len(parts) == 4 and parts[2] == "btc":
        addr_type = parts[3]
        if addr_type == "p2tr":
            _assert_key_upgrade_proof_scheme(signature, "schnorr-secp256k1-bip341-keypath", slot)
            if signature.get("recovery_id") is not None:
                raise ValueError("Taproot Schnorr signature must not include recovery_id")
            vault_signatures.verify_taproot(
                public_key_bytes=bytes.fromhex(old_row["bitcoin"]),
                digest_bytes=digest,
                signature=signature,
            )
            return
        if addr_type in ("p2pkh", "p2wpkh"):
            _assert_key_upgrade_proof_scheme(signature, vault_bitcoin.ECDSA_SCHEME, slot)
            key_field = "bitcoin_p2pkh" if addr_type == "p2pkh" else "bitcoin_p2wpkh"
            pk_hex = old_row.get(key_field) or v1_row[key_field]
            if pk_hex != v1_row[key_field]:
                raise ValueError(f"HD {key_field} disagrees with stored row")
            vault_signatures.verify_ecdsa(
                public_key_bytes=bytes.fromhex(pk_hex),
                digest_bytes=digest,
                scheme=vault_bitcoin.ECDSA_SCHEME,
                signature=signature,
            )
            return
    raise ValueError(f"unsupported hd proof slot {slot}")


@_secure_vault_write
def commit_standard_upgrade_key(
    conn: Connection,
    name: str,
    payload: dict[str, Any],
    *,
    rp_id: str,
    origin: str,
    user_context: Any = None,
    owner_session_binding: str | None = None,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
) -> dict[str, Any]:
    """Phase 2 atomic commit for signing-key / HD-wallet conversion (Design Note v2 A2 + Guardrails #3/#4).

    Inside ONE atomic write transaction:
    - Loads the persisted staged envelope from ``vault_standard_upgrade_staged`` (never trusts caller envelope).
    - Reads the LIVE Standard ``vault_secrets`` row in the same transaction (zero TOCTOU gap) and checks
      all 3 CAS fields (``updated_at``, ``use_count``, ``last_used_at``) + ``protection='standard'``.
    - Verifies EVERY B1/B2 proof signature against the pre-conversion OLD public keys read directly from
      the live Standard row (deriving BIP-341 Taproot output keys server-side from OLD internal pubkeys).
    - Consumes/deletes the staged row, conditionally writes the EXACT VERBATIM staged bytes into
      ``vault_secrets``, tightens ``always_ask=True`` (local & all 20 HD accounts), expires all active
      grants, pending ``access``/``sign`` requests, and open ``signing_policy`` challenges, and verifies
      zero Standard copy remains before committing.
    """
    owner_ctx = require_instance_owner_access(user_context=user_context)
    if not isinstance(payload, dict) or set(payload) != {"verify_challenge_id", "actual_envelope_sha256", "signatures"}:
        raise InvalidRequestError(
            "standard upgrade key commit requires verify_challenge_id, actual_envelope_sha256, and signatures"
        )
    try:
        verify_id = vault_standard_upgrade.parse_verify_challenge_id(payload.get("verify_challenge_id"))
        actual_sha = vault_standard_upgrade.validate_recipient_public_key_sha256(
            payload.get("actual_envelope_sha256")
        )
    except vault_standard_upgrade.StandardUpgradeContextError as exc:
        raise InvalidRequestError(str(exc)) from exc
    raw_signatures = payload.get("signatures")
    if not isinstance(raw_signatures, dict) or not raw_signatures:
        raise InvalidRequestError("signatures must be a non-empty object")

    session_binding = _resolve_owner_session_binding(owner_ctx, owner_session_binding)
    _reserve_upgrade_target(conn, name)
    with conn.begin_nested():
        staged_row = conn.execute(
            select(vault_standard_upgrade_staged).where(
                vault_standard_upgrade_staged.c.verify_challenge_id == verify_id
            )
        ).mappings().first()
        if staged_row is None:
            raise StandardUpgradeError("commit_invalid", "Staged verification challenge was not found or already used", status=403)
        staged = dict(staged_row)
        expires_at = _parse_iso_datetime(staged["expires_at"])
        if expires_at is None or expires_at <= datetime.now(timezone.utc):
            conn.execute(
                vault_standard_upgrade_staged.delete().where(
                    vault_standard_upgrade_staged.c.verify_challenge_id == verify_id
                )
            )
            raise StandardUpgradeError("commit_expired", "Staged verification challenge expired")
        if (
            staged["secret_name"] != name
            or staged["rp_id"] != rp_id
            or staged["origin"] != origin
            or not hmac.compare_digest(str(staged["owner_session_binding"]), session_binding)
        ):
            raise StandardUpgradeError(
                "commit_invalid", "Verification challenge does not match this session or target", status=403
            )

        recomputed_staged_sha = vault_standard_upgrade.compute_staged_envelope_sha256(
            ciphertext=str(staged["ciphertext"]),
            nonce=str(staged["nonce"]),
            wrap_meta=str(staged["wrap_meta"]),
        )
        if not hmac.compare_digest(recomputed_staged_sha, str(staged["staged_envelope_sha256"])) or not hmac.compare_digest(
            actual_sha, recomputed_staged_sha
        ):
            raise StandardUpgradeError("verification_failed", "Staged envelope digest mismatch", status=400)

        # Guardrail #4: Read live Standard row & OLD public keys inside the SAME write transaction.
        row = _require_row(conn, name)
        key_info = _require_standard_upgrade_key_target(conn, row)
        parsed_staged_stamp = _parse_standard_upgrade_key_stage_stamp(staged["secret_updated_at"])
        if parsed_staged_stamp is None:
            raise StandardUpgradeError("commit_invalid", "Staged verification stamp is invalid", status=403)
        issued_updated_at, issued_state_hash, issued_root_sha256, issued_requires_attestation = parsed_staged_stamp
        live_state_hash = _standard_upgrade_key_state_hash(row)
        if (
            row["id"] != staged["secret_id"]
            or key_info["mode"] != staged["mode"]
            or issued_updated_at != str(row["updated_at"])
            or not hmac.compare_digest(issued_state_hash, live_state_hash)
            or int(row["use_count"] or 0) != int(staged["secret_use_count"])
            or row.get("last_used_at") != staged.get("secret_last_used_at")
        ):
            raise StandardUpgradeError("state_changed", "Signing key changed or was used before conversion completed")

        # Confirm active durable Vault root still matches the authorized root, exact factor, and staged envelope.
        root_state = _resolve_standard_upgrade_root_and_factors(conn, rp_id=rp_id)
        _assert_standard_upgrade_root_continuity(
            conn,
            root_state=root_state,
            issued_root_sha256=issued_root_sha256,
            issued_requires_attestation=issued_requires_attestation,
            rp_id=rp_id,
            factor_id=staged.get("factor_id"),
            check_legacy_unanimity=True,
        )
        current_root_wrap_meta = root_state.wrap_meta
        try:
            if not vault_protected_hd.same_root(current_root_wrap_meta, str(staged["wrap_meta"])):
                raise StandardUpgradeError("root_mismatch", "Staged envelope root no longer matches the active Vault root", status=409)
        except StandardUpgradeError:
            raise
        except ValueError as exc:
            raise StandardUpgradeError("envelope_invalid", "Staged envelope root metadata is invalid", status=400) from exc

        slots = json.loads(str(staged["slots_json"]))
        expected_public = json.loads(str(staged["expected_public_json"]))
        mode = str(staged["mode"])
        expected_slots = vault_standard_upgrade.expected_verify_slots(mode, key_info.get("enabled_account_count"))
        if slots != expected_slots or set(raw_signatures) != set(slots):
            raise StandardUpgradeError("verification_failed", "Proof signatures do not match required verification slots", status=400)

        old_local_pk_hex: str | None = None
        old_hd_accounts: list[dict[str, Any]] | None = None
        verified_hd_table: list[dict[str, Any]] | None = None
        if mode in ("keypair-secp256k1", "keypair-ed25519"):
            old_local_pk_hex = str(key_info["expected_public_key"])
            if expected_public != old_local_pk_hex:
                raise StandardUpgradeError("state_changed", "Stored signing public key changed before commit")
        else:
            old_hd_accounts = key_info["accounts"]
            verified_hd_table = expected_public
            if not isinstance(verified_hd_table, list) or len(verified_hd_table) != vault_hd.ACCOUNT_LIMIT:
                raise StandardUpgradeError("verification_failed", "Staged HD public table is invalid", status=400)
            live_profile = vault_hd.BITCOIN_PROFILE if key_info["has_bitcoin_profile"] else None
            fields_to_compare = vault_hd.public_fields(live_profile)
            for idx, (old_row, v1_row) in enumerate(zip(old_hd_accounts, verified_hd_table, strict=True)):
                for field in fields_to_compare:
                    if old_row.get(field) != v1_row.get(field):
                        raise StandardUpgradeError("state_changed", f"Stored HD account {idx} changed before commit")

        # Verify EVERY B1/B2 proof signature against the OLD public keys BEFORE destroying Standard copy!
        for slot in slots:
            try:
                msg = vault_standard_upgrade.build_key_upgrade_proof_message(
                    verify_challenge_id=verify_id,
                    secret_id=str(row["id"]),
                    name=str(row["name"]),
                    proof_nonce_hex=str(staged["proof_nonce"]),
                    actual_envelope_sha256_hex=recomputed_staged_sha,
                    slot=slot,
                )
                _verify_key_upgrade_proof_slot(
                    slot=slot,
                    msg=msg,
                    signature=raw_signatures[slot],
                    mode=mode,
                    old_local_pk_hex=old_local_pk_hex,
                    old_hd_accounts=old_hd_accounts,
                    verified_hd_table=verified_hd_table,
                )
            except (ValueError, vault_solana.SolanaSigningError, vault_standard_upgrade.StandardUpgradeContextError) as exc:
                raise StandardUpgradeError(
                    "verification_failed", f"Independent key proof failed for slot {slot}: {exc}", status=400
                ) from exc

        # Consume staged row (single-use).
        deleted_staged = conn.execute(
            vault_standard_upgrade_staged.delete().where(
                vault_standard_upgrade_staged.c.verify_challenge_id == verify_id
            )
        )
        if int(deleted_staged.rowcount or 0) != 1:
            raise StandardUpgradeError("commit_used", "Staged verification challenge was already used")

        raw_old_ct = str(row.get("ciphertext") or "")
        try:
            old_ct_bytes = base64.b64decode(raw_old_ct, validate=True)
        except (ValueError, binascii.Error):
            old_ct_bytes = raw_old_ct.encode("utf-8")

        # Tighten policy: Protected signing keys always require explicit approval.
        # Local keypairs store always_ask in policy; HD wallets store it per account in public_meta.
        updated_policy = dict(_secret_policy(row))
        if mode != "hd-seed":
            updated_policy["always_ask"] = True
        else:
            updated_policy.pop("always_ask", None)
        updated_public_meta = dict(_public_meta(row.get("public_meta")))
        if mode == "hd-seed":
            assert old_hd_accounts is not None and verified_hd_table is not None
            updated_public_meta["bitcoin_profile"] = vault_hd.BITCOIN_PROFILE
            updated_public_meta["hd_accounts"] = [
                {
                    "account": idx,
                    "evm": v1_row["evm"],
                    "bitcoin": v1_row["bitcoin"],
                    "solana": v1_row["solana"],
                    "bitcoin_p2pkh": v1_row["bitcoin_p2pkh"],
                    "bitcoin_p2wpkh": v1_row["bitcoin_p2wpkh"],
                    "enabled": bool(old_row["enabled"]),
                    "name": old_row.get("name"),
                    "always_ask": True,
                    "last_signer": old_row.get("last_signer"),
                }
                for idx, (old_row, v1_row) in enumerate(zip(old_hd_accounts, verified_hd_table, strict=True))
            ]

        now = _now()
        last_used_cond = (
            vault_secrets.c.last_used_at.is_(None)
            if row.get("last_used_at") is None
            else vault_secrets.c.last_used_at == row.get("last_used_at")
        )
        # Write the EXACT VERBATIM staged (ciphertext, nonce, wrap_meta) with 3-field CAS!
        updated = conn.execute(
            vault_secrets.update()
            .where(
                vault_secrets.c.id == row["id"],
                vault_secrets.c.protection == "standard",
                vault_secrets.c.updated_at == row["updated_at"],
                vault_secrets.c.use_count == row["use_count"],
                last_used_cond,
            )
            .values(
                protection="protected",
                ciphertext=str(staged["ciphertext"]),
                nonce=str(staged["nonce"]),
                wrap_meta=str(staged["wrap_meta"]),
                policy=json.dumps(updated_policy),
                public_meta=json.dumps(updated_public_meta),
                updated_at=now,
            )
        )
        if int(updated.rowcount or 0) != 1:
            raise StandardUpgradeError("state_changed", "Signing key changed or was used before conversion committed")

        active_grant_rows = active_grant_rows_for_secret(conn, str(row["name"]))
        release_scopes = agent_release_scopes_after_rows(conn, active_grant_rows, cache=cache)
        expired_grants = _expire_grant_rows(
            conn,
            active_grant_rows,
            cache=cache,
            reason="grant-expired-protection-upgraded",
        )
        expired_requests = _expire_pending_requests_for_secret(
            conn,
            str(row["name"]),
            reason="request-expired-protection-upgraded",
        )
        # Invalidate any unconsumed signing_policy downgrade challenges for this key.
        conn.execute(
            vault_operation_challenges.update()
            .where(
                vault_operation_challenges.c.operation == vault_policy.OPERATION,
                vault_operation_challenges.c.secret_name == str(row["name"]),
                vault_operation_challenges.c.consumed_at.is_(None),
            )
            .values(consumed_at=now)
        )

        # Pre-commit verification: confirm 0 Standard copies, exact verbatim staged bytes stored,
        # live Protected reader accepts the row, 0 active grants, and 0 pending requests.
        matching_rows = [
            dict(r)
            for r in conn.execute(
                select(vault_secrets).where(
                    or_(
                        vault_secrets.c.id == row["id"],
                        func.lower(vault_secrets.c.name) == str(row["name"]).lower(),
                    )
                )
            ).mappings()
        ]
        if len(matching_rows) != 1 or matching_rows[0]["protection"] != "protected":
            raise StandardUpgradeError("verification_failed", "Pre-commit verification failed: Standard copy still present", status=500)
        reloaded = matching_rows[0]
        reloaded_ct_bytes = _decode_canonical_b64(reloaded["ciphertext"], min_len=16)
        if (
            reloaded["ciphertext"] != str(staged["ciphertext"])
            or reloaded["nonce"] != str(staged["nonce"])
            or reloaded["wrap_meta"] != str(staged["wrap_meta"])
            or reloaded_ct_bytes == old_ct_bytes
        ):
            raise StandardUpgradeError("verification_failed", "Pre-commit verification failed: stored envelope mismatch", status=500)
        if mode == "hd-seed":
            try:
                vault_protected_hd.stored_accounts(str(reloaded["name"]), _row_sealed(reloaded), _public_meta(reloaded.get("public_meta")))
            except ValueError as exc:
                raise StandardUpgradeError("verification_failed", f"Pre-commit Protected HD check failed: {exc}", status=500) from exc
        if active_grant_rows_for_secret(conn, str(row["name"])):
            raise StandardUpgradeError("verification_failed", "Pre-commit verification failed: active grant still present", status=500)
        remaining_pending = [
            dict(r)
            for r in conn.execute(
                select(vault_requests).where(
                    vault_requests.c.status == "pending",
                    vault_requests.c.request_type.in_(("access", "sign")),
                )
            ).mappings()
            if r.get("secret_name") == row["name"] or _request_covers_any_member(dict(r), {str(row["name"])})
        ]
        if remaining_pending:
            raise StandardUpgradeError("verification_failed", "Pre-commit verification failed: pending request still present", status=500)

        _promote_legacy_vault_setup_on_commit(
            conn,
            root_state=root_state,
            factor_id=staged.get("factor_id"),
            attested_challenge_id=verify_id,
            attested_by_operation=vault_standard_upgrade.KEY_COMMIT_OPERATION,
            now=now,
        )

        audit(
            conn,
            "protection-upgraded",
            secret_name=str(row["name"]),
            delivery={
                "from": "standard",
                "to": "protected",
                "mode": mode,
                "verify_challenge_id": verify_id,
                "proof_slots": slots,
                "verified_standard_row_removed": True,
                "grants_expired": expired_grants,
                "requests_expired": expired_requests,
                "factor_id": staged.get("factor_id"),
                "commit_id": staged["commit_id"],
            },
            request_id=verify_id,
        )
        return {
            "ok": True,
            "secret": _meta_payload(reloaded),
            "verified_standard_row_removed": True,
            "grants_expired": expired_grants,
            "requests_expired": expired_requests,
            "release_scopes": release_scopes,
        }


def _registration_options(
    conn: Connection, *, operation: str, webauthn_user_handle: bytes, rp_id: str, origin: str,
    expires_at: str, requires_existing_factor: bool, instance_label: str | None,
) -> dict[str, Any]:
    challenge, challenge_digest = _new_challenge()
    challenge_id = _id("vop")
    now = _now()
    conn.execute(
        vault_operation_challenges.insert().values(
            id=challenge_id,
            operation=operation,
            secret_name=None,
            secret_id=None,
            secret_updated_at=None,
            challenge_hash=challenge_digest,
            rp_id=rp_id,
            origin=origin,
            expires_at=expires_at,
            created_at=now,
        )
    )
    response = {
        "ok": True,
        "challenge_id": challenge_id,
        "expires_at": expires_at,
        "rp_id": rp_id,
        "origin": origin,
        "requires_existing_factor": requires_existing_factor,
        "webauthn": {
            "rp": {"name": "Avibe Vault", "id": rp_id},
            "user": _webauthn_user(webauthn_user_handle, instance_label),
            "challenge": challenge,
            "pubKeyCredParams": [
                {"type": "public-key", "alg": vault_webauthn.ALG_ES256},
                {"type": "public-key", "alg": vault_webauthn.ALG_RS256},
            ],
            "authenticatorSelection": {"residentKey": "required", "userVerification": "required"},
            "extensions": {"prf": {}},
        },
    }
    return response


def create_webauthn_registration_options(
    conn: Connection,
    *,
    rp_id: str,
    origin: str,
    instance_label: str | None = None,
    ttl_seconds: int | None = None,
    user_context: Any = None,
) -> dict[str, Any]:
    require_instance_owner_access(user_context=user_context)
    webauthn_user_handle = _load_or_create_webauthn_user_handle(conn)
    existing_factors = _usable_webauthn_factor_rows(conn, rp_id=rp_id)
    # Only first setup needs a longer registration window, not existing-factor proofs.
    registration_ttl_seconds = (
        ttl_seconds
        if ttl_seconds is not None
        else (FIRST_SETUP_REGISTRATION_TTL_SECONDS if not existing_factors else DEFAULT_AUTHZ_CHALLENGE_TTL_SECONDS)
    )
    authorization_ttl_seconds = ttl_seconds if ttl_seconds is not None else DEFAULT_AUTHZ_CHALLENGE_TTL_SECONDS
    response = _registration_options(
        conn, operation="register_webauthn_factor", webauthn_user_handle=webauthn_user_handle,
        rp_id=rp_id, origin=origin, expires_at=_challenge_expiry(registration_ttl_seconds),
        requires_existing_factor=bool(existing_factors), instance_label=instance_label,
    )
    if existing_factors:
        response["authorization"] = _create_webauthn_assertion_challenge(
            conn,
            operation=AUTH_FACTOR_REGISTRATION_AUTHZ_OPERATION,
            rp_id=rp_id,
            origin=origin,
            factors=existing_factors,
            ttl_seconds=authorization_ttl_seconds,
        )
    return response


def _save_rotation_meta(conn: Connection, key: str, value: Any) -> None:
    stmt = sqlite_insert(state_meta).values(key=key, value_json=json.dumps(value), updated_at=_now())
    conn.execute(stmt.on_conflict_do_update(index_elements=[state_meta.c.key], set_={
        "value_json": stmt.excluded.value_json, "updated_at": stmt.excluded.updated_at,
    }))


def _rotation_context(conn: Connection, state: dict, count: int, load_binding_key) -> dict:
    verify = state["state"] == "staged"
    purpose = rotation.VERIFY if verify else rotation.AUTHORIZE
    now = datetime.now(timezone.utc)
    expires = (now + timedelta(minutes=5)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    challenge_id = _id("vop" if state["legacy_wire"] else "vfy")
    context = {
        "v": 1, "purpose": purpose, "rotationId": state["rotation_id"], "challengeId": challenge_id,
        "nonce": secrets.token_urlsafe(32), "expiresAt": expires, "protectedCount": count,
        "rpId": state["rp_id"], "origin": state["origin"], "vaultHost": state["vault_host"],
        "oldRootSha256": state["old_root_sha256"],
    }
    if not state["legacy_wire"]:
        context["mode"] = state["mode"]
        if verify and state["mode"] == "replace":
            context["rewrappedDigest"] = state["rewrapped_digest"]
    if verify:
        factor = state["new_factor"]
        context.update(serverNonce=state["server_nonce"], newRootSha256=state["new_root_sha256"],
                       factor={"factorId": factor["id"], "credentialId": factor["credential_id"]})
    else:
        context["factors"] = [state["authorizer"]]
    digest = rotation.challenge_hash(context)
    if state["had_root_meta"]:
        context["daemonSignature"] = rotation.sign_context(context, load_binding_key(conn))
    conn.execute(vault_operation_challenges.insert().values(
        id=challenge_id, operation=purpose, challenge_hash=digest, rp_id=state["rp_id"], origin=state["origin"],
        created_at=now.isoformat(), expires_at=expires,
    ))
    state["expires_at"] = expires
    state["verify_challenge_id" if verify else "challenge_id"] = challenge_id
    _save_rotation_meta(conn, rotation.META_KEY, state)
    return context


def _rotation_challenge(conn: Connection, state: dict, operation: str, challenge_id: str) -> dict:
    challenge = _challenge_row(conn, challenge_id, operation=operation)
    _reject_unusable_challenge(challenge)
    if any(challenge[k] != state[k] for k in ("origin", "rp_id", "expires_at")):
        raise VaultPasskeyChangeError("authz_invalid", 403)
    return challenge


def _rotation_headers(conn: Connection) -> list[dict]:
    c = vault_secrets.c
    headers = []
    for row in conn.execute(select(c.id, c.name, c.kind, c.public_meta, c.fields, c.updated_at, c.wrap_meta).where(
        c.protection == "protected",
    )).mappings():
        extras = _extra_field_rows(dict(row), strict=True)
        for field, raw in [(None, row["wrap_meta"]), *((f["name"], f["wrap_meta"]) for f in extras)]:
            meta = _parse_json_no_duplicate_keys(raw)
            if not all(isinstance(meta.get(k), str) for k in ("dek_nonce", "wrapped_dek")):
                raise VaultPasskeyChangeError("invalid_record")
            headers.append({"record_key": f"{row['id']}:{field or ''}", "name": row["name"], "field": field,
                            "dek_nonce": meta["dek_nonce"], "wrapped_dek": meta["wrapped_dek"],
                            "record_meta": meta.get("record_meta")})
    return sorted(headers, key=lambda h: h["record_key"])


def _rotation_rewraps(conn: Connection, state: dict, payload: dict) -> list[dict]:
    if state["mode"] != "replace" or state["legacy_wire"]:
        if "rewrapped_records" in payload:
            raise VaultPasskeyChangeError("invalid_request", 400)
        return []
    headers = _rotation_headers(conn)
    if rotation.records_digest(headers) != state["headers_digest"]:
        raise VaultPasskeyChangeError("state_changed")
    try:
        return rotation.checked_rewraps(headers, payload.get("rewrapped_records"))
    except (ValueError, TypeError) as exc:
        raise VaultPasskeyChangeError("invalid_rewrapped_records") from exc


def _authorize_rotation(conn: Connection, state: dict, payload: dict, base: dict) -> dict:
    # Challenge consumption is the only Tap 1 write outside the slot. Keep the
    # existing enrollment byte-identical until the final cutover.
    descriptor = state["authorizer"]
    factor = conn.execute(select(vault_auth_factors).where(
        vault_auth_factors.c.id == descriptor["factorId"], vault_auth_factors.c.disabled_at.is_(None),
    )).mappings().one()
    state["authorizing_count"] = _verify_rotation_assertion(
        conn, state, payload, rotation.AUTHORIZE, factor, _webauthn_assertion_user_handle_aliases(conn, payload, factor),
    )
    current = _read_persisted_webauthn_user_handle(conn)
    state["authorizing_handle"] = factor["user_handle"] or (vault_webauthn.b64encode(current) if current else None)
    active = _usable_webauthn_factor_rows(conn, rp_id=state["rp_id"])
    handles = [f["user_handle"] for f in active if f["user_handle"]]
    active_tags = {_webauthn_name_tag(vault_webauthn.decode_user_handle(h)) for h in handles}
    if current is not None:  # A legacy factor may still use the instance handle.
        active_tags.add(_webauthn_name_tag(current))
    for _ in range(8):
        handle = rotation.fresh_handle(base.get("vault_user_handle"), current, handles)
        if _webauthn_name_tag(handle) not in active_tags:
            break
    else:
        raise ValueError("no distinct passkey name tag")
    options = _registration_options(
        conn, operation=rotation.REGISTER, webauthn_user_handle=handle, rp_id=state["rp_id"], origin=state["origin"],
        expires_at=state["expires_at"], requires_existing_factor=False, instance_label=state.get("instance_label"),
    )
    result = {}
    if not state["legacy_wire"]:
        # Excluding the outgoing credential would prevent a fresh key in its store.
        # Stage still checks the registered id against every previous credential.
        if descriptor["factorId"] != state["target_factor_id"]:
            options["webauthn"]["excludeCredentials"] = [{"type": "public-key", "id": descriptor["credentialId"]}]
        if state["mode"] == "replace":
            result["records"] = _rotation_headers(conn)
            state["headers_digest"] = rotation.records_digest(result["records"])
            # Revoke skips stage, so the sandbox needs a current sample to test its rewrap now.
            c = vault_secrets.c
            row = conn.execute(select(c.id, c.name, c.ciphertext, c.nonce, c.wrap_meta).where(
                c.protection == "protected",
            ).order_by(c.name).limit(1)).mappings().one_or_none()
            result["sample_record"] = None if row is None else {
                "record_key": row["id"] + ":",
                "name": row["name"],
                "ciphertext": row["ciphertext"],
                "nonce": row["nonce"],
                "wrap_meta": row["wrap_meta"],
            }
    state.update(state="authorized", server_nonce=secrets.token_urlsafe(32),
                 new_user_handle=options["webauthn"]["user"]["id"], registration_challenge_id=options["challenge_id"])
    _save_rotation_meta(conn, rotation.META_KEY, state)
    return {**result, "server_nonce": state["server_nonce"], "vault_user_handle": state["new_user_handle"],
            "authz_registration_options": options}


def _stage_rotation(conn: Connection, state: dict, payload: dict, count: int, old: dict, load_binding_key) -> dict:
    raw = payload["new_wrap_meta"]
    try:
        base = rotation.replacement_base(raw, _parse_json_no_duplicate_keys(raw), state, old)
    except (ValueError, TypeError, RecursionError) as exc:
        raise VaultPasskeyChangeError("root_mismatch") from exc
    registration = payload["registration"]
    if (set(registration) != {"challenge_id", "credential"} or not isinstance(registration["credential"], dict)
            or registration["challenge_id"] != state["registration_challenge_id"]):
        raise VaultPasskeyChangeError("authz_invalid", 403)
    challenge = _rotation_challenge(conn, state, rotation.REGISTER, registration["challenge_id"])
    credential = registration["credential"]
    if credential.get("type") != "public-key":
        raise VaultPasskeyChangeError("authz_invalid", 403)
    verified = vault_webauthn.verify_registration(
        credential, expected_challenge_hash=challenge["challenge_hash"], expected_origin=state["origin"], rp_id=state["rp_id"],
    )
    if (verified.credential_id not in {c["credential_id"] for c in base["copies"]}
            or verified.credential_id in state["old_credentials"]):
        raise VaultPasskeyChangeError("root_mismatch")
    vault_webauthn.validate_stored_public_key(verified.public_key, verified.alg)
    transports = credential["response"].get("transports", [])
    if not isinstance(transports, list) or not all(isinstance(t, str) for t in transports):
        raise VaultPasskeyChangeError("invalid_request", 400)
    provider = vault_webauthn.passkey_provider(verified, transports)
    if len(base["copies"]) == 2:
        try:
            vault_webauthn.assert_independent_passkey_provider(
                state["surviving_provider_id"], provider,
                existing_aaguid=state.get("surviving_aaguid"),
                new_aaguid=verified.aaguid,
                new_backup_eligible=verified.backup_eligible,
                confirm_legacy_not_apple=payload.get("confirm_legacy_not_apple", False),
                confirm_unverified_store=payload.get("confirm_unverified_store", False),
            )
        except ValueError as exc:
            raise VaultPasskeyChangeError(str(exc)) from exc
    elif "confirm_legacy_not_apple" in payload or "confirm_unverified_store" in payload:
        raise VaultPasskeyChangeError("invalid_request", 400)
    rewraps = _rotation_rewraps(conn, state, payload)
    if not state["legacy_wire"] and state["mode"] == "replace":
        state.update(rewrapped_records=rewraps, rewrapped_digest=rotation.records_digest(rewraps))
    factor = {
        "id": _id("vaf"), "kind": "webauthn", "rp_id": state["rp_id"], "credential_id": verified.credential_id,
        "public_key": verified.public_key, "alg": verified.alg, "sign_count": verified.sign_count,
        "aaguid": verified.aaguid, "provider_id": provider, "user_handle": state["new_user_handle"],
        "status": "active", "verified_surfaces_json": "[]", "probe_salt": vault_webauthn.b64encode(secrets.token_bytes(32)),
        "transports": json.dumps(transports) if transports else None,
    }
    _consume_challenge(conn, registration["challenge_id"], factor_id=factor["id"])
    c = vault_secrets.c
    sample = None
    if count:
        sample = dict(conn.execute(select(c.id, c.name, c.ciphertext, c.nonce, c.wrap_meta).where(
            c.protection == "protected",
        ).order_by(c.name).limit(1)).mappings().one())
        key = sample.pop("id") + ":"
        # Add proves the unchanged VMK against the original one-copy record.
        # Only renewal needs a sample carrying a staged DEK header.
        if rewraps:
            header = next(r for r in rewraps if r["record_key"] == key)
            sample["wrap_meta"] = rotation.splice(sample["wrap_meta"], base, header)
    state.update(state="staged", new_factor=factor, registration_sha256=vault_setup.registration_digest(registration),
                 new_wrap_meta=raw, new_root_sha256=vault_policy.identity_hash(base), tag1=payload["tag1"])
    context = _rotation_context(conn, state, count, load_binding_key)
    return {"verify_context": context, "staged_new_wrap_meta": raw, "sample_record": sample}


def _rotate_protected_rows(conn: Connection, state: dict, rewraps: list[dict]) -> int:
    new_base = json.loads(state["new_wrap_meta"])
    by_key = {r["record_key"]: r for r in rewraps}

    def splice(raw: str, key: str) -> str:
        meta = _parse_json_no_duplicate_keys(raw)
        if "survivor_index" in state:
            current = rotation.surviving_base(meta, state["survivor_index"])
            expected = state["surviving_root_sha256"]
        else:
            current = vault_setup.base_wrap_meta(meta)
            expected = state["old_root_sha256"]
        if vault_policy.identity_hash(current) != expected:
            raise VaultPasskeyChangeError("root_mismatch")
        return rotation.splice(raw, new_base, by_key[key] if rewraps else None)

    c = vault_secrets.c
    updated = 0
    rows = conn.execute(select(c.id, c.name, c.kind, c.public_meta, c.wrap_meta, c.fields, c.updated_at).where(
        c.protection == "protected",
    )).mappings().all()
    for row in rows:
        extras = _extra_field_rows(dict(row), strict=True)
        values = {"wrap_meta": splice(row["wrap_meta"], row["id"] + ":"), "updated_at": _next_updated_at(row["updated_at"])}
        if extras:
            for field in extras:
                field["wrap_meta"] = splice(field["wrap_meta"], row["id"] + ":" + field["name"])
            values["fields"] = json.dumps(extras, ensure_ascii=False)
        conn.execute(vault_secrets.update().where(c.id == row["id"]).values(**values))
        updated += 1 + len(extras)
    return updated


def _expire_rotated_requests(conn: Connection) -> int:
    c = vault_requests.c
    reason = "request-expired-passkey-rotated"
    protected = set(conn.scalars(select(vault_secrets.c.name).where(vault_secrets.c.protection == "protected")))
    # A selector request can have no direct name and still cover a rotated member.
    rows = [dict(row) for row in conn.execute(select(c.id, c.secret_name, c.request_type, c.delivery).where(
        c.status == "pending", c.request_type.in_(("access", "sign")),
    )).mappings() if row.secret_name in protected or _request_covers_any_member(dict(row), protected)]
    # Released databases have no decision_reason column. Retain delivery and callback semantics.
    for row in rows:
        delivery = _loads(row["delivery"]) or {}
        delivery["decision_reason"] = reason
        conn.execute(vault_requests.update().where(c.id == row["id"]).values(delivery=json.dumps(delivery)))
    return _expire_pending_request_rows(conn, rows, reason=reason)


def _verify_rotation_assertion(
    conn: Connection, state: dict, payload: dict, operation: str, factor, handles: tuple[bytes, ...],
) -> int:
    challenge = _rotation_challenge(conn, state, operation, payload["challenge_id"])
    if payload["assertion"].get("type") != "public-key":
        raise VaultPasskeyChangeError("authz_invalid", 403)
    proof = vault_webauthn.verify_assertion(
        payload["assertion"], credential_id=factor["credential_id"], public_key=factor["public_key"],
        alg=factor["alg"], stored_sign_count=factor["sign_count"], expected_challenge_hash=challenge["challenge_hash"],
        expected_origin=state["origin"], rp_id=state["rp_id"],
        expected_user_handles=handles,
    )
    _consume_challenge(conn, payload["challenge_id"], factor_id=factor["id"])
    return proof.sign_count


def _save_revoke_rollback(conn: Connection, state: dict, old: dict, payload: dict) -> None:
    # Only the retained copy and its freshly re-sealed metadata may accompany
    # the old DEKs. Neither the discarded slot nor a record payload is copied.
    new = json.loads(state["new_wrap_meta"])
    try:
        retained = rotation.rollback_base(state, old, new, payload)
    except (TypeError, ValueError) as exc:
        raise VaultPasskeyChangeError("invalid_request", 400) from exc
    backup = {
        "clear_token_sha256": payload["rollback_clear_commitment"],
        "surviving_factor_id": state["authorizer"]["factorId"], "old_root_sha256": state["old_root_sha256"],
        "new_root_sha256": vault_policy.identity_hash(new),
        "old_surviving_copy": retained["copies"][0], "rp_id": state["rp_id"],
        "old_dek_headers": {h["record_key"]: {k: h[k] for k in ("dek_nonce", "wrapped_dek")}
                            for h in _rotation_headers(conn)},
        "created_at": _now(),
    }
    if "root_meta" in retained:
        if retained["root_meta"]["nonce"] in {h["dek_nonce"] for h in backup["old_dek_headers"].values()}:
            raise VaultPasskeyChangeError("invalid_request", 400)
        backup["old_root_meta"] = retained["root_meta"]
    if "vault_user_handle" in old:
        backup["vault_user_handle"] = old["vault_user_handle"]
    if len(json.dumps(backup).encode()) > rotation.MAX_ROLLBACK_BYTES:
        raise VaultPasskeyChangeError("rollback_too_large")
    _save_rotation_meta(conn, rotation.REVOKE_ROLLBACK, backup)


def _commit_rotation(conn: Connection, state: dict, payload: dict, count: int, old: dict, *, revoke: bool) -> dict:
    if revoke:
        if state["mode"] != "replace" or len(old["copies"]) != 2:
            raise VaultPasskeyChangeError("state_changed")
        raw = payload["new_wrap_meta"]
        try:
            rotation.replacement_base(raw, _parse_json_no_duplicate_keys(raw), state, old, revoke=True)
        except (ValueError, TypeError, RecursionError) as exc:
            raise VaultPasskeyChangeError("root_mismatch") from exc
        state["new_wrap_meta"] = raw
    else:
        factor = state["new_factor"]
        factor["sign_count"] = _verify_rotation_assertion(
            conn, state, payload, rotation.VERIFY, factor, (vault_webauthn.decode_user_handle(state["new_user_handle"]),),
        )
        # Only the two sandbox instances derive the VMK-bound HKDF/HMAC proofs.
        if not hmac.compare_digest(state["tag1"], payload["tag2"]):
            raise VaultPasskeyChangeError("proof_mismatch")
    pending = payload if revoke else state
    rewraps = _rotation_rewraps(conn, state, pending)
    if not state["legacy_wire"] and state["mode"] == "replace":
        if not hmac.compare_digest(rotation.records_digest(rewraps), pending["rewrapped_digest"]):
            raise VaultPasskeyChangeError("proof_mismatch")
    if revoke:
        _save_revoke_rollback(conn, state, old, payload)
    updated = _rotate_protected_rows(conn, state, rewraps)
    now = _now()
    target = state["target_factor_id"]
    survivor = state["authorizer"]["factorId"]
    prior = _paired_setup(conn) or _read_vault_setup(conn) or {}
    registrations = dict(prior.get("registrations", {}))
    if prior.get("registration_sha256"):
        registrations[prior["factor_id"]] = prior["registration_sha256"]
    if target:
        # Replacement/revocation retires authorization-only credentials too.
        # Delete rather than set status: older writers do not know that column.
        c = vault_auth_factors.c
        retire = vault_auth_factors.delete().where(c.kind == "webauthn")
        if survivor != target:
            retire = retire.where(c.id != survivor)
        removed = conn.execute(retire)
        if not removed.rowcount:
            raise VaultPasskeyChangeError("state_changed")
        _prune_passkey_drift(conn, survivor if survivor != target else None)
        registrations = {survivor: registrations[survivor]} if survivor != target and survivor in registrations else {}
    if survivor != target:
        c = vault_auth_factors.c
        conn.execute(vault_auth_factors.update().where(c.id == survivor).values(
            sign_count=func.max(c.sign_count, state["authorizing_count"]), last_used_at=now, updated_at=now,
        ))
    if not revoke:
        conn.execute(vault_auth_factors.insert().values(**factor, created_at=now, updated_at=now,
                                                         last_used_at=now, last_verified_at=now))
        registrations[factor["id"]] = state["registration_sha256"]
    primary = survivor if revoke else factor["id"]
    setup = {"v": 1, "source": "setup", "wrap_meta": state["new_wrap_meta"], "factor_id": primary,
             "registration_sha256": registrations.get(primary), "registrations": registrations, "created_at": now}
    if not revoke and survivor != target:
        # A damaged outgoing credential label must not hide the target or turn a
        # registration-only factor into custody. Persist the verified slot order.
        by_credential = {state["authorizer"]["credentialId"]: survivor, factor["credential_id"]: factor["id"]}
        setup["custody_factor_ids"] = [by_credential[c["credential_id"]] for c in json.loads(state["new_wrap_meta"])["copies"]]
    if not setup["registration_sha256"]:
        # A legacy survivor has no registration digest. Preserve its actual Tap 1 evidence.
        setup.update(source="legacy-attested", attested_challenge_id=state["challenge_id"], attested_from="legacy-record")
    _save_rotation_meta(conn, vault_setup.META_KEY, setup)
    if len(old["copies"]) == 1 and target:
        _save_rotation_meta(conn, WEBAUTHN_USER_HANDLE_META_KEY, state["new_user_handle"])
    elif revoke and state["authorizing_handle"]:
        _save_rotation_meta(conn, WEBAUTHN_USER_HANDLE_META_KEY, state["authorizing_handle"])
    conn.execute(state_meta.delete().where(state_meta.c.key == rotation.META_KEY))
    conn.execute(vault_operation_challenges.delete().where(vault_operation_challenges.c.consumed_at.is_(None)))
    expired = _expire_rotated_requests(conn) if target else 0
    event = "revoked" if revoke else "replaced" if target else "added"
    audit(conn, "vault-passkey-rotated" if state["legacy_wire"] else f"vault-passkey-{event}", delivery={
        "protected_row_count": count, "updated_field_count": updated, "had_root_meta": state["had_root_meta"],
        "from_legacy": state["from_legacy"], "expired_request_count": expired,
    })
    return {"changed": True, "wrap_meta": state["new_wrap_meta"]}


@_secure_vault_write
def change_vault_passkey(
    conn: Connection, action: str, payload: dict, *, rp_id: str, origin: str, vault_host: str,
    load_binding_key, user_context: Any = None, instance_label: str | None = None,
) -> dict:
    """Single-slot transitions. No setup or envelope writes until the verified cutover."""
    owner = require_instance_owner_access(user_context=user_context)
    _reserve_vault_setup(conn)
    purge_expired_passkey_change(conn)
    if not rotation.valid_payload(action, payload):
        raise VaultPasskeyChangeError("invalid_request", 400)
    with conn.begin_nested():
        state = _read_rotation(conn)
        if action == "cancel":
            if _conversion_in_flight(conn, _standard_upgrade_now_iso()):
                raise VaultPasskeyChangeError("conversion_in_flight")
            matched = state is not None and payload.get("rotation_id", state["rotation_id"]) == state["rotation_id"]
            if matched or not state:
                _clear_rotation(conn)
            status = get_vault_passkey_status(conn, user_context=owner, owner_session_ok=True)
            return {"ok": True, "cancelled": matched, "passkey": status}
        if action == "begin":
            _expire_superseded_rollback(conn, rp_id)
        if _rollback_pending(conn):
            raise VaultPasskeyChangeError("revoke_rollback_pending")
        count = _protected_item_count(conn)
        target_id = payload.get("target_factor_id") if action == "begin" else (state or {}).get("target_factor_id")
        root = _rotation_root(conn, rp_id, count, target_id)
        base = json.loads(root.canonical_base_json)
        old_credentials = sorted(conn.scalars(select(vault_auth_factors.c.credential_id).where(
            vault_auth_factors.c.kind == "webauthn",
        )))
        if action == "begin":
            mode = payload.get("mode", "replace")
            if not payload and not count:
                raise VaultPasskeyChangeError("no_protected_items")
            factors = {f["factorId"]: f for f in root.factors}
            target = payload.get("target_factor_id")
            if mode == "add":
                if len(factors) != 1:
                    raise VaultPasskeyChangeError("max_keys")
            else:
                if len(factors) == 1 and target is None:
                    target = root.factors[0]["factorId"]
                if target not in factors:
                    raise VaultPasskeyChangeError("target_factor_required")
            authorizer = next((f for fid, f in factors.items() if fid != target), root.factors[0])
            authorizing_id = authorizer["factorId"]
            provider, aaguid = conn.execute(select(vault_auth_factors.c.provider_id, vault_auth_factors.c.aaguid).where(
                vault_auth_factors.c.id == authorizing_id,
            )).one()
            _clear_rotation(conn)
            paired = _paired_setup(conn)
            state = {
                "state": "pending", "rotation_id": secrets.token_urlsafe(32), "rp_id": rp_id, "origin": origin,
                "instance_label": instance_label,
                "vault_host": vault_host, "old_root_sha256": root.root_sha256, "authorizer": authorizer,
                # A predecessor compares factors with its sole root factor. Never let it
                # commit an explicit staged change without also switching DEK headers.
                "factors": [] if payload else root.factors,
                "all_factors": root.factors, "mode": mode, "legacy_wire": not payload, "target_factor_id": target,
                "surviving_provider_id": provider if authorizing_id != target else None,
                "surviving_aaguid": aaguid if authorizing_id != target else None,
                "had_root_meta": "root_meta" in base, "old_credentials": old_credentials,
                "from_legacy": (paired or _read_vault_setup(conn) or {}).get("source") != "setup",
            }
            if len(base["copies"]) == 2:
                index = (paired["custody_factor_ids"].index(authorizing_id) if paired else
                         next(i for i, copy in enumerate(base["copies"]) if copy["credential_id"] == authorizer["credentialId"]))
                state.update(survivor_index=index, surviving_root_sha256=vault_policy.identity_hash(rotation.surviving_base(base, index)))
            context = _rotation_context(conn, state, count, load_binding_key)
            result = {"ok": True, "rotation_id": state["rotation_id"], "context": context, "wrap_meta": root.canonical_base_json}
            if payload:
                result["mode"] = mode
                if mode == "add":
                    result.update(existing_provider_id=provider, existing_aaguid=aaguid)
                else:
                    result.update(target_factor_id=target, authorizing_factor_id=authorizing_id,
                                  surviving_provider_id=state["surviving_provider_id"],
                                  surviving_aaguid=state["surviving_aaguid"])
            return result
        expected = {"authorize": "pending", "stage": "authorized", "commit": "staged", "revoke": "authorized"}
        if (not state or state["state"] != expected[action] or state["rotation_id"] != payload["rotation_id"]
                or state["rp_id"] != rp_id or state["origin"] != origin or state["vault_host"] != vault_host
                or state["old_root_sha256"] != root.root_sha256 or state.get("all_factors") != root.factors
                or state["old_credentials"] != old_credentials or state["expires_at"] <= _standard_upgrade_now_iso()
                or (state["legacy_wire"] and not count)
                or (action == "authorize" and state["challenge_id"] != payload["challenge_id"])
                or (action == "commit" and state["verify_challenge_id"] != payload["challenge_id"])):
            raise VaultPasskeyChangeError("state_changed")
        try:
            if action == "authorize":
                result = _authorize_rotation(conn, state, payload, base)
            elif action == "stage":
                result = _stage_rotation(conn, state, payload, count, base, load_binding_key)
            else:
                result = _commit_rotation(conn, state, payload, count, base, revoke=action == "revoke")
                if state["mode"] == "replace":
                    mark_wal_cleanup_owed(conn, None)
                status = get_vault_passkey_status(conn, user_context=owner, owner_session_ok=True)
                return {"ok": True, **result, "passkey": status}
        except (InvalidProtectedAuthzError, vault_webauthn.WebAuthnVerificationError) as exc:
            raise VaultPasskeyChangeError("authz_invalid", 403) from exc
        except (TypeError, ValueError, RecursionError, FieldsCorruptError) as exc:
            raise VaultPasskeyChangeError("invalid_request", 400) from exc
        return {"ok": True, "rotation_id": state["rotation_id"], **result}


@_secure_vault_write
def register_webauthn_factor(
    conn: Connection,
    payload: dict[str, Any],
    *,
    rp_id: str | None = None,
    origin: str | None = None,
    establishment: bool = False,
    user_context: Any = None,
) -> dict[str, Any]:
    require_instance_owner_access(user_context=user_context)
    _reserve_vault_setup(conn)
    if not isinstance(payload, dict):
        raise InvalidProtectedAuthzError("WebAuthn factor registration payload must be an object")
    challenge_id = str(payload.get("challenge_id") or "").strip()
    if not challenge_id:
        raise InvalidProtectedAuthzError("WebAuthn factor registration challenge_id is required")
    challenge = _challenge_row(conn, challenge_id, operation="register_webauthn_factor")
    _reject_unusable_challenge(challenge)
    challenge_rp_id = str(challenge.get("rp_id") or "")
    challenge_origin = str(challenge.get("origin") or "")
    if (rp_id is not None and challenge_rp_id != rp_id) or (origin is not None and challenge_origin != origin):
        raise InvalidProtectedAuthzError("WebAuthn factor registration origin mismatch")
    rp_id = rp_id or challenge_rp_id
    origin = origin or challenge_origin
    existing_factors = _usable_webauthn_factor_rows(conn, rp_id=rp_id)
    if establishment:
        if _has_any_webauthn_factor(conn):
            raise InvalidProtectedAuthzError("first WebAuthn factor can only be registered once during vault establishment")
    elif not existing_factors:
        raise ProtectedAuthzSetupRequiredError(
            "first WebAuthn factor must be registered through shared Vault setup; existing Vault data is unchanged"
        )
    else:
        setup = _read_vault_setup(conn)
        if setup and len(vault_setup.base_wrap_meta(setup["wrap_meta"])["copies"]) == 2:
            raise InvalidProtectedAuthzError("Use a targeted change for a two-key Vault")
        _verify_webauthn_operation_authz(
            conn,
            payload.get("authz") if isinstance(payload.get("authz"), dict) else None,
            operation=AUTH_FACTOR_REGISTRATION_AUTHZ_OPERATION,
            required_rp_id=rp_id,
            required_origin=origin,
        )
    credential = payload.get("credential")
    if not isinstance(credential, dict):
        raise InvalidProtectedAuthzError("WebAuthn factor registration credential is required")
    try:
        registration = vault_webauthn.verify_registration(
            credential,
            expected_challenge_hash=str(challenge["challenge_hash"]),
            expected_origin=origin,
            rp_id=rp_id,
        )
    except vault_webauthn.WebAuthnVerificationError as exc:
        raise InvalidProtectedAuthzError(str(exc)) from exc
    response = credential.get("response") if isinstance(credential.get("response"), dict) else {}
    transports = _string_list(response.get("transports"), field="transports") if "transports" in response else []
    label = _optional_string(payload.get("label"), field="label") if "label" in payload else None
    current = _read_persisted_webauthn_user_handle(conn)
    if current is None:
        raise InvalidProtectedAuthzError("WebAuthn registration user handle is missing")
    registration_handle = vault_webauthn.b64encode(current)
    factor_id = _id("vaf")
    now = _now()
    try:
        conn.execute(
            vault_auth_factors.insert().values(
                id=factor_id,
                kind="webauthn",
                label=label,
                rp_id=rp_id,
                credential_id=registration.credential_id,
                public_key=registration.public_key,
                alg=registration.alg,
                sign_count=registration.sign_count,
                user_handle=registration_handle,
                last_verified_at=now,
                aaguid=registration.aaguid,
                provider_id=vault_webauthn.passkey_provider(registration, transports),
                probe_salt=vault_webauthn.b64encode(secrets.token_bytes(32)),
                status="active", verified_surfaces_json="[]",
                transports=json.dumps(transports) if transports else None,
                created_at=now,
                updated_at=now,
            )
        )
    except IntegrityError as exc:
        raise InvalidProtectedAuthzError("WebAuthn credential is already registered") from exc
    _consume_challenge(conn, challenge_id, factor_id=factor_id)
    audit(conn, "auth-factor-registered", delivery={"factor_id": factor_id, "kind": "webauthn", "rp_id": rp_id})
    row = conn.execute(select(vault_auth_factors).where(vault_auth_factors.c.id == factor_id)).mappings().one()
    return {"ok": True, "factor": _factor_payload(dict(row))}


def fulfill_pending_provision_requests_for_secret(
    conn: Connection,
    name: str,
    *,
    required_request_id: str | None = None,
) -> int:
    # A single decision instant after acquiring the SQLite writer applies to the
    # bound request and every sibling, including an existing-secret reconciliation.
    conn.execute(vault_requests.update().where(False).values(status="pending"))
    decision = datetime.now(timezone.utc)
    _expire_pending_requests(conn, provision_name=name, as_of=decision)
    if required_request_id is not None:
        status = conn.execute(select(vault_requests.c.status).where(vault_requests.c.id == required_request_id)).scalar_one()
        if status != "pending":
            raise InvalidRequestError("provision request has expired" if status == "expired" else "provision request is not pending")
    request_scope = vault_requests.c.request_type == "provision"
    if required_request_id is not None:
        request_scope = or_(request_scope, vault_requests.c.id == required_request_id)
    result = conn.execute(
        vault_requests.update()
        .where(
            vault_requests.c.request_type.in_(_PROVISION_TYPES),
            vault_requests.c.secret_name == name,
            vault_requests.c.status == "pending",
            request_scope,
        )
        .values(status="fulfilled", decided_at=decision.isoformat(), callback_status="pending")
    )
    return int(result.rowcount or 0)


@_secure_vault_write
def create_secret(
    conn: Connection,
    *,
    name: str,
    sealed: Sealed,
    tags: list[str] | None = None,
    protection: str = "standard",
    kind: str = "static",
    signer_kind: str | None = None,
    description: str | None = None,
    source: str = "manual",
    policy: dict[str, Any] | None = None,
    public_meta: dict[str, Any] | None = None,
    accounts: Any = _UNSET,
    expected_account0: Any = _UNSET,
    account0_always_ask: Any = _UNSET,
    fields: list[dict[str, Any]] | None = None,
    default_field: str | None = None,
    field_types: dict[str, str] | None = None,
    establishing_vmk: bool = False,
    authz_factor_registration: dict[str, Any] | None = None,
    authz_factor_origin: str | None = None,
    provision_request_id: str | None = None,
    user_context: Any = None,
) -> dict[str, Any]:
    """Create an opaque record; first setup and the record are one atomic result.

    Reserve before the savepoint so SQLite legacy transaction mode cannot commit
    a released outermost savepoint independently of the caller's transaction.
    A caller catching later record-validation/audit errors cannot retain a
    registration or root from a failed first create.
    """
    temporary = provision_request_id is not None and is_temporary_provision(conn, provision_request_id)
    protected = protection == "protected" and not temporary
    atomic = protected or provision_request_id is not None
    if atomic:
        require_secret_create_access(user_context=user_context)
        if protected:
            _reserve_vault_setup(conn)
        else:
            conn.execute(vault_secrets.update().where(vault_secrets.c.name == name).values(use_count=vault_secrets.c.use_count))
    with conn.begin_nested() if atomic else nullcontext():
        return _create_secret(conn, name=name, sealed=sealed, tags=tags, protection=protection, kind=kind,
            signer_kind=signer_kind, description=description, source=source, policy=policy, public_meta=public_meta,
            accounts=accounts, expected_account0=expected_account0,
            account0_always_ask=account0_always_ask,
            fields=fields, default_field=default_field, field_types=field_types, establishing_vmk=establishing_vmk,
            authz_factor_registration=authz_factor_registration, authz_factor_origin=authz_factor_origin,
            provision_request_id=provision_request_id, user_context=user_context)


def _create_secret(
    conn: Connection,
    *,
    name: str,
    sealed: Sealed,
    tags: list[str] | None = None,
    protection: str = "standard",
    kind: str = "static",
    signer_kind: str | None = None,
    description: str | None = None,
    source: str = "manual",
    policy: dict[str, Any] | None = None,
    public_meta: dict[str, Any] | None = None,
    accounts: Any = _UNSET,
    expected_account0: Any = _UNSET,
    account0_always_ask: Any = _UNSET,
    fields: list[dict[str, Any]] | None = None,
    default_field: str | None = None,
    field_types: dict[str, str] | None = None,
    establishing_vmk: bool = False,
    authz_factor_registration: dict[str, Any] | None = None,
    authz_factor_origin: str | None = None,
    provision_request_id: str | None = None,
    user_context: Any = None,
) -> dict[str, Any]:
    """Create a secret from a caller-supplied encrypted envelope; return masked metadata.

    For ``standard`` secrets, the envelope is produced by the avault client. For
    ``protected`` secrets, the browser has already encrypted the value and built the
    opaque ``wrap_meta``. This layer never sees plaintext or keys, and stores no
    value-derived metadata.

    ``policy`` is a non-secret JSON dict (e.g. ``allowed_hosts`` + ``auth`` scheme for
    the brokered ``fetch`` mode); it never contains the value.
    HD creators may opt account 0 into confirmation on the initial INSERT. This
    does not grant any authority to edit an existing wallet's signing policy.
    """
    if provision_request_id and is_temporary_provision(conn, provision_request_id):
        protection, kind, signer_kind = "standard", "static", None
        tags, public_meta, establishing_vmk = None, None, False
        accounts = expected_account0 = account0_always_ask = _UNSET
    if account0_always_ask is not _UNSET:
        if signer_kind != vault_hd.SIGNER_KIND or kind != "keypair" or protection != "standard":
            raise InvalidRequestError("account0_always_ask is only valid for standard HD seed imports")
        if type(account0_always_ask) is not bool:
            raise InvalidRequestError("account0_always_ask must be a boolean")
    if not vault_crypto.is_valid_secret_name(name):
        raise InvalidSecretNameError(name)
    if protection not in {"standard", "protected"}:
        raise VaultServiceError(f"invalid protection tier: {protection!r}")
    if kind not in {"static", "keypair"}:
        raise VaultServiceError(f"invalid vault secret kind: {kind!r}")
    if kind != "keypair" and signer_kind is not None:
        raise VaultServiceError("signer_kind is only valid for keypair secrets")
    if policy is not None and (not isinstance(policy, dict) or vault_policy.REVISION_KEY in policy):
        raise InvalidRequestError("policy revision is storage-owned")
    context = require_secret_create_access(user_context=user_context)
    if source == vault_sources.REFERENCE:
        raise SourceError("wrong_kind")
    protected_hd = signer_kind == vault_hd.SIGNER_KIND and protection == "protected"
    if protected_hd:
        if public_meta is not None or fields is not None or default_field is not None or field_types is not None:
            raise InvalidHdWalletError("protected HD rejects caller public_meta, fields and default_field")
        if kind != "keypair" or policy and "always_ask" in policy:
            raise InvalidHdWalletError("protected HD requires a keypair with per-signature browser approval")
        try:
            public_meta = vault_protected_hd.initial_meta(name, sealed, accounts, expected_account0)
        except ValueError as exc:
            raise InvalidHdWalletError(str(exc)) from exc
    elif accounts is not _UNSET or expected_account0 is not _UNSET:
        raise InvalidHdWalletError("public accounts and storage expectations are protected-HD-only")
    elif vault_protected_hd.declares_record(sealed):
        raise InvalidHdWalletError("a protected HD envelope requires the protected HD creation contract")
    elif kind == "static" and not _envelope_allows_record_kind(sealed, "static"):
        raise InvalidRequestError("static values require a static or legacy-static envelope")
    establishing_protected_vault = establishing_vmk and protection == "protected"
    if establishing_protected_vault:
        require_instance_owner_access(user_context=user_context)
        try:
            authz_context = vault_webauthn.rp_context_from_origin(authz_factor_origin or "")
        except vault_webauthn.WebAuthnVerificationError as exc:
            raise InvalidProtectedAuthzError(str(exc)) from exc
        _establish_vault_setup(conn, sealed.wrap_meta, authz_factor_registration,
                               rp_id=authz_context.rp_id, origin=authz_context.origin)

    provision_row, _existing_secret = _preflight_secret_create_name(conn, name=name, provision_request_id=provision_request_id)
    vault_sources.relinquish(conn, name, commit=True)
    temporary_minutes = (
        _requested_temporary_minutes(provision_row)
        if provision_row is not None and provision_row["request_type"] == _TEMPORARY_PROVISION_TYPE else None
    )
    secret_id = _id("vlt")
    saved_at = datetime.now(timezone.utc)
    now = saved_at.isoformat()
    expires_at = (saved_at + timedelta(minutes=temporary_minutes)).isoformat(timespec="microseconds") if temporary_minutes is not None else None
    normalized_tags = _normalize_tags(tags)
    public_meta = dict(public_meta or {})
    if "generated" in public_meta:
        raise InvalidRequestError("generated provenance is storage-owned")
    if description:
        public_meta["description"] = description
    signing_metadata = public_meta.get("signing_public_key")
    if signer_kind == vault_hd.SIGNER_KIND and not protected_hd:
        if kind != "keypair" or protection != "standard" or signing_metadata is not None:
            raise InvalidSigningKeyError("HD seed wallets require a standard-tier keypair and account public keys")
        if policy and "always_ask" in policy:
            raise InvalidRequestError("HD ask-before-signing is configured per account")
        try:
            vault_hd.validate_envelope(sealed)
            accounts = vault_hd.stored_accounts(public_meta)
            profile = public_meta.get("bitcoin_profile")
            expected = vault_hd.import_accounts([
                {"account": item["account"], **{field: item.get(field) for field in vault_hd.public_fields(profile)}}
                for item in accounts
            ], profile=profile)
            if accounts != expected:
                raise ValueError("new HD wallets start with only account 0 enabled and default account settings")
            # Apply only the explicit initial policy to canonical, fresh metadata,
            # before the INSERT/audit/provision callbacks can observe this wallet.
            if account0_always_ask is not _UNSET:
                expected[0]["always_ask"] = account0_always_ask
            public_meta["hd_accounts"] = expected
        except ValueError as exc:
            raise InvalidSigningKeyError(str(exc)) from exc
    elif "hd_accounts" in public_meta and not protected_hd:
        raise InvalidSigningKeyError("HD account metadata requires signer_kind hd-seed")
    if (
        protection == "protected"
        and (vault_solana.is_ed25519_key(signing_metadata) or vault_solana.declares_protected_solana_record(sealed))
    ):
        if kind != "keypair":
            raise InvalidSigningKeyError("protected Solana records require kind 'keypair'")
        try:
            vault_solana.validate_protected_record_envelope(name, sealed, signing_metadata)
        except vault_solana.SolanaSigningError as exc:
            raise InvalidSigningKeyError(str(exc)) from exc
    if kind == "keypair" and (fields or default_field is not None or "default_field" in public_meta or field_types or "field_types" in public_meta):
        raise FieldsNotSupportedError("keypair secrets do not support fields or default_field")
    normalized_default_field = _default_field_name(value=default_field or public_meta.get("default_field"))
    if default_field is not None:
        _validate_field_name(default_field, field="default_field")
    raw_fields = [] if fields is None else fields
    if not isinstance(raw_fields, list):
        raise VaultServiceError("fields must be an array")
    max_fields = max_fields_for_protection(protection)
    if len(raw_fields) + 1 > max_fields:
        raise TooManyFieldsError(f"a vault secret can have at most {max_fields} fields")
    stored_fields: list[dict[str, Any]] = []
    field_names_seen: set[str] = {normalized_default_field}
    for raw_field in raw_fields:
        if not isinstance(raw_field, dict):
            raise VaultServiceError("fields entries must be objects")
        field_name = _validate_field_name(raw_field.get("name"), field="field name")
        if field_name in field_names_seen:
            raise FieldExistsError(f"field {field_name!r} already exists on {name}")
        if raw_field.get("record", f"{name}.{field_name}") != f"{name}.{field_name}":
            raise RecordMismatchError(f"record does not match field {field_name!r} on {name}")
        envelope = raw_field.get("sealed") or raw_field.get("envelope")
        if not isinstance(envelope, Sealed):
            raise VaultServiceError("fields entries require sealed envelopes")
        if not _envelope_allows_record_kind(envelope, "static"):
            raise InvalidRequestError("static fields require a static or legacy-static envelope")
        field_names_seen.add(field_name)
        stored_fields.append({
            "name": field_name,
            "ciphertext": envelope.ciphertext,
            "nonce": envelope.nonce,
            "wrap_meta": envelope.wrap_meta,
            "created_at": now,
            "updated_at": now,
        })
    # The setup reservation spans validation and INSERT. A stale browser may
    # have sealed the default record or any extra field before a reset.
    if protection == "protected":
        _require_protected_current_root(conn, sealed.wrap_meta, stored_fields)
    if normalized_default_field == "value":
        public_meta.pop("default_field", None)
    else:
        public_meta["default_field"] = normalized_default_field
    raw_field_types = field_types if field_types is not None else public_meta.get("field_types")
    normalized_field_types = _normalize_field_types(raw_field_types, allowed_fields=field_names_seen)
    if normalized_field_types:
        public_meta["field_types"] = normalized_field_types
    else:
        public_meta.pop("field_types", None)
    stored_tags = json.dumps(normalized_tags) if normalized_tags else None
    stored_meta = json.dumps(public_meta) if public_meta else None
    stored_policy = json.dumps(policy) if policy else None
    field_envelopes = json.dumps(stored_fields) if stored_fields else None
    temporary = expires_at is not None
    if temporary:
        # The legacy reader accepts only an array in fields, never this object.
        # Keep all bytes in the already denylisted table, rather than opening a
        # new read-only SQL path under an older executable's exact denylist.
        field_envelopes = json.dumps({_TEMPORARY_FIELDS_MARKER: {
            "ciphertext": sealed.ciphertext, "nonce": sealed.nonce,
            "wrap_meta": sealed.wrap_meta, "fields": field_envelopes,
            "parent_metadata": [stored_tags, stored_meta, stored_policy],
        }})
    try:
        conn.execute(
            vault_secrets.insert().values(
                id=secret_id,
                name=name,
                tags=stored_tags,
                kind=kind,
                protection=protection,
                signer_kind=signer_kind,
                source=source,
                ciphertext=None if temporary else sealed.ciphertext,
                nonce=None if temporary else sealed.nonce,
                wrap_meta=None if temporary else sealed.wrap_meta,
                fields=field_envelopes,
                public_meta=stored_meta,
                policy=stored_policy,
                use_count=0,
                created_at=now,
                updated_at=now,
            )
        )
    except IntegrityError as exc:
        # Two concurrent creates (e.g. Web dialog + inline card) can both pass the
        # existence check above; the loser hits the exact UNIQUE(name) or the
        # folded-name unique index here. Re-read the winning name so callers keep
        # the same exact-duplicate vs case-conflict semantics instead of seeing a 500.
        existing_name = _find_secret_name_case_insensitive(conn, name)
        if existing_name is not None and existing_name != name:
            raise SecretNameCaseConflictError(name, existing_name) from exc
        raise SecretExistsError(name) from exc
    if protected_hd:
        # Explicitly verify the persisted record inside the owning rollback boundary;
        # _meta_payload intentionally degrades corrupt rows and cannot serve as this gate.
        inserted = _require_row(conn, name)
        try:
            if (inserted["id"] != secret_id or inserted["kind"] != "keypair"
                    or inserted["protection"] != "protected" or inserted["signer_kind"] != vault_hd.SIGNER_KIND
                    or _row_sealed(inserted) != sealed
                    or _hd_stored_accounts(inserted) != public_meta["hd_accounts"]):
                raise ValueError("protected HD create readback disagrees with its completed operation")
            vault_protected_hd.initial_meta(name, _row_sealed(inserted), accounts, expected_account0)
        except ValueError as exc:
            raise InvalidHdWalletError(str(exc)) from exc
        reconciliation = _protected_hd_reconciliation(inserted)
    if temporary:
        conn.execute(vault_temporary_lifetimes.insert().values(
            secret_id=secret_id, request_id=provision_row["id"], expires_at=expires_at,
            parent_updated_at=now,
        ))
    _register_created_secret_resource_policy(conn, secret_id, context)
    audit(conn, "created", secret_name=name)
    # A request-specific create still uses only that request's spec. If it timed
    # out during creation, reject the submitted envelope and roll back the create.
    fulfill_pending_provision_requests_for_secret(
        conn, name, required_request_id=provision_row["id"] if provision_row is not None else None,
    )
    if protected_hd:
        # Ephemeral create result only; never add this all-account snapshot to
        # general metadata/list projections or reconstruct it after commit.
        return {**_meta_payload(inserted), "reconciliation": reconciliation}
    return _meta_payload(_require_row(conn, name))


@_secure_vault_write
def link_secret_to_skills(conn: Connection, secret_name: str, skills: list[str], *, source: str = "agent") -> None:
    if not skills:
        return
    row = _require_row(conn, secret_name)
    current = _row_tags(row)
    updated = list(dict.fromkeys([*current, *(skill_tag(skill) for skill in skills if skill and skill.strip())]))
    if updated == current:
        return
    conn.execute(
        vault_secrets.update()
        .where(vault_secrets.c.name == secret_name)
        .values(tags=json.dumps(updated) if updated else None)
    )
    audit(conn, "tags-updated", secret_name=secret_name, delivery={"source": source, "tags": updated})


@_secure_vault_write
def update_secret_tags(
    conn: Connection,
    secret_name: str,
    tags: list[str],
    *,
    user_context: Any = None,
) -> dict[str, Any]:
    context = resolve_resource_access_context(user_context)
    row = _require_editable(_require_secret_resource_management(conn, _require_row(conn, secret_name), context), metadata_only=True)
    normalized = _normalize_tags(tags)
    conn.execute(
        vault_secrets.update()
        .where(vault_secrets.c.name == secret_name)
        .values(tags=json.dumps(normalized) if normalized else None)
    )
    audit(conn, "tags-updated", secret_name=secret_name, delivery={"tags": normalized})
    return _meta_payload(dict(row) | {"tags": json.dumps(normalized) if normalized else None})


@_secure_vault_write
def update_secret_metadata(
    conn: Connection,
    secret_name: str,
    *,
    description: Any = _UNSET,
    tags: Any = _UNSET,
    policy: Any = _UNSET,
    always_ask: Any = _UNSET,
    default_field: Any = _UNSET,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
    release_scopes: list[dict[str, str]] | None = None,
    user_context: Any = None,
) -> dict[str, Any]:
    """Update value-free metadata only.

    Tags and display metadata deliberately do not expire active grants: grants are
    scoped to a frozen secret set, not to selectors. Fetch policy is an
    authorization boundary, so policy changes expire relevant requests/grants.
    """

    context = resolve_resource_access_context(user_context)
    row = _require_editable(_require_secret_resource_management(conn, _require_row(conn, secret_name), context),
                            metadata_only=default_field is _UNSET)
    values: dict[str, Any] = {}
    fields: list[str] = []
    public_meta: dict[str, Any] | None = None
    policy_changed = False

    if description is not _UNSET:
        public_meta = _public_meta(row.get("public_meta"))
        normalized_description = _optional_string(description, field="description")
        if normalized_description:
            public_meta["description"] = normalized_description
        else:
            public_meta.pop("description", None)
        fields.append("description")

    if tags is not _UNSET:
        normalized_tags = _normalize_tags(_string_list(tags, field="tags"))
        values["tags"] = json.dumps(normalized_tags) if normalized_tags else None
        fields.append("tags")

    if default_field is not _UNSET:
        if row.get("kind") == "keypair":
            raise FieldsNotSupportedError("keypair secrets do not support default_field")
        normalized_default = _validate_field_name(default_field, field="default_field")
        extras = _extra_field_rows(row, strict=True)
        existing_default = _default_field_name(row)
        if normalized_default != existing_default:
            if normalized_default in {str(item["name"]) for item in extras}:
                raise FieldExistsError(f"field {normalized_default!r} already exists on {secret_name}")
            if public_meta is None:
                public_meta = _public_meta(row.get("public_meta"))
            _move_generated_field(public_meta, existing_default, normalized_default)
            _move_field_type(public_meta, existing_default, normalized_default)
            if normalized_default == "value":
                public_meta.pop("default_field", None)
            else:
                public_meta["default_field"] = normalized_default
            fields.append("default_field")

    if policy is not _UNSET:
        if policy is None:
            policy = {}
        if not isinstance(policy, dict):
            raise VaultServiceError("policy must be an object")
        existing_policy = _secret_policy(row)
        internal_policy_keys = set(existing_policy) - PROVISION_SPEC_ALLOWED_POLICY_KEYS
        incoming_internal_keys = set(policy) - PROVISION_SPEC_ALLOWED_POLICY_KEYS
        unsupported_internal_keys = incoming_internal_keys - internal_policy_keys
        if unsupported_internal_keys:
            raise VaultServiceError(f"unsupported policy fields: {', '.join(sorted(unsupported_internal_keys))}")
        changed_internal_keys = [key for key in sorted(incoming_internal_keys) if policy.get(key) != existing_policy.get(key)]
        if changed_internal_keys:
            raise VaultServiceError(f"policy.{changed_internal_keys[0]} is read-only")
        # Preserve internal policy keys such as always_ask; metadata editing owns
        # only the user-visible fetch policy fields.
        preserved_policy = {
            key: value
            for key, value in existing_policy.items()
            if key not in PROVISION_SPEC_ALLOWED_POLICY_KEYS
        }
        existing_visible_policy = _stored_fetch_policy_visible_snapshot(existing_policy)
        normalized_policy = _normalize_fetch_policy(policy, field="policy", allowed_extra_keys=internal_policy_keys)
        next_policy = {**preserved_policy, **normalized_policy}
        values["policy"] = json.dumps(next_policy) if next_policy else None
        fields.append("policy")
        if normalized_policy != existing_visible_policy:
            policy_changed = True

    if always_ask is not _UNSET and vault_sources.is_source(row):
        if type(always_ask) is not bool:
            raise InvalidRequestError("always_ask must be a boolean")
        if always_ask != _secret_always_ask(row):
            next_policy = (_loads(values["policy"]) or {}) if "policy" in values else _secret_policy(row)
            values["policy"] = json.dumps({**next_policy, "always_ask": always_ask})
            fields.append("always_ask")
            policy_changed = True
    elif always_ask is not _UNSET:
        if row.get("kind") != "keypair" or row.get("signer_kind") not in (None, "local"):
            raise InvalidRequestError("row-level always_ask editing requires an ordinary keypair")
        current_always_ask = _secret_always_ask(row)
        transitioned = _signing_policy_transition(conn, row, always_ask)
        if always_ask != current_always_ask:
            next_policy = (_loads(values["policy"]) or {}) if "policy" in values else _secret_policy(row)
            next_policy["always_ask"] = transitioned["always_ask"]
            next_policy[vault_policy.REVISION_KEY] = transitioned[vault_policy.REVISION_KEY]
            values["policy"] = json.dumps(next_policy)
            fields.append("always_ask")

    if public_meta is not None:
        values["public_meta"] = json.dumps(public_meta) if public_meta else None

    if not values:
        return _meta_payload(row)

    # Display metadata does not change the envelopes or their approval versions.
    # Compare the written columns as well, since those edits share that version.
    compared_columns = list(values)
    result = conn.execute(
        vault_secrets.update()
        .where(
            vault_secrets.c.id == row["id"],
            vault_secrets.c.updated_at == row["updated_at"],
            *(vault_secrets.c[key] == row.get(key) for key in compared_columns),
        )
        .values(**values)
    )
    if result.rowcount != 1:
        raise SecretConflictError(f"secret {secret_name!r} changed while metadata was being updated")
    if policy_changed:
        policy_grant_rows = active_grant_rows_for_secret(conn, secret_name)
        _expire_pending_requests_for_secret(conn, secret_name, reason="request-expired-policy-changed")
        _expire_grant_rows(conn, policy_grant_rows, cache=cache, reason="grant-expired-policy-changed")
        if release_scopes is not None:
            release_scopes.extend(agent_release_scopes_after_rows(conn, policy_grant_rows, cache=cache))
    audit(conn, "metadata-updated", secret_name=secret_name, delivery={"fields": fields})
    return _meta_payload(_require_row(conn, secret_name))


@_secure_vault_write
def update_secret_classification(
    conn: Connection,
    secret_name: str,
    *,
    kind: str | None = None,
    protection: str | None = None,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
    user_context: Any = None,
) -> dict[str, Any]:
    context = resolve_resource_access_context(user_context)
    row = _require_editable(_require_secret_resource_management(conn, _require_row(conn, secret_name), context))
    values: dict[str, Any] = {}
    if kind is not None:
        normalized_kind = kind.strip().lower()
        if normalized_kind not in {"static", "keypair"}:
            raise VaultServiceError(f"invalid vault secret kind: {kind!r}")
        values["kind"] = normalized_kind
    if protection is not None:
        normalized_protection = protection.strip().lower()
        if normalized_protection not in {"standard", "protected"}:
            raise VaultServiceError(f"invalid protection tier: {protection!r}")
        values["protection"] = normalized_protection
    if not values:
        return _meta_payload(row)
    if row.get("signer_kind") == vault_hd.SIGNER_KIND and (
        values.get("kind", row.get("kind")) != "keypair"
        or values.get("protection", row.get("protection")) != row.get("protection")
    ):
        raise InvalidRequestError("HD seed wallets cannot change kind or protection tier")
    if row.get("signer_kind") == vault_hd.SIGNER_KIND:
        try:
            _hd_stored_accounts(row)
        except ValueError as exc:
            raise InvalidHdWalletError(str(exc)) from exc
    if values.get("kind", row.get("kind")) != row.get("kind") or values.get("protection", row.get("protection")) != row.get("protection"):
        _expire_pending_requests_for_secret(conn, secret_name, reason="request-expired-classification-changed")
        _expire_active_grants_for_secret(conn, secret_name, cache=cache, reason="grant-expired-classification-changed")
    values["updated_at"] = _now()
    conn.execute(vault_secrets.update().where(vault_secrets.c.name == secret_name).values(**values))
    audit(conn, "updated", secret_name=secret_name, delivery={"fields": sorted(values)})
    return _meta_payload(_require_row(conn, secret_name))


def _protected_hd_reconciliation(row: dict[str, Any]) -> dict[str, Any]:
    """One immutable, value-free snapshot for create and exact-name recovery."""
    try:
        if (row.get("kind") != "keypair" or row.get("protection") != "protected"
                or row.get("signer_kind") != vault_hd.SIGNER_KIND
                or not isinstance(row.get("id"), str) or not row["id"]):
            raise ValueError("reconciliation requires a saved protected HD wallet")
        accounts = _hd_stored_accounts(row)
        table = [{key: item[key] for key in vault_protected_hd.PUBLIC_FIELDS} for item in accounts]
        return {
            "name": row["name"], "secret_id": row["id"], "kind": "keypair", "protection": "protected",
            "signer_kind": vault_hd.SIGNER_KIND, "bitcoin_profile": vault_hd.BITCOIN_PROFILE,
            "envelope_sha256": _hd_envelope_sha256(row), "accounts": table,
            "expected_account0": vault_protected_hd.account_addresses(table[0]),
        }
    except ValueError as exc:
        raise InvalidHdWalletError(str(exc)) from exc


def get_hd_reconciliation(conn: Connection, name: str, *, user_context: Any = None) -> dict[str, Any]:
    """Read all public indices under create authority AND the saved-ID use ACL."""
    if not isinstance(name, str) or not vault_crypto.is_valid_secret_name(name):
        raise InvalidSecretNameError(name)
    context = require_secret_create_access(user_context=user_context)
    return _protected_hd_reconciliation(require_secret_access(conn, name, user_context=context))


def get_secret_meta(conn: Connection, name: str, *, user_context: Any = None) -> dict[str, Any]:
    row = require_secret_access(conn, name, user_context=user_context)
    owed = read_wal_cleanup_owed(conn)
    return _meta_payload(row, cleanup_names=set(owed["secrets"]) if owed else None)


def get_secret_resource_metadata(conn: Connection, resource_id: str) -> dict[str, str] | None:
    """Vault resources visible to the hosted index and its access intents.

    A connected entry's policy governs local use only. Exclude the whole
    resource, including its ID, even while its name is reserved after removal.
    """
    row = conn.execute(
        select(vault_secrets.c.name, vault_secrets.c.updated_at)
        .where(vault_secrets.c.id == resource_id, vault_secrets.c.source != vault_sources.REFERENCE)
        .limit(1)
    ).mappings().first()
    if row is None:
        return None
    return {
        "display_name": str(row["name"]),
        "updated_at": str(row["updated_at"]),
    }


def get_signing_public_key(
    conn: Connection, name: str, *, derivation: dict[str, Any] | None = None,
    scheme: str | None = None, signing_context: Any = None, user_context: Any = None,
) -> dict[str, Any] | None:
    """Read the selected pinned public key; never fall back for an HD wallet."""
    return _row_signing_public_key(
        require_secret_access(conn, name, user_context=user_context),
        derivation=derivation, scheme=scheme, signing_context=signing_context,
    )


def _hd_envelope_sha256(row: dict[str, Any]) -> str:
    # Frozen HD rev0.6: preserve all three original strings, including raw wrap.
    envelope = json.dumps([row.get("ciphertext"), row.get("nonce"), row.get("wrap_meta")],
                          separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(envelope.encode("utf-8")).hexdigest()


def hd_signing_binding(row: dict[str, Any], derivation: dict[str, Any]) -> dict[str, str]:
    key = _row_signing_public_key(row, derivation=derivation)
    if row.get("signer_kind") != vault_hd.SIGNER_KIND:
        raise InvalidRequestError("HD binding requires an HD seed wallet")
    return {
        "secret_id": row["id"], "public_key": key["public_key"],
        "envelope_sha256": _hd_envelope_sha256(row),
    }


def capture_hd_bitcoin_types(conn: Connection, name: str, *, user_context: Any = None) -> dict[str, Any]:
    """Capture identity/public keys under management ACL, never a private derivation."""
    row = require_secret_management(conn, name, user_context=user_context)
    if row.get("kind") != "keypair" or row.get("signer_kind") != vault_hd.SIGNER_KIND or row.get("protection") != "standard":
        raise InvalidRequestError("Bitcoin public preparation requires a standard HD seed wallet")
    meta = _public_meta(row.get("public_meta"))
    try:
        vault_hd.validate_envelope(_row_sealed(row))
        base = vault_hd.base_identities(meta)
    except ValueError as exc:
        raise HdBitcoinTypesIntegrityError(str(exc)) from exc
    return {"id": row["id"], "name": row["name"], "envelope": _row_sealed(row),
            "base": base, "prepared": meta.get("bitcoin_profile") == vault_hd.BITCOIN_PROFILE}


@_secure_vault_write
def commit_hd_bitcoin_types(
    conn: Connection, snapshot: dict[str, Any], accounts: list[dict[str, Any]], *, user_context: Any = None,
) -> dict[str, Any]:
    """CAS immutable identity, then merge into CURRENT mutable metadata under the writer."""
    # Validate before taking the writer, even for storage-layer callers.
    try:
        canonical = vault_hd.import_accounts(accounts, profile=vault_hd.BITCOIN_PROFILE)
        if vault_hd.base_identities({"hd_accounts": canonical, "bitcoin_profile": vault_hd.BITCOIN_PROFILE}) != snapshot["base"]:
            raise ValueError("avault public identities disagree with the existing wallet")
    except ValueError as exc:
        raise HdBitcoinTypesIntegrityError(str(exc)) from exc
    conn.execute(vault_secrets.update().where(vault_secrets.c.id == snapshot["id"]).values(updated_at=vault_secrets.c.updated_at))
    # The savepoint owns the complete metadata+audit unit even when a storage
    # caller catches an error and goes on to commit its outer transaction.
    with conn.begin_nested():
        try:
            row = require_secret_management(conn, snapshot["name"], user_context=user_context)
        except SecretNotFoundError as exc:
            raise HdBitcoinTypesStateChangedError("HD wallet was removed during preparation") from exc
        if row["id"] != snapshot["id"] or _row_sealed(row) != snapshot["envelope"]:
            raise HdBitcoinTypesStateChangedError("HD wallet identity changed during preparation")
        current = capture_hd_bitcoin_types(conn, snapshot["name"], user_context=user_context)
        if current["base"] != snapshot["base"]:
            raise HdBitcoinTypesStateChangedError("HD wallet public identities changed during preparation")
        meta = _public_meta(row.get("public_meta"))
        for item, derived in zip(meta["hd_accounts"], canonical):
            for field in ("bitcoin_p2pkh", "bitcoin_p2wpkh"):
                if field in item and item[field] != derived[field]:
                    raise HdBitcoinTypesIntegrityError("existing Bitcoin extension keys disagree with avault")
                item[field] = derived[field]
        if current["prepared"]:
            return _meta_payload(row)
        meta["bitcoin_profile"] = vault_hd.BITCOIN_PROFILE
        conn.execute(vault_secrets.update().where(vault_secrets.c.id == row["id"]).values(public_meta=json.dumps(meta), updated_at=_now()))
        audit(conn, "bitcoin-address-types-prepared", secret_name=row["name"], delivery={"profile": vault_hd.BITCOIN_PROFILE})
        return _meta_payload(_require_row(conn, row["name"]))


@_secure_vault_write
def update_hd_account(
    conn: Connection, name: str, *, account: int | None = None,
    changes: dict[str, Any] | None = None, user_context: Any = None,
) -> dict[str, Any]:
    """Enable the next account or edit its non-secret settings under a short writer reservation."""
    changes = {} if changes is None else changes
    if not isinstance(changes, dict) or set(changes) - {"name", "always_ask"}:
        raise InvalidRequestError("account updates accept only name and always_ask")
    if account is None and changes:
        raise InvalidRequestError("enabling the next account takes no account settings")
    if account is not None and not changes:
        raise InvalidRequestError("no account settings were provided")
    if "name" in changes and changes["name"] is not None:
        value = changes["name"]
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > 80:
            raise InvalidRequestError("account name must be 1 to 80 characters, or null")
        changes = {**changes, "name": value.strip()}
    if "always_ask" in changes and type(changes["always_ask"]) is not bool:
        raise InvalidRequestError("always_ask must be a boolean")
    conn.execute(vault_secrets.update().where(vault_secrets.c.name == name).values(updated_at=vault_secrets.c.updated_at))
    row = _require_editable(_require_secret_resource_management(conn, _require_row(conn, name), user_context))
    if row.get("kind") != "keypair" or row.get("signer_kind") != vault_hd.SIGNER_KIND:
        raise InvalidRequestError("account settings require an HD seed wallet")
    meta = _public_meta(row.get("public_meta"))
    try:
        accounts = _hd_stored_accounts(row)
        # The validator returns the server-owned mutable rows from this metadata object.
        meta["hd_accounts"] = accounts
        protected = row.get("protection") == "protected"
        if protected and changes.get("always_ask", True) is not True:
            raise ValueError("protected HD accounts always require browser approval")
        if account is None:
            enabled = sum(item["enabled"] for item in accounts)
            if enabled == vault_hd.ACCOUNT_LIMIT:
                raise ValueError("all 20 HD accounts are already enabled")
            account = enabled
            accounts[account]["enabled"] = True
            event = "account-enabled"
        else:
            if type(account) is not int or not 0 <= account < vault_hd.ACCOUNT_LIMIT or not accounts[account]["enabled"]:
                raise ValueError("HD account must be an enabled index 0..19")
            if "always_ask" in changes and not protected:
                accounts[account].update(_signing_policy_transition(conn, row, changes["always_ask"], account=account))
            accounts[account].update(changes)
            event = "account-updated"
    except ValueError as exc:
        raise InvalidRequestError(str(exc)) from exc
    conn.execute(vault_secrets.update().where(vault_secrets.c.id == row["id"]).values(
        public_meta=json.dumps(meta), updated_at=_now(),
    ))
    audit(conn, event, secret_name=name, delivery={"account": account, **changes})
    return _meta_payload(_require_row(conn, name))


@_secure_vault_write
def store_pubkey_pin(
    conn: Connection,
    name: str,
    pin: dict[str, Any],
    *,
    user_context: Any = None,
) -> dict[str, Any]:
    """Store avault pubkey pin/attestation metadata without touching value fields."""
    context = resolve_resource_access_context(user_context)
    row = _require_editable(_require_secret_resource_management(conn, _require_row(conn, name), context))
    public_meta = _public_meta(row.get("public_meta"))
    public_meta["avault_pubkey_pin"] = {
        key: value
        for key, value in pin.items()
        if key in {"public_key", "fingerprint", "attested_at", "attestation"}
    }
    result = conn.execute(
        vault_secrets.update()
        .where(
            vault_secrets.c.id == row["id"],
            vault_secrets.c.updated_at == row["updated_at"],
            vault_secrets.c.public_meta == row.get("public_meta"),
        )
        .values(public_meta=json.dumps(public_meta))
    )
    if result.rowcount != 1:
        raise SecretConflictError(f"secret {name!r} changed while metadata was being updated")
    audit(
        conn,
        "pubkey_pinned",
        secret_name=name,
        delivery={"fingerprint": public_meta["avault_pubkey_pin"].get("fingerprint")},
    )
    return get_secret_meta(conn, name, user_context=context)


def _normalize_secret_filter_values(values: list[str] | None, *, field: str) -> list[str]:
    out: list[str] = []
    for raw in values or []:
        for item in str(raw).split(","):
            stripped = item.strip()
            if stripped:
                out.append(stripped)
    if field == "tags":
        return _normalize_tags(out)
    return out


def _searchable_secret_text(secret: dict[str, Any]) -> str:
    """Build a value-free search blob for Vault metadata queries."""

    fields: list[Any] = [
        secret.get("name"),
        secret.get("kind"),
        secret.get("protection"),
        secret.get("signer_kind"),
        secret.get("description"),
        (secret.get("onepassword") or {}).get("title"),
        (secret.get("onepassword") or {}).get("vault_title"),
        secret.get("tags"),
        secret.get("default_field"),
        secret.get("fields"),
        secret_record_names(secret),
        f"{secret.get('name')}.{secret.get('default_field') or 'value'}",
    ]
    policy = secret.get("policy")
    if isinstance(policy, dict):
        fields.append(policy.get("allowed_hosts"))
        auth = policy.get("auth")
        if isinstance(auth, dict):
            fields.extend([auth.get("type"), auth.get("name")])
    addresses = secret.get("signing_addresses")
    if isinstance(addresses, dict):
        fields.append(addresses)
    if secret.get("signer_kind") == vault_hd.SIGNER_KIND:
        fields.extend({key: account.get(key) for key in ("account", "name", "eth", "btc_taproot", "btc_legacy", "btc_segwit", "solana")} for account in secret.get("accounts", []))
    return json.dumps(fields, sort_keys=True, default=str, ensure_ascii=False).casefold()


def _matches_secret_query(secret: dict[str, Any], query: str | None) -> bool:
    raw = (query or "").strip().casefold()
    if not raw:
        return True
    haystack = _searchable_secret_text(secret)
    return all(term in haystack for term in raw.split())


def list_secrets(
    conn: Connection,
    *,
    tag: str | None = None,
    tags: list[str] | None = None,
    query: str | None = None,
    kind: str | None = None,
    protection: str | None = None,
    user_context: Any = None,
) -> list[dict[str, Any]]:
    """Masked, value-free list. Never decrypts."""
    from storage import resource_access_service

    context = resolve_resource_access_context(user_context)
    stmt = _select_vault_secret_states().order_by(vault_secrets.c.name)
    raw_rows = [dict(row) for row in conn.execute(stmt).mappings()]
    accessible_rows = resource_access_service.filter_accessible_resources(
        context,
        "vault_secret",
        raw_rows,
        connection=conn,
    )
    owed = read_wal_cleanup_owed(conn)
    cleanup_names = set(owed["secrets"]) if owed else None
    rows = [
        _meta_payload(row, cleanup_names=cleanup_names)
        for row in accessible_rows if not vault_sources.gone(row) and (not _is_temporary(row) or _temporary_parent_matches(row))
    ]
    normalized_tags = _normalize_secret_filter_values([tag] if tag is not None else [], field="tags")
    normalized_tags.extend(_normalize_secret_filter_values(tags, field="tags"))
    normalized_tags = list(dict.fromkeys(normalized_tags))
    if normalized_tags:
        rows = [row for row in rows if all(normalized in row.get("tags", []) for normalized in normalized_tags)]
    normalized_kind = (kind or "").strip().lower()
    if normalized_kind:
        if normalized_kind not in {"static", "keypair"}:
            raise VaultServiceError("kind must be static or keypair")
        rows = [row for row in rows if row.get("kind") == normalized_kind]
    normalized_protection = (protection or "").strip().lower()
    if normalized_protection:
        if normalized_protection not in {"standard", "protected"}:
            raise VaultServiceError("protection must be standard or protected")
        rows = [row for row in rows if row.get("protection") == normalized_protection]
    needle = (query or "").strip().casefold()
    if not needle:
        return rows
    # An exact shared title can narrow other shared hits, never local results.
    matches = [row for row in rows if _matches_secret_query(row, needle)]
    local = [row for row in matches if "onepassword" not in row]
    shared = [row for row in matches if "onepassword" in row]
    if any(row["onepassword"]["title"].casefold() == needle for row in shared):
        shared = [row for row in shared if row["name"].casefold() == needle
                  or row["onepassword"]["title"].casefold() == needle]
    return local + shared


def list_secret_tags(
    conn: Connection,
    *,
    query: str | None = None,
    tag_type: str | None = None,
    user_context: Any = None,
) -> list[dict[str, Any]]:
    """Return value-free tag inventory with secret counts."""

    normalized_type = (tag_type or "").strip().lower()
    if normalized_type and normalized_type not in {"tag", "skill"}:
        raise VaultServiceError("tag type must be tag or skill")
    counts: dict[str, int] = {}
    for secret in list_secrets(conn, user_context=user_context):
        for tag in secret.get("tags", []):
            if isinstance(tag, str) and tag:
                counts[tag] = counts.get(tag, 0) + 1
    rows: list[dict[str, Any]] = []
    raw_query = (query or "").strip().lower()
    for tag, count in counts.items():
        is_skill = tag.startswith(SKILL_TAG_PREFIX)
        kind = "skill" if is_skill else "tag"
        if normalized_type and kind != normalized_type:
            continue
        skill = tag[len(SKILL_TAG_PREFIX) :] if is_skill else None
        haystack = " ".join(part for part in [tag, skill, kind] if part).lower()
        if raw_query and not all(term in haystack for term in raw_query.split()):
            continue
        payload = {"tag": tag, "type": kind, "secret_count": count}
        if skill:
            payload["skill"] = skill
        rows.append(payload)
    return sorted(rows, key=lambda item: (item["type"] != "tag", item["tag"].lower()))


def latest_protected_vmk_wrap_meta(conn: Connection) -> str | None:
    """Durable shared root first; released record envelopes remain a fallback."""
    setup = _read_vault_setup(conn)
    return setup["wrap_meta"] if setup is not None else _legacy_protected_vmk_wrap_meta(conn)


def _legacy_protected_vmk_wrap_meta(conn: Connection) -> str | None:
    """Read only: do not make a newer arbitrary record replace a durable root."""
    return conn.execute(
        select(vault_secrets.c.wrap_meta)
        .where(vault_secrets.c.protection == "protected", vault_secrets.c.wrap_meta.is_not(None))
        .order_by(vault_secrets.c.updated_at.desc(), vault_secrets.c.created_at.desc())
        .limit(1)
    ).scalar_one_or_none()


@_secure_vault_write
def rotate_secret(
    conn: Connection,
    name: str,
    sealed: Sealed,
    *,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
    user_context: Any = None,
) -> dict[str, Any]:
    context = resolve_resource_access_context(user_context)
    row = _require_editable(_require_secret_resource_management(conn, _require_row(conn, name), context))
    if row.get("signer_kind") == vault_hd.SIGNER_KIND:
        raise InvalidRequestError("an HD seed wallet cannot be rotated as a value; create a new wallet instead")
    if not _envelope_allows_record_kind(sealed, "keypair" if row.get("kind") == "keypair" else "static"):
        raise InvalidRequestError("the replacement envelope kind does not match the existing secret")
    _extra_field_rows(row, strict=True)
    if row["protection"] == "protected":
        _reserve_vault_setup(conn)
        _require_protected_current_root(conn, sealed.wrap_meta, [])
    public_meta = _public_meta(row.get("public_meta"))
    public_meta.pop("preview", None)
    _clear_generated_field(public_meta, _default_field_name(row))
    result = conn.execute(
        vault_secrets.update()
        .where(
            vault_secrets.c.id == row["id"],
            vault_secrets.c.updated_at == row["updated_at"],
            vault_secrets.c.public_meta == row.get("public_meta"),
        )
        .values(
            ciphertext=sealed.ciphertext,
            nonce=sealed.nonce,
            wrap_meta=sealed.wrap_meta,
            public_meta=json.dumps(public_meta) if public_meta else None,
            updated_at=_next_updated_at(str(row.get("updated_at") or "")),
        )
    )
    if result.rowcount != 1:
        raise SecretConflictError(f"secret {name!r} changed while its value was being updated")
    if row["protection"] == "protected":
        _prune_revoke_headers(conn, row["id"], [""])
    _expire_pending_requests_for_secret(conn, name, reason="request-expired-envelope-changed")
    _expire_active_grants_for_secret(conn, name, cache=cache, reason="grant-expired-envelope-changed")
    audit(conn, "updated", secret_name=name)
    return _meta_payload(_require_row(conn, name))


def _expire_envelope_change(
    conn: Connection,
    secret_name: str,
    *,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
    release_scopes: list[dict[str, str]] | None = None,
) -> None:
    _expire_pending_requests_for_secret(conn, secret_name, reason="request-expired-envelope-changed")
    grant_rows = active_grant_rows_for_secret(conn, secret_name)
    _expire_grant_rows(conn, grant_rows, cache=cache, reason="grant-expired-envelope-changed")
    if release_scopes is not None:
        release_scopes.extend(agent_release_scopes_after_rows(conn, grant_rows, cache=cache))


def _stored_fields_json(fields: list[dict[str, Any]]) -> str | None:
    return json.dumps(fields) if fields else None


def _require_field_record(row: dict[str, Any], field_name: str, record: str) -> None:
    expected = record_name_for_field(str(row["name"]), field_name, default_field=_default_field_name(row))
    if record != expected:
        raise RecordMismatchError(f"record does not match field {field_name!r} on {row['name']}")


@_secure_vault_write
def update_secret_field(
    conn: Connection,
    secret_name: str,
    field_name: str,
    sealed: Sealed,
    *,
    record: str,
    field_type: str | None = None,
    expected_updated_at: str | None = None,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
    release_scopes: list[dict[str, str]] | None = None,
    user_context: Any = None,
) -> dict[str, Any]:
    context = resolve_resource_access_context(user_context)
    row = _require_editable(_require_secret_resource_management(conn, _require_row(conn, secret_name), context))
    field_name = _validate_field_name(field_name)
    snapshot_updated_at = row.get("updated_at")
    if expected_updated_at is not None and snapshot_updated_at != expected_updated_at:
        raise SecretConflictError(f"secret {secret_name!r} changed while the field was being updated")
    if row.get("kind") == "keypair":
        raise FieldsNotSupportedError(f"{secret_name} does not support fields")
    if not _envelope_allows_record_kind(sealed, "static"):
        raise InvalidRequestError("static fields require a static or legacy-static envelope")
    _require_field_record(row, field_name, record)
    default_field = _default_field_name(row)
    extras = _extra_field_rows(row, strict=True)
    if row["protection"] == "protected":
        _reserve_vault_setup(conn)
        _require_protected_current_root(conn, sealed.wrap_meta, [])
    extra_by_name = {str(item["name"]): item for item in extras}
    now = _next_updated_at(snapshot_updated_at)
    if field_name == default_field:
        values = {"ciphertext": sealed.ciphertext, "nonce": sealed.nonce, "wrap_meta": sealed.wrap_meta}
        op = "replace"
    else:
        existing = extra_by_name.get(field_name)
        if existing is None:
            max_fields = max_fields_for_protection(row.get("protection"))
            if len(extras) + 1 >= max_fields:
                raise TooManyFieldsError(f"a vault secret can have at most {max_fields} fields")
            extras.append({
                "name": field_name,
                "ciphertext": sealed.ciphertext,
                "nonce": sealed.nonce,
                "wrap_meta": sealed.wrap_meta,
                "created_at": now,
                "updated_at": now,
            })
            op = "add"
        else:
            existing.update({"ciphertext": sealed.ciphertext, "nonce": sealed.nonce, "wrap_meta": sealed.wrap_meta, "updated_at": now})
            op = "replace"
        values = {"fields": _stored_fields_json(extras)}
    values["updated_at"] = now
    public_meta = _public_meta(row.get("public_meta"))
    _clear_generated_field(public_meta, field_name)
    if field_type is not None:
        _set_field_type(public_meta, field_name, validate_field_type(field_type))
    values["public_meta"] = json.dumps(public_meta) if public_meta else None
    stmt = vault_secrets.update().where(
        vault_secrets.c.id == row["id"],
        vault_secrets.c.updated_at == snapshot_updated_at,
        vault_secrets.c.public_meta == row.get("public_meta"),
    )
    result = conn.execute(stmt.values(**values))
    if result.rowcount != 1:
        # A rename can race this transaction after its initial read without
        # changing updated_at. Never store an envelope under the wrong record.
        current = _require_row(conn, secret_name)
        if current.get("id") == row.get("id"):
            _require_field_record(current, field_name, record)
        raise SecretConflictError(f"secret {secret_name!r} changed while the field was being updated")
    if op == "replace" and row["protection"] == "protected":
        _prune_revoke_headers(conn, row["id"], ["" if field_name == default_field else field_name])
    _expire_envelope_change(conn, secret_name, cache=cache, release_scopes=release_scopes)
    audit(conn, "updated", secret_name=secret_name, delivery={"field": field_name, "op": op})
    return _meta_payload(_require_row(conn, secret_name))


def validate_secret_field_changes(
    meta: dict[str, Any],
    *,
    default_field: str | None,
    values: list[dict[str, Any]],
    remove: list[str],
) -> str:
    """Check the complete final layout before custody or storage work starts."""
    vault_sources.require_local(meta)
    if meta.get("kind") == "keypair":
        raise FieldsNotSupportedError(f"{meta['name']} does not support fields")
    if meta.get("fields_state") == "corrupt":
        raise FieldsCorruptError(f"{meta['name']} has corrupt fields")
    old_default = str(meta.get("default_field") or "value")
    final_default = old_default if default_field is None else _validate_field_name(default_field, field="default_field")
    existing = set(meta["fields"])
    if final_default != old_default and final_default in existing:
        raise FieldExistsError(f"field {final_default!r} already exists on {meta['name']}")
    if not isinstance(values, list) or not isinstance(remove, list):
        raise InvalidRequestError("values and remove must be arrays")
    max_fields = max_fields_for_protection(meta.get("protection"))
    if len(values) > max_fields or len(remove) > max_fields:
        raise TooManyFieldsError(f"a vault secret can have at most {max_fields} fields")
    changed: set[str] = set()
    for item in values:
        if not isinstance(item, dict):
            raise InvalidRequestError("each value change must be an object")
        field = _validate_field_name(item.get("field"))
        if field in changed:
            raise InvalidRequestError("a field may appear only once in values")
        changed.add(field)
        record = record_name_for_field(str(meta["name"]), field, default_field=final_default)
        if item.get("record") != record:
            raise RecordMismatchError(f"record does not match field {field!r} on {meta['name']}")
    removed: set[str] = set()
    for field in remove:
        field = _validate_field_name(field)
        if field in removed or field in changed:
            raise InvalidRequestError("field changes and removals must be unique and disjoint")
        if field in {old_default, final_default}:
            raise InvalidRequestError("the default field cannot be removed")
        if field not in existing:
            raise FieldNotFoundError(f"field {field!r} not found on {meta['name']}")
        removed.add(field)
    final_fields = ((existing - {old_default}) | {final_default} | changed) - removed
    if len(final_fields) > max_fields:
        raise TooManyFieldsError(f"a vault secret can have at most {max_fields} fields")
    return final_default


@_secure_vault_write
def update_secret_fields(
    conn: Connection,
    secret_name: str,
    *,
    expected_updated_at: str,
    default_field: str | None = None,
    values: list[dict[str, Any]] | None = None,
    remove: list[str] | None = None,
    field_types: dict[str, str] | None = None,
    expected_default_field: str | None = None,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
    release_scopes: list[dict[str, str]] | None = None,
    user_context: Any = None,
) -> dict[str, Any]:
    """Commit an entire dialog's opaque field edits with one compare-and-swap.

    Values use final field labels. A rename alone remains display metadata and
    preserves envelope versions and grants, matching update_secret_metadata.
    """
    if not isinstance(expected_updated_at, str) or not expected_updated_at:
        raise InvalidRequestError("expected_updated_at is required")
    context = resolve_resource_access_context(user_context)
    try:
        row = _require_editable(_require_secret_resource_management(conn, _require_row(conn, secret_name), context))
    except SecretNotFoundError as exc:
        raise SecretConflictError(f"secret {secret_name!r} was removed while fields were being updated") from exc
    if row["updated_at"] != expected_updated_at:
        raise SecretConflictError(f"secret {secret_name!r} changed while fields were being updated")
    old_default = _default_field_name(row)
    if expected_default_field is not None and old_default != expected_default_field:
        raise RecordMismatchError(f"default field changed on {secret_name}")
    values = [] if values is None else values
    remove = [] if remove is None else remove
    final_default = validate_secret_field_changes(_meta_payload(row), default_field=default_field, values=values, remove=remove)
    extras = _extra_field_rows(row, strict=True)
    extra_by_name = {item["name"]: item for item in extras}
    now = _next_updated_at(row["updated_at"])
    updates: dict[str, Any] = {}
    events: list[dict[str, str]] = []
    public_meta = _public_meta(row.get("public_meta"))
    old_field_types = _field_types_from_meta(public_meta)
    if final_default != old_default:
        _move_generated_field(public_meta, old_default, final_default)
        _move_field_type(public_meta, old_default, final_default)
    for item in values:
        if set(item) != {"field", "record", "sealed"} or not isinstance(item["sealed"], Sealed):
            raise InvalidRequestError("value changes require field, record and a sealed envelope")
        field = item["field"]
        envelope = item["sealed"]
        if not _envelope_allows_record_kind(envelope, "static"):
            raise InvalidRequestError("static fields require a static or legacy-static envelope")
        opaque = {"ciphertext": envelope.ciphertext, "nonce": envelope.nonce, "wrap_meta": envelope.wrap_meta}
        if field == final_default:
            updates.update(opaque)
            op = "replace"
        elif field in extra_by_name:
            extra_by_name[field].update(opaque, updated_at=now)
            op = "replace"
        else:
            extras.append({"name": field, **opaque, "created_at": now, "updated_at": now})
            op = "add"
        events.append({"field": field, "op": op})
        _clear_generated_field(public_meta, field)
    extras = [item for item in extras if item["name"] not in remove]
    events.extend({"field": field, "op": "remove"} for field in remove)
    for field in remove:
        _clear_generated_field(public_meta, field)
        _clear_field_type(public_meta, field)
    if field_types is not None:
        final_field_names = {final_default, *(str(item["name"]) for item in extras)}
        if not isinstance(field_types, dict):
            raise InvalidRequestError("field_types must be an object mapping field names to 'secret' or 'totp'")
        for raw_field, raw_type in field_types.items():
            fname = _validate_field_name(raw_field, field="field_types key")
            if fname not in final_field_names:
                raise FieldNotFoundError(f"field_types references unknown field {fname!r}")
            _set_field_type(public_meta, fname, validate_field_type(raw_type, field=f"field_types[{fname!r}]"))
    field_types_changed = _field_types_from_meta(public_meta) != old_field_types
    if events:
        updates.update(fields=_stored_fields_json(extras), updated_at=now)
    elif field_types_changed:
        updates["updated_at"] = now
    if final_default != old_default:
        if final_default == "value":
            public_meta.pop("default_field", None)
        else:
            public_meta["default_field"] = final_default
    if public_meta != _public_meta(row.get("public_meta")):
        updates["public_meta"] = json.dumps(public_meta) if public_meta else None
    if not updates:
        return _meta_payload(row)

    # Start the SQLite outer writer before SAVEPOINT: legacy transaction mode
    # otherwise commits an outermost released savepoint independently of callers.
    # All validation and external sealing are already done; this lock is short.
    if row["protection"] == "protected":
        # The reservation fences root validation through the CAS. A cutover
        # between the initial snapshot and this lock also invalidates updated_at.
        _reserve_vault_setup(conn)
        if values:
            _require_protected_current_root(conn, updates.get("wrap_meta", row["wrap_meta"]), extras)
    else:
        conn.execute(vault_secrets.update().where(vault_secrets.c.id == row["id"]).values(updated_at=vault_secrets.c.updated_at))
    scopes: list[dict[str, str]] = []
    with conn.begin_nested():
        result = conn.execute(vault_secrets.update().where(
            vault_secrets.c.id == row["id"], vault_secrets.c.updated_at == row["updated_at"],
            vault_secrets.c.public_meta == row.get("public_meta"),
        ).values(**updates))
        if result.rowcount != 1:
            current = conn.execute(select(vault_secrets).where(vault_secrets.c.id == row["id"])).mappings().first()
            if current is not None and _default_field_name(dict(current)) != old_default:
                raise RecordMismatchError(f"default field changed on {secret_name}")
            raise SecretConflictError(f"secret {secret_name!r} changed while fields were being updated")
        if events and row["protection"] == "protected":
            # The primary record key has an empty suffix even after a label change.
            stale = ["" if e["field"] == final_default else e["field"] for e in events if e["op"] != "add"]
            if stale:
                _prune_revoke_headers(conn, row["id"], stale)
        if final_default != old_default:
            audit(conn, "metadata-updated", secret_name=secret_name, delivery={"fields": ["default_field"]})
        if field_types_changed:
            audit(conn, "metadata-updated", secret_name=secret_name, delivery={"fields": ["field_types"]})
        for event in events:
            audit(conn, "updated", secret_name=secret_name, delivery=event)
        if events or field_types_changed:
            _expire_envelope_change(conn, secret_name, cache=cache, release_scopes=scopes)
        meta = _meta_payload(_require_row(conn, secret_name))
    if release_scopes is not None:
        release_scopes.extend(scopes)
    return meta


@_secure_vault_write
def remove_secret_field(
    conn: Connection,
    secret_name: str,
    field_name: str,
    *,
    expected_updated_at: str | None = None,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
    release_scopes: list[dict[str, str]] | None = None,
    user_context: Any = None,
) -> dict[str, Any]:
    context = resolve_resource_access_context(user_context)
    row = _require_editable(_require_secret_resource_management(conn, _require_row(conn, secret_name), context))
    field_name = _validate_field_name(field_name)
    snapshot_updated_at = row.get("updated_at")
    if expected_updated_at is not None and snapshot_updated_at != expected_updated_at:
        raise SecretConflictError(f"secret {secret_name!r} changed while the field was being removed")
    if row.get("kind") == "keypair":
        raise FieldsNotSupportedError(f"{secret_name} does not support fields")
    if field_name == _default_field_name(row):
        raise InvalidRequestError("the default field cannot be removed")
    extras = _extra_field_rows(row, strict=True)
    if not any(str(item["name"]) == field_name for item in extras):
        raise FieldNotFoundError(f"field {field_name!r} not found on {secret_name}; fields: {', '.join(secret_field_names(row))}")
    extras = [item for item in extras if str(item["name"]) != field_name]
    public_meta = _public_meta(row.get("public_meta"))
    _clear_generated_field(public_meta, field_name)
    _clear_field_type(public_meta, field_name)
    stmt = vault_secrets.update().where(
        vault_secrets.c.id == row["id"],
        vault_secrets.c.updated_at == snapshot_updated_at,
        vault_secrets.c.public_meta == row.get("public_meta"),
    )
    result = conn.execute(
        stmt.values(
            fields=_stored_fields_json(extras),
            public_meta=json.dumps(public_meta) if public_meta else None,
            updated_at=_next_updated_at(str(snapshot_updated_at or "")),
        )
    )
    if result.rowcount != 1:
        raise SecretConflictError(f"secret {secret_name!r} changed while the field was being removed")
    _expire_envelope_change(conn, secret_name, cache=cache, release_scopes=release_scopes)
    if row["protection"] == "protected":
        _prune_revoke_headers(conn, row["id"], [field_name])
    audit(conn, "updated", secret_name=secret_name, delivery={"field": field_name, "op": "remove"})
    return _meta_payload(_require_row(conn, secret_name))


@_secure_vault_write
def delete_secret(
    conn: Connection,
    name: str,
    *,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
    user_context: Any = None,
) -> None:
    _reserve_vault_setup(conn)
    context = resolve_resource_access_context(user_context)
    row = _require_secret_resource_management(conn, _require_row(conn, name), context)
    _delete_secret_row(conn, row, cache=cache, reason="owner_deleted")


@_secure_vault_write
def _delete_secret_row(
    conn: Connection, row: dict[str, Any], *, reason: str, cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
) -> None:
    from storage import resource_access_service

    name = row["name"]
    if reason != "source_disconnected":
        vault_sources.require_local(row)
    if row.get("protection") == "protected":
        _preserve_legacy_vault_setup(conn)
    audit_snapshot = _build_audit_access_snapshot(conn, [name])
    pending_delete_ids: list[str] = []
    pending_rows = conn.execute(
        select(vault_requests).where(
            vault_requests.c.request_type == "delete",
            vault_requests.c.secret_name == name,
            vault_requests.c.status == "pending",
        )
    ).mappings().all()
    for pending_row in pending_rows:
        settled_row, _ = _expire_request_if_due(conn, dict(pending_row))
        if settled_row.get("status") == "pending":
            pending_delete_ids.append(str(settled_row["id"]))
    # Claim the rows with a portable SELECT + UPDATE pair. Do not use DML RETURNING:
    # Avibe supports Python versions whose system SQLite may predate SQLite 3.35.
    decided_at = _now()
    claimed_ids: list[str] = []
    for request_id in pending_delete_ids:
        result = conn.execute(
            vault_requests.update()
            .where(vault_requests.c.id == request_id, vault_requests.c.status == "pending")
            .values(status="fulfilled", decided_at=decided_at, callback_status="pending")
        )
        if result.rowcount == 1:
            claimed_ids.append(str(request_id))
    for request_id in claimed_ids:
        audit(conn, "delete-fulfilled", secret_name=name, request_id=request_id, access_snapshot=audit_snapshot)
    _expire_pending_requests_for_secret(conn, name, reason="request-expired-envelope-changed")
    _expire_active_grants_for_secret(conn, name, cache=cache, reason="grant-expired-envelope-changed")
    history = None
    if _is_temporary(row):
        history = {"temporary": True, "secret_id": row["id"], "reason": reason,
                   "created_at": row["created_at"], "use_count": row["use_count"]}
    conn.execute(vault_secrets.delete().where(vault_secrets.c.id == row["id"]))
    if row.get("protection") == "protected":
        _prune_revoke_headers(conn, row["id"])
    if _is_temporary(row):
        conn.execute(vault_temporary_lifetimes.delete().where(vault_temporary_lifetimes.c.secret_id == row["id"]))
    # Remove any orphaned staged Standard->Protected candidate under secure_delete=ON.
    staged_match = (
        (vault_standard_upgrade_staged.c.secret_id == row["id"])
        | (vault_standard_upgrade_staged.c.secret_name == row["name"])
    )
    conn.execute(vault_standard_upgrade_staged.delete().where(staged_match))
    resource_access_service.delete_resource_policy(conn, "vault_secret", str(row["id"]))
    audit(conn, "deleted", secret_name=name, delivery=history, access_snapshot=audit_snapshot)


def release_temporary_secret(conn: Connection, name: str) -> None:
    """Early deletion shares the Vault use authorization of run/fetch."""
    from storage.agent_session_rows import reserve_write_lock

    reserve_write_lock(conn)
    row = require_secret_access(conn, name)
    if not _temporary_parent_matches(row):
        raise TemporarySecretReleaseError("vault release only deletes temporary secrets")
    _delete_secret_row(conn, row, reason="expired" if _temporary_is_due(row) else "released")


def _temporary_is_due(row: dict[str, Any]) -> bool:
    expiry = _parse_iso_datetime(row.get("temporary_expires_at"))
    return expiry is None or expiry <= _parse_iso_datetime(_now())


def _check_temporary_delivery(row: dict[str, Any], mode: str) -> None:
    if not _is_temporary(row):
        return
    if mode not in {"run", "fetch"}:
        raise TemporarySecretDeliveryError("temporary secrets can only be delivered by vault run or fetch")
    if _temporary_is_due(row):
        raise SecretExpiredError(row["name"], row["id"])
    if not _temporary_parent_matches(row):
        raise SecretNotFoundError(row["name"])


def expire_temporary_secret(conn: Connection, secret_id: str) -> None:
    from storage.agent_session_rows import reserve_write_lock

    reserve_write_lock(conn)
    side = vault_temporary_lifetimes.c
    where_id = side.secret_id == secret_id
    life = conn.execute(select(vault_temporary_lifetimes).where(where_id)).mappings().first()
    parent = conn.execute(_select_vault_secret_states().where(vault_secrets.c.id == secret_id)).mappings().first()
    if parent is None:
        if life is not None:
            conn.execute(vault_temporary_lifetimes.delete().where(where_id))
        return
    row = dict(parent)
    if not _is_temporary(row):
        return
    if _temporary_parent_matches(row):
        if _temporary_is_due(row):
            _delete_secret_row(conn, row, reason="expired")
        return
    if _has_temporary_fields(row):
        if all(row.get(key) is None for key in ("ciphertext", "nonce", "wrap_meta")):
            _delete_secret_row(conn, row, reason="expired")
            return
        # An older writer legitimately added an ordinary default envelope to
        # this parent. Erase only the obsolete temporary bundle, not its value.
        with _secure_delete(conn):
            conn.execute(vault_secrets.update().where(vault_secrets.c.id == secret_id).values(fields=None))
    conn.execute(vault_temporary_lifetimes.delete().where(where_id))


def sweep_temporary_secrets(engine: Any, *, limit: int = 32) -> int:
    side = vault_temporary_lifetimes.c
    staged = vault_standard_upgrade_staged.c
    now_dt = _parse_iso_datetime(_now())
    staged_cutoff = now_dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    with engine.connect() as conn:
        ids = conn.execute(select(side.secret_id).where(
            side.expires_at <= now_dt.isoformat(timespec="microseconds"),
        ).order_by(side.expires_at).limit(limit)).scalars().all()
        due_staged_ids = conn.execute(
            select(staged.verify_challenge_id)
            .where(staged.expires_at <= staged_cutoff)
            .order_by(staged.expires_at)
            .limit(limit)
        ).scalars().all()
    for secret_id in ids:
        with engine.begin() as conn:
            expire_temporary_secret(conn, secret_id)
    if due_staged_ids:
        with engine.begin() as conn:
            purge_expired_standard_upgrade_staged(conn, verify_challenge_ids=list(due_staged_ids), now_iso=staged_cutoff)
    return len(ids)


def _latest_delete_was_expiry(conn: Connection, name: str, user_context: Any) -> bool:
    from storage import resource_access_service

    # The audit page's broader read permission must not reveal the existence
    # of a secret the caller could not use while it was live.
    row = conn.execute(select(vault_audit).where(
        vault_audit.c.secret_name == name, vault_audit.c.event == "deleted",
    ).order_by(vault_audit.c.ts.desc(), vault_audit.c.id.desc()).limit(1)).mappings().first()
    if row is None:
        return False
    delivery = _loads(row["delivery"])
    if not isinstance(delivery, dict) or delivery.get("temporary") is not True or delivery.get("reason") != "expired":
        return False
    payload = dict(row)
    present, snapshot = _audit_access_snapshot(payload, snapshots=_load_audit_access_snapshots(conn, [payload]))
    if not present or snapshot is None or len(snapshot["resources"]) != 1:
        return False
    resource = snapshot["resources"][0]
    if not isinstance(resource, dict) or resource.get("name") != name or "policy" not in resource:
        return False
    secret_id = resource.get("resource_id")
    if not isinstance(secret_id, str) or not secret_id:
        return False
    policy = resource["policy"]
    if policy is None:
        # No stored ACL is meaningful. Preserve the live no-policy role rules.
        policy = {"resource_kind": "vault_secret", "resource_id": secret_id, "group_ids": []}
    if not isinstance(policy, dict) or (policy.get("resource_kind"), policy.get("resource_id")) != ("vault_secret", secret_id):
        return False
    return resource_access_service.can_use_resource_policy_snapshot(resolve_resource_access_context(user_context), policy)


def get_secret_policy(conn: Connection, name: str, *, user_context: Any = None) -> dict[str, Any]:
    """Return the secret's non-secret policy dict (allowed_hosts, auth scheme)."""
    row, _entry = _resolve_record_ref(conn, name, user_context=user_context)
    return _loads(row.get("policy")) or {}


def get_envelope(conn: Connection, name: str, *, user_context: Any = None) -> Sealed:
    """Return one standard-tier record envelope for ``NAME`` or ``NAME.field``."""
    row, entry = _resolve_record_ref(conn, name, user_context=user_context, delivery_mode="envelope")
    if row.get("protection") != "standard":
        raise UnsupportedProtectionError(f"{name} is protected-tier; use resident-agent grant delivery")
    _reject_keypair_value_delivery(row, str(row["name"]))
    return entry["envelope"]


def get_protected_envelope(conn: Connection, name: str, *, user_context: Any = None) -> Sealed:
    row, entry = _resolve_record_ref(conn, name, user_context=user_context)
    if row.get("protection") != "protected":
        raise UnsupportedProtectionError(f"{name} is standard-tier")
    _reject_keypair_value_delivery(row, str(row["name"]))
    return entry["envelope"]


def get_protected_record_envelope(conn: Connection, name: str, *, user_context: Any = None) -> Sealed:
    return get_protected_envelope(conn, name, user_context=user_context)


@_secure_vault_write
def _increment_confirmed_use(conn: Connection, identity: DeliveryIdentity) -> None:
    changed = conn.execute(
        vault_secrets.update()
        .where(vault_secrets.c.id == identity.secret_id)
        .values(last_used_at=_now(), use_count=vault_secrets.c.use_count + 1)
    )
    if changed.rowcount or identity.expires_at is None:
        return
    # Delivery can complete after the sweep or owner deletion. Amend only the
    # matching value-free tombstone, even when the name has since been reused.
    deleted = vault_audit.c
    value = case((func.json_valid(deleted.delivery), deleted.delivery), else_="{}")
    conn.execute(vault_audit.update().where(
        deleted.secret_name == identity.name,
        deleted.event == "deleted",
        func.json_extract(value, "$.temporary") == 1,
        func.json_extract(value, "$.secret_id") == identity.secret_id,
    ).values(delivery=func.json_set(value, "$.use_count", func.json_extract(value, "$.use_count") + 1)))


def record_proxy_use(conn: Connection, identity: DeliveryIdentity, *, requester: Any = None, delivery: Any = None) -> None:
    """Record an actual egress from its pre-handoff identity, even after deletion."""
    _increment_confirmed_use(conn, identity)
    delivery_payload = dict(delivery) if isinstance(delivery, dict) else {}
    delivery_payload["field"] = identity.field
    audit(conn, "proxied", secret_name=identity.name, requester=requester, delivery=delivery_payload, access_snapshot=identity.access_snapshot)


@_secure_vault_write
def record_signing_use(
    conn: Connection,
    name: str,
    *,
    requester: Any = None,
    delivery: Any = None,
    request_id: str | None = None,
    derivation: dict[str, Any] | None = None,
    signing_binding: dict[str, Any] | None = None,
) -> None:
    """Bump signing usage and account provenance in the same transaction as its audit."""
    # Serialize with metadata changes before reading the account object. Never hold
    # this lock across avault; signing has already completed and verified.
    conn.execute(vault_secrets.update().where(vault_secrets.c.name == name).values(use_count=vault_secrets.c.use_count))
    row = _require_row(conn, name)
    now = _now()
    values: dict[str, Any] = {"last_used_at": now, "use_count": vault_secrets.c.use_count + 1}
    if row.get("signer_kind") == vault_hd.SIGNER_KIND or derivation is not None:
        if signing_binding != hd_signing_binding(row, derivation):
            raise InvalidRequestError("HD signing record changed during signing")
        meta = _public_meta(row.get("public_meta"))
        selected = (vault_protected_hd.selected_account(row["name"], _row_sealed(row), meta, derivation)
                    if row.get("protection") == "protected" else vault_hd.selected_account(meta, derivation))
        session_id = requester.get("session_id") if isinstance(requester, dict) else None
        if row.get("protection") == "protected":
            # Requester metadata is descriptive, not a typed HD setting. Keep the
            # original audit payload, but never poison the next account read.
            session_id = (session_id.strip() or None) if isinstance(session_id, str) else None
        selected["last_signer"] = {"session_id": session_id, "at": now}
        values["public_meta"] = json.dumps(meta)
        delivery = {**(delivery or {}), "derivation": derivation, "signing_key": signing_binding}
    conn.execute(vault_secrets.update().where(vault_secrets.c.id == row["id"]).values(**values))
    audit(conn, "signed", secret_name=name, requester=requester, delivery=delivery, request_id=request_id)


@_secure_vault_write
def record_reveal_use(
    conn: Connection,
    name: str,
    *,
    requester: Any = None,
    delivery: Any = None,
    request_id: str | None = None,
) -> None:
    """Bump revealed secret usage + write a value-free ``revealed`` audit row."""
    row, entry = _resolve_record_ref(conn, name)
    secret_name = str(row["name"])
    conn.execute(
        vault_secrets.update()
        .where(vault_secrets.c.name == secret_name)
        .values(last_used_at=_now(), use_count=vault_secrets.c.use_count + 1)
    )
    delivery_payload = dict(delivery) if isinstance(delivery, dict) else {}
    delivery_payload["field"] = str(entry["field"])
    audit(
        conn,
        "revealed",
        secret_name=secret_name,
        requester=requester,
        delivery=delivery_payload,
        request_id=request_id,
    )


def get_envelopes(conn: Connection, names: list[str], *, user_context: Any = None) -> dict[str, Sealed]:
    """Return the stored envelopes for the requested secrets (standard tier; no decrypt).

    Validates the WHOLE batch (all names exist + standard tier) BEFORE returning any, so a
    missing/protected name fails the request as a unit. The caller hands these envelopes to
    the avault client to deliver (child env / file), and records delivery via
    :func:`record_deliveries` only after the delivery side effect succeeds, so a failed
    delivery never shows as delivered. This layer never decrypts.
    """
    context = resolve_resource_access_context(user_context)
    out: dict[str, Sealed] = {}
    for ref in names:
        row, entry = _resolve_record_ref(conn, ref, user_context=context, delivery_mode="envelope")
        if row.get("protection") != "standard":
            raise UnsupportedProtectionError(f"{ref} is protected-tier; use resident-agent grant delivery")
        _reject_keypair_value_delivery(row, str(row["name"]))
        out[str(entry["name"])] = entry["envelope"]
    return out


def get_key_envelope(conn: Connection, name: str, *, user_context: Any = None) -> Sealed:
    """Return a locally-stored key envelope for signing.

    This is still envelope-only; the caller hands it to avault (standard tier) or to
    browser-side signing (protected tier). The private key never returns to Python.
    """
    row = require_secret_access(conn, name, user_context=user_context)
    if row.get("signer_kind") == vault_hd.SIGNER_KIND and row.get("protection") == "protected":
        try:
            _hd_stored_accounts(row)
        except ValueError as exc:
            raise InvalidHdWalletError(str(exc)) from exc
    if row.get("ciphertext") is None or row.get("nonce") is None or row.get("wrap_meta") is None:
        raise VaultServiceError(f"{name} does not have a local key envelope")
    return _row_sealed(row)


def get_signing_envelope(
    conn: Connection, name: str, *, derivation: dict[str, Any] | None = None, user_context: Any = None,
) -> Sealed:
    row = require_secret_access(conn, name, user_context=user_context)
    if row.get("kind") != "keypair":
        raise InvalidRequestError(f"{name} is not a signing key")
    if row.get("signer_kind") not in (None, "local", vault_hd.SIGNER_KIND):
        raise InvalidRequestError(f"{name} is not locally signable")
    _row_signing_public_key(row, derivation=derivation)
    return get_key_envelope(conn, name, user_context=user_context)


def capture_deliveries(
    conn: Connection, refs: list[str], *, user_context: Any = None, delivery_mode: str = "run",
    temporary_pins: dict[str, DeliveryIdentity] | None = None, provision_request_ids: list[str] | None = None,
) -> list[CapturedDelivery]:
    """Read envelopes, identities and policies from one actual SQLite snapshot.

    A bare SELECT does not start a transaction under sqlite3's legacy mode.
    The savepoint pins all reads, without committing any caller-owned writes.
    Callers that will reserve grants must reserve their writer before this read.
    """
    from storage import resource_access_service

    deliveries: list[CapturedDelivery] = []
    with conn.begin_nested():
        if provision_request_ids:
            require_temporary_provision_deliveries(conn, provision_request_ids, refs, mode=delivery_mode)
        if temporary_pins:
            require_live_temporary_deliveries(conn, list(temporary_pins.values()), mode=delivery_mode)
        for ref in refs:
            row, entry = _resolve_record_ref(conn, ref, user_context=user_context, delivery_mode=delivery_mode)
            name, secret_id = str(row["name"]), str(row["id"])
            pinned = (temporary_pins or {}).get(ref)
            if pinned is not None and (secret_id != pinned.secret_id or entry["field"] != pinned.field):
                raise SecretNotFoundError(name)
            _reject_keypair_value_delivery(row, name)
            snapshot = {"version": 1, "resources": [{
                "name": name,
                "resource_id": secret_id,
                "policy": resource_access_service.get_resource_policy("vault_secret", secret_id, connection=conn),
            }]}
            deliveries.append(CapturedDelivery(
                vault_sources.capture(conn, row, entry) if vault_sources.is_source(row) else entry["envelope"],
                DeliveryIdentity(secret_id, name, str(entry["field"]), snapshot, row.get("temporary_expires_at"),
                                 row.get("temporary_request_id")),
                _meta_payload(row),
            ))
    return deliveries


def require_current_deliveries(conn: Connection, deliveries: list[CapturedDelivery]) -> None:
    """Reject a changed preflight before selecting/reserving its grants.

    The caller already holds the writer reservation. Check actual envelope,
    identity and authorization facts, not a name or timestamp alone. Usage
    counters and cosmetic metadata do not invalidate an otherwise equal capture.
    """
    refs = [f"{capture.identity.name}.{capture.identity.field}" for capture in deliveries]
    for previous, current in zip(deliveries, capture_deliveries(conn, refs)):
        identity = previous.identity
        if (
            current.identity != identity
            or current.envelope != previous.envelope
            or any(current.metadata[key] != previous.metadata[key] for key in ("kind", "protection", "policy"))
            or field_type_for(current.metadata, identity.field) != field_type_for(previous.metadata, identity.field)
        ):
            raise SecretConflictError(f"secret {identity.name!r} changed while preparing delivery; retry before handoff")


def require_live_temporary_deliveries(conn: Connection, identities: list[DeliveryIdentity], *, mode: str) -> None:
    """Recheck temporary identities immediately before passing envelopes to avault."""
    for identity in {item.secret_id: item for item in identities if item.expires_at is not None}.values():
        row = conn.execute(_select_vault_secret_states().where(vault_secrets.c.id == identity.secret_id)).mappings().first()
        if row is None:
            if _parse_iso_datetime(identity.expires_at) <= _parse_iso_datetime(_now()):
                raise SecretExpiredError(identity.name)
            raise SecretNotFoundError(identity.name)
        current = dict(row)
        if not _is_temporary(current) or current["name"] != identity.name or current.get("temporary_expires_at") != identity.expires_at:
            raise SecretNotFoundError(identity.name)
        _check_temporary_delivery(current, mode)


def record_deliveries(conn: Connection, identities: list[DeliveryIdentity], *, requester: Any = None, mode: str | None = None) -> None:
    """Bookkeep a completed handoff without resolving records a second time."""
    delivered: dict[str, tuple[DeliveryIdentity, list[str]]] = {}
    for identity in identities:
        _, fields = delivered.setdefault(identity.secret_id, (identity, []))
        if identity.field not in fields:
            fields.append(identity.field)
    for identity, fields in delivered.values():
        _increment_confirmed_use(conn, identity)
        audit(
            conn,
            "delivered",
            secret_name=identity.name,
            requester=requester,
            delivery={"mode": mode, "fields": fields},
            access_snapshot=identity.access_snapshot,
        )


def _active_session_turn_anchor(
    conn: Connection,
    session_id: str | None,
) -> tuple[str | None, str | None]:
    """Return the current Turn's durable message and Turn identities.

    Claude's SDK client keeps one session-level caller environment, so a command
    spawned during a later turn cannot carry that turn's native message id. The
    durable Turn/initial Delivery already owns the identity we need and is safe to
    use while the turn is starting or active. A message id is returned only after
    acceptance has materialized it; the Turn id remains usable before then.
    """
    identity = str(session_id or "").strip()
    if not identity:
        return None, None
    row = conn.execute(
        select(
            session_turns.c.id.label("turn_id"),
            message_deliveries.c.message_id,
        )
        .join(
            message_deliveries,
            message_deliveries.c.id == session_turns.c.initial_delivery_id,
        )
        .where(session_turns.c.session_id == identity)
        .where(session_turns.c.state.in_(("starting", "active")))
        .order_by(session_turns.c.updated_at.desc(), session_turns.c.id.desc())
        .limit(1)
    ).mappings().first()
    if row is None:
        return None, None
    message_id = str(row.get("message_id") or "").strip() or None
    turn_id = str(row.get("turn_id") or "").strip() or None
    return message_id, turn_id


def create_provision_request(
    conn: Connection,
    name: str,
    *,
    reason: str | None = None,
    spec: dict[str, Any] | None = None,
    requester: Any = None,
    message_id: str | None = None,
    temporary_minutes: int | None = None,
    user_context: Any = None,
) -> dict[str, Any]:
    """Record an agent's request for a missing secret (dynamic ask).

    If the secret already exists, the request is born ``fulfilled`` — otherwise a
    ``request --wait`` would block forever (a create for an existing name is rejected,
    so nothing would ever flip a pending row).
    """
    if not vault_crypto.is_valid_secret_name(name):
        raise InvalidSecretNameError(name)
    request_id = _id("vrq")
    created = datetime.now(timezone.utc)
    now = created.isoformat()
    expires_at = (created + timedelta(seconds=DEFAULT_PROVISION_REQUEST_TTL_SECONDS)).isoformat()
    if temporary_minutes is not None and (
        type(temporary_minutes) is not int or not MIN_TEMPORARY_MINUTES <= temporary_minutes <= MAX_TEMPORARY_MINUTES
    ):
        raise InvalidRequestError("temporary minutes must be an integer from 5 to 1440")
    from storage.agent_session_rows import reserve_write_lock

    # Serialize both request types with each other before checking for a
    # temporary reservation. Ordinary same-name provision siblings still work.
    reserve_write_lock(conn)
    existing_name = _find_secret_name_case_insensitive(conn, name)
    if existing_name and vault_sources.relinquish(conn, name):
        existing_name = None
    if existing_name is not None and existing_name != name:
        raise SecretNameCaseConflictError(name, existing_name)
    already = existing_name == name
    if already and temporary_minutes is not None:
        raise SecretExistsError(name)
    pending_name = _find_pending_provision_name_case_insensitive(conn, name)
    if pending_name is not None and pending_name != name:
        raise SecretNameCaseConflictError(name, pending_name)
    if pending_name is not None and (temporary_minutes is not None or _pending_temporary_request_id(conn, name)):
        raise InvalidRequestError("a pending provision request already occupies this name")
    status = "fulfilled" if already else "pending"
    if temporary_minutes is not None and (spec is None or isinstance(spec, dict)):
        spec = {**(spec or {}), "kind": "static", "protection": "standard"}
        for key in ("tags", "links"):
            spec.pop(key, None)
    normalized_spec = normalize_provision_spec(spec)
    context = resolve_resource_access_context(user_context)
    requester_payload = dict(requester) if isinstance(requester, dict) else requester
    session_id = requester_payload.get("session_id") if isinstance(requester_payload, dict) else None
    _require_request_session_authority(conn, session_id, context)
    resolved_message_id = message_id
    if isinstance(requester_payload, dict) and not resolved_message_id:
        _, derived_turn_id = _active_session_turn_anchor(conn, session_id)
        if derived_turn_id and not str(requester_payload.get("turn_id") or "").strip():
            requester_payload["turn_id"] = derived_turn_id
    card = _secure_input_card(
        name, request_id=request_id, reason=reason, spec=normalized_spec, session_id=session_id,
        temporary=temporary_minutes is not None,
    )
    delivery_payload: dict[str, Any] = {"card": card}
    if temporary_minutes is not None:
        delivery_payload["temporary_minutes"] = temporary_minutes
    if reason:
        delivery_payload["reason"] = reason
    if normalized_spec:
        delivery_payload["spec"] = normalized_spec
    stored_requester = _requester_with_authorization(conn, requester_payload, context)
    try:
        conn.execute(
            vault_requests.insert().values(
                id=request_id,
                request_type="provision" if temporary_minutes is None else _TEMPORARY_PROVISION_TYPE,
                secret_name=name,
                requester=json.dumps(stored_requester) if stored_requester is not None else None,
                delivery=json.dumps(delivery_payload),
                status=status,
                message_id=resolved_message_id,
                created_at=now,
                expires_at=expires_at,
                decided_at=now if already else None,
            )
        )
    except IntegrityError as exc:
        pending_name = _find_pending_provision_name_case_insensitive(conn, name)
        if pending_name is not None and pending_name != name:
            raise SecretNameCaseConflictError(name, pending_name) from exc
        raise VaultServiceError("failed to create provision request") from exc
    audit(conn, "provision_requested", secret_name=name, requester=stored_requester, request_id=request_id)
    return {
        "id": request_id,
        "secret_name": name,
        "status": status,
        "created_at": now,
        "expires_at": expires_at,
        "card": card,
        **({"temporary": True, "temporary_minutes": temporary_minutes} if temporary_minutes is not None else {}),
    }


def fulfill_provision(
    conn: Connection,
    request_id: str,
    sealed: Sealed,
    *,
    description: str | None = None,
) -> dict[str, Any]:
    """Store the caller-sealed value for a pending provision request."""
    row = conn.execute(select(vault_requests).where(vault_requests.c.id == request_id)).mappings().first()
    if row is None:
        raise RequestNotFoundError(request_id)
    meta = create_secret(
        conn,
        name=row["secret_name"],
        sealed=sealed,
        description=description,
        provision_request_id=request_id,
    )
    return meta


def _secure_input_card(
    name: str,
    *,
    request_id: str,
    reason: str | None = None,
    spec: dict[str, Any] | None = None,
    session_id: str | None = None,
    temporary: bool = False,
) -> dict[str, Any]:
    normalized_spec = normalize_provision_spec(spec)
    card = {
        "card_type": "secure_input",
        "request_id": request_id,
        "secret_name": name,
        # Carry the requesting session so surfaces can scope the card to its chat
        # (mirrors approval_card); UI reads resolve it into a display/link summary.
        "session_id": session_id,
        "reason": reason,
        "protection_options": ["standard"] if temporary else ["standard", "protected"],
        "default_protection": normalized_spec.get("protection") or "protected",
        "value": None,
    }
    if normalized_spec:
        card["spec"] = normalized_spec
    return card


def _source_selector_payload(source_selector: dict[str, Any] | None = None) -> dict[str, Any]:
    if source_selector is None:
        return {"env": [], "tags": []}
    if not isinstance(source_selector, dict):
        raise InvalidGrantError("source_selector must be an object")
    env = _string_list(source_selector.get("env"), field="source_selector.env") if "env" in source_selector else []
    env_from = _string_list(source_selector.get("env_from"), field="source_selector.env_from") if "env_from" in source_selector else []
    tags = _string_list(source_selector.get("tags"), field="source_selector.tags") if "tags" in source_selector else []
    skills = _string_list(source_selector.get("skills"), field="source_selector.skills") if "skills" in source_selector else []
    normalized_tags = _normalize_tags(tags)
    normalized_tags = list(dict.fromkeys([*normalized_tags, *(skill_tag(skill) for skill in skills)]))
    normalized_env_from = list(dict.fromkeys(env_from))
    payload: dict[str, Any] = {}
    if env:
        payload["env"] = env
    if normalized_env_from:
        payload["env_from"] = normalized_env_from
    if normalized_tags:
        payload["tags"] = normalized_tags
    return payload or {"env": [], "tags": []}


def _parse_env_selector(spec: str) -> tuple[str, str]:
    raw = spec.strip()
    if not raw:
        raise InvalidRequestError("env selector must be non-empty")
    if "=" in raw:
        env_name, record_ref = raw.split("=", 1)
        env_name = env_name.strip()
        record_ref = record_ref.strip()
        if not env_name:
            raise InvalidRequestError("env selector alias must be non-empty")
    else:
        record_ref = raw
        base, separator, field = record_ref.partition(".")
        env_name = base if not separator else f"{base}_{field.upper()}"
    if not _is_delivery_env_name(env_name):
        raise InvalidRequestError("env selector must use a valid env alias and secret name")
    if not vault_crypto.is_valid_secret_name(record_ref.split(".", 1)[0]):
        raise InvalidRequestError("env selector must use a valid env alias and secret name")
    return env_name, record_ref


def _is_delivery_env_name(name: str) -> bool:
    if not name or not name[0].isascii() or not (name[0].isalpha() or name[0] == "_"):
        return False
    return all(char.isascii() and (char.isalnum() or char == "_") for char in name)


def expand_value_delivery_selector(
    conn: Connection,
    *,
    env: list[str] | None = None,
    env_from: list[str] | None = None,
    tags: list[str] | None = None,
    skills: list[str] | None = None,
    source_selector: dict[str, Any] | None = None,
    user_context: Any = None,
    delivery_mode: str | None = None,
) -> dict[str, Any]:
    selector = _source_selector_payload(
        source_selector or {"env": env or [], "env_from": env_from or [], "tags": tags or [], "skills": skills or []}
    )
    context = resolve_resource_access_context(user_context)
    selections: list[dict[str, Any]] = []
    env_by_record: dict[str, str] = {}
    record_by_env: dict[str, str] = {}

    def add_selection(row: dict[str, Any], entry: dict[str, Any], env_name: str, *, bulk: str | None = None) -> None:
        _require_secret_resource_access(conn, row, context)
        secret_name = str(row["name"])
        _reject_keypair_value_delivery(row, secret_name)
        # Explicit records must survive approval expansion. _resolve_record_ref
        # rejects explicit non-TOTP delivery of a code before it gets here.
        if bulk and vault_sources.is_source(row):
            if field_type_for(row, entry["field"]) == "totp":
                return
            env_name = vault_sources.bulk_env_name(row, entry, env_from=bulk == "env_from")
        record = str(entry["name"])
        existing_env = env_by_record.get(record)
        if existing_env is not None:
            if existing_env != env_name:
                raise InvalidRequestError(f"{record} was selected with conflicting env names")
            return
        existing_record = record_by_env.get(env_name)
        if existing_record is not None and existing_record != record:
            raise InvalidRequestError(f"env {env_name} maps to multiple vault records")
        env_by_record[record] = env_name
        record_by_env[env_name] = record
        field_type = field_type_for(row, str(entry["field"]))
        item: dict[str, Any] = {
            "name": secret_name,
            "field": str(entry["field"]),
            "record": record,
            "env": env_name,
            "kind": row.get("kind"),
            "protection": row.get("protection"),
        }
        if field_type == "totp":
            item["field_type"] = "totp"
        selections.append(item)

    for env_spec in selector.get("env") or []:
        env_name, record_ref = _parse_env_selector(str(env_spec))
        row, entry = _resolve_record_ref(conn, record_ref, user_context=context, delivery_mode=delivery_mode)
        add_selection(row, entry, env_name)

    for raw_secret_name in selector.get("env_from") or []:
        secret_name = str(raw_secret_name or "").strip()
        if "." in secret_name or "=" in secret_name or not vault_crypto.is_valid_secret_name(secret_name):
            raise InvalidRequestError(f"invalid env_from secret name: {raw_secret_name!r}")
        try:
            row = require_secret_access(conn, secret_name, user_context=context)
        except SecretNotFoundError:
            if delivery_mode in {"run", "fetch"} and _latest_delete_was_expiry(conn, secret_name, context):
                raise SecretExpiredError(secret_name) from None
            raise
        if delivery_mode is not None:
            _check_temporary_delivery(row, delivery_mode)
        _check_file_delivery(row, delivery_mode)
        _reject_keypair_value_delivery(row, secret_name)
        for entry in _record_entries(row, strict=True):
            field = str(entry["field"])
            env_name = field.upper()
            add_selection(row, entry, env_name, bulk="env_from")

    for tag in selector.get("tags") or []:
        normalized = _normalize_tag(str(tag))
        rows = [
            dict(row)
            for row in conn.execute(select(vault_secrets).order_by(vault_secrets.c.name)).mappings()
            if not vault_sources.gone(row) and normalized in _row_tags(dict(row))
        ]
        for row in rows:
            _require_secret_resource_access(conn, row, context)
            _check_file_delivery(row, delivery_mode)
            for entry in _record_entries(row, strict=True):
                field = str(entry["field"])
                env_name = str(row["name"]) if entry["name"] == row["name"] else f"{row['name']}_{field.upper()}"
                add_selection(row, entry, env_name, bulk="tag")

    return {"source_selector": selector, "secrets": selections}


def _request_member_rows_for_selector(
    conn: Connection,
    *,
    source_selector: dict[str, Any],
    user_context: Any = None,
    delivery_mode: str | None = None,
) -> list[dict[str, Any]]:
    expanded = expand_value_delivery_selector(conn, source_selector=source_selector, user_context=user_context,
                                              delivery_mode=delivery_mode)
    rows: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for item in expanded["secrets"]:
        secret_name = str(item["name"])
        if secret_name in seen_names:
            continue
        seen_names.add(secret_name)
        row = _require_row(conn, secret_name)
        if row.get("protection") == "protected" or _secret_always_ask(row):
            rows.append(row)
    return rows


def _protected_delivery_names(delivery_payload: dict[str, Any]) -> list[str]:
    raw_names = delivery_payload.get("protected_secret_names")
    if not isinstance(raw_names, list):
        return []
    names: list[str] = []
    for raw_name in raw_names:
        if isinstance(raw_name, str) and raw_name:
            names.append(raw_name)
    return list(dict.fromkeys(names))


def _filter_request_rows_to_protected_names(
    rows: list[dict[str, Any]],
    protected_names: list[str],
) -> list[dict[str, Any]]:
    rows_by_name = {str(row["name"]): row for row in rows}
    filtered: list[dict[str, Any]] = []
    for name in protected_names:
        row = rows_by_name.get(name)
        if row is None:
            raise InvalidRequestError("protected_secret_names must be selected by source_selector")
        if row.get("protection") != "protected":
            raise InvalidRequestError("protected_secret_names must name protected secrets")
        filtered.append(row)
    return filtered


def _member_rows_for_names(
    conn: Connection,
    member_names: list[str],
    *,
    user_context: Any = None,
) -> list[dict[str, Any]]:
    context = resolve_resource_access_context(user_context)
    rows: list[dict[str, Any]] = []
    for name in member_names:
        row = _require_secret_resource_access(conn, _require_row(conn, str(name)), context)
        _reject_keypair_value_delivery(row, str(name))
        rows.append(row)
    return rows


def grantable_member_metas(
    conn: Connection,
    member_names: list[str],
    *,
    user_context: Any = None,
) -> list[dict[str, Any]]:
    return [
        _meta_payload(row)
        for row in _member_rows_for_names(conn, member_names, user_context=user_context)
        if _secret_access_grantable(row)
    ]


def request_grantable_member_metas(
    conn: Connection,
    request_id: str,
    *,
    user_context: Any = None,
) -> list[dict[str, Any]]:
    row = _load_request_for_transition(
        conn,
        str(request_id),
        request_type="access",
        allowed_statuses={"pending"},
        wrong_type_message="grant approval must complete an access request",
        wrong_status_message="grant approval request is not pending",
        expired_message="grant approval request has expired",
    )
    option = _request_grant_option(row)
    rows = _member_rows_for_names(conn, option.members, user_context=user_context)
    return [_meta_payload(row) for row in rows]


def _grant_option(
    conn: Connection,
    rows: list[dict[str, Any]],
    *,
    source_selector: dict[str, Any],
    purpose: str,
    one_shot: bool,
) -> dict[str, Any]:
    members = [str(row["name"]) for row in rows]
    settings = get_vault_settings(conn)
    default_duration = (
        GRANT_DURATION_ONE_TIME
        if (one_shot or purpose == "totp")
        else settings["last_grant_ttl"]
    )
    normalized_default_duration = normalize_grant_duration(default_duration)
    option = {
        "grant_id": _id("vgr"),
        "source_selector": source_selector,
        "purpose": purpose,
        "default_grant_duration": normalized_default_duration["last_grant_ttl"],
        "grant_duration_options": list(LAST_GRANT_TTL_OPTIONS),
        "default_ttl_seconds": normalized_default_duration["ttl_seconds"],
        "ttl_options_seconds": list(GRANT_TTL_OPTIONS_SECONDS),
        "session_binding_default": True,
        "member_count": len(members),
        "member_snapshot": members,
        "member_versions": [_member_version(row) for row in rows],
        "member_fields": [_field_metadata(row) for row in rows],
    }
    if one_shot:
        option["one_shot"] = True
    return option


def _normalize_card_text(value: Any, *, max_len: int = 500) -> str | None:
    if value is None:
        return None
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value))
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return None
    if len(text) > max_len:
        return f"{text[: max_len - 3].rstrip()}..."
    return text


def _normalize_card_command(command: Any) -> str | None:
    if command is None:
        return None
    if isinstance(command, (list, tuple)):
        parts = [str(item) for item in command if item is not None and str(item) != ""]
        if not parts:
            return None
        raw = shlex.join(parts)
    else:
        raw = str(command)
    # Preserve the full command and line breaks so approvers can inspect every argument
    # or multi-line script before authorizing; strip only unsafe non-whitespace control chars.
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+", " ", text).strip()
    return text or None


def format_fetch_egress(method: Any, url_or_host: Any) -> str | None:
    """Format a human-readable fetch target (`METHOD host/path`, omitting query/fragment)."""
    raw = str(url_or_host or "").strip()
    if not raw:
        return None
    verb = re.sub(r"[^A-Za-z]", "", str(method or "GET")).upper() or "GET"
    if "://" in raw:
        parsed = urlsplit(raw)
        host = parsed.hostname or ""
        if not host:
            return None
        port = f":{parsed.port}" if parsed.port else ""
        path = parsed.path or ""
        if path == "/":
            path = ""
        target = f"{host}{port}{path}"
    else:
        target = raw.split("?", 1)[0].split("#", 1)[0].strip()
    return _normalize_card_text(f"{verb} {target}", max_len=300)


def format_inject_command(path: Any, fmt: Any = None) -> str | None:
    """Format a human-readable inject target (`inject (<fmt>) -> <path>`)."""
    target = str(path or "").strip()
    if not target:
        return None
    fmt_text = str(fmt or "").strip()
    label = f"inject ({fmt_text}) -> {target}" if fmt_text else f"inject -> {target}"
    return _normalize_card_text(label, max_len=500)


def approval_card(
    conn: Connection,
    secret_name: str | None,
    *,
    request_id: str,
    request_type: str = "access",
    member_rows: list[dict[str, Any]] | None = None,
    source_selector: dict[str, Any] | None = None,
    purpose: str = "run",
    command: Any = None,
    egress: str | None = None,
    reason: str | None = None,
    skill: str | None = None,
    session_id: str | None = None,
    one_shot: bool = False,
    grantable: bool = True,
) -> dict[str, Any]:
    rows = member_rows if member_rows is not None else ([_require_row(conn, secret_name)] if secret_name else [])
    default_selector = {"env": [secret_name]} if secret_name else None
    selector = _source_selector_payload(source_selector or default_selector)
    grant_options = [_grant_option(conn, rows, source_selector=selector, purpose=purpose, one_shot=one_shot)] if grantable and rows else []
    protected_names = [str(row["name"]) for row in rows if row.get("protection") == "protected"]
    clean_command = _normalize_card_command(command)
    clean_egress = _normalize_card_text(egress, max_len=300)
    clean_reason = _normalize_card_text(reason, max_len=500)
    card = {
        "card_type": "approval",
        "request_id": request_id,
        "request_type": request_type,
        "secret_name": secret_name,
        "secret_names": [str(row["name"]) for row in rows],
        "protected_secret_names": protected_names,
        "source_selector": selector,
        "purpose": purpose,
        "command": clean_command,
        "egress": clean_egress,
        "reason": clean_reason,
        "skill": skill,
        "session_id": session_id,
        "approve_once": True,
        "one_shot": one_shot,
        "grant_options": grant_options,
        "value": None,
    }
    if len(rows) == 1:
        card["kind"] = rows[0].get("kind")
        card["protection"] = rows[0].get("protection")
    return card


def create_access_request(
    conn: Connection,
    name: str | None = None,
    *,
    source_selector: dict[str, Any] | None = None,
    purpose: str = "run",
    requester: Any = None,
    delivery: dict[str, Any] | None = None,
    message_id: str | None = None,
    expires_at: str | None = None,
    audience: str | None = None,
    user_context: Any = None,
) -> dict[str, Any]:
    if purpose not in GRANT_PURPOSES:
        raise InvalidRequestError(f"invalid grant purpose: {purpose!r}")
    context = resolve_resource_access_context(user_context)
    payload_audience = audience or _request_audience_from_requester(requester)
    delivery_payload = dict(delivery or {})
    requester_payload = requester if isinstance(requester, dict) else {}
    _require_request_session_authority(
        conn,
        requester_payload.get("session_id") or delivery_payload.get("session_id"),
        context,
    )
    default_selector = {"env": [name]} if name else None
    selector = _source_selector_payload(source_selector or default_selector)
    if purpose == "totp":
        if selector.get("tags") or selector.get("env_from") or not selector.get("env"):
            raise InvalidRequestError("totp access requests require an explicit env selector for a TOTP field")
        for raw_spec in selector["env"]:
            _env_alias, record_ref = _parse_env_selector(str(raw_spec))
            ref_row, ref_entry = _resolve_record_ref(conn, record_ref, user_context=context, delivery_mode="totp")
            if field_type_for(ref_row, str(ref_entry["field"])) != "totp":
                raise InvalidRequestError(
                    f"field '{ref_row['name']}.{ref_entry['field']}' is not configured as a TOTP field"
                )
    file_mode = "inject" if purpose == "inject" or delivery_payload.get("mode") == "inject" else None
    rows = _request_member_rows_for_selector(conn, source_selector=selector, user_context=context, delivery_mode=file_mode)
    protected_delivery_names = _protected_delivery_names(delivery_payload)
    if protected_delivery_names:
        rows = _filter_request_rows_to_protected_names(rows, protected_delivery_names)
    if name:
        direct_row, _entry = _resolve_record_ref(conn, name, user_context=context, delivery_mode=file_mode)
        name = str(direct_row["name"])
        if not _secret_access_requestable(direct_row):
            raise NotGrantableError(f"{name} is not access-requestable")
    if not rows:
        raise NotGrantableError("selector has no protected or approval-required static secrets")
    request_id = _id("vrq")
    if len(rows) == 1 and _secret_always_ask(rows[0]) and rows[0].get("protection") == "standard":
        one_shot = True
    else:
        one_shot = any(_secret_always_ask(row) for row in rows)
    card_command = delivery_payload.get("command")
    if not card_command and (delivery_payload.get("mode") == "inject" or purpose == "inject") and delivery_payload.get("path"):
        card_command = format_inject_command(delivery_payload.get("path"), delivery_payload.get("format"))
    card_egress = delivery_payload.get("egress")
    if not card_egress and (delivery_payload.get("mode") == "fetch" or purpose == "fetch"):
        target = delivery_payload.get("url") or delivery_payload.get("host")
        if target:
            card_egress = format_fetch_egress(delivery_payload.get("method"), target)
    card_reason = delivery_payload.get("reason") or requester_payload.get("reason")
    card = approval_card(
        conn,
        str(rows[0]["name"]) if len(rows) == 1 else name,
        request_id=request_id,
        request_type="access",
        member_rows=rows,
        source_selector=selector,
        purpose=purpose,
        command=card_command,
        egress=card_egress,
        reason=card_reason,
        skill=delivery_payload.get("skill") or requester_payload.get("skill"),
        session_id=requester_payload.get("session_id") or delivery_payload.get("session_id"),
        one_shot=one_shot,
    )
    delivery_payload["card"] = card
    delivery_payload["source_selector"] = selector
    delivery_payload["purpose"] = purpose
    stored_requester = _requester_with_authorization(conn, requester, context)
    conn.execute(
        vault_requests.insert().values(
            id=request_id,
            request_type="access",
            secret_name=str(rows[0]["name"]) if len(rows) == 1 else None,
            requester=json.dumps(stored_requester) if stored_requester is not None else None,
            delivery=json.dumps(delivery_payload),
            status="pending",
            message_id=message_id,
            created_at=_now(),
            expires_at=expires_at or _request_expiry(),
        )
    )
    audit(
        conn,
        "access_requested",
        secret_name=name,
        requester=stored_requester,
        delivery=delivery_payload,
        request_id=request_id,
    )
    row = conn.execute(select(vault_requests).where(vault_requests.c.id == request_id)).mappings().one()
    return _request_row_payload(dict(row), conn=conn, audience=payload_audience)


def create_sign_request(
    conn: Connection, name: str, *, digest: str | None = None, scheme: str,
    message_hex: str | None = None, signing_context: dict[str, Any] | None = None,
    requester: Any = None, delivery: dict[str, Any] | None = None,
    message_id: str | None = None, expires_at: str | None = None,
    user_context: Any = None, derivation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    try:
        new_bitcoin = vault_bitcoin.preflight_ecdsa_intake({
            "name": name, "scheme": scheme, "digest": digest, "message_hex": message_hex,
            "signing_context": signing_context, "delivery": delivery, "requester": requester,
            "message_id": message_id, "expires_at": expires_at, "derivation": derivation,
        })
    except vault_bitcoin.BitcoinContextError as exc:
        raise InvalidSigningContextError(str(exc)) from exc
    if new_bitcoin:
        if scheme != vault_bitcoin.ECDSA_SCHEME or message_hex is not None:
            raise ProtectedBitcoinTypeMismatchError("new Bitcoin contexts require ecdsa-secp256k1-der with a digest")
        from storage.agent_session_rows import reserve_write_lock

        reserve_write_lock(conn)
    with conn.begin_nested() if new_bitcoin else nullcontext():
        return _create_sign_request(
            conn, name, digest=digest, scheme=scheme, message_hex=message_hex,
            signing_context=signing_context, requester=requester, delivery=delivery,
            message_id=message_id, expires_at=expires_at, user_context=user_context, derivation=derivation,
        )


def _create_sign_request(
    conn: Connection,
    name: str,
    *,
    digest: str | None = None,
    scheme: str,
    message_hex: str | None = None,
    signing_context: dict[str, Any] | None = None,
    requester: Any = None,
    delivery: dict[str, Any] | None = None,
    message_id: str | None = None,
    expires_at: str | None = None,
    user_context: Any = None,
    derivation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    digest, message_hex = normalize_sign_input(scheme, digest=digest, message_hex=message_hex)
    context = resolve_resource_access_context(user_context)
    row = _require_secret_resource_access(conn, _require_row(conn, name), context)
    if row.get("kind") != "keypair":
        raise InvalidRequestError(f"{name} is not a signing key")
    if row.get("signer_kind") not in (None, "local", vault_hd.SIGNER_KIND):
        raise InvalidRequestError(f"{name} is not locally signable")
    validate_new_bitcoin_selection(row, signing_context, scheme=scheme, derivation=derivation)
    if row.get("signer_kind") == vault_hd.SIGNER_KIND and row.get("protection") == "protected":
        try:
            derivation = vault_protected_hd.selection(derivation, intake=True)
            vault_protected_hd.validate_context(derivation, signing_context, digest=digest, message_hex=message_hex)
        except ValueError as exc:
            raise InvalidSigningContextError(str(exc)) from exc
    signing_key = _row_signing_public_key(row, derivation=derivation, scheme=scheme, signing_context=signing_context)
    # Before the generic refusals below, so a Solana key gets the reason that applies to it.
    validate_signing_pairing(
        signing_context, scheme=scheme, message_hex=message_hex, signing_key=signing_key,
        protected=row.get("protection") == "protected",
    )
    _reject_unsignable_keypair(row, name)
    if (row.get("protection") == "protected" and scheme != vault_solana.SCHEME) or scheme == vault_bitcoin.BITCOIN_SCHEME:
        require_compressed_signing_public_key(signing_key)
    if signing_context is not None and not isinstance(signing_context, dict):
        raise InvalidSigningContextError("signing_context must be an object")
    validate_arbitrary_signing_context(
        signing_context, scheme=scheme, digest=digest, message_hex=message_hex,
        signing_key=signing_key, protected=row.get("protection") == "protected",
    )
    validate_bitcoin_signing_context(
        signing_context, digest=digest, scheme=scheme, signing_key=signing_key,
        protected=row.get("protection") == "protected",
        return_scripts=protected_hd_bitcoin_return_scripts(row, derivation) if vault_bitcoin.needs_ecdsa_preflight(signing_context) else None,
    )
    if (
        isinstance(signing_context, dict)
        and not vault_arbitrary.is_arbitrary_or_message_context(signing_context)
        and signing_context.get("kind") not in {
            vault_bitcoin.BITCOIN_CONTEXT_KIND, vault_solana.CONTEXT_KIND, "avault-agent-operation",
        }
        and scheme not in {"ecdsa-secp256k1-recoverable", "ecdsa-secp256k1-der"}
    ):
        raise InvalidSigningContextError("EVM signing contexts require an ECDSA scheme")
    payload_audience = _request_audience_from_requester(requester)
    request_id = _id("vrq")
    delivery_payload = dict(delivery or {})
    requester_payload = requester if isinstance(requester, dict) else {}
    _require_request_session_authority(
        conn,
        requester_payload.get("session_id") or delivery_payload.get("session_id"),
        context,
    )
    capture = _capture_protected_bitcoin_identity(row, signing_context, derivation=derivation) if vault_bitcoin.needs_ecdsa_preflight(signing_context) else None
    card = approval_card(
        conn,
        name,
        request_id=request_id,
        request_type="sign",
        command=delivery_payload.get("command") or f"sign:{scheme}",
        egress=delivery_payload.get("egress") or "signature",
        reason=delivery_payload.get("reason") or requester_payload.get("reason"),
        skill=delivery_payload.get("skill") or requester_payload.get("skill"),
        session_id=requester_payload.get("session_id") or delivery_payload.get("session_id"),
        grantable=False,
    )
    # A caller's delivery never supplies the signing input: only the validated one is stored.
    delivery_payload.pop("digest", None)
    delivery_payload.pop("message_hex", None)
    delivery_payload.pop("signing_key", None)
    delivery_payload.pop("operation_context", None)
    delivery_payload.pop("signature", None)
    delivery_payload.pop("derivation", None)
    delivery_payload.pop("signing_context", None)
    delivery_payload.update({"scheme": scheme, "card": card})
    if capture is not None:
        delivery_payload.update(capture)
    if derivation is not None:
        delivery_payload["derivation"] = dict(derivation)
        delivery_payload["signing_key"] = hd_signing_binding(row, derivation)
        account_meta = next(item for item in _hd_public_accounts(row) if item["account"] == derivation["account"])
        if derivation["chain"] == "bitcoin" and "address_type" in derivation:
            address_type = derivation.get("address_type", "p2tr")
            address_field = {"p2pkh": "btc_legacy", "p2wpkh": "btc_segwit", "p2tr": "btc_taproot"}[address_type]
            account_meta.update({"bitcoin_address_type": address_type, "bitcoin_address": account_meta[address_field],
                                 "bitcoin_path": vault_hd.bitcoin_paths(derivation["account"])[address_type]})
        card.update({"derivation": dict(derivation), "account": account_meta})
    if row.get("protection") == "protected" and scheme == vault_solana.SCHEME and row.get("signer_kind") != vault_hd.SIGNER_KIND:
        delivery_payload["signing_key"] = {
            "secret_id": row["id"], "public_key": vault_solana.require_public_key(signing_key),
        }
    if message_hex is None:
        delivery_payload["digest"] = digest
    else:
        delivery_payload["message_hex"] = message_hex
    # The checked context is the only copy: a caller's second spelling would reach the card and the history unread.
    delivery_payload.pop("signingContext", None)
    if signing_context is not None:
        delivery_payload["signing_context"] = signing_context
    stored_requester = _requester_with_authorization(conn, requester, context)
    conn.execute(
        vault_requests.insert().values(
            id=request_id,
            request_type="sign",
            secret_name=name,
            requester=json.dumps(stored_requester) if stored_requester is not None else None,
            delivery=json.dumps(delivery_payload),
            status="pending",
            message_id=message_id,
            created_at=_now(),
            expires_at=expires_at or _request_expiry(),
        )
    )
    audit_delivery = dict(delivery_payload)
    if capture is not None:
        audit_delivery = {
            **sign_audit_delivery(scheme, digest=digest, message_hex=message_hex), **capture,
            "bitcoin_address_type": signing_context["addressType"],
        }
    if message_hex is not None:
        # The request row keeps the exact message to settle; the audit trail names it by hash.
        del audit_delivery["message_hex"]
        audit_delivery.pop("signing_context", None)
        audit_delivery.update(sign_audit_delivery(scheme, digest=None, message_hex=message_hex))
    elif vault_arbitrary.is_arbitrary_or_message_context(signing_context):
        # Never copy raw arbitrary/message content bytes into the audit trail.
        audit_delivery.pop("signing_context", None)
    audit_delivery.update(vault_arbitrary.audit_fields_for_context(signing_context, protected=row.get("protection") == "protected"))
    audit(
        conn,
        "sign_requested",
        secret_name=name,
        requester=stored_requester,
        delivery=audit_delivery,
        request_id=request_id,
    )
    row = conn.execute(select(vault_requests).where(vault_requests.c.id == request_id)).mappings().one()
    return _request_row_payload(dict(row), conn=conn, audience=payload_audience)


@_secure_vault_write
def create_delete_request(
    conn: Connection,
    name: str,
    *,
    reason: str | None = None,
    requester: Any = None,
    message_id: str | None = None,
    user_context: Any = None,
    return_created: bool = False,
) -> dict[str, Any] | tuple[dict[str, Any], bool]:
    """Ask for deletion without accessing any secret value or unlock material."""
    context = resolve_resource_access_context(user_context)
    # Acquire SQLite's writer reservation before lookup/dedupe. A no-op write
    # serializes simultaneous asks with deletion without changing the envelope.
    conn.execute(
        vault_secrets.update().where(vault_secrets.c.name == name)
        .values(updated_at=vault_secrets.c.updated_at)
    )
    secret = _require_secret_resource_access(conn, _require_row(conn, name), context)
    vault_sources.require_local(secret)
    requester_payload = requester if isinstance(requester, dict) else {}
    session_id = requester_payload.get("session_id")
    _require_request_session_authority(conn, session_id, context)
    audience = _request_audience_from_requester(requester)
    pending_rows = conn.execute(
        select(vault_requests).where(
            vault_requests.c.request_type == "delete",
            vault_requests.c.secret_name == name,
            vault_requests.c.status == "pending",
        )
    ).mappings().all()
    for pending in pending_rows:
        existing, _ = _expire_request_if_due(conn, dict(pending))
        if existing["status"] == "pending":
            payload = _request_row_payload(existing, conn=conn, audience=audience)
            return (payload, False) if return_created else payload
    request_id = _id("vrq")
    card = {
        "card_type": "approval",
        "request_type": "delete",
        "secret_name": name,
        "kind": secret.get("kind"),
        "protection": secret.get("protection"),
        "description": _public_meta(secret.get("public_meta")).get("description"),
        "tags": _row_tags(secret),
        "session_id": session_id,
        "reason": reason,
        **_field_metadata(secret),
    }
    delivery = {"reason": reason, "card": card}
    stored_requester = _requester_with_authorization(conn, requester, context)
    conn.execute(
        vault_requests.insert().values(
            id=request_id,
            request_type="delete",
            secret_name=name,
            requester=json.dumps(stored_requester) if stored_requester is not None else None,
            delivery=json.dumps(delivery),
            status="pending",
            message_id=message_id,
            created_at=_now(),
            expires_at=_request_expiry(),
        )
    )
    audit(conn, "delete_requested", secret_name=name, requester=stored_requester, delivery=delivery, request_id=request_id)
    row = conn.execute(select(vault_requests).where(vault_requests.c.id == request_id)).mappings().one()
    payload = _request_row_payload(dict(row), conn=conn, audience=audience)
    return (payload, True) if return_created else payload


def approve_delete_request(
    conn: Connection,
    request_id: str,
    *,
    release_scopes: list[dict[str, str]] | None = None,
    user_context: Any = None,
) -> dict[str, Any]:
    """Atomically decide and delete; release collected avault scopes after commit."""
    row = _load_request_for_transition(
        conn,
        request_id,
        request_type="delete",
        allowed_statuses={"pending"},
        wrong_type_message="delete approval must target a delete request",
        wrong_status_message="delete request is not pending",
        expired_message="delete request has expired",
    )
    name = str(row["secret_name"])
    context = resolve_resource_access_context(user_context)
    _require_secret_resource_management(conn, _require_row(conn, name), context)
    claim = conn.execute(
        vault_requests.update()
        .where(vault_requests.c.id == request_id, vault_requests.c.status == "pending")
        .values(status="approved", decided_at=_now(), callback_status="pending")
    )
    if claim.rowcount != 1:
        raise InvalidRequestError("delete request is not pending")
    grant_rows = active_grant_rows_for_secret(conn, name)
    delete_secret(conn, name, user_context=context)
    scopes = agent_release_scopes_after_rows(conn, grant_rows)
    if release_scopes is not None:
        release_scopes.extend(scopes)
    updated = conn.execute(select(vault_requests).where(vault_requests.c.id == request_id)).mappings().one()
    return _request_row_payload(dict(updated), conn=conn, audience=REQUEST_AUDIENCE_AGENT)


def _signature_bytes(raw: str) -> bytes:
    try:
        return bytes.fromhex(raw)
    except ValueError as exc:
        raise InvalidRequestError("signature must be hex-encoded bytes") from exc


def _validate_signature_payload(scheme: str, signature: dict[str, Any]) -> None:
    if scheme not in SUPPORTED_SIGNATURE_SCHEMES:
        raise InvalidRequestError(f"unsupported signature scheme: {scheme}")
    if not isinstance(signature, dict):
        raise InvalidRequestError("signature payload must be an object")
    sig = signature.get("signature")
    if not isinstance(sig, str) or not sig:
        raise InvalidRequestError("signature payload requires a non-empty signature")
    sig_bytes = _signature_bytes(sig)
    recovery_id = signature.get("recovery_id")
    if scheme == "ecdsa-secp256k1-recoverable":
        if len(sig_bytes) != 64:
            raise InvalidRequestError("recoverable secp256k1 signatures must be 64 bytes")
        if type(recovery_id) is not int or recovery_id not in {0, 1, 2, 3}:
            raise InvalidRequestError("recoverable secp256k1 signatures require recovery_id 0..3")
        r = int.from_bytes(sig_bytes[:32], "big")
        s = int.from_bytes(sig_bytes[32:], "big")
        if not (1 <= r < 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141):
            raise InvalidRequestError("recoverable secp256k1 signatures have invalid r")
        if not (1 <= s <= 0x7FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF5D576E7357A4501DDFE92F46681B20A0):
            raise InvalidRequestError("recoverable secp256k1 signatures must use low-S")
        return
    if scheme == "ecdsa-secp256k1-der":
        if recovery_id is not None:
            raise InvalidRequestError("DER secp256k1 signatures must not include recovery_id")
        try:
            from cryptography.hazmat.primitives.asymmetric import utils

            r, s = utils.decode_dss_signature(sig_bytes)
        except (ValueError, TypeError) as exc:
            raise InvalidRequestError("DER secp256k1 signatures must be valid DER") from exc
        if not (1 <= r < 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141):
            raise InvalidRequestError("DER secp256k1 signatures have invalid r")
        if not (1 <= s <= 0x7FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF5D576E7357A4501DDFE92F46681B20A0):
            raise InvalidRequestError("DER secp256k1 signatures must use low-S")
        return
    if scheme in {"schnorr-secp256k1-bip340", "schnorr-secp256k1-bip341-keypath"}:
        if len(sig_bytes) != 64:
            raise InvalidRequestError("BIP340 Schnorr signatures must be 64 bytes")
        if recovery_id is not None:
            raise InvalidRequestError("BIP340 Schnorr signatures must not include recovery_id")
        r = int.from_bytes(sig_bytes[:32], "big")
        s = int.from_bytes(sig_bytes[32:], "big")
        if r >= 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F:
            raise InvalidRequestError("BIP340 Schnorr signatures have invalid r")
        if s >= 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141:
            raise InvalidRequestError("BIP340 Schnorr signatures have invalid s")
        return
    if scheme == vault_solana.SCHEME:
        if len(sig_bytes) != 64:
            raise InvalidRequestError("ed25519 signatures must be 64 bytes")
        if recovery_id is not None:
            raise InvalidRequestError("ed25519 signatures must not include recovery_id")
        return
    raise InvalidRequestError(f"unsupported signature scheme: {scheme}")

def _new_bitcoin_request_predicate():
    safe_delivery = case((func.json_valid(vault_requests.c.delivery), vault_requests.c.delivery), else_="{}")
    return or_(
        func.json_extract(safe_delivery, "$.signing_context.kind").in_(tuple(vault_bitcoin.ECDSA_CONTEXT_TYPES)),
        func.json_type(safe_delivery, "$.bitcoin_identity").is_not(None),
        func.json_type(safe_delivery, "$.bitcoin_cohort").is_not(None),
        func.json_extract(safe_delivery, "$.operation_context.release.signingContext.kind").in_(tuple(vault_bitcoin.ECDSA_CONTEXT_TYPES)),
    )


def complete_sign_request(
    conn: Connection, request_id: str, *, name: str, digest: str | None = None,
    scheme: str, signature: dict[str, Any], message_hex: str | None = None,
    signing_context: dict[str, Any] | None = None, requester: Any = None,
    browser_signed: bool = False, derivation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from storage.agent_session_rows import reserve_write_lock

    # Reserve before authoritative reads, after the browser/custody wait. Keep
    # both owners' caught-error atomicity in one completion savepoint.
    reserve_write_lock(conn)
    with conn.begin_nested():
        return _complete_sign_request(
            conn, request_id, name=name, digest=digest, scheme=scheme, signature=signature,
            message_hex=message_hex, signing_context=signing_context, requester=requester,
            browser_signed=browser_signed, derivation=derivation,
        )


def _complete_sign_request(
    conn: Connection,
    request_id: str,
    *,
    name: str,
    digest: str | None = None,
    scheme: str,
    signature: dict[str, Any],
    message_hex: str | None = None,
    signing_context: dict[str, Any] | None = None,
    requester: Any = None,
    browser_signed: bool = False,
    derivation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    row_dict = _load_request_for_transition(
        conn,
        request_id,
        request_type="sign",
        allowed_statuses={"pending", "signing"},
        wrong_type_message="signature completion must target a sign request",
        wrong_status_message="sign request is not pending",
        expired_message="sign request has expired",
    )
    if row_dict.get("secret_name") != name:
        raise InvalidRequestError("signature secret does not match the sign request")
    _, delivery = _request_json_payloads(row_dict)
    delivery_payload = delivery if isinstance(delivery, dict) else {}
    secret = _require_row(conn, name)
    protected_hd = secret.get("protection") == "protected" and secret.get("signer_kind") == vault_hd.SIGNER_KIND
    if protected_hd:
        if row_dict["status"] != "pending" or delivery_payload.get("derivation") is None or derivation is None:
            raise InvalidRequestError("protected HD completion requires its pending selected request")
    elif derivation is not None and row_dict["status"] != "signing":
        raise InvalidRequestError("HD signing must be claimed before completion")
    _require_matching_sign_request(
        delivery_payload,
        scheme=scheme,
        digest=digest,
        message_hex=message_hex,
        signing_context=signing_context,
        derivation=derivation,
    )
    new_bitcoin = _is_new_bitcoin_delivery(delivery_payload)
    if new_bitcoin:
        _require_current_protected_bitcoin_identity(conn, row_dict, delivery_payload, require_release=True)
    _validate_persisted_signing_context(conn, name, delivery_payload, require_snapshot=protected_hd)
    if new_bitcoin:
        try:
            validated = vault_bitcoin.validate_ecdsa_context(
                delivery_payload["signing_context"], expected_digest=delivery_payload["digest"],
                public_key=delivery_payload["signing_key"]["public_key"],
                return_scripts=protected_hd_bitcoin_return_scripts(secret, derivation),
            )
            signature = vault_bitcoin.verify_ecdsa_result(validated, signature).signature
        except vault_bitcoin.BitcoinContextError as exc:
            raise InvalidRequestError(str(exc)) from exc
    else:
        _validate_signature_payload(scheme, signature)
    if protected_hd:
        operation = delivery_payload["operation_context"]
        if operation.get("requestId") != request_id:
            raise InvalidRequestError("protected HD signed snapshot targets a different request")
        try:
            vault_protected_hd.verify_signature(
                _row_signing_public_key(secret, derivation=derivation, scheme=scheme, signing_context=delivery_payload.get("signing_context")),
                derivation,
                digest=delivery_payload.get("digest"),
                message_hex=delivery_payload.get("message_hex"),
                signature=signature,
                scheme=scheme,
            )
        except ValueError as exc:
            raise InvalidRequestError(str(exc)) from exc
    if secret.get("protection") == "protected" and scheme == vault_solana.SCHEME and not protected_hd:
        try:
            vault_solana.verify_signature(
                delivery_payload["signing_key"]["public_key"],
                delivery_payload["message_hex"],
                signature.get("signature"),
            )
        except vault_solana.SolanaSigningError as exc:
            raise InvalidRequestError(str(exc)) from exc
    completed_delivery = dict(delivery_payload)
    completed_delivery["signature"] = signature
    claim = conn.execute(
        vault_requests.update()
        .where(vault_requests.c.id == request_id, vault_requests.c.request_type == "sign", vault_requests.c.status == row_dict["status"])
        .values(status="approved", decided_at=_now(), delivery=json.dumps(completed_delivery), callback_status="pending")
    )
    if claim.rowcount != 1:
        raise InvalidRequestError("sign request is not pending")
    record_signing_use(
        conn,
        name,
        requester=_request_json_payloads(row_dict)[0] if new_bitcoin or derivation is not None else requester,
        delivery={
            **sign_audit_delivery(scheme, digest=digest, message_hex=message_hex),
            **vault_arbitrary.audit_fields_for_context(
                delivery_payload.get("signing_context"), protected=secret.get("protection") == "protected"),
            "browser_signed": bool(browser_signed),
        },
        request_id=request_id,
        derivation=derivation,
        signing_binding=delivery_payload.get("signing_key") if derivation is not None else None,
    )
    updated = conn.execute(select(vault_requests).where(vault_requests.c.id == request_id)).mappings().one()
    return _request_row_payload(dict(updated), conn=conn, audience=REQUEST_AUDIENCE_AGENT)


def get_request(
    conn: Connection,
    request_id: str,
    *,
    audience: str | None = REQUEST_AUDIENCE_UI,
    user_context: Any = None,
) -> dict[str, Any]:
    row_dict = _load_request_row(conn, request_id)
    _require_request_secret_access(conn, row_dict, user_context=user_context)
    room = None
    if audience == REQUEST_AUDIENCE_UI:
        requester, _ = _request_json_payloads(row_dict)
        topic = requester.get("topic") if isinstance(requester, dict) else None
        room = _request_room(conn, _request_session_id(row_dict), topic, user_context)
    return _request_row_payload(row_dict, conn=conn, audience=audience, room=room, user_context=user_context)


def set_request_operation_context(
    conn: Connection,
    request_id: str,
    operation_context: dict[str, Any],
    *,
    audience: str | None = REQUEST_AUDIENCE_UI,
) -> dict[str, Any]:
    row_dict = _load_request_row(conn, request_id)
    _, delivery = _request_json_payloads(row_dict)
    delivery_payload = dict(delivery) if isinstance(delivery, dict) else {}
    delivery_payload["operation_context"] = operation_context
    card = delivery_payload.get("card")
    if _is_new_bitcoin_delivery(delivery_payload):
        _require_current_protected_bitcoin_identity(conn, row_dict, delivery_payload, require_release=True)
    elif isinstance(card, dict):
        next_card = dict(card)
        next_card["operation_context"] = operation_context
        delivery_payload["card"] = next_card
    conn.execute(
        vault_requests.update()
        .where(vault_requests.c.id == request_id)
        .values(delivery=json.dumps(delivery_payload))
    )
    updated = conn.execute(select(vault_requests).where(vault_requests.c.id == request_id)).mappings().one()
    return _request_row_payload(dict(updated), conn=conn, audience=audience)


def _agent_binding_record_item_names(record: dict[str, Any]) -> set[str]:
    items = record.get("items")
    if not isinstance(items, list):
        return set()
    return {str(item.get("name") or "") for item in items if isinstance(item, dict) and item.get("name")}


def _agent_binding_record_superseded(existing_record: dict[str, Any], new_record: dict[str, Any]) -> bool:
    existing_names = _agent_binding_record_item_names(existing_record)
    new_names = _agent_binding_record_item_names(new_record)
    if not existing_names or not new_names:
        return False
    existing_grant_id = str(existing_record.get("grant_id") or "")
    new_grant_id = str(new_record.get("grant_id") or "")
    if existing_grant_id and new_grant_id and existing_grant_id != new_grant_id:
        return False
    return existing_names.issubset(new_names)


def _agent_binding_approval_record_cap(row_dict: dict[str, Any], new_record: dict[str, Any]) -> int:
    _, delivery = _request_json_payloads(row_dict)
    delivery_payload = delivery if isinstance(delivery, dict) else {}
    card = delivery_payload.get("card") if isinstance(delivery_payload.get("card"), dict) else {}
    grant_options = card.get("grant_options") if isinstance(card, dict) else []
    member_count = 0
    if isinstance(grant_options, list):
        for option in grant_options:
            if not isinstance(option, dict):
                continue
            members = option.get("member_snapshot")
            if isinstance(members, list):
                member_count = max(member_count, len([name for name in members if isinstance(name, str) and name]))
            member_fields = option.get("member_fields")
            if isinstance(member_fields, list):
                member_count = max(
                    member_count,
                    sum(len(secret_record_names(meta)) for meta in member_fields if isinstance(meta, dict)),
                )
    return max(1, member_count, len(_agent_binding_record_item_names(new_record)))


def record_request_agent_binding_approvals(
    conn: Connection,
    request_id: str,
    record: dict[str, Any],
    *,
    max_records: int | None = None,
) -> dict[str, Any]:
    if not isinstance(record, dict):
        raise InvalidRequestError("agent binding approval record must be an object")
    row_dict = _load_request_row(conn, request_id)
    _, delivery = _request_json_payloads(row_dict)
    delivery_payload = dict(delivery) if isinstance(delivery, dict) else {}
    records = delivery_payload.get("agent_binding_approvals")
    if not isinstance(records, list):
        records = []
    records = [
        existing
        for existing in records
        if isinstance(existing, dict) and not _agent_binding_record_superseded(existing, record)
    ]
    records.append(record)
    if max_records is not None:
        records = records[-max(1, max_records) :]
    else:
        records = records[-_agent_binding_approval_record_cap(row_dict, record) :]
    delivery_payload["agent_binding_approvals"] = records
    conn.execute(
        vault_requests.update()
        .where(vault_requests.c.id == request_id)
        .values(delivery=json.dumps(delivery_payload))
    )
    updated = conn.execute(select(vault_requests).where(vault_requests.c.id == request_id)).mappings().one()
    return _request_row_payload(dict(updated), conn=conn, audience=REQUEST_AUDIENCE_AGENT)


def claim_sign_request(
    conn: Connection,
    request_id: str,
    *,
    name: str,
    digest: str | None = None,
    scheme: str,
    message_hex: str | None = None,
    derivation: dict[str, Any] | None = None,
    signing_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    row_dict = _load_request_for_transition(
        conn,
        request_id,
        request_type="sign",
        allowed_statuses={"pending"},
        wrong_type_message="signature completion must target a sign request",
        wrong_status_message="sign request is not pending",
        expired_message="sign request has expired",
    )
    if row_dict.get("secret_name") != name:
        raise InvalidRequestError("signature secret does not match the sign request")
    _, delivery = _request_json_payloads(row_dict)
    delivery_payload = delivery if isinstance(delivery, dict) else {}
    if _is_new_bitcoin_delivery(delivery_payload):
        raise InvalidRequestError("protected Bitcoin signing requires browser completion, not a headless claim")
    _require_matching_sign_request(
        delivery_payload, scheme=scheme, digest=digest, message_hex=message_hex,
        derivation=derivation, signing_context=signing_context,
    )
    _validate_persisted_signing_context(conn, name, delivery_payload)
    claim = conn.execute(
        vault_requests.update()
        .where(vault_requests.c.id == request_id, vault_requests.c.request_type == "sign", vault_requests.c.status == "pending")
        .values(status="signing", decided_at=_now())
    )
    if claim.rowcount != 1:
        raise InvalidRequestError("sign request is not pending")
    updated = conn.execute(select(vault_requests).where(vault_requests.c.id == request_id)).mappings().one()
    return _request_row_payload(dict(updated), conn=conn, audience=REQUEST_AUDIENCE_AGENT)


def release_sign_request_claim(conn: Connection, request_id: str) -> dict[str, Any]:
    """Return a claimed sign request to pending because avault signed nothing.

    Only for a failure before signing that the user can fix and approve again,
    such as avault's one-time Keychain authorization: the claim existed to stop
    a second signature, and there was no first one.
    """
    result = conn.execute(
        vault_requests.update()
        .where(vault_requests.c.id == request_id, vault_requests.c.request_type == "sign", vault_requests.c.status == "signing")
        .values(status="pending", decided_at=None)
    )
    if result.rowcount != 1:
        raise InvalidRequestError("sign request is not signing")
    updated = conn.execute(select(vault_requests).where(vault_requests.c.id == request_id)).mappings().one()
    return _request_row_payload(dict(updated), conn=conn, audience=REQUEST_AUDIENCE_AGENT)


def fail_sign_request(conn: Connection, request_id: str, *, reason: str | None = None) -> dict[str, Any]:
    row_dict = _load_request_for_transition(
        conn,
        request_id,
        request_type="sign",
        allowed_statuses={"signing"},
        wrong_type_message="signature completion must target a sign request",
        wrong_status_message="sign request is not signing",
        expired_message="sign request has expired",
    )
    _, delivery = _request_json_payloads(row_dict)
    delivery_payload = dict(delivery) if isinstance(delivery, dict) else {}
    failure_payload: dict[str, Any] = {"request_type": "sign"}
    if reason:
        failure_payload["reason"] = reason
    delivery_payload["failure"] = failure_payload
    result = conn.execute(
        vault_requests.update()
        .where(vault_requests.c.id == request_id, vault_requests.c.status == "signing")
        .values(status="failed", decided_at=_now(), delivery=json.dumps(delivery_payload), callback_status="pending")
    )
    if result.rowcount != 1:
        raise InvalidRequestError("sign request is not signing")
    audit(
        conn,
        "request-failed",
        secret_name=row_dict.get("secret_name"),
        delivery=failure_payload,
        request_id=request_id,
    )
    updated = conn.execute(select(vault_requests).where(vault_requests.c.id == request_id)).mappings().one()
    return _request_row_payload(dict(updated), conn=conn, audience=REQUEST_AUDIENCE_AGENT)


def resolve_new_bitcoin_completion_context(conn: Connection, request_id: str) -> dict[str, Any] | None:
    """Omission compatibility for NEW kinds only, from the exact saved request."""
    is_new = conn.execute(select(_new_bitcoin_request_predicate()).where(vault_requests.c.id == request_id)).scalar_one_or_none()
    if not is_new:
        return None
    request = get_request(conn, request_id, audience=REQUEST_AUDIENCE_AGENT)
    delivery = request.get("delivery")
    if not _is_new_bitcoin_delivery(delivery) or type(delivery.get("signing_context")) is not dict:
        raise InvalidRequestError("protected Bitcoin request is missing its typed signing context")
    return delivery["signing_context"]


def validate_sign_request(
    conn: Connection,
    request_id: str,
    *,
    name: str,
    digest: str | None = None,
    scheme: str,
    message_hex: str | None = None,
    signing_context: dict[str, Any] | None = None,
    derivation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    row_dict = _load_request_for_transition(
        conn,
        request_id,
        request_type="sign",
        allowed_statuses={"pending"},
        wrong_type_message="signature completion must target a sign request",
        wrong_status_message="sign request is not pending",
        expired_message="sign request has expired",
    )
    if row_dict.get("secret_name") != name:
        raise InvalidRequestError("signature secret does not match the sign request")
    _, delivery = _request_json_payloads(row_dict)
    delivery_payload = delivery if isinstance(delivery, dict) else {}
    _require_matching_sign_request(
        delivery_payload, scheme=scheme, digest=digest, message_hex=message_hex, signing_context=signing_context,
        derivation=derivation,
    )
    _validate_persisted_signing_context(conn, name, delivery_payload)
    return _request_row_payload(row_dict, conn=conn, audience=REQUEST_AUDIENCE_AGENT)


def deny_request(
    conn: Connection,
    request_id: str,
    *,
    requester: Any = None,
    reason: str | None = None,
    user_context: Any = None,
) -> dict[str, Any]:
    request_row = _load_request_row(conn, request_id)
    _require_request_secret_access(conn, request_row, user_context=user_context, management=True)
    row_dict = _load_request_for_transition(
        conn,
        request_id,
        request_type=None,
        allowed_statuses={"pending"},
        wrong_type_message="request is invalid",
        wrong_status_message="request is not pending",
        expired_message="request has expired",
    )
    decided_at = _now()
    result = conn.execute(
        vault_requests.update()
        .where(vault_requests.c.id == request_id, vault_requests.c.status == "pending")
        .values(status="denied", decided_at=decided_at, callback_status="pending")
    )
    if result.rowcount != 1:
        raise InvalidRequestError("request is not pending")
    delivery: dict[str, Any] = {"request_type": row_dict.get("request_type")}
    if reason:
        delivery["reason"] = reason
    audit(
        conn,
        "request-denied",
        secret_name=row_dict.get("secret_name"),
        requester=requester,
        delivery=delivery,
        request_id=request_id,
    )
    updated = conn.execute(select(vault_requests).where(vault_requests.c.id == request_id)).mappings().one()
    return _request_row_payload(dict(updated), conn=conn, audience=REQUEST_AUDIENCE_AGENT)


def _safe_request_json(column):
    return case((func.json_valid(column), column), else_="{}")


def _new_bitcoin_list_predicate():
    # Only the TWO new kinds change list shape; unknown/old kinds stay full.
    return and_(
        vault_requests.c.request_type == "sign",
        func.json_extract(_safe_request_json(vault_requests.c.delivery), "$.signing_context.kind").in_(tuple(vault_bitcoin.ECDSA_CONTEXT_TYPES)),
    )


def _request_collection_columns():
    new_bitcoin = _new_bitcoin_list_predicate()
    columns = [column for column in vault_requests.c if column.name not in {"requester", "delivery"}]
    columns.extend([
        case((new_bitcoin, None), else_=vault_requests.c.requester).label("requester"),
        case((new_bitcoin, None), else_=vault_requests.c.delivery).label("delivery"),
        new_bitcoin.label("_bitcoin_summary"),
        case((new_bitcoin, func.json_extract(_safe_request_json(vault_requests.c.delivery), "$.signing_key.secret_id")), else_=None).label("_saved_secret_id"),
        # Display-only capture: do not hydrate the card or consult live metadata.
        case((and_(new_bitcoin, func.json_extract(_safe_request_json(vault_requests.c.delivery), "$.bitcoin_identity.protection") == "protected"),
              "protected"), else_=None).label("_summary_protection"),
    ])
    columns.append(func.json_extract(_safe_request_json(vault_requests.c.requester), "$.topic").label("_topic"))
    for label, column, path in (
        ("requester", vault_requests.c.requester, "$.session_id"),
        ("delivery", vault_requests.c.delivery, "$.session_id"),
        ("card", vault_requests.c.delivery, "$.card.session_id"),
    ):
        safe = _safe_request_json(column)
        columns.extend([
            case((new_bitcoin, func.json_type(safe, path)), else_=None).label(f"_session_{label}_type"),
            case((new_bitcoin, func.json_quote(func.json_extract(safe, path))), else_=None).label(f"_session_{label}_json"),
        ])
    return columns


def _summary_request_session_id(row: dict[str, Any]) -> str | None:
    # Reproduce existing Python truthiness/str and requester -> delivery -> card
    # precedence, even for legacy descriptive non-string session identifiers.
    for label in ("requester", "delivery", "card"):
        kind = row[f"_session_{label}_type"]
        if kind is None:
            continue
        if kind in {"true", "false"}:
            value = kind == "true"
        else:
            value = json.loads(row[f"_session_{label}_json"])
        if value:
            return str(value)
    return None


def _require_summary_secret_access(conn: Connection, row: dict[str, Any], context: Any) -> None:
    from storage import resource_access_service

    saved_id = row.get("_saved_secret_id")
    current_id = conn.execute(select(vault_secrets.c.id).where(vault_secrets.c.name == row.get("secret_name"))).scalar_one_or_none()
    if type(saved_id) is not str or saved_id != current_id or not resource_access_service.can_use_resource(
        context, "vault_secret", saved_id, connection=conn,
    ):
        raise VaultSecretAccessError("Vault secret access is not permitted.")


def _new_bitcoin_request_summary(row: dict[str, Any]) -> dict[str, Any]:
    summary = {
        "id": row["id"], "request_type": "sign", "status": row["status"],
        "created_at": row["created_at"], "decided_at": row.get("decided_at"), "expires_at": row.get("expires_at"),
        "secret_name": row.get("secret_name"), "protection": row.get("_summary_protection"),
        "requester": None, "delivery": None,
        "message_id": None, "card": None, "session": None,
    }
    if row.get('_raised_by_session_id'):
        summary['raised_by_session_id'] = row['_raised_by_session_id']
    encoded = json.dumps(summary, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(encoded) > 1024 and summary["secret_name"] is not None:
        # Legal names have no global length cap. Keep the whole name or the
        # existing generic fallback, never a truncated name or a dropped row.
        summary["secret_name"] = None
        encoded = json.dumps(summary, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(encoded) > 1024:
        # Invalid generated identifiers/times still fail rather than changing
        # collection count semantics to repair a bad producer/serializer.
        raise InvalidRequestError("new Bitcoin summary exceeds its 1,024-byte bound")
    return summary


def list_requests(
    conn: Connection,
    *,
    status: str | None = "pending",
    request_type: str | None = None,
    limit: int = 100,
    session: str | None = None,
    user_context: Any = None,
) -> list[dict[str, Any]]:
    _expire_pending_requests(conn)
    context = resolve_resource_access_context(user_context)
    query = select(*_request_collection_columns()).order_by(vault_requests.c.created_at.desc(), vault_requests.c.id.desc())
    if status is not None:
        query = query.where(vault_requests.c.status == status)
    if request_type == "provision":
        query = query.where(vault_requests.c.request_type.in_(_PROVISION_TYPES))
    elif request_type is not None:
        query = query.where(vault_requests.c.request_type == request_type)
    # Preserve BOTH original count branches, including SQL negative LIMIT versus
    # Python negative slicing. Retaining metadata never retains NEW proof blobs.
    has_full_runtime_access = context.has_role("member")
    requires_post_filter = session is not None or not has_full_runtime_access
    if not requires_post_filter:
        query = query.limit(limit)
    if status == 'pending' and session and has_full_runtime_access:
        from storage import context_visibility, inbox_questions

        # What a background Agent asks for also shows in the chat above it that the user writes in.
        # Only the Session-filtered pending read offers a second destination.
        # No proof, requester or delivery object is needed to follow its Run.
        run = func.json_extract(_safe_request_json(vault_requests.c.requester), '$.run_id')
        query = query.add_columns(case((func.typeof(run) == 'text', run)).label('_run_id'))
        with context_visibility.scope(conn) as mask:
            destination = inbox_questions.vault_destination(conn, context, mask)
            return _request_list(conn, query, context, session, limit, destination)
    return _request_list(conn, query, context, session, limit)


def _request_list(conn, query, context, session, limit, destination=None):
    has_full_runtime_access = context.has_role('member')
    rows = []
    for batch in conn.execute(query).mappings().partitions(128):
        for raw in batch:
            row = dict(raw)
            new_bitcoin = bool(row["_bitcoin_summary"])
            session_id = _summary_request_session_id(row) if new_bitcoin else _request_session_id(row)
            row["_room"] = _request_room(conn, session_id, row["_topic"], context)
            if session is not None:
                if row["_room"] != session:
                    if not destination or not session_id or len(session_id) > 128:
                        continue
                    if destination(session_id, row['_run_id']) != session:
                        continue
                    row['_raised_by_session_id'] = session_id
            if not has_full_runtime_access:
                try:
                    if new_bitcoin:
                        _require_summary_secret_access(conn, row, context)
                    else:
                        _require_request_secret_access(conn, row, user_context=context)
                except VaultSecretAccessError:
                    continue
            rows.append(row)
    if session is not None or not has_full_runtime_access:
        rows = rows[:limit]
    requests = []
    for row in rows:
        if row['_bitcoin_summary']:
            requests.append(_new_bitcoin_request_summary(row))
        else:
            payload = _request_row_payload(row, conn=conn, audience=REQUEST_AUDIENCE_UI, room=row["_room"], user_context=context)
            if '_raised_by_session_id' in row:
                payload['raised_by_session_id'] = row['_raised_by_session_id']
                payload['from_elsewhere'] = True
            requests.append(payload)
    return requests


def resolve_pending_provision_request_by_name(
    conn: Connection,
    name: str,
    *,
    user_context: Any = None,
) -> tuple[dict[str, Any] | None, bool]:
    _expire_pending_requests(conn)
    rows = list(
        conn.execute(
            select(vault_requests)
            .where(
                vault_requests.c.status == "pending",
                vault_requests.c.request_type.in_(_PROVISION_TYPES),
                vault_requests.c.secret_name == name,
            )
            .order_by(vault_requests.c.created_at.desc(), vault_requests.c.id.desc())
            .limit(2)
        ).mappings()
    )
    row_dicts = [dict(row) for row in rows]
    for row in row_dicts:
        _require_request_secret_access(conn, row, user_context=user_context)
    if len(row_dicts) == 1:
        return _request_row_payload(row_dicts[0], conn=conn, audience=REQUEST_AUDIENCE_UI, user_context=user_context), False
    return None, len(rows) > 1


def find_pending_provision_request(conn: Connection, name: str) -> dict[str, Any] | None:
    request, _ambiguous = resolve_pending_provision_request_by_name(conn, name)
    return request


def get_pending_provision_request(
    conn: Connection,
    request_id: str,
    *,
    user_context: Any = None,
) -> dict[str, Any] | None:
    _expire_pending_requests(conn)
    row = (
        conn.execute(
            select(vault_requests)
            .where(
                vault_requests.c.id == request_id,
                vault_requests.c.status == "pending",
                vault_requests.c.request_type.in_(_PROVISION_TYPES),
            )
            .limit(1)
        )
        .mappings()
        .first()
    )
    if row is None:
        return None
    row_dict = dict(row)
    _require_request_secret_access(conn, row_dict, user_context=user_context)
    return _request_row_payload(row_dict, conn=conn, audience=REQUEST_AUDIENCE_UI, user_context=user_context)


def _expire_grant_rows(
    conn: Connection,
    rows: list[dict[str, Any]],
    *,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
    reason: str = "grant-expired",
) -> int:
    now = _now()
    expired = 0
    for row in rows:
        conn.execute(
            vault_grants.update()
            .where(vault_grants.c.id == row["id"], vault_grants.c.status.in_(ACTIVE_GRANT_STATES))
            .values(status="expired", revoked_at=now, agent_ready=0, agent_ready_at=None)
        )
        cache.drop(row["id"])
        audit(conn, reason, grant_id=row["id"], delivery={"grant_id": row["id"]})
        expired += 1
    return expired


def _expire_active_grants_for_secret(
    conn: Connection,
    secret_name: str,
    *,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
    reason: str = "grant-expired",
) -> int:
    rows = active_grant_rows_for_secret(conn, secret_name)
    return _expire_grant_rows(conn, rows, cache=cache, reason=reason)


def active_grant_rows_for_secret(conn: Connection, secret_name: str) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in conn.execute(select(vault_grants).where(vault_grants.c.status.in_(ACTIVE_GRANT_STATES))).mappings()
        if secret_name in (_loads(row.get("member_snapshot")) or [])
    ]


def active_grant_scopes_for_secret(conn: Connection, secret_name: str) -> list[dict[str, str]]:
    return _unique_grant_release_refs(active_grant_rows_for_secret(conn, secret_name))


def active_grant_scopes_for_session(conn: Connection, session_id: str) -> list[dict[str, str]]:
    rows = [
        dict(row)
        for row in conn.execute(
            select(vault_grants).where(vault_grants.c.status.in_(ACTIVE_GRANT_STATES), vault_grants.c.session_id == session_id)
        ).mappings()
    ]
    return _unique_grant_release_refs(rows)


def agent_release_scopes_after_rows(
    conn: Connection,
    rows: list[dict[str, Any]],
    *,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
) -> list[dict[str, str]]:
    """Return resident-agent grant ids that must be dropped after rows stop being active."""

    now = _now()
    expired_rows = [
        dict(row)
        for row in conn.execute(
            select(vault_grants).where(vault_grants.c.status.in_(ACTIVE_GRANT_STATES), vault_grants.c.expires_at <= now)
        ).mappings()
    ]
    if expired_rows:
        _expire_grant_rows(conn, expired_rows, cache=cache)
    rows = [*rows, *expired_rows]
    rows = [dict(row) for row in rows if grant_row_has_resident_agent_ready(dict(row))]
    if not rows:
        return []
    release_refs: list[dict[str, str]] = []
    for row in rows:
        grant_id = str(row.get("id") or "")
        if not grant_id:
            continue
        cache.drop(grant_id)
        _clear_grant_agent_ready(conn, grant_id)
        release_refs.append({"grant_id": grant_id})
    return release_refs


def expire_grant(
    conn: Connection,
    grant_id: str,
    *,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
    reason: str = "grant-expired",
) -> dict[str, Any]:
    row = conn.execute(select(vault_grants).where(vault_grants.c.id == grant_id)).mappings().first()
    if row is None:
        raise GrantNotFoundError(grant_id)
    row_dict = dict(row)
    if row_dict.get("status") in ACTIVE_GRANT_STATES:
        _expire_grant_rows(conn, [row_dict], cache=cache, reason=reason)
        row_dict = dict(conn.execute(select(vault_grants).where(vault_grants.c.id == grant_id)).mappings().one())
    return _grant_payload(conn, row_dict, cache=cache)


def _expire_pending_requests_for_secret(
    conn: Connection,
    secret_name: str,
    *,
    reason: str = "request-expired",
) -> int:
    changed_members = {secret_name}
    rows = [
        dict(row)
        for row in conn.execute(
            select(vault_requests).where(
                vault_requests.c.status == "pending",
                vault_requests.c.request_type.in_(("access", "sign")),
            )
        ).mappings()
        if row.get("secret_name") == secret_name or _request_covers_any_member(dict(row), changed_members)
    ]
    if not rows:
        return 0
    return _expire_pending_request_rows(conn, rows, reason=reason, delivery_extra={"changed_secret": secret_name})


def retire_legacy_provision_requests(conn: Connection) -> None:
    """Upgrade cleanup, not a timeout: never resume the owners of these requests."""
    pending = conn.execute(select(vault_requests).where(
        vault_requests.c.request_type == "provision", vault_requests.c.status == "pending",
    )).mappings().all()
    for row in pending:
        if row["expires_at"] is not None:
            owner = _request_session_id(dict(row))
            if not owner or conn.execute(select(agent_sessions.c.status).where(
                agent_sessions.c.id == owner,
            )).scalar_one_or_none() != "archived":
                continue
        _expire_pending_request_rows(conn, [dict(row)], reason="request-expired-upgrade", callback_status="skipped")


def expire_session_requests(conn: Connection, session_id: str, *, reason: str = "request-expired-session-archived") -> int:
    pending = select(vault_requests.c.id, vault_requests.c.requester, vault_requests.c.delivery).where(vault_requests.c.callback_status == "pending")
    ids = [row.id for row in conn.execute(pending) if _request_session_id(dict(row._mapping)) == session_id]
    if ids:
        conn.execute(vault_requests.update().where(vault_requests.c.id.in_(ids)).values(callback_status="skipped"))
    rows = [
        dict(row)
        for row in conn.execute(
            select(vault_requests).where(
                vault_requests.c.status == "pending",
                vault_requests.c.request_type.in_(("access", "sign", "delete", *_PROVISION_TYPES)),
            )
        ).mappings()
        if _request_session_id(dict(row)) == session_id
    ]
    if not rows:
        return 0
    return _expire_pending_request_rows(conn, rows, reason=reason, delivery_extra={"session_id": session_id}, callback_status="skipped")


def expire_grants(conn: Connection, *, cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE) -> int:
    now = _now()
    rows = [
        dict(row)
        for row in conn.execute(
            select(vault_grants).where(vault_grants.c.status.in_(ACTIVE_GRANT_STATES), vault_grants.c.expires_at <= now)
        ).mappings()
    ]
    return _expire_grant_rows(conn, rows, cache=cache)


def _validate_access_request_for_grant(
    conn: Connection,
    request_id: str,
    *,
    session_id: str | None,
    inherit_request_session: bool,
    live_members: list[str],
    source_selector: dict[str, Any],
    purpose: str,
) -> GrantApproval:
    row_dict = _load_request_for_transition(
        conn,
        request_id,
        request_type="access",
        allowed_statuses={"pending"},
        wrong_type_message="grant approval must complete an access request",
        wrong_status_message="grant approval request is not pending",
        expired_message="grant approval request has expired",
    )
    requested_session_id = _request_session_id(row_dict)
    effective_session_id = requested_session_id if session_id is None and inherit_request_session else session_id
    option = _request_grant_option(row_dict)
    if option.one_shot and requested_session_id:
        effective_session_id = requested_session_id
    if requested_session_id and effective_session_id and requested_session_id != effective_session_id:
        raise InvalidRequestError("grant session does not match the approval request")
    if option.purpose != purpose:
        raise InvalidRequestError("grant purpose does not match the approval request")
    if option.source_selector != _source_selector_payload(source_selector):
        raise InvalidRequestError("grant source selector does not match the approval request")
    if set(option.members) != set(live_members):
        raise InvalidRequestError("grant approval snapshot has stale members")
    card = _request_card(row_dict)
    raw_options = card.get("grant_options") if isinstance(card, dict) else None
    raw_option = raw_options[0] if isinstance(raw_options, list) and raw_options and isinstance(raw_options[0], dict) else {}
    versions = raw_option.get("member_versions")
    if not isinstance(versions, list):
        raise InvalidRequestError("grant approval snapshot is stale")
    versions_by_name = {
        item.get("name"): item
        for item in versions
        if isinstance(item, dict) and isinstance(item.get("name"), str)
    }
    if set(versions_by_name) != set(option.members):
        raise InvalidRequestError("grant approval snapshot is stale")
    current_rows = {
        current["name"]: dict(current)
        for current in conn.execute(select(vault_secrets).where(vault_secrets.c.name.in_(option.members))).mappings()
    }
    for member_name in option.members:
        current = current_rows.get(member_name)
        if current is None or member_name not in live_members:
            raise InvalidRequestError("grant approval snapshot has stale members")
        if not _member_version_matches(current, versions_by_name[member_name]):
            raise InvalidRequestError("grant approval snapshot has stale members")
    return GrantApproval(
        grant_id=option.grant_id,
        members=option.members,
        session_id=effective_session_id,
        source_selector=option.source_selector,
        purpose=option.purpose,
        one_shot=option.one_shot,
        ttl_cap_seconds=option.ttl_cap_seconds,
    )


def _approve_sibling_access_requests_for_grant(
    conn: Connection,
    *,
    request_id: str,
    grant_id: str | None = None,
    members: list[str],
    session_id: str | None,
    purpose: str,
    decided_at: str,
) -> int:
    if not members:
        return 0
    target_session_id = session_id
    if not target_session_id:
        approval_row = conn.execute(select(vault_requests).where(vault_requests.c.id == request_id)).mappings().first()
        target_session_id = _request_session_id(dict(approval_row)) if approval_row else None
    if not target_session_id:
        return 0
    member_set = {str(name) for name in members if str(name)}

    def _same_purpose_subset(row: dict[str, Any]) -> bool:
        try:
            option = _request_grant_option(row)
        except InvalidRequestError:
            return False
        return option.purpose == purpose and _request_members_are_subset(row, member_set)

    rows = [
        dict(row)
        for row in conn.execute(
            select(vault_requests).where(
                vault_requests.c.id != request_id,
                vault_requests.c.request_type == "access",
                vault_requests.c.status == "pending",
            )
        ).mappings()
        if _request_session_id(dict(row)) == target_session_id and _same_purpose_subset(dict(row))
    ]
    approved = 0
    now_dt = datetime.now(timezone.utc)
    for row in rows:
        expires_at = _parse_iso_datetime(row.get("expires_at"))
        if expires_at is not None and expires_at <= now_dt:
            _expire_pending_request_rows(
                conn,
                [row],
                delivery_extra={"session_id": target_session_id},
            )
            continue
        result = conn.execute(
            vault_requests.update()
            .where(vault_requests.c.id == row["id"], vault_requests.c.status == "pending")
            .values(status="approved", decided_at=decided_at, callback_status="pending")
        )
        if result.rowcount != 1:
            continue
        audit(
            conn,
            "request-approved-by-grant",
            secret_name=row.get("secret_name"),
            delivery={"request_type": "access", "session_id": target_session_id},
            request_id=row["id"],
            grant_id=grant_id,
        )
        approved += 1
    return approved


def restore_access_request_after_failed_grant(
    conn: Connection,
    *,
    request_id: str,
    member_names: list[str] | set[str] | tuple[str, ...],
    session_id: str | None,
) -> int:
    """Make a protected grant approval retryable after resident-agent relay fails."""

    members = {str(name) for name in member_names if str(name)}
    if not request_id or not members:
        return 0
    approval_row = conn.execute(select(vault_requests).where(vault_requests.c.id == request_id)).mappings().first()
    if approval_row is None or approval_row.get("status") != "approved":
        return 0
    decided_at = approval_row.get("decided_at")
    target_session_id = session_id or _request_session_id(dict(approval_row))
    rows = [
        dict(row)
        for row in conn.execute(
            select(vault_requests).where(
                vault_requests.c.request_type == "access",
                vault_requests.c.status == "approved",
            )
        ).mappings()
        if row["id"] == request_id
        or (
            _request_members_are_subset(dict(row), members)
            and target_session_id
            and row.get("decided_at") == decided_at
            and _request_session_id(dict(row)) == target_session_id
        )
    ]
    restored = 0
    for row in rows:
        result = conn.execute(
            vault_requests.update()
            .where(vault_requests.c.id == row["id"], vault_requests.c.status == "approved")
            .values(status="pending", decided_at=None, callback_status=None)
        )
        if result.rowcount != 1:
            continue
        audit(
            conn,
            "request-restored-after-grant-relay-failed",
            secret_name=row.get("secret_name"),
            delivery={"request_type": "access", "session_id": target_session_id},
            request_id=row["id"],
        )
        restored += 1
    return restored


def create_grant(
    conn: Connection,
    *,
    member_names: list[str],
    source_selector: dict[str, Any],
    purpose: str = "run",
    session_id: str | None = None,
    ttl_seconds: int | None = None,
    grant_duration: Any | None = None,
    expires_at: str | None = None,
    request_id: str | None = None,
    inherit_request_session: bool = True,
    expected_member_names: set[str] | list[str] | tuple[str, ...] | None = None,
    cache_ready: bool = True,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
    user_context: Any = None,
) -> dict[str, Any]:
    if purpose not in GRANT_PURPOSES:
        raise InvalidGrantError(f"invalid grant purpose: {purpose!r}")
    if not request_id:
        raise InvalidRequestError("grant creation requires an approval request")
    context = resolve_resource_access_context(user_context)
    selector = _source_selector_payload(source_selector)
    live_rows = _member_rows_for_names(conn, member_names, user_context=context)
    for row in live_rows:
        _check_file_delivery(row, purpose)
    live_members = [row["name"] for row in live_rows]
    if not live_members:
        raise NotGrantableError("grant has no static secrets")
    approval = _validate_access_request_for_grant(
        conn,
        request_id,
        session_id=session_id,
        inherit_request_session=inherit_request_session,
        live_members=live_members,
        source_selector=selector,
        purpose=purpose,
    )
    session_id = approval.session_id
    members = approval.members
    if any(name not in live_members for name in members):
        raise InvalidRequestError("grant approval snapshot has stale members")
    if expected_member_names is not None and set(members) != set(expected_member_names):
        raise InvalidGrantError("resident agent DEKs must match the approved grant members")
    live_rows_by_name = {row["name"]: row for row in live_rows}
    remember_duration = (grant_duration is not None or ttl_seconds is not None) and purpose != "totp"
    default_duration = (
        GRANT_DURATION_ONE_TIME
        if (approval.one_shot or purpose == "totp")
        else get_vault_settings(conn)["last_grant_ttl"]
    )
    duration = normalize_grant_duration(grant_duration, default=default_duration, one_shot=approval.one_shot)
    if ttl_seconds is not None:
        if grant_duration is not None:
            raise InvalidGrantError("use grant_duration or ttl_seconds, not both")
        duration = normalize_grant_duration(ttl_seconds, one_shot=approval.one_shot)
    one_shot_grant = approval.one_shot or bool(duration["one_shot"])
    if one_shot_grant:
        requested_session_id = _request_session_id(_load_request_row(conn, request_id))
        if requested_session_id:
            if session_id and session_id != requested_session_id:
                raise InvalidRequestError("grant session does not match the approval request")
            session_id = requested_session_id
    resident_cache_ready = cache_ready and any(live_rows_by_name[name].get("protection") == "protected" for name in members)
    ttl = int(duration["ttl_seconds"])
    ttl = max(1, min(ttl, approval.ttl_cap_seconds))
    now_dt = datetime.now(timezone.utc)
    expires_at_dt = now_dt + timedelta(seconds=ttl)
    if expires_at is not None:
        issued_expires_at = _parse_iso_datetime(expires_at)
        if issued_expires_at is None:
            raise InvalidGrantError("grant binding expiry is invalid")
        if issued_expires_at <= now_dt:
            raise InvalidGrantError("grant binding has expired")
        expires_at_dt = min(expires_at_dt, issued_expires_at)
    expires_at = expires_at_dt.isoformat()
    decided_at = _now()
    claim = conn.execute(
        vault_requests.update()
        .where(
            vault_requests.c.id == request_id,
            vault_requests.c.request_type == "access",
            vault_requests.c.status == "pending",
        )
        .values(status="approved", decided_at=decided_at, callback_status="pending")
    )
    if claim.rowcount != 1:
        raise InvalidRequestError("grant approval request is not pending")
    grant_id = approval.grant_id
    grant_values = {
        "member_snapshot": json.dumps(members),
        "source_selector": json.dumps(selector),
        "session_id": session_id,
        "purpose": purpose,
        "status": "active",
        "request_id": request_id,
        "one_shot": 1 if one_shot_grant else 0,
        "created_at": now_dt.isoformat(),
        "expires_at": expires_at,
        "agent_ready": 1 if resident_cache_ready else 0,
        "agent_ready_at": now_dt.isoformat() if resident_cache_ready else None,
    }
    try:
        existing_grant = (
            conn.execute(select(vault_grants).where(vault_grants.c.id == grant_id))
            .mappings()
            .first()
        )
        if existing_grant is not None:
            existing = dict(existing_grant)
            existing_selector = _loads(existing.get("source_selector")) or {}
            existing_one_shot = bool(int(existing.get("one_shot") or 0))
            if (
                existing.get("status") != "expired"
                or existing.get("request_id") != request_id
                or set(_grant_member_names(existing)) != set(members)
                or _source_selector_payload(existing_selector) != selector
                or existing.get("session_id") != session_id
                or existing.get("purpose") != purpose
                or existing_one_shot != one_shot_grant
            ):
                raise InvalidGrantError("grant id already exists")
            reused = conn.execute(
                vault_grants.update()
                .where(vault_grants.c.id == grant_id, vault_grants.c.status == "expired")
                .values(**grant_values)
            )
            if reused.rowcount != 1:
                raise InvalidGrantError("grant id already exists")
        else:
            conn.execute(vault_grants.insert().values(id=grant_id, **grant_values))
    except Exception:
        conn.execute(
            vault_requests.update()
            .where(vault_requests.c.id == request_id)
            .values(status="pending", decided_at=None, callback_status=None)
        )
        raise
    audit(
        conn,
        "granted",
        requester={"session_id": session_id} if session_id else None,
        delivery={
            "source_selector": selector,
            "purpose": purpose,
            "member_count": len(members),
            "grant_duration": duration["last_grant_ttl"],
        },
        request_id=request_id,
        grant_id=grant_id,
    )
    if remember_duration:
        save_vault_settings(conn, {"last_grant_ttl": duration["last_grant_ttl"]})
    row = conn.execute(select(vault_grants).where(vault_grants.c.id == grant_id)).mappings().one()
    if not one_shot_grant:
        _approve_sibling_access_requests_for_grant(
            conn,
            request_id=request_id,
            grant_id=grant_id,
            members=members,
            session_id=session_id,
            purpose=purpose,
            decided_at=decided_at,
        )
    if resident_cache_ready:
        cache.put(grant_id, members, expires_at=expires_at)
    return _grant_payload(conn, dict(row), cache=cache)


def list_grants(
    conn: Connection,
    *,
    status: str | None = "active",
    session_id: str | None = None,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
    user_context: Any = None,
) -> list[dict[str, Any]]:
    expire_grants(conn, cache=cache)
    query = select(vault_grants).order_by(vault_grants.c.created_at.desc(), vault_grants.c.id.desc())
    if status == "active":
        query = query.where(vault_grants.c.status.in_(ACTIVE_GRANT_STATES))
    elif status is not None:
        query = query.where(vault_grants.c.status == status)
    if session_id is not None:
        query = query.where(or_(vault_grants.c.session_id.is_(None), vault_grants.c.session_id == session_id))
    context = resolve_resource_access_context(user_context)
    rows = [dict(row) for row in conn.execute(query).mappings()]
    if not context.has_role("member"):
        accessible_rows: list[dict[str, Any]] = []
        for row in rows:
            try:
                _require_grant_secret_access(conn, row, user_context=context)
            except VaultSecretAccessError:
                continue
            accessible_rows.append(row)
        rows = accessible_rows
    return [_grant_payload(conn, row, cache=cache) for row in rows]


def get_grant_created_by_request(
    conn: Connection,
    request_id: str,
    *,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
) -> dict[str, Any] | None:
    row = (
        conn.execute(
            select(vault_grants)
            .where(vault_grants.c.request_id == request_id)
            .order_by(vault_grants.c.created_at.desc(), vault_grants.c.id.desc())
            .limit(1)
        )
        .mappings()
        .first()
    )
    return _grant_payload(conn, dict(row), cache=cache) if row is not None else None


def expire_active_grants(
    conn: Connection,
    *,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
    reason: str = "grant-expired-agent-cache-reset",
    resident_agent_only: bool = False,
) -> int:
    rows = [
        dict(row)
        for row in conn.execute(select(vault_grants).where(vault_grants.c.status.in_(ACTIVE_GRANT_STATES))).mappings()
    ]
    if resident_agent_only:
        rows = [
            row
            for row in rows
            if not _grant_members_are_standard_secrets(conn, _grant_member_names(row))
        ]
    return _expire_grant_rows(conn, rows, cache=cache, reason=reason)


def revoke_grant(
    conn: Connection,
    grant_id: str,
    *,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
    user_context: Any = None,
) -> dict[str, Any]:
    row = conn.execute(select(vault_grants).where(vault_grants.c.id == grant_id)).mappings().first()
    if row is None:
        raise GrantNotFoundError(grant_id)
    row_dict = dict(row)
    _require_grant_secret_access(conn, row_dict, user_context=user_context, management=True)
    if row_dict.get("status") not in ACTIVE_GRANT_STATES:
        raise GrantNotActiveError(grant_id)
    now = _now()
    conn.execute(
        vault_grants.update()
        .where(vault_grants.c.id == grant_id)
        .values(status="revoked", revoked_at=now, agent_ready=0, agent_ready_at=None)
    )
    cache.drop(grant_id)
    audit(conn, "grant-revoked", grant_id=grant_id, delivery={"grant_id": grant_id})
    updated = conn.execute(select(vault_grants).where(vault_grants.c.id == grant_id)).mappings().one()
    return _grant_payload(conn, dict(updated), cache=cache)


def mark_grant_agent_ready(
    conn: Connection,
    grant_id: str,
    *,
    ttl_seconds: int | None = None,
    expires_at: str | None = None,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
) -> dict[str, Any]:
    row = conn.execute(
        select(vault_grants).where(
            vault_grants.c.id == grant_id,
            vault_grants.c.status == "active",
        )
    ).mappings().first()
    if row is None:
        raise GrantNotActiveError(grant_id)
    row_dict = dict(row)
    members = _grant_member_names(row_dict)
    if not members:
        raise InvalidGrantError("grant has no cached members")
    ready_at_dt = datetime.now(timezone.utc)
    ready_at = ready_at_dt.isoformat()
    values: dict[str, Any] = {"agent_ready": 1, "agent_ready_at": ready_at}
    if expires_at is not None:
        ready_expires_at = _parse_iso_datetime(expires_at)
        if ready_expires_at is None:
            raise InvalidGrantError("grant ready expiry is invalid")
        if ready_expires_at <= ready_at_dt:
            raise GrantNotActiveError(grant_id)
        values["expires_at"] = ready_expires_at.isoformat()
    elif ttl_seconds is not None:
        ttl = max(1, int(ttl_seconds))
        values["expires_at"] = (ready_at_dt + timedelta(seconds=ttl)).isoformat()
    result = conn.execute(
        vault_grants.update()
        .where(vault_grants.c.id == grant_id, vault_grants.c.status == "active")
        .values(**values)
    )
    if result.rowcount != 1:
        raise GrantNotActiveError(grant_id)
    row_dict = dict(conn.execute(select(vault_grants).where(vault_grants.c.id == grant_id)).mappings().one())
    cache.put(grant_id, members, expires_at=row_dict.get("expires_at"))
    return _grant_payload(conn, row_dict, cache=cache)


def revoke_session_grants(
    conn: Connection,
    session_id: str,
    *,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
) -> int:
    rows = [
        dict(row)
        for row in conn.execute(
            select(vault_grants).where(vault_grants.c.status.in_(ACTIVE_GRANT_STATES), vault_grants.c.session_id == session_id)
        ).mappings()
    ]
    now = _now()
    revoked = 0
    for row in rows:
        result = conn.execute(
            vault_grants.update()
            .where(vault_grants.c.id == row["id"], vault_grants.c.status.in_(ACTIVE_GRANT_STATES))
            .values(status="revoked", revoked_at=now, agent_ready=0, agent_ready_at=None)
        )
        if result.rowcount != 1:
            continue
        cache.drop(row["id"])
        audit(
            conn,
            "grant-revoked-session-archived",
            grant_id=row["id"],
            delivery={"grant_id": row["id"], "session_id": session_id},
        )
        revoked += 1
    return revoked


def resource_policy_narrowed(previous: dict[str, Any] | None, updated: dict[str, Any] | None) -> bool:
    """Whether a Vault ACL update removes access granted by the prior policy."""

    from storage import resource_access_service

    return resource_access_service.resource_policy_narrowed(previous, updated)


def revoke_active_grants_for_secret_resource(
    conn: Connection,
    resource_id: str,
    *,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
    reason: str = "grant-revoked-resource-access-narrowed",
) -> list[dict[str, Any]]:
    """Revoke active grants for the Vault secret identified by its ACL resource id."""

    row = conn.execute(select(vault_secrets).where(vault_secrets.c.id == resource_id).limit(1)).mappings().first()
    if row is None:
        return []
    secret_name = str(row["name"])
    active_rows = active_grant_rows_for_secret(conn, secret_name)
    if not active_rows:
        return []
    now = _now()
    revoked_rows: list[dict[str, Any]] = []
    for grant_row in active_rows:
        result = conn.execute(
            vault_grants.update()
            .where(vault_grants.c.id == grant_row["id"], vault_grants.c.status.in_(ACTIVE_GRANT_STATES))
            .values(status="revoked", revoked_at=now, agent_ready=0, agent_ready_at=None)
        )
        if result.rowcount != 1:
            continue
        cache.drop(str(grant_row["id"]))
        audit(
            conn,
            reason,
            secret_name=secret_name,
            grant_id=str(grant_row["id"]),
            delivery={"grant_id": str(grant_row["id"]), "resource_id": resource_id},
        )
        revoked_rows.append(grant_row)
    return revoked_rows


def find_active_grant_for_secret(
    conn: Connection,
    secret_name: str,
    *,
    session_id: str | None = None,
    purpose: str | None = None,
    record_name: str | None = None,
    grant_id: str | None = None,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
    reserve_one_shot: bool = False,
) -> dict[str, Any] | None:
    return find_active_grant_for_secrets(
        conn,
        [secret_name],
        session_id=session_id,
        purpose=purpose,
        record_names=[record_name] if record_name else None,
        grant_id=grant_id,
        cache=cache,
        reserve_one_shot=reserve_one_shot,
    )


def _grant_is_always_ask_for_members(
    conn: Connection,
    row: dict[str, Any],
) -> bool:
    try:
        return bool(int(row.get("one_shot") or 0))
    except (TypeError, ValueError):
        return False


def consume_one_shot_grant(
    conn: Connection,
    grant_id: str,
    *,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
) -> list[dict[str, str]]:
    row = conn.execute(select(vault_grants).where(vault_grants.c.id == grant_id)).mappings().first()
    if row is None:
        raise GrantNotFoundError(grant_id)
    row_dict = dict(row)
    if row_dict.get("status") not in ACTIVE_GRANT_STATES:
        raise GrantNotActiveError(grant_id)
    if not _grant_is_always_ask_for_members(conn, row_dict):
        return []
    _expire_grant_rows(
        conn,
        [row_dict],
        cache=cache,
        reason="grant-expired-always-ask-consumed",
    )
    return agent_release_scopes_after_rows(conn, [row_dict], cache=cache)


def release_one_shot_reservation(
    conn: Connection,
    grant_id: str,
    *,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
) -> dict[str, Any]:
    row = conn.execute(select(vault_grants).where(vault_grants.c.id == grant_id)).mappings().first()
    if row is None:
        raise GrantNotFoundError(grant_id)
    row_dict = dict(row)
    if row_dict.get("status") != "reserved":
        raise GrantNotActiveError(grant_id)
    if not _grant_is_always_ask_for_members(conn, row_dict):
        raise InvalidGrantError("grant is not one-shot")
    result = conn.execute(
        vault_grants.update()
        .where(vault_grants.c.id == grant_id, vault_grants.c.status == "reserved")
        .values(status="active")
    )
    if result.rowcount != 1:
        raise GrantNotActiveError(grant_id)
    audit(conn, "grant-reservation-released", grant_id=grant_id, delivery={"grant_id": grant_id})
    row_dict = dict(conn.execute(select(vault_grants).where(vault_grants.c.id == grant_id)).mappings().one())
    members = _grant_member_names(row_dict)
    if grant_row_has_resident_agent_ready(row_dict) and members:
        cache.put(grant_id, members, expires_at=row_dict.get("expires_at"))
    return _grant_payload(conn, row_dict, cache=cache)


def _reserve_one_shot_grant(
    conn: Connection,
    row: dict[str, Any],
    *,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
) -> dict[str, Any] | None:
    if not _grant_is_always_ask_for_members(conn, row):
        return _grant_payload(conn, row, cache=cache)
    if row.get("status") != "active":
        return None
    result = conn.execute(
        vault_grants.update()
        .where(vault_grants.c.id == row["id"], vault_grants.c.status == "active")
        .values(status="reserved")
    )
    if result.rowcount != 1:
        return None
    audit(conn, "grant-reserved-one-shot", grant_id=row["id"], delivery={"grant_id": row["id"]})
    updated = dict(conn.execute(select(vault_grants).where(vault_grants.c.id == row["id"])).mappings().one())
    return _grant_payload(conn, updated, cache=cache)


def find_active_grant_for_secrets(
    conn: Connection,
    secret_names: list[str],
    *,
    session_id: str | None = None,
    purpose: str | None = None,
    record_names: list[str] | None = None,
    grant_id: str | None = None,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
    reserve_one_shot: bool = False,
) -> dict[str, Any] | None:
    expire_grants(conn, cache=cache)
    requested = {str(name) for name in secret_names if str(name)}
    if not requested:
        return None
    requested_records = {str(name) for name in (record_names or []) if str(name)}
    query = select(vault_grants).where(
        vault_grants.c.status.in_(ACTIVE_GRANT_STATES),
        or_(vault_grants.c.session_id.is_(None), vault_grants.c.session_id == session_id),
    )
    if grant_id is not None:
        query = query.where(vault_grants.c.id == grant_id)
    if purpose is not None:
        query = query.where(vault_grants.c.purpose == purpose)
    rows = [dict(row) for row in conn.execute(query).mappings()]
    secret_rows = {name: _require_row(conn, name) for name in requested} if rows else {}
    candidates: list[tuple[bool, int, str, str, dict[str, Any]]] = []
    for row in rows:
        members = _loads(row.get("member_snapshot")) or []
        member_set = {str(name) for name in members if isinstance(name, str) and name}
        if not requested.issubset(member_set):
            continue
        if purpose == "totp" and requested_records:
            grant_selector = _loads(row.get("source_selector"))
            covered_records = {
                rec
                for srow in secret_rows.values()
                for rec in scoped_protected_record_names(
                    srow, purpose="totp", source_selector=grant_selector
                )
            }
            if not requested_records.issubset(covered_records):
                continue
        payload = _grant_payload(conn, row, cache=cache)
        if payload.get("one_shot") is True and row.get("status") != "active":
            continue
        standard_only = all(secret_rows[name].get("protection") == "standard" for name in requested)
        candidates.append((
            standard_only or bool(payload.get("delivery_ready")),
            len(member_set),
            str(row.get("created_at") or ""),
            str(row.get("id") or ""),
            row,
        ))
    if not candidates:
        return None
    ready_candidates = [item for item in candidates if item[0]]
    if not ready_candidates:
        return None
    candidates = ready_candidates
    member_count = min(item[1] for item in candidates)
    _, _, _, _, row = max(
        (item for item in candidates if item[1] == member_count),
        key=lambda item: (item[2], item[3]),
    )
    payload = _grant_payload(conn, row, cache=cache)
    if reserve_one_shot and payload.get("one_shot") is True:
        return _reserve_one_shot_grant(conn, row, cache=cache)
    return payload


def grant_unavailable_reason(
    conn: Connection,
    grant_id: str | None,
    *,
    secret_names: list[str] | set[str],
    session_id: str | None = None,
    purpose: str | None = None,
    record_names: list[str] | set[str] | None = None,
) -> str | None:
    """Return ``protection_upgraded`` only when this caller's grant expired due to Standard->Protected conversion.

    Mirrors ``find_active_grant_for_secrets`` session, subset, and TOTP record-scope predicates
    so sessionless or partial-scope callers never receive a cross-scope oracle.
    """
    if not grant_id:
        return None
    requested = {str(name) for name in secret_names if str(name)}
    if not requested:
        return None
    session_filter = (
        vault_grants.c.session_id.is_(None)
        if session_id is None
        else or_(vault_grants.c.session_id.is_(None), vault_grants.c.session_id == session_id)
    )
    query = select(vault_grants).where(vault_grants.c.id == grant_id, session_filter)
    if purpose is not None:
        query = query.where(vault_grants.c.purpose == purpose)
    row = conn.execute(query).mappings().first()
    if row is None:
        return None
    members = _loads(row.get("member_snapshot")) or []
    member_set = {str(name) for name in members if isinstance(name, str) and name}
    if not requested.issubset(member_set):
        return None
    secret_rows = {
        str(r["name"]): dict(r)
        for r in conn.execute(
            select(vault_secrets).where(vault_secrets.c.name.in_(sorted(requested)))
        ).mappings()
    }
    if set(secret_rows) != requested:
        return None
    if purpose == "totp" and record_names:
        requested_records = {str(name) for name in record_names if str(name)}
        grant_selector = _loads(row.get("source_selector"))
        covered_records = {
            rec
            for srow in secret_rows.values()
            for rec in scoped_protected_record_names(
                srow, purpose="totp", source_selector=grant_selector
            )
        }
        if not requested_records.issubset(covered_records):
            return None
    if not any(srow.get("protection") == "protected" for srow in secret_rows.values()):
        return None
    upgraded_audit = conn.execute(
        select(vault_audit.c.id)
        .where(
            vault_audit.c.grant_id == grant_id,
            vault_audit.c.event == "grant-expired-protection-upgraded",
        )
        .limit(1)
    ).scalar_one_or_none()
    return "protection_upgraded" if upgraded_audit is not None else None


def resolve_secret_access(
    conn: Connection,
    name: str,
    *,
    session_id: str | None = None,
    purpose: str = "run",
    requester: Any = None,
    delivery: dict[str, Any] | None = None,
    create_request: bool = True,
    grant_id: str | None = None,
    require_grant_for_standard: bool = True,
    cache: VaultGrantRuntimeCache = GRANT_RUNTIME_CACHE,
    reserve_one_shot: bool = False,
    user_context: Any = None,
) -> dict[str, Any]:
    """Resolve an agent access attempt without exposing the value.

    Standard secrets can be delivered by existing one-shot avault paths. Protected
    secrets with an active metadata grant should be delivered by the resident
    avault agent; if the agent reports that its in-memory cache is gone, callers
    expire the grant and re-run this resolver to create a fresh approval request.
    """
    context = resolve_resource_access_context(user_context)
    row, record_entry = _resolve_record_ref(conn, name, user_context=context, delivery_mode=purpose)
    secret_name = str(row["name"])
    record_name = str(record_entry["name"])
    if purpose not in GRANT_PURPOSES:
        raise InvalidRequestError(f"invalid grant purpose: {purpose!r}")
    _reject_keypair_value_delivery(row, secret_name)
    if purpose == "totp" and field_type_for(row, str(record_entry["field"])) != "totp":
        raise InvalidRequestError(
            f"field '{secret_name}.{record_entry['field']}' is not configured as a TOTP field"
        )
    delivery_payload = dict(delivery or {})
    effective_session_id = (
        session_id
        or _payload_session_id(delivery_payload)
        or _payload_session_id(requester)
    )
    always_ask = _secret_always_ask(row)
    if row.get("protection") == "standard" and not always_ask and (grant_id is None or not require_grant_for_standard):
        return {"status": "standard", "secret": _meta_payload(row), "envelope": record_entry.get("envelope")}
    grant = find_active_grant_for_secret(
        conn,
        secret_name,
        session_id=effective_session_id,
        purpose=purpose,
        record_name=record_name if purpose == "totp" else None,
        grant_id=grant_id,
        cache=cache,
        reserve_one_shot=reserve_one_shot,
    )
    if grant is not None:
        return {
            "status": "standard" if row.get("protection") == "standard" else "agent_delivery_ready",
            "secret": _meta_payload(row),
            "grant": grant,
            "envelope": record_entry.get("envelope"),
            "request": None,
        }
    if grant_id is not None:
        reason = grant_unavailable_reason(
            conn,
            grant_id,
            secret_names={secret_name},
            session_id=effective_session_id,
            purpose=purpose,
            record_names={record_name} if purpose == "totp" else None,
        )
        result = {"status": "grant_unavailable", "secret": _meta_payload(row), "grant_id": grant_id, "request": None}
        if reason is not None:
            result["reason"] = reason
        return result
    request_payload = None
    if create_request:
        if effective_session_id is not None:
            delivery_payload["session_id"] = effective_session_id
        request_payload = create_access_request(
            conn,
            secret_name,
            source_selector={"env": [record_name]},
            purpose=purpose,
            requester=requester,
            delivery=delivery_payload,
            user_context=context,
        )
    return {"status": "approval_required", "secret": _meta_payload(row), "request": request_payload}


def _audit_snapshot_ref(snapshot: Any) -> int | None:
    if not isinstance(snapshot, dict) or set(snapshot) != {"ref"}:
        return None
    ref = snapshot["ref"]
    # SQLite INTEGER PRIMARY KEY uses signed 64-bit integers. Reject bools and
    # oversized JSON integers before binding, rather than failing the whole read.
    return ref if type(ref) is int and 0 < ref <= 9223372036854775807 else None


def _load_audit_access_snapshots(conn: Connection, rows: list[dict[str, Any]]) -> dict[int, Any]:
    """Resolve one bounded audit batch; inline-only history needs no new table."""
    refs: set[int] = set()
    for row in rows:
        delivery = _loads(row.get("delivery"))
        ref = _audit_snapshot_ref(delivery.get(_AUDIT_ACCESS_SNAPSHOT_KEY)) if isinstance(delivery, dict) else None
        if ref is not None:
            refs.add(ref)
    if not refs:
        return {}
    try:
        return {
            row.id: _loads(row.snapshot)
            for row in conn.execute(
                select(vault_audit_access_snapshots).where(vault_audit_access_snapshots.c.id.in_(refs))
            )
        }
    except OperationalError as exc:
        # A pre-0087 database has no reference table. References are never
        # written by this reader-first release, but an accidental reference
        # must fail closed rather than fall back to current ACL state.
        if "no such table" in str(exc).lower() and "vault_audit_access_snapshots" in str(exc).lower():
            return {}
        raise


def _audit_access_snapshot(
    row: dict[str, Any], *, snapshots: dict[int, Any] | None = None,
) -> tuple[bool, dict[str, Any] | None]:
    delivery = _loads(row.get("delivery"))
    if not isinstance(delivery, dict) or _AUDIT_ACCESS_SNAPSHOT_KEY not in delivery:
        return False, None
    snapshot = delivery.get(_AUDIT_ACCESS_SNAPSHOT_KEY)
    if isinstance(snapshot, dict) and "ref" in snapshot:
        ref = _audit_snapshot_ref(snapshot)
        snapshot = snapshots.get(ref) if ref is not None and snapshots is not None else None
    # Resolve at most once. A normalized target must itself be an inline v1
    # envelope, not another reference (even one carrying otherwise valid ACLs).
    if (
        not isinstance(snapshot, dict) or "ref" in snapshot
        or type(snapshot.get("version")) is not int or snapshot["version"] != 1
        or not isinstance(snapshot.get("resources"), list)
    ):
        return True, None
    return True, snapshot


def _audit_snapshot_allows(context: Any, snapshot: dict[str, Any]) -> bool:
    from storage import resource_access_service

    resources = snapshot.get("resources")
    if not isinstance(resources, list) or not resources:
        return False
    for resource in resources:
        if not isinstance(resource, dict) or not str(resource.get("name") or "") or not str(resource.get("resource_id") or ""):
            return False
        policy = resource.get("policy")
        if not resource_access_service.can_use_resource_policy_snapshot(context, policy):
            return False
    return True


def _audit_fast_path_allowed(context: Any) -> bool:
    """Allow local Owner administration and validated remote Member access."""

    return context.is_instance_owner or (context.is_remote and context.has_role("member"))


def _audit_reference_names_for_row(
    conn: Connection,
    row: dict[str, Any],
    *,
    request_members: dict[str, list[str] | None],
    grant_members: dict[str, list[str] | None],
) -> list[str]:
    names = {str(row.get("secret_name") or "")} - {""}
    request_id = str(row.get("request_id") or "")
    if request_id:
        if request_id not in request_members:
            request_row = conn.execute(select(vault_requests).where(vault_requests.c.id == request_id)).mappings().first()
            request_members[request_id] = _request_member_names(dict(request_row)) if request_row is not None else None
        members = request_members[request_id]
        if members is None:
            raise VaultSecretAccessError("Vault secret access is not permitted.")
        names.update(members)

    grant_id = str(row.get("grant_id") or "")
    if grant_id:
        if grant_id not in grant_members:
            grant_row = conn.execute(select(vault_grants).where(vault_grants.c.id == grant_id)).mappings().first()
            grant_members[grant_id] = _grant_member_names(dict(grant_row)) if grant_row is not None else None
        members = grant_members[grant_id]
        if members is None:
            raise VaultSecretAccessError("Vault secret access is not permitted.")
        names.update(members)
    return sorted(names)


def _deleted_audit_policy_snapshot(
    conn: Connection,
    name: str,
    *,
    tombstone_policies: dict[str, tuple[bool, Any]],
) -> tuple[bool, Any]:
    if name in tombstone_policies:
        return tombstone_policies[name]
    row = (
        conn.execute(
            select(vault_audit)
            .where(vault_audit.c.secret_name == name, vault_audit.c.event == "deleted")
            .order_by(vault_audit.c.ts.desc(), vault_audit.c.id.desc())
            .limit(1)
        )
        .mappings()
        .first()
    )
    if row is not None:
        payload = dict(row)
        present, snapshot = _audit_access_snapshot(payload, snapshots=_load_audit_access_snapshots(conn, [payload]))
        if present and snapshot is not None:
            for resource in snapshot["resources"]:
                if isinstance(resource, dict) and resource.get("name") == name:
                    result = (True, resource.get("policy"))
                    tombstone_policies[name] = result
                    return result
    result = (False, None)
    tombstone_policies[name] = result
    return result


def _audit_secret_name_allowed(
    conn: Connection,
    name: str,
    *,
    context: Any,
    access_by_name: dict[str, bool],
    tombstone_policies: dict[str, tuple[bool, Any]],
) -> bool:
    from storage import resource_access_service

    if name in access_by_name:
        return access_by_name[name]
    secret_row = conn.execute(select(vault_secrets.c.id).where(vault_secrets.c.name == name).limit(1)).first()
    if secret_row is not None:
        policy = resource_access_service.get_resource_policy(
            "vault_secret",
            str(secret_row.id),
            connection=conn,
        )
        allowed = bool(resource_access_service.can_use_resource_policy_snapshot(context, policy))
    else:
        has_tombstone, policy = _deleted_audit_policy_snapshot(
            conn,
            name,
            tombstone_policies=tombstone_policies,
        )
        allowed = bool(
            has_tombstone
            and resource_access_service.can_use_resource_policy_snapshot(context, policy)
        )
        if not has_tombstone:
            allowed = bool(_audit_fast_path_allowed(context))
    access_by_name[name] = allowed
    return allowed


def _require_audit_row_access(
    conn: Connection,
    row: dict[str, Any],
    *,
    user_context: Any = None,
    request_members: dict[str, list[str] | None] | None = None,
    grant_members: dict[str, list[str] | None] | None = None,
    access_by_name: dict[str, bool] | None = None,
    tombstone_policies: dict[str, tuple[bool, Any]] | None = None,
    snapshots: dict[int, Any] | None = None,
) -> None:
    context = resolve_resource_access_context(user_context)
    if _audit_fast_path_allowed(context):
        return

    snapshot_present, snapshot = _audit_access_snapshot(row, snapshots=snapshots)
    if snapshot_present:
        if snapshot is None or not _audit_snapshot_allows(context, snapshot):
            raise VaultSecretAccessError("Vault secret access is not permitted.")
        return

    names = _audit_reference_names_for_row(
        conn,
        row,
        request_members=request_members if request_members is not None else {},
        grant_members=grant_members if grant_members is not None else {},
    )
    if not names:
        if (
            context.has_role("member")
        ):
            return
        raise VaultSecretAccessError("Vault secret access is not permitted.")
    name_access = access_by_name if access_by_name is not None else {}
    tombstones = tombstone_policies if tombstone_policies is not None else {}
    for name in names:
        if not _audit_secret_name_allowed(
            conn,
            name,
            context=context,
            access_by_name=name_access,
            tombstone_policies=tombstones,
        ):
            raise VaultSecretAccessError("Vault secret access is not permitted.")


def list_audit(
    conn: Connection,
    *,
    secret_name: str | None = None,
    limit: int = 100,
    user_context: Any = None,
) -> list[dict[str, Any]]:
    context = resolve_resource_access_context(user_context)
    requested_limit = max(0, limit)
    if requested_limit == 0:
        return []
    if _audit_fast_path_allowed(context):
        query = (
            select(vault_audit)
            .where(vault_audit.c.event != PASSKEY_UNLOCK_FAILED_AUDIT_EVENT)
            .order_by(vault_audit.c.ts.desc(), vault_audit.c.id.desc())
        )
        if secret_name is not None:
            query = query.where(vault_audit.c.secret_name == secret_name)
        rows = [dict(row) for row in conn.execute(query.limit(requested_limit)).mappings()]
        return [_audit_public_row(row) for row in rows]

    batch_size = max(
        _REMOTE_AUDIT_MIN_BATCH_SIZE,
        min(_REMOTE_AUDIT_MAX_BATCH_SIZE, requested_limit * 2),
    )
    accessible_rows: list[dict[str, Any]] = []
    cursor: tuple[str, str] | None = None
    request_members: dict[str, list[str] | None] = {}
    grant_members: dict[str, list[str] | None] = {}
    access_by_name: dict[str, bool] = {}
    tombstone_policies: dict[str, tuple[bool, Any]] = {}
    while len(accessible_rows) < requested_limit:
        query = (
            select(vault_audit)
            .where(vault_audit.c.event != PASSKEY_UNLOCK_FAILED_AUDIT_EVENT)
            .order_by(vault_audit.c.ts.desc(), vault_audit.c.id.desc())
        )
        if secret_name is not None:
            query = query.where(vault_audit.c.secret_name == secret_name)
        if cursor is not None:
            cursor_ts, cursor_id = cursor
            query = query.where(
                or_(
                    vault_audit.c.ts < cursor_ts,
                    and_(vault_audit.c.ts == cursor_ts, vault_audit.c.id < cursor_id),
                )
            )
        batch = [dict(row) for row in conn.execute(query.limit(batch_size)).mappings()]
        if not batch:
            break
        cursor = (str(batch[-1]["ts"]), str(batch[-1]["id"]))
        snapshots = _load_audit_access_snapshots(conn, batch)
        for row in batch:
            try:
                _require_audit_row_access(
                    conn,
                    row,
                    user_context=context,
                    request_members=request_members,
                    grant_members=grant_members,
                    access_by_name=access_by_name,
                    tombstone_policies=tombstone_policies,
                    snapshots=snapshots,
                )
            except VaultSecretAccessError:
                continue
            accessible_rows.append(row)
            if len(accessible_rows) >= requested_limit:
                break
        if len(batch) < batch_size:
            break
    return [_audit_public_row(row) for row in accessible_rows]


PASSKEY_UNLOCK_FAILED_AUDIT_EVENT = "vault-passkey-unlock-failed"
_PASSKEY_DIAGNOSTIC_REQUIRED_KEYS = frozenset(
    {"outcome_code", "device_class", "source_surface", "browser_family", "os_version", "browser_version"}
)
_PASSKEY_DIAGNOSTIC_KEYS = _PASSKEY_DIAGNOSTIC_REQUIRED_KEYS | {"flow", "auth_flags", "factor_match", "copy_index"}
_PASSKEY_DIAGNOSTIC_AUTH_FLAGS = frozenset({"up", "uv", "be", "bs"})
_PASSKEY_DIAGNOSTIC_FLOWS = frozenset({
    "unlock", "reveal", "approve_release", "sign", "seal", "passkey_change", "policy",
    "standard_reveal", "standard_upgrade", "hd_wallet", "delete_authz", "approval", "unknown",
})
_PASSKEY_DIAGNOSTIC_OUTCOME_CODES: dict[str, str] = {
    code: code
    for code in (
        "passkey_wrong_credential",
        "passkey_uv_missing",
        "passkey_prf_mismatch",
        "passkey_cancelled",
        "passkey_prf_unavailable",
        "unlock_failed",
        "authorization_failed",
        "authorization_cancelled",
        "authorization_popup_blocked",
        "authorization_window_closed",
        "authorization_window_timeout",
        "approve_release_failed",
        "reveal_failed",
        "sign_failed",
        "seal_failed",
        "policy_authorization_failed",
        "standard_reveal_authorization_failed",
        "standard_upgrade_authorization_failed",
        "passkey_rotate_failed",
    )
}
_PASSKEY_DIAGNOSTIC_DEVICE_CLASSES: dict[str, str] = {
    value: value for value in ("ios", "ipados", "macos", "windows", "linux", "android", "other")
}
_PASSKEY_DIAGNOSTIC_SOURCE_SURFACES: dict[str, str] = {
    value: value for value in ("web", "ios_app", "desktop_app")
}
_PASSKEY_DIAGNOSTIC_BROWSER_FAMILIES: dict[str, str] = {
    value: value for value in ("safari", "chrome", "edge", "firefox", "ios_app", "desktop_app", "other")
}
_PASSKEY_DIAGNOSTIC_VERSION_RE = re.compile(r"\A[0-9]{1,3}(?:\.[0-9]{1,3}){0,2}\Z")


def _validate_passkey_diagnostic_version(value: Any) -> str:
    if type(value) is not str or (value != "unknown" and not _PASSKEY_DIAGNOSTIC_VERSION_RE.fullmatch(value)):
        raise ValueError("invalid passkey diagnostic version")
    return value


def validate_passkey_unlock_diagnostic(payload: Any) -> dict[str, Any]:
    """Rebuild a closed failure record, including for older tabs that omit flow."""
    if not isinstance(payload, dict) or not (
        _PASSKEY_DIAGNOSTIC_REQUIRED_KEYS <= payload.keys() <= _PASSKEY_DIAGNOSTIC_KEYS
    ):
        raise ValueError("invalid passkey diagnostic payload")
    flow = payload.get("flow", "unknown")
    if type(flow) is not str or flow not in _PASSKEY_DIAGNOSTIC_FLOWS:
        raise ValueError("invalid passkey diagnostic flow")
    raw_outcome = payload["outcome_code"]
    raw_device = payload["device_class"]
    raw_surface = payload["source_surface"]
    raw_browser = payload["browser_family"]
    if (
        type(raw_outcome) is not str
        or type(raw_device) is not str
        or type(raw_surface) is not str
        or type(raw_browser) is not str
    ):
        raise ValueError("invalid passkey diagnostic payload")
    outcome_code = _PASSKEY_DIAGNOSTIC_OUTCOME_CODES.get(raw_outcome)
    device_class = _PASSKEY_DIAGNOSTIC_DEVICE_CLASSES.get(raw_device)
    source_surface = _PASSKEY_DIAGNOSTIC_SOURCE_SURFACES.get(raw_surface)
    browser_family = _PASSKEY_DIAGNOSTIC_BROWSER_FAMILIES.get(raw_browser)
    if not (outcome_code and device_class and source_surface and browser_family):
        raise ValueError("invalid passkey diagnostic payload")
    record: dict[str, Any] = {
        "flow": flow,
        "outcome_code": outcome_code,
        "device_class": device_class,
        "source_surface": source_surface,
        "browser_family": browser_family,
        "os_version": _validate_passkey_diagnostic_version(payload["os_version"]),
        "browser_version": _validate_passkey_diagnostic_version(payload["browser_version"]),
    }
    if "auth_flags" in payload:
        flags = payload["auth_flags"]
        if (
            type(flags) is not dict
            or flags.keys() != _PASSKEY_DIAGNOSTIC_AUTH_FLAGS
            or any(type(value) is not bool for value in flags.values())
        ):
            raise ValueError("invalid passkey diagnostic auth flags")
        record["auth_flags"] = {key: flags[key] for key in _PASSKEY_DIAGNOSTIC_AUTH_FLAGS}
    if "factor_match" in payload:
        match = payload["factor_match"]
        if type(match) is not str or match not in {"matched", "unmatched", "unknown"}:
            raise ValueError("invalid passkey diagnostic factor match")
        record["factor_match"] = match
    if "copy_index" in payload:
        index = payload["copy_index"]
        if record.get("factor_match") != "matched" or type(index) is not int or not 0 <= index <= 15:
            raise ValueError("invalid passkey diagnostic copy index")
        record["copy_index"] = index
    return record


def record_passkey_unlock_diagnostic(
    conn: Connection,
    payload: Any,
    *,
    user_context: Any = None,
) -> dict[str, Any]:
    """Persist one closed-schema passkey unlock failure record into ``vault_audit``."""
    require_instance_owner_access(user_context=user_context)
    record = validate_passkey_unlock_diagnostic(payload)
    audit(
        conn,
        PASSKEY_UNLOCK_FAILED_AUDIT_EVENT,
        secret_name=None,
        requester=None,
        delivery=record,
        request_id=None,
        grant_id=None,
    )
    return record
