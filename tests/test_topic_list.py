"""Workbench placement, authorization and the one Inbox count."""
from contextlib import contextmanager
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select

from storage import messages_service, projects_service, topic_list, topic_list_setting, workbench_sessions_service as sessions
from storage import project_access_service as access
from storage.models import agent_events, agent_sessions, messages, scopes
from tests.test_core_services_sessions import isolated_state  # noqa: F401
from vibe.authorization import AuthorizationContext, instance_owner_context
from vibe.network_position import BindingState
from vibe.ui_server import _workbench_payload_for_delivery
from storage.db import get_cached_sqlite_engine
from tests.test_member_management_parity import management_http  # noqa: F401


def test_only_owner_changes_the_instance_flag(management_http, monkeypatch):
    from vibe.sse_broker import broker

    path = "/api/settings/experimental/topic-list"
    changes = []
    monkeypatch.setattr(broker, "publish", lambda kind, data: changes.append((kind, data)))
    for role in ("viewer",):
        client = management_http(role)
        for verb in ("GET", "PUT"):
            assert client(verb, path, payload={"enabled": True}).status_code == 403
    member = management_http("member")
    assert member("GET", path).get_json() == {"enabled": False}
    owner = management_http("owner")
    assert "topic_list" not in owner("GET", "/api/session").get_json()
    assert owner("GET", path).get_json() == {"enabled": False}
    assert member("PUT", path, payload={"enabled": 1}).status_code == 400
    assert not changes
    assert member("PUT", path, payload={"enabled": True}).get_json() == {"enabled": True}
    assert changes == [("experiments.changed", {"topic_list": True})]
    assert management_http("viewer")("GET", "/api/session").get_json()["topic_list"] is True


def test_root_chat_requires_explicit_null_and_root_access(management_http, tmp_path):
    owner = management_http('owner')
    url = '/api/sessions'
    missing = owner('POST', url, payload={})
    assert missing.status_code == 400 and missing.get_json() == {'error': 'project_id is required'}
    assert owner('POST', url, payload={'project_id': None}).content == missing.content
    with get_cached_sqlite_engine().begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': True})
        project = _create(conn, tmp_path / 'restricted')
    for payload in ({}, {'project_id': ''}, {'project_id': ' '}):
        response = owner('POST', url, payload=payload)
        assert response.status_code == 400 and response.content == missing.content
    viewer = management_http('viewer')
    assert viewer('POST', url, payload={'project_id': None}).status_code == 403
    with get_cached_sqlite_engine().begin() as conn:
        access.apply_project_access_intent(conn, {
            'project_id': project['id'], 'mode': 'restricted', 'revision': 1,
            'bindings': [{'principal_kind': 'email', 'principal_value': 'viewer@example.com', 'access_role': 'editor'}],
        })
    assert viewer('POST', url, payload={'project_id': None}).status_code == 403
    assert not owner('GET', '/api/topic-list').get_json()['root']['rows']


@pytest.mark.parametrize('role', ['member', 'owner'])
def test_root_chat_create_and_dispatch_without_project(management_http, tmp_path, monkeypatch, role):
    """Creation, unlike a move, must supply a durable workdir even without a scope."""
    from core.vibe_agents import VibeAgentStore
    from storage import sessions_service
    from tests.test_topic_moves import _request
    from vibe import internal_client
    from vibe.sse_broker import broker

    store = VibeAgentStore()
    try:
        store.ensure_builtin_default_agents(['codex', 'claude'])
        store.set_default_agent_name('codex')
    finally:
        store.close()
    engine = get_cached_sqlite_engine()
    topic_list_setting.apply(engine, {'enabled': True})
    client = management_http(role)
    from pathlib import Path
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(sessions_service, '_runtime_default_workdir', lambda: '/tmp/short-lived')
    events = []
    monkeypatch.setattr(broker, 'publish', lambda kind, data: events.append((kind, data)))
    payload = {'project_id': None, 'title': 'Standalone'}
    if role == 'member':
        payload['agent_name'] = 'claude'
    response = client('POST', '/api/sessions', payload=payload)
    assert response.status_code == 201, response.get_json()
    chat = response.get_json()
    sid = chat['id']
    assert chat['project_id'] is chat['scope_id'] is None and chat['title'] == 'Standalone'
    assert chat['agent_name'] == payload.get('agent_name', 'codex')
    folder = tmp_path / 'work'
    assert folder.is_dir()
    created, = [data for kind, data in events if kind == 'session.activity' and data['event'] == 'created']
    assert created['session_id'] == sid and _event('session.activity', created)['project_id'] is None
    row, = client('GET', '/api/topic-list').get_json()['root']['rows']
    assert row['id'] == sid and row['project_id'] is None
    calls = []

    async def dispatch(data):
        calls.append(_request(data['session_id'], chat['agent_backend']))
        return {'status_code': 202, 'body': {'delivery_state': 'queued'}}

    monkeypatch.setattr(internal_client, 'dispatch_async', dispatch)
    sent = client('POST', f'/api/sessions/{sid}/messages', payload={'text': 'start'})
    assert sent.status_code == 202, sent.get_json()
    first, = calls
    assert str(first.working_path) == str(folder)
    assert first.context.platform_specific['agent_run_target']['project_base'] is None
    with engine.begin() as conn:
        _answer(conn, sid, 'uniquereply')
    for enabled in (False, True):
        topic_list_setting.apply(engine, {'enabled': enabled})
        assert client('GET', f'/api/sessions/{sid}').get_json()['project_id'] is None
        assert sid in {r['session_id'] for r in client('GET', '/api/inbox').get_json()['sessions']}
        assert sid in {r['session_id'] for r in client('GET', '/api/search/messages?q=uniquereply').get_json()['sessions']}


