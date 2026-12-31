"""Ordinary Vibey chat -> partner (keeping Session id, memory, Tasks & Watches) and back again."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from storage.importer import ensure_sqlite_state


@pytest.fixture()
def home(monkeypatch, tmp_path):
    from core.vibe_agents import VibeAgentStore

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    store = VibeAgentStore()
    try:
        store.ensure_builtin_default_agents([])
    finally:
        store.close()
    yield tmp_path


@pytest.fixture()
def service(home):
    from core.bots import BotService

    with BotService() as bots:
        yield bots


def _create_project(conn, project_id: str, name: str, workdir: str) -> str:
    from storage import projects_service
    from storage.models import scopes

    project = projects_service.create_project(conn, workdir, display_name=name)
    conn.execute(update(scopes).where(scopes.c.id == project["scope_id"]).values(display_name=name))
    return str(project["scope_id"])


def _create_chat(
    conn,
    *,
    scope_id: str | None,
    title: str | None = "Mobile interaction design",
    backend: str = "vibey",
    visibility: str = "foreground",
    workdir: str | None = None,
    native_session_id: str = "native_chat_1",
    agent_id: str | None = None,
    agent_name: str | None = None,
    model: str | None = "claude-opus-5-6",
    reasoning_effort: str | None = "high",
    metadata: dict | None = None,
) -> dict:
    from storage.models import agent_sessions
    from storage.workbench_sessions_service import create_session

    session = create_session(
        conn,
        scope_id=scope_id,
        agent_backend=backend,
        agent_id=agent_id,
        agent_name=agent_name,
        title=title,
        visibility=visibility,
        workdir=workdir,
        model=model,
        reasoning_effort=reasoning_effort,
        metadata=metadata,
    )
    conn.execute(
        update(agent_sessions)
        .where(agent_sessions.c.id == session["id"])
        .values(native_session_id=native_session_id)
    )
    session["native_session_id"] = native_session_id
    return session


def _seed_task_and_watch(conn, session_id: str) -> tuple[str, str]:
    from storage.models import run_definitions

    now = "2026-12-30T10:00:00Z"
    task_id = f"task_{uuid.uuid4().hex[:8]}"
    watch_id = f"watch_{uuid.uuid4().hex[:8]}"
    conn.execute(
        run_definitions.insert().values(
            id=task_id,
            definition_type="scheduled",
            name="daily-check",
            enabled=1,
            schedule_type="cron",
            cron="0 9 * * *",
            session_policy="existing",
            session_id=session_id,
            prompt="check status",
            metadata_json=json.dumps({"owner_session_id": session_id}),
            created_at=now,
            updated_at=now,
        )
    )
    conn.execute(
        run_definitions.insert().values(
            id=watch_id,
            definition_type="watch",
            name="watch-pr",
            enabled=1,
            mode="forever",
            session_policy="existing",
            session_id=session_id,
            prompt="watch pr",
            metadata_json=json.dumps({"owner_session_id": session_id}),
            created_at=now,
            updated_at=now,
        )
    )
    return task_id, watch_id


def test_promote_chat_keeps_id_memory_workdir_tasks_and_returns_cleanly(service, tmp_path):
    from core.bots import BotError, handle_taken, list_visible_bots_in
    from core.notification_categories import CATEGORY_BOT, current_bot_session_ids, current_bot_session_predicate
    from storage import messages_service, rooms, topic_list, workbench_sessions_service
    from storage.agent_session_rows import (
        bot_handle_for_session,
        bot_session_id_for_handle,
        is_bot_session,
        is_reserved_bot_session,
        visible_bot_session_agent_id,
    )
    from storage.models import agent_sessions, agents, run_definitions
    from vibe.authorization import instance_owner_context

    ctx = instance_owner_context()
    project_dir = tmp_path / "proj_avibe"
    project_dir.mkdir()

    with service.engine.begin() as conn:
        scope_id = _create_project(conn, "proj_avibe", "avibe", str(project_dir))
        vibey_agent = service.store.get_builtin_default_agent_for_backend("vibey")
        chat = _create_chat(
            conn,
            scope_id=scope_id,
            title="Mobile interaction design",
            native_session_id="native_keep_me",
            agent_id=vibey_agent.id,
            agent_name=vibey_agent.name,
        )
        sid = chat["id"]
        orig_agent_id = vibey_agent.id
        messages_service.append(
            conn,
            scope_id=scope_id,
            session_id=sid,
            platform="avibe",
            author="user",
            message_type="user",
            text="Keep the bottom tab bar rules.",
        )
        task_id, watch_id = _seed_task_and_watch(conn, sid)

    # Promote in place.
    bot, transition = service.promote_chat(sid, display_name="Designer", authorization_context=ctx)
    assert bot.handle == "designer"
    assert bot.session_id == sid
    assert bot.display_name == "Designer"
    assert bot.role == "Mobile interaction design"
    assert bot.from_chat is not None
    assert bot.from_chat_project_name == "avibe"
    assert transition["previous_scope_id"] == scope_id

    payload = bot.to_payload()
    assert payload["session_id"] == sid
    assert payload["from_chat"] == {"title": "Mobile interaction design", "project_name": "avibe"}

    # Session row kept its ID, native_session_id, workdir, messages, and became a foreground Bot main chat.
    with service.engine.connect() as conn:
        row = conn.execute(select(agent_sessions).where(agent_sessions.c.id == sid)).mappings().one()
        assert row["scope_id"] is None
        assert row["visibility"] == "foreground"
        assert row["title"] == "Designer"
        assert row["workdir"] == str(project_dir)
        assert row["native_session_id"] == "native_keep_me"
        assert json.loads(row["metadata_json"])["kind"] == "bot"
        assert row["agent_id"] == bot.agent.id

        # Identity, visibility, routing, and notification category parity on kept ID.
        assert is_bot_session(conn, sid) is True
        assert is_reserved_bot_session(conn, sid) is True
        assert visible_bot_session_agent_id(conn, sid) == bot.agent.id
        assert bot_handle_for_session(conn, sid) == "designer"
        assert bot_session_id_for_handle(conn, "designer") == sid
        assert rooms.address_of(sid, conn=conn) == "designer"
        assert rooms.spoken_in(sid, "designer", conn=conn) == sid
        assert any(b.session_id == sid for b in list_visible_bots_in(conn))
        assert sid in current_bot_session_ids(conn)
        assert conn.scalar(
            select(agent_sessions.c.id).where(
                agent_sessions.c.id == sid,
                current_bot_session_predicate(agent_sessions.c.id),
            )
        ) == sid
        assert topic_list.placement(conn, ctx, sid) is None

        # Messages preserved verbatim.
        msgs = messages_service.list_session_messages(conn, session_id=sid, authorization_context=ctx)["messages"]
        assert any("Keep the bottom tab bar rules." in (m.get("text") or "") for m in msgs)

    # ensure_home succeeds with kept workdir (no MainSessionInvariantError).
    home_session = service.ensure_home(bot, authorization_context=ctx)
    assert home_session["id"] == sid
    assert home_session["workdir"] == str(project_dir)

    # Archive & arbitrary session updates are refused while it is a Bot.
    with service.engine.begin() as conn:
        with pytest.raises(workbench_sessions_service.ReservedSessionError):
            workbench_sessions_service.update_session(
                conn, sid, title="Illegal rename", authorization_context=ctx
            )

    # update_bot syncs title on the kept session ID.
    updated = service.update_bot("designer", display_name="Lead Designer", authorization_context=ctx)
    assert updated.display_name == "Lead Designer"
    with service.engine.connect() as conn:
        assert conn.scalar(select(agent_sessions.c.title).where(agent_sessions.c.id == sid)) == "Lead Designer"

    # Open a further partner topic `top…` with this promoted partner.
    with service.engine.begin() as conn:
        topic_id = workbench_sessions_service.create_partner_topic(
            conn,
            agent_id=bot.agent.id,
            title="Back gesture in Settings",
            project_id=None,
            opened_from=None,
        )
        assert rooms.person_of(conn, topic_id) == sid
        assert rooms.spoken_in(sid, topic_id, conn=conn) == topic_id
        topic_payload = workbench_sessions_service.get_session(conn, topic_id, authorization_context=ctx)
        assert topic_payload["person_id"] == sid

    # removal_preview counts active topics, leaves Tasks & Watches at 0 (they keep running!).
    counts = service.removal_preview("designer", authorization_context=ctx)
    assert counts["topics"] == 1
    assert counts["tasks"] == 0
    assert counts["watches"] == 0
    assert counts["stopped_commands"] == 0

    # Remove from Bots ("back again"): returns to old Project with old title & original agent.
    removed = service.remove_bot("designer", authorization_context=ctx)
    assert removed.returned_chat is not None
    assert removed.returned_chat["session_id"] == sid
    assert removed.returned_chat["scope_id"] == scope_id
    assert removed.returned_chat["title"] == "Mobile interaction design"

    with service.engine.connect() as conn:
        row = conn.execute(select(agent_sessions).where(agent_sessions.c.id == sid)).mappings().one()
        assert row["scope_id"] == scope_id
        assert row["title"] == "Mobile interaction design"
        assert row["agent_id"] == orig_agent_id
        assert "kind" not in json.loads(row["metadata_json"] or "{}")

        # No longer a Bot session; reappears in topic list; Tasks & Watches stay enabled!
        assert is_bot_session(conn, sid) is False
        assert is_reserved_bot_session(conn, sid) is False
        assert visible_bot_session_agent_id(conn, sid) is None
        assert sid not in current_bot_session_ids(conn)
        assert topic_list.placement(conn, ctx, sid) is not None

        for def_id in (task_id, watch_id):
            def_row = conn.execute(select(run_definitions).where(run_definitions.c.id == def_id)).mappings().one()
            assert def_row["enabled"] == 1
            assert "bot_pause" not in json.loads(def_row["metadata_json"] or "{}")

        # Temporary Bot Agent is archived & disabled; handle stays reserved.
        bot_agent_row = conn.execute(select(agents).where(agents.c.id == bot.agent.id)).mappings().one()
        assert bot_agent_row["archived_at"] is not None
        assert bot_agent_row["enabled"] == 0
        assert handle_taken(conn, "designer") is True

        # Leftover topic stays readable, with partner gone (`person_of(gone=False) is None`).
        assert rooms.person_of(conn, topic_id, gone=False) is None
        assert rooms.person_of(conn, topic_id, gone=True) == sid
        topic_after = workbench_sessions_service.get_session(conn, topic_id, authorization_context=ctx)
        assert topic_after["person_id"] is None

    # Can be promoted again cleanly (takes next free handle `designer-2`).
    bot2, _ = service.promote_chat(sid, display_name="Designer", authorization_context=ctx)
    assert bot2.handle == "designer-2"
    assert bot2.session_id == sid
    assert bot2.to_payload()["session_id"] == sid


def test_promote_hidden_background_chat_and_return_when_old_project_archived(service, tmp_path):
    from storage.models import agent_sessions, scope_settings
    from vibe.authorization import instance_owner_context

    ctx = instance_owner_context()
    project_dir = tmp_path / "proj_old"
    project_dir.mkdir()

    with service.engine.begin() as conn:
        scope_id = _create_project(conn, "proj_old", "Old Project", str(project_dir))
        chat = _create_chat(
            conn,
            scope_id=scope_id,
            title="Hidden notes",
            visibility="background",
        )
        sid = chat["id"]

    # Hidden chat is eligible and comes out to foreground.
    bot, _ = service.promote_chat(sid, display_name="Helper", authorization_context=ctx)
    assert bot.from_chat_project_name == "Old Project"
    with service.engine.connect() as conn:
        row = conn.execute(select(agent_sessions).where(agent_sessions.c.id == sid)).mappings().one()
        assert row["visibility"] == "foreground"
        assert row["scope_id"] is None

    # Archive the old Project before removing the partner.
    with service.engine.begin() as conn:
        conn.execute(update(scope_settings).where(scope_settings.c.scope_id == scope_id).values(enabled=0))

    # Live read reports project_name=None because the old Project is gone.
    refreshed = service.get_bot(bot.handle, authorization_context=ctx)
    assert refreshed.to_payload()["from_chat"] == {"title": "Hidden notes", "project_name": None}

    # Removing puts the chat back in NO Project (scope_id=None).
    removed = service.remove_bot(bot.handle, authorization_context=ctx)
    assert removed.returned_chat is not None
    assert removed.returned_chat["scope_id"] is None
    with service.engine.connect() as conn:
        row = conn.execute(select(agent_sessions).where(agent_sessions.c.id == sid)).mappings().one()
        assert row["scope_id"] is None
        assert row["title"] == "Hidden notes"


def test_promote_chat_eligibility_and_limit_refusals(service, tmp_path):
    from core.bots import MAX_CUSTOM_BOTS, BotError, bot_chat_backend_supported
    from storage import empty_topic, workbench_sessions_service
    from storage.models import agent_sessions
    from vibe.authorization import AuthorizationContext, instance_owner_context

    assert bot_chat_backend_supported("vibey") is True
    assert bot_chat_backend_supported("claude") is False
    assert bot_chat_backend_supported("codex") is False
    assert bot_chat_backend_supported("opencode") is False

    owner = instance_owner_context()
    other_manager = AuthorizationContext(
        is_remote=True,
        subject="user_other",
        instance_role="member",
    )

    with service.engine.begin() as conn:
        # Non-Vibey chat refused.
        claude_chat = _create_chat(conn, scope_id=None, title="Claude chat", backend="claude")
        # Archived chat refused.
        archived_chat = _create_chat(conn, scope_id=None, title="Archived chat", backend="vibey")
        conn.execute(
            update(agent_sessions).where(agent_sessions.c.id == archived_chat["id"]).values(status="archived")
        )
        # IM scope chat refused.
        from storage.models import scopes

        conn.execute(
            scopes.insert().values(
                id="slack::channel::C123",
                platform="slack",
                scope_type="channel",
                native_id="C123",
                native_type="channel",
                display_name="#general",
                is_private=0,
                supports_threads=1,
                metadata_json="{}",
                first_seen_at="2026-12-30T10:00:00Z",
                last_seen_at="2026-12-30T10:00:00Z",
                updated_at="2026-12-30T10:00:00Z",
            )
        )
        im_chat = _create_chat(conn, scope_id=None, title="Slack chat", backend="vibey")
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == im_chat["id"])
            .values(scope_id="slack::channel::C123")
        )
        # Private empty chat visible only to its creator.
        empty_meta = empty_topic.stamp_opened_empty({}, owner)
        private_chat = _create_chat(conn, scope_id=None, title=None, backend="vibey", metadata=empty_meta)
        empty_topic._record_private_index(conn, private_chat["id"], empty_topic.creator_key(owner), "2026-12-30T10:00:00Z")

    with pytest.raises(BotError) as exc_backend:
        service.promote_chat(claude_chat["id"], display_name="No", authorization_context=owner)
    assert exc_backend.value.code == "bot_chat_backend"
    assert exc_backend.value.status == 409

    with pytest.raises(BotError) as exc_archived:
        service.promote_chat(archived_chat["id"], display_name="No", authorization_context=owner)
    assert exc_archived.value.code == "bot_chat_not_eligible"

    with pytest.raises(BotError) as exc_im:
        service.promote_chat(im_chat["id"], display_name="No", authorization_context=owner)
    assert exc_im.value.code == "bot_chat_not_eligible"

    # Another manager cannot promote someone else's private untouched empty chat.
    with pytest.raises(BotError) as exc_private:
        service.promote_chat(private_chat["id"], display_name="Sneak", authorization_context=other_manager)
    assert exc_private.value.code == "bot_chat_not_found"
    assert exc_private.value.status == 404

    # Creator promotes their private empty chat -> empty markers cleared!
    promoted_empty, trans = service.promote_chat(private_chat["id"], display_name="Fresh", authorization_context=owner)
    assert trans["was_empty"] is True
    with service.engine.connect() as conn:
        raw_meta = conn.scalar(select(agent_sessions.c.metadata_json).where(agent_sessions.c.id == private_chat["id"]))
        assert empty_topic.opened_empty_by(raw_meta) is None

    # Promoting an already-promoted chat or partner topic is refused.
    with pytest.raises(BotError) as exc_already:
        service.promote_chat(promoted_empty.session_id, display_name="Again", authorization_context=owner)
    assert exc_already.value.code == "bot_chat_already_bot"

    with service.engine.begin() as conn:
        topic_id = workbench_sessions_service.create_partner_topic(
            conn, agent_id=promoted_empty.agent.id, title="Subtopic", project_id=None, opened_from=None
        )
    with pytest.raises(BotError) as exc_topic:
        service.promote_chat(topic_id, display_name="Sub", authorization_context=owner)
    assert exc_topic.value.code == "bot_chat_not_eligible"

    # Filling up to MAX_CUSTOM_BOTS refuses the next promotion with bot_limit_reached.
    for i in range(MAX_CUSTOM_BOTS - 1):
        service.create_bot(display_name=f"Bot {i}", authorization_context=owner)

    with service.engine.begin() as conn:
        extra_chat = _create_chat(conn, scope_id=None, title="Extra", backend="vibey")
    with pytest.raises(BotError) as exc_limit:
        service.promote_chat(extra_chat["id"], display_name="Overflow", authorization_context=owner)
    assert exc_limit.value.code == "bot_limit_reached"
    assert exc_limit.value.status == 409


def test_from_chat_http_route_and_viewer_refusal(service, home, tmp_path):
    from tests.ui_server_test_helpers import csrf_headers
    from vibe.authorization import http_authorization_policy
    from vibe.ui_server import app

    assert http_authorization_policy("POST", "/api/bots/from-chat").minimum_role == "member"

    project_dir = tmp_path / "proj_http"
    project_dir.mkdir()
    with service.engine.begin() as conn:
        scope_id = _create_project(conn, "proj_http", "HTTP Proj", str(project_dir))
        chat = _create_chat(conn, scope_id=scope_id, title="Release notes")
        sid = chat["id"]

    client = app.test_client()
    resp = client.post(
        "/api/bots/from-chat",
        json={"session_id": sid, "display_name": "Writer"},
        headers=csrf_headers(client),
    )
    assert resp.status_code == 201
    body = resp.get_json()
    assert body["ok"] is True
    assert body["bot"]["handle"] == "writer"
    assert body["bot"]["session_id"] == sid
    assert body["bot"]["from_chat"] == {"title": "Release notes", "project_name": "HTTP Proj"}

    listing = client.get("/api/bots").get_json()
    listed_writer = next(b for b in listing["bots"] if b["handle"] == "writer")
    assert listed_writer["session_id"] == sid
    assert listed_writer["from_chat"] == {"title": "Release notes", "project_name": "HTTP Proj"}

    removed = client.delete("/api/bots/writer", headers=csrf_headers(client))
    assert removed.status_code == 200
    rem_body = removed.get_json()
    assert rem_body["ok"] is True
    assert rem_body["returned_chat"]["session_id"] == sid
    assert rem_body["returned_chat"]["scope_id"] == scope_id


def test_bot_for_turn_recognizes_promoted_partner_retained_workdir(service, tmp_path):
    """Codex P1 #1: promoted partner running in its retained Project workdir receives Bot prompt blocks."""
    from core.system_prompt_injection import bot_for_turn
    from vibe.authorization import instance_owner_context

    ctx = instance_owner_context()
    project_dir = tmp_path / "proj_prompt"
    project_dir.mkdir()
    other_dir = tmp_path / "somewhere_else"
    other_dir.mkdir()

    with service.engine.begin() as conn:
        scope_id = _create_project(conn, "proj_prompt", "Prompt Proj", str(project_dir))
        chat = _create_chat(conn, scope_id=scope_id, title="Design partner")
        sid = chat["id"]

    bot, _ = service.promote_chat(sid, display_name="Designer", authorization_context=ctx)

    resolved = bot_for_turn(service.store, agent_id=bot.agent.id, cwd=str(project_dir))
    assert resolved is not None
    assert resolved.handle == bot.handle
    assert resolved.session_id == sid
    assert resolved.display_name == "Designer"
    assert resolved.role == "Design partner"

    # Running the same Agent in an unrelated directory does NOT receive Bot sections.
    assert bot_for_turn(service.store, agent_id=bot.agent.id, cwd=str(other_dir)) is None


