"""Stage C backend tests for Standard-to-Protected signing key & HD wallet conversion.

Exercises the full two-phase A2 protocol (`challenge` -> `rebox` -> `stage` -> `cancel` / `commit`),
real cryptographic proof verification against pre-conversion OLD public keys (ECDSA recoverable,
ECDSA DER, BIP-341 Taproot Schnorr with server-derived tweaked output key, Ed25519), legacy 3-key
and v1 5-key HD wallets, 112-byte seed-only Protected HD envelopes, B5 3-field CAS concurrency &
zero-TOCTOU Guardrail #4, B6 negative fault cases, Owner-only HTTP access control, and avault
>= 0.1.19 fail-closed gating.
"""
from __future__ import annotations

import base64
import hashlib
import json
from typing import Any

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, utils
from sqlalchemy import select

from storage import (
    vault_bitcoin,
    vault_hd,
    vault_protected_hd,
    vault_service,
    vault_signatures,
    vault_standard_upgrade,
)
from storage.models import vault_audit, vault_operation_challenges, vault_requests, vault_secrets, vault_standard_upgrade_staged
from storage.vault_crypto import Sealed
from tests.vault_webauthn_helpers import WebAuthnTestCredential
from tests.test_vault_standard_upgrade import (
    ORIGIN,
    RP,
    SANDBOX_PUBKEY,
    _setup_durable_passkey,
    _std_sealed,
)
from vibe import api, authorization

RP_ID = "sandbox.avibe.bot"
SANDBOX_PUBKEY_SHA = hashlib.sha256(base64.b64decode(SANDBOX_PUBKEY)).hexdigest()

P = vault_signatures.P
N = vault_signatures.N
G = vault_signatures.G


@pytest.fixture(autouse=True)
def _stub_host_avault_0_1_19(monkeypatch):
    """Model a verified avault 0.1.19 helper explicitly unless a test overrides avault_status."""
    monkeypatch.setattr(api, "avault_status", lambda: {"installed": True, "version": "0.1.19", "path": "/fake/avault"})


def _compressed_pubkey(priv_int: int) -> str:
    pt = vault_signatures.multiply(priv_int, G)
    assert pt is not None
    prefix = 2 if pt[1] % 2 == 0 else 3
    return bytes([prefix]).hex() + pt[0].to_bytes(32, "big").hex()


def _sign_ecdsa_recoverable(priv_int: int, digest: bytes) -> dict[str, Any]:
    priv = ec.derive_private_key(priv_int, ec.SECP256K1())
    der = priv.sign(digest, ec.ECDSA(utils.Prehashed(hashes.SHA256())))
    r, s = utils.decode_dss_signature(der)
    if s > N // 2:
        s = N - s
    target = vault_signatures.multiply(priv_int, G)
    rec_id = None
    for candidate in range(4):
        if vault_signatures.recover_ecdsa(r, s, digest, candidate) == target:
            rec_id = candidate
            break
    assert rec_id is not None
    return {
        "scheme": "ecdsa-secp256k1-recoverable",
        "signature": (r.to_bytes(32, "big") + s.to_bytes(32, "big")).hex(),
        "recovery_id": rec_id,
    }


def _sign_ecdsa_der(priv_int: int, digest: bytes) -> dict[str, Any]:
    priv = ec.derive_private_key(priv_int, ec.SECP256K1())
    der = priv.sign(digest, ec.ECDSA(utils.Prehashed(hashes.SHA256())))
    r, s = utils.decode_dss_signature(der)
    if s > N // 2:
        s = N - s
    return {
        "scheme": vault_bitcoin.ECDSA_SCHEME,
        "signature": utils.encode_dss_signature(r, s).hex(),
        "recovery_id": None,
    }


def _sign_schnorr_raw(priv_int: int, digest: bytes) -> dict[str, Any]:
    pt = vault_signatures.multiply(priv_int, G)
    assert pt is not None
    d = priv_int if pt[1] % 2 == 0 else N - priv_int
    p_x = pt[0].to_bytes(32, "big")
    k0 = int.from_bytes(vault_signatures.tagged_hash("BIP0340/nonce", d.to_bytes(32, "big") + p_x + digest), "big") % N
    assert k0 != 0
    r_pt = vault_signatures.multiply(k0, G)
    assert r_pt is not None
    k = k0 if r_pt[1] % 2 == 0 else N - k0
    r_x = r_pt[0].to_bytes(32, "big")
    e = int.from_bytes(vault_signatures.tagged_hash("BIP0340/challenge", r_x + p_x + digest), "big") % N
    s = (k + e * d) % N
    return {
        "scheme": "schnorr-secp256k1-bip341-keypath",
        "signature": (r_x + s.to_bytes(32, "big")).hex(),
        "recovery_id": None,
    }


def _sign_taproot_bip341(priv_int: int, digest: bytes) -> dict[str, Any]:
    pt = vault_signatures.multiply(priv_int, G)
    assert pt is not None
    d = priv_int if pt[1] % 2 == 0 else N - priv_int
    internal_x = pt[0].to_bytes(32, "big")
    tweak = int.from_bytes(vault_signatures.tagged_hash("TapTweak", internal_x), "big") % N
    tweaked_d = (d + tweak) % N
    return _sign_schnorr_raw(tweaked_d, digest)


def _sign_ed25519(seed_bytes: bytes, msg: bytes) -> dict[str, Any]:
    priv = ed25519.Ed25519PrivateKey.from_private_bytes(seed_bytes)
    return {"scheme": "ed25519", "signature": priv.sign(msg).hex(), "recovery_id": None}


def _ed25519_pubkey_hex(seed_bytes: bytes) -> str:
    return ed25519.Ed25519PrivateKey.from_private_bytes(seed_bytes).public_key().public_bytes_raw().hex()


def _make_synthetic_hd_fixture() -> tuple[list[dict[str, Any]], dict[int, dict[str, Any]]]:
    """Generate 20 synthetic HD accounts with deterministic private scalars for real proof signing."""
    accounts: list[dict[str, Any]] = []
    privs: dict[int, dict[str, Any]] = {}
    for idx in range(vault_hd.ACCOUNT_LIMIT):
        evm_d = 10_000 + idx * 10 + 1
        btc_p2tr_d = 10_000 + idx * 10 + 2
        btc_p2pkh_d = 10_000 + idx * 10 + 3
        btc_p2wpkh_d = 10_000 + idx * 10 + 4
        sol_seed = hashlib.sha256(f"sol-hd-{idx}".encode()).digest()
        accounts.append(
            {
                "account": idx,
                "evm": _compressed_pubkey(evm_d),
                "bitcoin": _compressed_pubkey(btc_p2tr_d),
                "bitcoin_p2pkh": _compressed_pubkey(btc_p2pkh_d),
                "bitcoin_p2wpkh": _compressed_pubkey(btc_p2wpkh_d),
                "solana": _ed25519_pubkey_hex(sol_seed),
            }
        )
        privs[idx] = {
            "evm": evm_d,
            "bitcoin": btc_p2tr_d,
            "bitcoin_p2pkh": btc_p2pkh_d,
            "bitcoin_p2wpkh": btc_p2wpkh_d,
            "solana": sol_seed,
        }
    return accounts, privs


def _protected_key_envelope(cred, *, record_meta: dict[str, Any], ct_len: int = 48, tag: int = 1) -> dict[str, str]:
    base = cred.wrap_meta()
    wrap = {
        **base,
        "scheme": "machine-aesgcm-v1",
        "record_meta": record_meta,
        "dek_nonce": base64.b64encode(bytes([tag % 250 + 1]) * 12).decode("ascii"),
        "wrapped_dek": base64.b64encode(bytes([(tag + 7) % 250 + 1]) * 48).decode("ascii"),
    }
    return {
        "ciphertext": base64.b64encode(bytes([(tag + 13) % 250 + 1]) * ct_len).decode("ascii"),
        "nonce": base64.b64encode(bytes([(tag + 19) % 250 + 1]) * 12).decode("ascii"),
        "wrap_meta": json.dumps(wrap, separators=(",", ":")),
    }


def _fake_rebox_key(
    *,
    request_id: str,
    recipient_public_key: str,
    mode: str,
    name: str,
    envelope: dict[str, Any],
    expected_public_key: str | None = None,
    expected_account0: dict[str, str] | None = None,
) -> dict[str, Any]:
    _ = (request_id, recipient_public_key, envelope, expected_public_key, expected_account0)
    return {
        "name": name,
        "mode": mode,
        "blind_box": {
            "scheme": "hpke-x25519-hkdfsha256-aes256gcm-v1",
            "enc": base64.b64encode(b"E" * 32).decode("ascii"),
            "ct": base64.b64encode(b"C" * 48).decode("ascii"),
        },
    }


