"""Public consistency checks for browser-custodied HD records; never decrypts.

The raw envelope/AAD table is authority over the server's immutable projection.
These checks are not attestation of the encrypted seed or of a browser ceremony.
Standard HD's envelope, omitted-type binding and public-table rules stay separate.
"""
from __future__ import annotations

import base64
import json
import math
import re
from typing import Any

from storage import vault_bitcoin, vault_hd, vault_setup, vault_signatures, vault_solana
from storage.vault_crypto import Sealed, is_valid_secret_name

MAX_WRAP_BYTES = 65_536
PUBLIC_FIELDS = ("account", "evm", "bitcoin", "solana", "bitcoin_p2pkh", "bitcoin_p2wpkh")
SETTING_FIELDS = ("enabled", "name", "always_ask", "last_signer")


def parse_wrap(raw: Any) -> dict[str, Any]:
    """Bounded scalar-valid JSON; effective duplicate members are last-wins.

    Keep the original string outside this function for the existing HD fingerprint.
    Unknown root extensions survive; only the new record/table has exact fields.
    """
    try:
        if not isinstance(raw, str) or not raw or len(raw) > MAX_WRAP_BYTES or len(raw.encode("utf-8")) > MAX_WRAP_BYTES:
            raise ValueError("invalid protected HD wrap metadata size/type")
        value = json.loads(raw)

        def visit(item: Any, depth: int) -> None:
            if isinstance(item, str):
                item.encode("utf-8", errors="strict")
            elif isinstance(item, float) and not math.isfinite(item):
                raise ValueError("non-finite protected HD metadata")
            elif isinstance(item, (dict, list)):
                if depth > 64:
                    raise ValueError("protected HD metadata is too deep")
                children = item.items() if isinstance(item, dict) else enumerate(item)
                for key, child in children:
                    if isinstance(key, str):
                        key.encode("utf-8", errors="strict")
                    visit(child, depth + 1)

        visit(value, 1)
        if not isinstance(value, dict):
            raise ValueError("protected HD wrap metadata must be an object")
        return value
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError("invalid protected HD wrap metadata") from exc


def declares_record(sealed: Sealed) -> bool:
    try:
        wrap = parse_wrap(sealed.wrap_meta)
    except ValueError:
        return False
    record = wrap.get("record_meta")
    return isinstance(record, dict) and record.get("kind") == vault_hd.SIGNER_KIND


def _base64(value: Any, lengths: tuple[int, ...]) -> None:
    if not isinstance(value, str) or len(value) > ((max(lengths) + 2) // 3) * 4:
        raise ValueError("invalid protected HD envelope encoding")
    try:
        decoded = base64.b64decode(value, validate=True)
        if len(decoded) not in lengths or base64.b64encode(decoded).decode("ascii") != value:
            raise ValueError("invalid protected HD envelope length/encoding")
    except (ValueError, TypeError) as exc:
        raise ValueError("invalid protected HD envelope encoding") from exc


def root_meta(raw: Any) -> dict[str, Any]:
    """Full reusable root projection with the new branch's bounded JSON grammar.

    Do not use the policy context canonicalizer: permitted finite extension
    numbers/depth are broader than that unrelated proof codec.
    """
    wrap = parse_wrap(raw)
    if type(wrap.get("v")) is not int or wrap["v"] != 1:
        raise ValueError("invalid protected HD root version")
    vault_setup.validate_copies(wrap.get("copies"))
    return {key: child for key, child in wrap.items() if key not in vault_setup.RECORD_FIELDS}


def same_root(left: Any, right: Any) -> bool:
    def same(a: Any, b: Any) -> bool:
        # JSON numbers are one semantic type, but booleans are not numbers.
        if type(a) in (int, float) and type(b) in (int, float):
            return a == b
        if type(a) is not type(b):
            return False
        if isinstance(a, dict):
            return a.keys() == b.keys() and all(same(a[key], b[key]) for key in a)
        if isinstance(a, list):
            return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))
        return a == b
    return same(root_meta(left), root_meta(right))


