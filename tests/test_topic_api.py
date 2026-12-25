"""Owner Topics through Web, SSE and the named CLI control server."""

import asyncio
from dataclasses import replace
import json
import sys
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import event, select

from core import internal_server
from core.bots import BotService
from core.handlers.topics import topic_request
from core.inbox_events import bus
from core.topics import TopicStore
from storage import message_deliveries as deliveries, migrations
from storage.db import create_sqlite_engine
from storage.models import agents, scope_settings, topic_messages
from tests.test_avibe_rooms import OWNER, SID, reply
from tests.test_cli_mutation_control_requests import _transport
from tests.test_im_bot_delivery import accept_start, app, store  # noqa: F401
from tests.test_member_management_parity import management_http  # noqa: F401
from tests.test_topics import rooms, switch  # noqa: F401
from vibe import api, cli, internal_client, ui_server
from vibe.authorization import AuthorizationContext, InstanceAuthorizationError
from vibe.sse_broker import SSE_BROKER_CLOSED_EVENT, broker

ROOT = "/api/topics"
NEW = {"bot": "main", "text": "first"}
DIRECT = AuthorizationContext(is_remote=True, instance_role="owner", instance_access_source="owner", subject="alice")
DELEGATE = replace(DIRECT, instance_access_source="organization_group")


def routes(tid):
    path = f"/{tid}"
    return [("GET", "/capability", None), ("GET", "", None), ("POST", "", NEW),
            ("POST", path + "/messages", {"text": "next"}), ("GET", path + "/messages", None),
            ("PATCH", path, {"title": "title"}), ("POST", path + "/read", {"seq": 1})]


@pytest.fixture
def web(management_http, monkeypatch):
    with BotService() as bots:
        bots.ensure_main_bot()
    db = api.SettingsStore.get_instance()._service.engine
    switch(db)
    dispatch = AsyncMock(return_value={"status_code": 202, "body": {}})
    monkeypatch.setattr(internal_client, "dispatch_async", dispatch)
    return db, management_http("owner"), dispatch


@pytest.mark.parametrize("role,source,status", [("owner", "owner", 200), ("owner", "organization_group", 403),
                                               ("member", None, 403), ("viewer", None, 403), (None, None, 401)])
def test_all_routes_require_direct_owner(web, management_http, role, source, status):
    db, _, dispatch = web
    request = management_http(role, authenticated=bool(role), access_source=source)
    tid = TopicStore(db).create_topic("main", "seed")["topic"]["id"]
    for method, path, body in routes(tid):
        response = request(method, ROOT + path, payload=body)
        assert response.status_code == status, (method, path, response.get_json())
        if status == 403:
            assert response.get_json()["error"] == "instance_access_forbidden"
        elif status == 200:
            assert response.headers["Cache-Control"] == "private, no-store"
    assert dispatch.await_count == (2 if status == 200 else 0)
    with pytest.raises(InstanceAuthorizationError):
        topic_request(None, DELEGATE, "new", data=NEW, publisher=broker)


def test_disabled_before_validation_or_topic_sql(web):
    db, request, dispatch = web
    tid = TopicStore(db).create_topic("main", "seed")["topic"]["id"]
    switch(db, '{"enabled":false}')
    sql = []

    def capture(conn, cursor, statement, *args):
        sql.append(statement.lower())

    event.listen(db, "before_cursor_execute", capture)
    try:
        for method, path, body in routes(tid):
            response = request(method, ROOT + path, payload=body)
            if path == "/capability":
                assert response.status_code == 200
                assert response.get_json() == {"topics_available": False, "reason": "topics_disabled"}
            else:
                assert response.status_code == 409 and response.get_json() == {"code": "topics_disabled"}
        assert request("POST", ROOT, payload={}).get_json() == {"code": "topics_disabled"}
    finally:
        event.remove(db, "before_cursor_execute", capture)
    assert any("state_meta" in s for s in sql)
    assert not any("topic_messages" in s or "topics" in s for s in sql)
    dispatch.assert_not_awaited()


