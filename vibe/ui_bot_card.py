"""Partner facts for the reader-visible Bot roster and card."""

from __future__ import annotations

import asyncio

from sqlalchemy import case, func, literal_column, or_, select

from core.bots import BotService
from core.im_reply import bound_room_counts
from storage import context_visibility, messages_service
from storage.db import get_cached_sqlite_engine
from storage.models import (
    MESSAGE_TURN_ID_SQL, agent_runs, agent_sessions, messages, session_turns, session_who_lines,
)
from vibe.ui_compat import g, jsonify


def _failure(conn, sid, turn_id, at):
    # Never use provider diagnostics or terminal evidence as a substitute for
    # what was actually written to this conversation.
    m = messages.c
    metadata = case((func.json_valid(m.metadata_json), m.metadata_json))
    with context_visibility.scope(conn, sid) as mask:
        key = conn.scalar(select(m.id).where(
            literal_column(MESSAGE_TURN_ID_SQL) == turn_id,
            m.session_id == sid, m.author == "agent", *context_visibility.visible(mask, messages),
            or_(m.type == "error", (m.type == "notify") &
                (func.json_extract(metadata, "$.event") == "backend_failure")),
        ).order_by(m.created_at.desc(), m.id.desc()).limit(1))
    message = messages_service.get_message(conn, key, session_id=sid) if key else None
    if message and message["text"]:
        return {"text": message["text"], "at": at}
    return {"code": "turn_failed", "at": at}


def add_roster_facts(conn, rows: list[dict]) -> None:
    """Only called with BotService.roster rows, i.e. active conversations visible to this reader."""
    if not rows:
        return
    s, w, t = agent_sessions.c, session_who_lines.c, session_turns.c
    latest = select(t.id).where(
        t.session_id == s.id, t.state == "terminal", t.terminal_outcome != "not_written",
    ).order_by(t.created_at.desc(), t.id.desc()).limit(1).correlate(agent_sessions).scalar_subquery()
    stmt = select(s.id, w.line, w.set_at, t.id, t.terminal_outcome, t.terminal_at).select_from(
        agent_sessions.outerjoin(session_who_lines, w.session_id == s.id).outerjoin(session_turns, t.id == latest)
    ).where(s.id.in_([row["session_id"] for row in rows]))
    facts = {sid: values for sid, *values in conn.execute(stmt)}
    rooms = bound_room_counts(conn, [row["handle"] for row in rows])
    for row in rows:
        sid = row["session_id"]
        line, stamp, turn, outcome, at = facts[sid]
        error = _failure(conn, sid, turn, at) if outcome == "failed" else None
        row.update(line=line, line_set_at=stamp, last_turn_failed=error is not None,
                   last_turn_error=error, rooms=rooms[row["handle"]])


def _running(conn, sid, agents):
    from core.services.agent_graph import _index_live_agents

    if agents is None:
        return None
    live = [key for key, row in _index_live_agents(agents).items() if row["state"] == "active" and key != sid]
    if not live:
        return 0
    # The graph's spawn edge is historical even when a later Run is a callback.
    r = agent_runs.c
    spawned = select(r.id).where(r.source_kind == "agent", r.source_actor == sid,
                                 r.session_id == agent_sessions.c.id).exists()
    return conn.scalar(select(func.count()).where(agent_sessions.c.id.in_(live), spawned))


def _card(handle, context, agents):
    from storage.background import SQLiteBackgroundTaskStore
    from storage.waits import next_owned_waits

    with get_cached_sqlite_engine(read_only=True).connect() as conn:
        conn.exec_driver_sql("BEGIN")
        bots = BotService.roster(conn, authorization_context=context)
        bot = next((b for b in bots if b.handle == handle), None)
        if not bot:
            return None
        card = {"handle": handle, "session_id": bot.session_id, "when": None}
        add_roster_facts(conn, [card])
        if context.is_instance_owner:
            card["directory"] = str(bot.directory)
        if context.can_manage_instance:
            card["running_count"] = _running(conn, bot.session_id, agents)
            store = SQLiteBackgroundTaskStore(read_only=True, track_changes=False, include_private_metadata=False)
            try:
                card["waits"], card["wait_count"] = next_owned_waits(store, conn, bot.session_id, 3)
            finally:
                store.close()
    return card


async def bot_card(handle: str):
    from vibe import internal_client

    context = g.authorization_context
    agents = None
    if context.can_manage_instance:
        try:
            result = await internal_client.list_running_agents()
            agents = (result.get("body") or {}).get("agents")
        except (internal_client.InternalServerUnavailable, internal_client.InternalServerTimeout):
            pass  # An unreachable controller is not evidence of zero running Sessions.
    card = await asyncio.to_thread(_card, handle, context, agents)
    if card is None:
        return jsonify({"ok": False, "code": "bot_not_found"}), 404
    return jsonify({"ok": True, "card": card})