def _sign_all_slots(
    verify_context: dict[str, Any],
    *,
    local_secp_d: int | None = None,
    local_ed_seed: bytes | None = None,
    hd_privs: dict[int, dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    sigs: dict[str, dict[str, Any]] = {}
    for slot in verify_context["slots"]:
        msg = vault_standard_upgrade.build_key_upgrade_proof_message(
            verify_challenge_id=verify_context["verifyChallengeId"],
            secret_id=verify_context["secretId"],
            name=verify_context["name"],
            proof_nonce_hex=verify_context["proofNonce"],
            actual_envelope_sha256_hex=verify_context["stagedEnvelopeSha256"],
            slot=slot,
        )
        digest = hashlib.sha256(msg).digest()
        if slot == "local:secp256k1:ecdsa":
            assert local_secp_d is not None
            sigs[slot] = _sign_ecdsa_recoverable(local_secp_d, digest)
        elif slot == "local:secp256k1:taproot":
            assert local_secp_d is not None
            sigs[slot] = _sign_taproot_bip341(local_secp_d, digest)
        elif slot == "local:ed25519":
            assert local_ed_seed is not None
            sigs[slot] = _sign_ed25519(local_ed_seed, msg)
        else:
            assert hd_privs is not None
            parts = slot.split(":")
            idx = int(parts[1])
            if parts[2] == "evm":
                sigs[slot] = _sign_ecdsa_recoverable(hd_privs[idx]["evm"], digest)
            elif parts[2] == "solana":
                sigs[slot] = _sign_ed25519(hd_privs[idx]["solana"], msg)
            elif parts[3] == "p2pkh":
                sigs[slot] = _sign_ecdsa_der(hd_privs[idx]["bitcoin_p2pkh"], digest)
            elif parts[3] == "p2wpkh":
                sigs[slot] = _sign_ecdsa_der(hd_privs[idx]["bitcoin_p2wpkh"], digest)
            elif parts[3] == "p2tr":
                sigs[slot] = _sign_taproot_bip341(hd_privs[idx]["bitcoin"], digest)
            else:
                raise AssertionError(f"unexpected slot {slot}")
    return sigs


def _authorize_phase1(cred, factor_id: str, challenge_resp: dict[str, Any]) -> dict[str, Any]:
    ctx = challenge_resp["context"]
    ch_bytes = vault_standard_upgrade.key_challenge_bytes(ctx)
    next_count = getattr(cred, "_test_sign_count", 1) + 1
    cred._test_sign_count = next_count
    return cred.assertion_authz(
        challenge_id=ctx["challengeId"],
        factor_id=factor_id,
        challenge_b64=base64.b64encode(ch_bytes).decode("ascii"),
        sign_count=next_count,
    )


def test_local_secp256k1_two_phase_upgrade_verifies_ecdsa_and_server_derived_taproot_and_tightens_policy(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(api, "avault_rebox_key", _fake_rebox_key)
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda **kwargs: None)

    cred, factor_id = _setup_durable_passkey()
    priv_d = 0x123456789ABCDEF0123456789ABCDEF0123456789ABCDEF0123456789ABCDEF
    pk_hex = _compressed_pubkey(priv_d)

    with api._vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name="ETH_LOCAL",
            kind="keypair",
            signer_kind="local",
            protection="standard",
            sealed=_std_sealed("ETH_LOCAL_STD"),
            policy={"always_ask": False},
            public_meta={"signing_public_key": {"curve": "secp256k1", "public_key": pk_hex}},
        )
        # Seed a pending sign request to prove commit expires it atomically.
        vault_service.create_sign_request(
            conn,
            "ETH_LOCAL",
            digest="aa" * 32,
            scheme="ecdsa-secp256k1-recoverable",
        )

    # Phase 1: challenge -> rebox -> stage
    ch = api.create_vault_standard_upgrade_challenge(
        "ETH_LOCAL", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN, owner_session_binding="sess-owner-1"
    )
    assert ch["upgrade_kind"] == "keypair" and ch["mode"] == "keypair-secp256k1"
    rebox = api.rebox_vault_standard_upgrade(
        "ETH_LOCAL",
        {
            "context": ch["context"],
            "authorization": _authorize_phase1(cred, factor_id, ch),
            "recipient_public_key": SANDBOX_PUBKEY,
        },
        origin=ORIGIN,
        owner_session_binding="sess-owner-1",
    )
    assert rebox["upgrade_kind"] == "keypair" and rebox["mode"] == "keypair-secp256k1"

    cand_env = _protected_key_envelope(cred, record_meta={"kind": "keypair", "public_key": pk_hex}, ct_len=48, tag=11)
    staged = api.stage_vault_standard_upgrade(
        "ETH_LOCAL",
        {
            "commit_token": rebox["commit_token"],
            "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA,
            "envelope": cand_env,
        },
        origin=ORIGIN,
        owner_session_binding="sess-owner-1",
    )
    # A2 invariant: vault_secrets MUST STILL BE 100% STANDARD AND UNTOUCHED after stage!
    with api._vault_engine().connect() as conn:
        row_mid = conn.execute(select(vault_secrets).where(vault_secrets.c.name == "ETH_LOCAL")).mappings().one()
        assert row_mid["protection"] == "standard"
        assert row_mid["ciphertext"] == _std_sealed("ETH_LOCAL_STD").ciphertext

    # Guardrail #3 negative: untweaked raw Schnorr signature MUST be rejected (server derives Taproot output key itself!)
    verify_ctx = staged["verify_context"]
    bad_sigs = _sign_all_slots(verify_ctx, local_secp_d=priv_d)
    tap_msg = vault_standard_upgrade.build_key_upgrade_proof_message(
        verify_challenge_id=verify_ctx["verifyChallengeId"],
        secret_id=verify_ctx["secretId"],
        name="ETH_LOCAL",
        proof_nonce_hex=verify_ctx["proofNonce"],
        actual_envelope_sha256_hex=verify_ctx["stagedEnvelopeSha256"],
        slot="local:secp256k1:taproot",
    )
    bad_sigs["local:secp256k1:taproot"] = _sign_schnorr_raw(priv_d, hashlib.sha256(tap_msg).digest())
    with pytest.raises(api.VaultApiError) as untweaked_err:
        api.commit_vault_standard_upgrade(
            "ETH_LOCAL",
            {
                "verify_challenge_id": verify_ctx["verifyChallengeId"],
                "actual_envelope_sha256": verify_ctx["stagedEnvelopeSha256"],
                "signatures": bad_sigs,
            },
            origin=ORIGIN,
            owner_session_binding="sess-owner-1",
        )
    assert untweaked_err.value.code == "vault_standard_upgrade_verification_failed"

    # Happy path Phase 2 commit with real ECDSA recoverable + BIP-341 Taproot proofs
    good_sigs = _sign_all_slots(verify_ctx, local_secp_d=priv_d)
    committed = api.commit_vault_standard_upgrade(
        "ETH_LOCAL",
        {
            "verify_challenge_id": verify_ctx["verifyChallengeId"],
            "actual_envelope_sha256": verify_ctx["stagedEnvelopeSha256"],
            "signatures": good_sigs,
        },
        origin=ORIGIN,
        owner_session_binding="sess-owner-1",
    )
    assert committed["ok"] is True
    assert committed["verified_standard_row_removed"] is True
    assert committed["requests_expired"] >= 1
    assert committed["secret"]["protection"] == "protected"
    assert committed["secret"]["policy"]["always_ask"] is True
    assert committed["secret"]["signing_addresses"]["eth"].startswith("0x")

    with api._vault_engine().connect() as conn:
        row_after = conn.execute(select(vault_secrets).where(vault_secrets.c.name == "ETH_LOCAL")).mappings().one()
        assert row_after["protection"] == "protected"
        # Exact verbatim staged bytes written!
        assert row_after["ciphertext"] == staged["staged_envelope"]["ciphertext"]
        assert row_after["nonce"] == staged["staged_envelope"]["nonce"]
        assert row_after["wrap_meta"] == staged["staged_envelope"]["wrap_meta"]
        # Staged row consumed/deleted
        assert conn.execute(select(vault_standard_upgrade_staged)).mappings().all() == []
        # Pending sign request expired
        reqs = conn.execute(select(vault_requests).where(vault_requests.c.secret_name == "ETH_LOCAL")).mappings().all()
        assert all(r["status"] != "pending" for r in reqs)
        # Audit recorded
        audits = conn.execute(
            select(vault_audit).where(vault_audit.c.event == "protection-upgraded", vault_audit.c.secret_name == "ETH_LOCAL")
        ).mappings().all()
        assert len(audits) == 1

    # Replay of verify_challenge_id fails closed
    with pytest.raises(api.VaultApiError) as replay_err:
        api.commit_vault_standard_upgrade(
            "ETH_LOCAL",
            {
                "verify_challenge_id": verify_ctx["verifyChallengeId"],
                "actual_envelope_sha256": verify_ctx["stagedEnvelopeSha256"],
                "signatures": good_sigs,
            },
            origin=ORIGIN,
            owner_session_binding="sess-owner-1",
        )
    assert replay_err.value.code == "vault_standard_upgrade_commit_invalid"


def test_local_ed25519_two_phase_upgrade_and_cancel_deletes_staged_ciphertext(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(api, "avault_rebox_key", _fake_rebox_key)
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda **kwargs: None)

    cred, factor_id = _setup_durable_passkey()
    ed_seed = hashlib.sha256(b"sol-local-seed").digest()
    ed_pk = _ed25519_pubkey_hex(ed_seed)

    with api._vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name="SOL_LOCAL",
            kind="keypair",
            signer_kind="local",
            protection="standard",
            sealed=_std_sealed("SOL_STD"),
            public_meta={"signing_public_key": {"curve": "ed25519", "chain": "solana", "public_key": ed_pk}},
        )

    # Attempt 1: stage then cancel -> staged row deleted immediately, key stays Standard
    ch1 = api.create_vault_standard_upgrade_challenge(
        "SOL_LOCAL", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN, owner_session_binding="sess-ed"
    )
    rb1 = api.rebox_vault_standard_upgrade(
        "SOL_LOCAL",
        {
            "context": ch1["context"],
            "authorization": _authorize_phase1(cred, factor_id, ch1),
            "recipient_public_key": SANDBOX_PUBKEY,
        },
        origin=ORIGIN,
        owner_session_binding="sess-ed",
    )
    env1 = _protected_key_envelope(cred, record_meta={"kind": "keypair", "public_key": ed_pk, "curve": "ed25519"}, ct_len=48, tag=21)
    st1 = api.stage_vault_standard_upgrade(
        "SOL_LOCAL",
        {"commit_token": rb1["commit_token"], "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA, "envelope": env1},
        origin=ORIGIN,
        owner_session_binding="sess-ed",
    )
    cancelled = api.cancel_vault_standard_upgrade(
        "SOL_LOCAL",
        {"verify_challenge_id": st1["verify_context"]["verifyChallengeId"]},
        owner_session_binding="sess-ed",
    )
    assert cancelled == {"ok": True, "cancelled": 1}
    with api._vault_engine().connect() as conn:
        assert conn.execute(select(vault_standard_upgrade_staged)).mappings().all() == []
        assert conn.execute(select(vault_secrets.c.protection).where(vault_secrets.c.name == "SOL_LOCAL")).scalar_one() == "standard"

    # Attempt 2: complete through Phase 2
    ch2 = api.create_vault_standard_upgrade_challenge(
        "SOL_LOCAL", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN, owner_session_binding="sess-ed"
    )
    rb2 = api.rebox_vault_standard_upgrade(
        "SOL_LOCAL",
        {
            "context": ch2["context"],
            "authorization": _authorize_phase1(cred, factor_id, ch2),
            "recipient_public_key": SANDBOX_PUBKEY,
        },
        origin=ORIGIN,
        owner_session_binding="sess-ed",
    )
    env2 = _protected_key_envelope(cred, record_meta={"kind": "keypair", "public_key": ed_pk, "curve": "ed25519"}, ct_len=48, tag=22)
    st2 = api.stage_vault_standard_upgrade(
        "SOL_LOCAL",
        {"commit_token": rb2["commit_token"], "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA, "envelope": env2},
        origin=ORIGIN,
        owner_session_binding="sess-ed",
    )
    sigs = _sign_all_slots(st2["verify_context"], local_ed_seed=ed_seed)
    res = api.commit_vault_standard_upgrade(
        "SOL_LOCAL",
        {
            "verify_challenge_id": st2["verify_context"]["verifyChallengeId"],
            "actual_envelope_sha256": st2["verify_context"]["stagedEnvelopeSha256"],
            "signatures": sigs,
        },
        origin=ORIGIN,
        owner_session_binding="sess-ed",
    )
    assert res["secret"]["protection"] == "protected"
    assert res["secret"]["signing_curve"] == "ed25519"


@pytest.mark.parametrize("legacy_3key", [False, True], ids=["v1_5key", "legacy_3key"])
def test_hd_wallet_two_phase_upgrade_112b_seed_only_preserves_accounts_and_tightens_always_ask(
    tmp_path, monkeypatch, legacy_3key
):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(api, "avault_rebox_key", _fake_rebox_key)
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda **kwargs: None)

    cred, factor_id = _setup_durable_passkey()
    full_accounts, hd_privs = _make_synthetic_hd_fixture()
    if legacy_3key:
        legacy_input = [
            {"account": a["account"], "evm": a["evm"], "bitcoin": a["bitcoin"], "solana": a["solana"]}
            for a in full_accounts
        ]
        stored_accounts = vault_hd.import_accounts(legacy_input)
        pmeta = {"hd_accounts": stored_accounts}
        monkeypatch.setattr(api, "avault_hd_seed_derive_public", lambda name, env: full_accounts)
    else:
        stored_accounts = vault_hd.import_accounts(full_accounts, profile=vault_hd.BITCOIN_PROFILE)
        pmeta = {"bitcoin_profile": vault_hd.BITCOIN_PROFILE, "hd_accounts": stored_accounts}

    std_hd_sealed = Sealed(
        ciphertext=base64.b64encode(b"STD-HD-SEED-CIPHERTEXT-" + b"X" * 57).decode("ascii"),
        nonce=base64.b64encode(b"N" * 12).decode("ascii"),
        wrap_meta=json.dumps({"v": 1, "scheme": vault_hd.WRAP_SCHEME, "wrapped_dek": base64.b64encode(b"D" * 48).decode("ascii"), "dek_nonce": base64.b64encode(b"K" * 12).decode("ascii")}),
    )
    with api._vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name="HD_WALLET",
            kind="keypair",
            signer_kind="hd-seed",
            protection="standard",
            sealed=std_hd_sealed,
            public_meta=pmeta,
        )
        # Enable accounts 1 and 2 and assign custom names with always_ask=False to test preservation + tightening.
        for i in range(3):
            pmeta["hd_accounts"][i]["enabled"] = True
            pmeta["hd_accounts"][i]["name"] = f"Vault #{i}"
            pmeta["hd_accounts"][i]["always_ask"] = False
        conn.execute(
            vault_secrets.update()
            .where(vault_secrets.c.name == "HD_WALLET")
            .values(public_meta=json.dumps(pmeta))
        )

    ch = api.create_vault_standard_upgrade_challenge(
        "HD_WALLET", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN, owner_session_binding="sess-hd"
    )
    assert ch["mode"] == "hd-seed"
    assert ch["context"]["target"]["enabledAccountCount"] == 3
    rb = api.rebox_vault_standard_upgrade(
        "HD_WALLET",
        {
            "context": ch["context"],
            "authorization": _authorize_phase1(cred, factor_id, ch),
            "recipient_public_key": SANDBOX_PUBKEY,
        },
        origin=ORIGIN,
        owner_session_binding="sess-hd",
    )

    hd_rm = {"kind": "hd-seed", "profile": vault_hd.BITCOIN_PROFILE, "accounts": full_accounts}
    # Non-112B ciphertext (127B) MUST be rejected at stage!
    bad_len_env = _protected_key_envelope(cred, record_meta=hd_rm, ct_len=127, tag=30)
    with pytest.raises(api.VaultApiError) as bad_len_err:
        api.stage_vault_standard_upgrade(
            "HD_WALLET",
            {"commit_token": rb["commit_token"], "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA, "envelope": bad_len_env},
            origin=ORIGIN,
            owner_session_binding="sess-hd",
        )
    assert bad_len_err.value.code == "vault_standard_upgrade_envelope_invalid"

    # Re-issue Phase 1 for valid 112B seed-only envelope
    ch2 = api.create_vault_standard_upgrade_challenge(
        "HD_WALLET", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN, owner_session_binding="sess-hd"
    )
    rb2 = api.rebox_vault_standard_upgrade(
        "HD_WALLET",
        {
            "context": ch2["context"],
            "authorization": _authorize_phase1(cred, factor_id, ch2),
            "recipient_public_key": SANDBOX_PUBKEY,
        },
        origin=ORIGIN,
        owner_session_binding="sess-hd",
    )
    good_112_env = _protected_key_envelope(cred, record_meta=hd_rm, ct_len=112, tag=31)
    st = api.stage_vault_standard_upgrade(
        "HD_WALLET",
        {"commit_token": rb2["commit_token"], "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA, "envelope": good_112_env},
        origin=ORIGIN,
        owner_session_binding="sess-hd",
    )
    vctx = st["verify_context"]
    assert vctx["slots"] == [
        "hd:0:evm",
        "hd:0:btc:p2pkh",
        "hd:0:btc:p2wpkh",
        "hd:0:btc:p2tr",
        "hd:0:solana",
        "hd:2:evm",
        "hd:2:btc:p2tr",
        "hd:2:solana",
    ]
    sigs = _sign_all_slots(vctx, hd_privs=hd_privs)
    committed = api.commit_vault_standard_upgrade(
        "HD_WALLET",
        {
            "verify_challenge_id": vctx["verifyChallengeId"],
            "actual_envelope_sha256": vctx["stagedEnvelopeSha256"],
            "signatures": sigs,
        },
        origin=ORIGIN,
        owner_session_binding="sess-hd",
    )
    assert committed["secret"]["protection"] == "protected"
    assert committed["secret"]["bitcoin_profile"] == vault_hd.BITCOIN_PROFILE
    assert len(committed["secret"]["accounts"]) == 3
    assert [a["name"] for a in committed["secret"]["accounts"]] == ["Vault #0", "Vault #1", "Vault #2"]
    assert all(a["always_ask"] is True for a in committed["secret"]["accounts"])

    # Live everyday Protected HD reader MUST accept the 112B converted row cleanly!
    with api._vault_engine().connect() as conn:
        row = conn.execute(select(vault_secrets).where(vault_secrets.c.name == "HD_WALLET")).mappings().one()
        loaded = vault_protected_hd.stored_accounts(
            "HD_WALLET",
            Sealed(ciphertext=row["ciphertext"], nonce=row["nonce"], wrap_meta=row["wrap_meta"]),
            json.loads(row["public_meta"]),
        )
        assert len(loaded) == 20
        assert all(item["always_ask"] is True for item in loaded)
        assert [item["enabled"] for item in loaded[:4]] == [True, True, True, False]


def test_b5_concurrency_standard_sign_and_edit_abort_stage_and_commit_zero_toctou(tmp_path, monkeypatch):
    """Guardrail #4 + B5: concurrent Standard sign (use_count/last_used_at) or edit aborts conversion."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(api, "avault_rebox_key", _fake_rebox_key)
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda **kwargs: None)

    cred, factor_id = _setup_durable_passkey()
    ed_seed = hashlib.sha256(b"b5-concurrency").digest()
    ed_pk = _ed25519_pubkey_hex(ed_seed)

    with api._vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name="B5_KEY",
            kind="keypair",
            signer_kind="local",
            protection="standard",
            sealed=_std_sealed("B5_STD"),
            public_meta={"signing_public_key": {"curve": "ed25519", "chain": "solana", "public_key": ed_pk}},
        )

    # Case 1: Concurrent Standard sign bumps use_count & last_used_at between stage and commit -> state_changed!
    ch = api.create_vault_standard_upgrade_challenge(
        "B5_KEY", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN, owner_session_binding="sess-b5"
    )
    rb = api.rebox_vault_standard_upgrade(
        "B5_KEY",
        {
            "context": ch["context"],
            "authorization": _authorize_phase1(cred, factor_id, ch),
            "recipient_public_key": SANDBOX_PUBKEY,
        },
        origin=ORIGIN,
        owner_session_binding="sess-b5",
    )
    env = _protected_key_envelope(cred, record_meta={"kind": "keypair", "public_key": ed_pk, "curve": "ed25519"}, ct_len=48, tag=41)
    st = api.stage_vault_standard_upgrade(
        "B5_KEY",
        {"commit_token": rb["commit_token"], "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA, "envelope": env},
        origin=ORIGIN,
        owner_session_binding="sess-b5",
    )
    with api._vault_engine().begin() as conn:
        conn.execute(
            vault_secrets.update()
            .where(vault_secrets.c.name == "B5_KEY")
            .values(use_count=1, last_used_at="2026-12-15T01:00:00Z")
        )
    sigs = _sign_all_slots(st["verify_context"], local_ed_seed=ed_seed)
    with pytest.raises(api.VaultApiError) as err:
        api.commit_vault_standard_upgrade(
            "B5_KEY",
            {
                "verify_challenge_id": st["verify_context"]["verifyChallengeId"],
                "actual_envelope_sha256": st["verify_context"]["stagedEnvelopeSha256"],
                "signatures": sigs,
            },
            origin=ORIGIN,
            owner_session_binding="sess-b5",
        )
    assert err.value.code == "vault_standard_upgrade_state_changed"
    with api._vault_engine().connect() as conn:
        assert conn.execute(select(vault_secrets.c.protection).where(vault_secrets.c.name == "B5_KEY")).scalar_one() == "standard"


def test_b6_server_fault_cases_and_avault_0_1_19_gate_and_owner_only_routes(tmp_path, monkeypatch):
    """B6-1 (1B ciphertext flip), B6-2 (1B wrap_meta drift), B6-3 (wrong keyproof), avault <0.1.19, Owner-only HTTP."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda **kwargs: None)

    cred, factor_id = _setup_durable_passkey()
    ed_seed = hashlib.sha256(b"b6-faults").digest()
    ed_pk = _ed25519_pubkey_hex(ed_seed)
    wrong_seed = hashlib.sha256(b"b6-wrong").digest()

    with api._vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name="B6_KEY",
            kind="keypair",
            signer_kind="local",
            protection="standard",
            sealed=_std_sealed("B6_STD"),
            public_meta={"signing_public_key": {"curve": "ed25519", "chain": "solana", "public_key": ed_pk}},
        )

    # avault < 0.1.19 and missing helper both fail closed right at /challenge BEFORE issuing a challenge,
    # while external/MPC keys fail with signer_unsupported (never masked by avault_upgrade_required).
    with api._vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name="EXT_B6_KEY",
            kind="keypair",
            signer_kind="external",
            protection="standard",
            sealed=_std_sealed("EXT_B6"),
            public_meta={"signing_public_key": {"curve": "ed25519", "chain": "solana", "public_key": ed_pk}},
        )
    monkeypatch.setattr(api, "avault_status", lambda: {"installed": True, "version": "0.1.18", "path": "/fake/avault-0.1.18"})
    with pytest.raises(api.VaultApiError) as ext_err:
        api.create_vault_standard_upgrade_challenge(
            "EXT_B6_KEY", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN, owner_session_binding="sess-b6"
        )
    assert ext_err.value.code == "vault_standard_upgrade_signer_unsupported"
    assert ext_err.value.status == 400

    with pytest.raises(api.VaultApiError) as pre_old:
        api.create_vault_standard_upgrade_challenge(
            "B6_KEY", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN, owner_session_binding="sess-b6"
        )
    assert pre_old.value.code == "avault_upgrade_required"
    assert pre_old.value.status == 409

    monkeypatch.setattr(api, "avault_status", lambda: {"installed": False, "version": None, "path": None})
    with pytest.raises(api.VaultApiError) as missing_err:
        api.create_vault_standard_upgrade_challenge(
            "B6_KEY", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN, owner_session_binding="sess-b6"
        )
    assert missing_err.value.code == "avault_unavailable"
    assert missing_err.value.status == 503

    # Verify zero challenges were issued for those failed preflight checks!
    with api._vault_engine().connect() as conn:
        assert conn.execute(select(vault_operation_challenges).where(vault_operation_challenges.c.secret_name == "B6_KEY")).all() == []

    # Also verify /rebox enforces the 0.1.19 floor if avault downgrades after challenge issuance.
    monkeypatch.setattr(api, "avault_status", lambda: {"installed": True, "version": "0.1.19", "path": "/fake/avault"})
    ch0 = api.create_vault_standard_upgrade_challenge(
        "B6_KEY", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN, owner_session_binding="sess-b6"
    )
    monkeypatch.setattr(api, "avault_status", lambda: {"installed": True, "version": "0.1.18", "path": "/fake/avault-0.1.18"})
    with pytest.raises(api.VaultApiError) as old_avault:
        api.rebox_vault_standard_upgrade(
            "B6_KEY",
            {
                "context": ch0["context"],
                "authorization": _authorize_phase1(cred, factor_id, ch0),
                "recipient_public_key": SANDBOX_PUBKEY,
            },
            origin=ORIGIN,
            owner_session_binding="sess-b6",
        )
    assert old_avault.value.code == "avault_upgrade_required"
    assert old_avault.value.minimum_version == "0.1.19"

    monkeypatch.setattr(api, "avault_status", lambda: {"installed": True, "version": "0.1.19", "path": "/fake/avault"})
    monkeypatch.setattr(api, "avault_rebox_key", _fake_rebox_key)
    ch = api.create_vault_standard_upgrade_challenge(
        "B6_KEY", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN, owner_session_binding="sess-b6"
    )
    rb = api.rebox_vault_standard_upgrade(
        "B6_KEY",
        {
            "context": ch["context"],
            "authorization": _authorize_phase1(cred, factor_id, ch),
            "recipient_public_key": SANDBOX_PUBKEY,
        },
        origin=ORIGIN,
        owner_session_binding="sess-b6",
    )
    env = _protected_key_envelope(cred, record_meta={"kind": "keypair", "public_key": ed_pk, "curve": "ed25519"}, ct_len=48, tag=51)
    st = api.stage_vault_standard_upgrade(
        "B6_KEY",
        {"commit_token": rb["commit_token"], "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA, "envelope": env},
        origin=ORIGIN,
        owner_session_binding="sess-b6",
    )
    vctx = st["verify_context"]

    # B6-3: signature produced by a different keypair fails closed
    wrong_sigs = _sign_all_slots(vctx, local_ed_seed=wrong_seed)
    with pytest.raises(api.VaultApiError) as wrong_sig_err:
        api.commit_vault_standard_upgrade(
            "B6_KEY",
            {
                "verify_challenge_id": vctx["verifyChallengeId"],
                "actual_envelope_sha256": vctx["stagedEnvelopeSha256"],
                "signatures": wrong_sigs,
            },
            origin=ORIGIN,
            owner_session_binding="sess-b6",
        )
    assert wrong_sig_err.value.code == "vault_standard_upgrade_verification_failed"

    # B6-1: 1-byte mutation in persisted staged ciphertext fails closed at commit
    with api._vault_engine().begin() as conn:
        ct = bytearray(base64.b64decode(st["staged_envelope"]["ciphertext"]))
        ct[0] ^= 0x01
        conn.execute(
            vault_standard_upgrade_staged.update()
            .where(vault_standard_upgrade_staged.c.verify_challenge_id == vctx["verifyChallengeId"])
            .values(ciphertext=base64.b64encode(bytes(ct)).decode("ascii"))
        )
    good_sigs = _sign_all_slots(vctx, local_ed_seed=ed_seed)
    with pytest.raises(api.VaultApiError) as b61_err:
        api.commit_vault_standard_upgrade(
            "B6_KEY",
            {
                "verify_challenge_id": vctx["verifyChallengeId"],
                "actual_envelope_sha256": vctx["stagedEnvelopeSha256"],
                "signatures": good_sigs,
            },
            origin=ORIGIN,
            owner_session_binding="sess-b6",
        )
    assert b61_err.value.code == "vault_standard_upgrade_verification_failed"

    # Restore ciphertext and apply B6-2: 1-byte canonical wrap_meta drift -> fails closed at commit
    with api._vault_engine().begin() as conn:
        conn.execute(
            vault_standard_upgrade_staged.update()
            .where(vault_standard_upgrade_staged.c.verify_challenge_id == vctx["verifyChallengeId"])
            .values(
                ciphertext=st["staged_envelope"]["ciphertext"],
                wrap_meta=st["staged_envelope"]["wrap_meta"] + " ",
            )
        )
    with pytest.raises(api.VaultApiError) as b62_err:
        api.commit_vault_standard_upgrade(
            "B6_KEY",
            {
                "verify_challenge_id": vctx["verifyChallengeId"],
                "actual_envelope_sha256": vctx["stagedEnvelopeSha256"],
                "signatures": good_sigs,
            },
            origin=ORIGIN,
            owner_session_binding="sess-b6",
        )
    assert b62_err.value.code == "vault_standard_upgrade_verification_failed"

    # Secret MUST still be Standard and usable after all three B6 fault cases!
    with api._vault_engine().connect() as conn:
        assert conn.execute(select(vault_secrets.c.protection).where(vault_secrets.c.name == "B6_KEY")).scalar_one() == "standard"

    # Owner-only HTTP authorization rule covers stage and cancel
    assert authorization.required_instance_role("POST", "/api/vault/secrets/B6_KEY/upgrade-protection/stage") == "owner"
    assert authorization.required_instance_role("POST", "/api/vault/secrets/B6_KEY/upgrade-protection/cancel") == "owner"


def test_b5_intervening_sign_after_challenge_and_metadata_edit_without_updated_at_stop_conversion(tmp_path, monkeypatch):
    """GPT R1 P1 & P2: sign between challenge->rebox and update_secret_metadata between stage->commit both fail closed."""
    from storage import read_only_query

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(api, "avault_rebox_key", _fake_rebox_key)
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda **kwargs: None)

    cred, factor_id = _setup_durable_passkey()
    ed_seed = bytes(range(120, 152))
    ed_pk = _ed25519_pubkey_hex(ed_seed)
    with api._vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name="CONCUR_KEY",
            kind="keypair",
            signer_kind="local",
            protection="standard",
            sealed=_std_sealed("CONCUR_STD"),
            public_meta={"signing_public_key": {"curve": "ed25519", "chain": "solana", "public_key": ed_pk}},
        )

    # 1. Challenge -> intervening Standard sign (record_signing_use: bumps use_count/last_used_at, NOT updated_at) -> rebox MUST reject!
    ch1 = api.create_vault_standard_upgrade_challenge(
        "CONCUR_KEY",
        {"recipient_public_key": SANDBOX_PUBKEY},
        origin=ORIGIN,
        owner_session_binding="sess-b5",
    )
    with api._vault_engine().begin() as conn:
        vault_service.record_signing_use(conn, "CONCUR_KEY")
    with pytest.raises(api.VaultApiError) as sign_err:
        api.rebox_vault_standard_upgrade(
            "CONCUR_KEY",
            {
                "context": ch1["context"],
                "recipient_public_key": SANDBOX_PUBKEY,
                "authorization": _authorize_phase1(cred, factor_id, ch1),
            },
            origin=ORIGIN,
            owner_session_binding="sess-b5",
        )
    assert sign_err.value.code == "vault_standard_upgrade_state_changed"

    # 2. Challenge bound to sess-a -> rebox from sess-b MUST reject with authz_invalid (403)!
    ch2 = api.create_vault_standard_upgrade_challenge(
        "CONCUR_KEY",
        {"recipient_public_key": SANDBOX_PUBKEY},
        origin=ORIGIN,
        owner_session_binding="sess-a",
    )
    with pytest.raises(api.VaultApiError) as sess_err:
        api.rebox_vault_standard_upgrade(
            "CONCUR_KEY",
            {
                "context": ch2["context"],
                "recipient_public_key": SANDBOX_PUBKEY,
                "authorization": _authorize_phase1(cred, factor_id, ch2),
            },
            origin=ORIGIN,
            owner_session_binding="sess-b",
        )
    assert sess_err.value.code == "vault_standard_upgrade_authz_invalid"
    assert sess_err.value.status == 403

    # 3. Stage -> verify local ciphertext length != 48 (47B & 49B) is rejected at stage!
    reboxed = api.rebox_vault_standard_upgrade(
        "CONCUR_KEY",
        {
            "context": ch2["context"],
            "recipient_public_key": SANDBOX_PUBKEY,
            "authorization": _authorize_phase1(cred, factor_id, ch2),
        },
        origin=ORIGIN,
        owner_session_binding="sess-a",
    )
    for bad_len in (47, 49):
        bad_env = _protected_key_envelope(
            cred,
            record_meta={"kind": "keypair", "public_key": ed_pk, "curve": "ed25519"},
            ct_len=bad_len,
            tag=bad_len,
        )
        with pytest.raises(api.VaultApiError) as len_err:
            api.stage_vault_standard_upgrade(
                "CONCUR_KEY",
                {
                    "commit_token": reboxed["commit_token"],
                    "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA,
                    "envelope": bad_env,
                },
                origin=ORIGIN,
                owner_session_binding="sess-a",
            )
        assert len_err.value.code == "vault_standard_upgrade_envelope_invalid"

    # Stage validly, then call update_secret_metadata (does NOT bump updated_at!) -> commit MUST reject!
    staged_env = _protected_key_envelope(
        cred,
        record_meta={"kind": "keypair", "public_key": ed_pk, "curve": "ed25519"},
        ct_len=48,
        tag=55,
    )
    st = api.stage_vault_standard_upgrade(
        "CONCUR_KEY",
        {
            "commit_token": reboxed["commit_token"],
            "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA,
            "envelope": staged_env,
        },
        origin=ORIGIN,
        owner_session_binding="sess-a",
    )
    assert "vault_standard_upgrade_staged" in read_only_query._DENIED_TABLES

    with api._vault_engine().begin() as conn:
        vault_service.update_secret_metadata(conn, "CONCUR_KEY", description="edited", tags=["edited"])

    vctx = st["verify_context"]
    with pytest.raises(api.VaultApiError) as meta_err:
        api.commit_vault_standard_upgrade(
            "CONCUR_KEY",
            {
                "verify_challenge_id": vctx["verifyChallengeId"],
                "actual_envelope_sha256": vctx["stagedEnvelopeSha256"],
                "signatures": _sign_all_slots(vctx, local_ed_seed=ed_seed),
            },
            origin=ORIGIN,
            owner_session_binding="sess-a",
        )
    assert meta_err.value.code == "vault_standard_upgrade_state_changed"

    # Malformed cancel payload MUST reject with 400 (no silent broad cancel).
    with pytest.raises(api.VaultApiError) as cancel_err:
        api.cancel_vault_standard_upgrade("CONCUR_KEY", {}, owner_session_binding="sess-a")
    assert cancel_err.value.status == 400


