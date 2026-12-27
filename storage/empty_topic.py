"""Empty topics created immediately on `+`: private to their creator, reusable, and silently discarded if left untouched."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Any

from sqlalchemy import case, delete, func, or_, select, update
from sqlalchemy.engine import Connection

from storage.agent_session_rows import reserve_write_lock
from storage.models import (
    agent_runs,
    agent_sessions,
    media_object_references,
    message_deliveries,
    messages,
    run_definitions,
    session_cache_state,
    session_envelopes,
    session_status,
    session_turns,
    session_who_lines,
    show_pages,
)

OPENED_EMPTY_BY_KEY = "opened_empty_by"


def creator_key(context: Any) -> str:
    """Canonical per-person identity matching SSE/notification filtering."""
    if context is not None and getattr(context, "is_remote", False) and getattr(context, "subject", None):
        return f"remote:{context.subject}"
    return "local"


def _parse_metadata(raw: dict[str, Any] | str | None) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw or not isinstance(raw, str):
        return {}
    try:
        loaded = json.loads(raw)
        return loaded if isinstance(loaded, dict) else {}
    except (TypeError, ValueError):
        return {}


def opened_empty_by(metadata: dict[str, Any] | str | None) -> str | None:
    value = _parse_metadata(metadata).get(OPENED_EMPTY_BY_KEY)
    return value if isinstance(value, str) and value else None


def visible_to_context(metadata: dict[str, Any] | str | None, context: Any) -> bool:
    """An empty topic is shown only to the person who opened it."""
    owner = opened_empty_by(metadata)
    return owner is None or owner == creator_key(context)


def sql_visible_to(context: Any):
    """SQL WHERE predicate hiding other people's untouched empty topics."""
    owner_expr = func.json_extract(
        case((func.json_valid(agent_sessions.c.metadata_json), agent_sessions.c.metadata_json)),
        f"$.{OPENED_EMPTY_BY_KEY}",
    )
    return or_(owner_expr.is_(None), owner_expr == creator_key(context))


def _has_restore_points(conn: Connection, session_id: str) -> bool:
    row = conn.exec_driver_sql(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'restore_points'"
    ).first()
    if row is None:
        return False
    return (
        conn.exec_driver_sql(
            "SELECT 1 FROM restore_points WHERE session_id = ? LIMIT 1",
            (session_id,),
        ).first()
        is not None
    )


def _has_draft_quote(conn: Connection, session_id: str, stamp: str | None) -> bool:
    if not stamp:
        return False
    row = conn.exec_driver_sql(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'runtime_records'"
    ).first()
    if row is None:
        return False
    return (
        conn.exec_driver_sql(
            "SELECT 1 FROM runtime_records WHERE id = ? AND updated_at = ? LIMIT 1",
            (f"draft-quote:{session_id}", stamp),
        ).first()
        is not None
    )


def is_strictly_empty(conn: Connection, session_id: str) -> bool:
    """True only when no words, drafts, files, settings, turns, pages, or runs exist for ``session_id``."""
    row = conn.execute(
        select(
            agent_sessions.c.status,
            agent_sessions.c.title,
            agent_sessions.c.pinned,
            agent_sessions.c.composer_draft_text,
            agent_sessions.c.composer_draft_updated_at,
            agent_sessions.c.metadata_json,
        ).where(agent_sessions.c.id == session_id)
    ).first()
    if row is None:
        return False
    if row.status != "active":
        return False
    if (row.title or "").strip() or int(row.pinned or 0) != 0:
        return False
    if (row.composer_draft_text or "").strip():
        return False
    if opened_empty_by(row.metadata_json) is None:
        return False

    for table in (
        messages,
        message_deliveries,
        session_turns,
        session_envelopes,
        show_pages,
        media_object_references,
        agent_runs,
        run_definitions,
    ):
        if conn.scalar(select(1).select_from(table).where(table.c.session_id == session_id).limit(1)) is not None:
            return False
    if _has_restore_points(conn, session_id) or _has_draft_quote(conn, session_id, row.composer_draft_updated_at):
        return False
    return True


def find_reusable(
    conn: Connection,
    context: Any,
    *,
    scope_id: str | None,
    partner_agent_id: str | None,
    now_iso: str | None = None,
) -> str | None:
    """Return and bump an abandoned empty topic for the same person and ``(partner, scope)`` place."""
    if now_iso is None:
        now_iso = datetime.now(timezone.utc).isoformat()
    c = agent_sessions.c
    owner = creator_key(context)
    visibility = "topic" if partner_agent_id else "foreground"
    owner_expr = func.json_extract(case((func.json_valid(c.metadata_json), c.metadata_json)), f"$.{OPENED_EMPTY_BY_KEY}")
    filters = [
        c.status == "active",
        c.visibility == visibility,
        owner_expr == owner,
        c.scope_id.is_(None) if scope_id is None else c.scope_id == scope_id,
    ]
    if partner_agent_id is not None:
        partner_expr = func.json_extract(case((func.json_valid(c.metadata_json), c.metadata_json)), "$.partner_agent_id")
        filters.append(partner_expr == partner_agent_id)
    candidates = conn.scalars(
        select(c.id).where(*filters).order_by(c.updated_at.desc(), c.id.desc()).limit(10)
    ).all()
    for sid in candidates:
        if is_strictly_empty(conn, sid):
            conn.execute(
                update(agent_sessions)
                .where(c.id == sid)
                .values(updated_at=now_iso, last_active_at=now_iso)
            )
            return sid
    return None


def mark_non_empty(conn: Connection, session_id: str) -> bool:
    """Clear ``opened_empty_by`` once content or an explicit setting lands. Returns True on first transition."""
    c = agent_sessions.c
    raw = conn.scalar(select(c.metadata_json).where(c.id == session_id))
    if opened_empty_by(raw) is None:
        return False
    meta = dict(_parse_metadata(raw))
    meta.pop(OPENED_EMPTY_BY_KEY, None)
    conn.execute(
        update(agent_sessions)
        .where(c.id == session_id)
        .values(metadata_json=json.dumps(meta, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    )
    return True


def discard_if_empty(conn: Connection, context: Any, session_id: str) -> tuple[bool, str | None, str | None]:
    """Delete an untouched empty topic if it still belongs to ``context`` and remains strictly empty.

    Runs under SQLite's writer lock so any concurrent message or edit commits first and wins.
    Returns ``(deleted, scope_id, owner_user_key)``.
    """
    reserve_write_lock(conn)
    c = agent_sessions.c
    row = conn.execute(select(c.scope_id, c.metadata_json).where(c.id == session_id)).first()
    if row is None:
        return False, None, None
    owner = opened_empty_by(row.metadata_json)
    if owner is None or owner != creator_key(context):
        return False, None, None
    if not is_strictly_empty(conn, session_id):
        return False, None, None
    for table in (session_status, session_cache_state, session_who_lines):
        conn.execute(delete(table).where(table.c.session_id == session_id))
    conn.execute(delete(agent_sessions).where(c.id == session_id))
    return True, row.scope_id, owner
