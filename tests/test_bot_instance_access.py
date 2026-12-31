"""Signed Web role fixtures for the Bot conversation boundary."""

from __future__ import annotations

import asyncio
import io
import json
import threading
import time
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select, update

from core.bots import BotService
from storage import messages_service
from storage.db import create_sqlite_engine
from storage.models import agent_sessions
from tests.mail_relay_double import stopped
from tests.ui_server_test_helpers import csrf_headers, remote_peer, remote_session_cookie, save_config
from vibe import internal_client, remote_access, ui_server
from vibe.authorization import AuthorizationContext


BASE = "https://alex.avibe.bot"
LOOKUP_TEXT = "find this bot conversation"
MANAGEMENT = (
    ("POST", "/api/bots"),
    ("POST", "/api/bots/set"),
    ("POST", "/api/bots/from-chat"),
    ("POST", "/api/bots/handle-suggestion"),
    ("PATCH", "/api/bots/visible"),
    ("DELETE", "/api/bots/visible"),
    ("PUT", "/api/bots/visible/avatar"),
    ("GET", "/api/sessions/main"),
    ("POST", "/api/sessions/ses_visible/reset"),
    ("POST", "/api/sessions/ses_visible/fork"),
    ("POST", "/api/sessions/ses_visible/cancel"),
    ("POST", "/api/sessions/ses_visible/quota-continuations/opaque/cancel"),
    ("PATCH", "/api/sessions/ses_visible"),
    ("DELETE", "/api/sessions/ses_visible"),
    ("GET", "/api/sessions/ses_visible/archive-preview"),
)


def _bot_denial(conn, row):
    from core.session_turns import SessionTurnManager

    grant = SessionTurnManager._resolve_web_bot_delivery(row)
    return SessionTurnManager._remote_delivery_execution_denial(conn, row, web_bot_grant=grant)