def test_unscoped_page_keeps_root_access_pins_and_inbox_counts_when_disabled(management_http, tmp_path):
    owner, member, viewer = (management_http(role) for role in ("owner", "member", "viewer"))
    url = "/api/sessions?unscoped=1"
    empty = {"sessions": [], "next_before_id": None}
    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        project = _create(conn, tmp_path / "placed")
        placed = _chat(conn, project)
        pinned, latest, lower_id, higher_id = sorted(_chat(conn) for _ in range(4))
        _answer(conn, pinned, "one")
        _answer(conn, pinned, "two")
        _answer(conn, latest, "already read", read_at="2026-03-02")
        c = agent_sessions.c
        conn.execute(agent_sessions.update().where(c.id == pinned).values(pinned=1, last_active_at="2026-01-01"))
        conn.execute(agent_sessions.update().where(c.id == latest).values(last_active_at="2026-03-01"))
        conn.execute(agent_sessions.update().where(c.id.in_([lower_id, higher_id])).values(
            last_active_at=None, created_at="2026-02-01"))
        topic_list_setting.update_settings(conn, {"enabled": True})
    assert member("GET", url).get_json() == empty
    frame = member("GET", "/api/topic-list").get_json()
    expected = [pinned, latest, higher_id, lower_id]
    assert {row["id"] for row in frame["root"]["rows"]} == set(expected)
    with engine.begin() as conn:
        topic_list_setting.update_settings(conn, {"enabled": False})
    assert viewer("GET", url).get_json() == empty
    assert owner("GET", f"{url}&project_id={project['id']}").get_json() == empty
    assert placed in {s["id"] for s in owner("GET", "/api/sessions").get_json()["sessions"]}
    inbox = member("GET", "/api/inbox").get_json()["unread_by_session"]
    assert inbox[pinned] == 2 and inbox.get(latest, 0) == 0
    cursor = ""
    for sid in expected:
        page = member("GET", f"{url}&limit=1&before_id={cursor}").get_json()
        row, = page["sessions"]
        assert row["id"] == sid and row["unread"] == inbox.get(sid, 0)
        cursor = page["next_before_id"]
        assert cursor == sid
    assert member("GET", f"{url}&before_id={cursor}").get_json() == empty
    assert [s["id"] for s in owner("GET", url).get_json()["sessions"]] == expected


def test_root_chat_uses_non_temp_default(monkeypatch):
    from storage import sessions_service

    monkeypatch.setattr(sessions_service, '_runtime_default_workdir', lambda: '/tmp-sibling/work')
    assert sessions_service.root_chat_workdir() == '/tmp-sibling/work'


def test_first_frame_and_its_continuations(management_http, tmp_path):
    owner = management_http("owner")
    url = "/api/topic-list"
    assert owner("GET", url).status_code == 409
    with get_cached_sqlite_engine().begin() as conn:
        topic_list_setting.update_settings(conn, {"enabled": True})
        project = projects_service.create_project(conn, str(tmp_path))
        pid = project["id"]
        scope = project["scope_id"]
        chat = sessions.create_session(conn, scope_id=scope, agent_backend="codex")
        answer = messages_service.append(conn, platform="avibe", session_id=chat["id"], scope_id=scope,
                                         author="agent", message_type="result", text="\n## Answer\nMore")
    assert owner("GET", "/api/session").get_json()["topic_list"] is True
    snapshot = owner("GET", f"{url}?open={pid}:5").get_json()
    row, = snapshot["open"][pid]["rows"]
    assert row["sentence"]["text"] == "Answer"
    assert row["sentence"]["message_id"] == answer["id"]
    assert snapshot["unread_projects"] == {chat["id"]: pid}
    assert row["unread"] == snapshot["projects"][0]["unread"] == 1
    assert owner("GET", f"{url}/page?place={pid}").get_json()["rows"] == [row]
    assert owner("GET", f"{url}/row/{chat['id']}").get_json() == {"row": row}
    session_url = f"/api/sessions/{chat['id']}"
    assert owner("PATCH", session_url, payload={"project_id": None, "title": "x"}).status_code == 400
    moved = owner("PATCH", session_url, payload={"project_id": None}).get_json()["row"]
    assert moved["project_id"] is None and moved["unread"] == 1
    assert owner("PATCH", session_url, payload={"scope_id": scope}).status_code == 400
    refused = owner("PATCH", session_url, payload={"project_id": pid})
    assert (refused.status_code, refused.get_json()["code"]) == (409, "project_shared")
    accepted = owner("PATCH", session_url, payload={"project_id": pid, "confirm_shared": True})
    assert accepted.get_json()["row"]["project_id"] == pid
    with get_cached_sqlite_engine().begin() as conn:
        sid = _chat(conn)
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == sid).values(session_anchor=chat["id"]))
    collision = owner("PATCH", f"/api/sessions/{sid}", payload={"project_id": pid, "confirm_shared": True})
    assert (collision.status_code, collision.get_json()["code"]) == (409, "anchor_conflict")
    assert owner("GET", f"{url}/row/{sid}").get_json()["row"]["project_id"] is None
    assert management_http("viewer")("PATCH", session_url, payload={"project_id": None}).status_code == 403


