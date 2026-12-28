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
from core.mention_resolution import resolve_mentions_in_conn
from core.scheduled_tasks_models import UnresolvableSessionTarget, enqueue_session_callback, resolve_session_id_target
from core.services import agent_run_target, session_fork, who
from core.vibe_agents import VibeAgentStore
from storage import background_turn_runs, message_deliveries, projects_service, restore_points, topic_list_setting
from storage import workbench_sessions_service as sessions
from storage.db import get_cached_sqlite_engine
from storage.models import agent_runs, agent_sessions, message_deliveries as deliveries, messages, session_turns
from storage.sessions_service import SQLiteSessionsService
from tests.test_member_management_parity import management_http  # noqa: F401
from vibe.authorization import AuthorizationContext, instance_owner_context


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


def test_a_reader_of_a_topic_reads_no_mark_of_its_page(topic, management_http):
    """The page is for who works in the topic. So are the notes on it, though they stand in the transcript."""
    import json

    from core.show_session_events import ShowSessionEventStore
    from vibe import ui_server

    sid, _ = topic
    store = ShowSessionEventStore()
    try:
        store.append(sid, {'id': 'show_evt_note', 'type': 'human.annotation.created',
                           'annotation': {'intent': 'comment', 'comment': 'Zebranote'}})
    finally:
        store.close()
    for role in ('viewer', 'member'):
        read = management_http(role)('GET', f'/api/sessions/{sid}/messages')
        assert read.status_code == 200 and ('Zebranote' in read.text) is (role == 'member')
        found = management_http(role)('GET', '/api/search/messages?q=Zebranote').get_json()['total']
        assert found == int(role == 'member')
        who = AuthorizationContext(instance_role=role, is_remote=True, subject=role)
        for kind in ('tool_call', 'assistant'):  # What the partner does is told to who manages it, in its main chat.
            frame = json.dumps({'type': 'message.new', 'data': {'session_id': sid, 'type': kind, 'text': 'step'}})
            assert ui_server._workbench_event_visible_to_context(who, 'message.new', frame) is (role == 'member')


def test_no_copy_of_a_partner_and_nothing_to_retry_in_a_topic(topic, management_http):
    """What became of a Turn, and its Retry, stand in the main chat alone."""
    sid, _ = topic
    owner = management_http("owner")
    refused = owner("POST", f"/api/sessions/{sid}/fork", payload={})
    assert (refused.status_code, refused.get_json()["code"]) == (409, "topic_not_runnable")
    refused = owner("POST", f"/api/sessions/{sid}/messages", payload={"retry_for": "notice"})
    assert (refused.status_code, refused.get_json()["code"]) == (409, "retry_not_available")
    assert owner("POST", f"/api/sessions/{sid}/messages", payload={"retry_for": "notice", "continue_on_backend": "vibey"}).status_code == 403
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


def test_no_fork_and_no_restore(topic):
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


def test_a_mention_shows_a_topic_to_whom_may_read_it(topic):
    sid, project = topic
    owner = instance_owner_context()

    def titles(context):
        with get_cached_sqlite_engine().connect() as conn:
            found = resolve_mentions_in_conn(conn, session_ids=[sid], authorization_context=context).sessions
        return [item.title for item in found.values()]

    viewer = AuthorizationContext(instance_role="viewer", is_remote=True, subject="v")
    # In a Project its readers read it. Without a known reader, the resolver returns no title.
    assert (titles(owner), titles(viewer), titles(None)) == (["Private research"], ["Private research"], [])
    with get_cached_sqlite_engine().begin() as conn:
        sessions.update_session(conn, sid, scope_id=None, authorization_context=owner)
    assert (titles(owner), titles(viewer)) == (["Private research"], [])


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


def test_a_topic_has_no_context_of_its_own_to_rewrite(topic):
    from storage import context_rewrite

    with get_cached_sqlite_engine().connect() as conn:
        with pytest.raises(restore_points.PointError, match="topic_not_runnable"):
            context_rewrite.head(conn, topic[0])