def signed_client(config, role, *, access_source=None, **membership):
    client = ui_server.app.test_client()
    client.set_cookie(
        remote_access.SESSION_COOKIE_NAME,
        remote_session_cookie(config, f"{role}@example.com", role, role=role,
                              access_source=access_source or ("owner" if role == "owner" else "email"), **membership),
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


def test_who_manages_the_instance_changes_a_bot_route_and_a_reader_does_not(installed_state, monkeypatch):
    from storage import resource_access_service

    monkeypatch.setattr(resource_access_service, "can_manage_resource_acl", lambda *a, **kw: True)
    for role, code in (("viewer", 403), ("member", 200)):
        client = signed_client(installed_state, role)
        for path in ("/api/agents/visible", "/api/sessions/ses_visible"):
            response = call(client, "PATCH", path, json={"model": "other"})
            assert response.status_code == code, (path, response.get_json())
        with BotService() as service:
            assert (service.store.require("visible").model == "other") is (code == 200)
            with service.engine.connect() as conn:
                now = conn.scalar(select(agent_sessions.c.model).where(agent_sessions.c.id == "ses_visible"))
                assert (now == "other") is (code == 200)


@pytest.mark.parametrize("role,can_chat", [("viewer", False), ("member", True), ("owner", True)])
def test_signed_conversation_surface(installed_state, role, can_chat, monkeypatch):
    client = signed_client(installed_state, role)
    dispatch = AsyncMock(return_value={"status_code": 202, "body": {}})
    monkeypatch.setattr(internal_client, "dispatch_async", dispatch)
    roster = call(client, "GET", "/api/bots")
    assert roster.status_code == 200
    data = roster.get_json()
    assert [row["handle"] for row in data["bots"]] == ["main", "visible"]
    if role == "viewer":
        assert set(data) == {"ok", "bots"}
        keys = {"handle", "display_name", "avatar", "session_id", "builtin", "agent_status",
                "line", "line_set_at", "matters", "last_turn_failed", "last_turn_error"}
        assert all(set(row) == keys for row in data["bots"])
        assert all(row["agent_status"] == "idle" for row in data["bots"])
    else:
        assert data["bots"][1]["role"] == "Private duties" and data["limit"]["count"] == 1
    assert call(client, "GET", data["bots"][1]["avatar"]["url"]).status_code == 200
    for hidden in ("removed", "ops"):
        assert call(client, "GET", f"/api/bots/{hidden}/avatar").status_code == 404
        assert call(client, "POST", f"/api/sessions/ses_{hidden}/mark-unread").status_code == 404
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
    if role == "viewer":
        assert payload["agents"] == [] and payload["default_agent_name"] is None
        assert payload["session"]["workdir"] is None
    for suffix in ("/messages", "/messages/find?q=bot", "/activity"):
        assert call(client, "GET", base + suffix).status_code == 200
    feed = call(client, "GET", "/api/inbox").get_json()
    assert {row["session_id"] for row in feed["sessions"]} == {"ses_visible"}
    card, = feed["sessions"]
    assert (card["agent_backend"], card["partner"]) == ("vibey", None)
    assert feed["unread_by_session"] == {"ses_visible": 1}
    hits = call(client, "GET", "/api/search/messages?q=find+this").get_json()
    assert [row["session_id"] for row in hits["sessions"]] == ["ses_visible"]
    assert call(client, "POST", base + "/mark-read", json={}).status_code == 200
    assert call(client, "GET", "/api/inbox").get_json()["unread_by_session"] == {}
    assert call(client, "POST", base + "/mark-unread").get_json()["marked_unread"] == ["ses_visible"]
    assert call(client, "POST", base + "/mark-read").get_json()["marked_unread"] == []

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
        from storage import message_deliveries

        with create_sqlite_engine().connect() as conn:
            delivery = message_deliveries.get_delivery(conn, dispatch.await_args.args[0]["user_message_id"])
            assert _bot_denial(conn, delivery) is None
    if role == "viewer":
        for method, route in MANAGEMENT:
            response = call(client, method, route, **({"json": {}} if method != "GET" else {}))
            assert response.status_code == 403, (method, route, response.get_json())
        for sid in ("ses_removed", "ses_ops"):
            for suffix in ("/reset", "/fork", "/cancel"):
                assert call(client, "POST", f"/api/sessions/{sid}{suffix}", json={}).status_code in (403, 404)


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
    roster = call(signed_client(config, "viewer"), "GET", "/api/bots")
    assert roster.status_code == 200 and roster.get_json()["bots"] == []
    with create_sqlite_engine().connect() as conn:
        assert conn.scalar(select(agent_sessions.c.id).where(agent_sessions.c.id == "ses_main")) is None
    assert not (tmp_path / "bots" / "main").exists()


@pytest.mark.parametrize("role", ["owner", "member", "viewer"])
def test_card_returns_only_current_visible_bot_facts(installed_state, role, monkeypatch):
    """Roster access alone must not disclose a directory, another Bot, or Harness data."""
    from datetime import datetime, timedelta, timezone
    from core.services.who import set_line
    from tests.backend_failure_retry_helpers import seed_failed_notice
    from vibe import internal_client

    async def unavailable():
        assert role != "viewer"
        raise internal_client.InternalServerUnavailable("offline")

    monkeypatch.setattr(internal_client, "list_running_agents", unavailable)
    client = signed_client(installed_state, role)
    with create_sqlite_engine().begin() as conn:
        set_line(conn, "ses_visible", "preparing", datetime.now(timezone.utc))
        _, turn, _ = seed_failed_notice(conn, session_id="ses_visible")
    for hidden in ("ops", "removed", "missing"):
        assert call(client, "GET", f"/api/bots/{hidden}/card").status_code == 404
    card = call(client, "GET", "/api/bots/visible/card").get_json()["card"]
    rows = call(client, "GET", "/api/bots").get_json()["bots"]
    for row in (card, next(r for r in rows if r["handle"] == "visible")):
        assert ("rooms" in row) == (role != "viewer")
        assert row["line"] == "preparing" and row["line_set_at"] and row["matters"] == []
        assert row["last_turn_failed"] is True
        assert row["last_turn_error"] == {"text": "Backend interrupted", "at": turn["terminal_at"]}
    from storage import matters

    now = datetime.now(timezone.utc)
    with create_sqlite_engine().begin() as conn:  # What it has in hand by name takes the place of that line.
        matters.hold(conn, "ses_visible", "none", {"the quote": "with him since product/35584", "rc48": "being built"}, now)
        matters.hold(conn, "ses_visible", "none", {"the quote": "signed (d5f682d6)"}, now + timedelta(seconds=1))
    stamp = card["line_set_at"]
    for row in (call(client, "GET", "/api/bots/visible/card").get_json()["card"],
                next(r for r in call(client, "GET", "/api/bots").get_json()["bots"] if r["handle"] == "visible")):
        assert [(matter["name"], matter["line"]) for matter in row["matters"]] == [("the quote", "signed"), ("rc48", "being built")]
        assert row["line"] == "the quote · rc48"
        assert row["line_set_at"] == stamp  # When it last said so, which can be later than any new word.
    # What it waits for by name, to whoever may see its Tasks and Watches.
    with create_sqlite_engine().begin() as conn:
        matters.hold(conn, "ses_main", "none", {"signing": "x"}, now)
        matters.wait(conn, "ses_visible", "upload", {"after": "main/signing", "message": "compare the sizes"}, now)
    waiting = call(client, "GET", "/api/bots/visible/card").get_json()["card"]
    assert ("next" in waiting) == (role != "viewer")
    if role != "viewer":
        [row] = waiting["next"]
        assert row.pop("since") and row == {"name": "upload", "message": "compare the sizes", "of": "signing", "who": {"handle": "main", "display_name": ""}}
    assert ("directory" in card) == (role != "viewer")
    assert ("waits" in card) == (role != "viewer")
    assert card.get("running_count") is None
    with create_sqlite_engine().begin() as conn:
        from storage.models import session_turns
        _, later, _ = seed_failed_notice(conn, session_id="ses_visible")
        turn_key = session_turns.c.id == later["id"]
        conn.execute(update(session_turns).where(turn_key).values(
            state="active", terminal_at=None, terminal_outcome=None))
    during = call(client, "GET", "/api/bots/visible/card").get_json()["card"]
    assert during["last_turn_error"] == card["last_turn_error"]
    # A stopped Turn is idle, not a second failure.
    with create_sqlite_engine().begin() as conn:
        conn.execute(update(session_turns).where(turn_key).values(
            state="terminal", terminal_at=later["terminal_at"],
            terminal_outcome="canceled" if role == "viewer" else "completed"))
    after = call(client, "GET", "/api/bots/visible/card").get_json()["card"]
    assert after["last_turn_failed"] is False and after["last_turn_error"] is None


@pytest.mark.parametrize("role", ["owner", "member", "viewer"])
def test_card_projects_only_open_addresses_for_visible_partners(installed_state, tmp_path, role, monkeypatch):
    from sqlalchemy import event
    from core import mail_names
    from storage.db import get_cached_sqlite_engine
    from storage.models import state_meta
    from tests.test_mail_names import _registers
    from tests.ui_server_test_helpers import _save_config

    monkeypatch.setattr(internal_client, "list_running_agents", AsyncMock(return_value={}))
    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        mail_names.edit(conn, "open", dict(bot="visible", name="alias", note="private"))
        mail_names.edit(conn, "add", dict(bot="visible", name="writer", writes_from=True))
        mail_names.edit(conn, "add", dict(bot="visible", name="gone"))
        mail_names.edit(conn, "close", dict(bot="visible", name="gone"))
        mail_names.edit(conn, "open", dict(bot="main", name="another"))

    def card(client):
        response = call(client, "GET", "/api/bots/visible/card")
        assert response.status_code == 200
        return response.get_json()["card"]

    assert "addresses" not in card(signed_client(installed_state, role))  # unpaired
    client = signed_client(_save_config(tmp_path, paired=True, instance_kind="personal"), role)
    assert "addresses" not in card(client)  # avibe.bot has no key of it yet: nobody reaches it there.
    with engine.begin() as conn:
        _registers(conn)
    assert card(client)["addresses"] == [dict(address="writer@alex.avibe.email", writes_from=True),
                                          dict(address="alias@alex.avibe.email", writes_from=False)]
    stopped(engine, "letters.outside")  # Without ordinary mail only another Avibe can write there, and the short one is enough for it.
    assert [each["address"] for each in card(client)["addresses"]] == ["writer@alex", "alias@alex"]
    assert all("addresses" not in row for row in call(client, "GET", "/api/bots").get_json()["bots"])
    for hidden in ("ops", "removed"):
        assert call(client, "GET", f"/api/bots/{hidden}/card").status_code == 404

    stopped(engine, "letters.preview")
    reads = []

    def capture(conn, cursor, statement, parameters, context, many):
        if "mail_names" in statement or "letters.preview" in parameters:
            reads.append(statement)

    reader = get_cached_sqlite_engine(read_only=True)
    event.listen(reader, "before_cursor_execute", capture)
    try:
        assert "addresses" not in card(client)
    finally:
        event.remove(reader, "before_cursor_execute", capture)
    assert len(reads) == 1 and "state_meta.key =" in reads[0].replace('"', '') and "mail_names" not in reads[0]
    stopped(engine)
    with engine.begin() as conn:
        mail_names.edit(conn, "close", dict(bot="visible"))
    assert "addresses" not in card(client)


@pytest.fixture
def change_partner(installed_state, in_process_cli_control, monkeypatch, capsys):
    from tests.test_bot_cli import _run

    def change(caller, *args, target="visible", success=True):
        if caller:
            monkeypatch.setenv("AVIBE_SESSION_ID", caller)
        else:
            monkeypatch.delenv("AVIBE_SESSION_ID", raising=False)
        code, data = _run(monkeypatch, capsys, "bot", "update", target, *args)
        assert (code == 0) == success, data
        return data.get("bot")

    return change


def test_partner_change_is_one_history_row_not_a_reply_or_inbox_activity(installed_state, change_partner):
    """An ordinary notify would replace the preview and reorder the inbox."""
    from core.web_push_notifications import _is_notifiable_message

    viewer = signed_client(installed_state, "viewer")
    with create_sqlite_engine().begin() as conn:
        for sid, kind, author in (("ses_visible", "user", "user"), ("ses_main", "result", "agent")):
            messages_service.append(conn, scope_id=None, session_id=sid, platform="avibe", author=author,
                                    message_type=kind, text="Still here")

    def inbox():
        data = call(viewer, "GET", "/api/inbox").get_json()
        # The fixture's preview includes a live mention; its label follows the new name.
        return [(r["session_id"], r["last_activity_at"], r["preview_at"], r["unread_count"])
                for r in data["sessions"]]

    before = inbox()
    assert [r[0] for r in before] == ["ses_main", "ses_visible"]
    owner = signed_client(installed_state, "owner")
    change_partner(None, "--name", "Ada", target="main")
    change_partner("ses_main", "--name", "New", "--emoji", "🌊", "--hue", "45")
    change_partner("ses_main", "--name", " New ", "--emoji", "🌊", "--hue", "45")
    # A page edit is the owner's, even if the Web process inherited a Session ID.
    for handle in ("main", "visible"):
        result = call(owner, "PATCH", f"/api/bots/{handle}", json={"display_name": handle, "hide_details": False})
        assert result.status_code == 200
    assert inbox() == before
    target = call(viewer, "GET", "/api/sessions/ses_visible/messages").get_json()["messages"]
    assert len(target) == 3
    row = target[-1]
    assert (row["author"], row["type"], row["text"]) == (
        "system", "notify", 'Ada renamed "Visible" to "New" and changed the avatar',
    )
    assert not _is_notifiable_message(row["type"], row["metadata"])
    assert len(call(viewer, "GET", "/api/sessions/ses_main/messages").get_json()["messages"]) == 1
    with create_sqlite_engine().connect() as conn:
        assert conn.exec_driver_sql("SELECT context_seq,read_at IS NOT NULL FROM messages WHERE id=?",
                                    (row["id"],)).one() == (None, 1)
        assert not conn.exec_driver_sql("SELECT 1 FROM session_turns WHERE session_id='ses_visible'").first()


def test_partner_change_keeps_self_name_and_never_copies_private_titles(installed_state, change_partner):
    """Persist the pre-edit actor once, not a live mention or a private Session's title."""
    from tests.test_who import session

    installed_state.language = "zh"
    installed_state.save()
    with create_sqlite_engine().begin() as conn:
        session(conn, "sesabcdefghij")
    viewer = signed_client(installed_state, "viewer")
    assert call(viewer, "GET", "/api/sessions/sesabcdefghij/messages").status_code in {403, 404}
    name = '"{new}" <b>**A**</b>' + '林' * 40
    change_partner("ses_visible", "--name", name.replace(" ", "\n"))
    change_partner("ses_visible", "--name", "B")
    change_partner("sesabcdefghij", "--emoji", "☀", "--hue", "10")
    change_partner("ses_main", "--emoji", "☀", "--hue", "11")
    change_partner("ses_main", "--clear-avatar")
    change_partner("ses_main", "--clear-avatar")
    rows = call(viewer, "GET", "/api/sessions/ses_visible/messages").get_json()["messages"][1:]
    assert [r["text"] for r in rows] == [
        f"Visible给自己改名为「{name}」", f"{name}给自己改名为「B」",
        "另一个对话给「B」换了头像", "歪比给「B」换了头像", "歪比给「B」换了头像",
    ]
    assert "sesabcdefghij" not in json.dumps(rows)


@pytest.mark.parametrize("fault", ["ABORT", "ROLLBACK"])
def test_partner_change_notice_fault_does_not_lose_or_falsely_acknowledge_edit(change_partner, fault):
    """ABORT affects only the notice. A whole transaction rollback must not report success."""
    with create_sqlite_engine().begin() as conn:
        conn.exec_driver_sql(f"""CREATE TRIGGER no_notice BEFORE INSERT ON messages WHEN NEW.type='notify'
                               BEGIN SELECT RAISE({fault}, 'notice fault'); END""")
    ok = fault == "ABORT"
    change_partner("ses_main", "--name", "Renamed", success=ok)
    with BotService() as service:
        assert service.get_bot("visible").display_name == ("Renamed" if ok else "Visible")
    with create_sqlite_engine().begin() as conn:
        assert not conn.exec_driver_sql("SELECT 1 FROM messages WHERE type='notify'").first()
        conn.exec_driver_sql("DROP TRIGGER no_notice")
    change_partner("ses_main", "--name", "After")
    with create_sqlite_engine().connect() as conn:
        assert conn.exec_driver_sql("SELECT content_text FROM messages WHERE type='notify'").scalar_one() == (
            'Vibey renamed "Renamed" to "After"' if ok else 'Vibey renamed "Visible" to "After"'
        )


def test_roster_and_card_require_the_same_chat_read_as_messages(installed_state, monkeypatch):
    """A name in the roster must not authorize the Session's line or last Turn."""
    from datetime import datetime, timezone
    from core.services.who import set_line
    from storage import project_access_service as access
    from tests.backend_failure_retry_helpers import seed_failed_notice

    with create_sqlite_engine().begin() as conn:
        for sid in ("ses_main", "ses_visible"):
            set_line(conn, sid, sid + " activity", datetime.now(timezone.utc))
        seed_failed_notice(conn, session_id="ses_visible")
    original = access.bot_conversation_roles

    def deny_one(conn, context, ids):
        roles = original(conn, context, ids)
        roles.pop("ses_visible", None)
        return roles

    monkeypatch.setattr(access, "bot_conversation_roles", deny_one)
    reader = signed_client(installed_state, "viewer")
    assert call(reader, "GET", "/api/sessions/ses_visible/messages").status_code == 404
    assert call(reader, "GET", "/api/sessions/ses_main/messages").status_code == 200
    rows = call(reader, "GET", "/api/bots").get_json()["bots"]
    by_handle = {row["handle"]: row for row in rows}
    assert by_handle["visible"]["display_name"] == "Visible"
    private = {"line", "line_set_at", "matters", "last_turn_failed", "last_turn_error"}
    for handle in ("main", "visible"):
        card = call(reader, "GET", f"/api/bots/{handle}/card").get_json()["card"]
        for row in (by_handle[handle], card):
            if handle == "main":
                assert row["line"] == "ses_main activity"
            else:
                assert private.isdisjoint(row)


def test_last_failed_turn_without_a_notice_seeks_only_its_messages(installed_state):
    """Ordering by the whole history can scan every message when the last Turn has no output."""
    from sqlalchemy import event
    from storage.db import get_cached_sqlite_engine
    from storage.models import messages, session_turns
    from tests.backend_failure_retry_helpers import seed_failed_notice

    sid = "ses_visible"
    with create_sqlite_engine().begin() as conn:
        _, first, _ = seed_failed_notice(conn, session_id=sid)
        _, second, _ = seed_failed_notice(conn, session_id=sid)
        low, high = sorted((first["id"], second["id"]))
        conn.execute(update(session_turns).where(session_turns.c.session_id == sid).values(created_at=first["created_at"]))
        conn.execute(update(session_turns).where(session_turns.c.id == high).values(
            terminal_outcome="completed", terminal_at="2026-01-01T00:00:00Z"))
        conn.execute(update(session_turns).where(session_turns.c.id == low).values(terminal_at="2026-01-01T00:00:01Z"))
        conn.execute(messages.delete().where(messages.c.session_id == sid, messages.c.type == "notify"))
        for i in range(60):
            messages_service.append(conn, session_id=sid, scope_id=None, author="agent", platform="avibe",
                                    message_type="result", text="old", metadata={"turn_id": f"old-{i}"})
        conn.exec_driver_sql("ANALYZE messages")
    engine = get_cached_sqlite_engine(read_only=True)
    queries = []

    def capture(_conn, _cursor, sql, params, *_):
        if "FROM messages" in sql and low in params:
            queries.append((sql, params))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        bots = call(signed_client(installed_state, "viewer"), "GET", "/api/bots").get_json()["bots"]
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    row = next(b for b in bots if b["session_id"] == sid)
    assert row["last_turn_error"] == {"code": "turn_failed", "at": "2026-01-01T00:00:01Z"}
    [(sql, params)] = queries
    with engine.connect() as conn:
        plan = [p[-1] for p in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)]
    assert any("SEARCH messages" in step and "ix_messages_turn_id" in step for step in plan), plan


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
            frame = json.dumps({"type": "message.new", "data": {"session_id": session_id, "type": "result"}})
            assert ui_server._workbench_event_visible_to_context(viewer, "message.new", frame) == (session_id == "ses_visible")
    payload = json.dumps({"type": "bots.changed", "data": {"handle": "removed"}})
    assert json.loads(ui_server._workbench_event_payload_for_context(viewer, "bots.changed", payload))["data"] == {}
    order_payload = json.dumps({"type": "bots.changed", "data": {"handle": "visible", "order_only": True}})
    assert json.loads(ui_server._workbench_event_payload_for_context(viewer, "bots.changed", order_payload))["data"] == {"order_only": True}


def test_reading_a_bot_does_not_grant_generic_session_or_turn_authority(installed_state):
    from storage import project_access_service, workbench_sessions_service

    member, viewer = (AuthorizationContext(instance_role=role, is_remote=True, subject=role) for role in ("member", "viewer"))
    with create_sqlite_engine().connect() as conn:
        sid = "ses_visible"
        for talks in (True, False):
            assert project_access_service.can_chat_session(conn, member, sid, bot_conversation=talks)
            assert not project_access_service.can_chat_session(conn, viewer, sid, bot_conversation=talks)
        for operation in (workbench_sessions_service.get_session, workbench_sessions_service.get_active_session,
                          workbench_sessions_service.require_session_chat_access,
                          workbench_sessions_service.require_session_turn_authority):
            with pytest.raises((LookupError, PermissionError)):
                operation(conn, sid, authorization_context=viewer)
            operation(conn, sid, authorization_context=member)


