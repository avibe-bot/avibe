"""Explicit reset (AUTH-SETUP-950) is distinct from deleting the last item (AUTH-SETUP-167).

Setup tests stop at a still-enrolled empty vault. They miss disabled-only history,
corrupt roots, orphaned conversions, and stale authorizations crossing a reset.
All WebAuthn material is synthetic; HTTP, storage and verification are real.
"""
from __future__ import annotations

import json
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from storage import vault_service as vs, vault_setup, vault_standard_upgrade as upgrade
from storage.models import (
    state_meta,
    vault_audit,
    vault_auth_factors,
    vault_grants,
    vault_operation_challenges as challenges,
    vault_requests,
    vault_secrets,
    vault_standard_upgrade_staged as staged,
)
from storage.vault_crypto import Sealed
from tests.ui_server_test_helpers import csrf_headers
from tests.vault_record_helpers import insert_legacy_record, vault_member_request
from tests.vault_webauthn_helpers import WebAuthnTestCredential
from vibe import api, ui_server
from vibe.authorization import AuthorizationContext

RESET = "/api/vault/passkey/reset"
SETUP = "/api/vault/setup"
OPTIONS = "/api/vault/authz/factors/webauthn/options"
ORIGIN = "https://sandbox.avibe.bot"
RP = "sandbox.avibe.bot"
PAST = "2000-01-01T00:00:00.000Z"
FUTURE = "2099-01-01T00:00:00.000Z"
EMPTY = {
    "configured": False, "protected_count": 0, "can_reset": False,
    "reset_blocked_reason": None, "is_owner": True, "legacy": False,
    "staged_change_state": None,
}
READY = {**EMPTY, "configured": True, "can_reset": True}
EMPTY_STATUS = {**EMPTY, "can_change": False, "change_blocked_reason": "no_protected_items",
                "can_add": False, "add_blocked_reason": "no_protected_items", "key_count": 0,
                "keys": [], "max_keys": 2, "single_key_notice_dismissed": False,
                "extra_authz_factor_count": 0, "revoke_rollback_pending": False}


@pytest.fixture
def http(monkeypatch):
    monkeypatch.setattr(ui_server, "_vault_sandbox_webauthn_origin", lambda: ORIGIN)
    client = ui_server.app.test_client()
    headers = csrf_headers(client)

    def request(method, path, **kwargs):
        response = client.request(method, path, headers={**headers, **kwargs.pop("headers", {})}, **kwargs)
        if path in (RESET, "/api/vault/settings"):
            assert response.headers["Cache-Control"] == "no-store"
        return response

    return request


def status(http):
    response = http("GET", "/api/vault/settings")
    assert response.status_code == 200
    result = response.get_json()["passkey"]
    return {k: result[k] for k in EMPTY} if result["is_owner"] else result


def candidate(http, label):
    cred = WebAuthnTestCredential(rp_id=RP, origin=ORIGIN, credential_id=label)
    options = http("POST", OPTIONS, json={}).get_json()
    registration = cred.registration_payload(
        challenge_id=options["challenge_id"], challenge_b64=options["webauthn"]["challenge"],
    )
    return options["webauthn"]["user"], {"wrap_meta": cred.wrap_meta(), "authz_factor_registration": registration}


def enroll(http, label=b"first"):
    user, payload = candidate(http, label)
    response = http("POST", SETUP, json=payload)
    assert response.status_code == 200, response.get_json()
    return user, payload["wrap_meta"]


def snapshot():
    with api._vault_engine().connect() as conn:
        return {
            table: [dict(row) for row in conn.execute(select(table)).mappings()
                    if table is not state_meta or row["key"].startswith("vault")]
            for table in (state_meta, vault_secrets, vault_requests, vault_grants, vault_auth_factors, challenges, staged, vault_audit)
        }


def refused(http, code, *, status_code=409, **kwargs):
    before = snapshot()
    response = http("POST", RESET, **kwargs)
    assert response.status_code == status_code, response.get_json()
    body = response.get_json()
    assert body["ok"] is False and body["code"] == code and body["message"]
    assert snapshot() == before


