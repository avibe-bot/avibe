"""A read-only view of the current quota wait, never of a Run's last error."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Iterable

from sqlalchemy import literal_column, select, text
from sqlalchemy.engine import Connection

from storage import message_deliveries as deliveries, quota_continuations as quota
from storage.agent_session_rows import is_bot_session
from storage.models import message_deliveries, session_turns
from storage.quota_notices import future_reset
from storage.state_switches import quota_auto_continue_enabled


def candidates(conn: Connection, limit: int) -> list[str]:
    """Only live owners retain this prefix in the unique dedupe index."""
    if not quota_auto_continue_enabled(conn):
        return []
    c = message_deliveries.c
    # A bare state filter can make SQLite walk all queued work instead.
    return list(conn.scalars(select(c.session_id).where(
        c.dedupe_key >= "quota:", c.dedupe_key < "quota;", literal_column("+message_deliveries.state").in_(("queued", "claimed")),
    ).limit(limit)))


def visible_heads(conn: Connection, session_ids: Iterable[str], *, now: datetime | None = None,
                  context=None) -> dict[str, dict[str, Any]]:
    """Display only. Expiry must use pending_heads directly: an unknown wait is not an absent wait."""
    try:
        return pending_heads(conn, session_ids, now=now, context=context)
    except Exception:
        logging.getLogger(__name__).warning("Quota wait view unavailable for Sessions")
        return {}


def pending_heads(conn: Connection, session_ids: Iterable[str], *, now: datetime | None = None,
                  context=None) -> dict[str, dict[str, Any]]:
    """Only pass readable Sessions. Shared Bot inputs have an additional subject fence."""
    ids = list(dict.fromkeys(session_ids))
    if not ids or not quota_auto_continue_enabled(conn):
        return {}
    now = now or datetime.now(timezone.utc)
    c, t = message_deliveries.c, session_turns.c
    active = select(t.id).where(
        t.session_id == c.session_id, text(f"session_turns.{deliveries._LIVE_TURN_INDEX_PREDICATE}"),
    ).exists()
    result = {}
    for start in range(0, len(ids), 200):
        keys = [f"quota:{sid}" for sid in ids[start:start + 200]]
        rows = conn.execute(select(message_deliveries).where(
            c.dedupe_key.in_(keys), literal_column("+message_deliveries.state").in_(("queued", "claimed")), ~active,
        )).mappings()
        for row in rows:
            sid = row["session_id"]
            if row["dedupe_key"] != f"quota:{sid}":
                continue
            owner = dict(row)
            if context is not None and not context.is_instance_owner and is_bot_session(conn, sid):
                identity = deliveries.web_bot_conversation_identity(owner)
                if not identity or not context.subject or identity.get("sub") != context.subject:
                    continue
            ending = quota.current_ending(conn, owner, for_notice=True)
            if not ending:
                continue
            _, cut = ending
            first = quota.cuts(owner)[0]
            since = first["at"]
            if first["episode_turn_id"] != first["cut_turn_id"]:
                initial = deliveries.get_turn(conn, first["episode_turn_id"])
                if initial and initial["session_id"] == sid and initial["terminal_at"]:
                    since = initial["terminal_at"]
            wait = {"source": cut["source_label"], "since": since}
            if future_reset(cut, now):
                wait["reset_at"] = cut["reset_at"]
            result[sid] = wait
    return result