@pytest.mark.no_sqlite_template
def test_old_database_is_unavailable_not_migrated(tmp_path, management_http, monkeypatch):
    path = tmp_path / "old.sqlite"
    migrations.run_migrations(path, revision="20261221_0135")
    db = create_sqlite_engine(path)
    switch(db)
    request = management_http("owner")
    monkeypatch.setattr(ui_server, "_projects_engine", lambda: db)
    try:
        for method, suffix, body in routes("top_1"):
            response = request(method, ROOT + suffix, payload=body)
            if suffix == "/capability":
                assert response.get_json() == {"topics_available": False, "reason": "topics_unavailable"}
            else:
                assert response.status_code == 409 and response.get_json() == {"code": "topics_unavailable"}
    finally:
        db.dispose()


def test_wake_and_hint_observe_committed_message_once(web, monkeypatch):
    db, request, dispatch = web
    hints = []

    def publish(kind, value):
        if kind == "topic.updated":
            with db.connect() as conn:
                rows = conn.execute(select(topic_messages)).all()
            hints.append((value, len(rows)))

    async def wake(payload):
        with db.connect() as conn:
            row = deliveries.get_delivery(conn, payload["user_message_id"])
            assert row["session_id"] == payload["session_id"] == SID
            assert conn.scalar(select(topic_messages.c.id).where(topic_messages.c.delivery_id == row["id"]))
        return {"status_code": 202, "body": {}}

    monkeypatch.setattr(broker, "publish", publish)
    dispatch.side_effect = wake
    assert request("GET", ROOT + "/capability").get_json() == {"topics_available": True}
    created = request("POST", ROOT, payload=NEW).get_json()
    assert created.keys() == {"topic", "message"}
    tid = created["topic"]["id"]
    path = f"{ROOT}/{tid}"
    posted = request("POST", path + "/messages", payload={"text": "next"}).get_json()
    assert posted.keys() == {"message", "dispatch"} and posted["dispatch"] == dispatch.await_args.args[0]
    assert dispatch.await_count == 2
    assert all(set(call.args[0]) == {"session_id", "user_message_id"} for call in dispatch.await_args_list)
    assert request("GET", path + "/messages").get_json()["messages"] == [created["message"], posted["message"]]
    assert request("POST", path + "/read", payload={"seq": 2}).get_json()["topic"]["unread"] == 0
    changed = request("PATCH", path, payload={"title": "new", "state": "archived"}).get_json()["topic"]
    assert changed["title"] == "new" and changed["title_source"] == "user"
    assert request("GET", ROOT + "?state=archived&bot=main").get_json()["topics"] == [changed]
    assert request("PATCH", path, payload={"state": "open"}).get_json()["topic"]["state"] == "open"
    assert hints == [({"topic_id": tid, "seq": n, "direction": "in"}, n) for n in (1, 2)]


def test_wake_uncertainty_or_retirement_does_not_duplicate_admission(web, monkeypatch):
    db, request, dispatch = web
    monkeypatch.setattr(broker, "publish", lambda *_: 1 / 0)
    dispatch.side_effect = [internal_client.InternalServerTimeout("lost"),
                            {"status_code": 202, "body": {"delivery_state": "retired"}}]
    tid = request("POST", ROOT, payload=NEW).get_json()["topic"]["id"]
    failed = request("POST", f"{ROOT}/{tid}/messages", payload={"text": "next"})
    page = TopicStore(db).read_messages(tid)
    assert dispatch.await_count == 2 and len(page["messages"]) == 2
    assert failed.status_code == 409 and failed.get_json() == {
        "code": "bot_unavailable", "saved": True, "topic_id": tid, "message_id": page["messages"][1]["id"]}


