"""Direct-owner topic operations shared by Web and the controller's named CLI requests."""

from __future__ import annotations

import logging

from sqlalchemy.engine import Engine

from core.im_reply import Refused
from core.topics import TopicStore, publish_topic_message
from storage.rooms_setting import topics_enabled
from vibe.authorization import InstanceAuthorizationError, current_invocation_authority, instance_owner_context, require_room_owner

logger = logging.getLogger(__name__)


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


def topic_operation(args, invocation):
    """Already on the controller: wake the committed reservation on its loop, not via self-IPC."""
    from core.caller_context import caller_context_from_env
    from core.handlers.im_delivery import deliver_bot_input
    from core.inbox_events import bus
    from storage.db import get_cached_sqlite_engine
    from storage.message_deliveries import get_delivery

    def error(code):
        return {"schema_version": 1, "ok": False, "kind": "error", "code": code}

    if caller_context_from_env(invocation.caller_env) is not None:
        return error("owner_only")
    verb = action = args.topic_command
    data = {k: v for k, v in vars(args).items() if v is not None and k not in {"command", "topic_command", "json", "id"}}
    if verb in ("archive", "unarchive", "rename"):
        action = "update"
        if verb != "rename":
            data = {"state": "archived" if verb == "archive" else "open"}
    context = current_invocation_authority() or instance_owner_context()
    # Do not run CLI state initialization/migration to probe an optional feature.
    engine = get_cached_sqlite_engine()
    try:
        result = topic_request(engine, context, action, topic_id=getattr(args, "id", ""), data=data, publisher=bus)
    except InstanceAuthorizationError as exc:
        return error(exc.code)
    except Refused as exc:
        return error(str(exc))
    payload = {"schema_version": 1, "ok": True, "kind": f"topic.{verb}", **result}
    if dispatch := result.get("dispatch"):
        with engine.connect() as conn:
            delivery = get_delivery(conn, dispatch["user_message_id"])

        async def wake():
            try:
                outcome = await deliver_bot_input(invocation.stores.session_turns, delivery)
            except Exception:
                # Admission committed. Recovery, not a retry of the command, owns it now.
                logger.warning("Topic delivery pending controller recovery", exc_info=True)
            else:
                if outcome.state == "retired":
                    return {**error("bot_unavailable"), **retired_send(result, getattr(args, "id", ""))}
            return payload

        return wake
    return payload