def public_table(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or len(value) != vault_hd.ACCOUNT_LIMIT:
        raise ValueError("protected HD requires exactly 20 public accounts")
    result = []
    for index, item in enumerate(value):
        if (not isinstance(item, dict) or set(item) != set(PUBLIC_FIELDS)
                or type(item.get("account")) is not int or item["account"] != index):
            raise ValueError("protected HD accounts require exact public fields ordered 0..19")
        # No extra cross-row uniqueness rule on this authenticated protected table.
        result.append({"account": index, **{
            field: vault_hd._public_key(item[field], field) for field in PUBLIC_FIELDS if field != "account"
        }})
    return result


def envelope_table(name: Any, sealed: Sealed) -> list[dict[str, Any]]:
    if not isinstance(name, str) or not is_valid_secret_name(name):
        raise ValueError("invalid protected HD record name")
    wrap = parse_wrap(sealed.wrap_meta)
    if type(wrap.get("v")) is not int or wrap["v"] != 1 or wrap.get("scheme") != "machine-aesgcm-v1":
        raise ValueError("invalid protected HD envelope version/scheme")
    record = wrap.get("record_meta")
    if (not isinstance(record, dict) or set(record) != {"kind", "profile", "accounts"}
            or record["kind"] != vault_hd.SIGNER_KIND or record["profile"] != vault_hd.BITCOIN_PROFILE):
        raise ValueError("invalid protected HD record/profile")
    # 112 bytes = converted Standard->Protected seed-only payload (32B marker + 64B seed + 16B GCM tag);
    # 127/131/135/139/143 bytes = browser-created/imported v1 payload with BIP39 entropy + seed.
    _base64(sealed.ciphertext, (112, 127, 131, 135, 139, 143))
    _base64(sealed.nonce, (12,))
    _base64(wrap.get("dek_nonce"), (12,))
    _base64(wrap.get("wrapped_dek"), (48,))
    root_meta(sealed.wrap_meta)
    return public_table(record["accounts"])


def initial_meta(name: str, sealed: Sealed, accounts: Any, expected_account0: Any) -> dict[str, Any]:
    table = envelope_table(name, sealed)
    # Typed validation before equality avoids Python bool/int equality accepting a caller index.
    if public_table(accounts) != table:
        raise ValueError("protected HD public accounts disagree with the envelope")
    expected = vault_hd.validate_expected_account0(expected_account0, profile=vault_hd.BITCOIN_PROFILE)
    result = {"bitcoin_profile": vault_hd.BITCOIN_PROFILE, "hd_accounts": [
        {**item, "enabled": item["account"] == 0, "name": None, "always_ask": True, "last_signer": None}
        for item in table
    ]}
    actual = account_addresses(table[0])
    if any(actual[field] != value for field, value in expected.items()):
        raise ValueError("protected HD account-0 addresses disagree with the expected addresses")
    return result


def stored_accounts(name: str, sealed: Sealed, meta: dict[str, Any]) -> list[dict[str, Any]]:
    table = envelope_table(name, sealed)
    accounts = meta.get("hd_accounts")
    if meta.get("bitcoin_profile") != vault_hd.BITCOIN_PROFILE or not isinstance(accounts, list) or len(accounts) != 20:
        raise ValueError("invalid protected HD cached profile/table")
    disabled = False
    for index, item in enumerate(accounts):
        if (not isinstance(item, dict) or set(item) != {*PUBLIC_FIELDS, *SETTING_FIELDS}
                or type(item.get("account")) is not int or item["account"] != index
                or {key: item[key] for key in PUBLIC_FIELDS} != table[index]
                or type(item.get("enabled")) is not bool or type(item.get("always_ask")) is not bool):
            raise ValueError("protected HD cached accounts disagree with the envelope")
        label = item["name"]
        if label is not None and (not isinstance(label, str) or not label or label != label.strip() or len(label) > 80):
            raise ValueError("invalid protected HD account label")
        signer = item["last_signer"]
        if signer is not None and (
            not isinstance(signer, dict) or set(signer) != {"session_id", "at"}
            or (signer["session_id"] is not None and (not isinstance(signer["session_id"], str) or not signer["session_id"]))
            or not isinstance(signer["at"], str) or not signer["at"]
        ):
            raise ValueError("invalid protected HD account provenance")
        if not item["enabled"]:
            disabled = True
        elif disabled:
            raise ValueError("protected HD accounts must be enabled in order")
    if not accounts[0]["enabled"]:
        raise ValueError("protected HD account 0 must be enabled")
    return accounts


def selection(value: Any, *, intake: bool = False) -> dict[str, Any]:
    checked = vault_hd.validate_derivation(value)
    if checked["chain"] == "bitcoin":
        if intake and "address_type" not in checked:
            checked["address_type"] = "p2tr"
        if "address_type" not in checked:
            raise ValueError("protected HD Bitcoin requires an explicit persisted address type")
    return checked


def allowed_schemes(derivation: Any, signing_context: Any = None) -> tuple[str, ...]:
    """Permitted signing schemes for an HD selection (default first), matching vault-sandbox/src/protectedHdSign.ts."""
    from storage import vault_arbitrary

    checked = selection(derivation, intake=True)
    default = vault_hd.signing_scheme(checked)
    if not vault_arbitrary.is_arbitrary_or_message_context(signing_context):
        return (default,)
    kind = signing_context.get("kind")
    chain = checked["chain"]
    if chain == "solana":
        return ("ed25519",)
    if chain == "evm":
        return ("ecdsa-secp256k1-recoverable", "ecdsa-secp256k1-der")
    address_type = checked["address_type"]
    if kind == vault_arbitrary.BITCOIN_MESSAGE_CONTEXT_KIND:
        if signing_context.get("standard") == "bip137":
            if address_type == "p2tr":
                return ()
            return ("ecdsa-secp256k1-recoverable",)
        return ("schnorr-secp256k1-bip341-keypath",) if address_type == "p2tr" else ("ecdsa-secp256k1-der",)
    if address_type == "p2tr":
        return ("schnorr-secp256k1-bip341-keypath", "schnorr-secp256k1-bip340")
    return ("ecdsa-secp256k1-der", "ecdsa-secp256k1-recoverable")


def validate_context(derivation: Any, context: Any, *, digest: str | None, message_hex: str | None) -> None:
    from storage import vault_arbitrary

    checked = selection(derivation)
    bitcoin_kind = {"p2pkh": "bitcoin-p2pkh-v1", "p2wpkh": "bitcoin-p2wpkh-v1", "p2tr": "bitcoin-taproot-keypath-v1"}
    allowed = {
        "evm": {
            "evm-transaction", "eip-712-typed-data",
            vault_arbitrary.EIP191_CONTEXT_KIND,
            vault_arbitrary.ARBITRARY_CONTENT_CONTEXT_KIND,
            vault_arbitrary.RAW_DIGEST_CONTEXT_KIND,
        },
        "bitcoin": (
            {
                bitcoin_kind[checked["address_type"]],
                vault_arbitrary.BITCOIN_MESSAGE_CONTEXT_KIND,
                vault_arbitrary.ARBITRARY_CONTENT_CONTEXT_KIND,
                vault_arbitrary.RAW_DIGEST_CONTEXT_KIND,
            }
            if checked["chain"] == "bitcoin" else set()
        ),
        "solana": {
            "solana-transaction-v1",
            vault_arbitrary.SOLANA_OFFCHAIN_CONTEXT_KIND,
            vault_arbitrary.ARBITRARY_CONTENT_CONTEXT_KIND,
        },
    }
    if not isinstance(context, dict) or not isinstance(context.get("kind"), str) or context["kind"] not in allowed[checked["chain"]]:
        raise ValueError("protected HD requires the verifiable signing context for its selected chain")
    kind = context["kind"]
    if vault_arbitrary.is_arbitrary_or_message_kind(kind):
        vault_arbitrary.validate_context_shape(context, digest=digest, message_hex=message_hex)
        if checked["chain"] == "solana":
            if kind == vault_arbitrary.ARBITRARY_CONTENT_CONTEXT_KIND and context.get("hashAlgorithm") != "raw-ed25519":
                raise ValueError("protected HD Solana arbitrary content requires hashAlgorithm 'raw-ed25519'")
        else:
            if kind == vault_arbitrary.ARBITRARY_CONTENT_CONTEXT_KIND and context.get("hashAlgorithm") == "raw-ed25519":
                raise ValueError("raw-ed25519 arbitrary content requires HD chain solana")
            if kind == vault_arbitrary.BITCOIN_MESSAGE_CONTEXT_KIND and context.get("addressType") != checked["address_type"]:
                raise ValueError("protected HD Bitcoin message context must match its selected address type")
        return
    if checked["chain"] == "bitcoin" and checked["address_type"] != "p2tr":
        if message_hex is not None or context.get("addressType") != checked["address_type"]:
            raise ValueError("protected HD Bitcoin context must match its selected address type")
        vault_bitcoin.validate_ecdsa_context_shape(context, expected_digest=digest or "")
    elif checked["chain"] == "solana":
        vault_solana.validate_context(context, message_hex=message_hex or "")
    elif checked["chain"] == "evm":
        fields = ({"kind", "digestAlgorithm", "chainId", "unsignedTransaction", "digest"}
                  if kind == "evm-transaction" else {"kind", "digestAlgorithm", "typedData", "digest"})
        if set(context) != fields or context.get("digest") != digest:
            raise ValueError("protected HD EVM context must bind the exact digest")
        if kind == "evm-transaction":
            if context["digestAlgorithm"] != "keccak256" or not isinstance(context["chainId"], str):
                raise ValueError("invalid protected HD EVM context")
        elif context["digestAlgorithm"] != "eip712":
            raise ValueError("invalid protected HD EIP-712 context")


def verify_signature(public_key: dict[str, Any], derivation: Any, *, digest: str | None,
                     message_hex: str | None, signature: Any, scheme: str | None = None) -> None:
    checked = selection(derivation)
    actual_scheme = scheme or vault_hd.signing_scheme(checked)
    der = actual_scheme == vault_bitcoin.ECDSA_SCHEME
    encoded = signature.get("signature") if isinstance(signature, dict) else None
    pattern = r"[0-9a-f]{16,142}" if der else r"[0-9a-f]{128}"
    if (not isinstance(signature, dict) or set(signature) - {"signature", "recovery_id"}
            or not isinstance(encoded, str) or re.fullmatch(pattern, encoded) is None
            or len(encoded) % 2):
        raise ValueError("protected HD requires an exact canonical public signature")
    if actual_scheme == vault_solana.SCHEME:
        if signature.get("recovery_id") is not None:
            raise ValueError("Ed25519 signatures have no recovery id")
        vault_solana.verify_signature(vault_solana.require_public_key(public_key), message_hex or "", signature["signature"])
    elif actual_scheme in {"ecdsa-secp256k1-der", "ecdsa-secp256k1-recoverable"}:
        vault_signatures.verify_ecdsa(
            public_key_bytes=bytes.fromhex(public_key["public_key"]),
            digest_bytes=bytes.fromhex(digest or ""),
            signature=signature,
            scheme=actual_scheme,
        )
    elif actual_scheme == "schnorr-secp256k1-bip340":
        vault_signatures.verify_schnorr(
            public_key_bytes=bytes.fromhex(public_key["public_key"]),
            digest_bytes=bytes.fromhex(digest or ""),
            signature=signature,
        )
    elif actual_scheme == "schnorr-secp256k1-bip341-keypath":
        vault_signatures.verify_taproot(
            public_key_bytes=bytes.fromhex(public_key["public_key"]),
            digest_bytes=bytes.fromhex(digest or ""),
            signature=signature,
        )
    else:
        raise ValueError(f"unsupported protected HD signature scheme: {actual_scheme}")


def account_addresses(item: dict[str, Any]) -> dict[str, str]:
    eth, btc, solana = vault_hd._addresses(item["evm"], item["bitcoin"], item["solana"])
    legacy, segwit = vault_hd._bitcoin_addresses(item["bitcoin_p2pkh"], item["bitcoin_p2wpkh"])
    return {"eth": eth, "btc_taproot": btc, "solana": solana, "btc_legacy": legacy, "btc_segwit": segwit}


def public_accounts(name: str, sealed: Sealed, meta: dict[str, Any]) -> list[dict[str, Any]]:
    from vibe import vault_sandbox_release

    support = vault_sandbox_release.current_support()
    # Existing Taproot stays compatible with historical pins; new choices require
    # the complete reviewed pin, never just the authenticated precommitments.
    types = [kind for kind in vault_hd.BITCOIN_TYPES
             if kind == "p2tr" or (support is not None and kind in support.hd_input_types)]
    fields = {"p2pkh": "btc_legacy", "p2wpkh": "btc_segwit", "p2tr": "btc_taproot"}
    result = []
    for item in stored_accounts(name, sealed, meta):
        if item["enabled"]:
            addresses = account_addresses(item)
            result.append({"account": item["account"], "name": item["name"],
                           **{key: addresses[key] for key in ("eth", "solana", *(fields[kind] for kind in types))},
                           "paths": vault_hd.paths(item["account"]), "always_ask": True,
                           "bitcoin_paths": {kind: vault_hd.bitcoin_paths(item["account"])[kind] for kind in types},
                           "last_signer": item["last_signer"], "bitcoin_address_types": types})
    return result


def selected_account(name: str, sealed: Sealed, meta: dict[str, Any], derivation: Any) -> dict[str, Any]:
    checked = selection(derivation)
    item = stored_accounts(name, sealed, meta)[checked["account"]]
    if not item["enabled"]:
        raise ValueError("protected HD account is not enabled")
    return item


def signing_public_key(name: str, sealed: Sealed, meta: dict[str, Any], derivation: Any) -> dict[str, str]:
    checked = selection(derivation)
    item = selected_account(name, sealed, meta, checked)
    chain = checked["chain"]
    field = vault_hd.BITCOIN_KEYS[checked["address_type"]] if chain == "bitcoin" else chain
    return {"curve": "ed25519", "chain": "solana", "public_key": item[field]} if chain == "solana" else {
        "curve": "secp256k1", "public_key": item[field],
    }
