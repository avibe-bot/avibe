"""Empty topics created immediately on `+`: private to creator, reusable, silently discarded when untouched."""
from __future__ import annotations

import json
import os

from storage import empty_topic, message_deliveries, projects_service, topic_list_setting
from storage.db import get_cached_sqlite_engine
from tests.test_core_services_sessions import isolated_state  # noqa: F401
from tests.test_member_management_parity import management_http  # noqa: F401
from vibe.authorization import AuthorizationContext
from vibe.ui_server import _workbench_event_visible_to_context, _workbench_payload_for_delivery


def _enable_topics_and_project(tmp_path):
    from core.bots import BotService
    from core.vibe_agents import VibeAgentStore

    with BotService() as service:
        service.ensure_main_bot()
    agent_store = VibeAgentStore()
    try:
        agent_store.ensure_builtin_default_agents(["vibey"])
        agent_store.set_default_agent_name("vibey")
    finally:
        agent_store.close()
    with get_cached_sqlite_engine().begin() as conn:
        topic_list_setting.update_settings(conn, {"enabled": True})
        workdir = tmp_path / "proj"
        workdir.mkdir(exist_ok=True)
        project = projects_service.create_project(conn, str(workdir))
        return project["id"]


def test_empty_partner_and_agent_topics_are_private_reusable_and_discarded_when_untouched(
    management_http, monkeypatch, tmp_path
):
    from vibe.sse_broker import broker

    pid = _enable_topics_and_project(tmp_path)
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(broker, "publish", lambda kind, data: events.append((kind, data)))

    owner = management_http("owner")
    member = management_http("member")
    viewer = management_http("viewer")

    # 1. Owner opens an empty partner topic in the Project with reuse_empty=True.
    created = owner("POST", "/api/sessions", payload={"partner": "main", "project_id": pid, "reuse_empty": True})
    assert created.status_code == 201
    sid = created.get_json()["id"]

    # SSE created event is scoped to the creator only; other Manager and Viewer do not receive it.
    assert events and events[-1][0] == "session.activity"
    raw_sse = json.dumps({"type": "session.activity", "data": events[-1][1]})
    owner_ctx = AuthorizationContext(instance_role="owner", subject="owner", is_remote=True)
    member_ctx = AuthorizationContext(instance_role="member", subject="member", is_remote=True)
    viewer_ctx = AuthorizationContext(instance_role="viewer", subject="viewer", is_remote=True)
    assert _workbench_event_visible_to_context(owner_ctx, "session.activity", raw_sse) is True
    assert _workbench_event_visible_to_context(member_ctx, "session.activity", raw_sse) is False
    assert _workbench_event_visible_to_context(viewer_ctx, "session.activity", raw_sse) is False
    delivered = json.loads(_workbench_payload_for_delivery(owner_ctx, "session.activity", raw_sse))
    assert "only_user_key" not in delivered["data"]

    # Visible in creator's topic list & GET /api/sessions/<id>, hidden from other Manager and Viewer.
    assert any(r["id"] == sid for r in owner("GET", f"/api/topic-list?open={pid}:30").get_json()["open"][pid]["rows"])
    assert owner("GET", f"/api/sessions/{sid}").status_code == 200
    assert not any(r["id"] == sid for r in member("GET", f"/api/topic-list?open={pid}:30").get_json()["open"][pid]["rows"])
    assert member("GET", f"/api/sessions/{sid}").status_code == 404
    assert not any(r["id"] == sid for r in viewer("GET", f"/api/topic-list?open={pid}:30").get_json()["open"][pid]["rows"])
    assert viewer("GET", f"/api/sessions/{sid}").status_code == 404

    # 2. Next `+` for the exact same (partner, project) reuses the leftover empty topic instead of duplicating it.
    again = owner("POST", "/api/sessions", payload={"partner": "main", "project_id": pid, "reuse_empty": True})
    assert again.status_code == 201 and again.get_json()["id"] == sid

    # A different place (root, no project) creates a distinct empty topic.
    root_topic = owner("POST", "/api/sessions", payload={"partner": "main", "project_id": None, "reuse_empty": True})
    assert root_topic.status_code == 201 and root_topic.get_json()["id"] != sid

    # 3. Another user cannot see or discard Owner's empty topic; Owner leaving untouched deletes it silently.
    assert member("DELETE", f"/api/sessions/{sid}/empty").status_code == 404
    assert owner("GET", f"/api/sessions/{sid}").status_code == 200

    disc = owner("DELETE", f"/api/sessions/{sid}/empty")
    assert disc.status_code == 200 and disc.get_json() == {"ok": True, "deleted": True}
    assert owner("GET", f"/api/sessions/{sid}").status_code == 404
    # Second discard sees the row is already gone (404).
    assert owner("DELETE", f"/api/sessions/{sid}/empty").status_code == 404

    # Temporary Agent chat in Project: same reuse + private + discard behavior, and client cannot spoof opened_empty_by.
    agent_chat = owner(
        "POST",
        "/api/sessions",
        payload={"project_id": pid, "reuse_empty": True, "metadata": {"opened_empty_by": "remote:someone-else"}},
    )
    assert agent_chat.status_code == 201
    aid = agent_chat.get_json()["id"]
    assert member("GET", f"/api/sessions/{aid}").status_code == 404
    assert owner("POST", "/api/sessions", payload={"project_id": pid, "reuse_empty": True}).get_json()["id"] == aid
    assert owner("DELETE", f"/api/sessions/{aid}/empty").get_json() == {"ok": True, "deleted": True}