def test_topic_pages_and_history_bounds(web):
    db, request, _ = web
    store = TopicStore(db)
    first, last = [store.create_topic("main", text)["topic"]["id"] for text in ("first", "last")]
    page = request("GET", ROOT + "?limit=1").get_json()
    assert [t["id"] for t in page["topics"]] == [last]
    page = request("GET", ROOT + "?limit=1&cursor=" + page["next_cursor"]).get_json()
    assert [t["id"] for t in page["topics"]] == [first] and page["next_cursor"] is None
    for n in range(2, 53):
        store.post_owner_message(first, str(n))
    for query, seqs, before, after in [
        ("", range(3, 53), 3, None), ("?before=3&limit=2", [1, 2], None, 2),
        ("?after=2&limit=2", [3, 4], 3, 4), ("?after=52", [], None, None),
        ("?before=1", [], None, None), ("?after=0&limit=200", range(1, 53), None, None),
    ]:
        page = request("GET", f"{ROOT}/{first}/messages" + query).get_json()
        assert [m["seq"] for m in page["messages"]] == list(seqs)
        assert (page["next_before"], page["next_after"]) == (before, after)
        assert (page["has_more_before"], page["has_more_after"]) == (before is not None, after is not None)


def test_route_errors_leave_no_messages(web):
    db, request, dispatch = web
    store = TopicStore(db)
    topic = store.create_topic("main", "question")["topic"]
    tid = topic["id"]
    path = f"/{tid}"
    messages = path + "/messages"

    def check(method, suffix, data, code, status=400):
        response = request(method, ROOT + suffix, payload=data)
        assert (response.status_code, response.get_json()) == (status, {"code": code}), suffix

    check("GET", "?state=all", None, "invalid_state")
    check("GET", "?cursor=oops", None, "invalid_cursor")
    check("GET", "?limit=0", None, "invalid_limit")
    check("GET", "?limit=1&limit=2", None, "invalid_request")
    check("GET", messages + "?limit=201", None, "invalid_limit")
    check("GET", messages + "?limit=x", None, "invalid_limit")
    for query in ("before=1&after=0", "before=", "after=-1", "after=9223372036854775808", "before=1.5"):
        check("GET", messages + "?" + query, None, "invalid_cursor")
    check("GET", "/missing/messages", None, "topic_not_found", 404)
    check("POST", "", {**NEW, "bot": "missing"}, "unknown_bot", 404)
    check("POST", "", {**NEW, "role": "owner"}, "invalid_request")
    check("POST", "", {**NEW, "text": 3}, "invalid_message")
    check("POST", messages, {"text": " "}, "invalid_message")
    check("POST", path + "/read", {"seq": True}, "invalid_cursor")
    check("PATCH", path, {}, "invalid_request")
    check("PATCH", path, {"title": None}, "invalid_title")
    check("PATCH", path, {"title": " "}, "invalid_title")
    check("PATCH", path, {"state": "closed"}, "invalid_state")
    store.update_topic(tid, state="archived")
    check("POST", messages, {"text": "next"}, "topic_archived", 409)
    store.update_topic(tid, state="open")
    with db.begin() as conn:
        conn.execute(scope_settings.delete().where(scope_settings.c.scope_id == topic["room"]))
    check("POST", messages, {"text": "next"}, "not_bound", 409)
    with db.begin() as conn:
        conn.execute(agents.update().where(agents.c.name == "main").values(enabled=False))
    check("POST", "", NEW, "bot_unavailable", 409)
    dispatch.assert_not_awaited()
    assert store.list_topics()["topics"] == [topic]


@pytest.mark.parametrize("context,allowed", [(OWNER, True), (DIRECT, True), (DELEGATE, False),
                                              (replace(DIRECT, instance_role="member"), False),
                                              (replace(DIRECT, instance_role="viewer"), False), (None, False)])
async def test_topic_event_disclosure_on_workbench_stream(context, allowed):
    with ui_server.app.test_request_context("/api/events"):
        ui_server.g.authorization_context = context
        response = await ui_server.workbench_events()
        stream = response.body_iterator
        try:
            for _ in range(3):
                await anext(stream)  # handshake, connected, bridge status
            broker.publish("topic.updated", {"topic_id": "top_1", "seq": 1, "direction": "in"})
            broker.publish(SSE_BROKER_CLOSED_EVENT, {})
            frames = []
            with pytest.raises(StopAsyncIteration):
                while True:
                    frames.append(await asyncio.wait_for(anext(stream), 2))
            assert any("event: topic.updated" in frame and "top_1" in frame for frame in frames) == allowed
        finally:
            await stream.aclose()