def test_who_reads_a_topic_in_a_project_does_not_reach_its_show_page(topic, management_http, monkeypatch):
    monkeypatch.setattr("vibe.permissions.resolve_current_instance_ownership", lambda **_: {"instance_id": None, "status": "unbound"})
    sid, _ = topic
    owner, reader = management_http("owner"), management_http("viewer")
    page = f"/api/show-pages/{sid}"
    assert reader("GET", f"/api/sessions/{sid}/messages").status_code == 200  # The words are shared with the Project.

    def answers():
        asked = [("GET", page), ("POST", f"{page}/ensure"), ("POST", f"{page}/availability"), ("GET", f"{page}/access"),
                 ("GET", f"{page}/icon"), ("GET", f"/show/{sid}/"), ("GET", f"/show/{sid}/__show/events")]
        given = [reader(method, path, **({"payload": {"offline": True}} if method == "POST" else {})) for method, path in asked]
        assert {answer.status_code for answer in given} <= {403, 404}
        return [answer.text for answer in given]

    without = answers()
    assert owner("POST", f"{page}/ensure", payload={}).get_json()["session_id"] == sid
    assert answers() == without  # Not even that there is one.
    assert sid in owner("GET", "/api/show-pages").text and sid not in reader("GET", "/api/show-pages").text
    for role, source in (("member", None), ("owner", "organization_group"), ("owner", None)):  # Who manages the instance does.
        assert management_http(role, access_source=source)("GET", page).get_json()["visibility"] == "private"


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


def test_topic_media_follows_current_project_access(topic, monkeypatch):
    from vibe import ui_server
    from vibe.authorization import AuthorizationContext

    with get_cached_sqlite_engine().connect() as conn:
        for role in ("owner", "member", "viewer"):
            monkeypatch.setattr(ui_server, "g", SimpleNamespace(authorization_context=AuthorizationContext(instance_role=role)))
            assert ui_server._request_can_read_media_row(conn, "token", {"session_id": topic[0]})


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
    monkeypatch.setattr(scheduled_tasks, "resolve_session_id_target", lambda _: old)
    with pytest.raises(ValueError, match="agent name is required"):
        cli._resolve_agent_target(agent_name=None, session_id=sid, session_key="", help_command="")


def test_cli_project_and_title_search_follow_the_same_topic_grant(topic, partner):
    from vibe import cli

    sid, pid = topic
    engine = get_cached_sqlite_engine()
    reader = AuthorizationContext(instance_role='viewer', is_remote=True, subject='viewer')
    with engine.begin() as conn:
        root = _topic(conn, partner[0])
        scope = sessions.get_session(conn, sid)['scope_id']

    def found(*flags):
        args = cli.build_parser().parse_args(['session', 'list', *flags])
        return {row['id'] for row in cli._session_list_payload(args, engine=engine)['sessions']}

    assert sid not in found()
    assert found('--project', pid, '--q', 'RESEARCH') == {sid}
    assert found('--q', 'Private research') == {sid, root}
    assert not found('--q', 'Private%')
    with engine.begin() as conn:
        def recent():
            return {row['id']: row['title'] for row in sessions.list_project_sessions_for_cli(
                conn, scope_id=scope, authorization_context=reader)}

        def search():
            return {row['id'] for row in sessions.list_sessions_page(
                conn, title_query='Research', authorization_context=reader).items}

        assert recent() == {sid: 'Private research'} and search() == {sid}
        topic_list_setting.update_settings(conn, {'enabled': False})
        assert not recent() and not search()
        topic_list_setting.update_settings(conn, {'enabled': True})
        projects_service.archive_project(conn, pid)
        assert not recent() and not search()


def test_im_never_discloses_a_topic_id_or_title(topic):
    from core.mention_resolution import render_im_mentions
    from vibe.i18n import t

    sid, _ = topic
    for language in ('en', 'zh'):
        label = t('mention.topic', language)
        for marker in (f'#<{sid}>', f'[link](#<{sid}>)', f'`#<{sid}>`', '#<topk7m2x9qf4c>'):
            assert render_im_mentions(marker, platform='slack', language=language) == label
        assert sid not in render_im_mentions(f'`literal #<{sid}>`', platform='wechat', language=language)


