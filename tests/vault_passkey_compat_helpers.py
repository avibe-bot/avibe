"""Synthetic Owner HTTP driver. All inputs are public test vectors or disposable keys."""
from __future__ import annotations

import base64
import hashlib
import json
import re
from pathlib import Path

from tests.vault_passkey_change_helpers import RP, PasskeyChange, b64, box, canonical
from vibe import vault_sandbox_release

PAIR = "https://pair.sandbox.avibe.bot"
PATH = "/api/vault/passkey-compat/"
DIAG = "/api/vault/passkey-diagnostics"
VECTOR = json.loads((Path(__file__).parent / "fixtures/passkey_compat_wire_vectors.json").read_text())
BUILD = "a" * 64
SRI = "sha256-" + b64(bytes(32))
PIN = {"origin": PAIR, "rpId": RP, "buildHash": BUILD, "manifestHash": SRI,
       "resources": {f"/v/{BUILD}/index.html": SRI}}


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def entry(primary, index=1):
    return {"v": 1, "device_class": "ios", "created_at": "2026-12-26T14:00:00Z",
            "copy_id": base64.urlsafe_b64encode(bytes([index]) * 16).decode().rstrip("="),
            "kdf": primary["kdf"], "prf_salt": primary["prf_salt"], "credential_id": primary["credential_id"],
            "nonce": b64(bytes([index + 9]) * 12), "wrapped": b64(bytes([index + 8]) * 48)}