@pytest.mark.parametrize("phone_first", [False, True])
def test_bot_resend_is_one_owner_action_across_devices(installed_state, monkeypatch, phone_first):
    """MESSAGE-DELIVERY-022: only the direct owner's two routes share a resend receipt."""
    from storage import message_deliveries

    dispatch = AsyncMock(return_value={"status_code": 202, "body": {}})
    monkeypatch.setattr(internal_client, "dispatch_async", dispatch)
    local = ui_server.app.test_client()
    base = "http://127.0.0.1:5123"
    phone = signed_client(installed_state, "owner")
    member = signed_client(installed_state, "member")
    delegated = ui_server.app.test_client()
    delegated.set_cookie(
        remote_access.SESSION_COOKIE_NAME,
        remote_session_cookie(installed_state, "delegate@example.com", "delegate", access_source="organization_group"),
        domain="alex.avibe.bot",
    )

    def send(client, key):
        path = "/api/sessions/ses_visible/messages"
        payload = {"text": "check again", "metadata": {"client_message_id": key}}
        if client is local:
            response = local.post(path, json=payload, base_url=base, headers=csrf_headers(local, base_url=base),
                                  environ_base={"REMOTE_ADDR": "127.0.0.1"})
        else:
            response = call(client, "POST", path, json=payload)
        assert response.status_code in (200, 202)
        return response.get_json()["id"]

    first, second = (phone, local) if phone_first else (local, phone)
    key = "resend:original"
    sent = send(first, key)
    assert send(second, key) == sent
    dispatch.assert_awaited_once()
    with create_sqlite_engine().connect() as conn:
        row = message_deliveries.delivery_payload(message_deliveries.get_delivery(conn, sent))
        assert row["author_id"] == row["metadata"]["_web_push_user_key"] == ("remote:owner" if phone_first else "local")
    assert len({sent, send(member, key), send(delegated, key)}) == 3
    assert send(phone, "ordinary") != send(local, "ordinary")


@pytest.mark.parametrize("waiting", [False, True])
def test_who_manages_the_instance_works_with_one_bot_queue(installed_state, monkeypatch, waiting):
    from storage import message_deliveries

    dispatch = AsyncMock(return_value={"status_code": 202, "body": {}})
    send_now = AsyncMock(return_value={"status_code": 200, "body": {"ok": True}})
    monkeypatch.setattr(internal_client, "dispatch_async", dispatch)
    monkeypatch.setattr(internal_client, "send_now", send_now)
    owner, member = (signed_client(installed_state, role) for role in ("owner", "member"))
    base = "/api/sessions/ses_visible"
    queued = []
    for role, client in (("owner", owner), ("member", member)):
        assert call(client, "POST", base + "/messages", json={"text": f"{role} queue item"}).status_code == 202
        delivery_id = dispatch.await_args.args[0]["user_message_id"]
        queued.append(delivery_id)
        if waiting:
            continue
        with create_sqlite_engine().begin() as conn:
            row = message_deliveries.get_delivery(conn, delivery_id)
            assert message_deliveries.cas_delivery(
                conn, delivery_id, expected_version=row["version"], expected_states=("reserved",), values={"state": "queued"},
            )
    owner_id, member_id = queued
    for client in (owner, member):
        for suffix in ("/queue", "/bootstrap"):
            assert {row["id"] for row in call(client, "GET", base + suffix).get_json()["queued"]} == set(queued)
    viewer = signed_client(installed_state, "viewer")
    assert call(viewer, "GET", base + "/queue").status_code == 403
    assert call(viewer, "GET", base + "/bootstrap").get_json()["queued"] == []
    assert call(viewer, "DELETE", f"{base}/queue/{owner_id}").status_code == 403
    assert call(viewer, "POST", f"{base}/queue/{owner_id}/send-now").status_code == 403
    send_now.assert_not_awaited()
    if not waiting:
        assert call(member, "POST", f"{base}/queue/{owner_id}/send-now").status_code == 200
        send_now.assert_awaited_once_with("ses_visible", expected_delivery_id=owner_id)
    assert call(member, "DELETE", f"{base}/queue/{member_id}").get_json() == {"removed": True}
    assert call(member, "DELETE", f"{base}/queue/{member_id}").get_json() == {"removed": False}
    with create_sqlite_engine().connect() as conn:
        assert message_deliveries.get_delivery(conn, member_id)["state"] == "retired"
        assert member_id not in {d["id"] for d in message_deliveries.recoverable_reservations(conn, "ses_visible")}
    assert [row["id"] for row in call(owner, "GET", base + "/queue").get_json()["queued"]] == [owner_id]


@pytest.mark.parametrize("role", ["owner", "member"])
def test_unconfirmed_bot_queue_dismissal_is_scoped_durable_and_never_redispatches(installed_state, monkeypatch, role):
    from storage import message_deliveries as deliveries
    from storage.harness_delivery import retire_unknown_steer
    from tests.test_internal_server import _reserve_submission
    from vibe.sse_broker import broker

    sender = signed_client(installed_state, role)
    base = "/api/sessions/ses_visible"
    dispatch = AsyncMock(return_value={"status_code": 202, "body": {}})
    monkeypatch.setattr(internal_client, "dispatch_async", dispatch)
    # A shared Bot reader needs their own count, not the controller's Session-wide count.
    monkeypatch.setattr(internal_client, "turn_state", AsyncMock(return_value={"body": {"pending_input_count": 7}}))
    message = {"text": "keep this", "metadata": {"client_message_id": "lost-receipt"}}
    assert call(sender, "POST", base + "/messages", json=message).status_code == 202
    key = dispatch.await_args.args[0]["user_message_id"]
    path = f"{base}/queue/{key}"
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        initial = _reserve_submission(conn, scope_id=None, session_id="ses_visible", text="working")
        deliveries.insert_turn(conn, turn_id="target", session_id="ses_visible", initial_delivery_id=initial["id"],
                               state="active", backend="antigravity")
        row = deliveries.get_delivery(conn, key)
        opened = deliveries.open_steer_attempt(conn, key, expected_version=row["version"], turn_id="target",
                                               attempt_id="attempt", expected_native_turn_id="native")
        unknown = deliveries.mark_attempt_unknown(conn, key, expected_version=opened["version"], receipt={})
    assert not retire_unknown_steer(engine, unknown, lost_runtime=True)
    assert call(sender, "DELETE", path).get_json() == {"removed": False}
    with engine.begin() as conn:
        deliveries.terminalize_turn(conn, "target", outcome="completed", settled_by="test", evidence_kind="test")
    assert retire_unknown_steer(engine, unknown, lost_runtime=True)
    if role == "owner":
        assert call(sender, "DELETE", f"/api/sessions/ses_main/queue/{key}").get_json() == {"removed": False}
    else:
        assert call(signed_client(installed_state, "viewer"), "DELETE", path).status_code == 403
        assert call(sender, "GET", base + "/turn-state").get_json()["pending_input_count"] == 0
    queued = call(sender, "GET", base + "/queue").get_json()["queued"]
    item, = queued
    assert item["id"] == key and item["state"] == "retired" and item["unconfirmed"] is True
    assert item["metadata"]["client_message_id"] == "lost-receipt" and "resource_user_context" not in item["metadata"]
    bootstrap = call(sender, "GET", base + "/bootstrap").get_json()
    assert bootstrap["queued"] == queued and bootstrap["turn_state"]["pending_input_count"] == 0
    assert call(sender, "POST", base + "/messages", json=message).status_code == 409
    published = []
    monkeypatch.setattr(broker, "publish", lambda event, payload: published.append((event, payload)))
    # Its words may have arrived: they are not given back, and the row stays until he dismisses it.
    assert call(sender, "DELETE", path + "?recall=1").get_json() == {"removed": False}
    assert call(sender, "DELETE", path).get_json() == {"removed": True}
    assert call(sender, "DELETE", path).get_json() == {"removed": False}
    assert published == [("queue.updated", {"session_id": "ses_visible"})]
    assert call(sender, "GET", base + "/queue").get_json()["queued"] == []
    assert call(sender, "POST", base + "/messages", json=message).status_code == 409
    dispatch.assert_awaited_once()
    with engine.connect() as conn:
        saved = deliveries.get_delivery(conn, key)
        assert saved["state"] == "retired" and saved["snapshot_json"] == unknown["snapshot_json"]
        assert saved["version"] == item["version"] + 1


@pytest.mark.parametrize("path", ["session", "bots", "authority"])
def test_wait_view_failure_preserves_bot_access_checks(installed_state, monkeypatch, caplog, path):
    from storage import message_deliveries, quota_waits

    sid = "ses_visible"
    dispatch = AsyncMock(return_value={"status_code": 202, "body": {}})
    monkeypatch.setattr(internal_client, "dispatch_async", dispatch)
    client = signed_client(installed_state, "member")
    assert call(client, "POST", f"/api/sessions/{sid}/messages", json={"text": "hello"}).status_code == 202
    with create_sqlite_engine().begin() as conn:
        row = message_deliveries.get_delivery(conn, dispatch.await_args.args[0]["user_message_id"])

    def fail(*args, **kwargs):
        raise RuntimeError("private view failure")

    monkeypatch.setattr(quota_waits, "pending_heads", fail)
    if path == "authority":
        with create_sqlite_engine().connect() as conn:
            assert _bot_denial(conn, row) is None
            monkeypatch.setattr(remote_access, "_browser_session_is_revoked", lambda *_args, **_kwargs: True)
            assert _bot_denial(conn, row) == "remote_chat_access_forbidden"
    else:
        response = call(client, "GET", "/api/bots" if path == "bots" else f"/api/sessions/{sid}")
        assert response.status_code == 200
        payload = response.get_json()
        if path == "bots":
            payload = next(item for item in payload["bots"] if item["session_id"] == sid)
        assert "waiting_for_quota" not in payload
    assert "Quota wait view unavailable" in caplog.text and "private view failure" not in caplog.text


def _paired_config(config, kind="personal", *, bootstrap=True):
    cloud = config.remote_access.vibe_cloud
    cloud.instance_secret, cloud.backend_url, cloud.instance_kind = "instance-secret", "https://backend.test", kind
    config.save()
    config = remote_access.V2Config.load()
    if bootstrap:
        assert remote_access.binding_is_ready(config)
    remote_access._replace_authorization_revision(config, 41)
    return config


def _assert_member_continuation_survives_refresh(config, delivery):
    from storage import message_deliveries as store

    captured = store.delivery_payload(delivery)["metadata"]["resource_user_context"]
    assert captured["vibe_instance_authorization_revision"] == 41
    assert store.web_bot_conversation_identity(delivery)
    with create_sqlite_engine().begin() as conn:
        assert conn.exec_driver_sql("UPDATE remote_access_authorizations SET claims_json="
                                    "json_set(claims_json,'$.vibe_instance_authorization_revision',42) WHERE subject=?",
                                    ("member",)).rowcount == 1
    remote_access._replace_authorization_revision(config, 42)
    with create_sqlite_engine().connect() as conn:
        assert _bot_denial(conn, delivery) is None


