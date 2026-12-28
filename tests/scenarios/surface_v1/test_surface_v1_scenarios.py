"""Surface v1 through the serving UI, private Controller IPC, and SQLite."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
import hashlib
import json
import os
import secrets
import socket
import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select
import uvicorn
from websockets.asyncio.client import connect, unix_connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from config import paths
from config.v2_config import V2Config
from core import internal_server
from core.bots import BotService
from storage import device_surface_registry
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import (
    agent_runs, agent_sessions, device_surface_credentials, device_surface_invitations,
    device_surface_links, device_surface_requests, message_deliveries, messages,
)
from tests.test_internal_server import _build_controller_double
from vibe import internal_client, ui_server
from vibe.authorization import context_from_session_payload

PREFIX = "/api/surfaces/v1"
OPEN = {"type": "surface.open", "protocol": "avibe-surface-v1",
        "target": {"bot": "main", "conversation": {"kind": "main"}}}
DISPLAY_NAME = "家里的电话 🎧"
pytestmark = pytest.mark.skipif(os.name == "nt", reason="drives the POSIX private control listener")


async def _start(task, ready):
    waiting = asyncio.create_task(ready.wait())
    try:
        done, _ = await asyncio.wait({task, waiting}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            task.result()
            pytest.fail("listener exited before accepting connections")
        assert ready.is_set(), "listener did not start"
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)


@pytest.fixture
async def surface_runtime(tmp_path, monkeypatch):
    # Conftest redirected the whole process and credential resolution before collection.
    assert paths.get_vibe_remote_dir().is_relative_to(tmp_path)
    V2Config.default().save()
    ensure_sqlite_state()
    with BotService() as bots:
        bots.ensure_main_bot()
        bots.create_bot(display_name="Partner", handle="partner")
    controller = _build_controller_double()
    controller._delivery_recovery_complete = None
    controller._loop_watchdog = None
    controller._internal_server_listening = asyncio.Event()
    socket_dir = tempfile.TemporaryDirectory(prefix="svs-")
    control_socket = Path(socket_dir.name) / "dispatch.sock"
    monkeypatch.setenv("VIBE_INTERNAL_DISPATCH_SOCKET", str(control_socket))
    control = asyncio.create_task(internal_server.serve(controller, socket_path=control_socket))

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    ui = internal_server._create_controller_loop_server(uvicorn.Config(
        ui_server.app, access_log=False, log_config=None, proxy_headers=False, lifespan="off",
    ))
    ui.listening = asyncio.Event()
    serving = asyncio.create_task(ui.serve(sockets=[listener]))
    base = f"http://127.0.0.1:{port}"
    try:
        await _start(control, controller._internal_server_listening)
        await _start(serving, ui.listening)
        async with httpx.AsyncClient(base_url=base, trust_env=False) as owner, httpx.AsyncClient(
            base_url=base, trust_env=False,
        ) as native:
            csrf = await owner.get("/api/csrf-token")
            assert csrf.status_code == 200
            owner.headers.update({"Origin": base, "X-Vibe-CSRF-Token": csrf.json()["csrf_token"]})
            yield SimpleNamespace(base=base, owner=owner, native=native, controller=controller)
    finally:
        ui.should_exit = True
        try:
            await asyncio.wait_for(serving, 5)
        finally:
            listener.close()
            control.cancel()
            try:
                with suppress(asyncio.CancelledError):
                    await control
            finally:
                socket_dir.cleanup()


def _new_bearer():
    value = secrets.token_urlsafe(32)
    return value, hashlib.sha256(value.encode("ascii")).hexdigest()


def _invite(digest, **overrides):
    return {"kind": "phone", "display_name": DISPLAY_NAME, "credential_digest": digest, **overrides}


def _headers(bearer):
    return {"Authorization": f"Bearer {bearer}"}


async def _register(runtime, **overrides):
    bearer, digest = _new_bearer()
    invitation = await runtime.owner.post(PREFIX + "/invitations", json=_invite(digest, **overrides))
    assert invitation.status_code == 200, invitation.text
    code = invitation.json()["code"]
    redemption = await runtime.native.post(PREFIX + "/redeem", json={"code": code, "credential_digest": digest})
    assert redemption.status_code == 200, redemption.text
    return bearer, redemption.json()


def _socket(runtime, bearer, *, suffix="", headers=None):
    url = runtime.base.replace("http://", "ws://", 1) + PREFIX + "/conversations" + suffix
    return connect(url, additional_headers={**_headers(bearer), **(headers or {})}, proxy=None, close_timeout=2)


async def _send(socket, frame):
    await socket.send(json.dumps(frame))


async def _recv(socket):
    return json.loads(await asyncio.wait_for(socket.recv(), 3))


async def _open(socket, *, bot="main"):
    await _send(socket, {**OPEN, "target": {**OPEN["target"], "bot": bot}})
    return await _recv(socket)


async def _close_code(socket, code, reason=None):
    with pytest.raises(ConnectionClosed) as error:
        await asyncio.wait_for(socket.recv(), 3)
    assert error.value.rcvd.code == code
    if reason:
        assert error.value.rcvd.reason == reason


def _business_state():
    with get_cached_sqlite_engine().connect() as conn:
        return [conn.execute(select(table)).all() for table in (agent_sessions, agent_runs, messages, message_deliveries)]


async def test_surface_owner_enrollment_and_empty_transport(surface_runtime, monkeypatch):
    """SURFACE-V1-001: enrollment records digest-only authority and open never starts executable work."""
    runtime = surface_runtime
    before = _business_state()
    bearer, digest = _new_bearer()
    invite = _invite(digest)
    direct = await runtime.native.post(PREFIX + "/invitations", json=invite)
    assert direct.status_code == 403  # Missing Workbench origin and CSRF.
    runtime.native.cookies.clear()  # The Workbench refusal may set its CSRF cookie.
    with monkeypatch.context() as patch:
        member = context_from_session_payload({"sub": "member-id", "vibe_instance_role": "member"})
        patch.setattr(ui_server, "_request_authorization_context", lambda *_: member)
        refused = await runtime.owner.post(PREFIX + "/invitations", json=invite)
        assert refused.status_code == 403 and refused.json()["code"] == "surface_owner_required"
    # I/O races on the real writer must reserve exactly one invited digest.
    issued = await asyncio.gather(*[runtime.owner.post(PREFIX + "/invitations", json=invite) for _ in range(2)])
    assert sorted(r.status_code for r in issued) == [200, 409]
    assert next(r for r in issued if r.status_code == 409).json() == {"code": "credential_already_used"}
    invitation = next(r for r in issued if r.status_code == 200)
    assert invitation.headers["cache-control"] == "no-store"
    code = invitation.json()["code"]
    with get_cached_sqlite_engine().connect() as conn:
        pending = conn.execute(select(device_surface_invitations)).mappings().one()
        assert pending["digest"] == hashlib.sha256(code.encode("ascii")).hexdigest()
        assert pending["credential_digest"] == digest
        assert not conn.execute(select(device_surface_links)).first()
    redeem = {"code": code, "credential_digest": digest}
    wrong = await runtime.native.post(PREFIX + "/redeem", json={**redeem, "credential_digest": "a" * 64})
    assert wrong.status_code == 401
    browser = await runtime.owner.post(PREFIX + "/redeem", json=redeem)
    assert browser.status_code == 403
    redeemed = await asyncio.gather(*[runtime.native.post(PREFIX + "/redeem", json=redeem) for _ in range(2)])
    assert sorted(r.status_code for r in redeemed) == [200, 401]
    link = next(r for r in redeemed if r.status_code == 200).json()
    assert link["display_name"] == DISPLAY_NAME and link["target"] == OPEN["target"]
    assert (await runtime.owner.post(PREFIX + "/invitations", json=invite)).status_code == 409
    with get_cached_sqlite_engine().connect() as conn:
        row = conn.execute(select(device_surface_links)).mappings().one()
        assert row["owner_subject"] == "local:owner" and row["instance_id"] and row["pairing_epoch"]
        assert conn.execute(select(device_surface_credentials.c.digest)).scalar_one() == digest
        assert not conn.execute(select(device_surface_invitations)).first()
        assert not conn.execute(select(device_surface_requests)).first()
    with pytest.raises(InvalidStatus) as error:
        async with _socket(runtime, _new_bearer()[0]):
            pytest.fail("unknown credential admitted")
    assert error.value.response.status_code == 401
    async with _socket(runtime, bearer) as websocket:
        ready = await _open(websocket)
        assert ready == {"type": "surface.ready", "surface_id": link["surface_id"],
                         "connection_id": ready["connection_id"], "target": OPEN["target"],
                         "manifest": {"protocol": "avibe-surface-v1", "capabilities": ["heartbeat", "close"]},
                         "context_policy": "full_partner_context_v1", "limits": {
                             "max_frame_bytes": 4096, "heartbeat_timeout_seconds": 45,
                             "heartbeat_min_interval_ms": 250, "max_connections_per_surface": 1,
                         }}
        assert ready["connection_id"].startswith("sc_") and ready["connection_id"] != link["surface_id"]
        await _send(websocket, {"type": "heartbeat"})
        assert await _recv(websocket) == {"type": "heartbeat"}
        await _send(websocket, {"type": "close"})
        await _close_code(websocket, 1000)
    assert _business_state() == before
    runtime.controller.message_handler.handle_user_message.assert_not_awaited()
    # Assert raw storage too, including stale invitation values in the WAL.
    for path in paths.get_state_dir().glob("*.sqlite*"):
        assert bearer.encode() not in path.read_bytes() and code.encode() not in path.read_bytes()


async def test_surface_rotation_and_revocation_share_socket_authority(surface_runtime):
    """SURFACE-V1-002: rotation and revocation fence the exact link across UI and private IPC."""
    runtime = surface_runtime
    a, link_a = await _register(runtime, bot="partner")
    b, link_b = await _register(runtime)
    next_a, digest = _new_bearer()
    _, superseded = _new_bearer()
    path = PREFIX + "/links/" + link_a["surface_id"]
    rotating = await runtime.owner.post(path + "/rotation", json={"credential_digest": digest})
    stale = await runtime.owner.post(path + "/rotation", json={"credential_digest": superseded})
    assert rotating.status_code == stale.status_code == 200
    async with internal_client.surface_socket(a) as old, _socket(runtime, b) as other:
        old_ready = await _open(old, bot="partner")
        assert (await _open(other))["surface_id"] == link_b["surface_id"]
        with pytest.raises(InvalidStatus) as duplicate:
            async with _socket(runtime, a):
                pytest.fail("the same Surface has one slot across both transports")
        assert duplicate.value.response.status_code == 409
        changed = await runtime.native.post(PREFIX + "/redeem", json={"code": rotating.json()["code"], "credential_digest": digest})
        assert changed.status_code == 200 and changed.json() == link_a
        await _close_code(old, 1008, "surface_unauthorized")
        retired = await runtime.native.post(PREFIX + "/redeem", json={"code": stale.json()["code"], "credential_digest": superseded})
        assert retired.status_code == 401
        with pytest.raises(InvalidStatus):
            async with _socket(runtime, a):
                pytest.fail("rotated credential admitted")
        async with _socket(runtime, next_a) as current:
            ready = await _open(current, bot="partner")
            assert ready["surface_id"] == old_ready["surface_id"] and ready["connection_id"] != old_ready["connection_id"]
            revoked = await runtime.owner.post(path + "/revoke", json={})
            assert revoked.status_code == 200 and revoked.json()["surface_id"] == link_a["surface_id"]
            await _close_code(current, 1008, "surface_unauthorized")
        await _send(other, {"type": "heartbeat"})
        assert await _recv(other) == {"type": "heartbeat"}
        again = await runtime.owner.post(path + "/revoke", json={})
        assert again.json() == revoked.json()
    with pytest.raises(InvalidStatus):
        async with internal_client.surface_socket(next_a):
            pytest.fail("revoked credential admitted")


async def test_surface_strict_ingress_and_protocol(surface_runtime):
    """SURFACE-V1-003: strict native headers and the three bounded client frame types."""
    runtime = surface_runtime
    bearer, _ = await _register(runtime)
    for suffix, headers in (("?credential=ignored", {}), ("/", {}), ("", {"Origin": runtime.base}),
                            ("", {"Cookie": "vibe_access_session=fixture"}), ("", {"CF-Connecting-IP": "192.168.1.8"}),
                            ("", {"X-Forwarded-Host": "localhost"}), ("", {"Sec-WebSocket-Protocol": "candidate"})):
        with pytest.raises(InvalidStatus):
            async with _socket(runtime, bearer, suffix=suffix, headers=headers):
                pytest.fail(f"non-canonical ingress admitted: {suffix!r}, {tuple(headers)}")
    endpoint = await internal_client._resolve_endpoint_async(None)
    with pytest.raises(InvalidStatus):
        async with unix_connect(str(endpoint.socket_path), uri="ws://localhost/internal/surfaces/v1/conversations",
                                additional_headers={"X-Avibe-Surface-Authorization": _headers(bearer)["Authorization"]}):
            pytest.fail("Surface bearer cannot replace Control IPC proof")
    for frame, code, reason in (
        (json.dumps({**OPEN, "protocol": "avibe-surface-v2"}), 1008, "unsupported_protocol"),
        (json.dumps({**OPEN, "target": {**OPEN["target"], "bot": "partner"}}), 1008, "target_mismatch"),
        (json.dumps({**OPEN, "owner_subject": "user"}), 1008, "invalid_payload"),
        ('{"type":"surface.open","type":"surface.open"}', 1008, "invalid_payload"),
        (b"{}", 1008, "invalid_frame"),
        (" " * 4097, 1009, "frame_too_large"),
    ):
        async with _socket(runtime, bearer) as websocket:
            await websocket.send(frame)
            await _close_code(websocket, code, reason)
    for frame in ({"type": "input.text", "request_id": "fixture", "text": "no work"},
                  {"type": "output.completed"}, {"type": "turn.interrupt"}, {"type": "heartbeat", "extra": True}):
        async with _socket(runtime, bearer) as websocket:
            await _open(websocket)
            await _send(websocket, frame)
            await _close_code(websocket, 1008, "invalid_frame")
    runtime.controller.message_handler.handle_user_message.assert_not_awaited()
    with get_cached_sqlite_engine().connect() as conn:
        assert not conn.execute(select(device_surface_requests)).first()


async def test_surface_expired_invitation_and_binding_epoch_are_terminal(surface_runtime):
    """SURFACE-V1-004: expiry and a retired installation generation fence existing authority."""
    from storage import device_registry

    runtime = surface_runtime
    bearer, _ = await _register(runtime)
    _, digest = _new_bearer()
    issued = await runtime.owner.post(PREFIX + "/invitations", json=_invite(digest))
    code = issued.json()["code"]
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(device_surface_invitations.update().values(expires_at=1))
    denied = await runtime.native.post(PREFIX + "/redeem", json={"code": code, "credential_digest": digest})
    assert denied.status_code == 401
    assert (await runtime.owner.post(PREFIX + "/invitations", json=_invite(digest))).status_code == 200
    async with _socket(runtime, bearer) as websocket:
        await _open(websocket)
        # Drive the existing durable pairing retirement boundary against the isolated main registry.
        await asyncio.to_thread(device_registry.retire_binding, "fixture-retired-signed-binding", now=1)
        await _send(websocket, {"type": "heartbeat"})
        await _close_code(websocket, 1008, "surface_unauthorized")
    fresh, _ = await _register(runtime)
    with pytest.raises(InvalidStatus):
        async with _socket(runtime, bearer):
            pytest.fail("the new standalone epoch reactivated a pre-pairing credential")
    async with _socket(runtime, fresh) as websocket:
        assert (await _open(websocket))["type"] == "surface.ready"


async def test_surface_request_claim_is_atomic_and_replayable(surface_runtime):
    """SURFACE-V1-005: stable link-scoped claims replay, conflict and roll back with their consumer."""
    from core.surface_v1 import SurfaceError

    runtime = surface_runtime
    bearer, registered = await _register(runtime)
    link = device_surface_registry.authenticate(bearer)
    payload = {"type": "input.text", "text": "早上好"}
    target = registered["target"]

    def claim(current, *, request_id="r1", where=target, data=payload):
        with device_surface_registry.request_transaction(current) as conn:
            return device_surface_registry.claim_request(conn, current, request_id, target=where, payload=data)

    claims = await asyncio.gather(*[asyncio.to_thread(claim, link) for _ in range(2)])
    assert {claim.created for claim in claims} == {True, False}
    assert all(claim.delivery_id is None and claim.turn_id is None for claim in claims)
    with pytest.raises(RuntimeError, match="consumer rolled back"):
        with device_surface_registry.request_transaction(link) as conn:
            device_surface_registry.claim_request(conn, link, "rolled-back", target=target, payload=payload)
            raise RuntimeError("consumer rolled back")
    assert claim(link, request_id="rolled-back").created
    other, _ = await _register(runtime)
    assert claim(device_surface_registry.authenticate(other)).created
    new, digest = _new_bearer()
    rotating = await runtime.owner.post(PREFIX + "/links/" + link.surface_id + "/rotation", json={"credential_digest": digest})
    response = await runtime.native.post(PREFIX + "/redeem", json={"code": rotating.json()["code"], "credential_digest": digest})
    assert response.status_code == 200
    with pytest.raises(SurfaceError, match="surface_unauthorized"):
        claim(link)
    async with _socket(runtime, new) as websocket:
        assert (await _open(websocket))["surface_id"] == link.surface_id
    current = device_surface_registry.authenticate(new)
    assert not claim(current).created
    for kwargs in ({"data": {**payload, "text": "再见"}}, {"where": {**target, "conversation": {"kind": "topic", "id": "t1"}}}):
        with pytest.raises(SurfaceError, match="request_conflict"):
            claim(current, **kwargs)
    with sqlite3.connect(paths.get_sqlite_state_path()) as conn:
        assert "早上好" not in " ".join(str(row) for row in conn.execute("select * from device_surface_requests"))


async def test_surface_lan_ingress_requires_declared_tls_and_private_peer(surface_runtime, monkeypatch):
    """SURFACE-V1-006: an authorized native link works through only the declared private TLS route."""
    runtime = surface_runtime
    monkeypatch.setenv("VIBE_UI_TRUSTED_PROXY_IPS", "127.0.0.1")
    monkeypatch.setenv("VIBE_UI_TRUSTED_PUBLIC_ORIGINS", "https://surface.fixture.test")
    # This listener sees the trusted proxy's connection after TLS termination.
    proxy = {"Host": "surface.fixture.test", "X-Forwarded-Host": "surface.fixture.test",
             "X-Forwarded-Proto": "https", "X-Forwarded-For": "192.168.40.6"}
    bearer, digest = _new_bearer()
    owner = await runtime.owner.post(PREFIX + "/invitations", json=_invite(digest))
    data = {"code": owner.json()["code"], "credential_digest": digest}
    for headers in ({**proxy, "X-Forwarded-Proto": "http"}, {**proxy, "X-Forwarded-For": "8.8.8.8"},
                    {**proxy, "X-Forwarded-For": "192.168.40.6, 8.8.8.8"},
                    {**proxy, "X-Forwarded-Host": "mismatch.fixture.test"},
                    {**proxy, "CF-Connecting-IP": "192.168.40.6"}):
        rejected = await runtime.native.post(PREFIX + "/redeem", headers=headers, json=data)
        assert rejected.status_code >= 400
    admitted = await runtime.native.post(PREFIX + "/redeem", headers=proxy, json=data)
    assert admitted.status_code == 200, admitted.text
    # Open via Uvicorn's WebSocket Host; the proxy's Host is the actual external authority.
    async with connect(
        "ws://surface.fixture.test" + PREFIX + "/conversations", host="127.0.0.1",
        port=int(runtime.base.rsplit(":", 1)[-1]), proxy=None,
        additional_headers={**_headers(bearer), **{k: v for k, v in proxy.items() if k != "Host"}},
    ) as websocket:
        assert (await _open(websocket))["surface_id"] == admitted.json()["surface_id"]
