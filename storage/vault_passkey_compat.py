"""Closed public wire formats for same-credential pairing. No key custody."""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from datetime import datetime
from typing import Any

from cryptography.hazmat.primitives.asymmetric import ec

from storage import vault_policy, vault_webauthn

META_KEY = "vault.passkey_compat_staged.v1"
MAX_COPIES = 4
DEVICES = ("ios", "ipados", "macos", "windows", "linux", "android", "other")
# Existing entries bind this token verbatim in their AAD. Only writers and
# diagnostics are restricted to the classes this release can produce.
_STORED_DEVICE = re.compile(r"[a-z0-9_-]{1,32}")
DOMAINS = {
    "passkey_compat_b1": b"avibe:compat-pair-b1:v1\n",
    "passkey_compat_a": b"avibe:compat-pair-a:v1\n",
    "passkey_compat_b2": b"avibe:compat-commit-b2:v1\n",
}
PAYLOADS = {
    "begin": {"expected_old_root_sha256", "commit_b", "device_class", "replace_copy_id"},
    "b1-authorize": {"tx_id", "challenge_id_b1", "assertion_b1"},
    "helper-init": {"tx_id", "expected_old_root_sha256", "expected_commit_b", "epk_a", "r_a"},
    "reveal-b": {"tx_id", "epk_b", "r_b"},
    "transfer": {"tx_id", "challenge_id_a", "assertion_a", "transfer_nonce", "encrypted_vmk"},
    "stage": {"tx_id", "new_wrap_meta", "added_copy_id", "tag1"},
    "commit": {"tx_id", "challenge_id_b2", "assertion_b2", "tag2"},
    "cancel": {"expected_tx_id"},
}
# The current state permits just one forward edge. Cancel is owner-scoped.
TRANSITIONS = {
    "b1-authorize": ("awaiting_b1", "initiator", "awaiting_helper"),
    "helper-init": ("awaiting_helper", None, "awaiting_reveal"),
    "reveal-b": ("awaiting_reveal", "initiator", "ready_for_helper_approve"),
    "transfer": ("ready_for_helper_approve", "helper", "transferred"),
    "stage": ("transferred", "initiator", "staged"),
    "commit": ("staged", "initiator", "committed"),
}


class Error(Exception):
    def __init__(self, code: str, status: int = 409):
        super().__init__(code)
        self.code = code
        self.status = status


class Abort(Error):
    """Terminal integrity conflict; the caller must commit scoped retirement."""