def test_historical_partner_turn_privacy_survives_returning_chat_to_project(service, tmp_path):
    """Codex P1 #2: returning a promoted chat to a Viewer-readable Project keeps private partner turns hidden."""
    from storage.agent_activity_service import private_steps
    from storage.models import message_deliveries, session_turns
    from vibe.authorization import AuthorizationContext, instance_owner_context

    owner = instance_owner_context()
    viewer = AuthorizationContext(is_remote=True, subject="user_viewer", instance_role="viewer")
    project_dir = tmp_path / "proj_priv"
    project_dir.mkdir()

    with service.engine.begin() as conn:
        scope_id = _create_project(conn, "proj_priv", "Shared Proj", str(project_dir))
        chat = _create_chat(conn, scope_id=scope_id, title="Shared topic")
        sid = chat["id"]

    bot, _ = service.promote_chat(sid, display_name="Advisor", authorization_context=owner)

    # Record a partner-era turn that spoke by send (private topic work).
    now = "2026-12-30T11:00:00Z"
    partner_turn_id = "turn_partner_private_1"
    later_ordinary_turn_id = "turn_ordinary_after_1"

    def _insert_turn(conn, turn_id: str, delivery_id: str, ts: str) -> None:
        from storage import messages_service

        msg = messages_service.append(
            conn,
            scope_id=None,
            session_id=sid,
            platform="avibe",
            author="user",
            message_type="user",
            text=f"question {turn_id}",
        )
        conn.execute(
            message_deliveries.insert().values(
                id=delivery_id,
                session_id=sid,
                message_id=msg["id"],
                state="accepted",
                priority="p1",
                snapshot_sha256=f"snap_{turn_id}",
                dispatch_sha256=f"sha_{turn_id}",
                turn_id=turn_id,
                turn_role="initial",
                turn_position=0,
                materialized_at=ts,
                submitted_at=ts,
                updated_at=ts,
            )
        )
        conn.execute(
            session_turns.insert().values(
                id=turn_id,
                session_id=sid,
                initial_delivery_id=delivery_id,
                state="terminal",
                backend="vibey",
                start_attempt_id=f"att_{turn_id}",
                start_receipt_outcome="accepted",
                dispatch_text="question",
                dispatch_sha256=f"sha_{turn_id}",
                terminal_outcome="completed",
                settled_by="runtime",
                terminal_evidence_kind="reply",
                terminal_at=ts,
                terminal_evidence_json=json.dumps({"speaks_by_send": True}),
                created_at=ts,
                updated_at=ts,
            )
        )

    with service.engine.begin() as conn:
        _insert_turn(conn, partner_turn_id, "del_partner_1", now)
        assert private_steps(conn, sid, viewer, (partner_turn_id,)) is True
        assert private_steps(conn, sid, owner, (partner_turn_id,)) is False

    # Return the partner back to the Shared Project as an ordinary chat.
    service.remove_bot(bot.handle, authorization_context=owner)

    # Historical partner turn stays hidden from Viewers; a new ordinary turn later is visible.
    with service.engine.begin() as conn:
        _insert_turn(conn, later_ordinary_turn_id, "del_ordinary_1", "2026-12-30T12:00:00Z")
        assert private_steps(conn, sid, viewer, (partner_turn_id,)) is True
        assert private_steps(conn, sid, owner, (partner_turn_id,)) is False
        assert private_steps(conn, sid, viewer, (later_ordinary_turn_id,)) is False


def test_active_private_turn_keeps_partner_private_stamp_through_terminalize(service, home):
    """Codex R5 P1: removing a promoted partner mid-turn preserves $.partner_private when terminalize_turn settles it."""
    from storage import message_deliveries, messages_service
    from storage.agent_activity_service import private_steps
    from storage.models import message_deliveries as md_table, session_turns
    from vibe.authorization import AuthorizationContext

    proj_dir = home / "active-priv-proj"
    proj_dir.mkdir()
    owner = AuthorizationContext(is_remote=False, subject="owner", instance_role="owner")
    viewer = AuthorizationContext(is_remote=True, subject="viewer-1", instance_role="viewer")
    with service.engine.begin() as conn:
        scope_id = _create_project(conn, "proj_act_priv", "ActivePrivProj", str(proj_dir))
        sid = _create_chat(conn, scope_id=scope_id, workdir=str(proj_dir), title="Mid-turn chat")["id"]

    bot, _ = service.promote_chat(sid, display_name="MidTurnPartner", authorization_context=owner)
    now = "2026-12-30T15:00:00Z"
    turn_id = "turn_active_mid_remove"
    delivery_id = "del_active_mid_remove"
    with service.engine.begin() as conn:
        msg = messages_service.append(
            conn,
            scope_id=None,
            session_id=sid,
            platform="avibe",
            author="user",
            message_type="user",
            text="sensitive topic work",
        )
        conn.execute(
            md_table.insert().values(
                id=delivery_id,
                session_id=sid,
                message_id=msg["id"],
                state="accepted",
                priority="p1",
                snapshot_sha256="snap_mid",
                dispatch_sha256="disp_mid",
                turn_id=turn_id,
                turn_role="initial",
                turn_position=0,
                materialized_at=now,
                submitted_at=now,
                updated_at=now,
            )
        )
        conn.execute(
            session_turns.insert().values(
                id=turn_id,
                session_id=sid,
                initial_delivery_id=delivery_id,
                state="active",
                backend="vibey",
                start_attempt_id="att_mid",
                start_receipt_outcome="accepted",
                dispatch_text="sensitive topic work",
                dispatch_sha256="disp_mid",
                terminal_evidence_json=json.dumps({"speaks_by_send": True}),
                created_at=now,
                updated_at=now,
            )
        )

    # Remove while the turn is still active -> stamps $.partner_private = true.
    service.remove_bot(bot.handle, authorization_context=owner)

    # Settle the active turn afterwards -> terminalize_turn must preserve partner_private.
    with service.engine.begin() as conn:
        res = message_deliveries.terminalize_turn(
            conn,
            turn_id,
            outcome="completed",
            settled_by="runtime",
            evidence_kind="reply",
            evidence={"result_text": "done"},
        )
        assert res["changed"] is True
        saved = json.loads(res["turn"]["terminal_evidence_json"])
        assert saved.get("partner_private") is True
        assert private_steps(conn, sid, viewer, (turn_id,)) is True
        assert private_steps(conn, sid, owner, (turn_id,)) is False


