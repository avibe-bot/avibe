"""AUTH-SETUP-961. Synthetic management client for the public recovery protocol.

The old setup and rotation tests never sign the same paper proof across a change
of Passkey. Recompute contexts and challenges here without the service codecs.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from sqlalchemy import select

from storage import vault_recovery, vault_service as vs
from storage.models import (
    state_meta, vault_audit, vault_auth_factors, vault_operation_challenges, vault_requests, vault_secrets,
)
from tests.test_vault_passkey_change import HANDLE, PAST, SETUP, meta, rows, seed_others
from tests.ui_server_test_helpers import csrf_headers
from tests.vault_passkey_change_helpers import ORIGIN, RP, SLOT, PasskeyChange, b64, box, canonical, envelope, registration
from tests.vault_record_helpers import vault_member_request
from tests.vault_webauthn_helpers import WebAuthnTestCredential
from vibe import api, ui_server, vault_sandbox_release
from vibe.authorization import http_authorization_policy

TAG = "1a" * 32
RECOVER = "passkey/recover"
PATHS = [f"/api/vault/{flow}/{step}" for flow in ("setup", "recovery", RECOVER)
         for step in ("begin", "stage", "commit", "cancel")] + ["/api/vault/passkey/recover/authorize"]


def enable(monkeypatch):
    monkeypatch.setattr(vault_sandbox_release, "RECOVERY_PIN_IDS", frozenset({vault_sandbox_release.current_support().pin_id}))


def credential(label):
    return WebAuthnTestCredential(rp_id=RP, origin=ORIGIN, credential_id=label)


def digest(obj):
    return hashlib.sha256(canonical(obj)).hexdigest()


def paper():
    signer = Ed25519PrivateKey.generate()
    return signer, {
        "v": 1, "kdf": "recovery-hkdf-sha256", "copy_id": secrets.token_urlsafe(16), "scope_id": secrets.token_urlsafe(16),
        "auth_public_key": b64(signer.public_key().public_bytes_raw()), "salt": b64(secrets.token_bytes(32)),
        "nonce": b64(secrets.token_bytes(12)), "wrapped": b64(secrets.token_bytes(48)),
    }


def signed(context, domain):
    unsigned = dict(context)
    sig = unsigned.pop("daemonSignature")
    key, = api.get_vault_sandbox_root_metadata()["root_metadata"]["daemon"]["verificationKeys"]
    assert sig["alg"] == "ed25519" and sig["keyId"] == key["keyId"]
    Ed25519PublicKey.from_public_bytes(base64.b64decode(key["publicKey"])).verify(
        base64.b64decode(sig["value"]), f"avibe:vault:{domain}-context:v1\n".encode() + canonical(unsigned),
    )
    return unsigned


def proof(signer, ctx):
    body = {k: ctx[k] for k in ("tx_id", "nonce", "purpose", "copy_id", "auth_public_key", "expires_at")}
    body.update(old_root_sha256=ctx.get("old_root_sha256"),
                candidate_root_sha256=ctx.get("candidate_root_sha256", ctx.get("new_root_sha256")))
    return b64(signer.sign(b"avibe:vault:recovery-proof:v1\n" + canonical(body)))


def assertion(cred, challenge_id, ctx, handle, count):
    domain = f"avibe:vault:{ctx['purpose'].removeprefix('vault-')}:v1\n".encode()
    return cred.assertion_authz(challenge_id=challenge_id, factor_id="unused", sign_count=count, user_handle=handle,
                                challenge_b64=b64(hashlib.sha256(domain + canonical(ctx)).digest()))["assertion"]


class Recovery:
    def __init__(self):
        self.client = ui_server.app.test_client()
        self.headers = csrf_headers(self.client, base_url="http://localhost:8181")
        self.cred = credential(b"first")
        self.signer, self.copy = paper()

    def step(self, path, body, status=200):
        response = self.client.post("/api/vault/" + path, json=body, headers=self.headers)
        assert response.headers["Cache-Control"] == "no-store"
        assert response.status_code == status, response.get_json()
        return response.get_json()

    @property
    def sheet_id(self):
        return base64.urlsafe_b64decode(self.copy["copy_id"] + "==")[:4].hex().upper()

    def setup(self):
        start = self.step("setup/begin", {})
        self.base = {**self.cred.wrap_meta(), "vault_user_handle": start["vault_user_handle"],
                     "recovery": self.copy, "root_meta": box(b"s")}
        reg = registration(self.cred, start["authz_registration_options"])
        stage = {"tx_id": start["tx_id"], "registration": reg, "new_wrap_meta": json.dumps(self.base)}
        staged = self.step("setup/stage", stage)
        assert not rows(vault_auth_factors) and meta(SETUP) is None and staged["sample_record"] is None
        ctx = signed(staged["commit_context"], "setup-commit")
        assert ctx == {"purpose": "vault-setup-commit", "tx_id": start["tx_id"], "nonce": ctx["nonce"],
                       "registration_sha256": digest(reg), "candidate_root_sha256": digest(self.base),
                       "copy_id": self.copy["copy_id"], "auth_public_key": self.copy["auth_public_key"],
                       "expires_at": start["expires_at"]}
        return self.commit_payload(staged, ctx, self.cred, self.signer, self.base, 2)

    def commit_payload(self, staged, ctx, cred, signer, base, count):
        payload = {"tx_id": staged["tx_id"], "challenge_id": staged["challenge_id"],
                   "assertion": assertion(cred, staged["challenge_id"], ctx, base["vault_user_handle"], count)}
        if signer:
            payload["recovery_signature"] = proof(signer, ctx)
        if ctx["purpose"] != "vault-setup-commit":
            payload["tag2"] = TAG
        return payload

    def edit(self, action):
        start = self.step("recovery/begin", {"action_kind": action})
        old = json.loads(start["wrap_meta"])
        assert bool(start["sample_record"]) == bool(start["protected_count"])
        assert timedelta(minutes=14) < datetime.fromisoformat(start["expires_at"]) - datetime.now(timezone.utc) <= timedelta(minutes=15)
        self.signer, self.copy = paper()
        self.base = {**old, "recovery": self.copy, "root_meta": box(b"n" if action == "enroll" else b"r")}
        stage = {"tx_id": start["tx_id"], "new_wrap_meta": json.dumps(self.base), "tag1": TAG}
        staged = self.step("recovery/stage", stage)
        ctx = signed(staged["commit_context"], "recovery")
        assert ctx == {"purpose": "vault-recovery-" + action, "tx_id": start["tx_id"], "nonce": ctx["nonce"],
                       "old_root_sha256": digest(old), "new_root_sha256": digest(self.base),
                       "copy_id": self.copy["copy_id"], "auth_public_key": self.copy["auth_public_key"],
                       "expires_at": start["expires_at"]}
        return self.commit_payload(staged, ctx, self.cred, self.signer, self.base, rows(vault_auth_factors)[0]["sign_count"] + 1)

    def authorize(self):
        start = self.step(RECOVER + "/begin", {})
        assert start["old_credential_ids"] == sorted(r["credential_id"] for r in rows(vault_auth_factors))
        ctx = signed(start["context"], "passkey-recover")
        assert ctx == {"purpose": "vault-passkey-recover-authorize", "tx_id": start["tx_id"], "nonce": ctx["nonce"],
                       "old_root_sha256": digest(self.base), "challenge_id": ctx["challenge_id"], "rp_id": RP,
                       "origin": ORIGIN, "vault_host": "localhost", "copy_id": self.copy["copy_id"],
                       "auth_public_key": self.copy["auth_public_key"], "expires_at": start["expires_at"]}
        return {"tx_id": ctx["tx_id"], "challenge_id": ctx["challenge_id"], "recovery_signature": b64(self.signer.sign(
            b"avibe:vault:passkey-recover-authorize:v1\n" + canonical(ctx)))}

    def change_passkey(self, label):
        change = PasskeyChange(existing=(self.cred, self.base))
        change.new = credential(label)
        stage = change.authorize(change.begin(count=rows(vault_auth_factors)[0]["sign_count"] + 1))
        for copy in (None, paper()[1]):
            invalid = dict(change.replacement)
            if copy is None:
                del invalid["recovery"]
            else:
                invalid["recovery"] = copy
            change.post("stage", {**stage, "new_wrap_meta": json.dumps(invalid)}, 409)
        result = change.post("commit", change.stage(stage))
        self.base, self.cred = json.loads(result["wrap_meta"]), change.new
        assert self.base["recovery"] == self.copy
        assert meta(SETUP)["registration_sha256"] == digest(stage["registration"])

    def replace(self, label):
        auth = self.authorize()
        self.step(RECOVER + "/authorize", {**auth, "recovery_signature": b64(bytes(64))}, 403)
        options = self.step(RECOVER + "/authorize", auth)
        self.step(RECOVER + "/authorize", auth, 409)
        reg_options = options["authz_registration_options"]
        assert "excludeCredentials" not in reg_options["webauthn"]
        handle = options["vault_user_handle"]
        assert handle == reg_options["webauthn"]["user"]["id"] != self.base["vault_user_handle"]
        new = credential(label)
        candidate = {**new.wrap_meta(), "vault_user_handle": handle, "recovery": self.copy, "root_meta": box(label[:1])}
        stage = {"tx_id": auth["tx_id"], "new_wrap_meta": json.dumps(candidate), "tag1": TAG,
                 "registration": registration(new, reg_options)}
        for old in rows(vault_auth_factors):
            reused = credential(base64.b64decode(old["credential_id"]))
            self.step(RECOVER + "/stage", {**stage, "registration": registration(reused, reg_options),
                                           "new_wrap_meta": json.dumps({**candidate, **reused.wrap_meta()})}, 409)
        self.step(RECOVER + "/stage", {**stage, "new_wrap_meta": json.dumps({**candidate, "recovery": paper()[1]})}, 409)
        staged = self.step(RECOVER + "/stage", stage)
        ctx = signed(staged["verify_context"], "passkey-recover")
        assert ctx["purpose"] == "vault-passkey-recover-verify" and ctx["server_nonce"] == options["server_nonce"]
        assert ctx["factor"]["credential_id"] == new.credential_id_b64 and ctx["new_root_sha256"] == digest(candidate)
        assert ctx["protected_count"] == len([r for r in rows(vault_secrets) if r["protection"] == "protected"])
        if ctx["protected_count"]:
            sample = staged["sample_record"]
            assert json.loads(sample["wrap_meta"])["wrapped_dek"] == b64(b"c" * 48)
        else:
            assert staged["sample_record"] is None
        commit = self.commit_payload(staged, ctx, new, None, candidate, 2)
        self.step(RECOVER + "/commit", {**commit, "tag2": "f" * 64}, 409)
        result = self.step(RECOVER + "/commit", commit)
        assert json.loads(result["wrap_meta"]) == candidate and meta(HANDLE) == handle
        factor, = rows(vault_auth_factors)
        assert meta(SETUP)["factor_id"] == factor["id"] == ctx["factor"]["factor_id"]
        assert meta(SETUP)["registration_sha256"] == digest(stage["registration"])
        self.base, self.cred = candidate, new


def test_public_vectors_and_strict_copy():
    # Public subset only, independently generated by vault-sandbox/src/fixtures/recovery_v1.json.
    vector = json.loads((Path(__file__).parent / "fixtures/vault-recovery-v1-public.json").read_text())
    copy = vector["recovery"]
    base = {"root_meta": box(b"a"), "recovery": copy}
    assert len(canonical(vault_recovery.validate_recovery(base))) == 330
    assert vault_recovery.status(json.dumps(base))["recovery_sheet_id"] == "60616263"
    for name, record in vector["signatures"].items():
        ctx = record["payload"].copy()
        if name == "setup":
            ctx.pop("old_root_sha256")
            ctx["registration_sha256"] = "7" * 64
        elif name in ("enroll", "rotate"):
            ctx["new_root_sha256"] = ctx.pop("candidate_root_sha256")
        assert vault_recovery.proof_message(ctx) == record["domain"].encode() + canonical(record["payload"])
        vault_recovery.verify_signature(base, ctx, record["signature"])
        with pytest.raises(ValueError):
            vault_recovery.verify_signature(base, {**ctx, "nonce": "changed"}, record["signature"])
    for change in ({"v": True}, {"v": 1.0}, {"extra": 0}, {"kdf": "other"}, {"copy_id": "A" * 21 + "B"},
                   {"scope_id": "A" * 21 + "+"}, {"auth_public_key": "A" * 44}, {"salt": copy["salt"][:-1]},
                   {"nonce": "A" * 15}, {"wrapped": "-" * 64}):
        with pytest.raises(ValueError):
            vault_recovery.validate_recovery({**base, "recovery": {**copy, **change}})
    with pytest.raises(ValueError):
        vault_recovery.validate_recovery({"recovery": copy})


def test_recovery_public_key_requires_canonical_prime_order_point():
    # Independent negative vectors: noble/curves ED25519_TORSION_SUBGROUP,
    # plus the mixed-order point from the avault mail_v1 fixture.
    p = 2**255 - 19
    torsion = [1, p - 1, 0, 1 << 255]
    for encoded in ("c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac037a",
                    "26e8958fc2b227b045c3f489f2ef98f0d5dfac05d3c63339b13802886d53fc05"):
        y = int.from_bytes(bytes.fromhex(encoded), "little")
        torsion.extend((y, y | (1 << 255)))
    _, copy = paper()
    invalid = [n.to_bytes(32, "little") for n in (*torsion, p + 1, (1 << 255) | 1, 2)]
    invalid.append(base64.urlsafe_b64decode("nIBDzeChWB3N7tEt7KwdIOom_08V9VLsuKmu8NyOtFU="))
    for key in invalid:
        with pytest.raises(ValueError):
            vault_recovery.validate_recovery({"root_meta": box(b"a"), "recovery": {**copy, "auth_public_key": b64(key)}})


def test_recovery_signature_rejects_invalid_points_and_noncanonical_scalars():
    vector = json.loads((Path(__file__).parent / "fixtures/vault-recovery-v1-public.json").read_text())
    record = vector["signatures"]["recover_authorize"]
    ctx = record["payload"]
    base = {"root_meta": box(b"a"), "recovery": vector["recovery"]}
    signature = base64.b64decode(record["signature"])
    identity = (1).to_bytes(32, "little")
    invalid_key = {**base, "recovery": {**base["recovery"], "auth_public_key": b64(identity)}}
    with pytest.raises(ValueError):
        vault_recovery.verify_signature(invalid_key, {**ctx, "auth_public_key": b64(identity)}, b64(identity + bytes(32)))
    for invalid_r in (2, 2**255 - 18, (1 << 255) | 1):
        with pytest.raises(ValueError, match="Ed25519 point"):
            vault_recovery.verify_signature(base, ctx, b64(invalid_r.to_bytes(32, "little") + signature[32:]))
    order = 2**252 + 27742317777372353535851937790883648493
    for invalid_s in (order, order + 1):
        with pytest.raises(ValueError, match="Ed25519 scalar"):
            vault_recovery.verify_signature(base, ctx, b64(signature[:32] + invalid_s.to_bytes(32, "little")))


def test_owner_only_and_disabled_without_promotion(monkeypatch, tmp_path):
    assert not vault_sandbox_release.supports_recovery()
    flow = Recovery()
    for path in PATHS:
        assert http_authorization_policy("POST", path).minimum_role == "owner"
        assert flow.step(path.removeprefix("/api/vault/"), {}, 409)["code"] == "sandbox_unsupported"
    enable(monkeypatch)
    for role in ("member", "viewer"):
        request = vault_member_request(monkeypatch, tmp_path, role=role)
        for path in PATHS:
            response = request("POST", path, json={})
            assert response.status_code == 403 and response.headers["Cache-Control"] == "no-store"
    assert meta(SLOT) is None


def test_empty_setup_both_proofs_then_recovery_and_reset(monkeypatch):
    enable(monkeypatch)
    flow = Recovery()
    body = flow.setup()
    flow.step("setup/commit", {**body, "recovery_signature": b64(bytes(64))}, 403)
    flow.step("setup/commit", {**body, "assertion": {}}, 403)
    assert not rows(vault_auth_factors) and meta(SETUP) is None
    result = flow.step("setup/commit", body)
    assert result["has_recovery_code"] and result["recovery_sheet_id"] == flow.sheet_id
    flow.step("setup/commit", body, 409)
    flow.step("recovery/begin", {"action_kind": "enroll"}, 409)
    assert rows(vault_auth_factors)[0]["sign_count"] == 2
    before = meta(SETUP)
    flow.step("recovery/commit", flow.edit("rotate"))
    assert meta(SETUP) == {**before, "wrap_meta": api.get_vault_vmk()["wrap_meta"]}
    flow.replace(b"empty")
    assert api.get_vault_vmk()["recovery_sheet_id"] == flow.sheet_id
    assert flow.step("passkey/reset", {})["passkey"]["has_recovery_code"] is False
    assert meta(SETUP) is None and not rows(vault_auth_factors)


def test_enroll_then_rotate_preserves_all_envelopes_and_setup(monkeypatch):
    change = PasskeyChange()
    seed_others(change.base)
    enable(monkeypatch)
    flow = Recovery()
    flow.cred = change.old
    before = meta(SETUP)
    old = rows(vault_secrets)
    flow.step("recovery/begin", {"action_kind": "rotate"}, 409)
    for action in ("enroll", "rotate"):
        body = flow.edit(action)
        flow.step("recovery/commit", {**body, "recovery_signature": b64(bytes(64))}, 403)
        flow.step("recovery/commit", {**body, "assertion": {}}, 403)
        flow.step("recovery/commit", {**body, "tag2": "a" * 64}, 409)
        assert flow.step("recovery/commit", body)["passkey"]["recovery_sheet_id"] == flow.sheet_id
        assert meta(SETUP) == {**before, "wrap_meta": api.get_vault_vmk()["wrap_meta"]}
    factor, = rows(vault_auth_factors)
    assert factor["sign_count"] == 3 and factor["last_used_at"]
    for row, prior in zip(rows(vault_secrets), old, strict=True):
        if row["protection"] != "protected":
            assert row == prior
            continue
        assert row["updated_at"] > prior["updated_at"]
        for record in (row, *json.loads(row["fields"] or "[]")):
            wrap = json.loads(record["wrap_meta"])
            assert wrap["recovery"] == flow.copy and wrap["wrapped_dek"] == b64(b"c" * 48)
            assert list(wrap).index("recovery") < list(wrap).index("root_meta") < list(wrap).index("scheme")
    assert all(r["status"] == "expired" for r in rows(vault_requests) if r["id"] in ("batch", "ACCOUNT", "KEY"))
    assert all(c["consumed_at"] for c in rows(vault_operation_challenges))
    events = [r for r in rows(vault_audit) if r["event"].startswith("vault-recovery-")]
    assert {r["event"] for r in events} == {"vault-recovery-enrolled", "vault-recovery-rotated"}
    assert all(not r["delivery"] for r in events)


def test_competing_owner_sessions_have_one_winner(monkeypatch):
    """A check before acquiring the writer lets both sessions believe they own the slot."""
    enable(monkeypatch)
    flow = Recovery()
    flow.step("setup/commit", flow.setup())
    start = Barrier(2)

    def compete(kind):
        start.wait(timeout=5)
        try:
            return api.vault_recovery_step(
                kind, "begin", {"action_kind": "rotate"} if kind == "recovery" else {},
                origin=ORIGIN, vault_host="localhost", owner_session_binding=kind,
            )["tx_id"]
        except api.VaultApiError as exc:
            assert exc.code == "passkey_change_in_flight"
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(compete, ("recovery", "recover")))
    current = meta(SLOT)
    assert results.count(None) == 1 and current["tx_id"] in results
    assert current["owner_session_binding"] == current["flow"]
    api.vault_recovery_step(current["flow"], "cancel", {"tx_id": current["tx_id"]}, origin=ORIGIN,
                            vault_host="localhost", owner_session_binding=current["flow"])
    assert meta(SLOT) is None


def test_slots_session_binding_expiry_and_wrong_operation(monkeypatch):
    enable(monkeypatch)
    flow = Recovery()
    def assert_exclusive():
        status = api.get_vault_settings()["passkey"]
        assert status["staged_change_state"] is None
        assert not status["can_change"] and status["change_blocked_reason"] == "passkey_change_in_flight"
        assert flow.step("passkey/change/begin", {}, 409)["code"] == "passkey_change_in_flight"
        assert flow.step("passkey/change/cancel", {}, 409)["code"] == "state_changed"

    body = flow.setup()
    assert_exclusive()
    for path in ("setup/begin", RECOVER + "/begin", "passkey/reset"):
        flow.step(path, {}, 409)
    flow.step("recovery/begin", {"action_kind": "enroll"}, 409)
    flow.step("recovery/cancel", {"tx_id": body["tx_id"]}, 409)
    with monkeypatch.context() as patch:
        patch.setattr(ui_server, "_vault_owner_session_binding", lambda: (None, "other-session"))
        flow.step("setup/commit", body, 409)
        flow.step("setup/cancel", {"tx_id": body["tx_id"]}, 409)
    flow.step("setup/commit", body)
    auth = flow.authorize()
    assert_exclusive()
    state = meta(SLOT)
    with api._vault_engine().begin() as conn:
        conn.execute(state_meta.update().where(state_meta.c.key == SLOT).values(value_json=json.dumps({**state, "expires_at": PAST})))
    flow.step(RECOVER + "/authorize", auth, 409)
    assert meta(SLOT) is None and all(c["consumed_at"] for c in rows(vault_operation_challenges))
    start = flow.step("recovery/begin", {"action_kind": "rotate"})
    assert_exclusive()
    flow.step("recovery/cancel", {"tx_id": start["tx_id"]})
    assert meta(SLOT) is None


@pytest.mark.parametrize("change", ["sample", "count", "extra-size"])
def test_same_root_changed_rows_cannot_cut_over(monkeypatch, change):
    old = PasskeyChange()
    seed_others(old.base)
    enable(monkeypatch)
    flow = Recovery()
    flow.cred = old.old
    body = flow.edit("enroll")
    with api._vault_engine().begin() as conn:
        if change == "sample":
            conn.execute(vault_secrets.update().where(vault_secrets.c.name == "ACCOUNT").values(ciphertext="different"))
        elif change == "count":
            conn.execute(vault_secrets.delete().where(vault_secrets.c.name == "KEY"))
        else:
            extras = json.loads(conn.scalar(select(vault_secrets.c.fields).where(vault_secrets.c.name == "MULTI")))
            wrap = json.loads(extras[0]["wrap_meta"])
            wrap["record_meta"]["padding"] = ""
            wrap["record_meta"]["padding"] = "é" * ((65_536 - len(canonical(wrap))) // 2)
            extras[0]["wrap_meta"] = canonical(wrap).decode()
            conn.execute(vault_secrets.update().where(vault_secrets.c.name == "MULTI").values(fields=json.dumps(extras)))
    before = rows(vault_secrets), meta(SETUP), rows(vault_auth_factors)
    flow.step("recovery/commit", body, 400 if change == "extra-size" else 409)
    assert (rows(vault_secrets), meta(SETUP), rows(vault_auth_factors)) == before
    assert meta(SLOT)["state"] == "staged"


def test_enroll_change_recover_change_and_recover_again(monkeypatch):
    existing = PasskeyChange()
    enable(monkeypatch)
    flow = Recovery()
    flow.cred = existing.old
    flow.step("recovery/commit", flow.edit("enroll"))
    original = flow.copy.copy()
    flow.change_passkey(b"change-one")
    # An additional disabled credential still belongs to the old set.
    with api._vault_engine().begin() as conn:
        current = dict(conn.execute(select(vault_auth_factors)).mappings().one())
        conn.execute(vault_auth_factors.insert().values(**{
            **current, "id": "vaf_other", "credential_id": b64(b"other"), "disabled_at": PAST,
        }))
    flow.replace(b"lost-one")
    flow.change_passkey(b"change-two")
    flow.replace(b"again")
    assert json.loads(api.get_vault_vmk()["wrap_meta"])["recovery"] == original
    assert json.loads(rows(vault_secrets)[0]["wrap_meta"])["recovery"] == original


def test_upgrade_and_recovery_serialize_and_keep_provenance(monkeypatch):
    from storage import vault_standard_upgrade
    from tests.test_vault_standard_upgrade import SANDBOX_PUBKEY, SANDBOX_PUBKEY_SHA256, _fake_rebox, _std_sealed

    enable(monkeypatch)
    monkeypatch.setattr(api, "avault_rebox", _fake_rebox)
    flow = Recovery()
    flow.step("setup/commit", flow.setup())
    before = meta(SETUP)
    with api._vault_engine().begin() as conn:
        for name in ("MOVE", "SECOND"):
            vs.create_secret(conn, name=name, sealed=_std_sealed(name))
    start = flow.step("recovery/begin", {"action_kind": "rotate"})
    path = "secrets/MOVE/upgrade-protection/"
    challenge = {"recipient_public_key": SANDBOX_PUBKEY}
    assert flow.step(path + "challenge", challenge, 409)["code"] == "passkey_change_in_flight"
    flow.step("recovery/cancel", {"tx_id": start["tx_id"]})

    def prepare(name, counter):
        ctx = flow.step(f"secrets/{name}/upgrade-protection/challenge", challenge)["context"]
        return {**challenge, "context": ctx, "authorization": flow.cred.assertion_authz(
            challenge_id=ctx["challengeId"], factor_id=before["factor_id"], sign_count=counter,
            challenge_b64=b64(vault_standard_upgrade.challenge_bytes(ctx)), user_handle=meta(HANDLE),
        )}

    primary, other = prepare("MOVE", 3), prepare("SECOND", 4)
    token = flow.step(path + "rebox", primary)["commit_token"]
    flow.step("secrets/SECOND/upgrade-protection/rebox", other, 409)
    assert flow.step(RECOVER + "/begin", {}, 409)["code"] == "conversion_in_flight"
    flow.step(path + "commit", {
        "commit_token": token, "recipient_public_key_sha256": SANDBOX_PUBKEY_SHA256,
        "envelopes": [{"name": "MOVE", "field": "value", "envelope": envelope(flow.base)}],
    })
    assert meta(SETUP) == before
    assert json.loads(next(r for r in rows(vault_secrets) if r["name"] == "MOVE")["wrap_meta"])["recovery"] == flow.copy


def test_no_root_box_or_stage_diff_or_session_substitution(monkeypatch):
    existing = PasskeyChange()
    enable(monkeypatch)
    flow = Recovery()
    start = flow.step("recovery/begin", {"action_kind": "enroll"})
    tx = {"tx_id": start["tx_id"]}
    base = {**existing.base, "recovery": flow.copy, "root_meta": box(b"g")}
    body = {**tx, "tag1": TAG, "new_wrap_meta": json.dumps(base)}
    with monkeypatch.context() as patch:
        patch.setattr(ui_server, "_vault_owner_session_binding", lambda: (None, "other-session"))
        flow.step("recovery/stage", body, 409)
        flow.step("recovery/cancel", tx, 409)
    for diff in ({"root_meta": None}, {"recovery": None}, {"vault_user_handle": "other"},
                 {"copies": existing.old.wrap_meta(3)["copies"]}, {"extra": "field"}):
        flow.step("recovery/stage", {**body, "new_wrap_meta": json.dumps({**base, **diff})}, 409)
    flow.step("recovery/cancel", tx)
    existing.begin()
    with pytest.raises(api.VaultApiError) as exc:
        api.change_vault_passkey("cancel", {}, origin=ORIGIN, vault_host="localhost", owner_session_binding="other")
    assert exc.value.code == "state_changed"
    existing.post("cancel", {})
    with api._vault_engine().begin() as conn:
        stored = vs._read_vault_setup(conn)
        base.pop("root_meta")
        conn.execute(state_meta.update().where(state_meta.c.key == SETUP).values(
            value_json=json.dumps({**stored, "wrap_meta": json.dumps(base)})))
        conn.execute(vault_secrets.update().values(**envelope(base)))
    flow.step(RECOVER + "/begin", {}, 409)
    flow.step("recovery/begin", {"action_kind": "rotate"}, 409)
    existing.post("begin", {}, 409)
    assert api.get_vault_vmk()["has_recovery_code"] is False
