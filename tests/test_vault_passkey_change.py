"""Live-item rotation: empty-Vault reset cannot catch partial swaps or stale cross-tap proofs."""
from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from storage import vault_service as vs, vault_standard_upgrade
from storage.models import (
    state_meta, vault_audit, vault_auth_factors, vault_grants, vault_operation_challenges as challenges,
    vault_requests, vault_secrets,
)
from storage.vault_crypto import Sealed
from tests.ui_server_test_helpers import csrf_headers
from tests.vault_passkey_change_helpers import ORIGIN, PATH, RP, SLOT, PasskeyChange, box, envelope
from tests.vault_record_helpers import vault_member_request
from tests.vault_webauthn_helpers import WebAuthnTestCredential
from vibe import api, ui_server, vault_sandbox_release
from vibe.authorization import AuthorizationContext, http_authorization_policy

PAST = "2000-01-01T00:00:00.000Z"
SETUP = "vault.setup.v1"
HANDLE = "vault.webauthn_user_handle.v1"


def meta(key):
    with api._vault_engine().connect() as conn:
        raw = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == key))
        return json.loads(raw) if raw else None


def rows(table):
    with api._vault_engine().connect() as conn:
        return [dict(row) for row in conn.execute(select(table)).mappings()]


def seed_others(base):
    with api._vault_engine().begin() as conn:
        for name, signer in (("MULTI", None), ("KEY", "local"), ("WALLET", "hd-seed")):
            extra = {**envelope(base), "name": "token", "created_at": PAST, "updated_at": PAST}
            conn.execute(vault_secrets.insert().values(
                id=name, name=name, kind="keypair" if signer else "static", signer_kind=signer, protection="protected",
                tags='["pinned"]', public_meta='{"field_types":{"token":"totp"}}' if not signer else '{}',
                policy='{"always_ask":true}', fields=None if signer else json.dumps([extra]),
                created_at=PAST, updated_at=PAST, **envelope(base, signer or "static"),
            ))
        for name, kind in (("ACCOUNT", "access"), ("KEY", "sign"), ("WALLET", "delete")):
            conn.execute(vault_requests.insert().values(id=name, secret_name=name, request_type=kind, created_at=PAST))
        conn.execute(vault_requests.insert().values(
            id="batch", request_type="access", created_at=PAST,
            delivery=json.dumps({"card": {"grant_options": [{"member_snapshot": ["MULTI", "ACCOUNT"]}]}}),
        ))
        vs.save_vault_settings(conn, {"strict_approvals": True})
        vs.create_secret(conn, name="KEEP", sealed=Sealed("opaque", "nonce", "wrap"), policy={"always_ask": True})
        req = vs.create_access_request(conn, "KEEP")
        option = req["card"]["grant_options"][0]
        vs.create_grant(conn, member_names=option["member_snapshot"], source_selector=option["source_selector"],
                        purpose=option["purpose"], request_id=req["id"], cache_ready=False)
        vs.create_access_request(conn, "KEEP")


