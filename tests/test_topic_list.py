"""Workbench placement, authorization and the one Inbox count."""
from contextlib import contextmanager
from datetime import datetime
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


def test_topic_list_toggle_route_is_retired_and_always_on(management_http):
    path = "/api/settings/experimental/topic-list"
    for role in ("viewer", "member", "owner"):
        client = management_http(role)
        allowed = (403, 404) if role == "viewer" else (404,)
        for verb in ("GET", "PUT"):
            assert client(verb, path, payload={"enabled": False}).status_code in allowed
        assert client("GET", "/api/session").get_json()["topic_list"] is True


def test_root_chat_requires_explicit_null_and_root_access(management_http, tmp_path):
    owner = management_http('owner')
    url = '/api/sessions'
    missing = owner('POST', url, payload={})
    assert missing.status_code == 400 and missing.get_json() == {'error': 'project_id is required'}
    with get_cached_sqlite_engine().begin() as conn:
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
    assert client('GET', f'/api/sessions/{sid}').get_json()['project_id'] is None
    assert sid in {r['session_id'] for r in client('GET', '/api/inbox').get_json()['sessions']}
    assert sid in {r['session_id'] for r in client('GET', '/api/search/messages?q=uniquereply').get_json()['sessions']}


def test_root_chat_uses_non_temp_default(monkeypatch):
    from storage import sessions_service

    monkeypatch.setattr(sessions_service, '_runtime_default_workdir', lambda: '/tmp-sibling/work')
    assert sessions_service.root_chat_workdir() == '/tmp-sibling/work'


def test_first_frame_and_its_continuations(management_http, tmp_path):
    owner = management_http("owner")
    url = "/api/topic-list"
    with get_cached_sqlite_engine().begin() as conn:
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


def test_viewer_has_no_root_rows_pages_or_unread_map_entries(management_http):
    viewer = management_http("viewer")
    with get_cached_sqlite_engine().begin() as conn:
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


def test_an_empty_chat_ranks_by_time_among_messages_of_its_second(isolated_state):
    """The page reads the keys as times. In the server's order an empty chat must not stand before a later message."""
    db, owner = get_cached_sqlite_engine(), instance_owner_context()
    with db.begin() as conn:
        project = _create(conn, isolated_state / 'p')
        empty, exact, *spoken = [_chat(conn, project) for _ in range(11)]
        conn.execute(agent_sessions.update().values(created_at='2026-12-30T18:32:33Z'))
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == exact).values(created_at='2026-12-30T18:32:33.500000Z'))
        for n, sid in enumerate(spoken):
            mid = _answer(conn, sid, 'line')
            conn.execute(messages.update().where(messages.c.id == mid).values(created_at=f'2026-12-30T18:32:33.8{n}5286Z'))
        first = topic_list.snapshot(conn, owner, opened=[f"{project['id']}:8"])['open'][project['id']]
        assert [row['id'] for row in first['rows']] == list(reversed(spoken))[:8]
        rest = topic_list.snapshot(conn, owner, place=project['id'], cursor=first['next'])
        assert [row['id'] for row in rest['rows']] == [spoken[0], exact, empty]
        keys = [row['sorted_at'] for row in first['rows'] + rest['rows']]
        assert keys == sorted(keys, key=datetime.fromisoformat, reverse=True)


def test_page_key_survives_moves_and_the_last_page_does_not_recount_earlier_unread(isolated_state):
    db, owner = get_cached_sqlite_engine(), instance_owner_context()
    with db.begin() as conn:
        a, b = [_create(conn, isolated_state / name) for name in ("a", "b")]
        conn.execute(scopes.update().values(first_seen_at="2026-01-01"))
        projects_service._save_project_order(conn, [])  # A legacy home with no manual order.
        ids = sorted(_chat(conn, a) for _ in range(7))
        for sid in ids:
            _answer(conn, sid, "line")
        _answer(conn, ids[0], "second")
        for _ in range(9):
            _chat(conn)
        conn.execute(agent_sessions.update().where(agent_sessions.c.id.in_(ids)).values(
            last_active_at="2026-03-01", created_at="2026-03-01"))
        conn.execute(messages.update().where(messages.c.session_id.in_(ids)).values(created_at="2026-03-01"))
        conn.execute(agent_sessions.update().where(agent_sessions.c.id.in_(ids[:3])).values(pinned=1))
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == ids[0]).values(
            metadata_json="not json", last_active_at=None))
        pid = a["id"]
        first = topic_list.snapshot(conn, owner, opened=[f"{pid}:2"])
        assert len(first["root"]["rows"]) == 8
        assert first["root"]["next"] is not None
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