def test_recall_names_the_bound_agent_without_binding_a_runtime(topic, partner):
    from pathlib import Path
    from storage.read_only_query import run_read_only_query

    sid, _ = topic
    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        _answer(conn, sid)
    for view in ('sessions', 'digests'):
        query = f"SELECT agent_name, backend FROM {view} WHERE session_id='{sid}'"
        assert run_read_only_query(query, db_path=Path(engine.url.database), page_request=None).rows == [
            {'agent_name': partner[0].agent.name, 'backend': partner[0].agent.backend}]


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


def test_list_movement_edit_status_only_archive_and_switch_round_trip(topic, management_http, partner, monkeypatch):
    from vibe.sse_broker import broker

    sid, pid = topic
    db = get_cached_sqlite_engine()
    owner = management_http("owner")
    session = f"/api/sessions/{sid}"
    url = "/api/topic-list"
    with db.begin() as conn:
        answer = _answer(conn, sid)
        answer_at = conn.scalar(select(messages.c.created_at).where(messages.c.id == answer))
        message_deliveries.set_draft(conn, sid, "keep me")
    frame = owner("GET", f"{url}?open={pid}:8").get_json()
    row, = frame["open"][pid]["rows"]
    main = owner("GET", "/api/sessions/ses_research").get_json()
    assert row["partner"] == "research" and row["person_id"] == main["id"]
    assert all(row[key] == main[key] for key in ("agent_name", "agent_display_name", "agent_backend", "model", "speed"))
    assert row["sentence"]["text"] == "Independent answer" and row["sentence"]["message_id"] == answer
    assert row["sorted_at"] == answer_at
    assert row["capabilities"] == {"can_chat": True, "can_edit": True, "can_move": True}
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
    with monkeypatch.context() as patch:
        events = []
        patch.setattr(broker, 'publish', lambda kind, data: events.append((kind, data)))
        restored = owner("PATCH", session, payload={"status": "active"}).get_json()
        assert restored["status"] == "active" and restored["project_id"] is None
        assert owner("POST", session + "/restore").get_json()["session"] == restored
        [(kind, event)] = events
        assert (kind, event["event"], event["session_id"]) == ("session.activity", "restored", sid)
    assert restored["last_active_at"] == moved["last_active_at"]
    assert moved["sorted_at"] == _event(sid, event="restored")["sorted_at"] == answer_at
    moved["updated_at"] = restored["updated_at"]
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
    # Its place, name and words stay. What was the partner's own (model, status) went with it.
    left = owner("GET", f"{url}/row/{sid}").get_json()["row"]
    assert left["person_id"] is None and left["partner"] == "research"
    assert all(left[key] == moved[key] for key in ("title", "pinned", "project_id", "sentence", "sorted_at", "capabilities"))
    assert answer in owner("GET", session + "/messages").text
    assert owner("POST", session + "/messages", payload={"text": "no"}).status_code == 409


