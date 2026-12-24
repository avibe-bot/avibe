"""A partner topic is readable history, never a second runtime.

The notice tests cover a system Inbox surface. A topic has an ordinary Project,
can move, and has no Inbox surface: stale Session commands, cached dispatch and
fallback persistence must not turn any of those differences into a running row.
"""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from core.bots import BotService
from core.handlers.session_digest import Digests
from core.mention_resolution import resolve_mentions_in_conn
from core.scheduled_tasks_models import UnresolvableSessionTarget, enqueue_session_callback, resolve_session_id_target
from core.services import agent_run_target, session_fork, who
from core.vibe_agents import VibeAgentStore
from storage import background_turn_runs, message_deliveries, projects_service, restore_points, topic_list_setting
from storage import workbench_sessions_service as sessions
from storage.db import get_cached_sqlite_engine
from storage.models import agent_runs, agent_sessions, message_deliveries as deliveries, session_turns
from storage.sessions_service import SQLiteSessionsService
from tests.test_member_management_parity import management_http  # noqa: F401
from vibe.authorization import instance_owner_context


@pytest.fixture
def partner(management_http):
    store = VibeAgentStore()
    try:
        store.ensure_builtin_default_agents([])
        with BotService(store) as bots:
            bots.ensure_main_bot()
            yield bots.create_bot(display_name="Research", handle="research"), bots
    finally:
        store.close()


def _topic(conn, bot, project=None):
    return sessions.create_partner_topic(conn, agent_id=bot.agent.id, title="Private research",
                                         project_id=project, opened_from=None)


@pytest.fixture
def topic(partner, tmp_path):
    with get_cached_sqlite_engine().begin() as conn:
        topic_list_setting.update_settings(conn, {"enabled": True})
        project = projects_service.create_project(conn, str(tmp_path))
        return _topic(conn, partner[0], project["id"]), project["id"]


def _assert_inert(conn, sid):
    for table in (agent_runs, deliveries, session_turns):
        assert not conn.scalar(select(table.c.id).where(table.c.session_id == sid))


def test_page_cannot_start_retry_continue_steer_or_fork(topic, management_http, monkeypatch):
    from vibe import internal_client

    async def unexpected(*args, **kwargs):
        pytest.fail("contacted controller for a partner topic")

    monkeypatch.setattr(internal_client, "send_now", unexpected)
    sid, _ = topic
    owner = management_http("owner")
    for action, payload in [("messages", {"text": "start"}), ("messages", {"retry_for": "notice"}),
                            ("messages", {"retry_for": "notice", "continue_on_backend": "vibey"}),
                            ("queue/delivery/send-now", {}), ("fork", {})]:
        response = owner("POST", f"/api/sessions/{sid}/{action}", payload=payload)
        assert (response.status_code, response.get_json().get("code")) == (409, "topic_not_runnable")
    with get_cached_sqlite_engine().connect() as conn:
        _assert_inert(conn, sid)


def test_agent_run_task_watch_and_callback_cannot_resolve_a_pin(topic):
    from vibe import cli

    sid, _ = topic
    with get_cached_sqlite_engine().connect() as conn:
        # Both the service and CLI read-only resolver, plus callback admission
        # under an existing writer: no Run should even need cancellation.
        for resolve in (lambda: resolve_session_id_target(sid), lambda: resolve_session_id_target(sid, read_only=True),
                        lambda: enqueue_session_callback(None, session_id=sid, message="resume", source_actor="task",
                                                         serving_conn=conn)):
            with pytest.raises(UnresolvableSessionTarget) as caught:
                resolve()
            assert caught.value.reason == "topic_not_runnable"
            assert cli._task_error_payload(caught.value)["code"] == "topic_not_runnable"
        _assert_inert(conn, sid)


