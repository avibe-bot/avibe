"""Source-owned capability registry for the COMPLETE packaged Vault sandbox pin.

No environment, database, API, version guess or network response can add support.
Resource fetching/integrity and ready/handshake checks remain browser-owned.
Adding a reviewed build here is a separate exact-pin release change.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

_ROTATION_PIN = "2210a6e1e31de20a5212fb97a8cb29058ff456fb9856e43b3978d0fd7a574a33"
_TYPES = ("p2pkh", "p2wpkh", "p2tr")
_PIN_KEYS = {"schema", "algorithm", "sandboxOrigin", "sandboxVersion", "buildHash", "resources", "manifestHash"}
_SUPPORT_KEYS = {"ordinary_input_types", "hd_input_types", "ecdsa_return_types"}
_HEX64 = re.compile(r"[0-9a-f]{64}")
_SRI = re.compile(r"sha256-[A-Za-z0-9+/]{43}=")

# Retained fc013b7 and f861216 cohorts stay ordinary-Taproot-only here.
# The reviewed 18570864 cohort implements all three ordinary and HD inputs,
# including all three ECDSA return forms. 31abc4f6 keeps 18570864's Bitcoin
# owner sources byte-for-byte, so it has the same Bitcoin support. Its other
# additions (one passkey on unlock, whole-secret reveal, notAfter displays) are
# carried by the exact pinned build itself; no parent backend gates on them.
# Parent HD admission stays constrained by its owning consumer; this registry
# describes sandbox support.
# The full pin digest uses the existing lossless C codec; changing ANY resource,
# version, origin, build or manifest is a different registry key.
CAPABILITIES_BY_PIN_ID = MappingProxyType({
    "7f320bc014c0a2ee7d65f9c48c8b91b7e0c0fcc0effbfb3a36d3a3c30fa7c08b": MappingProxyType({
        "ordinary_input_types": ("p2tr",),
        "hd_input_types": (),
        "ecdsa_return_types": (),
    }),
    "9f1264cb022625f1d3880c16019cc4ddcf515fce252193ad482714fe30ad046a": MappingProxyType({
        "ordinary_input_types": ("p2tr",),
        "hd_input_types": (),
        "ecdsa_return_types": (),
    }),
    "b98626850db4ca71ef4896cfb8a44cea8919f4cf1cd924f84963213a1a6868d9": MappingProxyType({
        "ordinary_input_types": _TYPES,
        "hd_input_types": _TYPES,
        "ecdsa_return_types": _TYPES,
    }),
    "7dd71441827268ca8d8314656521015bb7bab0c4ae5b73fa8d0f4ca24013bddd": MappingProxyType({
        "ordinary_input_types": _TYPES,
        "hd_input_types": _TYPES,
        "ecdsa_return_types": _TYPES,
    }),
    "63be089b61bb6b53923c656cb112e13501297700ae0782ca45260ba4f28e4bf9": MappingProxyType({
        "ordinary_input_types": _TYPES,
        "hd_input_types": _TYPES,
        "ecdsa_return_types": _TYPES,
    }),
    "e7308ec7f5805c2128c92994407b8171dd43bd5e952aba908e92103f4c0ca2e0": MappingProxyType({
        "ordinary_input_types": _TYPES,
        "hd_input_types": _TYPES,
        "ecdsa_return_types": _TYPES,
    }),
    "63f02275e46caaaa82b5ffc971e52594e75b1248851e19f029d71a7db6e2cd52": MappingProxyType({
        "ordinary_input_types": _TYPES,
        "hd_input_types": _TYPES,
        "ecdsa_return_types": _TYPES,
    }),
    "d0f87242c7d3e08c59dca829ddd6d3c666579bfdb36d90f85327ced2cde45f90": MappingProxyType({
        "ordinary_input_types": _TYPES,
        "hd_input_types": _TYPES,
        "ecdsa_return_types": _TYPES,
    }),
    _ROTATION_PIN: MappingProxyType({
        "ordinary_input_types": _TYPES,
        "hd_input_types": _TYPES,
        "ecdsa_return_types": _TYPES,
    }),
})

PASSKEY_CHANGE_PIN_IDS: frozenset[str] = frozenset({_ROTATION_PIN})
TOTP_REVEAL_PIN_IDS: frozenset[str] = frozenset({
    _ROTATION_PIN,
    "d0f87242c7d3e08c59dca829ddd6d3c666579bfdb36d90f85327ced2cde45f90",
})


@dataclass(frozen=True)
class PinSupport:
    pin_id: str
    build_hash: str
    manifest_hash: str
    ordinary_input_types: tuple[str, ...]
    hd_input_types: tuple[str, ...]
    ecdsa_return_types: tuple[str, ...]
    totp_reveal: bool = False
    passkey_change: bool = False

    @property
    def cohort(self) -> dict[str, str]:
        return {"pin_id": self.pin_id, "buildHash": self.build_hash, "manifestHash": self.manifest_hash}


def _sri(value: Any) -> bool:
    if type(value) is not str or _SRI.fullmatch(value) is None:
        return False
    try:
        raw = base64.b64decode(value[7:], validate=True)
    except ValueError:
        return False
    return len(raw) == 32 and base64.b64encode(raw).decode("ascii") == value[7:]


# Independent source-owned pin. No ordinary build, config, request parameter
# or network response can enable pairing. Promotion requires a reviewed change.
PAIRING_PIN: dict | None = None


def pairing_profile() -> dict | None:
    pin = PAIRING_PIN
    if pin is None:
        return None
    if (type(pin) is not dict or set(pin) != {"origin", "rpId", "buildHash", "resources", "manifestHash"}
            or pin["origin"] != "https://pair.sandbox.avibe.bot" or pin["rpId"] != "sandbox.avibe.bot"
            or not isinstance(pin["buildHash"], str) or not _HEX64.fullmatch(pin["buildHash"])
            or not _sri(pin["manifestHash"])):
        raise RuntimeError("Invalid packaged Vault pairing pin")
    prefix = f"/v/{pin['buildHash']}/"
    resources = pin["resources"]
    if (type(resources) is not dict or not 1 <= len(resources) <= 128 or prefix + "index.html" not in resources
            or any(not isinstance(path, str) or not path.startswith(prefix) or not _sri(sri)
                   or any(not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", part) for part in path[len(prefix):].split("/"))
                   for path, sri in resources.items())):
        raise RuntimeError("Invalid packaged Vault pairing resources")
    return {**pin, "resources": dict(resources)}


def _valid_pin(pin: Any) -> bool:
    if type(pin) is not dict or set(pin) != _PIN_KEYS:
        return False
    if type(pin["schema"]) is not int or pin["schema"] != 1 or pin["algorithm"] != "sha256":
        return False
    if pin["sandboxOrigin"] != "https://sandbox.avibe.bot" or type(pin["sandboxVersion"]) is not str or not 1 <= len(pin["sandboxVersion"]) <= 80:
        return False
    build = pin["buildHash"]
    if type(build) is not str or _HEX64.fullmatch(build) is None or not _sri(pin["manifestHash"]):
        return False
    resources = pin["resources"]
    prefix = f"/v/{build}/"
    return (
        type(resources) is dict and 1 <= len(resources) <= 128 and prefix + "index.html" in resources
        and all(type(path) is str and path.startswith(prefix) and _sri(sri) for path, sri in resources.items())
    )


def _valid_support(value: Any) -> bool:
    if not hasattr(value, "keys") or set(value) != _SUPPORT_KEYS:
        return False
    for key in _SUPPORT_KEYS:
        types = value[key]
        if type(types) is not tuple or types != tuple(t for t in _TYPES if t in types):
            return False
    for key in ("ordinary_input_types", "hd_input_types"):
        if any(t in value[key] for t in ("p2pkh", "p2wpkh")) and (
            value[key] != _TYPES or value["ecdsa_return_types"] != _TYPES
        ):
            return False
    return True


def load_packaged_pin() -> dict | None:
    # One bundled package member, no configurable path or fallback.
    path = Path(__file__).parent / "data" / "vault_sandbox_release.json"
    try:
        with path.open("rb") as stream:
            raw = stream.read(65_537)
        if len(raw) > 65_536:
            return None
        return json.loads(raw)
    except (OSError, ValueError, UnicodeError):
        return None


def support_for_pin(pin: Any) -> PinSupport | None:
    if not _valid_pin(pin):
        return None
    # Local import avoids making policy target derivation a module-import cycle.
    from storage import vault_policy

    try:
        pin_id = hashlib.sha256(vault_policy.canonical_json(pin).encode("utf-8")).hexdigest()
    except vault_policy.PolicyContextError:
        return None
    value = CAPABILITIES_BY_PIN_ID.get(pin_id)
    if not _valid_support(value):
        return None
    return PinSupport(
        pin_id,
        pin["buildHash"],
        pin["manifestHash"],
        totp_reveal=pin_id in TOTP_REVEAL_PIN_IDS,
        passkey_change=pin_id in PASSKEY_CHANGE_PIN_IDS,
        **value,
    )


def current_support() -> PinSupport | None:
    return support_for_pin(load_packaged_pin())


def supports_totp_reveal() -> bool:
    support = current_support()
    return bool(support and support.totp_reveal)


def supports_passkey_change() -> bool:
    support = current_support()
    return bool(support and support.passkey_change)