def test_quota_owner_keeps_only_the_original_shared_bot_access(installed_state, monkeypatch):
    from storage import message_deliveries as store, quota_continuations as quota
    from tests.test_quota_continuation import _evidence

    sid = "ses_visible"
    dispatch = AsyncMock(return_value={"status_code": 202, "body": {}})
    monkeypatch.setattr(internal_client, "dispatch_async", dispatch)
    installed_state = _paired_config(installed_state)
    client = signed_client(installed_state, "member")
    assert call(client, "POST", f"/api/sessions/{sid}/messages", json={"text": "member request"}).status_code == 202
    with create_sqlite_engine().begin() as conn:
        row = store.get_delivery(conn, dispatch.await_args.args[0]["user_message_id"])
        identity = store.web_bot_conversation_identity(row)
        assert identity and _bot_denial(conn, row) is None
        store.claim_start_batch(conn, turn_id="cut", session_id=sid, backend="vibey", deliveries=[row], dispatch_text=row["dispatch_text"])
        store.bind_native_start(conn, "cut", expected_version=store.get_turn(conn, "cut")["version"],
                                runtime_key="test", runtime_turn_id="cut", native_turn_id="cut")
        store.materialize_start_acceptance(conn, turn_id="cut", evidence={})
        store.terminalize_turn(conn, "cut", outcome="failed", settled_by="terminal_result", evidence_kind="terminal_result",
                               evidence=_evidence(backend="vibey"))
        owner = quota.pending(conn, sid)
        assert owner and _bot_denial(conn, owner) is None
        assert store.web_bot_conversation_identity(owner) == identity
        assert store.web_bot_conversation_identity({**owner, **store.delivery_payload(owner), "author_name": "scheduled"}) is None
        history = json.loads(owner["delivery_history_json"])
        for entry in history["events"]:
            if entry.get("kind") == "quota_continuation":
                entry["web_bot_input"] = 1  # truthy, but not the server's boolean
        assert store.web_bot_conversation_identity({**owner, "delivery_history_json": json.dumps(history)}) is None
        assert store.web_bot_conversation_identity({**owner, "delivery_history_json": "{}"}) is None
    async def no_live():
        return {"body": {"agents": []}}

    monkeypatch.setattr(internal_client, "list_running_agents", no_live)
    # A roster is a separate read from the chat. Neither may borrow a different
    # member's quota wait just because both can talk to the same Bot.
    for reader, visible in ((client, True), (signed_client(installed_state, "owner"), True),
                            (signed_client(installed_state, "viewer"), False)):
        session = call(reader, "GET", f"/api/sessions/{sid}").get_json()
        bots = call(reader, "GET", "/api/bots").get_json()["bots"]
        bot = next(item for item in bots if item["session_id"] == sid)
        card = call(reader, "GET", "/api/bots/visible/card").get_json()["card"]
        for item in (bot, card):
            assert item["last_turn_failed"] is False and item["last_turn_error"] is None
        for payload in (session, bot):
            assert (payload.get("agent_status") == "waiting_for_quota") is visible
            assert ("waiting_for_quota" in payload) is visible
            if visible:
                assert set(payload["waiting_for_quota"]) == {"source", "since"}
    _assert_member_continuation_survives_refresh(installed_state, owner)
    assert quota.cancel_queued(create_sqlite_engine(), sid)
    roster = call(signed_client(installed_state, "viewer"), "GET", "/api/bots").get_json()["bots"]
    assert next(item for item in roster if item["session_id"] == sid)["last_turn_failed"] is True
    with create_sqlite_engine().connect() as conn:
        monkeypatch.setattr(remote_access, "_browser_session_is_revoked", lambda *_args, **_kwargs: True)
        assert _bot_denial(conn, owner) == "remote_chat_access_forbidden"


@pytest.mark.parametrize("reason", ["legacy_scoped", "revoked", "removed", "record_revoked", "downgraded", "expired", "legacy_editor"])
def test_deferred_bot_delivery_rechecks_live_authority(installed_state, monkeypatch, reason):
    from storage import message_deliveries

    dispatch = AsyncMock(return_value={"status_code": 202, "body": {}})
    monkeypatch.setattr(internal_client, "dispatch_async", dispatch)
    client = signed_client(installed_state, "member")
    assert call(client, "POST", "/api/sessions/ses_visible/messages", json={"text": "before access change"}).status_code == 202
    with create_sqlite_engine().connect() as conn:
        delivery = message_deliveries.get_delivery(conn, dispatch.await_args.args[0]["user_message_id"])
        assert _bot_denial(conn, delivery) is None
    if reason == "removed":
        with BotService() as service:
            service.remove_bot("visible")
    elif reason == "revoked":
        monkeypatch.setattr(remote_access, "_browser_session_is_revoked", lambda *_args, **_kwargs: True)
    elif reason in {"expired", "legacy_scoped"}:
        snapshot = json.loads(delivery["snapshot_json"])
        metadata = json.loads(snapshot["metadata_json"])
        identity = metadata["resource_user_context"][message_deliveries.WEB_BOT_CONVERSATION]
        if reason == "expired":
            identity["exp"] = 1
        else:
            del identity["authorization_ref"]
        delivery["snapshot_json"] = json.dumps({**snapshot, "metadata_json": json.dumps(metadata)})
    elif reason in {"record_revoked", "downgraded", "legacy_editor"}:
        from storage.models import remote_access_authorizations

        table = remote_access_authorizations
        with create_sqlite_engine().begin() as conn:
            subject = table.c.subject == "member"
            claims = json.loads(conn.execute(select(table.c.claims_json).where(subject)).scalar_one())
            claims["vibe_instance_role"] = "editor" if reason == "legacy_editor" else "viewer"
            values = (
                {"authorization_state": "revoked"} if reason == "record_revoked"
                else {"claims_json": json.dumps(claims)}
            )
            assert conn.execute(update(table).where(subject).values(**values)).rowcount == 1
    with create_sqlite_engine().connect() as conn:
        expected = None if reason in {"legacy_editor", "legacy_scoped"} else "remote_chat_access_forbidden"
        denial = _bot_denial(conn, delivery)
        assert denial == expected
        assert getattr(denial, "unsent_reason", None) == ("sender_access_lost" if reason in {"record_revoked", "downgraded"} else None)


@pytest.mark.parametrize("not_written", [True, False])
def test_bot_failure_retry_respects_unmaterialized_input_boundary(installed_state, monkeypatch, not_written):
    from storage import message_deliveries
    from tests.backend_failure_retry_helpers import seed_failed_notice

    session_id = "ses_visible"
    route = f"/api/sessions/{session_id}/messages"
    with create_sqlite_engine().begin() as conn:
        notice, _turn, inputs = seed_failed_notice(conn, session_id=session_id, backend="vibey", not_written=not_written)
        before = message_deliveries.get_delivery(conn, inputs[0]["id"])
    dispatch = AsyncMock(return_value={"status_code": 202, "body": {}})
    monkeypatch.setattr(internal_client, "dispatch_async", dispatch)
    installed_state = _paired_config(installed_state)
    member = signed_client(installed_state, "member")
    payload = {"retry_for": notice["id"]}
    assert call(signed_client(installed_state, "viewer"), "POST", route, json=payload).status_code == 403
    dispatch.assert_not_awaited()
    with create_sqlite_engine().connect() as conn:
        assert message_deliveries.get_delivery(conn, inputs[0]["id"]) == before
    response = call(member, "POST", route, json=payload)
    if not_written:  # What was never written runs again as it is: for the person who wrote it, not for who pressed.
        assert response.status_code == 202
        assert dispatch.await_args.args[0]["user_message_id"] == inputs[0]["id"]
        with create_sqlite_engine().connect() as conn:
            after = message_deliveries.get_delivery(conn, inputs[0]["id"])
        assert after["snapshot_json"] == before["snapshot_json"]
        return
    assert response.status_code == 202
    delivery_id = dispatch.await_args.args[0]["user_message_id"]
    assert call(member, "POST", route, json=payload).status_code == 202
    assert dispatch.await_args.args[0]["user_message_id"] == delivery_id
    with create_sqlite_engine().connect() as conn:
        delivery = message_deliveries.get_delivery(conn, delivery_id)
        assert message_deliveries.delivery_payload(delivery)["author"] == "harness"
        assert _bot_denial(conn, delivery) is None
        # Metadata alone cannot confer a browser grant on a Harness Delivery.
        without_binding = {**delivery, "delivery_history_json": "{}"}
        assert message_deliveries.web_bot_conversation_identity(without_binding) is None
    _assert_member_continuation_survives_refresh(installed_state, delivery)


def test_signed_owner_replays_materialized_bot_retry(installed_state, monkeypatch):
    """A Bot Retry whose first response was lost still resolves to the owner's accepted input."""
    import httpx

    from core import internal_server
    from storage import message_deliveries
    from tests.backend_failure_retry_helpers import seed_failed_notice
    from tests.test_internal_server import _bind_test_native_start, _build_controller_double

    session_id = "ses_visible"
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        notice, _, _ = seed_failed_notice(conn, session_id=session_id, backend="vibey")

    controller = _build_controller_double()
    app = internal_server.create_app(controller)
    manager = controller.session_turns
    starts = []

    async def accept_start(sid, context, text, *, logical_turn_id=None, **kwargs):
        starts.append(sid)
        _bind_test_native_start(engine, context)
        manager._terminalize_durable_turn(
            logical_turn_id, "completed", settled_by="terminal_result", evidence_kind="test_terminal",
        )

    async def dispatch(payload):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as internal:
            response = await internal.post("/internal/dispatch_async", json=payload)
        return {"status_code": response.status_code, "body": response.json()}

    manager._run = accept_start
    monkeypatch.setattr(internal_client, "dispatch_async", dispatch)
    owner = signed_client(installed_state, "owner")
    route = f"/api/sessions/{session_id}/messages"
    payload = {"retry_for": notice["id"]}
    first = call(owner, "POST", route, json=payload)
    assert first.status_code == 201, first.get_json()
    delivery_id = first.get_json()["id"]
    with engine.connect() as conn:
        accepted = message_deliveries.get_delivery(conn, delivery_id)
        assert accepted["state"] == "accepted" and accepted["snapshot_json"] is None
    replay = call(owner, "POST", route, json=payload)
    assert replay.status_code == 201, replay.get_json()
    assert replay.get_json()["id"] == delivery_id
    assert starts == [session_id]


def _bot_context(session_id):
    from modules.im import MessageContext

    return MessageContext(
        user_id="user", channel_id=session_id, platform="avibe",
        platform_specific={
            "workbench_session_id": session_id,
            "agent_session_id": session_id,
            "agent_session_target": {"id": session_id, "agent_backend": "vibey"},
        },
    )


@pytest.mark.parametrize("kind", ["personal", "organization"])
def test_web_bot_input_never_carries_a_lost_right(kind):
    from itertools import product
    from core.session_turns import _covers_web_bot_input

    def grant(role, source, org_role=None, groups=()):
        return AuthorizationContext(
            instance_role=role, instance_access_source=source, instance_kind=kind, is_remote=True,
            subject="person", email="person@example.com", instance_id="here",
            organization_id="org" if org_role else None, organization_member_id="me" if org_role else None,
            organization_role=org_role, group_ids=frozenset(groups),
        )

    grants = [grant("owner", "owner"), grant("owner", "email"), grant("member", "email"), grant("viewer", "email"),
              grant("owner", "organization_group", "owner", "gh"), grant("member", "organization_group", "admin", "gh"),
              grant("member", "organization_group", "member", "gh"), grant("member", "organization_group", "member", "g")]

    def rights(context):
        flags = {name for name, field in vars(AuthorizationContext).items()
                 if isinstance(field, property) and getattr(context, name)}
        roles = [None, "member", "admin", "owner"]
        return flags | {("group", g) for g in context.group_ids} | {
            ("org", role) for role in roles[:roles.index(context.organization_role) + 1]
        }

    for captured, current in product(grants, repeat=2):
        if captured.can_chat:
            assert _covers_web_bot_input(current, captured) == (rights(captured) <= rights(current)), (captured, current)


