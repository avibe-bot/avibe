"""Append-only trace events emitted by agent runtimes.

``agent_events`` is intentionally separate from ``messages``: rows here are
debug/trace material, not chat/inbox messages. The first writer is tool-call
output from backend SDK streams, which should be retained for diagnosis without
ever becoming a chat/inbox message. The Avibe Agent's tool results and context
checkpoints also live here with ``visibility='context'`` and a ``context_seq``;
``storage/agent_transcript.py`` is their only writer, and trace retention never
removes them.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Optional

from sqlalchemy import select, text
from sqlalchemy.engine import Connection

from config.json_time import utc_now_iso_z
from core.read_attribution import outside_read_family
from storage import archive_reads
from storage.archive_writes import rehydrate
from storage.db import try_read_index
from storage.models import agent_events
from storage.payload_blobs import hydrate_event_rows, hydrate_tool_result
from storage.skill_catalogs import read_content


_TYPED_TAIL_INDEX = "ix_agent_events_session_type_created_id"


def _new_event_id() -> str:
    return f"evt_{int(time.time() * 1_000_000):015x}{uuid.uuid4().hex[:8]}"


def _row_to_payload(
    conn: Connection,
    row: dict[str, Any],
    *,
    hydrate_blobs: bool = True,
) -> dict[str, Any]:
    raw_content = read_content(conn, row)
    if hydrate_blobs and row.get("event_type") == "tool_result" and row.get("visibility") == "context":
        raw_content = hydrate_tool_result(conn, raw_content)
    try:
        content = json.loads(raw_content)
    except json.JSONDecodeError:
        content = {}
    try:
        metadata = json.loads(row.get("metadata_json") or "{}")
    except json.JSONDecodeError:
        metadata = {}
    return {
        "id": row["id"],
        "scope_id": row.get("scope_id"),
        "session_id": row.get("session_id"),
        "turn_id": row.get("turn_id"),
        "run_id": row.get("run_id"),
        "platform": row.get("platform"),
        "agent_name": row.get("agent_name"),
        "backend": row.get("backend"),
        "event_type": row.get("event_type"),
        "visibility": row.get("visibility"),
        "sequence": row.get("sequence"),
        "context_seq": row.get("context_seq"),
        "text": row.get("content_text") or content.get("text") or "",
        "content": content,
        "metadata": metadata,
        "source": row.get("source"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def append(
    conn: Connection,
    *,
    scope_id: Optional[str],
    session_id: Optional[str],
    platform: str,
    event_type: str,
    text: Optional[str] = None,
    content: Optional[dict[str, Any]] = None,
    metadata: Optional[dict[str, Any]] = None,
    agent_name: Optional[str] = None,
    backend: Optional[str] = None,
    turn_id: Optional[str] = None,
    run_id: Optional[str] = None,
    visibility: str = "trace",
    source: Optional[str] = "agent",
    sequence: Optional[int] = None,
    context_seq: Optional[int] = None,
    created_at: str | None = None,
) -> dict[str, Any]:
    rehydrate(conn, session_id)
    body: dict[str, Any] = {}
    if content:
        body.update(content)
    # Mirror tool traces keep their rendered text in the column, which released
    # readers (including 3.2.4) prefer. Do not synthesize a second JSON copy;
    # explicit content and every other event type/visibility remain unchanged.
    if text is not None and not (event_type == "tool_call" and visibility == "trace"):
        body.setdefault("text", text)
    plain = text if text is not None else body.get("text") or None

    # Fixed-width microseconds keep lexical ordering chronological for the
    # retention index and preserve sub-second activity ordering.
    now = created_at or utc_now_iso_z(timespec="microseconds")
    payload = {
        "id": _new_event_id(),
        "scope_id": scope_id,
        "session_id": session_id,
        "turn_id": turn_id,
        "run_id": run_id,
        "platform": platform,
        "agent_name": agent_name,
        "backend": backend,
        "event_type": event_type,
        "visibility": visibility,
        "sequence": sequence,
        "context_seq": context_seq,
        "content_text": plain,
        "content_json": json.dumps(body),
        "metadata_json": json.dumps(metadata or {}),
        "source": source,
        "created_at": now,
        "updated_at": now,
    }
    conn.execute(agent_events.insert().values(**payload))
    if session_id and event_type in ('tool_call', 'silent_terminal'):
        # A trace can arrive after the last sequenced response. Invalidate
        # any in-flight point capture just like a display-only Message.
        from storage.context_boundary import bump_display

        bump_display(conn, session_id)
    return _row_to_payload(conn, payload)


def _session_event_rows(conn, session_id, event_types, limit, newest_first):
    if (newest_first and limit is not None and event_types is not None
            and len(event_types) == 2 and event_types[0] != event_types[1]):
        # Activity's two disjoint tails: SQLite pushes LIMIT into both ordered
        # index cursors and merges them without sorting or reading unrelated types.
        stmt = text(f"""
            SELECT * FROM agent_events INDEXED BY {_TYPED_TAIL_INDEX}
            WHERE session_id = :sid AND event_type = :first_type
            UNION ALL
            SELECT * FROM agent_events INDEXED BY {_TYPED_TAIL_INDEX}
            WHERE session_id = :sid AND event_type = :second_type
            ORDER BY created_at DESC, id DESC LIMIT :limit
        """).bindparams(sid=session_id, first_type=event_types[0], second_type=event_types[1], limit=limit)
        with try_read_index(_TYPED_TAIL_INDEX):
            return conn.execute(stmt)
    stmt = select(agent_events).where(agent_events.c.session_id == session_id)
    if event_types:
        stmt = stmt.where(agent_events.c.event_type.in_(tuple(event_types)))
    if newest_first:
        stmt = stmt.order_by(agent_events.c.created_at.desc(), agent_events.c.id.desc())
    else:
        stmt = stmt.order_by(agent_events.c.created_at, agent_events.c.id)
    if limit is not None:
        stmt = stmt.limit(limit)
    return conn.execute(stmt)


@archive_reads.session
@outside_read_family("event_list")
def list_session_events(
    conn: Connection,
    *,
    session_id: str,
    event_types: Optional[tuple[str, ...]] = None,
    limit: Optional[int] = None,
    newest_first: bool = False,
) -> list[dict[str, Any]]:
    """Return this session's events oldest first, even when selecting the latest N."""
    # sqlite3's legacy transaction mode does not BEGIN for SELECT. A savepoint
    # pins event rows and their catalogs to one snapshot even when the caller
    # only used engine.connect(); releasing it never commits caller-owned work.
    with conn.begin_nested():
        result = _session_event_rows(conn, session_id, event_types, limit, newest_first)
        raw_rows = hydrate_event_rows(conn, [dict(row) for row in result.mappings().all()])
        rows = [_row_to_payload(conn, row, hydrate_blobs=False) for row in raw_rows]
    if newest_first:
        rows.reverse()
    return rows