@pytest.mark.parametrize("legacy", [False, True])
def test_three_taps_replace_only_root_and_cut_over_pending_protected_work(legacy):
    flow = PasskeyChange(legacy=legacy)
    seed_others(flow.base)
    assert flow.status()["can_change"] and flow.status()["legacy"] is legacy
    before = {row["name"]: row for row in rows(vault_secrets)}
    old_setup, old_handle = meta(SETUP), meta(HANDLE)
    old_factor, = rows(vault_auth_factors)
    grants, requests = rows(vault_grants), rows(vault_requests)
    settings = api.get_vault_settings()["settings"]
    auth = flow.begin()
    assert flow.status()["staged_change_state"] == "pending"
    stage = flow.authorize(auth)
    assert flow.status()["staged_change_state"] == "authorized"
    commit = flow.stage(stage)
    assert flow.status()["staged_change_state"] == "staged"
    assert old_setup == meta(SETUP) and old_handle == meta(HANDLE)
    assert rows(vault_auth_factors) == [old_factor]
    assert rows(vault_secrets) == list(before.values())
    flow.post("/api/vault/authz/factors/webauthn/options", {})
    result = flow.post("commit", commit)
    assert result["changed"] and result["passkey"] == flow.status()
    assert flow.status()["staged_change_state"] is None and not flow.status()["legacy"]
    assert json.loads(result["wrap_meta"]) == flow.replacement and ("root_meta" in flow.replacement) is not legacy
    assert meta(SLOT) is None and meta(HANDLE) == flow.handle
    assert all(r["consumed_at"] for r in rows(challenges))
    new, = rows(vault_auth_factors)
    assert new["id"] != old_factor["id"] and new["credential_id"] == flow.new.credential_id_b64
    assert new["disabled_at"] is None and new["sign_count"] == 2
    setup = meta(SETUP)
    assert setup["factor_id"] == new["id"] and setup["source"] == "setup" and setup["wrap_meta"] == result["wrap_meta"]
    assert len(setup["registration_sha256"]) == 64
    for row in rows(vault_secrets):
        prior = before[row["name"]]
        if row["protection"] == "standard":
            assert row == prior
            continue
        assert row.pop("updated_at") > prior.pop("updated_at")
        after_fields, prior_fields = json.loads(row.pop("fields") or "[]"), json.loads(prior.pop("fields") or "[]")
        for after, old in zip([row, *after_fields], [prior, *prior_fields], strict=True):
            wrap, original = json.loads(after.pop("wrap_meta")), json.loads(old.pop("wrap_meta"))
            assert wrap == {**original, **flow.replacement} and after == old
            # The sandbox compares serialized roots in batch reads. In particular,
            # a legacy root had no user handle before the record-specific keys.
            assert list(wrap) == list(json.loads(envelope(flow.replacement)["wrap_meta"]))
    assert grants and rows(vault_grants) == grants and api.get_vault_settings()["settings"] == settings
    for row in rows(vault_requests):
        if row["id"] in ("ACCOUNT", "KEY", "batch"):
            assert row["status"] == "expired" and row["callback_status"] == "pending"
            assert json.loads(row["delivery"])["decision_reason"] == "request-expired-passkey-rotated"
        else:
            assert row in requests
    event, = [r for r in rows(vault_audit) if r["event"] == "vault-passkey-rotated"]
    assert event["secret_name"] is None and json.loads(event["delivery"]) == {
        "protected_row_count": 4, "updated_field_count": 5, "had_root_meta": not legacy,
        "from_legacy": legacy, "expired_request_count": 3,
    }
    flow.post("commit", commit, 409)


def test_cutover_rejects_stale_edit_tokens_and_old_root_even_with_fresh_tokens():
    """A second unlocked browser can outlive the cutover and submit old-root ciphertext."""
    flow = PasskeyChange()
    old = Sealed(**envelope(flow.base))
    token = rows(vault_secrets)[0]["updated_at"]
    flow.post("commit", flow.stage(flow.authorize(flow.begin())))
    current, = rows(vault_secrets)
    fresh = current["updated_at"]
    assert fresh != token
    with api._vault_engine().begin() as conn:
        with pytest.raises(vs.VaultAlreadyInitializedError):
            vs.rotate_secret(conn, "ACCOUNT", old)
        for field, record in (("value", "ACCOUNT"), ("other", "ACCOUNT.other")):
            with pytest.raises(vs.VaultAlreadyInitializedError):
                vs.update_secret_field(conn, "ACCOUNT", field, old, record=record)
    good = envelope(flow.replacement)
    for primary, extra in ((vars(old), good), (good, vars(old))):
        values = [{"field": "value", "record": "ACCOUNT", "sealed": primary},
                  {"field": "other", "record": "ACCOUNT.other", "sealed": extra}]
        for version, code in ((token, "secret_conflict"), (fresh, "vault_already_initialized")):
            rejected = flow.post("/api/vault/secrets/ACCOUNT/fields", {
                "expected_updated_at": version, "values": values,
            }, 409)
            assert rejected["code"] == code
    assert rows(vault_secrets) == [current]
    assert flow.status()["can_change"]
    with api._vault_engine().begin() as conn:
        vs.update_secret_field(conn, "ACCOUNT", "other", Sealed(**good), record="ACCOUNT.other")
    assert flow.status()["can_change"]


