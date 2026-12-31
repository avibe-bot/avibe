"""The Bots Web API (``docs/plans/bots.md`` "Web API (owner-only)")."""

from __future__ import annotations

import asyncio
import io
import json

import pytest

from storage.importer import ensure_sqlite_state
from tests.ui_server_test_helpers import csrf_headers
from vibe.ui_server import app


@pytest.fixture()
def client(monkeypatch, tmp_path):
    from core.vibe_agents import VibeAgentStore

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    store = VibeAgentStore()
    try:
        store.ensure_builtin_default_agents([])
    finally:
        store.close()
    return app.test_client()


def test_readers_see_the_roster_and_managers_change_it():
    from vibe.authorization import http_authorization_policy

    assert http_authorization_policy("GET", "/api/bots").minimum_role == "viewer"
    assert http_authorization_policy("GET", "/api/bots/cso/card").minimum_role == "viewer"
    assert http_authorization_policy("GET", "/api/bots/cso/avatar").minimum_role == "viewer"
    assert http_authorization_policy("GET", "/api/sessions/main").minimum_role == "member"
    for method, path in (
        ("POST", "/api/bots"),
        ("POST", "/api/bots/set"),
        ("POST", "/api/bots/from-chat"),
        ("POST", "/api/bots/handle-suggestion"),
        ("PATCH", "/api/bots/cso"),
        ("GET", "/api/bots/cso/remove-preview"),
        ("DELETE", "/api/bots/cso"),
        ("PUT", "/api/bots/cso/avatar"),
    ):
        assert http_authorization_policy(method, path).minimum_role == "member", (method, path)


def test_chat_and_agent_writes_share_settings_and_notify_both_readers(client, monkeypatch):
    from vibe import internal_client
    from vibe.sse_broker import broker

    monkeypatch.setattr(internal_client, "publish_event_sync", lambda *a, **kw: None)
    client.get("/api/bots")
    created = client.post("/api/bots", json={"display_name": "Other", "model": "other"}, headers=csrf_headers(client))
    other = created.get_json()["bot"]
    events = []
    monkeypatch.setattr(broker, "publish", lambda event, data: events.append((event, data)))

    def check(expected):
        assert [data["handle"] for event, data in events if event == "bots.changed"] == ["main"]
        assert [(data["session_id"], data["event"]) for event, data in events if event == "session.activity"] == [
            ("ses_main", "updated")
        ]
        catalog = {a["name"]: a for a in client.get("/api/agents").get_json()["agents"]}
        assert "speed" not in catalog["vibey"]
        for actual in (client.get("/api/agents/main").get_json()["agent"], catalog["main"],
                       client.get("/api/sessions/ses_main").get_json()):
            assert {key: actual[key] for key in expected} == expected
        assert client.get("/api/sessions/" + other["session_id"]).get_json()["model"] == "other"
        events.clear()

    chat = dict(model="from-chat", reasoning_effort="low", speed="fast")
    response = client.patch("/api/sessions/ses_main", json=chat, headers=csrf_headers(client))
    assert response.status_code == 200, response.get_json()
    check(chat)
    settings = dict(model="from-settings", reasoning_effort=None, speed=None)
    response = client.patch("/api/agents/main", json=settings, headers=csrf_headers(client))
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["agent"]["speed"] is None
    check(settings)
    for path in ("/api/sessions/ses_main", "/api/agents/main"):
        response = client.patch(path, json={"model": None}, headers=csrf_headers(client))
        body = response.get_json()
        assert body.get("agent", body)["model"] == "from-settings"
    events.clear()
    for name, speed in (("main", "turbo"), ("vibey", "fast")):
        refused = client.patch(f"/api/agents/{name}", json={"speed": speed}, headers=csrf_headers(client))
        assert refused.status_code == 400 and "speed" in refused.get_json()["message"]
    assert not events
    pinned = client.patch("/api/sessions/ses_main", json={"pinned": True}, headers=csrf_headers(client))
    assert pinned.status_code == 200
    assert [kind for kind, _ in events] == ["session.activity"]


