"""Empty topics created immediately on `+`: private to their creator, reusable, and silently discarded if left untouched."""
from __future__ import annotations

from collections.abc import Collection
from datetime import datetime, timezone
import json
import secrets
from threading import Lock
from typing import Any
from weakref import WeakKeyDictionary, WeakSet

from sqlalchemy import case, delete, func, or_, select, update
from sqlalchemy.engine import Connection, Engine

from storage.agent_session_rows import normalize_workdir, reserve_write_lock
from storage.delivery_states import DELIVERY_STATE_MATRIX
from storage.models import (
    agent_events,
    agent_messages,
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
    state_meta,
)

OPENED_EMPTY_BY_KEY = "opened_empty_by"
OPENED_EMPTY_TOKEN_KEY = "opened_empty_token"
_CANDIDATES_KEY_PREFIX = "empty_topic.candidates:"
_PRIVATE_KEY_PREFIX = "empty_topic.private:"
_MAX_CANDIDATES = 50
_UNSET: Any = object()
_private_ids: WeakKeyDictionary[Engine, set[str]] = WeakKeyDictionary()
_primed_engines: WeakSet[Engine] = WeakSet()
_private_lock = Lock()


def _record_private_index(conn: Connection, session_id: str, owner: str, now_iso: str) -> None:
    key = f"{_PRIVATE_KEY_PREFIX}{session_id}"
    payload = json.dumps(owner, ensure_ascii=False)
    conn.exec_driver_sql(
        "INSERT INTO state_meta(key, value_json, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at",
        (key, payload, now_iso),
    )


def forget_private_index(conn: Connection, session_id: str) -> None:
    """Remove ``session_id`` from the covering-indexed ``state_meta`` private-empty index."""
    if not session_id:
        return
    conn.execute(delete(state_meta).where(state_meta.c.key == f"{_PRIVATE_KEY_PREFIX}{session_id}"))


def subscribe(engine: Engine) -> None:
    """Prime the in-process private-empty session set once per engine via covering PK range scan on ``state_meta``."""
    with _private_lock:
        if engine in _primed_engines:
            return
    with engine.connect() as conn:
        rows = conn.exec_driver_sql(
            "SELECT substr(key, 21) FROM state_meta "
            "WHERE key >= 'empty_topic.private:' AND key < 'empty_topic.private;'"
        ).scalars().all()
    primed = {str(sid) for sid in rows if sid}
    with _private_lock:
        _private_ids.setdefault(engine, set()).update(primed)
        _primed_engines.add(engine)


def note_private(conn: Connection, session_id: str) -> None:
    """Record a private empty session id in-process so local-owner SSE passthrough stays I/O-free."""
    if not session_id:
        return
    with _private_lock:
        _private_ids.setdefault(conn.engine, set()).add(session_id)


def note_public_committed(engine: Engine, session_id: str) -> None:
    """Drop a session id from the in-process private-empty set ONLY after commit is observed."""
    if not session_id:
        return
    with _private_lock:
        known = _private_ids.get(engine)
        if known is not None:
            known.discard(session_id)


def may_be_private(engine: Engine | None, session_id: Any) -> bool:
    """Zero-I/O check for local-owner SSE passthrough; fails closed until ``subscribe(engine)`` runs."""
    if engine is None or not isinstance(session_id, str) or not session_id:
        return True
    with _private_lock:
        if engine not in _primed_engines:
            return True
        known = _private_ids.get(engine)
        return bool(known and session_id in known)
_NON_TERMINAL_DELIVERY_STATES = tuple(
    state for state, policy in DELIVERY_STATE_MATRIX.items() if policy.ordering != "terminal"
)


def creator_key(context: Any) -> str:
    """Canonical per-person identity matching SSE/notification filtering."""
    if context is not None and getattr(context, "is_remote", False) and getattr(context, "subject", None):
        return f"remote:{context.subject}"
    return "local"


