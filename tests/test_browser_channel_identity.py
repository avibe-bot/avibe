from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa, x25519

from config.paths import get_state_dir
from core import device_channel_release
from core.handlers import browser_account_channel, devices
from core.mobile_health_contract import MobileError
from storage.importer import ensure_sqlite_state
from tests.ui_server_test_helpers import _save_config
from vibe import browser_channel_identity as identity, remote_access


def _encoded(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


@pytest.fixture
def paired_config(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _save_config(tmp_path, paired=True)
    cloud = config.remote_access.vibe_cloud
    cloud.backend_url = cloud.issuer = "https://backend.test"
    cloud.jwks_uri = "https://backend.test/oauth/jwks.json"
    cloud.public_url = "https://instance.test"
    config.save()
    return config


def test_disabled_channel_does_not_create_identity(paired_config, monkeypatch):
    def unexpected_registration(*args, **kwargs):
        pytest.fail("Disabled channel attempted account-service registration")

    monkeypatch.setattr(remote_access, "_device_json_request", unexpected_registration)
    with pytest.raises(MobileError, match="not_found"):
        identity.register_browser_identity()
    assert not (get_state_dir() / "browser-channel-key.json").exists()


def test_registration_publishes_only_the_stable_public_key(paired_config, monkeypatch):
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", True)
    calls = []

    def register(config, method, suffix, payload, *, timeout):
        assert config.remote_access.vibe_cloud.instance_id == paired_config.remote_access.vibe_cloud.instance_id
        assert (method, suffix, timeout) == ("PUT", "browser-channel-key", 5.0)
        calls.append(payload)
        return {"binding_id": "binding-a", "key_version": 1}

    monkeypatch.setattr(remote_access, "_device_json_request", register)
    with ThreadPoolExecutor(max_workers=2) as pool:
        registrations = list(pool.map(lambda _: identity.register_browser_identity(), range(2)))
    path = get_state_dir() / "browser-channel-key.json"
    saved = json.loads(path.read_text())
    expected_public = _encoded(registrations[0].private_key.public_key().public_bytes_raw())
    assert calls == [{"public_key": expected_public, "key_version": 1}] * 2
    assert all(reg.private_key.private_bytes_raw() == registrations[0].private_key.private_bytes_raw()
               for reg in registrations)
    assert saved["private_key"] != expected_public
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    paired_config.remote_access.vibe_cloud.instance_secret = "new-pairing-secret"
    paired_config.save()
    identity.register_browser_identity()
    assert calls[-1]["public_key"] != expected_public


def test_registration_discards_a_reply_for_a_previous_pairing(paired_config, monkeypatch):
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", True)

    def register(*args, **kwargs):
        paired_config.remote_access.vibe_cloud.instance_secret = "new-pairing-secret"
        paired_config.save()
        return {"binding_id": "stale-binding", "key_version": 1}

    monkeypatch.setattr(remote_access, "_device_json_request", register)
    with pytest.raises(MobileError, match="instance_eligibility_unavailable"):
        identity.register_browser_identity()


def test_corrupt_key_is_not_silently_rotated(paired_config, monkeypatch):
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", True)
    path = get_state_dir() / "browser-channel-key.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text("{")
    path.chmod(0o600)

    def unexpected_registration(*args, **kwargs):
        pytest.fail("Corrupt key was submitted for registration")

    monkeypatch.setattr(remote_access, "_device_json_request", unexpected_registration)
    with pytest.raises(MobileError, match="instance_eligibility_unavailable"):
        identity.register_browser_identity()
    assert path.read_text() == "{"


@pytest.fixture
def link_assertion(paired_config, monkeypatch):
    cloud = paired_config.remote_access.vibe_cloud
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key()))
    public.update(kid="current", use="sig", alg="RS256")

    def fetch_jwks(client):
        assert client.uri == cloud.jwks_uri
        return {"keys": [public]}

    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", fetch_jwks)
    now = int(time.time())
    digest = _encoded(hashlib.sha256(bytes(range(32))).digest())
    claims = {
        "v": 1,
        "iss": cloud.issuer,
        "aud": f"avibe-browser-link:{cloud.instance_id}",
        "sub": "linked-account",
        "instance_id": cloud.instance_id,
        "binding_id": "binding-a",
        "key_version": 1,
        "challenge": _encoded(b"c" * 32),
        "credential_digest": digest,
        "account_session_id": str(uuid4()),
        "jti": "assertion-id",
        "iat": now,
        "exp": now + 60,
    }
    registration = identity.RegisteredBrowserIdentity(
        paired_config, x25519.X25519PrivateKey.generate(), "binding-a", 1,
    )

    def make_token(claims, *, purpose="avibe-browser-link+jwt", signer=private):
        return jwt.encode(claims, signer, algorithm="RS256", headers={"typ": purpose, "kid": "current"})

    return registration, claims, make_token


def test_browser_assertion_is_tied_to_raw_credential_and_account_session(link_assertion):
    registration, claims, make_token = link_assertion
    digest = identity.credential_digest(_encoded(bytes(range(32))))
    assert digest == claims["credential_digest"]
    result = identity.verify_browser_link_assertion(
        registration, make_token(claims), challenge=claims["challenge"], digest=digest,
    )
    assert result.subject == "linked-account"
    assert result.account_session_id == claims["account_session_id"]
    assert result.credential_digest == digest


@pytest.mark.parametrize(
    "change",
    [
        {"iss": "https://different.test"},
        {"aud": ["avibe-browser-link:other"]},
        {"instance_id": "other"},
        {"binding_id": "superseded"},
        {"key_version": True},
        {"key_version": 2},
        {"v": True},
        {"challenge": _encoded(b"x" * 32)},
        {"credential_digest": _encoded(b"x" * 32)},
        {"account_session_id": "not-a-session"},
        {"jti": ""},
        {"iat": 1, "exp": 61},
        {"exp": 4_000_000_000},
    ],
)
def test_browser_assertion_rejects_a_mismatched_or_stale_claim(link_assertion, change):
    registration, claims, make_token = link_assertion
    with pytest.raises(MobileError, match="invalid_assertion"):
        identity.verify_browser_link_assertion(
            registration, make_token({**claims, **change}),
            challenge=claims["challenge"], digest=claims["credential_digest"],
        )


def test_browser_assertion_rejects_another_purpose_or_signer(link_assertion):
    registration, claims, make_token = link_assertion
    unrelated = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    for token in (make_token(claims, purpose="JWT"), make_token(claims, signer=unrelated)):
        with pytest.raises(MobileError, match="invalid_assertion"):
            identity.verify_browser_link_assertion(
                registration, token, challenge=claims["challenge"], digest=claims["credential_digest"],
            )


def test_account_authority_unavailability_keeps_link_but_offline_sign_out_retires_it(link_assertion, monkeypatch):
    registration, claims, make_token = link_assertion
    cloud = registration.config.remote_access.vibe_cloud
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", True)
    monkeypatch.setattr(devices, "live_owner", lambda _: {"id": cloud.instance_id, "owner_subject": "owner"})
    ensure_sqlite_state()

    outcome = "available"

    def authority(config, method, suffix, body, *, timeout):
        assert (method, suffix, timeout) == ("POST", "browser-link/authorization", 5.0)
        assert body == {key: claims[key] for key in ("sub", "account_session_id", "binding_id")}
        if outcome == "unavailable":
            raise remote_access.BackendRequestError(503, {"error": "authorization_unavailable"})
        if outcome == "signed_out":
            raise remote_access.BackendRequestError(403, {"error": "access_denied"})
        return {
            **body, "instance_kind": cloud.instance_kind, "vibe_instance_id": cloud.instance_id,
            "email": "linked@example.test", "vibe_instance_role": "member",
            "vibe_instance_access_source": "email", "vibe_authorization_revision": 4,
        }

    monkeypatch.setattr(remote_access, "_device_json_request", authority)
    credential = _encoded(bytes(range(32)))
    browser_account_channel.install_browser_link(registration, make_token(claims), claims["challenge"], credential)
    original = browser_account_channel.authenticate_browser_link(registration, credential)
    assert original.authority.subject == claims["sub"]
    assert original.authority.email == "linked@example.test"
    outcome = "unavailable"
    with pytest.raises(MobileError, match="authorization_unavailable"):
        browser_account_channel.authenticate_browser_link(registration, credential)
    outcome = "available"
    assert browser_account_channel.authenticate_browser_link(registration, credential) == original
    outcome = "signed_out"
    with pytest.raises(MobileError, match="invalid_link"):
        browser_account_channel.authenticate_browser_link(registration, credential)
    outcome = "available"
    with pytest.raises(MobileError, match="link_revoked"):
        browser_account_channel.authenticate_browser_link(registration, credential)