def test_draft_edit_or_message_keeps_topic_and_promotes_visibility(management_http, monkeypatch, tmp_path):
    from vibe.sse_broker import broker

    pid = _enable_topics_and_project(tmp_path)
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(broker, "publish", lambda kind, data: events.append((kind, data)))

    owner = management_http("owner")
    member = management_http("member")

    # 1. Unsent draft keeps the empty topic alive on discard, while STILL hiding it from others.
    r1 = owner("POST", "/api/sessions", payload={"partner": "main", "project_id": pid, "reuse_empty": True})
    sid_draft = r1.get_json()["id"]
    with get_cached_sqlite_engine().begin() as conn:
        message_deliveries.set_draft(conn, sid_draft, "half written thought")
    assert owner("DELETE", f"/api/sessions/{sid_draft}/empty").get_json() == {"ok": True, "deleted": False}
    assert member("GET", f"/api/sessions/{sid_draft}").status_code == 404
    # Because it has a draft, next `+` opens a fresh topic rather than hijacking the drafted one.
    r2 = owner("POST", "/api/sessions", payload={"partner": "main", "project_id": pid, "reuse_empty": True})
    sid_edit = r2.get_json()["id"]
    assert sid_edit != sid_draft

    # 2. Explicit setting (PATCH title / pin) clears opened_empty_by, notifies others, and prevents empty discard.
    events.clear()
    patched = owner("PATCH", f"/api/sessions/{sid_edit}", payload={"title": "Named early"})
    assert patched.status_code == 200
    assert member("GET", f"/api/sessions/{sid_edit}").status_code == 200
    assert owner("DELETE", f"/api/sessions/{sid_edit}/empty").get_json() == {"ok": True, "deleted": False}
    assert any(k == "session.activity" and d.get("event") == "created" and "only_user_key" not in d for k, d in events)

    # 3. Direct message under way (mark_non_empty / delivery row) wins over discard_if_empty.
    r3 = owner("POST", "/api/sessions", payload={"project_id": pid, "reuse_empty": True})
    sid_msg = r3.get_json()["id"]
    with get_cached_sqlite_engine().begin() as conn:
        assert empty_topic.mark_non_empty(conn, sid_msg) is True
        assert empty_topic.mark_non_empty(conn, sid_msg) is False
    assert member("GET", f"/api/sessions/{sid_msg}").status_code == 200
    assert owner("DELETE", f"/api/sessions/{sid_msg}/empty").get_json() == {"ok": True, "deleted": False}


def test_cross_principal_cannot_mutate_private_foreground_and_remote_creator_can_draft_and_patch(
    management_http, tmp_path
):
    """GPT #1 & #2 + Codex #2: other principals cannot PATCH/read draft; remote creator can PUT draft & PATCH."""
    pid = _enable_topics_and_project(tmp_path)
    owner = management_http("owner")
    member = management_http("member")

    # Member (remote principal) opens a private empty foreground Agent session.
    created = member("POST", "/api/sessions", payload={"project_id": pid, "reuse_empty": True})
    assert created.status_code == 201
    sid = created.get_json()["id"]

    # Another principal (Owner) cannot PATCH it, cannot read its draft, and cannot publish it.
    assert owner("PATCH", f"/api/sessions/{sid}", payload={"title": "Hijacked"}).status_code == 404
    assert owner("GET", f"/api/sessions/{sid}/draft").status_code == 404
    assert owner("PUT", f"/api/sessions/{sid}/draft", payload={"text": "hijack"}).status_code == 404
    # Session remains untouched and private to Member.
    still = member("GET", f"/api/sessions/{sid}")
    assert still.status_code == 200
    assert still.get_json().get("title") in (None, "")
    assert empty_topic.opened_empty_by(still.get_json().get("metadata")) == "remote:member"

    # Remote creator (Member) CAN call PUT /draft (200) and PATCH agent/title (200, passes preflight).
    put_draft = member("PUT", f"/api/sessions/{sid}/draft", payload={"text": "remote draft"})
    assert put_draft.status_code == 200, put_draft.get_json()
    patched = member("PATCH", f"/api/sessions/{sid}", payload={"title": "Member named"})
    assert patched.status_code == 200, patched.get_json()
    assert patched.get_json()["title"] == "Member named"
    # Now visible to Owner after Member named it.
    assert owner("GET", f"/api/sessions/{sid}").status_code == 200


def test_cli_and_partner_topic_directories_filter_private_empty_before_pagination(management_http, tmp_path):
    """GPT #3: CLI session listings and partner topic_directory._list exclude other principals' empty rows."""
    from types import SimpleNamespace
    from core.handlers import topic_directory
    from storage import project_access_service, workbench_sessions_service

    pid = _enable_topics_and_project(tmp_path)
    scope_id = project_access_service.project_scope_id(pid)
    owner = management_http("owner")
    member = management_http("member")

    # Owner creates private empty foreground session AND private empty partner topic.
    fg_sid = owner("POST", "/api/sessions", payload={"project_id": pid, "reuse_empty": True}).get_json()["id"]
    top_sid = owner(
        "POST", "/api/sessions", payload={"partner": "main", "project_id": pid, "reuse_empty": True}
    ).get_json()["id"]
    # Member creates one visible named topic so directory isn't empty.
    pub_sid = member("POST", "/api/sessions", payload={"partner": "main", "project_id": pid}).get_json()["id"]
    assert member("PATCH", f"/api/sessions/{pub_sid}", payload={"title": "Public topic"}).status_code == 200

    member_ctx = AuthorizationContext(instance_role="member", subject="member", is_remote=True)
    owner_ctx = AuthorizationContext(instance_role="owner", subject="owner", is_remote=True)
    with get_cached_sqlite_engine().connect() as conn:
        proj_rows_member = workbench_sessions_service.list_project_sessions_for_cli(
            conn, scope_id=scope_id, authorization_context=member_ctx
        )
        assert not any(r["id"] == fg_sid for r in proj_rows_member)
        proj_rows_owner = workbench_sessions_service.list_project_sessions_for_cli(
            conn, scope_id=scope_id, authorization_context=owner_ctx
        )
        assert any(r["id"] == fg_sid for r in proj_rows_owner)

        cli_page_member = workbench_sessions_service.list_sessions_page(
            conn, authorization_context=member_ctx
        )
        assert not any(r["id"] == fg_sid for r in cli_page_member.items)

    # Partner topic directory for Member must NOT raise LookupError on Owner's private empty topic.
    caller = SimpleNamespace(handle="main", authority=member_ctx)
    args = SimpleNamespace(bot="main", archived=False, all=False)
    listed = topic_directory._list(get_cached_sqlite_engine(), caller, args, None)
    listed_addrs = [row.get("address") for row in listed["topics"]]
    assert top_sid not in listed_addrs
    assert pub_sid in listed_addrs


