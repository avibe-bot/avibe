"""Value-free validation, digest derivation, and audit-mode helpers for Protected
arbitrary content and chain-message signing (A / B / C).

Matches `vault-sandbox/src/arbitrarySigning.ts` wire contract v1:
- A: `eip-191-personal-sign-v1`, `bitcoin-message-v1` (bip322-simple p2tr/p2wpkh,
  bip137 p2pkh/p2wpkh), `solana-offchain-message-v1`
- B: `arbitrary-content-v1` (<= 256 KiB; sha256, keccak256, sha256d, bip340-tagged,
  raw-ed25519; optional contentName & previousSignedKeysEnvelope)
- C: `raw-digest-v1` (secp256k1 only; strictly forbidden for ed25519)

Never handles private keys. Content parsing and UI presentation belong strictly
to the trusted `sandbox.avibe.bot` runtime.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
from pathlib import Path
from typing import Any, Callable

from storage import vault_addresses, vault_bitcoin, vault_solana

EIP191_CONTEXT_KIND = "eip-191-personal-sign-v1"
BITCOIN_MESSAGE_CONTEXT_KIND = "bitcoin-message-v1"
SOLANA_OFFCHAIN_CONTEXT_KIND = "solana-offchain-message-v1"
ARBITRARY_CONTENT_CONTEXT_KIND = "arbitrary-content-v1"
RAW_DIGEST_CONTEXT_KIND = "raw-digest-v1"

ARBITRARY_OR_MESSAGE_KINDS = frozenset({
    EIP191_CONTEXT_KIND,
    BITCOIN_MESSAGE_CONTEXT_KIND,
    SOLANA_OFFCHAIN_CONTEXT_KIND,
    ARBITRARY_CONTENT_CONTEXT_KIND,
    RAW_DIGEST_CONTEXT_KIND,
})

MAX_CHAIN_MESSAGE_BYTES = 65_536
MAX_ARBITRARY_CONTENT_BYTES = 262_144
MAX_CONTENT_NAME_CHARS = 128
MAX_HASH_TAG_CHARS = 64
MAX_PREVIOUS_KEYS_ENVELOPE_BYTES = 65_536

SECP256K1_SCHEMES = frozenset({
    "ecdsa-secp256k1-recoverable",
    "ecdsa-secp256k1-der",
    "schnorr-secp256k1-bip340",
    "schnorr-secp256k1-bip341-keypath",
})
ARBITRARY_HASH_ALGORITHMS = frozenset({"sha256", "keccak256", "sha256d", "bip340-tagged", "raw-ed25519"})
BITCOIN_NETWORKS = frozenset({"bitcoin", "testnet", "signet", "regtest"})

_LOWER_HEX_RE = re.compile(r"^[0-9a-f]*$")
_DIGEST_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_PRINTABLE_ASCII_RE = re.compile(r"^[\x20-\x7e]+$")
_HASH_TEXT_RE = re.compile(r"(?:0x)?[0-9a-fA-F]{64}", re.IGNORECASE)
_PROGRAM_LAYER_KEYS_PREFIX = b"avibe:program-layer:keys:v1\n"
_EIP191_PREFIX = b"\x19Ethereum Signed Message:\n"
_BIP137_PREFIX = b"\x18Bitcoin Signed Message:\n"
# Official Solana Off-Chain Message binary prefix: raw single byte 0xff + ASCII "solana offchain".
_SOLANA_OFFCHAIN_HEADER = b"\xffsolana offchain"


class ArbitrarySigningError(ValueError):
    """Invalid wire context, digest mismatch, or unsupported sandbox pin."""


def is_arbitrary_or_message_kind(kind: Any) -> bool:
    return isinstance(kind, str) and kind in ARBITRARY_OR_MESSAGE_KINDS


def is_arbitrary_or_message_context(context: Any) -> bool:
    return isinstance(context, dict) and is_arbitrary_or_message_kind(context.get("kind"))


def is_exact_message_context(context: Any) -> bool:
    if not isinstance(context, dict):
        return False
    kind = context.get("kind")
    if kind in (vault_solana.CONTEXT_KIND, SOLANA_OFFCHAIN_CONTEXT_KIND):
        return True
    return kind == ARBITRARY_CONTENT_CONTEXT_KIND and context.get("hashAlgorithm") == "raw-ed25519"


def default_scheme(context: dict[str, Any]) -> str:
    """The scheme an ordinary key signs this context with when the caller names none: what its receiver checks."""
    if is_exact_message_context(context):
        return vault_solana.SCHEME
    kind = context.get("kind")
    if kind == BITCOIN_MESSAGE_CONTEXT_KIND and context.get("standard") == "bip322-simple":
        return vault_bitcoin.BITCOIN_SCHEME if context.get("addressType") == "p2tr" else vault_bitcoin.ECDSA_SCHEME
    if kind == ARBITRARY_CONTENT_CONTEXT_KIND and context.get("hashAlgorithm") == "sha256":
        return vault_bitcoin.ECDSA_SCHEME  # files and key lists; the secure window reads a key list under no other
    return "ecdsa-secp256k1-recoverable"


def _sha256(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def _double_sha256(data: bytes) -> bytes:
    return hashlib.sha256(hashlib.sha256(data).digest()).digest()


def _tagged_hash(tag: str, payload: bytes) -> bytes:
    tag_hash = _sha256(tag.encode("ascii"))
    return _sha256(tag_hash + tag_hash + payload)


def _encode_compact_size(length: int) -> bytes:
    if length < 0:
        raise ArbitrarySigningError("invalid CompactSize length")
    if length < 0xFD:
        return bytes([length])
    if length <= 0xFFFF:
        return b"\xfd" + length.to_bytes(2, "little")
    if length <= 0xFFFFFFFF:
        return b"\xfe" + length.to_bytes(4, "little")
    raise ArbitrarySigningError("CompactSize length exceeds u32")


def compute_eip191_digest(message_bytes: bytes) -> str:
    prefix = _EIP191_PREFIX + str(len(message_bytes)).encode("ascii")
    return vault_addresses._keccak256(prefix + message_bytes).hex()


def compute_bip137_digest(message_bytes: bytes) -> str:
    preimage = _BIP137_PREFIX + _encode_compact_size(len(message_bytes)) + message_bytes
    return _double_sha256(preimage).hex()


def compute_bip322_simple_digest(message_bytes: bytes, compressed_public_key_hex: str, address_type: str) -> str:
    """BIP-322 simple virtual transaction sighash for witness-bearing types (p2tr / p2wpkh)."""
    if address_type not in {"p2tr", "p2wpkh"}:
        raise ArbitrarySigningError("BIP-322 simple requires p2wpkh or p2tr; use bip137 for p2pkh")
    pub_bytes = bytes.fromhex(compressed_public_key_hex)
    if len(pub_bytes) != 33 or pub_bytes[0] not in (2, 3):
        raise ArbitrarySigningError("compressed 33-byte secp256k1 public key required for BIP-322")
    h160 = vault_addresses._hash160(pub_bytes)
    if address_type == "p2tr":
        spk = b"\x51\x20" + vault_addresses.taproot_output_key_xonly(pub_bytes).to_bytes(32, "big")
    else:
        spk = b"\x00\x14" + h160
    return _bip322_simple_sighash(message_bytes, spk, h160)


def _bip322_simple_sighash(message_bytes: bytes, spk: bytes, h160: bytes, *, taproot_hash_type: int = 0) -> str:
    """The digest over BIP-322's two virtual transactions. Taproot signs with SIGHASH_DEFAULT; the BIP's own
    example uses SIGHASH_ALL, which differs in this one byte and lets a test check the rest against it."""
    msg_hash = _tagged_hash("BIP0322-signed-message", message_bytes)
    script_sig = b"\x00\x20" + msg_hash
    to_spend = (
        (0).to_bytes(4, "little")
        + b"\x01"
        + (b"\x00" * 32)
        + b"\xff\xff\xff\xff"
        + _encode_compact_size(len(script_sig))
        + script_sig
        + (0).to_bytes(4, "little")
        + b"\x01"
        + (0).to_bytes(8, "little")
        + _encode_compact_size(len(spk))
        + spk
        + (0).to_bytes(4, "little")
    )
    outpoint = _double_sha256(to_spend) + (0).to_bytes(4, "little")
    op_return_output = (0).to_bytes(8, "little") + b"\x01\x6a"

    if spk.startswith(b"\x51\x20"):
        sig_msg = (
            b"\x00" + bytes([taproot_hash_type])
            + (0).to_bytes(4, "little")
            + (0).to_bytes(4, "little")
            + _sha256(outpoint)
            + _sha256((0).to_bytes(8, "little"))
            + _sha256(_encode_compact_size(len(spk)) + spk)
            + _sha256((0).to_bytes(4, "little"))
            + _sha256(op_return_output)
            + b"\x00"
            + (0).to_bytes(4, "little")
        )
        return _tagged_hash("TapSighash", sig_msg).hex()

    script_code = b"\x76\xa9\x14" + h160 + b"\x88\xac"
    preimage = (
        (0).to_bytes(4, "little")
        + _double_sha256(outpoint)
        + _double_sha256((0).to_bytes(4, "little"))
        + outpoint
        + _encode_compact_size(len(script_code))
        + script_code
        + (0).to_bytes(8, "little")
        + (0).to_bytes(4, "little")
        + _double_sha256(op_return_output)
        + (0).to_bytes(4, "little")
        + (1).to_bytes(4, "little")
    )
    return _double_sha256(preimage).hex()


def encode_solana_offchain_message(text: str) -> str:
    """Encode a UTF-8 string into canonical Solana Off-Chain Message hex bytes."""
    payload = text.encode("utf-8")
    if len(payload) > 65_535:
        raise ArbitrarySigningError("Solana off-chain message exceeds 65,535 bytes")
    is_printable_ascii = all(0x20 <= b <= 0x7E for b in payload)
    if len(payload) <= 1232:
        fmt = 0 if is_printable_ascii else 1
    else:
        fmt = 2
    raw = _SOLANA_OFFCHAIN_HEADER + bytes([0, fmt]) + len(payload).to_bytes(2, "little") + payload
    return raw.hex()


def compute_arbitrary_digest(content: bytes, hash_algorithm: str, tag: str | None = None) -> str:
    if hash_algorithm == "sha256":
        return _sha256(content).hex()
    if hash_algorithm == "keccak256":
        return vault_addresses._keccak256(content).hex()
    if hash_algorithm == "sha256d":
        return _double_sha256(content).hex()
    if hash_algorithm == "bip340-tagged":
        if not isinstance(tag, str) or not tag or len(tag) > MAX_HASH_TAG_CHARS or not _PRINTABLE_ASCII_RE.fullmatch(tag):
            raise ArbitrarySigningError("bip340-tagged requires an ASCII tag of 1..64 printable characters")
        return _tagged_hash(tag, content).hex()
    raise ArbitrarySigningError(f"unsupported hash_algorithm for digest signing: {hash_algorithm!r}")


def _check_hex_bytes(value: Any, *, field: str, max_bytes: int, allow_empty: bool) -> str:
    if not isinstance(value, str):
        raise ArbitrarySigningError(f"{field} must be a lowercase hexadecimal string")
    if len(value) > max_bytes * 2:
        raise ArbitrarySigningError(f"{field} exceeds the {max_bytes}-byte limit")
    if (not allow_empty and not value) or (len(value) % 2 != 0) or not _LOWER_HEX_RE.fullmatch(value):
        raise ArbitrarySigningError(f"{field} must be even lowercase hexadecimal")
    return value


def _utf16_length(value: str) -> int:
    """The length the secure window counts. A lone surrogate cannot be signed or shown, so it is refused here."""
    try:
        return len(value.encode("utf-16-le")) // 2
    except UnicodeEncodeError as exc:
        raise ArbitrarySigningError("signing_context contains an invalid Unicode string") from exc


def _check_previous_keys(envelope: str, signing_key: Any) -> None:
    """Refuse a list this key never signed before its card is raised: the secure window would refuse it after the press."""
    from storage import vault_signatures

    try:
        value = json.loads(envelope)
        payload = base64.b64decode(value["payload"], validate=True)
        vault_signatures.verify_ecdsa(
            public_key_bytes=bytes.fromhex(signing_key["public_key"]),
            digest_bytes=_sha256(_PROGRAM_LAYER_KEYS_PREFIX + payload),
            scheme=vault_bitcoin.ECDSA_SCHEME, signature={"signature": value["signature"]},
        )
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        raise ArbitrarySigningError("the previous key list is not one this key has signed") from exc


def _check_digest(value: Any, *, field: str = "digest") -> str:
    if not isinstance(value, str) or not _DIGEST_HEX_RE.fullmatch(value):
        raise ArbitrarySigningError(f"{field} must be 32 lowercase hexadecimal bytes")
    return value


def _check_one_of(value: Any, allowed: frozenset[str] | set[str], message: str) -> None:
    if not isinstance(value, str) or value not in allowed:
        raise ArbitrarySigningError(message)


def _check_exact_fields(context: dict[str, Any], required: set[str], optional: set[str], label: str) -> None:
    keys = set(context)
    extra = keys - required - optional
    if extra:
        raise ArbitrarySigningError(f"{label} carries unsupported fields: {', '.join(sorted(extra))}")
    missing = required - keys
    if missing:
        raise ArbitrarySigningError(f"{label} is missing required fields: {', '.join(sorted(missing))}")


def require_sandbox_support() -> None:
    """Refuse the 5 new protected kinds cleanly when the pinned sandbox does not support them."""
    from vibe import vault_sandbox_release

    support = vault_sandbox_release.current_support()
    if support is None or not support.arbitrary_sign:
        raise ArbitrarySigningError(
            "Protected arbitrary/message signing is not supported by this Avibe's pinned Vault sandbox; "
            "update Avibe after the compatible sandbox release is promoted."
        )


def validate_context_shape(
    context: Any,
    *,
    digest: str | None,
    message_hex: str | None,
) -> dict[str, Any]:
    """Validate the wire shape and self-verifiable digest/message bindings of any of the 5 A/B/C contexts."""
    if not isinstance(context, dict):
        raise ArbitrarySigningError("signing_context must be an object")
    kind = context.get("kind")
    if kind == EIP191_CONTEXT_KIND:
        _check_exact_fields(context, {"kind", "messageHex", "digestAlgorithm", "digest"}, set(), "eip-191-personal-sign-v1")
        if message_hex is not None:
            raise ArbitrarySigningError("eip-191-personal-sign-v1 requires digest, not message_hex")
        if context["digestAlgorithm"] != "eip191-personal-sign":
            raise ArbitrarySigningError("eip-191-personal-sign-v1 requires digestAlgorithm 'eip191-personal-sign'")
        msg_hex = _check_hex_bytes(context["messageHex"], field="messageHex", max_bytes=MAX_CHAIN_MESSAGE_BYTES, allow_empty=True)
        ctx_digest = _check_digest(context["digest"])
        computed = compute_eip191_digest(bytes.fromhex(msg_hex))
        if computed != ctx_digest or (digest is not None and ctx_digest != digest):
            raise ArbitrarySigningError("eip-191-personal-sign-v1 digest does not match messageHex")
        return {"kind": EIP191_CONTEXT_KIND, "messageHex": msg_hex, "digestAlgorithm": "eip191-personal-sign", "digest": ctx_digest}

    if kind == BITCOIN_MESSAGE_CONTEXT_KIND:
        _check_exact_fields(
            context,
            {"kind", "standard", "network", "addressType", "messageHex", "digestAlgorithm", "digest"},
            set(),
            "bitcoin-message-v1",
        )
        if message_hex is not None:
            raise ArbitrarySigningError("bitcoin-message-v1 requires digest, not message_hex")
        standard = context["standard"]
        network = context["network"]
        address_type = context["addressType"]
        _check_one_of(standard, {"bip322-simple", "bip137"}, "unsupported Bitcoin message standard")
        _check_one_of(network, BITCOIN_NETWORKS, "unsupported Bitcoin network")
        _check_one_of(address_type, {"p2pkh", "p2wpkh", "p2tr"}, "unsupported Bitcoin addressType")
        if standard == "bip322-simple" and address_type == "p2pkh":
            raise ArbitrarySigningError("BIP-322 simple requires p2wpkh or p2tr; use bip137 for p2pkh")
        if standard == "bip137" and address_type == "p2tr":
            raise ArbitrarySigningError("BIP-137 does not support Taproot (use bip322-simple)")
        expected_alg = (
            "bip137-bitcoin-message" if standard == "bip137"
            else ("bip322-simple-p2tr" if address_type == "p2tr" else "bip322-simple-p2wpkh")
        )
        if context["digestAlgorithm"] != expected_alg:
            raise ArbitrarySigningError("bitcoin-message-v1 digestAlgorithm mismatch")
        msg_hex = _check_hex_bytes(context["messageHex"], field="messageHex", max_bytes=MAX_CHAIN_MESSAGE_BYTES, allow_empty=True)
        ctx_digest = _check_digest(context["digest"])
        if digest is not None and ctx_digest != digest:
            raise ArbitrarySigningError("bitcoin-message-v1 digest must match sign request digest")
        if standard == "bip137" and compute_bip137_digest(bytes.fromhex(msg_hex)) != ctx_digest:
            raise ArbitrarySigningError("bitcoin-message-v1 BIP-137 digest does not match messageHex")
        return {
            "kind": BITCOIN_MESSAGE_CONTEXT_KIND,
            "standard": standard,
            "network": network,
            "addressType": address_type,
            "messageHex": msg_hex,
            "digestAlgorithm": expected_alg,
            "digest": ctx_digest,
        }

    if kind == SOLANA_OFFCHAIN_CONTEXT_KIND:
        _check_exact_fields(context, {"kind", "messageHex"}, set(), "solana-offchain-message-v1")
        if digest is not None:
            raise ArbitrarySigningError("solana-offchain-message-v1 requires message_hex, not digest")
        msg_hex = _check_hex_bytes(context["messageHex"], field="messageHex", max_bytes=MAX_CHAIN_MESSAGE_BYTES, allow_empty=False)
        raw = bytes.fromhex(msg_hex)
        if len(raw) < len(_SOLANA_OFFCHAIN_HEADER) + 4 or not raw.startswith(_SOLANA_OFFCHAIN_HEADER):
            raise ArbitrarySigningError("solana-offchain-message-v1 must start with raw 0xff + 'solana offchain'")
        version = raw[len(_SOLANA_OFFCHAIN_HEADER)]
        fmt = raw[len(_SOLANA_OFFCHAIN_HEADER) + 1]
        declared_len = int.from_bytes(raw[len(_SOLANA_OFFCHAIN_HEADER) + 2:len(_SOLANA_OFFCHAIN_HEADER) + 4], "little")
        payload = raw[len(_SOLANA_OFFCHAIN_HEADER) + 4:]
        if version != 0 or fmt not in (0, 1, 2) or len(payload) != declared_len:
            raise ArbitrarySigningError("solana-offchain-message-v1 header or length is malformed")
        if fmt in (0, 1) and declared_len > 1232:
            raise ArbitrarySigningError("solana-offchain-message-v1 format 0/1 payload exceeds 1232 bytes")
        if fmt == 0 and any(b < 0x20 or b > 0x7E for b in payload):
            raise ArbitrarySigningError("solana-offchain-message-v1 format 0 requires printable ASCII")
        if fmt in (1, 2):
            try:
                payload.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ArbitrarySigningError("solana-offchain-message-v1 format 1/2 requires valid UTF-8") from exc
        if message_hex is not None and msg_hex != message_hex:
            raise ArbitrarySigningError("solana-offchain-message-v1 messageHex must equal sign request message_hex")
        return {"kind": SOLANA_OFFCHAIN_CONTEXT_KIND, "messageHex": msg_hex}

    if kind == ARBITRARY_CONTENT_CONTEXT_KIND:
        _check_exact_fields(
            context,
            {"kind", "contentHex", "hashAlgorithm"},
            {"tag", "contentName", "previousSignedKeysEnvelope", "digest"},
            "arbitrary-content-v1",
        )
        hash_alg = context["hashAlgorithm"]
        _check_one_of(hash_alg, ARBITRARY_HASH_ALGORITHMS, f"unsupported hashAlgorithm: {str(hash_alg)[:64]!r}")
        content_hex = _check_hex_bytes(context["contentHex"], field="contentHex", max_bytes=MAX_ARBITRARY_CONTENT_BYTES, allow_empty=True)
        out: dict[str, Any] = {"kind": ARBITRARY_CONTENT_CONTEXT_KIND, "contentHex": content_hex, "hashAlgorithm": hash_alg}
        if hash_alg == "bip340-tagged":
            tag = context.get("tag")
            if not isinstance(tag, str) or not tag or len(tag) > MAX_HASH_TAG_CHARS or not _PRINTABLE_ASCII_RE.fullmatch(tag):
                raise ArbitrarySigningError("bip340-tagged requires an ASCII tag of 1..64 printable characters")
            out["tag"] = tag
        elif "tag" in context:
            raise ArbitrarySigningError("tag is only permitted when hashAlgorithm is bip340-tagged")
        if "contentName" in context:
            cname = context["contentName"]
            if not isinstance(cname, str) or not cname or _utf16_length(cname) > MAX_CONTENT_NAME_CHARS:
                raise ArbitrarySigningError("contentName must be a non-empty string of at most 128 characters")
            out["contentName"] = cname
        if "previousSignedKeysEnvelope" in context:
            prev = context["previousSignedKeysEnvelope"]
            if not isinstance(prev, str) or not prev or _utf16_length(prev) > MAX_PREVIOUS_KEYS_ENVELOPE_BYTES:
                raise ArbitrarySigningError("previousSignedKeysEnvelope must be a bounded JSON string")
            out["previousSignedKeysEnvelope"] = prev
        if hash_alg == "raw-ed25519":
            if digest is not None:
                raise ArbitrarySigningError("raw-ed25519 requires message_hex, not digest")
            if "digest" in context:
                raise ArbitrarySigningError("raw-ed25519 must not carry a digest field")
            if message_hex is not None and content_hex != message_hex:
                raise ArbitrarySigningError("raw-ed25519 contentHex must equal sign request message_hex")
            return out
        if message_hex is not None:
            raise ArbitrarySigningError(f"hashAlgorithm {hash_alg!r} requires digest, not message_hex")
        ctx_digest = _check_digest(context.get("digest"))
        computed = compute_arbitrary_digest(bytes.fromhex(content_hex), hash_alg, out.get("tag"))
        if computed != ctx_digest or (digest is not None and ctx_digest != digest):
            raise ArbitrarySigningError("arbitrary-content-v1 digest does not match contentHex and hashAlgorithm")
        out["digest"] = ctx_digest
        return out

    if kind == RAW_DIGEST_CONTEXT_KIND:
        _check_exact_fields(context, {"kind", "digest"}, set(), "raw-digest-v1")
        if message_hex is not None:
            raise ArbitrarySigningError("raw-digest-v1 requires digest, not message_hex")
        ctx_digest = _check_digest(context["digest"])
        if digest is not None and ctx_digest != digest:
            raise ArbitrarySigningError("raw-digest-v1 digest must match sign request digest")
        return {"kind": RAW_DIGEST_CONTEXT_KIND, "digest": ctx_digest}

    raise ArbitrarySigningError(f"unsupported arbitrary/message signing_context kind: {kind!r}")


def validate_context(
    context: Any,
    *,
    scheme: str,
    digest: str | None,
    message_hex: str | None,
    signing_key: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate any of the 5 A/B/C contexts against the key's scheme and public key."""
    checked = validate_context_shape(context, digest=digest, message_hex=message_hex)
    kind = checked["kind"]
    if kind == EIP191_CONTEXT_KIND:
        if scheme not in {"ecdsa-secp256k1-recoverable", "ecdsa-secp256k1-der"}:
            raise ArbitrarySigningError("eip-191-personal-sign-v1 requires an ECDSA secp256k1 scheme")
        return checked
    if kind == BITCOIN_MESSAGE_CONTEXT_KIND:
        standard = checked["standard"]
        address_type = checked["addressType"]
        expected_scheme = (
            "ecdsa-secp256k1-recoverable" if standard == "bip137"
            else (vault_bitcoin.BITCOIN_SCHEME if address_type == "p2tr" else vault_bitcoin.ECDSA_SCHEME)
        )
        if scheme != expected_scheme:
            raise ArbitrarySigningError(f"Bitcoin {standard} ({address_type}) requires scheme {expected_scheme}")
        if standard == "bip322-simple":
            pub = signing_key.get("public_key") if isinstance(signing_key, dict) else None
            if not isinstance(pub, str):
                raise ArbitrarySigningError("BIP-322 simple requires the key's compressed public key")
            computed = compute_bip322_simple_digest(bytes.fromhex(checked["messageHex"]), pub, address_type)
            if computed != checked["digest"]:
                raise ArbitrarySigningError("bitcoin-message-v1 BIP-322 digest does not match this key and messageHex")
        return checked
    if kind == SOLANA_OFFCHAIN_CONTEXT_KIND:
        if scheme != vault_solana.SCHEME:
            raise ArbitrarySigningError("solana-offchain-message-v1 requires scheme ed25519")
        return checked
    if kind == ARBITRARY_CONTENT_CONTEXT_KIND:
        if checked["hashAlgorithm"] == "raw-ed25519":
            if scheme != vault_solana.SCHEME:
                raise ArbitrarySigningError("raw-ed25519 requires scheme ed25519")
            return checked
        if scheme not in SECP256K1_SCHEMES:
            raise ArbitrarySigningError(f"hashAlgorithm {checked['hashAlgorithm']!r} requires a secp256k1 scheme")
        if "previousSignedKeysEnvelope" in checked:
            _check_previous_keys(checked["previousSignedKeysEnvelope"], signing_key)
        return checked
    if kind == RAW_DIGEST_CONTEXT_KIND:
        if scheme == vault_solana.SCHEME:
            raise ArbitrarySigningError("ed25519 signs exact raw message bytes and does not support raw-digest-v1")
        if scheme not in SECP256K1_SCHEMES:
            raise ArbitrarySigningError(f"unsupported scheme for raw-digest-v1: {scheme!r}")
        return checked
    raise ArbitrarySigningError(f"unsupported arbitrary/message signing_context kind: {kind!r}")