def test_no_fork_restore_mention_or_digest_side_question(topic):
    sid, _ = topic
    owner = instance_owner_context()
    with pytest.raises(session_fork.SessionForkError) as refused:
        session_fork.reserve_forked_session(source_session_id=sid, authorization_context=owner)
    assert refused.value.code == "topic_not_runnable"
    db = get_cached_sqlite_engine()
    with db.begin() as conn:
        restore_points.set_enabled(conn, True)
        with pytest.raises(restore_points.PointError, match="topic_not_runnable"):
            restore_points.target(conn, sid, writable=True)
        assert sid not in resolve_mentions_in_conn(conn, session_ids=[sid], authorization_context=owner).sessions
    digests = Digests(db, None)
    result = asyncio.run(digests.refresh(sid, None, False, authority=owner))
    assert result["code"] == "topic_not_runnable" and result["message"] and not digests.tasks


def test_no_binding_even_from_an_im_target_cache(topic):
    from config import paths

    sid, _ = topic
    service = SQLiteSessionsService(paths.get_sqlite_state_path())
    with pytest.raises(ValueError, match="topic_not_runnable"):
        service.bind_agent_session_by_id(session_id=sid, native_session_id="native")
    with pytest.raises(ValueError, match="topic_not_runnable"):
        service.replace_agent_session_native(session_id=sid, expected_native_session_id="null",
                                             replacement_native_session_id="native")
    with pytest.raises(ValueError, match="topic_not_runnable"):
        service.bind_agent_session(scope_key="slack::channel::C1", agent_name="vibey", session_anchor=sid,
                                   native_session_id="native")
    for raw in ({"agent_session_id": sid}, {"agent_run_target": {"agent_session_id": sid, "source": "human"}}):
        with pytest.raises(ValueError, match="topic_not_runnable"):
            agent_run_target.resolve_agent_run_target(SimpleNamespace(platform_specific=raw), controller=None)


def test_cli_refresh_prints_the_refusal(topic, capsys, monkeypatch):
    from vibe import cli, internal_client

    async def refresh(data):
        return await Digests(get_cached_sqlite_engine(), None).refresh(
            data["session_id"], None, False, authority=instance_owner_context())

    monkeypatch.setattr(internal_client, "session_digest", refresh)
    args = SimpleNamespace(who_command="refresh", session_id=topic[0], wait=False, json=False)
    assert cli.cmd_who(args) == 1
    assert capsys.readouterr().out.strip() == "topic_not_runnable"


def test_no_show_page_or_rewrite_even_for_owner(topic, management_http):
    from core.show_pages import ShowPageError, ShowPageStore
    from storage import context_rewrite

    sid, _ = topic
    pages = ShowPageStore()
    try:
        with pytest.raises(ShowPageError, match="topic_not_runnable"):
            pages.ensure_active(sid, user_context=instance_owner_context())
    finally:
        pages.close()
    with get_cached_sqlite_engine().connect() as conn:
        with pytest.raises(restore_points.PointError, match="topic_not_runnable"):
            context_rewrite.head(conn, sid)
    response = management_http("owner")("POST", f"/api/show-pages/{sid}/ensure", payload={})
    assert (response.status_code, response.get_json()["code"]) == (409, "topic_not_runnable")
    assert management_http("member")("POST", f"/api/show-pages/{sid}/ensure", payload={}).status_code == 404


def test_cli_move_emits_placement_not_a_message(topic, monkeypatch):
    from vibe import ui_server
    from vibe.sse_broker import broker

    sid, pid = topic
    events = []
    monkeypatch.setattr(broker, "publish", lambda kind, data: events.append(data))
    db = get_cached_sqlite_engine()
    topic_list_setting.subscribe(db)
    with db.begin() as conn:
        previous = sessions.get_session(conn, sid)
        moved = sessions.update_session(conn, sid, scope_id=None)
    ui_server._publish_session_update_activity(broker, session_id=sid, session=moved, previous_session=previous)
    assert [event["event"] for event in events] == ["updated", "moved"]
    assert events[-1]["previous_project_id"] == pid and events[-1]["project_id"] is None


def test_topic_media_does_not_inherit_project_access(topic, monkeypatch):
    from vibe import ui_server
    from vibe.authorization import AuthorizationContext

    with get_cached_sqlite_engine().connect() as conn:
        for role in ("owner", "member", "viewer"):
            monkeypatch.setattr(ui_server, "g", SimpleNamespace(authorization_context=AuthorizationContext(instance_role=role)))
            assert ui_server._request_can_read_media_row(conn, "token", {"session_id": topic[0]}) == (role == "owner")