def test_bot_before_chat_keeps_model_and_can_save_only_agent_settings(client, monkeypatch):
    from core.vibe_agents import VibeAgentStore
    from vibe import internal_client
    from vibe.sse_broker import broker

    monkeypatch.setattr(internal_client, "publish_event_sync", lambda *a, **kw: None)
    store = VibeAgentStore()
    try:
        store.ensure_main_bot_agent()
    finally:
        store.close()
    events = []
    monkeypatch.setattr(broker, "publish", lambda event, data: events.append((event, data)))
    path = "/api/agents/main"
    for fields in ({"model": "initial"}, {"reasoning_effort": "high"}):
        assert client.patch(path, json=fields, headers=csrf_headers(client)).status_code == 200
        assert events == [("bots.changed", {"handle": "main"})]
        events.clear()
    response = client.patch(path, json={"model": None}, headers=csrf_headers(client))
    assert response.get_json()["agent"]["model"] == "initial"
    refused = client.patch(path, json={"model": "other", "speed": "fast"}, headers=csrf_headers(client))
    assert refused.status_code == 400 and refused.get_json()["code"] == "bot_chat_not_ready"
    agent = client.get(path).get_json()["agent"]
    assert (agent["model"], agent["reasoning_effort"], agent["speed"]) == ("initial", "high", None)
    assert not events


@pytest.mark.parametrize("writer", ["web", "controller", "cli"])
def test_bot_event_bridge_derives_exactly_one_real_chat_update(client, monkeypatch, writer):
    from collections import deque

    from core import inbox_events
    from core.vibe_agents import VibeAgentStore
    from vibe import inbox_bridge, internal_client

    client.get("/api/bots")
    _change_bot_session("ses_main", title=None, pinned=1)
    wire, page = [], []
    monkeypatch.setattr(inbox_events, "is_controller_process", lambda: writer == "controller")
    monkeypatch.setattr(internal_client, "publish_event_sync", lambda kind, data, **kw: inbox_events.bus.publish(kind, data))
    monkeypatch.setattr(inbox_bridge, "_bridge_connected", False)
    monkeypatch.setattr(inbox_bridge, "_local_event_ids", set())
    monkeypatch.setattr(inbox_bridge, "_local_event_order", deque())
    monkeypatch.setattr(inbox_bridge.broker, "publish", lambda kind, data: page.append((kind, data)))
    sub = inbox_events.bus.subscribe_callback(lambda kind, data: wire.append((kind, data)))
    try:
        if writer == "web":
            assert client.patch("/api/agents/main", json={"model": writer}, headers=csrf_headers(client)).status_code == 200
        else:
            with monkeypatch.context() as process:
                # A separate process has its own broker and echo suppression state.
                process.setattr(inbox_bridge.broker, "publish", lambda *args: None)
                process.setattr(inbox_bridge, "_local_event_ids", set())
                process.setattr(inbox_bridge, "_local_event_order", deque())
                store = VibeAgentStore()
                try:
                    store.update("main", model=writer)
                finally:
                    store.close()
    finally:
        inbox_events.bus.unsubscribe(sub)
    assert [(kind, {k: v for k, v in data.items() if k != "_event_id"}) for kind, data in wire] == [
        ("bots.changed", {"handle": "main"})
    ]
    if writer != "web":
        wire[0][1]["_session_activity"] = {"event": "archived", "session_id": "unrelated"}

    async def stream():
        for frame in wire:
            yield frame
        raise asyncio.CancelledError

    monkeypatch.setattr(internal_client, "stream_events", stream)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(asyncio.wait_for(inbox_bridge.run_inbox_bridge(), timeout=3))
    assert page == [
        ("bots.changed", {"handle": "main"}),
        ("session.activity", dict(session_id="ses_main", scope_id=None, event="updated",
                                  title=None, visibility="foreground", pinned=True)),
    ]


