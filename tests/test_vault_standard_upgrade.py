"""Comprehensive backend tests for one-way Standard -> Protected Vault conversion and 33-128 field Protected cap.

Covers all 5 security requirements and product invariants:
1. Recipient key digest binding and rejection of low-order / swapped recipient keys.
2. Atomic single-row in-place replacement with pre-commit verification, PRAGMA secure_delete=ON,
   WAL truncation removing overwritten Standard ciphertext bytes from .db and .db-wal,
   and clean rollback on pre-commit / mid-commit crashes.
3. Policy preservation (always_ask preserved verbatim and Protected grants remain one-shot only).
4. Instance Owner-only enforcement across challenge/rebox/commit, POST /api/vault/setup,
   POST /api/vault/authz/factors/webauthn/*, and establishing_vmk=True; commit_token bound to
   exact Owner session, recipient key digest, secret_id, and updated_at.
5. Active grant and pending request expiry in the same transaction; --grant-id returns
   grant_unavailable with actionable protection_upgraded message and 0 new cards;
   calls without --grant-id raise an ordinary approval_required card.
6. Protected 33-128 field cap across create, update_fields, reveal-context, run/inject/totp,
   and Standard -> Protected upgrade (129 rejected).
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from storage import resource_access_service, vault_hd, vault_service, vault_setup, vault_standard_upgrade
from storage.models import state_meta, vault_audit, vault_auth_factors, vault_grants, vault_requests, vault_secrets
from storage.vault_crypto import Sealed
from tests.vault_webauthn_helpers import WebAuthnTestCredential
from vibe import api, cli
from vibe.authorization import AuthorizationContext

HD = json.loads((Path(__file__).parent / "fixtures/vault_signing/hd-seed-wallet.json").read_text())
RP = "sandbox.avibe.bot"
ORIGIN = "https://sandbox.avibe.bot"
SANDBOX_PUBKEY = "2J47rXlDfb7Z+ENBgwT0YP8Fx/6B/kqVd6gEy5Nn/2Y="
SANDBOX_PUBKEY_SHA256 = hashlib.sha256(base64.b64decode(SANDBOX_PUBKEY)).hexdigest()
OTHER_PUBKEY = base64.b64encode(bytes([9]) + bytes(31)).decode("ascii")
OTHER_PUBKEY_SHA256 = hashlib.sha256(base64.b64decode(OTHER_PUBKEY)).hexdigest()


def _std_sealed(label: str) -> Sealed:
    raw_ct = f"STD-CIPHERTEXT-MARKER-{label}-0123456789ABCDEF".encode("utf-8")
    raw_nonce = hashlib.sha256(f"std-nonce-{label}".encode("utf-8")).digest()[:12]
    return Sealed(
        ciphertext=base64.b64encode(raw_ct).decode("ascii"),
        nonce=base64.b64encode(raw_nonce).decode("ascii"),
        wrap_meta=json.dumps({"v": 1, "scheme": "machine-aesgcm-v1", "wrapped_dek": "AA==", "dek_nonce": "AA=="}),
    )


def _protected_envelope_dict(cred: WebAuthnTestCredential, record_name: str, label: str) -> dict[str, str]:
    _ = record_name
    raw_meta = cred.wrap_meta()
    base = dict(raw_meta) if isinstance(raw_meta, dict) else json.loads(raw_meta)
    base["scheme"] = "machine-aesgcm-v1"
    base["wrapped_dek"] = base64.b64encode(bytes([7]) * 48).decode("ascii")
    base["dek_nonce"] = base64.b64encode(bytes([8]) * 12).decode("ascii")
    base["record_meta"] = {"kind": "static"}
    raw_ct = f"PROT-CIPHERTEXT-{label}-9876543210".encode("utf-8")
    raw_nonce = hashlib.sha256(f"prot-nonce-{label}".encode("utf-8")).digest()[:12]
    return {
        "ciphertext": base64.b64encode(raw_ct).decode("ascii"),
        "nonce": base64.b64encode(raw_nonce).decode("ascii"),
        "wrap_meta": json.dumps(base),
    }


def _protected_sealed(cred: WebAuthnTestCredential, record_name: str, label: str) -> Sealed:
    env = _protected_envelope_dict(cred, record_name, label)
    return Sealed(ciphertext=env["ciphertext"], nonce=env["nonce"], wrap_meta=env["wrap_meta"])


def _setup_durable_passkey(cred: WebAuthnTestCredential | None = None) -> tuple[WebAuthnTestCredential, str]:
    c = cred or WebAuthnTestCredential(rp_id=RP, origin=ORIGIN)
    with api._vault_engine().begin() as conn:
        options = vault_service.create_webauthn_registration_options(conn, rp_id=RP, origin=ORIGIN)
        reg_payload = c.registration_payload(
            challenge_id=options["challenge_id"],
            challenge_b64=options["webauthn"]["challenge"],
        )
        vault_service.complete_vault_setup(
            conn,
            {"wrap_meta": json.dumps(c.wrap_meta()), "authz_factor_registration": reg_payload},
            rp_id=RP,
            origin=ORIGIN,
        )
        factors = vault_service.list_webauthn_auth_factors(conn, rp_id=RP)
    assert len(factors) == 1
    return c, str(factors[0]["id"])


def _upgrade_assertion_payload(
    context: dict,
    cred: WebAuthnTestCredential,
    factor_id: str,
    pubkey: str = SANDBOX_PUBKEY,
) -> dict:
    return {
        "context": context,
        "recipient_public_key": pubkey,
        "authorization": cred.assertion_authz(
            challenge_id=context["challengeId"],
            factor_id=factor_id,
            challenge_b64=base64.b64encode(vault_standard_upgrade.challenge_bytes(context)).decode("ascii"),
        ),
    }


def _fake_rebox(*, request_id: str, recipient_public_key: str, items: list[dict]) -> list[dict]:
    return [
        {
            "name": item["name"],
            "blind_box": {
                "scheme": "hpke-x25519-hkdfsha256-aes256gcm-v1",
                "enc": base64.b64encode(bytes([3]) * 32).decode("ascii"),
                "ct": base64.b64encode(f"reboxed:{item['name']}".encode("utf-8")).decode("ascii"),
            },
        }
        for item in items
    ]


def _member_context(subject: str = "member-1") -> AuthorizationContext:
    return AuthorizationContext(
        instance_role="member",
        subject=subject,
        email="member@example.com",
        instance_access_source="email",
        is_remote=True,
    )


def _owner_context(subject: str = "owner-1", claims_issued_at: int = 1700000000) -> AuthorizationContext:
    return AuthorizationContext(
        instance_role="owner",
        subject=subject,
        email="owner@example.com",
        instance_access_source="owner",
        claims_issued_at=claims_issued_at,
        is_remote=True,
    )


def test_standard_upgrade_end_to_end_static_and_totp_preserves_metadata_policy_and_erases_standard_bytes(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(api, "avault_rebox", _fake_rebox)
    released_scopes: list[tuple[list[dict], str]] = []
    monkeypatch.setattr(api, "release_vault_agent_scopes", lambda scopes, *, reason: released_scopes.append((scopes, reason)))
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda **kwargs: None)

    cred, factor_id = _setup_durable_passkey()

    # Create a multi-field Standard secret with TOTP, tags, skill tag, description, and policy.always_ask=True.
    std_pw = _std_sealed("ACME_PW_UNIQUE_BYTE_PATTERN")
    std_user = _std_sealed("ACME_USER_UNIQUE_BYTE_PATTERN")
    std_totp = _std_sealed("ACME_TOTP_UNIQUE_BYTE_PATTERN")
    with api._vault_engine().begin() as conn:
        created = vault_service.create_secret(
            conn,
            name="ACME_PROD",
            kind="static",
            protection="standard",
            sealed=std_pw,
            default_field="password",
            fields=[
                {"name": "username", "sealed": std_user},
                {"name": "totp", "sealed": std_totp},
            ],
            field_types={"totp": "totp"},
            tags=["prod", "skill:deploy-aws"],
            description="Production deploy credentials",
            policy={"always_ask": True, "allowed_hosts": ["api.acme.example"]},
        )
        original_id = conn.execute(
            select(vault_secrets.c.id).where(vault_secrets.c.name == "ACME_PROD")
        ).scalar_one()

        # Attach an active grant and a pending access request for this secret.
        req = vault_service.create_access_request(
            conn,
            "ACME_PROD",
            purpose="run",
            requester={"session_id": "ses_agent_1"},
            delivery={"session_id": "ses_agent_1"},
        )
        pending_req = vault_service.create_access_request(
            conn,
            "ACME_PROD",
            purpose="fetch",
            requester={"session_id": "ses_agent_2"},
            delivery={"session_id": "ses_agent_2"},
        )
        approved = vault_service.create_grant(
            conn,
            member_names=["ACME_PROD"],
            source_selector={"env": ["ACME_PROD"]},
            request_id=req["id"],
            session_id="ses_agent_1",
            purpose="run",
            grant_duration="once",
        )
        grant_id = approved["id"]
        conn.execute(
            vault_grants.update()
            .where(vault_grants.c.id == grant_id)
            .values(agent_ready=1, agent_ready_at="2026-12-14T12:00:00Z")
        )

    owner_ctx = _owner_context()
    # 1. Challenge
    ch = api.create_vault_standard_upgrade_challenge(
        "ACME_PROD",
        {"recipient_public_key": SANDBOX_PUBKEY},
        origin=ORIGIN,
        user_context=owner_ctx,
    )
    assert ch["ok"] is True
    assert ch["context"]["purpose"] == "vault-standard-upgrade"
    assert ch["context"]["target"]["fields"] == ["password", "totp", "username"]
    assert ch["context"]["recipientPublicKeySha256"] == SANDBOX_PUBKEY_SHA256

    # 2. Rebox (verifies WebAuthn assertion and issues single-use commit_token; secret is still Standard!)
    reboxed = api.rebox_vault_standard_upgrade(
        "ACME_PROD",
        _upgrade_assertion_payload(ch["context"], cred, factor_id),
        origin=ORIGIN,
        user_context=owner_ctx,
        owner_session_binding="sess-owner-A",
    )
    assert reboxed["ok"] is True
    assert {item["field"] for item in reboxed["items"]} == {"password", "username", "totp"}
    assert reboxed["commit_token"].startswith("vuc_")

    # Before commit, secret is STILL Standard.
    with api._vault_engine().begin() as conn:
        row_before = conn.execute(select(vault_secrets).where(vault_secrets.c.name == "ACME_PROD")).mappings().one()
        assert row_before["protection"] == "standard"

    # A successful commit must also settle older debt covered by the same WAL.
    with api._vault_engine().begin() as conn:
        vault_service.mark_wal_cleanup_owed(conn, "PREVIOUSLY_DELETED")
    # 3. Commit with Protected envelopes
    envelopes = [
        {"field": "password", "name": "ACME_PROD", "envelope": _protected_envelope_dict(cred, "ACME_PROD", "pw")},
        {"field": "username", "name": "ACME_PROD.username", "envelope": _protected_envelope_dict(cred, "ACME_PROD.username", "user")},
        {"field": "totp", "name": "ACME_PROD.totp", "envelope": _protected_envelope_dict(cred, "ACME_PROD.totp", "totp")},
    ]
    committed = api.commit_vault_standard_upgrade(
        "ACME_PROD",
        {
            "commit_token": reboxed["commit_token"],
            "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA256,
            "envelopes": envelopes,
        },
        origin=ORIGIN,
        user_context=owner_ctx,
        owner_session_binding="sess-owner-A",
    )
    assert committed["ok"] is True
    assert committed["verified_standard_removed"] is True
    assert committed["grants_expired"] == 1
    assert committed["requests_expired"] == 1
    assert released_scopes == [([{"grant_id": grant_id}], "protection-upgraded")]

    secret = committed["secret"]
    with api._vault_engine().begin() as conn:
        assert vault_service.read_wal_cleanup_owed(conn) is None
        after_id = conn.execute(select(vault_secrets.c.id).where(vault_secrets.c.name == "ACME_PROD")).scalar_one()
    assert after_id == original_id
    assert secret["name"] == "ACME_PROD"
    assert secret["protection"] == "protected"
    assert sorted(secret["tags"]) == ["prod", "skill:deploy-aws"]
    assert secret["description"] == "Production deploy credentials"
    assert secret["field_types"] == {"totp": "totp"}
    # Requirement #3: policy.always_ask and allowed_hosts preserved verbatim!
    assert secret["policy"]["always_ask"] is True
    assert secret["policy"]["allowed_hosts"] == ["api.acme.example"]

    # Replay of the same commit_token fails closed.
    with pytest.raises(api.VaultApiError) as replay_err:
        api.commit_vault_standard_upgrade(
            "ACME_PROD",
            {
                "commit_token": reboxed["commit_token"],
                "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA256,
                "envelopes": envelopes,
            },
            origin=ORIGIN,
            user_context=owner_ctx,
            owner_session_binding="sess-owner-A",
        )
    assert replay_err.value.code == "vault_standard_upgrade_already_protected"

    with api._vault_engine().begin() as conn:
        # Pending request and active grant expired in the same transaction.
        grant_row = conn.execute(select(vault_grants).where(vault_grants.c.id == grant_id)).mappings().one()
        assert grant_row["status"] == "expired"
        req_row = conn.execute(select(vault_requests).where(vault_requests.c.id == pending_req["id"])).mappings().one()
        assert req_row["status"] == "expired"

        # Audit row recorded verified_standard_row_removed=True and zero secret values.
        audit_row = conn.execute(
            select(vault_audit).where(vault_audit.c.event == "protection-upgraded", vault_audit.c.secret_name == "ACME_PROD")
        ).mappings().one()
        delivery = json.loads(audit_row["delivery"])
        assert delivery["verified_standard_row_removed"] is True
        assert delivery["from"] == "standard"
        assert delivery["to"] == "protected"
        assert delivery["field_count"] == 3

        # Agent with old --grant-id gets grant_unavailable + protection_upgraded reason and ZERO new cards.
        before_req_count = len(conn.execute(select(vault_requests)).all())
        res_bound = vault_service.resolve_secret_access(
            conn,
            "ACME_PROD",
            session_id="ses_agent_1",
            purpose="run",
            grant_id=grant_id,
            create_request=False,
        )
        assert res_bound["status"] == "grant_unavailable"
        assert res_bound["reason"] == "protection_upgraded"
        assert len(conn.execute(select(vault_requests)).all()) == before_req_count

        # Sessionless caller and mismatched-scope caller MUST NOT receive protection_upgraded oracle!
        assert (
            vault_service.grant_unavailable_reason(
                conn, grant_id, secret_names={"ACME_PROD"}, session_id=None, purpose="run"
            )
            is None
        )
        assert (
            vault_service.grant_unavailable_reason(
                conn, grant_id, secret_names={"ACME_PROD", "OTHER_SECRET"}, session_id="ses_agent_1", purpose="run"
            )
            is None
        )
        cli_err = cli._grant_unavailable_error(
            grant_id, purpose="run", help_command="vibe vault run --help", reason=res_bound["reason"]
        )
        assert "moved to Protected" in str(cli_err)
        assert "without --grant-id" in str(cli_err)

        # Agent WITHOUT --grant-id raises an ordinary approval_required card.
        res_unbound = vault_service.resolve_secret_access(
            conn,
            "ACME_PROD",
            session_id="ses_agent_1",
            purpose="run",
            create_request=True,
        )
        assert res_unbound["status"] == "approval_required"
        assert res_unbound["request"] is not None

        # Requirement #3: a new Protected grant on an always_ask secret stays strictly one-shot!
        new_grant = vault_service.create_grant(
            conn,
            member_names=["ACME_PROD"],
            source_selector={"env": ["ACME_PROD"]},
            request_id=res_unbound["request"]["id"],
            session_id="ses_agent_1",
            purpose="run",
            grant_duration="15m",
        )
        assert new_grant["one_shot"] is True

    # Requirement #5: active SQLite .db and .db-wal files contain ZERO old Standard ciphertext bytes
    # verified BEFORE disposing the engine (proving checkpoint ran live, not masked by last-close cleanup)!
    assert committed["verified_standard_row_removed"] is True
    assert committed["wal_checkpoint_completed"] is True
    assert committed["wal_cleanup_pending"] is False
    assert "wal_cleanup_pending" not in secret
    db_path = Path(str(api._vault_engine().url.database))
    db_files = [p for p in (db_path, Path(f"{db_path}-wal")) if p.exists()]
    assert db_files
    for db_file in db_files:
        raw = db_file.read_bytes()
        for old_sealed in (std_pw, std_user, std_totp):
            assert old_sealed.ciphertext.encode("ascii") not in raw, f"found old ciphertext in {db_file.name}"
            assert old_sealed.nonce.encode("ascii") not in raw, f"found old nonce in {db_file.name}"


def test_owner_only_enforcement_blocks_member_and_viewer_on_upgrade_and_setup(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(api, "avault_rebox", _fake_rebox)

    member_ctx = _member_context()
    viewer_ctx = AuthorizationContext(instance_role="viewer", subject="viewer-1", is_remote=True)
    cred = WebAuthnTestCredential(rp_id=RP, origin=ORIGIN)

    # Member cannot even call registration options or complete_vault_setup before Passkey is established!
    for ctx in (member_ctx, viewer_ctx):
        with pytest.raises(api.VaultApiError) as opt_err:
            api.create_vault_authz_webauthn_options(origin=ORIGIN, user_context=ctx)
        assert opt_err.value.status == 403

        with pytest.raises(api.VaultApiError) as setup_err:
            api.complete_vault_setup(
                {"wrap_meta": json.dumps(cred.wrap_meta()), "authz_factor_registration": {"challenge_id": "x"}},
                origin=ORIGIN,
                user_context=ctx,
            )
        assert setup_err.value.status == 403

    # Owner establishes Passkey and creates a Standard secret (even granting Member ACL management on it).
    cred, factor_id = _setup_durable_passkey(cred)
    with api._vault_engine().begin() as conn:
        created = vault_service.create_secret(
            conn, name="SHARED_STD", kind="static", protection="standard", sealed=_std_sealed("SHARED_STD")
        )
        # Member cannot establish VMK via create_secret(establishing_vmk=True) either.
        with pytest.raises(vault_service.VaultSecretAccessError):
            vault_service.create_secret(
                conn,
                name="MEMBER_ESTABLISH",
                kind="static",
                protection="protected",
                sealed=_protected_sealed(cred, "MEMBER_ESTABLISH", "m"),
                establishing_vmk=True,
                authz_factor_origin=ORIGIN,
                user_context=member_ctx,
            )

    # Member is rejected 403 on challenge, rebox, AND commit even for a secret they can access.
    for ctx in (member_ctx, viewer_ctx):
        with pytest.raises(api.VaultApiError) as ch_err:
            api.create_vault_standard_upgrade_challenge(
                "SHARED_STD", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN, user_context=ctx
            )
        assert ch_err.value.status == 403

        with pytest.raises(api.VaultApiError) as rb_err:
            api.rebox_vault_standard_upgrade(
                "SHARED_STD", {}, origin=ORIGIN, user_context=ctx
            )
        assert rb_err.value.status == 403

        with pytest.raises(api.VaultApiError) as cm_err:
            api.commit_vault_standard_upgrade(
                "SHARED_STD", {}, origin=ORIGIN, user_context=ctx
            )
        assert cm_err.value.status == 403

    assert created["protection"] == "standard"


def test_commit_token_binding_rejects_different_session_key_hash_or_concurrent_edit(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(api, "avault_rebox", _fake_rebox)
    cred, factor_id = _setup_durable_passkey()

    with api._vault_engine().begin() as conn:
        vault_service.create_secret(conn, name="BOUND_SECRET", kind="static", protection="standard", sealed=_std_sealed("BOUND"))

    owner_ctx = _owner_context()
    ch = api.create_vault_standard_upgrade_challenge(
        "BOUND_SECRET", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN, user_context=owner_ctx
    )
    reboxed = api.rebox_vault_standard_upgrade(
        "BOUND_SECRET",
        _upgrade_assertion_payload(ch["context"], cred, factor_id),
        origin=ORIGIN,
        user_context=owner_ctx,
        owner_session_binding="sess-owner-1",
    )
    envelopes = [
        {"field": "value", "name": "BOUND_SECRET", "envelope": _protected_envelope_dict(cred, "BOUND_SECRET", "v")}
    ]

    # Wrong Owner session binding -> 403 commit_invalid; secret stays Standard.
    with pytest.raises(api.VaultApiError) as bad_sess:
        api.commit_vault_standard_upgrade(
            "BOUND_SECRET",
            {
                "commit_token": reboxed["commit_token"],
                "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA256,
                "envelopes": envelopes,
            },
            origin=ORIGIN,
            user_context=owner_ctx,
            owner_session_binding="sess-owner-DIFFERENT",
        )
    assert bad_sess.value.status == 403
    assert bad_sess.value.code == "vault_standard_upgrade_commit_invalid"

    # Wrong recipient key hash -> 403 commit_invalid; secret stays Standard.
    with pytest.raises(api.VaultApiError) as bad_key:
        api.commit_vault_standard_upgrade(
            "BOUND_SECRET",
            {
                "commit_token": reboxed["commit_token"],
                "recipient_public_key_sha256": OTHER_PUBKEY_SHA256,
                "envelopes": envelopes,
            },
            origin=ORIGIN,
            user_context=owner_ctx,
            owner_session_binding="sess-owner-1",
        )
    assert bad_key.value.status == 403
    assert bad_key.value.code == "vault_standard_upgrade_commit_invalid"

    # Wrong VMK root -> 409 root_mismatch; secret stays Standard.
    other_cred = WebAuthnTestCredential(rp_id=RP, origin=ORIGIN, credential_id=b"other-vault-root-cred")
    with pytest.raises(api.VaultApiError) as bad_root:
        api.commit_vault_standard_upgrade(
            "BOUND_SECRET",
            {
                "commit_token": reboxed["commit_token"],
                "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA256,
                "envelopes": [
                    {"field": "value", "name": "BOUND_SECRET", "envelope": _protected_envelope_dict(other_cred, "BOUND_SECRET", "wrong")}
                ],
            },
            origin=ORIGIN,
            user_context=owner_ctx,
            owner_session_binding="sess-owner-1",
        )
    assert bad_root.value.code == "vault_standard_upgrade_root_mismatch"

    # Concurrent value rotation before commit -> 409 state_changed; secret stays Standard with rotated value.
    with api._vault_engine().begin() as conn:
        vault_service.rotate_secret(conn, "BOUND_SECRET", _std_sealed("ROTATED_MID_FLIGHT"))
    with pytest.raises(api.VaultApiError) as stale:
        api.commit_vault_standard_upgrade(
            "BOUND_SECRET",
            {
                "commit_token": reboxed["commit_token"],
                "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA256,
                "envelopes": envelopes,
            },
            origin=ORIGIN,
            user_context=owner_ctx,
            owner_session_binding="sess-owner-1",
        )
    assert stale.value.code == "vault_standard_upgrade_state_changed"

    with api._vault_engine().begin() as conn:
        row = conn.execute(select(vault_secrets).where(vault_secrets.c.name == "BOUND_SECRET")).mappings().one()
        assert row["protection"] == "standard"


def test_crash_during_commit_rolls_back_atomically_leaving_standard_and_grants_intact(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(api, "avault_rebox", _fake_rebox)
    cred, factor_id = _setup_durable_passkey()

    with api._vault_engine().begin() as conn:
        vault_service.create_secret(
            conn,
            name="CRASH_TEST",
            kind="static",
            protection="standard",
            sealed=_std_sealed("CRASH"),
            policy={"always_ask": True},
        )
        grant_req = vault_service.create_access_request(
            conn, "CRASH_TEST", purpose="run", requester={"session_id": "ses_crash"}, delivery={"session_id": "ses_crash"}
        )
        grant = vault_service.create_grant(
            conn,
            member_names=["CRASH_TEST"],
            source_selector={"env": ["CRASH_TEST"]},
            request_id=grant_req["id"],
            session_id="ses_crash",
            purpose="run",
            grant_duration=300,
        )
        req = vault_service.create_access_request(conn, "CRASH_TEST", purpose="fetch")

    ch = api.create_vault_standard_upgrade_challenge("CRASH_TEST", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN)
    reboxed = api.rebox_vault_standard_upgrade(
        "CRASH_TEST",
        _upgrade_assertion_payload(ch["context"], cred, factor_id),
        origin=ORIGIN,
        owner_session_binding="local:owner",
    )

    # Inject crash via SQLite trigger on vault_audit insert (no production test hook!).
    from sqlalchemy import text

    with api._vault_engine().begin() as conn:
        conn.execute(
            text(
                "CREATE TRIGGER trg_test_abort_upgrade BEFORE INSERT ON vault_audit "
                "WHEN NEW.event = 'protection-upgraded' "
                "BEGIN SELECT RAISE(ABORT, 'simulated crash right before commit'); END;"
            )
        )
    try:
        with pytest.raises(Exception, match="simulated crash"):
            with api._vault_engine().begin() as conn:
                vault_service.commit_standard_upgrade(
                    conn,
                    "CRASH_TEST",
                    {
                        "commit_token": reboxed["commit_token"],
                        "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA256,
                        "envelopes": [
                            {"field": "value", "name": "CRASH_TEST", "envelope": _protected_envelope_dict(cred, "CRASH_TEST", "c")}
                        ],
                    },
                    rp_id=RP,
                    origin=ORIGIN,
                    owner_session_binding="local:owner",
                )
    finally:
        with api._vault_engine().begin() as conn:
            conn.execute(text("DROP TRIGGER IF EXISTS trg_test_abort_upgrade"))

    # Everything rolled back: secret is STILL Standard, grant STILL active, pending request STILL pending!
    with api._vault_engine().begin() as conn:
        row = conn.execute(select(vault_secrets).where(vault_secrets.c.name == "CRASH_TEST")).mappings().one()
        assert row["protection"] == "standard"
        g_row = conn.execute(select(vault_grants).where(vault_grants.c.id == grant["id"])).mappings().one()
        assert g_row["status"] == "active"
        r_row = conn.execute(select(vault_requests).where(vault_requests.c.id == req["id"])).mappings().one()
        assert r_row["status"] == "pending"


def test_refuses_signing_keys_temporary_secrets_protected_and_uninitialized_vault(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(api, "avault_status", lambda: {"installed": True, "version": "0.1.19", "path": "/fake/avault"})

    # Uninitialized vault -> setup_required
    with api._vault_engine().begin() as conn:
        vault_service.create_secret(conn, name="PLAIN_FIRST", kind="static", protection="standard", sealed=_std_sealed("PLAIN"))
    with pytest.raises(api.VaultApiError) as no_setup:
        api.create_vault_standard_upgrade_challenge("PLAIN_FIRST", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN)
    assert no_setup.value.code == "vault_standard_upgrade_setup_required"

    cred, _ = _setup_durable_passkey()

    with api._vault_engine().begin() as conn:
        # Local keypair
        vault_service.create_secret(
            conn,
            name="SIGN_LOCAL",
            kind="keypair",
            signer_kind="local",
            protection="standard",
            sealed=_std_sealed("SIGN_LOCAL"),
            public_meta={
                "signing_public_key": {
                    "curve": "secp256k1",
                    "public_key": "0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798",
                }
            },
        )
        # HD seed wallet
        vault_service.create_secret(
            conn,
            name="SIGN_HD",
            kind="keypair",
            signer_kind="hd-seed",
            protection="standard",
            sealed=Sealed(**HD["import_response"]["envelope"]),
            public_meta={"hd_accounts": vault_hd.import_accounts(HD["import_response"]["accounts"])},
        )
        # External / MPC signing key (not locally held -> refused)
        vault_service.create_secret(
            conn,
            name="SIGN_EXTERNAL",
            kind="keypair",
            signer_kind="external",
            protection="standard",
            sealed=_std_sealed("SIGN_EXTERNAL"),
            public_meta={
                "signing_public_key": {
                    "curve": "secp256k1",
                    "public_key": "0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798",
                }
            },
        )
        # Already Protected
        vault_service.create_secret(
            conn,
            name="ALREADY_PROT",
            kind="static",
            protection="protected",
            sealed=_protected_sealed(cred, "ALREADY_PROT", "ap"),
        )
        # Temporary secret
        temp_req = vault_service.create_provision_request(
            conn,
            "TEMP_ONE",
            requester={"session_id": "ses_temp"},
            temporary_minutes=15,
        )
        vault_service.create_secret(
            conn,
            name="TEMP_ONE",
            kind="static",
            protection="standard",
            sealed=_std_sealed("TEMP_ONE"),
            provision_request_id=temp_req["id"],
        )

    # Convertible local keypair & HD seed now issue key-upgrade challenges
    local_ch = api.create_vault_standard_upgrade_challenge("SIGN_LOCAL", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN)
    assert local_ch["upgrade_kind"] == "keypair" and local_ch["mode"] == "keypair-secp256k1"
    hd_ch = api.create_vault_standard_upgrade_challenge("SIGN_HD", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN)
    assert hd_ch["upgrade_kind"] == "keypair" and hd_ch["mode"] == "hd-seed"

    for name, expected_code in (
        ("SIGN_EXTERNAL", "vault_standard_upgrade_signer_unsupported"),
        ("TEMP_ONE", "vault_standard_upgrade_temporary_unsupported"),
        ("ALREADY_PROT", "vault_standard_upgrade_already_protected"),
    ):
        with pytest.raises(api.VaultApiError) as err:
            api.create_vault_standard_upgrade_challenge(name, {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN)
        assert err.value.code == expected_code


def test_protected_33_to_128_fields_across_create_update_reveal_delivery_and_upgrade(tmp_path, monkeypatch):
    """Requirement (b): verify 33 to 128 fields on every Protected path (create, update, reveal, run/inject/totp, upgrade)."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(api, "avault_rebox", _fake_rebox)
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda **kwargs: None)

    cred, factor_id = _setup_durable_passkey()

    # 1. Protected create at 128 fields (including a totp field) succeeds; 129 fails.
    extra_127 = [
        {"name": f"f_{i:03d}", "sealed": _protected_sealed(cred, f"PROT_128.f_{i:03d}", f"p128-{i}")}
        for i in range(126)
    ] + [{"name": "totp", "sealed": _protected_sealed(cred, "PROT_128.totp", "p128-totp")}]
    with api._vault_engine().begin() as conn:
        created_128 = vault_service.create_secret(
            conn,
            name="PROT_128",
            kind="static",
            protection="protected",
            sealed=_protected_sealed(cred, "PROT_128", "p128-default"),
            default_field="value",
            fields=extra_127,
            field_types={"totp": "totp"},
        )
        assert len(created_128["fields"]) == 128

        # 129 fields rejected on Protected create.
        with pytest.raises(vault_service.TooManyFieldsError):
            vault_service.create_secret(
                conn,
                name="PROT_129",
                kind="static",
                protection="protected",
                sealed=_protected_sealed(cred, "PROT_129", "p129-default"),
                fields=[
                    {"name": f"f_{i:03d}", "sealed": _protected_sealed(cred, f"PROT_129.f_{i:03d}", f"p129-{i}")}
                    for i in range(128)
                ],
            )

        # 2. Protected update_secret_fields from 33 -> 40 fields succeeds.
        grow_created = vault_service.create_secret(
            conn,
            name="PROT_GROW",
            kind="static",
            protection="protected",
            sealed=_protected_sealed(cred, "PROT_GROW", "pg-0"),
            fields=[
                {"name": f"k_{i:03d}", "sealed": _protected_sealed(cred, f"PROT_GROW.k_{i:03d}", f"pg-{i}")}
                for i in range(32)
            ],
        )
        grown = vault_service.update_secret_fields(
            conn,
            "PROT_GROW",
            expected_updated_at=grow_created["updated_at"],
            values=[
                {
                    "field": f"k_{i:03d}",
                    "record": f"PROT_GROW.k_{i:03d}",
                    "sealed": _protected_sealed(cred, f"PROT_GROW.k_{i:03d}", f"pg-{i}"),
                }
                for i in range(32, 39)
            ],
        )
        assert len(grown["fields"]) == 40

        # 3. Protected reveal-context works at field #127 (index 127) and totp field on PROT_128.
        # (Tested via api.create_vault_reveal_context below after transaction commits.)

        # 4. Protected delivery resolution (run, inject, totp) works on 128-field Protected secret.
        for purpose, ref in (("run", "PROT_128.f_125"), ("inject", "PROT_128.f_125"), ("totp", "PROT_128.totp")):
            p_req = vault_service.create_access_request(
                conn,
                "PROT_128",
                source_selector={"env": [ref]},
                purpose=purpose,
                requester={"session_id": "ses_128"},
                delivery={"session_id": "ses_128"},
            )
            grant = vault_service.create_grant(
                conn,
                member_names=["PROT_128"],
                source_selector={"env": [ref]},
                request_id=p_req["id"],
                session_id="ses_128",
                purpose=purpose,
                grant_duration=300,
            )
            conn.execute(
                vault_grants.update()
                .where(vault_grants.c.id == grant["id"])
                .values(agent_ready=1, agent_ready_at="2026-12-14T12:00:00Z")
            )
            resolved = vault_service.resolve_secret_access(
                conn,
                ref,
                session_id="ses_128",
                purpose=purpose,
                grant_id=grant["id"],
                create_request=False,
            )
            assert resolved["status"] == "agent_delivery_ready"

        # 5. Standard -> Protected upgrade of a 128-field Standard secret (incl. TOTP) succeeds end-to-end!
        std_extra_127 = [
            {"name": f"f_{i:03d}", "sealed": _std_sealed(f"s128-{i}")} for i in range(126)
        ] + [{"name": "totp", "sealed": _std_sealed("s128-totp")}]
        vault_service.create_secret(
            conn,
            name="STD_TO_PROT_128",
            kind="static",
            protection="standard",
            sealed=_std_sealed("s128-default"),
            default_field="value",
            fields=std_extra_127,
            field_types={"totp": "totp"},
        )

    reveal_ctx = api.create_vault_reveal_context("PROT_128", {"field": "f_125"})
    assert reveal_ctx["ok"] is True
    assert reveal_ctx["envelope"] is not None
    reveal_totp = api.create_vault_reveal_context("PROT_128", {"field": "totp"})
    assert reveal_totp["ok"] is True
    assert reveal_totp["field_type"] == "totp"

    ch = api.create_vault_standard_upgrade_challenge(
        "STD_TO_PROT_128", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN
    )
    assert len(ch["context"]["target"]["fields"]) == 128
    reboxed = api.rebox_vault_standard_upgrade(
        "STD_TO_PROT_128",
        _upgrade_assertion_payload(ch["context"], cred, factor_id),
        origin=ORIGIN,
        owner_session_binding="local:owner",
    )
    assert len(reboxed["items"]) == 128
    committed = api.commit_vault_standard_upgrade(
        "STD_TO_PROT_128",
        {
            "commit_token": reboxed["commit_token"],
            "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA256,
            "envelopes": [
                {
                    "field": item["field"],
                    "name": item["name"],
                    "envelope": _protected_envelope_dict(cred, item["name"], f"up128-{item['field']}"),
                }
                for item in reboxed["items"]
            ],
        },
        origin=ORIGIN,
        owner_session_binding="local:owner",
    )
    assert committed["ok"] is True
    assert committed["secret"]["protection"] == "protected"
    assert len(committed["secret"]["fields"]) == 128
    assert committed["secret"]["field_types"] == {"totp": "totp"}