def new_empty_token() -> str:
    """Per-open generation token rotated on reuse so an older leave-discard cannot delete a reused topic."""
    return secrets.token_hex(8)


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


def opened_empty_token(metadata: dict[str, Any] | str | None) -> str | None:
    value = _parse_metadata(metadata).get(OPENED_EMPTY_TOKEN_KEY)
    return value if isinstance(value, str) and value else None


def stamp_opened_empty(metadata: dict[str, Any], context: Any) -> dict[str, Any]:
    """Stamp server-owned creator + fresh token onto metadata in place."""
    metadata[OPENED_EMPTY_BY_KEY] = creator_key(context)
    metadata[OPENED_EMPTY_TOKEN_KEY] = new_empty_token()
    return metadata


def strip_client_markers(metadata: dict[str, Any]) -> dict[str, Any]:
    """Remove server-owned empty markers from any client-supplied metadata dict."""
    metadata.pop(OPENED_EMPTY_BY_KEY, None)
    metadata.pop(OPENED_EMPTY_TOKEN_KEY, None)
    return metadata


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
    """True only when no words, drafts, files, settings, turns, pages, mail, or runs exist for ``session_id``."""
    row = conn.execute(
        select(
            agent_sessions.c.status,
            agent_sessions.c.visibility,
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
    if conn.scalar(select(1).where(state_meta.c.key == 'archive.live:' + session_id)):
        return False

    for table in (
        messages,
        agent_events,
        session_turns,
        session_envelopes,
        show_pages,
        media_object_references,
        agent_runs,
        run_definitions,
    ):
        if conn.scalar(select(1).select_from(table).where(table.c.session_id == session_id).limit(1)) is not None:
            return False

    # Check deliveries strictly via indexed lookups (never scan message_deliveries under the write lock):
    # 1. Ordinary chats key deliveries directly by session_id (ix_message_deliveries_session_state).
    if conn.scalar(
        select(1).select_from(message_deliveries).where(message_deliveries.c.session_id == session_id).limit(1)
    ) is not None:
        return False
    # 2. Partner topics route deliveries through the partner's Bot Session with room_id=topic; insertion
    #    already clears opened_empty_by via mark_non_empty(), and checking live non-terminal states on
    #    the partner's Bot Session stays bounded by ix_message_deliveries_session_state(session_id, state).
    if row.visibility == "topic":
        from storage import rooms

        partner_sid = rooms.person_of(conn, session_id, gone=True)
        if partner_sid and conn.scalar(
            select(1)
            .select_from(message_deliveries)
            .where(
                message_deliveries.c.session_id == partner_sid,
                message_deliveries.c.state.in_(_NON_TERMINAL_DELIVERY_STATES),
                message_deliveries.c.room_id == session_id,
            )
            .limit(1)
        ) is not None:
            return False

    # Protect deferred Agent mailbox messages (--when later) via two indexed lookups (ix_agent_messages_out / _in).
    if conn.scalar(
        select(1).select_from(agent_messages).where(agent_messages.c.sender_session_id == session_id).limit(1)
    ) is not None:
        return False
    if conn.scalar(
        select(1).select_from(agent_messages).where(agent_messages.c.receiver_session_id == session_id).limit(1)
    ) is not None:
        return False

    if _has_restore_points(conn, session_id) or _has_draft_quote(conn, session_id, row.composer_draft_updated_at):
        return False
    return True


def _candidates_key(owner: str) -> str:
    return f"{_CANDIDATES_KEY_PREFIX}{owner}"


def _read_candidates(conn: Connection, owner: str) -> list[dict[str, Any]]:
    """O(1) PK lookup of this creator's recently opened empty topics in ``state_meta``."""
    raw = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == _candidates_key(owner)))
    if not raw or not isinstance(raw, str):
        return []
    try:
        loaded = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return [item for item in loaded if isinstance(item, dict) and isinstance(item.get("id"), str)] if isinstance(loaded, list) else []


