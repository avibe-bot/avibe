"""Ordinary Vibey chat -> partner (keeping Session id, memory, Tasks & Watches) and back again."""

from __future__ import annotations

import json
import uuid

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