def test_sse_moved_payload_delivery_on_promotion_and_return(home, monkeypatch):
    """SSE moved events omit project_id on promotion (drop row) and previous_project_id on return."""
    from storage import project_access_service
    from storage.db import get_cached_sqlite_engine
    from tests.ui_server_test_helpers import csrf_headers
    from vibe import ui_server
    from vibe.authorization import AuthorizationContext

    engine = get_cached_sqlite_engine()
    proj_dir = home / "sse-proj"
    proj_dir.mkdir()
    with engine.begin() as conn:
        scope_id = _create_project(conn, "proj_sse", "avibe", str(proj_dir))
        proj_id = project_access_service.project_id_from_scope_id(scope_id)
        assert proj_id is not None
        proj_sid = _create_chat(conn, scope_id=scope_id, workdir=str(proj_dir), title="Project chat")["id"]
        root_sid = _create_chat(conn, scope_id=None, workdir=str(proj_dir), title="Root chat")["id"]
        assert project_access_service.apply_project_access_intent(
            conn,
            {
                "project_id": proj_id,
                "revision": 1,
                "mode": "restricted",
                "bindings": [
                    {"principal_kind": "email", "principal_value": "viewer@example.com", "access_role": "viewer"},
                ],
            },
        )

    from vibe.sse_broker import broker

    broker_events: list[tuple[str, dict]] = []
    orig_broker = broker.publish

    def _capture_broker(event_type, payload):
        if isinstance(payload, dict):
            broker_events.append((event_type, dict(payload)))
        return orig_broker(event_type, payload)

    monkeypatch.setattr(broker, "publish", _capture_broker)

    owner_ctx = AuthorizationContext(is_remote=False, subject="owner-1", instance_role="owner")
    viewer_ctx = AuthorizationContext(
        is_remote=True, subject="viewer-1", email="viewer@example.com", instance_role="viewer"
    )
    outsider_ctx = AuthorizationContext(
        is_remote=True, subject="outsider-1", email="outsider@example.com", instance_role="viewer"
    )

    def _deliver(raw_event, ctx):
        wire = json.dumps({"type": "session.activity", "data": raw_event})
        out = ui_server._workbench_payload_for_delivery(ctx, "session.activity", wire)
        return json.loads(out)["data"] if out is not None else None

    client = ui_server.app.test_client()

    # 1. Promote Project chat: Owner & Project Viewer get previous_project_id and NO project_id; outsider gets None.
    broker_events.clear()
    resp = client.post(
        "/api/bots/from-chat",
        json={"session_id": proj_sid, "display_name": "Design Lead"},
        headers=csrf_headers(client),
    )
    assert resp.status_code == 201
    handle_proj = resp.get_json()["bot"]["handle"]
    [moved_ev] = [d for et, d in broker_events if et == "session.activity" and d.get("event") == "moved"]
    assert _deliver(moved_ev, owner_ctx) == {
        "event": "moved",
        "session_id": proj_sid,
        "previous_project_id": proj_id,
    }
    assert _deliver(moved_ev, viewer_ctx) == {
        "event": "moved",
        "session_id": proj_sid,
        "previous_project_id": proj_id,
    }
    assert _deliver(moved_ev, outsider_ctx) is None

    # 2. Promote no-Project chat: Owner gets previous_project_id=None and NO project_id; Viewers get None.
    broker_events.clear()
    resp_root = client.post(
        "/api/bots/from-chat",
        json={"session_id": root_sid, "display_name": "Ops Lead"},
        headers=csrf_headers(client),
    )
    assert resp_root.status_code == 201
    handle_root = resp_root.get_json()["bot"]["handle"]
    [moved_root] = [d for et, d in broker_events if et == "session.activity" and d.get("event") == "moved"]
    assert _deliver(moved_root, owner_ctx) == {
        "event": "moved",
        "session_id": root_sid,
        "previous_project_id": None,
    }
    assert _deliver(moved_root, viewer_ctx) is None

    # 3. Return Project partner: Owner & Project Viewer get project_id and NO previous_project_id.
    broker_events.clear()
    resp_del = client.delete(f"/api/bots/{handle_proj}", headers=csrf_headers(client))
    assert resp_del.status_code == 200
    [back_ev] = [d for et, d in broker_events if et == "session.activity" and d.get("event") == "moved"]
    assert _deliver(back_ev, owner_ctx) == {
        "event": "moved",
        "session_id": proj_sid,
        "project_id": proj_id,
    }
    assert _deliver(back_ev, viewer_ctx) == {
        "event": "moved",
        "session_id": proj_sid,
        "project_id": proj_id,
    }
    assert _deliver(back_ev, outsider_ctx) is None

    # 4. Return no-Project partner: Owner gets project_id=None and NO previous_project_id.
    broker_events.clear()
    resp_del_root = client.delete(f"/api/bots/{handle_root}", headers=csrf_headers(client))
    assert resp_del_root.status_code == 200
    [back_root] = [d for et, d in broker_events if et == "session.activity" and d.get("event") == "moved"]
    assert _deliver(back_root, owner_ctx) == {
        "event": "moved",
        "session_id": root_sid,
        "project_id": None,
    }
    assert _deliver(back_root, viewer_ctx) is None


def test_home_relocation_rebases_promoted_from_chat_workdir(tmp_path, monkeypatch):
    """Moving AVIBE_HOME rebases agents.metadata_json.bot.from_chat.workdir alongside agent_sessions.workdir."""
    import shutil

    from config.home_record import note_service_home
    from config.v2_config import V2Config
    from core.bots import BotService
    from core.system_prompt_injection import bot_for_turn
    from core.vibe_agents import VibeAgentStore
    from storage import home_relocation
    from storage.db import dispose_cached_sqlite_engines, get_cached_sqlite_engine
    from storage.models import agent_sessions, agents

    old_home = tmp_path.resolve() / "old"
    monkeypatch.setenv("AVIBE_HOME", str(old_home))
    ensure_sqlite_state()
    cfg = V2Config.default()
    chat_dir = old_home / "chats" / "work"
    chat_dir.mkdir(parents=True)
    cfg.runtime.default_cwd = str(chat_dir)
    cfg.save()
    note_service_home()

    store = VibeAgentStore()
    try:
        store.ensure_builtin_default_agents([])
    finally:
        store.close()

    with BotService() as bots:
        with bots.engine.begin() as conn:
            sid = _create_chat(conn, scope_id=None, workdir=str(chat_dir), title="Relocated chat")["id"]
        bot, _ = bots.promote_chat(sid, display_name="Relocated Partner")

    dispose_cached_sqlite_engines()
    new_home = tmp_path.resolve() / "new"
    shutil.move(str(old_home), str(new_home))
    monkeypatch.setenv("AVIBE_HOME", str(new_home))
    note_service_home()

    home_relocation.relocate_home_stores(V2Config.load())

    expected_workdir = str((new_home / "chats" / "work").resolve())
    engine = get_cached_sqlite_engine()
    with engine.connect() as conn:
        meta_raw = conn.execute(select(agents.c.metadata_json).where(agents.c.normalized_name == bot.handle)).scalar()
        meta = json.loads(meta_raw)
        assert meta["bot"]["from_chat"]["workdir"] == expected_workdir
        sess_wd = conn.execute(select(agent_sessions.c.workdir).where(agent_sessions.c.id == sid)).scalar()
        assert sess_wd == expected_workdir

    with BotService() as bots:
        reloaded = bots.get_bot(bot.handle)
        assert bot_for_turn(bots.store, agent_id=reloaded.agent.id, cwd=expected_workdir) is not None
        home_session = bots.ensure_home(reloaded)
        assert home_session["workdir"] == expected_workdir


def test_todos_and_viewer_metadata_for_promoted_partner(service, home):
    """todos.named/line use the handle for kept IDs, and Viewers still receive metadata.kind == 'bot'."""
    from core import todos
    from storage import message_todos, messages_service, workbench_sessions_service

    workdir = str(home / "todos-work")
    (home / "todos-work").mkdir()
    with service.engine.begin() as conn:
        sid = _create_chat(conn, scope_id=None, workdir=workdir, title="Todo chat")["id"]

    bot, _ = service.promote_chat(sid, display_name="Planner")

    with service.engine.begin() as conn:
        assert todos.named(sid, 42, 0, conn=conn) == f"{bot.handle}/42"
        assert todos.named(sid, None, 0, conn=conn) == bot.handle
        msg = messages_service.append(
            conn,
            scope_id=None,
            session_id=sid,
            platform="avibe",
            author="agent",
            message_type="assistant",
            text="Check the rollout",
        )
        message_todos.put(conn, sid, msg["id"], 0, by="agent", line="Check the rollout")
        text = todos.line(conn, sid, {"id": msg["id"], "session_id": sid, "author": "agent"}, 0, "struck", "waits/")
        assert f"{bot.handle}" in text
        assert sid not in text

        from vibe.authorization import AuthorizationContext

        viewer_ctx = AuthorizationContext(is_remote=True, subject="viewer-1", instance_role="viewer")
        with pytest.raises(LookupError):
            workbench_sessions_service.get_session(conn, sid, authorization_context=viewer_ctx)
        viewer_row = workbench_sessions_service.get_session(
            conn, sid, authorization_context=viewer_ctx, bot_conversation=True
        )
        assert viewer_row is not None
        assert viewer_row["metadata"] == {"kind": "bot"}
        assert viewer_row["workdir"] is None


def test_cross_process_promotion_and_removal_immediately_visible(home):
    """Another process promoting/removing a chat updates bot_session_id_for_handle and may_be_bot_session immediately."""
    import os
    import subprocess
    import sys

    from storage.agent_session_rows import bot_session_id_for_handle, is_bot_session, may_be_bot_session
    from storage.db import get_cached_sqlite_engine

    engine = get_cached_sqlite_engine()
    chat_dir = home / "xproc"
    chat_dir.mkdir()
    with engine.begin() as conn:
        sid = _create_chat(conn, scope_id=None, workdir=str(chat_dir), title="Cross-process chat")["id"]

    # Prime the parent process's probe & lookup before the child process writes.
    assert may_be_bot_session(engine, sid) is False
    with engine.connect() as conn:
        assert bot_session_id_for_handle(conn, "writer") == "ses_writer"
        assert is_bot_session(conn, sid) is False

    env = {**os.environ, "AVIBE_HOME": str(home)}
    promote_code = (
        "from core.bots import BotService\n"
        f"with BotService() as b: bot, _ = b.promote_chat({sid!r}, display_name='Writer')\n"
        "print(bot.handle)\n"
    )
    proc = subprocess.run([sys.executable, "-c", promote_code], env=env, capture_output=True, text=True, check=True)
    handle = proc.stdout.strip()
    assert handle == "writer"

    # Without any IPC event or cache clear, the already-primed parent process sees the promotion immediately.
    assert may_be_bot_session(engine, sid) is True
    with engine.connect() as conn:
        assert bot_session_id_for_handle(conn, handle) == sid
        assert is_bot_session(conn, sid) is True

    # Removing the Bot in another process (e.g. `vibe bot remove`) clears both immediately.
    remove_code = (
        "from core.bots import BotService\n"
        f"with BotService() as b: b.remove_bot({handle!r})\n"
    )
    subprocess.run([sys.executable, "-c", remove_code], env=env, capture_output=True, text=True, check=True)

    assert may_be_bot_session(engine, sid) is False
    with engine.connect() as conn:
        assert bot_session_id_for_handle(conn, handle) == f"ses_{handle}"
        assert is_bot_session(conn, sid) is False