@pytest.mark.parametrize("role", ["viewer", "member", "owner"])
def test_everyone_who_can_move_a_topic_to_root_can_still_read_it(management_http, tmp_path, role):
    client = management_http(role)
    with get_cached_sqlite_engine().begin() as conn:
        topic_list_setting.update_settings(conn, {"enabled": True})
        sid = _chat(conn, _create(conn, tmp_path / "placed"))
    path = f"/api/topic-list/row/{sid}"
    before = client("GET", path).get_json()["row"]
    response = client("PATCH", f"/api/sessions/{sid}", payload={"project_id": None})
    if role == "viewer":
        assert not before["capabilities"]["can_move"] and response.status_code == 403
        assert client("GET", path).get_json()["row"] == before
        return
    assert before["capabilities"]["can_move"] and response.status_code == 200
    moved = response.get_json()["row"]
    assert moved["project_id"] is None and moved["id"] == sid
    assert client("GET", path).get_json()["row"] == moved
    assert client("GET", "/api/topic-list").get_json()["root"]["rows"] == [moved]
    assert client("GET", "/api/topic-list/page?place=root").get_json()["rows"] == [moved]


def test_uncertain_pairing_cannot_commit_or_announce_a_return(management_http, tmp_path, monkeypatch):
    from vibe import network_position
    from vibe.sse_broker import broker

    client = management_http("owner")
    path = "/api/settings/experimental/topic-list"
    assert client("PUT", path, payload={"enabled": True}).status_code == 200
    with get_cached_sqlite_engine().begin() as conn:
        sid = _chat(conn, _create(conn, tmp_path / "placed"))
        sessions.update_session(conn, sid, scope_id=None)
    changes = []
    monkeypatch.setattr(broker, "publish", lambda kind, data: changes.append(kind))
    monkeypatch.setattr(network_position, "position_snapshot", lambda: (None, BindingState.UNAVAILABLE))
    refusal = client("PUT", path, payload={"enabled": False})
    assert (refusal.status_code, refusal.get_json()) == (503, {"code": "unavailable"})
    assert client("GET", path).get_json() == {"enabled": True}
    assert client("GET", "/api/topic-list").get_json()["root"]["rows"][0]["id"] == sid
    assert "experiments.changed" not in changes


def test_disabled_rejects_new_reads_and_move_but_keeps_the_scope_edit(management_http, tmp_path):
    owner = management_http("owner")
    with get_cached_sqlite_engine().begin() as conn:
        sid = _chat(conn, _create(conn, tmp_path / "old"))
    url = f"/api/sessions/{sid}"
    for response in (owner("GET", "/api/topic-list/page?place=root"), owner("GET", f"/api/topic-list/row/{sid}"),
                     owner("PATCH", url, payload={"project_id": None})):
        assert (response.status_code, response.get_json()["code"]) == (409, "topic_list_disabled")
    legacy = owner("PATCH", url, payload={"scope_id": None})
    assert legacy.status_code == 200 and legacy.get_json()["scope_id"] is None


def test_viewer_has_no_root_rows_pages_or_unread_map_entries(management_http):
    viewer = management_http("viewer")
    with get_cached_sqlite_engine().begin() as conn:
        topic_list_setting.update_settings(conn, {"enabled": True})
        sid = _chat(conn)
        _answer(conn, sid, "private")
    frame = viewer("GET", "/api/topic-list?open=root:30").get_json()
    assert frame["root"] == {"total": 0, "unread": 0, "unread_rest": 0, "rows": [], "next": None}
    assert sid not in frame["unread_projects"]
    assert viewer("GET", "/api/topic-list/page?place=root").status_code == 404
    assert viewer("GET", f"/api/topic-list/row/{sid}").status_code == 404


def test_personal_pairing_does_not_mean_shared_until_another_reader_is_current(isolated_state):
    from storage.models import remote_access_authorizations as auth

    cloud = SimpleNamespace(instance_kind="personal", instance_id="paired")
    binding = (SimpleNamespace(remote_access=SimpleNamespace(vibe_cloud=cloud)), BindingState.BOUND)
    with get_cached_sqlite_engine().begin() as conn:
        pid = _create(conn, isolated_state / "p")["id"]
        for name, source, state, expiry in [("one", "owner", "current", None), ("two", "member", "stale", None),
                                             ("third", "member", "current", 1)]:
            conn.execute(auth.insert().values(id=name, instance_id="paired", subject=name, created_at=1,
                         scope_kind="instance", scope_ref="paired",
                         claims_json=json.dumps({"vibe_instance_access_source": source}),
                         authorization_state=state, expires_at=expiry))
        assert not topic_list.shared(conn, pid, binding)
        conn.execute(auth.update().where(auth.c.id == "two").values(authorization_state="current"))
        assert topic_list.shared(conn, pid, binding)
        assert not topic_list.shared(conn, pid, (None, BindingState.UNBOUND))