def _signed_body(context: dict[str, Any]) -> bytes | None:
    """The bytes a person would read: the content, or the message without its chain header."""
    kind = context.get("kind")
    value = context.get("contentHex" if kind == ARBITRARY_CONTENT_CONTEXT_KIND else "messageHex")
    if not is_arbitrary_or_message_kind(kind) or not isinstance(value, str):
        return None
    raw = bytes.fromhex(value)
    return raw[len(_SOLANA_OFFCHAIN_HEADER) + 4:] if kind == SOLANA_OFFCHAIN_CONTEXT_KIND else raw


def _readable_text(raw: bytes) -> str | None:
    """Valid UTF-8 without control characters but tab and line breaks, as the secure window defines it."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    rest = text.replace("\r\n", "\n").replace("\n", "").replace("\t", "")
    return None if any(ord(char) <= 0x1F or 0x7F <= ord(char) <= 0x9F for char in rest) else text


def review_mode_for_context(signing_context: Any) -> str:
    """What the history says a Protected approval could show: ``understood``, ``arbitrary_content`` or ``digest_only``.

    Read from the content, not from the name the requester gave it: a hash stays a digest when it is called a
    message. The secure window alone decides what its card says; this is never an input to it.
    """
    kind = signing_context.get("kind") if isinstance(signing_context, dict) else None
    if kind is None or kind == RAW_DIGEST_CONTEXT_KIND:
        return "digest_only"
    body = _signed_body(signing_context)
    if body is None:
        return "understood"
    text = _readable_text(body)
    if (len(body) == 32 and text is None) or (text is not None and _HASH_TEXT_RE.fullmatch(text.strip())):
        return "digest_only"
    if len(body) == 66 and body.startswith(b"\x19\x01"):
        return "digest_only"
    # A text of 32 bytes was there to read, under the warning a hash gets.
    unsure = kind == ARBITRARY_CONTENT_CONTEXT_KIND or text is None or len(body) == 32
    return "arbitrary_content" if unsure else "understood"


def audit_fields_for_context(signing_context: Any, *, protected: bool) -> dict[str, Any]:
    """Value-free audit metadata: never the content itself.

    Only a Protected request is reviewed in the secure window. A Standard one is never read by anybody, so its
    entry makes no claim about it.
    """
    out: dict[str, Any] = {"review_mode": review_mode_for_context(signing_context)} if protected else {}
    if not is_arbitrary_or_message_context(signing_context):
        return out
    out["context_kind"] = signing_context["kind"]
    if isinstance(signing_context.get("hashAlgorithm"), str):
        out["hash_algorithm"] = signing_context["hashAlgorithm"]
    value = signing_context.get("contentHex", signing_context.get("messageHex"))
    if isinstance(value, str):
        raw = bytes.fromhex(value)
        out.update(content_bytes=len(raw), content_sha256=_sha256(raw).hex())
    return out


def _read_bounded_file(path_str: str, *, max_bytes: int, label: str) -> tuple[bytes, str]:
    path = Path(path_str)
    if not path.is_file():
        raise ArbitrarySigningError(f"{label} does not exist or is not a regular file: {path_str}")
    with path.open("rb") as stream:
        raw = stream.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ArbitrarySigningError(f"{label} exceeds the {max_bytes}-byte limit")
    return raw, path.name


# How `vibe vault sign --as` signs the content: a chain's message form, or the hash its receiver checks.
CLI_MESSAGE_FORMS = ("eip191", "bip322", "bip137", "solana")
CLI_HASH_FORMS = ("sha256", "keccak256", "sha256d", "bip340-tagged", "raw-ed25519")


def _cli_content(args: Any, source: str, *, max_bytes: int) -> tuple[bytes, str | None]:
    value = getattr(args, f"content_{source}")
    label = f"--content-{source}"
    if source == "file":
        return _read_bounded_file(value, max_bytes=max_bytes, label=label)
    if source == "hex":
        text = value.strip().lower().removeprefix("0x")
        return bytes.fromhex(_check_hex_bytes(text, field=label, max_bytes=max_bytes, allow_empty=True)), None
    raw = value.encode("utf-8")
    if len(raw) > max_bytes:
        raise ArbitrarySigningError(f"{label} exceeds the {max_bytes}-byte limit")
    return raw, None


def build_cli_signing_inputs(
    args: Any, *, selection: dict[str, Any], get_compressed_public_key: Callable[[], str], is_solana_key: Callable[[], bool],
) -> tuple[str | None, str | None, dict[str, Any] | None]:
    """``(digest, message_hex, signing_context)`` of the content or bare digest in ``args``; three times None for neither.

    A request that is refused never turns into a bare digest by itself: that takes ``--blind-digest``.
    """
    sources = [name for name in ("text", "file", "hex") if getattr(args, f"content_{name}", None) is not None]
    blind = bool(getattr(args, "blind_digest", False))
    form, tag, previous = (getattr(args, name, None) for name in ("form", "hash_tag", "previous_keys_file"))
    if not sources:
        for flag, value in (("--as", form), ("--hash-tag", tag), ("--previous-keys-file", previous)):
            if value is not None:
                raise ArbitrarySigningError(f"{flag} needs --content-text, --content-file or --content-hex")
        if not blind:
            return None, None, None
    if len(sources) + blind > 1:
        raise ArbitrarySigningError("pass exactly one of --content-text, --content-file, --content-hex and --blind-digest")
    if getattr(args, "signing_context_json", None) is not None or getattr(args, "signing_context_file", None) is not None:
        raise ArbitrarySigningError("--signing-context-json/--signing-context-file cannot be combined with --content-* or --blind-digest")
    digest, message_hex, chain = getattr(args, "digest", None), getattr(args, "message_hex", None), selection.get("chain")
    scheme = getattr(args, "scheme", None)
    ed25519 = scheme == vault_solana.SCHEME or chain == "solana"
    if scheme is None and chain is None and (blind or form is None):
        ed25519 = is_solana_key()
    if blind:
        if not digest or message_hex is not None:
            raise ArbitrarySigningError("--blind-digest needs --digest HEX, and no --message-hex")
        if ed25519:
            raise ArbitrarySigningError("Ed25519 signs the exact bytes and has no --blind-digest")
        digest = _check_digest(digest.strip().lower().removeprefix("0x"), field="--digest")
        return digest, None, {"kind": RAW_DIGEST_CONTEXT_KIND, "digest": digest}
    if digest is not None or message_hex is not None:
        raise ArbitrarySigningError("the digest is made from the content; omit --digest and --message-hex")

    form = form or ("raw-ed25519" if ed25519 else "sha256")
    if (form == "bip340-tagged") != (tag is not None):
        raise ArbitrarySigningError("--hash-tag and --as bip340-tagged belong together")
    if form in CLI_MESSAGE_FORMS and previous is not None:
        raise ArbitrarySigningError("--previous-keys-file belongs to a list of program keys, not to a message")
    raw, file_name = _cli_content(args, sources[0], max_bytes=MAX_CHAIN_MESSAGE_BYTES if form in CLI_MESSAGE_FORMS else MAX_ARBITRARY_CONTENT_BYTES)

    if form == "eip191":
        digest = compute_eip191_digest(raw)
        return digest, None, {"kind": EIP191_CONTEXT_KIND, "messageHex": raw.hex(), "digestAlgorithm": "eip191-personal-sign", "digest": digest}
    if form == "solana":
        try:
            message_hex = encode_solana_offchain_message(raw.decode("utf-8"))
        except UnicodeDecodeError as exc:
            raise ArbitrarySigningError("a Solana off-chain message must be valid UTF-8") from exc
        return None, message_hex, {"kind": SOLANA_OFFCHAIN_CONTEXT_KIND, "messageHex": message_hex}
    if form in ("bip322", "bip137"):
        address_type = getattr(args, "address_type", None)
        if form == "bip137" and chain is not None and address_type is None:
            raise ArbitrarySigningError("--as bip137 on a wallet needs --address-type p2pkh or p2wpkh")
        address_type = address_type or ("p2tr" if form == "bip322" else "p2pkh")
        if address_type not in (("p2tr", "p2wpkh") if form == "bip322" else ("p2pkh", "p2wpkh")):
            raise ArbitrarySigningError("BIP-322 signs for p2tr or p2wpkh and BIP-137 for p2pkh or p2wpkh; change --as or --address-type")
        digest = compute_bip322_simple_digest(raw, get_compressed_public_key(), address_type) if form == "bip322" else compute_bip137_digest(raw)
        return digest, None, {
            "kind": BITCOIN_MESSAGE_CONTEXT_KIND, "standard": "bip322-simple" if form == "bip322" else "bip137",
            "network": "bitcoin", "addressType": address_type, "messageHex": raw.hex(),
            "digestAlgorithm": f"bip322-simple-{address_type}" if form == "bip322" else "bip137-bitcoin-message", "digest": digest,
        }

    context: dict[str, Any] = {"kind": ARBITRARY_CONTENT_CONTEXT_KIND, "contentHex": raw.hex(), "hashAlgorithm": form}
    if tag is not None:
        context["tag"] = tag
    if file_name:
        context["contentName"] = file_name[:MAX_CONTENT_NAME_CHARS]
    if previous is not None:
        before, _ = _read_bounded_file(previous, max_bytes=MAX_PREVIOUS_KEYS_ENVELOPE_BYTES, label="--previous-keys-file")
        try:
            context["previousSignedKeysEnvelope"] = before.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ArbitrarySigningError("--previous-keys-file must be UTF-8 JSON") from exc
    if form == "raw-ed25519":
        return None, raw.hex(), context
    context["digest"] = compute_arbitrary_digest(raw, form, tag)
    return context["digest"], None, context