def _bytes(value: str, size: int) -> bytes:
    if not isinstance(value, str) or len(value) != 4 * ((size + 2) // 3):
        raise ValueError("invalid length")
    raw = base64.b64decode(value, validate=True)
    if len(raw) != size or vault_webauthn.b64encode(raw) != value:
        raise ValueError("noncanonical encoding")
    return raw


def validate_entries(base: dict) -> None:
    if "passkey_compat" not in base:
        return
    entries = base["passkey_compat"]
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_COPIES:
        raise ValueError("invalid copy count")
    primary = base["copies"][0]
    seen = set()
    for entry in entries:
        if (not isinstance(entry, dict) or set(entry) != {
            "v", "kdf", "credential_id", "prf_salt", "copy_id", "nonce", "wrapped", "created_at", "device_class",
        } or type(entry["v"]) is not int or entry["v"] != 1
                or not isinstance(entry["device_class"], str) or not _STORED_DEVICE.fullmatch(entry["device_class"])
                or any(entry[k] != primary[k] for k in ("kdf", "credential_id", "prf_salt"))):
            raise ValueError("invalid copy")
        copy_id = entry["copy_id"]
        if (not isinstance(copy_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{22}", copy_id)
                or base64.urlsafe_b64encode(base64.urlsafe_b64decode(copy_id + "==")).decode()[:-2] != copy_id
                or copy_id in seen):
            raise ValueError("invalid copy id")
        seen.add(copy_id)
        _bytes(entry["nonce"], 12)
        _bytes(entry["wrapped"], 48)
        stamp = entry["created_at"]
        if not isinstance(stamp, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", stamp):
            raise ValueError("invalid creation time")
        datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")


def check_append(old: dict, new: dict, payload: dict, device: str) -> None:
    # Both roots have passed the named-key validator. Only the root box and
    # the appended copy may change. Compare canonical bytes, not Python ==.
    def fixed(root):
        return vault_policy.canonical_json({k: v for k, v in root.items() if k not in ("passkey_compat", "root_meta")})

    entries = new.get("passkey_compat", [])
    previous = old.get("passkey_compat", [])
    if (fixed(old) != fixed(new) or ("root_meta" in new) != ("root_meta" in old)
            or ("root_meta" in old and new["root_meta"]["nonce"] == old["root_meta"]["nonce"])
            or len(entries) != len(previous) + 1
            or vault_policy.canonical_json(entries[:-1]) != vault_policy.canonical_json(previous)
            or device not in DEVICES or entries[-1]["device_class"] != device
            or entries[-1]["copy_id"] != payload["added_copy_id"]
            or any(entries[-1]["nonce"] == item["nonce"] for item in [*old["copies"], *previous])):
        raise ValueError("not a single append")


def validate_payload(action: str, payload: Any) -> None:
    if not isinstance(payload, dict) or set(payload) != PAYLOADS.get(action) or payload.get("replace_copy_id") is not None:
        raise Error("invalid_request", 400)
    for key, value in payload.items():
        if key == "replace_copy_id":
            continue
        if key.startswith("assertion_"):
            if not isinstance(value, dict):
                raise Error("invalid_request", 400)
            continue
        if not isinstance(value, str) or not value or len(value) > (65536 if key == "new_wrap_meta" else 256):
            raise Error("invalid_request", 400)
        if key in ("expected_old_root_sha256", "expected_commit_b", "commit_b", "tag1", "tag2"):
            if not re.fullmatch(r"[0-9a-f]{64}", value):
                raise Error("invalid_request", 400)
        if key == "device_class" and value not in DEVICES:
            raise Error("invalid_request", 400)
        if key in ("epk_a", "epk_b"):
            point = _bytes(value, 65)
            ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point)
        if key in ("r_a", "r_b", "transfer_nonce", "encrypted_vmk"):
            _bytes(value, {"transfer_nonce": 12, "encrypted_vmk": 48}.get(key, 32))


def validate_assertion(assertion: dict, credential_id: str) -> None:
    response = assertion.get("response")
    raw_id = vault_policy.credential_bytes(credential_id)
    if (set(assertion) != {"id", "rawId", "type", "response"} or assertion["type"] != "public-key"
            or assertion["rawId"] != credential_id
            or assertion["id"] != base64.urlsafe_b64encode(raw_id).rstrip(b"=").decode()
            or not isinstance(response, dict)
            or set(response) != {"clientDataJSON", "authenticatorData", "signature", "userHandle"}):
        raise ValueError("invalid assertion")
    for key, value in response.items():
        if key == "userHandle" and value is None:
            continue
        if (not isinstance(value, str) or not 1 <= len(value) <= 16384
                or vault_webauthn.b64encode(base64.b64decode(value, validate=True)) != value):
            raise ValueError("invalid assertion bytes")


def commitment(old_root_sha256: str, credential_id: str, epk_b: str, r_b: str) -> str:
    wire = vault_policy.canonical_json({
        "old_root_sha256": old_root_sha256, "credential_id": credential_id, "epk_b": epk_b, "r_b": r_b,
    })
    return hashlib.sha256(b"avibe:compat-sas-commit-b:v1\n" + wire.encode()).hexdigest()


def context(state: dict, tap: str, challenge_id: str) -> dict:
    result = {
        "kind": f"passkey_compat_{tap}", "v": 1, "txId": state["tx_id"], "challengeId": challenge_id,
        "rpId": state["rp_id"], "origin": state["origin"], "credentialId": state["factor"]["credential_id"],
        "oldRootSha256": state["old_root_sha256"], "replaceCopyId": None, "expiresAt": state["expires_at"],
    }
    if tap == "a":
        result.update(helperVaultHost=state["helper_vault_host"], epkA=state["epk_a"], epkB=state["epk_b"],
                      rA=state["r_a"], rB=state["r_b"])
    else:
        result["initiatorVaultHost"] = state["initiator_vault_host"]
    if tap == "b2":
        result.update(newRootSha256=state["new_root_sha256"], addedCopyId=state["added_copy_id"])
    else:
        result.update(commitB=state["commit_b"], deviceClass=state["device_class"])
    return result


def challenge_hash(unsigned: dict) -> str:
    wire = vault_policy.canonical_json(unsigned).encode()
    return vault_webauthn.challenge_hash(hashlib.sha256(DOMAINS[unsigned["kind"]] + wire).digest())


def bind(state: dict, role: str, binding: str, host: str) -> str:
    token = secrets.token_urlsafe(32)
    state[role + "_token_hash"] = hashlib.sha256(token.encode()).hexdigest()
    state[role + "_binding"] = binding
    state[role + "_vault_host"] = host
    return token


def has_role(state: dict, role: str, binding: str, token: str | None) -> bool:
    return bool(token and state.get(role + "_binding") == binding and hmac.compare_digest(
        state[role + "_token_hash"], hashlib.sha256(token.encode()).hexdigest(),
    ))


def active_tx(state: dict | None, binding: str, token: str | None) -> dict | None:
    if not state:
        return None
    fields = ["tx_id", "state", "expires_at"]
    phase = state["state"]
    if phase == "awaiting_helper":
        fields.extend(("device_class", "replace_copy_id", "wrap_meta", "old_root_sha256", "had_root_meta",
                       "protected_count", "factor", "commit_b", "context_b1", "assertion_b1"))
    elif phase == "ready_for_helper_approve" and has_role(state, "helper", binding, token):
        fields.extend(("epk_b", "r_b", "context_a"))
    elif has_role(state, "initiator", binding, token):
        if phase == "awaiting_reveal":
            fields.extend(("epk_a", "r_a"))
        elif phase == "transferred":
            fields.extend(("transfer_nonce", "encrypted_vmk", "assertion_a", "context_a", "sample_record", "protected_count"))
        elif phase == "staged":
            fields.extend(("new_wrap_meta", "added_copy_id", "context_b2", "sample_record"))
    return {key: state[key] for key in fields}


_CATEGORIES = {
    "device_class": DEVICES,
    "source_surface": ("web", "ios_app", "desktop_app"),
    "browser_family": ("safari", "chrome", "edge", "firefox", "ios_app", "desktop_app", "other"),
    "outcome_code": (
        "passkey_cancelled", "passkey_timeout", "passkey_transport_error", "passkey_prf_unavailable",
        "passkey_prf_weak_key", "passkey_uv_missing", "passkey_wrong_credential", "passkey_unwrap_failed_legacy",
        "passkey_copy_auth_failed", "staged_passkey_unwrap_failed", "vault_root_corrupted", "passkey_copy_switched",
    ),
}
_VERSION = re.compile(r"unknown|[0-9]{1,3}(?:\.[0-9]{1,3}){0,2}")


def diagnostic(payload: Any) -> tuple[str, dict]:
    fields = (*_CATEGORIES, "os_version", "browser_version", "copy_count")
    if (not isinstance(payload, dict) or set(payload) != set(fields)
            or any(payload[k] not in allowed for k, allowed in _CATEGORIES.items())
            or any(not isinstance(payload[k], str) or not _VERSION.fullmatch(payload[k])
                   for k in ("os_version", "browser_version"))
            or (payload["source_surface"] == "web" and payload["os_version"] != "unknown")
            or type(payload["copy_count"]) is not int or not 1 <= payload["copy_count"] <= 5):
        raise Error("invalid_request", 400)
    switched = payload["outcome_code"] == "passkey_copy_switched"
    event = "vault-passkey-copy-switched" if switched else "vault-passkey-unlock-failed"
    return event, {key: payload[key] for key in fields}
