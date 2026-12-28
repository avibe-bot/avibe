"""What a partner believes of the user's to-do list, and what it is still to be told (``core.reactions`` tells it).

An entry has the shape of one of an emoji (``message_reactions``), with the state of the to-do in its place. Each has a row of
its own, for one may have to be told in another chat than its neighbour. An earlier version of Avibe passes them by.
"""
from __future__ import annotations

from collections.abc import Iterator
import json

from sqlalchemy import select
from sqlalchemy.engine import Connection

from storage.models import runtime_records

_KEY, _NAME = "todo_told:", "todo:"


def key(n: int) -> str:
    """The entry of a to-do of the message. No person is called that."""
    return f"{_NAME}{n}"


def number(name: str) -> int | None:
    return int(name.removeprefix(_NAME)) if name.startswith(_NAME) else None


def _row(message_id: str, name: str) -> str:
    return f"{_KEY}{message_id}/{name}"


def held(conn: Connection, message_id: str, name: str) -> dict:
    raw = conn.scalar(select(runtime_records.c.payload_json).where(runtime_records.c.id == _row(message_id, name)))
    return json.loads(raw) if raw else {}


def write(conn: Connection, chat: str, message_id: str, name: str, entry: dict, at: str) -> None:
    """In a transaction that holds the write lock. ``chat``: where it is told. An empty entry is dropped."""
    row = _row(message_id, name)
    if not entry:
        conn.execute(runtime_records.delete().where(runtime_records.c.id == row))
        return
    conn.exec_driver_sql(
        """INSERT INTO runtime_records(id, record_type, record_key, payload_json, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET record_type=excluded.record_type,
           record_key=excluded.record_key, payload_json=excluded.payload_json, updated_at=excluded.updated_at""",
        (row, "todo_owed" if entry.get("owed") or entry.get("rides") else "todo_told", f"{chat}/{message_id}/{name}",
         json.dumps(entry, ensure_ascii=False), at, at))


def follow(conn: Connection, message_id: str, successor: str) -> None:
    """The partner's own to-do has moved to the newer words of its message, and what is to be told of it goes along."""
    chat = conn.scalar(select(runtime_records.c.record_key).where(runtime_records.c.id == _row(message_id, key(0))))
    if chat:
        entry = held(conn, message_id, key(0))
        write(conn, chat.partition("/")[0], successor, key(0), entry, entry["at"])
        write(conn, chat, message_id, key(0), {}, entry["at"])


def owed(conn: Connection, chat: str | None = None) -> Iterator[tuple[str, str, str, dict]]:
    """(chat, message, entry's name, entry), as ``message_reactions.owed``."""
    r = runtime_records.c
    query = select(r.record_key, r.payload_json).where(r.record_type == "todo_owed")
    if chat is not None:
        query = query.where(r.record_key >= f"{chat}/", r.record_key < f"{chat}0")  # What follows the slash.
    for where, raw in conn.execute(query).all():
        room, message_id, name = where.split("/")
        yield room, message_id, name, json.loads(raw)
