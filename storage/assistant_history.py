"""Presentation of configured assistants. Nothing here selects an Agent or changes a route."""

from collections.abc import Mapping
import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.engine import Connection

from storage import configured_assistants as registry
from storage.models import agent_sessions


SESSION_NAME = "_avibe_assistant_binding"


def assistant_route(row: Mapping[str, Any]) -> str | None:
    # Named Agents retain their own identity, even if they use a configured backend.
    # An IM placeholder can have the resolved Agent id/name before its native backend binds.
    identity = row.get("agent_id") or row.get("agent_name") or row.get("agent_backend")
    if not registry.configured_id(identity):
        return None
    if row.get("agent_name") not in (None, "", identity):
        return None
    if row.get("agent_backend") not in (None, "", "default", "unknown", identity):
        return None
    return identity


def saved_label(metadata, session_id, route):
    saved = metadata.get(SESSION_NAME) if isinstance(metadata, Mapping) else None
    if isinstance(saved, dict) and saved.get("session") == session_id and saved.get("id") == route:
        name = saved.get("name")
        return name if isinstance(name, str) and name.strip() else None
    return None


def binding_names(conn, rows):
    ids = {
        route
        for row in rows
        for route in (assistant_route(row), row.get("agent_backend"))
        if registry.configured_id(route)
    }
    return registry.display_names(conn, ids) if ids else {}


def remember_binding(conn: Connection, session_id: str) -> None:
    """Read the winner *after* its guarded write, under the same write lock."""
    c = agent_sessions.c
    row = (
        conn.execute(select(c.agent_id, c.agent_name, c.agent_backend, c.metadata_json).where(c.id == session_id))
        .mappings()
        .one()
    )
    route = row["agent_backend"] if registry.configured_id(row["agent_backend"]) else assistant_route(row)
    try:
        metadata = json.loads(row["metadata_json"] or "{}")
    except (TypeError, ValueError):
        return
    if not isinstance(metadata, dict):
        return
    if route and saved_label(metadata, session_id, route):
        return  # An idempotent native bind after a rename is not a new selection.
    name = registry.display_names(conn, {route}).get(route) if route else None
    if name:
        metadata[SESSION_NAME] = {"session": session_id, "id": route, "name": name}
    elif SESSION_NAME in metadata:
        del metadata[SESSION_NAME]
    else:
        return
    conn.execute(agent_sessions.update().where(c.id == session_id).values(metadata_json=json.dumps(metadata)))


def session_label(row, metadata, names):
    route = assistant_route(row)
    if not route:
        fields = {"agent_display_name": row.get("agent_name")}
        backend = row.get("agent_backend")
        if registry.configured_id(backend):
            fields["backend_display_name"] = names.get(backend) or saved_label(metadata, row["id"], backend)
            if backend not in names:
                fields["backend_display_state"] = "removed"
        return fields
    name = names.get(route) or saved_label(metadata, row["id"], route)
    return {"agent_display_name": name, **({"agent_display_state": "removed"} if route not in names else {})}


def mirror_author(conn, agent_id, name, backend):
    """Stable author_id identifies a snapshot; author_name is its display copy only."""
    route = assistant_route({"agent_id": agent_id, "agent_name": name, "agent_backend": backend})
    if route:
        from storage.agent_session_rows import reserve_write_lock

        reserve_write_lock(conn)
        return route, registry.display_names(conn, {route}).get(route)
    return None, name


def present_message_authors(conn, rows):
    # Old mirror rows have only the routing name. Never treat it as a historical label,
    # nor infer an author from today's Session or caller-provided message metadata.
    authors = [
        (row, row.get("author_id") or row.get("author_name"))
        for row in rows
        if row.get("author") == "agent" and row.get("source") == "agent"
    ]
    ids = {route for _, route in authors if registry.configured_id(route)}
    if ids:
        names = registry.display_names(conn, ids)
        for row, route in authors:
            if route in ids:
                saved = row.get("author_name") if row.get("author_id") == route else None
                row["author_name"] = names.get(route) or saved
                if route not in names:
                    row["author_display_state"] = "removed"
    return rows
