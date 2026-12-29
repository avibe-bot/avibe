"""Mail rings cross the web/controller process boundary, not the application router."""

import asyncio
import base64
import http.client
import io
import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from config.v2_config import V2Config
from core import inbox_events, internal_server, mail_relay
from tests.test_internal_server import _build_controller_double
from tests.test_mail_exchange import Homes
from vibe import connection_settings, internal_client, mail_ring, ui_server


@pytest.fixture(scope="module")
def signer():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _token(signer, *, headers=None, **claims):
    issued = int(time.time())
    return jwt.encode({"iss": "https://backend.test", "aud": "One", "iat": issued, "exp": issued + 300, **claims},
                      signer, algorithm="RS256", headers={"typ": "avibe-mail-ring+jwt", "kid": "a", **(headers or {})})


def _scope(token, **extra):
    return {"type": "http", "path": "/_avibe/mail/ring", "raw_path": b"/_avibe/mail/ring", "method": "POST",
            "headers": [(b"authorization", b"Bearer " + token.encode()), (b"content-length", b"0")], **extra}


@pytest.fixture
def paired(tmp_path, monkeypatch, signer):
    homes = Homes(tmp_path, monkeypatch)
    homes.use("One")
    config = V2Config.load()
    cloud = config.remote_access.vibe_cloud
    cloud.issuer = cloud.backend_url
    cloud.jwks_uri = cloud.issuer + "/oauth/jwks.json"
    config.save()
    # The sign-in service exports a single RS256 public JWK from /oauth/jwks.json.
    key = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(signer.public_key()))
    body = json.dumps({"keys": [{**key, "alg": "RS256", "use": "sig", "kid": "a"}]}).encode()
    wire = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n" + body
    calls = []

    def connect(origin, deadline, stop):
        conn = Mock()
        conn.request.side_effect = lambda *args, **kwargs: calls.append((origin, args, kwargs))
        conn.sock.makefile.return_value = io.BytesIO(wire)
        response = http.client.HTTPResponse(conn.sock)
        response.begin()
        conn.getresponse.return_value = response
        return conn, "backend.test"

    monkeypatch.setattr(mail_relay, "_connection", connect)
    return homes, calls


async def _until(condition):
    async def wait():
        while not condition():
            await asyncio.sleep(.005)

    await asyncio.wait_for(wait(), 3)


def _ended(ring):
    thread = ring._thread
    return thread is None or not thread.is_alive()


def _refresh(ring, now):
    ring._refresh(now)
    if ring._fetcher:
        ring._fetcher.join(3)
        assert not ring._fetcher.is_alive()


@pytest.fixture
def fallback(monkeypatch):
    from vibe import ui_device_channel_routes

    calls = []

    async def downstream(app, scope, receive, send):
        calls.append((scope, receive, send))

    monkeypatch.setattr(ui_device_channel_routes, "guard_workbench_document", lambda scope, send: send)
    monkeypatch.setattr(ui_server.CompatApp, "__call__", downstream)
    return calls


