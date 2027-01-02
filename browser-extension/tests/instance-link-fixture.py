"""Run the avibe instance channel against the Chromium extension on loopback TLS."""

import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import time
from contextlib import ExitStack, aclosing
from ipaddress import IPv4Network
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import Request, Response
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse

from config.v2_config import V2Config
from core import device_channel_release
from core.handlers import device_discovery, device_schedule, devices
from core.mobile_health_contract import MobileError
from storage.device_channel_registry import links, settings_writer
from storage import device_registry, projects_service, workbench_sessions_service
from storage.models import agent_sessions
from tests.browser_publication_account import Account
from tests.browser_recovery_process import RestartableBrowserController
from tests.device_channel_fixture import accept_instance_account
from tests.test_browser_channel_identity import (
    _account_caller,
    _create_session,
    account_socket,
    link_assertion,
    paired_config,
    synthetic_custody as synthetic_custody,
)
from vibe import browser_channel_custody, browser_channel_identity, browser_channel_setting, internal_client, ui_browser_account_channel, ui_server
from vibe import browser_publication_recovery, remote_access
from vibe.authorization import AuthorizationContext
from vibe.ui_browser_account_channel import CONNECTION_PATH, EXTENSION_ORIGINS_ENV, create_local_browser_app

ROOT = Path(__file__).resolve().parents[2]
PREFIX = "/api/browser-extension"
CID = "avibe-browser-fixture"
ACCOUNT = {"id": "linked-account", "email": "linked@example.test"}
LAN_HOSTS = ("192.168.81.10", "192.168.81.11")
LAN_NETWORK = IPv4Network("192.168.81.0/24")
LAN_CLIENT = "192.168.81.20"


def encode(value):
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def _stage_account(account_socket, monkeypatch):
    # Keep the synthetic key, but discard the forced-mode receipt before opt-in.
    bootstrap = browser_channel_identity.load_registered_browser_identity()
    browser_channel_identity._key_path().unlink()
    account = Account()
    account_socket.claims["binding_id"] = account.binding
    monkeypatch.setattr(browser_publication_recovery, "request", account.request)
    monkeypatch.setattr(remote_access, "_normalize_pairing_backend_url", lambda *_: pytest.fail("Unexpected account network"))
    monkeypatch.setattr(browser_channel_custody, "provision", lambda *_: bootstrap.static_key)
    # Exercise the persisted opt-in with the product release defaults, not
    # the synthetic account fixture's switch override.
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_EXTENSION_READY", True)
    owner = SimpleNamespace(can_change_owner_machine_settings=True, is_remote=False)
    browser_channel_setting.save_choice(True, owner)
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", False)
    monkeypatch.setattr(device_channel_release, "_browser_account_generation", None)
    device_channel_release.configure_browser_channel_at_startup()
    assert device_channel_release.browser_account_channel_enabled()
    return account


@pytest.mark.parametrize("paired_config", ["personal"], indirect=True)
def test_staging_registration_offline(account_socket, monkeypatch, tmp_path):
    assert os.environ.get("AVIBE_HOME") == str(tmp_path)
    account = _stage_account(account_socket, monkeypatch)
    for port in (19111, 19112):
        generation = device_channel_release.start_browser_controller()
        assert generation is not None
        registered = browser_channel_identity.register_browser_identity(
            generation=generation, publish_sequence=1, loopback_port=port, lan_candidates=[],
        )
        assert registered.binding_id == account_socket.claims["binding_id"] == account.binding
        assert registered.public_key == encode(account_socket.key)
    assert [method for method, _ in account.calls] == ["GET", "PUT", "PUT", "GET", "POST", "PUT"]
    assert "loopback_port" not in account.calls[1][1] and "lan_candidates" not in account.calls[1][1]
    assert [payload["loopback_port"] for payload in account.lease_writes] == [19111, 19112]


