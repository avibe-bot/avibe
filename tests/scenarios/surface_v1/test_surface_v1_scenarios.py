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
import sys
import threading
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

PREFIX = "/api/surfaces/v1"
IPC_PREFIX = "/internal/surfaces/v1"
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
        endpoint = await internal_client._resolve_endpoint_async(None)
        async with httpx.AsyncClient(
            base_url=endpoint.base_url, transport=httpx.AsyncHTTPTransport(uds=str(control_socket)),
            headers=endpoint.headers, trust_env=False,
        ) as owner, httpx.AsyncClient(base_url=base, trust_env=False) as native:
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
    invitation = await runtime.owner.post(IPC_PREFIX + "/invitations", json=_invite(digest, **overrides))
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


async def test_surface_owner_enrollment_and_empty_transport(surface_runtime):
    """SURFACE-V1-001: enrollment records digest-only authority and open never starts executable work."""
    runtime = surface_runtime
    before = _business_state()
    bearer, digest = _new_bearer()
    invite = _invite(digest)
    # I/O races on the real writer must reserve exactly one invited digest.
    issued = await asyncio.gather(*[runtime.owner.post(IPC_PREFIX + "/invitations", json=invite) for _ in range(2)])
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
    browser = await runtime.native.post(PREFIX + "/redeem", headers={"Origin": runtime.base}, json=redeem)
    assert browser.status_code == 403
    redeemed = await asyncio.gather(*[runtime.native.post(PREFIX + "/redeem", json=redeem) for _ in range(2)])
    assert sorted(r.status_code for r in redeemed) == [200, 401]
    link = next(r for r in redeemed if r.status_code == 200).json()
    assert link["display_name"] == DISPLAY_NAME and link["target"] == OPEN["target"]
    assert (await runtime.owner.post(IPC_PREFIX + "/invitations", json=invite)).status_code == 409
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
                         "connection_id": ready["connection_id"], "target": {**OPEN["target"], "display_name": "Vibey"},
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
    path = IPC_PREFIX + "/links/" + link_a["surface_id"]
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
        (json.dumps({**OPEN, "target": {**OPEN["target"], "display_name": "spoofed"}}), 1008, "target_mismatch"),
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
    issued = await runtime.owner.post(IPC_PREFIX + "/invitations", json=_invite(digest))
    code = issued.json()["code"]
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(device_surface_invitations.update().values(expires_at=1))
    denied = await runtime.native.post(PREFIX + "/redeem", json={"code": code, "credential_digest": digest})
    assert denied.status_code == 401
    assert (await runtime.owner.post(IPC_PREFIX + "/invitations", json=_invite(digest))).status_code == 200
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
    rotating = await runtime.owner.post(IPC_PREFIX + "/links/" + link.surface_id + "/rotation", json={"credential_digest": digest})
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
    owner = await runtime.owner.post(IPC_PREFIX + "/invitations", json=_invite(digest))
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


async def test_surface_ready_uses_current_bot_display_name(surface_runtime):
    """SURFACE-V1-008: rename follows the profile while the Surface keeps its Bot binding."""
    runtime = surface_runtime
    bearer, registered = await _register(runtime, bot="partner")
    target = registered["target"]
    with BotService() as bots:
        original = bots.get_bot("partner")
        assert original.display_name == "Partner"
        bots.update_bot("partner", display_name="日程伙伴")
        async with _socket(runtime, bearer) as first:
            before = await _open(first, bot="partner")
            assert before["target"] == {**target, "display_name": "日程伙伴"}
            await _send(first, {"type": "close"})
            await _close_code(first, 1000)
        bots.update_bot("partner", display_name="今天的伙伴")
    async with _socket(runtime, bearer) as second:
        after = await _open(second, bot="partner")
        assert after["target"] == {**target, "display_name": "今天的伙伴"}
        assert before["surface_id"] == after["surface_id"] == registered["surface_id"]
        assert before["connection_id"] != after["connection_id"]
    assert device_surface_registry.authenticate(bearer).bot_agent_id == original.agent.id


