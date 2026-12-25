"""Room authorization and at-most-once ownership for a Bot's IM send."""

from __future__ import annotations

from contextlib import nullcontext
import hashlib
import json
import re
import time
import uuid

from sqlalchemy import case, func, or_, select
from sqlalchemy.engine import Connection, Engine

from config.v2_settings import make_thread_native_id
from core.agent_core.tools.base import CallInstance
from core.bots import bot_handle_for_session_id
from core.im_input import _NATIVE_ID
from core.input_source import IM_PLATFORMS, ROOM_PLATFORMS
from core.scheduled_tasks_models import ParsedSessionKey, parse_session_key
from modules.im import MessageContext
from storage.agent_session_rows import reserve_write_lock, visible_bot_session_agent_id
from storage.message_deliveries import execution_delivery_payload, native_dedupe_key
from storage.models import message_deliveries, messages, scope_settings, scopes
from storage.rooms_setting import topics_enabled
from storage.settings_service import make_scope_id, room_handles


class Refused(Exception):
    pass


def parse_room(room: str) -> ParsedSessionKey:
    if not isinstance(room, str):
        raise Refused("invalid_room")
    try:
        key = parse_session_key(room)
    except ValueError:
        raise Refused("invalid_room") from None
    if (key.to_key() != room or key.platform not in ROOM_PLATFORMS - {"feishu"}
            or (key.platform == "avibe" and (key.is_dm or key.thread_id))
            or (key.platform == "avibe" and key.scope_id.startswith("top_")
                and not re.fullmatch(r"top_[0-7][0-9A-HJKMNP-TV-Z]{25}", key.scope_id))
            or not _NATIVE_ID.fullmatch(key.scope_id) or (key.thread_id and not _NATIVE_ID.fullmatch(key.thread_id))
            or (key.platform == "wechat" and not key.is_dm)
            or (key.thread_id and key.is_dm and key.platform not in {"slack", "lark"})
            or (key.thread_id and key.platform == "telegram" and not re.fullmatch(r"[1-9][0-9]*", key.thread_id))):
        raise Refused("invalid_room")
    return key


def _witness(conn: Connection, room: ParsedSessionKey, message_id: str | None, *, channel: str | None = None) -> dict | None:
    """One indexed SL identity, or the first in the exact room's prefix range.

    Lark addresses a reply by message alone. Never let an arbitrary message id
    redirect an otherwise authorized send. Body text isn't evidence.
    """
    platform = room.platform
    native = native_dedupe_key(platform, message_id or "x", scope_id=room.to_key())
    key = native_dedupe_key("avibe", native)
    column = message_deliveries.c.dedupe_key
    query = select(message_deliveries)
    if message_id:
        query = query.where(column == key)
    else:
        # Replace the final ':' with its ASCII successor for the exclusive upper bound.
        query = query.where(column >= key[:-1], column < key[:-2] + ";").order_by(column)
    row = conn.execute(query.limit(1)).mappings().first()
    if not row:
        return None
    payload = execution_delivery_payload(conn, dict(row))
    if payload.get("author") != "harness":
        return None
    metadata = payload.get("metadata") or {}
    # Accepted batch members point at one Message. Match the full address and
    # message id on one stored origin, never across different batch members.
    first = (metadata.get("scheduled_provenance") or {}).get("platform_specific")
    for source in (first, *(metadata.get("merged_harness_sources") or [])):
        origin = source.get("im_origin") if isinstance(source, dict) else None
        if not isinstance(origin, dict) or origin.get("room") != room.to_key():
            continue
        if message_id is not None and origin.get("message_id") != message_id:
            continue
        if room.is_dm and (origin.get("platform") != platform or origin.get("sender_id") != room.scope_id
                           or (channel is not None and origin.get("channel_id") != channel)):
            raise Refused("not_bound")
        return origin
    return None


def _last_dm_channel(conn: Connection, room: ParsedSessionKey) -> str | None:
    # Read by user scope and exact native identity, never by scanning Session history.
    metadata = conn.scalar(select(scopes.c.metadata_json).where(scopes.c.id == room.session_scope))
    last = json.loads(metadata or "{}").get("last_bot_dm")
    if not isinstance(last, dict) or not last.get("message_id"):
        return None
    source = parse_room(last.get("room"))
    if source.session_scope != room.session_scope:
        return None
    origin = _witness(conn, source, last["message_id"])
    return origin.get("channel_id") if origin else None