def test_subscribe_primes_empty_topic_and_events_stay_enabled(isolated_state):
    from storage import empty_topic

    db = get_cached_sqlite_engine()
    with db.begin() as conn:
        sid = _chat(conn)
    empty_topic.subscribe(db)
    data = _event("session.activity", {"session_id": sid, "event": "user_message"})
    assert data["project_id"] is None and data["sorted_at"]
    with event_counter(db) as queries:
        empty_topic.subscribe(db)
    assert not queries


def test_real_inbox_rows_outside_the_list_keep_only_their_inbox_placement(isolated_state):
    from core.bots import BotService
    from storage.agent_session_rows import resolve_workspace_notice_session

    db = get_cached_sqlite_engine()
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


def test_ensure_migrated_restores_returned_root_chats_and_is_idempotent(isolated_state):
    """Step 1a startup migration: upgrades legacy homes (including previously toggled-off ones with
    returned root chats), skips manually-moved and archived-project chats, preserves running work
    and anchors, stamps rollback-safe state_meta JSON, and is a no-op on repeat calls."""
    from concurrent.futures import ThreadPoolExecutor

    db = get_cached_sqlite_engine()
    with db.begin() as conn:
        old, other, closed = [_create(conn, isolated_state / name) for name in ("old", "other", "closed")]
        restored, manual, archived_proj = _chat(conn, old), _chat(conn, other), _chat(conn, closed)
        conn.execute(agent_sessions.update().values(agent_status="running", native_session_id="native"))
        # Simulate a legacy home whose Topics switch was toggled off in an older version:
        # `restored` and `archived_proj` still live in the project they were returned to,
        # while `manual` was subsequently moved by the user to `other`.
        for sid, returned_pid in ((restored, old["id"]), (manual, old["id"]), (archived_proj, closed["id"])):
            meta = {"topic_root": {"id": sid, "project_id": returned_pid, "returned": True}}
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == sid).values(metadata_json=json.dumps(meta)))
        projects_service.archive_project(conn, closed["id"])
        conn.exec_driver_sql(
            "INSERT OR REPLACE INTO state_meta(key, value_json, updated_at) VALUES (?, ?, '2026-01-01')",
            (topic_list_setting.KEY, json.dumps({"enabled": False, "returned": [restored, manual, archived_proj], "future": 7})),
        )

    # Concurrent startup calls (controller + ui_server) safely run once and agree.
    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = [pool.submit(topic_list_setting.ensure_migrated, db) for _ in range(2)]
        for fut in futs:
            fut.result()

    with db.connect() as conn:
        state = topic_list_setting.settings(conn)
        assert state["enabled"] is True
        assert state["migrated_always_on"] is True
        assert state["future"] == 7
        assert state["generation"] and state["since"]
        row = sessions.get_session(conn, restored)
        assert (row["project_id"], row["session_anchor"], row["native_session_id"], row["agent_status"]) == (
            None, restored, "native", "running"
        )
        assert sessions.get_session(conn, manual)["project_id"] == other["id"]
        assert sessions.get_session(conn, archived_proj)["project_id"] == closed["id"]
        events = conn.execute(select(agent_events).where(agent_events.c.session_id == restored)).mappings().all()
        assert [ev["source"] for ev in events] == ["switch"]

    # Second call sees migrated_always_on=True and performs zero writes.
    with event_counter(db) as queries:
        topic_list_setting.ensure_migrated(db)
    assert all(not sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql, _ in queries)
    with db.connect() as conn:
        assert topic_list_setting.settings(conn)["generation"] == state["generation"]


def test_ensure_migrated_preserves_initial_generation_for_already_enabled_home(isolated_state):
    """Deputy #18932 point 1: an existing home with ``{"enabled": true}`` (no ``generation``, no ``since``)
    must keep generation ``"initial"`` and ``since`` unset across ``ensure_migrated`` so pre-existing
    live revision heads remain editable and withdrawable."""
    from storage import message_revisions

    db = get_cached_sqlite_engine()
    with db.begin() as conn:
        conn.exec_driver_sql(
            "INSERT OR REPLACE INTO state_meta(key, value_json, updated_at) VALUES (?, ?, '2026-01-01')",
            (topic_list_setting.KEY, json.dumps({"enabled": True})),
        )
        assert message_revisions.writer_generation(conn) == "initial"
        assert "since" not in topic_list_setting.settings(conn)

    topic_list_setting.ensure_migrated(db)

    with db.connect() as conn:
        state = topic_list_setting.settings(conn)
        assert state == {"enabled": True, "migrated_always_on": True}
        assert message_revisions.writer_generation(conn) == "initial"
        assert "generation" not in state and "since" not in state