@pytest.mark.parametrize("path", ["start", "steer"])
@pytest.mark.parametrize(("role", "change", "allowed", "requests"), [
    ("member", "list", True, 1), ("owner", "list", True, 0),
    ("member", "project", True, 1), ("owner", "project", True, 0),
    ("member", "refreshed", True, 0), ("owner", "refreshed", True, 0),
    ("member", "offline_5h", True, 0), ("owner", "offline_5h", True, 0),
    ("member", "offline_7h", False, 0), ("owner", "offline_7h", True, 0),
    ("member", "changed_offline_5h", True, 1), ("owner", "changed_offline_5h", True, 0),
    ("member", "changed_offline_7h", False, 1), ("owner", "changed_offline_7h", True, 0),
    ("member", "raised", True, 1), ("member", "lowered", False, 1), ("member", "removed", False, 1),
    ("owner", "demoted", False, 0), ("owner", "delegated_demoted", False, 0),
    ("owner", "owner_source_lost", False, 0), ("owner", "owner_source_race", False, 0),
    ("member", "email_changed", False, 0), ("member", "email_case", True, 0),
    ("member", "org_group_lost", False, 0), ("member", "org_role_lowered", False, 0),
    ("member", "org_changed", False, 0), ("member", "org_member_changed", False, 0),
    ("member", "org_group_race", False, 0), ("member", "org_gained", True, 0),
    ("member", "org_version_only", True, 0), ("member", "org_role_race", False, 0),
    ("member", "email_race", False, 0), ("member", "kind_race", False, 0),
    ("member", "reclassified", False, 0), ("member", "legacy_reclassified_expired", False, 0),
    ("member", "signed_out", False, 0), ("owner", "signed_out", False, 0),
    ("member", "repaired", False, 0), ("owner", "repaired", False, 0),
    ("owner", "expired", False, 0), ("owner", "revoked", False, 0),
    ("member", "sign_out_during_refresh", False, 1), ("member", "withdrawn", False, 1),
    ("member", "stop", False, 1), ("member", "pairing_during_refresh", False, 1),
    ("member", "reset", False, 1),
])
def test_queued_bot_delivery_rechecks_revision_drift(installed_state, monkeypatch, tmp_path, path, role, change, allowed, requests):
    from core.session_turns import SessionTurnManager
    from storage import message_deliveries as store
    from storage.models import remote_access_authorizations as authorizations

    membership = dict(organization_id="org", organization_member_id="person", organization_role="admin",
                      group_ids=["first", "second"]) if change.startswith("org_") else {}
    config = _paired_config(installed_state, "organization" if membership else "personal")
    cloud = config.remote_access.vibe_cloud
    monkeypatch.setattr(remote_access, "_AUTHORIZATION_REFRESH_FAILURES", {})
    monkeypatch.setattr(remote_access, "_AUTHORIZATION_REFRESH_RESULTS", {})
    scheduled = Mock()
    monkeypatch.setattr(remote_access, "_schedule_authorization_refresh", scheduled)
    dispatch = AsyncMock(return_value={"status_code": 202, "body": {}})
    monkeypatch.setattr(internal_client, "dispatch_async", dispatch)
    sid = "ses_visible"
    client = signed_client(config, role, access_source="email" if change == "delegated_demoted" else None, **membership)
    assert call(client, "POST", f"/api/sessions/{sid}/messages", json={"text": "wait for me"}).status_code == 202
    key = dispatch.await_args.args[0]["user_message_id"]
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        row = store.get_delivery(conn, key)
        queued = store.cas_delivery(conn, key, expected_version=row["version"], expected_states=("reserved",),
                                    values={"state": "queued"})
        identity = store.web_bot_conversation_identity(queued)
        # A different request may already have refreshed this person's row.
        changes = {
            "refreshed": {}, "email_changed": {}, "email_case": {}, "owner_source_race": {}, "org_group_race": {},
            "org_role_race": {}, "email_race": {}, "kind_race": {},
            "demoted": {"vibe_instance_role": "member", "vibe_instance_access_source": "email"},
            "delegated_demoted": {"vibe_instance_role": "member"},
            "owner_source_lost": {"vibe_instance_access_source": "email"},
            "org_group_lost": {"vibe_group_ids": ["first"]},
            "org_role_lowered": {"vibe_organization_role": "member"},
            "org_changed": {"vibe_organization_id": "other"},
            "org_member_changed": {"vibe_organization_member_id": "other"},
            "org_gained": {"vibe_group_ids": ["second", "first", "new"], "vibe_organization_role": "owner"},
            "org_version_only": {"vibe_membership_version": "2"},
        }
        if change in changes:
            record = conn.execute(select(authorizations).where(authorizations.c.subject == role)).one()
            claims = json.loads(record.claims_json)
            claims.update(changes[change], vibe_instance_authorization_revision=42)
            email = {"email_changed": "other@example.com", "email_case": record.email.upper()}.get(change, record.email)
            conn.execute(update(authorizations).where(authorizations.c.id == record.id).values(
                claims_json=json.dumps(claims), email=email,
            ))
        if change == "revoked":
            conn.execute(update(authorizations).where(authorizations.c.subject == role).values(authorization_state="revoked"))
        if change == "project":
            from storage import projects_service, project_access_service

            project = projects_service.create_project(conn, str(tmp_path), display_name="Another Project")
            applied = project_access_service.apply_project_access_intent(
                conn, {"project_id": project["id"], "revision": 1, "mode": "restricted", "bindings": []},
            )
            assert applied.changed
    if "reclassified" in change:
        if change == "legacy_reclassified_expired":
            # An older kindless snapshot can restore under the new pairing, but
            # the original Personal sign-in cannot exceed the Organization TTL.
            snapshot = json.loads(queued["snapshot_json"])
            metadata = json.loads(snapshot["metadata_json"])
            del metadata["resource_user_context"]["vibe_instance_kind"]
            snapshot["metadata_json"] = json.dumps(metadata)
            with engine.begin() as conn:
                queued = store.cas_delivery(conn, key, expected_version=queued["version"], expected_states=("queued",),
                                            values={"snapshot_json": json.dumps(snapshot)})
            later = identity["iat"] + remote_access.ORGANIZATION_SESSION_TTL_SECONDS
            assert later < identity["exp"]
            monkeypatch.setattr(remote_access.time, "time", lambda: later)
        config.remote_access.vibe_cloud.instance_kind = "organization"
        config.save()
        remote_access._transition_instance_binding(instance_id=cloud.instance_id, instance_kind="organization")
    if "offline" in change or change == "expired":
        later = identity["exp"] if change == "expired" else time.time() + (5 if change.endswith("5h") else 7) * 3600
        monkeypatch.setattr(remote_access.time, "time", lambda: later)
    if not change.startswith("offline") and change != "revoked":
        remote_access._replace_authorization_revision(config, 42)
    if change == "signed_out":
        assert remote_access.revoke_browser_session(identity)
    if change == "repaired":
        config.remote_access.vibe_cloud.session_secret = "different-session-secret"
        config.save()

    def backend(config, method, endpoint, payload, **kwargs):
        if "offline" in change:
            raise remote_access.BackendRequestError(503, {})
        if change == "removed":
            raise remote_access.BackendRequestError(403, {"error": "access_denied"})
        return {
            **payload, "instance_kind": "personal", "vibe_instance_id": cloud.instance_id,
            "vibe_instance_authorization_revision": 42, "vibe_instance_access_source": "email",
            "vibe_instance_role": {"raised": "owner", "lowered": "viewer"}.get(change, role),
        }

    # A separate connection must be able to become the writer even while the
    # resolver is running. Keep the observation outside its exception handler.
    resolver = remote_access.resolve_current_authorization
    writer_checks = []
    loop_thread = threading.get_ident()

    def resolve(*args, **kwargs):
        with engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA busy_timeout=0")
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            writer_checks.append(threading.get_ident() != loop_thread)
        answer = resolver(*args, **kwargs)
        if change.endswith("_race"):
            claims.update({
                "owner_source_race": changes["owner_source_lost"], "org_group_race": changes["org_group_lost"],
                "org_role_race": changes["org_role_lowered"], "kind_race": {"vibe_instance_kind": "organization"},
                "email_race": {},
            }[change])
            with engine.begin() as conn:
                conn.execute(update(authorizations).where(authorizations.c.id == record.id).values(
                    claims_json=json.dumps(claims), email="other@example.com" if change == "email_race" else record.email,
                ))
        if change == "sign_out_during_refresh":
            assert remote_access.revoke_browser_session(identity)
        if change == "pairing_during_refresh":
            config.remote_access.vibe_cloud.session_secret = "different-session-secret"
            config.save()
        if change == "reset":
            # Reset owns the queue until it finishes joining the in-flight dispatch.
            manager._resetting_conversations.add(sid)
        if change == "stop":
            with engine.begin() as conn:
                turn = store.get_turn(conn, turn_id)
                assert store.cas_turn(
                    conn, turn_id, expected_version=turn["version"], expected_states=(turn["state"],),
                    values={"control_mode": "stop_only", "control_state": "pending" if path == "start" else "interrupting",
                            "control_attempt_id": store.new_attempt_id(), "control_receipt_json": '{"origin":"person_stop"}'},
                )
        if change == "withdrawn":
            with engine.begin() as conn:
                pending = store.get_delivery(conn, key)
                assert store.record_definitive_attempt(
                    conn, key, expected_version=pending["version"], expected_states=(pending["state"],),
                    outcome="canceled", next_state="retired", unsent=True,
                )
        return answer

    monkeypatch.setattr(remote_access, "resolve_current_authorization", resolve)
    issuer = Mock(side_effect=backend)
    monkeypatch.setattr(remote_access, "_device_json_request", issuer)
    manager = SessionTurnManager(build_context=_bot_context)
    turn_id = store.new_turn_id()
    native = _dispatch_bot_input(monkeypatch, manager, engine, path, queued, turn_id)

    assert native.await_count == int(allowed)
    rejected_locally = {"signed_out", "repaired", "email_changed", "expired", "reclassified", "legacy_reclassified_expired"}
    assert writer_checks == ([] if change in rejected_locally else [True])
    assert issuer.call_count == requests
    if requests:
        assert issuer.call_args.args[1:] == ("POST", "authorization-context", {"sub": role, "email": f"{role}@example.com"})
    if role == "owner" and change.startswith("changed_offline"):
        scheduled.assert_called_once()
    with engine.connect() as conn:
        saved = store.get_delivery(conn, key)
        if path == "steer":
            assert store.active_turn(conn, sid)["id"] == turn_id
        if change == "reset":
            assert saved["state"] == ("claimed" if path == "start" else "queued")
        elif change == "stop" and path == "steer":
            assert saved["state"] == "queued" and saved["snapshot_json"] == queued["snapshot_json"]
            assert store.last_history_event(saved)["outcome"] == "not_active"
        elif not allowed:
            assert saved["state"] == "retired" and saved["snapshot_json"] == queued["snapshot_json"]
            event = store.last_history_event(saved)
            assert event["web_unsent"] is True
            if change == "withdrawn":
                assert event["outcome"] == "canceled" and event["receipt"] == {}
            elif change == "stop":
                assert event["outcome"] == "canceled" and event["receipt"]["kind"] == "user_stop_before_native_write"
            else:
                assert event["outcome"] == ("invalid_input" if path == "start" else "refused")
            expected_unsent = "sender_access_lost" if change in {"removed", "lowered", "revoked"} else None
            assert event.get("unsent_reason") == expected_unsent
            item = next(item for item in store.list_queued(conn, sid, include_steering=True) if item["id"] == key)
            assert item["unsent"] and item["unconfirmed"] and item["text"] == "wait for me"
            assert item.get("unsent_reason") == expected_unsent
        elif change in {"raised", "org_gained"}:
            authority = store.execution_delivery_payload(conn, saved)["metadata"]["resource_user_context"]
            assert authority["vibe_instance_role"] == "member"
            if membership:
                assert authority["vibe_organization_role"] == "admin"
                assert authority["vibe_group_ids"] == ["first", "second"]