def test_show_page_creation_blocks_other_principal_and_promotes_empty_topic(management_http, monkeypatch, tmp_path):
    """GPT #4: ShowPageStore.ensure_active rejects other principals' private empty sessions and promotes creator's."""
    import pytest
    from core.show_pages import ShowPageError, ShowPageStore

    monkeypatch.setattr(
        ShowPageStore,
        "_resolve_instance_ownership",
        staticmethod(lambda: {"mode": "personal"}),
    )

    pid = _enable_topics_and_project(tmp_path)
    owner = management_http("owner")
    sid = owner("POST", "/api/sessions", payload={"project_id": pid, "reuse_empty": True}).get_json()["id"]

    store = ShowPageStore()
    member_ctx = AuthorizationContext(instance_role="member", subject="member", is_remote=True)
    owner_ctx = AuthorizationContext(instance_role="owner", subject="owner", is_remote=True)

    with pytest.raises(ShowPageError) as exc_info:
        store.ensure_active(sid, user_context=member_ctx)
    assert exc_info.value.code == "session_not_found"

    page, created = store.ensure_active(sid, user_context=owner_ctx)
    assert created is True and page.session_id == sid
    # Now non-empty: cannot be silently discarded and visible to others.
    assert owner("DELETE", f"/api/sessions/{sid}/empty").get_json() == {"ok": True, "deleted": False}


def test_deferred_mailbox_partner_delivery_and_agent_events_prevent_discard_or_reuse(management_http, tmp_path):
    """GPT #5: agent_messages (--when later), message_deliveries.room_id, and agent_events block empty discard/reuse."""
    from storage.models import agent_events, agent_messages, message_deliveries as md_table

    pid = _enable_topics_and_project(tmp_path)
    owner = management_http("owner")
    owner_ctx = AuthorizationContext(instance_role="owner", subject="owner", is_remote=True)

    # 1. Deferred mailbox row referencing a foreground empty session.
    sid_mail = owner("POST", "/api/sessions", payload={"project_id": pid, "reuse_empty": True}).get_json()["id"]
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(
            agent_messages.insert().values(
                sender_session_id="ses_other",
                receiver_session_id=sid_mail,
                wished="later",
                reply_wanted=0,
                created_at="2026-12-27T00:00:00Z",
            )
        )
        assert empty_topic.is_strictly_empty(conn, sid_mail) is False
        assert empty_topic.discard_if_empty(conn, owner_ctx, sid_mail)[0] is False

    # 2. Partner topic delivery keyed by room_id.
    top_deliv = owner(
        "POST", "/api/sessions", payload={"partner": "main", "project_id": pid, "reuse_empty": True}
    ).get_json()["id"]
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(
            md_table.insert().values(
                id="deliv_room_1",
                session_id="ses_main",
                room_id=top_deliv,
                priority="p1",
                state="queued",
                snapshot_sha256="0" * 64,
                dispatch_sha256="0" * 64,
                submitted_at="2026-12-27T00:00:00Z",
                updated_at="2026-12-27T00:00:00Z",
            )
        )
        assert empty_topic.is_strictly_empty(conn, top_deliv) is False
        assert empty_topic.discard_if_empty(conn, owner_ctx, top_deliv)[0] is False

    # 3. agent_events row referencing a foreground empty session.
    sid_ev = owner("POST", "/api/sessions", payload={"project_id": pid, "reuse_empty": True}).get_json()["id"]
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(
            agent_events.insert().values(
                id="ev_1",
                session_id=sid_ev,
                platform="avibe",
                event_type="assistant",
                visibility="transcript",
                content_json="{}",
                metadata_json="{}",
                created_at="2026-12-27T00:00:00Z",
                updated_at="2026-12-27T00:00:00Z",
            )
        )
        assert empty_topic.is_strictly_empty(conn, sid_ev) is False


