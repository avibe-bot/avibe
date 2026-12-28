"""Owner custody: a second copy must survive, never just a second auth-only registration."""
from __future__ import annotations

import hashlib
import hmac
import json
import shutil
import sqlite3
from itertools import product
from time import perf_counter
from uuid import UUID

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from storage import vault_service as vs, vault_setup, vault_webauthn
from storage.models import state_meta, vault_audit, vault_auth_factors, vault_requests, vault_secrets
from tests.test_vault_passkey_change import PAST, SETUP, meta, rows
from tests.vault_passkey_change_helpers import ORIGIN, RP, PasskeyChange, b64, box, canonical, envelope
from tests.vault_webauthn_helpers import WebAuthnTestCredential
from vibe import api
from vibe.authorization import AuthorizationContext, invocation_authority

APPLE = UUID("fbfc3007-154e-4ecc-8c0b-6e020557d7bd")
MANAGED = UUID("dd4ec289-e01d-41c9-bb89-70fa845d4bf2")
ONE_PASSWORD = UUID("bada5566-a7aa-401f-bd96-45619a55120d")
UNKNOWN = UUID(int=0)


def digest(items):
    return hashlib.sha256(canonical(sorted(items, key=lambda r: r["record_key"]))).hexdigest()


def snapshot():
    return (rows(vault_secrets), rows(vault_auth_factors),
            [r for r in rows(state_meta) if r["key"] == SETUP], rows(vault_requests), rows(vault_audit))


def records():
    result = {}
    for row in rows(vault_secrets):
        if row["protection"] != "protected":
            continue
        for field in [None, *json.loads(row["fields"] or "[]")]:
            record = field or row
            key = row["id"] + ":" + (field["name"] if field else "")
            result[key] = (record["ciphertext"], record["nonce"], json.loads(record["wrap_meta"]))
    return result


def populate(flow, count):
    with api._vault_engine().begin() as conn:
        if not count:
            conn.execute(vault_secrets.delete())
            return
        extra = {**envelope(flow.base), "name": "other", "created_at": PAST, "updated_at": PAST}
        if count > 1:
            conn.execute(vault_secrets.insert(), [
                dict(id=f"id{i}", name=f"ROW{i}", kind="static", protection="protected", created_at=PAST,
                     updated_at=PAST, fields=json.dumps([extra]) if i % 2 else None, **envelope(flow.base))
                for i in range(1, count)
            ])


