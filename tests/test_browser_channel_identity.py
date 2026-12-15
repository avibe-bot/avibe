from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import socket
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import aclosing, contextmanager
from types import SimpleNamespace
from uuid import uuid4

import httpx
import jwt
import pytest
import uvicorn
from cryptography.hazmat.primitives.asymmetric import rsa, x25519
from fastapi import FastAPI, WebSocketDisconnect
from fastapi.testclient import TestClient
from noise.connection import Keypair, NoiseConnection

from config.paths import get_state_dir
from core import device_channel_release
from core.browser_channel_ipc import _events, register_browser_channel_ipc
from core.caller_context import CallerContext
from core.handlers import browser_account_channel, browser_channel, devices
from core.internal_server import _bounded_json_object
from core.mobile_health_contract import MobileError
from storage.importer import ensure_sqlite_state
from storage.models import agent_sessions
from storage.device_channel_registry import settings_writer
from tests.ui_server_test_helpers import _save_config
from vibe import browser_channel_identity as identity, remote_access
from vibe import internal_client, ui_server
from vibe.browser_noise import PATTERN, SUBPROTOCOL
from vibe import ui_browser_account_channel as account_channel
from vibe.ui_browser_channel_routes import TICKET_PATH

_ORIGIN = "chrome-extension://" + "a" * 32
_OTHER_ORIGIN = "chrome-extension://" + "b" * 32
_PATH = account_channel.CONNECTION_PATH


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
    digest = claims["credential_digest"]
    browser_account_channel.install_browser_link(registration, make_token(claims), claims["challenge"], digest)
    original = browser_account_channel.authenticate_browser_link(registration, digest)
    assert original.authority.subject == claims["sub"]
    assert original.authority.email == "linked@example.test"
    outcome = "unavailable"
    with pytest.raises(MobileError, match="authorization_unavailable"):
        browser_account_channel.authenticate_browser_link(registration, digest)
    outcome = "available"
    assert browser_account_channel.authenticate_browser_link(registration, digest) == original
    outcome = "signed_out"
    with pytest.raises(MobileError, match="invalid_link"):
        browser_account_channel.authenticate_browser_link(registration, digest)
    outcome = "available"
    with pytest.raises(MobileError, match="link_revoked"):
        browser_account_channel.authenticate_browser_link(registration, digest)


@pytest.fixture
def account_socket(link_assertion, monkeypatch):
    registration, claims, make_token = link_assertion
    cloud = registration.config.remote_access.vibe_cloud
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", True)
    monkeypatch.setenv(account_channel.EXTENSION_ORIGINS_ENV, f"{_ORIGIN},{_OTHER_ORIGIN}")
    monkeypatch.setattr(devices, "live_owner", lambda _: {"id": cloud.instance_id, "owner_subject": "owner"})
    # App lifecycle callbacks can enqueue status reporting through a separate transport.
    monkeypatch.setattr(remote_access, "_report_runtime_status_async", lambda *args, **kwargs: None)
    ensure_sqlite_state()
    state = SimpleNamespace(outcome=None, calls=[], authorization_reads=0, refresh_gate=None)

    def authority(config, method, suffix, body, *, timeout):
        if suffix == "browser-channel-key":
            assert method == "PUT"
            return {"binding_id": claims["binding_id"], "key_version": claims["key_version"]}
        assert suffix == "browser-link/authorization"
        assert body == {key: claims[key] for key in ("sub", "account_session_id", "binding_id")}
        state.authorization_reads += 1
        if state.authorization_reads == 3 and state.refresh_gate is not None:
            assert state.refresh_gate.wait(5)
        if state.outcome is not None:
            status, error = state.outcome
            raise remote_access.BackendRequestError(status, {"error": error})
        return {
            **body, "instance_kind": cloud.instance_kind, "vibe_instance_id": cloud.instance_id,
            "email": "linked@example.test", "vibe_instance_role": "member",
            "vibe_instance_access_source": "email", "vibe_authorization_revision": 4,
        }

    monkeypatch.setattr(remote_access, "_device_json_request", authority)
    registration = identity.register_browser_identity()
    private = FastAPI()
    manager = SimpleNamespace(browser_receiving_turn_live=lambda *_: False, in_flight={})
    register_browser_channel_ipc(private, manager, _bounded_json_object)

    async def request(operation, data):
        state.calls.append((operation, set(data)))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=private), base_url="http://controller") as client:
            response = await client.post(f"/internal/browser-channel/{operation}", json=data)
            return internal_client._browser_channel_response(response, SimpleNamespace(descriptor=None))

    async def events(ticket):
        async with aclosing(_events(manager.browser_channel, ticket)) as stream:
            async for line in stream:
                yield json.loads(line)

    monkeypatch.setattr(internal_client, "browser_channel_request", request)
    monkeypatch.setattr(internal_client, "browser_channel_events", events)
    router = ui_server.app.router
    existing_routes = router.routes.copy()
    monkeypatch.setattr(router, "routes", existing_routes.copy())
    account_channel.register_browser_account_channel(ui_server.app)
    # Production registers the account route before the SPA catch-all.
    router.routes[:] = [*router.routes[len(existing_routes):], *existing_routes]
    state.key = registration.private_key.public_key().public_bytes_raw()
    state.claims, state.make_token = claims, make_token
    state.service = manager.browser_channel
    with TestClient(ui_server.app, base_url="https://127.0.0.1", client=("127.0.0.1", 55123)) as client:
        state.client = client
        yield state