def _dispatch_bot_input(monkeypatch, manager, engine, path, queued, turn_id):
    from core.services.agent_steering import SteerOutcome, result
    from storage import message_deliveries as store

    monkeypatch.setattr(manager, "_sqlite_engine", lambda: engine)
    native = AsyncMock(return_value=result(SteerOutcome.ACCEPTED))
    sid, attempt = queued["session_id"], store.new_attempt_id()
    with engine.begin() as conn:
        if path == "start":
            store.claim_start_batch(conn, turn_id=turn_id, session_id=sid, backend="vibey", deliveries=[queued],
                                    dispatch_text=queued["dispatch_text"])
        else:
            initial = store.enqueue_queued(conn, scope_id=None, session_id=sid, text="active")
            store.insert_turn(conn, turn_id=turn_id, session_id=sid, initial_delivery_id=initial["id"],
                              state="active", backend="vibey")
            claimed = store.open_steer_attempt_batch(conn, deliveries=[queued], turn_id=turn_id, attempt_id=attempt,
                                                    expected_native_turn_id="native-1")
    if path == "start":
        monkeypatch.setattr(manager, "_run", native)
        asyncio.run(manager._start_persisted_turn(turn_id))
    else:
        monkeypatch.setattr(manager, "_steer", native)
        asyncio.run(manager._dispatch_steer_batch(
            "vibey", claimed, logical_turn_id=turn_id, native_turn_id="native-1", attempt_id=attempt, context=None,
        ))
    return native


@pytest.mark.parametrize("path", ["start", "steer"])
@pytest.mark.parametrize("room", ["main", "topic"])
@pytest.mark.parametrize("change", ["bootstrap", "stale", "offline", "sign_out", "revoke", "viewer",
                                    "pair", "pair_at_bootstrap", "generation", "kind", "subject", "replaced",
                                    "guest_offline", "guest_ok"])
def test_legacy_bot_sign_in_at_dispatch(installed_state, monkeypatch, room, path, change):
    from core.session_turns import SessionTurnManager
    from storage import message_deliveries as store, remote_access_authorization_service as auth
    from storage.models import remote_access_authorizations as rows
    from tests.two_rooms import open_topic

    config = _paired_config(installed_state, bootstrap=False)
    cloud = config.remote_access.vibe_cloud
    guest = change.startswith("guest_")
    role = "member" if guest else "owner"
    engine = create_sqlite_engine()
    dispatch_thread = threading.get_ident()
    workers = []
    called = threading.Event()
    if change == "generation":
        # Only the binding changes, not even the second of the row's last write.
        now = time.time()
        monkeypatch.setattr(time, "time", lambda: now)

    def backend(_config, method, suffix, payload, *, timeout):
        if guest:
            with engine.connect() as conn:
                conn.exec_driver_sql("PRAGMA busy_timeout=0")
                conn.exec_driver_sql("BEGIN IMMEDIATE")
        workers.append(threading.current_thread())
        called.set()
        if change == "guest_ok":
            return {**payload, "instance_kind": "personal", "vibe_instance_id": cloud.instance_id,
                    "vibe_instance_authorization_revision": 41, "vibe_instance_role": "member",
                    "vibe_instance_access_source": "email"}
        raise remote_access.BackendRequestError(503, {})

    dispatch = AsyncMock(return_value={"status_code": 202, "body": {}})
    monkeypatch.setattr(internal_client, "dispatch_async", dispatch)
    monkeypatch.setattr(remote_access, "_AUTHORIZATION_REFRESH_FAILURES", {})
    monkeypatch.setattr(remote_access, "_AUTHORIZATION_REFRESH_RESULTS", {})
    monkeypatch.setattr(remote_access, "_device_json_request", backend)
    # Web admission can already schedule a repair of the stale owner row. Don't let
    # that worker satisfy the dispatch check and leave the dispatch worker unjoined.
    schedule = remote_access._schedule_authorization_refresh
    scheduled = Mock()
    monkeypatch.setattr(remote_access, "_schedule_authorization_refresh", scheduled)
    client = signed_client(config, role)
    assert auth.load_instance_binding_state() is None
    if change not in {"bootstrap", "pair_at_bootstrap"} and not guest:
        # A previous version already invalidated this row on binding.
        assert auth.reconcile_instance_binding(instance_id=cloud.instance_id, instance_kind="personal")["ready"]
    address = "ses_visible" if room == "main" else open_topic("ses_visible")
    assert call(client, "POST", f"/api/sessions/{address}/messages", json={"text": "hello"}).status_code == 202
    key = dispatch.await_args.args[0]["user_message_id"]
    with engine.begin() as conn:
        row = store.get_delivery(conn, key)
        queued = store.cas_delivery(conn, key, expected_version=row["version"], expected_states=("reserved",),
                                    values={"state": "queued"})
        identity = store.web_bot_conversation_identity(queued)
        record = conn.execute(select(rows).where(rows.c.subject == role)).one()
    if change == "pair_at_bootstrap":
        # Queued by a release without the binding row. The pairing key changed
        # before upgrade, not the instance name, kind or scoped grant.
        from storage.models import state_meta
        with engine.begin() as conn:
            conn.execute(state_meta.delete().where(state_meta.c.key == auth.INSTANCE_BINDING_STATE_META_KEY))
        cloud.session_secret = "new-pairing-secret"
        config.save()
        assert remote_access.binding_is_ready(config)
        assert identity["_device_binding"] != remote_access.device_binding(config)
        with engine.connect() as conn:
            assert conn.execute(select(rows).where(rows.c.id == record.id)).one() == record
    elif guest:
        auth.invalidate_instance_binding_authorizations(instance_id=cloud.instance_id)
    elif change != "bootstrap":
        assert record.authorization_state == "stale"

    resolver = remote_access.resolve_current_authorization
    decisions = []

    def resolve(*args, **kwargs):
        answer = resolver(*args, **kwargs)
        if change == "sign_out":
            assert remote_access.revoke_browser_session(identity)
        elif change == "pair":
            before = auth.load_instance_binding_state()
            cloud.session_secret = "replacement-secret"
            config.save()
            assert before == auth.load_instance_binding_state()
        elif change == "generation":
            before = auth.current_instance_binding_generation()
            for kind in ("organization", "personal"):
                assert auth.reconcile_instance_binding(instance_id=cloud.instance_id, instance_kind=kind)["ready"]
            assert auth.current_instance_binding_generation() > before
            with engine.connect() as conn:
                assert conn.execute(select(rows).where(rows.c.id == record.id)).one() == record
        elif change in ("revoke", "viewer", "kind", "subject", "replaced"):
            claims = json.loads(record.claims_json)
            values = {
                "revoke": {"authorization_state": "revoked"}, "subject": {"subject": "someone-else"},
                "viewer": {"claims_json": json.dumps({**claims, "vibe_instance_role": "viewer"})},
                "kind": {"claims_json": json.dumps({**claims, "vibe_instance_kind": "organization"})},
                "replaced": {"id": "different-record"},
            }[change]
            with engine.begin() as conn:
                assert conn.execute(update(rows).where(rows.c.id == record.id).values(**values)).rowcount == 1
        decisions.append(answer.state)
        return answer

    monkeypatch.setattr(remote_access, "resolve_current_authorization", resolve)
    if change == "offline":
        scheduled.side_effect = schedule
    native = _dispatch_bot_input(monkeypatch, SessionTurnManager(build_context=_bot_context), engine, path, queued,
                                 store.new_turn_id())
    expected = "unavailable" if change == "guest_offline" else "current"
    assert decisions == ([] if change == "pair_at_bootstrap" else [expected])
    allowed = change in ("bootstrap", "stale", "offline", "guest_ok")
    assert native.await_count == int(allowed)
    if not allowed:
        with engine.connect() as conn:
            item = next(item for item in store.list_queued(conn, "ses_visible", include_steering=True) if item["id"] == key)
            assert item["text"] == "hello" and item["unsent"]
            if guest:
                assert not item.get("unsent_reason")
    if change == "offline":
        assert called.wait(timeout=3) and len(workers) == 1
        workers[0].join(timeout=3)
        assert not workers[0].is_alive()
    elif guest:
        assert len(workers) == 1 and workers[0].ident != dispatch_thread
    elif change == "stale":
        assert scheduled.called


def _finish_bot_start(engine, turn_id):
    from storage import message_deliveries as store

    with engine.begin() as conn:
        assert store.bind_native_start(conn, turn_id, expected_version=store.get_turn(conn, turn_id)["version"],
                                       runtime_key="test", runtime_turn_id=turn_id, native_turn_id=turn_id)
        accepted = store.materialize_start_acceptance(conn, turn_id=turn_id, evidence={})
        assert store.terminalize_turn(conn, turn_id, outcome="completed", settled_by="test", evidence_kind="test")["changed"]
        return [row["id"] for row in accepted]


@pytest.mark.parametrize("control", ["person_stop", "agent_stop", "replace"])
@pytest.mark.parametrize("mixed", [False, True])
def test_stop_before_bot_steer_returns_inputs_to_fifo(installed_state, monkeypatch, mixed, control):
    from core.services.agent_steering import SteerOutcome, result
    from core.session_turns import DeliveryRequest, SessionTurnManager
    from storage import message_deliveries as store

    dispatch = AsyncMock(return_value={"status_code": 202, "body": {}})
    monkeypatch.setattr(internal_client, "dispatch_async", dispatch)
    local = ui_server.app.test_client()
    base, sid = "http://127.0.0.1:5123", "ses_visible"
    route = f"/api/sessions/{sid}/messages"
    assert local.post(route, json={"text": "local"}, base_url=base, headers=csrf_headers(local, base_url=base),
                      environ_base={"REMOTE_ADDR": "127.0.0.1"}).status_code == 202
    if mixed:
        assert call(signed_client(installed_state, "member"), "POST", route, json={"text": "remote"}).status_code == 202
    engine = create_sqlite_engine()
    turn, attempt = store.new_turn_id(), store.new_attempt_id()
    with engine.begin() as conn:
        inputs = [store.get_delivery(conn, call.args[0]["user_message_id"]) for call in dispatch.await_args_list]
        assert store.web_bot_conversation_identity(inputs[0]) is None
        if mixed:
            assert store.web_bot_conversation_identity(inputs[1])
        initial = store.enqueue_queued(conn, scope_id=None, session_id=sid, text="active")
        store.claim_start_batch(conn, turn_id=turn, session_id=sid, backend="vibey", deliveries=[initial],
                                dispatch_text="active")
        assert store.bind_native_start(conn, turn, expected_version=store.get_turn(conn, turn)["version"],
                                       runtime_key="test", runtime_turn_id=turn, native_turn_id="native-1")
        assert store.materialize_start_acceptance(conn, turn_id=turn, evidence={})
        claimed = store.open_steer_attempt_batch(conn, deliveries=inputs, turn_id=turn, attempt_id=attempt,
                                                expected_native_turn_id="native-1")
    manager = SessionTurnManager(build_context=_bot_context)
    # Local-only batches reach the native target check, as on an ordinary Session.
    native = AsyncMock(return_value=result(SteerOutcome.NOT_ACTIVE))
    monkeypatch.setattr(manager, "_steer", native)
    monkeypatch.setattr(manager, "_interrupt_durable_turn", AsyncMock(return_value={"state": "interrupt_waiting"}))
    starts = AsyncMock()
    monkeypatch.setattr(manager, "_run", starts)
    resolve = Mock(wraps=remote_access.resolve_current_authorization)
    monkeypatch.setattr(remote_access, "resolve_current_authorization", resolve)

    async def exercise():
        await manager.deliver(DeliveryRequest(session_id=sid, priority="p0", person_stop=control == "person_stop",
                                              content="instead" if control == "replace" else None))
        await manager._dispatch_steer_batch(
            "vibey", claimed, logical_turn_id=turn, native_turn_id="native-1", attempt_id=attempt, context=None,
        )
        assert native.await_count == int(not mixed)
        with engine.connect() as conn:
            for row in inputs:
                saved = store.get_delivery(conn, row["id"])
                event = store.last_history_event(saved)
                assert saved["state"] == "queued" and saved["snapshot_json"] == row["snapshot_json"]
                assert not event.get("web_unsent") and event["outcome"] == "not_active"
        terminal = await manager._terminalize_durable_turn_async(
            turn, "canceled", settled_by="stopped", evidence_kind="test",
        )
        if control == "replace":
            successor = terminal["successor_turn_id"]
            await manager._start_persisted_turn(successor)
            assert starts.await_args.args[2] == "instead"
            _finish_bot_start(engine, successor)
        resolve.reset_mock()
        accepted = []
        for _ in inputs:
            with engine.connect() as conn:
                current = store.active_turn(conn, sid)
            if current:
                assert await manager._start_persisted_turn(current["id"])
            elif not await manager.drain_delivery_queue(sid):
                break
            accepted.extend(_finish_bot_start(engine, starts.await_args.kwargs["logical_turn_id"]))
        assert accepted == [row["id"] for row in inputs]
        assert resolve.call_count == int(mixed)
        assert not await manager.drain_delivery_queue(sid)

    asyncio.run(exercise())


