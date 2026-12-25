"""Direct-owner operations of the older ``experimental.topics`` store, for its HTTP API."""

from __future__ import annotations

from sqlalchemy.engine import Engine

from core.im_reply import Refused
from core.topics import TopicStore, publish_topic_message
from storage.rooms_setting import topics_enabled
from vibe.authorization import InstanceAuthorizationError, current_invocation_authority, instance_owner_context, require_room_owner


def _unavailable(engine: Engine) -> str | None:
    with engine.connect() as conn:
        if not topics_enabled(conn):
            return "topics_disabled"
        # A Web process can be newer than the controller that owns migrations.
        count = conn.exec_driver_sql(
            "SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN ('topics','topic_messages')"
        ).scalar_one()
        if count != 2:
            return "topics_unavailable"
    return None


def _number(value, code: str) -> int:
    if type(value) is int:
        return value
    if isinstance(value, str) and len(value) <= 19 and value.isascii() and value.isdecimal():
        return int(value)
    raise Refused(code)


def topic_request(engine: Engine, context, action: str, *, topic_id: str = "", data: object, publisher) -> dict:
    require_room_owner(context)
    reason = _unavailable(engine)
    if action == "capability":
        return {"topics_available": False, "reason": reason} if reason else {"topics_available": True}
    if reason:
        raise Refused(reason)
    if not isinstance(data, dict):
        raise Refused("invalid_request")
    store = TopicStore(engine)
    if action in ("list", "show"):
        limit = _number(data.get("limit", 50), "invalid_limit")
        if action == "list" and data.keys() <= {"state", "bot", "cursor", "limit"}:
            return store.list_topics(state=data.get("state", "open"), bot=data.get("bot"),
                                     cursor=data.get("cursor"), limit=limit)
        if action == "show" and data.keys() <= {"before", "after", "limit"}:
            bounds = {k: _number(v, "invalid_cursor") for k, v in data.items() if k != "limit"}
            return store.read_messages(topic_id, limit=limit, **bounds)
    if action == "read" and data.keys() == {"seq"}:
        return {"topic": store.mark_read(topic_id, data["seq"])}
    if action == "update" and data and data.keys() <= {"title", "state"}:
        for field in data:
            if data[field] is None:
                raise Refused(f"invalid_{field}")
        return {"topic": store.update_topic(topic_id, **data)}
    if action == "new" and data.keys() == {"bot", "text"}:
        result = store.create_topic(data["bot"], data["text"])
        topic_id = result["topic"]["id"]
    elif action == "send" and data.keys() == {"text"}:
        result = store.post_owner_message(topic_id, data["text"])
    else:
        raise Refused("invalid_request")
    publish_topic_message(publisher, topic_id, result["message"])
    return result


def retired_send(result: dict, topic_id: str) -> dict:
    return {"code": "bot_unavailable", "saved": True, "message_id": result["message"]["id"],
            "topic_id": result["topic"]["id"] if "topic" in result else topic_id}