class Custody(PasskeyChange):
    def start(self, mode, target=None, *, wrong=None):
        self.mode = mode
        start = self.post("begin", {"mode": mode, **({"target_factor_id": target} if target else {})})
        assert start["mode"] == mode and json.loads(start["wrap_meta"]) == self.base
        self.rotation_id = start["rotation_id"]
        context = start["context"]
        assert len(context["factors"]) == 1
        if target:
            assert start["target_factor_id"] == target != start["authorizing_factor_id"]
        if wrong:
            self.post("authorize", self.assertion(context, verify=False, credential=wrong, count=9), 403)
        auth = self.post("authorize", self.assertion(context, verify=False, count=len(self.base["copies"]) + 1))
        self.handle, self.nonce = auth["vault_user_handle"], auth["server_nonce"]
        self.options = auth["authz_registration_options"]
        web = self.options["webauthn"]
        assert web["user"]["id"] == self.handle != self.old_user["id"]
        retained = mode == "add" or len(self.base["copies"]) == 2
        assert web.get("excludeCredentials", []) == ([{"type": "public-key", "id": self.old.credential_id_b64}] if retained else [])
        if mode == "add":
            assert "records" not in auth
        else:
            headers = auth["records"]
            assert [h["record_key"] for h in headers] == sorted(records())
            assert all(set(h) == {"name", "field", "record_key", "record_meta", "wrapped_dek", "dek_nonce"} for h in headers)
            self.wraps = [{"record_key": h["record_key"], "name": h["name"], "field": h["field"],
                           "dek_nonce": b64((i + 1).to_bytes(12, "big")), "wrapped_dek": b64((i + 1).to_bytes(48, "big"))}
                          for i, h in enumerate(reversed(headers))]
            self.digest = digest(self.wraps)
        return start

    def candidate(self, provider=ONE_PASSWORD, *, revoke=False):
        adding = self.mode == "add"
        old = self.base["copies"]
        salt = old[0]["prf_salt"] if adding or len(old) == 2 else b64(b"s" * 32)
        copies = []
        if adding:
            copies.append(old[0])
        elif len(old) == 2:
            copies.append({**self.old.wrap_meta(4)["copies"][0], "prf_salt": salt})
        if not revoke:
            copies.append({**self.new.wrap_meta(3 if adding else 5)["copies"][0], "prf_salt": salt})
        self.replacement = {**self.base, "copies": copies, "root_meta": box(b"y" if adding else b"z")}
        if len(old) == 1 and not adding:
            self.replacement["vault_user_handle"] = self.handle
        payload = {"rotation_id": self.rotation_id, "new_wrap_meta": json.dumps(self.replacement)}
        if not adding:
            payload["rewrapped_records"] = self.wraps
        if revoke:
            return {**payload, "rewrapped_digest": self.digest}
        registration = self.new.registration_payload(challenge_id=self.options["challenge_id"], aaguid=provider.bytes,
                                                      challenge_b64=self.options["webauthn"]["challenge"])
        return {**payload, "registration": registration, "tag1": self.proof()}

    def proof(self):
        if self.mode == "add":
            return self.tag(json.dumps(self.replacement))
        key = HKDF(algorithm=hashes.SHA256(), length=32, salt=b"", info=b"avibe:vault:passkey-rotate-proof-key:v1").derive(b"x" * 32)
        return hmac.digest(key, canonical({"domain": "avibe:vault:passkey-rotate-proof:v2", "mode": "replace",
                                          "rotationId": self.rotation_id, "serverNonce": self.nonce,
                                          "newWrapMeta": self.replacement, "rewrappedDigest": self.digest}), "sha256").hex()

    def verify_candidate(self, payload):
        staged = self.post("stage", payload)
        assert json.loads(staged["staged_new_wrap_meta"]) == self.replacement
        sample = staged["sample_record"]
        if not records():
            assert sample is None
        elif self.mode == "add":
            assert vault_setup.base_wrap_meta(sample["wrap_meta"]) == self.base
        elif self.mode == "replace":
            header = next(r for r in self.wraps if r["name"] == sample["name"] and r["field"] is None)
            wrap = json.loads(sample["wrap_meta"])
            assert wrap["wrapped_dek"] == header["wrapped_dek"] and wrap["dek_nonce"] == header["dek_nonce"]
        self.verify = staged["verify_context"]
        assert self.verify["factor"]["credentialId"] == self.new.credential_id_b64
        return {**self.assertion(self.verify, verify=True), "tag2": self.proof()}

    def add(self, provider=ONE_PASSWORD):
        self.start("add")
        result = self.post("commit", self.verify_candidate(self.candidate(provider)))
        self.base = self.replacement
        return result["passkey"]["keys"]


@pytest.mark.parametrize("size", [0, 2])
def test_add_preserves_old_copy_and_database_alone_restores_both(tmp_path, size):
    flow = Custody(aaguid=APPLE.bytes)
    populate(flow, size)
    original = flow.base["copies"][0].copy()
    first, second = flow.add()
    assert [first["provider_id"], second["provider_id"]] == ["apple_passwords", "1password"]
    assert second["last_verified_at"] and flow.base["copies"][0] == original
    assert flow.base["vault_user_handle"] == flow.old_user["id"] != flow.handle
    assert flow.status()["key_count"] == 2 and not flow.status()["can_add"]
    assert flow.post("begin", {"mode": "add"}, 409)["code"] == "max_keys"
    flow.post("begin", {"mode": "replace"}, 409)
    assert any(r["event"] == "vault-passkey-added" for r in rows(vault_audit))
    engine = api._vault_engine()
    with engine.connect() as conn:
        assert conn.exec_driver_sql("pragma wal_checkpoint(truncate)").first()[0] == 0
    copy = tmp_path / "standalone" / "copy.db"
    copy.parent.mkdir()
    shutil.copyfile(engine.url.database, copy)
    with sqlite3.connect(f"file:{copy}?immutable=1", uri=True) as db:
        assert set(db.execute("select id, provider_id from vault_auth_factors")) == {(k["id"], k["provider_id"]) for k in (first, second)}
        setup = json.loads(db.execute("select value_json from state_meta where key='vault.setup.v1'").fetchone()[0])
        assert json.loads(setup["wrap_meta"]) == flow.base
        saved = db.execute("select wrap_meta from vault_secrets").fetchall()
        assert len(saved) == size and all(json.loads(r[0])["copies"] == flow.base["copies"] for r in saved)
    assert list(copy.parent.iterdir()) == [copy]