def test_ordinary_ses_underscore_chat_promoted_to_different_handle(service, home):
    """Codex P2: an ordinary chat with id `ses_vibey` promoted to a new handle resolves to that handle, not `vibey`."""
    from storage.agent_session_rows import (
        bot_handle_for_session,
        bot_session_id_for_handle,
        is_bot_session,
        is_reserved_bot_session,
        visible_bot_session_agent_id,
    )
    from storage.models import agent_sessions

    workdir = str(home / "ses-vibey-work")
    (home / "ses-vibey-work").mkdir()
    with service.engine.begin() as conn:
        created = _create_chat(conn, scope_id=None, workdir=workdir, title="Legacy ses_vibey chat")
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == created["id"]).values(id="ses_vibey"))

    bot, _ = service.promote_chat("ses_vibey", display_name="Designer")
    assert bot.handle == "designer"
    assert bot.session_id == "ses_vibey"

    with service.engine.connect() as conn:
        assert bot_handle_for_session(conn, "ses_vibey") == "designer"
        assert bot_session_id_for_handle(conn, "designer") == "ses_vibey"
        assert is_bot_session(conn, "ses_vibey") is True
        assert is_reserved_bot_session(conn, "ses_vibey") is True
        assert visible_bot_session_agent_id(conn, "ses_vibey") == bot.agent.id

    # Codex R5 P2: read_only_query transcript labels promoted ses_vibey rows with topic='designer', not 'vibey'.
    from pathlib import Path

    from storage import messages_service, read_only_query

    with service.engine.begin() as conn:
        messages_service.append(
            conn,
            scope_id=None,
            session_id="ses_vibey",
            platform="avibe",
            author="user",
            message_type="user",
            text="hello designer",
        )
    res = read_only_query.run_read_only_query(
        "SELECT session_id, topic, text FROM transcript WHERE session_id = 'ses_vibey' AND topic = 'designer'",
        page_request=None,
        db_path=Path(str(service.engine.url.database)),
    )
    assert [(r["session_id"], r["topic"], r["text"]) for r in res.rows] == [
        ("ses_vibey", "designer", "hello designer")
    ]

    service.remove_bot("designer")
    with service.engine.connect() as conn:
        assert is_bot_session(conn, "ses_vibey") is False
        assert is_reserved_bot_session(conn, "ses_vibey") is False
        assert bot_session_id_for_handle(conn, "designer") == "ses_designer"


def test_cli_bot_remove_publishes_moved_event_via_bots_changed_bridge(service, home, monkeypatch):
    """Removing a promoted Bot via BotService (including `vibe bot remove`) emits session.activity moved."""
    from vibe.sse_broker import broker

    events: list[tuple[str, dict]] = []
    orig = broker.publish

    def _capture(event_type, payload):
        if isinstance(payload, dict):
            events.append((event_type, dict(payload)))
        return orig(event_type, payload)

    monkeypatch.setattr(broker, "publish", _capture)
    proj_dir = home / "cli-proj"
    proj_dir.mkdir()
    with service.engine.begin() as conn:
        scope_id = _create_project(conn, "proj_cli", "CLI Proj", str(proj_dir))
        sid = _create_chat(conn, scope_id=scope_id, workdir=str(proj_dir), title="CLI chat")["id"]

    bot, _ = service.promote_chat(sid, display_name="CliPartner")
    events.clear()
    service.remove_bot(bot.handle)
    [moved] = [d for et, d in events if et == "session.activity" and d.get("event") == "moved"]
    assert moved["session_id"] == sid
    assert "project_id" in moved and moved["project_id"] is not None
    assert "previous_project_id" not in moved


def test_promoted_partner_im_ordering_matter_waits_and_bot_checkpoint_dir(service, home):
    """Codex R4: promoted partner keeps IM reservation ordering, matter-wait handle lookup, and Bot dir checkpoints."""
    from datetime import datetime, timezone

    from core.bots import bot_directory
    from core.show_git import _bot_directory_for_session
    from storage import matters, message_deliveries
    from storage.models import message_deliveries as md_table

    proj_dir = home / "user-project-repo"
    proj_dir.mkdir()
    with service.engine.begin() as conn:
        scope_id = _create_project(conn, "proj_r4", "UserRepo", str(proj_dir))
        sid = _create_chat(conn, scope_id=scope_id, workdir=str(proj_dir), title="Order & Matter chat")["id"]

    bot, _ = service.promote_chat(sid, display_name="Designer")
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    # 1. Bot directory checkpoint resolves to Avibe's managed ~/.avibe/bots/<handle>/, never the user's Project repo.
    resolved_dir = _bot_directory_for_session(sid)
    assert resolved_dir == bot_directory(bot.handle)
    assert resolved_dir != proj_dir

    # 2. Matter-wait handle lookup resolves `<handle>` to the kept `ses…` ID.
    with service.engine.connect() as conn:
        assert matters._session_of(conn, bot.handle) == sid

    # 3. IM reservation ordering (`holds_partner_input` / `earlier_partner_input`) holds for `source:im` on kept ID.
    im_history = json.dumps({"events": [{"kind": "admission", "at": now, "policy": {"reason": "source:im"}}]})
    web_history = json.dumps({"events": [{"kind": "admission", "at": now, "policy": {"reason": "bot_conversation"}}]})
    with service.engine.begin() as conn:
        conn.execute(
            md_table.insert().values(
                id="del_im_first",
                session_id=sid,
                state="reserved",
                priority="p1",
                snapshot_sha256="snap1",
                dispatch_sha256="disp1",
                delivery_history_json=im_history,
                submitted_at=now,
                updated_at=now,
            )
        )
        conn.execute(
            md_table.insert().values(
                id="del_web_second",
                session_id=sid,
                state="reserved",
                priority="p1",
                snapshot_sha256="snap2",
                dispatch_sha256="disp2",
                delivery_history_json=web_history,
                submitted_at=now,
                updated_at=now,
            )
        )
        im_row = message_deliveries.get_delivery(conn, "del_im_first")
        web_row = message_deliveries.get_delivery(conn, "del_web_second")
        assert im_row is not None and web_row is not None
        assert message_deliveries.holds_partner_input(im_row, conn=conn) is True
        assert message_deliveries.earlier_partner_input(conn, web_row, None) == "del_im_first"

    # Once removed, handle no longer resolves for matter waits and bot dir checkpoint stops.
    service.remove_bot(bot.handle)
    with service.engine.connect() as conn:
        assert matters._session_of(conn, bot.handle) is None
    assert _bot_directory_for_session(sid) is None


def test_job_watch_privacy_redacts_promoted_partner_before_and_after_removal(service, home):
    """Codex R6 P1: Watch command privacy applies to promoted partners' kept IDs both while active and after removal."""
    import asyncio

    from core.agent_core.messages import AssistantMessage, Origin, ToolCallBlock
    from core.agent_core.tools.jobs import _call_job_id, call_instance
    from storage import job_watch_privacy, messages_service
    from storage.agent_transcript import SQLiteTranscriptStore
    from storage.background_failure_notices import WATCH_TARGET_METADATA_KEY
    from storage.models import messages as messages_table, run_definitions
    from vibe.authorization import AuthorizationContext

    proj_dir = home / "watch-priv-proj"
    proj_dir.mkdir()
    owner = AuthorizationContext(is_remote=False, subject="owner", instance_role="owner")
    viewer = AuthorizationContext(is_remote=True, subject="viewer-1", instance_role="viewer")
    with service.engine.begin() as conn:
        scope_id = _create_project(conn, "proj_wpriv", "WatchPrivProj", str(proj_dir))
        sid = _create_chat(conn, scope_id=scope_id, workdir=str(proj_dir), title="Job Watch chat")["id"]

    bot, _ = service.promote_chat(sid, display_name="WatcherPartner", authorization_context=owner)
    now = "2026-12-30T15:30:00Z"

    with service.engine.begin() as conn:
        inp = messages_service.append(
            conn,
            scope_id=None,
            session_id=sid,
            platform="avibe",
            author="user",
            message_type="user",
            text="run job",
        )
        conn.execute(update(messages_table).where(messages_table.c.id == inp["id"]).values(context_seq=1))

    tstore = SQLiteTranscriptStore(service.engine)
    entry = asyncio.run(
        tstore.append_response(
            sid,
            AssistantMessage(
                (ToolCallBlock("call_secret_1", "bash", {"command": "echo TOP_SECRET_TOKEN"}),),
                Origin("anthropic", "anthropic", "claude-sonnet-4-5"),
                "tool_use",
            ),
            final=False,
        )
    )
    raw_target = {
        "kind": "job",
        "speaks_by_send": True,
        "response_id": entry.row_id,
        "response_seq": entry.context_seq,
        "tool_call_id": "call_secret_1",
    }
    call = call_instance({**raw_target, "session_id": sid})
    assert call is not None
    raw_target["job_id"] = _call_job_id(call)
    meta = {WATCH_TARGET_METADATA_KEY: raw_target}
    with service.engine.begin() as conn:
        conn.execute(
            run_definitions.insert().values(
                id="watch_partner_job_1",
                definition_type="watch",
                name="bg-job",
                session_id=sid,
                session_policy="existing",
                enabled=True,
                metadata_json=json.dumps(meta),
                created_at=now,
                updated_at=now,
            )
        )

    def _load_watch_row(conn):
        raw = conn.execute(
            select(run_definitions.c.metadata_json).where(run_definitions.c.id == "watch_partner_job_1")
        ).scalar_one()
        return {"id": "watch_partner_job_1", "session_id": sid, "shell_command": "", "metadata": json.loads(raw)}

    # While promoted: Viewer gets shell_command=None and stripped watch_target; Owner gets the real command.
    with service.engine.connect() as conn:
        v_row = _load_watch_row(conn)
        job_watch_privacy.owner_command(conn, [v_row], viewer)
        assert v_row["shell_command"] is None
        assert set(v_row["metadata"][WATCH_TARGET_METADATA_KEY]) == {"kind", "job_id", "speaks_by_send"}

        o_row = _load_watch_row(conn)
        job_watch_privacy.owner_command(conn, [o_row], owner)
        assert o_row["shell_command"] == "echo TOP_SECRET_TOKEN"

    # After returning to the shared Project: partner-era Watch stays stamped partner_private & hidden from Viewer!
    service.remove_bot(bot.handle, authorization_context=owner)
    with service.engine.connect() as conn:
        v_after = _load_watch_row(conn)
        assert v_after["metadata"][WATCH_TARGET_METADATA_KEY].get("partner_private") is True
        job_watch_privacy.owner_command(conn, [v_after], viewer)
        assert v_after["shell_command"] is None
        assert "partner_private" not in v_after["metadata"][WATCH_TARGET_METADATA_KEY]

        o_after = _load_watch_row(conn)
        job_watch_privacy.owner_command(conn, [o_after], owner)
        assert o_after["shell_command"] == "echo TOP_SECRET_TOKEN"


def test_promoting_background_chat_with_runtime_anchor_passes_ensure_home(service, home):
    """Codex R6 P2: promoting a standalone background chat normalizes runtime_* session_anchor to sid."""
    from storage.models import agent_sessions

    workdir = str(home / "bg-anchor-work")
    (home / "bg-anchor-work").mkdir()
    with service.engine.begin() as conn:
        created = _create_chat(conn, scope_id=None, workdir=workdir, title="Background task chat", visibility="background")
        sid = created["id"]
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == sid)
            .values(session_anchor="runtime_bg_12345")
        )

    bot, _ = service.promote_chat(sid, display_name="BgPartner")
    with service.engine.connect() as conn:
        anchor = conn.execute(select(agent_sessions.c.session_anchor).where(agent_sessions.c.id == sid)).scalar_one()
        assert anchor == sid
    ensured = service.ensure_home(bot)
    assert ensured["id"] == sid
    assert ensured["session_anchor"] == sid


