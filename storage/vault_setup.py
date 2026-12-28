"""Opaque shared-root projection; no VMK, PRF output or private key handling."""
from __future__ import annotations

import base64
import json
from typing import Any

from storage import vault_policy, vault_webauthn

META_KEY = "vault.setup.v1"
RECORD_FIELDS = {"scheme", "record_meta", "wrapped_dek", "dek_nonce"}


class SetupMetadataError(ValueError):
    pass


def validate_copies(copies: Any, *, legacy_single: bool = False) -> None:
    if not isinstance(copies, list) or not 1 <= len(copies) <= 2:
        raise SetupMetadataError("shared Vault root requires one or two Passkey copies")
    for item in copies:
        if (not isinstance(item, dict) or item.get("kind") != "passkey"
                or item.get("kdf") != "webauthn-prf-hkdf-sha256"):
            raise SetupMetadataError("unsupported shared Vault root copy")
        if len(copies) == 2 and set(item) != {"kind", "kdf", "credential_id", "prf_salt", "nonce", "wrapped"}:
            raise SetupMetadataError("invalid shared Vault root copy fields")
        for key, size in (("prf_salt", 32), ("nonce", 12), ("wrapped", 48)):
            value = item.get(key)
            # The released setup reader allowed unpadded/URL-safe single copies.
            # HD and new custody envelopes have always required canonical bytes.
            if legacy_single and len(copies) == 1:
                if not isinstance(value, str) or len(vault_webauthn.b64decode(value)) != size:
                    raise SetupMetadataError("invalid shared Vault root copy encoding")
                continue
            raw = base64.b64decode(value, validate=True) if isinstance(value, str) else b""
            if len(raw) != size or vault_webauthn.b64encode(raw) != value:
                raise SetupMetadataError("invalid shared Vault root copy encoding")
        # Only historical single-copy roots may omit the credential id.
        if "credential_id" in item or len(copies) == 2:
            vault_policy.credential_bytes(item.get("credential_id"))
    if len(copies) == 2:
        first, second = copies
        # Distinct salts exist on disk. Shared salt is a custody output invariant.
        if first["nonce"] == second["nonce"] or first["credential_id"] == second["credential_id"]:
            raise SetupMetadataError("invalid shared Vault root copy pair")


def base_wrap_meta(value: Any) -> dict[str, Any]:
    """Remove only record-specific fields; preserve base/AAD metadata exactly.

    Comparison uses parsed JSON, not whitespace. Values are never normalized or
    rewritten inside a record. Unknown base fields survive for AAD compatibility.
    """
    try:
        meta = json.loads(value) if isinstance(value, str) else value
        if not isinstance(meta, dict) or type(meta.get("v")) is not int or meta["v"] != 1:
            raise SetupMetadataError("invalid shared Vault root version")
        validate_copies(meta.get("copies"), legacy_single=True)
        base = {key: child for key, child in meta.items() if key not in RECORD_FIELDS}
        if len(vault_policy.canonical_json(base).encode()) > vault_policy.MAX_CONTEXT_BYTES:
            raise SetupMetadataError("shared Vault root metadata is too large")
        return base
    except (ValueError, TypeError, vault_webauthn.WebAuthnVerificationError) as exc:
        raise SetupMetadataError(str(exc)) from exc


def credential_ids(base: dict[str, Any]) -> set[bytes]:
    return {vault_policy.credential_bytes(item["credential_id"]) for item in base["copies"] if "credential_id" in item}


def registration_digest(value: dict[str, Any]) -> str:
    return vault_policy.identity_hash(value)
