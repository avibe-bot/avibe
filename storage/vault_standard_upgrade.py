"""Public-only wire contract for Standard-to-Protected Vault conversion.

Mirrors ``vault-sandbox/src/standardUpgrade.ts`` and ``storage.vault_standard_reveal``:
validates canonical JSON, binds the exact secret, all fields (static + TOTP), and
sandbox's ephemeral X25519 recipient public key digest, computes the deterministic
WebAuthn challenge bytes, and hashes the single-use commit token binding.
Never touches keys or plaintext.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any

from storage import vault_crypto, vault_policy, vault_standard_reveal

PURPOSE = "vault-standard-upgrade"
OPERATION = "vault_standard_upgrade_v1"
COMMIT_OPERATION = "vault_standard_upgrade_commit_v1"
DOMAIN = b"avibe:vault:standard-upgrade:v1\n"
COMMIT_BINDING_DOMAIN = b"avibe:vault:standard-upgrade-commit:v1\n"
MAX_CONTEXT_BYTES = 65_536
MAX_FIELDS = 128
TTL_SECONDS = 120
COMMIT_TTL_SECONDS = 120
_HEX64 = re.compile(r"[0-9a-f]{64}")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_FIELD_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
_COMMIT_TOKEN_ID = re.compile(r"vuc_[A-Za-z0-9_-]{8,64}")
_COMMIT_TOKEN_SECRET = re.compile(r"[A-Za-z0-9_-]{32,128}")


class StandardUpgradeContextError(ValueError):
    """Malformed, unsupported, or inconsistent Standard-to-Protected upgrade context."""


def _label(value: Any, field: str, *, maximum: int) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= maximum or _CONTROL_CHARS.search(value) is not None:
        raise StandardUpgradeContextError(f"{field} must be a valid nonempty bounded label")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise StandardUpgradeContextError(f"{field} contains an unpaired surrogate") from exc
    return value


def validate_recipient_public_key(value: Any) -> tuple[str, bytes, str]:
    """Validate canonical base64 32-byte X25519 recipient public key; return (b64, raw, sha256_hex)."""
    try:
        return vault_standard_reveal.validate_recipient_public_key(value)
    except vault_standard_reveal.StandardRevealContextError as exc:
        raise StandardUpgradeContextError(str(exc)) from exc


def validate_recipient_public_key_sha256(value: Any) -> str:
    if not isinstance(value, str) or _HEX64.fullmatch(value) is None:
        raise StandardUpgradeContextError("recipient_public_key_sha256 must be 64 lowercase hex characters")
    return value


def parse_commit_token(value: Any) -> tuple[str, str]:
    """Parse an opaque ``<commit_id>.<secret>`` single-use commit token."""
    if not isinstance(value, str) or value.count(".") != 1:
        raise StandardUpgradeContextError("commit_token format is invalid")
    commit_id, raw_secret = value.split(".", 1)
    if _COMMIT_TOKEN_ID.fullmatch(commit_id) is None or _COMMIT_TOKEN_SECRET.fullmatch(raw_secret) is None:
        raise StandardUpgradeContextError("commit_token format is invalid")
    return commit_id, raw_secret


def validate_context(value: Any) -> dict[str, Any]:
    """Validate v1 Standard-to-Protected context matching vault-sandbox/src/standardUpgrade.ts."""
    expected_keys = {
        "v",
        "purpose",
        "challengeId",
        "nonce",
        "expiresAt",
        "rpId",
        "origin",
        "target",
        "recipientPublicKeySha256",
        "factors",
    }
    if not isinstance(value, dict) or set(value) != expected_keys:
        raise StandardUpgradeContextError("context has invalid fields")
    if type(value["v"]) is not int or value["v"] != 1 or value["purpose"] != PURPOSE:
        raise StandardUpgradeContextError("unsupported upgrade context version or purpose")
    try:
        vault_policy._id(value["challengeId"], "challengeId")
        vault_policy.credential_bytes(value["nonce"], nonce=True)
        vault_policy.expiry_datetime(value["expiresAt"])
    except vault_policy.PolicyContextError as exc:
        raise StandardUpgradeContextError(str(exc)) from exc
    _label(value["rpId"], "rpId", maximum=253)
    _label(value["origin"], "origin", maximum=2048)

    pubkey_sha = value["recipientPublicKeySha256"]
    if not isinstance(pubkey_sha, str) or _HEX64.fullmatch(pubkey_sha) is None:
        raise StandardUpgradeContextError("recipientPublicKeySha256 must be 64 lowercase hex characters")

    target = value["target"]
    if not isinstance(target, dict) or set(target) != {"secretId", "name", "fields"}:
        raise StandardUpgradeContextError("target has invalid fields")
    try:
        vault_policy._id(target["secretId"], "target.secretId")
    except vault_policy.PolicyContextError as exc:
        raise StandardUpgradeContextError(str(exc)) from exc
    name = _label(target["name"], "target.name", maximum=256)
    if not vault_crypto.is_valid_secret_name(name):
        raise StandardUpgradeContextError("invalid target secret name")

    fields = target["fields"]
    if not isinstance(fields, list) or not 1 <= len(fields) <= MAX_FIELDS:
        raise StandardUpgradeContextError("target.fields must contain 1 to 128 fields")
    prev_field = ""
    for index, entry in enumerate(fields):
        field = _label(entry, f"target.fields[{index}]", maximum=64)
        if _FIELD_NAME.fullmatch(field) is None:
            raise StandardUpgradeContextError(f"target.fields[{index}] is not a valid field name")
        if field <= prev_field:
            raise StandardUpgradeContextError("target.fields must be strictly sorted and unique")
        prev_field = field

    factors = value["factors"]
    if not isinstance(factors, list) or not 1 <= len(factors) <= MAX_CONTEXT_BYTES // 16:
        raise StandardUpgradeContextError("invalid eligible factor list")
    ids: list[str] = []
    credentials: set[bytes] = set()
    for factor in factors:
        if not isinstance(factor, dict) or set(factor) != {"factorId", "credentialId"}:
            raise StandardUpgradeContextError("factor has invalid fields")
        try:
            ids.append(vault_policy._id(factor["factorId"], "factorId"))
            cred = vault_policy.credential_bytes(factor["credentialId"])
        except vault_policy.PolicyContextError as exc:
            raise StandardUpgradeContextError(str(exc)) from exc
        if cred in credentials:
            raise StandardUpgradeContextError("duplicate eligible credential")
        credentials.add(cred)
    if ids != sorted(set(ids)):
        raise StandardUpgradeContextError("eligible factor IDs must be unique and sorted")

    try:
        canonical = vault_policy.canonical_json(value)
    except vault_policy.PolicyContextError as exc:
        raise StandardUpgradeContextError(str(exc)) from exc
    if len(canonical.encode("utf-8")) > MAX_CONTEXT_BYTES:
        raise StandardUpgradeContextError("upgrade context exceeds the 64 KiB limit")
    return value


def challenge_bytes(context: Any) -> bytes:
    validated = validate_context(context)
    try:
        encoded = vault_policy.canonical_json(validated).encode("utf-8")
    except vault_policy.PolicyContextError as exc:
        raise StandardUpgradeContextError(str(exc)) from exc
    return hashlib.sha256(DOMAIN + encoded).digest()


def commit_binding_hash(
    *,
    commit_token: str,
    secret_id: str,
    secret_updated_at: str,
    fields: list[str],
    recipient_pubkey_sha256: str,
    owner_session_binding: str,
    rp_id: str,
    origin: str,
) -> str:
    """Compute canonical SHA-256 hex digest binding a single-use commit token to its full security context."""
    payload = {
        "v": 1,
        "token": commit_token,
        "secret_id": secret_id,
        "secret_updated_at": secret_updated_at,
        "fields": list(fields),
        "recipient_pubkey_sha256": recipient_pubkey_sha256,
        "owner_session_binding": owner_session_binding,
        "rp_id": rp_id,
        "origin": origin,
    }
    encoded = vault_policy.canonical_json(payload).encode("utf-8")
    return hashlib.sha256(COMMIT_BINDING_DOMAIN + encoded).hexdigest()
