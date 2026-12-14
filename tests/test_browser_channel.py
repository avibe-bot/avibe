"""The public ingress and controller settle one B1 browser connection."""

import asyncio
import base64
from contextlib import aclosing
import hashlib
import json
import secrets
import time
from types import SimpleNamespace

from fastapi import FastAPI, WebSocketDisconnect
from fastapi.testclient import TestClient
import httpx
import pytest

from config.v2_config import V2Config
from core import device_channel_release
from core.browser_channel_contract import Click
from core.browser_channel_ipc import _events, register_browser_channel_ipc
from core.caller_context import CallerContext
from core.handlers import browser_channel, devices
from core.internal_server import _bounded_json_object
from storage import browser_handover as store, device_channel_registry as registry
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import agent_sessions, remote_device_sessions
from tests.device_channel_fixture import accept_instance_account
from vibe import internal_client, remote_access, ui_server
from vibe.ui_browser_channel_routes import SOCKET_PATH, TICKET_PATH, register_browser_channel_routes
from vibe.ui_device_channel_routes import MANIFEST_PATH, REDEEM_PATH

BROWSER = "browser"
SESSION = "ses_browser"
CALLER = CallerContext(SESSION, turn_id="turn-origin")
OWNER = registry.Owner("binding", "instance", "person", "epoch")
TITLE = "Private 中文"


@pytest.fixture
def browser(monkeypatch):
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_CONNECTION", True)
    # Production registers this route only when the release is enabled at boot.
    router = ui_server.app.router
    monkeypatch.setattr(router, "routes", router.routes.copy())
    register_browser_channel_routes(ui_server.app)
    ensure_sqlite_state()
    config = V2Config.default()
    config.save()
    cloud = config.remote_access.vibe_cloud
    cloud.instance_id = OWNER.instance
    cloud.instance_kind = "personal"
    cloud.instance_name = "My instance"
    monkeypatch.setattr(type(cloud), "runtime_credentials", lambda _: ("fixture",) * 3)
    monkeypatch.setattr(devices, "V2Config", SimpleNamespace(load=lambda: config))
    monkeypatch.setattr(browser_channel, "V2Config", devices.V2Config)
    monkeypatch.setattr(devices, "device_binding", lambda _: OWNER.binding)
    monkeypatch.setattr(devices, "pairing_epoch", lambda _: OWNER.pairing_epoch)
    monkeypatch.setattr(devices, "live_owner", lambda _: {"id": OWNER.instance, "owner_subject": OWNER.subject})

    async def device_listener_ticket():
        return "test-listener"

    monkeypatch.setattr(ui_server, "device_listener_ticket", device_listener_ticket)

    now = int(time.time())
    raw = secrets.token_urlsafe(32)
    digest = hashlib.sha256(raw.encode()).digest()
    encoded = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    engine = get_cached_sqlite_engine()
    with devices._live_transaction() as (db, owner, now, _):
        db.execute(agent_sessions.insert().values(id=SESSION, agent_backend="fixture", agent_variant="default",
            session_anchor=SESSION, native_session_id=SESSION, title=TITLE, status="active", metadata_json="{}",
            created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z"))
        db.execute(remote_device_sessions.insert().values(session_id="browser-sid", binding=OWNER.binding,
            subject=OWNER.subject, email="fixture@example.invalid", login_role="owner", device_id=BROWSER,
            identity_source="installation", kind="browser_extension", signed_in_at=now, last_active_at=now,
            cookie_exp=now+900, expires_at=now+900))
        code = registry.issue(db, owner, OWNER.subject, "browser-sid", now, challenge=encoded,
                              device_kind="browser_extension")["code"]

    private = FastAPI()
    manager = SimpleNamespace(in_flight={})
    register_browser_channel_ipc(private, manager, _bounded_json_object)
    service = manager.browser_channel

    async def request(operation, data):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=private), base_url="http://controller") as client:
            response = await client.post(f"/internal/browser-channel/{operation}", json=data)
            return internal_client._browser_channel_response(response, SimpleNamespace(descriptor=None))

    async def events(ticket):
        # ASGITransport buffers output. Use the same controller stream generator
        # here so each frame and disconnect crosses the real controller service.
        async with aclosing(_events(service, ticket)) as stream:
            async for line in stream:
                yield json.loads(line)

    monkeypatch.setattr(internal_client, "browser_channel_request", request)
    monkeypatch.setattr(internal_client, "browser_channel_events", events)
    with TestClient(ui_server.app, base_url="https://127.0.0.1", client=("127.0.0.1", 55123)) as client:
        redeem = client.post(REDEEM_PATH, json={"code": code, "device_kind": "browser_extension", "credential_digest": encoded})
        assert redeem.status_code == 200, redeem.text
        yield SimpleNamespace(client=client, engine=engine, raw=raw, digest=digest.hex(),
                              epoch=redeem.json()["link_epoch"], service=service)


def _headers(browser):
    return {"Authorization": "Bearer " + browser.raw}