@pytest.mark.parametrize("existing,new,error", [(APPLE, MANAGED, "passkey_same_store_apple"),
                                                 (ONE_PASSWORD, ONE_PASSWORD, "passkey_same_store")])
def test_attested_store_not_caller_provider_controls_independence(existing, new, error):
    flow = Custody(aaguid=existing.bytes)
    flow.start("add")
    assert flow.post("stage", flow.candidate(new), 409)["code"] == error
    assert flow.post("stage", {**flow.candidate(new), "confirm_legacy_not_apple": True}, 409)["code"] == error
    keys = flow.post("commit", flow.verify_candidate(flow.candidate(UNKNOWN)))["passkey"]["keys"]
    assert keys[1]["provider_id"] == "unknown" and keys[1]["independence"] == "unverified"
    flow.base = flow.replacement
    flow.new = WebAuthnTestCredential(rp_id=RP, origin=ORIGIN, credential_id=b"third")
    flow.start("replace", keys[1]["id"])
    assert flow.post("stage", flow.candidate(new), 409)["code"] == error


def test_first_setup_persists_registered_store_handle_and_verification_time():
    flow = Custody(aaguid=MANAGED.bytes)
    first, = rows(vault_auth_factors)
    assert first["aaguid"] == str(MANAGED) and first["provider_id"] == "apple_passwords"
    assert first["user_handle"] == flow.old_user["id"] and first["last_verified_at"] == first["created_at"]


@pytest.mark.parametrize("mode", ["add", "replace"])
def test_legacy_survivor_requires_explicit_confirmation_before_adding_apple(mode):
    flow = Custody()
    with api._vault_engine().begin() as conn:
        conn.execute(vault_auth_factors.update().values(aaguid=None, provider_id=None, user_handle=None))
    if mode == "replace":
        _, target = flow.add()
        flow.new = WebAuthnTestCredential(rp_id=RP, origin=ORIGIN, credential_id=b"third")
        assert flow.start(mode, target["id"])["surviving_provider_id"] is None
    else:
        assert flow.start(mode)["existing_provider_id"] is None
    payload = flow.candidate(APPLE)
    for invalid in (1, "true", None):
        flow.post("stage", {**payload, "confirm_legacy_not_apple": invalid}, 400)
    for extra in ({}, {"confirm_legacy_not_apple": False}):
        assert flow.post("stage", {**payload, **extra}, 409)["code"] == "passkey_legacy_apple_unconfirmed"
    commit = flow.verify_candidate({**payload, "confirm_legacy_not_apple": True})
    keys = flow.post("commit", commit)["passkey"]["keys"]
    assert [key["provider_id"] for key in keys] == [None, "apple_passwords"]


def test_root_shape_and_exact_original_copy_are_enforced():
    flow = Custody()
    flow.start("add")
    payload = flow.candidate()
    a, b = flow.replacement["copies"]
    for pair in ([a, b, b], [a, {**b, "nonce": a["nonce"]}], [a, {**b, "prf_salt": b64(b"q" * 32)}], [a, a]):
        bad = {**flow.replacement, "copies": pair}
        with pytest.raises(vault_setup.SetupMetadataError):
            vault_setup.base_wrap_meta(bad)
        flow.post("stage", {**payload, "new_wrap_meta": json.dumps(bad)}, 409)
    for pair in ([b, a], [{**a, "wrapped": b64(b"f" * 48)}, b]):
        flow.post("stage", {**payload, "new_wrap_meta": json.dumps({**flow.replacement, "copies": pair})}, 409)