def test_live_sse_hides_partner_private_step_events_after_return(service, home):
    """Codex P1: live message.new step/tool events for partner_private turns stay hidden from Viewers after return."""
    from storage import messages_service
    from storage.models import message_deliveries as md_table
    from storage.models import session_turns
    from vibe import ui_server
    from vibe.authorization import AuthorizationContext, instance_owner_context

    owner = instance_owner_context()
    viewer = AuthorizationContext(
        instance_role="viewer",
        is_remote=True,
        subject="viewer-sse-live",
        email="viewer@example.com",
    )
    workdir = str(home / "proj-sse-live")
    (home / "proj-sse-live").mkdir()
    with service.engine.begin() as conn:
        scope_id = _create_project(conn, "proj-sse-live", "SSE Live", workdir)
        sid = _create_chat(conn, scope_id=scope_id, workdir=workdir, title="SSE live return")["id"]

    bot, _ = service.promote_chat(sid, display_name="LiveBot", authorization_context=owner)
    now = "2026-12-30T10:00:00Z"

    def _seed_active_turn(conn, *, turn_id: str, delivery_id: str, evidence: dict) -> None:
        msg = messages_service.append(
            conn, scope_id=None, session_id=sid, platform="avibe", author="user", message_type="user", text=turn_id,
        )
        conn.execute(
            md_table.insert().values(
                id=delivery_id,
                session_id=sid,
                message_id=msg["id"],
                state="accepted",
                priority="p1",
                snapshot_sha256=f"snap_{turn_id}",
                dispatch_sha256=f"disp_{turn_id}",
                turn_id=turn_id,
                turn_role="initial",
                turn_position=0,
                materialized_at=now,
                submitted_at=now,
                updated_at=now,
            )
        )
        conn.execute(
            session_turns.insert().values(
                id=turn_id,
                session_id=sid,
                initial_delivery_id=delivery_id,
                state="active",
                backend="vibey",
                start_attempt_id=f"att_{turn_id}",
                start_receipt_outcome="accepted",
                dispatch_text=turn_id,
                dispatch_sha256=f"disp_{turn_id}",
                terminal_evidence_json=json.dumps(evidence),
                created_at=now,
                updated_at=now,
            )
        )

    with service.engine.begin() as conn:
        _seed_active_turn(
            conn, turn_id="turn_partner_live_1", delivery_id="del_partner_live_1", evidence={"speaks_by_send": True},
        )
    # Remove while the speaks_by_send turn is still active -> stamps $.partner_private = true.
    service.remove_bot(bot.handle, authorization_context=owner)

    private_step_payload = json.dumps(
        {
            "type": "message.new",
            "data": {
                "id": "msg_step_priv",
                "session_id": sid,
                "scope_id": scope_id,
                "type": "tool_call",
                "text": "SECRET_PARTNER_STEP",
                "metadata": {"turn_id": "turn_partner_live_1"},
            },
        }
    )

    # While turn_partner_live_1 is still active after return: hidden from Viewer, visible to Owner.
    assert ui_server._workbench_event_visible_to_context(viewer, "message.new", private_step_payload) is False
    assert ui_server._workbench_event_visible_to_context(owner, "message.new", private_step_payload) is True

    # Settle turn_partner_live_1, then start an ordinary post-return turn: partner turn stays hidden,
    # while ordinary post-return turn step events remain visible to Project Viewers.
    from storage import message_deliveries

    with service.engine.begin() as conn:
        message_deliveries.terminalize_turn(
            conn, "turn_partner_live_1", outcome="completed", settled_by="runtime",
            evidence_kind="done",
        )
        _seed_active_turn(
            conn, turn_id="turn_ordinary_after_1", delivery_id="del_ordinary_after_1", evidence={},
        )

    ordinary_step_payload = json.dumps(
        {
            "type": "message.new",
            "data": {
                "id": "msg_step_ord",
                "session_id": sid,
                "scope_id": scope_id,
                "type": "tool_call",
                "text": "ORDINARY_PROJECT_STEP",
                "metadata": {"turn_id": "turn_ordinary_after_1"},
            },
        }
    )

    assert ui_server._workbench_event_visible_to_context(viewer, "message.new", private_step_payload) is False
    assert ui_server._workbench_event_visible_to_context(viewer, "message.new", ordinary_step_payload) is True


def test_promoted_probe_skips_agents_scan_on_ordinary_writes_and_publishes_off_loop(service, home, monkeypatch):
    """Codex P1: ordinary message commits do not rescan agents; _publish_materialized_delivery never stalls the loop."""
    import asyncio
    import sqlite3
    import threading
    import time

    from core.inbox_events import BOTS_CHANGED_EVENT, bus
    from core.session_turns import SessionTurnManager
    from storage import agent_session_rows, messages_service
    from storage.models import message_deliveries as md_table
    from storage.rooms import heard_id

    workdir = str(home / "proj-probe-gen")
    (home / "proj-probe-gen").mkdir()
    with service.engine.begin() as conn:
        scope_id = _create_project(conn, "proj-probe-gen", "Probe Gen", workdir)
        sid = _create_chat(conn, scope_id=scope_id, workdir=workdir, title="Probe gen chat")["id"]

    # Prime the probe on a clean DB.
    assert agent_session_rows.may_be_bot_session(service.engine, sid) is False

    reads = 0
    orig_read = agent_session_rows._PromotedBotProbe._read_bindings

    @staticmethod
    def counted_read(raw_conn):
        nonlocal reads
        reads += 1
        return orig_read(raw_conn)

    monkeypatch.setattr(agent_session_rows._PromotedBotProbe, "_read_bindings", counted_read)

    # Ordinary message commits advance PRAGMA data_version, but bots.promoted.gen did NOT change -> 0 agents reads!
    for idx in range(5):
        with service.engine.begin() as conn:
            messages_service.append(
                conn, scope_id=scope_id, session_id=sid, platform="avibe", author="user", message_type="user",
                text=f"ordinary {idx}",
            )
        assert agent_session_rows.may_be_bot_session(service.engine, sid) is False
    assert reads == 0

    # Promoting bumps bots.promoted.gen -> exactly 1 agents refresh!
    bot, _ = service.promote_chat(sid, display_name="GenBot")
    assert agent_session_rows.may_be_bot_session(service.engine, sid) is True
    assert reads == 1

    # Ordinary writes while promoted still do 0 agents reads!
    from storage.models import session_turns

    now = "2026-12-30T10:00:00Z"
    with service.engine.begin() as conn:
        mid = messages_service.append(
            conn, scope_id=None, session_id=sid, platform="avibe", author="user", message_type="user", text="hi partner",
        )["id"]
        did = heard_id(sid, mid)
        conn.execute(
            md_table.insert().values(
                id=did,
                session_id=sid,
                message_id=mid,
                state="accepted",
                priority="p1",
                snapshot_sha256="snap_probe_1",
                dispatch_sha256="disp_probe_1",
                turn_id="turn_probe_1",
                turn_role="initial",
                turn_position=0,
                materialized_at=now,
                submitted_at=now,
                updated_at=now,
            )
        )
        conn.execute(
            session_turns.insert().values(
                id="turn_probe_1",
                session_id=sid,
                initial_delivery_id=did,
                state="active",
                backend="vibey",
                start_attempt_id="att_probe_1",
                start_receipt_outcome="accepted",
                dispatch_text="hi partner",
                dispatch_sha256="disp_probe_1",
                terminal_evidence_json="{}",
                created_at=now,
                updated_at=now,
            )
        )
    assert agent_session_rows.may_be_bot_session(service.engine, sid) is True
    assert reads == 1

    # Removing bumps bots.promoted.gen -> 1 refresh; re-promote for the lock test below.
    service.remove_bot(bot.handle)
    assert agent_session_rows.may_be_bot_session(service.engine, sid) is False
    assert reads == 2
    bot2, _ = service.promote_chat(sid, display_name="GenBotTwo")

    # Off-loop _publish_materialized_delivery: hold an EXCLUSIVE SQLite lock for 0.25s on another thread
    # and prove the event-loop call returns immediately (< 50ms) and still publishes BOTS_CHANGED_EVENT once free.
    db_path = service.engine.url.database
    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def hold_exclusive_lock():
        raw = sqlite3.connect(db_path, isolation_level=None)
        raw.execute("BEGIN EXCLUSIVE")
        lock_acquired.set()
        release_lock.wait(timeout=3.0)
        raw.execute("ROLLBACK")
        raw.close()

    holder = threading.Thread(target=hold_exclusive_lock, daemon=True)
    holder.start()
    assert lock_acquired.wait(timeout=2.0)

    seen_bots: list[dict] = []
    sub_id = bus.subscribe_callback(
        lambda kind, data: seen_bots.append(dict(data)) if kind == BOTS_CHANGED_EVENT else None
    )
    try:
        async def run_check():
            mgr = SessionTurnManager()
            t0 = time.perf_counter()
            fut = mgr._publish_materialized_delivery(did)
            loop_hold_ms = (time.perf_counter() - t0) * 1000.0
            assert fut is not None
            # Let the lock sit a moment while confirming the loop itself stayed free, then release.
            await asyncio.sleep(0.05)
            release_lock.set()
            await asyncio.wait_for(fut, timeout=3.0)
            return loop_hold_ms

        hold_ms = asyncio.run(run_check())
    finally:
        release_lock.set()
        holder.join(timeout=2.0)
        bus.unsubscribe(sub_id)

    assert hold_ms < 50.0, f"controller loop was held for {hold_ms:.1f}ms"
    assert seen_bots == [{"handle": bot2.handle, "order_only": True}]


def test_vibey_speaks_in_apps_and_targeted_unread_readers_for_promoted_partner(service, home):
    """Codex P2: Vibey speaks_in_apps + session_unread_summary + record_on_screen treat promoted chats as Bots."""
    from core import web_push_notifications
    from modules.agents.vibey.agent import VibeyAgent
    from storage import messages_service
    from storage.models import runtime_records

    workdir = str(home / "proj-apps-unread")
    (home / "proj-apps-unread").mkdir()
    with service.engine.begin() as conn:
        scope_id = _create_project(conn, "proj-apps-unread", "Apps Unread", workdir)
        sid = _create_chat(conn, scope_id=scope_id, workdir=workdir, title="Apps & unread chat")["id"]

    vibey = VibeyAgent.__new__(VibeyAgent)
    vibey._engine = service.engine
    assert vibey._session_app_flags(sid)[1] is False

    bot, _ = service.promote_chat(sid, display_name="AppBot")
    assert vibey._session_app_flags(sid)[1] is True

    # A promoted partner has a kept non-ses_* id: verify unread_summary & record_on_screen honor Bot predicates
    # (specifically: assistant narration does NOT count as unread, while a bot result DOES).
    with service.engine.begin() as conn:
        narration = messages_service.append(
            conn, scope_id=None, session_id=sid, platform="avibe", author="agent",
            message_type="assistant", text="working on it",
        )
        result_msg = messages_service.append(
            conn, scope_id=None, session_id=sid, platform="avibe", author="agent",
            message_type="result", text="done",
        )
        summary = messages_service.session_unread_summary(conn, sid, platform="avibe")
        assert summary["unread_count"] == 1
        assert summary["first_unread_message_id"] == result_msg["id"]

        web_push_notifications.record_on_screen(conn, sid, "local", [narration["id"], result_msg["id"]])
        keys = conn.execute(
            select(runtime_records.c.record_key).where(runtime_records.c.record_type == "on_screen")
        ).scalars().all()
        assert len(keys) == 2  # owner + None for result_msg only, NOT narration

    service.remove_bot(bot.handle)
    assert vibey._session_app_flags(sid)[1] is False


def test_promoted_history_redacts_inaccessible_project_scope_id_for_viewer(service, home):
    """GPT security audit P2: historical restricted Project scope_id is redacted for unauthorized Viewers on HTTP & SSE."""
    from storage import messages_service, project_access_service
    from storage.models import messages as messages_table
    from vibe import ui_server
    from vibe.authorization import AuthorizationContext, instance_owner_context

    owner = instance_owner_context()
    allowed_viewer = AuthorizationContext(
        instance_role="viewer",
        is_remote=True,
        subject="viewer-allowed",
        email="allowed@example.com",
    )
    denied_viewer = AuthorizationContext(
        instance_role="viewer",
        is_remote=True,
        subject="viewer-denied",
        email="denied@example.com",
    )
    workdir = str(home / "proj-secret-scope")
    (home / "proj-secret-scope").mkdir()
    with service.engine.begin() as conn:
        scope_id = _create_project(conn, "proj-secret-scope", "Secret Scope", workdir)
        project_id = project_access_service.project_id_from_scope_id(scope_id)
        assert project_id is not None
        applied = project_access_service.apply_project_access_intent(
            conn,
            {
                "project_id": project_id,
                "mode": "restricted",
                "bindings": [
                    {
                        "principal_kind": "email",
                        "principal_value": "allowed@example.com",
                        "access_role": "viewer",
                    }
                ],
                "revision": 1,
            },
        )
        assert applied.outcome == "applied"
        sid = _create_chat(conn, scope_id=scope_id, workdir=workdir, title="Secret chat")["id"]
        before_msg = messages_service.append(
            conn, scope_id=scope_id, session_id=sid, platform="avibe", author="user", message_type="user",
            text="Zbefore secret",
        )

    service.promote_chat(sid, display_name="SecretPartner", authorization_context=owner)

    with service.engine.connect() as conn:
        # Denied Viewer reads transcript while promoted: scope_id is redacted to None.
        denied_rows = messages_service.list_session_messages(
            conn, session_id=sid, authorization_context=denied_viewer, tail=True,
        )["messages"]
        assert [r["text"] for r in denied_rows] == ["Zbefore secret"]
        assert denied_rows[0]["scope_id"] is None

        # Allowed Project Viewer and Owner retain the scope_id.
        allowed_rows = messages_service.list_session_messages(
            conn, session_id=sid, authorization_context=allowed_viewer, tail=True,
        )["messages"]
        assert allowed_rows[0]["scope_id"] == scope_id
        owner_rows = messages_service.list_session_messages(
            conn, session_id=sid, authorization_context=owner, tail=True,
        )["messages"]
        assert owner_rows[0]["scope_id"] == scope_id

        # Stored SQLite row is never mutated.
        stored_scope = conn.execute(
            select(messages_table.c.scope_id).where(messages_table.c.id == before_msg["id"])
        ).scalar_one()
        assert stored_scope == scope_id

    # Reprojected SSE message.new frame also redacts scope_id for denied Viewer while keeping it for Owner/allowed Viewer.
    raw_sse = json.dumps({"type": "message.new", "data": before_msg})
    denied_sse = ui_server._workbench_payload_for_delivery(denied_viewer, "message.new", raw_sse)
    assert denied_sse is not None
    assert json.loads(denied_sse)["data"]["scope_id"] is None
    allowed_sse = ui_server._workbench_payload_for_delivery(allowed_viewer, "message.new", raw_sse)
    assert allowed_sse is not None
    assert json.loads(allowed_sse)["data"]["scope_id"] == scope_id
    owner_sse = ui_server._workbench_payload_for_delivery(owner, "message.new", raw_sse)
    assert owner_sse is not None
    assert json.loads(owner_sse)["data"]["scope_id"] == scope_id


