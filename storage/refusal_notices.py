"""Room-bound quiet persistence for recovered refusal notices."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.engine import Connection

from storage import messages_service, rooms
from storage.models import agent_sessions, message_deliveries, messages

REFUSAL_NOTICE_EVENT = "refusal_notice"


@dataclass(frozen=True)
class NoticeDestination:
    """Where a recovered refusal notice stands: a Web room, or the active IM chat."""

    room_id: str
    platform: str
    scope_id: Optional[str]


def _has_im_origin(raw_metadata: Optional[str]) -> bool:
    if not raw_metadata:
        return False
    try:
        meta = json.loads(raw_metadata)
    except (TypeError, ValueError):
        return False
    if not isinstance(meta, dict):
        return False
    prov = meta.get("scheduled_provenance")
    spec = prov.get("platform_specific") if isinstance(prov, dict) else None
    return isinstance(spec, dict) and isinstance(spec.get("im_origin"), dict)


def _session_scope(conn: Connection, room_id: str) -> tuple[bool, Optional[str]]:
    row = conn.execute(
        select(agent_sessions.c.id, agent_sessions.c.scope_id)
        .where(agent_sessions.c.id == room_id)
        .limit(1)
    ).mappings().first()
    if row is None:
        return False, None
    return True, row["scope_id"]


def resolve_destination(
    conn: Connection,
    *,
    session_id: str,
    context_platform: Optional[str],
    context_scope_id: Optional[str] = None,
    context_thread_id: Optional[str] = None,
    context_delivery_id: Optional[str] = None,
    skipped_message_id: Optional[str],
    external: bool,
) -> Optional[NoticeDestination]:
    """Bind a recovered refusal notice to the room of ``skipped_message_id``.

    Fails closed (returns ``None``) rather than leaking into another room:

    * External sources (chat apps, mail, including admin) never notify the external
      room; they land only in the partner's Web main chat (``session_id``).
    * A skipped ``topic:`` input stays bound to its topic; a missing delivery or
      missing topic row never falls back to ``session_id`` (main chat).
    * A direct non-Web IM input is sent only when the active Turn's stripped
      context matches that input's exact platform, scope, and thread.
    """
    msg_row = None
    delivery = None
    if skipped_message_id:
        msg_row = conn.execute(
            select(
                messages.c.session_id,
                messages.c.platform,
                messages.c.scope_id,
                messages.c.parent_native_message_id,
                messages.c.metadata_json,
            )
            .where(messages.c.id == skipped_message_id)
            .limit(1)
        ).mappings().first()
        if msg_row is not None and msg_row["session_id"] != session_id:
            return None
        delivery = conn.execute(
            select(
                message_deliveries.c.id,
                message_deliveries.c.room_id,
                message_deliveries.c.dedupe_key,
            )
            .where(message_deliveries.c.message_id == skipped_message_id)
            .limit(1)
        ).mappings().first()

    is_external = external or (msg_row is not None and _has_im_origin(msg_row["metadata_json"]))
    if is_external:
        exists, scope_id = _session_scope(conn, session_id)
        return NoticeDestination(room_id=session_id, platform="avibe", scope_id=scope_id) if exists else None

    topic = rooms.topic_of(delivery) if delivery is not None else None
    if topic:
        # A retained room may outlive its partner. A stale delivery must not redirect
        # a topic notice to another person or even to this person's main chat.
        place = rooms.place(conn, topic)
        if place.topic is None or place.person != session_id:
            return None
        exists, scope_id = _session_scope(conn, place.room)
        return NoticeDestination(room_id=place.room, platform="avibe", scope_id=scope_id) if exists else None
    if (skipped_message_id or context_delivery_id or "").startswith(rooms.TOPIC_INPUT):
        return None

    if skipped_message_id and msg_row is None:
        return None

    input_platform = (
        str(msg_row["platform"])
        if msg_row is not None and msg_row["platform"]
        else (context_platform or "avibe")
    )
    if input_platform == "avibe":
        exists, scope_id = _session_scope(conn, session_id)
        return NoticeDestination(room_id=session_id, platform="avibe", scope_id=scope_id) if exists else None

    # Direct own IM chat: never send via a different platform, channel/DM scope, or thread on a joined Turn.
    if context_platform != input_platform:
        return None
    msg_scope = msg_row["scope_id"] if msg_row is not None else None
    if msg_scope is not None and context_scope_id != msg_scope:
        return None
    if msg_row is not None:
        msg_thread = msg_row["parent_native_message_id"] or ""
        if msg_thread != (context_thread_id or ""):
            return None
    return NoticeDestination(room_id=session_id, platform=input_platform, scope_id=msg_scope)


def record_web_notice(
    conn: Connection,
    *,
    destination: NoticeDestination,
    turn_id: str,
    response_id: str,
    skipped_message_id: Optional[str],
    text: str,
) -> Optional[dict[str, Any]]:
    """Persist one quiet ``notify`` row (read on insert, no push/unread, same readership).

    Idempotent on ``(platform, scope_id, native_message_id)`` via the partial unique
    index on ``messages``.
    """
    native_id = f"refusal-notice:{turn_id}:{response_id}"
    if destination.scope_id is not None:
        exists_where = (
            messages.c.platform == "avibe",
            messages.c.scope_id == destination.scope_id,
            messages.c.native_message_id == native_id,
        )
    else:
        exists_where = (
            messages.c.platform == "avibe",
            messages.c.scope_id.is_(None),
            messages.c.native_message_id == native_id,
        )
    if conn.execute(select(messages.c.id).where(*exists_where).limit(1)).scalar() is not None:
        return None
    metadata: dict[str, Any] = {
        "event": REFUSAL_NOTICE_EVENT,
        "turn_id": turn_id,
    }
    if skipped_message_id:
        metadata["skipped_message_id"] = rooms.shown_id(skipped_message_id)
    return messages_service.append(
        conn,
        scope_id=destination.scope_id,
        session_id=destination.room_id,
        platform="avibe",
        author="agent",
        source="agent",
        message_type="notify",
        text=text,
        native_message_id=native_id,
        read_on_insert=True,
        metadata=metadata,
    )
