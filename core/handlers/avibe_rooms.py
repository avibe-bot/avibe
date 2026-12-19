"""Owner edge for card rooms. Only a committed Delivery crosses the controller socket."""

import json
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.engine import Connection, Engine

from core.agent_input import im_name
from core.bots import bot_handle_for_session_id
from core.im_input import _NATIVE_ID, admit_room_input
from core.im_reply import Refused, room_message_id
from core.message_output import DEFAULT_RESULT_MAX_CHARS
from storage import message_deliveries as deliveries
from storage.agent_session_rows import reserve_write_lock, visible_bot_session_agent_id
from storage.models import messages, scope_settings
from storage.rooms_setting import live_room_glob, rooms_enabled
from storage.settings_service import SETTINGS_VERSION, make_scope_id, room_handles, upsert_scope
from vibe.authorization import InstanceAuthorizationError, require_instance_role

_OPEN_ROOM_LIMIT = 200


def _capability(conn: Connection, session_id: str) -> dict:
    handle = bot_handle_for_session_id(session_id)
    if not handle:
        reason = "not_a_bot_session"
    elif not rooms_enabled(conn):
        reason = "rooms_disabled"
    elif not visible_bot_session_agent_id(conn, session_id):
        reason = "bot_unavailable"
    else:
        return {"room_available": True, "bot": handle}
    return {"room_available": False, "reason": reason}


def _card(conn: Connection, room_id: str) -> str:
    session_id, _, message_id = room_id.partition(".")
    if not _NATIVE_ID.fullmatch(room_id) or not session_id or not message_id:
        raise Refused("invalid_room")
    if not bot_handle_for_session_id(session_id):
        raise Refused("not_a_bot_session")
    if not conn.scalar(select(messages.c.id).where(messages.c.id == message_id, messages.c.session_id == session_id)):
        raise Refused("invalid_room")
    return session_id


def room_request(engine: Engine, user_context: Any, action: str, *, room_id: str = "", params: dict,
                 body: Any = None, display_name: str | None = None) -> dict:
    """No ambient authority, including when invoked outside an HTTP request."""
    if user_context is None:
        raise InstanceAuthorizationError("owner")
    require_instance_role(user_context, "owner")
    with engine.begin() as conn:
        if action in {"post", "close"}:
            reserve_write_lock(conn)
        if action == "capability":
            return _capability(conn, params.get("session_id", ""))
        if action == "summary":
            from core.room_thread import summary
            return summary(conn)
        session_id = _card(conn, room_id)
        room = make_scope_id("avibe", "channel", room_id)
        closed = make_scope_id("avibe", "closed", room_id)
        key = scope_settings.c.scope_id
        row = conn.execute(select(scope_settings).where(key.in_((room, closed)))).one_or_none()
        now = deliveries.turn_now_iso()
        if action == "close":
            if not row:
                raise Refused("not_bound")
            # Move only the binding out of the live range. Never delete a scope with history.
            if row.scope_id == room:
                upsert_scope(conn, "avibe", "closed", room_id, now=now)
                conn.execute(scope_settings.update().where(key == room).values(scope_id=closed, enabled=0, updated_at=now))
            return {"room": room, "enabled": False}
        capability = _capability(conn, session_id)
        if row and (row.scope_id != room or not row.enabled or row.agent_name or
                    room_handles(room, json.loads(row.settings_json)) != [bot_handle_for_session_id(session_id)]):
            capability = {"room_available": False, "reason": "not_bound"}
        if action == "messages":
            from core.room_thread import thread
            return {**capability, "room": room, **thread(conn, room, session_id, params)}
        if action != "post":
            raise Refused("invalid_room")
        if not capability["room_available"]:
            raise Refused(capability["reason"])
        if not isinstance(body, dict) or body.keys() - {"text", "bot", "role"}:
            raise Refused("invalid_message")
        handle = capability["bot"]
        if body.get("bot", handle) != handle:
            raise Refused("bot_mismatch")
        text = body.get("text")
        if (not isinstance(text, str) or not text.strip() or len(text) > DEFAULT_RESULT_MAX_CHARS
                or any(0xD800 <= ord(ch) <= 0xDFFF for ch in text)):
            raise Refused("invalid_message")
        if not row:
            live = select(key).where(key.op("GLOB")(live_room_glob(session_id)))
            if conn.scalar(live.offset(_OPEN_ROOM_LIMIT - 1).limit(1)):
                raise Refused("room_limit")
            upsert_scope(conn, "avibe", "channel", room_id, now=now)
            conn.execute(scope_settings.insert().values(
                scope_id=room, enabled=1, settings_version=SETTINGS_VERSION, created_at=now, updated_at=now,
                settings_json=json.dumps({"routing": {"bot_handles": [handle]}})))
        else:
            conn.execute(scope_settings.update().where(key == room).values(updated_at=now))
        message_id = room_message_id()
        # Include the last persisted response: its reply tool may run after this admission.
        m = messages.c
        floor = conn.scalar(select(func.max(m.context_seq)).where(m.session_id == session_id, m.context_seq.is_not(None)))
        origin = {"platform": "avibe", "room": room, "channel_id": room_id, "message_id": message_id,
                  "context_floor": floor or 0,
                  "sender_id": "owner", "sender_name": im_name(display_name) or "Owner", "role": "admin",
                  "is_reply": False, "body_chars": len(text)}
        native_id = deliveries.native_dedupe_key("avibe", message_id, scope_id=room)
        delivery = admit_room_input(conn, session_id, origin, native_id, text, deliveries.new_delivery_id()).delivery
        return {"room": room, "message_id": message_id,
                "dispatch": {"session_id": session_id, "user_message_id": delivery["id"]}}