def test_expired_stage_durable_delete_parent_delete_sweep_and_avault_fallback(tmp_path, monkeypatch):
    """GPT R1 P2: expired commit durably deletes staged row; delete_secret & sweep clean staged; avault fallback has no TypeError."""
    import subprocess

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(api, "avault_rebox_key", _fake_rebox_key)
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda **kwargs: None)

    cred, factor_id = _setup_durable_passkey()
    ed_seed = bytes(range(160, 192))
    ed_pk = _ed25519_pubkey_hex(ed_seed)
    with api._vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name="EXP_KEY",
            kind="keypair",
            signer_kind="local",
            protection="standard",
            sealed=_std_sealed("EXP_STD"),
            public_meta={"signing_public_key": {"curve": "ed25519", "chain": "solana", "public_key": ed_pk}},
        )

    ch = api.create_vault_standard_upgrade_challenge(
        "EXP_KEY", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN, owner_session_binding="sess-exp"
    )
    reboxed = api.rebox_vault_standard_upgrade(
        "EXP_KEY",
        {
            "context": ch["context"],
            "recipient_public_key": SANDBOX_PUBKEY,
            "authorization": _authorize_phase1(cred, factor_id, ch),
        },
        origin=ORIGIN,
        owner_session_binding="sess-exp",
    )
    st = api.stage_vault_standard_upgrade(
        "EXP_KEY",
        {
            "commit_token": reboxed["commit_token"],
            "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA,
            "envelope": _protected_key_envelope(
                cred, record_meta={"kind": "keypair", "public_key": ed_pk, "curve": "ed25519"}, ct_len=48, tag=66
            ),
        },
        origin=ORIGIN,
        owner_session_binding="sess-exp",
    )
    vctx = st["verify_context"]
    with api._vault_engine().begin() as conn:
        conn.execute(
            vault_standard_upgrade_staged.update()
            .where(vault_standard_upgrade_staged.c.verify_challenge_id == vctx["verifyChallengeId"])
            .values(expires_at="2020-01-01T00:00:00.000Z")
        )
    with pytest.raises(api.VaultApiError) as exp_err:
        api.commit_vault_standard_upgrade(
            "EXP_KEY",
            {
                "verify_challenge_id": vctx["verifyChallengeId"],
                "actual_envelope_sha256": vctx["stagedEnvelopeSha256"],
                "signatures": _sign_all_slots(vctx, local_ed_seed=ed_seed),
            },
            origin=ORIGIN,
            owner_session_binding="sess-exp",
        )
    assert exp_err.value.code == "vault_standard_upgrade_commit_expired"
    with api._vault_engine().connect() as conn:
        assert conn.execute(select(vault_standard_upgrade_staged)).all() == []

    # Stage again, expire it, and verify sweep_temporary_secrets purges expired staged rows!
    ch2 = api.create_vault_standard_upgrade_challenge(
        "EXP_KEY", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN, owner_session_binding="sess-exp"
    )
    reboxed2 = api.rebox_vault_standard_upgrade(
        "EXP_KEY",
        {
            "context": ch2["context"],
            "recipient_public_key": SANDBOX_PUBKEY,
            "authorization": _authorize_phase1(cred, factor_id, ch2),
        },
        origin=ORIGIN,
        owner_session_binding="sess-exp",
    )
    st2 = api.stage_vault_standard_upgrade(
        "EXP_KEY",
        {
            "commit_token": reboxed2["commit_token"],
            "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA,
            "envelope": _protected_key_envelope(
                cred, record_meta={"kind": "keypair", "public_key": ed_pk, "curve": "ed25519"}, ct_len=48, tag=67
            ),
        },
        origin=ORIGIN,
        owner_session_binding="sess-exp",
    )
    with api._vault_engine().begin() as conn:
        conn.execute(
            vault_standard_upgrade_staged.update()
            .where(vault_standard_upgrade_staged.c.verify_challenge_id == st2["verify_context"]["verifyChallengeId"])
            .values(expires_at="2020-01-01T00:00:00.000Z")
        )
    vault_service.sweep_temporary_secrets(api._vault_engine())
    with api._vault_engine().connect() as conn:
        assert conn.execute(select(vault_standard_upgrade_staged)).all() == []

    # Stage again (non-expired) and verify delete_secret removes orphaned staged rows!
    ch3 = api.create_vault_standard_upgrade_challenge(
        "EXP_KEY", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN, owner_session_binding="sess-exp"
    )
    reboxed3 = api.rebox_vault_standard_upgrade(
        "EXP_KEY",
        {
            "context": ch3["context"],
            "recipient_public_key": SANDBOX_PUBKEY,
            "authorization": _authorize_phase1(cred, factor_id, ch3),
        },
        origin=ORIGIN,
        owner_session_binding="sess-exp",
    )
    api.stage_vault_standard_upgrade(
        "EXP_KEY",
        {
            "commit_token": reboxed3["commit_token"],
            "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA,
            "envelope": _protected_key_envelope(
                cred, record_meta={"kind": "keypair", "public_key": ed_pk, "curve": "ed25519"}, ct_len=48, tag=68
            ),
        },
        origin=ORIGIN,
        owner_session_binding="sess-exp",
    )
    with api._vault_engine().begin() as conn:
        vault_service.delete_secret(conn, "EXP_KEY")
    with api._vault_engine().connect() as conn:
        assert conn.execute(select(vault_standard_upgrade_staged)).all() == []

    # Verify avault_rebox_key unsupported-subcommand fallback raises typed AvaultError (never TypeError)!
    monkeypatch.undo()
    monkeypatch.setattr(api, "_require_avault_key_upgrade_surface", lambda _f: None)
    monkeypatch.setattr(
        api,
        "_run_avault",
        lambda *_a, **_kw: subprocess.CompletedProcess(
            ["avault", "rebox-key"], 2, stdout=b"", stderr=b"error: unrecognized subcommand 'rebox-key'"
        ),
    )
    with pytest.raises(api.AvaultError) as fb_err:
        api.avault_rebox_key(
            request_id="req1",
            recipient_public_key=SANDBOX_PUBKEY,
            mode="keypair-ed25519",
            name="EXP_KEY",
            envelope={"ciphertext": "AA==", "nonce": "AA==", "wrap_meta": "{}"},
            expected_public_key=ed_pk,
        )
    assert getattr(fb_err.value, "minimum_version", None) == api.AVAULT_KEY_UPGRADE_MIN_VERSION