def test_invalid_assertions_or_tag_do_not_burn_the_valid_proof():
    flow = PasskeyChange()
    auth = flow.begin()
    impostor = WebAuthnTestCredential(rp_id=RP, origin=ORIGIN, credential_id=flow.old.credential_id)
    flow.post("authorize", flow.assertion(flow.context, verify=False, credential=impostor), 403)
    flow.post("authorize", {**auth, "challenge_id": "other"}, 409)
    stage = flow.authorize(auth)
    flow.post("authorize", auth, 409)
    flow.post("stage", {**stage, "tag1": "A" * 64}, 400)
    flow.post("stage", {**stage, "rootMetadata": {}}, 400)
    flow.post("stage", {**stage, "registration": {**stage["registration"], "challenge_id": "other"}}, 403)
    for overlay in ({"rp_id": "other"}, {"vault_user_handle": flow.old_user["id"]}, {"copies": flow.base["copies"]},
                    {"copies": flow.replacement["copies"] * 2}, {"record_meta": {}}):
        flow.post("stage", {**stage, "new_wrap_meta": json.dumps({**flow.replacement, **overlay})}, 409)
    commit = flow.stage(stage)
    impostor = WebAuthnTestCredential(rp_id=RP, origin=ORIGIN, credential_id=flow.new.credential_id)
    flow.post("commit", {**commit, **flow.assertion(flow.verify, verify=True, credential=impostor)}, 403)
    flow.post("commit", {**commit, "challenge_id": auth["challenge_id"]}, 409)
    flow.post("commit", {**commit, "tag2": "0" * 64}, 409)
    assert meta(SLOT)["state"] == "staged"
    flow.post("commit", commit)


@pytest.mark.parametrize("legacy", [True, False])
def test_option_a_cannot_add_or_strip_pins(legacy):
    flow = PasskeyChange(legacy=legacy)
    payload = flow.authorize(flow.begin())
    base = flow.replacement.copy()
    if legacy:
        base["root_meta"] = box(b"p")
    else:
        del base["root_meta"]
    flow.post("stage", {**payload, "new_wrap_meta": json.dumps(base)}, 409)
    assert meta(SLOT)["state"] == "authorized"


@pytest.mark.parametrize("target", ["primary", "extra"])
def test_concurrent_conflicting_record_never_stranded(target):
    flow = PasskeyChange()
    commit = flow.stage(flow.authorize(flow.begin()))
    seed_others(flow.base)
    with api._vault_engine().begin() as conn:
        bad = envelope(flow.new.wrap_meta())
        updates = bad if target == "primary" else {"fields": json.dumps([{
            **bad, "name": "token", "created_at": PAST, "updated_at": PAST,
        }])}
        conn.execute(vault_secrets.update().where(vault_secrets.c.name == "MULTI").values(**updates))
    before = rows(vault_secrets)
    assert flow.status()["change_blocked_reason"] == "factor_unavailable"
    flow.post("commit", commit, 409)
    assert rows(vault_secrets) == before and meta(SLOT)["state"] == "staged"


def test_interrupted_stage_restarts_and_late_database_failure_is_whole_old():
    flow = PasskeyChange()
    before = rows(vault_secrets), meta(SETUP), meta(HANDLE)
    stale = flow.stage(flow.authorize(flow.begin()))
    restarted = flow.begin(count=3)
    assert stale["rotation_id"] != restarted["rotation_id"] and flow.status()["staged_change_state"] == "pending"
    assert not flow.post("cancel", {"rotation_id": stale["rotation_id"]})["cancelled"]
    flow.post("commit", stale, 409)
    commit = flow.stage(flow.authorize(restarted))
    with api._vault_engine().begin() as conn:
        conn.execute(text("CREATE TRIGGER fail_rotation BEFORE INSERT ON vault_audit "
                          "WHEN NEW.event='vault-passkey-rotated' BEGIN SELECT RAISE(ABORT,'cutover fail'); END"))
    snapshot = rows(challenges), rows(vault_auth_factors), meta(SLOT)
    with pytest.raises(IntegrityError, match="cutover fail"):
        api.change_vault_passkey("commit", commit, origin=ORIGIN, vault_host="localhost")
    assert (rows(vault_secrets), meta(SETUP), meta(HANDLE)) == before
    assert (rows(challenges), rows(vault_auth_factors), meta(SLOT)) == snapshot
    with api._vault_engine().begin() as conn:
        conn.execute(text("DROP TRIGGER fail_rotation"))
    flow.post("commit", commit)


