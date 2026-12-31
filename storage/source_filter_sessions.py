"""Owner-only Session selection for the information cocoon, not a general session browser.

Reads return only selection metadata, never messages, workdirs or credentials. Runtime
eligibility uses the same projection, with a primary-key bounded Session query.
"""

from __future__ import annotations

from typing import Any, Iterable

from sqlalchemy import and_, case, func, literal, or_, select
from sqlalchemy.engine import Connection

from storage.agent_session_rows import WORKSPACE_NOTICE_SESSION_ID
from storage.db import escape_sql_like
from storage.models import agent_sessions as sessions, agents, scope_settings, scopes
from vibe.authorization import AuthorizationContext, require_instance_role


def _normalized_agent_name(value: Any) -> str | None:
    from core.vibe_agents import normalize_agent_name

    try:
        return normalize_agent_name(value)
    except ValueError:
        return None


def _agent_metadata():
    valid = func.json_valid(agents.c.metadata_json) == 1
    # CASE must guard the input, not just the WHERE clause: SQLite may evaluate
    # JSON extraction before other predicates. Non-object metadata is uncertain.
    safe = case((valid, agents.c.metadata_json), else_="{}")
    return safe, and_(valid, func.json_type(safe) == "object")


def _projection(*, default_agent_id: str | None = None, runtime_name: str | None = None, runtime: bool = False):
    # Identity, not the display title, owns selection. Retained references to an
    # archived Agent keep its runtime usability; removed Bots stay unavailable.
    linked = or_(
        and_(sessions.c.agent_id.is_not(None), sessions.c.agent_id != ""),
        and_(sessions.c.agent_name.is_not(None), sessions.c.agent_name != ""),
    )
    agent_join = or_(
        agents.c.id == sessions.c.agent_id,
        and_(
            or_(sessions.c.agent_id.is_(None), sessions.c.agent_id == ""),
            agents.c.normalized_name == func.source_filter_agent_name(sessions.c.agent_name),
        ),
        # Before its first dispatch an unpinned Session follows the instance
        # default. Settings reads resolve it with the existing routing owner;
        # dispatch materializes the binding before the runtime predicate runs.
        and_(
            ~linked, func.coalesce(sessions.c.agent_backend, "") == "",
            agents.c.id == default_agent_id,
        ) if default_agent_id else False,
    )
    if runtime:
        agent_join = agents.c.normalized_name == runtime_name if runtime_name else agents.c.id == sessions.c.agent_id
    backend = func.coalesce(agents.c.backend, sessions.c.agent_backend)
    metadata, valid_metadata = _agent_metadata()
    bot = func.json_extract(metadata, "$.bot.handle")
    bot_sid = func.coalesce(func.nullif(func.json_extract(metadata, "$.bot.session_id"), ""), literal("ses_").concat(bot))
    bot_session = or_(sessions.c.id == "ses_main", sessions.c.id == bot_sid)
    available = and_(
        or_(agents.c.id.is_(None), valid_metadata),
        or_(scope_settings.c.enabled.is_(None), scope_settings.c.enabled == 1),
        or_(
            ~linked,
            and_(agents.c.id.is_not(None), or_(
                agents.c.enabled == 1,
                # Mirrors core.vibe_agents.agent_reference_is_usable: archiving
                # an enabled Agent retains the usability of its durable Sessions.
                and_(
                    agents.c.archived_at.is_not(None),
                    func.coalesce(func.json_extract(metadata, "$._avibe_archive.was_enabled"), 1) != 0,
                ),
            )),
        ),
        or_(
            ~func.coalesce(bot_session, False),
            and_(
                func.json_extract(metadata, "$.bot.removed_at").is_(None),
                agents.c.archived_at.is_(None),
            ),
        ),
    )
    reason = case(
        (sessions.c.status == "archived", "archived"),
        (and_(backend != "", backend != "vibey"), "unsupported_backend"),
        (or_(sessions.c.status != "active", ~available, backend.is_(None), backend == ""), "unavailable"),
        else_=None,
    )
    session_meta_valid = func.json_valid(sessions.c.metadata_json) == 1
    safe_session_meta = case((session_meta_valid, sessions.c.metadata_json), else_="{}")
    context_edited = case(
        (and_(session_meta_valid, func.json_type(safe_session_meta, "$.context_edited") == "true"), 1),
        else_=0,
    )
    query = select(
        sessions.c.id, sessions.c.title, sessions.c.agent_name, backend.label("backend"),
        sessions.c.scope_id, scopes.c.display_name.label("scope_label"), scopes.c.platform,
        sessions.c.last_active_at, sessions.c.visibility, sessions.c.status,
        sessions.c.agent_status, context_edited.label("context_edited"),
        bot.label("bot_handle"), reason.label("inactive_reason"),
    ).select_from(
        sessions.outerjoin(agents, agent_join)
        .outerjoin(scopes, scopes.c.id == sessions.c.scope_id)
        .outerjoin(scope_settings, scope_settings.c.scope_id == sessions.c.scope_id)
    ).where(
        sessions.c.id != WORKSPACE_NOTICE_SESSION_ID,
        sessions.c.visibility.in_(("foreground", "background")),
    )
    return query, reason