@pytest.mark.parametrize("paired_config", ["personal"], indirect=True)
@pytest.mark.parametrize("build_mode", ["encrypted-fixture", "staging"])
def test_extension_with_instance(account_socket, monkeypatch, tmp_path, build_mode):
    assert os.environ.get("AVIBE_HOME") == str(tmp_path)
    staging = build_mode == "staging"
    if staging:
        account = _stage_account(account_socket, monkeypatch)
        # account_socket mounted the TLS route in forced-on mode. Mount the
        # staging route from the saved decision, as a production UI would.
        router = ui_server.app.router
        router.routes[:] = [route for route in router.routes if getattr(route, "path", None) != CONNECTION_PATH]
        ui_browser_account_channel.register_browser_account_channel(ui_server.app)
        router.routes.insert(0, router.routes.pop())
    lan_fixture = staging and os.environ.get("AVIBE_LINK_FIXTURE_LAN") == "1"
    lan_exec = os.environ.get("AVIBE_LINK_FIXTURE_LAN_EXEC") if lan_fixture else None
    if lan_fixture:
        assert sys.platform == "linux"
        netns = os.environ.get("AVIBE_LAN_INSTANCE_NS", "")
        assert re.fullmatch(r"avibe-instance-[A-Za-z0-9]{6}", netns)
        assert os.stat("/proc/self/ns/net").st_ino == os.stat(f"/run/netns/{netns}").st_ino
    client_id = "avibe-browser-staging-test" if staging else CID
    run_snapshot = staging or os.environ.get("AVIBE_LINK_FIXTURE_TEST_SNAPSHOT") == "1"
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-subj", "/CN=127.0.0.1", "-addext",
        "subjectAltName=IP:127.0.0.1,DNS:instance.fixture.test,DNS:page.fixture.test,DNS:page.example.test",
        "-keyout", str(key), "-out", str(cert),
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    manifest_signer = Ed25519PrivateKey.generate()
    code_store = {}
    bearer = secrets.token_urlsafe(32)
    origin = None
    stream_gets = 0
    requests = []
    posts = 0
    local_gets = 0
    lan_gets = [0, 0]
    lan_index = 0
    stalled_stream = None
    live_stream = None
    silence_started = None
    silence_ended = None
    manifest_gate = None
    manifest_waiting = False
    evidence_path = os.environ.get("AVIBE_LINK_FIXTURE_EVIDENCE")
    control = secrets.token_urlsafe(32)
    state = account_socket
    drop_replies = []
    dropped_replies = []
    dispatched_reads = []
    handover_frames = []
    disconnect_frames = []
    retirement_frames = []
    route_offline = False
    drop_revoke_receipt = False
    cut_snapshot_result = False
    track_revocation = False
    race_on_ticket = False
    registration_race = None
    read_frame = ui_browser_account_channel._ProtectedStream.read
    send_frame = ui_browser_account_channel._ProtectedStream.send

    async def read_for_disconnect(stream):
        nonlocal cut_snapshot_result, route_offline
        frame = await read_frame(stream)
        if cut_snapshot_result and frame["type"] == "browser.result":
            cut_snapshot_result = False
            route_offline = True
            raise ui_browser_account_channel.InvalidBrowserTransport
        if track_revocation:
            disconnect_frames.append(frame["type"])
        return frame

    async def send_with_fixture_cut(stream, frame):
        nonlocal route_offline, drop_revoke_receipt
        kind = frame["type"]
        if track_revocation and kind == "link.revoked" and drop_revoke_receipt:
            drop_revoke_receipt = False
            route_offline = True
            retirement_frames.append("receipt_dropped")
            raise ui_browser_account_channel.InvalidBrowserTransport
        if track_revocation and kind == "error" and frame.get("code") == "credential_retired":
            retirement_frames.append("credential_retired")
        if drop_replies and (kind, frame.get("code")) == drop_replies[0]:
            dropped_replies.append({"type": kind, "hold_id": frame.get("hold_id")})
            drop_replies.pop(0)
            raise ui_browser_account_channel.InvalidBrowserTransport
        if kind == "browser.read":
            dispatched_reads.append((frame["hold_id"], frame["operation_id"]))
        await send_frame(stream, frame)
        if kind in {"hold.ended", "handover.offer", "handover.result"}:
            handover_frames.append({"stream": id(stream), "type": kind, "hold_id": frame.get("hold_id"),
                                    "request_id": frame.get("request_id"), "code": frame.get("code")})

    monkeypatch.setattr(ui_browser_account_channel._ProtectedStream, "send", send_with_fixture_cut)
    monkeypatch.setattr(ui_browser_account_channel._ProtectedStream, "read", read_for_disconnect)
    caller = _account_caller(state, "ses_extension_chromium_fixture")
    if run_snapshot:
        from tests.test_browser_channel_identity import _start_snapshot_turn

        state.client.portal.call(_start_snapshot_turn, state, caller)
    else:
        # Attachment needs a live receiving turn even when snapshot execution is off.
        state.client.portal.call(state.live_turns.add, (caller.session_id, caller.turn_id))
    with settings_writer() as db:
        _create_session(db, caller.session_id, title="Read the sample page")

    child = None
    original_request = internal_client.browser_channel_request
    original_events = internal_client.browser_channel_events

    async def controller_request(operation, data, *, generation=None):
        nonlocal race_on_ticket, registration_race
        call = child.request if child is not None else original_request
        if race_on_ticket and operation == "account-ticket":
            race_on_ticket = False
            next_version = state.claims["key_version"] + 1
            assert data["key_version"] == next_version - 1
            state.claims["key_version"] = next_version
            monkeypatch.setattr(browser_channel_identity, "_KEY_VERSION", next_version)
            try:
                return await call(operation, data, generation=generation)
            except MobileError as error:
                registration_race = {"stream_version": data["key_version"], "current_version": next_version, "code": error.code}
                raise
        return await call(operation, data, generation=generation)

    async def controller_events(ticket, *, generation=None):
        call = child.events if child is not None else original_events
        async with aclosing(call(ticket, generation=generation)) as stream:
            async for frame in stream:
                yield frame

    monkeypatch.setattr(internal_client, "browser_channel_request", controller_request)
    monkeypatch.setattr(internal_client, "browser_channel_events", controller_events)

    with ExitStack() as sockets:
        listener, loopback_listener = [sockets.enter_context(socket.socket()) for _ in range(2)]
        listener.bind(("127.0.0.1", 0))
        loopback_listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        loopback_port = loopback_listener.getsockname()[1]
        account_sockets = [listener]
        bindings = {("127.0.0.1", loopback_port): None}
        lan_sockets = []
        lan_candidates = []
        if lan_fixture:
            if lan_exec:
                account_bridge = sockets.enter_context(socket.socket())
                account_bridge.bind((LAN_HOSTS[0], port))
                account_sockets.append(account_bridge)
            for host in LAN_HOSTS:
                test_socket = sockets.enter_context(socket.socket())
                test_socket.bind((host, 0))
                destination = test_socket.getsockname()
                bindings[destination] = LAN_NETWORK
                lan_sockets.append(test_socket)
                lan_candidates.append({"host": host, "port": destination[1]})
        account_origin = f"https://127.0.0.1:{port}"
        instance_origin = "https://browser-test-app.avibe.tech" if staging else f"https://instance.fixture.test:{port}"
        page_origin = f"https://{'page.example.test' if staging else 'page.fixture.test'}:{port}"
        config = V2Config.load()
        config.remote_access.vibe_cloud.public_url = instance_origin
        config.save()
        generation = device_channel_release.browser_account_loaded_generation()
        if staging:
            generation = device_channel_release.start_browser_controller()
            assert generation is not None
            monkeypatch.setattr(state.service, "generation", generation)

            async def health():
                return {
                    "browser_account_loaded_generation": generation.id,
                    "browser_account_controller_generation": generation.number,
                    "browser_account_controller_id": generation.incarnation,
                    "browser_account_channel_active": device_channel_release.browser_account_channel_available(generation=generation),
                }

            monkeypatch.setattr(internal_client, "health_identity", health)
            registered = browser_channel_identity.register_browser_identity(
                generation=generation, publish_sequence=1, loopback_port=loopback_port, lan_candidates=lan_candidates,
            )
            assert registered.binding_id == state.claims["binding_id"] == account.binding
            assert [method for method, _ in account.calls] == ["GET", "PUT", "PUT"]
            assert account.lease_writes[-1]["lan_candidates"] == lan_candidates
            assert account.lease_writes[-1]["loopback_port"] == loopback_port
        else:
            registered = browser_channel_identity.register_browser_identity(generation=generation)
        assert registered.public_key == encode(state.key)
        claims = state.claims

        async def fixture(request):
            nonlocal origin, stalled_stream, silence_started, manifest_gate, manifest_waiting, child
            nonlocal route_offline, drop_revoke_receipt, track_revocation, race_on_ticket, lan_index, cut_snapshot_result
            params = request.query_params
            path = request.url.path
            if path == "/fixture/control":
                if request.headers.get("X-Fixture-Control") != control:
                    return Response(status_code=403)
                action = (await request.json())
                if "route_offline" in action:
                    route_offline = action["route_offline"]
                if action.get("replace_connection"):
                    connection, = state.service._by_device.values()
                    await state.service.detach(connection)
                if action.get("move_lan"):
                    assert lan_exec and lan_index == 0 and route_offline
                    lan_servers[0].should_exit = True
                    await asyncio.wrap_future(lan_tasks[0])
                    lan_index = 1
                if action.get("reconnect_during_registration_change"):
                    connection, = state.service._by_device.values()
                    race_on_ticket = True
                    await state.service.detach(connection)
                if action.get("wait_for_user"):
                    await state.service.wait_for_user(caller, action["wait_for_user"])
                if action.get("version_increase"):
                    claims["key_version"] += 1
                    monkeypatch.setattr(browser_channel_identity, "_KEY_VERSION", claims["key_version"])
                if action.get("drop_revoke_receipt"):
                    track_revocation = drop_revoke_receipt = True
                if action.get("start_controller"):
                    accept_instance_account(claims["instance_id"], claims["sub"], "member", kind="personal")
                    with settings_writer() as db:
                        project = projects_service.create_project(db, str(tmp_path))
                        db.execute(agent_sessions.update().where(agent_sessions.c.id == caller.session_id).values(
                            scope_id=project["scope_id"], agent_backend="vibey",
                        ))
                    child = RestartableBrowserController(caller.session_id, claims, tmp_path, instance_setting=staging)
                    await asyncio.to_thread(child.start)
                    started = await child.control(reply=True)
                    for connection in list(state.service._by_device.values()):
                        await state.service.detach(connection)
                    return JSONResponse(started)
                if action.get("restart_controller"):
                    assert child is not None
                    await asyncio.to_thread(child.stop)
                    await asyncio.to_thread(child.start, defer_rerun=True)
                    return JSONResponse(await child.control())
                if "controller" in action:
                    assert child is not None
                    return JSONResponse(await child.control(**action["controller"]))
                if "origin" in action:
                    origin = action["origin"]
                    assert re.fullmatch(r"chrome-extension://[a-p]{32}", origin)
                    monkeypatch.setenv(EXTENSION_ORIGINS_ENV, origin)
                if action.get("pause_manifest"):
                    assert manifest_gate is None
                    manifest_gate = asyncio.Event()
                if action.get("release_manifest"):
                    assert manifest_gate is not None
                    manifest_gate.set()
                    manifest_gate = None
                if action.get("end_active"):
                    with settings_writer() as db:
                        from storage.browser_handover_grants import active_for_session

                        grant, = active_for_session(db, caller.session_id)
                    await state.service.take_back_from_chat(caller, grant["id"])
                if action.get("archive_and_offer"):
                    next_caller = _account_caller(state, "ses_extension_after_archive", "turn-after-archive")
                    with settings_writer() as db:
                        workbench_sessions_service.archive_session(db, "ses_extension_archive")
                        _create_session(db, next_caller.session_id, title="Next synthetic page")
                    state.live_turns.add((next_caller.session_id, next_caller.turn_id))
                    device_id, = state.service._by_device
                    return JSONResponse(await state.service.create(next_caller, device_id))
                if action.get("create_archive_offer"):
                    archive_caller = _account_caller(state, "ses_extension_archive", "turn-before-archive")
                    with settings_writer() as db:
                        _create_session(db, archive_caller.session_id, title="Synthetic page in a chat to archive")
                    state.live_turns.add((archive_caller.session_id, archive_caller.turn_id))
                    device_id, = state.service._by_device
                    return JSONResponse(await state.service.create(archive_caller, device_id))
                if action.get("create"):
                    device_id, = state.service._by_device
                    return JSONResponse(await state.service.create(caller, device_id))
                if action.get("age_link"):
                    # As if nothing had touched the link since Chrome connected more than two minutes ago.
                    with settings_writer() as db:
                        db.execute(links.update().values(last_seen=int(time.time()) - 130))
                if "account_removed" in action:
                    # avibe.bot says so from now on, whoever asks: this account no longer belongs here, or its sign-in was ended.
                    state.outcome = (403, "access_denied") if action["account_removed"] else None
                if action.get("sign_out_browser"):
                    # The owner presses "Sign out" beside this browser in Settings > Devices.
                    with settings_writer() as db:
                        link = db.execute(links.select().where(links.c.revoked_at.is_(None))).mappings().one()
                    await asyncio.to_thread(
                        device_registry.sign_out, link["binding"], "the-owner", owner=True, caller=None, device_id=link["device_id"],
                        now=int(time.time()), lifetime=86_400,
                    )
                if action.get("list_browsers"):
                    # What `vibe device list` names for the person whose Chrome this is.
                    monkeypatch.setattr(device_discovery, "_host", lambda: {"kind": "host"})
                    mine = AuthorizationContext(instance_role="member", subject=ACCOUNT["id"], instance_id=claims["instance_id"], is_remote=True)
                    listed = await asyncio.to_thread(devices.list_devices, device_schedule.Invocation(None, mine))
                    return JSONResponse([each["reach"] for each in listed["devices"] if each["kind"] == "browser"])
                if action.get("silence"):
                    assert live_stream is not None
                    stalled_stream = live_stream
                    silence_started = time.monotonic()
                if action.get("disconnect"):
                    conn, = state.service._by_device.values()
                    await state.service.detach(conn)
                if action.get("stop_loopback"):
                    predecessor, = state.service._by_device.values()
                    local_server.should_exit = True
                    await asyncio.wrap_future(local_task)
                    await asyncio.wait_for(predecessor.closed.wait(), 3)
                if action.get("drop_acceptance_receipts"):
                    assert not drop_replies
                    drop_replies.extend((("handover.result", "accepted"), ("hold.recovery", "attached")))
                if action.get("snapshot"):
                    if action.get("cut_snapshot_result"):
                        assert lan_exec
                        cut_snapshot_result = True
                    try:
                        return JSONResponse(await controller_request("agent", {
                            "verb": "snapshot", "target": action["snapshot"], "caller_env": caller.to_env(),
                        }))
                    except MobileError as error:
                        return JSONResponse({"code": error.code})
                with settings_writer() as db:
                    from sqlalchemy import select
                    from storage.browser_handover_grants import grants

                    rows = db.execute(select(grants).order_by(grants.c.ended_at, grants.c.revision)).mappings().all()
                return JSONResponse({
                    "connections": len(state.service._by_device), "gets": stream_gets, "local_gets": local_gets,
                    "posts": posts, "loopback_port": loopback_port, "lan_gets": lan_gets,
                    "lan_candidate": lan_candidates[lan_index] if lan_fixture else None,
                    "active": [row["id"] for row in rows if row["ended_reason"] is None],
                    "attached": [connection.recovered_hold_id for connection in state.service._by_device.values()
                                 if connection.recovered_hold_id is not None],
                    "ended": [row["ended_reason"] for row in rows if row["ended_reason"] is not None],
                    "requests": requests, "manifest_waiting": manifest_waiting,
                    "dropped_replies": dropped_replies, "dispatched_reads": dispatched_reads,
                    "handover_frames": handover_frames,
                    "disconnect_frames": disconnect_frames, "retirement_frames": retirement_frames,
                    "registration_race": registration_race,
                    "key_version": claims["key_version"],
                    "silence_ms": round((silence_ended - silence_started) * 1000) if silence_ended is not None else None,
                })
            if path == "/fixture/seed":
                res = HTMLResponse("<!doctype html><h1>Fixture web session</h1>")
                res.set_cookie("__Host-vibe_remote_session", "synthetic-lax", secure=True, httponly=True, samesite="lax")
                res.set_cookie("fixture_cross_site", "synthetic-none", secure=True, httponly=True, samesite="none")
                return res
            if path == "/fixture/page":
                return HTMLResponse('<!doctype html><html lang="en"><title>Example invoice</title><body>Example invoice café</body></html>')
            if path == "/fixture/sensitive":
                receipt = "Example invoice café for fixture product.\n" * 2500
                return HTMLResponse('''<!doctype html><title>Sensitive fixture</title><h1>Visible fixture receipt</h1>
                    <input type="password" value="synthetic-password-marker">
                    <input autocomplete="cc-number" value="synthetic-card-marker">
                    <input name="cvv" value="synthetic-cvv-marker">
                    <p>synthetic-password-marker synthetic-card-marker synthetic-cvv-marker</p>'''
                    f"<pre>{receipt}</pre><p>End of fixture receipt</p>")
            if path == "/fixture/uncertain":
                return HTMLResponse('''<!doctype html><title>Uncertain fixture</title>
                    <div contenteditable aria-label="Payment details">synthetic-unknown-field</div>''')
            if path == "/favicon.ico":
                return Response(status_code=204)
            redirect = origin.replace("chrome-extension://", "https://") + ".chromiumapp.org/account"
            if path == PREFIX + "/auth/authorize":
                assert params["client_id"] == client_id and params["redirect_uri"] == redirect
                assert params["response_type"] == "code" and params["code_challenge_method"] == "S256"
                code = secrets.token_urlsafe(16)
                code_store[code] = params["code_challenge"]
                assert re.fullmatch(r"[\w-]{43}", params["state"])
                return RedirectResponse(f"{redirect}?code={code}&state={params['state']}")
            if path == PREFIX + "/auth/exchange":
                body = await request.json()
                assert request.method == "POST" and body["redirect_uri"] == redirect and body["client_id"] == client_id
                assert code_store.pop(body["code"]) == encode(hashlib.sha256(body["code_verifier"].encode()).digest())
                return JSONResponse({"access_token": bearer, "token_type": "Bearer", "expires_in": 300, "account": ACCOUNT})
            if request.headers.get("Authorization") != f"Bearer {bearer}" or "cookie" in request.headers:
                return Response(status_code=401)
            if path == PREFIX + "/session":
                return JSONResponse({"account": ACCOUNT, "instances": [{
                    "id": claims["instance_id"], "name": "Local café", "origin": instance_origin,
                    "relationship": "owner", "available": not staging, "browser_linkable": True,
                }]})
            if path == PREFIX + "/manifest":
                if manifest_gate is not None:
                    manifest_waiting = True
                    try:
                        await asyncio.wait_for(manifest_gate.wait(), 8)
                    finally:
                        manifest_waiting = False
                now = int(time.time())
                fields = {"v": 1, "iss": account_origin, "aud": client_id, "sub": ACCOUNT["id"], "iat": now, "exp": now + 300,
                          "instances": [{"instance_id": claims["instance_id"], "origin": instance_origin,
                                         "binding_id": claims["binding_id"], "key_version": claims["key_version"],
                                         "public_key": encode(state.key),
                                         "local_candidate": {"port": loopback_port, "exp": now + 180}}]}
                if lan_fixture:
                    working = {**lan_candidates[lan_index], "exp": now + 180}
                    # No host occupies this address in the test network.
                    unreachable = {"host": "192.168.81.12", "port": working["port"], "exp": now + 180}
                    fields["instances"][0]["lan_candidates"] = [unreachable, working] if lan_index == 0 else [working]
                head = {"typ": "avibe-browser-manifest+jwt", "alg": "EdDSA", "kid": client_id}
                signed = ".".join(encode(json.dumps(part).encode()) for part in (head, fields))
                return JSONResponse({"manifest": signed + "." + encode(manifest_signer.sign(signed.encode()))})
            if path == PREFIX + f"/instances/{claims['instance_id']}/assertion":
                body = await request.json()
                assert request.method == "POST" and body["binding_id"] == claims["binding_id"]
                assert body["key_version"] == claims["key_version"]
                now = int(time.time())
                new_claims = {**claims, "challenge": body["challenge"], "credential_digest": body["credential_digest"],
                              "iat": now, "exp": now + 60, "jti": secrets.token_urlsafe(16)}
                return JSONResponse({"assertion": state.make_token(new_claims), "expires_in": 60})
            return Response(status_code=404)

        async def application(scope, receive, send, *, loopback=False, lan=None):
            nonlocal stream_gets, local_gets, posts, live_stream, silence_ended
            if scope["path"] != CONNECTION_PATH:
                if loopback or lan is not None:
                    return await local_app(scope, receive, send)
                result = await fixture(Request(scope, receive))
                return await result(scope, receive, send)
            method = scope["method"]
            headers = dict(scope["headers"])
            trace = {"method": method, "cookie": b"cookie" in headers, "authorization": b"authorization" in headers,
                     "origin": headers.get(b"origin", b"").decode(), "query": bool(scope["query_string"]),
                     "loopback": loopback, "lan": lan is not None}
            if lan is not None:
                trace["expected_peer"] = scope["client"][0] == LAN_CLIENT
            if method == "OPTIONS":
                trace["preflight_method"] = headers.get(b"access-control-request-method", b"").decode()
            requests.append(trace)
            if route_offline and method == "GET":
                trace["status"] = 503
                response = Response(status_code=503, headers={"Access-Control-Allow-Origin": origin})
                return await response(scope, receive, send)
            if method == "POST" and stalled_stream is not None and headers.get(b"x-avibe-stream") == stalled_stream:
                # Simulate a lost uplink after TLS. The browser still receives HTTP acknowledgments.
                trace["dropped"] = True
                await Request(scope, receive).body()
                response = Response(status_code=204, headers={"Access-Control-Allow-Origin": origin})
                return await response(scope, receive, send)
            stream_id = None

            async def observe(message):
                nonlocal stream_gets, local_gets, posts, live_stream, stream_id
                if message["type"] == "http.response.start":
                    status = message["status"]
                    trace["status"] = status
                    if method == "GET" and status == 200:
                        if loopback:
                            local_gets += 1
                        elif lan is not None:
                            lan_gets[lan] += 1
                        else:
                            stream_gets += 1
                        live_stream = stream_id = dict(message["headers"])[b"x-avibe-stream"]
                    posts += method == "POST" and status == 204
                if method == "GET" and message["type"] == "http.response.body" and "preamble" not in trace:
                    trace["preamble"] = message.get("body") == b"AVB2"
                await send(message)

            try:
                await (local_app if loopback or lan is not None else ui_server.app)(scope, receive, observe)
            finally:
                if stream_id is not None and stream_id == stalled_stream and silence_ended is None:
                    silence_ended = time.monotonic()

        # Without a limit the end waits for ever on Windows: asyncio's server there still counts connections that are long closed.
        server = uvicorn.Server(uvicorn.Config(application, lifespan="off", log_config=None, access_log=False,
                                              ssl_keyfile=str(key), ssl_certfile=str(cert), timeout_graceful_shutdown=3))
        local_app = create_local_browser_app(bindings, generation=generation)

        async def local_application(scope, receive, send):
            await application(scope, receive, send, loopback=True)

        def local_listener(handler):
            return uvicorn.Server(uvicorn.Config(handler, lifespan="off", log_config=None,
                access_log=False, proxy_headers=False, timeout_graceful_shutdown=0))

        local_server = local_listener(local_application)
        portal = state.client.portal
        task = portal.start_task_soon(server.serve, account_sockets)
        local_task = portal.start_task_soon(local_server.serve, [loopback_listener])
        lan_servers = []
        lan_tasks = []
        for index, test_socket in enumerate(lan_sockets):
            async def lan_application(scope, receive, send, *, index=index):
                await application(scope, receive, send, lan=index)

            lan_server = local_listener(lan_application)
            lan_servers.append(lan_server)
            lan_tasks.append(portal.start_task_soon(lan_server.serve, [test_socket]))
        try:
            with httpx.Client(verify=ssl.create_default_context(cafile=cert), trust_env=False) as client:
                for _ in range(200):
                    try:
                        if client.get(account_origin + "/fixture/page").status_code == 200:
                            break
                    except httpx.ConnectError:
                        time.sleep(.02)
                else:
                    pytest.fail("The loopback TLS instance did not start")
                if sys.platform == "darwin":  # Room to spare on somebody's own Mac; a runner is thrown away.
                    assert int(subprocess.check_output(["df", "-Pk", str(ROOT)], text=True).splitlines()[1].split()[3]) >= 20 * 1024**2
            env = {**os.environ, "AVIBE_LINK_FIXTURE_ACCOUNT_ORIGIN": account_origin,
                   "AVIBE_LINK_FIXTURE_PAGE_ORIGIN": page_origin, "AVIBE_LINK_FIXTURE_INSTANCE_ORIGIN": instance_origin,
                   "AVIBE_LINK_FIXTURE_MANIFEST_ROOT": encode(manifest_signer.public_key().public_bytes_raw()),
                   "AVIBE_LINK_FIXTURE_TLS_CERT": str(cert), "AVIBE_LINK_FIXTURE_CONTROL": control,
                   "AVIBE_LINK_FIXTURE_TMP": str(tmp_path),
                   "AVIBE_LINK_FIXTURE_TEST_SNAPSHOT": "1" if run_snapshot else "0"}
            npm = shutil.which("npm")  # npm.cmd on Windows, which a bare name does not find.
            assert npm
            if evidence_path:
                output = Path(evidence_path)
                output.mkdir(parents=True, exist_ok=True)
                env["AVIBE_LINK_FIXTURE_EVIDENCE"] = str(output.resolve())
            if staging:
                chrome_key = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key().public_bytes(
                    serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo,
                )
                staging_env = {key: value for key, value in os.environ.items()
                               if not (key.startswith("AVIBE_") and "FIXTURE" in key)}
                staging_env.update({
                    "AVIBE_STAGING_ACCOUNT_ORIGIN": account_origin,
                    "AVIBE_STAGING_OAUTH_CLIENT_ID": client_id,
                    "AVIBE_STAGING_CHROME_PUBLIC_KEY": base64.b64encode(chrome_key).decode(),
                    "AVIBE_STAGING_MANIFEST_ACTIVE_KID": client_id,
                    "AVIBE_STAGING_MANIFEST_ACTIVE_PUBLIC_KEY": encode(manifest_signer.public_key().public_bytes_raw()),
                    "AVIBE_STAGING_MANIFEST_STANDBY_KID": "staging-test-standby",
                    "AVIBE_STAGING_MANIFEST_STANDBY_PUBLIC_KEY": encode(
                        Ed25519PrivateKey.generate().public_key().public_bytes_raw(),
                    ),
                })
                subprocess.run([npm, "run", "build:staging"], cwd=ROOT / "browser-extension",
                               env=staging_env, check=True, timeout=180)
            else:
                subprocess.run([npm, "run", "build"], cwd=ROOT / "browser-extension", env=env, check=True, timeout=180)
            env["AVIBE_LINK_FIXTURE_BUILD_MODE"] = build_mode
            launcher = [lan_exec, str(port), LAN_HOSTS[0]] if lan_exec else []
            subprocess.run([*launcher, "node", "tests/instance-link-chromium.mjs"], cwd=ROOT / "browser-extension",
                           env=env, check=True, timeout=220 if lan_exec else 260)
        finally:
            server.should_exit = True
            local_server.should_exit = True
            for lan_server in lan_servers:
                lan_server.should_exit = True
            try:
                task.result(timeout=10)
                local_task.result(timeout=10)
                for lan_task in lan_tasks:
                    lan_task.result(timeout=10)
            finally:
                if child is not None:
                    child.close()