# Probe only the room settings ranges of the scope_id primary key, never Session history.
_ROOM_KEYS = (
    *(make_scope_id(platform, "user", "*") for platform in sorted(IM_PLATFORMS - {"feishu"})),
    *(make_scope_id(platform, "channel", "*") for platform in sorted(IM_PLATFORMS - {"feishu", "wechat"})),
    make_scope_id("telegram", "thread", "*"),
)


def _bound_rooms(handles):
    row = scope_settings.c
    settings = case((func.json_valid(row.settings_json), row.settings_json))
    handle = func.json_extract(settings, "$.routing.bot_handle")
    return select(row.scope_id, handle).where(
        or_(*(row.scope_id.op("GLOB")(key) for key in _ROOM_KEYS)),
        row.enabled == 1,
        or_(row.agent_name.is_(None), row.agent_name == ""),
        handle.in_(handles),
    )


def bound_room_counts(conn: Connection, handles: list[str]) -> dict[str, dict[str, int]]:
    """Count explicit settings, including those retained after a Bot is removed."""
    if not handles:
        return {}
    result = {handle: {"groups": 0, "direct": 0} for handle in handles}
    for scope_id, handle in conn.execute(_bound_rooms(handles)):
        result[handle]["direct" if scope_id.split("::", 2)[1] == "user" else "groups"] += 1
    return result


def has_bound_room(engine: Engine, session_id: str) -> bool:
    """Turn-start offer only. Transport readiness and exact send authorization stay live."""
    handle = bot_handle_for_session_id(session_id)
    if not handle:
        return False
    with engine.connect() as conn:
        if not visible_bot_session_agent_id(conn, session_id):
            return False
        from storage import topic_list_setting
        if topics_enabled(conn) or topic_list_setting.enabled(conn):
            return True  # A first topic may steer this Turn. The offer is not authority to send.
        return conn.scalar(_bound_rooms([handle]).limit(1)) is not None


def room_message_id(seq: int = 0) -> str:
    # Sortable across both directions. The sequence is only a lookup hint, not a witness.
    return f"rmsg_{time.time_ns():019d}_{seq}_{uuid.uuid4().hex}"


def destination(engine: Engine, session_id: str, room: ParsedSessionKey, reply_to: str | None,
                *, transaction: Connection | None = None) -> MessageContext:
    """Read through to the persisted route, including General (even if the suffix was omitted)."""
    platform = room.platform
    thread = room.thread_id
    ids = [room.session_scope]
    if platform == "telegram" and not room.is_dm:
        ids.insert(0, make_scope_id(platform, "thread", make_thread_native_id(room.scope_id, thread or "1")))
    with (nullcontext(transaction) if transaction is not None else engine.connect()) as conn:
        topic = platform == "avibe" and room.scope_id.startswith("top_")
        if topic:
            if not topics_enabled(conn):
                raise Refused("topics_disabled")
        elif platform == "avibe":
            raise Refused("rooms_disabled")
        handle = bot_handle_for_session_id(session_id)
        if not handle or not visible_bot_session_agent_id(conn, session_id):
            raise Refused("bot_unavailable")
        rows = {r.scope_id: r for r in conn.execute(select(scope_settings).where(scope_settings.c.scope_id.in_(ids)))}
        row = next((rows[i] for i in ids if i in rows), None)
        if not row or not row.enabled or row.agent_name:
            raise Refused("not_bound")
        settings = json.loads(row.settings_json)
        if room_handles(row.scope_id, settings) != [handle]:
            raise Refused("not_bound")
        if topic:
            from core.topics import check_topic_destination

            check_topic_destination(conn, room.scope_id, handle, reply_to)
        channel = settings.get("dm_chat_id") if room.is_dm else room.scope_id
        # WeChat QR pairing stores no separate chat id: the DM channel is the user.
        if room.is_dm and channel in (None, ""):
            channel = room.scope_id if platform == "wechat" else _last_dm_channel(conn, room)
        if not isinstance(channel, str) or not _NATIVE_ID.fullmatch(channel):
            raise Refused("not_bound")
        if room.is_dm and platform in {"telegram", "wechat"} and channel != room.scope_id:
            raise Refused("not_bound")
        if platform in {"slack", "lark"} and thread and not _witness(conn, room, None, channel=channel):
            raise Refused("unknown_thread")
        if platform in {"slack", "lark", "telegram"} and reply_to and not _witness(conn, room, reply_to, channel=channel):
            raise Refused("unknown_reply_to")
        if platform == "telegram":
            # Telegram addresses General by omitting message_thread_id.
            if thread == "1":
                thread = None
    return MessageContext(user_id=room.scope_id if room.is_dm else "", channel_id=channel, platform=platform,
                          thread_id=thread, platform_specific={"is_dm": room.is_dm, "exact_room": True})


