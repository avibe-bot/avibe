"""Optional restore-point namespace in vibe.sqlite. Never required by a Turn or schema readiness."""
from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.engine import Connection, Engine

from storage import agent_transcript, carry_projection
from storage.context_boundary import SETTING_KEY as _KEY, Boundary, latest
from storage.context_versions import Head, PointError, Version, check_idle, display_head
from storage.models import agent_sessions, state_meta

logger = logging.getLogger(__name__)
MAX_POINTS = 20
MAX_BYTES = 300_000_000
# Reserve room for a label even when versions deduplicate. Renames never require eviction.
LABEL_BYTES = 1024
_BATCH = 64
_AUTO = ("auto_before_edit", "auto_before_return")


def enabled(conn: Connection) -> bool:
    return conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == _KEY)) == "true"


def set_enabled(conn: Connection, value: bool) -> None:
    if not isinstance(value, bool):
        raise PointError("invalid_payload")
    conn.exec_driver_sql(
        "INSERT INTO state_meta(key,value_json,updated_at) VALUES (?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
        (_KEY, "true" if value else "false", datetime.now(timezone.utc).isoformat()),
    )


def target(conn: Connection, sid: str, *, writable: bool = False):
    from storage.agent_session_rows import TOPIC_NOT_RUNNABLE, is_partner_topic

    if is_partner_topic(sid):
        raise PointError(TOPIC_NOT_RUNNABLE)
    if not enabled(conn):
        raise PointError("feature_off")
    session = conn.execute(select(agent_sessions).where(agent_sessions.c.id == sid)).mappings().first()
    if not session:
        raise PointError("not_found")
    if session["agent_backend"] != "vibey":
        raise PointError("not_vibey")
    if writable and session["status"] != "active":
        raise PointError("archived")
    return session


_LIST = (
    "SELECT p.id,p.label,p.created_at,p.kind,p.version_id,v.tokens,length(v.body) AS bytes "
    "FROM restore_points p LEFT JOIN context_versions v ON v.id=p.version_id "
    "WHERE p.session_id=? ORDER BY p.created_at DESC,p.id DESC LIMIT ?"
)


def points(conn: Connection, sid: str) -> list[dict]:
    rows = conn.exec_driver_sql(_LIST, (sid, MAX_POINTS)).mappings().all()
    if any(row["bytes"] is None for row in rows):
        raise PointError("unavailable")
    result = []
    for row in rows:
        item = dict(row)
        if item["label"].startswith("\n"):
            # A leading LF is impossible in a custom label. Defaults are
            # descriptors, never localized at write time or live point links.
            item["label_params"] = json.loads(item["label"][1:])
            item["label"] = None
        result.append(item)
    return result


def _charge(conn: Connection, delta: int) -> int:
    return conn.exec_driver_sql(
        "UPDATE restore_point_budget SET used=max(0,used+?) WHERE id=1 RETURNING used", (delta,),
    ).scalar_one()


def _collect(conn: Connection, version_id: str) -> None:
    if not conn.exec_driver_sql(
        "SELECT 1 FROM restore_points WHERE version_id=? UNION ALL "
        "SELECT 1 FROM context_roots WHERE version_id=? LIMIT 1", (version_id, version_id),
    ).first():
        size = conn.exec_driver_sql(
            "DELETE FROM context_versions WHERE id=? RETURNING length(body)", (version_id,),
        ).scalar()
        if size is not None:
            _charge(conn, -size)


def remove(conn: Connection, sid: str, point_id: str) -> None:
    version_id = conn.exec_driver_sql(
        "DELETE FROM restore_points WHERE session_id=? AND id=? RETURNING version_id", (sid, point_id),
    ).scalar()
    if version_id is None:
        raise PointError("not_found")
    _charge(conn, -LABEL_BYTES)
    _collect(conn, version_id)


def checked_label(label: object) -> str:
    if (not isinstance(label, str) or not label.strip() or len(label) > 160
            or any(ord(char) < 32 or ord(char) == 127 for char in label)):
        raise PointError("invalid_payload")
    return label.strip()


def rename(conn: Connection, sid: str, point_id: str, label: str) -> None:
    label = checked_label(label)
    if not conn.exec_driver_sql(
        "UPDATE restore_points SET label=? WHERE session_id=? AND id=?", (label, sid, point_id),
    ).rowcount:
        raise PointError("not_found")


_OLDEST = "SELECT created_at,id,session_id FROM restore_points WHERE kind=? AND id!=? ORDER BY created_at,id LIMIT 1"


def check_head(conn: Connection, sid: str, version: Head):
    session = target(conn, sid, writable=True)
    check_idle(conn, sid)
    if (agent_transcript._next_context_seq(conn, sid) - 1 != version.head or display_head(conn, sid) != version.display_head or
            carry_projection.read_projection(conn, agent_transcript._ancestry(conn, sid)).identity != version.carry):
        raise PointError("stale_head")
    return session


def save(conn: Connection, sid: str, version: Version, *, kind: str, label: str | None) -> str:
    """Caller holds BEGIN IMMEDIATE. Roll back the entire operation on refusal."""
    check_head(conn, sid, version)
    return insert_point(conn, sid, version, kind=kind, label=label)


def stage(conn: Connection, version: Version) -> int:
    """Store and charge once. Caller must root the version and enforce the budget via insert_point."""
    if len(version.body) + LABEL_BYTES > MAX_BYTES:
        raise PointError("limit")
    conn.exec_driver_sql("INSERT OR IGNORE INTO restore_point_budget VALUES (1,0,'','')")
    inserted = conn.exec_driver_sql(
        "INSERT INTO context_versions(id,body,tokens) VALUES (?,?,?) ON CONFLICT(id) DO NOTHING",
        (version.id, version.body, version.tokens),
    ).rowcount
    return _charge(conn, inserted * len(version.body))


