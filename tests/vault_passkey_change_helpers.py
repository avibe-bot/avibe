"""HTTP driver with independent sandbox wire checks and synthetic WebAuthn keys."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
from datetime import datetime, timedelta, timezone

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import select

from storage.models import state_meta, vault_secrets
from tests.ui_server_test_helpers import csrf_headers
from tests.vault_webauthn_helpers import WebAuthnTestCredential
from vibe import api, ui_server

RP = "sandbox.avibe.bot"
ORIGIN = "https://sandbox.avibe.bot"
PATH = "/api/vault/passkey/change/"
SLOT = "vault.passkey_change_staged.v1"


def canonical(obj):
    return json.dumps(obj, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode()


def b64(raw):
    return base64.b64encode(raw).decode()


def registration(cred, options):
    return cred.registration_payload(challenge_id=options["challenge_id"], challenge_b64=options["webauthn"]["challenge"])


def box(marker):
    return {"v": 1, "nonce": b64(marker * 12), "ciphertext": b64(marker * 64)}


def envelope(base, kind="static"):
    return {"ciphertext": b64(b"a" * 48), "nonce": b64(b"b" * 12), "wrap_meta": json.dumps({
        **base, "scheme": "machine-aesgcm-v1", "wrapped_dek": b64(b"c" * 48), "dek_nonce": b64(b"d" * 12),
        "record_meta": {"kind": kind},
    })}


class PasskeyChange:
    def __init__(self, *, legacy=False, aaguid=bytes(16)):
        self.client = ui_server.app.test_client()
        self.headers = csrf_headers(self.client, base_url="http://localhost:8181")
        self.old = WebAuthnTestCredential(rp_id=RP, origin=ORIGIN, credential_id=b"original")
        self.new = WebAuthnTestCredential(rp_id=RP, origin=ORIGIN, credential_id=b"replacement")
        self.legacy = legacy
        self.key = None if legacy else api.get_vault_sandbox_root_metadata()["root_metadata"]["daemon"]["verificationKeys"][0]
        options = self.post("/api/vault/authz/factors/webauthn/options", {})
        self.old_user = options["webauthn"]["user"]
        self.base = self.old.wrap_meta()
        if not legacy:
            self.base.update(root_meta=box(b"e"), vault_user_handle=self.old_user["id"])
        first = self.old.registration_payload(challenge_id=options["challenge_id"],
                                              challenge_b64=options["webauthn"]["challenge"], aaguid=aaguid)
        self.post("/api/vault/setup", {"wrap_meta": self.base, "authz_factor_registration": first})
        self.post("/api/vault/secrets", {"name": "ACCOUNT", "protection": "protected", "sealed": envelope(self.base)})
        if legacy:
            with api._vault_engine().begin() as conn:
                conn.execute(state_meta.delete().where(state_meta.c.key.in_(("vault.setup.v1", "vault.webauthn_user_handle.v1"))))

    def post(self, action, payload, status=200):
        path = action if action.startswith("/") else PATH + action
        response = self.client.post(path, headers=self.headers, json=payload)
        if path.startswith(PATH) or path.endswith("/reset"):
            assert response.headers["Cache-Control"] == "no-store"
        assert response.status_code == status, response.get_json()
        return response.get_json()

    def status(self):
        response = self.client.get("/api/vault/settings")
        assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
        return response.get_json()["passkey"]

    def assertion(self, context, *, verify, credential=None, count=2):
        # passkeyRotate.ts uses distinct challenge domains; neither covers the signature.
        unsigned = context.copy()
        sig = unsigned.pop("daemonSignature", None)
        if self.key:
            assert sig["alg"] == "ed25519" and sig["keyId"] == self.key["keyId"]
            Ed25519PublicKey.from_public_bytes(base64.b64decode(self.key["publicKey"])).verify(
                base64.b64decode(sig["value"]), b"avibe:vault:passkey-rotate-context:v1\n" + canonical(unsigned),
            )
        else:
            assert "daemonSignature" not in context
        if getattr(self, "mode", None):
            assert unsigned["mode"] == self.mode
            if verify and self.mode == "replace":
                assert unsigned["rewrappedDigest"] == self.digest
        assert unsigned.keys() == {
            "v", "rotationId", "challengeId", "nonce", "expiresAt", "purpose", "rpId", "origin", "vaultHost",
            "protectedCount", "oldRootSha256",
        } | ({"serverNonce", "newRootSha256", "factor"} if verify else {"factors"}) | (
            ({"mode", "rewrappedDigest"} if verify and self.mode == "replace" else {"mode"}) if getattr(self, "mode", None) else set()
        )
        assert context["purpose"] == "vault-passkey-rotate-" + ("verify" if verify else "authorize")
        assert context["v"] == 1 and context["rotationId"] == self.rotation_id
        assert context["origin"] == ORIGIN and context["rpId"] == RP and context["vaultHost"] == "localhost"
        assert context["oldRootSha256"] == hashlib.sha256(canonical(self.base)).hexdigest()
        assert context["protectedCount"] == self.status()["protected_count"] >= (0 if getattr(self, "mode", None) else 1)
        expires = datetime.fromisoformat(context["expiresAt"].replace("Z", "+00:00"))
        assert context["expiresAt"] == expires.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        assert timedelta(minutes=4) < expires - datetime.now(timezone.utc) <= timedelta(minutes=5)
        factor = context["factor"] if verify else context["factors"][0]
        assert set(factor) == {"credentialId", "factorId"}
        assert factor["credentialId"] == (self.new if verify else self.old).credential_id_b64
        domain = b"avibe:vault:passkey-rotate-verify:v1\n" if verify else b"avibe:vault:passkey-rotate:v1\n"
        signer = credential or (self.new if verify else self.old)
        proof = signer.assertion_authz(
            challenge_id=context["challengeId"], challenge_b64=b64(hashlib.sha256(domain + canonical(unsigned)).digest()),
            factor_id=factor["factorId"], sign_count=count,
            user_handle=self.handle if verify else None if self.legacy else self.old_user["id"],
        )
        return {"rotation_id": self.rotation_id, "challenge_id": context["challengeId"], "assertion": proof["assertion"]}

    def begin(self, count=2):
        start = self.post("begin", {})
        self.rotation_id = start["rotation_id"]
        assert json.loads(start["wrap_meta"]) == self.base
        self.context = start["context"]
        return self.assertion(self.context, verify=False, count=count)

    def tag(self, raw):
        key = HKDF(algorithm=hashes.SHA256(), length=32, salt=b"", info=b"avibe:vault:passkey-rotate-proof-key:v1").derive(bytes(32))
        return hmac.digest(key, canonical({
            "domain": "avibe:vault:passkey-rotate-proof:v1", "rotationId": self.rotation_id,
            "serverNonce": self.nonce, "newWrapMeta": json.loads(raw),
        }), "sha256").hex()

    def authorize(self, payload):
        auth = self.post("authorize", payload)
        self.handle = auth["vault_user_handle"]
        self.nonce = auth["server_nonce"]
        assert re.fullmatch("[A-Za-z0-9_-]{43}", self.nonce)
        options = auth["authz_registration_options"]
        user = options["webauthn"]["user"]
        assert user["id"] == self.handle != self.old_user["id"] and len(base64.b64decode(self.handle)) == 32
        assert user["name"].startswith(("avibe-vault-", "avibe-test-")) and user["name"] != self.old_user["name"]
        assert "excludeCredentials" not in options["webauthn"]
        self.replacement = {**self.new.wrap_meta(2), "vault_user_handle": self.handle}
        if not self.legacy:
            self.replacement["root_meta"] = box(b"f")
        raw = json.dumps(self.replacement)
        return {"rotation_id": self.rotation_id, "new_wrap_meta": raw, "tag1": self.tag(raw),
                "registration": registration(self.new, options)}

    def stage(self, payload):
        stage = self.post("stage", payload)
        self.verify = stage["verify_context"]
        assert self.verify["serverNonce"] == self.nonce
        assert self.verify["newRootSha256"] == hashlib.sha256(canonical(self.replacement)).hexdigest()
        sample = stage["sample_record"]
        with api._vault_engine().connect() as conn:
            c = vault_secrets.c
            assert sample == dict(conn.execute(select(c.name, c.ciphertext, c.nonce, c.wrap_meta).where(
                c.name == sample["name"], c.protection == "protected",
            )).mappings().one())
        return {**self.assertion(self.verify, verify=True), "tag2": self.tag(stage["staged_new_wrap_meta"])}