def _settings_projection(conn: Connection):
    from core.vibe_agents import resolve_effective_default_agent

    # Settings queries may scan candidates off-loop; keep routing normalization
    # and Unicode title folding inside SQL so eligibility/search precede paging.
    # Registration is connection-local, with no schema or persisted data change.
    raw = conn.connection.driver_connection
    raw.create_function("source_filter_agent_name", 1, _normalized_agent_name, deterministic=True)
    raw.create_function("source_filter_casefold", 1, lambda value: str(value or "").casefold(), deterministic=True)
    default = resolve_effective_default_agent(conn, for_projection=True)
    return _projection(default_agent_id=default.id if default else None)


def _entry(row) -> dict[str, Any]:
    item = dict(row)
    bot = item.pop("bot_handle")
    context_edited = bool(item.pop("context_edited", False))
    item["agent_status"] = item.get("agent_status") or "idle"
    if context_edited:
        item["context_edited"] = True
    visibility = item["visibility"]
    item["kind"] = (
        "bot" if item["id"] == "ses_main" or (bot and item["id"] == f"ses_{bot}") else
        "background" if visibility == "background" else
        "project" if str(item["scope_id"] or "").startswith("avibe::project::") else
        "im" if item["platform"] and item["platform"] != "avibe" else "session"
    )
    item["selectable"] = item["inactive_reason"] is None
    if item["inactive_reason"] == "unavailable" or item["status"] not in {"active", "archived"}:
        item["status"] = "unavailable"
    return item


def _unavailable(session_id: str) -> dict[str, Any]:
    return {
        "id": session_id, "title": None, "backend": None, "agent_name": None,
        "scope_id": None, "scope_label": None, "platform": None, "last_active_at": None,
        "visibility": None, "status": "unavailable", "agent_status": "idle", "kind": "session",
        "selectable": False, "inactive_reason": "unavailable",
    }


def source_filter_session_entries(
    conn: Connection, session_ids: Iterable[str], *,
    authorization_context: AuthorizationContext | None = None,
) -> list[dict[str, Any]]:
    """Resolve a bounded saved list in its saved order; unavailable ids stay removable."""
    require_instance_role(authorization_context, "member")
    ids = list(dict.fromkeys(session_ids))
    found = {}
    query, _ = _settings_projection(conn)
    for offset in range(0, len(ids), 200):
        rows = conn.execute(query.where(
            sessions.c.id.in_(ids[offset:offset + 200]),
        )).mappings()
        found.update((row["id"], _entry(row)) for row in rows)
    return [found.get(session_id) or _unavailable(session_id) for session_id in ids]


def source_filter_session_eligible(conn: Connection, session_id: str) -> bool:
    """Controller-owned predicate, including member Turns; returns no Session metadata."""
    # Legacy name-only references can contain spaces/punctuation. Normalize with
    # the routing owner, then use its unique index; never scan the Agent catalog
    # on each Turn to emulate normalization in a join.
    row = conn.execute(select(sessions.c.agent_id, sessions.c.agent_name).where(sessions.c.id == session_id)).first()
    if row is None:
        return False
    name = _normalized_agent_name(row.agent_name) if not row.agent_id and row.agent_name else None
    query, reason = _projection(runtime=True, runtime_name=name)
    return conn.execute(query.with_only_columns(sessions.c.id).where(
        sessions.c.id == session_id, sessions.c.agent_id.is_(row.agent_id),
        sessions.c.agent_name.is_(row.agent_name), reason.is_(None),
    )).first() is not None


def list_source_filter_sessions(
    conn: Connection, *, q: str = "", include_background: bool = False, page: int = 1, limit: int = 50,
    authorization_context: AuthorizationContext | None = None,
) -> dict[str, Any]:
    """Browse active candidates; an explicit id search may find a background worker."""
    require_instance_role(authorization_context, "member")
    query, reason = _settings_projection(conn)
    q = q.strip()
    visibility = sessions.c.visibility == "foreground"
    if include_background:
        visibility = sessions.c.visibility.in_(("foreground", "background"))
    elif q:
        visibility = or_(visibility, and_(
            sessions.c.visibility == "background",
            sessions.c.id.ilike(f"{escape_sql_like(q)}%", escape="\\"),
        ))
    # Removed Bots retain their Session for reconnect, but cannot be rediscovered
    # by browsing/search. A previously selected id remains removable in settings.
    metadata, _ = _agent_metadata()
    bot = func.json_extract(metadata, "$.bot.handle")
    bot_sid = func.coalesce(func.nullif(func.json_extract(metadata, "$.bot.session_id"), ""), literal("ses_").concat(bot))
    bot_removed = func.json_extract(metadata, "$.bot.removed_at")
    query = query.where(
        sessions.c.status == "active", visibility,
        or_(
            func.coalesce(sessions.c.id != bot_sid, True),
            and_(bot_removed.is_(None), agents.c.archived_at.is_(None)),
        ),
    )
    if q:
        like = escape_sql_like(q)
        query = query.where(or_(
            func.source_filter_casefold(sessions.c.title).like(f"%{escape_sql_like(q.casefold())}%", escape="\\"),
            sessions.c.id.ilike(f"{like}%", escape="\\"),
        ))
    else:
        query = query.where(reason.is_(None))
    limit = min(max(limit, 1), 100)
    page = max(page, 1)
    rows = conn.execute(query.order_by(
        sessions.c.last_active_at.desc(), sessions.c.created_at.desc(), sessions.c.id.desc(),
    ).offset((page - 1) * limit).limit(limit + 1)).mappings().all()
    return {"sessions": [_entry(row) for row in rows[:limit]], "next_page": page + 1 if len(rows) > limit else None}