def insert_point(conn: Connection, sid: str, version: Version, *, kind: str, label: str | None,
                 label_params: dict | None = None) -> str:
    """Insert inside a transaction that already checked the head, before any switch."""
    label = checked_label(label) if label is not None else "\n" + json.dumps(label_params or {}, ensure_ascii=False)
    if len(label.encode()) > LABEL_BYTES:
        raise PointError("limit")
    if kind not in ("manual", *_AUTO):
        raise PointError("invalid_payload")
    existing = points(conn, sid)
    if len(existing) >= MAX_POINTS:
        oldest = next((p for p in reversed(existing) if p["kind"] in _AUTO), None)
        if oldest is None:
            raise PointError("limit")
        remove(conn, sid, oldest["id"])

    stage(conn, version)
    pid = uuid.uuid4().hex
    conn.exec_driver_sql(
        "INSERT INTO restore_points(id,session_id,version_id,kind,label,created_at) VALUES (?,?,?,?,?,?)",
        (pid, sid, version.id, kind, label, datetime.now(timezone.utc).isoformat()),
    )
    used = _charge(conn, LABEL_BYTES)
    # Two indexed seeks per eviction; never sort the instance's history. If this
    # would monopolize the writer, refuse without committing any eviction.
    for _ in range(_BATCH):
        if used <= MAX_BYTES:
            return pid
        heads = [conn.exec_driver_sql(_OLDEST, (k, pid)).first() for k in _AUTO]
        candidate = min((row for row in heads if row), default=None)
        if not candidate:
            break
        remove(conn, candidate.session_id, candidate.id)
        used = conn.exec_driver_sql("SELECT used FROM restore_point_budget WHERE id=1").scalar_one()
    if used > MAX_BYTES:
        raise PointError("limit")
    return pid


def pin(conn: Connection, sid: str, boundary: Boundary, *, source: str) -> None:
    old = conn.exec_driver_sql("SELECT version_id FROM context_roots WHERE session_id=?", (sid,)).scalar()
    conn.exec_driver_sql(
        "INSERT INTO context_roots(session_id,version_id,event_id,source_id) VALUES (?,?,?,?) "
        "ON CONFLICT(session_id) DO UPDATE SET version_id=excluded.version_id,event_id=excluded.event_id,"
        "source_id=excluded.source_id", (sid, boundary.version_id, boundary.event_id, source),
    )
    if old and old != boundary.version_id:
        _collect(conn, old)


def pin_fork(conn: Connection, sid: str, source: str) -> None:
    boundary = latest(conn, agent_transcript._ancestry(conn, sid))
    if boundary:
        pin(conn, sid, boundary, source=source)


def _unpin(conn: Connection, sid: str) -> None:
    old = conn.exec_driver_sql("DELETE FROM context_roots WHERE session_id=? RETURNING version_id", (sid,)).scalar()
    if old:
        _collect(conn, old)


def release_session(conn: Connection, sid: str) -> None:
    # Explicit hard deletion must release even previously saved, now disabled points.
    if conn.scalar(select(state_meta.c.key).where(state_meta.c.key == _KEY)) is None:
        return
    try:
        with conn.begin_nested():
            _unpin(conn, sid)
            conn.exec_driver_sql("DELETE FROM context_display_heads WHERE session_id=?", (sid,))
            for pid in conn.exec_driver_sql("SELECT id FROM restore_points WHERE session_id=?", (sid,)).scalars().all():
                remove(conn, sid, pid)
    except Exception:
        logger.warning("Restore point cleanup deferred")


_ROOT_PAGE = (
    "SELECT r.session_id,s.id FROM context_roots r LEFT JOIN agent_sessions s ON s.id=r.session_id "
    "WHERE r.session_id>? ORDER BY r.session_id LIMIT ?"
)
_LABEL_PAGE = (
    "SELECT p.id,p.session_id,s.id FROM restore_points p LEFT JOIN agent_sessions s ON s.id=p.session_id "
    "WHERE p.id>? ORDER BY p.id LIMIT ?"
)


def maintain(engine: Engine) -> None:
    """A disabled store still owns previously saved data. Sweep only unreachable roots."""
    with engine.begin() as conn:
        if conn.scalar(select(state_meta.c.key).where(state_meta.c.key == _KEY)) is None:
            return
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        budget = conn.exec_driver_sql("SELECT cursor,point_cursor FROM restore_point_budget WHERE id=1").first()
        if budget is None:
            return
        cursor_key = "restore_points.root_cursor"
        cursor = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == cursor_key))
        roots = conn.exec_driver_sql(_ROOT_PAGE, (json.loads(cursor) if cursor else "", _BATCH)).all()
        for sid, owner in roots:
            if owner is None:
                _unpin(conn, sid)
        if roots or cursor:
            conn.exec_driver_sql(
                "INSERT INTO state_meta(key,value_json,updated_at) VALUES (?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at",
                (cursor_key, json.dumps(roots[-1][0] if roots else ""), datetime.now(timezone.utc).isoformat()),
            )
        labels = conn.exec_driver_sql(_LABEL_PAGE, (budget.point_cursor, _BATCH)).all()
        for pid, sid, owner in labels:
            if owner is None:
                remove(conn, sid, pid)
        ids = conn.exec_driver_sql("SELECT id FROM context_versions WHERE id>? ORDER BY id LIMIT ?",
                                   (budget.cursor, _BATCH)).scalars().all()
        for vid in ids:
            _collect(conn, vid)
        conn.exec_driver_sql("UPDATE restore_point_budget SET cursor=?,point_cursor=? WHERE id=1",
                             (ids[-1] if ids else "", labels[-1][0] if labels else ""))
