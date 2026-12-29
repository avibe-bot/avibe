"""What a Vibey Session still sees of its last steps, so that nothing is said to it twice.

Owner, 2026-12-27: the line above an input holds facts, and a sentence that explains one of them comes again only when the
model does not see it any more: after 100 steps, or when its memory was condensed. There is no counter: what Avibe said
above an input is on record with it (``HEADER_SAID``), and never looked for in anybody's words.

Only what is certain counts. An input that was handed on, taken back or left behind by a return to a save point does not,
nor what a fork has from its source: then a sentence is said once more, which is all a wrong guess can cost.
"""
from __future__ import annotations

import json

from sqlalchemy import text as sql
from sqlalchemy.engine import Connection

from storage.agent_transcript import HEADER_SAID, INPUT_TYPES, RESPONSE_TYPES
from storage.carry_projection import read_projection

STEPS = 100
#: More inputs than this within those steps are not looked at.
_LATEST = 300
_INPUTS = ", ".join(f"'{kind}'" for kind in INPUT_TYPES)
_RESPONSES = ", ".join(f"'{kind}'" for kind in RESPONSE_TYPES)


def said(conn: Connection, session_id: str) -> tuple[str, ...]:
    """The lines above the inputs it still sees that need not come again, oldest first."""
    steps = conn.execute(sql(
        f"SELECT context_seq FROM messages WHERE session_id = :sid AND context_seq IS NOT NULL AND type IN ({_RESPONSES}) "
        "ORDER BY context_seq DESC LIMIT 1 OFFSET :steps"), {"sid": session_id, "steps": STEPS - 1}).scalar()
    kept = conn.execute(sql(
        "SELECT json_extract(content_json, '$.first_kept_seq') FROM agent_events INDEXED BY ix_agent_events_session_type_context_seq "
        "WHERE session_id = :sid AND event_type = 'context_compaction' AND context_seq IS NOT NULL ORDER BY context_seq DESC LIMIT 1"),
        {"sid": session_id}).scalar()
    memory = read_projection(conn, [(session_id, None)])
    rows = conn.execute(sql(
        f"SELECT id, json_extract(metadata_json, '$.{HEADER_SAID}') FROM messages WHERE session_id = :sid AND context_seq >= :since "
        f"AND type IN ({_INPUTS}) ORDER BY context_seq DESC LIMIT :n"),
        {"sid": session_id, "since": max(steps or 0, kept or 0, memory.floor + 1), "n": _LATEST}).all()
    return tuple(line for message_id, lines in reversed(rows) if lines and message_id not in memory.occurrences for line in json.loads(lines))