def test_empty_token_rotation_prevents_stale_discard_and_explicit_settings_stay_public(management_http, tmp_path):
    """Claude #5 & GPT #6: reuse rotates opened_empty_token; explicit model/speed stays public and non-discardable."""
    pid = _enable_topics_and_project(tmp_path)
    owner = management_http("owner")
    member = management_http("member")

    first = owner("POST", "/api/sessions", payload={"partner": "main", "project_id": pid, "reuse_empty": True}).get_json()
    sid = first["id"]
    tok1 = first["metadata"]["opened_empty_token"]
    assert isinstance(tok1, str) and tok1

    # Pressing + again in the same place reuses sid and rotates its token.
    second = owner("POST", "/api/sessions", payload={"partner": "main", "project_id": pid, "reuse_empty": True}).get_json()
    assert second["id"] == sid
    tok2 = second["metadata"]["opened_empty_token"]
    assert isinstance(tok2, str) and tok2 != tok1

    # Stale leave-discard carrying tok1 MUST NOT delete the reused topic.
    stale = owner("DELETE", f"/api/sessions/{sid}/empty?token={tok1}")
    assert stale.status_code == 200 and stale.get_json() == {"ok": True, "deleted": False}
    assert owner("GET", f"/api/sessions/{sid}").status_code == 200

    # Current tok2 deletes it cleanly.
    fresh = owner("DELETE", f"/api/sessions/{sid}/empty?token={tok2}")
    assert fresh.status_code == 200 and fresh.get_json() == {"ok": True, "deleted": True}

    # Explicit settings (model / speed) do NOT get marked private empty or discarded.
    explicit = owner(
        "POST",
        "/api/sessions",
        payload={"project_id": pid, "reuse_empty": True, "model": "claude-opus-5-6"},
    )
    assert explicit.status_code == 201
    esid = explicit.get_json()["id"]
    assert empty_topic.opened_empty_by(explicit.get_json().get("metadata")) is None
    assert member("GET", f"/api/sessions/{esid}").status_code == 200
    assert owner("DELETE", f"/api/sessions/{esid}/empty").get_json() == {"ok": True, "deleted": False}


def test_sse_broker_filters_only_user_key_before_queue_fanout():
    """GPT #7: private SSE burst for one principal never fills or drops another subscriber's bounded queue."""
    import asyncio
    from vibe.sse_broker import SSEBroker

    async def exercise():
        b = SSEBroker()
        alice_id, alice_q = b.subscribe(user_key="remote:alice")
        bob_id, bob_q = b.subscribe(user_key="remote:bob")
        try:
            for i in range(250):
                b.publish(
                    "session.activity",
                    {"session_id": f"top_{i}", "event": "created", "only_user_key": "remote:alice"},
                )
            await asyncio.sleep(0)
            assert bob_q.qsize() == 0
            assert b.dropped_count(bob_id) == 0
            assert alice_q.qsize() > 0
            ev_type, raw = alice_q.get_nowait()
            assert ev_type == "session.activity"
            # Broker retains only_user_key on internal frame for delivery auth; ui_server strips before wire emission.
            alice_ctx = AuthorizationContext(instance_role="member", subject="alice", is_remote=True)
            bob_ctx = AuthorizationContext(instance_role="member", subject="bob", is_remote=True)
            assert _workbench_event_visible_to_context(alice_ctx, ev_type, raw) is True
            assert _workbench_event_visible_to_context(bob_ctx, ev_type, raw) is False
            delivered = _workbench_payload_for_delivery(alice_ctx, ev_type, raw)
            assert delivered is not None
            assert "only_user_key" not in json.loads(delivered)["data"]
        finally:
            b.unsubscribe(alice_id)
            b.unsubscribe(bob_id)

    asyncio.run(exercise())


def test_exclude_session_ids_prevents_reusing_browser_drafted_empty_topic(management_http, tmp_path):
    """Codex P2: remote non-owner drafts live in the browser only; exclude_session_ids avoids reusing them."""
    pid = _enable_topics_and_project(tmp_path)
    member = management_http("member")

    first = member("POST", "/api/sessions", payload={"project_id": pid, "reuse_empty": True})
    assert first.status_code == 201
    sid_drafted = first.get_json()["id"]

    # Non-owner draft stays browser-local (stored=False); passing exclude_session_ids creates an independent topic.
    draft_res = member("PUT", f"/api/sessions/{sid_drafted}/draft", payload={"text": "local-only draft"})
    assert draft_res.status_code == 200
    assert draft_res.get_json().get("stored") is False

    second = member(
        "POST",
        "/api/sessions",
        payload={"project_id": pid, "reuse_empty": True, "exclude_session_ids": [sid_drafted]},
    )
    assert second.status_code == 201
    sid_fresh = second.get_json()["id"]
    assert sid_fresh != sid_drafted

    # Still reuses an unexcluded truly-empty topic.
    third = member(
        "POST",
        "/api/sessions",
        payload={"project_id": pid, "reuse_empty": True, "exclude_session_ids": [sid_drafted]},
    )
    assert third.status_code == 201
    assert third.get_json()["id"] == sid_fresh