@pytest.mark.parametrize("operation", ["replace", "revoke"])
def test_all_headers_atomic_at_scale_and_rollback_after_nine_writes(operation):
    flow = Custody(aaguid=APPLE.bytes)
    first, second = flow.add()
    lost, flow.old = flow.old, flow.new
    flow.old_user = {"id": flow.handle}
    flow.new = WebAuthnTestCredential(rp_id=RP, origin=ORIGIN, credential_id=b"third")
    revoke = operation == "revoke"
    action = "revoke" if revoke else "commit"
    populate(flow, 19)
    with api._vault_engine().begin() as conn:
        conn.execute(vault_requests.insert().values(id="pending", secret_name="ACCOUNT", request_type="access", created_at=PAST))
    flow.start("replace", first["id"], wrong=lost)
    candidate = flow.candidate(APPLE, revoke=revoke)
    attempted = "revoke" if revoke else "stage"
    one = flow.wraps[0]
    for bad in [flow.wraps[1:], flow.wraps + [one], [one, *flow.wraps[:-1]],
                *[[{**one, **delta}, *flow.wraps[1:]] for delta in (
                    {"wrapped_dek": "?"}, {"dek_nonce": b64(b"d" * 12)}, {"name": "OTHER"}, {"field": "bad-label"},
                    {"dek_nonce": flow.wraps[1]["dek_nonce"]}, {"ciphertext": "forbidden"})]]:
        invalid = {**candidate, "rewrapped_records": bad}
        if revoke:
            invalid["rewrapped_digest"] = digest(bad)
        assert flow.post(attempted, invalid, 409)["code"] == "invalid_rewrapped_records"
    if revoke:
        assert flow.post(action, {**candidate, "rewrapped_digest": "f" * 64}, 409)["code"] == "proof_mismatch"
    final = candidate if revoke else flow.verify_candidate(candidate)
    before = snapshot()
    with api._vault_engine().begin() as conn:
        conn.execute(text("CREATE TABLE writes (id TEXT)"))
        conn.execute(text("CREATE TRIGGER fail_tenth BEFORE UPDATE OF wrap_meta ON vault_secrets BEGIN "
                          "SELECT CASE WHEN (SELECT count(*) FROM writes)=9 THEN RAISE(ABORT,'after nine') END; "
                          "INSERT INTO writes VALUES (new.id); END"))
    started = perf_counter()
    with pytest.raises(IntegrityError, match="after nine"):
        api.change_vault_passkey(action, final, origin=ORIGIN, vault_host="localhost")
    print(f"{operation} rollback 19 rows: {perf_counter() - started:.3f}s")
    assert snapshot() == before and len(before[0]) == 19
    with api._vault_engine().begin() as conn:
        conn.execute(text("DROP TRIGGER fail_tenth"))
        conn.execute(vault_secrets.delete().where(vault_secrets.c.name != "ACCOUNT"))
    populate(flow, 300)
    assert flow.post(action, final, 409)["code"] == "state_changed"
    before = records()
    started = perf_counter()
    flow.start("replace", first["id"])
    payload = flow.candidate(APPLE, revoke=revoke)
    done = flow.post(action, payload if revoke else flow.verify_candidate(payload))
    print(f"{operation} 300 rows / {len(before)} headers: {perf_counter() - started:.3f}s")
    assert done["passkey"]["key_count"] == (1 if revoke else 2)
    assert {k["id"] for k in done["passkey"]["keys"]} & {first["id"], second["id"]} == {second["id"]}
    assert json.loads(meta(SETUP)["wrap_meta"]) == flow.replacement
    assert rows(vault_requests)[0]["status"] == "expired"
    assert any(r["event"] == f"vault-passkey-{operation}d" for r in rows(vault_audit))
    after = records()
    assert after.keys() == before.keys() and len(after) == len(flow.wraps) == 450
    for item in flow.wraps:
        key = item["record_key"]
        assert after[key][:2] == before[key][:2]
        assert after[key][2] == {**before[key][2], **flow.replacement,
                                 "wrapped_dek": item["wrapped_dek"], "dek_nonce": item["dek_nonce"]}


