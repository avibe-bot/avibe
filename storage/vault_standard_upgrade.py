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

from storage import vault_addresses, vault_crypto, vault_hd, vault_policy, vault_solana, vault_standard_reveal

PURPOSE = "vault-standard-upgrade"
OPERATION = "vault_standard_upgrade_v1"
COMMIT_OPERATION = "vault_standard_upgrade_commit_v1"
DOMAIN = b"avibe:vault:standard-upgrade:v1\n"
COMMIT_BINDING_DOMAIN = b"avibe:vault:standard-upgrade-commit:v1\n"
MAX_CONTEXT_BYTES = 65_536
MAX_FIELDS = 128
TTL_SECONDS = 120
COMMIT_TTL_SECONDS = 120

KEY_PURPOSE = "vault-standard-upgrade-key"
KEY_OPERATION = "vault_standard_upgrade_key_v1"
KEY_COMMIT_OPERATION = "vault_standard_upgrade_key_commit_v1"
KEY_VERIFY_PURPOSE = "vault-standard-upgrade-key-verify"
KEY_DOMAIN = b"avibe:vault:standard-upgrade-key:v1\n"
KEY_COMMIT_BINDING_DOMAIN = b"avibe:vault:standard-upgrade-key-commit:v1\n"
KEY_PROOF_DOMAIN = b"avibe:vault-standard-upgrade:key-proof:v1\x00"
KEY_MODES = ("keypair-secp256k1", "keypair-ed25519", "hd-seed")
MAX_KEY_CONTEXT_BYTES = 131_072
STAGE_TTL_SECONDS = 300