@pytest.fixture(params=[False, True], ids=["as-ever", "every-chat-speaks"])
def every_chat_speaks(request, service):
    """Whether ordinary chats speak with ``vibe send`` too: then "it speaks" no longer says "it is a partner"."""
    from storage import turn_speech

    with service.engine.begin() as conn:
        turn_speech.set_every_session(conn, request.param)
    return request.param


def test_remove_bot_fences_queued_topic_deliveries_and_preserves_topic_privacy(service, home, every_chat_speaks):
    """Codex P1: queued partner-topic Deliveries are atomically retired on return and topic snapshots stay partner_private."""
    from storage import message_deliveries, messages_service, turn_speech
    from storage.models import message_deliveries as md_table
    from vibe.authorization import instance_owner_context

    owner = instance_owner_context()
    workdir = str(home / "proj-queued-topic")
    (home / "proj-queued-topic").mkdir()
    with service.engine.begin() as conn:
        scope_id = _create_project(conn, "proj-queued-topic", "Queued Topic", workdir)
        sid = _create_chat(conn, scope_id=scope_id, workdir=workdir, title="Queued topic chat")["id"]

    bot, _ = service.promote_chat(sid, display_name="TopicQueueBot", authorization_context=owner)
    now = "2026-12-30T10:00:00Z"
    topic_did = "topic:top23456789ab:msg_queued_1"
    with service.engine.begin() as conn:
        ordinary_q = message_deliveries.enqueue_queued(
            conn, scope_id=None, session_id=sid, text="ordinary main queued", author_id="local", message_kind="original",
        )
        conn.execute(
            md_table.insert().values(
                id=topic_did,
                session_id=sid,
                room_id="top23456789ab",
                message_id=None,
                state="queued",
                priority="p1",
                snapshot_json=json.dumps({"text": "private topic queued"}),
                snapshot_sha256="snap_qt_1",
                dispatch_sha256="disp_qt_1",
                submitted_at=now,
                updated_at=now,
            )
        )

    service.remove_bot(bot.handle, authorization_context=owner)

    with service.engine.connect() as conn:
        topic_row = message_deliveries.get_delivery(conn, topic_did)
        ordinary_row = message_deliveries.get_delivery(conn, ordinary_q["id"])
        assert topic_row is not None and topic_row["state"] == "retired"
        assert ordinary_row is not None and ordinary_row["state"] == "queued"
        # Defense in depth: any topic delivery reaching turn_speech.snapshot on a returned chat marks partner_private,
        # while ordinary turns on the returned chat speak as any other chat does.
        facts = json.loads(turn_speech.snapshot(conn, sid, "vibey", delivery_ids=[topic_did], topic=True))
        assert facts["partner_private"] is True and ("speaks_by_send" in facts) is every_chat_speaks
        assert "partner_private" not in json.loads(turn_speech.snapshot(conn, sid, "vibey", delivery_ids=[ordinary_q["id"]]))
        assert json.loads(turn_speech.as_it_goes_on({"partner_private": True})) == {"partner_private": True}
        assert turn_speech.speaks(conn, sid) is every_chat_speaks

    # Words that interrupt are not withdrawn with the queue. Their Turn starts in the ordinary chat, and Retry must not answer them there.
    with service.engine.begin() as conn:
        late = message_deliveries.insert_delivery(
            conn, delivery_id="topic:top23456789ab:msg_late_1", session_id=sid, priority="p1", state="queued", dispatch_text="ZZprivateLate",
            snapshot=message_deliveries.message_snapshot(
                scope_id=None, session_id=sid, platform="avibe", author="user", source="user", text="ZZprivateLate", author_id="local",
                message_kind="original",
            ),
        )
        turn_id = message_deliveries.new_turn_id()
        assert message_deliveries.claim_start_batch(
            conn, turn_id=turn_id, session_id=sid, backend="vibey", dispatch_text="ZZprivateLate", deliveries=[late],
        )
        assert turn_speech.private_retry(conn, turn_id)


def test_what_a_partner_noted_does_not_wake_the_chat_it_becomes(service, home):
    """Written in a private topic, it would come back as an input others read. Whoever waits for one of its matters hears that it ended."""
    from datetime import datetime, timezone

    from core.agent_input import harness_source
    from storage import matters
    from vibe.authorization import instance_owner_context

    owner = instance_owner_context()
    workdir = str(home / "proj-notes")
    (home / "proj-notes").mkdir()
    now = datetime.now(timezone.utc)
    with service.engine.begin() as conn:
        scope_id = _create_project(conn, "proj-notes", "Notes", workdir)
        sid, other = (_create_chat(conn, scope_id=scope_id, workdir=workdir, title=title)["id"] for title in ("Notes", "Other"))
    bot, _ = service.promote_chat(sid, display_name="NotesBot", authorization_context=owner)
    with service.engine.begin() as conn:
        assert not matters.hold(conn, other, "t0", {"build": "going on"}, now)
        assert not matters.hold(conn, sid, "t1", {"papers": "ZZprivateMatter"}, now)
        assert not matters.wait(conn, sid, "plan", {"after": f"{other}/build", "message": "ZZprivatePlan"}, now)
        assert not matters.wait(conn, other, "his papers", {"after": f"{sid}/papers", "message": "go on"}, now)

    service.remove_bot(bot.handle, authorization_context=owner)

    with service.engine.begin() as conn:
        matters.hold(conn, other, "t2", {"build": {"done": "it is ready"}}, now)
        assert not matters.waits(conn, sid) and not matters.in_hand(conn, sid)
        [(woken, facts)] = conn.exec_driver_sql("SELECT session_id, facts_json FROM matter_news").all()
    assert woken == other and "ZZprivate" not in facts
    news = json.loads(facts)
    assert (news["kind"], news["matter"], news["next"]["message"]) == ("left", "papers", "go on")
    assert harness_source({"task_trigger_kind": "agent_run", "source_kind": "callback", "source_actor": "matter", "matter": news}) == (
        f'"papers" of {sid} has ended: it is no partner any more; ask it again if you still need this')


def claimed(run, sid, words=None):
    """The road of the product: its Run is claimed, and then its words wait in the queue behind the Turn that is running."""
    from storage import message_deliveries
    from storage.background import SQLiteBackgroundTaskStore
    from storage.background_turn_runs import attach_agent_run_delivery_in_connection

    store = SQLiteBackgroundTaskStore()
    assert store.claim_pending_run(run, started_at="2026-12-31T00:00:01Z")
    if words is None:
        return None
    with store.engine.begin() as conn:
        row = message_deliveries.enqueue_queued(conn, scope_id=None, session_id=sid, text=words, author_id="local", message_kind="original")
        assert attach_agent_run_delivery_in_connection(conn, run, session_id=sid, delivery_id=row["id"])
        assert conn.exec_driver_sql("SELECT status FROM agent_runs WHERE id=?", (run,)).scalar() == "running"
    return row["id"]


@pytest.mark.parametrize("how_far", ["a Run", "claimed", "in the queue"])
def test_a_note_on_its_way_does_not_reach_the_chat_the_partner_becomes(service, home, how_far):
    """It has come due, and waits behind a long Turn of the partner."""
    from datetime import datetime, timezone

    from core.handlers.matter_news import MatterNews
    from storage import matters
    from storage.background import SQLiteBackgroundTaskStore
    from vibe.authorization import instance_owner_context

    owner = instance_owner_context()
    workdir = str(home / "proj-on-its-way")
    (home / "proj-on-its-way").mkdir()
    now = datetime.now(timezone.utc)
    with service.engine.begin() as conn:
        scope_id = _create_project(conn, "proj-on-its-way", "On its way", workdir)
        sid, other = (_create_chat(conn, scope_id=scope_id, workdir=workdir, title=title)["id"] for title in ("Notes", "Other"))
    bot, _ = service.promote_chat(sid, display_name="WayBot", authorization_context=owner)
    with service.engine.begin() as conn:
        matters.hold(conn, other, "t0", {"build": "going on"}, now)
        matters.wait(conn, sid, "plan", {"after": f"{other}/build", "message": "ZZprivatePlan"}, now)
        conn.exec_driver_sql("INSERT INTO session_who_lines(session_id, line, set_at) VALUES (?, 'papers: ZZprivateMatter', ?)", (sid, now.isoformat()))
        matters.hold(conn, other, "t1", {"build": {"done": "it is ready"}}, now)
        news = conn.exec_driver_sql("SELECT id FROM matter_news").scalar()
    lane = MatterNews(SimpleNamespace(request_store=SimpleNamespace(sqlite_backend=SQLiteBackgroundTaskStore()), _wake_runtime_work=lambda _: None,
                                      _t=lambda key, **_: key))
    lane._tell({"id": news, "session_id": sid})
    with service.engine.connect() as conn:
        [(run, words)] = conn.exec_driver_sql("SELECT id, prompt FROM agent_runs WHERE session_id=? AND status='queued'", (sid,)).all()
    assert words == "ZZprivatePlan"
    if how_far != "a Run":
        claimed(run, sid, words if how_far == "in the queue" else None)

    service.remove_bot(bot.handle, authorization_context=owner)

    with service.engine.connect() as conn:
        [(state, prompt)] = conn.exec_driver_sql("SELECT status, prompt FROM agent_runs WHERE session_id=?", (sid,)).all()
        waiting = conn.exec_driver_sql("SELECT state, coalesce(dispatch_text, '') FROM message_deliveries WHERE session_id=?", (sid,)).all()
        assert (state, prompt) == ("canceled", None) and [tuple(row) for row in waiting] == ([("retired", "")] if how_far == "in the queue" else [])
        assert not conn.exec_driver_sql("SELECT count(*) FROM session_who_lines WHERE session_id=?", (sid,)).scalar()


