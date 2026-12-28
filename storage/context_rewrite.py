"""Editor opt-in and consistent, non-publishing context reads. No write path to a Session."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.engine import Connection

from core.agent_core.harness.projection import context_view, open_tool_calls
from storage import agent_transcript, carry_projection, context_boundary, restore_points
from storage.agent_runtime_transcript import read_runtime
from storage.context_versions import Head, PointError, display_head

_KEY = "experimental.context_rewrite.enabled"


def enabled(conn: Connection) -> bool:
    return conn.exec_driver_sql("SELECT value_json FROM state_meta WHERE key=?", (_KEY,)).scalar() == "true"


def set_enabled(conn: Connection, value: bool) -> None:
    if type(value) is not bool:
        raise PointError("invalid_payload")
    conn.exec_driver_sql(
        "INSERT INTO state_meta(key,value_json,updated_at) VALUES (?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at",
        (_KEY, "true" if value else "false", datetime.now(timezone.utc).isoformat()),
    )


def head(conn: Connection, sid: str) -> Head:
    from storage.agent_session_rows import TOPIC_NOT_RUNNABLE, is_partner_topic

    if is_partner_topic(sid):
        raise PointError(TOPIC_NOT_RUNNABLE)
    if not enabled(conn):
        raise PointError("feature_off")
    target = conn.exec_driver_sql("SELECT agent_backend,status FROM agent_sessions WHERE id=?", (sid,)).first()
    if not target:
        raise PointError("not_found")
    if target.agent_backend != "vibey":
        raise PointError("not_vibey")
    if target.status != "active":
        raise PointError("archived")
    carry = carry_projection.read_projection(conn, agent_transcript._ancestry(conn, sid))
    return Head(agent_transcript._next_context_seq(conn, sid) - 1, carry.identity, display_head(conn, sid))


def read(conn: Connection, sid: str, expected: Head):
    if head(conn, sid) != expected:
        raise PointError("stale_head")
    runtime, _ = read_runtime(conn, sid)
    if open_tool_calls(runtime.entries):
        raise PointError("busy")
    boundary = context_boundary.latest(conn, agent_transcript._ancestry(conn, sid))
    return context_view(runtime.entries, originals=True), boundary.version_id if boundary else None, restore_points.enabled(conn)
