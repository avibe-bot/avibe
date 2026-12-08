"""Signed Web role fixtures for the Bot conversation boundary."""

from __future__ import annotations

import io
import json
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update

from core.bots import BotService
from storage import messages_service
from storage.db import create_sqlite_engine
from storage.models import agent_sessions
from tests.ui_server_test_helpers import csrf_headers, remote_peer, remote_session_cookie, save_config
from vibe import internal_client, remote_access, ui_server
from vibe.authorization import AuthorizationContext


BASE = "https://alex.avibe.bot"
LOOKUP_TEXT = "find this bot conversation"
MANAGEMENT = (
    ("POST", "/api/bots"),
    ("POST", "/api/bots/set"),
    ("POST", "/api/bots/handle-suggestion"),
    ("PATCH", "/api/bots/visible"),
    ("DELETE", "/api/bots/visible"),
    ("PUT", "/api/bots/visible/avatar"),
    ("GET", "/api/sessions/main"),
    ("POST", "/api/sessions/ses_visible/reset"),
    ("POST", "/api/sessions/ses_visible/fork"),
    ("POST", "/api/sessions/ses_visible/cancel"),
    ("PATCH", "/api/sessions/ses_visible"),
    ("DELETE", "/api/sessions/ses_visible"),
    ("GET", "/api/sessions/ses_visible/archive-preview"),
)


def signed_client(config, role):
    client = ui_server.app.test_client()
    client.set_cookie(
        remote_access.SESSION_COOKIE_NAME,
        remote_session_cookie(config, f"{role}@example.com", role, role=role,
                              access_source="owner" if role == "owner" else "email"),
        domain="alex.avibe.bot",
    )
    return client


def call(client, method, route, **kwargs):
    headers = {**csrf_headers(client, base_url=BASE), **kwargs.pop("headers", {})} if method != "GET" else {}
    return getattr(client, method.lower())(route, headers=headers, base_url=BASE, environ_base=remote_peer(), **kwargs)


@pytest.fixture
def installed_state(monkeypatch, tmp_path):
    from core.vibe_agents import VibeAgentStore
    from PIL import Image

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = save_config(tmp_path)
    store = VibeAgentStore()
    try:
        store.ensure_builtin_default_agents([])
        with BotService(store) as service:
            service.ensure_main_bot()
            visible = service.create_bot(display_name="Visible", role="Private duties")
            image = io.BytesIO()
            Image.new("RGB", (16, 16), "blue").save(image, format="PNG")
            service.set_avatar_image(visible.handle, image.getvalue())
            removed = service.create_bot(display_name="Removed")
            service.set_avatar_image(removed.handle, image.getvalue())
            system = service.create_bot(display_name="System fixture")
            service.remove_bot(removed.handle)
    finally:
        store.close()
    with create_sqlite_engine().begin() as conn:
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == system.session_id).values(
            id="ses_ops", visibility="background",
        ))
        conn.exec_driver_sql("UPDATE agents SET metadata_json = json_set(metadata_json, '$.bot.handle', 'ops') WHERE id = ?", (system.agent.id,))
        # A foreground session without a Project is not thereby admitted to the Bot roster.
        for sid in (visible.session_id, removed.session_id, "ses_ops"):
            messages_service.append(conn, scope_id=None, session_id=sid, platform="avibe", author="agent",
                                    message_type="result", text=f"{LOOKUP_TEXT} @<bot:visible> @<bot:removed> @<bot:ops>")
    return config


