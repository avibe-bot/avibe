"""Bounded card projection. A tool result, a final answer, or an attempted send isn't a receipt."""

from datetime import datetime, timezone
import json
import math
import re
from statistics import median
from zlib import crc32

from sqlalchemy import case, func, or_, select
from sqlalchemy.engine import Connection

from core.agent_core.tools.base import CallInstance
from core.bots import bot_session_id
from core.im_reply import Refused, _claim_path, _sent_here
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
    floor = origin.get("context_floor", 0)
    if type(floor) is not int or not 0 <= floor < 2**63:
        return None
    if origin.get("room") == room and origin.get("message_id") == mid:
        start = sum(n + 1 for n in sizes[:index] if n)
        return {"id": mid, "direction": "in", "sender": origin["sender_name"], "floor": floor,
                "text": text[start:start + sizes[index]], "state": "delivered"}


def _questions(conn, session_id, room, after):
    native = deliveries.native_dedupe_key("avibe", "x", scope_id=room)
    key = deliveries.native_dedupe_key("avibe", native)
    d = message_deliveries.c
    rows = conn.execute(select(message_deliveries, session_turns.c.state.label("turn_state"))
                        .outerjoin(session_turns, session_turns.c.id == d.turn_id)
                        .where(d.dedupe_key >= key[:-1] + after, d.dedupe_key < key[:-2] + ";")
                        .order_by(d.dedupe_key).limit(_INBOUND + 1)).mappings().all()
    items, ended, positions = [], set(), {}
    for row in rows[:_INBOUND]:
        if row["session_id"] != session_id:
            continue
        mid = row["dedupe_key"].removeprefix(key[:-1])
        payload = deliveries.execution_delivery_payload(conn, dict(row))
        item = _question_member(payload, room, mid)
        # A Session-matched, room-prefixed key is a scan position even when there is
        # no displayable body. Only the verified origin can supply a nonzero floor.
        positions[mid] = item["floor"] if item else 0
        if not item or row["state"] == "retired":
            continue
        items.append(item)
        if row["turn_state"] == "terminal":
            ended.add(mid)
    stop = rows[-1]["dedupe_key"].removeprefix(key[:-1]) if len(rows) > _INBOUND else None
    return items, ended, positions, stop


def _responses(conn, session_id, room, floor):
    # Apply the cap BEFORE checking metadata; don't read unrelated model payloads.
    m = messages.c
    candidate = ((m.author == "agent") & (func.instr(m.metadata_json, '"im_send_') > 0)
                 & (func.instr(m.metadata_json, room) > 0))
    return conn.execute(select(m.id, m.context_seq,
                               case((candidate, m.metadata_json)).label("claims"),
                               case((candidate, m.content_json)).label("content"))
                        .where(m.session_id == session_id, m.context_seq >= floor)
                        .order_by(m.context_seq).limit(_CONTEXT + 1)).all()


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
            # An explicit empty body is a silent close, not a reply or an answer witness.
            body = receipt['display_text'] if 'display_text' in receipt else args['text'].strip()
            if not body:
                continue
            item = {"id": receipt["message_id"], "direction": "out", "text": body}
            if receipt.get("reply_to_applied"):
                item["in_reply_to"] = args["reply_to"]
            yield item


def _instant(mid: str) -> datetime:
    return datetime.fromtimestamp(int(mid.split("_")[1]) / 1e9, timezone.utc)


def _cursor(room, mid, seq):
    # Typo detection only. The stored question or receipt below is the room witness.
    return f"{mid}:{seq}:{crc32(f'{room}:{mid}:{seq}'.encode()):08x}"


def _project(conn, room, session_id, cursor=None):
    after, sep, tail = (cursor or "").partition(":")
    if cursor is not None and not re.fullmatch(r"rmsg_[0-9]{19}_[0-9]{1,18}_[a-f0-9]{32}", after):
        raise Refused("invalid_cursor")
    items, ended, positions, stop = _questions(conn, session_id, room, after)
    if after and after not in positions:
        if not _sent_here(conn, session_id, room, after):
            raise Refused("invalid_cursor")
        floor = int(after.split("_")[2])
    elif positions:
        floor = next(iter(positions.values()))
    else:
        return [], [], 0, False, None
    if sep:
        seq = tail.partition(":")[0]
        if not re.fullmatch(r"[0-9]{1,18}", seq) or cursor != _cursor(room, after, int(seq)) or int(seq) < floor:
            raise Refused("invalid_cursor")
        floor = int(seq)
    rows = _responses(conn, session_id, room, floor)
    more = rows.pop().context_seq if len(rows) > _CONTEXT else None
    # Keep only questions within this forward window. Never count ambiguous silence.
    items = [q for q in items if q.pop("floor") < (more or 2**63) and q["id"] > after]
    for row in rows:
        if row.claims:
            replies = _replies(conn, session_id, room, row)
            items.extend(r for r in replies if r["id"] > after and (not stop or r["id"] < stop))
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
    # Advance through filtered Deliveries too, but not beyond the reply scan.
    covered = (mid for mid, pos in positions.items() if more is None or pos < more)
    last = max(items[-1]["id"] if items else after, max(covered, default=after))
    continuation = _cursor(room, last, more) if more else None
    if stop and last > after:
        # Restart at the inclusive floor: replies beyond the Delivery fence may
        # already be in this response window. The id excludes anything emitted.
        continuation = _cursor(room, last, positions[last]) if last in positions else last
    return items, waits, 0 if continuation else len(ended.intersection(pending)), bool(continuation), continuation


def thread(conn: Connection, room: str, session_id: str, params: dict) -> dict:
    if room.startswith("avibe::channel::top_"):
        raise Refused("invalid_room")
    try:
        limit = int(params.get("limit", 50))
        if not 1 <= limit <= 200:
            raise ValueError
    except ValueError:
        raise Refused("invalid_limit") from None
    items, _, _, truncated, token = _project(conn, room, session_id, params.get("after"))
    if len(items) > limit:
        token = items[limit - 1]["id"]
    return {"messages": items[:limit], "has_more": bool(token), "truncated": truncated, "next_after": token}


def _stats(asked, waits, ended, truncated):
    seconds = {"count": len(waits), "median": median(waits) if waits else None,
               "p90": sorted(waits)[math.ceil(.9 * len(waits)) - 1] if waits else None,
               "max": max(waits, default=None)}
    return {"asked": asked, "answered": len(waits), "unanswered_ended": ended,
            "wait_seconds": seconds, "truncated": truncated}


def summary(conn: Connection) -> dict:
    rooms, waits, asked, ended = {}, [], 0, 0
    s = scope_settings.c
    # Restrict the index ranges before LIMIT so topics cannot displace cards.
    cards = or_(s.scope_id.op("GLOB")("avibe::channel::ses_*.*"), s.scope_id.op("GLOB")("avibe::closed::ses_*.*"))
    rows = conn.execute(select(s.scope_id, s.settings_json).where(cards)
                        .order_by(s.updated_at.desc(), s.scope_id).limit(21)).all()
    for room, settings in rows[:20]:
        room = room.replace("avibe::closed::", "avibe::channel::", 1)
        handles = room_handles(room, json.loads(settings))
        if not handles:
            continue
        items, times, silent, cut, _ = _project(conn, room, bot_session_id(handles[0]))
        count = sum(item["direction"] == "in" for item in items)
        rooms[room] = _stats(count, times, silent, cut)
        asked += count
        ended += silent
        waits.extend(times)
    cut = len(rows) > 20 or any(stats["truncated"] for stats in rooms.values())
    return {"rooms": rooms, "total": _stats(asked, waits, ended, cut)}
