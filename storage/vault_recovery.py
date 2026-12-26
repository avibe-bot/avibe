"""Public recovery wire only. Paper codes, VMKs and recovery signing keys stay in the sandbox."""
from __future__ import annotations

import base64
import hashlib
import json
import re
from functools import lru_cache
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from storage import vault_policy, vault_webauthn

SETUP_REGISTER = "vault-setup-register"
SETUP = "vault-setup-commit"
ENROLL = "vault-recovery-enroll"
ROTATE = "vault-recovery-rotate"
AUTHORIZE = "vault-passkey-recover-authorize"
REGISTER = "vault-passkey-recover-register"
VERIFY = "vault-passkey-recover-verify"
CONTEXT_DOMAINS = {
    SETUP: b"avibe:vault:setup-commit-context:v1\n",
    ENROLL: b"avibe:vault:recovery-context:v1\n",
    ROTATE: b"avibe:vault:recovery-context:v1\n",
    AUTHORIZE: b"avibe:vault:passkey-recover-context:v1\n",
    VERIFY: b"avibe:vault:passkey-recover-context:v1\n",
}
CHALLENGE_DOMAINS = {
    SETUP: b"avibe:vault:setup-commit:v1\n",
    ENROLL: b"avibe:vault:recovery-enroll:v1\n",
    ROTATE: b"avibe:vault:recovery-rotate:v1\n",
    VERIFY: b"avibe:vault:passkey-recover-verify:v1\n",
}
PROOF_DOMAIN = b"avibe:vault:recovery-proof:v1\n"
AUTHORIZE_DOMAIN = b"avibe:vault:passkey-recover-authorize:v1\n"
OPERATIONS = (*CONTEXT_DOMAINS, SETUP_REGISTER, REGISTER)

_COMMIT = {"tx_id", "challenge_id", "assertion"}
_PAYLOADS = {
    "setup": {
        "begin": set(), "stage": {"tx_id", "registration", "new_wrap_meta"},
        "commit": _COMMIT | {"recovery_signature"}, "cancel": {"tx_id"},
    },
    "recovery": {
        "begin": {"action_kind"}, "stage": {"tx_id", "new_wrap_meta", "tag1"},
        "commit": _COMMIT | {"recovery_signature", "tag2"}, "cancel": {"tx_id"},
    },
    "recover": {
        "begin": set(), "authorize": {"tx_id", "challenge_id", "recovery_signature"},
        "stage": {"tx_id", "registration", "new_wrap_meta", "tag1"},
        "commit": _COMMIT | {"tag2"}, "cancel": {"tx_id"},
    },
}


def valid_payload(flow: str, action: str, payload: Any) -> bool:
    if not isinstance(payload, dict) or set(payload) != _PAYLOADS.get(flow, {}).get(action):
        return False
    for key, value in payload.items():
        if key in ("registration", "assertion"):
            if not isinstance(value, dict):
                return False
        elif not isinstance(value, str) or not value:
            return False
        elif key in ("tag1", "tag2") and not re.fullmatch("[0-9a-f]{64}", value):
            return False
        elif key == "action_kind" and value not in ("enroll", "rotate"):
            return False
    return True


