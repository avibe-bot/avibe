"""Public-only wire contract for Standard-tier owner view & copy authorization.

Mirrors ``storage.vault_policy`` for ``authorizeStandardReveal`` on
``sandbox.avibe.bot``: validates canonical JSON, binds the exact secret,
requested fields, and viewer's ephemeral X25519 public key digest, and computes
the deterministic WebAuthn challenge bytes. Never touches keys or plaintext.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import re
from typing import Any

from storage import vault_crypto, vault_policy

PURPOSE = "vault-standard-reveal"
OPERATION = "vault_standard_reveal_v1"
DOMAIN = b"avibe:vault:standard-reveal:v1\n"
MAX_CONTEXT_BYTES = 65_536
MAX_FIELDS = 128
TTL_SECONDS = 120
_HEX64 = re.compile(r"[0-9a-f]{64}")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")

# Canonical low-order X25519 u-coordinates (mod 2^255) from RFC 7748 §6.1.
# Defense-in-depth before avault rebox's clamped contributory check.
_X25519_LOW_ORDER_MASKED = frozenset(
    {
        bytes(32),
        bytes([1]) + bytes(31),
        bytes.fromhex("e0eb7a7c3b41b8ae1656e3faf19fc46ada098deb9c32b1fd866205165f49b800"),
        bytes.fromhex("5f9c95bca3508c24b1d0b1559c83ef5b04445cc4581c8e86d8224eddd09f1157"),
        bytes.fromhex("ecffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f"),
        bytes.fromhex("edffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f"),
        bytes.fromhex("eeffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f"),
    }
)


class StandardRevealContextError(ValueError):
    """Malformed, unsupported, or inconsistent Standard-reveal authorization context."""


def _label(value: Any, field: str, *, maximum: int) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= maximum or _CONTROL_CHARS.search(value) is not None:
        raise StandardRevealContextError(f"{field} must be a valid nonempty bounded label")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise StandardRevealContextError(f"{field} contains an unpaired surrogate") from exc
    return value


def validate_recipient_public_key(value: Any) -> tuple[str, bytes, str]:
    """Validate canonical base64 32-byte X25519 viewer public key; return (b64, raw, sha256_hex)."""
    if not isinstance(value, str) or len(value) != 44:
        raise StandardRevealContextError("recipient_public_key must be a 32-byte canonical base64 X25519 public key")
    try:
        raw = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise StandardRevealContextError("recipient_public_key is not valid base64") from exc
    if len(raw) != 32 or base64.b64encode(raw).decode("ascii") != value:
        raise StandardRevealContextError("recipient_public_key must be 32 canonical base64 bytes")
    masked = bytearray(raw)
    masked[31] &= 0x7F
    if bytes(masked) in _X25519_LOW_ORDER_MASKED:
        raise StandardRevealContextError("recipient_public_key is a low-order X25519 point")
    return value, raw, hashlib.sha256(raw).hexdigest()


def validate_context(value: Any) -> dict[str, Any]:
    """Validate v1 Standard-reveal context matching vault-sandbox/src/standardReveal.ts."""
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
        raise StandardRevealContextError("context has invalid fields")
    if type(value["v"]) is not int or value["v"] != 1 or value["purpose"] != PURPOSE:
        raise StandardRevealContextError("unsupported reveal context version or purpose")
    try:
        vault_policy._id(value["challengeId"], "challengeId")
        vault_policy.credential_bytes(value["nonce"], nonce=True)
        vault_policy.expiry_datetime(value["expiresAt"])
    except vault_policy.PolicyContextError as exc:
        raise StandardRevealContextError(str(exc)) from exc
    _label(value["rpId"], "rpId", maximum=253)
    _label(value["origin"], "origin", maximum=2048)

    pubkey_sha = value["recipientPublicKeySha256"]
    if not isinstance(pubkey_sha, str) or _HEX64.fullmatch(pubkey_sha) is None:
        raise StandardRevealContextError("recipientPublicKeySha256 must be 64 lowercase hex characters")

    target = value["target"]
    if not isinstance(target, dict) or set(target) != {"secretId", "name", "fields"}:
        raise StandardRevealContextError("target has invalid fields")
    try:
        vault_policy._id(target["secretId"], "target.secretId")
    except vault_policy.PolicyContextError as exc:
        raise StandardRevealContextError(str(exc)) from exc
    name = _label(target["name"], "target.name", maximum=256)
    if not vault_crypto.is_valid_secret_name(name):
        raise StandardRevealContextError("invalid target secret name")

    fields = target["fields"]
    if not isinstance(fields, list) or not 1 <= len(fields) <= MAX_FIELDS:
        raise StandardRevealContextError("target.fields must contain 1 to 128 fields")
    prev_field = ""
    for index, entry in enumerate(fields):
        field = _label(entry, f"target.fields[{index}]", maximum=128)
        if field <= prev_field:
            raise StandardRevealContextError("target.fields must be strictly sorted and unique")
        prev_field = field

    factors = value["factors"]
    if not isinstance(factors, list) or not 1 <= len(factors) <= MAX_CONTEXT_BYTES // 16:
        raise StandardRevealContextError("invalid eligible factor list")
    ids: list[str] = []
    credentials: set[bytes] = set()
    for factor in factors:
        if not isinstance(factor, dict) or set(factor) != {"factorId", "credentialId"}:
            raise StandardRevealContextError("factor has invalid fields")
        try:
            ids.append(vault_policy._id(factor["factorId"], "factorId"))
            cred = vault_policy.credential_bytes(factor["credentialId"])
        except vault_policy.PolicyContextError as exc:
            raise StandardRevealContextError(str(exc)) from exc
        if cred in credentials:
            raise StandardRevealContextError("duplicate eligible credential")
        credentials.add(cred)
    if ids != sorted(set(ids)):
        raise StandardRevealContextError("eligible factor IDs must be unique and sorted")

    try:
        canonical = vault_policy.canonical_json(value)
    except vault_policy.PolicyContextError as exc:
        raise StandardRevealContextError(str(exc)) from exc
    if len(canonical.encode("utf-8")) > MAX_CONTEXT_BYTES:
        raise StandardRevealContextError("reveal context exceeds the 64 KiB limit")
    return value


def challenge_bytes(context: Any) -> bytes:
    validated = validate_context(context)
    try:
        encoded = vault_policy.canonical_json(validated).encode("utf-8")
    except vault_policy.PolicyContextError as exc:
        raise StandardRevealContextError(str(exc)) from exc
    return hashlib.sha256(DOMAIN + encoded).digest()