class Pairing:
    def __init__(self, monkeypatch, legacy=False):
        monkeypatch.setattr(vault_sandbox_release, "PAIRING_PIN", PIN)
        self.flow = PasskeyChange(legacy=legacy)
        self.flow.old.origin = PAIR
        self.count = 1

    def call(self, action, body=None, token=None, status=200):
        path = action if action.startswith("/") else PATH + action
        headers = dict(self.flow.headers)
        if token is not None:
            headers["X-Avibe-Compat-Token"] = token
        if body is None:
            response = self.flow.client.get(path, headers=headers)
        else:
            response = self.flow.client.post(path, json=body, headers=headers)
        assert response.headers["Cache-Control"] == "no-store"
        assert response.status_code == status, (action, response.status_code, response.get_json())
        return response.get_json()

    def active(self, phase, token=None):
        status = self.call("status", token=token)
        assert set(status) == {"current_root_sha256", "compat_copy_ids", "active_tx"}
        slot = status["active_tx"]
        assert slot["state"] == phase and slot["tx_id"] == self.tx and slot["expires_at"] == self.expiry
        if not token and phase != "awaiting_helper":
            assert set(slot) == {"state", "tx_id", "expires_at"}
        return slot

    def begin(self, device="ios"):
        prepared = self.call("prepare")
        assert prepared["eligible"], prepared["blocked_reason"]
        self.base = json.loads(prepared["wrap_meta"])
        self.old = digest(self.base)
        assert self.old == prepared["old_root_sha256"]
        self.factor = prepared["factor"]
        value = {"old_root_sha256": self.old, "credential_id": self.factor["credential_id"],
                 "epk_b": VECTOR["epk_b"], "r_b": VECTOR["r_b"]}
        self.commitment = hashlib.sha256(b"avibe:compat-sas-commit-b:v1\n" + canonical(value)).hexdigest()
        self.start = {"expected_old_root_sha256": self.old, "commit_b": self.commitment,
                      "device_class": device, "replace_copy_id": None}
        result = self.call("begin", self.start)
        assert set(result) == {"initiator_token", "tx_id", "context_b1", "protected_count"}
        self.tx, self.b, self.ctx = result["tx_id"], result["initiator_token"], result["context_b1"]
        assert re.fullmatch(r"vpc_[A-Za-z0-9_-]{22}", self.tx)
        self.expiry = self.ctx["expiresAt"]
        assert re.fullmatch(r"[0-9-]{10}T[0-9:]{8}Z", self.expiry)
        self.protected_count = result["protected_count"]
        self.active("awaiting_b1")
        return self.proof("b1", self.ctx)

    def proof(self, tap, ctx, *, handle=None, cross=False, count=None):
        assert set(ctx) == set(VECTOR["context_" + tap])
        assert ctx["txId"] == self.tx and ctx["origin"] == PAIR and ctx["rpId"] == RP
        assert ctx["replaceCopyId"] is None and ctx["oldRootSha256"] == self.old
        purpose = {"a": "pair-a", "b1": "pair-b1", "b2": "commit-b2"}[tap]
        challenge = hashlib.sha256(f"avibe:compat-{purpose}:v1\n".encode() + canonical(ctx)).digest()
        if count is None:
            self.count += 1
            count = self.count
        auth = self.flow.old.assertion_authz(challenge_id=ctx["challengeId"], challenge_b64=b64(challenge),
            factor_id=self.factor["id"], sign_count=count, user_handle=handle, cross_origin=cross)
        return {"tx_id": self.tx, "challenge_id_" + tap: ctx["challengeId"], "assertion_" + tap: auth["assertion"]}

    def join(self, proof):
        self.call("b1-authorize", proof, self.b)
        public = self.active("awaiting_helper")
        assert set(public) == {"tx_id", "state", "device_class", "replace_copy_id", "expires_at", "wrap_meta",
                               "old_root_sha256", "had_root_meta", "protected_count", "factor", "commit_b", "context_b1", "assertion_b1"}
        assert public["factor"] == self.factor and public["assertion_b1"] == proof["assertion_b1"]
        self.join_body = {**VECTOR["helper-init"], "tx_id": self.tx, "expected_old_root_sha256": self.old,
                          "expected_commit_b": self.commitment}
        self.a = self.call("helper-init", self.join_body)["helper_token"]
        assert self.a != self.b
        self.active("awaiting_reveal")
        assert self.active("awaiting_reveal", self.b)["epk_a"] == VECTOR["epk_a"]
        return {**VECTOR["reveal-b"], "tx_id": self.tx}

    def transfer(self, reveal):
        self.call("reveal-b", reveal, self.b)
        self.active("ready_for_helper_approve")
        self.a_ctx = self.active("ready_for_helper_approve", self.a)["context_a"]
        auth = self.proof("a", self.a_ctx, handle=b"avibe-vault")
        self.call("transfer", {**auth, "encrypted_vmk": VECTOR["encrypted_vmk"], "transfer_nonce": VECTOR["transfer_nonce"]}, self.a)
        self.active("transferred")
        assert "encrypted_vmk" not in self.active("transferred", self.a)
        result = self.active("transferred", self.b)
        assert result["assertion_a"] == auth["assertion_a"] and result["encrypted_vmk"] == VECTOR["encrypted_vmk"]
        assert result["protected_count"] == self.protected_count
        self.sample = result["sample_record"]
        existing = self.base.get("passkey_compat", [])
        self.added = {**entry(self.base["copies"][0], len(existing) + 1), "device_class": self.start["device_class"]}
        self.new = {**self.base, "passkey_compat": [*existing, self.added]}
        if "root_meta" in self.new:
            self.new["root_meta"] = box(bytes([70 + len(existing)]))
        return {"tx_id": self.tx, "new_wrap_meta": json.dumps(self.new), "added_copy_id": self.added["copy_id"], "tag1": VECTOR["tag"]}

    def stage(self, body):
        result = self.call("stage", body, self.b)
        assert set(result) == {"tx_id", "new_wrap_meta", "sample_record", "context_b2"}
        assert result["sample_record"] == self.sample and result["context_b2"]["newRootSha256"] == digest(self.new)
        self.active("staged")
        assert self.active("staged", self.b)["new_wrap_meta"] == body["new_wrap_meta"]
        handle = None if self.flow.legacy else self.flow.old_user["id"]
        return {**self.proof("b2", result["context_b2"], handle=handle), "tag2": body["tag1"]}

    def finish(self):
        commit = self.stage(self.transfer(self.join(self.begin())))
        return self.call("commit", commit, self.b)
