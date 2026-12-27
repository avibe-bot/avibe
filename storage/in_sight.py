"""What a Vibey Session still sees of its last steps, so that nothing is said to it twice.

Owner, 2026-12-27: the line above an input holds facts, and a sentence that explains one of them comes again only when the
model does not see it any more: after 100 steps, or when its memory was condensed. That is read from the memory itself;
there is no counter to keep. Every read is bounded by those steps.
"""
from __future__ import annotations

import json

from sqlalchemy import text as sql
from sqlalchemy.engine import Connection

from storage.agent_transcript import INPUT_TYPES, RESPONSE_TYPES

STEPS = 100
_INPUTS = ", ".join(f"'{kind}'" for kind in INPUT_TYPES)
_RESPONSES = ", ".join(f"'{kind}'" for kind in RESPONSE_TYPES)
#: No header is longer than this many lines.
_LINES = 12


def _since(conn: Connection, session_id: str) -> int:
    """The first place in the memory that counts: behind the last checkpoint, and not further back than the last steps."""
    steps = conn.execute(sql(
        f"SELECT context_seq FROM messages WHERE session_id = :sid AND context_seq IS NOT NULL AND type IN ({_RESPONSES}) "
        "ORDER BY context_seq DESC LIMIT 1 OFFSET :steps"), {"sid": session_id, "steps": STEPS - 1}).scalar()
    condensed = conn.execute(sql(
        "SELECT content_json FROM agent_events INDEXED BY ix_agent_events_session_type_context_seq "
        "WHERE session_id = :sid AND event_type = 'context_compaction' AND context_seq IS NOT NULL ORDER BY context_seq DESC LIMIT 1"),
        {"sid": session_id}).scalar()
    kept = json.loads(condensed).get("first_kept_seq") if condensed else None
    return max(steps or 0, kept if isinstance(kept, int) else 0)


def headers(conn: Connection, session_id: str) -> tuple[str, ...]:
    """The lines that stood above the inputs it still sees, oldest first."""
    lines: list[str] = []
    for raw in conn.execute(sql(
        f"SELECT content_json FROM messages WHERE session_id = :sid AND context_seq >= :since AND type IN ({_INPUTS}) ORDER BY context_seq"),
        {"sid": session_id, "since": _since(conn, session_id)}).scalars().all():
        blocks = ((json.loads(raw).get("model") or {}).get("message") or {}).get("content") or ()
        for block in blocks if isinstance(blocks, list) else ():
            if isinstance(block, dict) and block.get("type") == "text":
                for line in str(block.get("text") or "").split("\n", _LINES)[:_LINES]:
                    if not line.startswith("["):
                        break
                    lines.append(line)
    return tuple(lines)