class _Downlink:
    def __init__(self, client):
        self.client = client
        self.messages = asyncio.Queue()
        self.disconnected = asyncio.Event()
        self.first_request = True

    async def serve(self):
        async def receive():
            if self.first_request:
                self.first_request = False
                return {"type": "http.request", "body": b"", "more_body": False}
            await self.disconnected.wait()
            return {"type": "http.disconnect"}

        await ui_server.app({
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1", "method": "GET", "scheme": "https",
            "path": _PATH, "raw_path": _PATH.encode(), "root_path": "", "query_string": b"",
            "headers": [(b"host", b"127.0.0.1"), (b"origin", _ORIGIN.encode())],
            "client": ("127.0.0.1", 55123), "server": ("127.0.0.1", 443),
        }, receive, self.messages.put)

    def message(self):
        async def read():
            return await asyncio.wait_for(self.messages.get(), 5)

        return self.client.portal.call(read)

    def post(self, packet, *, origin=_ORIGIN):
        return self.client.post(_PATH, content=packet, headers={
            "Origin": origin, "Content-Type": "application/octet-stream",
            account_channel.STREAM_HEADER: self.token,
        })

    def receive(self):
        message = self.message()
        assert message["type"] == "http.response.body"
        if not message.get("more_body"):
            raise EOFError
        body = message["body"]
        assert 1 <= int.from_bytes(body[:4], "big") == len(body) - 4 <= 65535
        return body[4:]


@contextmanager
def _connect_http(state):
    stream = _Downlink(state.client)
    task = state.client.portal.start_task_soon(stream.serve)
    try:
        start = stream.message()
        assert start["type"] == "http.response.start" and start["status"] == 200, start
        headers = dict(start["headers"])
        assert headers[b"access-control-allow-origin"] == _ORIGIN.encode()
        assert headers[b"x-accel-buffering"] == b"no"
        assert headers[b"content-type"] == b"application/octet-stream"
        assert headers[b"access-control-expose-headers"] == b"X-Avibe-Stream"
        assert b"access-control-allow-credentials" not in headers
        stream.token = headers[b"x-avibe-stream"].decode()
        assert len(stream.token) == 22
        yield stream
    finally:
        state.client.portal.call(stream.disconnected.set)
        task.result(timeout=5)


class _NoiseClient:
    def __init__(self, stream, static_key):
        self.stream = stream
        self.noise = NoiseConnection.from_name(PATTERN)
        self.noise.set_as_initiator()
        self.noise.set_prologue(SUBPROTOCOL.encode())
        self.noise.set_keypair_from_public_bytes(Keypair.REMOTE_STATIC, static_key)
        self.noise.start_handshake()
        assert stream.post(bytes(self.noise.write_message())).status_code == 204
        assert not self.noise.read_message(stream.receive())

    def encode(self, frame):
        return self.noise.encrypt(json.dumps(frame).encode())

    def send(self, frame):
        assert self.stream.post(self.encode(frame)).status_code == 204

    def receive(self):
        return json.loads(self.noise.decrypt(self.stream.receive()))


@pytest.mark.parametrize(
    ("suffix", "headers"),
    [
        ("", {"cookie": "session=test"}),
        ("", {"authorization": "Bearer test"}),
        ("?ticket=test", {}),
        ("", {"origin": "chrome-extension://" + "c" * 32}),
    ],
)
@pytest.mark.parametrize("method", ["GET", "POST", "OPTIONS"])
def test_v2_outer_requests_reject_credentials_and_unconfigured_origins(account_socket, method, suffix, headers):
    response = account_socket.client.request(method, _PATH + suffix, headers={"origin": _ORIGIN, **headers})
    assert response.status_code == 403
    assert "access-control-allow-origin" not in response.headers
    assert account_socket.calls == []


def test_v2_preflight_exposes_only_protocol_headers(account_socket):
    # The signed public origin uses the native device route, without Web login.
    response = account_socket.client.options("https://instance.test" + _PATH, headers={
        "Origin": _ORIGIN, "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type, x-avibe-stream",
    })
    assert response.status_code == 204
    assert response.headers["Access-Control-Allow-Origin"] == _ORIGIN
    assert response.headers["Access-Control-Allow-Headers"] == "Content-Type, X-Avibe-Stream"
    assert response.headers["Access-Control-Allow-Methods"] == "GET, POST"
    assert "Access-Control-Allow-Credentials" not in response.headers