def test_card_joins_dispatches_not_callbacks_and_uses_the_owned_wait_page(client, tmp_path, monkeypatch):
    """An idle child, duplicate spawn or a callback must not inflate the current count."""
    from storage.background import SQLiteBackgroundTaskStore
    from storage.models import agent_runs
    from tests.test_who import session, run
    from vibe import internal_client

    async def agents():
        return {"body": {"agents": [{"session_id": k, "state": s} for k, s in (
            ("one", "active"), ("one", "idle"), ("two", "idle"), ("three", "active"))]}}

    monkeypatch.setattr(internal_client, "list_running_agents", agents)
    response = client.post("/api/bots", json={"display_name": "Set", "handle": "set"}, headers=csrf_headers(client))
    sid = response.get_json()["bot"]["session_id"]
    store = SQLiteBackgroundTaskStore()
    try:
        with store.engine.begin() as conn:
            for child in ("one", "two", "three"):
                session(conn, child)
            for i, target in enumerate(("one", "two", "one", "three")):
                run(conn, f"run{i}", target, "agent", "completed", sid)
            conn.execute(agent_runs.update().where(agent_runs.c.id == "run3").values(source_kind="callback"))
        for i in range(5):
            store.upsert_watch(dict(id=f"w{i}", enabled=True, mode="forever", session_id=sid if i < 4 else "one",
                                    created_at="2026-01-01", updated_at="2026-01-02"))
    finally:
        store.close()
    card = client.get("/api/bots/set/card").get_json()["card"]
    assert card["directory"] == str(tmp_path / "bots" / "set")
    assert card["when"] is None and card["running_count"] == 1
    assert card["wait_count"] == 4
    assert [w["id"] for w in card["waits"]] == ["w0", "w1", "w2"]


def test_the_bot_lifecycle_over_http(client, tmp_path):
    listed = client.get("/api/bots")
    assert listed.status_code == 200, listed.get_json()
    assert listed.headers["Cache-Control"] == "private, no-store"
    (main,) = listed.get_json()["bots"]
    expected_main = {
        "handle": "main",
        "display_name": "",
        "avatar": {"kind": "mascot"},
        "session_id": "ses_main",
        "builtin": True,
        "role": "The user's main Bot and first point of contact.",
        "agent_name": "main",
        "hide_details": True,
        "voice": "longanlingxin_v3.1",
        "created_at": main["created_at"],
        "last_user_message_at": None,
        "line": None, "line_set_at": None, "matters": [], "last_turn_failed": False, "last_turn_error": None,
        "rooms": {"groups": 0, "direct": 0},
    }
    assert main == expected_main
    assert main["created_at"].endswith("Z")
    assert listed.content == json.dumps(
        {"ok": True, "bots": [expected_main], "limit": {"count": 0, "max": 8}}, separators=(",", ":"),
    ).encode()
    assert client.get("/api/sessions/ses_main").status_code == 200

    created = client.post(
        "/api/bots",
        json={"display_name": "首席安全官", "handle": "cso", "role": "Reviews security.", "avatar": {"emoji": "🛡️", "hue": 210}},
        headers=csrf_headers(client),
    )
    assert created.status_code == 201, created.get_json()
    bot = created.get_json()["bot"]
    assert (bot["handle"], bot["session_id"], bot["agent_name"]) == ("cso", "ses_cso", "cso")

    taken = client.post("/api/bots", json={"display_name": "Again", "handle": "cso"}, headers=csrf_headers(client))
    assert (taken.status_code, taken.get_json()["error"]["code"]) == (409, "bot_handle_taken")

    patched = client.patch("/api/bots/cso", json={"display_name": "安全官"}, headers=csrf_headers(client))
    assert patched.get_json()["bot"]["display_name"] == "安全官"
    assert client.get("/api/sessions/ses_cso").get_json()["title"] == "安全官"
    refused = client.patch("/api/bots/cso", json={"handle": "x"}, headers=csrf_headers(client))
    assert refused.status_code == 400
    shown = client.patch("/api/bots/cso", json={"hide_details": False}, headers=csrf_headers(client))
    assert shown.get_json()["bot"]["hide_details"] is False
    assert {row["handle"]: row["hide_details"] for row in client.get("/api/bots").get_json()["bots"]} == {
        "main": True,
        "cso": False,
    }
    invalid = client.patch("/api/bots/cso", json={"hide_details": "no"}, headers=csrf_headers(client))
    assert (invalid.status_code, invalid.get_json()["error"]["code"]) == (400, "bot_hide_details_invalid")

    spoken = client.patch("/api/bots/cso", json={"voice": "xunanchuan_v3.1"}, headers=csrf_headers(client))
    assert spoken.get_json()["bot"]["voice"] == "xunanchuan_v3.1"
    assert {row["handle"]: row["voice"] for row in client.get("/api/bots").get_json()["bots"]} == {
        "main": "longanlingxin_v3.1",
        "cso": "xunanchuan_v3.1",
    }
    unknown = client.patch("/api/bots/cso", json={"voice": "nobody"}, headers=csrf_headers(client))
    assert (unknown.status_code, unknown.get_json()["error"]["code"]) == (400, "bot_voice_invalid")

    labelled = client.patch("/api/bots/cso", json={"labels": {"give": ["发版"], "take": []}}, headers=csrf_headers(client))
    assert list(labelled.get_json()["bot"]["labels"]) == ["发版"]
    assert {row["handle"]: list(row.get("labels", {})) for row in client.get("/api/bots").get_json()["bots"]} == {"main": [], "cso": ["发版"]}
    wrong = client.patch("/api/bots/cso", json={"labels": ["发版"]}, headers=csrf_headers(client))
    assert (wrong.status_code, wrong.get_json()["error"]["code"]) == (400, "bot_labels_invalid")

    retired = client.patch("/api/bots/cso", json={"reply_while_working": True}, headers=csrf_headers(client))
    assert (retired.status_code, retired.get_json()["error"]["code"]) == (400, "bot_update_invalid")

    image = io.BytesIO()
    from PIL import Image

    Image.new("RGB", (64, 64), "blue").save(image, format="PNG")
    uploaded = client.put(
        "/api/bots/cso/avatar", content=image.getvalue(), headers={**csrf_headers(client), "content-type": "image/png"}
    )
    assert uploaded.status_code == 200, uploaded.get_json()
    url = uploaded.get_json()["bot"]["avatar"]["url"]
    served = client.get(url)
    assert (served.status_code, served.headers["content-type"]) == (200, "image/png")
    assert served.headers["Cache-Control"] == "private, max-age=31536000, immutable"
    assert (tmp_path / "bots" / "cso" / "avatar.png").read_bytes() == served.content

    assert client.delete("/api/bots/main", headers=csrf_headers(client)).status_code == 409
    counts = dict(tasks=0, watches=0, stopped_commands=0, groups=0, direct=0, topics=0)
    assert client.get("/api/bots/cso/remove-preview").get_json() == {"ok": True, "counts": counts}
    removed = client.delete("/api/bots/cso", headers=csrf_headers(client))
    assert removed.get_json() == {"ok": True, "removed": "cso", "agent_name": "cso", "session_id": "ses_cso",
                                  "counts": counts}
    assert [row["handle"] for row in client.get("/api/bots").get_json()["bots"]] == ["main"]

    again = client.post("/api/bots/set", json={"agent_name": "cso", "display_name": "CSO"}, headers=csrf_headers(client))
    assert again.get_json()["bot"]["session_id"] == "ses_cso"