@pytest.mark.parametrize("revoke", [False, True], ids=["replace", "revoke"])
def test_stale_unlocked_tab_cannot_write_after_vmk_renewal_even_with_current_edit_token(revoke):
    flow = Custody()
    _, target = flow.add()
    stale = envelope(flow.base)
    flow.new = WebAuthnTestCredential(rp_id=RP, origin=ORIGIN, credential_id=b"fresh")
    flow.start("replace", target["id"])
    payload = flow.candidate(revoke=revoke)
    if revoke:
        flow.post("revoke", payload)
    else:
        commit = flow.verify_candidate(payload)
        surviving_tap = flow.assertion(flow.verify, verify=True, credential=flow.old, count=7)
        surviving_tap["assertion"]["response"]["userHandle"] = flow.old_user["id"]
        assert flow.post("commit", {**commit, **surviving_tap}, 403)["code"] == "authz_invalid"
        flow.post("commit", commit)

    current, = rows(vault_secrets)
    create = {"name": "STALE", "protection": "protected", "sealed": stale}
    edit = {"expected_updated_at": current["updated_at"],
            "values": [{"field": "value", "record": "ACCOUNT", "sealed": stale}]}
    for path, request in (("/api/vault/secrets", create), ("/api/vault/secrets/ACCOUNT/fields", edit)):
        assert flow.post(path, request, 409)["code"] == "vault_already_initialized"
    assert rows(vault_secrets) == [current]
    flow.post("/api/vault/secrets", {**create, "sealed": envelope(flow.replacement)})


@pytest.mark.parametrize("size", [0, 1])
def test_explicit_single_replace_cannot_downgrade_to_v1(size):
    flow = Custody()
    populate(flow, size)
    flow.start("replace")
    # No key stays, so Apple needs no exception even though surviving_provider_id is null.
    payload = flow.candidate(APPLE)
    flow.post("stage", {k: v for k, v in payload.items() if k != "rewrapped_records"}, 409)
    final = flow.verify_candidate(payload)
    flow.post("commit", {**final, "tag2": "0" * 64}, 409)
    result = flow.post("commit", final)
    assert result["passkey"]["key_count"] == 1 and rows(vault_auth_factors)[0]["user_handle"] == flow.handle


def test_legacy_timestamp_private_verified_counts_and_bounded_surface_enum():
    flow = Custody()
    assert flow.status()["single_key_notice_dismissed"] is True
    with api._vault_engine().begin() as conn:
        conn.execute(state_meta.delete().where(state_meta.c.key == "vault.settings.v1"))
        conn.execute(vault_auth_factors.update().values(aaguid=None, provider_id=None, status=None,
                                                         last_verified_at=None, created_at=PAST))
    assert flow.status()["single_key_notice_dismissed"] is False
    key, = flow.status()["keys"]
    assert key == {"id": key["id"], "provider_id": None, "independence": "unverified", "created_at": PAST,
                   "last_verified_at": None, "status": "active", "verified_device_count": 0,
                   "verified_browser_count": 0, "is_legacy": True}
    verified = "/api/vault/passkey/verified"
    drifted = "/api/vault/passkey/drifted"
    factor = {"factor_id": key["id"]}
    first = {**factor, "device_class": "macos", "browser_family": "chrome", "source_surface": "web", "probe_fp": "a" * 64}
    for k in ("device_class", "browser_family", "source_surface", "probe_fp", "user_agent"):
        flow.post(verified, {**first, k: "Mozilla/5.0"}, 400)
    flow.post(drifted, first, 400)
    assert flow.post(drifted, factor)["key"]["status"] == "drifted"
    for payload in (first, first, {**first, "device_class": "ios", "browser_family": "safari"}):
        flow.post(verified, payload)
    current, = flow.status()["keys"]
    assert current["last_verified_at"] and current["status"] == "active"
    assert current["verified_browser_count"] == current["verified_device_count"] == 2
    assert len(json.loads(rows(vault_auth_factors)[0]["verified_surfaces_json"])) == 2
    with api._vault_engine().begin() as conn:
        for device, browser in product(("ios", "macos", "windows", "linux", "android", "other"),
                                       ("safari", "chrome", "other", "firefox", "ios_app", "edge")):
            vs.record_passkey_status(conn, "verified", {**first, "device_class": device, "browser_family": browser})
    row, = rows(vault_auth_factors)
    surfaces = json.loads(row["verified_surfaces_json"])
    assert len(surfaces) == len({canonical(s) for s in surfaces}) == 32
    assert all(set(s) == {"device_class", "source_surface", "browser_family"} for s in surfaces)
    assert row["probe_fp"] == "a" * 64 and "Mozilla" not in str(row)
    patch = {"single_key_notice_dismissed": True}
    assert flow.client.patch("/api/vault/settings", headers=flow.headers, json=patch).status_code == 200
    assert flow.status()["single_key_notice_dismissed"] and meta("vault.settings.v1") == patch
    assert flow.client.patch("/api/vault/settings", headers=flow.headers,
                             json={"single_key_notice_dismissed": 1}).status_code == 409