def test_partner_card_pages_only_live_topics_by_visible_words(topic, partner, management_http):
    """A place page would promote pins and a search would mix partners or cut a tie at the boundary."""
    from storage.agent_session_rows import visible_bot_session_agent_id

    shared, pid = topic
    with get_cached_sqlite_engine().begin() as conn:
        pinned, a, b, ended = [_topic(conn, partner[0]) for _ in range(4)]
        sessions.set_partner_topic_archived(conn, ended, True, authorization_context=instance_owner_context())
        sessions.create_partner_topic(conn, agent_id=visible_bot_session_agent_id(conn, 'ses_main'),
                                      title='Another partner', project_id=pid, opened_from=None)
        for sid, at in [(pinned, '2026-01-01'), (a, '2026-02-01'), (b, '2026-02-01'), (shared, '2026-03-01')]:
            mid = _answer(conn, sid)
            conn.execute(messages.update().where(messages.c.id == mid).values(created_at=at))
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == pinned).values(pinned=1, last_active_at='2099-01-01'))

    owner = management_http('owner')
    url = '/api/topic-list/page?partner=research'
    assert owner('GET', url + '&place=root').status_code == 400
    assert owner('GET', url + '&limit=0').status_code == 400
    first = owner('GET', url).get_json()
    assert first['total'] == 4 and first['next']
    assert [r['id'] for r in first['rows']] == [shared, max(a, b), min(a, b)]
    assert first['rows'][0] == owner('GET', f'/api/topic-list/row/{shared}').get_json()['row']
    assert first['rows'][0]['unread'] == 1
    cursor = owner('GET', url + '&limit=2').get_json()['next']
    tail = owner('GET', f'{url}&cursor={cursor}').get_json()
    assert [r['id'] for r in tail['rows']] == [min(a, b), pinned]
    assert tail['next'] is None and tail['total'] == 4
    assert owner('GET', f'/api/topic-list/page?partner=main&cursor={cursor}').status_code == 400

    reader = management_http('viewer')
    row = reader('GET', f'/api/topic-list/row/{shared}').get_json()['row']
    assert reader('GET', url).get_json() == {'rows': [row], 'next': None, 'total': 1}
    assert owner('PATCH', f'/api/sessions/{shared}', payload={'project_id': None}).status_code == 200
    empty = {'rows': [], 'next': None}
    assert reader('GET', url).get_json() == reader('GET', '/api/topic-list/page?partner=unknown').get_json() == empty
    assert reader('GET', f'{url}&cursor={cursor}').get_json() == empty
    assert owner('PUT', '/api/settings/experimental/topic-list', payload={'enabled': False}).status_code == 200
    assert owner('GET', url).status_code == 409


def test_shared_project_grants_read_only_without_inbox_or_controls(topic, management_http):
    from vibe.authorization import AuthorizationContext, invocation_authority
    from core.web_push_notifications import _badge_count_for_user_key, _owners_hidden_from_session
    from storage import topic_list

    sid, pid = topic
    url = f"/api/sessions/{sid}"
    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        _answer(conn, sid)
        message_deliveries.set_draft(conn, sid, 'owner draft')
    reader = management_http('viewer')
    frame = reader('GET', f'/api/topic-list?open={pid}:5').get_json()
    assert frame['projects'][0]['total'] == 1 and frame['projects'][0]['unread'] == 0
    row, = frame['open'][pid]['rows']
    assert row['id'] == sid and row['partner'] == 'research' and row['unread'] == 0
    assert not any(row['capabilities'].values()) and sid not in frame['unread_projects']
    assert not row['workdir'] and row['metadata'] == {}
    for suffix in ('/draft', '/queue', '/archive-preview'):
        assert reader('GET', url + suffix).status_code in (403, 404)
    assert reader('PUT', url + '/draft', payload={'text': 'change'}).status_code in (403, 404)
    assert reader('GET', f'/api/topic-list/page?place={pid}').get_json()['total'] == 1
    assert reader('GET', f'/api/topic-list/row/{sid}').status_code == 200
    for suffix in ('', '/messages', '/bootstrap', '/messages/find?q=Independent', '/activity'):
        response = reader('GET', url + suffix)
        assert response.status_code == 200, (suffix, response.text)
        assert 'pending_inputs' not in response.text and 'owner draft' not in response.text
        if suffix in ('', '/bootstrap'):
            assert not response.get_json()['capabilities']['can_chat']
    assert 'Independent answer' in reader('GET', url + '/messages').text
    assert sid in reader('GET', '/api/search/messages?q=Independent').text
    assert sid not in reader('GET', '/api/inbox').text
    for verb, suffix, data in [('POST', '/messages', {'text': 'no'}), ('POST', '/mark-read', {}),
                               ('PATCH', '', {'title': 'no'}), ('PATCH', '', {'pinned': True}),
                               ('PATCH', '', {'project_id': None}), ('DELETE', '', {})]:
        assert reader(verb, url + suffix, payload=data).status_code in (403, 404)
    context = AuthorizationContext(instance_role='viewer', is_remote=True, subject='reader',
                                   instance_access_source='organization_group')
    assert _event(sid, context=context, event='updated')['project_id'] == pid
    assert _event(sid, context=context, kind='message.new', text='answer')['text'] == 'answer'
    assert _event(sid, context=context, kind='message.updated', text='answer')['text'] == 'answer'
    assert _event(sid, context=context, kind='session.status', agent_status='running')['agent_status'] == 'running'
    for event in ('inbox.session.updated', 'inbox.unread.changed'):
        assert _event(sid, context=context, kind=event) is None
    with engine.connect() as conn, invocation_authority(context):
        assert who.Roster(conn, None, datetime.now(timezone.utc)).snapshot(session_id=sid)['session']['partner'] == 'research'
        assert sessions.get_session(conn, sid)['partner'] == 'research'
        contexts = {'reader': context}
        assert _owners_hidden_from_session(conn, session_id=sid, user_keys=['reader'], contexts=contexts) == ['reader']
        assert not _badge_count_for_user_key(conn, user_key='reader', contexts=contexts, preferences={})
    with engine.begin() as conn:
        with pytest.raises(topic_list.ListError) as denied:
            topic_list.move(conn, context, sid, {'project_id': None}, (None, None))
        assert denied.value.status in (403, 404)
    assert sid in management_http('owner')('GET', '/api/inbox').text