def test_no_work_for_maintenance_or_restart_to_recover_even_if_admission_is_bypassed(topic):
    sid, _ = topic
    with get_cached_sqlite_engine().begin() as conn:
        with pytest.raises(ValueError, match="topic_not_runnable"):
            message_deliveries.insert_turn(conn, turn_id="turn", session_id=sid, initial_delivery_id="delivery",
                                           state="active", backend="vibey")
        with pytest.raises(ValueError, match="topic_not_runnable"):
            message_deliveries.insert_delivery(conn, delivery_id="delivery", session_id=sid, priority="P1",
                                               state="queued", snapshot={}, dispatch_text="must not run")
        with pytest.raises(ValueError, match="topic_not_runnable"):
            background_turn_runs.enqueue_run_in_connection(conn, {"id": "run", "session_id": sid})
        _assert_inert(conn, sid)
        assert conn.scalar(select(agent_sessions.c.agent_status).where(agent_sessions.c.id == sid)) == "idle"


def test_cannot_turn_a_topic_into_a_runner_or_a_runner_into_a_topic(topic):
    sid, _ = topic
    with get_cached_sqlite_engine().begin() as conn:
        assert who.Roster(conn, None, datetime.now(timezone.utc)).snapshot(session_id=sid)["session"]["partner"] == "research"
        for change in ({"visibility": "foreground"}, {"agent_backend": "vibey"}, {"model": "model"}):
            with pytest.raises(ValueError, match="topic_not_runnable"):
                sessions.update_session(conn, sid, **change)
        with pytest.raises(ValueError, match="visibility"):
            sessions.create_session(conn, scope_id=None, agent_backend="codex", visibility="topic")


def test_controller_refuses_direct_delivery_and_resumption_before_any_backend(topic):
    from core.session_turns import DeliveryRequest, SessionTurnManager

    sid, _ = topic
    manager = object.__new__(SessionTurnManager)
    for priority in ("p0", "p1", "p3"):
        result = asyncio.run(manager.deliver(DeliveryRequest(session_id=sid, priority=priority, content="ignored")))
        assert (result.state, result.reason) == ("refused", "topic_not_runnable")
    with pytest.raises(ValueError, match="topic_not_runnable"):
        asyncio.run(manager.submit(sid, None, "ignored", delivery_intent="steer"))
    with pytest.raises(ValueError, match="topic_not_runnable"):
        asyncio.run(manager.send_now(sid))
    with pytest.raises(ValueError, match="topic_not_runnable"):
        manager._resolve_start_owner_from_binding(sid, "vibey", {})


@pytest.mark.parametrize("kind", ["task", "watch"])
def test_definitions_cannot_pin_topic_even_for_a_callback(topic, kind):
    sid, _ = topic
    with get_cached_sqlite_engine().begin() as conn:
        for field in ("session_id", "callback_session_id"):
            with pytest.raises(ValueError, match="topic_not_runnable"):
                background_turn_runs.upsert_definition_in_connection(conn, {"id": kind, field: sid},
                                                                      expect=None, definition_type=kind)


def test_title_and_events_follow_the_bound_agent_not_a_reused_name(topic, partner, management_http, monkeypatch):
    from unittest.mock import AsyncMock
    from vibe import internal_client

    monkeypatch.setattr(internal_client, "turn_state", AsyncMock(return_value={"body": {}}))
    sid, _ = topic
    with get_cached_sqlite_engine().begin() as conn:
        conn.exec_driver_sql("UPDATE agents SET metadata_json=json_set(metadata_json,'$.bot.handle','renamed') WHERE id=?",
                             (partner[0].agent.id,))
    owner = management_http("owner")
    assert owner("GET", f"/api/topic-list/row/{sid}").get_json()["row"]["partner"] == "renamed"
    assert owner("GET", f"/api/sessions/{sid}/bootstrap").get_json()["session"]["partner"] == "renamed"
    assert _event(sid, event="updated")["partner"] == "renamed"
    with get_cached_sqlite_engine().connect() as conn:
        assert who.Roster(conn, None, datetime.now(timezone.utc)).snapshot(session_id=sid)["session"]["partner"] == "renamed"