def _change_bot_session(session_id, **fields):
    from sqlalchemy import update

    from storage.db import create_sqlite_engine
    from storage.models import agent_sessions

    engine = create_sqlite_engine()
    try:
        with engine.begin() as conn:
            changed = conn.execute(update(agent_sessions).where(agent_sessions.c.id == session_id).values(**fields))
            assert changed.rowcount == 1
    finally:
        engine.dispose()


@pytest.mark.parametrize(("code", "handles"), [
    ("main_session_archived", ["helper"]),
    ("main_session_invalid", ["main", "helper"]),
    ("builtin_agent_unavailable", ["helper"]),
])
def test_main_unavailable_keeps_the_visible_roster(client, tmp_path, monkeypatch, code, handles):
    from core.vibe_agents import VibeAgentStore

    created = client.post("/api/bots", json={"display_name": "Helper"}, headers=csrf_headers(client))
    assert created.status_code == 201
    if code == "builtin_agent_unavailable":
        # No usable main Agent: let the real ensure detect a catalog result without a Bot role.
        monkeypatch.setattr(VibeAgentStore, "ensure_main_bot_agent",
                            lambda store: store.get_builtin_default_agent_for_backend("vibey"))
    else:
        assert client.get("/api/sessions/main").status_code == 200
        if code == "main_session_archived":
            # A clean archived row of a living Bot is reopened at read; pair archived with a mismatched backend
            # that the repair rule refuses so main_session_archived still arises.
            _change_bot_session("ses_main", status="archived", session_anchor="archived:ses_main", agent_backend="codex")
        else:
            _change_bot_session("ses_main", workdir=str(tmp_path.parent / "previous-home" / "bots" / "wrong-handle"))

    main = client.get("/api/sessions/main")
    assert (main.status_code, main.get_json()["error"]["code"]) == (409, code)
    roster = client.get("/api/bots")
    assert roster.status_code == 200
    data = roster.get_json()
    assert set(data) == {"ok", "bots", "limit", "main_bot_unavailable"}
    assert data["ok"] is True and data["main_bot_unavailable"] == code
    assert [bot["handle"] for bot in data["bots"]] == handles
    assert data["limit"] == {"count": 1, "max": 8}
    voicebox = client.get("/api/settings/experimental/voicebox")
    assert (voicebox.status_code, voicebox.get_json()) == (409, {"ok": False, "error": code})