_HEX64 = re.compile(r"[0-9a-f]{64}")
_SECP_PK_HEX = re.compile(r"(?:02|03)[0-9a-f]{64}")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_FIELD_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
_COMMIT_TOKEN_ID = re.compile(r"vuc_[A-Za-z0-9_-]{8,64}")
_VERIFY_CHALLENGE_ID = re.compile(r"vfy_[A-Za-z0-9_-]{8,64}")
_COMMIT_TOKEN_SECRET = re.compile(r"[A-Za-z0-9_-]{32,128}")
_HD_EXTRA_SLOT = re.compile(r"hd:([1-9]|1[0-9]):(evm|btc:p2tr|solana)")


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
    root_sha256: str | None = None,
    requires_root_attestation: bool | None = None,
) -> str:
    """Compute canonical SHA-256 hex digest binding a single-use commit token to its full security context."""
    payload: dict[str, Any] = {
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
    if root_sha256 is not None:
        payload["root_sha256"] = root_sha256
    if requires_root_attestation is not None:
        payload["requires_root_attestation"] = bool(requires_root_attestation)
    encoded = vault_policy.canonical_json(payload).encode("utf-8")
    return hashlib.sha256(COMMIT_BINDING_DOMAIN + encoded).hexdigest()


def parse_verify_challenge_id(value: Any) -> str:
    if not isinstance(value, str) or _VERIFY_CHALLENGE_ID.fullmatch(value) is None:
        raise StandardUpgradeContextError("verify_challenge_id format is invalid")
    return value


def _lp_bytes(data: bytes) -> bytes:
    return len(data).to_bytes(4, "big") + data


def compute_staged_envelope_sha256(*, ciphertext: str, nonce: str, wrap_meta: str) -> str:
    """B2 canonical SHA-256 over verbatim wire strings, matching vault-sandbox byte-for-byte."""
    if not all(isinstance(v, str) and v for v in (ciphertext, nonce, wrap_meta)):
        raise StandardUpgradeContextError("staged envelope fields must be non-empty strings")
    payload = (
        _lp_bytes(ciphertext.encode("utf-8"))
        + _lp_bytes(nonce.encode("utf-8"))
        + _lp_bytes(wrap_meta.encode("utf-8"))
    )
    return hashlib.sha256(payload).hexdigest()


def is_allowed_verify_slot(slot: Any) -> bool:
    if not isinstance(slot, str):
        return False
    if slot in {
        "local:secp256k1:ecdsa",
        "local:secp256k1:taproot",
        "local:ed25519",
        "hd:0:evm",
        "hd:0:btc:p2pkh",
        "hd:0:btc:p2wpkh",
        "hd:0:btc:p2tr",
        "hd:0:solana",
    }:
        return True
    return _HD_EXTRA_SLOT.fullmatch(slot) is not None


def expected_verify_slots(mode: str, enabled_account_count: int | None = None) -> list[str]:
    if mode == "keypair-secp256k1":
        return ["local:secp256k1:ecdsa", "local:secp256k1:taproot"]
    if mode == "keypair-ed25519":
        return ["local:ed25519"]
    if mode != "hd-seed":
        raise StandardUpgradeContextError("unsupported upgrade key mode")
    count = 1 if enabled_account_count is None else enabled_account_count
    if type(count) is not int or not 1 <= count <= vault_hd.ACCOUNT_LIMIT:
        raise StandardUpgradeContextError("enabledAccountCount must be an integer 1..20")
    slots = ["hd:0:evm", "hd:0:btc:p2pkh", "hd:0:btc:p2wpkh", "hd:0:btc:p2tr", "hd:0:solana"]
    if count > 1:
        last = count - 1
        slots.extend([f"hd:{last}:evm", f"hd:{last}:btc:p2tr", f"hd:{last}:solana"])
    return slots


def build_key_upgrade_proof_message(
    *,
    verify_challenge_id: str,
    secret_id: str,
    name: str,
    proof_nonce_hex: str,
    actual_envelope_sha256_hex: str,
    slot: str,
) -> bytes:
    """B1 length-prefixed anti-oracle proof message matching vault-sandbox byte-for-byte."""
    try:
        vault_policy._id(verify_challenge_id, "verifyChallengeId")
        vault_policy._id(secret_id, "secretId")
    except vault_policy.PolicyContextError as exc:
        raise StandardUpgradeContextError(str(exc)) from exc
    if not isinstance(name, str) or not vault_crypto.is_valid_secret_name(name):
        raise StandardUpgradeContextError("invalid secret name for proof message")
    if not isinstance(proof_nonce_hex, str) or _HEX64.fullmatch(proof_nonce_hex) is None:
        raise StandardUpgradeContextError("invalid proofNonce for proof message")
    if not isinstance(actual_envelope_sha256_hex, str) or _HEX64.fullmatch(actual_envelope_sha256_hex) is None:
        raise StandardUpgradeContextError("invalid envelope digest for proof message")
    if not is_allowed_verify_slot(slot):
        raise StandardUpgradeContextError("invalid slot for proof message")
    return b"".join(
        [
            KEY_PROOF_DOMAIN,
            _lp_bytes(verify_challenge_id.encode("utf-8")),
            _lp_bytes(secret_id.encode("utf-8")),
            _lp_bytes(name.encode("utf-8")),
            _lp_bytes(bytes.fromhex(proof_nonce_hex)),
            _lp_bytes(bytes.fromhex(actual_envelope_sha256_hex)),
            _lp_bytes(slot.encode("utf-8")),
        ]
    )


def _validate_secp_pk_hex(value: Any, field: str) -> str:
    if not isinstance(value, str) or _SECP_PK_HEX.fullmatch(value) is None:
        raise StandardUpgradeContextError(f"{field} must be 33-byte compressed lowercase hex")
    try:
        vault_hd._public_key(value, "evm")
    except ValueError as exc:
        raise StandardUpgradeContextError(f"{field} is not a valid secp256k1 point") from exc
    return value


def _validate_ed_pk_hex(value: Any, field: str) -> str:
    if not isinstance(value, str) or _HEX64.fullmatch(value) is None:
        raise StandardUpgradeContextError(f"{field} must be 32-byte lowercase hex")
    try:
        vault_hd._public_key(value, "solana")
    except ValueError as exc:
        raise StandardUpgradeContextError(f"{field} is not a valid ed25519 point") from exc
    return value


def validate_key_context(value: Any) -> dict[str, Any]:
    """Validate v1 signing-key / HD-wallet upgrade context matching vault-sandbox/src/standardUpgradeKey.ts."""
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
        raise StandardUpgradeContextError("key upgrade context has invalid fields")
    if type(value["v"]) is not int or value["v"] != 1 or value["purpose"] != KEY_PURPOSE:
        raise StandardUpgradeContextError("unsupported key upgrade context version or purpose")
    try:
        vault_policy._id(value["challengeId"], "challengeId")
        vault_policy.credential_bytes(value["nonce"], nonce=True)
        vault_policy.expiry_datetime(value["expiresAt"])
    except vault_policy.PolicyContextError as exc:
        raise StandardUpgradeContextError(str(exc)) from exc
    _label(value["rpId"], "rpId", maximum=253)
    _label(value["origin"], "origin", maximum=2048)
    validate_recipient_public_key_sha256(value["recipientPublicKeySha256"])

    target = value["target"]
    if not isinstance(target, dict):
        raise StandardUpgradeContextError("target must be an object")
    mode = target.get("mode")
    if mode == "keypair-secp256k1":
        if set(target) != {"secretId", "name", "mode", "expectedPublicKey", "addresses"}:
            raise StandardUpgradeContextError("secp256k1 target has invalid fields")
        pk = _validate_secp_pk_hex(target["expectedPublicKey"], "target.expectedPublicKey")
        derived = vault_addresses.derive_addresses(pk)
        addrs = target["addresses"]
        if (
            not isinstance(addrs, dict)
            or set(addrs) != {"eth", "btc_legacy", "btc_segwit", "btc_taproot"}
            or any(addrs[k] != derived[k] for k in ("eth", "btc_legacy", "btc_segwit", "btc_taproot"))
        ):
            raise StandardUpgradeContextError("target.addresses disagree with derived secp256k1 addresses")
    elif mode == "keypair-ed25519":
        if set(target) != {"secretId", "name", "mode", "expectedPublicKey", "addresses"}:
            raise StandardUpgradeContextError("ed25519 target has invalid fields")
        pk = _validate_ed_pk_hex(target["expectedPublicKey"], "target.expectedPublicKey")
        derived_sol = vault_solana.address(pk)
        addrs = target["addresses"]
        if not isinstance(addrs, dict) or set(addrs) != {"solana"} or addrs.get("solana") != derived_sol:
            raise StandardUpgradeContextError("target.addresses disagree with derived ed25519 address")
    elif mode == "hd-seed":
        if set(target) != {
            "secretId",
            "name",
            "mode",
            "enabledAccountCount",
            "expectedAccount0",
            "account0Addresses",
        }:
            raise StandardUpgradeContextError("hd-seed target has invalid fields")
        count = target["enabledAccountCount"]
        if type(count) is not int or not 1 <= count <= vault_hd.ACCOUNT_LIMIT:
            raise StandardUpgradeContextError("target.enabledAccountCount must be an integer 1..20")
        acct0 = target["expectedAccount0"]
        if not isinstance(acct0, dict) or set(acct0) != {"evm", "bitcoin", "solana"}:
            raise StandardUpgradeContextError("target.expectedAccount0 has invalid fields")
        evm = _validate_secp_pk_hex(acct0["evm"], "target.expectedAccount0.evm")
        btc = _validate_secp_pk_hex(acct0["bitcoin"], "target.expectedAccount0.bitcoin")
        sol = _validate_ed_pk_hex(acct0["solana"], "target.expectedAccount0.solana")
        derived_eth = vault_addresses.derive_addresses(evm)["eth"]
        derived_p2tr = vault_addresses.derive_addresses(btc)["btc_taproot"]
        derived_sol = vault_solana.address(sol)
        addrs = target["account0Addresses"]
        if (
            not isinstance(addrs, dict)
            or set(addrs) != {"eth", "btc_taproot", "solana"}
            or addrs.get("eth") != derived_eth
            or addrs.get("btc_taproot") != derived_p2tr
            or addrs.get("solana") != derived_sol
        ):
            raise StandardUpgradeContextError("target.account0Addresses disagree with derived account-0 addresses")
    else:
        raise StandardUpgradeContextError("unsupported key upgrade mode")

    try:
        vault_policy._id(target["secretId"], "target.secretId")
    except vault_policy.PolicyContextError as exc:
        raise StandardUpgradeContextError(str(exc)) from exc
    name = _label(target["name"], "target.name", maximum=256)
    if not vault_crypto.is_valid_secret_name(name):
        raise StandardUpgradeContextError("invalid target secret name")

    factors = value["factors"]
    if not isinstance(factors, list) or not 1 <= len(factors) <= MAX_KEY_CONTEXT_BYTES // 16:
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
    if len(canonical.encode("utf-8")) > MAX_KEY_CONTEXT_BYTES:
        raise StandardUpgradeContextError("key upgrade context exceeds the 128 KiB limit")
    return value


def key_challenge_bytes(context: Any) -> bytes:
    validated = validate_key_context(context)
    try:
        encoded = vault_policy.canonical_json(validated).encode("utf-8")
    except vault_policy.PolicyContextError as exc:
        raise StandardUpgradeContextError(str(exc)) from exc
    return hashlib.sha256(KEY_DOMAIN + encoded).digest()


def key_commit_binding_hash(
    *,
    commit_token: str,
    secret_id: str,
    secret_updated_at: str,
    secret_use_count: int,
    secret_last_used_at: str | None,
    mode: str,
    expected_public_summary: Any,
    recipient_pubkey_sha256: str,
    owner_session_binding: str,
    rp_id: str,
    origin: str,
    secret_state_hash: str | None = None,
    root_sha256: str | None = None,
    requires_root_attestation: bool | None = None,
) -> str:
    """Compute canonical SHA-256 hex digest binding a signing-key commit token to 3-field CAS & identity."""
    payload: dict[str, Any] = {
        "v": 1,
        "token": commit_token,
        "secret_id": secret_id,
        "secret_updated_at": secret_updated_at,
        "secret_use_count": int(secret_use_count),
        "secret_last_used_at": secret_last_used_at,
        "mode": mode,
        "expected_public_summary": expected_public_summary,
        "recipient_pubkey_sha256": recipient_pubkey_sha256,
        "owner_session_binding": owner_session_binding,
        "rp_id": rp_id,
        "origin": origin,
    }
    if secret_state_hash is not None:
        payload["secret_state_hash"] = secret_state_hash
    if root_sha256 is not None:
        payload["root_sha256"] = root_sha256
    if requires_root_attestation is not None:
        payload["requires_root_attestation"] = bool(requires_root_attestation)
    encoded = vault_policy.canonical_json(payload).encode("utf-8")
    return hashlib.sha256(KEY_COMMIT_BINDING_DOMAIN + encoded).hexdigest()