async def test_surface_management_requires_the_local_cli_and_current_control_bearer(surface_runtime, monkeypatch, capsys):
    """SURFACE-V1-009: a Workbench origin or a legacy IPC caller cannot manage a Surface."""
    from vibe import cli, cli_surface
    from vibe.authorization import AuthorizationContext

    runtime = surface_runtime
    _, digest = _new_bearer()
    fake_id = "sf_" + "f" * 32
    management = {"/invitations": _invite(digest), "/links/" + fake_id + "/rotation": {"credential_digest": digest},
                  "/links/" + fake_id + "/revoke": {}}
    csrf = await runtime.native.get("/api/csrf-token")
    browser = {"Origin": runtime.base, "X-Vibe-CSRF-Token": csrf.json()["csrf_token"]}
    for path, data in management.items():
        denied = await runtime.native.post(PREFIX + path, headers=browser, json=data)
        assert denied.status_code == 404
    runtime.native.cookies.clear()

    control = internal_server.create_app(runtime.controller, instance_id="fixture", bearer_token="fixture-token")

    async def earlier_caller(scope, receive, send):
        scope["state"] = {"avibe_earlier_caller": lambda: True}
        await control(scope, receive, send)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=earlier_caller), base_url="http://localhost") as earlier:
        assert (await earlier.get("/internal/health")).status_code == 200
        for path, data in {**management, "/redeem": {}}.items():
            denied = await earlier.post(IPC_PREFIX + path, json=data)
            assert denied.status_code == 401 and denied.headers["www-authenticate"] == "Bearer"

    async def run_cli(args, authority=None):
        with monkeypatch.context() as patch:
            patch.setattr(sys, "argv", ["vibe", "surface", *args])
            patch.setattr(cli, "_cli_invocation_authority", lambda *_: authority)
            with pytest.raises(SystemExit) as exit_code:
                await asyncio.to_thread(cli.main)
        output = capsys.readouterr()
        return exit_code.value.code, output.out, output.err

    invite_args = ["invite", "--kind", "phone", "--name", DISPLAY_NAME, "--credential-digest", digest]
    rotate_args = ["rotate", fake_id, "--credential-digest", digest]
    revoke_args = ["revoke", fake_id]
    with monkeypatch.context() as patch:
        def unexpected_dispatch(_args):
            pytest.fail("nonlocal Surface management reached the command handler")

        patch.setattr(cli_surface, "cmd_surface", unexpected_dispatch)
        for role in ("member", "viewer", "owner"):
            authority = AuthorizationContext(instance_role=role, subject=role, is_remote=True)
            for args in (invite_args, rotate_args, revoke_args):
                status, output, error = await run_cli(args, authority)
                assert status == 1 and not output
                assert json.loads(error)["code"] == ("forbidden" if role == "owner" else "instance_access_forbidden")
        for args in (invite_args, rotate_args, revoke_args):
            status, output, _ = await run_cli(args, AuthorizationContext(is_remote=True))
            assert status == 1 and not output
    status, output, _ = await run_cli(invite_args)
    assert status == 0
    enrolled = await runtime.native.post(PREFIX + "/redeem", json={"code": json.loads(output)["code"], "credential_digest": digest})
    assert enrolled.status_code == 200 and enrolled.json()["display_name"] == DISPLAY_NAME
    link_id = enrolled.json()["surface_id"]
    _, new_digest = _new_bearer()
    status, output, _ = await run_cli(["rotate", link_id, "--credential-digest", new_digest])
    assert status == 0 and "code" in json.loads(output)
    status, output, _ = await run_cli(["revoke", link_id])
    assert status == 0 and json.loads(output)["surface_id"] == link_id