def test_omitted_chats_are_not_addressable_or_movable(isolated_state):
    from storage.settings_service import upsert_scope

    db, owner = get_cached_sqlite_engine(), instance_owner_context()
    with db.begin() as conn:
        topic_list_setting.update_settings(conn, {"enabled": True})
        project = _create(conn, isolated_state / "p")
        room = upsert_scope(conn, platform="slack", scope_type="channel", native_id="C1", now="2026-01-01")
        im, hidden, archived, closed = _chat(conn), _chat(conn, visibility="background"), _chat(conn), _chat(conn, project)
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == im).values(scope_id=room))
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == archived).values(status="archived"))
        projects_service.archive_project(conn, project["id"])
        bot, system = "ses_main", "ses-workspace-notices"
        for reserved in (bot, system):
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == _chat(conn)).values(
                id=reserved, session_anchor=reserved))
        for sid in (im, hidden, archived, closed, bot, system):
            _answer(conn, sid, "not here")
            with pytest.raises(topic_list.ListError, match="not_found"):
                topic_list.read_row(conn, owner, sid)
            with pytest.raises(topic_list.ListError, match="not_in_list"):
                topic_list.move(conn, owner, sid, {"project_id": None}, None)
        frame = topic_list.snapshot(conn, owner)
        assert not frame["unread_projects"] and not frame["root"]["rows"]
        standalone = _chat(conn)
        with pytest.raises(topic_list.ListError, match="project_archived"):
            topic_list.move(conn, owner, standalone, {"project_id": project["id"]}, None)
        topic_list_setting.update_settings(conn, {"enabled": False})
        topic = _chat(conn)
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == topic).values(visibility="topic"))
        page = sessions.list_sessions(conn, unscoped=True, status="all", authorization_context=owner)
        assert [row["id"] for row in page["sessions"]] == [standalone]


def _create(conn, folder):
    folder.mkdir()
    return projects_service.create_project(conn, str(folder))


def _chat(conn, project=None, **kwargs):
    return sessions.create_session(conn, scope_id=project["scope_id"] if project else None,
                                   agent_backend="codex", **kwargs)["id"]


def _answer(conn, sid, text, **fields):
    return messages_service.append(conn, scope_id=None, session_id=sid, platform="avibe", author="agent",
                                   text=text, message_type=fields.pop("kind", "result"), **fields)["id"]


def _event(kind, data, context=None):
    projected = _workbench_payload_for_delivery(context or instance_owner_context(), kind,
                                               json.dumps({"type": kind, "data": data}))
    return json.loads(projected)["data"] if projected else None


def test_visible_clock_across_turn_styles_and_live_reads(isolated_state):
    db, owner = get_cached_sqlite_engine(), instance_owner_context()
    with db.begin() as conn:
        topic_list_setting.update_settings(conn, {"enabled": True})
        sid, empty = _chat(conn), _chat(conn)
        conn.execute(agent_sessions.update().where(agent_sessions.c.id.in_([sid, empty])).values(
            created_at='2026-01-01', last_active_at='2026-06-30'))
        _answer(conn, empty, 'only work', kind='assistant')
        for kind, text, at in [('result', 'ordinary final', '2026-02-01'), ('result', 'sent explicitly', '2026-03-01'),
                               ('assistant', 'hidden final', '2026-04-01'), ('assistant', 'silent turn', '2026-05-01')]:
            mid = _answer(conn, sid, text, kind=kind)
            conn.execute(messages.update().where(messages.c.id == mid).values(created_at=at))
        conn.execute(messages.update().where(messages.c.content_text == 'sent explicitly').values(
            updated_at='2026-06-01', content_text='edited'))
        card = messages_service.get_inbox_session(conn, sid)
        assert card['last_activity_at'] == card['preview_at'] == '2026-03-01'
        assert card['preview_text'] == 'edited'
        rows = topic_list.snapshot(conn, owner)['root']['rows']
        assert [(row['id'], row['sorted_at']) for row in rows] == [(sid, '2026-03-01'), (empty, '2026-01-01')]
        assert topic_list.read_row(conn, owner, sid)['row']['sorted_at'] == '2026-03-01'
    assert _event('inbox.session.updated', card)['sorted_at'] == '2026-03-01'
    assert _event('session.activity', {'session_id': sid, 'event': 'updated'})['sorted_at'] == '2026-03-01'


def test_page_key_survives_moves_and_the_last_page_does_not_recount_earlier_unread(isolated_state):
    db, owner = get_cached_sqlite_engine(), instance_owner_context()
    with db.begin() as conn:
        topic_list_setting.update_settings(conn, {"enabled": True})
        a, b = [_create(conn, isolated_state / name) for name in ("a", "b")]
        conn.execute(scopes.update().values(first_seen_at="2026-01-01"))
        projects_service._save_project_order(conn, [])  # A legacy home with no manual order.
        ids = sorted(_chat(conn, a) for _ in range(7))
        for sid in ids:
            _answer(conn, sid, "line")
        _answer(conn, ids[0], "second")
        for _ in range(6):
            _chat(conn)
        conn.execute(agent_sessions.update().where(agent_sessions.c.id.in_(ids)).values(
            last_active_at="2026-03-01", created_at="2026-03-01"))
        conn.execute(messages.update().where(messages.c.session_id.in_(ids)).values(created_at="2026-03-01"))
        conn.execute(agent_sessions.update().where(agent_sessions.c.id.in_(ids[:3])).values(pinned=1))
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == ids[0]).values(
            metadata_json="not json", last_active_at=None))
        pid = a["id"]
        first = topic_list.snapshot(conn, owner, opened=[f"{pid}:2"])
        assert len(first["root"]["rows"]) == 5
        assert [p["id"] for p in first["projects"]] == sorted([pid, b["id"]])
        page = first["open"][pid]
        assert [r["id"] for r in page["rows"]] == [ids[2], ids[1]] and page["unread_rest"] == 6
        sessions.update_session(conn, ids[1], scope_id=b["scope_id"], pinned=False)
        tail = topic_list.snapshot(conn, owner, place=pid, cursor=page["next"], limit="2")
        assert [r["id"] for r in tail["rows"]] == [ids[0], ids[6]]
        assert tail["rows"][0]["sorted_at"] == "2026-03-01"
        assert (tail["unread_rest"], tail["total"], tail["unread"]) == (3, 6, 7)
        last = topic_list.snapshot(conn, owner, place=pid, cursor=tail["next"])
        assert (last["unread_rest"], last["next"]) == (0, None)
        with pytest.raises(topic_list.ListError, match="invalid_cursor"):
            topic_list.snapshot(conn, owner, place=b["id"], cursor=page["next"])