def test_last_delete_then_explicit_reset_forgets_only_enrollment_and_rotates_handle(http, monkeypatch):
    assert status(http) == EMPTY
    refused(http, "vault_passkey_not_configured")
    user, root = enroll(http)
    protected = {
        "name": "REMOVE", "protection": "protected", "establishing_vmk": True,
        "sealed": {"ciphertext": "opaque", "nonce": "nonce", "wrap_meta": {**root, "wrapped_dek": "record", "dek_nonce": "n"}},
    }
    assert http("POST", "/api/vault/secrets", json=protected).status_code == 200
    assert status(http) == {
        **READY, "can_reset": False, "protected_count": 1, "reset_blocked_reason": "protected_items_exist",
    }
    refused(http, "vault_passkey_reset_protected_items_exist")
    assert http("DELETE", "/api/vault/secrets/REMOVE").status_code == 200
    assert status(http) == READY
    keep = {"vault_settings", "vault.daemon_agent_binding_key.v1"}
    with api._vault_engine().begin() as conn:
        vs.save_vault_settings(conn, {"strict_approvals": True})
        conn.execute(state_meta.insert().values(key="vault.daemon_agent_binding_key.v1", value_json='"sentinel"', updated_at=PAST))
        # Reset shares the WAL generation but cannot acknowledge a still-Standard row.
        owed = vs.mark_wal_cleanup_owed(conn, "KEEP")
        vs.create_secret(conn, name="KEEP", sealed=Sealed("opaque", "nonce", "wrap"), policy={"always_ask": True})
        request = vs.create_access_request(conn, "KEEP")
        option = request["card"]["grant_options"][0]
        vs.create_grant(conn, member_names=option["member_snapshot"], source_selector=option["source_selector"],
                        purpose=option["purpose"], request_id=request["id"], cache_ready=False)
        vs.create_access_request(conn, "KEEP")
    before = snapshot()
    published = []
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda *, scope: published.append((scope, api.get_vault_vmk()["exists"])))
    monkeypatch.setattr(api, "schedule_vault_wal_cleanup_retry", lambda engine: None)
    reset = http("POST", RESET)
    assert reset.status_code == 200 and reset.get_json() == {"ok": True, "reset": True, "passkey": EMPTY_STATUS}
    with api._vault_engine().connect() as conn:
        remaining = vs.read_wal_cleanup_owed(conn)
    assert remaining["secrets"] == ["KEEP"] and remaining["generation"] == owed["generation"] + 1
    assert not remaining.get("passkey")
    assert published == [("setup", False)]
    assert http("GET", "/api/vault/vmk").get_json()["exists"] is False
    after = snapshot()
    for table in (vault_secrets, vault_requests, vault_grants, challenges):
        assert after[table] == before[table] and after[table]
    saved = [r for r in before[state_meta] if r["key"] in keep]
    assert len(saved) == len(keep) and all(r in after[state_meta] for r in saved)
    assert after[vault_auth_factors] == []
    remaining_keys = {row["key"] for row in after[state_meta]}
    assert not remaining_keys.intersection({vault_setup.META_KEY, vs.WEBAUTHN_USER_HANDLE_META_KEY})
    event, = [r for r in after[vault_audit] if r["event"] == "vault-passkey-reset"]
    assert event["requester"] is None and event["secret_name"] is None
    assert json.loads(event["delivery"]) == {
        "had_setup_row": True, "removed_factor_count": 1, "cleared_open_challenge_count": 0, "cleared_user_handle": True,
        "cleared_revoke_rollback": False,
    }
    assert [r for r in after[vault_audit] if r != event] == before[vault_audit]
    refused(http, "vault_passkey_not_configured")
    assert published == [("setup", False)]
    new_user, _ = enroll(http, b"second")
    assert user["id"] != new_user["id"]  # A short display tag can recur after reset.
    assert status(http) == READY


@pytest.mark.parametrize("history", ["disabled-only", "legacy-record", "bad-json", "bad-root"])
def test_legacy_or_corrupt_setup_can_be_replaced_only_after_reset(http, history):
    enroll(http)
    with api._vault_engine().begin() as conn:
        if history == "disabled-only":
            conn.execute(state_meta.delete().where(state_meta.c.key.in_([vault_setup.META_KEY, vs.WEBAUTHN_USER_HANDLE_META_KEY])))
            conn.execute(vault_auth_factors.update().values(disabled_at=PAST))
        else:
            row = state_meta.c.key == vault_setup.META_KEY
            if history == "legacy-record":
                stored = json.loads(conn.scalar(select(state_meta.c.value_json).where(row)))
                value = json.dumps({**stored, "source": "legacy-record", "factor_id": None, "registration_sha256": None})
            else:
                conn.execute(vault_auth_factors.delete())
                value = "{" if history == "bad-json" else '{"v":1,"source":"setup","wrap_meta":"{}"}'
            conn.execute(state_meta.update().where(row).values(value_json=value))
    assert status(http) == {**READY, "legacy": True}
    if history != "legacy-record":
        before = snapshot()
        response = http("POST", "/api/vault/secrets", json={
            "name": "NO_ROOT", "protection": "protected", "sealed": protected_record(WebAuthnTestCredential().wrap_meta()),
        })
        assert response.status_code == 409 and response.get_json()["code"] == "vault_policy_factor_unavailable"
        assert snapshot() == before
    if history == "disabled-only":
        _, attempt = candidate(http, b"blocked")
        blocked = http("POST", SETUP, json=attempt)
        assert blocked.status_code == 409 and blocked.get_json()["code"] == "vault_policy_factor_unavailable"
    assert http("POST", RESET, json={}).get_json()["passkey"] == EMPTY_STATUS
    assert not snapshot()[vault_auth_factors]
    enroll(http, b"replacement")
    assert status(http) == READY


