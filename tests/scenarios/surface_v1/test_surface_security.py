"""SURFACE-SEC: management process authority and bearer-only local adapters.

Existing transport tests admitted every local control bearer and compared entire
manifests. These tests pin the security boundaries without a live runtime.
"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from config.v2_config import V2Config
from core import surface_v1 as wire
from core.handlers import surfaces
from storage import device_surface_registry as registry
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import device_surface_links as links
from tests.scenarios.surface_v1.test_surface_v1_scenarios import (
    _new_bearer, _open, _recv, _register, _send, _socket, surface_runtime,  # noqa: F401
)
from tests.test_binding_reset import paired_reset_base  # noqa: F401
from tests.test_pairing_recovery import pairing_host  # noqa: F401


@pytest.fixture
def enrolled():
    from core.bots import BotService
    V2Config.default().save()
    ensure_sqlite_state()
    with BotService() as bots:
        bots.ensure_main_bot()

    def enroll():
        bearer, digest = _new_bearer()
        invitation = registry.issue("phone", "Fixture phone", "main", digest)
        link = registry.redeem(registry.precheck_redeem(invitation["code"], digest), digest)
        return bearer, link
    return enroll


def store_manifest(link, value):
    with get_cached_sqlite_engine().begin() as db:
        db.execute(links.update().where(links.c.surface_id == link.surface_id).values(manifest=value))


@pytest.mark.parametrize("manifest", [
    {}, {"protocol": wire.PROTOCOL},
    {"protocol": "future", "credential_policy": "owner_process_v1"},
    {"protocol": wire.PROTOCOL, "credential_policy": "old"},
    {"protocol": wire.PROTOCOL, "credential_policy": None},
    {"protocol": wire.PROTOCOL, "credential_policy": []},
    [], None, "damaged", "{", "[",
])
def test_incompatible_credentials_are_fixed_401(enrolled, manifest):
    """SURFACE-SEC-002: missing, old and damaged policy cannot become service errors."""
    bearer, link = enrolled()
    store_manifest(link, manifest if isinstance(manifest, str) else json.dumps(manifest))
    with pytest.raises(wire.SurfaceError) as error:
        registry.authenticate(bearer)
    assert (error.value.status, error.value.code) == (401, "surface_unauthorized")


@pytest.mark.parametrize("capabilities", [[], ["heartbeat"], ["future_feature", "input.text"]])
def test_capability_evolution_preserves_compatible_credentials(enrolled, capabilities):
    """SURFACE-SEC-003: capabilities describe runtime, never credential authority."""
    bearer, link = enrolled()
    manifest = {**link.manifest, "capabilities": capabilities}
    store_manifest(link, json.dumps(manifest))
    current = registry.authenticate(bearer)
    assert current.surface_id == link.surface_id
    assert current.manifest["credential_policy"] == "owner_process_v1"
    ready = surfaces.Connection(current).ready("Fixture Bot")
    assert ready["manifest"] == wire.manifest()


def test_policy_changes_fence_already_authenticated_links(enrolled):
    bearer, link = enrolled()
    assert registry.authenticate(bearer) == link
    store_manifest(link, json.dumps({"protocol": wire.PROTOCOL, "capabilities": []}))
    for check in (lambda: registry.check(link), lambda: registry.record_open(link)):
        with pytest.raises(wire.SurfaceError) as error:
            check()
        assert (error.value.status, error.value.code) == (401, "surface_unauthorized")


def test_actual_storage_failure_stays_fixed_503(enrolled, monkeypatch):
    bearer, _ = enrolled()
    def unavailable(**kwargs):
        raise OSError("private storage details")
    monkeypatch.setattr(registry, "get_cached_sqlite_engine", unavailable)
    with pytest.raises(wire.SurfaceError) as error:
        registry.authenticate(bearer)
    assert (error.value.status, str(error.value)) == (503, "surface_registry_unavailable")


def test_rollback_reset_upgrade_never_revives_credentials(enrolled):
    """SURFACE-SEC-004: PR1a reset remains effective across a policy rollback."""
    from storage import device_registry
    before, link = enrolled()
    assert registry.authenticate(before) == link
    # PR1a reset retires the local epoch independently of the link manifest.
    device_registry.retire_binding("fixture-old-version-reset", now=1)
    legacy, legacy_link = enrolled()
    # PR1a issuance persisted only protocol/capabilities. Reproduce that released
    # row shape, keeping real credential issuance and the real reset writer.
    store_manifest(legacy_link, json.dumps({"protocol": wire.PROTOCOL, "capabilities": ["heartbeat", "close"]}))
    for credential in (before, legacy):
        with pytest.raises(wire.SurfaceError) as error:
            registry.authenticate(credential)
        assert (error.value.status, error.value.code) == (401, "surface_unauthorized")
    fresh, fresh_link = enrolled()
    assert registry.authenticate(fresh) == fresh_link
    with get_cached_sqlite_engine().connect() as db:
        assert db.scalar(select(links.c.manifest).where(links.c.surface_id == fresh_link.surface_id))


def test_legacy_rotation_cannot_inherit_new_policy(enrolled):
    """An old writer increments link generation without minting policy authority."""
    from storage.models import device_surface_credentials as credentials
    bearer, link = enrolled()
    legacy, digest = _new_bearer()
    with get_cached_sqlite_engine().begin() as db:
        db.execute(links.update().where(links.c.surface_id == link.surface_id).values(generation=2))
        db.execute(credentials.insert().values(digest=digest, surface_id=link.surface_id, generation=2))
    for credential in (bearer, legacy):
        with pytest.raises(wire.SurfaceError) as error:
            registry.authenticate(credential)
        assert error.value.status == 401


@pytest.mark.parametrize("path", ["/invitations", "/links/sf_" + "a" * 32 + "/rotation", "/links/sf_" + "a" * 32 + "/revoke"])
@pytest.mark.parametrize("source", ["agent", "gone", "missing", "tcp-agent"])
async def test_controller_management_refuses_before_body(monkeypatch, path, source):
    """SURFACE-SEC-001: trusted kernel classification precedes body and mutation."""
    from vibe import local_caller as callers
    app = FastAPI()
    surfaces.register_ipc_routes(app)
    caller = callers.Caller("fixture", "started by Avibe", "ses_fixture")
    def lookup():
        if source == "gone":
            raise callers.CallerGone
        return caller
    calls = []
    def tcp(client, server, *, require_identity=False):
        assert require_identity
        calls.append((client, server))
        return caller
    monkeypatch.setattr(callers, "local_caller", tcp)
    async def body_read(_):
        pytest.fail("refused management read its body")
    monkeypatch.setattr(surfaces, "request_object", body_read)

    async def direct(scope, receive, send):
        scope["server"] = ("127.0.0.1", 9123) if source == "tcp-agent" else None
        scope["client"] = ("127.0.0.1", 49152) if source == "tcp-agent" else None
        if source in {"agent", "gone"}:
            scope.setdefault("state", {})["avibe_local_caller"] = lookup
        await app(scope, receive, send)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=direct), base_url="http://localhost") as client:
        response = await client.post(wire.IPC_PREFIX + wire.VERSION + path,
            headers={"X-Avibe-Local-Caller": "owner", "X-Forwarded-For": "127.0.0.1"},
            json={"caller": "owner", "agent": None})
    assert response.status_code == 403
    assert response.json() == {"code": "surface_unauthorized"}
    assert calls == ([(('127.0.0.1', 49152), ('127.0.0.1', 9123))] if source == "tcp-agent" else [])


async def test_owner_management_completes_redemption_in_one_call(enrolled, monkeypatch):
    from vibe import local_caller as callers
    app = FastAPI()
    surfaces.register_ipc_routes(app)
    async def direct(scope, receive, send):
        scope.setdefault("state", {})["avibe_local_caller"] = lambda: callers.Caller("Owner terminal")
        await app(scope, receive, send)
    bearer, digest = _new_bearer()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=direct), base_url="http://localhost") as client:
        answer = await client.post(wire.IPC_PREFIX + wire.VERSION + "/invitations", json={
            "kind": "phone", "display_name": "Fixture", "credential_digest": digest})
        assert answer.status_code == 200
        assert "code" not in answer.json()
        assert registry.authenticate(bearer).surface_id == answer.json()["surface_id"]
        forbidden = await client.post(wire.IPC_PREFIX + wire.VERSION + "/redeem", json={})
        assert forbidden.status_code == 404


async def test_adapter_bearer_needs_no_process_identity(surface_runtime, monkeypatch):
    """SURFACE-SEC-005: real UI relay admits a valid bearer without a process lookup."""
    from vibe import local_caller as callers
    bearer, link = await _register(surface_runtime)
    forbidden = Mock(side_effect=AssertionError("adapter connection inspected a process"))
    monkeypatch.setattr(callers, "local_caller", forbidden)
    monkeypatch.setattr(callers, "caller_for_pid", forbidden)
    async with _socket(surface_runtime, bearer) as websocket:
        assert (await _open(websocket))["surface_id"] == link["surface_id"]
        await _send(websocket, {"type": "request.status", "request_id": "not-submitted"})
        assert await _recv(websocket) == {
            "type": "request.error", "request_id": "not-submitted",
            "code": "request_not_found", "retryable": False,
        }
    forbidden.assert_not_called()


async def test_controller_route_cannot_forge_control_authentication(monkeypatch):
    """SURFACE-SEC-006: mounting the route without control auth never admits a link."""
    from starlette.testclient import TestClient, WebSocketDenialResponse
    monkeypatch.setattr(registry, "authenticate", Mock(side_effect=AssertionError("untrusted control ingress")))
    bearer, _ = _new_bearer()
    control = FastAPI()
    surfaces.register_ipc_routes(control)
    with TestClient(control) as client:
        with pytest.raises(WebSocketDenialResponse) as denied:
            with client.websocket_connect(wire.IPC_CONVERSATIONS, headers={
                wire.IPC_SURFACE_AUTH: "Bearer " + bearer, "Authorization": "Bearer fixture-control",
                "X-Avibe-Control-Authenticated": "true", "X-Avibe-Local-Caller": "owner",
            }):
                pytest.fail("client headers forged trusted Controller admission")
    assert denied.value.status_code == 403
    registry.authenticate.assert_not_called()


async def test_controller_transport_requires_both_bearers(surface_runtime):
    """SURFACE-SEC-006: the real relay needs control AND Surface authority."""
    from websockets.asyncio.client import unix_connect
    from websockets.exceptions import InvalidStatus
    from vibe import internal_client
    bearer, link = await _register(surface_runtime)
    endpoint = await internal_client._resolve_endpoint_async(None)
    for control in (None, "Bearer wrong", endpoint.headers["Authorization"]):
        for surface in (None, "Bearer " + _new_bearer()[0], "Bearer " + bearer):
            headers = {"X-Avibe-Control-Authenticated": "true", "X-Avibe-Local-Caller": "owner"}
            if control is not None:
                headers["Authorization"] = control
            if surface is not None:
                headers[wire.IPC_SURFACE_AUTH] = surface
            socket = unix_connect(str(endpoint.socket_path), uri="ws://localhost" + wire.IPC_CONVERSATIONS,
                                  additional_headers=headers)
            if control == endpoint.headers["Authorization"] and surface == "Bearer " + bearer:
                async with socket as websocket:
                    assert (await _open(websocket))["surface_id"] == link["surface_id"]
            else:
                with pytest.raises(InvalidStatus) as denied:
                    async with socket:
                        pytest.fail("one credential replaced the other")
                assert denied.value.response.status_code == (401 if control == endpoint.headers["Authorization"] else 403)


async def test_peer_policy_receives_actual_endpoints_without_classification(monkeypatch):
    from vibe import local_caller as callers
    from core import surface_peer_policy as policy
    from starlette.requests import HTTPConnection
    seen = []
    endpoints = (("127.0.0.1", 49152), ("127.0.0.1", 5123))
    monkeypatch.setattr(callers, "local_caller", Mock(side_effect=AssertionError("unexpected process lookup")))
    fake = SimpleNamespace(admit_loopback=lambda *args: seen.append(args))
    monkeypatch.setattr(policy, "POLICY", fake)
    connection = HTTPConnection({"type": "websocket", "client": endpoints[0], "server": endpoints[1]})
    await policy.require_loopback_peer(connection)
    assert seen == [endpoints]
    assert asyncio.get_running_loop()


@pytest.mark.parametrize("platform", ["darwin", "linux"])
@pytest.mark.parametrize("failure", [None, "uid", "pid", "executable", "kernel"])
def test_unix_peer_identity_requires_kernel_pid_and_executable(monkeypatch, platform, failure):
    import os
    import socket
    import struct
    from core import control_ipc
    monkeypatch.setattr(control_ipc.sys, "platform", platform)
    monkeypatch.setattr(socket, "SO_PEERCRED", 17, raising=False)
    pid, uid = (0 if failure == "pid" else 123), os.geteuid() + int(failure == "uid")
    sock = Mock(family=socket.AF_UNIX)
    if failure == "kernel":
        sock.getsockopt.side_effect = OSError("fixture inaccessible kernel identity")
    elif platform == "darwin":
        sock.getsockopt.side_effect = [struct.pack("II", 0, uid), struct.pack("i", pid)]
    else:
        sock.getsockopt.return_value = struct.pack("iII", pid, uid, 0)
    def lookup(process, buffer, size):
        if failure == "executable":
            return 0
        buffer.value = b"/fixture/python"
        return len(buffer.value)
    monkeypatch.setattr(control_ipc, "_proc_pidpath", lambda: lookup)
    def executable(path):
        if failure == "executable":
            raise OSError("fixture process gone")
        return "/fixture/python"
    monkeypatch.setattr(os, "readlink", executable)
    if failure:
        with pytest.raises(OSError):
            control_ipc.unix_peer_identity(sock)
    else:
        peer = control_ipc.unix_peer_identity(sock)
        assert (peer.pid, peer.uid, peer.executable) == (123, uid, "/fixture/python")


async def test_real_uds_controller_uses_kernel_peer_before_body(surface_runtime, monkeypatch):
    """The serving UnixHTTPProtocol supplies identity without client provenance."""
    from vibe import local_caller
    runtime = surface_runtime
    monkeypatch.setattr(local_caller, "caller_for_pid", runtime.real_classifier)
    def unread(_):
        pytest.fail("Agent request body was read")
    monkeypatch.setattr(surfaces, "request_object", unread)
    for suffix in ("/invitations", "/links/sf_" + "a" * 32 + "/rotation", "/links/sf_" + "a" * 32 + "/revoke"):
        answer = await runtime.owner.post(wire.IPC_PREFIX + wire.VERSION + suffix,
            headers={"X-Avibe-Local-Caller": "owner"}, json={"caller": "owner"})
        assert answer.status_code == 403
        assert answer.json() == {"code": "surface_unauthorized"}


@pytest.mark.parametrize("records_epoch", [False, True])
def test_older_pairing_reset_cannot_revive_restored_binding(enrolled, monkeypatch, records_epoch):
    """A pre-Surface reset knows only the existing binding retirement ledger."""
    from storage import device_registry
    from vibe.account_session_revoke import pairing_epoch
    from vibe.remote_access import device_binding
    config = V2Config.load()
    cloud = config.remote_access.vibe_cloud
    cloud.instance_id = "fixture-paired-instance"
    cloud.backend_url = "https://backend.test"
    cloud.instance_secret = "fixture-instance-secret"
    cloud.session_secret = "fixture-session-secret"
    config.save()
    bearer, link = enrolled()
    assert registry.authenticate(bearer) == link
    with monkeypatch.context() as old:
        # Earlier releases did not know Surface local epochs or manifests.
        old.setattr(registry, "retire_local_epoch", lambda conn: None)
        device_registry.retire_binding(device_binding(config),
            epoch=pairing_epoch(config) if records_epoch else None, now=1)
    V2Config.default().save()
    with pytest.raises(wire.SurfaceError) as denied:
        registry.authenticate(bearer)
    assert denied.value.status == 401
    # Restoring an old config cannot restore authority after upgrade either.
    config.save()
    with pytest.raises(wire.SurfaceError) as denied:
        registry.authenticate(bearer)
    assert (denied.value.status, denied.value.code) == (401, "surface_unauthorized")


def test_legacy_reset_artifacts_retire_unpaired_credentials(enrolled):
    """Old reset's installation-id deletion fences standalone keys as well."""
    from vibe import desktop_local_instance as local
    old_installation = local.ensure_installation_id()
    bearer, link = enrolled()
    assert registry.authenticate(bearer) == link
    # The old reset artifacts stage deletes this file even when it knows
    # nothing of Surface epochs and the config has returned to unpaired.
    local._identity_path().unlink()
    with pytest.raises(wire.SurfaceError) as denied:
        registry.authenticate(bearer)
    assert denied.value.status == 401
    fresh, new_link = enrolled()
    assert registry.authenticate(fresh) == new_link
    assert local._installation_id() != old_installation
    with pytest.raises(wire.SurfaceError) as denied:
        registry.authenticate(bearer)
    assert denied.value.status == 401