def test_first_delivery_after_failed_subscribe_primes_the_flag_once(isolated_state, monkeypatch):
    db = get_cached_sqlite_engine()
    with db.begin() as conn:
        topic_list_setting.update_settings(conn, {"enabled": True})
        sid = _chat(conn)
    with monkeypatch.context() as m:
        def unavailable(conn):
            raise RuntimeError("busy")
        m.setattr(topic_list_setting, "enabled", unavailable)
        with pytest.raises(RuntimeError, match="busy"):
            topic_list_setting.subscribe(db)
    data = _event("session.activity", {"session_id": sid, "event": "user_message"})
    assert data["project_id"] is None and data["sorted_at"]
    with event_counter(db) as queries:
        topic_list_setting.subscribe(db)
    assert not queries


def test_real_inbox_rows_outside_the_list_keep_only_their_inbox_placement(isolated_state):
    from core.bots import BotService
    from storage.agent_session_rows import resolve_workspace_notice_session

    db = get_cached_sqlite_engine()
    topic_list_setting.apply(db, {"enabled": True})
    with BotService() as service:
        bot = service.ensure_main_bot().session_id
    with db.begin() as conn:
        notice = resolve_workspace_notice_session(conn)
        project = _create(conn, isolated_state / "old")
        chat = _chat(conn, project)
        projects_service.archive_project(conn, project["id"])
        for sid in (bot, notice, chat):
            _answer(conn, sid, "answer")
    for sid in (bot, notice, chat):
        with db.connect() as conn:
            row = messages_service.get_inbox_session(conn, sid)
        assert row and "project_id" in row
        event = _event("inbox.session.updated", row)
        assert event["project_id"] == row["project_id"]
        assert "sorted_at" not in event and "sentence" not in event


def test_sentences_never_repeat_mention_tokens_or_stored_private_labels(isolated_state):
    db = get_cached_sqlite_engine()
    topic_list_setting.apply(db, {"enabled": True})
    with db.begin() as conn:
        sid = _chat(conn)
        _answer(conn, sid, "@<bot:product> `#<sesprivate>` #sesabc\nReady @<agent:worker>\nnext",
                content={"references": [{"kind": "bot", "handle": "product", "display_name": "stale"}]})
        sentence = topic_list.read_row(conn, instance_owner_context(), sid)["row"]["sentence"]
    assert sentence["text"] == "Ready"
    assert _event("inbox.session.updated", {"session_id": sid})["sentence"] == sentence


def test_only_current_result_and_only_list_chats_gain_live_fields(isolated_state):
    db, owner = get_cached_sqlite_engine(), instance_owner_context()
    with db.begin() as conn:
        p = _create(conn, isolated_state / "p")
        chat, hidden = _chat(conn, p), _chat(conn, p, visibility="background")
        original = _answer(conn, chat, "\n\n**Useful** [answer](https://example.org)\nnext", content={"revision": 2})
        withdrawn = _answer(conn, chat, "", content={"withdrawn": True, "revision": 3}, read_at="2026-01-01")
        _answer(conn, chat, "internal note", kind="assistant")
        _answer(conn, hidden, "secret")
        conn.execute(messages.update().where(messages.c.id == withdrawn).values(delivered_at="2099-01-01"))
    data = {"session_id": chat, "preview_text": "old", "summary": {"text": "old"}}
    topic_list_setting.subscribe(db)
    with event_counter(db) as reads:
        assert _event("inbox.session.updated", data) == data
        assert _event("session.activity", {**data, "event": "agent_activity"}) == {**data, "event": "agent_activity"}
    assert not reads
    topic_list_setting.apply(db, {"enabled": True})
    with db.connect() as conn:
        row = topic_list.read_row(conn, owner, chat)["row"]
        for sid in (hidden, "absent"):
            with pytest.raises(topic_list.ListError, match="not_found"):
                topic_list.read_row(conn, owner, sid)
    assert row["sentence"]["message_id"] == original
    assert row["sentence"]["text"] == "Useful answer" and row["sentence"]["revision"] == 2
    assert _event("inbox.session.updated", data)["sentence"] == row["sentence"]
    assert _event("inbox.session.updated", {"session_id": hidden}) == {"session_id": hidden}
    for name in ("created", "updated", "archived"):
        for sid in (hidden, "ses_main"):
            event = _event("session.activity", {"event": name, "session_id": sid})
            assert not event or "project_id" not in event
    unread = _event("inbox.unread.changed", {"session_id": chat})
    assert unread["unread_projects"] == {chat: p["id"]}
    for name in ("created", "updated", "user_message", "agent_activity", "show_event"):
        with event_counter(db) as reads:
            fields = _event("session.activity", {"session_id": chat, "event": name})
        assert fields["project_id"] == p["id"] and fields["sorted_at"] == row["sorted_at"]
        assert len(reads) == 1
    with db.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == chat).values(status="archived"))
    assert _event("session.activity", {"session_id": chat, "event": "archived"})["project_id"] == p["id"]
    assert _event("inbox.session.updated", data) == data