@pytest.mark.parametrize('role,source', [('member', 'email'), ('member', 'organization_group'), ('owner', 'organization_group')])
def test_who_manages_the_instance_has_in_a_topic_what_the_owner_has(topic, management_http, monkeypatch, role, source):
    """Also outside a Project. Only the one unsent text a chat has room for stays its Owner's (test_draft_owner)."""
    from vibe import internal_client

    async def wake(*_, **__):
        return {'status_code': 202, 'body': {'ok': True}}

    monkeypatch.setattr(internal_client, 'dispatch_async', wake)
    sid, pid = topic
    url = f'/api/sessions/{sid}'
    with get_cached_sqlite_engine().begin() as conn:
        _answer(conn, sid)
    assert management_http('owner')('PATCH', url, payload={'project_id': None}).status_code == 200
    manager = management_http(role, access_source=source)
    assert sid in manager('GET', '/api/inbox').text and sid in manager('GET', '/api/search/messages?q=Independent').text
    for suffix in ('', '/messages', '/bootstrap', '/queue', '/activity', '/archive-preview'):
        assert manager('GET', url + suffix).status_code == 200, suffix
    assert manager('GET', url + '/bootstrap').get_json()['capabilities']['can_chat']
    for verb, suffix, data in [('POST', '/messages', {'text': 'And the rest?'}), ('POST', '/mark-read', {}),
                               ('PATCH', '', {'title': 'Ours'}), ('PATCH', '', {'pinned': True}),
                               ('PATCH', '', {'project_id': pid, 'confirm_shared': True}), ('DELETE', '', {})]:
        answer = manager(verb, url + suffix, payload=data)
        assert answer.status_code in (200, 202), (verb, suffix, answer.text)
    # He ended it above. His words there bring it back, as the owner's do.
    ended = manager('GET', url).get_json()
    assert ended['status'] == 'archived' and ended['restorable'] is True
    assert manager('POST', url + '/messages', payload={'text': 'One more'}).status_code == 202
    assert manager('GET', url).get_json()['status'] == 'active' and manager('DELETE', url).status_code == 200
    who_reads = AuthorizationContext(instance_role=role, is_remote=True, subject='manager', instance_access_source=source)
    for kind in ('queue.updated', 'session.activity', 'inbox.session.updated'):
        assert _event(sid, context=who_reads, kind=kind) is not None, kind