def test_v2_downlink_headers_flush_before_the_first_post(account_socket):
    async def tls_terminated_app(scope, receive, send):
        # Model the HTTPS boundary on the test-owned loopback listener.
        await ui_server.app({**scope, "scheme": "https"}, receive, send)

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(tls_terminated_app, lifespan="off", log_config=None))

        async def serve():
            await server.serve(sockets=[listener])

        async def ready():
            while not server.started:
                await asyncio.sleep(0.01)

        portal = account_socket.client.portal
        task = portal.start_task_soon(serve)
        try:
            portal.call(asyncio.wait_for, ready(), 3)
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=3, trust_env=False) as http:
                with http.stream("GET", _PATH, headers={"Origin": _ORIGIN}) as downstream:
                    assert downstream.status_code == 200
                    token = downstream.headers[account_channel.STREAM_HEADER]
                    noise = NoiseConnection.from_name(PATTERN)
                    noise.set_as_initiator()
                    noise.set_prologue(SUBPROTOCOL.encode())
                    noise.set_keypair_from_public_bytes(Keypair.REMOTE_STATIC, account_socket.key)
                    noise.start_handshake()
                    response = http.post(_PATH, content=bytes(noise.write_message()), headers={
                        "Origin": _ORIGIN, account_channel.STREAM_HEADER: token,
                        "Content-Type": "application/octet-stream",
                    })
                    assert response.status_code == 204
                    frame = next(downstream.iter_bytes(chunk_size=52))
                    assert int.from_bytes(frame[:4], "big") == len(frame) - 4 == 48
                    assert not noise.read_message(frame[4:])
        finally:
            server.should_exit = True
            task.result(timeout=5)


def test_v2_does_not_offer_the_old_websocket(account_socket):
    with pytest.raises(WebSocketDisconnect):
        with account_socket.client.websocket_connect("wss://127.0.0.1" + _PATH, subprotocols=[SUBPROTOCOL]):
            pytest.fail("WebSocket was accepted for the HTTP account transport")


@pytest.mark.parametrize("case", ["duplicate", "out_of_order", "oversize"])
def test_v2_invalid_post_ends_the_noise_stream(account_socket, case):
    with _connect_http(account_socket) as stream:
        client = _NoiseClient(stream, account_socket.key)
        first = client.encode({"type": "link_challenge"})
        if case == "duplicate":
            assert stream.post(first).status_code == 204
            assert client.receive()["type"] == "link_challenge"
            bad_packet = first
        elif case == "out_of_order":
            bad_packet = client.encode({"type": "link_challenge"})
        else:
            bad_packet = b"x" * 65536
        assert stream.post(bad_packet, origin=_OTHER_ORIGIN).status_code == 404
        assert stream.post(bad_packet).status_code == 400
        with pytest.raises(EOFError):
            stream.receive()
        assert stream.post(first).status_code == 404


def test_v2_concurrent_post_rejects_and_ends_the_stream(account_socket):
    with _connect_http(account_socket) as stream:
        client = _NoiseClient(stream, account_socket.key)
        packet = client.encode({"type": "link_challenge"})
        uploading = threading.Event()
        finish_upload = asyncio.Event()

        async def upload():
            async def chunks():
                uploading.set()
                await finish_upload.wait()
                yield packet

            transport = httpx.ASGITransport(app=ui_server.app, client=("127.0.0.1", 55124))
            async with httpx.AsyncClient(transport=transport, base_url="https://127.0.0.1") as http:
                return await http.post(_PATH, content=chunks(), headers={
                    "Origin": _ORIGIN, "Content-Type": "application/octet-stream",
                    account_channel.STREAM_HEADER: stream.token,
                })

        first = account_socket.client.portal.start_task_soon(upload)
        try:
            assert uploading.wait(3)
            assert stream.post(packet).status_code == 409
            with pytest.raises(EOFError):
                stream.receive()
        finally:
            account_socket.client.portal.call(finish_upload.set)
        assert first.result(timeout=5).status_code == 404


def _link(client, state, credential):
    client.send({"type": "link_challenge"})
    challenge = client.receive()
    assert challenge["type"] == "link_challenge" and challenge["expires_in"] == 60
    assertion = state.make_token({**state.claims, "challenge": challenge["challenge"]})
    client.send({"type": "link", "assertion": assertion, "credential": credential})
    assert client.receive() == {"type": "linked"}