def _write_candidates(conn: Connection, owner: str, items: list[dict[str, Any]], now_iso: str) -> None:
    key = _candidates_key(owner)
    trimmed = items[:_MAX_CANDIDATES]
    if not trimmed:
        conn.execute(delete(state_meta).where(state_meta.c.key == key))
        return
    encoded = json.dumps(trimmed, ensure_ascii=False, separators=(",", ":"))
    conn.exec_driver_sql(
        "INSERT INTO state_meta(key, value_json, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at",
        (key, encoded, now_iso),
    )


def forget_candidate(conn: Connection, owner: str, session_id: str, now_iso: str | None = None) -> None:
    items = _read_candidates(conn, owner)
    if not items:
        return
    remaining = [item for item in items if item.get("id") != session_id]
    if len(remaining) == len(items):
        return
    _write_candidates(conn, owner, remaining, now_iso or datetime.now(timezone.utc).isoformat())


def record_opened_empty(
    conn: Connection,
    context: Any,
    session: dict[str, Any],
    *,
    partner_agent_id: str | None = None,
    now_iso: str | None = None,
) -> None:
    """Index a freshly created empty topic in ``state_meta`` so ``find_reusable`` stays O(1)."""
    sid = session.get("id")
    if not isinstance(sid, str) or not sid:
        return
    owner = opened_empty_by(session.get("metadata")) or creator_key(context)
    now = now_iso or datetime.now(timezone.utc).isoformat()
    meta = _parse_metadata(session.get("metadata"))
    resolved_partner = partner_agent_id if partner_agent_id is not None else meta.get("partner_agent_id")
    entry = {
        "id": sid,
        "scope_id": session.get("scope_id"),
        "visibility": "topic" if resolved_partner else "foreground",
        "partner_agent_id": resolved_partner if isinstance(resolved_partner, str) and resolved_partner else None,
        "agent_id": session.get("agent_id"),
        "agent_name": session.get("agent_name"),
        "agent_backend": session.get("agent_backend") or None,
    }
    items = [item for item in _read_candidates(conn, owner) if item.get("id") != sid]
    items.insert(0, entry)
    _write_candidates(conn, owner, items, now)
    _record_private_index(conn, sid, owner, now)
    note_private(conn, sid)