@pytest.mark.asyncio
async def test_entry_to_controller_without_body_or_application_pool(paired, monkeypatch, signer, fallback):
    homes, calls = paired
    sent = []
    loop_thread = threading.get_ident()
    endpoint = SimpleNamespace(base_url="http://testserver", headers={"Authorization": "Bearer test-token"}, descriptor=None)
    monkeypatch.setattr(internal_client, "_resolve_endpoint", lambda path: endpoint)

    def capture(request):
        sent.append((threading.get_ident(), request))
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(internal_client, "_sync_transport", lambda ep: httpx.MockTransport(capture))
    monkeypatch.setattr(asyncio.get_running_loop(), "run_in_executor", Mock(side_effect=AssertionError))
    receive = Mock(side_effect=AssertionError)
    token = _token(signer)
    responses = []

    async def send(message):
        responses.append(message)

    await ui_server._start_mail_ring()
    ring = ui_server.app.mail_ring
    try:
        await _until(lambda: ring._keys)
        assert calls == [("https://backend.test", ("GET", "/oauth/jwks.json"),
                          {"headers": {"Host": "backend.test", "Connection": "close"}})]
        scope = _scope(token)
        await ui_server.app(scope, receive, send)
        assert responses == [{"type": "http.response.start", "status": 204, "headers": [(b"connection", b"close")]},
                             {"type": "http.response.body", "body": b""}]
        assert not fallback
        await _until(lambda: sent)
        assert len(sent) == 1 and sent[0][0] != loop_thread
        request = sent[0][1]
        assert request.method == "POST" and request.url.path == "/internal/mail/wake" and not request.content
        assert request.headers["authorization"] == "Bearer test-token"
        controller = _build_controller_double()
        controller.mail_exchange = Mock(spec=["wake"])
        # create_app marks its process for controller-only event delivery.
        # Restore the incoming role when this in-process controller goes away.
        monkeypatch.setattr(inbox_events, "_CONTROLLER_PROCESS", False)
        app = internal_server.create_app(controller, instance_id="test", bearer_token="test-token")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            assert (await client.post(request.url.path)).status_code == 401
            controller.mail_exchange.wake.assert_not_called()
            assert (await client.send(request)).status_code == 200
        controller.mail_exchange.wake.assert_called_once_with()
        # The cached keys alone must not outlive the last open mailbox.
        homes.switch_off("One")
        await ui_server.app(scope, receive, send)
        assert fallback == [(scope, receive, send)]
        assert len(calls) == len(sent) == 1
        receive.assert_not_called()
    finally:
        await ui_server._stop_mail_ring()
        await _until(lambda: _ended(ring))


@pytest.mark.asyncio
async def test_misses_are_untouched_and_never_refresh(paired, signer, monkeypatch, fallback, caplog):
    _, calls = paired
    ring = mail_ring.MailRing()
    monkeypatch.setattr(ui_server.app, "mail_ring", ring)
    _refresh(ring, connection_settings.suspend_elapsed())
    valid = _token(signer)
    assert ring._keys.accepts(_scope(valid))
    receive = Mock(side_effect=AssertionError)
    send = Mock(side_effect=AssertionError)
    t = int(time.time())
    assert ring._keys.accepts(_scope(_token(signer, iat=t-330, exp=t-30)))
    assert ring._keys.accepts(_scope(_token(signer, iat=t+30, exp=t+330)))
    header, body, signature = valid.split(".")
    changed = base64.urlsafe_b64encode(b"changed").decode().rstrip("=")
    bad = ["", "abc", valid + "=", f"{header}.{body}.{changed}", "x" * 4097,
           _token(rsa.generate_private_key(public_exponent=65537, key_size=2048)),
           _token(signer, headers={"typ": "JWT"}), _token(signer, headers={"kid": "b"}),
           _token(signer, headers={"other": True}), _token(signer, aud="one"), _token(signer, aud=["One"]),
           _token(signer, iss="https://other.test"), _token(signer, more=True), _token(signer, iat="1"),
           _token(signer, iat=t, exp=t+301), _token(signer, iat=t, exp=t+299),
           _token(signer, iat=t-370, exp=t-70), _token(signer, iat=t+70, exp=t+370)]
    auth, zero = _scope(valid)["headers"]
    chunked = (b"transfer-encoding", b"chunked")  # How the same empty request arrives through a tunnel on HTTP/2.
    assert ring._keys.accepts(_scope(valid, headers=[auth, chunked]))
    cases = [_scope(token) for token in bad]
    cases.extend(_scope(valid, method=method) for method in ("GET", "HEAD", "OPTIONS", "PUT", "PATCH", "DELETE", "TRACE"))
    cases.extend(_scope(valid, headers=headers) for headers in (
        [], [auth, auth], [auth, zero, zero], [auth, (b"content-length", b"1")], [auth, zero, chunked], [auth, chunked, zero],
        [auth, chunked, chunked], [auth, (b"transfer-encoding", b"gzip, chunked")]))
    cases.extend([_scope(valid, path="/_avibe/mail/ring/"), _scope(valid, query_string=b"x"),
                  _scope(valid, raw_path=b"/_avibe/mail/%72ing")])
    for scope in cases:
        before = dict(scope, headers=list(scope["headers"]))
        await ui_server.app(scope, receive, send)
        original, reader, writer = fallback.pop()
        assert original is scope and original == before and reader is receive and writer is send
    assert len(calls) == 1 and ring._pending is None
    # However often somebody rings, it is one line in ten minutes, and it holds nothing of his.
    caplog.set_level("INFO", "vibe.mail_ring")
    said = ring._say(1000.0, 0.0)
    ring._refused["no keys yet"] = 2
    assert ring._say(said + 599, said) == said and ring._say(said + 600, said) == said + 600 and ring._say(said + 1200, said + 600) == said + 600
    assert [record.getMessage() for record in caplog.records] == [f"Mail ring not taken: not from avibe.bot ({len(cases) - 1})", "Mail ring not taken: no keys yet (2)"]  # Another path is another door.