def test_explicitly_disabled_generation_stays_inactive_until_migration_commits(isolated_state, monkeypatch):
    """Explicitly disabled topic-list rows (including rc35 toggle-off retaining migrated_always_on:true
    and an old generation) must return None from web_generation/writer_generation while startup
    migration is deferred, then rotate to a fresh generation once ensure_migrated commits."""
    from storage import message_revisions

    db = get_cached_sqlite_engine()
    for raw_state in (
        {"enabled": False},
        {"enabled": False, "generation": "g1"},
        {"enabled": False, "migrated_always_on": True, "generation": "g1"},
    ):
        raw_json = json.dumps(raw_state)
        assert message_revisions.web_generation(raw_json) is None
        with db.begin() as conn:
            conn.exec_driver_sql(
                "INSERT OR REPLACE INTO state_meta(key, value_json, updated_at) VALUES (?, ?, '2026-01-01')",
                (topic_list_setting.KEY, raw_json),
            )
            assert message_revisions.writer_generation(conn) is None

    # Simulate a deferred/failed startup migration on the rc35 toggled-off shape (migrated_always_on:true + enabled:false).
    def _boom(*_args, **_kwargs):
        raise RuntimeError("sqlite busy during startup")

    with monkeypatch.context() as mp:
        mp.setattr(topic_list_setting, "_migrate_always_on_in_tx", _boom)
        with pytest.raises(RuntimeError, match="sqlite busy"):
            topic_list_setting.ensure_migrated(db)

    with db.connect() as conn:
        assert message_revisions.writer_generation(conn) is None
        assert message_revisions.web_generation(json.dumps(topic_list_setting.settings(conn))) is None

    # Once ensure_migrated retries and commits, generation rotates cleanly and cannot revive 'g1' or 'initial'.
    topic_list_setting.ensure_migrated(db)
    with db.connect() as conn:
        state = topic_list_setting.settings(conn)
        assert state["enabled"] is True and state["migrated_always_on"] is True
        gen = message_revisions.writer_generation(conn)
        assert isinstance(gen, str) and gen not in {"", "initial", "g1"}
        assert message_revisions.web_generation(json.dumps(state)) == gen
        assert state.get("since")


