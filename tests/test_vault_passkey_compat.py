"""Pairing-specific authority, privacy, rollback and byte-level interop contracts."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Event

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import select, text

from storage import vault_passkey_compat as compat, vault_service as vs, vault_setup, vault_webauthn as wa
from storage.models import state_meta, vault_audit, vault_auth_factors, vault_operation_challenges as challenges, vault_requests, vault_secrets
from tests.vault_passkey_change_helpers import ORIGIN, RP, PasskeyChange, b64, canonical, envelope
from tests.vault_passkey_compat_helpers import BUILD, DIAG, PAIR, PATH, PIN, VECTOR, Pairing, digest, entry
from tests.vault_record_helpers import vault_member_request
from tests.vault_webauthn_helpers import _cbor
from vibe import api, ui_server, vault_sandbox_release as release


def rows(table):
    with api._vault_engine().connect() as conn:
        return [dict(row) for row in conn.execute(select(table)).mappings()]


def meta(key=compat.META_KEY):
    with api._vault_engine().connect() as conn:
        raw = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == key))
        return json.loads(raw) if raw else None


def write(stmt):
    with api._vault_engine().begin() as conn:
        conn.execute(stmt)


def save_setup(setup):
    write(state_meta.update().where(state_meta.c.key == vault_setup.META_KEY).values(value_json=json.dumps(setup)))


def seed(base, n):
    with api._vault_engine().begin() as conn:
        for i in range(1, n):
            signer = {1: "local", 2: "hd-seed"}.get(i)
            extra = {"name": "token", **envelope(base), "updated_at": "old", "created_at": "old"}
            conn.execute(vault_secrets.insert().values(
                id=f"id-{i}", name=f"MORE_{i:02d}", protection="protected", kind="keypair" if signer else "static",
                signer_kind=signer, created_at="2025-01-01", updated_at="2025-01-01", **envelope(base, signer or "static"),
                fields=None if signer else json.dumps([extra]),
            ))
        conn.execute(vault_requests.insert().values(id="pending", secret_name="ACCOUNT", request_type="access", created_at="old"))


@pytest.mark.parametrize("shape", ["absent", "legacy-record", "legacy-attested", "setup", "empty", "mixed", "hd"])
def test_http_complete_all_root_shapes(monkeypatch, shape):
    p = Pairing(monkeypatch, legacy=shape == "absent")
    setup = meta(vault_setup.META_KEY)
    if shape in ("legacy-record", "legacy-attested", "setup", "absent"):
        p.flow.base.pop("root_meta", None)
        wrap = json.loads(envelope(p.flow.base)["wrap_meta"])
        wrap.pop("record_meta")
        write(vault_secrets.update().values(wrap_meta=json.dumps(wrap)))
        if setup:
            setup.update(wrap_meta=json.dumps(p.flow.base), source=shape)
            if shape == "legacy-record":
                setup.update(factor_id=None, registration_sha256=None)
            if shape == "legacy-attested":
                setup.update(attested_from="legacy-record", attested_challenge_id="old")
            save_setup(setup)
    if shape == "empty":
        write(vault_secrets.delete())
    if shape == "mixed":
        seed(p.flow.base, 19)
    if shape == "hd":
        write(vault_secrets.update().values(kind="keypair", signer_kind="hd-seed", **envelope(p.flow.base, "hd-seed")))
    before = rows(vault_secrets)
    result = p.finish()
    assert result == {"committed": True, "wrap_meta": json.dumps(p.new), "added_copy_id": p.added["copy_id"],
                      "expired_pending_requests": 1 if shape == "mixed" else 0}
    assert type(result["expired_pending_requests"]) is int
    assert p.protected_count == len(before) and p.new["copies"] == p.flow.base["copies"]
    assert meta() is None and not [c for c in rows(challenges) if c["secret_id"] == p.tx]
    assert rows(vault_auth_factors)[0]["sign_count"] == 4
    assert meta(vault_setup.META_KEY) == ({**setup, "wrap_meta": result["wrap_meta"]} if setup else None)
    if not setup:
        assert meta(vs.WEBAUTHN_USER_HANDLE_META_KEY) is None
    if before:
        assert before[0]["id"] != "ACCOUNT"
        assert p.sample == {"record_name": "ACCOUNT", "record_type": "hd" if shape == "hd" else "entry",
                            "wrap_meta": before[0]["wrap_meta"]}
    else:
        assert p.sample is None
    if shape == "mixed":
        assert rows(vault_requests)[0]["status"] == "expired"
    for prior, after in zip(before, rows(vault_secrets), strict=True):
        assert after.pop("updated_at") > prior.pop("updated_at")
        extras = json.loads(after.pop("fields") or "[]")
        original = json.loads(prior.pop("fields") or "[]")
        for a, b in zip([after, *extras], [prior, *original], strict=True):
            changed, old = json.loads(a.pop("wrap_meta")), json.loads(b.pop("wrap_meta"))
            assert changed == {**old, **p.new} and a == b
            assert list(changed)[:len(p.new) + 1] == [*p.new, "scheme"]
    assert rows(vault_audit)[-1]["event"] == "vault-passkey-compat-added"
    assert p.call("status") == {"current_root_sha256": digest(p.new), "compat_copy_ids": [p.added["copy_id"]], "active_tx": None}


@pytest.mark.parametrize("problem", ["unanchored", "factorless", "disabled", "orphan", "missing", "different", "inconsistent"])
def test_ineligible_without_touching_existing_data(monkeypatch, problem):
    p = Pairing(monkeypatch, legacy=problem in ("missing", "orphan"))
    if problem in ("orphan", "unanchored"):
        write(vault_secrets.delete())
    if problem == "unanchored":
        p.flow.base.pop("root_meta")
        save_setup({**meta(vault_setup.META_KEY), "source": "legacy-record", "wrap_meta": json.dumps(p.flow.base)})
    if problem == "missing":
        del p.flow.base["copies"][0]["credential_id"]
        write(vault_secrets.update().values(**envelope(p.flow.base)))
    if problem == "factorless":
        write(vault_auth_factors.delete())
    if problem == "disabled":
        write(vault_auth_factors.update().values(disabled_at="now"))
    if problem == "different":
        write(vault_auth_factors.update().values(credential_id=b64(b"other")))
    if problem == "inconsistent":
        write(vault_secrets.update().values(**envelope(p.flow.old.wrap_meta(2))))
    before = rows(vault_secrets)
    reason = "compat_empty_unanchored_root" if problem == "unanchored" else "compat_unsupported_root"
    assert p.call("prepare")["blocked_reason"] == reason
    assert p.call("begin", VECTOR["begin"], status=409)["code"] == reason
    assert rows(vault_secrets) == before and meta() is None


def test_default_closed_and_ordinary_pin_unchanged(monkeypatch):
    flow = PasskeyChange()
    assert release.pairing_profile() is None and flow.status()["can_change"]
    assert PAIR not in ui_server._merge_csp_frame_src(None) and PAIR not in ui_server.VAULT_SANDBOX_PERMISSIONS_POLICY
    assert ORIGIN in ui_server._merge_csp_frame_src(None)
    for action in ("prepare", "status", *compat.PAYLOADS):
        response = flow.client.get(PATH + action) if action in ("prepare", "status") else flow.client.post(PATH + action, json={}, headers=flow.headers)
        assert response.status_code == 404 and response.headers["Cache-Control"] == "no-store"
    assert not any(route.path.startswith(PATH + "remove") for route in ui_server.app.routes)
    for key, value in (("origin", ORIGIN), ("rpId", "avibe.bot"), ("resources", {}), ("manifestHash", "bad"), ("buildHash", "0" * 64)):
        monkeypatch.setattr(release, "PAIRING_PIN", {**PIN, key: value})
        with pytest.raises(RuntimeError):
            release.pairing_profile()
    monkeypatch.setattr(release, "PAIRING_PIN", PIN)
    monkeypatch.setattr(ui_server, "_PAIRING_PROFILE", release.pairing_profile())
    assert f"{PAIR}/v/{BUILD}/" in ui_server._merge_csp_frame_src("frame-src *")
    assert wa.rp_context_from_origin(PAIR, rp_id=RP).rp_id == RP
    with pytest.raises(ValueError):
        wa.rp_context_from_origin(ORIGIN, rp_id="avibe.bot")


def test_member_denied_before_dispatch(monkeypatch, tmp_path):
    client = vault_member_request(monkeypatch, tmp_path)
    for path in [PATH + "status", PATH + "begin", DIAG]:
        response = client("GET" if path.endswith("status") else "POST", path, json={})
        assert response.status_code == 403 and response.headers["Cache-Control"] == "no-store"


def test_roles_hosts_duplicate_steps_and_counter_continuity(monkeypatch):
    p = Pairing(monkeypatch)
    original = ui_server._vault_owner_session_binding
    with monkeypatch.context() as m:
        m.setattr(ui_server, "_effective_normalized_host", lambda: "127.0.0.1")
        auth = p.begin()
    assert p.ctx["initiatorVaultHost"] == "127.0.0.1"
    p.call("b1-authorize", auth, status=403)
    with monkeypatch.context() as m:
        m.setattr(ui_server, "_vault_owner_session_binding", lambda: (original()[0], "other-session"))
        p.call("b1-authorize", auth, p.b, 403)
    with monkeypatch.context() as m:
        m.setattr(ui_server, "_effective_normalized_host", lambda: "alex-app.avibe.bot")
        reveal = p.join(auth)
    for token in (p.a, p.b):
        assert token not in json.dumps(meta())
    p.call("helper-init", p.join_body, status=409)
    p.call("reveal-b", reveal, p.a, 403)
    p.call("reveal-b", reveal, p.b)
    p.call("reveal-b", reveal, p.b, 409)
    assert "r_b" not in p.active("ready_for_helper_approve", p.b)
    ctx = p.active("ready_for_helper_approve", p.a)["context_a"]
    assert ctx["helperVaultHost"] == "alex-app.avibe.bot"
    # An unrelated, ordinary assertion advances the live row between taps.
    with api._vault_engine().begin() as conn:
        options = vs._create_webauthn_assertion_challenge(conn, operation="ordinary", rp_id=RP, origin=ORIGIN,
            factors=vs._usable_webauthn_factor_rows(conn, rp_id=RP), ttl_seconds=60)
        p.flow.old.origin = ORIGIN
        auth = p.flow.old.assertion_authz(challenge_id=options["challenge_id"], challenge_b64=options["webauthn"]["challenge"],
                                         factor_id=p.factor["id"], sign_count=8)
        vs._verify_webauthn_operation_authz(conn, auth, operation="ordinary")
    p.flow.old.origin = PAIR
    for count, status in ((3, 403), (9, 200)):
        body = {**VECTOR["transfer"], **p.proof("a", ctx, count=count)}
        p.call("transfer", body, p.a, status)
    assert rows(vault_auth_factors)[0]["sign_count"] == 9


@pytest.mark.parametrize("bad", ["cross", "origin", "rp", "key", "user", "challenge", "type", "extra"])
def test_assertion_rejects_foreign_or_malformed(monkeypatch, bad):
    p = Pairing(monkeypatch)
    good = p.begin()
    if bad == "origin":
        p.flow.old.origin = ORIGIN
    if bad == "rp":
        p.flow.old.rp_id = "pair.sandbox.avibe.bot"
    if bad == "key":
        p.flow.old.private_key = ec.generate_private_key(ec.SECP256R1())
    invalid = p.proof("b1", p.ctx, cross=bad == "cross", handle=b"wrong" if bad == "user" else None)
    if bad == "challenge":
        invalid["challenge_id_b1"] = "wrong"
    if bad == "type":
        invalid["assertion_b1"]["type"] = "other"
    if bad == "extra":
        invalid["assertion_b1"]["response"]["extension"] = "extra"
    result = p.call("b1-authorize", invalid, p.b, 403)
    if bad == "key":
        assert result["code"] == "passkey_wrong_credential"
    p.call("b1-authorize", good, p.b)


def test_first_cose_only_rsa_bounds_and_live_factor_swap(monkeypatch):
    p = Pairing(monkeypatch)
    raw = p.flow.old.public_key_cose()
    write(vault_auth_factors.update().values(public_key=b64(raw + _cbor({"extension": 1}))))
    assert p.call("prepare")["factor"]["public_key_cose"] == b64(raw)
    auth = p.begin()
    for size, exponent, ok in ((128, 65537, False), (256, 3, False), (256, 65537, True)):
        cose = _cbor({1: 3, 3: -257, -1: b"\xff" * size, -2: exponent.to_bytes(3, "big")})
        write(vault_auth_factors.update().values(public_key=b64(cose), alg=-257))
        assert bool(p.call("prepare")["factor"]) is ok
    assert p.call("b1-authorize", auth, p.b, 409)["code"] == "vault_mutated_retry"
    assert not meta()


@pytest.mark.parametrize("problem", ["commitment", "tag", "same-name", "setup", "count", "oversized-stage", "oversized-commit", "mixed-stage", "mixed-commit"])
def test_integrity_abort_committed_scoped_and_atomic(monkeypatch, problem):
    p = Pairing(monkeypatch)
    seed(p.flow.base, 5)
    reveal = p.join(p.begin())
    unrelated = {**rows(challenges)[-1], "id": "unrelated", "secret_id": "different"}
    write(challenges.insert().values(**unrelated))
    reason = "vault_mutated_retry"
    if problem == "commitment":
        reason = "commit_mismatch"
        action, body = "reveal-b", {**reveal, "r_b": b64(bytes(32))}
    else:
        action, body = "stage", p.transfer(reveal)
        if not problem.endswith("stage"):
            action, body = "commit", p.stage(body)
            assert "encrypted_vmk" not in meta()
        if problem == "tag":
            reason = "tag_mismatch"
            body["tag2"] = "a" * 64
        if problem == "same-name":
            wrap = json.loads(p.sample["wrap_meta"])
            wrap["wrapped_dek"] = b64(b"z" * 48)
            write(vault_secrets.update().where(vault_secrets.c.name == "ACCOUNT").values(wrap_meta=json.dumps(wrap)))
        if problem == "setup":
            setup = meta(vault_setup.META_KEY)
            write(state_meta.delete().where(state_meta.c.key == vault_setup.META_KEY))
            write(state_meta.insert().values(key=vault_setup.META_KEY, updated_at="later", value_json=json.dumps({**setup, "created_at": "later"})))
        if problem == "count":
            write(vault_secrets.delete().where(vault_secrets.c.name == "MORE_03"))
        if problem.startswith(("oversized", "mixed")):
            last = rows(vault_secrets)[-1]
            extra = json.loads(last["fields"])
            wrap = json.loads(extra[0]["wrap_meta"])
            if problem.startswith("mixed"):
                wrap["copies"] = p.flow.old.wrap_meta(2)["copies"]
            else:
                wrap["record_meta"]["pad"] = ""
                length = len(canonical(wrap))
                wrap["record_meta"]["pad"] = "界" * ((65500 - length) // 3)
                assert len(canonical(wrap)) < 65536 < len(canonical({**wrap, **p.new}))
            extra[0]["wrap_meta"] = canonical(wrap).decode()
            write(vault_secrets.update().where(vault_secrets.c.id == last["id"]).values(fields=json.dumps(extra)))
    before = rows(vault_secrets), meta(vault_setup.META_KEY), rows(vault_requests), rows(vault_audit)
    assert p.call(action, body, p.b, 409)["code"] == reason
    assert meta() is None and unrelated in rows(challenges)
    assert not any(c["secret_id"] == p.tx for c in rows(challenges))
    assert before == (rows(vault_secrets), meta(vault_setup.META_KEY), rows(vault_requests), rows(vault_audit))


def test_cannot_replace_reorder_or_exceed_capacity(monkeypatch):
    p = Pairing(monkeypatch)
    p.call("begin", {**VECTOR["begin"], "replace_copy_id": "primary"}, status=400)
    for _ in range(2):
        p.finish()
    stage = p.transfer(p.join(p.begin()))
    for copies in (p.new["passkey_compat"][1:], list(reversed(p.new["passkey_compat"])),
                   [*p.base["passkey_compat"], {**p.added, "v": True}], [*p.base["passkey_compat"], {**p.added, "prf_salt": b64(bytes(32))}]):
        p.call("stage", {**stage, "new_wrap_meta": json.dumps({**p.new, "passkey_compat": copies})}, p.b, 400)
    p.call("commit", p.stage(stage), p.b)
    p.finish()
    prepared = p.call("prepare")
    assert len(prepared["existing_compat"]) == 4 and prepared["blocked_reason"] == "compat_capacity"
    assert p.call("begin", {**p.start, "expected_old_root_sha256": digest(p.new)}, status=409)["code"] == "compat_capacity"
    assert meta() is None


def test_cancel_and_expiry_are_transaction_specific(monkeypatch):
    p = Pairing(monkeypatch)
    p.begin()
    old_tx = p.tx
    for body in ({}, {"expected_tx_id": "other"}):
        assert p.call("cancel", body, p.b, 409)["code"] == "stale_tx"
    p.active("awaiting_b1")
    cancelled = p.call("cancel", {"expected_tx_id": p.tx})
    assert cancelled == {"cancelled": True}  # terminal evidence: failed
    assert p.call("status")["current_root_sha256"] == p.old
    p.begin()
    assert p.call("cancel", {"expected_tx_id": old_tx}, status=409)["code"] == "stale_tx"
    p.active("awaiting_b1")
    expired = p.tx
    write(state_meta.update().where(state_meta.c.key == compat.META_KEY).values(value_json=json.dumps({**meta(), "expires_at": "2001-01-01T00:00:00Z"})))
    assert p.call("status")["active_tx"] is None
    p.begin()
    assert not any(c["secret_id"] == expired for c in rows(challenges))
    assert p.call("cancel", {"expected_tx_id": p.tx}, p.b)["cancelled"]
    assert p.call("cancel", {"expected_tx_id": p.tx}, status=409)["code"] == "stale_tx"


def test_wal_timed_out_commit_can_win_after_old_root_read(monkeypatch):
    p = Pairing(monkeypatch)
    commit = p.stage(p.transfer(p.join(p.begin())))
    with api._vault_engine().connect() as conn:
        assert conn.scalar(text("PRAGMA journal_mode")) == "wal"
    entered, resume = Event(), Event()
    original = vs.audit

    def delayed(conn, event, **kwargs):
        if event == "vault-passkey-compat-added":
            entered.set()
            assert resume.wait(10)
        return original(conn, event, **kwargs)

    monkeypatch.setattr(vs, "audit", delayed)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(p.call, "commit", commit, p.b)
        try:
            assert entered.wait(5)
            with pytest.raises(TimeoutError):
                future.result(timeout=0.01)
            # pending_or_indeterminate: a single snapshot must see all-old data.
            # CompatTestClient serializes a single client's requests.
            observed = ui_server.app.test_client().get(PATH + "status").get_json()
            assert observed == {"current_root_sha256": p.old, "compat_copy_ids": [], "active_tx": {
                "state": "staged", "tx_id": p.tx, "expires_at": p.expiry}}
        finally:
            resume.set()
        assert future.result(timeout=5)["committed"]
    target, added, old_tx = digest(p.new), p.added["copy_id"], p.tx
    p.begin()
    assert p.call("cancel", {"expected_tx_id": old_tx}, status=409)["code"] == "stale_tx"
    # observed_target_state is visible even when a successor owns the slot.
    observed = p.call("status")
    assert observed["active_tx"]["tx_id"] == p.tx != old_tx
    assert observed["current_root_sha256"] == target and added in observed["compat_copy_ids"]


@pytest.mark.parametrize("keypair", [False, True])
def test_real_upgrade_challenge_exclusion_both_directions(monkeypatch, keypair):
    from storage.vault_crypto import Sealed

    p = Pairing(monkeypatch)
    opts = {}
    if keypair:
        opts = {"kind": "keypair", "signer_kind": "local", "policy": {"always_ask": True},
                "public_meta": {"signing_public_key": {"curve": "secp256k1",
                    "public_key": "0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"}}}
    with api._vault_engine().begin() as conn:
        vs.create_secret(conn, name="TARGET", sealed=Sealed(b64(bytes(32)), b64(bytes(12)), "{}"), **opts)

    def upgrade():
        with api._vault_engine().begin() as conn:
            vs.create_standard_upgrade_challenge(conn, "TARGET", {"recipient_public_key": "2J47rXlDfb7Z+ENBgwT0YP8Fx/6B/kqVd6gEy5Nn/2Y="},
                rp_id=RP, origin=ORIGIN, owner_session_binding="local:owner")

    p.begin()
    with pytest.raises(vs.StandardUpgradeError, match="passkey_compat_in_flight"):
        upgrade()
    p.call("cancel", {"expected_tx_id": p.tx})
    upgrade()
    assert p.call("begin", p.start, status=409)["code"] == "conversion_in_flight"


def test_setup_reset_registration_and_change_exclusion(monkeypatch):
    from storage.vault_crypto import Sealed

    p = Pairing(monkeypatch)
    p.begin()
    flow = p.flow
    assert flow.post("begin", {}, 409)["code"] == "passkey_compat_in_flight"
    assert flow.post("/api/vault/passkey/reset", {}, 409)["code"] == "passkey_compat_in_flight"
    flow.post("/api/vault/authz/factors/webauthn/options", {}, 409)
    flow.post("/api/vault/setup", {"wrap_meta": p.base, "authz_factor_registration": None}, 409)
    with api._vault_engine().begin() as conn:
        with pytest.raises(vs.VaultAlreadyInitializedError, match="passkey_compat_in_flight"):
            vs.create_secret(conn, name="OTHER", protection="protected", sealed=Sealed(**envelope(p.base)),
                establishing_vmk=True, authz_factor_origin=ORIGIN)
        with pytest.raises(vs.InvalidProtectedAuthzError, match="passkey_compat_in_flight"):
            vs.register_webauthn_factor(conn, {}, rp_id=RP, origin=ORIGIN)
    p.call("cancel", {"expected_tx_id": p.tx})
    flow.post("begin", {})
    assert p.call("begin", p.start, status=409)["code"] == "passkey_change_in_flight"
    flow.post("cancel", {})
    flow.post("/api/vault/authz/factors/webauthn/options", {})
    assert p.call("begin", p.start, status=409)["code"] == "registration_in_flight"


@pytest.mark.parametrize("extension", [1.25, {"nested": [1]}, [True]])
def test_rotation_rejects_unknown_extensions_on_either_side(extension):
    flow = PasskeyChange()
    stage = flow.authorize(flow.begin())
    invalid = {**flow.replacement, "unrecognized": extension}
    assert flow.post("stage", {**stage, "new_wrap_meta": json.dumps(invalid)}, 409)["code"] == "unsupported_root_extension"
    write(vault_secrets.update().values(**envelope({**flow.base, "unrecognized": extension})))
    assert flow.post("begin", {}, 409)["code"] == "unsupported_root_extension"


def test_closed_audit_payload_mapping_rejections_and_limit(monkeypatch):
    p = Pairing(monkeypatch)
    monkeypatch.setattr(ui_server, "_DIAGNOSTIC_TIMES", [])
    monkeypatch.setattr(release, "PAIRING_PIN", None)
    body = {"outcome_code": "passkey_copy_auth_failed", "device_class": "ios", "source_surface": "web",
            "browser_family": "safari", "os_version": "unknown", "browser_version": "18.1", "copy_count": 2}
    before = rows(vault_audit)
    for bad in ({"copy_count": True}, {"copy_count": 0}, {"copy_count": 6}, {"copy_count": 1.0}, {"os_version": "18"},
                {"browser_version": "١"}, {"browser_version": "18\n"}, {"browser_version": "18.1.1.1"}, {"outcome_code": "malformed"},
                {"event": "switch"}, {"device_class": "phone"}, {"browser_family": "WebKit"}, {"copy_id": "primary"},
                {"source_surface": "iPhone"}, {"credential_id": "raw"}, {"requester": "test"}, {"user_agent": "example"}):
        p.call(DIAG, {**body, **bad}, status=400)
    assert rows(vault_audit) == before
    for code in ("passkey_cancelled", "passkey_timeout", "passkey_transport_error", "passkey_prf_unavailable",
                 "passkey_prf_weak_key", "passkey_uv_missing", "passkey_wrong_credential", "passkey_unwrap_failed_legacy",
                 "passkey_copy_auth_failed", "staged_passkey_unwrap_failed", "vault_root_corrupted", "passkey_copy_switched"):
        sent = {**body, "outcome_code": code}
        p.call(DIAG, sent)
        row = rows(vault_audit)[-1]
        assert row["event"] == ("vault-passkey-copy-switched" if code == "passkey_copy_switched" else "vault-passkey-unlock-failed")
        assert json.loads(row["delivery"]) == sent and all(row[k] is None for k in ("secret_name", "requester", "request_id", "grant_id"))
    p.call(DIAG, {**body, "source_surface": "ios_app", "os_version": "18.0.1"})
    p.call(DIAG, body, status=429)
    assert len(rows(vault_audit)) == len(before) + 13


def test_cose_rejects_boolean_curve_and_label(monkeypatch):
    p = Pairing(monkeypatch)
    raw = p.flow.old.public_key_cose()
    assert raw.startswith(bytes.fromhex("a5010203262001"))
    # CBOR true is not integer 1, even though Python compares them equal.
    for offset in (1, 6):
        bad = raw[:offset] + b"\xf5" + raw[offset + 1:]
        write(vault_auth_factors.update().values(public_key=b64(bad)))
        assert p.call("prepare")["blocked_reason"] == "compat_unsupported_root"


def test_reset_retires_expired_pairing_including_consumed_proof(monkeypatch):
    p = Pairing(monkeypatch)
    write(vault_secrets.delete())
    p.join(p.begin())
    assert any(c["secret_id"] == p.tx and c["consumed_at"] for c in rows(challenges))
    write(state_meta.update().where(state_meta.c.key == compat.META_KEY).values(
        value_json=json.dumps({**meta(), "expires_at": "2001-01-01T00:00:00Z"})))
    assert p.flow.post("/api/vault/passkey/reset", {})["reset"]
    assert meta() is None and not any(c["secret_id"] == p.tx for c in rows(challenges))


def test_future_device_class_survives_ipados_append_but_is_not_writable(monkeypatch):
    p = Pairing(monkeypatch)
    monkeypatch.setattr(ui_server, "_DIAGNOSTIC_TIMES", [])
    diagnostic = {"outcome_code": "passkey_cancelled", "device_class": "ipados", "source_surface": "web",
                  "browser_family": "safari", "os_version": "unknown", "browser_version": "18.1", "copy_count": 2}
    p.call(DIAG, diagnostic)
    assert json.loads(rows(vault_audit)[-1]["delivery"]) == diagnostic
    future = {**entry(p.flow.base["copies"][0]), "device_class": "visionos"}
    setup = meta(vault_setup.META_KEY)
    invalid = ("VisionOS", "", "x" * 33, "non.ascii", "iøS")
    for device in (*invalid, "visionos"):
        base = {**p.flow.base, "passkey_compat": [{**future, "device_class": device}]}
        save_setup({**setup, "wrap_meta": json.dumps(base)})
        write(vault_secrets.update().values(**envelope(base)))
        if device != "visionos":
            assert p.call("prepare")["blocked_reason"] == "compat_unsupported_root"
            assert p.call("begin", VECTOR["begin"], status=409)["code"] == "compat_unsupported_root"
            assert not p.flow.status()["can_change"]
    assert p.flow.status()["can_change"]
    for device in (*invalid, "visionos"):
        p.call("begin", {**VECTOR["begin"], "device_class": device, "expected_old_root_sha256": digest(base)}, status=400)
        p.call(DIAG, {**diagnostic, "device_class": device}, status=400)
    body = p.transfer(p.join(p.begin("ipados")))
    assert p.ctx["deviceClass"] == p.a_ctx["deviceClass"] == "ipados"
    for device in (*invalid, "visionos"):
        candidate = {**p.new, "passkey_compat": [future, {**p.added, "device_class": device}]}
        p.call("stage", {**body, "new_wrap_meta": json.dumps(candidate)}, p.b, 400)
    result = p.call("commit", p.stage(body), p.b)
    stored = json.loads(result["wrap_meta"])["passkey_compat"]
    assert canonical(stored[0]) == canonical(future) and stored[1]["device_class"] == "ipados"
    assert p.flow.status()["can_change"]


def test_cross_language_wire_fixture():
    v = VECTOR
    decode = base64.b64decode

    def hkdf(key, salt, info):
        return HKDF(hashes.SHA256(), 32, salt, info).derive(key)

    def wire(domain, obj):
        return ("avibe:compat-" + domain + ":v1\n").encode() + canonical(obj)

    old = json.loads(v["prepare"]["wrap_meta"])
    new = json.loads(v["stage"]["new_wrap_meta"])
    assert digest(old) == v["root_sha256"] == v["old_root_sha256"] and digest(new) == v["new_root_sha256"]
    assert compat.commitment(v["root_sha256"], v["credential_id"], v["epk_b"], v["r_b"]) == v["commit_b"]
    slot = {**v, "factor": v["prepare"]["factor"], "origin": PAIR, "rp_id": RP, "device_class": "ios",
            "expires_at": "2026-12-26T14:10:00Z", "initiator_vault_host": "127.0.0.1", "helper_vault_host": "alex-app.avibe.bot"}
    for count, (tap, action) in enumerate((("b1", "b1-authorize"), ("a", "transfer"), ("b2", "commit")), 2):
        ctx = v["context_" + tap]
        assert ctx == compat.context(slot, tap, ctx["challengeId"])
        expected = hashlib.sha256(decode(v["challenge_" + tap])).hexdigest()
        assert compat.challenge_hash(ctx) == v["challenge_hash"][tap] == expected
        factor = slot["factor"]
        proof = wa.verify_assertion(v[action]["assertion_" + tap], credential_id=factor["credential_id"],
            public_key=factor["public_key_cose"], alg=-7, stored_sign_count=count - 1, expected_challenge_hash=expected,
            expected_origin=PAIR, rp_id=RP, expected_user_handles=(b"avibe-vault",))
        assert proof.sign_count == count
    keys = {k: v[k] for k in ("tx_id", "old_root_sha256", "credential_id", "epk_a", "epk_b")}
    randoms = {k: v[k] for k in ("r_a", "r_b")}
    sas = hashlib.sha256(wire("sas", {**keys, **randoms})).digest()
    code = f"{int.from_bytes(sas[:8], 'big') % 1000000:06d}"
    assert b64(sas) == v["sas_hash"] and code[:3] + " " + code[3:] == v["sas_code"]
    for a, b in (("a", "b"), ("b", "a")):
        private = ec.derive_private_key(int.from_bytes(decode(v["esk_" + a]), "big"), ec.SECP256R1())
        public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), decode(v["epk_" + b]))
        assert private.exchange(ec.ECDH(), public) == decode(v["ecdh_32b"])
    transfer = hkdf(decode(v["ecdh_32b"]), hashlib.sha256(canonical(randoms)).digest(), wire("vmk-transfer", keys))
    aad = wire("vmk-transfer-aad", {**keys, **randoms, "commit_b": v["commit_b"]})
    assert b64(transfer) == v["transfer_key"] and aad.decode() == v["transfer_aad"]
    vmk = AESGCM(transfer).decrypt(decode(v["transfer_nonce"]), decode(v["encrypted_vmk"]), aad)
    assert b64(vmk) == v["vmk"]
    sample = json.loads(v["sample_record"]["wrap_meta"])
    aad = canonical({"domain": "avault:protected-record:aad:v2", "version": 1, "scheme": sample["scheme"],
                     "name": v["sample_record"]["record_name"], "record": None})
    assert AESGCM(vmk).decrypt(decode(sample["dek_nonce"]), decode(sample["wrapped_dek"]), aad) == decode(v["dek"])
    for device, copy in (("a", old["copies"][0]), ("b", new["passkey_compat"][0])):
        kek = hkdf(decode(v["prf_" + device]), decode(copy["prf_salt"]), b"avault:protected-vmk:kek-passkey:v1")
        aad = None
        if device == "b":
            aad = canonical({"domain": "avault:protected-vmk:passkey-compat:v1",
                             **{k: x for k, x in copy.items() if k not in ("wrapped", "nonce")}})
            assert aad.decode() == v["compat_aad"]
        assert AESGCM(kek).decrypt(decode(copy["nonce"]), decode(copy["wrapped"]), aad) == vmk
    tag_key = hkdf(vmk, b"", b"avibe:compat-proof-key:v1")
    proof = {k: v[k] for k in ("tx_id", "old_root_sha256", "new_root_sha256", "added_copy_id")}
    tag = hmac.digest(tag_key, wire("proof", {**proof, "replace_copy_id": None}), "sha256").hex()
    assert b64(tag_key) == v["tag_key"] and tag == v["tag"] == v["stage"]["tag1"] == v["commit"]["tag2"]