def test_idle_sweep_avoids_writer_lock_and_respects_batch_limit(tmp_path, monkeypatch):
    """GPT R2 P2-2: empty sweep_temporary_secrets takes no SQLite write lock; due staged sweep respects limit."""
    import sqlite3

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda **kwargs: None)
    engine = api._vault_engine()
    db_path = engine.url.database
    assert db_path

    # 1. Hold a SQLite writer lock on a second connection and run idle sweep -> MUST NOT block or raise SQLITE_BUSY!
    locker = sqlite3.connect(db_path, timeout=0.05)
    try:
        locker.execute("BEGIN IMMEDIATE")
        assert vault_service.sweep_temporary_secrets(engine, limit=2) == 0
        locker.rollback()
    finally:
        locker.close()

    # 2. Seed 3 expired staged rows and confirm limit=2 deletes only 2 in the first pass, then 1 in the second!
    with engine.begin() as conn:
        for i in range(3):
            conn.execute(
                vault_standard_upgrade_staged.insert().values(
                    verify_challenge_id=f"vfy_lim_{i}",
                    commit_id=f"vuc_lim_{i}",
                    secret_id=f"vlt_lim_{i}",
                    secret_name=f"LIM_KEY_{i}",
                    mode="keypair-ed25519",
                    secret_updated_at="2026-12-15T00:00:00Z",
                    secret_use_count=0,
                    secret_last_used_at=None,
                    ciphertext=base64.b64encode(b"C" * 48).decode("ascii"),
                    nonce=base64.b64encode(b"N" * 12).decode("ascii"),
                    wrap_meta="{}",
                    staged_envelope_sha256="a" * 64,
                    proof_nonce="b" * 64,
                    slots_json='["local:ed25519"]',
                    expected_public_json='"00"',
                    enabled_account_count=None,
                    owner_session_binding="sess-lim",
                    rp_id=RP_ID,
                    origin=ORIGIN,
                    factor_id=None,
                    expires_at=f"2020-01-01T00:00:0{i}.000Z",
                    created_at="2020-01-01T00:00:00Z",
                )
            )
    vault_service.sweep_temporary_secrets(engine, limit=2)
    with engine.connect() as conn:
        remaining = conn.execute(select(vault_standard_upgrade_staged.c.verify_challenge_id)).scalars().all()
    assert remaining == ["vfy_lim_2"]
    vault_service.sweep_temporary_secrets(engine, limit=2)
    with engine.connect() as conn:
        assert conn.execute(select(vault_standard_upgrade_staged)).all() == []