def _decode(value: Any, length: int, *, url: bool = False) -> bytes:
    if not isinstance(value, str) or len(value) > 4 * ((length + 2) // 3):
        raise ValueError("invalid recovery encoding")
    if url:
        raw = base64.urlsafe_b64decode(value + "==")
        canonical = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    else:
        raw = base64.b64decode(value, validate=True)
        canonical = vault_webauthn.b64encode(raw)
    if len(raw) != length or value != canonical:
        raise ValueError("noncanonical recovery encoding")
    return raw


def validate_root_box(box: Any) -> None:
    if (not isinstance(box, dict) or set(box) != {"v", "nonce", "ciphertext"}
            or type(box["v"]) is not int or box["v"] != 1):
        raise ValueError("invalid root box")
    _decode(box["nonce"], 12)
    ciphertext = box["ciphertext"]
    if not isinstance(ciphertext, str) or len(ciphertext) > vault_policy.MAX_CONTEXT_BYTES:
        raise ValueError("invalid root box encoding")
    raw = base64.b64decode(ciphertext, validate=True)
    if vault_webauthn.b64encode(raw) != ciphertext or len(raw) < 16:
        raise ValueError("invalid root box encoding")


# Strict public-input checks only. As in scripts/desktop_sums_verify.py, use
# RFC 8032 §5.1.3 decoding and extended coordinates (X,Y,Z,T) for subgroup
# membership. Never use this variable-time arithmetic for secret operands.
_P = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, -1, _P) % _P
_SQRT_MINUS_ONE = pow(2, (_P - 1) // 4, _P)
_Point = tuple[int, int, int, int]


def _point(encoded: bytes) -> _Point:
    n = int.from_bytes(encoded, "little")
    y, sign = n % 2**255, n >> 255
    if y >= _P:
        raise ValueError("noncanonical Ed25519 point")
    yy = y * y % _P
    xx = (yy - 1) * pow(_D * yy + 1, -1, _P) % _P
    x = pow(xx, (_P + 3) // 8, _P)
    if x * x % _P != xx:
        x = x * _SQRT_MINUS_ONE % _P
    if x * x % _P != xx or (x == 0 and sign):
        raise ValueError("invalid Ed25519 point")
    if x % 2 != sign:
        x = _P - x
    return x, y, 1, x * y % _P


def _add(left: _Point, right: _Point) -> _Point:
    x, y, z, t = left
    u, v, w, s = right
    a, b = (y - x) * (v - u), (y + x) * (v + u)
    c, d = 2 * _D * t * s, 2 * z * w
    e, f, g, h = (b - a) % _P, (d - c) % _P, (d + c) % _P, (b + a) % _P
    return e * f % _P, g * h % _P, f * g % _P, e * h % _P


def _multiple_is_identity(point: _Point, scalar: int) -> bool:
    result = (0, 1, 1, 0)
    while scalar:
        if scalar & 1:
            result = _add(result, point)
        point = _add(point, point)
        scalar >>= 1
    x, y, z, _ = result
    return x == 0 and y == z and z != 0


@lru_cache(maxsize=32)  # The same public key occurs on every row and extra field.
def _validate_public_key(encoded: bytes) -> None:
    point = _point(encoded)
    if _multiple_is_identity(point, 8) or not _multiple_is_identity(point, _L):
        raise ValueError("invalid Ed25519 public key subgroup")


def validate_recovery(base: dict) -> dict:
    if not isinstance(base, dict):
        raise ValueError("invalid recovery root")
    validate_root_box(base.get("root_meta"))
    copy = base.get("recovery")
    if (not isinstance(copy, dict)
            or set(copy) != {"v", "kdf", "copy_id", "scope_id", "salt", "nonce", "wrapped", "auth_public_key"}
            or type(copy["v"]) is not int or copy["v"] != 1 or copy["kdf"] != "recovery-hkdf-sha256"):
        raise ValueError("invalid recovery copy")
    for field in ("copy_id", "scope_id"):
        _decode(copy[field], 16, url=True)
    for field, length in (("salt", 32), ("nonce", 12), ("wrapped", 48)):
        _decode(copy[field], length)
    _validate_public_key(_decode(copy["auth_public_key"], 32))
    if len(vault_policy.canonical_json(copy).encode("ascii")) != 330:
        raise ValueError("invalid recovery size")
    return copy


def pack_root(base: dict) -> str:
    """Use a single extension order for setup and all serialized record projections."""
    packed = {k: v for k, v in base.items() if k not in ("root_meta", "recovery")}
    packed.update(recovery=base["recovery"], root_meta=base["root_meta"])
    return json.dumps(packed, ensure_ascii=False, separators=(",", ":"))


def status(wrap_meta: str | None) -> dict:
    sheet_id = None
    if wrap_meta:
        try:
            copy = validate_recovery(json.loads(wrap_meta))
            sheet_id = _decode(copy["copy_id"], 16, url=True)[:4].hex().upper()
        except (ValueError, TypeError, RecursionError):
            pass  # An unreadable extension must not disable ordinary legacy reads.
    return {"has_recovery_code": sheet_id is not None, "recovery_sheet_id": sheet_id}


def context(state: dict, base: dict, purpose: str) -> dict:
    """Build the exact unsigned context from the reserved transaction, never from echoed client facts."""
    copy = validate_recovery(base)
    result = {
        "purpose": purpose, "tx_id": state["tx_id"], "nonce": state["nonce"], "expires_at": state["expires_at"],
        "copy_id": copy["copy_id"], "auth_public_key": copy["auth_public_key"],
    }
    if purpose == SETUP:
        result.update(registration_sha256=state["registration_sha256"], candidate_root_sha256=state["new_root_sha256"])
    elif purpose in (ENROLL, ROTATE):
        result.update(old_root_sha256=state["old_root_sha256"], new_root_sha256=state["new_root_sha256"])
    elif purpose in (AUTHORIZE, VERIFY):
        result.update({k: state[k] for k in ("challenge_id", "rp_id", "origin", "vault_host", "old_root_sha256")})
        if purpose == VERIFY:
            factor = state["new_factor"]
            result.update(new_root_sha256=state["new_root_sha256"], server_nonce=state["server_nonce"],
                          protected_count=state["protected_count"],
                          factor={"factor_id": factor["id"], "credential_id": factor["credential_id"]})
    else:
        raise ValueError("invalid recovery purpose")
    return result


def sign_context(unsigned: dict, key: dict[str, str]) -> dict[str, str]:
    signer = Ed25519PrivateKey.from_private_bytes(base64.b64decode(key["privateKey"], validate=True))
    message = CONTEXT_DOMAINS[unsigned["purpose"]] + vault_policy.canonical_json(unsigned).encode()
    return {"alg": "ed25519", "keyId": key["keyId"], "value": vault_webauthn.b64encode(signer.sign(message))}


def challenge_hash(unsigned: dict) -> str:
    message = CHALLENGE_DOMAINS[unsigned["purpose"]] + vault_policy.canonical_json(unsigned).encode()
    return vault_webauthn.challenge_hash(hashlib.sha256(message).digest())


def proof_message(unsigned: dict) -> bytes:
    purpose = unsigned.get("purpose")
    common = {"purpose", "tx_id", "copy_id", "auth_public_key", "nonce", "expires_at"}
    extra = {
        AUTHORIZE: {"challenge_id", "rp_id", "origin", "vault_host", "old_root_sha256"},
        SETUP: {"registration_sha256", "candidate_root_sha256"},
        ENROLL: {"old_root_sha256", "new_root_sha256"},
        ROTATE: {"old_root_sha256", "new_root_sha256"},
    }
    if (not isinstance(purpose, str) or purpose not in extra or set(unsigned) != common | extra[purpose]
            or any(not isinstance(value, str) or not value for value in unsigned.values())):
        raise ValueError("invalid recovery proof context")
    _decode(unsigned["nonce"], 32, url=True)
    _decode(unsigned["tx_id"], 32, url=True)
    vault_policy.expiry_datetime(unsigned["expires_at"])
    for field in extra[purpose]:
        if field.endswith("_sha256") and not re.fullmatch("[0-9a-f]{64}", unsigned[field]):
            raise ValueError("invalid recovery digest")
    if purpose == AUTHORIZE:
        return AUTHORIZE_DOMAIN + vault_policy.canonical_json(unsigned).encode()
    proof = {k: unsigned[k] for k in common}
    if purpose == SETUP:
        proof.update(old_root_sha256=None, candidate_root_sha256=unsigned["candidate_root_sha256"])
    else:
        proof.update(old_root_sha256=unsigned["old_root_sha256"], candidate_root_sha256=unsigned["new_root_sha256"])
    return PROOF_DOMAIN + vault_policy.canonical_json(proof).encode()


def verify_signature(base: dict, unsigned: dict, signature: str) -> None:
    """Only the root copy selects this key. Never register it as a WebAuthn factor."""
    copy = validate_recovery(base)
    if not isinstance(unsigned, dict) or any(unsigned.get(k) != copy[k] for k in ("auth_public_key", "copy_id")):
        raise ValueError("wrong recovery copy")
    sig = _decode(signature, 64)
    _point(sig[:32])
    if int.from_bytes(sig[32:], "little") >= _L:
        raise ValueError("noncanonical Ed25519 scalar")
    key = Ed25519PublicKey.from_public_bytes(_decode(copy["auth_public_key"], 32))
    try:
        key.verify(sig, proof_message(unsigned))
    except InvalidSignature as exc:
        raise ValueError("invalid recovery proof") from exc