def test_http_routes_enforce_no_store_owner_only_and_reject_unsigned_remote_owner(tmp_path, monkeypatch):
    from vibe import ui_server

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(api, "avault_rebox", _fake_rebox)
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda **kwargs: None)
    monkeypatch.setattr(ui_server, "_vault_sandbox_webauthn_origin", lambda: ORIGIN)

    cred, factor_id = _setup_durable_passkey()
    with api._vault_engine().begin() as conn:
        vault_service.create_secret(
            conn, name="HTTP_UPGRADE", kind="static", protection="standard", sealed=_std_sealed("HTTP_UPGRADE")
        )

    client = ui_server.app.test_client()
    base_url = "http://127.0.0.1:5123"
    csrf = "test-csrf-token"
    headers = {
        "Origin": base_url,
        ui_server.CSRF_HEADER_NAME: csrf,
        "Cookie": f"{ui_server.CSRF_COOKIE_NAME}={csrf}",
    }

    # Unsigned forwarded request fails closed at remote-access middleware (>= 400, never 200).
    forwarded_res = client.post(
        "/api/vault/secrets/HTTP_UPGRADE/upgrade-protection/challenge",
        base_url=base_url,
        json={"recipient_public_key": SANDBOX_PUBKEY},
        headers={**headers, "X-Forwarded-For": "203.0.113.5"},
    )
    assert forwarded_res.status_code in (401, 403, 503)

    # Synthetic Owner (non-loopback, no remote_session_identity, no declared proxy) is rejected 403 on ALL root writes!
    monkeypatch.setattr(ui_server, "_is_direct_loopback_connection", lambda: False)
    monkeypatch.setattr(ui_server, "_is_trusted_docker_loopback_request", lambda: False)
    monkeypatch.setattr(ui_server, "_trusted_public_origin_local_request", lambda _cfg: False)
    for path, body in (
        ("/api/vault/secrets/HTTP_UPGRADE/upgrade-protection/challenge", {"recipient_public_key": SANDBOX_PUBKEY}),
        ("/api/vault/secrets/HTTP_UPGRADE/upgrade-protection/rebox", {}),
        ("/api/vault/secrets/HTTP_UPGRADE/upgrade-protection/commit", {}),
        ("/api/vault/secrets/HTTP_UPGRADE/upgrade-protection/cleanup", {}),
        ("/api/vault/setup", {"wrap_meta": json.dumps(cred.wrap_meta()), "authz_factor_registration": {}}),
        ("/api/vault/authz/factors/webauthn/options", {}),
        ("/api/vault/authz/factors/webauthn", {}),
        ("/api/vault/secrets", {"name": "SYNTH_EST", "protection": "protected", "establishing_vmk": True}),
    ):
        synthetic_res = client.post(path, base_url=base_url, json=body, headers=headers)
        assert synthetic_res.status_code == 403, f"expected 403 for synthetic Owner on {path}, got {synthetic_res.status_code}"
        assert synthetic_res.headers.get("cache-control") == "no-store"

    # Localized Chinese owner-only denial message when configured UI language is zh.
    from core.services import settings as settings_service

    monkeypatch.setattr(settings_service, "load_config_or_default", lambda: type("_Cfg", (), {"language": "zh"})())
    zh_res = client.post(
        "/api/vault/secrets/HTTP_UPGRADE/upgrade-protection/challenge",
        base_url=base_url,
        json={"recipient_public_key": SANDBOX_PUBKEY},
        headers=headers,
    )
    assert zh_res.status_code == 403
    assert "实例所有者" in zh_res.get_json()["message"]

    # Explicitly declared trusted proxy / public origin preserves Owner access.
    monkeypatch.setattr(ui_server, "_trusted_public_origin_local_request", lambda _cfg: True)
    proxy_res = client.post(
        "/api/vault/secrets/HTTP_UPGRADE/upgrade-protection/challenge",
        base_url=base_url,
        json={"recipient_public_key": SANDBOX_PUBKEY},
        headers=headers,
    )
    assert proxy_res.status_code == 200, proxy_res.get_json()
    assert proxy_res.headers.get("cache-control") == "no-store"

    monkeypatch.undo()
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(api, "avault_rebox", _fake_rebox)
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda **kwargs: None)
    monkeypatch.setattr(ui_server, "_vault_sandbox_webauthn_origin", lambda: ORIGIN)

    # Direct loopback Owner flow: challenge -> rebox -> commit -> cleanup, all returning Cache-Control: no-store.
    ch_res = client.post(
        "/api/vault/secrets/HTTP_UPGRADE/upgrade-protection/challenge",
        base_url=base_url,
        json={"recipient_public_key": SANDBOX_PUBKEY},
        headers=headers,
    )
    assert ch_res.status_code == 200, ch_res.get_json()
    assert ch_res.headers.get("cache-control") == "no-store"
    context = ch_res.get_json()["context"]

    rb_res = client.post(
        "/api/vault/secrets/HTTP_UPGRADE/upgrade-protection/rebox",
        base_url=base_url,
        json=_upgrade_assertion_payload(context, cred, factor_id),
        headers=headers,
    )
    assert rb_res.status_code == 200, rb_res.get_json()
    assert rb_res.headers.get("cache-control") == "no-store"
    rb_json = rb_res.get_json()

    cm_res = client.post(
        "/api/vault/secrets/HTTP_UPGRADE/upgrade-protection/commit",
        base_url=base_url,
        json={
            "commit_token": rb_json["commit_token"],
            "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA256,
            "envelopes": [
                {
                    "field": "value",
                    "name": "HTTP_UPGRADE",
                    "envelope": _protected_envelope_dict(cred, "HTTP_UPGRADE", "http-v"),
                }
            ],
        },
        headers=headers,
    )
    assert cm_res.status_code == 200, cm_res.get_json()
    assert cm_res.headers.get("cache-control") == "no-store"
    assert cm_res.get_json()["secret"]["protection"] == "protected"
    assert cm_res.get_json()["verified_standard_removed"] is True

    cleanup_res = client.post(
        "/api/vault/secrets/HTTP_UPGRADE/upgrade-protection/cleanup",
        base_url=base_url,
        json={},
        headers=headers,
    )
    assert cleanup_res.status_code == 200, cleanup_res.get_json()
    assert cleanup_res.headers.get("cache-control") == "no-store"
    assert cleanup_res.get_json()["wal_checkpoint_completed"] is True