def test_live_sandbox_signature_result_shape_and_scheme_validation():
    """Round 4: accept live vault-sandbox 3-key SignatureResult objects and reject scheme/recovery_id/extra-key violations."""
    secp_d = 0x4242424242424242424242424242424242424242424242424242424242424242
    secp_pk = _compressed_pubkey(secp_d)
    ed_seed = hashlib.sha256(b"round4-ed-seed").digest()
    ed_pk = _ed25519_pubkey_hex(ed_seed)
    hd_accounts, hd_privs = _make_synthetic_hd_fixture()

    msg = b"round4-proof-message"
    digest = hashlib.sha256(msg).digest()

    ecdsa_sig = _sign_ecdsa_recoverable(secp_d, digest)
    taproot_sig = _sign_taproot_bip341(secp_d, digest)
    ed_sig = _sign_ed25519(ed_seed, msg)
    hd_evm_sig = _sign_ecdsa_recoverable(hd_privs[0]["evm"], digest)
    hd_p2pkh_sig = _sign_ecdsa_der(hd_privs[0]["bitcoin_p2pkh"], digest)
    hd_p2wpkh_sig = _sign_ecdsa_der(hd_privs[0]["bitcoin_p2wpkh"], digest)
    hd_p2tr_sig = _sign_taproot_bip341(hd_privs[0]["bitcoin"], digest)
    hd_sol_sig = _sign_ed25519(hd_privs[0]["solana"], msg)

    # Exact 3-key live sandbox fixtures pass for every slot & scheme
    assert set(ecdsa_sig) == {"scheme", "signature", "recovery_id"} and isinstance(ecdsa_sig["recovery_id"], int)
    assert set(taproot_sig) == {"scheme", "signature", "recovery_id"} and taproot_sig["recovery_id"] is None
    assert set(ed_sig) == {"scheme", "signature", "recovery_id"} and ed_sig["recovery_id"] is None
    assert set(hd_p2pkh_sig) == {"scheme", "signature", "recovery_id"} and hd_p2pkh_sig["recovery_id"] is None

    vault_service._verify_key_upgrade_proof_slot(
        slot="local:secp256k1:ecdsa",
        msg=msg,
        signature=ecdsa_sig,
        mode="keypair-secp256k1",
        old_local_pk_hex=secp_pk,
        old_hd_accounts=None,
        verified_hd_table=None,
    )
    vault_service._verify_key_upgrade_proof_slot(
        slot="local:secp256k1:taproot",
        msg=msg,
        signature=taproot_sig,
        mode="keypair-secp256k1",
        old_local_pk_hex=secp_pk,
        old_hd_accounts=None,
        verified_hd_table=None,
    )
    vault_service._verify_key_upgrade_proof_slot(
        slot="local:ed25519",
        msg=msg,
        signature=ed_sig,
        mode="keypair-ed25519",
        old_local_pk_hex=ed_pk,
        old_hd_accounts=None,
        verified_hd_table=None,
    )
    for slot, sig in (
        ("hd:0:evm", hd_evm_sig),
        ("hd:0:btc:p2pkh", hd_p2pkh_sig),
        ("hd:0:btc:p2wpkh", hd_p2wpkh_sig),
        ("hd:0:btc:p2tr", hd_p2tr_sig),
        ("hd:0:solana", hd_sol_sig),
    ):
        vault_service._verify_key_upgrade_proof_slot(
            slot=slot,
            msg=msg,
            signature=sig,
            mode="hd-seed",
            old_local_pk_hex=None,
            old_hd_accounts=hd_accounts,
            verified_hd_table=hd_accounts,
        )

    # Reject mismatched or non-string scheme on every slot kind
    for slot, sig, mode, pk, hda in (
        ("local:secp256k1:ecdsa", {**ecdsa_sig, "scheme": "ecdsa-secp256k1-der"}, "keypair-secp256k1", secp_pk, None),
        ("local:secp256k1:taproot", {**taproot_sig, "scheme": "schnorr-secp256k1-bip340"}, "keypair-secp256k1", secp_pk, None),
        ("local:ed25519", {**ed_sig, "scheme": None}, "keypair-ed25519", ed_pk, None),
        ("hd:0:evm", {**hd_evm_sig, "scheme": "ed25519"}, "hd-seed", None, hd_accounts),
        ("hd:0:btc:p2pkh", {**hd_p2pkh_sig, "scheme": "ecdsa-secp256k1-recoverable"}, "hd-seed", None, hd_accounts),
        ("hd:0:btc:p2tr", {**hd_p2tr_sig, "scheme": "ecdsa-secp256k1-der"}, "hd-seed", None, hd_accounts),
        ("hd:0:solana", {**hd_sol_sig, "scheme": "ecdsa-secp256k1-recoverable"}, "hd-seed", None, hd_accounts),
    ):
        with pytest.raises(ValueError, match="unexpected signature scheme"):
            vault_service._verify_key_upgrade_proof_slot(
                slot=slot,
                msg=msg,
                signature=sig,
                mode=mode,
                old_local_pk_hex=pk,
                old_hd_accounts=hda,
                verified_hd_table=hda,
            )

    # Reject recovery_id: None on recoverable ECDSA slots
    with pytest.raises(ValueError, match="recovery_id"):
        vault_service._verify_key_upgrade_proof_slot(
            slot="local:secp256k1:ecdsa",
            msg=msg,
            signature={**ecdsa_sig, "recovery_id": None},
            mode="keypair-secp256k1",
            old_local_pk_hex=secp_pk,
            old_hd_accounts=None,
            verified_hd_table=None,
        )
    with pytest.raises(ValueError, match="recovery_id"):
        vault_service._verify_key_upgrade_proof_slot(
            slot="hd:0:evm",
            msg=msg,
            signature={**hd_evm_sig, "recovery_id": None},
            mode="hd-seed",
            old_local_pk_hex=None,
            old_hd_accounts=hd_accounts,
            verified_hd_table=hd_accounts,
        )

    # Reject non-None recovery_id on non-recoverable slots
    for slot, sig, mode, pk, hda in (
        ("local:secp256k1:taproot", {**taproot_sig, "recovery_id": 0}, "keypair-secp256k1", secp_pk, None),
        ("local:ed25519", {**ed_sig, "recovery_id": 0}, "keypair-ed25519", ed_pk, None),
        ("hd:0:btc:p2pkh", {**hd_p2pkh_sig, "recovery_id": 0}, "hd-seed", None, hd_accounts),
        ("hd:0:btc:p2wpkh", {**hd_p2wpkh_sig, "recovery_id": 0}, "hd-seed", None, hd_accounts),
        ("hd:0:btc:p2tr", {**hd_p2tr_sig, "recovery_id": 0}, "hd-seed", None, hd_accounts),
        ("hd:0:solana", {**hd_sol_sig, "recovery_id": 0}, "hd-seed", None, hd_accounts),
    ):
        with pytest.raises(ValueError, match="recovery_id"):
            vault_service._verify_key_upgrade_proof_slot(
                slot=slot,
                msg=msg,
                signature=sig,
                mode=mode,
                old_local_pk_hex=pk,
                old_hd_accounts=hda,
                verified_hd_table=hda,
            )

    # Reject unknown extra key
    with pytest.raises(ValueError, match="invalid signature shape"):
        vault_service._verify_key_upgrade_proof_slot(
            slot="local:ed25519",
            msg=msg,
            signature={**ed_sig, "extra": True},
            mode="keypair-ed25519",
            old_local_pk_hex=ed_pk,
            old_hd_accounts=None,
            verified_hd_table=None,
        )


