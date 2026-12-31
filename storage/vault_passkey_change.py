"""Public wire contract of vault-sandbox/src/passkeyRotate.ts. No VMK or PRF material."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
from typing import Any

from storage import vault_policy, vault_protected_hd, vault_setup, vault_webauthn

META_KEY = "vault.passkey_change_staged.v1"
REVOKE_ROLLBACK = "vault.passkey_revoke_rollback.v1"
MAX_ROLLBACK_BYTES = 16 * 1024 * 1024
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
    "revoke": {"rotation_id", "new_wrap_meta", "rewrapped_records", "rewrapped_digest", "rollback_clear_commitment"},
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
    if action == "begin":
        return (not payload or payload == {"mode": "add"} or payload == {"mode": "replace"}
                or (set(payload) == {"mode", "target_factor_id"} and payload["mode"] == "replace"
                    and isinstance(payload["target_factor_id"], str) and bool(payload["target_factor_id"])))
    optional = {"rewrapped_records", "confirm_legacy_not_apple", "confirm_unverified_store"} if action == "stage" else set()
    if action == "revoke":
        optional = {"rollback_root_meta"}
    if set(payload) - optional != PAYLOADS[action]:
        return False
    for key, value in payload.items():
        if key in ("registration", "assertion", "rollback_root_meta"):
            if not isinstance(value, dict):
                return False
        elif key in ("confirm_legacy_not_apple", "confirm_unverified_store"):
            if type(value) is not bool:
                return False
        elif key == "rewrapped_records":
            if not isinstance(value, list):
                return False
        elif not isinstance(value, str) or not value or (
            key in ("tag1", "tag2", "rewrapped_digest", "rollback_clear_commitment") and not TAG.fullmatch(value)
        ):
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


def fresh_handle(old_scope: str | None, current: bytes | None, handles: list[str]) -> bytes:
    # Assertion userHandle, if supplied, has already been verified against these aliases.
    reserved = {current, vault_webauthn.LEGACY_WEBAUTHN_USER_HANDLE}
    reserved.update(vault_webauthn.decode_user_handle(handle) for handle in handles)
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


def surviving_base(meta: dict, index: int) -> dict:
    """Drop the outgoing slot by durable factor order, never by parsing its contents."""
    if not isinstance(meta, dict) or not isinstance(meta.get("copies"), list) or len(meta["copies"]) != 2:
        raise ValueError("missing paired custody root")
    return vault_setup.base_wrap_meta({**meta, "copies": [meta["copies"][index]]})


def validate_base(base: dict, rp_id: str) -> None:
    vault_setup.validate_copies(base.get("copies"))
    if (set(base) - {"v", "copies", "rp_id", "vault_user_handle", "root_meta"}
            or base.get("rp_id", rp_id) != rp_id
            or any(set(copy) != {"kind", "kdf", "credential_id", "prf_salt", "nonce", "wrapped"}
                   for copy in base["copies"])):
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
            if not isinstance(box[field], str) or len(box[field]) > vault_protected_hd.MAX_WRAP_BYTES:
                raise ValueError("invalid root box size")
            raw = base64.b64decode(box[field], validate=True)
            if (vault_webauthn.b64encode(raw) != box[field]
                    or (len(raw) != 12 if field == "nonce" else len(raw) < 16)):
                raise ValueError("invalid root box encoding")


def replacement_base(raw: str, parsed: dict, state: dict, old: dict, *, revoke: bool = False) -> dict:
    base = vault_setup.base_wrap_meta(parsed)
    vault_protected_hd.root_meta(raw)
    validate_base(base, state["rp_id"])
    copies = base["copies"]
    if len({copy["prf_salt"] for copy in copies}) != 1:
        raise ValueError("new copies must share one salt")
    adding = state["mode"] == "add"
    keeps_key = adding or len(old["copies"]) == 2
    scope = old.get("vault_user_handle") if keeps_key else None
    expected_scope = scope or (state["authorizing_handle"] if revoke else state["new_user_handle"])
    if (base != parsed or base.get("rp_id") != state["rp_id"]
            or base.get("vault_user_handle") != expected_scope
            or len(copies) != (2 if keeps_key and not revoke else 1)
            or ("root_meta" in base) != state["had_root_meta"]
            or vault_policy.identity_hash(base) == state["old_root_sha256"]
            or ("root_meta" in base and base["root_meta"]["nonce"] == old["root_meta"]["nonce"])):
        raise ValueError("invalid replacement root")
    if adding:
        if copies[0] != old["copies"][0]:
            raise ValueError("original copy changed")
    elif keeps_key:
        survivor = state["authorizer"]["credentialId"]
        prior = old["copies"][state["survivor_index"]]
        retained = next((c for c in copies if c["credential_id"] == survivor), None)
        if (not retained or retained["prf_salt"] != prior["prf_salt"] or retained["nonce"] == prior["nonce"]
                or retained["wrapped"] == prior["wrapped"]):
            raise ValueError("invalid surviving copy")
    elif not state["legacy_wire"] and copies[0]["prf_salt"] == old["copies"][0]["prf_salt"]:
        raise ValueError("replacement salt reused")
    return base


def rollback_base(state: dict, old: dict, new: dict, payload: dict) -> dict:
    """The recovery box is sealed for the old VMK with survivor-only AAD."""
    if ("rollback_root_meta" in payload) != state["had_root_meta"]:
        raise ValueError("rollback metadata presence mismatch")
    base = surviving_base(old, state["survivor_index"])
    if state["had_root_meta"]:
        base["root_meta"] = payload["rollback_root_meta"]
        validate_base(base, state["rp_id"])
        if base["root_meta"]["nonce"] in (old["root_meta"]["nonce"], new["root_meta"]["nonce"]):
            raise ValueError("rollback nonce reused")
        vault_protected_hd.root_meta(vault_policy.canonical_json(base))
    return base


def records_digest(records: list[dict]) -> str:
    return hashlib.sha256(vault_policy.canonical_json(records).encode()).hexdigest()


def checked_rewraps(headers: list[dict], records: list) -> list[dict]:
    """Join by record identity, never by client order. These DEKs share one VMK."""
    if not isinstance(records, list) or len(records) != len(headers) or any(
        not isinstance(r, dict) or not isinstance(r.get("record_key"), str) for r in records
    ):
        raise ValueError("invalid record set")
    ordered = sorted(records, key=lambda r: r["record_key"])
    nonces = set()
    for old, item in zip(headers, ordered, strict=True):
        if (set(item) != {"record_key", "name", "field", "dek_nonce", "wrapped_dek"}
                or any(item[k] != old[k] for k in ("record_key", "name", "field"))
                or item["dek_nonce"] == old["dek_nonce"] or item["wrapped_dek"] == old["wrapped_dek"]):
            raise ValueError("record mismatch")
        for key, size in (("dek_nonce", 12), ("wrapped_dek", 48)):
            value = item[key]
            raw = base64.b64decode(value, validate=True) if isinstance(value, str) else b""
            if len(raw) != size or vault_webauthn.b64encode(raw) != value:
                raise ValueError("invalid DEK encoding")
        if item["dek_nonce"] in nonces:
            raise ValueError("duplicate DEK nonce")
        nonces.add(item["dek_nonce"])
    return ordered


def splice(raw: str, base: dict, rewrap: dict | None) -> str:
    meta = vault_protected_hd.parse_wrap(raw)
    packed = dict(base)
    packed.update((k, v) for k, v in meta.items() if k in vault_setup.RECORD_FIELDS)
    if rewrap is not None:
        packed.update(dek_nonce=rewrap["dek_nonce"], wrapped_dek=rewrap["wrapped_dek"])
    result = json.dumps(packed, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    vault_protected_hd.parse_wrap(result)  # Don't strand a near-limit envelope.
    return result