@pytest.mark.parametrize("code", ["main_session_archived", "main_session_invalid"])
def test_reconnecting_an_unavailable_bot_is_a_coded_conflict(client, tmp_path, code):
    headers = csrf_headers(client)
    assert client.post("/api/bots", json={"display_name": "Helper"}, headers=headers).status_code == 201
    assert client.delete("/api/bots/helper", headers=headers).status_code == 200
    if code == "main_session_archived":
        _change_bot_session("ses_helper", status="archived", session_anchor="archived:ses_helper", agent_backend="codex")
    else:
        _change_bot_session("ses_helper", workdir=str(tmp_path.parent / "previous-home" / "bots" / "wrong-handle"))
    response = client.post("/api/bots/set", json={"agent_name": "helper", "display_name": "Helper"}, headers=headers)
    assert (response.status_code, response.get_json()["error"]["code"]) == (409, code)


def test_reader_roster_does_not_report_owner_initialization_errors(client, tmp_path):
    from tests.ui_server_test_helpers import remote_peer, remote_session_cookie, save_config
    from vibe.remote_access import SESSION_COOKIE_NAME

    assert client.get("/api/sessions/main").status_code == 200
    config = save_config(tmp_path)
    client.set_cookie(SESSION_COOKIE_NAME, remote_session_cookie(
        config, "reader@example.com", "reader", role="viewer", access_source="email",
    ), domain="alex.avibe.bot")
    args = {"base_url": "https://alex.avibe.bot", "environ_base": remote_peer()}
    before = client.get("/api/bots", **args)
    assert before.status_code == 200 and set(before.get_json()) == {"ok", "bots"}
    assert [bot["handle"] for bot in before.get_json()["bots"]] == ["main"]
    _change_bot_session("ses_main", workdir=str(tmp_path.parent / "previous-home" / "bots" / "wrong-handle"))
    after = client.get("/api/bots", **args)
    assert after.status_code == 200 and after.content == before.content


def test_deleting_a_removed_bots_agent_archives_its_session_over_http(client, monkeypatch):
    """No Bot can reconnect to a deleted Agent's Session, so deleting the Agent archives it through the Session's own
    archive lifecycle (the controller's teardown); a removed Bot whose Agent stays keeps its Session."""
    from core.bots import BotService
    from storage.db import create_sqlite_engine
    from storage.workbench_sessions_service import archive_session, get_session
    from vibe import internal_client

    archived: list[str] = []

    async def archive_via_controller(session_id):
        archived.append(session_id)
        with create_sqlite_engine().begin() as conn:
            session = archive_session(conn, session_id)
        return {"status_code": 200, "body": {"ok": True, "session": session}}

    monkeypatch.setattr(internal_client, "archive_session", archive_via_controller)
    with BotService() as service:
        for name in ("Gone", "Kept"):
            service.remove_bot(service.create_bot(display_name=name).handle)

    deleted = client.delete("/api/agents/gone", headers=csrf_headers(client))
    assert deleted.status_code == 200, deleted.get_json()
    assert "bot_session_id" not in deleted.get_json()
    assert deleted.get_json()["bot_session"] == {"id": "ses_gone", "archived": True}
    assert archived == ["ses_gone"]
    with create_sqlite_engine().connect() as conn:
        assert get_session(conn, "ses_gone")["status"] == "archived"
        assert get_session(conn, "ses_kept")["status"] == "active"

    # A controller that commits the archive and then loses its reply: the Web answers 503, the reply says archived.
    async def committed_then_lost(session_id):
        with create_sqlite_engine().begin() as conn:
            archive_session(conn, session_id)
        raise internal_client.InternalServerTimeout("reply lost")

    monkeypatch.setattr(internal_client, "archive_session", committed_then_lost)
    cancelled = []

    async def cancel_dispatch(session_id):
        cancelled.append(session_id)

    monkeypatch.setattr(internal_client, "cancel_dispatch", cancel_dispatch)
    deleted = client.delete("/api/agents/kept", headers=csrf_headers(client))
    assert deleted.get_json()["bot_session"] == {"id": "ses_kept", "archived": True, "vault_grants_released": False}
    assert cancelled == ["ses_kept"]

    # One the controller never reached is reported kept.
    with BotService() as service:
        service.remove_bot(service.create_bot(display_name="Down").handle)

    async def unavailable(session_id):
        raise internal_client.InternalServerUnavailable("down")

    monkeypatch.setattr(internal_client, "archive_session", unavailable)
    deleted = client.delete("/api/agents/down", headers=csrf_headers(client))
    assert (deleted.status_code, deleted.get_json()["bot_session"]) == (200, {"id": "ses_down", "archived": False})