def _claim_path(call: CallInstance) -> str:
    return "$.im_send_" + hashlib.sha256(call.tool_call_id.encode()).hexdigest()


def _public_receipt(saved: str) -> dict:
    receipt = json.loads(saved)
    receipt.pop('display_text', None)  # Room projection only, never echo the body in the tool result.
    receipt.pop('silent_envelope', None)
    return receipt


def recorded_send(engine: Engine, call: CallInstance) -> dict | None:
    """Read only: a restart after adapter completion must not discard delivery evidence."""
    with engine.connect() as conn:
        saved = conn.scalar(select(func.json_extract(messages.c.metadata_json, _claim_path(call))).where(
            messages.c.id == call.response_id, messages.c.session_id == call.session_id,
            messages.c.context_seq == call.response_seq, messages.c.author == "agent",
        ))
    return _public_receipt(saved) if saved else None


def claim(engine: Engine, call: CallInstance, receipt: dict | None = None, *, reply_to: str | None = None,
          room_envelope: tuple[str, dict[str, str]] | None = None, room_text: str = "") -> dict | None:
    """Reserve before I/O. A crash leaves 'uncertain', never permission to repeat.

    Provider ids can repeat across responses. Keep the claim on the committed
    response itself, not a synthetic Web result or a separate global ledger.
    """
    path = _claim_path(call)
    meta = messages.c.metadata_json
    owner = (messages.c.id == call.response_id, messages.c.session_id == call.session_id,
             messages.c.context_seq == call.response_seq, messages.c.author == "agent")
    previous = func.json_extract(meta, path)
    topic_message = partner_change = prepared = None
    from storage.agent_session_rows import is_partner_topic
    if room_text and receipt and receipt.get('ok') and receipt['room'].startswith('avibe::channel::'):
        if is_partner_topic(parse_room(receipt['room']).scope_id):
            from core.workbench_media import prepare_reply_media

            prepared = prepare_reply_media(room_text)
    with engine.begin() as conn:
        room_send = receipt and receipt.get('ok') and receipt['room'].startswith('avibe::channel::')
        evidence = receipt or {'ok': False, 'code': 'uncertain'}
        topic_id = None
        if room_send or room_envelope:
            # The receipt IS the send (or silent close). Serialize it with route changes.
            reserve_write_lock(conn)
            room = parse_room(receipt['room'])
            if room.platform == 'avibe' and (room.scope_id.startswith('top_') or is_partner_topic(room.scope_id)):
                topic_id = room.scope_id
                # A repeated completion must return the original id, not mint
                # a second receipt with no matching room message.
                saved = conn.scalar(select(previous).where(*owner))
                if saved and json.loads(saved).get('ok'):
                    return _public_receipt(saved)
            if not is_partner_topic(topic_id):
                destination(engine, call.session_id, room, reply_to, transaction=conn)
            elif room_envelope:
                raise Refused('unsupported')
            if not room_envelope or room_envelope[0]:
                receipt['message_id'] = room_message_id(call.response_seq)
            if room_envelope:
                evidence = {**receipt, 'display_text': room_envelope[0]}
        value = json.dumps(evidence)
        write = messages.update().where(*owner).values(metadata_json=func.json_set(func.coalesce(meta, "{}"), path, value))
        if receipt is None:
            write = write.where(previous.is_(None))
        if conn.execute(write).rowcount == 1:
            if is_partner_topic(topic_id):
                from core import partner_topics
                partner_change = partner_topics.reply(conn, call, topic_id, receipt, room_text, reply_to, prepared=prepared)
            elif topic_id and receipt.get('message_id'):
                from core.topics import record_bot_reply

                topic_message = record_bot_reply(
                    conn, topic_id, receipt, receipt_key=f'{call.response_id}:{path}',
                    text=room_envelope[0] if room_envelope else room_text, reply_to=reply_to,
                )
            if room_envelope:
                from core.message_mirror import persist_room_envelope

                observation = persist_room_envelope(conn, call, *room_envelope, receipt.get('message_id'))
                if observation is not None:
                    # One model response can contain several independent reply calls.
                    value = json.dumps({**evidence, 'silent_envelope': observation})
                    conn.execute(messages.update().where(*owner).values(metadata_json=func.json_set(meta, path, value)))
        else:
            saved = conn.scalar(select(previous).where(*owner))
            return _public_receipt(saved) if saved else {"ok": False, "code": "bot_unavailable"}
    if partner_change:
        partner_topics.publish(engine, partner_change)
    if topic_message:
        from core.inbox_events import bus
        from core.topics import publish_topic_message

        publish_topic_message(bus, topic_id, topic_message)
    return None