def find_reusable(
    conn: Connection,
    context: Any,
    *,
    scope_id: str | None,
    partner_agent_id: str | None,
    agent_id: str | None = None,
    agent_name: str | None = None,
    agent_backend: str | None = None,
    expected_agent_variant: Any = _UNSET,
    expected_model: Any = _UNSET,
    expected_reasoning_effort: Any = _UNSET,
    expected_workdir: str | None = None,
    exclude_ids: Collection[str] = (),
    now_iso: str | None = None,
) -> str | None:
    """Return, bump, and rotate token on an abandoned empty topic for the same person and place.

    Bounded to a single ``state_meta`` primary-key lookup per creator plus PK verification on
    matching candidates — never scans ``agent_sessions`` or sorts active history under the write lock.
    """
    if now_iso is None:
        now_iso = datetime.now(timezone.utc).isoformat()
    c = agent_sessions.c
    owner = creator_key(context)
    visibility = "topic" if partner_agent_id else "foreground"
    expected_backend = agent_backend or None
    expected_wd = normalize_workdir(expected_workdir) if expected_workdir is not None else None
    excluded = set(exclude_ids)
    items = _read_candidates(conn, owner)
    if not items:
        return None

    retained: list[dict[str, Any]] = []
    chosen_sid: str | None = None
    chosen_entry: dict[str, Any] | None = None
    dirty = False

    for entry in items:
        sid = entry["id"]
        if chosen_sid is not None or sid in excluded:
            retained.append(entry)
            continue
        if (
            entry.get("visibility") != visibility
            or entry.get("scope_id") != scope_id
            or (
                entry.get("partner_agent_id") != partner_agent_id
                if partner_agent_id is not None
                else (
                    entry.get("agent_id") != agent_id
                    or entry.get("agent_name") != agent_name
                    or (entry.get("agent_backend") or None) != expected_backend
                )
            )
        ):
            retained.append(entry)
            continue

        row = conn.execute(
            select(
                c.scope_id,
                c.visibility,
                c.agent_id,
                c.agent_name,
                c.agent_backend,
                c.agent_variant,
                c.model,
                c.reasoning_effort,
                c.workdir,
                c.metadata_json,
            ).where(c.id == sid)
        ).first()
        if row is None or row.visibility != visibility or row.scope_id != scope_id:
            dirty = True
            continue
        meta = dict(_parse_metadata(row.metadata_json))
        if meta.get(OPENED_EMPTY_BY_KEY) != owner:
            dirty = True
            continue
        if partner_agent_id is not None:
            if meta.get("partner_agent_id") != partner_agent_id:
                dirty = True
                continue
        elif (
            row.agent_id != agent_id
            or row.agent_name != agent_name
            or (row.agent_backend or None) != expected_backend
            or (
                expected_agent_variant is not _UNSET
                and (row.agent_variant or None) != (expected_agent_variant or None)
            )
            or (
                expected_model is not _UNSET
                and (row.model or None) != (expected_model or None)
            )
            or (
                expected_reasoning_effort is not _UNSET
                and (row.reasoning_effort or None) != (expected_reasoning_effort or None)
            )
            or (expected_wd is not None and normalize_workdir(row.workdir) != expected_wd)
        ):
            dirty = True
            continue
        if not is_strictly_empty(conn, sid):
            dirty = True
            continue

        meta[OPENED_EMPTY_TOKEN_KEY] = new_empty_token()
        conn.execute(
            update(agent_sessions)
            .where(c.id == sid)
            .values(
                updated_at=now_iso,
                last_active_at=now_iso,
                metadata_json=json.dumps(meta, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            )
        )
        chosen_sid = sid
        chosen_entry = entry
        dirty = True

    if chosen_entry is not None:
        retained.insert(0, chosen_entry)
    if dirty:
        _write_candidates(conn, owner, retained, now_iso)
    return chosen_sid


def mark_non_empty(conn: Connection, session_id: str) -> bool:
    """Clear ``opened_empty_by`` / token once content or an explicit setting lands. Returns True on first transition."""
    c = agent_sessions.c
    raw = conn.scalar(select(c.metadata_json).where(c.id == session_id))
    owner = opened_empty_by(raw)
    if owner is None:
        return False
    meta = dict(_parse_metadata(raw))
    meta.pop(OPENED_EMPTY_BY_KEY, None)
    meta.pop(OPENED_EMPTY_TOKEN_KEY, None)
    conn.execute(
        update(agent_sessions)
        .where(c.id == session_id)
        .values(metadata_json=json.dumps(meta, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    )
    forget_candidate(conn, owner, session_id)
    forget_private_index(conn, session_id)
    return True


def discard_if_empty(
    conn: Connection,
    context: Any,
    session_id: str,
    *,
    token: str | None = None,
) -> tuple[bool, str | None, str | None]:
    """Delete an untouched empty topic if it still belongs to ``context`` and remains strictly empty.

    Runs under SQLite's writer lock so any concurrent message, reuse, or edit commits first and wins.
    When ``token`` is provided, it must match ``metadata.opened_empty_token`` so an older leave timer
    cannot delete a topic just reused by a newer `+` tap.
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
    if token is not None and opened_empty_token(row.metadata_json) != token:
        return False, None, None
    if not is_strictly_empty(conn, session_id):
        forget_candidate(conn, owner, session_id)
        return False, None, None
    for table in (session_status, session_cache_state, session_who_lines):
        conn.execute(delete(table).where(table.c.session_id == session_id))
    conn.execute(delete(agent_sessions).where(c.id == session_id))
    forget_candidate(conn, owner, session_id)
    forget_private_index(conn, session_id)
    return True, row.scope_id, owner
