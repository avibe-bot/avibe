"""Partner facts for the reader-visible Bot roster and card."""

from __future__ import annotations

import asyncio

from sqlalchemy import func, literal_column, select

from core.bots import BotService
from core.im_reply import bound_room_counts
from storage import context_visibility, matters, message_deliveries, project_access_service, quota_waits
from storage.db import get_cached_sqlite_engine
from storage.models import (
    MESSAGE_TURN_ID_SQL, agent_runs, agent_sessions, messages, session_turns, session_who_lines,
)
from vibe.ui_compat import g, jsonify


def _failure(conn, sid, turn_id, at):
    # Never use provider diagnostics or terminal evidence as a substitute for
    # what was actually written to this conversation.
    # Keep only the turn expression in WHERE so even a missing notice seeks
    # ix_messages_turn_id instead of walking the whole Bot transcript.
    m = messages.c
    stmt = select(m.created_at, m.id, m.session_id, m.author, m.type, m.metadata_json,
                  m.content_text, m.context_seq).where(literal_column(MESSAGE_TURN_ID_SQL) == turn_id)
    with context_visibility.scope(conn, sid) as mask:
        for row in sorted(conn.execute(stmt), key=lambda r: (r.created_at, r.id), reverse=True):
            if row.session_id != sid or row.author != "agent" or not row.content_text:
                continue
            if mask and not mask.message(sid, row.id, row.context_seq):
                continue
            meta = message_deliveries._json_object(row.metadata_json)
            if row.type == "error" or (row.type == "notify" and meta.get("event") == "backend_failure"
                                        and not meta.get("detached")):
                # Only the stored public sentence, never a live quota projection.
                return {"text": row.content_text, "at": at}
    return {"code": "turn_failed", "at": at}


def add_roster_facts(conn, rows: list[dict], context) -> None:
    """Require chat read for activity and instance management for bindings."""
    roles = project_access_service.bot_conversation_roles(conn, context, [row["session_id"] for row in rows])
    _add_activity(conn, [row for row in rows if project_access_service.role_allows(roles.get(row["session_id"]), "viewer")])
    if context.can_manage_instance:
        rooms = bound_room_counts(conn, [row["handle"] for row in rows])
        for row in rows:
            row["rooms"] = rooms[row["handle"]]


def _add_activity(conn, rows):
    if not rows:
        return
    s, w, t = agent_sessions.c, session_who_lines.c, session_turns.c
    latest = select(t.id).where(
        t.session_id == s.id, t.state == "terminal", t.terminal_outcome != "not_written",
    ).order_by(t.created_at.desc(), t.terminal_at.desc(), t.id.desc()).limit(1).correlate(agent_sessions).scalar_subquery()
    stmt = select(s.id, w.line, w.set_at, t.id, t.terminal_outcome, t.terminal_at).select_from(
        agent_sessions.outerjoin(session_who_lines, w.session_id == s.id).outerjoin(session_turns, t.id == latest)
    ).where(s.id.in_([row["session_id"] for row in rows]))
    facts = {sid: values for sid, *values in conn.execute(stmt)}
    in_hand = matters.on_the_page(conn, facts)
    # A pending self-continuation isn't a final failure for anyone. Use only
    # membership here; bots_list separately fences wait details by subject.
    failed = [sid for sid, values in facts.items() if values[3] == "failed"]
    pending = quota_waits.visible_heads(conn, failed) if failed else {}
    for row in rows:
        sid = row["session_id"]
        line, stamp, turn, outcome, at = facts.get(sid, (None,) * 5)
        if mine := in_hand.get(sid, []):  # Its line was made of these, for other Agents. In a list their names say enough.
            line, stamp = " · ".join(matter["name"] for matter in mine), stamp or mine[0]["set_at"]
        error = _failure(conn, sid, turn, at) if outcome == "failed" and sid not in pending else None
        row.update(line=line, line_set_at=stamp, matters=mine, last_turn_failed=error is not None,
                   last_turn_error=error)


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


def _add_addresses(conn, card, context):
    from core.mail_names import address_suffix, letters_released, opening

    if not letters_released(conn):
        return
    from storage.models import mail_names as names

    rows = conn.execute(select(names.c.name, names.c.writes_from).filter_by(
        bot=card["handle"], closed_at=None, removed=False).order_by(names.c.writes_from.desc(), names.c.name)).all()
    if not rows:
        return
    from config.v2_config import V2Config
    from core.mail import instance_label
    from core.mail_exchange_work import registered
    from vibe.authorization import InstanceAuthorizationError
    from vibe.mailboxes import availability

    try:
        config = V2Config.load(recover=False)
        if availability(context, config) or not registered(conn, config) or opening(conn, card["handle"]):
            return
    except (OSError, ValueError, InstanceAuthorizationError):
        return
    label = instance_label(config) + address_suffix(conn)
    card["addresses"] = [dict(address=f"{name}@{label}", writes_from=writer) for name, writer in rows]


def _next(conn, sid, bots):
    """Whom it waits for is named as people know him: a partner, or the title of a Session."""
    rows = matters.waits_on_the_page(conn, sid)
    s = agent_sessions.c
    titles = dict(conn.execute(select(s.id, s.title).where(s.id.in_({row["on"] for row in rows if "on" in row}))).all())
    partners = {bot.session_id: bot for bot in bots}
    for row in rows:
        if other := row.pop("on", None):
            bot = partners.get(other)
            row["who"] = {"handle": bot.handle, "display_name": bot.display_name} if bot else {"title": titles.get(other) or ""}
    return rows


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
        add_roster_facts(conn, [card], context)
        _add_addresses(conn, card, context)
        if context.can_manage_instance:
            card["directory"] = str(bot.directory)
            card["running_count"] = _running(conn, bot.session_id, agents)
            store = SQLiteBackgroundTaskStore(read_only=True, track_changes=False, include_private_metadata=False,
                                              job_reader=context)
            try:
                card["waits"], card["wait_count"] = next_owned_waits(store, conn, bot.session_id, 3)
            finally:
                store.close()
            card["next"] = _next(conn, bot.session_id, bots)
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