def test_replaced_bot_start_replays_opening_message_after_successor(installed_state, monkeypatch):
    from core.session_turns import DeliveryRequest, SessionTurnManager
    from storage import message_deliveries as store

    dispatch = AsyncMock(return_value={"status_code": 202, "body": {}})
    monkeypatch.setattr(internal_client, "dispatch_async", dispatch)
    sid = "ses_visible"
    client = signed_client(installed_state, "member")
    assert call(client, "POST", f"/api/sessions/{sid}/messages", json={"text": "first"}).status_code == 202
    key = dispatch.await_args.args[0]["user_message_id"]
    engine = create_sqlite_engine()
    turn = store.new_turn_id()
    with engine.begin() as conn:
        row = store.get_delivery(conn, key)
        store.claim_start_batch(conn, turn_id=turn, session_id=sid, backend="vibey", deliveries=[row],
                                dispatch_text=row["dispatch_text"])
    manager = SessionTurnManager(build_context=_bot_context)
    starts = AsyncMock()
    monkeypatch.setattr(manager, "_run", starts)

    async def exercise():
        await manager.deliver(DeliveryRequest(session_id=sid, priority="p0", content="instead"))
        await manager._start_persisted_turn(turn)
        with engine.connect() as conn:
            saved = store.get_delivery(conn, key)
            assert saved["state"] == "queued" and saved["snapshot_json"] == row["snapshot_json"]
        starts.assert_awaited_once()
        assert starts.await_args.args[2] == "instead"
        _finish_bot_start(engine, starts.await_args.kwargs["logical_turn_id"])
        assert await manager.drain_delivery_queue(sid)
        assert [entry.args[2] for entry in starts.await_args_list] == ["instead", "first"]
        assert _finish_bot_start(engine, starts.await_args.kwargs["logical_turn_id"]) == [key]
        assert not await manager.drain_delivery_queue(sid)

    asyncio.run(exercise())


def _stop_in_bot_start_window(config, monkeypatch, *, queued, button=False, lifecycle=False):
    from core.runtime_recovery import SessionDeliveryRecoveryHandler
    from core.session_turns import DeliveryRequest, SessionTurnManager
    from storage import message_deliveries as store

    sid = "ses_visible"
    dispatch = AsyncMock(return_value={"status_code": 202, "body": {}})
    monkeypatch.setattr(internal_client, "dispatch_async", dispatch)
    owner = signed_client(config, "owner")
    assert call(owner, "POST", f"/api/sessions/{sid}/messages", json={"text": "first"}).status_code == 202
    key = dispatch.await_args.args[0]["user_message_id"]
    engine = create_sqlite_engine()
    turn_id = store.new_turn_id()
    with engine.begin() as conn:
        first = store.get_delivery(conn, key)
        store.claim_start_batch(conn, turn_id=turn_id, session_id=sid, backend="vibey", deliveries=[first],
                                dispatch_text=first["dispatch_text"])
        if queued:
            following = store.enqueue_queued(conn, scope_id=None, session_id=sid, text="next")

    manager = SessionTurnManager(build_context=_bot_context)
    starts = AsyncMock()
    monkeypatch.setattr(manager, "_run", starts)
    off_loop = manager._run_off_loop
    after_stop = None

    def read_turn():
        with engine.connect() as conn:
            return store.get_turn(conn, turn_id)

    async def stop_after_validation(operation):
        nonlocal after_stop
        checked = await off_loop(operation)
        if getattr(operation, "__name__", None) != "validate_start" or checked[0]["id"] != turn_id:
            return checked
        # Validation has released the writer, but the launch has not reread the Turn.
        monkeypatch.setattr(manager, "_run_off_loop", off_loop)
        assert checked[0]["control_state"] is None
        if button:
            writes = Mock(wraps=store.cas_turn)
            with monkeypatch.context() as patch:
                patch.setattr(store, "cas_turn", writes)
                result = await manager.cancel(sid, person_stop=True)
            assert result["ok"]
            assert not any(c.kwargs["values"].get("control_state") == "pending" for c in writes.call_args_list)
            after_stop = read_turn()
            assert after_stop["state"] == "terminal" and after_stop["terminal_evidence_kind"] == "runtime_gone"
            assert [c.args[2] for c in starts.await_args_list] == ["next"]
        else:
            # Exercise an admitted control, not the Stop button's direct cancellation.
            await manager.deliver(DeliveryRequest(session_id=sid, priority="p0", person_stop=True))
            if lifecycle:
                await manager.run_session_lifecycle(sid, AsyncMock())
            after_stop = read_turn()
            assert (after_stop["state"], after_stop["control_state"]) == ("starting", "pending")
        return checked

    monkeypatch.setattr(manager, "_run_off_loop", stop_after_validation)

    async def exercise():
        assert not await manager._start_persisted_turn(turn_id)
        assert read_turn() == after_stop
        lane = SessionDeliveryRecoveryHandler(manager)
        if not button:
            starts.assert_not_awaited()
            # A replacement of a starting Turn would stall: the scan keeps one row per
            # Session and prefers the waiting successor. No producer requests replacement
            # today; fix the scan before adding one.
            [item], _ = lane.scan(limit=10, occupied=frozenset())
            assert not item.cursor_only and item.observation.turn_id == turn_id
            assert item.observation.start_attempt_id == after_stop["start_attempt_id"]
            await lane.process(item)
            settled = read_turn()
            assert settled["control_state"] == "settled"
            assert not await lane.process(item)
        else:
            settled = after_stop
        assert settled["state"] == "terminal" and settled["terminal_outcome"] == "not_written"
        assert settled["settled_by"] == "stopped"
        if queued:
            starts.assert_awaited_once()
            assert starts.await_args.args[2] == "next"
            assert _finish_bot_start(engine, starts.await_args.kwargs["logical_turn_id"]) == [following["id"]]
        else:
            starts.assert_not_awaited()
        assert not lane.scan(limit=10, occupied=frozenset())[0]
        assert read_turn() == settled

    asyncio.run(exercise())
    with engine.connect() as conn:
        saved = store.get_delivery(conn, key)
        assert saved["state"] == "retired" and saved["snapshot_json"] == first["snapshot_json"]
        assert store.last_history_event(saved)["web_unsent"]


@pytest.mark.parametrize("case", ["stop", "queued", "lifecycle"])
def test_delivery_lane_keeps_stopped_opening_unsent_without_restart(installed_state, monkeypatch, case):
    _stop_in_bot_start_window(installed_state, monkeypatch, queued=case == "queued", lifecycle=case == "lifecycle")


def test_stop_button_keeps_opening_unsent_and_starts_next_message_once(installed_state, monkeypatch):
    _stop_in_bot_start_window(installed_state, monkeypatch, queued=True, button=True)


@pytest.mark.parametrize("restart", [False, True])
def test_bot_authorization_does_not_block_another_session_delivery(installed_state, monkeypatch, restart):
    from core.session_turns import DeliveryRequest, SessionTurnManager

    dispatch = AsyncMock(return_value={"status_code": 202, "body": {}})
    monkeypatch.setattr(internal_client, "dispatch_async", dispatch)
    member = signed_client(installed_state, "member")
    assert call(member, "POST", "/api/sessions/ses_visible/messages", json={"text": "shared"}).status_code == 202
    delivery_id = dispatch.await_args.args[0]["user_message_id"]

    manager = SessionTurnManager(build_context=_bot_context)
    native_start = AsyncMock()
    monkeypatch.setattr(manager, "_run", native_start)

    async def exercise():
        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()
        resolver_entered = asyncio.Event()
        writer_released = threading.Event()
        writer_waits: list[bool] = []

        resolver = remote_access.resolve_current_authorization

        def resolve(*args, **kwargs):
            loop.call_soon_threadsafe(resolver_entered.set)
            # Do not hang the test if a regression invokes the resolver on the loop.
            assert threading.get_ident() != loop_thread
            writer_waits.append(writer_released.wait(timeout=5))
            return resolver(*args, **kwargs) if restart else remote_access.AuthorizationResolution("revoked")

        monkeypatch.setattr(remote_access, "resolve_current_authorization", resolve)
        shared = asyncio.create_task(manager.deliver(DeliveryRequest(
            session_id="ses_visible", priority="p1", content="shared", delivery_id=delivery_id,
        )))
        try:
            await asyncio.wait_for(resolver_entered.wait(), timeout=3)
            await asyncio.wait_for(manager.deliver(DeliveryRequest(
                session_id="ses_main", priority="p3", content="unrelated local delivery",
            )), timeout=3)
            native_start.assert_awaited_once()
            assert native_start.await_args.args[0] == "ses_main"
            assert not shared.done()
            if restart:
                # A replacement controller reclaims this start while the old
                # authority read is still in flight. Only the new owner may write.
                monkeypatch.setattr(remote_access, "resolve_current_authorization", resolver)
                replacement = SessionTurnManager(build_context=_bot_context)
                replacement._run = AsyncMock()
                await replacement.recover_durable_delivery_state("ses_visible", service_restart=True)
                replacement._run.assert_awaited_once()
        finally:
            writer_released.set()
            await asyncio.wait_for(shared, timeout=3)
        # Neither a denial nor a stale successful answer may reach the Bot backend.
        assert writer_waits == [True]
        native_start.assert_awaited_once()

    asyncio.run(exercise())


@pytest.mark.parametrize("event", ["message.new", "message.updated"])
@pytest.mark.parametrize("role", ["viewer", "member", "owner"])
def test_shared_bot_stream_only_sends_transcript_rows(installed_state, event, role):
    context = AuthorizationContext(instance_role=role, is_remote=True, subject=role)
    for subtype in ("tool_call", "assistant", "future_private_type", None, "result", "user", "notify"):
        frame = json.dumps({"type": event, "data": {"session_id": "ses_visible", "type": subtype, "text": "fixture"}})
        visible = ui_server._workbench_event_visible_to_context(context, event, frame)
        assert visible == (role != "viewer" or subtype in {"result", "user", "notify"}), (subtype, event, role)