def _protocols(browser):
    reply = browser.client.post(TICKET_PATH, headers=_headers(browser))
    assert reply.status_code == 200, reply.text
    assert reply.headers["cache-control"] == "no-store"
    assert reply.json()["expires_in"] == 30
    assert reply.json()["ticket"] != browser.raw
    return ["avibe-browser-v1", "ticket." + reply.json()["ticket"]]


def _connect(browser, *, protocols=None, headers=None):
    return browser.client.websocket_connect("wss://127.0.0.1" + SOCKET_PATH,
                                             subprotocols=protocols or _protocols(browser), headers=dict(headers or {}))


def _offer(browser, ws):
    result = browser.client.portal.call(browser.service.create, CALLER, BROWSER)
    frame = ws.receive_json()
    assert frame["type"] == "handover.offer"
    assert frame["request_id"] == result["request_id"]
    return frame


def _click(ws, offer, *, target=None):
    ws.send_json({"type": "handover.click", "request_id": offer["request_id"],
                  "target": target or offer["target"], "decision": "accept"})
    return ws.receive_json()


def test_redeem_stores_digest_and_phone_manifest_refuses_browser(browser):
    with browser.engine.connect() as db:
        row = registry.known_device(db, browser.raw, int(time.time()), expected_kind="browser_extension")
        assert row["epoch"] == browser.epoch and row["credential_hash"] == browser.digest
        for item in (registry.links, registry.digests, registry.codes):
            assert all(browser.raw not in repr(row) for row in db.execute(item.select()))
    response = browser.client.put(MANIFEST_PATH, headers=_headers(browser), json={})
    assert response.status_code == 403 and response.json()["code"] == "device_kind_mismatch"


@pytest.mark.parametrize("headers", [
    {"Cookie": f"{remote_access.SESSION_COOKIE_NAME}=signed-session"},
    {"Authorization": ""},
    {"Authorization": "Bearer bad"},
])
def test_outer_upgrade_refuses_web_credentials_before_spending_ticket(browser, headers):
    protocols = _protocols(browser)
    with pytest.raises(WebSocketDisconnect) as refusal, _connect(browser, protocols=protocols, headers=headers):
        pytest.fail("credential-bearing upgrade was accepted")
    assert refusal.value.code == 1008
    with _connect(browser, protocols=protocols) as ws:
        assert ws.accepted_subprotocol == "avibe-browser-v1"
        assert ws.receive_json() == {"type": "ready", "device_id": BROWSER}
    with pytest.raises(WebSocketDisconnect) as refusal, _connect(browser, protocols=protocols):
        pytest.fail("the upgrade accepted a used ticket")
    assert refusal.value.code == 1008


def test_disconnect_marks_offline_and_ends_hold_once(browser):
    with _connect(browser) as ws:
        ws.receive_json()
        assert browser.service._by_device[BROWSER].admission.link.device_id == BROWSER
        result = _click(ws, _offer(browser, ws))
        assert result["code"] == "accepted"
        hold_id = result["hold_id"]
    assert BROWSER not in browser.service._by_device
    ends = browser.service.holds._ended
    assert [(event.hold_id, event.reason) for event in ends.values()] == [(hold_id, "device_disconnected")]


@pytest.mark.parametrize("change, code", [
    ("expiry", "request_expired"), ("cancel", "request_cancelled"), ("target", "target_changed"),
    ("account", "account_changed"), ("link_rotation", "target_changed"),
])
def test_click_rechecks_request_and_does_not_create_partial_hold(browser, monkeypatch, change, code):
    with _connect(browser) as ws:
        ws.receive_json()
        offer = _offer(browser, ws)
        target = None
        if change == "expiry":
            # Advance only the wall clock used by browser requests.
            monkeypatch.setattr(browser_channel, "time", SimpleNamespace(time=lambda: offer["expires_at"]))
        elif change == "cancel":
            browser.client.portal.call(browser.service.cancel, CALLER, offer["request_id"])
            assert ws.receive_json()["type"] == "handover.cancelled"
        elif change == "target":
            target = "f" * 32
        elif change == "account":
            monkeypatch.setattr(devices, "live_owner", lambda _: {"id": OWNER.instance, "owner_subject": "new-owner"})
            with devices._live_transaction():
                pass
        elif change == "link_rotation":
            with registry.settings_writer() as db:
                db.execute(registry.links.update().where(registry.links.c.device_id == BROWSER)
                           .values(credential_hash=registry.digest(secrets.token_urlsafe(32))))
        assert _click(ws, offer, target=target) == {
            "type": "handover.result", "request_id": offer["request_id"], "code": code,
        }
        with browser.engine.connect() as db:
            state = store.read(db, offer["request_id"])["state"]
        assert state == ("request_cancelled" if change == "cancel" else "pending")
        assert browser.service.holds._holds == {}