def test_expired_staged_candidate_is_purged_on_settings_read_without_any_cutover():
    flow = PasskeyChange()
    commit = flow.stage(flow.authorize(flow.begin()))
    state = meta(SLOT)
    with api._vault_engine().begin() as conn:
        conn.execute(state_meta.update().where(state_meta.c.key == SLOT).values(
            value_json=json.dumps({**state, "expires_at": PAST}),
        ))
    assert flow.status()["staged_change_state"] is None and meta(SLOT) is None
    assert all(c["consumed_at"] for c in rows(challenges))
    flow.post("commit", commit, 409)
    assert json.loads(meta(SETUP)["wrap_meta"]) == flow.base


def test_mutual_exclusion_expiry_and_idempotent_cancel():
    flow = PasskeyChange()
    auth = flow.begin()
    assert flow.post("/api/vault/passkey/reset", {}, 409)["code"] == "passkey_change_in_flight"
    response = flow.post("/api/vault/secrets/ACCOUNT/upgrade-protection/challenge", {
        "recipient_public_key": "2J47rXlDfb7Z+ENBgwT0YP8Fx/6B/kqVd6gEy5Nn/2Y=",
    }, 409)
    assert response["code"] == "passkey_change_in_flight"
    with api._vault_engine().begin() as conn:
        conn.execute(state_meta.update().where(state_meta.c.key == SLOT).values(
            value_json=json.dumps({**meta(SLOT), "expires_at": PAST}),
        ))
    flow.post("authorize", auth, 409)
    assert meta(SLOT) is None and flow.status()["staged_change_state"] is None
    flow.authorize(flow.begin())
    assert flow.post("cancel", {})["cancelled"]
    assert not flow.post("cancel", {})["cancelled"] and all(c["consumed_at"] for c in rows(challenges))
    with api._vault_engine().begin() as conn:
        conn.execute(challenges.insert().values(
            id="upgrade", operation=vault_standard_upgrade.COMMIT_OPERATION, challenge_hash="digest", rp_id=RP,
            origin=ORIGIN, created_at=PAST, expires_at="2099-01-01T00:00:00.000Z",
        ))
    assert flow.status()["change_blocked_reason"] == "conversion_in_flight"
    assert flow.post("begin", {}, 409)["code"] == "conversion_in_flight"


@pytest.mark.parametrize("mode", ["missing", "disabled", "wrong_pin", "old_pin"])
def test_unverifiable_legacy_or_unsupported_sandbox_blocks_before_authorization(monkeypatch, mode):
    flow = PasskeyChange(legacy=True)
    if mode.endswith("pin"):
        pins = json.loads((Path(__file__).parent / "fixtures" / "vault-sandbox-legacy-pins.json").read_text())
        pin = next(iter(pins.values())) if mode == "old_pin" else None
        monkeypatch.setattr(vault_sandbox_release, "load_packaged_pin", lambda: pin)
        reason = "sandbox_unsupported"
    else:
        with api._vault_engine().begin() as conn:
            conn.execute(vault_auth_factors.delete() if mode == "missing" else vault_auth_factors.update().values(disabled_at=PAST))
        reason = "legacy_registration_missing" if mode == "missing" else "factor_unavailable"
    assert not flow.status()["can_change"] and flow.status()["change_blocked_reason"] == reason
    assert flow.post("begin", {}, 409)["code"] == reason and meta(SLOT) is None