def _restrict(conn, project, names):
    access.apply_project_access_intent(conn, {
        "project_id": project["id"], "mode": "restricted", "revision": 1,
        "bindings": [{"principal_kind": "email", "principal_value": f"{name}@example.org", "access_role": "viewer"}
                     for name in names],
    })


def test_moved_discloses_only_the_recipients_side(isolated_state):
    db = get_cached_sqlite_engine()
    topic_list_setting.apply(db, {"enabled": True})
    with db.begin() as conn:
        old, new = [_create(conn, isolated_state / name) for name in ("old", "new")]
        _restrict(conn, old, ["loses", "both"])
        _restrict(conn, new, ["gains", "both"])
        sid = _chat(conn, old)
        _answer(conn, sid, "answer", content={"revision": 2})
        member = AuthorizationContext(instance_role="member")
        _, moved = topic_list.move(conn, member, sid, {"project_id": new["id"]}, (None, BindingState.UNBOUND))
    minimal = {"session_id": sid, "event": "moved"}
    for name, expected in [("loses", dict(minimal, previous_project_id=old["id"])),
                           ("gains", dict(minimal, project_id=new["id"])), ("both", moved), ("neither", None)]:
        viewer = AuthorizationContext(instance_role="viewer", email=f"{name}@example.org")
        assert _event("session.activity", dict(moved, title="private", scope_id=new["scope_id"]), viewer) == expected
        with db.begin() as conn:
            page = topic_list.snapshot(conn, viewer, opened=[f"{new['id']}:1"])
            assert (sid in page["unread_projects"]) == (name in {"gains", "both"})
            if name in {"gains", "both"}:
                row = page["open"][new["id"]]["rows"][0]
                assert not any(row["capabilities"].values())
                assert "revision" not in row["sentence"]
                event = _event("inbox.session.updated", {"session_id": sid}, viewer)
                assert event["sentence"] == row["sentence"]
            with pytest.raises(topic_list.ListError, match="forbidden"):
                topic_list.move(conn, viewer, sid, {"project_id": None}, None)
    for context in (member, instance_owner_context()):
        assert _event("session.activity", moved, context) == moved
        assert _event("session.activity", dict(moved, project_id=None), context)["project_id"] is None


def test_switch_round_trip_respects_manual_moves_and_keeps_work_running(isolated_state):
    db = get_cached_sqlite_engine()
    binding = (None, BindingState.UNBOUND)
    with db.begin() as conn:
        topic_list_setting.update_settings(conn, {"enabled": True}, binding=binding)
        old, other = [_create(conn, isolated_state / name) for name in ("old", "other")]
        running, manual = _chat(conn, old), _chat(conn, old)
        conn.execute(agent_sessions.update().values(agent_status="running", native_session_id="native"))
        for sid in (running, manual):
            sessions.update_session(conn, sid, scope_id=None)
        topic_list_setting.update_settings(conn, {"enabled": False}, binding=binding)
        assert sessions.get_session(conn, running)["project_id"] == old["id"]
    db.dispose()
    with db.begin() as conn:
        sessions.update_session(conn, manual, scope_id=other["scope_id"])
        topic_list_setting.update_settings(conn, {"enabled": True}, binding=binding)
        assert sessions.get_session(conn, manual)["project_id"] == other["id"]
        row = sessions.get_session(conn, running)
        assert (row["project_id"], row["session_anchor"], row["native_session_id"], row["agent_status"]) == (
            None, running, "native", "running")
        events = conn.execute(select(agent_events).where(agent_events.c.session_id == running)).mappings().all()
        assert sorted(ev["source"] for ev in events) == ["person", "switch", "switch"]
        assert all(ev["visibility"] == "audit" and ev["event_type"] == "topic_moved" and ev["context_seq"] is None
                   for ev in events)


def test_repeated_off_remembers_its_return_but_never_relocates_a_fork(isolated_state):
    from core.services.session_fork import reserve_forked_session

    db = get_cached_sqlite_engine()
    binding = (None, BindingState.UNBOUND)
    with db.begin() as conn:
        project = _create(conn, isolated_state / "old")
        topic_list_setting.update_settings(conn, {"enabled": True}, binding=binding)
        sid = _chat(conn, project)
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == sid).values(native_session_id="native"))
        sessions.update_session(conn, sid, scope_id=None)
    root_fork = reserve_forked_session(source_session_id=sid).session_id
    with db.begin() as conn:
        for _ in range(2):
            topic_list_setting.update_settings(conn, {"enabled": False}, binding=binding)
            assert sessions.get_session(conn, sid)["project_id"] == project["id"]
            assert sessions.get_session(conn, root_fork)["project_id"] is None
    placed_fork = reserve_forked_session(source_session_id=sid).session_id
    with db.begin() as conn:
        topic_list_setting.update_settings(conn, {"enabled": True}, binding=binding)
        assert sessions.get_session(conn, sid)["project_id"] is None
        assert sessions.get_session(conn, root_fork)["project_id"] is None
        assert sessions.get_session(conn, placed_fork)["project_id"] == project["id"]


