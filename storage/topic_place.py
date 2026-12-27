"""In which Project a topic stands, as its Agent is told it: with the first input, and with the next one after a move.

The working directory never follows a move (owner, 2026-12-27), so an Agent would not notice one. Nobody is woken for it and
it is never said again; ``vibe topic`` shows it at any time. Nothing is kept for this: the moves are on record
(``topic_list_setting.record_move``), and when the last input was prepared stands on its Delivery.
"""
from __future__ import annotations

from datetime import datetime
import json
from typing import Any, Mapping

from sqlalchemy import text as sql
from sqlalchemy.engine import Connection

from storage import project_access_service as access
from storage.agent_transcript import INPUT_TYPES
from storage.rooms import heard_id, shown_id, topic_of

_INPUTS = ", ".join(f"'{kind}'" for kind in INPUT_TYPES)
#: Inputs can be taken in another order than they were written in, but not by this many.
_LAST = 20
_MOVES = ("FROM agent_events INDEXED BY ix_agent_events_session_type_created_id "
          "WHERE session_id = :room AND event_type = 'topic_moved'")
_WRITTEN = "%Y-%m-%dT%H:%M:%S.%fZ"  # As ``turn_now_iso`` writes it, so that the two can be compared as they stand.


def told_with(conn: Connection, delivery: Mapping[str, Any]) -> str | None:
    """What the line above this input says of the place of its topic. None: it knows, or there is nothing to say."""
    room, own = topic_of(delivery) or delivery["session_id"], shown_id(str(delivery.get("message_id") or delivery["id"]))
    scope = conn.execute(sql("SELECT scope_id FROM agent_sessions WHERE id = :room"), {"room": room}).scalar()
    project = access.project_id_from_scope_id(scope)
    moved = conn.execute(sql(f"SELECT 1 {_MOVES} LIMIT 1"), {"room": room}).first()
    if not project and not moved:
        return None
    if not conn.execute(sql(f"SELECT 1 FROM messages WHERE session_id = :room AND type IN ({_INPUTS}) AND id <> :own LIMIT 1"),
                        {"room": room, "own": own}).first():
        return f"in {_named(conn, scope)}" if project else None
    if not moved:
        return None
    # The first move it does not know tells where it believes the topic to stand, however many there were since.
    first = conn.execute(sql(f"SELECT json_extract(content_json, '$.previous_project_id') {_MOVES} AND created_at > :known "
                             "ORDER BY created_at, id LIMIT 1"), {"room": room, "known": _prepared(conn, room, own).strftime(_WRITTEN)}).first()
    if first is None or first[0] == project:  # There and back again is no move.
        return None
    return f"now in {_named(conn, scope) if project else 'no Project'}"


def _prepared(conn: Connection, room: str, own: str) -> datetime:
    """When the newest input before this one got its line: a move from then on is not known yet. Rather twice than never."""
    # The newest of each kind by its own index: a long work writes hundreds of other rows between two inputs.
    asked = conn.execute(sql(" UNION ALL ".join(
        f"SELECT * FROM (SELECT id, created_at FROM messages INDEXED BY ix_messages_session_type_created_id WHERE session_id = :room "
        f"AND type = '{kind}' AND id <> :own ORDER BY created_at DESC, id DESC LIMIT :n)" for kind in INPUT_TYPES)
        + " ORDER BY created_at DESC, id DESC LIMIT :n"), {"room": room, "own": own, "n": _LAST}).all()
    given = {row.id: row for row in conn.execute(sql(
        "SELECT d.id, d.turn_role, d.delivery_history_json, t.created_at FROM json_each(:ids) i "
        "CROSS JOIN message_deliveries d ON d.id = i.value JOIN session_turns t ON t.id = d.turn_id"),
        {"ids": json.dumps([heard_id(room, mid) for mid, _ in asked])})}
    # What Avibe writes into the memory itself, that a Turn was stopped, has no Delivery and told nothing. Only where nothing
    # else is left, in a chat from before Deliveries, does the time count at which a row was written.
    return max((_line_of(row) for row in given.values()), default=None) or max(_instant(at) for _, at in asked)


def _line_of(row) -> datetime:
    if row.turn_role != "steer":
        return _instant(row.created_at)
    opened = [event["at"] for event in json.loads(row.delivery_history_json)["events"] if event.get("outcome") == "opened"]
    return _instant(opened[-1] if opened else row.created_at)


def _instant(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _named(conn: Connection, scope: str) -> str:
    row = conn.execute(sql("SELECT COALESCE(NULLIF(s.display_name, ''), s.native_id), p.workdir FROM scopes s "
                           "LEFT JOIN scope_settings p ON p.scope_id = s.id WHERE s.id = :scope"), {"scope": scope}).first()
    from core.agent_input import _token

    name, folder = _token(row[0]).replace('"', "'"), "".join(char for char in str(row[1] or "") if char.isprintable())
    return f'Project "{name}"' + (f" ({folder})" if folder else "")