@pytest.mark.parametrize("role,can_chat", [("viewer", False), ("member", True), ("owner", True)])
def test_signed_conversation_surface(installed_state, role, can_chat, monkeypatch):
    client = signed_client(installed_state, role)
    dispatch = AsyncMock(return_value={"status_code": 202, "body": {}})
    monkeypatch.setattr(internal_client, "dispatch_async", dispatch)
    roster = call(client, "GET", "/api/bots")
    assert roster.status_code == 200
    data = roster.get_json()
    assert [row["handle"] for row in data["bots"]] == ["main", "visible"]
    if role != "owner":
        assert set(data) == {"ok", "bots"}
        assert all(set(row) == {"handle", "display_name", "avatar", "session_id", "builtin", "agent_status"}
                   for row in data["bots"])
        assert all(row["agent_status"] == "idle" for row in data["bots"])
    else:
        assert data["bots"][1]["role"] == "Private duties" and data["limit"]["count"] == 1
    assert call(client, "GET", data["bots"][1]["avatar"]["url"]).status_code == 200
    for hidden in ("removed", "ops"):
        assert call(client, "GET", f"/api/bots/{hidden}/avatar").status_code == 404
        for suffix in ("", "/bootstrap", "/messages", "/messages/find?q=bot", "/activity", "/turn-state"):
            assert call(client, "GET", f"/api/sessions/ses_{hidden}{suffix}").status_code == 404
    assert call(client, "GET", "/api/sessions/ses_main").status_code == 200
    base = "/api/sessions/ses_visible"
    session = call(client, "GET", base).get_json()
    assert session["capabilities"]["can_chat"] is can_chat and session["agent_status"] == "idle"
    bootstrap = call(client, "GET", base + "/bootstrap")
    assert bootstrap.status_code == 200, bootstrap.get_json()
    payload = bootstrap.get_json()
    assert payload["capabilities"]["can_chat"] is can_chat
    assert payload["messages"] and LOOKUP_TEXT in payload["messages"][0]["text"]
    if role != "owner":
        assert payload["agents"] == [] and payload["default_agent_name"] is None
        assert payload["session"]["workdir"] is None
    for suffix in ("/messages", "/messages/find?q=bot", "/activity"):
        assert call(client, "GET", base + suffix).status_code == 200
    feed = call(client, "GET", "/api/inbox").get_json()
    assert {row["session_id"] for row in feed["sessions"]} == {"ses_visible"}
    assert feed["unread_by_session"] == {"ses_visible": 1}
    hits = call(client, "GET", "/api/search/messages?q=find+this").get_json()
    assert [row["session_id"] for row in hits["sessions"]] == ["ses_visible"]
    assert call(client, "POST", base + "/mark-read", json={}).status_code == 200
    assert call(client, "GET", "/api/inbox").get_json()["unread_by_session"] == {}

    uploaded = call(client, "POST", base + "/attachments", files={"file": ("sample.txt", b"shared attachment", "text/plain")})
    assert uploaded.status_code == (201 if can_chat else 403), uploaded.get_json()
    draft = call(client, "PUT", base + "/draft", json={"text": "shared draft"})
    assert draft.status_code == (200 if can_chat else 403), draft.get_json()
    for path in ("/draft", "/queue"):
        assert call(client, "GET", base + path).status_code == (200 if can_chat else 403)
    message = {"text": "sent from the role fixture"}
    if can_chat:
        media = uploaded.get_json()
        viewer = signed_client(installed_state, "viewer")
        assert call(viewer, "GET", media["url"]).content == b"shared attachment"
        assert call(viewer, "GET", media["url"] + "/meta").status_code == 200
        message["content"] = {"attachments": [{"token": media["token"]}]}
    sent = call(client, "POST", base + "/messages", json=message)
    assert sent.status_code == (202 if can_chat else 403), sent.get_json()
    assert dispatch.await_count == int(can_chat)
    if can_chat:
        assert dispatch.await_args.args[0]["session_id"] == "ses_visible"
        assert dispatch.await_args.args[0]["files"]
        # The controller sees persisted remote authority, not a new Agent ACL grant.
        from core.session_turns import SessionTurnManager
        from storage import message_deliveries

        with create_sqlite_engine().connect() as conn:
            delivery = message_deliveries.get_delivery(conn, dispatch.await_args.args[0]["user_message_id"])
            assert SessionTurnManager._remote_delivery_execution_denial(conn, delivery) is None
    if role != "owner":
        for method, route in MANAGEMENT:
            response = call(client, method, route, **({"json": {}} if method != "GET" else {}))
            assert response.status_code == 403, (method, route, response.get_json())


def test_reader_list_never_initializes_main(monkeypatch, tmp_path):
    from core.vibe_agents import VibeAgentStore

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = save_config(tmp_path)
    store = VibeAgentStore()
    try:
        store.ensure_builtin_default_agents([])
    finally:
        store.close()

    def forbid_repair(*_args, **_kwargs):
        pytest.fail("instance reader invoked main Bot initialization/repair")
    monkeypatch.setattr(BotService, "ensure_main_bot", forbid_repair)
    for role in ("viewer", "member"):
        roster = call(signed_client(config, role), "GET", "/api/bots")
        assert roster.status_code == 200 and roster.get_json()["bots"] == []
    with create_sqlite_engine().connect() as conn:
        assert conn.scalar(select(agent_sessions.c.id).where(agent_sessions.c.id == "ses_main")) is None
    assert not (tmp_path / "bots" / "main").exists()


def test_mentions_live_frames_and_push_use_one_roster(installed_state):
    from core.mention_resolution import resolve_mentions_in_conn
    from core.web_push_notifications import _owners_hidden_from_session

    viewer = AuthorizationContext(instance_role="viewer", is_remote=True, subject="viewer")
    contexts = {"reader": viewer}
    keys = ["local", "reader", "stale"]
    with create_sqlite_engine().connect() as conn:
        resolved = resolve_mentions_in_conn(conn, bot_handles=["visible", "removed", "ops"], authorization_context=viewer)
        assert set(resolved.bots) == {"visible"}
        for session_id, hidden in (("ses_visible", ["stale"]), ("ses_removed", keys), ("ses_ops", keys)):
            assert _owners_hidden_from_session(conn, session_id=session_id, user_keys=keys, contexts=contexts) == hidden
            frame = json.dumps({"type": "message.new", "data": {"session_id": session_id}})
            assert ui_server._workbench_event_visible_to_context(viewer, "message.new", frame) == (session_id == "ses_visible")
    payload = json.dumps({"type": "bots.changed", "data": {"handle": "removed"}})
    assert json.loads(ui_server._workbench_event_payload_for_context(viewer, "bots.changed", payload))["data"] == {}