def test_rejects_incomplete_protected_envelopes_retained_ciphertext_and_reports_pinned_wal(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(api, "avault_rebox", _fake_rebox)
    events, scheduled = [], []
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda **kwargs: events.append(kwargs))
    monkeypatch.setattr(api, "schedule_vault_wal_cleanup_retry", scheduled.append)

    cred, factor_id = _setup_durable_passkey()
    std_env = _std_sealed("RETAINED_CT_TEST")
    with api._vault_engine().begin() as conn:
        vault_service.create_secret(conn, name="STRICT_ENV", kind="static", protection="standard", sealed=std_env)

    ch = api.create_vault_standard_upgrade_challenge("STRICT_ENV", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN)
    reboxed = api.rebox_vault_standard_upgrade(
        "STRICT_ENV",
        _upgrade_assertion_payload(ch["context"], cred, factor_id),
        origin=ORIGIN,
        owner_session_binding="local:owner",
    )

    good = _protected_envelope_dict(cred, "STRICT_ENV", "good")
    # 1. Root-only wrap_meta missing scheme/wrapped_dek/dek_nonce/record_meta -> rejected 400.
    root_only = {**good, "wrap_meta": json.dumps(cred.wrap_meta())}
    # 2. Bad wrapped_dek length -> rejected 400.
    bad_dek_wrap = json.loads(good["wrap_meta"])
    bad_dek_wrap["wrapped_dek"] = base64.b64encode(b"short").decode("ascii")
    bad_dek = {**good, "wrap_meta": json.dumps(bad_dek_wrap)}
    # 3. Exact old Standard ciphertext with a brand-new nonce -> rejected 400.
    reused_ct = {**good, "ciphertext": std_env.ciphertext}
    # 4. Extra record_meta property smuggling the previous Standard envelope -> rejected 400.
    smuggled_meta_wrap = json.loads(good["wrap_meta"])
    smuggled_meta_wrap["record_meta"] = {"kind": "static", "leaked": std_env.ciphertext}
    smuggled_meta = {**good, "wrap_meta": json.dumps(smuggled_meta_wrap)}
    # 5. Duplicate JSON key in wrap_meta -> rejected 400.
    dup_key_wrap = good["wrap_meta"][:-1] + ',"record_meta":{"kind":"static"}}'
    dup_key_env = {**good, "wrap_meta": dup_key_wrap}

    for bad_env in (root_only, bad_dek, reused_ct, smuggled_meta, dup_key_env):
        with pytest.raises(api.VaultApiError) as err:
            api.commit_vault_standard_upgrade(
                "STRICT_ENV",
                {
                    "commit_token": reboxed["commit_token"],
                    "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA256,
                    "envelopes": [{"field": "value", "name": "STRICT_ENV", "envelope": bad_env}],
                },
                origin=ORIGIN,
                owner_session_binding="local:owner",
            )
        assert err.value.code == "vault_standard_upgrade_envelope_invalid"

    # 6. Commit while a second SQLite reader pins the WAL -> reports wal_checkpoint_completed=False
    #    and verified_standard_removed=False honestly (while verified_standard_row_removed=True),
    #    then retry cleanup succeeds once the reader closes.
    db_path = Path(str(api._vault_engine().url.database))
    pin_conn = sqlite3.connect(str(db_path))
    try:
        pin_conn.execute("BEGIN DEFERRED")
        pin_conn.execute("SELECT count(*) FROM vault_secrets").fetchone()
        committed = api.commit_vault_standard_upgrade(
            "STRICT_ENV",
            {
                "commit_token": reboxed["commit_token"],
                "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA256,
                "envelopes": [{"field": "value", "name": "STRICT_ENV", "envelope": good}],
            },
            origin=ORIGIN,
            owner_session_binding="local:owner",
        )
        assert committed["ok"] is True
        assert committed["verified_standard_row_removed"] is True
        assert committed["wal_checkpoint_completed"] is False
        assert committed["verified_standard_removed"] is False
        assert committed["wal_cleanup_pending"] is committed["secret"]["wal_cleanup_pending"] is True
        assert scheduled == [api._vault_engine()]
        with scheduled[0].connect() as conn:
            raw = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == "vault.wal_cleanup_owed.v1"))
            owed = json.loads(raw)
            assert owed == {
                "v": 1, "generation": 1, "secrets": ["STRICT_ENV"], "owed_since": owed["last_attempt_at"],
                "attempt_count": 0, "last_attempt_at": owed["last_attempt_at"], "last_busy": True,
                "warned_at_24h": False,
            }
            assert datetime.fromisoformat(owed["owed_since"]).utcoffset() == timedelta(0)
            assert vault_service.get_secret_meta(conn, "STRICT_ENV")["wal_cleanup_pending"] is True
            assert api.vault_public_capabilities(vault_service.list_secrets(conn)[0])["wal_cleanup_pending"] is True
    finally:
        pin_conn.rollback()
        pin_conn.close()
    events.clear()
    retried = api.cleanup_vault_standard_upgrade_wal("STRICT_ENV")
    assert retried["ok"] is True
    assert retried["wal_checkpoint_completed"] is True
    assert retried["verified_standard_removed"] is True
    assert retried["wal_cleanup_pending"] is False
    assert events == [{"scope": "secret", "secret_name": "STRICT_ENV"}]
    with scheduled[0].connect() as conn:
        assert vault_service.read_wal_cleanup_owed(conn) is None
        assert "wal_cleanup_pending" not in vault_service.get_secret_meta(conn, "STRICT_ENV")