def test_two_concurrent_clicks_only_one_settles(browser):
    with _connect(browser) as ws:
        ws.receive_json()
        offer = _offer(browser, ws)
        click = Click(offer["request_id"], offer["target"], "accept")
        connection_id = browser.service._by_device[BROWSER].id

        async def race():
            return await asyncio.gather(browser.service.click(connection_id, click), browser.service.click(connection_id, click))

        results = browser.client.portal.call(race)
        assert sorted(value["code"] for value in results) == ["accepted", "request_settled"]
        assert len(browser.service.holds._holds) == 1


@pytest.mark.parametrize("readable", [False, True])
def test_request_projection_depends_on_linked_accounts_chat_access(browser, readable):
    if readable:
        accept_instance_account(OWNER.instance, OWNER.subject, "owner")
    with _connect(browser) as ws:
        ws.receive_json()
        offer = _offer(browser, ws)
        assert offer["instance_name"] == "My instance"
        assert (offer.get("chat_title"), "chat_title" in offer) == ((TITLE, True) if readable else (None, False))
        with browser.engine.connect() as db:
            assert store.read(db, offer["request_id"])["chat_title"] == (TITLE if readable else None)


@pytest.mark.parametrize("reply", [True, False])
def test_waiting_keeps_chain_and_either_resumes_same_hold_or_times_out(browser, monkeypatch, reply):
    monkeypatch.setattr(browser_channel, "USER_REPLY_TTL", 30 if reply else 0.02)
    with _connect(browser) as ws:
        ws.receive_json()
        hold_id = _click(ws, _offer(browser, ws))["hold_id"]
        portal = browser.client.portal
        portal.call(browser.service.wait_for_user, CALLER, hold_id)
        assert ws.receive_json() == {"type": "hold.waiting_for_user", "hold_id": hold_id}
        portal.call(browser.service.finish_turn, CALLER)
        if reply:
            continuation = CallerContext(SESSION, turn_id="turn-reply")
            portal.call(browser.service.resume_reply, continuation)
            assert ws.receive_json() == {"type": "hold.resumed", "hold_id": hold_id}
            connection = browser.service._by_device[BROWSER]
            assert connection.waiting is None
            assert browser.service.holds.authorize(hold_id, connection.admission.link,
                                                   session_id=SESSION, run_chain_id="turn-reply").id == hold_id
            portal.call(browser.service.finish_turn, continuation)
            reason = "round_finished"
        else:
            reason = "user_reply_timeout"
        assert ws.receive_json() == {"type": "hold.ended", "hold_id": hold_id, "reason": reason}


def test_current_link_rotation_replaces_an_open_connection(browser):
    with _connect(browser) as previous:
        previous.receive_json()
        hold_id = _click(previous, _offer(browser, previous))["hold_id"]
        token = secrets.token_urlsafe(32)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(token.encode()).digest()).decode().rstrip("=")
        with devices._live_transaction() as (db, owner, now, _):
            code = registry.issue(db, owner, OWNER.subject, "browser-sid", now, challenge=challenge,
                                  rotate=True, device_kind="browser_extension")["code"]
        rotated = browser.client.post(REDEEM_PATH, headers=_headers(browser), json={
            "code": code, "device_kind": "browser_extension", "credential_digest": challenge,
        })
        assert rotated.status_code == 200, rotated.text
        assert rotated.json()["link_epoch"] == browser.epoch
        browser.raw = token
        with _connect(browser) as replacement:
            assert replacement.receive_json() == {"type": "ready", "device_id": BROWSER}
            with pytest.raises(WebSocketDisconnect) as closed:
                previous.receive_json()
            assert closed.value.code == 1001
            assert browser.service.holds._ended[hold_id].reason == "device_disconnected"
            assert _click(replacement, _offer(browser, replacement))["code"] == "accepted"


def test_authenticated_use_refreshes_an_eligible_link(browser):
    start = int(time.time())
    with registry.settings_writer() as db:
        db.execute(registry.links.update().where(registry.links.c.device_id == BROWSER)
                   .values(last_seen=start - registry.IDLE + 30))
    protocols = _protocols(browser)
    with browser.engine.connect() as db:
        row = registry.known_device(db, browser.raw, start, expected_kind="browser_extension")
        assert row["last_seen"] >= start
    with _connect(browser, protocols=protocols) as ws:
        ws.receive_json()
        offer = _offer(browser, ws)
        with registry.settings_writer() as db:
            db.execute(registry.links.update().where(registry.links.c.device_id == BROWSER)
                       .values(last_seen=start - registry.IDLE + 30))
        assert _click(ws, offer)["code"] == "accepted"
        with browser.engine.connect() as db:
            assert db.scalar(registry.links.select().with_only_columns(registry.links.c.last_seen)) >= start
    with registry.settings_writer() as db:
        db.execute(registry.links.update().where(registry.links.c.device_id == BROWSER)
                   .values(last_seen=start - registry.IDLE - 1))
    refused = browser.client.post(TICKET_PATH, headers=_headers(browser))
    assert refused.status_code == 403 and refused.json()["code"] == "link_revoked"