async def test_surface_preflight_and_gate_protect_verified_work(surface_runtime, monkeypatch):
    """SURFACE-V1-010: guesses never take the writer or count as connections, and the gate bounds queued work."""
    from core.handlers.surfaces import MAX_GATE_OPERATIONS

    runtime = surface_runtime
    bearer, link = await _register(runtime)
    _, digest = _new_bearer()
    invite = await runtime.owner.post(IPC_PREFIX + "/invitations", json=_invite(digest))
    assert invite.status_code == 200

    def refuse_writer(*_args, **_kwargs):
        pytest.fail("invalid invitation attempted to take the writer")

    with monkeypatch.context() as patch:
        patch.setattr(device_surface_registry, "_write", refuse_writer)
        for data in ({"code": _new_bearer()[0], "credential_digest": digest},
                     {"code": invite.json()["code"], "credential_digest": "b" * 64}):
            assert (await runtime.native.post(PREFIX + "/redeem", json=data)).status_code == 401

    with pytest.raises(InvalidStatus) as denial:
        async with _socket(runtime, _new_bearer()[0]):
            pytest.fail("unknown credential was accepted")
    assert denial.value.response.status_code == 401

    entered, release = threading.Event(), threading.Event()
    original_redeem = device_surface_registry.redeem

    def held_redeem(*args):
        entered.set()
        assert release.wait(10)
        return original_redeem(*args)

    credentials = []
    for _ in range(MAX_GATE_OPERATIONS + 1):
        _, digest = _new_bearer()
        invitation = await runtime.owner.post(IPC_PREFIX + "/invitations", json=_invite(digest))
        assert invitation.status_code == 200
        credentials.append({"code": invitation.json()["code"], "credential_digest": digest})
    # Here the test fills the verified queue, not the separately tested pre-auth budget.
    monkeypatch.setattr("core.handlers.surfaces.MAX_PREAUTH_ATTEMPTS", MAX_GATE_OPERATIONS + 1)
    monkeypatch.setattr(device_surface_registry, "redeem", held_redeem)
    path = IPC_PREFIX + "/links/" + link["surface_id"] + "/revoke"
    async with _socket(runtime, bearer) as websocket:
        assert (await _open(websocket))["surface_id"] == link["surface_id"]
        requests = [asyncio.create_task(runtime.owner.post(IPC_PREFIX + "/redeem", json=data)) for data in credentials]
        revoking = None
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            done, _ = await asyncio.wait(requests, timeout=3, return_when=asyncio.FIRST_COMPLETED)
            assert len(done) == 1
            denied = next(iter(done)).result()
            assert denied.status_code == 429 and denied.json() == {"code": "surface_busy"}
            monkeypatch.setattr("core.handlers.surfaces.MAX_PREAUTH_ATTEMPTS", 1)
            invalid = await runtime.owner.post(IPC_PREFIX + "/redeem", json={**credentials[0], "code": _new_bearer()[0]})
            assert invalid.status_code == 401, "verified redeems waiting for the writer must free pre-auth capacity"
            revoking = asyncio.create_task(runtime.owner.post(path, json={}))
            done, _ = await asyncio.wait({revoking}, timeout=0.2)
            assert not done, "revoke must wait for the writer instead of refusing a full queue"
        finally:
            release.set()
            await asyncio.gather(*requests, return_exceptions=True)
            if revoking is not None:
                result = await revoking
        assert result.status_code == 200 and result.json()["surface_id"] == link["surface_id"]
        await _close_code(websocket, 1008, "surface_unauthorized")


def _denial_code(error, status, code):
    assert error.value.response.status_code == status
    assert json.loads(error.value.response.body) == {"code": code}


@pytest.mark.parametrize("boundary", ["public", "ipc"])
@pytest.mark.parametrize("held_route", ["redeem", "conversations"])
async def test_surface_redeem_and_conversations_share_a_preauth_budget(surface_runtime, monkeypatch, boundary, held_route):
    """SURFACE-V1-012: reject before any thread or IPC at each listener, and release after authentication."""
    from vibe import runtime as runtime_state, ui_surface_routes

    runtime = surface_runtime
    bearer, link = await _register(runtime)
    _, digest = _new_bearer()
    invitation = await runtime.owner.post(IPC_PREFIX + "/invitations", json=_invite(digest))
    redeem = {"code": invitation.json()["code"], "credential_digest": digest}
    public = boundary == "public"
    http = runtime.native if public else runtime.owner
    path = (PREFIX if public else IPC_PREFIX) + "/redeem"
    connect_surface = (lambda key: _socket(runtime, key)) if public else internal_client.surface_socket
    module, name = (ui_surface_routes, "_local_native") if public else (runtime_state, "database_migration_in_progress")
    original = getattr(module, name)
    entered, release = threading.Event(), threading.Event()
    calls = []

    def pause_preflight(*args):
        calls.append(None)
        entered.set()
        assert release.wait(10)
        return original(*args)

    async def roundtrip():
        async with connect_surface(bearer) as websocket:
            assert (await _open(websocket))["surface_id"] == link["surface_id"]

    monkeypatch.setattr("core.handlers.surfaces.MAX_PREAUTH_ATTEMPTS", 1)
    start = http.post(path, json=redeem) if held_route == "redeem" else roundtrip()
    with monkeypatch.context() as patch:
        patch.setattr(module, name, pause_preflight)
        held = asyncio.create_task(start)
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            with monkeypatch.context() as refused:
                headers = {}
                if public:
                    def unexpected(*_args, **_kwargs):
                        pytest.fail("over-budget public request reached the network or migration check")

                    refused.setattr(ui_server, "position_snapshot", unexpected)
                    refused.setattr(runtime_state, "database_migration_in_progress", unexpected)
                    headers = {"X-Forwarded-Host": "surface.fixture.test", "X-Forwarded-Proto": "https"}
                denied = await http.post(path, json=redeem, headers=headers)
                assert denied.status_code == 429 and denied.json() == {"code": "surface_busy"}
                with pytest.raises(InvalidStatus) as denial:
                    async with connect_surface(bearer):
                        pytest.fail("pre-authentication capacity was already occupied")
                _denial_code(denial, 429, "surface_busy")
            assert len(calls) == 1, "a refused request reached shared thread work before admission"
        finally:
            # The IPC migration probe can also run later from a held public request.
            release.set()
            completed = await held
    if held_route == "redeem":
        assert completed.status_code == 200
    else:
        assert (await http.post(path, json=redeem)).status_code == 200

    async with connect_surface(bearer) as websocket:
        assert (await _open(websocket))["surface_id"] == link["surface_id"]
        malformed = await http.post(path, content=b"{", headers={"content-type": "application/json"})
        assert malformed.status_code == 422
        with pytest.raises(InvalidStatus) as denial:
            async with connect_surface(_new_bearer()[0]):
                pytest.fail("unknown credential was accepted")
        assert denial.value.response.status_code == 401
        expired = await http.post(path, json=redeem)
        assert expired.status_code == 401 and expired.json() == {"code": "invalid_invitation"}
        await _send(websocket, {"type": "heartbeat"})
        assert await _recv(websocket) == {"type": "heartbeat"}