def test_the_main_bots_avatar_is_refused_over_http_in_the_readers_language(client):
    from PIL import Image

    zh = {**csrf_headers(client), "Accept-Language": "zh-CN"}
    patched = client.patch("/api/bots/main", json={"avatar": {"emoji": "🦊", "hue": 30}}, headers=zh)
    error = patched.get_json()["error"]
    assert (patched.status_code, error["code"], error["message"]) == (
        409, "bot_main_avatar", "主伙伴始终使用 Vibey 吉祥物头像，不能更换。"
    )
    image = io.BytesIO()
    Image.new("RGB", (64, 64), "blue").save(image, format="PNG")
    uploaded = client.put("/api/bots/main/avatar", content=image.getvalue(), headers={**zh, "content-type": "image/png"})
    assert (uploaded.status_code, uploaded.get_json()["error"]["code"]) == (409, "bot_main_avatar")
    assert client.get("/api/bots").get_json()["bots"][0]["avatar"] == {"kind": "mascot"}


def test_the_limit_rides_with_the_list_and_refusals_speak_the_readers_language(client):
    """bots.md D12: the Web knows the limit from the Bot list, and a refusal that still happens says it."""
    from core.bots import BotService

    assert client.get("/api/bots").get_json()["limit"] == {"count": 0, "max": 8}
    with BotService() as service:
        for name in ("Alpha", "Beta", "Gamma", "Delta", "Epsilon", "Zeta", "Eta", "Theta"):
            service.create_bot(display_name=name)
        service.store.create(name="iota", backend="vibey")
    assert client.get("/api/bots").get_json()["limit"] == {"count": 8, "max": 8}

    zh = {**csrf_headers(client), "Accept-Language": "zh-CN"}
    for path, body in (("/api/bots", {"display_name": "Iota"}), ("/api/bots/set", {"agent_name": "iota", "display_name": "Iota"})):
        refused = client.post(path, json=body, headers=zh)
        payload = refused.get_json()
        assert (refused.status_code, payload["error"]["code"]) == (409, "bot_limit_reached"), path
        assert payload["error"]["message"] == "最多 8 位伙伴（不含歪比），移出一位后可以再添加。移出的伙伴会保留对话和记忆。"
        assert (payload["details"]["limit"], payload["details"]["count"]) == (8, 8)
    assert len(client.get("/api/bots").get_json()["bots"]) == 9

    # The main Bot is named as the user named it.
    client.patch("/api/bots/main", json={"display_name": "小管家"}, headers=csrf_headers(client))
    renamed = client.post("/api/bots", json={"display_name": "Iota"}, headers=csrf_headers(client)).get_json()
    assert renamed["error"]["message"].startswith("You can have up to 8 Bots, not counting 小管家.")


def test_bot_sessions_refuse_archive_and_title_edits(client):
    client.post("/api/bots", json={"display_name": "Researcher"}, headers=csrf_headers(client))
    archived = client.delete("/api/sessions/ses_researcher", headers=csrf_headers(client))
    assert (archived.status_code, archived.get_json()["error"]["code"]) == (403, "reserved_session")
    renamed = client.patch("/api/sessions/ses_researcher", json={"title": "x"}, headers=csrf_headers(client))
    assert renamed.status_code == 403
    assert client.patch(
        "/api/sessions/ses_researcher", json={"pinned": True}, headers=csrf_headers(client)
    ).status_code == 200
    searched = client.get("/api/sessions?q=Research").get_json()["sessions"]
    assert all(row["id"] != "ses_researcher" for row in searched)