def test_chat_visibility_role_and_sql_single_rule_parity(isolated_state):
    """ONE visibility rule (`chat_visibility_role` & `chat_visibility_sql`) governs Owner, 管理者,
    and 查看者 across ordinary chats, root chats, partner topics, partner main chats, archived chats,
    restricted/archived projects, and private empty chats."""
    from core.bots import BotService
    from storage import empty_topic

    db = get_cached_sqlite_engine()
    with BotService() as bots:
        partner_bot = bots.ensure_main_bot()
        partner_main_id = partner_bot.session_id
        partner_agent_id = partner_bot.agent.id

    with db.begin() as conn:
        open_proj = _create(conn, isolated_state / "open")
        restricted_proj = _create(conn, isolated_state / "restricted")
        archived_proj = _create(conn, isolated_state / "archived")
        _restrict(conn, restricted_proj, ["alice"])

        ordinary_open = _chat(conn, open_proj)
        ordinary_restricted = _chat(conn, restricted_proj)
        ordinary_archived_proj = _chat(conn, archived_proj)
        root_ordinary = _chat(conn)
        archived_ordinary_open = _chat(conn, open_proj)
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == archived_ordinary_open).values(status="archived"))

        topic_open = sessions.create_partner_topic(conn, agent_id=partner_agent_id, title="Open topic", project_id=open_proj["id"], opened_from=None)
        topic_restricted = sessions.create_partner_topic(conn, agent_id=partner_agent_id, title="Restricted topic", project_id=restricted_proj["id"], opened_from=None)
        topic_root = sessions.create_partner_topic(conn, agent_id=partner_agent_id, title="Root topic", project_id=None, opened_from=None)
        topic_archived_open = sessions.create_partner_topic(conn, agent_id=partner_agent_id, title="Archived open topic", project_id=open_proj["id"], opened_from=None)
        sessions.set_partner_topic_archived(conn, topic_archived_open, True, authorization_context=instance_owner_context())
        bg_chat = _chat(conn, open_proj, visibility="background")

        member_ctx = AuthorizationContext(instance_role="member", subject="member@example.org", instance_id="inst", is_remote=True, instance_access_source="email")
        private_empty = sessions.create_session(conn, scope_id=open_proj["scope_id"], agent_backend="codex")["id"]
        priv_meta = empty_topic.stamp_opened_empty({}, member_ctx)
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == private_empty).values(metadata_json=json.dumps(priv_meta)))

        projects_service.archive_project(conn, archived_proj["id"])

    owner_ctx = instance_owner_context()
    viewer_alice = AuthorizationContext(instance_role="viewer", subject="alice-sub", email="alice@example.org", instance_id="inst", is_remote=True, instance_access_source="email")
    viewer_bob = AuthorizationContext(instance_role="viewer", subject="bob-sub", email="bob@example.org", instance_id="inst", is_remote=True, instance_access_source="email")
    stranger_ctx = None

    all_ids = [
        ordinary_open, ordinary_restricted, ordinary_archived_proj, root_ordinary, archived_ordinary_open,
        topic_open, topic_restricted, topic_root, topic_archived_open, partner_main_id, bg_chat, private_empty,
    ]
    expected_active = {
        "owner": {ordinary_open, ordinary_restricted, root_ordinary, topic_open, topic_restricted, topic_root},
        "member": {ordinary_open, ordinary_restricted, root_ordinary, topic_open, topic_restricted, topic_root, private_empty},
        "alice": {ordinary_open, ordinary_restricted, topic_open, topic_restricted},
        "bob": {ordinary_open, topic_open},
        "none": set(),
    }
    expected_archived = {
        "owner": {archived_ordinary_open, topic_archived_open},
        "member": {archived_ordinary_open, topic_archived_open},
        "alice": {archived_ordinary_open},
        "bob": {archived_ordinary_open},
        "none": set(),
    }
    ctxs = {"owner": owner_ctx, "member": member_ctx, "alice": viewer_alice, "bob": viewer_bob, "none": stranger_ctx}

    with db.connect() as conn:
        for label, ctx in ctxs.items():
            # Active list snapshot parity (readable active Projects + root + chat_visibility_sql).
            if ctx is None:
                # Unauthenticated / None context fails closed in chat_visibility_role and chat_visibility_sql.
                assert all(access.chat_visibility_role(conn, ctx, sid) is None for sid in all_ids)
                continue
            open_spec = ["root:50", f"{open_proj['id']}:50", f"{restricted_proj['id']}:50", f"{archived_proj['id']}:50"]
            snap = topic_list.snapshot(conn, ctx, opened=open_spec)
            snap_ids = {r["id"] for r in snap["root"]["rows"]}
            for group in snap["open"].values():
                snap_ids.update(r["id"] for r in group["rows"])
            snap_ids &= set(all_ids)
            assert snap_ids == expected_active[label], f"active mismatch for {label}: {snap_ids} != {expected_active[label]}"

            # Archived list (/api/archived-chats) parity: viewers NEVER see archived partner topics in the list.
            arch_rows = topic_list.archived_chats(conn, ctx, limit="50")["rows"]
            arch_ids = {r["id"] for r in arch_rows if r["id"] in all_ids}
            assert arch_ids == expected_archived[label], f"archived mismatch for {label}: {arch_ids} != {expected_archived[label]}"

            # Single canonical chat_visibility_role check for every session in all_ids.
            for sid in all_ids:
                role_active = access.chat_visibility_role(conn, ctx, sid)
                if sid in expected_active[label]:
                    assert role_active == ("viewer" if label in ("alice", "bob") else ("member" if label == "member" else "owner"))
                elif sid in (topic_root, root_ordinary, topic_restricted, private_empty):
                    if label in ("alice", "bob"):
                        if sid == topic_restricted and label == "alice":
                            assert role_active == "viewer"
                        else:
                            assert role_active is None
                    elif sid == private_empty and label == "owner":
                        assert role_active is None
                # Ended partner topic in a readable active Project stays out of /api/archived-chats for viewers,
                # while opening it by link stays read-only ("viewer") for viewers who can read its Project.
                if sid == topic_archived_open:
                    if label in ("alice", "bob"):
                        assert role_active == "viewer"
                    elif label in ("owner", "member"):
                        assert role_active == label
            # Partner main chat: excluded from Topics list for everyone, None for viewer without bot_conversation,
            # and read-only ("viewer") for viewer when bot_conversation=True.
            assert partner_main_id not in snap_ids
            if label in ("alice", "bob"):
                assert access.chat_visibility_role(conn, ctx, partner_main_id, bot_conversation=False) is None
                assert access.chat_visibility_role(conn, ctx, partner_main_id, bot_conversation=True) == "viewer"
            elif label in ("owner", "member"):
                assert access.chat_visibility_role(conn, ctx, partner_main_id, bot_conversation=True) == label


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