@pytest.mark.parametrize("setting", [True, False])
def test_remote_person_steer_into_an_ordinary_session_is_rechecked_only_when_the_setting_admitted_it(
    installed_state, monkeypatch, tmp_path, setting,
):
    """``ui.steer_session_messages``: a remote message the setting admitted as a steer is held to the
    authority its start would be, immediately before the native write. A queued message promoted by
    Send Now keeps the path it was admitted on, whatever the setting is by then."""
    from core.session_turns import SessionTurnManager
    from storage import message_deliveries, project_access_service
    from tests.test_ui_session_stream import _make_session

    installed_state.ui.steer_session_messages = setting
    installed_state.save()
    _scope_id, session_id = _make_session(tmp_path, agent_backend="codex")
    dispatch = AsyncMock(return_value={"status_code": 202, "body": {}})
    monkeypatch.setattr(internal_client, "dispatch_async", dispatch)
    owner = signed_client(installed_state, "owner")
    initial = call(owner, "POST", f"/api/sessions/{session_id}/messages", json={"text": "owner"})
    assert initial.status_code == 202, initial.get_json()
    member = signed_client(installed_state, "member")
    sent = call(member, "POST", f"/api/sessions/{session_id}/messages", json={"text": "member"})
    assert sent.status_code == 202, sent.get_json()
    initial_id = dispatch.await_args_list[0].args[0]["user_message_id"]
    steering_id = dispatch.await_args_list[1].args[0]["user_message_id"]
    engine = create_sqlite_engine()
    with engine.connect() as conn:
        row = message_deliveries.get_delivery(conn, steering_id)
        assert row["priority"] == ("p1" if setting else "p3")
        assert SessionTurnManager._remote_delivery_execution_denial(conn, row) is None
    turn_id = message_deliveries.new_turn_id()
    attempt_id = message_deliveries.new_attempt_id()
    with engine.begin() as conn:
        message_deliveries.insert_turn(
            conn, turn_id=turn_id, session_id=session_id, initial_delivery_id=initial_id,
            state="active", backend="codex",
        )
        claimed = message_deliveries.open_steer_attempt_batch(
            conn, deliveries=[message_deliveries.get_delivery(conn, steering_id)], turn_id=turn_id,
            attempt_id=attempt_id, expected_native_turn_id="native-1",
        )
    # The member can no longer chat in this Session between the send and the native write.
    monkeypatch.setattr(project_access_service, "can_chat_session", lambda *_args, **_kwargs: False)
    manager = SessionTurnManager()
    monkeypatch.setattr(manager, "_sqlite_engine", lambda: engine)
    native_write = AsyncMock(side_effect=RuntimeError("native write reached"))
    monkeypatch.setattr(manager, "_steer", native_write)
    result = asyncio.run(manager._dispatch_steer_batch(
        "codex", claimed, logical_turn_id=turn_id, native_turn_id="native-1", attempt_id=attempt_id, context=None,
    ))
    if setting:
        assert result.state == "retired"
        native_write.assert_not_awaited()
    else:
        native_write.assert_awaited_once()


@pytest.mark.parametrize("room_kind", ["main", "topic"])
def test_unsent_lost_access_reason_over_http_rooms_old_rows_and_resend(installed_state, monkeypatch, room_kind):
    from core.session_turns import SessionTurnManager
    from storage import message_deliveries as store
    from storage.models import remote_access_authorizations as authorizations
    from storage.rooms import shown_id
    from tests.two_rooms import open_topic

    config = _paired_config(installed_state, "personal")
    monkeypatch.setattr(remote_access, "_AUTHORIZATION_REFRESH_FAILURES", {})
    monkeypatch.setattr(remote_access, "_AUTHORIZATION_REFRESH_RESULTS", {})
    dispatch = AsyncMock(return_value={"status_code": 202, "body": {}})
    monkeypatch.setattr(internal_client, "dispatch_async", dispatch)
    room_id = "ses_visible" if room_kind == "main" else open_topic("ses_visible", title="Access room")

    def queue_as(sender):
        uploaded = call(sender, "POST", f"/api/sessions/{room_id}/attachments",
                        files={"file": ("notes.txt", b"keep this file", "text/plain")})
        assert uploaded.status_code == 201, uploaded.get_json()
        media = uploaded.get_json()
        payload = {"text": "keep my words and file", "content": {"attachments": [{"token": media["token"]}]}}
        assert call(sender, "POST", f"/api/sessions/{room_id}/messages", json=payload).status_code == 202
        key = dispatch.await_args.args[0]["user_message_id"]
        with engine.begin() as conn:
            row = store.get_delivery(conn, key)
            return store.cas_delivery(conn, key, expected_version=row["version"], expected_states=("reserved",),
                                      values={"state": "queued"}), media

    engine = create_sqlite_engine()
    manager = SessionTurnManager(build_context=_bot_context)
    monkeypatch.setattr(manager, "_sqlite_engine", lambda: engine)
    monkeypatch.setattr(manager, "_run", AsyncMock())

    # 1. Same message given up for lost access (403 access_denied) gets structured unsent_reason.
    lost_row, lost_media = queue_as(signed_client(config, "member"))
    remote_access._replace_authorization_revision(config, 42)
    monkeypatch.setattr(remote_access, "_device_json_request",
                        Mock(side_effect=remote_access.BackendRequestError(403, {"error": "access_denied"})))
    turn_lost = store.new_turn_id()
    with engine.begin() as conn:
        store.claim_start_batch(conn, turn_id=turn_lost, session_id="ses_visible", backend="vibey",
                                deliveries=[lost_row], dispatch_text=lost_row["dispatch_text"])
    asyncio.run(manager._start_persisted_turn(turn_lost))

    # 2. Same message given up for another reason (browser signed out) stays plain "Not sent" with no unsent_reason.
    other_row, other_media = queue_as(signed_client(config, "owner"))
    assert remote_access.revoke_browser_session(store.web_bot_conversation_identity(other_row))
    turn_other = store.new_turn_id()
    with engine.begin() as conn:
        store.claim_start_batch(conn, turn_id=turn_other, session_id="ses_visible", backend="vibey",
                                deliveries=[other_row], dispatch_text=other_row["dispatch_text"])
    asyncio.run(manager._start_persisted_turn(turn_other))

    # 3. Pre-PR persisted row with remote_chat_access_forbidden and no unsent_reason stays plain (never guessed).
    legacy_row, legacy_media = queue_as(signed_client(config, "owner"))
    with engine.begin() as conn:
        assert store.retire_not_written(conn, "ses_visible", legacy_row["id"], reason="remote_chat_access_forbidden")

    owner = signed_client(config, "owner")
    other_member = ui_server.app.test_client()
    other_member.set_cookie(
        remote_access.SESSION_COOKIE_NAME,
        remote_session_cookie(config, "other@example.com", "other-member", role="member", access_source="email"),
        domain="alex.avibe.bot",
    )
    viewer = signed_client(config, "viewer")

    for reader in (owner, other_member):
        queued = {row["id"]: row for row in call(reader, "GET", f"/api/sessions/{room_id}/queue").get_json()["queued"]}
        boot = {row["id"]: row for row in call(reader, "GET", f"/api/sessions/{room_id}/bootstrap").get_json()["queued"]}
        assert queued == boot
        lost_item = queued[shown_id(lost_row["id"])]
        assert lost_item["unsent"] is True and lost_item["unconfirmed"] is True
        assert lost_item["unsent_reason"] == "sender_access_lost"
        assert lost_item["text"] == "keep my words and file"
        assert [att["token"] for att in lost_item["content"]["attachments"]] == [lost_media["token"]]
        assert "resource_user_context" not in lost_item["metadata"]
        for plain_row, plain_media in ((other_row, other_media), (legacy_row, legacy_media)):
            plain_item = queued[shown_id(plain_row["id"])]
            assert plain_item["unsent"] is True and "unsent_reason" not in plain_item
            assert plain_item["text"] == "keep my words and file"
            assert [att["token"] for att in plain_item["content"]["attachments"]] == [plain_media["token"]]

    # Viewer cannot see unsent rows at all.
    assert call(viewer, "GET", f"/api/sessions/{room_id}/queue").status_code in {403, 404}
    if room_kind == "main":
        assert call(viewer, "GET", f"/api/sessions/{room_id}/bootstrap").get_json()["queued"] == []

    # Send again works with the kept words and attachment, then dismiss removes the unsent row.
    resent = call(owner, "POST", f"/api/sessions/{room_id}/messages", json={
        "text": "keep my words and file", "content": {"attachments": [{"token": lost_media["token"]}]},
    })
    assert resent.status_code == 202
    assert call(owner, "DELETE", f"/api/sessions/{room_id}/queue/{shown_id(lost_row['id'])}").get_json() == {"removed": True}
    after = {row["id"] for row in call(owner, "GET", f"/api/sessions/{room_id}/queue").get_json()["queued"]}
    assert shown_id(lost_row["id"]) not in after

    # Mid-flight DB flip between worker resolution and dispatch tx: revoked -> sender_access_lost, stale -> None.
    monkeypatch.setattr(remote_access, "_device_json_request", Mock(return_value={
        "sub": "other-member", "email": "other@example.com", "instance_kind": "personal",
        "vibe_instance_id": config.remote_access.vibe_cloud.instance_id,
        "vibe_instance_authorization_revision": 42, "vibe_instance_access_source": "email", "vibe_instance_role": "member",
    }))
    fresh_row, _ = queue_as(other_member)
    grant = SessionTurnManager._resolve_web_bot_delivery(fresh_row)
    assert grant and grant.resolution.current
    for state, expected in (("stale", None), ("revoked", "sender_access_lost")):
        with engine.begin() as conn:
            conn.execute(update(authorizations).where(authorizations.c.subject == "other-member").values(authorization_state=state))
        with engine.connect() as conn:
            denial = SessionTurnManager._remote_delivery_execution_denial(conn, fresh_row, web_bot_grant=grant)
            assert denial == "remote_chat_access_forbidden"
            assert getattr(denial, "unsent_reason", None) == expected


def test_project_session_lost_access_distinguishes_active_vs_archived_project(installed_state, monkeypatch, tmp_path):
    from core.session_turns import SessionTurnManager
    from storage import message_deliveries as store, project_access_service
    from storage.background_turn_runs import _pop_deferred_queue_updated_session_ids_from_connection
    from storage.models import scope_settings
    from tests.test_ui_session_stream import _make_session

    _scope_id, session_id = _make_session(tmp_path, agent_backend="codex")
    dispatch = AsyncMock(return_value={"status_code": 202, "body": {}})
    monkeypatch.setattr(internal_client, "dispatch_async", dispatch)
    member = signed_client(installed_state, "member")
    engine = create_sqlite_engine()
    manager = SessionTurnManager()
    monkeypatch.setattr(manager, "_sqlite_engine", lambda: engine)
    keys = []
    for label in ("active", "archived"):
        assert call(member, "POST", f"/api/sessions/{session_id}/messages", json={"text": f"proj-{label}"}).status_code == 202
        keys.append(dispatch.await_args.args[0]["user_message_id"])

    monkeypatch.setattr(project_access_service, "can_chat_session", lambda *_a, **_kw: False)
    for key, archived, expected_reason in ((keys[0], False, "sender_access_lost"), (keys[1], True, None)):
        with engine.begin() as conn:
            if archived:
                conn.execute(update(scope_settings).where(scope_settings.c.scope_id == _scope_id).values(enabled=0))
            row = store.get_delivery(conn, key)
            queued = store.cas_delivery(conn, key, expected_version=row["version"], expected_states=("reserved",), values={"state": "queued"})
            with manager._runtime_start_owner(session_id, "codex") as owner:
                assert manager._claim_start_batch(
                    conn, owner=owner, turn_id=store.new_turn_id(), session_id=session_id,
                    backend="codex", deliveries=[queued], dispatch_text=queued["dispatch_text"],
                ) is None
            assert session_id in _pop_deferred_queue_updated_session_ids_from_connection(conn)
            saved = store.get_delivery(conn, key)
            assert store.last_history_event(saved).get("unsent_reason") == expected_reason
            item = next(item for item in store.list_queued(conn, session_id, include_steering=True) if item["id"] == key)
            assert item["unsent"] is True and item.get("unsent_reason") == expected_reason