@pytest.mark.parametrize("kind", ["static", "keypair"])
def test_every_protected_item_blocks_even_without_setup_or_factor(http, kind):
    with api._vault_engine().begin() as conn:
        insert_legacy_record(conn, name="KEEP", kind=kind, sealed=Sealed("opaque", "nonce", "wrap"))
    assert status(http) == {
        **EMPTY, "configured": True, "legacy": True, "protected_count": 1, "reset_blocked_reason": "protected_items_exist",
    }
    refused(http, "vault_passkey_reset_protected_items_exist")


def stage(conn, expires_at):
    conn.execute(staged.insert().values(
        verify_challenge_id="verify", commit_id="commit", secret_id="record", secret_name="KEY", mode="local",
        secret_updated_at=PAST, secret_use_count=0, ciphertext="opaque", nonce="nonce", wrap_meta="wrap",
        staged_envelope_sha256="hash", proof_nonce="proof", slots_json="[]", expected_public_json="{}",
        owner_session_binding="other", rp_id=RP, origin=ORIGIN, created_at=PAST, expires_at=expires_at,
    ))


def challenge(conn, operation, *, expires_at=FUTURE, consumed_at=None):
    conn.execute(challenges.insert().values(
        id=operation, operation=operation, challenge_hash="hash", rp_id=RP, origin=ORIGIN,
        created_at=PAST, expires_at=expires_at, consumed_at=consumed_at,
    ))


@pytest.mark.parametrize("blocker", ["stage", upgrade.COMMIT_OPERATION, upgrade.KEY_COMMIT_OPERATION])
def test_live_stage_or_commit_blocks_and_refusal_rolls_back_expired_purge(http, blocker):
    enroll(http)
    with api._vault_engine().begin() as conn:
        stage(conn, FUTURE if blocker == "stage" else PAST)
        if blocker != "stage":
            challenge(conn, blocker)
    before = snapshot()
    assert status(http) == {**READY, "can_reset": False, "reset_blocked_reason": "conversion_in_flight"}
    assert snapshot() == before
    refused(http, "vault_passkey_reset_conversion_in_flight")


def test_reset_purges_expired_stage_and_all_open_proofs_but_keeps_consumed_history(http):
    enroll(http)
    _, stale = candidate(http, b"old-options")
    with api._vault_engine().begin() as conn:
        stage(conn, PAST)
        challenge(conn, upgrade.COMMIT_OPERATION, expires_at=PAST)
        challenge(conn, upgrade.KEY_COMMIT_OPERATION, consumed_at=PAST)
        for op in (upgrade.OPERATION, upgrade.KEY_OPERATION):
            challenge(conn, op)
    before = snapshot()
    assert status(http) == READY and snapshot() == before
    assert http("POST", RESET, json={}).status_code == 200
    after = snapshot()
    assert not after[staged]
    assert after[challenges] == [r for r in before[challenges] if r["consumed_at"]]
    event, = [r for r in after[vault_audit] if r["event"] == "vault-passkey-reset"]
    assert json.loads(event["delivery"])["cleared_open_challenge_count"] == len(before[challenges]) - len(after[challenges])
    rejected = http("POST", SETUP, json=stale)
    assert rejected.status_code == 403 and rejected.get_json()["code"] == "invalid_protected_authz"


def test_standard_delivery_survives_but_reveal_and_downgrade_require_reenrollment(http):
    enroll(http)
    with api._vault_engine().begin() as conn:
        vs.create_secret(conn, name="VALUE", sealed=Sealed("opaque", "nonce", "wrap"))
        vs.create_secret(conn, name="KEY", kind="keypair", signer_kind="local", sealed=Sealed("key", "n", "w"),
                         policy={"always_ask": True}, public_meta={"signing_public_key": {
                             "curve": "secp256k1", "public_key": "0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798",
                         }})
    guards = [
        ("VALUE/standard-reveal", {"recipient_public_key": "2J47rXlDfb7Z+ENBgwT0YP8Fx/6B/kqVd6gEy5Nn/2Y="}, "vault_standard_reveal_setup_required"),
        ("KEY/signing-policy", {"always_ask": False}, "vault_policy_setup_required"),
    ]
    for path, body, _ in guards:
        assert http("POST", f"/api/vault/secrets/{path}/challenge", json=body).status_code == 200
    assert http("POST", RESET).status_code == 200
    assert all(r["consumed_at"] for r in snapshot()[challenges])
    for path, body, code in guards:
        denied = http("POST", f"/api/vault/secrets/{path}/challenge", json=body)
        assert denied.status_code == 409 and denied.get_json()["code"] == code
    with api._vault_engine().begin() as conn:
        delivery, = vs.capture_deliveries(conn, ["VALUE"])
        assert delivery.envelope.ciphertext == "opaque"
        vs.record_deliveries(conn, [delivery.identity], mode="run")
    enroll(http, b"new")
    for path, body, _ in guards:
        assert http("POST", f"/api/vault/secrets/{path}/challenge", json=body).status_code == 200