def test_owner_only_at_policy_http_api_and_storage_boundaries_and_strict_objects(monkeypatch, tmp_path):
    member = vault_member_request(monkeypatch, tmp_path)
    flow = PasskeyChange()
    context = AuthorizationContext(instance_role="member")
    assert "keys" not in api.get_vault_settings(user_context=context)["passkey"]
    kwargs = dict(origin=ORIGIN, vault_host="localhost", user_context=context)
    for action in ("begin", "authorize", "stage", "commit", "cancel", "revoke"):
        assert http_authorization_policy("POST", PATH + action).minimum_role == "owner"
        response = member("POST", PATH + action, json={})
        assert response.status_code == 403 and response.headers.get("Cache-Control") == "no-store"
        with pytest.raises(api.VaultApiError) as denied:
            api.change_vault_passkey(action, {}, **kwargs)
        assert denied.value.status == 403
        with api._vault_engine().begin() as conn, pytest.raises(vs.VaultSecretAccessError):
            vs.change_vault_passkey(conn, action, {}, rp_id=RP, load_binding_key=None, **kwargs)
        for raw in ("null", "[]", "false"):
            response = flow.client.post(PATH + action, content=raw, headers={**flow.headers, "Content-Type": "application/json"})
            assert response.status_code == 400 and response.headers["Cache-Control"] == "no-store"
    assert not meta(SLOT)


class _SingleResidentAuthenticator:
    """Models one platform keychain (e.g. Apple Passwords) enforcing WebAuthn excludeCredentials."""

    def __init__(self) -> None:
        self.by_account: dict[tuple[str, str], WebAuthnTestCredential] = {}
        self.counter = 0

    def credential_ids(self) -> set[str]:
        return {cred.credential_id_b64 for cred in self.by_account.values()}

    def create(self, options: dict) -> tuple[WebAuthnTestCredential, dict]:
        webauthn = options["webauthn"]
        excluded = {entry["id"] for entry in webauthn.get("excludeCredentials") or ()}
        if excluded & self.credential_ids():
            raise RuntimeError("InvalidStateError: authenticator already holds an excluded credential")
        self.counter += 1
        rp_id = webauthn["rp"]["id"]
        user_id = webauthn["user"]["id"]
        cred = WebAuthnTestCredential(rp_id=rp_id, origin=ORIGIN, credential_id=f"cred-{self.counter}".encode())
        # Distinct (rp_id, user_id) stores a new passkey without overwriting the old one.
        self.by_account[(rp_id, user_id)] = cred
        payload = cred.registration_payload(challenge_id=options["challenge_id"], challenge_b64=webauthn["challenge"])
        return cred, payload


def test_same_authenticator_holding_old_key_completes_passkey_change_and_keeps_old_key():
    flow = PasskeyChange()
    auth_device = _SingleResidentAuthenticator()
    auth_device.by_account[(RP, flow.old_user["id"])] = flow.old

    auth_payload = flow.begin()
    auth = flow.post("authorize", auth_payload)
    options = auth["authz_registration_options"]

    # Same authenticator already holding the old key creates the new key cleanly and keeps the old key.
    created, reg_payload = auth_device.create(options)
    assert "excludeCredentials" not in options["webauthn"]
    assert created.credential_id_b64 != flow.old.credential_id_b64
    assert auth_device.by_account[(RP, flow.old_user["id"])] is flow.old
    assert auth_device.by_account[(RP, options["webauthn"]["user"]["id"])] is created

    flow.handle = auth["vault_user_handle"]
    flow.nonce = auth["server_nonce"]
    flow.new = created
    flow.replacement = {**created.wrap_meta(2), "vault_user_handle": flow.handle, "root_meta": box(b"f")}

    # Even without excludeCredentials, /stage still refuses reusing an old credential_id.
    reused_reg = flow.old.registration_payload(
        challenge_id=options["challenge_id"], challenge_b64=options["webauthn"]["challenge"],
    )
    reused_wrap = json.dumps({**flow.old.wrap_meta(2), "vault_user_handle": flow.handle, "root_meta": box(b"f")})
    rejected = flow.post(
        "stage",
        {"rotation_id": flow.rotation_id, "new_wrap_meta": reused_wrap, "tag1": flow.tag(reused_wrap), "registration": reused_reg},
        409,
    )
    assert rejected["code"] == "root_mismatch"

    # Full end-to-end stage + commit succeeds on the new credential while the old key remains on the authenticator.
    raw = json.dumps(flow.replacement)
    commit = flow.stage({"rotation_id": flow.rotation_id, "new_wrap_meta": raw, "tag1": flow.tag(raw), "registration": reg_payload})
    result = flow.post("commit", commit)
    assert result["changed"] is True
    assert auth_device.by_account[(RP, flow.old_user["id"])] is flow.old
    assert rows(vault_auth_factors)[0]["credential_id"] == created.credential_id_b64