@pytest.mark.asyncio
async def test_no_mailbox_exits_after_one_read_and_local_nudge_restarts(paired, monkeypatch):
    from core import mail, mail_names

    homes, calls = paired
    engine = homes.use("One").engine
    homes.switch_off("One")
    reads = Mock(wraps=mail.mailbox_enabled)
    monkeypatch.setattr(mail, "mailbox_enabled", reads)
    now = 0
    monkeypatch.setattr(connection_settings, "suspend_elapsed", lambda: now)
    ring = mail_ring.MailRing()
    wakes = []
    monkeypatch.setattr(internal_client, "wake_mail_exchange", lambda: wakes.append(threading.get_ident()))
    ring.start()
    try:
        await _until(lambda: _ended(ring))
        now += 60
        assert reads.call_count == 1 and not calls and ring._keys is None and not wakes
        with engine.begin() as conn:
            mail_names.edit(conn, "open", {"bot": "alice"})
        ring.nudge(wake=True)
        await _until(lambda: ring._keys and wakes)
        assert ring._thread.is_alive() and len(calls) == 1
        homes.switch_off("One")
        ring.nudge(wake=True)
        await _until(lambda: _ended(ring))
        assert ring._keys is None and len(calls) == 1
        assert len(wakes) == 2 and threading.get_ident() not in wakes
    finally:
        ring.stop()


@pytest.mark.asyncio
async def test_stop_during_refresh_and_restart_are_independent(paired, monkeypatch):
    started = threading.Event()
    drained = threading.Event()
    real = mail_relay.sign_in_keys

    def pending(origin, stop, check):
        started.set()
        if stop.wait(3):
            drained.set()
        return []

    monkeypatch.setattr(mail_relay, "sign_in_keys", pending)
    monkeypatch.setattr(asyncio.get_running_loop(), "run_in_executor", Mock(side_effect=AssertionError))
    await ui_server._start_mail_ring()
    first = ui_server.app.mail_ring
    await _until(started.is_set)
    await ui_server._stop_mail_ring()
    monkeypatch.setattr(mail_relay, "sign_in_keys", real)
    await ui_server._start_mail_ring()
    second = ui_server.app.mail_ring
    try:
        await _until(lambda: second._keys and drained.is_set() and _ended(first))
        assert first is not second and first._keys is None
    finally:
        await ui_server._stop_mail_ring()
        await _until(lambda: _ended(second))


@pytest.mark.asyncio
@pytest.mark.parametrize("reopen", [True, False])
async def test_changed_binding_cancels_without_delaying_replacement(paired, monkeypatch, reopen):
    from storage.models import mail_names

    homes, calls = paired
    ring = mail_ring.MailRing()
    old = []
    release = threading.Event()
    real = mail_relay.sign_in_keys

    def pending(origin, stop, check):
        old.append(stop)
        release.wait(4)
        return []

    monkeypatch.setattr(mail_relay, "sign_in_keys", pending)
    ring.start()
    try:
        await _until(lambda: old)
        monkeypatch.setattr(mail_relay, "sign_in_keys", real)
        if reopen:
            homes.switch_off("One")
            ring.nudge()
            await _until(lambda: _ended(ring))
            with homes.use("One").engine.begin() as conn:
                conn.execute(mail_names.update().values(closed_at=None))
        else:
            config = V2Config.load()
            config.remote_access.vibe_cloud.instance_secret = "replacement"
            config.save()
        binding = mail_ring._binding()
        ring.nudge()
        await _until(lambda: ring._binding == binding)
        assert old[0].is_set()
        release.set()
        await _until(lambda: ring._keys)
        assert ring._keys.binding == binding and len(calls) == 1
    finally:
        release.set()
        ring.stop()
        await _until(lambda: _ended(ring))