def test_is_strictly_empty_uses_indexed_searches_never_table_scans(management_http, tmp_path):
    """Codex P1: every lookup in find_reusable and is_strictly_empty uses bounded indexed SEARCH, never SCAN/TEMP B-TREE."""
    from sqlalchemy import event

    pid = _enable_topics_and_project(tmp_path)
    owner = management_http("owner")
    # Seed active non-empty sessions in the same Project so an unindexed scope/order lookup would scan/sort them.
    for i in range(15):
        res = owner("POST", "/api/sessions", payload={"project_id": pid, "title": f"Active chat {i}"})
        assert res.status_code == 201
    top_res = owner(
        "POST", "/api/sessions", payload={"partner": "main", "project_id": pid, "reuse_empty": True}
    )
    assert top_res.status_code == 201
    top_body = top_res.get_json()
    top_sid = top_body["id"]
    partner_agent_id = top_body["metadata"]["partner_agent_id"]

    engine = get_cached_sqlite_engine()
    captured: list[tuple[str, object]] = []

    def _capture(_conn, _cursor, statement, parameters, _context, _executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            captured.append((statement, parameters))

    owner_ctx = AuthorizationContext(instance_role="owner", subject="owner", is_remote=True)
    event.listen(engine, "before_cursor_execute", _capture)
    try:
        with engine.begin() as conn:
            reused = empty_topic.find_reusable(
                conn,
                owner_ctx,
                scope_id=f"avibe::project::{pid}",
                partner_agent_id=partner_agent_id,
            )
            assert reused == top_sid
    finally:
        event.remove(engine, "before_cursor_execute", _capture)

    assert len(captured) >= 10
    with engine.connect() as conn:
        for statement, parameters in captured:
            if "sqlite_master" in statement or "sqlite_schema" in statement:
                continue
            plan_rows = conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {statement}", parameters).fetchall()
            plan_text = "\n".join(str(r[-1]) for r in plan_rows)
            assert "SCAN " not in plan_text, f"Unindexed table scan:\nSQL: {statement}\nPLAN:\n{plan_text}"
            assert "USE TEMP B-TREE" not in plan_text, f"Unbounded sort/temp B-tree:\nSQL: {statement}\nPLAN:\n{plan_text}"


def test_round2_roster_show_ensure_sse_fallback_project_default_archive_and_patch(
    management_http, monkeypatch, tmp_path
):
    """Covers GPT Round-2 findings #1-#7 on who Roster, ShowPage.ensure + promotion SSE,
    SSE fallback strip, Project default + agent_backend reuse, remote archive authority, and PATCH token cleanup."""
    import asyncio
    from datetime import datetime, timezone
    import pytest
    from core.services.who import Roster
    from core.show_pages import ShowPageError, ShowPageStore
    from storage import workbench_sessions_service
    from storage.models import scope_settings
    from vibe.sse_broker import broker
    import vibe.ui_server as ui_server

    monkeypatch.setattr(
        ShowPageStore,
        "_resolve_instance_ownership",
        staticmethod(lambda: {"mode": "personal"}),
    )

    pid = _enable_topics_and_project(tmp_path)
    owner = management_http("owner")
    member = management_http("member")
    member_ctx = AuthorizationContext(instance_role="member", subject="member", is_remote=True)
    owner_ctx = AuthorizationContext(instance_role="owner", subject="owner", is_remote=True)

    # #1: Remote member's untouched empty foreground session stays hidden from local who Roster.
    member_empty = member("POST", "/api/sessions", payload={"project_id": pid, "reuse_empty": True})
    assert member_empty.status_code == 201
    m_sid = member_empty.get_json()["id"]
    with get_cached_sqlite_engine().connect() as conn:
        roster = Roster(conn, caller=None, now=datetime.now(timezone.utc))
        assert roster.hidden(m_sid) is True
        assert roster.session(m_sid) is None
        snap = roster.search("vibey", all_rows=True)
        listed_ids = {
            row["session_id"]
            for sec in ("yours", "live", "recent_6h", "recent")
            for row in snap.get(sec, [])
            if isinstance(row, dict) and row.get("session_id")
        }
        assert m_sid not in listed_ids

    # #2 & #6: ShowPageStore.ensure(require_session=True) blocks other principal & discarded sessions,
    # and creator ensure_active publishes public `created` event on promotion.
    store = ShowPageStore()
    with pytest.raises(ShowPageError) as exc_info:
        store.ensure(m_sid, user_context=owner_ctx)
    assert exc_info.value.code == "session_not_found"
    with pytest.raises(ShowPageError) as exc_info2:
        store.ensure_active("ses_discarded_gone", user_context=member_ctx)
    assert exc_info2.value.code == "session_not_found"

    published: list[tuple[str, dict]] = []
    orig_publish = broker.publish
    monkeypatch.setattr(broker, "publish", lambda ev, data: (published.append((ev, data)), orig_publish(ev, data))[1])
    page, created = store.ensure_active(m_sid, user_context=member_ctx)
    assert created is True and page.session_id == m_sid
    assert any(
        ev == "session.activity"
        and data.get("session_id") == m_sid
        and data.get("event") == "created"
        and "only_user_key" not in data
        for ev, data in published
    )

    # #3: SSE error fallback still strips only_user_key when DB projection fails under live_rows.
    class _FailingEngine:
        def connect(self):
            raise RuntimeError("db busy")

    with monkeypatch.context() as mp:
        mp.setattr("storage.topic_list_setting.events_enabled", lambda _eng: True)
        mp.setattr(ui_server, "_projects_engine", lambda: _FailingEngine())
        raw_frame = json.dumps(
            {
                "type": "session.activity",
                "data": {"session_id": "ses_x", "scope_id": None, "event": "created", "only_user_key": "remote:member"},
            }
        )
        delivered = _workbench_payload_for_delivery(member_ctx, "session.activity", raw_frame)
        assert delivered is not None
        assert "only_user_key" not in json.loads(delivered)["data"]

    # #4: Project default written only to scope_settings.agent_name reuses cleanly,
    # and distinct explicit agent_backend requests never collide.
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(
            scope_settings.update()
            .where(scope_settings.c.scope_id == f"avibe::project::{pid}")
            .values(agent_name="vibey", agent_backend=None)
        )
    d1 = owner("POST", "/api/sessions", payload={"project_id": pid, "reuse_empty": True})
    d2 = owner("POST", "/api/sessions", payload={"project_id": pid, "reuse_empty": True})
    assert d1.status_code == 201 and d2.status_code == 201
    assert d1.get_json()["id"] == d2.get_json()["id"]

    b_claude = owner("POST", "/api/sessions", payload={"project_id": pid, "agent_backend": "claude", "reuse_empty": True})
    b_codex = owner("POST", "/api/sessions", payload={"project_id": pid, "agent_backend": "codex", "reuse_empty": True})
    assert b_claude.status_code == 201 and b_codex.status_code == 201
    assert b_claude.get_json()["id"] != b_codex.get_json()["id"]

    # #7: PATCH title clears BOTH opened_empty_by and opened_empty_token and removes candidate.
    patched_sid = b_claude.get_json()["id"]
    patch_res = owner("PATCH", f"/api/sessions/{patched_sid}", payload={"title": "Named now"})
    assert patch_res.status_code == 200
    patch_meta = patch_res.get_json().get("metadata") or {}
    assert empty_topic.OPENED_EMPTY_BY_KEY not in patch_meta
    assert empty_topic.OPENED_EMPTY_TOKEN_KEY not in patch_meta

    # #5: Remote creator archiving their own untouched empty session preserves authority and stays private.
    m_arch_sid = member("POST", "/api/sessions", payload={"project_id": pid, "reuse_empty": True}).get_json()["id"]
    with get_cached_sqlite_engine().begin() as conn:
        with pytest.raises(LookupError):
            workbench_sessions_service.archive_session(conn, m_arch_sid, authorization_context=owner_ctx)
        archived = workbench_sessions_service.archive_session(conn, m_arch_sid, authorization_context=member_ctx)
        assert archived["status"] == "archived"
        assert empty_topic.opened_empty_by(archived.get("metadata")) == "remote:member"
    assert asyncio.iscoroutinefunction(ui_server.sessions_archive)

    # Stale Project workdir: changing scope_settings.workdir must not reuse an untouched chat bound to the old folder.
    folder_a = str(tmp_path / "folder_a")
    folder_b = str(tmp_path / "folder_b")
    os.makedirs(folder_a, exist_ok=True)
    os.makedirs(folder_b, exist_ok=True)
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(
            scope_settings.update()
            .where(scope_settings.c.scope_id == f"avibe::project::{pid}")
            .values(workdir=folder_a)
        )
    s_a = owner("POST", "/api/sessions", payload={"project_id": pid, "reuse_empty": True})
    assert s_a.status_code == 201 and s_a.get_json()["workdir"] == os.path.abspath(folder_a)
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(
            scope_settings.update()
            .where(scope_settings.c.scope_id == f"avibe::project::{pid}")
            .values(workdir=folder_b)
        )
    s_b = owner("POST", "/api/sessions", payload={"project_id": pid, "reuse_empty": True})
    assert s_b.status_code == 201
    assert s_b.get_json()["id"] != s_a.get_json()["id"]
    assert s_b.get_json()["workdir"] == os.path.abspath(folder_b)

    # Stale inherited model/reasoning_effort: changing Project defaults must not reuse an untouched chat
    # carrying the old snapshotted model or reasoning_effort (including clearing them back to None).
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(
            scope_settings.update()
            .where(scope_settings.c.scope_id == f"avibe::project::{pid}")
            .values(model="model-alpha", reasoning_effort="low")
        )
    m_a = owner("POST", "/api/sessions", payload={"project_id": pid, "reuse_empty": True})
    assert m_a.status_code == 201
    assert m_a.get_json()["model"] == "model-alpha"
    assert m_a.get_json()["reasoning_effort"] == "low"
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(
            scope_settings.update()
            .where(scope_settings.c.scope_id == f"avibe::project::{pid}")
            .values(model="model-beta", reasoning_effort="high")
        )
    m_b = owner("POST", "/api/sessions", payload={"project_id": pid, "reuse_empty": True})
    assert m_b.status_code == 201
    assert m_b.get_json()["id"] != m_a.get_json()["id"]
    assert m_b.get_json()["model"] == "model-beta"
    assert m_b.get_json()["reasoning_effort"] == "high"
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(
            scope_settings.update()
            .where(scope_settings.c.scope_id == f"avibe::project::{pid}")
            .values(model=None, reasoning_effort=None)
        )
    m_cleared = owner("POST", "/api/sessions", payload={"project_id": pid, "reuse_empty": True})
    assert m_cleared.status_code == 201
    assert m_cleared.get_json()["id"] != m_b.get_json()["id"]
    assert m_cleared.get_json()["model"] is None
    assert m_cleared.get_json()["reasoning_effort"] is None


def test_extra_round_session_activity_row_privacy_and_who_cache_emptied(management_http, monkeypatch, tmp_path):
    """Deputy extra-round #5 & #6:
    - #5: _workbench_event_visible_to_context enforces private empty-row visibility once for every
      session.activity event before the manager fast path, _publish_restored preserves only_user_key
      even if the row is deleted before delivery, and a real message delivery opens up all acts.
    - #6: same-Project Roster excludes private empty rows even after state_meta candidate cache is
      emptied while still listing visible peer chats."""
    from datetime import datetime, timezone
    from sqlalchemy import delete
    from core.services.who import Roster
    from storage import workbench_sessions_service
    from storage.models import state_meta
    from vibe.sse_broker import broker

    pid = _enable_topics_and_project(tmp_path)
    owner = management_http("owner")
    member = management_http("member")
    owner_ctx = AuthorizationContext(instance_role="owner", subject="owner", is_remote=True)
    member_ctx = AuthorizationContext(instance_role="member", subject="member", is_remote=True)

    # #5a: Private empty chat created by Member; second manager (Owner) hears NOTHING across every
    # session.activity act even without only_user_key on the frame.
    priv_res = member("POST", "/api/sessions", payload={"project_id": pid, "reuse_empty": True})
    assert priv_res.status_code == 201
    priv_sid = priv_res.get_json()["id"]
    priv_tok = (priv_res.get_json().get("metadata") or {}).get("opened_empty_token")

    for act in ("created", "updated", "title", "model", "pin", "archived", "restored", "show_page", "setting"):
        raw = json.dumps({
            "type": "session.activity",
            "data": {"session_id": priv_sid, "scope_id": f"avibe::project::{pid}", "project_id": pid, "event": act},
        })
        assert _workbench_event_visible_to_context(owner_ctx, "session.activity", raw) is False
        assert _workbench_event_visible_to_context(member_ctx, "session.activity", raw) is True

    # #5b: Hermetic archive + real HTTP restore emits a restored frame that stays private to Member
    # EVEN AFTER /empty deletes the row before a slow second manager dequeues the frame.
    with get_cached_sqlite_engine().begin() as conn:
        archived = workbench_sessions_service.archive_session(conn, priv_sid, authorization_context=member_ctx)
        assert archived["status"] == "archived"

    published: list[tuple[str, dict]] = []
    orig_publish = broker.publish
    monkeypatch.setattr(broker, "publish", lambda ev, data: (published.append((ev, data)), orig_publish(ev, data))[1])
    rest_res = member("POST", f"/api/sessions/{priv_sid}/restore")
    assert rest_res.status_code == 200
    restored_events = [d for ev, d in published if ev == "session.activity" and d.get("session_id") == priv_sid and d.get("event") == "restored"]
    assert restored_events and restored_events[-1].get("only_user_key") == "remote:member"
    restored_frame = json.dumps({"type": "session.activity", "data": restored_events[-1]})

    # Delete the restored private row via /empty, then deliver the earlier restored frame.
    del_res = member("DELETE", f"/api/sessions/{priv_sid}/empty?token={priv_tok}")
    assert del_res.status_code == 200 and del_res.get_json()["deleted"] is True
    assert _workbench_event_visible_to_context(owner_ctx, "session.activity", restored_frame) is False
    assert _workbench_event_visible_to_context(member_ctx, "session.activity", restored_frame) is True

    # #5c: After a real first message is enqueued, the second manager hears EVERY session.activity act.
    priv_send_res = member("POST", "/api/sessions", payload={"project_id": pid, "reuse_empty": True})
    assert priv_send_res.status_code == 201
    priv_send_sid = priv_send_res.get_json()["id"]
    with get_cached_sqlite_engine().begin() as conn:
        message_deliveries.enqueue_queued(
            conn,
            scope_id=f"avibe::project::{pid}",
            session_id=priv_send_sid,
            text="first real message",
        )
    for act in ("updated", "title", "model", "pin", "archived", "restored", "show_page", "setting"):
        raw = json.dumps({
            "type": "session.activity",
            "data": {"session_id": priv_send_sid, "scope_id": f"avibe::project::{pid}", "project_id": pid, "event": act},
        })
        assert _workbench_event_visible_to_context(owner_ctx, "session.activity", raw) is True

    # #6: Same-Project Roster with state_meta candidate cache emptied in between excludes private empty
    # rows cleanly (no WhoNotFound) while still returning visible peer chats in the same Project.
    peer_res = owner("POST", "/api/sessions", payload={"project_id": pid, "title": "Peer caller"})
    assert peer_res.status_code == 201
    peer_sid = peer_res.get_json()["id"]

    visible_peer_res = owner("POST", "/api/sessions", payload={"project_id": pid, "title": "Visible teammate chat"})
    assert visible_peer_res.status_code == 201
    visible_peer_sid = visible_peer_res.get_json()["id"]

    priv2_res = member("POST", "/api/sessions", payload={"project_id": pid, "reuse_empty": True})
    assert priv2_res.status_code == 201
    priv2_sid = priv2_res.get_json()["id"]

    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(delete(state_meta).where(state_meta.c.key.like("empty_topic.candidates:%")))

    with get_cached_sqlite_engine().connect() as conn:
        roster = Roster(conn, now=datetime.now(timezone.utc), caller=peer_sid)
        result = roster.everyone(all_rows=True)
    listed_ids = {
        row["session_id"]
        for rows in result["sessions"].values()
        for row in rows
        if isinstance(row, dict) and row.get("session_id")
    }
    assert visible_peer_sid in listed_ids
    assert priv2_sid not in listed_ids


def test_local_owner_sse_passthrough_blocks_remote_manager_private_chat(management_http, monkeypatch, tmp_path):
    """Deputy #6117 interaction check (sesdsyh9bmz5f/17927):
    On #6117's local-owner passthrough (context=None for session.activity; both context=None and
    instance_owner_context() for session.turn_state), a local owner listening on /api/events must
    NOT receive frames for a private empty chat opened by a remote manager (with or without
    only_user_key), and regains passthrough + delivery once promoted."""
    import asyncio
    import vibe.ui_server as ui_server
    from vibe.authorization import instance_owner_context
    from vibe.sse_broker import SSE_BROKER_CLOSED_EVENT, broker

    pid = _enable_topics_and_project(tmp_path)
    engine = get_cached_sqlite_engine()

    member = management_http("member")
    priv_res = member("POST", "/api/sessions", payload={"project_id": pid, "reuse_empty": True})
    assert priv_res.status_code == 201
    priv_sid = priv_res.get_json()["id"]

    empty_topic.subscribe(engine)
    untagged_act = json.dumps({
        "type": "session.activity",
        "data": {"session_id": priv_sid, "scope_id": f"avibe::project::{pid}", "project_id": pid, "event": "updated"},
    })
    turn_state_payload = json.dumps({
        "type": "session.turn_state",
        "data": {"session_id": priv_sid, "foreground": "running"},
    })
    tagged_created = json.dumps({
        "type": "session.activity",
        "data": {
            "session_id": priv_sid,
            "scope_id": f"avibe::project::{pid}",
            "project_id": pid,
            "event": "created",
            "only_user_key": "remote:member",
        },
    })
    for ctx in (None, instance_owner_context()):
        assert ui_server._local_owner_event_passes_through(ctx, "session.activity", tagged_created, engine) is False
        assert ui_server._local_owner_event_passes_through(ctx, "session.activity", untagged_act, engine) is False

    async def collect_local_owner_frames(ctx, events: list[tuple[str, str]]) -> list[str]:
        q: asyncio.Queue = asyncio.Queue()
        for item in events:
            q.put_nowait(item)
        q.put_nowait((SSE_BROKER_CLOSED_EVENT, ""))
        with monkeypatch.context() as mp:
            mp.setattr(broker, "subscribe", lambda **_kw: ("sub-local-test", q))
            mp.setattr(broker, "unsubscribe", lambda _sid: None)
            with ui_server.app.test_request_context("/api/events"):
                ui_server.g.authorization_context = ctx
                response = await ui_server.workbench_events()
                frames = [frame async for frame in response.body_iterator]
        return frames[3:]  # skip handshake + bridge status

    # Local owner listening on /api/events receives ZERO frames for the remote manager's private chat.
    for ctx in (None, instance_owner_context()):
        frames = asyncio.run(collect_local_owner_frames(ctx, [
            ("session.activity", tagged_created),
            ("session.activity", untagged_act),
        ]))
        assert frames == []

    # Promoting inside a transaction that rolls back must NEVER drop privacy from the primed cache.
    try:
        with engine.begin() as conn:
            assert empty_topic.mark_non_empty(conn, priv_sid) is True
            raise RuntimeError("simulated rollback")
    except RuntimeError:
        pass
    for ctx in (None, instance_owner_context()):
        assert ui_server._local_owner_event_passes_through(ctx, "session.activity", untagged_act, engine) is False
        assert asyncio.run(collect_local_owner_frames(ctx, [("session.activity", untagged_act)])) == []

    # After the remote manager commits a real first message, the first post-commit delivery verifies
    # the committed SQLite row, delivers to the local owner, and restores #6117's zero-hop passthrough.
    with engine.begin() as conn:
        message_deliveries.enqueue_queued(
            conn,
            scope_id=f"avibe::project::{pid}",
            session_id=priv_sid,
            text="first message promotes chat",
        )
    promoted_frames = asyncio.run(collect_local_owner_frames(instance_owner_context(), [
        ("session.activity", untagged_act),
    ]))
    assert len(promoted_frames) == 1 and priv_sid in promoted_frames[0]
    assert ui_server._local_owner_event_passes_through(None, "session.activity", untagged_act, engine) is True
    assert ui_server._local_owner_event_passes_through(instance_owner_context(), "session.turn_state", turn_state_payload, engine) is True
    assert ui_server._local_owner_event_passes_through(None, "session.turn_state", turn_state_payload, engine) is True

    # Verify empty_topic.subscribe primes via covering PK index on state_meta with zero agent_sessions scan.
    with engine.connect() as conn:
        plan_lines = [
            str(row[-1])
            for row in conn.exec_driver_sql(
                "EXPLAIN QUERY PLAN SELECT substr(key, 21) FROM state_meta "
                "WHERE key >= 'empty_topic.private:' AND key < 'empty_topic.private;'"
            ).fetchall()
        ]
    assert plan_lines and all("SCAN" not in line and "agent_sessions" not in line for line in plan_lines), plan_lines
    assert any("COVERING INDEX" in line for line in plan_lines), plan_lines


def test_before_request_uses_memory_fast_path_for_ordinary_sessions(management_http, tmp_path):
    """before_request must consult empty_topic.may_be_private before querying agent_sessions.metadata_json."""
    from sqlalchemy import event

    from storage import empty_topic, projects_service
    from storage.db import get_cached_sqlite_engine

    owner = management_http("owner")
    member = management_http("member")
    engine = get_cached_sqlite_engine()
    folder = tmp_path / "fastpath"
    folder.mkdir()
    with engine.begin() as conn:
        pid = projects_service.create_project(conn, str(folder), display_name="FastPath")["id"]

    ordinary = owner("POST", "/api/sessions", payload={"project_id": pid, "title": "Ordinary"}).get_json()["id"]
    private = owner("POST", "/api/sessions", payload={"project_id": pid, "reuse_empty": True}).get_json()["id"]

    # Prime the engine once via an ordinary request.
    assert owner("GET", f"/api/sessions/{ordinary}/turn-state").status_code == 200
    assert empty_topic.may_be_private(engine, ordinary) is False
    assert empty_topic.may_be_private(engine, private) is True

    metadata_reads: list[str] = []

    def _on_sql(_conn, _cursor, statement, _parameters, _context, _executemany):
        if "agent_sessions.metadata_json" in statement and "FROM agent_sessions" in statement:
            metadata_reads.append(statement)

    event.listen(engine, "before_cursor_execute", _on_sql)
    try:
        # Ordinary session skips the before_request metadata SQL read completely.
        assert owner("GET", f"/api/sessions/{ordinary}/turn-state").status_code == 200
        assert metadata_reads == []

        # Private empty session still checks SQL and hides 404 from another manager.
        assert member("GET", f"/api/sessions/{private}/turn-state").status_code == 404
        assert len(metadata_reads) == 1

        # Once promoted (PATCH title), one post-commit check drops it from the in-memory private set.
        assert owner("PATCH", f"/api/sessions/{private}", payload={"title": "Now public"}).status_code == 200
        assert member("GET", f"/api/sessions/{private}/turn-state").status_code == 200
        assert empty_topic.may_be_private(engine, private) is False
        metadata_reads.clear()
        assert member("GET", f"/api/sessions/{private}/turn-state").status_code == 200
        assert metadata_reads == []
    finally:
        event.remove(engine, "before_cursor_execute", _on_sql)