@pytest.mark.parametrize("second_at_root", [False, True], ids=["occupied-project", "two-returning"])
def test_off_skips_only_the_conflicting_return(isolated_state, second_at_root):
    db = get_cached_sqlite_engine()
    binding = (None, BindingState.UNBOUND)
    with db.begin() as conn:
        project = _create(conn, isolated_state / "old")
        topic_list_setting.update_settings(conn, {"enabled": True}, binding=binding)
        ordinary = _chat(conn, project)
        sessions.update_session(conn, ordinary, scope_id=None)
        pair = []
        for moves in (True, second_at_root):
            sid = _chat(conn, project)
            pair.append(sid)
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == sid).values(session_anchor="legacy"))
            if moves:
                sessions.update_session(conn, sid, scope_id=None)
    with db.begin() as conn:
        topic_list_setting.update_settings(conn, {"enabled": False}, binding=binding)
    with db.begin() as conn:
        assert not topic_list_setting.enabled(conn)
        placed = {sid for sid in pair if sessions.get_session(conn, sid)["project_id"] == project["id"]}
        assert len(placed) == 1
        if not second_at_root:
            assert placed == {pair[1]}
        assert sessions.get_session(conn, ordinary)["project_id"] == project["id"]
        audit = conn.scalars(select(agent_events.c.session_id).where(agent_events.c.source == "switch")).all()
        assert set(audit) == ({ordinary} | (placed if second_at_root else set()))
        topic_list_setting.update_settings(conn, {"enabled": True}, binding=binding)
        assert sessions.get_session(conn, ordinary)["project_id"] is None
        assert sessions.get_session(conn, pair[0])["project_id"] is None
        assert sessions.get_session(conn, pair[1])["project_id"] == (None if second_at_root else project["id"])


def test_on_does_not_resurrect_a_topic_archived_with_its_project(isolated_state):
    binding = (None, BindingState.UNBOUND)
    with get_cached_sqlite_engine().begin() as conn:
        project = _create(conn, isolated_state / "old")
        topic_list_setting.update_settings(conn, {"enabled": True}, binding=binding)
        sid = _chat(conn, project)
        sessions.update_session(conn, sid, scope_id=None)
        topic_list_setting.update_settings(conn, {"enabled": False}, binding=binding)
        projects_service.archive_project(conn, project["id"])
        topic_list_setting.update_settings(conn, {"enabled": True}, binding=binding)
        assert sessions.get_session(conn, sid)["project_id"] == project["id"]
        assert not topic_list.snapshot(conn, instance_owner_context())["root"]["rows"]


def test_unsafe_returns_stay_at_root_and_a_failed_commit_changes_nothing(isolated_state, monkeypatch):
    db = get_cached_sqlite_engine()
    cloud = SimpleNamespace(instance_kind="personal", instance_id="paired")
    binding = (SimpleNamespace(remote_access=SimpleNamespace(vibe_cloud=cloud)), BindingState.BOUND)
    with db.begin() as conn:
        topic_list_setting.update_settings(conn, {"enabled": True}, binding=binding)
        a, b, c, d = [_create(conn, isolated_state / name) for name in "abcd"]
        ids = [_chat(conn, p) for p in (a, b, c, d)]
        for sid in ids:
            sessions.update_session(conn, sid, scope_id=None)
        projects_service.archive_project(conn, a["id"])
        _restrict(conn, b, ["someone"])
        conn.execute(scopes.delete().where(scopes.c.id == c["scope_id"]))
    with monkeypatch.context() as m:
        def crash(*args):
            raise RuntimeError("restart before commit")
        m.setattr(topic_list_setting, "record_move", crash)
        with pytest.raises(RuntimeError, match="restart before commit"), db.begin() as conn:
            topic_list_setting.update_settings(conn, {"enabled": False}, binding=binding)
    db.dispose()
    with db.begin() as conn:
        assert topic_list_setting.enabled(conn)
        assert all(sessions.get_session(conn, sid)["project_id"] is None for sid in ids)
        topic_list_setting.update_settings(conn, {"enabled": False}, binding=binding)
        assert [sessions.get_session(conn, sid)["project_id"] for sid in ids] == [None, None, None, d["id"]]


@contextmanager
def event_counter(db):
    queries = []

    def record(conn, cursor, statement, params, *args):
        queries.append((statement, params))

    event.listen(db, "before_cursor_execute", record)
    try:
        yield queries
    finally:
        event.remove(db, "before_cursor_execute", record)


def test_page_cost_does_not_follow_history_or_open_rows(isolated_state):
    db = get_cached_sqlite_engine()
    with db.begin() as conn:
        topic_list_setting.update_settings(conn, {"enabled": True})
        project = _create(conn, isolated_state / "primary")
        conn.exec_driver_sql("""WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM n WHERE x<12400)
            INSERT INTO agent_sessions(id,scope_id,session_anchor,agent_backend,agent_variant,native_session_id,
                status,visibility,pinned,created_at,updated_at,last_active_at,metadata_json)
            SELECT 's'||x, ?, 's'||x,'codex','codex','','active',CASE WHEN x<=565 THEN 'foreground' ELSE 'background' END,
                0,'2026-01-01','2026-01-01','2026-01-01','{}' FROM n""", (project["scope_id"],))
        _answer(conn, "s99", "example")
        with event_counter(db) as queries:
            page = topic_list.snapshot(conn, instance_owner_context(), opened=[f"{project['id']}:48"])
        assert page["projects"][0]["total"] == 565
        assert len(page["open"][project["id"]]["rows"]) == 48
        plans = [row[-1] for sql, params in queries if "messages" in sql
                 for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)]
        assert len(queries) <= 10
        assert any("ix_messages_inbox_agent_reply" in line and "session_id=?" in line for line in plans)
        assert any("ix_messages_unread_session" in line for line in plans)
        assert not any("SCAN messages" in line or "TEMP B-TREE FOR ORDER BY" in line for line in plans)