def test_stopped_key_request_never_dials(monkeypatch):
    stop = mail_relay.RelayStop()
    stop.set()
    dial = Mock(side_effect=AssertionError)
    monkeypatch.setattr(mail_relay, "_dial", dial)
    with pytest.raises(mail_relay.RelayError):
        mail_relay.sign_in_keys("https://backend.test", stop, lambda: True)
    dial.assert_not_called()


def test_mixed_signing_key_set_preserves_rs256_without_ambiguous_or_private_entries(paired, signer, monkeypatch):
    real = mail_relay.sign_in_keys
    other = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(ec.generate_private_key(ec.SECP256R1()).public_key()))
    other.update(kid="other", alg="ES256", use="sig")
    monkeypatch.setattr(mail_relay, "sign_in_keys", lambda *args: [other, *real(*args)])
    ring = mail_ring.MailRing()
    now = connection_settings.suspend_elapsed()
    _refresh(ring, now)
    assert ring._keys.accepts(_scope(_token(signer)))
    assert set(ring._keys.public) == {"a"}
    other["kid"] = "a"
    _refresh(ring, now + 21_600)
    assert ring._keys is None
    other.update(kid="other", d="private-part")
    # Retry after the first failure has waited for its timer.
    _refresh(ring, now + 21_630)
    assert ring._keys is None


def test_key_refresh_retry_keeps_only_unexpired_keys(paired, monkeypatch):
    ring = mail_ring.MailRing()
    now = connection_settings.suspend_elapsed()
    _refresh(ring, now)
    first = ring._keys
    missing = Mock(return_value=[])
    monkeypatch.setattr(mail_relay, "sign_in_keys", missing)
    for i, offset in enumerate([0, 30, 90, 210, 510, 810]):
        _refresh(ring, now + 18_000 + offset - 1)
        assert missing.call_count == i
        _refresh(ring, now + 18_000 + offset)
        assert missing.call_count == i + 1 and ring._keys is first
    _refresh(ring, now + 21_600)
    assert ring._keys is None


@pytest.mark.asyncio
async def test_admitted_wake_survives_refresh_of_same_pairing(paired, signer, monkeypatch):
    now = 0
    monkeypatch.setattr(connection_settings, "suspend_elapsed", lambda: now)
    wakes = Mock()
    monkeypatch.setattr(internal_client, "wake_mail_exchange", wakes)
    ring = mail_ring.MailRing()
    ring.start()
    try:
        await _until(lambda: ring._keys)
        first = ring._keys
        now = 17_998
        assert await ring.accept(_scope(_token(signer)))
        await _until(lambda: wakes.call_count == 1)
        now = 17_999
        assert await ring.accept(_scope(_token(signer)))
        now = 18_000
        _refresh(ring, now)
        assert ring._keys is not first and ring._current(first)
        now = 18_003
        ring._event.set()
        await _until(lambda: wakes.call_count == 2)
    finally:
        ring.stop()
        await _until(lambda: _ended(ring))


def test_key_timer_pairing_change_and_off_cost(paired, monkeypatch):
    homes, calls = paired
    ring = mail_ring.MailRing()
    now = connection_settings.suspend_elapsed()
    _refresh(ring, now)
    _refresh(ring, now + 17_999)
    assert len(calls) == 1
    _refresh(ring, now + 18_000)
    assert len(calls) == 2
    keys = ring._keys
    config = V2Config.load()
    config.remote_access.vibe_cloud.instance_secret = "new-test-pairing"
    config.save()
    assert not ring._current(keys)
    _refresh(ring, now + 21_601)
    assert ring._keys.binding != keys.binding and len(calls) == 3
    homes.switch_off("One")
    state = homes.root / "One" / "state"
    files = set(state.iterdir())
    monkeypatch.setattr(V2Config, "load", Mock(side_effect=AssertionError))
    _refresh(ring, now + 21_602)
    assert ring._keys is None and len(calls) == 3
    V2Config.load.assert_not_called()
    assert set(state.iterdir()) == files and not (state / "mail-key.json").exists()