def assert_account_link_and_reconnect_keep_credentials_inside_noise(account_socket):
    state = account_socket
    assert state.client.post(TICKET_PATH).status_code == 404
    credential = _encoded(bytes(range(32)))
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        _link(client, state, credential)
        client.send({"type": "authenticate", "credential": credential})
        assert client.receive() == {"type": "ready"}
        client.send({"type": "ping", "seq": 1})
        assert client.receive() == {"type": "pong", "seq": 1}
        previous = stream

    state.outcome = (503, "authorization_unavailable")
    with _connect_http(state) as stream:
        assert stream.token != previous.token
        assert previous.post(b"x").status_code == 404
        client = _NoiseClient(stream, state.key)
        client.send({"type": "authenticate", "credential": credential})
        assert client.receive() == {"type": "error", "code": "authorization_unavailable"}
    state.outcome = None
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        client.send({"type": "authenticate", "credential": credential})
        assert client.receive() == {"type": "ready"}
        client.send({"type": "link.revoke"})
        assert client.receive() == {"type": "link.revoked"}
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        client.send({"type": "authenticate", "credential": credential})
        assert client.receive() == {"type": "error", "code": "invalid_link"}
    assert state.calls[0] == ("account-install", {"binding_id", "key_version", "assertion", "digest", "challenge"})
    assert state.calls[1] == ("account-ticket", {"binding_id", "key_version", "digest"})


def _take_hold(state, client):
    caller = CallerContext(
        "ses_browser_account", turn_id="turn-browser-account", is_remote=True,
        resource_user_context={"sub": state.claims["sub"], "vibe_instance_id": state.claims["instance_id"]},
    )
    with settings_writer() as db:
        db.execute(agent_sessions.insert().values(
            id=caller.session_id, agent_backend="fixture", agent_variant="default",
            session_anchor=caller.session_id, native_session_id=caller.session_id,
            title="Private", status="active", metadata_json="{}",
            created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
        ))

    async def offer():
        device_id, = state.service._by_device
        return await state.service.create(caller, device_id)

    created = state.client.portal.call(offer)
    offer_frame = client.receive()
    assert offer_frame["request_id"] == created["request_id"]
    client.send({
        "type": "handover.click", "request_id": offer_frame["request_id"],
        "target": offer_frame["target"], "decision": "accept",
    })
    result = client.receive()
    assert result["code"] == "accepted"
    return result["hold_id"]


@pytest.mark.parametrize("termination", ["disconnect", "silence"])
def test_v2_downlink_loss_ends_the_hold_and_keeps_the_link(account_socket, monkeypatch, termination):
    state = account_socket
    if termination == "silence":
        monkeypatch.setattr(account_channel, "_SILENCE_TIMEOUT", 1)
    credential = _encoded(bytes(range(32)))
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        _link(client, state, credential)
        client.send({"type": "authenticate", "credential": credential})
        assert client.receive() == {"type": "ready"}
        hold_id = _take_hold(state, client)
        client.send({"type": "ping", "seq": 1})
        assert client.receive() == {"type": "pong", "seq": 1}
        if termination == "silence":
            # The authenticated POST succeeds. A stale sequence cannot keep the hold.
            client.send({"type": "ping", "seq": 1})
            assert client.receive() == {"type": "error", "code": "invalid_frame"}
            with pytest.raises(EOFError):
                client.receive()
    assert state.service.holds._ended[hold_id].reason == "device_disconnected"

    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        client.send({"type": "authenticate", "credential": credential})
        assert client.receive() == {"type": "ready"}
        assert not state.service.holds._active_by_device


@pytest.mark.parametrize(
    ("decision", "public_code", "can_reconnect"),
    [(503, "authorization_unavailable", True), (403, "invalid_link", False)],
)
def test_authority_failure_detaches_a_live_hold(account_socket, monkeypatch, decision, public_code, can_reconnect):
    state = account_socket
    state.refresh_gate = threading.Event()
    monkeypatch.setattr(browser_channel, "ACCOUNT_RECHECK_LEAD", 10)
    credential = _encoded(bytes(range(32)))
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        _link(client, state, credential)
        client.send({"type": "authenticate", "credential": credential})
        try:
            assert client.receive() == {"type": "ready"}
            hold_id = _take_hold(state, client)
            state.outcome = (decision, "access_denied" if decision == 403 else "authorization_unavailable")
        finally:
            state.refresh_gate.set()
        assert client.receive() == {"type": "error", "code": public_code}
        with pytest.raises(EOFError):
            client.receive()
        assert state.service.holds._ended[hold_id].reason == "device_disconnected"
    monkeypatch.setattr(browser_channel, "ACCOUNT_RECHECK_LEAD", 2)
    state.outcome = None
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        client.send({"type": "authenticate", "credential": credential})
        assert client.receive() == ({"type": "ready"} if can_reconnect else {"type": "error", "code": "invalid_link"})