def test_old_cli_still_cannot_select_an_agent(topic, monkeypatch):
    """Simulate the old resolver accepting all active non-system rows, before enqueue."""
    from core import scheduled_tasks
    from storage.agent_session_rows import SESSION_ID_ALPHABET
    from vibe import cli

    sid, _ = topic
    assert sid[:3] == "top" and len(sid) == 13 and set(sid[3:]).issubset(SESSION_ID_ALPHABET)
    with get_cached_sqlite_engine().connect() as conn:
        old = conn.execute(select(agent_sessions).where(agent_sessions.c.id == sid)).first()
        assert old.status == "active" and old.visibility == old.agent_backend == "topic"
        assert old.workdir is old.agent_id is None
        assert not sessions.list_project_sessions_for_cli(conn, scope_id=old.scope_id)
    monkeypatch.setattr(scheduled_tasks, "resolve_session_id_target", lambda _: old)
    with pytest.raises(ValueError, match="agent name is required"):
        cli._resolve_agent_target(agent_name=None, session_id=sid, session_key="", help_command="")


def _answer(conn, sid):
    from storage import messages_service

    return messages_service.append(conn, scope_id=None, session_id=sid, platform="avibe", author="agent",
                                   text="Independent answer\nAnother line", message_type="result")["id"]


def _event(sid, *, context=None, kind="session.activity", **fields):
    import json
    from vibe.ui_server import _workbench_payload_for_delivery

    payload = json.dumps({"type": kind, "data": {"session_id": sid, **fields}})
    projected = _workbench_payload_for_delivery(context or instance_owner_context(), kind, payload)
    return json.loads(projected)["data"] if projected else None


def test_list_movement_edit_status_only_archive_and_switch_round_trip(topic, management_http, partner):
    sid, pid = topic
    db = get_cached_sqlite_engine()
    owner = management_http("owner")
    session = f"/api/sessions/{sid}"
    url = "/api/topic-list"
    with db.begin() as conn:
        answer = _answer(conn, sid)
        message_deliveries.set_draft(conn, sid, "keep me")
    frame = owner("GET", f"{url}?open={pid}:8").get_json()
    row, = frame["open"][pid]["rows"]
    assert row["partner"] == "research" and row["agent_name"] is row["agent_display_name"] is None
    assert row["sentence"]["text"] == "Independent answer" and row["sentence"]["message_id"] == answer
    assert row["sorted_at"] == row["last_active_at"]
    assert row["capabilities"] == {"can_chat": False, "can_edit": True, "can_move": True}
    assert frame["projects"][0]["total"] == 1
    assert owner("GET", f"{url}/page?place={pid}").get_json()["rows"] == [row]
    assert owner("GET", f"{url}/row/{sid}").get_json() == {"row": row}
    assert owner("GET", session).get_json()["partner"] == "research"
    assert answer in owner("GET", session + "/messages").text
    assert _event(sid, event="created")["partner"] == "research"
    assert _event(sid, event="updated")["project_id"] == pid
    assert owner("PATCH", session, payload={"visibility": "foreground"}).status_code == 409
    edited = owner("PATCH", session, payload={"title": "New title", "pinned": True}).get_json()
    assert edited["title"] == "New title" and edited["pinned"]
    moved = owner("PATCH", session, payload={"project_id": None}).get_json()["row"]
    assert moved["project_id"] is None and moved["pinned"]
    assert owner("DELETE", session).get_json()["status"] == "archived"
    assert owner("GET", f"{url}/row/{sid}").status_code == 404
    assert owner("PATCH", session, payload={"status": "active"}).get_json()["status"] == "active"
    with db.connect() as conn:
        assert message_deliveries.get_draft(conn, sid)["text"] == "keep me"
        assert conn.scalar(select(agent_sessions.c.session_anchor).where(agent_sessions.c.id == sid)) == sid
    switch = "/api/settings/experimental/topic-list"
    assert owner("PUT", switch, payload={"enabled": False}).status_code == 200
    assert owner("GET", session).status_code == 404 and _event(sid, event="updated") is None
    with db.connect() as conn:
        assert conn.execute(select(agent_sessions.c.scope_id).where(agent_sessions.c.id == sid)).one() == (None,)
    assert owner("PUT", switch, payload={"enabled": True}).status_code == 200
    assert owner("GET", url).get_json()["root"]["rows"] == [moved]
    partner[1].remove_bot(partner[0].handle)
    assert owner("GET", f"{url}/row/{sid}").get_json()["row"] == moved
    assert answer in owner("GET", session + "/messages").text
    assert owner("POST", session + "/messages", payload={"text": "no"}).status_code == 409