@pytest.mark.parametrize("role", ["member", "editor", "viewer", "agent", "guest"])
def test_no_nonowner_can_read_custody_details_or_mutate_even_with_owner_session_flag(role):
    flow = Custody()
    ctx = AuthorizationContext(instance_role=role)
    if role == "member":
        assert ctx.can_manage_instance
        assert api.get_vault_settings(user_context=ctx, owner_session_ok=True)["passkey"] == {
            "configured": True, "protected_count": 1, "key_count": 1, "is_owner": False,
            "can_add": False, "can_reset": False, "can_change": False}
    else:
        with pytest.raises(api.VaultApiError) as denied:
            api.get_vault_settings(user_context=ctx, owner_session_ok=True)
        assert denied.value.status == 403
    for action in ("begin", "authorize", "stage", "commit", "revoke", "cancel", "verified", "drifted", "reset", "notice"):
        with pytest.raises(api.VaultApiError) as denied:
            if action == "notice":
                api.save_vault_settings({"single_key_notice_dismissed": True}, user_context=ctx)
            elif action == "reset":
                api.reset_vault_passkey({}, user_context=ctx)
            elif action in ("verified", "drifted"):
                api.record_vault_passkey_status(action, {"factor_id": flow.status()["keys"][0]["id"]}, user_context=ctx)
            else:
                api.change_vault_passkey(action, {}, origin=ORIGIN, vault_host="localhost", user_context=ctx)
        assert denied.value.status == 403


@pytest.mark.parametrize("aaguid,provider", [
    ("d548826e-79b4-db40-a3d8-11116f7e8349", "bitwarden"), ("531126d6-e717-415c-9320-3d9aa6981239", "dashlane"),
    ("50726f74-6f6e-5061-7373-50726f746f6e", "proton_pass"), ("fdb141b2-5d84-443e-8a35-4698c205a502", "keepassxc"),
    ("ea9b8d66-4d01-1d21-3ce4-b6b48cb575d4", "google_password_manager"), ("adce0002-35bc-c60a-648b-0b25f1f05503", "chrome_mac"),
    ("44239731-2b6f-4229-8ef1-a478f71f6e58", "unknown"),
])
def test_closed_provider_vectors_and_hardware_exception(aaguid, provider):
    def classify(backup, transports):
        reg = vault_webauthn.VerifiedRegistration("id", "key", -7, 1, aaguid, backup)
        return vault_webauthn.passkey_provider(reg, transports)

    assert classify(True, ["usb"]) == classify(False, ["internal", "usb"]) == provider
    assert classify(False, ["nfc"]) == ("security_key" if provider == "unknown" else provider)


def test_rotation_response_uses_checked_owner_not_ambient_principal():
    flow = Custody()
    flow.start("add")
    final = flow.verify_candidate(flow.candidate())
    with invocation_authority(AuthorizationContext(instance_role="viewer", is_remote=True)):
        for action, payload in (("commit", final), ("cancel", {})):
            result = api.change_vault_passkey(action, payload, origin=ORIGIN, vault_host="localhost",
                                               user_context=AuthorizationContext(instance_role="owner"))
            assert len(result["passkey"]["keys"]) == 2


def test_staged_headers_bound_to_signed_digest_and_original_snapshot():
    flow = Custody()
    flow.start("replace")
    final = flow.verify_candidate(flow.candidate())
    before = snapshot()
    slot = "vault.passkey_change_staged.v1"
    state = meta(slot)
    assert state["factors"] == []  # old one-factor commit must fail its exact factor-list check
    state["rewrapped_records"][0]["wrapped_dek"] = b64(b"f" * 48)
    with api._vault_engine().begin() as conn:
        conn.execute(state_meta.update().where(state_meta.c.key == slot).values(value_json=json.dumps(state)))
    assert flow.post("commit", final, 409)["code"] == "proof_mismatch"
    assert snapshot() == before
    with api._vault_engine().begin() as conn:
        altered = json.loads(before[0][0]["wrap_meta"])
        altered["wrapped_dek"] = b64(b"g" * 48)
        conn.execute(vault_secrets.update().values(wrap_meta=json.dumps(altered)))
    assert flow.post("commit", final, 409)["code"] == "state_changed"