def test_live_reader_follows_confirmed_placement_revocation_and_project_archive(topic, management_http):
    from storage import project_access_service as access
    from vibe.authorization import AuthorizationContext

    sid, pid = topic
    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        _answer(conn, sid)
    owner, reader = management_http('owner'), management_http('viewer')
    context = AuthorizationContext(instance_role='viewer', email='viewer@example.com')
    url = f'/api/sessions/{sid}'

    def check(allowed):
        for suffix in ('', '/messages', '/bootstrap', '/activity', '/messages/find?q=Independent'):
            assert reader('GET', url + suffix).status_code == (200 if allowed else 404)
        assert (reader('GET', f'/api/topic-list/row/{sid}').status_code == 200) == allowed
        assert (sid in reader('GET', '/api/search/messages?q=Independent').text) == allowed
        assert bool(_event(sid, context=context, kind='message.new', text='answer')) == allowed

    check(True)
    assert owner('PATCH', url, payload={'project_id': None}).status_code == 200
    check(False)
    member = management_http('member')
    assert member('GET', url).status_code == 200 and sid in member('GET', '/api/search/messages?q=Independent').text
    assert _event(sid, context=context, event='moved', previous_project_id=None, project_id=pid) is None
    assert _event(sid, context=context, event='moved', previous_project_id=pid, project_id=None) == {
        'event': 'moved', 'session_id': sid, 'previous_project_id': pid}
    assert owner('PATCH', url, payload={'project_id': pid}).get_json()['code'] == 'project_shared'
    check(False)
    assert owner('PATCH', url, payload={'project_id': pid, 'confirm_shared': True}).status_code == 200
    check(True)
    assert _event(sid, context=context, event='moved', previous_project_id=None, project_id=pid) == {
        'event': 'moved', 'session_id': sid, 'project_id': pid}
    with engine.begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': False})
    check(False)
    with engine.begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': True})
        access.apply_project_access_intent(conn, {'project_id': pid, 'mode': 'restricted', 'revision': 1,
            'bindings': [{'principal_kind': 'email', 'principal_value': 'viewer@example.com', 'access_role': 'editor'}]})
    check(True)
    assert reader('PATCH', url, payload={'title': 'no'}).status_code in (403, 404)
    with engine.begin() as conn:
        access.apply_project_access_intent(conn, {'project_id': pid, 'mode': 'restricted', 'revision': 2, 'bindings': []})
    check(False)
    assert _event(sid, context=context, event='moved', previous_project_id=pid, project_id=None) is None
    with engine.begin() as conn:
        projects_service.archive_project(conn, pid)
    check(False)


def test_work_in_a_topic_does_not_move_the_main_inbox_card(topic, partner, management_http):
    from storage import messages_service, topic_list

    sid, pid = topic
    main = partner[0].session_id
    with get_cached_sqlite_engine().begin() as conn:
        for room, author, kind, at in [
            (main, 'agent', 'result', '2026-12-10T12:00:00Z'),
            (sid, 'agent', 'result', '2026-12-10T12:05:00Z'),
            (sid, 'user', 'user', '2026-12-10T12:10:00Z'),
            (main, 'agent', 'assistant', '2026-12-10T13:00:00Z'),
        ]:
            row = messages_service.append(conn, scope_id=None, session_id=room, platform='avibe',
                                          author=author, message_type=kind, text=kind)
            conn.execute(messages.update().where(messages.c.id == row['id']).values(created_at=at))
        page = topic_list.snapshot(conn, instance_owner_context(), place=pid)
        assert page['rows'][0]['sorted_at'] == '2026-12-10T12:10:00Z'
    cards = management_http('owner')('GET', '/api/inbox').get_json()['sessions']
    assert [(r['session_id'], r['last_activity_at'], r['last_message_author']) for r in cards
            if r['session_id'] in (main, sid)] == [
        (sid, '2026-12-10T12:10:00Z', 'user'), (main, '2026-12-10T12:00:00Z', 'agent')]


def test_owner_inbox_unread_badge_and_push(topic, management_http):
    from core.web_push_notifications import _badge_count_for_user_key, _owners_hidden_from_session
    from storage import messages_service

    sid, pid = topic
    with get_cached_sqlite_engine().begin() as conn:
        _answer(conn, sid)
        assert sid in messages_service.unread_counts_by_session(conn, platform="avibe", topics=True)
        contexts = {"self": instance_owner_context()}
        assert _owners_hidden_from_session(conn, session_id=sid, user_keys=["self"], contexts=contexts) == []
        assert _badge_count_for_user_key(conn, user_key="self", contexts=contexts, preferences={}) == 1
    owner = management_http("owner")
    assert sid in owner("GET", "/api/inbox").text
    assert _event(sid, kind="inbox.session.updated") is not None
    frame = owner("GET", f"/api/topic-list?open={pid}:5").get_json()
    assert frame["projects"][0]["unread"] == frame["open"][pid]["rows"][0]["unread"] == 1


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
