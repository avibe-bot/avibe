"""Owner custody: a second copy must survive, never just a second auth-only registration."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import shutil
import sqlite3
from itertools import product
from pathlib import Path
from time import perf_counter
from uuid import UUID

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from storage import vault_service as vs, vault_setup, vault_webauthn
from storage.models import state_meta, vault_audit, vault_auth_factors, vault_requests, vault_secrets
from storage.vault_crypto import Sealed
from tests.test_vault_passkey_change import PAST, SETUP, meta, rows
from tests.vault_passkey_change_helpers import ORIGIN, RP, PasskeyChange, b64, box, canonical, envelope
from tests.vault_webauthn_helpers import WebAuthnTestCredential
from vibe import api
from vibe.authorization import AuthorizationContext, invocation_authority

APPLE = UUID("fbfc3007-154e-4ecc-8c0b-6e020557d7bd")
MANAGED = UUID("dd4ec289-e01d-41c9-bb89-70fa845d4bf2")
ONE_PASSWORD = UUID("bada5566-a7aa-401f-bd96-45619a55120d")
UNKNOWN = UUID(int=0)
UNLISTED = UUID("44239731-2b6f-4229-8ef1-a478f71f6e58")


def digest(items):
    return hashlib.sha256(canonical(sorted(items, key=lambda r: r["record_key"]))).hexdigest()


def clear_token(vmk, base):
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=b"", info=b"avibe:vault:root-unlock-proof-key:v1").derive(vmk)
    return hmac.digest(key, b"avibe:vault:root-unlock-proof:v1\n" + hashlib.sha256(canonical(base)).hexdigest().encode(), "sha256")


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
        auth = self.post("authorize", self.assertion(context, verify=False, count=len(self.base["copies"]) + 2))
        self.authorized = auth
        self.handle, self.nonce = auth["vault_user_handle"], auth["server_nonce"]
        self.options = auth["authz_registration_options"]
        web = self.options["webauthn"]
        assert web["user"]["id"] == self.handle != self.old_user["id"]
        retained = mode == "add" or len(self.base["copies"]) == 2
        assert web.get("excludeCredentials", []) == ([{"type": "public-key", "id": self.old.credential_id_b64}] if retained else [])
        if mode == "add":
            assert "records" not in auth and "sample_record" not in auth
        else:
            headers = auth["records"]
            assert [h["record_key"] for h in headers] == sorted(records())
            assert all(set(h) == {"name", "field", "record_key", "record_meta", "wrapped_dek", "dek_nonce"} for h in headers)
            self.wraps = [{"record_key": h["record_key"], "name": h["name"], "field": h["field"],
                           "dek_nonce": b64((i + 1).to_bytes(12, "big")), "wrapped_dek": b64((i + 1).to_bytes(48, "big"))}
                          for i, h in enumerate(reversed(headers))]
            self.digest = digest(self.wraps)
        return start

    def candidate(self, provider=ONE_PASSWORD, *, revoke=False, backup_eligible=False):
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
        self.replacement = {**self.base, "copies": copies}
        if "root_meta" in self.base:
            self.replacement["root_meta"] = box(b"y" if adding else b"z")
        if len(old) == 1 and not adding:
            self.replacement["vault_user_handle"] = self.handle
        payload = {"rotation_id": self.rotation_id, "new_wrap_meta": json.dumps(self.replacement)}
        if not adding:
            payload["rewrapped_records"] = self.wraps
        if revoke:
            if "root_meta" in self.base:
                payload["rollback_root_meta"] = box(b"r")
            return {**payload, "rewrapped_digest": self.digest,
                    "rollback_clear_commitment": hashlib.sha256(clear_token(b"x" * 32, self.replacement)).hexdigest()}
        registration = self.new.registration_payload(challenge_id=self.options["challenge_id"], aaguid=provider.bytes,
                                                      backup_eligible=backup_eligible,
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


@pytest.mark.parametrize("existing,new,backup,error", [
    (APPLE, MANAGED, False, "passkey_same_store_apple"), (APPLE, APPLE, True, "passkey_same_store_apple"),
    (ONE_PASSWORD, ONE_PASSWORD, False, "passkey_same_store"), (UNLISTED, UNLISTED, True, "passkey_same_store"),
])
def test_attested_store_not_caller_provider_controls_independence(existing, new, backup, error):
    flow = Custody(aaguid=existing.bytes)
    start = flow.start("add")
    blocked = flow.candidate(new, backup_eligible=backup)
    assert flow.post("stage", blocked, 409)["code"] == error
    confirmations = {"confirm_legacy_not_apple": True, "confirm_unverified_store": True}
    assert flow.post("stage", {**blocked, **confirmations}, 409)["code"] == error
    assert start["existing_aaguid"] == str(existing)
    candidate = {**flow.candidate(UNKNOWN), "confirm_unverified_store": True}
    keys = flow.post("commit", flow.verify_candidate(candidate))["passkey"]["keys"]
    flow.base = flow.replacement
    flow.new = WebAuthnTestCredential(rp_id=RP, origin=ORIGIN, credential_id=b"third")
    assert flow.start("replace", keys[1]["id"])["surviving_aaguid"] == str(existing)
    blocked = flow.candidate(new, backup_eligible=backup)
    assert flow.post("stage", {**blocked, **confirmations}, 409)["code"] == error


def test_raw_store_match_ignores_case_whitespace_and_empty_hints():
    check = vault_webauthn.assert_independent_passkey_provider
    with pytest.raises(ValueError, match="passkey_same_store"):
        check("unknown", "unknown", existing_aaguid=f" {str(UNLISTED).upper()} ", new_aaguid=f" {UNLISTED}",
              new_backup_eligible=True, confirm_unverified_store=True)
    check("unknown", "unknown", existing_aaguid=" ", new_aaguid=" ", new_backup_eligible=True, confirm_unverified_store=True)


def test_unknown_survivor_needs_apple_confirmation_only_for_apple():
    check = vault_webauthn.assert_independent_passkey_provider
    with pytest.raises(ValueError, match="passkey_legacy_apple_unconfirmed"):
        check("unknown", "apple_passwords", confirm_unverified_store=True)
    check("unknown", "apple_passwords", confirm_legacy_not_apple=True)
    check("unknown", "1password")


@pytest.mark.parametrize("existing,new,backup", [
    (APPLE, UNLISTED, True), (None, UNLISTED, True), (UNKNOWN, UNLISTED, True), (ONE_PASSWORD, UNLISTED, True),
    (UNKNOWN, UNKNOWN, True), (UNLISTED, UNLISTED, False),
])
def test_unknown_store_requires_its_own_confirmation_and_persists_raw_aaguid(existing, new, backup):
    """AUTH-SETUP-960: refused registration can be confirmed without losing the challenge."""
    flow = Custody(aaguid=existing.bytes if existing is not None else UNKNOWN.bytes)
    if existing is None:
        with api._vault_engine().begin() as conn:
            conn.execute(vault_auth_factors.update().values(aaguid=None, provider_id=None))
    flow.start("add")
    payload = flow.candidate(new, backup_eligible=backup)
    for extra in ({}, {"confirm_unverified_store": False}, {"confirm_legacy_not_apple": True}):
        assert flow.post("stage", {**payload, **extra}, 409)["code"] == "passkey_unknown_store_unconfirmed"
    commit = flow.verify_candidate({**payload, "confirm_unverified_store": True})
    second = flow.post("commit", commit)["passkey"]["keys"][1]
    assert second["provider_id"] == "unknown" and second["independence"] == "unverified"
    saved = next(row for row in rows(vault_auth_factors) if row["id"] == second["id"])
    assert (saved["aaguid"], saved["provider_id"]) == (str(new), "unknown")


@pytest.mark.parametrize("size", [0, 1, 2])
def test_two_key_replace_authorizes_current_sample_for_revoke(size):
    """AUTH-SETUP-960: a halfway revoke skips stage, so it needs the unspliced sample now."""
    flow = Custody(aaguid=APPLE.bytes)
    populate(flow, size)
    _, target = flow.add()
    flow.start("replace", target["id"])
    sample = flow.authorized["sample_record"]
    if not size:
        assert sample is None
        return
    row = next(r for r in rows(vault_secrets) if r["name"] == "ACCOUNT")
    assert sample == {
        "record_key": row["id"] + ":", "name": row["name"], "ciphertext": row["ciphertext"],
        "nonce": row["nonce"], "wrap_meta": row["wrap_meta"],
    }
    # Headers sort by record key, but the sample is always first by secret name.
    headers = flow.authorized["records"]
    if size == 1:
        assert sample["record_key"] == headers[0]["record_key"]
    assert any(h["record_key"] == sample["record_key"] and h["field"] is None for h in headers)


def test_legacy_authorize_omits_sample_record():
    flow = Custody()
    assert "sample_record" not in flow.post("authorize", flow.begin())


def test_two_key_replace_requires_boolean_confirmation_for_unknown_store():
    flow = Custody(aaguid=APPLE.bytes)
    _, target = flow.add()
    flow.new = WebAuthnTestCredential(rp_id=RP, origin=ORIGIN, credential_id=b"third")
    flow.start("replace", target["id"])
    payload = flow.candidate(UNLISTED, backup_eligible=True)
    for invalid in (1, "true", None):
        flow.post("stage", {**payload, "confirm_unverified_store": invalid}, 400)
    assert flow.post("stage", payload, 409)["code"] == "passkey_unknown_store_unconfirmed"
    commit = flow.verify_candidate({**payload, "confirm_unverified_store": True})
    assert flow.post("commit", commit)["passkey"]["keys"][1]["provider_id"] == "unknown"


@pytest.mark.parametrize("existing", [APPLE, UNLISTED])
def test_non_backup_security_key_needs_no_confirmation_even_for_matching_model(existing):
    flow = Custody(aaguid=existing.bytes)
    flow.start("add")
    payload = flow.candidate(UNLISTED)
    payload["registration"]["credential"]["response"]["transports"] = ["usb"]
    second = flow.post("commit", flow.verify_candidate(payload))["passkey"]["keys"][1]
    assert second["provider_id"] == "security_key" and second["independence"] == "verified"


@pytest.mark.parametrize("legacy_wire", [False, True])
def test_single_replace_rejects_store_confirmation_fields(legacy_wire):
    flow = Custody()
    if legacy_wire:
        payload = flow.authorize(flow.begin())
    else:
        flow.start("replace")
        payload = flow.candidate(UNLISTED)
    for flag in ("confirm_legacy_not_apple", "confirm_unverified_store"):
        for value in (False, True):
            assert flow.post("stage", {**payload, flag: value}, 400)["code"] == "invalid_request"
    flow.post("stage", payload)


def test_single_replace_skips_store_checks_and_legacy_begin_shape_is_unchanged():
    flow = Custody(aaguid=UNLISTED.bytes)
    assert set(flow.post("begin", {})) == {"ok", "rotation_id", "context", "wrap_meta"}
    assert flow.start("replace")["surviving_aaguid"] is None
    flow.post("commit", flow.verify_candidate(flow.candidate(UNLISTED, backup_eligible=True)))
    only, = rows(vault_auth_factors)
    assert (only["aaguid"], only["provider_id"]) == (str(UNLISTED), "unknown")


def test_rotation_retries_display_tag_collisions_and_preserves_the_begin_label(monkeypatch):
    """AUTH-SETUP-960: both retained and outgoing keys reserve their display tags."""
    flow = Custody(aaguid=APPLE.bytes)
    original_tag = flow.old_user["name"][-4:]
    assert flow.status()["keys"][0]["name_tag"] == original_tag
    config = api.V2Config.default()
    cloud = config.remote_access.vibe_cloud
    cloud.enabled, cloud.public_url = True, "https://test-app.avibe.bot"
    monkeypatch.setattr(api.V2Config, "load", lambda: config)

    # Force a short-tag collision between distinct handles, not a repeated user id.
    fresh = vs.rotation.fresh_handle
    tag = vs._webauthn_name_tag
    collisions = {}

    def collide_once(*args):
        handle = fresh(*args)
        if pending:
            collisions[handle] = pending.pop()
        return handle

    monkeypatch.setattr(vs.rotation, "fresh_handle", collide_once)
    monkeypatch.setattr(vs, "_webauthn_name_tag", lambda h: collisions.get(h, tag(h)))
    pending = [original_tag]
    first, second = flow.add()
    assert first["name_tag"] == original_tag != second["name_tag"]
    assert second["name_tag"] == flow.options["webauthn"]["user"]["name"][-4:]
    assert flow.options["webauthn"]["user"]["displayName"] == "Avibe Test · test-app"
    pending = [original_tag, second["name_tag"]]
    flow.mode = "replace"
    start = flow.post("begin", {"mode": "replace", "target_factor_id": second["id"]})
    flow.rotation_id = start["rotation_id"]
    cloud.public_url = "https://different.example"
    auth = flow.post("authorize", flow.assertion(start["context"], verify=False, count=4))
    user = auth["authz_registration_options"]["webauthn"]["user"]
    assert user["name"].startswith("avibe-test-app-")
    assert not pending and user["name"][-4:] not in (original_tag, second["name_tag"])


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
        begin = flow.start(mode, target["id"])
        assert begin["surviving_provider_id"] is begin["surviving_aaguid"] is None
    else:
        begin = flow.start(mode)
        assert begin["existing_provider_id"] is begin["existing_aaguid"] is None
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
    for pair in ([a, b, b], [a, {**b, "nonce": a["nonce"]}], [a, a]):
        bad = {**flow.replacement, "copies": pair}
        with pytest.raises(vault_setup.SetupMetadataError):
            vault_setup.base_wrap_meta(bad)
        flow.post("stage", {**payload, "new_wrap_meta": json.dumps(bad)}, 409)
    for pair in ([a, {**b, "prf_salt": b64(b"q" * 32)}], [b, a], [{**a, "wrapped": b64(b"f" * 48)}, b]):
        flow.post("stage", {**payload, "new_wrap_meta": json.dumps({**flow.replacement, "copies": pair})}, 409)


ROLLBACK = "vault.passkey_revoke_rollback.v1"


def pending_revoke():
    flow = Custody()
    _, target = flow.add()
    flow.start("replace", target["id"])
    flow.post("revoke", flow.candidate(revoke=True))
    return flow


def disk_counts(marker):
    db = Path(api._vault_engine().url.database)
    wal = Path(str(db) + "-wal")
    return tuple(path.read_bytes().count(marker.encode()) if path.exists() else 0 for path in (db, wal))


@pytest.mark.parametrize("operation", ["legacy", "single", "replace", "revoke"])
def test_cutover_erases_retired_wraps_from_database_and_wal(operation):
    """Scan writes made under this policy. Previously freed SQLite fragments
    require separate offline compaction; that cannot scrub earlier backups.
    """
    flow = Custody()
    if operation == "legacy":
        final = flow.stage(flow.authorize(flow.begin()))
    else:
        target = None
        if operation != "single":
            _, second = flow.add()
            target = second["id"]
            with api._vault_engine().begin() as conn:
                for i in range(11):
                    vs.create_secret(conn, name=f"ROW{i}", protection="protected", sealed=Sealed(**envelope(flow.base)),
                                     fields=[{"name": "extra", "sealed": Sealed(**envelope(flow.base))}])
            flow.new = WebAuthnTestCredential(rp_id=RP, origin=ORIGIN, credential_id=b"third")
        flow.start("replace", target)
        final = flow.candidate(revoke=True) if operation == "revoke" else flow.verify_candidate(flow.candidate())
    engine = api._vault_engine()
    retired = flow.base["copies"][-1]["wrapped"]
    old_dek = json.loads(rows(vault_secrets)[0]["wrap_meta"])["wrapped_dek"]
    # Materialize the old pages in both files. Do not close the pool or run a
    # checkpoint after the request: either would mask missing product cleanup.
    with engine.begin() as conn:
        busy, frames, copied = conn.exec_driver_sql("PRAGMA wal_checkpoint(PASSIVE)").one()
        assert not busy and frames == copied > 0
        conn.exec_driver_sql("PRAGMA secure_delete = OFF")
    assert min(disk_counts(retired)) > 0 and min(disk_counts(old_dek)) > 0
    result = flow.post("revoke" if operation == "revoke" else "commit", final)
    assert disk_counts(retired) == (0, 0)
    if operation == "revoke":
        # The live backup shares a state_meta page with WAL housekeeping.
        # Its header can recur in new WAL frames until proof clears it.
        assert disk_counts(old_dek)[0] > 0
        assert {h["wrapped_dek"] for h in meta(ROLLBACK)["old_dek_headers"].values()} == {old_dek}
        flow.post("/api/vault/passkey/verified", {
            "factor_id": result["passkey"]["keys"][0]["id"], "device_class": "macos", "browser_family": "chrome",
            "source_surface": "web", "rollback_clear_proof": clear_token(b"x" * 32, flow.replacement).hex(),
        })
        assert disk_counts(flow.base["copies"][0]["wrapped"]) == (0, 0)
    # Legacy v1 rotates only the passkey, not the VMK or its live DEK header.
    assert disk_counts(old_dek) == ((1, 0) if operation == "legacy" else (0, 0))


def test_reset_without_rollback_erases_retired_wrap_from_database_and_wal():
    flow = Custody()
    api.delete_vault_secret("ACCOUNT")
    assert meta(ROLLBACK) is None
    marker = flow.base["copies"][0]["wrapped"]
    with api._vault_engine().connect() as conn:
        assert conn.exec_driver_sql("PRAGMA wal_checkpoint(PASSIVE)").one()[0] == 0
    assert min(disk_counts(marker)) > 0
    flow.post("/api/vault/passkey/reset", {})
    assert disk_counts(marker) == (0, 0)


def test_approved_delete_immediately_erases_pruned_rollback_header():
    pending_revoke()
    header, = meta(ROLLBACK)["old_dek_headers"].values()
    with api._vault_engine().begin() as conn:
        request = vs.create_delete_request(conn, "ACCOUNT")
    assert disk_counts(header["wrapped_dek"])[0] > 0
    api.approve_vault_delete_request(request["id"])
    assert meta(ROLLBACK)["old_dek_headers"] == {}
    assert disk_counts(header["wrapped_dek"]) == (0, 0)


@pytest.mark.parametrize("mode", ["OFF", "FAST", "ON"])
def test_secure_delete_restores_connection_setting_on_success_and_refusal(mode):
    flow = Custody()
    with api._vault_engine().begin() as conn:
        prior = conn.exec_driver_sql(f"PRAGMA secure_delete = {mode}").scalar_one()
        vs.create_secret(conn, name="SECOND", protection="protected", sealed=Sealed(**envelope(flow.base)))
        assert conn.exec_driver_sql("PRAGMA secure_delete").scalar_one() == prior
        with pytest.raises(vs.VaultPasskeyResetError):
            vs.reset_vault_passkey(conn)
        assert conn.exec_driver_sql("PRAGMA secure_delete").scalar_one() == prior


def test_busy_passkey_checkpoint_retries_without_a_secret_name(monkeypatch):
    flow = Custody()
    populate(flow, 0)
    flow.start("replace")
    final = flow.verify_candidate(flow.candidate())
    engine = api._vault_engine()
    retries = []
    monkeypatch.setattr(api, "schedule_vault_wal_cleanup_retry", retries.append)
    with sqlite3.connect(engine.url.database) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM state_meta").fetchone()
        flow.post("commit", final)
        assert retries == [engine]
        with engine.connect() as conn:
            assert vs.wal_cleanup_owed_diagnostics(conn)["pending"]
    assert not api.run_pending_vault_wal_cleanup(engine)["pending"]
    with engine.connect() as conn:
        assert vs.read_wal_cleanup_owed(conn) is None


@pytest.mark.parametrize("entry", ["status", "add", "replace"])
def test_older_binary_rotation_supersedes_pending_revoke(entry, monkeypatch):
    flow = pending_revoke()
    backup = meta(ROLLBACK)
    # The older writer implements the released single-key ceremony but knows
    # nothing about the rollback slot. Leave its bytes in place throughout.
    flow.mode = None
    flow.base = flow.replacement
    flow.new = WebAuthnTestCredential(rp_id=RP, origin=ORIGIN, credential_id=b"third")
    with monkeypatch.context() as patch:
        patch.setattr(vs, "_rollback_pending", lambda conn: False)
        patch.setattr(vs, "_expire_superseded_rollback", lambda conn, rp_id: None)
        flow.post("commit", flow.stage(flow.authorize(flow.begin(count=6))))
    assert meta(ROLLBACK) == backup
    retired = [backup["old_surviving_copy"]["wrapped"], next(iter(backup["old_dek_headers"].values()))["wrapped_dek"]]
    assert all(sum(disk_counts(marker)) for marker in retired)
    if entry != "status":
        assert flow.post("begin", {"mode": entry})["mode"] == entry
    status = flow.status()
    assert status["can_change"] and status["can_add"] and not status["revoke_rollback_pending"]
    assert meta(ROLLBACK) is None
    assert all(disk_counts(marker) == (0, 0) for marker in retired)
    event, = [r for r in rows(vault_audit) if r["event"] == "vault-passkey-revoke-rollback-superseded"]
    assert json.loads(event["delivery"]) == {"old_new_root_sha256": backup["new_root_sha256"],
                                          "active_root_sha256": hashlib.sha256(canonical(flow.replacement)).hexdigest()}


def test_invalid_or_inconsistent_root_never_supersedes_revoke():
    flow = pending_revoke()
    backup = meta(ROLLBACK)
    setup = meta(SETUP)
    for raw in ("{", json.dumps({**setup, "wrap_meta": json.dumps(flow.old.wrap_meta())}), None):
        with api._vault_engine().begin() as conn:
            match = state_meta.c.key == SETUP
            conn.execute(state_meta.delete().where(match) if raw is None else state_meta.update().where(match).values(value_json=raw))
        assert flow.status()["revoke_rollback_pending"]
        assert flow.post("begin", {"mode": "add"}, 409)["code"] == "revoke_rollback_pending"
        assert meta(ROLLBACK) == backup
    assert not any(r["event"] == "vault-passkey-revoke-rollback-superseded" for r in rows(vault_audit))


@pytest.mark.parametrize("raw", [
    "{", "[]", "{}", '{"old_dek_headers":5}', '{"old_dek_headers":[]}', "[" * 2000 + "]" * 2000,
], ids=["broken", "list", "missing", "number", "headers-list", "too-deep"])
def test_unreadable_rollback_never_blocks_protected_edits_or_deletes(raw):
    flow = Custody()
    _, target = flow.add()
    populate(flow, 2)
    flow.start("replace", target["id"])
    flow.post("revoke", flow.candidate(revoke=True))
    sealed = Sealed(**{**envelope(flow.replacement), "ciphertext": b64(b"j" * 48)})
    with api._vault_engine().begin() as conn:
        conn.execute(state_meta.update().where(state_meta.c.key == ROLLBACK).values(value_json=raw))
        vs.rotate_secret(conn, "ACCOUNT", sealed)
        updated = vs.update_secret_field(conn, "ROW1", "other", sealed, record="ROW1.other")
        vs.update_secret_fields(conn, "ROW1", expected_updated_at=updated["updated_at"], values=[
            {"field": "value", "record": "ROW1", "sealed": sealed},
        ])
        vs.remove_secret_field(conn, "ROW1", "other")
        vs.delete_secret(conn, "ACCOUNT")
    remaining, = rows(vault_secrets)
    assert remaining["name"] == "ROW1" and remaining["ciphertext"] == sealed.ciphertext and not remaining["fields"]
    assert next(r for r in rows(state_meta) if r["key"] == ROLLBACK)["value_json"] == raw
    assert flow.status()["revoke_rollback_pending"]
    events = [r for r in rows(vault_audit) if r["event"] == "vault-passkey-revoke-rollback-unreadable"]
    assert len(events) == 5 and all(json.loads(r["delivery"]) == {} for r in events)


def test_pending_revoke_prunes_only_overwritten_headers_in_edit_transaction():
    flow = Custody()
    _, target = flow.add()
    populate(flow, 6)
    flow.start("replace", target["id"])
    flow.post("revoke", flow.candidate(revoke=True))
    before = meta(ROLLBACK)
    sealed = Sealed(**{**envelope(flow.replacement), "ciphertext": b64(b"j" * 48)})
    updated = next(row["updated_at"] for row in rows(vault_secrets) if row["name"] == "ROW5")

    def edit(conn):
        vs.rotate_secret(conn, "ROW1", sealed)
        vs.update_secret_field(conn, "ROW2", "value", sealed, record="ROW2")
        vs.update_secret_field(conn, "ROW3", "other", sealed, record="ROW3.other")
        vs.update_secret_fields(conn, "ROW5", expected_updated_at=updated, default_field="login", values=[
            {"field": "login", "record": "ROW5", "sealed": sealed},
            {"field": "other", "record": "ROW5.other", "sealed": sealed},
        ])

    with pytest.raises(RuntimeError, match="abort edits"):
        with api._vault_engine().begin() as conn:
            edit(conn)
            raise RuntimeError("abort edits")
    assert meta(ROLLBACK) == before
    with api._vault_engine().begin() as conn:
        edit(conn)
    for key in ("id1:", "id2:", "id3:other", "id5:", "id5:other"):
        del before["old_dek_headers"][key]
    assert meta(ROLLBACK) == before


def test_stored_single_copy_keeps_legacy_decoding_and_strict_hd_encoding():
    from storage import vault_protected_hd

    base = WebAuthnTestCredential().wrap_meta()
    copy = base["copies"][0]
    del copy["credential_id"]
    copy["prf_salt"] = copy["prf_salt"].rstrip("=")
    assert vault_setup.base_wrap_meta(base) == base
    with pytest.raises(ValueError):
        vault_protected_hd.root_meta(json.dumps(base))
    copy["prf_salt"] = "short"
    with pytest.raises(vault_setup.SetupMetadataError):
        vault_setup.base_wrap_meta(base)


@pytest.mark.parametrize("revoke", [False, True])
@pytest.mark.parametrize("damage", [{"nonce": "bad"}, {"credential_id": ""}, {"prf_salt": b64(b"x" * 32)}])
def test_only_the_discarded_copy_may_be_damaged(revoke, damage):
    flow = Custody()
    first, second = flow.add()
    flow.base["copies"][1].update(damage)
    setup = meta(SETUP)
    with api._vault_engine().begin() as conn:
        setup["wrap_meta"] = json.dumps(flow.base)
        conn.execute(state_meta.update().where(state_meta.c.key == SETUP).values(value_json=json.dumps(setup)))
        conn.execute(vault_secrets.update().values(wrap_meta=envelope(flow.base)["wrap_meta"]))
    assert flow.status()["key_count"] == 2
    if "prf_salt" in damage:
        create = {"name": "SAME_ROOT", "protection": "protected", "sealed": envelope(flow.base)}
        flow.post("/api/vault/secrets", create)
        flow.post("/api/vault/secrets", {**create, "name": "DRIFT", "sealed": envelope(flow.old.wrap_meta())}, 409)
    else:
        flow.post("begin", {"mode": "replace", "target_factor_id": first["id"]}, 409)
    flow.new = WebAuthnTestCredential(rp_id=RP, origin=ORIGIN, credential_id=b"fresh")
    flow.start("replace", second["id"])
    payload = flow.candidate(revoke=revoke)
    if revoke:
        flow.post("revoke", payload)
    else:
        flow.post("commit", flow.verify_candidate(payload))
    assert json.loads(meta(SETUP)["wrap_meta"]) == flow.replacement
    assert all(vault_setup.base_wrap_meta(wrap) == flow.replacement for _, _, wrap in records().values())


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
    assert snapshot() == before and len(before[0]) == 19 and meta(ROLLBACK) is None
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
    if revoke:
        backup = meta(ROLLBACK)
        assert backup == {
            "surviving_factor_id": second["id"], "old_root_sha256": hashlib.sha256(canonical(flow.base)).hexdigest(),
            "new_root_sha256": hashlib.sha256(canonical(flow.replacement)).hexdigest(),
            "clear_token_sha256": payload["rollback_clear_commitment"], "old_root_meta": payload["rollback_root_meta"],
            "old_surviving_copy": flow.base["copies"][1], "rp_id": RP, "vault_user_handle": flow.base["vault_user_handle"],
            "old_dek_headers": {k: {f: m[f] for f in ("dek_nonce", "wrapped_dek")} for k, (_, _, m) in before.items()},
            "created_at": backup["created_at"],
        }
        assert backup["created_at"] and lost.credential_id_b64 not in json.dumps(backup)
        verified = "/api/vault/passkey/verified"
        notice = {"factor_id": second["id"], "device_class": "macos", "browser_family": "chrome", "source_surface": "web"}
        opened = {**notice, "root_sha256": backup["new_root_sha256"],
                  "rollback_clear_proof": clear_token(b"x" * 32, flow.replacement).hex()}
        for invalid in ({"factor_id": first["id"]}, {"root_sha256": backup["old_root_sha256"]},
                        {"rollback_clear_proof": backup["clear_token_sha256"]}):
            assert flow.post(verified, {**opened, **invalid}, 403)["code"] == "proof_mismatch"
        for field in ("root_sha256", "rollback_clear_proof"):
            flow.post(verified, {**opened, field: "X" * 64}, 400)
        flow.post(verified, {**notice, "root_sha256": backup["new_root_sha256"]})
        flow.post(verified, notice)
        flow.post("/api/vault/passkey/drifted", {"factor_id": second["id"]})
        assert meta(ROLLBACK) == backup
        flow.post(verified, opened)
        flow.post(verified, opened)
        flow.post(verified, {**opened, "rollback_clear_proof": "!"}, 400)
        assert meta(ROLLBACK) is None
        assert sum(r["event"] == "vault-passkey-revoke-rollback-cleared" for r in rows(vault_audit)) == 1
    after = records()
    assert after.keys() == before.keys() and len(after) == len(flow.wraps) == 450
    for item in flow.wraps:
        key = item["record_key"]
        assert after[key][:2] == before[key][:2]
        assert after[key][2] == {**before[key][2], **flow.replacement,
                                 "wrapped_dek": item["wrapped_dek"], "dek_nonce": item["dek_nonce"]}


def test_revoke_survivor_only_recovery_preserves_daemon_pin_and_skips_edited_and_new_records():
    """Real sandbox AADs, synthetic PRF inputs. No VMK or PRF goes over HTTP."""
    decode = base64.b64decode
    flow = Custody()
    first, second = flow.add()
    old, new = b"o" * 32, b"n" * 32
    pinned = api.get_vault_sandbox_root_metadata()["root_metadata"]
    assert flow.key in pinned["daemon"]["verificationKeys"]

    def kek(prf, copy):
        return AESGCM(HKDF(algorithm=hashes.SHA256(), length=32, salt=decode(copy["prf_salt"]),
                           info=b"avault:protected-vmk:kek-passkey:v1").derive(prf))

    def root_aad(base):
        return canonical({"domain": "avault:protected-root-meta:v1", "vault": {k: v for k, v in base.items() if k != "root_meta"}})

    def seal_root(vmk, nonce, base):
        return {"v": 1, "nonce": b64(nonce), "ciphertext": b64(AESGCM(vmk).encrypt(nonce, canonical(pinned), root_aad(base)))}

    for copy, prf in zip(flow.base["copies"], (b"a" * 32, b"b" * 32), strict=True):
        copy["wrapped"] = b64(kek(prf, copy).encrypt(decode(copy["nonce"]), old, None))
    flow.base["root_meta"] = seal_root(old, b"1" * 12, flow.base)
    def aad(name):
        return canonical({"domain": "avault:protected-record:aad:v2", "name": name, "scheme": "machine-aesgcm-v1",
                          "version": 1, "record": {"kind": "static"}})

    def seal(name, plaintext, base, vmk, dek, nonce):
        sealed = envelope(base)
        wrap = json.loads(sealed["wrap_meta"])
        wrap.update(dek_nonce=b64(nonce), wrapped_dek=b64(AESGCM(vmk).encrypt(nonce, dek, aad(name))))
        sealed.update(wrap_meta=json.dumps(wrap), ciphertext=b64(AESGCM(dek).encrypt(decode(sealed["nonce"]), plaintext, aad(name))))
        return sealed

    def decrypt(row, vmk, header):
        context = aad(row["name"])
        dek = AESGCM(vmk).decrypt(decode(header["dek_nonce"]), decode(header["wrapped_dek"]), context)
        return AESGCM(dek).decrypt(decode(row["nonce"]), decode(row["ciphertext"]), context)

    deks = {"ACCOUNT": b"d" * 32, "EDITED": b"e" * 32}
    sealed = seal("ACCOUNT", b"fixture", flow.base, old, deks["ACCOUNT"], b"d" * 12)
    setup = {**meta(SETUP), "wrap_meta": json.dumps(flow.base)}
    with api._vault_engine().begin() as conn:
        conn.execute(state_meta.update().where(state_meta.c.key == SETUP).values(value_json=json.dumps(setup)))
        conn.execute(vault_secrets.update().values(**sealed))
    flow.post("/api/vault/secrets", {"name": "EDITED", "protection": "protected",
              "sealed": seal("EDITED", b"before", flow.base, old, deks["EDITED"], b"e" * 12)})
    flow.start("replace", second["id"])
    payload = flow.candidate(revoke=True)
    kept, removed = flow.base["copies"]
    survivor_base = {**flow.base, "copies": [kept]}
    renewed, = flow.replacement["copies"]
    renewed["wrapped"] = b64(kek(b"a" * 32, renewed).encrypt(decode(renewed["nonce"]), new, None))
    flow.replacement["root_meta"] = seal_root(new, b"2" * 12, flow.replacement)
    for header in flow.wraps:
        name = header["name"]
        header["wrapped_dek"] = b64(AESGCM(new).encrypt(decode(header["dek_nonce"]), deks[name], aad(name)))
    payload.update(new_wrap_meta=json.dumps(flow.replacement), rewrapped_digest=digest(flow.wraps),
                   rollback_root_meta=seal_root(old, b"3" * 12, survivor_base),
                   rollback_clear_commitment=hashlib.sha256(clear_token(new, flow.replacement)).hexdigest())
    flow.post("revoke", payload)
    unpruned = meta(ROLLBACK)["old_dek_headers"]
    edited = seal("EDITED", b"after", flow.replacement, new, b"f" * 32, b"f" * 12)
    changed = next(row for row in rows(vault_secrets) if row["name"] == "EDITED")
    stale_dek = unpruned[changed["id"] + ":"]["wrapped_dek"]
    assert sum(disk_counts(stale_dek)) > 0
    flow.post("/api/vault/secrets/EDITED/fields", {"expected_updated_at": changed["updated_at"],
              "values": [{"field": "value", "record": "EDITED", "sealed": edited}]})
    assert disk_counts(stale_dek) == (0, 0)
    flow.post("/api/vault/secrets", {"name": "NEW", "protection": "protected",
              "sealed": seal("NEW", b"created", flow.replacement, new, b"g" * 32, b"g" * 12)})
    backup = meta(ROLLBACK)
    assert removed["wrapped"] not in json.dumps(backup) and removed["credential_id"] not in json.dumps(backup)
    saved = backup["old_surviving_copy"]
    restored = {"v": 1, "rp_id": backup["rp_id"], "vault_user_handle": backup["vault_user_handle"], "copies": [saved]}
    opened = kek(b"a" * 32, saved).decrypt(decode(saved["nonce"]), decode(saved["wrapped"]), None)
    box = backup["old_root_meta"]
    assert json.loads(AESGCM(opened).decrypt(decode(box["nonce"]), decode(box["ciphertext"]), root_aad(restored))) == pinned
    restored["root_meta"] = box
    live = {r["name"]: r for r in rows(vault_secrets)}
    assert backup["old_dek_headers"].keys() == {live["ACCOUNT"]["id"] + ":"}
    # Model offline recovery on a copy, including an older writer that did not
    # prune. Never splice a header unless the current ciphertext authenticates.
    for headers in (backup["old_dek_headers"], unpruned):
        recovered, skipped = live.copy(), set()
        for name, row in live.items():
            try:
                header = headers[row["id"] + ":"]
                decrypt(row, opened, header)
            except (KeyError, InvalidTag):
                skipped.add(name)
                continue
            wrap = {**json.loads(row["wrap_meta"]), **restored, **header}
            recovered[name] = {**row, "wrap_meta": json.dumps(wrap)}
        assert skipped == {"EDITED", "NEW"}
        assert all(recovered[name] == live[name] for name in skipped)
        account = recovered["ACCOUNT"]
        assert vault_setup.base_wrap_meta(account["wrap_meta"]) == restored
        assert decrypt(account, opened, json.loads(account["wrap_meta"])) == b"fixture"
    current = json.loads(meta(SETUP)["wrap_meta"])
    copy, = current["copies"]
    opened_new = kek(b"a" * 32, copy).decrypt(decode(copy["nonce"]), decode(copy["wrapped"]), None)
    for name, value in (("EDITED", b"after"), ("NEW", b"created")):
        assert decrypt(live[name], opened_new, json.loads(live[name]["wrap_meta"])) == value
    flow.post("/api/vault/passkey/verified", {"factor_id": first["id"], "device_class": "macos", "browser_family": "chrome",
              "source_surface": "web", "rollback_clear_proof": clear_token(opened_new, current).hex()})
    assert meta(ROLLBACK) is None


def test_revoke_requires_bounded_fresh_resealed_metadata_and_clear_commitment(monkeypatch):
    from storage import vault_passkey_change as rotation

    flow = Custody()
    _, target = flow.add()
    flow.start("replace", target["id"])
    payload = flow.candidate(revoke=True)
    for k in ("rollback_root_meta", "rollback_clear_commitment"):
        flow.post("revoke", {key: value for key, value in payload.items() if key != k}, 400)
    flow.post("revoke", {**payload, "rollback_clear_commitment": "A" * 64}, 400)
    for bad in (flow.base["root_meta"], flow.replacement["root_meta"], {**box(b"r"), "other": 1},
                {**box(b"r"), "v": True}, {**box(b"r"), "ciphertext": "not-base64"}, {**box(b"r"), "nonce": b64(b"bad")}):
        flow.post("revoke", {**payload, "rollback_root_meta": bad}, 400)
    before = snapshot()
    with monkeypatch.context() as patch:
        patch.setattr(rotation, "MAX_ROLLBACK_BYTES", 10)
        assert flow.post("revoke", payload, 409)["code"] == "rollback_too_large"
    assert snapshot() == before and meta(ROLLBACK) is None
    flow.post("revoke", payload)


def test_unpinned_revoke_forbids_a_rollback_box():
    flow = Custody()
    _, second = flow.add()
    del flow.base["root_meta"]
    flow.key = None
    setup = {**meta(SETUP), "wrap_meta": json.dumps(flow.base)}
    with api._vault_engine().begin() as conn:
        conn.execute(state_meta.update().where(state_meta.c.key == SETUP).values(value_json=json.dumps(setup)))
        conn.execute(vault_secrets.update().values(wrap_meta=envelope(flow.base)["wrap_meta"]))
    flow.start("replace", second["id"])
    payload = flow.candidate(revoke=True)
    flow.post("revoke", {**payload, "rollback_root_meta": box(b"r")}, 400)
    flow.post("revoke", payload)
    assert "old_root_meta" not in meta(ROLLBACK)


def test_pending_revoke_blocks_custody_prunes_deletions_and_clears_on_empty_reset():
    flow = Custody()
    _, target = flow.add()
    populate(flow, 6)
    survivor = flow.status()["keys"][0]["id"]
    for fid in (survivor, target["id"]):
        flow.post("/api/vault/passkey/drifted", {"factor_id": fid})
    flow.start("replace", target["id"])
    status = flow.post("revoke", flow.candidate(revoke=True))["passkey"]
    assert meta("vault.settings.v1")["drifted_since"] == {survivor: status["keys"][0]["drifted_at"]}
    assert status["revoke_rollback_pending"] and not status["can_change"] and not status["can_add"]
    assert status["change_blocked_reason"] == status["add_blocked_reason"] == "revoke_rollback_pending"
    for payload in ({}, {"mode": "add"}, {"mode": "replace"}):
        assert flow.post("begin", payload, 409)["code"] == "revoke_rollback_pending"
    assert flow.post("/api/vault/passkey/reset", {}, 409)["code"] == "vault_passkey_reset_protected_items_exist"
    before = meta(ROLLBACK)
    with pytest.raises(RuntimeError, match="abort pruning"):
        with api._vault_engine().begin() as conn:
            vs.remove_secret_field(conn, "ROW1", "other")
            vs.delete_secret(conn, "ROW3")
            raise RuntimeError("abort pruning")
    assert meta(ROLLBACK) == before
    with api._vault_engine().begin() as conn:
        vs.remove_secret_field(conn, "ROW1", "other")
        vs.delete_secret(conn, "ROW3")
    assert meta(ROLLBACK)["old_dek_headers"].keys() == before["old_dek_headers"].keys() - {"id1:other", "id3:", "id3:other"}
    row5 = next(r for r in rows(vault_secrets) if r["name"] == "ROW5")
    with api._vault_engine().begin() as conn:
        vs.update_secret_fields(conn, "ROW5", expected_updated_at=row5["updated_at"], remove=["other"])
    assert "id5:other" not in meta(ROLLBACK)["old_dek_headers"] and "id5:" in meta(ROLLBACK)["old_dek_headers"]
    for row in rows(vault_secrets):
        api.delete_vault_secret(row["name"])
    assert meta(ROLLBACK)["old_dek_headers"] == {}
    flow.post("/api/vault/passkey/reset", {})
    assert meta(ROLLBACK) is None
    event, = [r for r in rows(vault_audit) if r["event"] == "vault-passkey-reset"]
    assert json.loads(event["delivery"])["cleared_revoke_rollback"] is True
    assert "drifted_since" not in meta("vault.settings.v1")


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


def test_drifted_at_tracks_first_report_not_assertions_or_repeat_reports():
    flow = Custody()
    factor_id = flow.status()["keys"][0]["id"]
    payload = {"factor_id": factor_id}
    drifted = "/api/vault/passkey/drifted"
    first = flow.post(drifted, payload)["key"]["drifted_at"]
    assert first and first == rows(vault_auth_factors)[0]["updated_at"]
    # Add accepts a real assertion from the original factor, updating its
    # counter and timestamp without proving that the reported drift is gone.
    original, other = flow.add()
    factor = next(row for row in rows(vault_auth_factors) if row["id"] == factor_id)
    assert factor["sign_count"] == 3 and factor["updated_at"] != first
    assert original["drifted_at"] == first and other["drifted_at"] is None
    assert flow.post(drifted, payload)["key"]["drifted_at"] == first
    assert flow.status()["keys"][0]["drifted_at"] == first
    verified = flow.post("/api/vault/passkey/verified", {**payload, "device_class": "macos",
                         "browser_family": "chrome", "source_surface": "web"})
    assert verified["key"]["drifted_at"] is None and flow.status()["keys"][0]["drifted_at"] is None
    assert "drifted_since" not in meta("vault.settings.v1")


def test_legacy_timestamp_private_verified_counts_and_bounded_surface_enum():
    flow = Custody()
    assert flow.status()["single_key_notice_dismissed"] is True
    with api._vault_engine().begin() as conn:
        conn.execute(vault_auth_factors.update().values(user_handle="malformed"))
    assert flow.status()["keys"][0]["name_tag"] is None
    with api._vault_engine().begin() as conn:
        conn.execute(state_meta.delete().where(state_meta.c.key == "vault.settings.v1"))
        conn.execute(vault_auth_factors.update().values(aaguid=None, provider_id=None, status=None, user_handle=None,
                                                         last_verified_at=None, created_at=PAST))
    assert flow.status()["single_key_notice_dismissed"] is False
    key, = flow.status()["keys"]
    assert key == {"id": key["id"], "provider_id": None, "independence": "unverified", "created_at": PAST,
                   "last_verified_at": None, "drifted_at": None, "status": "active", "verified_device_count": 0,
                   "verified_browser_count": 0, "is_legacy": True, "name_tag": None}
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
    (str(UNLISTED), "unknown"),
])
def test_closed_provider_vectors_and_hardware_exception(aaguid, provider):
    def classify(backup, transports):
        reg = vault_webauthn.VerifiedRegistration("id", "key", -7, 1, aaguid, backup)
        return vault_webauthn.passkey_provider(reg, transports)

    assert classify(True, ["usb"]) == classify(False, ["internal", "usb"]) == provider
    assert classify(False, ["nfc"]) == ("security_key" if provider == "unknown" else provider)


def test_store_classification_ignores_transport_and_aaguid_case():
    apple = vault_webauthn.VerifiedRegistration("id", "key", -7, 1, str(APPLE).upper(), False)
    unlisted = vault_webauthn.VerifiedRegistration("id", "key", -7, 1, str(UNLISTED), False)
    assert vault_webauthn.passkey_provider(apple, ["usb"]) == "apple_passwords"
    assert vault_webauthn.passkey_provider(unlisted, ["INTERNAL", "usb"]) == "unknown"
    assert vault_webauthn.passkey_provider(unlisted, ["USB"]) == "security_key"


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