def test_registration_names_only_use_the_server_address(monkeypatch):
    config = api.V2Config.default()
    cloud = config.remote_access.vibe_cloud
    monkeypatch.setattr(api.V2Config, "load", lambda: config)
    monkeypatch.delenv("AVIBE_VAULT_TEST_INSTANCE", raising=False)
    client = ui_server.app.test_client()
    headers = csrf_headers(client, base_url="http://localhost:8181")

    def check(url, host, label, *, enabled=True, test=False):
        cloud.enabled, cloud.public_url = enabled, url
        monkeypatch.setattr(ui_server, "_effective_normalized_host", lambda: host)
        before = datetime.now().astimezone().strftime("%Y%m%d")
        resp = client.post("/api/vault/authz/factors/webauthn/options", headers=headers,
                           json={"instance_label": "ignored", "vault_host": "ignored.example"})
        assert resp.status_code == 200
        user = resp.get_json()["webauthn"]["user"]
        handle = base64.b64decode(user["id"])
        tag = hashlib.sha256(b"avibe:vault:webauthn-user-name:v1:" + handle).hexdigest()[:4]
        prefix = "avibe" if test else "avibe-vault"
        days = (before, datetime.now().astimezone().strftime("%Y%m%d"))
        assert user["name"] in {f"{prefix}-{label}-{day}-{tag}" for day in days}
        assert user["displayName"] == ("Avibe Test · " if test else "Avibe Vault · ") + label
        if test:
            assert not user["name"].startswith("avibe-vault")

    check("https://Alex-App.avibe.bot:443/path?q=hidden", "test-app.avibe.bot", "alex-app")
    check("https://test-app.avibe.bot", "localhost", "test-app", test=True)
    check("https://other.avibe.bot", "test-app.avibe.bot", "test-app", enabled=False, test=True)
    check("https://[bad", "office.example", "office")
    for url in ("", "https://localhost.", "https://127.0.0.1", "https://[::1]", "http://other.example",
                "https:///missing", "https://user:pass@host.example", "https://bad host", "https://abc:bad"):
        check(url, "localhost", "local")
    for host in ("", "::1", "192.0.2.1", "name@example.com"):
        check("", host, "local")


def test_pre_label_rotation_rejects_repeated_tags_without_consuming_authorization(monkeypatch):
    flow = PasskeyChange()
    payload = flow.begin()
    state = meta(SLOT)
    state.pop("instance_label", None)
    with api._vault_engine().begin() as conn:
        conn.execute(state_meta.update().where(state_meta.c.key == SLOT).values(value_json=json.dumps(state)))
    with monkeypatch.context() as patch:
        patch.setattr(vs, "_webauthn_name_tag", lambda _: "face")
        assert flow.post("authorize", payload, 400)["code"] == "invalid_request"
    assert meta(SLOT) == state
    user = flow.post("authorize", payload)["authz_registration_options"]["webauthn"]["user"]
    assert user["displayName"].endswith(" · local")


def test_first_passkey_creation_options_unchanged():
    client = ui_server.app.test_client()
    headers = csrf_headers(client, base_url="http://localhost:8181")
    resp = client.post("/api/vault/authz/factors/webauthn/options", headers=headers, json={})
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["requires_existing_factor"] is False
    assert set(body["webauthn"]) == {"rp", "user", "challenge", "pubKeyCredParams", "authenticatorSelection", "extensions"}
    assert "excludeCredentials" not in body["webauthn"]
