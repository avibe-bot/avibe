"""Seen: the last message of a chat that went out to the model.

One pointer per chat, which only moves forward. It says nothing more: not that an Agent works on the message, not
that it will answer. A backend that cannot tell the moment for certain sets none.
"""
from __future__ import annotations

from collections.abc import Sequence
import json

from sqlalchemy import select
from sqlalchemy.engine import Connection

from storage.models import message_deliveries, messages, runtime_records
from storage.rooms import shown_id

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
    """Point at this message, unless the chat already points at it or at a later one."""
    r = runtime_records.c
    saved = conn.scalar(select(r.payload_json).where(r.id == _KEY + chat))
    held = json.loads(saved)["message_id"] if saved else message_id
    places = {row.id: (row.place, row.id) for row in conn.execute(
        select(messages.c.id, _place()).where(messages.c.id.in_([held, message_id])))}
    if message_id not in places or saved and held in places and places[held] >= places[message_id]:
        return False
    conn.exec_driver_sql(
        """INSERT INTO runtime_records(id, record_type, record_key, payload_json, created_at, updated_at)
           VALUES (?, 'seen', ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET
           payload_json=excluded.payload_json, updated_at=excluded.updated_at""",
        (_KEY + chat, chat, json.dumps({"message_id": message_id, "at": at}), at, at))
    return True


def attach(conn: Connection, rows: list[dict]) -> None:
    """``seen_at`` on the message its chat points at. For rows the reader may already see."""
    chats = {_KEY + row["session_id"] for row in rows if row.get("session_id") and row.get("author") == "user"}
    if not chats:
        return
    r = runtime_records.c
    seen = {held["message_id"]: held["at"] for held in map(json.loads, conn.scalars(select(r.payload_json).where(r.id.in_(chats))))}
    for row in rows:
        if row.get("id") in seen:
            row["seen_at"] = seen[row["id"]]
