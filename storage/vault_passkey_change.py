"""Public wire contract of vault-sandbox/src/passkeyRotate.ts. No VMK or PRF material."""
from __future__ import annotations

import base64
import hashlib
import re
import secrets
from typing import Any

from storage import vault_passkey_compat, vault_policy, vault_protected_hd, vault_setup, vault_webauthn

META_KEY = "vault.passkey_change_staged.v1"
AUTHORIZE = "vault-passkey-rotate-authorize"
REGISTER = "vault-passkey-rotate-register"
VERIFY = "vault-passkey-rotate-verify"
DOMAINS = {
    AUTHORIZE: b"avibe:vault:passkey-rotate:v1\n",
    VERIFY: b"avibe:vault:passkey-rotate-verify:v1\n",
}
SIGNATURE_DOMAIN = b"avibe:vault:passkey-rotate-context:v1\n"
TAG = re.compile(r"[0-9a-f]{64}")
PAYLOADS = {
    "begin": set(),
    "authorize": {"rotation_id", "challenge_id", "assertion"},
    "stage": {"rotation_id", "registration", "new_wrap_meta", "tag1"},
    "commit": {"rotation_id", "challenge_id", "assertion", "tag2"},
    "cancel": {"rotation_id"},
}


def valid_payload(action: str, payload: Any) -> bool:
    if not isinstance(payload, dict) or action not in PAYLOADS:
        return False
    if action == "cancel" and not payload:
        return True
    if set(payload) != PAYLOADS[action]:
        return False
    for key, value in payload.items():
        if key in ("registration", "assertion"):
            if not isinstance(value, dict):
                return False
        elif not isinstance(value, str) or not value or (key in ("tag1", "tag2") and not TAG.fullmatch(value)):
            return False
    return True


def challenge_hash(unsigned: dict) -> str:
    wire = vault_policy.canonical_json(unsigned).encode()
    challenge = hashlib.sha256(DOMAINS[unsigned["purpose"]] + wire).digest()
    return vault_webauthn.challenge_hash(challenge)


def sign_context(unsigned: dict, key: dict[str, str]) -> dict[str, str]:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    signer = Ed25519PrivateKey.from_private_bytes(base64.b64decode(key["privateKey"], validate=True))
    message = SIGNATURE_DOMAIN + vault_policy.canonical_json(unsigned).encode()
    return {"alg": "ed25519", "keyId": key["keyId"], "value": vault_webauthn.b64encode(signer.sign(message))}


def fresh_handle(old_scope: str | None, current: bytes | None) -> bytes:
    # Assertion userHandle, if supplied, has already been verified against these aliases.
    reserved = {current, vault_webauthn.LEGACY_WEBAUTHN_USER_HANDLE}
    if old_scope:
        reserved.add(old_scope.encode())
        try:
            reserved.add(vault_webauthn.b64decode(old_scope))
        except vault_webauthn.WebAuthnVerificationError:
            pass  # Released scopes can be arbitrary labels.
    for _ in range(8):
        raw = secrets.token_bytes(32)
        if raw not in reserved and vault_webauthn.b64encode(raw) != old_scope:
            return raw
    raise ValueError("no distinct handle")


class UnsupportedRootExtension(ValueError):
    pass


def check_root_keys(base: dict, *, allow_compat: bool) -> None:
    allowed = {"v", "copies", "rp_id", "vault_user_handle", "root_meta"}
    if allow_compat:
        allowed.add("passkey_compat")
    if set(base) - allowed:
        raise UnsupportedRootExtension("unknown root extension")
    try:
        vault_policy.canonical_json(base)
    except vault_policy.PolicyContextError as exc:
        raise UnsupportedRootExtension("unrepresentable root extension") from exc


def validate_old_root(base: dict, rp_id: str) -> None:
    check_root_keys(base, allow_compat=True)
    _validate_primary(base, rp_id)
    vault_passkey_compat.validate_entries(base)


def validate_new_root(base: dict, rp_id: str) -> None:
    check_root_keys(base, allow_compat=False)
    _validate_primary(base, rp_id)


def _validate_primary(base: dict, rp_id: str) -> None:
    if (base.get("rp_id", rp_id) != rp_id or len(base["copies"]) != 1
            or set(base["copies"][0]) != {"kind", "kdf", "credential_id", "prf_salt", "nonce", "wrapped"}):
        raise ValueError("unsupported rotation root")
    handle = base.get("vault_user_handle", "legacy")
    if (not isinstance(handle, str) or not 1 <= len(handle) <= 256
            or re.search(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", handle)):
        raise ValueError("invalid scope")
    if "root_meta" in base:
        box = base["root_meta"]
        if (not isinstance(box, dict) or set(box) != {"v", "nonce", "ciphertext"}
                or type(box["v"]) is not int or box["v"] != 1):
            raise ValueError("invalid root box")
        for field in ("nonce", "ciphertext"):
            raw = base64.b64decode(box[field], validate=True)
            if (vault_webauthn.b64encode(raw) != box[field]
                    or (len(raw) != 12 if field == "nonce" else len(raw) < 16)):
                raise ValueError("invalid root box encoding")


def replacement_base(raw: str, parsed: dict, state: dict) -> dict:
    base = vault_protected_hd.root_meta(raw)  # Strict, canonical fixed-length copy encodings.
    validate_new_root(base, state["rp_id"])
    vault_setup.base_wrap_meta(parsed)
    if (base != parsed or base.get("rp_id") != state["rp_id"]
            or base.get("vault_user_handle") != state["new_user_handle"]
            or ("root_meta" in base) != state["had_root_meta"]
            or vault_policy.identity_hash(base) == state["old_root_sha256"]):
        raise ValueError("invalid replacement root")
    return base
