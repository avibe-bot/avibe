"""Atomic topic-list switch, reversible root placement and its audit records."""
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
# Step 1a retired the toggle: Topics are always ON for every instance and role,
# together with speaking-by-send for every Vibey partner. We keep the state_meta
# key stamped ``{"enabled": true, "migrated_always_on": true, ...}`` so rolling
# back to an older version continues reading ``enabled: true`` cleanly.
_writer = Lock()


class InvalidSetting(ValueError):
    pass


def events_enabled(engine: Engine) -> bool:
    return True


def subscribe(engine: Engine) -> None:
    from storage import empty_topic

    empty_topic.subscribe(engine)


def settings(conn: Connection) -> dict:
    return decode(conn.exec_driver_sql("SELECT value_json FROM state_meta WHERE key=?", (KEY,)).scalar())


def decode(raw: str | None) -> dict:
    try:
        data = json.loads(raw) if raw else {}
    except (ValueError, TypeError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def enabled(conn: Connection) -> bool:
    return True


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


def _relocate(conn, *, turning_on, returned, binding, now):
    from storage import topic_list, workbench_sessions_service as sessions

    # The switch keeps a short list of what it put back. The mark on the
    # Session, cleared by any intervening move, is authoritative. Check both
    # before moving; never infer a return path from a matching folder or fork.
    c = agent_sessions.c
    candidates = c.id.in_(returned) if turning_on else c.scope_id.is_(None)
    rows = conn.execute(select(c.id, c.scope_id, c.metadata_json, c.session_anchor).where(
        candidates, *topic_list._eligible(conn),
    )).all()
    moved = []
    safe = {}
    for sid, scope, raw, anchor in rows:
        metadata = sessions._load_metadata(raw)
        mark = metadata.get("topic_root")
        if not isinstance(mark, dict) or mark.get("id") != sid:
            continue
        pid = mark.get("project_id")
        if not isinstance(pid, str) or not pid:
            continue
        if pid not in safe:
            safe[pid] = access.is_active_project(conn, pid) and (turning_on or not topic_list.shared(conn, pid, binding))
        if not safe[pid]:
            continue
        if turning_on:
            if scope != access.project_scope_id(pid) or mark.get("returned") is not True:
                continue
            mark.pop("returned")
            destination = None
        else:
            destination = access.project_scope_id(pid)
            # Check each slot under the writer lock, not just the initial
            # snapshot: another returning chat may have claimed it this turn.
            if conn.exec_driver_sql(
                "SELECT 1 FROM agent_sessions WHERE scope_id=? AND session_anchor=?", (destination, anchor),
            ).first():
                continue
            mark["returned"] = True
            moved.append(sid)
        metadata.pop("legacy_scope_key", None)
        conn.execute(agent_sessions.update().where(c.id == sid).values(
            scope_id=destination, metadata_json=json.dumps(metadata), updated_at=now,
        ))
        record_move(conn, sid, scope, destination, "switch")
    return moved


def _migrate_always_on_in_tx(conn: Connection, *, binding=None) -> dict:
    data = settings(conn)
    if data.get("migrated_always_on") is True and data.get("enabled") is True and not data.get("returned"):
        return data
    now = datetime.now(timezone.utc).isoformat()
    if data.get("enabled") is not True:
        # Never revive a Bot reply head across a previously disabled interval, nor a word from before it.
        data["generation"], data["since"] = uuid.uuid4().hex, now
    elif not data.get("generation") or not data.get("since"):
        data.setdefault("generation", uuid.uuid4().hex)
        data.setdefault("since", now)
    returned = data.pop("returned", [])
    if isinstance(returned, list) and returned:
        _relocate(conn, turning_on=True, returned=returned, binding=binding, now=now)
    data["enabled"] = True
    data["migrated_always_on"] = True
    conn.exec_driver_sql(
        "INSERT INTO state_meta(key,value_json,updated_at) VALUES (?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at",
        (KEY, json.dumps(data), now),
    )
    return data


def ensure_migrated(engine: Engine, *, binding=None) -> dict:
    """Idempotent one-time startup migration: restores returned root chats and stamps always-on state.

    Fast-paths with a single read-only query once migrated; safe and re-entrant if interrupted mid-flight.
    """
    with engine.connect() as conn:
        current = settings(conn)
    if current.get("migrated_always_on") is True and current.get("enabled") is True and not current.get("returned"):
        return current
    with _writer:
        if binding is None:
            from vibe.network_position import position_snapshot

            binding = position_snapshot()
        with engine.begin() as conn:
            reserve_write_lock(conn)
            return _migrate_always_on_in_tx(conn, binding=binding)


def apply(engine: Engine, patch: dict) -> dict:
    if not isinstance(patch, dict) or set(patch) != {"enabled"} or type(patch["enabled"]) is not bool:
        raise InvalidSetting("invalid_payload")
    if not patch["enabled"]:
        raise InvalidSetting("retired")
    ensure_migrated(engine)
    return {"enabled": True}


def update_settings(conn: Connection, patch: dict, *, binding=None) -> dict:
    if not isinstance(patch, dict) or set(patch) != {"enabled"} or type(patch["enabled"]) is not bool:
        raise InvalidSetting("invalid_payload")
    if not patch["enabled"]:
        raise InvalidSetting("retired")
    _migrate_always_on_in_tx(conn, binding=binding)
    return {"enabled": True}