def test_inbox_summary_uses_the_notice_and_the_current_reader(management_http, tmp_path):
    db = get_cached_sqlite_engine()
    with db.begin() as conn:
        public = _create(conn, tmp_path / 'public')
        private = _create(conn, tmp_path / 'private')
        _restrict(conn, private, [])
        sid = _chat(conn, public)
        other = _chat(conn, private, title='Private room', session_id='seslongprivatereferencewithmorethanthirtytwoletters')
        _answer(conn, sid, 'Older answer')
        text = f'**#<{other}>**\nNotice here. More details.'
        notice = _answer(conn, sid, text, kind='notify', content={'references': [{'kind': 'session', 'title': 'stale'}]})
        footer_sid = _chat(conn, public)
        _answer(conn, footer_sid, f'#<{other}>\nFooter', content={'result_footer': 'Footer'})
        raw = [messages_service.get_inbox_session(conn, key) for key in (sid, footer_sid)]
    assert 'Private room' not in str(raw)
    for role, context, expected in [
        ('owner', instance_owner_context(), [{'text': 'Private room'}] * 2),
        ('viewer', AuthorizationContext(instance_role='viewer', is_remote=True, subject='viewer'),
         [{'text': 'Notice here'}, None]),
    ]:
        feed = management_http(role)('GET', '/api/inbox').get_json()['sessions']
        cards = {row['session_id']: row for row in feed}
        for item, summary in zip(raw, expected):
            card = cards[item['session_id']]
            event = _event('inbox.session.updated', dict(item, summary={'text': 'stale'}), context)
            assert event['summary'] == card['summary'] == summary
            assert event['preview_text'] == card['preview_text']
            assert event['preview_message_id'] == card['preview_message_id'] == item['preview_message_id']
            assert '_summary_end' not in card and '_summary_end' not in event
        assert cards[sid]['preview_message_id'] == notice
        assert cards[sid]['preview_text'].endswith('Notice here. More details.')


def test_inbox_preview_is_a_read_boundary_even_without_revision_coordinates(management_http, tmp_path):
    db = get_cached_sqlite_engine()
    with db.begin() as conn:
        sid = _chat(conn, _create(conn, tmp_path / 'chat'))
        _answer(conn, sid, 'First')
        _answer(conn, sid, 'Second')
        anchor = _answer(conn, sid, 'Output', kind='output')
        raw = messages_service.get_inbox_session(conn, sid)
    viewer = management_http('viewer')
    card, = viewer('GET', f'/api/inbox?session={sid}').get_json()['sessions']
    event = _event('inbox.session.updated', raw, AuthorizationContext(instance_role='viewer'))
    for row in (event, card):
        assert row['unread_count'] == 2 and row['preview_message_id'] == anchor
        assert 'message_id' not in row and 'revision' not in row
    with db.begin() as conn:
        later = _answer(conn, sid, 'New reply')
    response = viewer('POST', f'/api/sessions/{sid}/mark-read', payload={'until_message_id': card['preview_message_id']})
    assert response.status_code == 200
    with db.connect() as conn:
        unread = select(messages.c.id).where(messages.c.session_id == sid, messages.c.read_at.is_(None))
        assert conn.execute(unread).scalars().all() == [later]


def test_list_read_and_live_event_return_same_summarized_sentence(isolated_state):
    """Both ways a sentence reaches the page — list snapshot/row read and live activity_fields event —
    run the exact same summary rule, including standalone pictures and private mention omission."""
    db, owner = get_cached_sqlite_engine(), instance_owner_context()
    topic_list_setting.apply(db, {"enabled": True})
    cases = [
        ("好，记下了。三版明早给你，都用真实的套餐数据。", {"text": "好，记下了"}),
        ("按周汇总好了，一共十三周、五个渠道；退款最多的是应用商店，占了四成。", {"text": "按周汇总好了，一共十三周…"}),
        ("https://docs.example.com/team/weekly/2026-w51/draft?view=full", {"text": "docs.example.com/…"}),
        ("![新手引导第二步](/api/media/step-2.png)", {"text": "新手引导第二步", "kind": "image"}),
        ("![](/api/media/step-2.png)", {"text": "", "kind": "image"}),
        ("![12345678901234567890123456](https://files.example.com/wide.png)", {"text": "", "kind": "image"}),
        ("![#<sesprivate>](/api/media/private.png)", {"text": "", "kind": "image"}),
    ]
    sids: list[tuple[str, dict]] = []
    with db.begin() as conn:
        project = _create(conn, isolated_state / "summary_parity")
        for raw, expected in cases:
            sid = _chat(conn, project)
            _answer(conn, sid, raw)
            sids.append((sid, expected))

    with db.connect() as conn:
        snap = topic_list.snapshot(conn, owner, opened=[f"{project['id']}:20"])
        by_id = {row["id"]: row["sentence"] for row in snap["open"][project["id"]]["rows"]}
        cards = {row['session_id']: row for row in messages_service.list_inbox_sessions(
            conn, authorization_context=owner)['sessions']}
        for sid, expected in sids:
            assert cards[sid]['summary'] == expected
            card = messages_service.get_inbox_session(conn, sid)
            assert _event('inbox.session.updated', card)['summary'] == expected
            from_snap = by_id[sid]
            from_row = topic_list.read_row(conn, owner, sid)["row"]["sentence"]
            from_live = topic_list.activity_fields(conn, owner, sid, answer=True)["sentence"]
            from_event = _event("inbox.session.updated", {"session_id": sid})["sentence"]
            assert from_snap == from_row == from_live == from_event
            assert from_snap["text"] == expected["text"]
            assert from_snap.get("kind") == expected.get("kind")
            if "kind" not in expected:
                assert "kind" not in from_snap