@pytest.mark.parametrize("registered_before_pairing", [False, True])
def test_real_reset_without_surface_hook_fences_every_registration(paired_reset_base, monkeypatch, registered_before_pairing):  # noqa: F811
    """Run the actual hermetic reset pipeline with the old no-Surface-hook writer."""
    from config.v2_config import config_file_lock
    from core.bots import BotService
    from vibe import binding_admission as gate, binding_reset as reset
    config, _, _ = paired_reset_base
    ensure_sqlite_state()
    with BotService() as bots:
        bots.ensure_main_bot()
    if registered_before_pairing:
        V2Config.default().save()
    bearer, digest = _new_bearer()
    invitation = registry.issue("phone", "Fixture", "main", digest)
    link = registry.redeem(registry.precheck_redeem(invitation["code"], digest), digest)
    assert registry.authenticate(bearer) == link
    if registered_before_pairing:
        config.save()
    monkeypatch.setattr(registry, "retire_local_epoch", lambda conn: None)
    with gate.admitted("reset"), config_file_lock():
        reset._seal(config)
    assert reset.resume() == {"state": "unpaired"}
    with pytest.raises(wire.SurfaceError) as denied:
        registry.authenticate(bearer)
    assert denied.value.status == 401
    fresh, digest = _new_bearer()
    invitation = registry.issue("phone", "New fixture", "main", digest)
    current = registry.redeem(registry.precheck_redeem(invitation["code"], digest), digest)
    assert registry.authenticate(fresh) == current
    with pytest.raises(wire.SurfaceError) as denied:
        registry.authenticate(bearer)
    assert denied.value.status == 401


async def test_ready_advertises_evolved_runtime_on_real_socket(surface_runtime, monkeypatch):
    from tests.scenarios.surface_v1.test_surface_v1_scenarios import _open, _register, _socket
    bearer, _ = await _register(surface_runtime)
    monkeypatch.setattr(wire, "manifest", lambda: {"protocol": wire.PROTOCOL,
                        "capabilities": ["heartbeat", "close", "fixture_future"]})
    async with _socket(surface_runtime, bearer) as websocket:
        ready = await _open(websocket)
        assert ready["manifest"] == {"protocol": wire.PROTOCOL, "capabilities": [
            "heartbeat", "close", "fixture_future", "input.text", "request.status", "committed_sentences"]}