def test_a_bots_agent_is_refused_as_the_default_over_http(client):
    client.post("/api/bots", json={"display_name": "Researcher"}, headers=csrf_headers(client))
    refused = client.post("/api/agents/default", json={"name": "researcher"}, headers=csrf_headers(client))
    assert (refused.status_code, refused.get_json()["code"]) == (409, "agent_is_bot")
    vibey = client.post("/api/bots/set", json={"agent_name": "vibey", "display_name": "V"}, headers=csrf_headers(client))
    assert (vibey.status_code, vibey.get_json()["error"]["code"]) == (409, "bot_agent_builtin")


def _new_route_target(client, surface: str, tmp_path, name: str) -> str:
    if surface == "scope":
        return name
    folder = tmp_path / name
    folder.mkdir()
    project = client.post("/api/projects", json={"folder_path": str(folder)}, headers=csrf_headers(client)).get_json()
    if surface == "project":
        return project["id"]
    return client.post("/api/sessions", json={"project_id": project["id"]}, headers=csrf_headers(client)).get_json()["id"]


def _route_to(client, surface: str, target: str, agent: str, *, model: str | None = None, stored: str | None = None):
    """Point one Session, Project, or IM channel at ``agent`` through its Web route."""
    if surface == "session":
        return client.patch(f"/api/sessions/{target}", json={"agent_name": agent, "model": model}, headers=csrf_headers(client))
    if surface == "project":
        return client.patch(f"/api/projects/{target}", json={"agent_name": agent, "model": model}, headers=csrf_headers(client))
    return client.patch(
        "/api/settings/scope",
        json={
            "platform": "slack",
            "scope": "channel",
            "id": target,
            "changes": {"routing": {"agent_name": agent, "model": model}},
            "expected_agent_name": stored,
        },
        headers=csrf_headers(client),
    )


@pytest.fixture()
def settings_store():
    from config.v2_settings import SettingsStore

    SettingsStore.reset_instance()
    yield
    SettingsStore.reset_instance()


@pytest.mark.parametrize("surface", ["session", "project", "scope"])
def test_no_new_route_names_a_bots_agent_and_one_already_on_it_keeps_it(client, settings_store, tmp_path, surface):
    """A Bot's Agent is internal to its Bot (``bots.md`` D1); refusals are the localized ``agent_is_bot``."""
    from core.vibe_agents import VibeAgentStore

    store = VibeAgentStore()
    try:
        store.create(name="writer", backend="vibey")
    finally:
        store.close()
    kept = _new_route_target(client, surface, tmp_path, "kept")
    fresh = _new_route_target(client, surface, tmp_path, "fresh")
    assert _route_to(client, surface, kept, "writer").status_code == 200
    made = client.post("/api/bots/set", json={"agent_name": "writer", "display_name": "Writer"}, headers=csrf_headers(client))
    assert made.status_code == 200, made.get_json()

    # A route already on the Bot's Agent keeps it while its other fields change.
    assert _route_to(client, surface, kept, "writer", model="m2", stored="writer").status_code == 200
    for agent in ("writer", "main"):
        refused = _route_to(client, surface, fresh, agent)
        error = refused.get_json()["error"]
        assert (refused.status_code, error["code"]) == (409, "agent_is_bot"), refused.get_json()
        assert error["message"] == f"Agent `{agent}` belongs to a Bot and can't be chosen as an Agent."

    # A removed Bot's Agent is an ordinary Agent again.
    assert client.delete("/api/bots/writer", headers=csrf_headers(client)).status_code == 200
    assert _route_to(client, surface, fresh, "writer").status_code == 200


def test_an_unreadable_session_status_is_reported_unknown(client, monkeypatch):
    """After an archive without a trusted reply, a status that cannot be read is unknown, never a failure of the
    Agent deletion that already committed."""
    import storage.db
    from vibe import api

    def unavailable():
        raise OSError("database is locked")

    monkeypatch.setattr(storage.db, "create_sqlite_engine", unavailable)
    assert api.session_is_archived("ses_gone") is None
