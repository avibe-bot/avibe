"""Transaction-only return engine. The controller owns authorization and the release gate."""
from __future__ import annotations

import json

from sqlalchemy.engine import Connection, Engine

from core.agent_core.harness.projection import context_view, open_tool_calls
from storage import agent_events_service, agent_transcript, message_revisions, messages_service, restore_points, rooms
from storage.context_boundary import Boundary
from storage.context_versions import PointError, capture, decode, settled
from storage.models import session_cache_state, session_digests


def _point(conn: Connection, sid: str, pid: str):
    return next((p for p in restore_points.points(conn, sid) if p["id"] == pid), None)


def _before(target: dict) -> dict:
    # Capture the name, not a live reference. Keep nested automatic names
    # shallow: the next level needs only the immediate target and its time.
    return {"target": {key: target[key] for key in ("kind", "label", "created_at")},
            "target_params": target.get("label_params", {}).get("target")}


def activate(conn, session, seq, version_id, document, view):
    """Publish an already staged version inside the caller's fenced transaction."""
    sid = session["id"]
    agent_transcript.discard_checkpoint_work(conn, sid)
    event = agent_events_service.append(
        conn, session_id=sid, scope_id=None, platform="avibe", event_type="context_return", visibility="context",
        agent_name=session["agent_name"], backend="vibey", source="user", context_seq=seq,
        content={"version": 1, "version_id": version_id},
    )
    # Acquire before eviction: the target itself may be the oldest auto.
    link = agent_transcript.fork_link(conn, sid)
    restore_points.pin(conn, sid, Boundary(sid, seq, event["id"], version_id), source=link[0] if link else sid)
    metadata = json.loads(session["metadata_json"] or "{}")
    if "rewrite" in document or "context_edited" in metadata:
        metadata.pop("context_edited", None)
        if "rewrite" in document:
            metadata["context_edited"] = True
        conn.exec_driver_sql("UPDATE agent_sessions SET metadata_json=? WHERE id=?", (json.dumps(metadata), sid))
    conn.execute(session_cache_state.delete().where(session_cache_state.c.session_id == sid))
    from storage.session_digest import invalidate
    invalidate(conn, sid)
    from storage.room_journal import invalidate_history
    invalidate_history(conn, sid)
    for room in (sid, *rooms.topics_of(conn, sid)):
        message_revisions.clear_head(conn, room)
    conn.execute(session_digests.delete().where(session_digests.c.session_id == sid))
    if view.compaction is not None:
        agent_transcript._record_digest(conn, sid, view.compaction.row_id, event["created_at"], view.compaction.payload)


def topics_said_in(conn: Connection, sid: str, point_at: str) -> list[str]:
    """The partner's topics with words after the point, which a return to it makes the partner forget."""
    point = messages_service.canonical_message_timestamp(point_at)
    return [topic for topic in rooms.topics_of(conn, sid) if conn.exec_driver_sql(
        "SELECT 1 FROM messages WHERE session_id=? AND type IN ('user','result','output') "
        "AND coalesce(delivered_at,created_at)>? LIMIT 1", (topic, point)).first()]


def _tell_topics(conn: Connection, sid: str, point_at: str, notice) -> list[tuple[str, dict]]:
    """The main chat hides what was said after the point. A topic keeps it, so it says that the partner forgot it.

    A line stands while it is true: it comes and goes with the memory the point holds. ``away`` keeps when it was gone.
    """
    events = []
    point, now = map(messages_service.canonical_message_timestamp, (point_at, messages_service._utc_now_iso()))
    for topic in rooms.topics_of(conn, sid):
        rows = conn.exec_driver_sql(
            "SELECT id,type,created_at,metadata_json FROM messages WHERE session_id=? AND type IN ('notify','topic_removed') "
            "ORDER BY created_at", (topic,)).all()
        for mid, kind, drawn, raw in rows:
            facts = json.loads(raw or "{}")
            if facts.get("event") not in messages_service.ROOM_LINE_EVENTS:
                continue
            away = facts.setdefault("away", [])
            stands = drawn < point and not any(gone < point <= (back or point) for gone, back in away)
            if stands == (kind == "notify"):
                continue
            if stands:
                away[-1][1] = now
            else:
                events.append(("message.updated", {**messages_service.get_message(conn, mid, session_id=topic), "removed": True}))
                away.append([now, None])
            conn.exec_driver_sql("UPDATE messages SET type=?,metadata_json=?,updated_at=? WHERE id=?",
                                 ("notify" if stands else "topic_removed", json.dumps(facts), now, mid))
            if stands:
                events.append(("message.new", messages_service.get_message(conn, mid, session_id=topic)))
    for topic in topics_said_in(conn, sid, point_at):
        events.append(("message.new", agent_transcript._divider(
            conn, topic, notice(conn, point_at) if notice else "", event="context_returned", point_at=point_at)))
    return events


def switch(engine: Engine, sid: str, point_id: str, *, save_present: bool, notice=None) -> dict:
    """Run off-loop, under controller admission and the adapter's writer lock."""
    if not point_id or not isinstance(point_id, str) or type(save_present) is not bool:
        raise PointError("invalid_payload")
    with engine.connect() as conn:
        conn.exec_driver_sql("BEGIN")
        restore_points.target(conn, sid, writable=True)
        target = _point(conn, sid, point_id)
        if target is None:
            raise PointError("not_found")
        version_id = target["version_id"]
        body = conn.exec_driver_sql("SELECT body FROM context_versions WHERE id=?", (version_id,)).scalar_one()
        document, entries = decode(version_id, body)
        view = context_view(entries)
        if open_tool_calls(entries):
            raise PointError("unavailable")
        present = capture(conn, sid) if save_present else None
        head = present or settled(conn, sid)[0]
        if view.context_seq > head.head:
            raise PointError("unavailable")

    with engine.begin() as conn:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        session = restore_points.check_head(conn, sid, head)
        if _point(conn, sid, point_id) != target:
            raise PointError("stale_head")
        saved = None
        needs_save = present is not None and not any(present.matches(p["version_id"]) for p in restore_points.points(conn, sid))
        seq = head.head + 1
        activate(conn, session, seq, version_id, document, view)
        if needs_save:
            saved = restore_points.insert_point(conn, sid, present, kind="auto_before_return", label=None,
                                                label_params=_before(target))
        topic_events = _tell_topics(conn, sid, target["created_at"], notice)
        points = restore_points.points(conn, sid)
        for point in points:
            point["current"] = point["version_id"] == version_id
        return {"point_id": point_id, "saved_point_id": saved, "context_seq": seq, "points": points,
                "present_is_point": any(p["current"] for p in points), "busy_reason": None, "topic_events": topic_events}