def test_signing_key_legacy_record_attests_only_on_phase2_commit(tmp_path, monkeypatch):
    """Signing-key 2-phase upgrade on Shape 1 (source='legacy-record') keeps vault.setup.v1 untouched at stage and promotes atomically at Phase 2 commit."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(api, "avault_rebox_key", _fake_rebox_key)
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda **kwargs: None)

    cred = WebAuthnTestCredential(rp_id=RP, origin=ORIGIN, credential_id=b"owner-legacy-key-cred")
    ed_seed = bytes(range(200, 232))
    ed_pk = _ed25519_pubkey_hex(ed_seed)
    with api._vault_engine().begin() as conn:
        options = vault_service.create_webauthn_registration_options(conn, rp_id=RP, origin=ORIGIN)
        reg = cred.registration_payload(
            challenge_id=options["challenge_id"],
            challenge_b64=options["webauthn"]["challenge"],
        )
        factor_id = str(vault_service.register_webauthn_factor(conn, reg, rp_id=RP, origin=ORIGIN, establishment=True)["factor"]["id"])
        vault_service.create_secret(
            conn, name="OLD_PROT_FOR_KEY", kind="static", protection="protected",
            sealed=vault_service.Sealed(
                ciphertext=base64.b64encode(b"x" * 32).decode("ascii"),
                nonce=base64.b64encode(b"n" * 12).decode("ascii"),
                wrap_meta=_protected_key_envelope(cred, record_meta={"kind": "static"}, ct_len=32, tag=1)["wrap_meta"],
            ),
        )
        vault_service.delete_secret(conn, "OLD_PROT_FOR_KEY")
        vault_service.create_secret(
            conn,
            name="LEGACY_ED_KEY",
            kind="keypair",
            signer_kind="local",
            protection="standard",
            sealed=_std_sealed("LEGACY_ED_STD"),
            public_meta={"signing_public_key": {"curve": "ed25519", "chain": "solana", "public_key": ed_pk}},
        )
        before_setup = vault_service._read_vault_setup(conn)
        assert before_setup is not None and before_setup["source"] == "legacy-record"

    ch = api.create_vault_standard_upgrade_challenge(
        "LEGACY_ED_KEY", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN, owner_session_binding="sess-leg"
    )
    assert ch["ok"] is True
    assert ch.get("requires_root_attestation") is True
    reboxed = api.rebox_vault_standard_upgrade(
        "LEGACY_ED_KEY",
        {
            "context": ch["context"],
            "recipient_public_key": SANDBOX_PUBKEY,
            "authorization": _authorize_phase1(cred, factor_id, ch),
        },
        origin=ORIGIN,
        owner_session_binding="sess-leg",
    )
    st = api.stage_vault_standard_upgrade(
        "LEGACY_ED_KEY",
        {
            "commit_token": reboxed["commit_token"],
            "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA,
            "envelope": _protected_key_envelope(
                cred, record_meta={"kind": "keypair", "public_key": ed_pk, "curve": "ed25519"}, ct_len=48, tag=77
            ),
        },
        origin=ORIGIN,
        owner_session_binding="sess-leg",
    )
    # After Phase 1 stage (before Phase 2 commit), vault.setup.v1 MUST still be source="legacy-record".
    with api._vault_engine().connect() as conn:
        mid_setup = vault_service._read_vault_setup(conn)
        assert mid_setup is not None and mid_setup["source"] == "legacy-record"

    vctx = st["verify_context"]
    committed = api.commit_vault_standard_upgrade(
        "LEGACY_ED_KEY",
        {
            "verify_challenge_id": vctx["verifyChallengeId"],
            "actual_envelope_sha256": vctx["stagedEnvelopeSha256"],
            "signatures": _sign_all_slots(vctx, local_ed_seed=ed_seed),
        },
        origin=ORIGIN,
        owner_session_binding="sess-leg",
    )
    assert committed["ok"] is True
    assert committed["secret"]["protection"] == "protected"
    with api._vault_engine().connect() as conn:
        after_setup = vault_service._read_vault_setup(conn)
        assert after_setup is not None
        assert after_setup["source"] == "legacy-attested"
        assert after_setup["factor_id"] == factor_id
        assert after_setup["attested_from"] == "legacy-record"
        assert after_setup["attested_challenge_id"] == vctx["verifyChallengeId"]


def test_signing_key_legacy_root_drift_rejected_at_rebox_and_stage(tmp_path, monkeypatch):
    """GPT R1 P1-1 (keypair): rotating sole Protected root A -> B (same cred) between challenge->rebox or rebox->stage rejects with root_mismatch."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(api, "avault_rebox_key", _fake_rebox_key)
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda **kwargs: None)

    cred = WebAuthnTestCredential(rp_id=RP, origin=ORIGIN, credential_id=b"key-drift-owner-cred")
    ed_seed = bytes(range(210, 242))
    ed_pk = _ed25519_pubkey_hex(ed_seed)
    wm_a = _protected_key_envelope(cred, record_meta={"kind": "static"}, ct_len=32, tag=1)["wrap_meta"]
    wm_b_obj = json.loads(wm_a)
    wm_b_obj["copies"][0]["prf_salt"] = base64.b64encode(b"\xaa" * 32).decode("ascii")
    wm_b = json.dumps(wm_b_obj, separators=(",", ":"))

    with api._vault_engine().begin() as conn:
        options = vault_service.create_webauthn_registration_options(conn, rp_id=RP, origin=ORIGIN)
        reg = cred.registration_payload(
            challenge_id=options["challenge_id"],
            challenge_b64=options["webauthn"]["challenge"],
        )
        factor_id = str(vault_service.register_webauthn_factor(conn, reg, rp_id=RP, origin=ORIGIN, establishment=True)["factor"]["id"])
        vault_service.create_secret(
            conn, name="KEY_DRIFT_PROT", kind="static", protection="protected",
            sealed=Sealed(ciphertext=base64.b64encode(b"a" * 32).decode("ascii"), nonce=base64.b64encode(b"n" * 12).decode("ascii"), wrap_meta=wm_a),
        )
        vault_service.create_secret(
            conn,
            name="KEY_DRIFT_STD",
            kind="keypair",
            signer_kind="local",
            protection="standard",
            sealed=_std_sealed("KEY_DRIFT_STD"),
            public_meta={"signing_public_key": {"curve": "ed25519", "chain": "solana", "public_key": ed_pk}},
        )

    # Rotate A -> B between challenge and rebox
    ch1 = api.create_vault_standard_upgrade_challenge(
        "KEY_DRIFT_STD", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN, owner_session_binding="sess-kd"
    )
    with api._vault_engine().begin() as conn:
        vault_service.rotate_secret(
            conn, "KEY_DRIFT_PROT",
            Sealed(ciphertext=base64.b64encode(b"b" * 32).decode("ascii"), nonce=base64.b64encode(b"m" * 12).decode("ascii"), wrap_meta=wm_b),
        )
    with pytest.raises(api.VaultApiError) as err1:
        api.rebox_vault_standard_upgrade(
            "KEY_DRIFT_STD",
            {"context": ch1["context"], "recipient_public_key": SANDBOX_PUBKEY, "authorization": _authorize_phase1(cred, factor_id, ch1)},
            origin=ORIGIN,
            owner_session_binding="sess-kd",
        )
    assert err1.value.code == "vault_standard_upgrade_root_mismatch"

    # Rotate B -> A between rebox and stage
    ch2 = api.create_vault_standard_upgrade_challenge(
        "KEY_DRIFT_STD", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN, owner_session_binding="sess-kd"
    )
    reb2 = api.rebox_vault_standard_upgrade(
        "KEY_DRIFT_STD",
        {"context": ch2["context"], "recipient_public_key": SANDBOX_PUBKEY, "authorization": _authorize_phase1(cred, factor_id, ch2)},
        origin=ORIGIN,
        owner_session_binding="sess-kd",
    )
    with api._vault_engine().begin() as conn:
        vault_service.rotate_secret(
            conn, "KEY_DRIFT_PROT",
            Sealed(ciphertext=base64.b64encode(b"c" * 32).decode("ascii"), nonce=base64.b64encode(b"k" * 12).decode("ascii"), wrap_meta=wm_a),
        )
    with pytest.raises(api.VaultApiError) as err2:
        api.stage_vault_standard_upgrade(
            "KEY_DRIFT_STD",
            {
                "commit_token": reb2["commit_token"],
                "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA,
                "envelope": _protected_key_envelope(cred, record_meta={"kind": "keypair", "public_key": ed_pk, "curve": "ed25519"}, ct_len=48, tag=88),
            },
            origin=ORIGIN,
            owner_session_binding="sess-kd",
        )
    assert err2.value.code == "vault_standard_upgrade_root_mismatch"