def test_skipped_vault_checkpoint_does_not_clear_debt(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda **kwargs: None)
    engine = api._vault_engine()
    engine.dispose()
    with engine.begin() as conn:
        assert conn.exec_driver_sql("PRAGMA journal_mode=DELETE").scalar_one() == "delete"
        assert tuple(conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)").one()) == (0, -1, -1)
        vault_service.mark_wal_cleanup_owed(conn, "SKIPPED")
    assert not api._truncate_vault_wal(engine, attempts=1)
    assert api.run_pending_vault_wal_cleanup(engine)["pending"]
    with engine.connect() as conn:
        assert vault_service.read_wal_cleanup_owed(conn)["secrets"] == ["SKIPPED"]


def test_vault_checkpoint_invalidates_pool_connection_on_timeout_restore_failure(tmp_path, monkeypatch):
    from sqlalchemy import event

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    engine = api._vault_engine()
    with engine.connect() as conn:
        previous = conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one()
        original = conn.connection.driver_connection

    def fail_restore(conn, cursor, statement, *args):
        if statement == f"PRAGMA busy_timeout = {previous}":
            raise sqlite3.OperationalError("timeout restore failed")

    event.listen(engine, "before_cursor_execute", fail_restore)
    try:
        assert api._truncate_vault_wal(engine, attempts=1)
    finally:
        event.remove(engine, "before_cursor_execute", fail_restore)
    with engine.connect() as conn:
        assert conn.connection.driver_connection is not original
        assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == previous


