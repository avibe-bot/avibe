"""Protected arbitrary content and chain-message signing (A / B / C) end-to-end tests.

Covers pin gating, all 5 new signing_context kinds, official BIP-322 & Solana raw-0xff
vectors, Protected HD derivation/scheme pairing, `display.reason` inside daemon-signed
operation contexts, value-free audit `review_mode`, completion verification, and CLI flags.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, utils
from cryptography.hazmat.primitives import hashes, serialization
from sqlalchemy import select

from storage import vault_addresses, vault_arbitrary, vault_protected_hd, vault_service, vault_signatures
from storage.models import vault_audit, vault_requests
from storage.vault_crypto import Sealed
from tests.vault_record_helpers import ROOT, create_fixture_secret, seed_root
from vibe import api, cli, vault_sandbox_release


BIP322_OFFICIAL_PUB = "02c7f12003196442943d8588e01aee840423cc54fc1521526a3b85c2b0cbd58872"
BIP322_OFFICIAL_VECTORS = [
    ("", "AkcwRAIgM2gBAQqvZX15ZiysmKmQpDrG83avLIT492QBzLnQIxYCIBaTpOaD20qRlEylyxFSeEA2ba9YOixpX8z46TSDtS40ASECx/EgAxlkQpQ9hYjgGu6EBCPMVPwVIVJqO4XCsMvViHI="),
    ("Hello World", "AkcwRAIgZRfIY3p7/DoVTty6YZbWS71bc5Vct9p9Fia83eRmw2QCICK/ENGfwLtptFluMGs2KsqoNSk89pO7F29zJLUx9a/sASECx/EgAxlkQpQ9hYjgGu6EBCPMVPwVIVJqO4XCsMvViHI="),
]


def _make_secp_keypair():
    priv = ec.derive_private_key(7, ec.SECP256K1())
    pub_bytes = priv.public_key().public_bytes(
        encoding=serialization.Encoding.X962, format=serialization.PublicFormat.CompressedPoint,
    )
    return priv, pub_bytes.hex()


def _sign_ecdsa_der(priv: ec.EllipticCurvePrivateKey, digest_hex: str) -> str:
    n = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
    der = priv.sign(bytes.fromhex(digest_hex), ec.ECDSA(utils.Prehashed(hashes.SHA256())))
    r, s = utils.decode_dss_signature(der)
    if s > n // 2:
        s = n - s
    return utils.encode_dss_signature(r, s).hex()


def _make_ed25519_keypair():
    priv = ed25519.Ed25519PrivateKey.from_private_bytes(bytes([0x22]) * 32)
    pub_bytes = priv.public_key().public_bytes_raw()
    return priv, pub_bytes.hex()


def _seed_protected_secp(name: str, pub_hex: str) -> None:
    with api._vault_engine().begin() as conn:
        create_fixture_secret(
            conn, name=name, kind="keypair", protection="protected", signer_kind="local",
            sealed=Sealed(ciphertext="ct", nonce="nn", wrap_meta="wm"),
            public_meta={"signing_public_key": {"curve": "secp256k1", "public_key": pub_hex}},
        )


def _seed_protected_ed25519(name: str, pub_hex: str) -> None:
    with api._vault_engine().begin() as conn:
        seed_root(conn)
        vault_service.create_secret(
            conn, name=name, kind="keypair", protection="protected", signer_kind="local",
            sealed=Sealed(ciphertext="ct", nonce="nn", wrap_meta=json.dumps({
                **ROOT, "scheme": "machine-aesgcm-v1",
                "record_meta": {"kind": "keypair", "public_key": pub_hex, "curve": "ed25519"},
            })),
            public_meta={"signing_public_key": {"curve": "ed25519", "chain": "solana", "public_key": pub_hex}},
        )


def _enable_arbitrary_pin(monkeypatch, enabled: bool = True) -> None:
    real_support = vault_sandbox_release.current_support()
    assert real_support is not None
    patched = vault_sandbox_release.PinSupport(
        pin_id=real_support.pin_id,
        build_hash=real_support.build_hash,
        manifest_hash=real_support.manifest_hash,
        ordinary_input_types=real_support.ordinary_input_types,
        hd_input_types=real_support.hd_input_types,
        ecdsa_return_types=real_support.ecdsa_return_types,
        totp_reveal=real_support.totp_reveal,
        passkey_change=real_support.passkey_change,
        arbitrary_sign=enabled,
    )
    monkeypatch.setattr(vault_sandbox_release, "current_support", lambda: patched)


def test_bip322_official_p2wpkh_vectors_and_solana_raw_0xff_header():
    """Python BIP-322 & Solana off-chain derivations match official wire vectors."""
    for msg, b64_witness in BIP322_OFFICIAL_VECTORS:
        witness = base64.b64decode(b64_witness)
        sig_len = witness[1]
        der_sig = witness[2 : 2 + sig_len - 1]
        pub = witness[2 + sig_len + 1 :]
        assert pub.hex() == BIP322_OFFICIAL_PUB
        digest = vault_arbitrary.compute_bip322_simple_digest(msg.encode("utf-8"), BIP322_OFFICIAL_PUB, "p2wpkh")
        # Verify official BIP-322 DER signature directly against our computed sighash.
        pub_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256K1(), pub)
        pub_key.verify(der_sig, bytes.fromhex(digest), ec.ECDSA(utils.Prehashed(hashes.SHA256())))

    # Official Solana off-chain header starts with raw byte 0xff (NOT UTF-8 c3 bf).
    encoded = vault_arbitrary.encode_solana_offchain_message("Hello world")
    assert encoded == "ff736f6c616e61206f6666636861696e00000b0048656c6c6f20776f726c64"
    # UTF-8-encoded \xff (`c3 bf`) MUST be rejected!
    broken = ("\xffsolana offchain".encode("utf-8") + b"\x00\x00\x0b\x00Hello world").hex()
    with pytest.raises(vault_arbitrary.ArbitrarySigningError, match="raw 0xff"):
        vault_arbitrary.validate_context_shape(
            {"kind": vault_arbitrary.SOLANA_OFFCHAIN_CONTEXT_KIND, "messageHex": broken},
            digest=None,
            message_hex=broken,
        )


def test_old_sandbox_pin_refuses_all_five_new_protected_kinds(monkeypatch):
    """Gate Deputy 63568: an Avibe whose pinned sandbox lacks arbitrary_sign refuses clearly."""
    _enable_arbitrary_pin(monkeypatch, enabled=False)
    _, pub_hex = _make_secp_keypair()
    _, ed_pub = _make_ed25519_keypair()
    _seed_protected_secp("ROOT_KEY", pub_hex)
    _seed_protected_ed25519("SOL_KEY", ed_pub)

    msg = b"Sign in to app.example.org"
    eip191_digest = vault_arbitrary.compute_eip191_digest(msg)
    bip137_digest = vault_arbitrary.compute_bip137_digest(msg)
    sol_offchain = vault_arbitrary.encode_solana_offchain_message("Sign in to Solana")
    arb_digest = hashlib.sha256(msg).hexdigest()
    raw_digest = "ab" * 32

    cases = [
        ("ROOT_KEY", "ecdsa-secp256k1-recoverable", eip191_digest, None,
         {"kind": "eip-191-personal-sign-v1", "messageHex": msg.hex(), "digestAlgorithm": "eip191-personal-sign", "digest": eip191_digest}),
        ("ROOT_KEY", "ecdsa-secp256k1-recoverable", bip137_digest, None,
         {"kind": "bitcoin-message-v1", "standard": "bip137", "network": "bitcoin", "addressType": "p2pkh",
          "messageHex": msg.hex(), "digestAlgorithm": "bip137-bitcoin-message", "digest": bip137_digest}),
        ("SOL_KEY", "ed25519", None, sol_offchain,
         {"kind": "solana-offchain-message-v1", "messageHex": sol_offchain}),
        ("ROOT_KEY", "ecdsa-secp256k1-der", arb_digest, None,
         {"kind": "arbitrary-content-v1", "contentHex": msg.hex(), "hashAlgorithm": "sha256", "digest": arb_digest}),
        ("ROOT_KEY", "ecdsa-secp256k1-recoverable", raw_digest, None,
         {"kind": "raw-digest-v1", "digest": raw_digest}),
    ]
    for name, scheme, digest, message_hex, ctx in cases:
        payload = {"name": name, "scheme": scheme, "signing_context": ctx}
        if digest is not None:
            payload["digest"] = digest
        else:
            payload["message_hex"] = message_hex
        with pytest.raises(api.VaultApiError) as exc_info:
            api.vault_sign(payload)
        assert exc_info.value.code == "protected_arbitrary_unsupported"


def test_protected_arbitrary_lifecycle_display_reason_audit_and_completion(monkeypatch):
    """End-to-end Protected A, B, and C create -> signed display.reason -> completion -> value-free audit."""
    _enable_arbitrary_pin(monkeypatch, enabled=True)
    priv, pub_hex = _make_secp_keypair()
    ed_priv, ed_pub = _make_ed25519_keypair()
    _seed_protected_secp("AVIBE_PROGRAM_LAYER_ROOT", pub_hex)
    _seed_protected_ed25519("SOL_KEY", ed_pub)

    # 1. B: program-layer keys list (ecdsa-secp256k1-der, sha256) with reason -> operation_context carries display.reason!
    preimage = b'avibe:program-layer:keys:v1\n{"keys":[],"kind":"keys","schema_version":1,"version":1}'
    digest = hashlib.sha256(preimage).hexdigest()
    ctx_b = {
        "kind": "arbitrary-content-v1",
        "contentHex": preimage.hex(),
        "hashAlgorithm": "sha256",
        "contentName": "keys.json",
        "digest": digest,
    }
    res = api.vault_sign({
        "name": "AVIBE_PROGRAM_LAYER_ROOT",
        "scheme": "ecdsa-secp256k1-der",
        "digest": digest,
        "signing_context": ctx_b,
        "requester": {"reason": "Approve v1 program-layer keys"},
    })
    assert res["ok"] is False and res["code"] == "browser_signature_required"
    req = res["request"]
    req_id = req["id"]
    op_ctx = req["delivery"]["operation_context"]
    assert op_ctx["display"]["reason"] == "Approve v1 program-layer keys"
    assert op_ctx["release"]["signingContext"] == ctx_b

    # Complete with real DER signature over the exact digest
    der_sig = _sign_ecdsa_der(priv, digest)
    done = api.vault_sign({
        "name": "AVIBE_PROGRAM_LAYER_ROOT",
        "request_id": req_id,
        "scheme": "ecdsa-secp256k1-der",
        "digest": digest,
        "signing_context": ctx_b,
        "signature": {"signature": der_sig},
    })
    assert done["ok"] is True
    assert done["request"]["status"] == "approved"

    # Audit trail records review_mode + content_sha256 + content_bytes, NEVER raw contentHex!
    with api._vault_engine().connect() as conn:
        rows = conn.execute(select(vault_audit).where(vault_audit.c.request_id == req_id)).mappings().all()
    assert len(rows) >= 2
    for row in rows:
        delivery_json = json.loads(row["delivery"])
        assert delivery_json["review_mode"] == "arbitrary_content"
        assert delivery_json["content_bytes"] == len(preimage)
        assert delivery_json["content_sha256"] == digest
        assert "contentHex" not in row["delivery"]

    # 2. C: raw-digest-v1 allowed on schnorr-secp256k1-bip341-keypath (Product 63208 #1), audit marks digest_only
    raw_digest = "cd" * 32
    res_c = api.vault_sign({
        "name": "AVIBE_PROGRAM_LAYER_ROOT",
        "scheme": "schnorr-secp256k1-bip341-keypath",
        "digest": raw_digest,
        "signing_context": {"kind": "raw-digest-v1", "digest": raw_digest},
        "requester": {"reason": "Sign blind Taproot hash"},
    })
    assert res_c["ok"] is False and res_c["code"] == "browser_signature_required"
    with api._vault_engine().connect() as conn:
        c_row = conn.execute(select(vault_audit).where(vault_audit.c.request_id == res_c["request"]["id"])).mappings().first()
    assert json.loads(c_row["delivery"])["review_mode"] == "digest_only"

    # 3. Ed25519 raw-digest-v1 MUST be refused; Solana off-chain & raw-ed25519 arbitrary SUCCEED & verify!
    with pytest.raises(api.VaultApiError):
        api.vault_sign({
            "name": "SOL_KEY",
            "scheme": "ed25519",
            "digest": raw_digest,
            "signing_context": {"kind": "raw-digest-v1", "digest": raw_digest},
        })
    sol_off = vault_arbitrary.encode_solana_offchain_message("Sign in to Solana")
    res_sol = api.vault_sign({
        "name": "SOL_KEY",
        "scheme": "ed25519",
        "message_hex": sol_off,
        "signing_context": {"kind": "solana-offchain-message-v1", "messageHex": sol_off},
        "requester": {"reason": "Solana login"},
    })
    assert res_sol["ok"] is False and res_sol["code"] == "browser_signature_required"
    ed_sig = ed_priv.sign(bytes.fromhex(sol_off)).hex()
    done_sol = api.vault_sign({
        "name": "SOL_KEY",
        "request_id": res_sol["request"]["id"],
        "scheme": "ed25519",
        "message_hex": sol_off,
        "signing_context": {"kind": "solana-offchain-message-v1", "messageHex": sol_off},
        "signature": {"signature": ed_sig},
    })
    assert done_sol["ok"] is True


def test_cli_ergonomic_flags_and_size_and_downgrade_guards(monkeypatch, tmp_path):
    """CLI builds valid A/B/C contexts, rejects >256 KiB cleanly, and forbids flag mixing/Ed25519 blind-digest."""
    _enable_arbitrary_pin(monkeypatch, enabled=True)
    priv, pub_hex = _make_secp_keypair()
    _, ed_pub = _make_ed25519_keypair()
    _seed_protected_secp("ROOT_KEY", pub_hex)
    _seed_protected_ed25519("SOL_KEY", ed_pub)

    # 1. a key list with the list before it
    key_file = tmp_path / "keys-preimage.txt"
    key_file.write_text('avibe:program-layer:keys:v1\n{"keys":[],"kind":"keys","schema_version":1,"version":1}', encoding="utf-8")
    prev_file = tmp_path / "prev-keys.json"
    before = b'{"keys":[],"kind":"keys","schema_version":1,"version":1}'
    before_digest = hashlib.sha256(b"avibe:program-layer:keys:v1\n" + before).hexdigest()
    prev_file.write_text(json.dumps({
        "schema_version": 1, "payload": base64.b64encode(before).decode(), "signature": _sign_ecdsa_der(priv, before_digest),
    }), encoding="utf-8")

    with patch("vibe.cli._publish_cli_vaults_updated"), patch("vibe.cli._print_cli_payload") as printed:
        args = argparse.Namespace(
            name="ROOT_KEY", chain=None, account=None, address_type=None,
            digest=None, message_hex=None, scheme="ecdsa-secp256k1-der",
            signing_context_json=None, signing_context_file=None,
            eip191_message=None, eip191_message_file=None,
            bip322_message=None, bip322_message_file=None,
            bip137_message=None, bip137_message_file=None,
            bitcoin_network=None, bitcoin_address_type=None,
            solana_message=None, solana_message_file=None,
            content_text=None, content_file=str(key_file), content_hex=None,
            hash_algorithm="sha256", hash_tag=None, content_name=None,
            previous_keys_file=str(prev_file), blind_digest=False,
            session_id=None, skill=None, operation_command=None, egress=None,
            reason="Sign keys v1", no_callback=True, topic=None,
        )
        assert cli.cmd_vault_sign(args) == 0
        _, kwargs = printed.call_args
        req = kwargs["request"]
        ctx = req["delivery"]["signing_context"]
        assert ctx["kind"] == "arbitrary-content-v1"
        assert ctx["contentName"] == "keys-preimage.txt"
        assert ctx["previousSignedKeysEnvelope"] == prev_file.read_text(encoding="utf-8")
        assert req["delivery"]["operation_context"]["display"]["reason"] == "Sign keys v1"

    # 2. >256 KiB file rejected with clear 256 KiB limit message
    big_file = tmp_path / "release.bin"
    big_file.write_bytes(b"x" * (vault_arbitrary.MAX_ARBITRARY_CONTENT_BYTES + 1))
    with pytest.raises(vault_arbitrary.ArbitrarySigningError, match="262144-byte limit"):
        vault_arbitrary.build_cli_signing_inputs(
            argparse.Namespace(content_file=str(big_file), hash_algorithm="sha256", scheme="ecdsa-secp256k1-der"),
            selection={},
            get_compressed_public_key=lambda: pub_hex,
        )

    # 3. BIP-322 P2PKH rejected (must use --bip137-message); BIP-137 P2TR rejected (must use --bip322-message)
    with pytest.raises(vault_arbitrary.ArbitrarySigningError, match="--bip137-message"):
        vault_arbitrary.build_cli_signing_inputs(
            argparse.Namespace(bip322_message="hi", bitcoin_address_type="p2pkh"),
            selection={},
            get_compressed_public_key=lambda: pub_hex,
        )
    with pytest.raises(vault_arbitrary.ArbitrarySigningError, match="--bip322-message"):
        vault_arbitrary.build_cli_signing_inputs(
            argparse.Namespace(bip137_message="hi", bitcoin_address_type="p2tr"),
            selection={},
            get_compressed_public_key=lambda: pub_hex,
        )

    # 4. --blind-digest refused with Ed25519 and mutually exclusive with --content-text
    with pytest.raises(vault_arbitrary.ArbitrarySigningError, match="Ed25519"):
        vault_arbitrary.build_cli_signing_inputs(
            argparse.Namespace(blind_digest=True, digest="aa" * 32, scheme="ed25519"),
            selection={},
            get_compressed_public_key=lambda: pub_hex,
        )
    with pytest.raises(vault_arbitrary.ArbitrarySigningError, match="mutually exclusive"):
        vault_arbitrary.build_cli_signing_inputs(
            argparse.Namespace(blind_digest=True, digest="aa" * 32, content_text="hello"),
            selection={},
            get_compressed_public_key=lambda: pub_hex,
        )


def test_protected_hd_allowed_schemes_and_validation():
    """HD scheme & context validation matches vault-sandbox/src/protectedHdSign.ts."""
    assert vault_protected_hd.allowed_schemes(
        {"chain": "bitcoin", "account": 0, "address_type": "p2pkh"},
        {"kind": "bitcoin-message-v1", "standard": "bip137", "addressType": "p2pkh"},
    ) == ("ecdsa-secp256k1-recoverable",)
    assert vault_protected_hd.allowed_schemes(
        {"chain": "bitcoin", "account": 0, "address_type": "p2tr"},
        {"kind": "bitcoin-message-v1", "standard": "bip322-simple", "addressType": "p2tr"},
    ) == ("schnorr-secp256k1-bip341-keypath",)
    assert vault_protected_hd.allowed_schemes(
        {"chain": "evm", "account": 0},
        {"kind": "arbitrary-content-v1", "hashAlgorithm": "sha256"},
    ) == ("ecdsa-secp256k1-recoverable", "ecdsa-secp256k1-der")

    # HD Solana refuses raw-digest-v1 and secp256k1 arbitrary-content-v1
    with pytest.raises(ValueError):
        vault_protected_hd.validate_context(
            {"chain": "solana", "account": 0},
            {"kind": "raw-digest-v1", "digest": "11" * 32},
            digest="11" * 32,
            message_hex=None,
        )
    with pytest.raises(ValueError):
        vault_protected_hd.validate_context(
            {"chain": "solana", "account": 0},
            {"kind": "arbitrary-content-v1", "contentHex": "6869", "hashAlgorithm": "sha256", "digest": hashlib.sha256(b"hi").hexdigest()},
            digest=hashlib.sha256(b"hi").hexdigest(),
            message_hex=None,
        )
    # HD Bitcoin rejects mismatched addressType in bitcoin-message-v1
    with pytest.raises(ValueError, match="address type"):
        msg = b"hi"
        vault_protected_hd.validate_context(
            {"chain": "bitcoin", "account": 0, "address_type": "p2tr"},
            {
                "kind": "bitcoin-message-v1", "standard": "bip137", "network": "bitcoin", "addressType": "p2pkh",
                "messageHex": msg.hex(), "digestAlgorithm": "bip137-bitcoin-message", "digest": vault_arbitrary.compute_bip137_digest(msg),
            },
            digest=vault_arbitrary.compute_bip137_digest(msg),
            message_hex=None,
        )


def _context_of(content: bytes, **extra):
    return {"kind": "arbitrary-content-v1", "contentHex": content.hex(), "hashAlgorithm": "sha256",
            "digest": hashlib.sha256(content).hexdigest(), **extra}


def _message(body: bytes):
    return {"kind": "eip-191-personal-sign-v1", "messageHex": body.hex(), "digestAlgorithm": "eip191-personal-sign",
            "digest": vault_arbitrary.compute_eip191_digest(body)}


@pytest.mark.parametrize("context, mode", [
    (_message(b"Sign in to app.example.org"), "understood"),
    (_message(bytes(range(32))), "digest_only"),          # a Safe approval: a hash that is called a message
    (_message(b"0x" + b"Ab" * 32), "digest_only"),
    (_message(bytes([0, 1, 2])), "arbitrary_content"),
    (_context_of(b"a note"), "arbitrary_content"),
    (_context_of(bytes(range(32))), "digest_only"),
    (_context_of(b"\x19\x01" + bytes(64)), "digest_only"),  # an order without its fields
    ({"kind": "solana-offchain-message-v1", "messageHex": vault_arbitrary.encode_solana_offchain_message("ab" * 32)}, "digest_only"),
    ({"kind": "evm-transaction"}, "understood"),
    ({"kind": "raw-digest-v1", "digest": "00" * 32}, "digest_only"),
])
def test_history_reads_the_content_and_not_its_name(context, mode):
    assert vault_arbitrary.audit_fields_for_context(context, protected=True)["review_mode"] == mode
    # Nobody reads a Standard request, so its entry claims nothing.
    assert "review_mode" not in vault_arbitrary.audit_fields_for_context(context, protected=False)


def test_previous_list_of_another_key_is_refused_before_a_card_is_raised(monkeypatch):
    _enable_arbitrary_pin(monkeypatch)
    _, pub_hex = _make_secp_keypair()
    _seed_protected_secp("ROOT_KEY", pub_hex)
    stranger = ec.derive_private_key(8, ec.SECP256K1())
    before = b'{"keys":[],"kind":"keys","schema_version":1,"version":1}'
    signature = _sign_ecdsa_der(stranger, hashlib.sha256(b"avibe:program-layer:keys:v1\n" + before).hexdigest())
    for envelope in (json.dumps({"schema_version": 1, "payload": base64.b64encode(before).decode(), "signature": signature}), "{}", "[]", "x", "[" * 30_000, '{"a":' * 9_000):
        context = _context_of(b"avibe:program-layer:keys:v1\n{}", previousSignedKeysEnvelope=envelope)
        with pytest.raises(api.VaultApiError, match="not one this key has signed"):
            api.vault_sign({"name": "ROOT_KEY", "scheme": "ecdsa-secp256k1-der", "digest": context["digest"], "signing_context": context})
    with api._vault_engine().connect() as conn:
        assert conn.execute(select(vault_requests)).first() is None


@pytest.mark.parametrize("where", ["payload", "delivery"])
@pytest.mark.parametrize("key", ["signing_context", "signingContext"])
def test_history_never_keeps_the_content_however_the_context_is_spelled(monkeypatch, where, key):
    _enable_arbitrary_pin(monkeypatch)
    priv, pub_hex = _make_secp_keypair()
    _seed_protected_secp("ROOT_KEY", pub_hex)
    before = b'{"keys":[],"kind":"keys","schema_version":1,"version":1}'
    signature = _sign_ecdsa_der(priv, hashlib.sha256(b"avibe:program-layer:keys:v1\n" + before).hexdigest())
    context = _context_of(b"avibe:program-layer:keys:v1\n{}", previousSignedKeysEnvelope=json.dumps(
        {"schema_version": 1, "payload": base64.b64encode(before).decode(), "signature": signature}))
    request = {"name": "ROOT_KEY", "scheme": "ecdsa-secp256k1-der", "digest": context["digest"]}
    raised = api.request_vault_sign({**request, key: context} if where == "payload" else {**request, "delivery": {key: context}})["request"]
    assert raised["delivery"]["signing_context"] == context and "signingContext" not in raised["delivery"]
    with api._vault_engine().connect() as conn:
        written = [row["delivery"] for row in conn.execute(select(vault_audit).where(vault_audit.c.request_id == raised["id"])).mappings()]
    assert written and all(context["contentHex"] not in text and "nvelope" not in text for text in written)
    assert json.loads(written[0])["content_sha256"] == context["digest"]


@pytest.mark.parametrize("flags, scheme", [
    ({"content_text": "a file"}, "ecdsa-secp256k1-der"),  # what release checks read, and the only one a key list is shown under
    ({"content_text": "a file", "hash_algorithm": "keccak256"}, "ecdsa-secp256k1-recoverable"),
    ({"content_text": "a file", "scheme": "ecdsa-secp256k1-recoverable"}, "ecdsa-secp256k1-recoverable"),
    ({"content_text": "a file", "hash_algorithm": "raw-ed25519"}, "ed25519"),
    ({"eip191_message": "hi"}, "ecdsa-secp256k1-recoverable"),
    ({"bip137_message": "hi"}, "ecdsa-secp256k1-recoverable"),
    ({"bip322_message": "hi"}, "schnorr-secp256k1-bip341-keypath"),
    ({"bip322_message": "hi", "bitcoin_address_type": "p2wpkh"}, "ecdsa-secp256k1-der"),
    ({"solana_message": "hi"}, "ed25519"),
])
def test_an_ordinary_key_signs_with_what_the_receiver_checks(flags, scheme):
    built, digest, message_hex, context = vault_arbitrary.build_cli_signing_inputs(
        argparse.Namespace(**flags), selection={}, get_compressed_public_key=lambda: BIP322_OFFICIAL_PUB)
    assert built == scheme
    if "scheme" not in flags:  # the same request as JSON, without a scheme
        assert api._sign_input_from_payload({"digest": digest, "message_hex": message_hex, "signing_context": context})[0] == scheme


@pytest.mark.parametrize("from_file", [False, True])
def test_a_context_given_as_json_chooses_the_scheme_as_the_flags_do(monkeypatch, tmp_path, capsys, from_file):
    from tests.test_vault_protected_hd import payload as hd_wallet

    _enable_arbitrary_pin(monkeypatch)
    _, pub_hex = _make_secp_keypair()
    _seed_protected_secp("ROOT_KEY", pub_hex)
    with api._vault_engine().begin() as conn:
        seed_root(conn)
    wallet = api.create_vault_secret(hd_wallet())["secret"]["name"]

    def bitcoin(standard, address_type, digest, algorithm):
        return {"kind": "bitcoin-message-v1", "standard": standard, "network": "bitcoin", "addressType": address_type,
                "messageHex": b"hi".hex(), "digestAlgorithm": algorithm, "digest": digest}

    bip137 = bitcoin("bip137", "p2wpkh", vault_arbitrary.compute_bip137_digest(b"hi"), "bip137-bitcoin-message")
    bip322 = bitcoin("bip322-simple", "p2tr", vault_arbitrary.compute_bip322_simple_digest(b"hi", pub_hex, "p2tr"), "bip322-simple-p2tr")
    for name, selection, context, scheme in (
        (wallet, ["--chain", "bitcoin", "--address-type", "p2wpkh"], bip137, "ecdsa-secp256k1-recoverable"),
        ("ROOT_KEY", [], bip322, "schnorr-secp256k1-bip341-keypath"),
    ):
        path = tmp_path / "context.json"
        path.write_text(json.dumps(context), encoding="utf-8")
        given = ["--signing-context-file", str(path)] if from_file else ["--signing-context-json", json.dumps(context)]
        args = cli.build_parser().parse_args(["vault", "sign", name, *selection, "--digest", context["digest"], *given, "--no-callback"])
        with patch("vibe.cli._publish_cli_vaults_updated"):
            assert cli.cmd_vault_sign(args) == 0, capsys.readouterr()
        delivery = json.loads(capsys.readouterr().out)["request"]["delivery"]
        assert (delivery["scheme"], delivery["signing_context"]) == (scheme, context)


@pytest.mark.parametrize("name", ["\ud800", "\U0001f600" * 65])
def test_a_name_the_secure_window_cannot_take_is_refused_here(name):
    with pytest.raises(vault_arbitrary.ArbitrarySigningError):
        vault_arbitrary.validate_context_shape(_context_of(b"x", contentName=name), digest=None, message_hex=None)


def test_hd_message_flags_need_the_address_they_sign_for(monkeypatch):
    def build(selection, **flags):
        return vault_arbitrary.build_cli_signing_inputs(
            argparse.Namespace(**flags), selection=selection, get_compressed_public_key=lambda: BIP322_OFFICIAL_PUB)

    with pytest.raises(vault_arbitrary.ArbitrarySigningError, match="--address-type p2pkh or p2wpkh"):
        build({"chain": "bitcoin"}, bip137_message="hi")
    with pytest.raises(vault_arbitrary.ArbitrarySigningError, match="takes --address-type"):
        build({"chain": "bitcoin"}, bip322_message="hi", bitcoin_address_type="p2wpkh")
    assert build({"chain": "bitcoin"}, bip322_message="hi")[3]["addressType"] == "p2tr"
    assert build({"chain": "bitcoin", "address_type": "p2pkh"}, bip137_message="hi")[0] == "ecdsa-secp256k1-recoverable"


# (public key, message, Taproot digest, SegWit digest) as the signing page computes them: vault-sandbox 5e8e3fe0, build bfd48841.
BIP322_OF_THE_SIGNING_PAGE = [
    ("0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798", "", "c36603ad123180914e1d9deac5a46b9cad87773c4ab4c078b0d272711a7cc3fc", "2a0298cfe37e7537282f3bbf080cde2fa39da39e7d38ab7e2b0fc9c063fd496e"),
    ("0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798", "登录 example.org", "31240aa597916eb53b2c8c6c710f94cdfacdb309f907ec8cd48d3df25ac5b91b", "a8920eb24697aa3d1e0df4b9629a5c277a3d6a024f4af059c29c585423a0fa93"),
    ("02c6047f9441ed7d6d3045406e95c07cd85c778e4b8cef3ca7abac09b95c709ee5", "Hello World", "d716cf3060cc845afc9c6d0d7cf459a9096296fd088fcc39e1bb04a3e1abf031", "adf68f3745d12fa9ea2088b5ab3448f48a040437b567ae824472f09e7bc6e892"),
    ("025cbdf0646e5db4eaa398f365f2ea7a0e3d419b7e0330e39ce92bddedcac4f9bc", "Hello World", "4d41eb6d5829a838628e2e9633f0902a044ecc5cdf53be06e1998e186b1622f9", "951244572f453208a4580c9f1bab43b4cb5c74c22e5458203822d0554f7041ce"),
]


@pytest.mark.parametrize("public_key, message, taproot, segwit", BIP322_OF_THE_SIGNING_PAGE)
def test_bip322_digests_equal_the_signing_pages(public_key, message, taproot, segwit):
    # A difference here is a card that is raised and then refused after the press.
    raw = message.encode("utf-8")
    assert vault_arbitrary.compute_bip322_simple_digest(raw, public_key, "p2tr") == taproot
    assert vault_arbitrary.compute_bip322_simple_digest(raw, public_key, "p2wpkh") == segwit


def test_bip322_works_where_openssl_has_no_ripemd160(monkeypatch):
    """Many OpenSSL 3 builds leave the hash out (steward 65171)."""
    wanted = {kind: vault_arbitrary.compute_bip322_simple_digest(b"hi", BIP322_OFFICIAL_PUB, kind) for kind in ("p2tr", "p2wpkh")}
    real_new = hashlib.new

    def without_ripemd160(name, *args, **kwargs):
        if name == "ripemd160":
            raise ValueError("unsupported hash type ripemd160")
        return real_new(name, *args, **kwargs)

    monkeypatch.setattr(hashlib, "new", without_ripemd160)
    for kind, digest in wanted.items():
        assert vault_arbitrary.compute_bip322_simple_digest(b"hi", BIP322_OFFICIAL_PUB, kind) == digest


@pytest.mark.parametrize("value", [["sha256"], {"a": 1}, None, 7, True])
@pytest.mark.parametrize("field", ["hashAlgorithm", "standard", "network", "addressType", "digestAlgorithm", "digest", "kind"])
def test_a_field_that_is_no_string_gets_our_own_refusal(field, value):
    context = {"kind": "arbitrary-content-v1", "contentHex": "6869", "hashAlgorithm": "sha256", "digest": hashlib.sha256(b"hi").hexdigest()}
    if field in {"standard", "network", "addressType", "digestAlgorithm"}:
        context = {
            "kind": "bitcoin-message-v1", "standard": "bip137", "network": "bitcoin", "addressType": "p2pkh",
            "messageHex": "6869", "digestAlgorithm": "bip137-bitcoin-message", "digest": vault_arbitrary.compute_bip137_digest(b"hi"),
        }
    vault_arbitrary.validate_context_shape(context, digest=context["digest"], message_hex=None)
    with pytest.raises(vault_arbitrary.ArbitrarySigningError):
        vault_arbitrary.validate_context_shape({**context, field: value}, digest=context["digest"], message_hex=None)


def test_bip322_taproot_against_the_signature_printed_in_the_bip():
    witness = base64.b64decode("AUHd69PrJQEv+oKTfZ8l+WROBHuy9HKrbFCJu7U1iK2iiEy1vMU5EfMtjc+VSHM7aU0SDbak5IUZRVno2P5mjSafAQ==")
    assert witness[:2] == b"\x01\x41" and witness[-1] == 1  # one item of 65 bytes, SIGHASH_ALL
    # The output key is read out of the BIP's own address, and the address is made again from it.
    address = "bc1ppv609nr0vr25u07u95waq5lucwfm6tde4nydujnu8npg4q75mr5sxq8lt3"
    bits = "".join(f"{'qpzry9x8gf2tvdw0s3jn54khce6mua7l'.index(char):05b}" for char in address[4:-6])
    program = bytes(int(bits[at:at + 8], 2) for at in range(0, 256, 8))
    assert vault_addresses._segwit_encode("bc", 1, program) == address
    script = b"\x51\x20" + program
    digest = vault_arbitrary._bip322_simple_sighash(b"Hello World", script, b"", taproot_hash_type=1)
    vault_signatures.verify_schnorr(
        public_key_bytes=b"\x02" + script[2:], digest_bytes=bytes.fromhex(digest), signature={"signature": witness[2:66].hex()})
