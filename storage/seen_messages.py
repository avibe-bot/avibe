"""Seen: the last message of a chat that went out to the model.

One pointer per chat, which only moves forward. It says nothing more: not that an Agent works on the message, not
that it will answer. A backend that cannot tell the moment for certain sets none. Once the Turn is over, so is the
pointer: where nothing came of the message he need not wait for more, and the eyes go.
"""
from __future__ import annotations

from collections.abc import Sequence
import json

from sqlalchemy import case, func, or_, select
from sqlalchemy.engine import Connection

from storage.message_deliveries import active_turn
from storage.models import message_deliveries, messages, runtime_records
from storage.rooms import person_of, shown_id

_KEY = "seen:"
#: What a Stop puts back in the queue goes out as a hidden copy of the message he wrote.
_COPY = "~carry"


def _written(conn: Connection, inputs: Sequence[str]) -> list[str]:
    """The messages as they stand in their chats, for inputs as the Agent has them."""
    copies = {each: each.partition(_COPY)[0] for each in inputs if _COPY in each}
    d = message_deliveries.c
    merged = dict(conn.execute(select(d.id, d.message_id).where(d.id.in_(copies.values()))).tuples().all()) if copies else {}
    return [shown_id(merged.get(copies.get(each)) or copies.get(each, each)) for each in inputs]


def said(conn: Connection, inputs: Sequence[str]) -> dict[str, str]:
    """Of these inputs, oldest first, the last message a person wrote in each chat: chat -> message."""
    m = messages.c
    rows = conn.execute(
        select(m.id, m.session_id, _place()).where(
            m.id.in_(_written(conn, inputs)), m.platform == "avibe", m.author == "user", m.type == "user")
    ).all()
    return {row.session_id: row.id for row in sorted(rows, key=lambda row: (row.place, row.id))}


def _place():
    from storage.messages_service import transcript_order_value

    return transcript_order_value().label("place")


def went_out(conn: Connection, chat: str, message_id: str, at: str) -> bool:
    """Point at this message, unless the chat already points at it or at a later one. What a Stop put back goes out anew."""
    pointer = _held(conn, chat)
    held = pointer["message_id"] if pointer else message_id
    places = {row.id: (row.place, row.id) for row in conn.execute(
        select(messages.c.id, _place()).where(messages.c.id.in_([held, message_id])))}
    if message_id not in places or pointer and held in places and (
            places[held] > places[message_id] or held == message_id and not pointer.get("over")):
        return False
    _hold(conn, chat, {"message_id": message_id, "at": at}, at)
    return True


def over(conn: Connection, chat: str, message_id: str, now: str) -> bool:
    """The Turn that took this message in has ended, and the pointer says so. Whether nothing came of it."""
    pointer = _held(conn, chat)
    if not pointer or pointer["message_id"] != message_id or pointer.get("over"):
        return False
    _hold(conn, chat, {**pointer, "over": True}, now)
    return not _answered(conn, chat, pointer["at"])


def standing(conn: Connection) -> dict[str, str]:
    """The chats whose eyes stand now, and since when: read, and neither answered nor given an emoji, by a Turn that still
    runs. The same as the page finds in an open chat, but for one that a crash took with it: beside his message its eyes
    stay, in a list they would say for days that somebody is at it. Few pointers are open at a time, so few are looked into."""
    from storage.message_reactions import AGENT, held

    r = runtime_records.c
    opened = conn.execute(select(r.record_key, r.payload_json).where(
        r.record_type == "seen", func.json_extract(r.payload_json, "$.over").is_(None))).all()
    pointers = [(chat, json.loads(raw)) for chat, raw in opened]
    return {chat: pointer["at"] for chat, pointer in pointers
            if _runs(conn, chat, pointer["at"]) and not held(conn, pointer["message_id"], AGENT).get("emoji") and not _answered(conn, chat, pointer["at"])}


def _runs(conn: Connection, chat: str, at: str) -> bool:
    """Whether the Turn that took the message in may still be at it. One that began later did not."""
    turn = active_turn(conn, person_of(conn, chat) or chat)
    return turn is not None and turn["created_at"] <= at


def _answered(conn: Connection, chat: str, at: str) -> bool:
    """Whether the partner has said something in the chat since."""
    from storage.messages_service import TRANSCRIPT_TYPES, spec_for

    # A notice about the Turn is written as the Agent's too. It is no answer, and the page does not take it for one, but
    # for what the partner tells him that way, by a script.
    words = [each for each in TRANSCRIPT_TYPES if spec_for(each)["render"] in ("agent", "muted")]
    told = {each: spec_for(each)["agentRenderWhenEvents"] for each in TRANSCRIPT_TYPES if spec_for(each)["agentRenderWhenEvents"]}
    m = messages.c
    event = case((func.json_valid(m.metadata_json), func.json_extract(m.metadata_json, "$.event")))
    said = select(m.id).where(
        m.session_id == chat, m.created_at >= at, m.author == "agent", m.type.in_([*words, *told]),
        or_(m.type.in_(words), *((m.type == each) & event.in_(events) for each, events in told.items())))
    return conn.scalar(said.limit(1)) is not None


def _held(conn: Connection, chat: str) -> dict | None:
    r = runtime_records.c
    saved = conn.scalar(select(r.payload_json).where(r.id == _KEY + chat))
    return json.loads(saved) if saved else None


def _hold(conn: Connection, chat: str, pointer: dict, at: str) -> None:
    conn.exec_driver_sql(
        """INSERT INTO runtime_records(id, record_type, record_key, payload_json, created_at, updated_at)
           VALUES (?, 'seen', ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET
           payload_json=excluded.payload_json, updated_at=excluded.updated_at""",
        (_KEY + chat, chat, json.dumps(pointer), at, at))


def attach(conn: Connection, rows: list[dict]) -> None:
    """``seen_at`` on the message its chat points at, and ``seen_over`` once that Turn has ended. For rows the reader may already see."""
    chats = {_KEY + row["session_id"] for row in rows if row.get("session_id") and row.get("author") == "user"}
    if not chats:
        return
    r = runtime_records.c
    seen = {held["message_id"]: held for held in map(json.loads, conn.scalars(select(r.payload_json).where(r.id.in_(chats))))}
    for row in rows:
        if row.get("id") in seen:
            row["seen_at"] = seen[row["id"]]["at"]
            if seen[row["id"]].get("over"):
                row["seen_over"] = True
