"""A Session remembers selection time; each reply remembers its own authoring time."""

from sqlalchemy import select

from config import paths
from core.message_mirror import mirror_inbound, persist_agent_message
from modules.im import MessageContext
from storage import configured_assistants as registry, messages_service, workbench_sessions_service as sessions
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import agent_sessions, messages
from storage.sessions_service import SQLiteSessionsService


def test_session_and_reply_keep_separate_snapshots_after_removal(tmp_path):
    ensure_sqlite_state()
    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        route = registry.create(conn, name="First", verified=registry.CheckedCommand("peer", False, []))
        session = sessions.create_session(
            conn,
            scope_id=None,
            session_id="ses_history",
            agent_backend=route,
            agent_name=route,
            workdir=str(tmp_path),
            metadata={"_avibe_assistant_binding": {"session": "ses_history", "id": route, "name": "Forged"}},
        )
        sid = session["id"]
        assert session["agent_display_name"] == "First"
        registry.change(conn, route, name="Second")
    service = SQLiteSessionsService(paths.get_sqlite_state_path())
    try:
        assert (
            service.bind_agent_session_by_id(
                session_id=sid,
                native_session_id="native",
                vibe_agent_id=route,
                vibe_agent_name=route,
                vibe_agent_backend=route,
            )
            == sid
        )
    finally:
        service.close()
    ctx = MessageContext(
        user_id="U",
        channel_id="C",
        platform="slack",
        platform_specific={
            "agent_session_id": sid,
            "resolved_vibe_agent": {"name": route, "id": route, "backend": route},
        },
    )
    mirror_inbound(ctx, "hello")
    persist_agent_message(ctx, "result", "reply", metadata={"author_backend": "forged"})
    with engine.begin() as conn:
        reply = conn.execute(select(messages).where(messages.c.content_text == "reply")).mappings().one()
        assert (reply["author_id"], reply["author_name"]) == (route, "Second")
        registry.change(conn, route, name="Third", enabled=False)
        assert sessions.get_session(conn, sid)["agent_display_name"] == "Third"
        assert messages_service.get_message(conn, reply["id"])["author_name"] == "Third"
        registry.remove(conn, route)
        historical = sessions.get_session(conn, sid)
        assert (historical["agent_display_name"], historical["agent_display_state"]) == ("First", "removed")
        assert (historical["agent_name"], historical["agent_backend"]) == (route, route)
        assert messages_service.get_message(conn, reply["id"])["author_name"] == "Second"
        # Released mirror rows only carried the routing name; neither it nor the
        # Session's label nor the deletion-time archive is a reply-time snapshot.
        conn.execute(messages.update().where(messages.c.id == reply["id"]).values(author_name=route, author_id=None))
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == sid).values(metadata_json="{}"))
        legacy = messages_service.get_message(conn, reply["id"])
        assert (legacy["author_name"], legacy["author_display_state"]) == (None, "removed")
        legacy = sessions.get_session(conn, sid)
        assert (legacy["agent_display_name"], legacy["agent_display_state"]) == (None, "removed")


def test_first_runtime_bind_captures_new_identity_but_not_for_a_named_agent(tmp_path):
    from storage.agent_session_rows import create_agent_session_row

    ensure_sqlite_state()
    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        route = registry.create(conn, name="Peer", verified=registry.CheckedCommand("peer", False, []))
        common = dict(scope_id=None, session_anchor=None, workdir=str(tmp_path))
        sid = create_agent_session_row(conn, agent_backend="", **common)
        named = create_agent_session_row(
            conn, agent_id="agent-worker", agent_name="Worker", agent_backend=route, **common
        )
    service = SQLiteSessionsService(paths.get_sqlite_state_path())
    try:
        assert (
            service.bind_agent_session_by_id(
                session_id=sid,
                native_session_id="native",
                vibe_agent_id=route,
                vibe_agent_name=route,
                vibe_agent_backend=route,
            )
            == sid
        )
    finally:
        service.close()
    with engine.begin() as conn:
        registry.remove(conn, route)
        assert sessions.get_session(conn, sid)["agent_display_name"] == "Peer"
        history = sessions.get_session(conn, named)
        assert (history["agent_display_name"], history["backend_display_name"]) == ("Worker", "Peer")