def test_returned_chat_retires_private_topic_quota_continuation_instead_of_rendering(service, home, every_chat_speaks):
    """GPT P1: a retry_owner_only quota continuation from a partner topic is retired, never rendered, after return."""
    from storage import message_deliveries, quota_continuations, turn_speech, workbench_sessions_service
    from tests.test_quota_continuation import _evidence
    from vibe.authorization import instance_owner_context

    owner = instance_owner_context()
    workdir = str(home / "proj-quota-priv")
    (home / "proj-quota-priv").mkdir()
    with service.engine.begin() as conn:
        scope_id = _create_project(conn, "proj-quota-priv", "Quota Priv", workdir)
        sid = _create_chat(conn, scope_id=scope_id, workdir=workdir, title="Quota priv chat")["id"]

    bot, _ = service.promote_chat(sid, display_name="QuotaBot", authorization_context=owner)
    with service.engine.begin() as conn:
        # Open a root (no-Project) partner topic, queue & start a private owner-only topic turn, then cut on quota.
        topic_id = workbench_sessions_service.create_partner_topic(
            conn, agent_id=bot.agent.id, title="Private Topic", project_id=None, opened_from=None,
        )
        delivery = message_deliveries.insert_delivery(
            conn,
            delivery_id=f"topic:{topic_id}:msg_q1",
            session_id=sid,
            priority="p1",
            state="queued",
            snapshot=message_deliveries.message_snapshot(
                scope_id=None,
                session_id=sid,
                platform="avibe",
                author="user",
                source="user",
                text="ZZprivateQ",
                author_id="local",
                message_kind="original",
                room_id=topic_id,
            ),
            dispatch_text="ZZprivateQ",
        )
        turn_id = message_deliveries.new_turn_id()
        claimed = message_deliveries.claim_start_batch(
            conn,
            turn_id=turn_id,
            session_id=sid,
            backend="vibey",
            dispatch_text="ZZprivateQ",
            deliveries=[delivery],
        )
        assert claimed is not None
        turn_row = message_deliveries.get_turn(conn, turn_id)
        assert turn_row is not None
        bound = message_deliveries.bind_native_start(
            conn,
            turn_id,
            expected_version=int(turn_row["version"]),
            runtime_key="rt_q",
            runtime_turn_id="rtt_q",
            native_turn_id="nat_q",
        )
        assert bound is not None
        assert message_deliveries.materialize_start_acceptance(conn, turn_id=turn_id, evidence={"kind": "test"})
        res = message_deliveries.terminalize_turn(
            conn,
            turn_id,
            outcome="failed",
            settled_by="result",
            evidence_kind="terminal_result",
            evidence=_evidence(backend="vibey"),
        )
        assert res["changed"] is True
        pending = message_deliveries.get_delivery_by_dedupe(conn, f"quota:{sid}")
        assert pending is not None and pending["state"] == "queued"
        assert any(ev.get("retry_owner_only") for ev in quota_continuations.cuts(pending))

    # Return the partner back to the shared Project.
    service.remove_bot(bot.handle, authorization_context=owner)

    # Rendering the private quota continuation must NOT treat {"partner_private": true} as speaks_by_send:
    # it must return None and retire the queued ~quota_ delivery with reason quota_participant_lost.
    with service.engine.begin() as conn:
        pending_after = message_deliveries.get_delivery(conn, pending["id"])
        assert pending_after is not None
        rendered = quota_continuations.render(conn, pending_after, "en")
        assert rendered is None
        retired = message_deliveries.get_delivery(conn, pending["id"])
        assert retired is not None and retired["state"] == "retired"
        assert json.loads(turn_speech.snapshot(conn, sid, "vibey", delivery_ids=[pending["id"]]))["partner_private"] is True


def test_job_watch_adopted_after_partner_removal_preserves_privacy(service, home):
    """Codex P1 (#5103393422): a job Watch adopted AFTER partner removal inherits partner_private from its Turn."""
    import asyncio

    from core.agent_core.messages import AssistantMessage, Origin, ToolCallBlock
    from core.agent_core.tools.jobs import _call_job_id, call_instance
    from core.watches import ManagedWatchStore
    from storage import job_watch_privacy, message_deliveries
    from storage.agent_transcript import SQLiteTranscriptStore
    from storage.background_failure_notices import WATCH_TARGET_METADATA_KEY
    from storage.models import messages as messages_table
    from storage.models import run_definitions
    from vibe.authorization import AuthorizationContext, instance_owner_context

    owner = instance_owner_context()
    viewer = AuthorizationContext(
        instance_role="viewer",
        is_remote=True,
        subject="viewer-adopted-watch",
        email="viewer@example.com",
    )
    proj_dir = home / "proj-adopted-watch"
    proj_dir.mkdir()
    with service.engine.begin() as conn:
        scope_id = _create_project(conn, "proj-adopted-watch", "Adopted Watch", str(proj_dir))
        sid = _create_chat(conn, scope_id=scope_id, workdir=str(proj_dir), title="Adopted watch chat")["id"]

    bot, _ = service.promote_chat(sid, display_name="AdoptedWatchBot", authorization_context=owner)

    # Start a speaks_by_send partner turn and commit a tool-call response BEFORE any Watch is created.
    with service.engine.begin() as conn:
        delivery = message_deliveries.enqueue_queued(
            conn, scope_id=None, session_id=sid, text="run long command", author_id="local", message_kind="original",
        )
        turn_id = message_deliveries.new_turn_id()
        claimed = message_deliveries.claim_start_batch(
            conn, turn_id=turn_id, session_id=sid, backend="vibey", dispatch_text="run long command", deliveries=[delivery],
        )
        assert claimed is not None
        turn_row = message_deliveries.get_turn(conn, turn_id)
        assert turn_row is not None
        assert message_deliveries.bind_native_start(
            conn, turn_id, expected_version=int(turn_row["version"]),
            runtime_key="rt_aw", runtime_turn_id="rtt_aw", native_turn_id="nat_aw",
        ) is not None
        assert message_deliveries.materialize_start_acceptance(conn, turn_id=turn_id, evidence={"kind": "test"})
        inp_id = message_deliveries.get_delivery(conn, delivery["id"])["message_id"]
        conn.execute(update(messages_table).where(messages_table.c.id == inp_id).values(context_seq=1))

    tstore = SQLiteTranscriptStore(service.engine)
    entry = asyncio.run(
        tstore.append_response(
            sid,
            AssistantMessage(
                (ToolCallBlock("call_after_rm_1", "bash", {"command": "echo ADOPTED_AFTER_REMOVAL_SECRET"}),),
                Origin("anthropic", "anthropic", "claude-sonnet-4-5"),
                "tool_use",
            ),
            turn_id=turn_id,
            final=False,
        )
    )

    # Remove the partner WHILE the command is still foregrounded (before any Watch row exists!).
    service.remove_bot(bot.handle, authorization_context=owner)

    # Now adopt the foregrounded job into a Watch AFTER removal.
    raw_target = {
        "kind": "job",
        "speaks_by_send": True,
        "response_id": entry.row_id,
        "response_seq": entry.context_seq,
        "tool_call_id": "call_after_rm_1",
        "command": "",
        "state_dir": str(home / "jobs" / "job_placeholder"),
    }
    call = call_instance({**raw_target, "session_id": sid})
    assert call is not None
    job_id = _call_job_id(call)
    raw_target["job_id"] = job_id
    raw_target["state_dir"] = str(home / "jobs" / job_id)

    watch_store = ManagedWatchStore()
    watch_id = watch_store.adopt_or_create_job_watch(
        {
            "job_id": job_id,
            "state_dir": raw_target["state_dir"],
            "command": "echo ADOPTED_AFTER_REMOVAL_SECRET",
            "session_id": sid,
            "speaks_by_send": True,
            "response_id": entry.row_id,
            "response_seq": entry.context_seq,
            "tool_call_id": "call_after_rm_1",
        }
    )

    with service.engine.connect() as conn:
        raw_meta = conn.execute(
            select(run_definitions.c.metadata_json).where(run_definitions.c.id == watch_id)
        ).scalar_one()
        stored_meta = json.loads(raw_meta)
        # 1. Adoption itself stamped partner_private=True from the originating Turn.
        assert stored_meta[WATCH_TARGET_METADATA_KEY].get("partner_private") is True

        # 2. Viewer cannot read the command through owner_command; Owner still sees it.
        v_row = {"id": watch_id, "session_id": sid, "shell_command": "", "metadata": json.loads(raw_meta)}
        job_watch_privacy.owner_command(conn, [v_row], viewer)
        assert v_row["shell_command"] is None
        assert set(v_row["metadata"][WATCH_TARGET_METADATA_KEY]) == {"kind", "job_id", "speaks_by_send"}

        o_row = {"id": watch_id, "session_id": sid, "shell_command": "", "metadata": json.loads(raw_meta)}
        job_watch_privacy.owner_command(conn, [o_row], owner)
        assert o_row["shell_command"] == "echo ADOPTED_AFTER_REMOVAL_SECRET"

        # 3. Defense in depth: even for an unstamped Watch dict, project()/owner_command() derives
        # partner_private directly from response_id -> turn_id -> session_turns.partner_private.
        unstamped = {
            "id": watch_id,
            "session_id": sid,
            "shell_command": "",
            "metadata": {WATCH_TARGET_METADATA_KEY: dict(raw_target)},
        }
        job_watch_privacy.owner_command(conn, [unstamped], viewer)
        assert unstamped["shell_command"] is None
        assert set(unstamped["metadata"][WATCH_TARGET_METADATA_KEY]) == {"kind", "job_id", "speaks_by_send"}


def test_terminalize_publishes_materialized_delivery_before_queue_and_idle_status(monkeypatch):
    """Gate deputy 46392: terminalize must publish message.new BEFORE queue.updated, inbox, and idle status."""
    import asyncio

    from core.inbox_events import bus
    from core.session_turns import SessionTurnManager

    seen: list[str] = []
    mgr = SessionTurnManager.__new__(SessionTurnManager)
    for k, v in dict(
        _unknown_interrupts=set(),
        _unwritten_acceptances=set(),
        _handed_unrecorded={},
        _early_stops={},
        _restart_recovery_wakes={},
        _materialized_publish_loop=None,
        _materialized_publish_queue=[],
        _materialized_publish_task=None,
    ).items():
        setattr(mgr, k, v)
    monkeypatch.setattr(mgr, "_publish_materialized_delivery_sync", lambda *a: seen.append("message.new"), raising=False)
    monkeypatch.setattr(mgr, "_publish_queue_update", lambda s: seen.append("queue.updated"), raising=False)
    monkeypatch.setattr(mgr, "_publish_terminal_inbox_update", lambda s: seen.append("inbox"), raising=False)
    sub = bus.subscribe_callback(lambda t, d: seen.append(t))
    try:
        async def go():
            mgr._publish_terminalize_effects(
                turn_id="t",
                owner_session_id="s",
                result={"changed": True},
                materialized_id="d",
                requeued_input=True,
                status_changed=True,
                projected_status="idle",
            )
            await asyncio.sleep(0.05)

        asyncio.run(go())
    finally:
        bus.unsubscribe(sub)

    assert seen == ["message.new", "queue.updated", "inbox", "session.status"]


def test_quoted_message_references_use_promoted_partner_handle(service, home):
    """Codex P2 #5103514798 + Deputy 46392: truncated quotes in promoted partner main chat resolve <handle>/<n>."""
    from core.handlers import topic_directory
    from storage import message_quotes, messages_service, room_numbers
    from vibe.authorization import instance_owner_context

    owner = instance_owner_context()
    workdir = str(home / "proj-quote-ref")
    (home / "proj-quote-ref").mkdir()
    with service.engine.begin() as conn:
        scope_id = _create_project(conn, "proj-quote-ref", "Quote Ref", workdir)
        sid = _create_chat(conn, scope_id=scope_id, workdir=workdir, title="Quote ref chat")["id"]

    bot, _ = service.promote_chat(sid, display_name="Designer", authorization_context=owner)
    long_text = "A very long message body that exceeds the quote truncation threshold " * 15
    with service.engine.begin() as conn:
        original = messages_service.append(
            conn,
            scope_id=None,
            session_id=sid,
            platform="avibe",
            author="agent",
            message_type="result",
            text=long_text,
        )
        number = room_numbers.number_for(conn, sid, original["id"])
        assert number is not None
        ref = message_quotes.capture(conn, sid, {"message_id": original["id"]})
        assert ref is not None
        heard_line = message_quotes.heard(conn, sid, {message_quotes.KEY: ref})
        assert heard_line is not None
        assert f"{bot.handle}/{number}" in heard_line
        assert f"{sid}/{number}" not in heard_line

        messages_service.append(
            conn,
            scope_id=None,
            session_id=sid,
            platform="avibe",
            author="user",
            message_type="user",
            text="follow-up quoting the long reply",
            content={message_quotes.KEY: ref},
        )

    read_res = topic_directory._read(
        service.engine,
        topic_directory._Caller(owner, sid, bot.handle),
        topic_directory.arguments("topic.read", {"address": bot.handle}),
        None,
    )
    quoted_lines = [m["quoted"] for m in read_res.get("messages", []) if m.get("quoted")]
    assert quoted_lines and any(f"{bot.handle}/{number}" in line for line in quoted_lines)
    assert all(f"{sid}/{number}" not in line for line in quoted_lines)