@pytest.mark.parametrize("boundary", ["public", "ipc"])
async def test_surface_preauth_budget_releases_on_cancellation(surface_runtime, monkeypatch, boundary):
    """SURFACE-V1-012: cancelling a real request while it awaits a body frees the slot."""
    public = boundary == "public"
    app = ui_server.app if public else internal_server.create_app(
        surface_runtime.controller, instance_id="fixture", bearer_token="fixture-token",
    )
    path = (PREFIX if public else IPC_PREFIX) + "/redeem"
    headers = {"content-type": "application/json", **({} if public else _headers("fixture-token"))}
    body_requested = asyncio.Event()

    async def incomplete_body():
        body_requested.set()
        await asyncio.Event().wait()
        yield b"{}"

    monkeypatch.setattr("core.handlers.surfaces.MAX_PREAUTH_ATTEMPTS", 1)
    async with httpx.AsyncClient(
        base_url="http://127.0.0.1", transport=httpx.ASGITransport(app=app), headers=headers,
    ) as client:
        held = asyncio.create_task(client.post(path, content=incomplete_body()))
        try:
            await asyncio.wait_for(body_requested.wait(), 3)
            assert (await client.post(path, json={})).status_code == 429
            if not public:
                invite = await client.post(IPC_PREFIX + "/invitations", json=_invite(_new_bearer()[1]))
                assert invite.status_code == 200
        finally:
            held.cancel()
            with pytest.raises(asyncio.CancelledError):
                await held
        status = await client.post(path, content=b"{")
        assert status.status_code == 422


async def test_surface_preauth_budget_releases_on_control_transport_failure(surface_runtime, monkeypatch):
    """SURFACE-V1-012: failed public IPC attempts do not leak HTTP or WebSocket slots."""
    runtime = surface_runtime
    bearer, link = await _register(runtime)
    monkeypatch.setattr("core.handlers.surfaces.MAX_PREAUTH_ATTEMPTS", 1)

    async def unavailable(_):
        raise internal_client.InternalServerUnavailable("fixture")

    with monkeypatch.context() as patch:
        patch.setattr(internal_client, "_resolve_endpoint_async", unavailable)
        for _ in range(2):
            denied = await runtime.native.post(PREFIX + "/redeem", json={})
            assert denied.status_code == 503 and denied.json() == {"code": "surface_transport_unavailable"}
            with pytest.raises(InvalidStatus) as denial:
                async with _socket(runtime, bearer):
                    pytest.fail("an unavailable Controller cannot admit a Surface")
            _denial_code(denial, 503, "surface_transport_unavailable")
    async with _socket(runtime, bearer) as websocket:
        assert (await _open(websocket))["surface_id"] == link["surface_id"]
