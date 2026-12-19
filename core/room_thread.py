"""Bounded card projection. A tool result, a final answer, or an attempted send isn't a receipt."""

from datetime import datetime, timezone
import json
import math
from statistics import median

from sqlalchemy import case, func, select
from sqlalchemy.engine import Connection

from core.agent_core.tools.base import CallInstance
from core.bots import bot_session_id
from core.im_reply import Refused, _claim_path
from storage import message_deliveries as deliveries
from storage.models import message_deliveries, messages, scope_settings, session_turns
from storage.payload_blobs import hydrate_tool_result
from storage.settings_service import room_handles


_INBOUND = 200
_CONTEXT = 1000


def _question_member(payload, room, mid):
    # A batch shares one Message. Only nonempty bodies contribute a separator.
    meta, text = payload["metadata"], payload["text"]
    spec = (deliveries.scheduled_delivery_provenance(payload) or {}).get("platform_specific", {})
    ids = meta.get("merged_delivery_ids", [payload["id"]])
    sources = meta.get("merged_harness_sources", [spec])
    if payload["author"] != "harness" or not spec or len(ids) != len(sources) or payload["id"] not in ids:
        return None
    origins = [source.get("im_origin") or {} for source in sources]
    sizes = [origin.get("body_chars") for origin in origins]
    if not all(type(n) is int and n >= 0 for n in sizes) or sum(n + 1 for n in sizes if n) != len(text) + 1:
        return None
    index = ids.index(payload["id"])
    origin = origins[index]
    if origin.get("room") == room and origin.get("message_id") == mid:
        start = sum(n + 1 for n in sizes[:index] if n)
        return {"id": mid, "direction": "in", "sender": origin["sender_name"],
                "text": text[start:start + sizes[index]], "state": "delivered"}


def _questions(conn, session_id, room):
    native = deliveries.native_dedupe_key("avibe", "x", scope_id=room)
    key = deliveries.native_dedupe_key("avibe", native)
    d = message_deliveries.c
    rows = conn.execute(select(message_deliveries, session_turns.c.state.label("turn_state"))
                        .outerjoin(session_turns, session_turns.c.id == d.turn_id)
                        .where(d.dedupe_key >= key[:-1], d.dedupe_key < key[:-2] + ";")
                        .order_by(d.dedupe_key.desc()).limit(_INBOUND + 1)).mappings().all()
    items, ended, truncated = [], set(), len(rows) > _INBOUND
    for row in rows[:_INBOUND]:
        if row["session_id"] != session_id or row["state"] == "retired":
            continue
        payload = deliveries.execution_delivery_payload(conn, dict(row))
        mid = row["dedupe_key"].removeprefix(key[:-1])
        if not (item := _question_member(payload, room, mid)):
            truncated = True
            continue
        items.append(item)
        if row["turn_state"] == "terminal":
            ended.add(mid)
    return items, ended, truncated


def _responses(conn, session_id, room):
    # Apply the cap BEFORE checking metadata; don't read unrelated model payloads.
    m = messages.c
    candidate = ((m.author == "agent") & (func.instr(m.metadata_json, '"im_send_') > 0)
                 & (func.instr(m.metadata_json, room) > 0))
    return conn.execute(select(m.id, m.context_seq, m.created_at,
                               case((candidate, m.metadata_json)).label("claims"),
                               case((candidate, m.content_json)).label("content"))
                        .where(m.session_id == session_id, m.context_seq.is_not(None))
                        .order_by(m.context_seq.desc()).limit(_CONTEXT + 1)).all()


def _replies(conn, session_id, room, row):
    claims = json.loads(row.claims)
    model = json.loads(hydrate_tool_result(conn, row.content))["model"]
    for block in model["message"]["content"]:
        if block["type"] != "tool_call" or block["name"] != "reply":
            continue
        call = CallInstance(session_id, row.id, row.context_seq, block["id"])
        receipt = json.loads(claims.get(_claim_path(call)[2:], "{}"))
        args = block["arguments"]
        if receipt.get("ok") is True and receipt.get("room") == room and args.get("room") == room:
            item = {"id": receipt["message_id"], "direction": "out", "text": args["text"].strip()}
            if receipt.get("reply_to_applied"):
                item["in_reply_to"] = args["reply_to"]
            yield item


def _instant(mid: str) -> datetime:
    return datetime.fromtimestamp(int(mid.split("_")[1]) / 1e9, timezone.utc)


def _project(conn, room, session_id):
    items, ended, truncated = _questions(conn, session_id, room)
    rows = _responses(conn, session_id, room)
    if len(rows) > _CONTEXT:
        # The excluded response may have sent after it was saved. Drop ties at stored precision.
        rows = rows[:_CONTEXT]
        stamp = rows[-1].created_at
        oldest = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if "." not in stamp:
            oldest = oldest.replace(microsecond=999999)
        recent = [item for item in items if _instant(item["id"]) > oldest]
        truncated |= len(recent) < len(items)
        items = recent
    for row in rows:
        if row.claims:
            items.extend(_replies(conn, session_id, room, row))
    items.sort(key=lambda item: item["id"])
    pending, waits = {}, []
    for item in items:
        now = _instant(item["id"])
        item["created_at"] = now.isoformat()
        if item["direction"] == "in":
            pending[item["id"]] = item
        else:
            # An untargeted answer addresses all outstanding questions; a targeted one only its parent.
            for mid in [item["in_reply_to"]] if "in_reply_to" in item else list(pending):
                if question := pending.pop(mid, None):
                    question["state"] = "answered"
                    waits.append((now - _instant(mid)).total_seconds())
    return items, waits, len(ended.intersection(pending)), truncated


def thread(conn: Connection, room: str, session_id: str, params: dict) -> dict:
    try:
        limit = int(params.get("limit", 50))
        if not 1 <= limit <= 200:
            raise ValueError
    except ValueError:
        raise Refused("invalid_limit") from None
    items, _, _, truncated = _project(conn, room, session_id)
    if "after" in params:
        try:
            start = [item["id"] for item in items].index(params["after"]) + 1
        except ValueError:
            raise Refused("invalid_cursor") from None
        items = items[start:]
    return {"messages": items[:limit], "has_more": len(items) > limit, "truncated": truncated}


def _stats(asked, waits, ended, truncated):
    seconds = {"count": len(waits), "median": median(waits) if waits else None,
               "p90": sorted(waits)[math.ceil(.9 * len(waits)) - 1] if waits else None,
               "max": max(waits, default=None)}
    return {"asked": asked, "answered": len(waits), "unanswered_ended": ended,
            "wait_seconds": seconds, "truncated": truncated}


def summary(conn: Connection) -> dict:
    rooms, waits, asked, ended = {}, [], 0, 0
    s = scope_settings.c
    cards = s.scope_id.op("GLOB")("avibe::channel::*") | s.scope_id.op("GLOB")("avibe::closed::*")
    rows = conn.execute(select(s.scope_id, s.settings_json).where(cards)
                        .order_by(s.updated_at.desc(), s.scope_id).limit(21)).all()
    for room, settings in rows[:20]:
        room = room.replace("avibe::closed::", "avibe::channel::", 1)
        handles = room_handles(room, json.loads(settings))
        if not handles:
            continue
        items, times, silent, cut = _project(conn, room, bot_session_id(handles[0]))
        count = sum(item["direction"] == "in" for item in items)
        rooms[room] = _stats(count, times, silent, cut)
        asked += count
        ended += silent
        waits.extend(times)
    cut = len(rows) > 20 or any(stats["truncated"] for stats in rooms.values())
    return {"rooms": rooms, "total": _stats(asked, waits, ended, cut)}
