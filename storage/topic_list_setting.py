"""Reversible root placement migration and audit records for retired topic-list switch."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import uuid
from threading import Lock

from sqlalchemy import select
from sqlalchemy.engine import Connection, Engine

from storage import agent_events_service, project_access_service as access
from storage.agent_session_rows import reserve_write_lock
from storage.models import agent_sessions

KEY = "experimental.topic-list"
# Topics are always ON for every instance and role, together with
# speaking-by-send for every Vibey partner. We keep the state_meta key stamped
# ``{"enabled": true, "migrated_always_on": true, ...}`` so older versions and
# ``storage/message_revisions.py`` continue reading ``generation`` / ``since``.
_writer = Lock()


def settings(conn: Connection) -> dict:
    return decode(conn.exec_driver_sql("SELECT value_json FROM state_meta WHERE key=?", (KEY,)).scalar())


def decode(raw: str | None) -> dict:
    try:
        data = json.loads(raw) if raw else {}
    except (ValueError, TypeError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def record_move(conn: Connection, sid: str, old: str | None, new: str | None,
                actor: str, subject: str | None = None) -> None:
    # scope_id deliberately null: deleting a Project must not cascade the
    # audit trail. No context_seq, and not on the audit retention allowlist.
    agent_events_service.append(
        conn, scope_id=None, session_id=sid, platform="avibe", event_type="topic_moved",
        visibility="audit", source=actor.split(":", 1)[0], content={
            "previous_project_id": access.project_id_from_scope_id(old),
            "project_id": access.project_id_from_scope_id(new), "actor": actor, "subject": subject,
        },
    )


def _restore_returned(conn: Connection, *, returned: list, now: str) -> None:
    from storage import topic_list, workbench_sessions_service as sessions

    # The retired switch kept a short list of root chats it had returned to a
    # Project. The mark on the Session, cleared by any intervening move, is
    # authoritative. Check both before moving back to root.
    c = agent_sessions.c
    rows = conn.execute(select(c.id, c.scope_id, c.metadata_json).where(
        c.id.in_(returned), *topic_list._eligible(conn),
    )).all()
    safe = {}
    for sid, scope, raw in rows:
        metadata = sessions._load_metadata(raw)
        mark = metadata.get("topic_root")
        if not isinstance(mark, dict) or mark.get("id") != sid:
            continue
        pid = mark.get("project_id")
        if not isinstance(pid, str) or not pid:
            continue
        if pid not in safe:
            safe[pid] = access.is_active_project(conn, pid)
        if not safe[pid] or scope != access.project_scope_id(pid) or mark.get("returned") is not True:
            continue
        mark.pop("returned")
        metadata.pop("legacy_scope_key", None)
        conn.execute(agent_sessions.update().where(c.id == sid).values(
            scope_id=None, metadata_json=json.dumps(metadata), updated_at=now,
        ))
        record_move(conn, sid, scope, None, "switch")


def _migrate_always_on_in_tx(conn: Connection) -> dict:
    data = settings(conn)
    if data.get("migrated_always_on") is True and data.get("enabled") is True and not data.get("returned"):
        return data
    now = datetime.now(timezone.utc).isoformat()
    if data.get("enabled") is not True:
        # Never revive a Bot reply head across a previously disabled interval, nor a word from before it.
        data["generation"], data["since"] = uuid.uuid4().hex, now
    returned = data.pop("returned", [])
    if isinstance(returned, list) and returned:
        _restore_returned(conn, returned=returned, now=now)
    data["enabled"] = True
    data["migrated_always_on"] = True
    conn.exec_driver_sql(
        "INSERT INTO state_meta(key,value_json,updated_at) VALUES (?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at",
        (KEY, json.dumps(data), now),
    )
    return data


def ensure_migrated(engine: Engine) -> dict:
    """Idempotent one-time startup migration: restores returned root chats and stamps always-on state.

    Fast-paths with a single read-only query once migrated; safe and re-entrant if interrupted mid-flight.
    """
    with engine.connect() as conn:
        current = settings(conn)
    if current.get("migrated_always_on") is True and current.get("enabled") is True and not current.get("returned"):
        return current
    with _writer:
        with engine.begin() as conn:
            reserve_write_lock(conn)
            return _migrate_always_on_in_tx(conn)