def test_wal_backoff_deduplicates_and_publishes_after_reader_releases(tmp_path, monkeypatch):
    from storage.db import create_sqlite_engine

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    events = []
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda **kwargs: events.append(kwargs))
    engine = api._vault_engine()
    marker = _std_sealed("PINNED")
    with engine.begin() as conn:
        vault_service.create_secret(conn, name="PINNED", kind="static", protection="standard", sealed=marker)
    wal = Path(f"{engine.url.database}-wal")
    reader = sqlite3.connect(str(engine.url.database))
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM vault_secrets").fetchone()
        with engine.begin() as conn:
            vault_service.delete_secret(conn, "PINNED")
            vault_service.mark_wal_cleanup_owed(conn, "PINNED")
        assert marker.ciphertext.encode() in wal.read_bytes()
        assert api.run_pending_vault_wal_cleanup(engine)["pending"] is True
        with engine.connect() as conn:
            assert vault_service.read_wal_cleanup_owed(conn)["attempt_count"] == 1
        assert not events
    finally:
        reader.close()

    started, resume = threading.Event(), threading.Event()
    run = api.run_pending_vault_wal_cleanup
    calls = []

    def gated_run(engine):
        result = run(engine)
        calls.append((threading.current_thread(), engine))
        started.set()
        resume.wait(5)
        return result

    monkeypatch.setattr(api, "run_pending_vault_wal_cleanup", gated_run)
    monkeypatch.setattr(api, "_VAULT_WAL_RETRY_DELAYS", (0, 0))
    latest = create_sqlite_engine()
    try:
        api.schedule_vault_wal_cleanup_retry(engine)
        try:
            assert started.wait(5)
            worker = calls[0][0]
            assert worker.daemon
            # The in-flight pass has already observed no remaining debt. A new
            # conversion before thread exit must restart on the latest engine.
            with latest.begin() as conn:
                vault_service.mark_wal_cleanup_owed(conn, "NEXT")
            api.schedule_vault_wal_cleanup_retry(engine)
            api.schedule_vault_wal_cleanup_retry(latest)
        finally:
            resume.set()
        worker.join(5)
        assert not worker.is_alive() and calls == [(worker, engine), (worker, latest)]
    finally:
        latest.dispose()
    assert events == [{"scope": "secret", "secret_name": n} for n in ("PINNED", "NEXT")]
    assert marker.ciphertext.encode() not in wal.read_bytes()
    with engine.connect() as conn:
        assert vault_service.read_wal_cleanup_owed(conn) is None
    monkeypatch.setattr(api, "_truncate_vault_wal", lambda engine: pytest.fail("no cleanup owed"))
    assert run(engine)["pending"] is False


def test_controller_recovers_small_wal_before_first_sleep_and_on_throttled_sweep(tmp_path, monkeypatch):
    from core.controller import Controller
    from storage import db

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda **kwargs: None)
    engine = api._vault_engine()
    with engine.begin() as conn:
        vault_service.mark_wal_cleanup_owed(conn, "RESTART")
    db.dispose_cached_sqlite_engines()
    engine = db.get_cached_sqlite_engine()
    controller = object.__new__(Controller)
    controller.config = SimpleNamespace(claude=None, codex=None)
    controller.agent_service = SimpleNamespace(agents={}, retry_pending=AsyncMock())
    controller.session_handler = SimpleNamespace(evict_idle_sessions=AsyncMock())
    controller._last_sqlite_wal_checkpoint_at = time.monotonic()
    monkeypatch.setattr(controller, "_maybe_prune_agent_core_disk", AsyncMock())
    monkeypatch.setattr(db, "checkpoint_sqlite_wal", lambda: pytest.fail("generic checkpoint is throttled"))
    truncate = api._truncate_vault_wal
    threads = []

    def observed_truncate(engine):
        threads.append(threading.get_ident())
        return truncate(engine)

    monkeypatch.setattr(api, "_truncate_vault_wal", observed_truncate)

    async def sleep(seconds):
        assert seconds == 60
        with engine.begin() as conn:
            assert vault_service.read_wal_cleanup_owed(conn) is None
            if len(threads) == 2:
                raise asyncio.CancelledError
            assert len(threads) == 1
            vault_service.mark_wal_cleanup_owed(conn, "SWEEP")
        assert 0 < Path(f"{engine.url.database}-wal").stat().st_size < 64 * 1024 * 1024

    monkeypatch.setattr(asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(controller.periodic_cleanup())
    assert len(threads) == 2 and threading.get_ident() not in threads


def test_cleanup_only_acknowledges_verified_names_including_case_folded_reuse(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    events = []
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda **kwargs: events.append(kwargs))
    cred, _ = _setup_durable_passkey()
    engine = api._vault_engine()
    with engine.begin() as conn:
        for name in ("READY", "OTHER"):
            vault_service.create_secret(
                conn, name=name, kind="static", protection="protected", sealed=_protected_sealed(cred, name, name),
            )
        vault_service.create_secret(conn, name="Reused", kind="static", protection="standard", sealed=_std_sealed("REUSED"))
        for name in ("READY", "REUSED", "READY"):
            vault_service.mark_wal_cleanup_owed(conn, name)
        assert [s["name"] for s in vault_service.list_secrets(conn) if s.get("wal_cleanup_pending")] == ["READY"]
    assert api.run_pending_vault_wal_cleanup(engine)["pending"] is True
    assert events == [{"scope": "secret", "secret_name": "READY"}]
    with engine.begin() as conn:
        remaining = vault_service.read_wal_cleanup_owed(conn)
        assert remaining["secrets"] == ["REUSED"] and remaining["last_busy"] is False
        assert all("wal_cleanup_pending" not in s for s in vault_service.list_secrets(conn))
        vault_service.delete_secret(conn, "Reused")
    assert api.run_pending_vault_wal_cleanup(engine)["pending"] is False
    assert events[-1] == {"scope": "secret", "secret_name": "REUSED"}


@pytest.mark.parametrize("overlap", ["attempt", "remark", "clear_and_remark"])
def test_cleanup_generation_only_invalidated_by_new_conversions(tmp_path, monkeypatch, overlap):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    events = []
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda **kwargs: events.append(kwargs))
    engine = api._vault_engine()
    now = datetime.now(timezone.utc)
    with engine.begin() as conn:
        vault_service.mark_wal_cleanup_owed(conn, "SAME", now=now)
    truncate = api._truncate_vault_wal

    def interleave(engine):
        assert truncate(engine)
        with engine.begin() as conn:
            if overlap == "attempt":
                vault_service.record_wal_cleanup_attempt(conn, busy=True)
            else:
                if overlap == "clear_and_remark":
                    vault_service.clear_wal_cleanup_owed(conn)
                vault_service.mark_wal_cleanup_owed(conn, "SAME", now=now)
        return True

    monkeypatch.setattr(api, "_truncate_vault_wal", interleave)
    assert api.run_pending_vault_wal_cleanup(engine)["pending"] == (overlap != "attempt")
    with engine.connect() as conn:
        owed = vault_service.read_wal_cleanup_owed(conn)
    if overlap == "attempt":
        assert owed is None and events == [{"scope": "secret", "secret_name": "SAME"}]
    else:
        assert owed["generation"] == 2 and not events