@pytest.mark.parametrize("role", ["member", "viewer", "owner"])
def test_shared_project_grants_no_title_message_total_or_event(topic, management_http, role):
    from vibe.authorization import AuthorizationContext, invocation_authority

    sid, pid = topic
    with get_cached_sqlite_engine().begin() as conn:
        _answer(conn, sid)
    reader = management_http(role, access_source="organization_group")
    frame = reader("GET", f"/api/topic-list?open={pid}:5").get_json()
    assert frame["projects"][0]["total"] == frame["projects"][0]["unread"] == 0
    assert not frame["open"][pid]["rows"] and sid not in frame["unread_projects"]
    assert reader("GET", f"/api/topic-list/page?place={pid}").get_json()["total"] == 0
    assert reader("GET", f"/api/topic-list/row/{sid}").status_code == 404
    for suffix in ("", "/messages", "/bootstrap", "/messages/find?q=Independent"):
        assert reader("GET", f"/api/sessions/{sid}{suffix}").status_code == 404
    assert sid not in reader("GET", "/api/search/messages?q=Independent").text
    context = AuthorizationContext(instance_role=role, is_remote=True, subject="reader",
                                   instance_access_source="organization_group")
    for event in ("updated", "moved", "archived"):
        assert _event(sid, context=context, event=event, previous_project_id=pid, project_id=None) is None
    assert _event(sid, context=context, kind="message.new", text="private") is None
    with get_cached_sqlite_engine().connect() as conn, invocation_authority(context):
        with pytest.raises(who.WhoNotFound):
            who.Roster(conn, None, datetime.now(timezone.utc)).snapshot(session_id=sid)
        with pytest.raises(LookupError):
            sessions.get_session(conn, sid)


def test_no_inbox_unread_badge_or_push_even_for_owner(topic, management_http):
    from core.web_push_notifications import _badge_count_for_user_key, _owners_hidden_from_session
    from storage import messages_service

    sid, pid = topic
    with get_cached_sqlite_engine().begin() as conn:
        _answer(conn, sid)
        assert sid not in messages_service.unread_counts_by_session(conn, platform="avibe")
        contexts = {"self": instance_owner_context()}
        assert _owners_hidden_from_session(conn, session_id=sid, user_keys=["self"], contexts=contexts) == ["self"]
        assert _badge_count_for_user_key(conn, user_key="self", contexts=contexts, preferences={}) == 0
    owner = management_http("owner")
    assert sid not in owner("GET", "/api/inbox").text
    assert _event(sid, kind="inbox.session.updated") is None
    frame = owner("GET", f"/api/topic-list?open={pid}:5").get_json()
    assert frame["projects"][0]["unread"] == frame["open"][pid]["rows"][0]["unread"] == 0


def test_off_answers_are_identical_with_topics_and_without_them(partner, management_http, tmp_path):
    owner = management_http("owner")
    with get_cached_sqlite_engine().begin() as conn:
        pid = projects_service.create_project(conn, str(tmp_path))["id"]

    def read():
        snapshot = {}
        for path in ("session", "workbench/projects-bootstrap", "inbox", "sessions", f"sessions?project_id={pid}",
                     "topic-list", "topic-list/page?place=root", "search/messages?q=Independent"):
            response = owner("GET", "/api/" + path)
            assert response.status_code == (409 if path.startswith("topic-list") else 200)
            snapshot[path] = response.content
        return snapshot

    before = read()
    with get_cached_sqlite_engine().begin() as conn:
        topic_list_setting.update_settings(conn, {"enabled": True})
        for place in (None, pid):
            _answer(conn, _topic(conn, partner[0], place))
        topic_list_setting.update_settings(conn, {"enabled": False})
    assert read() == before