def test_only_empty_payload_is_accepted(http):
    enroll(http)
    for payload in ({"force": True}, [], False, ""):
        refused(http, "invalid_request", status_code=400, json=payload)
    refused(http, "invalid_request", status_code=400, content=b"not json")
    refused(http, "invalid_request", status_code=400, content=b"null", headers={"Content-Type": "application/json"})
    assert api.reset_vault_passkey(None)["reset"]


def protected_record(root):
    return {"ciphertext": "opaque", "nonce": "nonce", "wrap_meta": {**root, "wrapped_dek": "record", "dek_nonce": "n"}}


@pytest.mark.parametrize("role", ["owner", "member"])
def test_stale_create_cannot_resurrect_or_plant_root_after_reset(http, tmp_path, monkeypatch, role):
    send = vault_member_request(monkeypatch, tmp_path) if role == "member" else http
    _, old = enroll(http)
    assert http("POST", RESET).status_code == 200
    payload = {"name": "STALE", "protection": "protected", "sealed": protected_record(old)}
    before = snapshot()
    response = send("POST", "/api/vault/secrets", json=payload)
    assert response.status_code == 409 and response.get_json()["code"] == "protected_authz_setup_required"
    assert snapshot() == before and not http("GET", "/api/vault/vmk").get_json()["exists"]
    _, new = enroll(http, b"replacement")
    payload["sealed"] = protected_record(new)
    assert send("POST", "/api/vault/secrets", json=payload).status_code == 200


@pytest.mark.parametrize("stale", ["default", "field", "keypair"])
def test_replacement_root_must_match_every_protected_record(http, stale):
    _, old = enroll(http)
    assert http("POST", RESET).status_code == 200
    _, new = enroll(http, b"replacement")
    payload = {"name": "STALE", "protection": "protected", "establishing_vmk": False, "sealed": protected_record(old)}
    if stale == "field":
        payload.update(sealed=protected_record(new), fields=[{"name": "extra", "record": "STALE.extra", "sealed": protected_record(old)}])
    elif stale == "keypair":
        payload.update(kind="keypair", signer_kind="local")
    before = snapshot()
    response = http("POST", "/api/vault/secrets", json=payload)
    assert response.status_code == 409 and response.get_json()["code"] == "vault_already_initialized"
    assert snapshot() == before


def test_service_refuses_member_and_unbound_owner_cannot_reset_over_http(http, monkeypatch):
    enroll(http)
    member = AuthorizationContext(instance_role="member")
    assert api.get_vault_settings(user_context=member)["passkey"]["is_owner"] is False
    with api._vault_engine().begin() as conn, pytest.raises(vs.VaultSecretAccessError):
        vs.reset_vault_passkey(conn, user_context=member)
    monkeypatch.setattr(ui_server, "_is_direct_loopback_connection", lambda: False)
    monkeypatch.setattr(ui_server, "_is_trusted_docker_loopback_request", lambda: False)
    monkeypatch.setattr(ui_server, "_trusted_public_origin_local_request", lambda config: False)
    assert status(http) == {"configured": True, "protected_count": 0, "key_count": 1, "is_owner": False,
                            "can_reset": False, "can_change": False, "can_add": False}
    refused(http, "vault_secret_access_denied", status_code=403)


def test_audit_failure_rolls_back_reset_and_does_not_publish(http, monkeypatch):
    enroll(http)
    candidate(http, b"pending")
    with api._vault_engine().begin() as conn:
        stage(conn, PAST)
    before = snapshot()
    publish = Mock()
    monkeypatch.setattr(api, "_publish_vaults_updated", publish)
    monkeypatch.setattr(vs, "audit", Mock(side_effect=RuntimeError("audit unavailable")))
    with pytest.raises(RuntimeError, match="audit unavailable"):
        api.reset_vault_passkey()
    assert snapshot() == before
    publish.assert_not_called()