def test_after_the_return_a_private_command_says_only_that_it_ended(service, home):
    """Its words stay out of the shared chat (Codex P1 #5103856474), but the chat that waits for its end is still woken."""
    from core.watches import ManagedWatchStore
    from storage.background import SQLiteBackgroundTaskStore
    from storage.background_failure_notices import WATCH_TARGET_METADATA_KEY
    from storage.models import agent_runs, run_definitions
    from vibe.authorization import instance_owner_context

    owner = instance_owner_context()
    workdir = str(home / "proj-job-hook")
    (home / "proj-job-hook").mkdir()
    with service.engine.begin() as conn:
        scope_id = _create_project(conn, "proj-job-hook", "Job Hook", workdir)
        sid = _create_chat(conn, scope_id=scope_id, workdir=workdir, title="Job hook chat")["id"]

    bot, _ = service.promote_chat(sid, display_name="HookBot", authorization_context=owner)
    watch_store = ManagedWatchStore()
    job1_id = "job_hook_after_rm_1"
    job2_id = "job_hook_queued_before_rm_2"
    watch1_id = watch_store.adopt_or_create_job_watch(
        {
            "job_id": job1_id,
            "state_dir": str(home / "jobs" / job1_id),
            "command": "echo PRIVATE_STDOUT_1",
            "session_id": sid,
            "speaks_by_send": True,
            "response_id": "msg_r1",
            "response_seq": 1,
            "tool_call_id": "call_1",
        }
    )
    watch2_id = watch_store.adopt_or_create_job_watch(
        {
            "job_id": job2_id,
            "state_dir": str(home / "jobs" / job2_id),
            "command": "echo PRIVATE_STDOUT_2",
            "session_id": sid,
            "speaks_by_send": True,
            "response_id": "msg_r2",
            "response_seq": 2,
            "tool_call_id": "call_2",
        }
    )

    # Take a stale pre-removal snapshot of watch1 (stripped of partner_private, simulating an in-memory Watch).
    bg_store = SQLiteBackgroundTaskStore()
    stale_w1 = bg_store.get_watch(watch1_id)
    assert stale_w1 is not None
    stale_meta = dict(stale_w1["metadata"])
    stale_target = dict(stale_meta[WATCH_TARGET_METADATA_KEY])
    stale_target.pop("partner_private", None)
    stale_meta[WATCH_TARGET_METADATA_KEY] = {**stale_target, "exit_code": 0, "released_at": "2026-12-31T00:00:00Z"}
    stale_w1_finish = {**stale_w1, "enabled": False, "metadata": stale_meta}

    # Queue a completion run for watch2 BEFORE partner removal.
    now = "2026-12-31T00:00:00Z"
    with service.engine.begin() as conn:
        conn.execute(
            agent_runs.insert().values(
                id="run_priv_job_before_rm",
                run_type="watch",
                definition_id=watch2_id,
                session_id=sid,
                status="queued",
                prompt="PRIVATE_OUTPUT_BEFORE_RM",
                metadata_json="{}",
                created_at=now,
                updated_at=now,
            )
        )

        # One stands in the chat's queue already, with its words in the Delivery, and one is just on its way there.
        from storage import message_deliveries

        for run in ("run_priv_job_in_queue", "run_priv_job_claimed"):
            conn.execute(agent_runs.insert().values(
                id=run, run_type="watch", definition_id=watch2_id, session_id=sid, status="queued",
                prompt="PRIVATE_IN_THE_QUEUE", metadata_json='{"watch_failure_detail": "PRIVATE_DETAIL"}', created_at=now, updated_at=now,
            ))
    waiting = claimed("run_priv_job_in_queue", sid, "PRIVATE_IN_THE_QUEUE")
    claimed("run_priv_job_claimed", sid)

    # Return partner to the shared Project: the queued run keeps its place and loses the words.
    service.remove_bot(bot.handle, authorization_context=owner)
    with service.engine.connect() as conn:
        assert message_deliveries.get_delivery(conn, waiting)["state"] == "retired"
        runs = conn.execute(select(agent_runs).where(agent_runs.c.definition_id == watch2_id)).mappings().all()
        assert sorted(run["status"] for run in runs) == ["canceled", "canceled", "queued", "queued", "queued"]
        assert all("PRIVATE" not in str(dict(run)) and run["delivery_id"] is None for run in runs if run["status"] == "queued")

    with service.engine.connect() as conn:
        before = conn.execute(select(agent_runs).where(agent_runs.c.id == "run_priv_job_before_rm")).mappings().one()
        assert before["status"] == "queued" and watch2_id in before["prompt"] and "PRIVATE" not in str(dict(before))

    # Now watch1 finishes AFTER the removal: the Watch is retired, stays private, and the chat hears only that it ended.
    ok = bg_store.upsert_watch_with_queued_run(
        stale_w1_finish,
        expect=None,
        run_payload={
            "id": "run_priv_job_after_rm",
            "run_type": "watch",
            "definition_id": watch1_id,
            "session_id": sid,
            "status": "queued",
            "prompt": "PRIVATE_OUTPUT_AFTER_RM",
            "created_at": now,
            "updated_at": now,
        },
    )
    assert ok is True
    with service.engine.connect() as conn:
        after_run = conn.execute(select(agent_runs).where(agent_runs.c.id == "run_priv_job_after_rm")).mappings().one()
        assert after_run["status"] == "queued" and watch1_id in after_run["prompt"] and "PRIVATE" not in str(dict(after_run))
        w1_row = conn.execute(
            select(run_definitions.c.enabled, run_definitions.c.metadata_json).where(run_definitions.c.id == watch1_id)
        ).one()
        assert w1_row.enabled == 0
        assert json.loads(w1_row.metadata_json)[WATCH_TARGET_METADATA_KEY].get("partner_private") is True


def test_direct_speech_receipt_and_prior_use_promoted_partner_handle(service, home, monkeypatch):
    """Codex P2 (#5103856483): speech.speak() and speech.prior() return <handle>/<n> for a promoted partner."""
    import asyncio

    from core import speech
    from core.agent_core.messages import AssistantMessage, Origin, ToolCallBlock
    from core.agent_core.tools.jobs import CallInstance
    from storage import message_deliveries, turn_speech
    from storage.agent_transcript import SQLiteTranscriptStore
    from storage.models import messages as messages_table
    from vibe.authorization import instance_owner_context

    owner = instance_owner_context()
    workdir = str(home / "proj-speech-ref")
    (home / "proj-speech-ref").mkdir()
    with service.engine.begin() as conn:
        scope_id = _create_project(conn, "proj-speech-ref", "Speech Ref", workdir)
        sid = _create_chat(conn, scope_id=scope_id, workdir=workdir, title="Speech ref chat")["id"]

    bot, _ = service.promote_chat(sid, display_name="Speaker", authorization_context=owner)
    with service.engine.begin() as conn:
        delivery = message_deliveries.enqueue_queued(
            conn, scope_id=None, session_id=sid, text="hello speaker", author_id="local", message_kind="original",
        )
        turn_id = message_deliveries.new_turn_id()
        claimed = message_deliveries.claim_start_batch(
            conn, turn_id=turn_id, session_id=sid, backend="vibey", dispatch_text="hello speaker", deliveries=[delivery],
        )
        assert claimed is not None
        turn_row = message_deliveries.get_turn(conn, turn_id)
        assert turn_row is not None
        assert message_deliveries.bind_native_start(
            conn, turn_id, expected_version=int(turn_row["version"]),
            runtime_key="rt_sp", runtime_turn_id="rtt_sp", native_turn_id="nat_sp",
        ) is not None
        assert message_deliveries.materialize_start_acceptance(conn, turn_id=turn_id, evidence={"kind": "test"})
        inp_id = message_deliveries.get_delivery(conn, delivery["id"])["message_id"]
        conn.execute(update(messages_table).where(messages_table.c.id == inp_id).values(context_seq=1))

    tstore = SQLiteTranscriptStore(service.engine)
    entry = asyncio.run(
        tstore.append_response(
            sid,
            AssistantMessage(
                (ToolCallBlock("call_sp_1", "bash", {"command": "vibe send speaker"}),),
                Origin("anthropic", "anthropic", "claude-sonnet-4-5"),
                "tool_use",
            ),
            turn_id=turn_id,
            final=False,
        )
    )
    caller = CallInstance(sid, entry.row_id, entry.context_seq, "call_sp_1")
    monkeypatch.setattr(turn_speech, "live_call", lambda *_: True)
    with service.engine.begin() as conn:
        conn.info[speech.SPOKEN] = []
        spoken_word = speech.speak(conn, caller, bot.handle, None, "Hello back!", "op_sp_1")
        assert spoken_word.ref == f"{bot.handle}/{spoken_word.number}"
        assert sid not in spoken_word.ref
        prior_word = speech.prior(conn, caller, bot.handle, None, "Hello back!", "op_sp_1")
        assert prior_word is not None
        assert prior_word.ref == f"{bot.handle}/{spoken_word.number}"
        assert sid not in prior_word.ref


@pytest.mark.parametrize(
    ("control_state", "expected_mode"),
    [("pending", None), ("waiting_terminal", "stop_only")],
)
def test_remove_bot_retires_interrupt_waiting_topic_delivery_and_unlinks_predecessor(
    service, home, control_state, expected_mode,
):
    """Partner-topic deliveries in interrupt_waiting are retired on remove_bot so they cannot activate in the ordinary chat."""
    from storage import message_deliveries, workbench_sessions_service
    from storage.models import session_turns
    from vibe.authorization import instance_owner_context

    owner = instance_owner_context()
    workdir = str(home / f"proj-iw-{control_state}")
    (home / f"proj-iw-{control_state}").mkdir()
    with service.engine.begin() as conn:
        scope_id = _create_project(conn, f"proj-iw-{control_state}", f"IW {control_state}", workdir)
        sid = _create_chat(conn, scope_id=scope_id, workdir=workdir, title="Interrupt waiting chat")["id"]

    bot, _ = service.promote_chat(sid, display_name="InterruptBot", authorization_context=owner)
    with service.engine.begin() as conn:
        topic_id = workbench_sessions_service.create_partner_topic(
            conn, agent_id=bot.agent.id, title="Topic Interrupt", project_id=None, opened_from=None,
        )
        initial = message_deliveries.enqueue_queued(
            conn, scope_id=None, session_id=sid, text="first main turn", author_id="local", message_kind="original",
        )
        pred_turn_id = message_deliveries.new_turn_id()
        claimed = message_deliveries.claim_start_batch(
            conn, turn_id=pred_turn_id, session_id=sid, backend="vibey", dispatch_text="first main turn", deliveries=[initial],
        )
        assert claimed is not None
        pred = message_deliveries.get_turn(conn, pred_turn_id)
        assert pred is not None
        assert message_deliveries.bind_native_start(
            conn, pred_turn_id, expected_version=int(pred["version"]),
            runtime_key="rt_iw", runtime_turn_id="rtt_iw", native_turn_id="nat_iw",
        ) is not None
        assert message_deliveries.materialize_start_acceptance(conn, turn_id=pred_turn_id, evidence={"kind": "test"})

        # Seed a partner-topic replacement delivery in interrupt_waiting with its waiting successor Turn.
        topic_did = f"topic:{topic_id}:msg_iw_1"
        topic_del = message_deliveries.insert_delivery(
            conn,
            delivery_id=topic_did,
            session_id=sid,
            priority="p0",
            state="queued",
            snapshot=message_deliveries.message_snapshot(
                scope_id=None, session_id=sid, platform="avibe", author="user", source="user",
                text="interrupt from private topic", author_id="local", message_kind="original", room_id=topic_id,
            ),
            dispatch_text="interrupt from private topic",
        )
        succ_turn_id = message_deliveries.new_turn_id()
        message_deliveries.insert_turn(
            conn,
            turn_id=succ_turn_id,
            session_id=sid,
            initial_delivery_id=topic_did,
            state="waiting",
            backend="vibey",
            dispatch_text="interrupt from private topic",
        )
        assert message_deliveries.cas_delivery(
            conn,
            topic_did,
            expected_version=int(topic_del["version"]),
            expected_states=("queued",),
            values={
                "priority": "p0",
                "state": "interrupt_waiting",
                "turn_id": succ_turn_id,
                "turn_role": "initial",
                "turn_position": 0,
            },
        ) is not None
        conn.execute(
            update(session_turns)
            .where(session_turns.c.id == pred_turn_id)
            .values(
                control_state=control_state,
                control_mode="replace",
                control_successor_delivery_id=topic_did,
                control_successor_turn_id=succ_turn_id,
            )
        )

    service.remove_bot(bot.handle, authorization_context=owner)

    with service.engine.connect() as conn:
        del_after = message_deliveries.get_delivery(conn, topic_did)
        succ_after = message_deliveries.get_turn(conn, succ_turn_id)
        pred_after = message_deliveries.get_turn(conn, pred_turn_id)
        assert del_after is not None and del_after["state"] == "retired" and del_after["turn_id"] is None
        assert succ_after is not None and succ_after["state"] == "terminal" and succ_after["terminal_outcome"] == "not_written"
        assert message_deliveries.activate_waiting_successor(conn, turn=succ_after, delivery=del_after) is None
        assert pred_after is not None
        assert pred_after["control_successor_delivery_id"] is None
        assert pred_after["control_successor_turn_id"] is None
        assert pred_after["control_mode"] == expected_mode
        if control_state == "pending":
            assert pred_after["control_state"] is None
        else:
            assert pred_after["control_state"] == "waiting_terminal"