def test_long_owed_cleanup_warns_once_and_preserves_age_across_conversions(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(api, "_truncate_vault_wal", lambda engine: False)
    engine = api._vault_engine()
    start = datetime.now(timezone.utc) - timedelta(days=1)
    with engine.begin() as conn:
        vault_service.mark_wal_cleanup_owed(conn, "PRIVATE_NAME", now=start)
        _, warn = vault_service.record_wal_cleanup_attempt(conn, busy=True, now=start + timedelta(seconds=86399))
        assert not warn
    caplog.clear()
    assert api.run_pending_vault_wal_cleanup(engine)["pending"]
    with engine.begin() as conn:
        state = vault_service.mark_wal_cleanup_owed(conn, "SECOND_NAME")
        assert state["owed_since"] == start.isoformat() and state["warned_at_24h"] is True
        assert state["attempt_count"] == 2
    assert api.run_pending_vault_wal_cleanup(engine)["pending"]
    warnings = [r.message for r in caplog.records if r.name == api.__name__ and r.levelname == "WARNING"]
    assert len(warnings) == 1 and "24" in warnings[0] and "PRIVATE_NAME" not in warnings[0]


def test_rejects_unreconciled_legacy_record_setup_preserved_after_member_create_delete(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    owner_cred = WebAuthnTestCredential(rp_id=RP, origin=ORIGIN, credential_id=b"owner-legacy-cred-id")
    member_cred = WebAuthnTestCredential(rp_id=RP, origin=ORIGIN, credential_id=b"member-crafted-cred-id")
    member_ctx = _member_context()
    with api._vault_engine().begin() as conn:
        # Legacy state: Owner has an enrolled factor, no durable vault.setup.v1 row yet.
        options = vault_service.create_webauthn_registration_options(conn, rp_id=RP, origin=ORIGIN)
        reg = owner_cred.registration_payload(
            challenge_id=options["challenge_id"],
            challenge_b64=options["webauthn"]["challenge"],
        )
        vault_service.register_webauthn_factor(conn, reg, rp_id=RP, origin=ORIGIN, establishment=True)
        vault_service.create_secret(
            conn, name="TARGET_STD", kind="static", protection="standard", sealed=_std_sealed("TARGET_STD")
        )
        # Member creates and deletes a Protected secret, which invokes _preserve_legacy_vault_setup
        # with source="legacy-record" and factor_id=None.
        vault_service.create_secret(
            conn,
            name="MEMBER_TEMP_PROT",
            kind="static",
            protection="protected",
            sealed=_protected_sealed(member_cred, "MEMBER_TEMP_PROT", "m1"),
            user_context=member_ctx,
        )
        vault_service.delete_secret(conn, "MEMBER_TEMP_PROT", user_context=member_ctx)
        preserved = vault_service._read_vault_setup(conn)
        assert preserved is not None
        assert preserved.get("source") == "legacy-record"

        # Upgrade challenge MUST reject the unreconciled legacy-record setup root.
        with pytest.raises(vault_service.StandardUpgradeError) as err:
            vault_service.create_standard_upgrade_challenge(
                conn,
                "TARGET_STD",
                {"recipient_public_key": SANDBOX_PUBKEY},
                rp_id=RP,
                origin=ORIGIN,
            )
        assert err.value.code == "vault_standard_upgrade_factor_unavailable"


def test_standard_upgrade_rebox_passkey_assertion_replay_returns_authz_used(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(api, "avault_rebox", _fake_rebox)
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda **kwargs: None)
    cred, factor_id = _setup_durable_passkey()
    with api._vault_engine().begin() as conn:
        vault_service.create_secret(
            conn, name="REPLAY_TARGET", kind="static", protection="standard", sealed=_std_sealed("REPLAY_TARGET")
        )
    ch = api.create_vault_standard_upgrade_challenge(
        "REPLAY_TARGET", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN
    )
    payload = _upgrade_assertion_payload(ch["context"], cred, factor_id)
    first = api.rebox_vault_standard_upgrade(
        "REPLAY_TARGET",
        payload,
        origin=ORIGIN,
        owner_session_binding="local:owner",
    )
    assert first["ok"] is True

    with pytest.raises(api.VaultApiError) as err:
        api.rebox_vault_standard_upgrade(
            "REPLAY_TARGET",
            payload,
            origin=ORIGIN,
            owner_session_binding="local:owner",
        )
    assert err.value.code == "vault_standard_upgrade_authz_used"


def test_standard_upgrade_wal_cleanup_rejects_unconverted_and_missing_targets(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    with api._vault_engine().begin() as conn:
        vault_service.create_secret(
            conn, name="STILL_STANDARD", kind="static", protection="standard", sealed=_std_sealed("STILL_STANDARD")
        )
    with pytest.raises(api.VaultApiError) as missing_err:
        api.cleanup_vault_standard_upgrade_wal("DOES_NOT_EXIST")
    assert missing_err.value.status == 404
    assert missing_err.value.code == "secret_not_found"

    with pytest.raises(api.VaultApiError) as std_err:
        api.cleanup_vault_standard_upgrade_wal("STILL_STANDARD")
    assert std_err.value.status == 409
    assert std_err.value.code == "vault_standard_upgrade_not_protected"


def test_standard_upgrade_backend_i18n_keys_resolve_in_en_and_zh():
    from vibe.i18n import t

    short_codes = (
        "already_protected",
        "tier_unsupported",
        "kind_unsupported",
        "temporary_unsupported",
        "too_many_fields",
        "context_unsupported",
        "authz_invalid",
        "authz_expired",
        "authz_used",
        "commit_invalid",
        "commit_expired",
        "commit_used",
        "fields_mismatch",
        "envelope_invalid",
        "root_mismatch",
        "verification_failed",
        "state_changed",
        "setup_required",
        "legacy_registration_missing",
        "factor_unavailable",
        "owner_only",
    )
    for lang in ("en", "zh"):
        for short in short_codes:
            key = f"vault.standard_upgrade.{short}"
            rendered = t(key, lang)
            assert rendered and rendered != key, f"missing translation for {key} ({lang})"
    # Refusal copy for legacy_registration_missing & factor_unavailable must never point to nonexistent Vault settings.
    for group in ("standard_upgrade", "standard_reveal"):
        for short in ("legacy_registration_missing", "factor_unavailable"):
            zh = t(f"vault.{group}.{short}", "zh")
            en = t(f"vault.{group}.{short}", "en")
            assert "保险库设置" not in zh
            assert "Vault settings" not in en
    assert (
        t("vault.standard_upgrade.legacy_registration_missing", "zh")
        == "这个保险库的通行密钥来自旧版本，没有可验证的注册记录，不能改为保护档。它仍是标准档，可正常使用。"
    )
    assert (
        t("vault.standard_upgrade.factor_unavailable", "zh")
        == "这个保险库的通行密钥记录不完整或已停用，不能改为保护档。它仍是标准档，可正常使用。"
    )


def _seed_legacy_factor(conn, cred: WebAuthnTestCredential) -> str:
    options = vault_service.create_webauthn_registration_options(conn, rp_id=RP, origin=ORIGIN)
    reg = cred.registration_payload(
        challenge_id=options["challenge_id"],
        challenge_b64=options["webauthn"]["challenge"],
    )
    res = vault_service.register_webauthn_factor(conn, reg, rp_id=RP, origin=ORIGIN, establishment=True)
    return str(res["factor"]["id"])


def test_legacy_record_root_attests_on_commit_only_and_is_rollback_compatible(tmp_path, monkeypatch):
    """Shape 1 (owner's instance): source='legacy-record' + active matching Owner factor."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(api, "avault_rebox", _fake_rebox)
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda **kwargs: None)

    owner_cred = WebAuthnTestCredential(rp_id=RP, origin=ORIGIN, credential_id=b"owner-legacy-shape1")
    with api._vault_engine().begin() as conn:
        factor_id = _seed_legacy_factor(conn, owner_cred)
        vault_service.create_secret(
            conn, name="OLD_PROT_KEEP", kind="static", protection="protected",
            sealed=_protected_sealed(owner_cred, "OLD_PROT_KEEP", "keep1"),
        )
        vault_service.create_secret(
            conn, name="OLD_PROT_DEL", kind="static", protection="protected",
            sealed=_protected_sealed(owner_cred, "OLD_PROT_DEL", "del1"),
        )
        # Deleting a Protected secret on >=v3.2.6rc17 writes source="legacy-record" with factor_id=None.
        vault_service.delete_secret(conn, "OLD_PROT_DEL")
        vault_service.create_secret(
            conn, name="STD_FIRST", kind="static", protection="standard", sealed=_std_sealed("STD_FIRST"),
        )
        vault_service.create_secret(
            conn, name="STD_SECOND", kind="static", protection="standard", sealed=_std_sealed("STD_SECOND"),
        )
        before_raw = conn.execute(
            select(state_meta.c.value_json).where(state_meta.c.key == vault_setup.META_KEY)
        ).scalar_one()
        assert json.loads(before_raw)["source"] == "legacy-record"

    # Challenge returns requires_root_attestation=True and does NOT mutate vault.setup.v1.
    ch = api.create_vault_standard_upgrade_challenge(
        "STD_FIRST", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN
    )
    assert ch["ok"] is True
    assert ch.get("requires_root_attestation") is True
    with api._vault_engine().connect() as conn:
        assert conn.execute(
            select(state_meta.c.value_json).where(state_meta.c.key == vault_setup.META_KEY)
        ).scalar_one() == before_raw

    # Rebox verifies Passkey assertion and STILL does NOT mutate vault.setup.v1 (cancel/kill leaves it byte-identical).
    reboxed = api.rebox_vault_standard_upgrade(
        "STD_FIRST",
        _upgrade_assertion_payload(ch["context"], owner_cred, factor_id),
        origin=ORIGIN,
        owner_session_binding="local:owner",
    )
    assert reboxed["ok"] is True
    with api._vault_engine().connect() as conn:
        assert conn.execute(
            select(state_meta.c.value_json).where(state_meta.c.key == vault_setup.META_KEY)
        ).scalar_one() == before_raw

    # Commit atomically converts STD_FIRST and promotes vault.setup.v1 to source="legacy-attested".
    sealed_first = _protected_sealed(owner_cred, "STD_FIRST", "p1")
    committed = api.commit_vault_standard_upgrade(
        "STD_FIRST",
        {
            "commit_token": reboxed["commit_token"],
            "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA256,
            "envelopes": [{"field": "value", "name": "STD_FIRST", "envelope": {
                "ciphertext": sealed_first.ciphertext,
                "nonce": sealed_first.nonce,
                "wrap_meta": sealed_first.wrap_meta,
            }}],
        },
        origin=ORIGIN,
        owner_session_binding="local:owner",
    )
    assert committed["ok"] is True
    assert committed["secret"]["protection"] == "protected"

    with api._vault_engine().begin() as conn:
        promoted = vault_service._read_vault_setup(conn)
        assert promoted is not None
        assert promoted["v"] == 1
        assert promoted["source"] == "legacy-attested"
        assert promoted["factor_id"] == factor_id
        assert promoted["attested_from"] == "legacy-record"
        assert promoted["attested_challenge_id"]
        assert promoted["registration_sha256"] is None
        # Rollback compatibility: 3.2.12/rc12/rc13 readers & ordinary Protected create accept source="legacy-attested".
        assert vault_service.latest_protected_vmk_wrap_meta(conn) == promoted["wrap_meta"]
        vault_service._require_protected_hd_current_root(conn, sealed_first.wrap_meta)
        vault_service.create_secret(
            conn, name="NEW_PROT_AFTER", kind="static", protection="protected",
            sealed=_protected_sealed(owner_cred, "NEW_PROT_AFTER", "p2"),
        )
        audit_events = conn.execute(
            select(vault_audit.c.event).where(vault_audit.c.event == "vault-setup-legacy-attested")
        ).scalars().all()
        assert len(audit_events) == 1

    # Second conversion goes straight through WITHOUT requires_root_attestation.
    ch2 = api.create_vault_standard_upgrade_challenge(
        "STD_SECOND", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN
    )
    assert ch2["ok"] is True
    assert not ch2.get("requires_root_attestation")


def test_legacy_secret_without_setup_row_attests_on_commit_only(tmp_path, monkeypatch):
    """Shape 2: no vault.setup.v1 row, unanimous Protected records + active matching Owner factor."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(api, "avault_rebox", _fake_rebox)
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda **kwargs: None)

    owner_cred = WebAuthnTestCredential(rp_id=RP, origin=ORIGIN, credential_id=b"owner-legacy-shape2")
    with api._vault_engine().begin() as conn:
        factor_id = _seed_legacy_factor(conn, owner_cred)
        vault_service.create_secret(
            conn, name="EXISTING_PROT", kind="static", protection="protected",
            sealed=_protected_sealed(owner_cred, "EXISTING_PROT", "e1"),
        )
        vault_service.create_secret(
            conn, name="STD_TARGET", kind="static", protection="standard", sealed=_std_sealed("STD_TARGET"),
        )
        assert vault_service._read_vault_setup(conn) is None

    ch = api.create_vault_standard_upgrade_challenge(
        "STD_TARGET", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN
    )
    assert ch["ok"] is True
    assert ch.get("requires_root_attestation") is True
    reboxed = api.rebox_vault_standard_upgrade(
        "STD_TARGET",
        _upgrade_assertion_payload(ch["context"], owner_cred, factor_id),
        origin=ORIGIN,
        owner_session_binding="local:owner",
    )
    assert reboxed["ok"] is True
    # Still no vault.setup.v1 row before commit!
    with api._vault_engine().connect() as conn:
        assert vault_service._read_vault_setup(conn) is None

    sealed_target = _protected_sealed(owner_cred, "STD_TARGET", "t1")
    committed = api.commit_vault_standard_upgrade(
        "STD_TARGET",
        {
            "commit_token": reboxed["commit_token"],
            "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA256,
            "envelopes": [{"field": "value", "name": "STD_TARGET", "envelope": {
                "ciphertext": sealed_target.ciphertext,
                "nonce": sealed_target.nonce,
                "wrap_meta": sealed_target.wrap_meta,
            }}],
        },
        origin=ORIGIN,
        owner_session_binding="local:owner",
    )
    assert committed["ok"] is True
    with api._vault_engine().connect() as conn:
        promoted = vault_service._read_vault_setup(conn)
        assert promoted is not None
        assert promoted["source"] == "legacy-attested"
        assert promoted["attested_from"] == "legacy-secret"
        assert promoted["factor_id"] == factor_id


def test_legacy_ineligible_shapes_3_to_6_and_factor_disable_before_commit_fail_closed(tmp_path, monkeypatch):
    """Shapes 3 (factorless), 4 (orphaned factor), 5 (disabled/mismatched), 6 (multi-root conflict) all fail closed."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(api, "avault_rebox", _fake_rebox)
    cred_a = WebAuthnTestCredential(rp_id=RP, origin=ORIGIN, credential_id=b"legacy-cred-a")
    cred_b = WebAuthnTestCredential(rp_id=RP, origin=ORIGIN, credential_id=b"legacy-cred-b")

    # Shape 3a: factorless legacy Vault (no vault_auth_factors, Protected record present, no vault.setup.v1)
    with api._vault_engine().begin() as conn:
        vault_service.create_secret(
            conn, name="OLD_PROT_NOFACTOR", kind="static", protection="protected",
            sealed=_protected_sealed(cred_a, "OLD_PROT_NOFACTOR", "nf1"),
        )
        vault_service.create_secret(
            conn, name="STD_S3", kind="static", protection="standard", sealed=_std_sealed("STD_S3"),
        )
    with pytest.raises(api.VaultApiError) as err3a:
        api.create_vault_standard_upgrade_challenge("STD_S3", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN)
    assert err3a.value.code == "vault_standard_upgrade_legacy_registration_missing"

    # Shape 3b: factorless legacy-record row (delete Protected secret -> source="legacy-record", 0 factors)
    with api._vault_engine().begin() as conn:
        vault_service.delete_secret(conn, "OLD_PROT_NOFACTOR")
    with pytest.raises(api.VaultApiError) as err3b:
        api.create_vault_standard_upgrade_challenge("STD_S3", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN)
    assert err3b.value.code == "vault_standard_upgrade_legacy_registration_missing"

    # Shape 6: conflicting multi-root Protected records (no setup row) -> factor_unavailable
    with api._vault_engine().begin() as conn:
        conn.execute(state_meta.delete().where(state_meta.c.key == vault_setup.META_KEY))
        factor_a = _seed_legacy_factor(conn, cred_a)
        vault_service.create_secret(
            conn, name="PROT_ROOT_A", kind="static", protection="protected",
            sealed=_protected_sealed(cred_a, "PROT_ROOT_A", "ra"),
        )
        vault_service.create_secret(
            conn, name="PROT_ROOT_B", kind="static", protection="protected",
            sealed=_protected_sealed(cred_b, "PROT_ROOT_B", "rb"),
        )
    with pytest.raises(api.VaultApiError) as err6:
        api.create_vault_standard_upgrade_challenge("STD_S3", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN)
    assert err6.value.code == "vault_standard_upgrade_factor_unavailable"

    # Remove conflicting root B -> now Shape 2 is eligible; disable factor_a between rebox and commit -> commit fails closed!
    with api._vault_engine().begin() as conn:
        conn.execute(vault_secrets.delete().where(vault_secrets.c.name == "PROT_ROOT_B"))
    ch = api.create_vault_standard_upgrade_challenge("STD_S3", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN)
    assert ch.get("requires_root_attestation") is True
    reboxed = api.rebox_vault_standard_upgrade(
        "STD_S3",
        _upgrade_assertion_payload(ch["context"], cred_a, factor_a),
        origin=ORIGIN,
        owner_session_binding="local:owner",
    )
    with api._vault_engine().begin() as conn:
        conn.execute(
            vault_auth_factors.update()
            .where(vault_auth_factors.c.id == factor_a)
            .values(disabled_at="2026-12-15T10:00:00Z")
        )
    sealed_s3 = _protected_sealed(cred_a, "STD_S3", "s3")
    with pytest.raises(api.VaultApiError) as err_commit:
        api.commit_vault_standard_upgrade(
            "STD_S3",
            {
                "commit_token": reboxed["commit_token"],
                "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA256,
                "envelopes": [{"field": "value", "name": "STD_S3", "envelope": {
                    "ciphertext": sealed_s3.ciphertext,
                    "nonce": sealed_s3.nonce,
                    "wrap_meta": sealed_s3.wrap_meta,
                }}],
            },
            origin=ORIGIN,
            owner_session_binding="local:owner",
        )
    assert err_commit.value.code == "vault_standard_upgrade_factor_unavailable"
    with api._vault_engine().connect() as conn:
        assert vault_service._read_vault_setup(conn) is None
        assert vault_service._require_row(conn, "STD_S3")["protection"] == "standard"


def _two_copy_wrap_meta(cred_a: WebAuthnTestCredential, cred_b: WebAuthnTestCredential, *, salt_byte: int = 1) -> str:
    return json.dumps(
        {
            "v": 1,
            "rp_id": RP,
            "copies": [
                {
                    "kind": "passkey",
                    "kdf": "webauthn-prf-hkdf-sha256",
                    "credential_id": cred_a.credential_id_b64,
                    "prf_salt": base64.b64encode(bytes([salt_byte]) * 32).decode("ascii"),
                    "nonce": base64.b64encode(bytes([salt_byte + 1]) * 12).decode("ascii"),
                    "wrapped": base64.b64encode(bytes([salt_byte + 2]) * 48).decode("ascii"),
                },
                {
                    "kind": "passkey",
                    "kdf": "webauthn-prf-hkdf-sha256",
                    "credential_id": cred_b.credential_id_b64,
                    "prf_salt": base64.b64encode(bytes([salt_byte + 3]) * 32).decode("ascii"),
                    "nonce": base64.b64encode(bytes([salt_byte + 4]) * 12).decode("ascii"),
                    "wrapped": base64.b64encode(bytes([salt_byte + 5]) * 48).decode("ascii"),
                },
            ],
            "scheme": "machine-aesgcm-v1",
            "record_meta": {"kind": "static"},
            "dek_nonce": base64.b64encode(bytes([salt_byte + 6]) * 12).decode("ascii"),
            "wrapped_dek": base64.b64encode(bytes([salt_byte + 7]) * 48).decode("ascii"),
        },
        separators=(",", ":"),
    )


def test_legacy_root_binding_concurrent_promotion_and_malformed_provenance(tmp_path, monkeypatch):
    """Covers Option A root drift (s1:/k2:), concurrent promotion + factor revocation, malformed durable metadata, and Shape 4 (orphan factor)."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(api, "avault_rebox", _fake_rebox)
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda **kwargs: None)

    owner_cred = WebAuthnTestCredential(rp_id=RP, origin=ORIGIN, credential_id=b"r2-owner-cred")

    # Shape 4: orphaned factor (0 Protected records, 0 vault.setup.v1) -> factor_unavailable
    with api._vault_engine().begin() as conn:
        owner_factor = _seed_legacy_factor(conn, owner_cred)
        vault_service.create_secret(
            conn, name="STD_R2", kind="static", protection="standard", sealed=_std_sealed("STD_R2"),
        )
    with pytest.raises(api.VaultApiError) as err_orphan:
        api.create_vault_standard_upgrade_challenge("STD_R2", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN)
    assert err_orphan.value.code == "vault_standard_upgrade_factor_unavailable"

    # Root drift via rotate_secret (same credential_id, different prf_salt/wrapped) between challenge->rebox and rebox->commit MUST fail with root_mismatch!
    with api._vault_engine().begin() as conn:
        root_a = _protected_sealed(owner_cred, "OWNER_PROT_A", "a1")
        vault_service.create_secret(conn, name="OWNER_PROT_A", kind="static", protection="protected", sealed=root_a)

    # Change root A -> B between challenge and rebox
    ch_drift1 = api.create_vault_standard_upgrade_challenge("STD_R2", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN)
    assert ch_drift1.get("requires_root_attestation") is True
    root_b_meta = json.loads(root_a.wrap_meta)
    root_b_meta["copies"][0]["prf_salt"] = base64.b64encode(b"\x99" * 32).decode("ascii")
    root_b_sealed = Sealed(
        ciphertext=base64.b64encode(b"B" * 32).decode("ascii"),
        nonce=base64.b64encode(b"N" * 12).decode("ascii"),
        wrap_meta=json.dumps(root_b_meta, separators=(",", ":")),
    )
    with api._vault_engine().begin() as conn:
        vault_service.rotate_secret(conn, "OWNER_PROT_A", root_b_sealed)
    with pytest.raises(api.VaultApiError) as err_drift1:
        api.rebox_vault_standard_upgrade(
            "STD_R2",
            _upgrade_assertion_payload(ch_drift1["context"], owner_cred, owner_factor),
            origin=ORIGIN,
            owner_session_binding="local:owner",
        )
    assert err_drift1.value.code == "vault_standard_upgrade_root_mismatch"

    # Change root B -> A between rebox and commit
    ch_drift2 = api.create_vault_standard_upgrade_challenge("STD_R2", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN)
    reboxed_drift2 = api.rebox_vault_standard_upgrade(
        "STD_R2",
        _upgrade_assertion_payload(ch_drift2["context"], owner_cred, owner_factor),
        origin=ORIGIN,
        owner_session_binding="local:owner",
    )
    with api._vault_engine().begin() as conn:
        vault_service.rotate_secret(conn, "OWNER_PROT_A", root_a)
    with pytest.raises(api.VaultApiError) as err_drift2:
        api.commit_vault_standard_upgrade(
            "STD_R2",
            {
                "commit_token": reboxed_drift2["commit_token"],
                "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA256,
                "envelopes": [{"field": "value", "name": "STD_R2", "envelope": {
                    "ciphertext": root_a.ciphertext,
                    "nonce": root_a.nonce,
                    "wrap_meta": root_a.wrap_meta,
                }}],
            },
            origin=ORIGIN,
            owner_session_binding="local:owner",
        )
    assert err_drift2.value.code == "vault_standard_upgrade_root_mismatch"
    with api._vault_engine().connect() as conn:
        assert vault_service._read_vault_setup(conn) is None

    # P2: Malformed durable attestation metadata (v: true, v: 1.0, attested_from: [], nonexistent factor_id) all return typed factor_unavailable!
    base_good = json.loads(json.dumps(vault_setup.base_wrap_meta(root_a.wrap_meta)))
    malformed_rows = [
        {"v": True, "wrap_meta": json.dumps(base_good), "source": "legacy-record"},
        {"v": 1.0, "wrap_meta": json.dumps(base_good), "source": "legacy-record"},
        {
            "v": 1,
            "wrap_meta": json.dumps(base_good),
            "source": "legacy-attested",
            "factor_id": owner_factor,
            "attested_challenge_id": "vuc_abcdefgh1234",
            "attested_from": ["legacy-record"],
        },
        {
            "v": 1,
            "wrap_meta": json.dumps(base_good),
            "source": "legacy-attested",
            "factor_id": "vaf_does_not_exist",
            "attested_challenge_id": "vuc_abcdefgh1234",
            "attested_from": "legacy-record",
        },
    ]
    for bad in malformed_rows:
        with api._vault_engine().begin() as conn:
            conn.execute(state_meta.delete().where(state_meta.c.key == vault_setup.META_KEY))
            conn.execute(
                state_meta.insert().values(
                    key=vault_setup.META_KEY,
                    value_json=json.dumps(bad),
                    updated_at="2026-12-15T10:00:00Z",
                )
            )
        with pytest.raises(api.VaultApiError) as err_bad:
            api.create_vault_standard_upgrade_challenge("STD_R2", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN)
        assert err_bad.value.code == "vault_standard_upgrade_factor_unavailable"

    # P1-3: Concurrent promotion by factor B on a two-copy root must NOT bypass revocation of factor A or legacy unanimity for A's pending commit!
    cred_b = WebAuthnTestCredential(rp_id=RP, origin=ORIGIN, credential_id=b"r2-owner-cred-b")
    two_copy_wm = _two_copy_wrap_meta(owner_cred, cred_b)
    with api._vault_engine().begin() as conn:
        conn.execute(state_meta.delete().where(state_meta.c.key == vault_setup.META_KEY))
        conn.execute(
            vault_auth_factors.update()
            .where(vault_auth_factors.c.id == owner_factor)
            .values(sign_count=0)
        )
        # Enroll second active factor cred_b directly
        conn.execute(
            vault_auth_factors.insert().values(
                id="vaf_second_b",
                kind="webauthn",
                rp_id=RP,
                credential_id=cred_b.credential_id_b64,
                public_key=base64.b64encode(cred_b.public_key_cose()).decode("ascii"),
                alg=-7,
                sign_count=0,
                created_at="2026-12-15T09:00:00Z",
                updated_at="2026-12-15T09:00:00Z",
            )
        )
        vault_service.rotate_secret(
            conn,
            "OWNER_PROT_A",
            Sealed(
                ciphertext=base64.b64encode(b"2" * 32).decode("ascii"),
                nonce=base64.b64encode(b"3" * 12).decode("ascii"),
                wrap_meta=two_copy_wm,
            ),
        )
        vault_service.create_secret(conn, name="STD_RACE_A", kind="static", protection="standard", sealed=_std_sealed("STD_RACE_A"))
        vault_service.create_secret(conn, name="STD_RACE_B", kind="static", protection="standard", sealed=_std_sealed("STD_RACE_B"))

    # Factor A starts and reboxes STD_RACE_A
    ch_a = api.create_vault_standard_upgrade_challenge("STD_RACE_A", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN)
    reb_a = api.rebox_vault_standard_upgrade(
        "STD_RACE_A",
        _upgrade_assertion_payload(ch_a["context"], owner_cred, owner_factor),
        origin=ORIGIN,
        owner_session_binding="local:owner",
    )
    # Factor B races ahead and commits STD_RACE_B, promoting vault.setup.v1 to legacy-attested
    ch_b = api.create_vault_standard_upgrade_challenge("STD_RACE_B", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN)
    reb_b = api.rebox_vault_standard_upgrade(
        "STD_RACE_B",
        _upgrade_assertion_payload(ch_b["context"], cred_b, "vaf_second_b"),
        origin=ORIGIN,
        owner_session_binding="local:owner",
    )
    com_b = api.commit_vault_standard_upgrade(
        "STD_RACE_B",
        {
            "commit_token": reb_b["commit_token"],
            "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA256,
            "envelopes": [{"field": "value", "name": "STD_RACE_B", "envelope": {
                "ciphertext": base64.b64encode(b"4" * 32).decode("ascii"),
                "nonce": base64.b64encode(b"5" * 12).decode("ascii"),
                "wrap_meta": two_copy_wm,
            }}],
        },
        origin=ORIGIN,
        owner_session_binding="local:owner",
    )
    assert com_b["ok"] is True

    # Now disable factor A -> A's pending commit MUST STILL FAIL CLOSED even though B promoted the root!
    with api._vault_engine().begin() as conn:
        conn.execute(
            vault_auth_factors.update()
            .where(vault_auth_factors.c.id == owner_factor)
            .values(disabled_at="2026-12-15T10:05:00Z")
        )
    with pytest.raises(api.VaultApiError) as err_race_a:
        api.commit_vault_standard_upgrade(
            "STD_RACE_A",
            {
                "commit_token": reb_a["commit_token"],
                "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA256,
                "envelopes": [{"field": "value", "name": "STD_RACE_A", "envelope": {
                    "ciphertext": base64.b64encode(b"6" * 32).decode("ascii"),
                    "nonce": base64.b64encode(b"7" * 12).decode("ascii"),
                    "wrap_meta": two_copy_wm,
                }}],
            },
            origin=ORIGIN,
            owner_session_binding="local:owner",
        )
    assert err_race_a.value.code == "vault_standard_upgrade_factor_unavailable"


def test_legacy_remote_owner_local_owner_parity_and_strict_field_factor_checks(tmp_path, monkeypatch):
    """Verify remote-signed-in Owner and local Owner work identically on Shape 2 & Shape 1, plus strict extra-field and non-null factor_id checks."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(api, "avault_rebox", _fake_rebox)
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda **kwargs: None)

    owner_cred = WebAuthnTestCredential(rp_id=RP, origin=ORIGIN, credential_id=b"remote-parity-owner-cred")
    remote_owner = _owner_context("owner-remote-1")

    with api._vault_engine().begin() as conn:
        owner_factor = _seed_legacy_factor(conn, owner_cred)
        vault_service.create_secret(
            conn, name="STD_PARITY", kind="static", protection="standard", sealed=_std_sealed("STD_PARITY"),
        )
        owner_root = _protected_sealed(owner_cred, "REMOTE_OWNER_PROT", "p1")
        vault_service.create_secret(
            conn,
            name="REMOTE_OWNER_PROT",
            kind="static",
            protection="protected",
            sealed=owner_root,
            user_context=remote_owner,
        )

    # Shape 2 works identically for both remote-signed-in Owner and local Owner
    ch_remote = api.create_vault_standard_upgrade_challenge(
        "STD_PARITY", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN, user_context=remote_owner,
    )
    assert ch_remote.get("requires_root_attestation") is True
    ch_local = api.create_vault_standard_upgrade_challenge(
        "STD_PARITY", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN, user_context=None,
    )
    assert ch_local.get("requires_root_attestation") is True

    # Shape 1 after local delete works identically for both remote-signed-in Owner and local Owner
    with api._vault_engine().begin() as conn:
        vault_service.delete_secret(conn, "REMOTE_OWNER_PROT", user_context=None)
        preserved = vault_service._read_vault_setup(conn)
        assert preserved is not None and preserved.get("source") == "legacy-record"
    ch_s1_remote = api.create_vault_standard_upgrade_challenge(
        "STD_PARITY", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN, user_context=remote_owner,
    )
    assert ch_s1_remote.get("requires_root_attestation") is True
    ch_s1_local = api.create_vault_standard_upgrade_challenge(
        "STD_PARITY", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN, user_context=None,
    )
    assert ch_s1_local.get("requires_root_attestation") is True

    # Malformed extra field (missing timestamps) on a Protected row fails closed via strict _extra_field_rows
    with api._vault_engine().begin() as conn:
        conn.execute(state_meta.delete().where(state_meta.c.key == vault_setup.META_KEY))
        vault_service.create_secret(
            conn, name="OWNER_FIELDS_PROT", kind="static", protection="protected", sealed=owner_root,
        )
        bad_fields = json.dumps([
            {
                "name": "missing_ts",
                "ciphertext": owner_root.ciphertext,
                "nonce": owner_root.nonce,
                "wrap_meta": owner_root.wrap_meta,
            }
        ])
        conn.execute(
            vault_secrets.update()
            .where(vault_secrets.c.name == "OWNER_FIELDS_PROT")
            .values(fields=bad_fields)
        )
    with pytest.raises(api.VaultApiError) as err_bad_fields:
        api.create_vault_standard_upgrade_challenge("STD_PARITY", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN)
    assert err_bad_fields.value.code == "vault_standard_upgrade_factor_unavailable"

    # Restore valid fields and verify nulling factor_id on a pending commit row fails closed
    with api._vault_engine().begin() as conn:
        conn.execute(
            vault_secrets.update()
            .where(vault_secrets.c.name == "OWNER_FIELDS_PROT")
            .values(fields=None)
        )
    ch = api.create_vault_standard_upgrade_challenge(
        "STD_PARITY", {"recipient_public_key": SANDBOX_PUBKEY}, origin=ORIGIN, user_context=remote_owner,
    )
    reb = api.rebox_vault_standard_upgrade(
        "STD_PARITY",
        _upgrade_assertion_payload(ch["context"], owner_cred, owner_factor),
        origin=ORIGIN,
        user_context=remote_owner,
        owner_session_binding="remote:owner-remote-1",
    )
    from storage.models import vault_operation_challenges

    commit_id = reb["commit_token"].split(".", 1)[0]
    with api._vault_engine().begin() as conn:
        conn.execute(
            vault_operation_challenges.update()
            .where(vault_operation_challenges.c.id == commit_id)
            .values(factor_id=None)
        )
    with pytest.raises(api.VaultApiError) as err_null_fid:
        api.commit_vault_standard_upgrade(
            "STD_PARITY",
            {
                "commit_token": reb["commit_token"],
                "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA256,
                "envelopes": [{"field": "value", "name": "STD_PARITY", "envelope": {
                    "ciphertext": base64.b64encode(b"Z" * 32).decode("ascii"),
                    "nonce": base64.b64encode(b"Y" * 12).decode("ascii"),
                    "wrap_meta": owner_root.wrap_meta,
                }}],
            },
            origin=ORIGIN,
            user_context=remote_owner,
            owner_session_binding="remote:owner-remote-1",
        )
    assert err_null_fid.value.code == "vault_standard_upgrade_factor_unavailable"




