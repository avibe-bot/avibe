"""Emojis put on a message: one of each person, one of the partner whose chat it is.

They stand beside the message in ``runtime_records`` (``reaction:<message>``) and are read with it, so whoever may
read the message sees them. What a person puts there is also a word to the partner: it is owed for a few seconds,
in which it can still be changed or taken back unheard, and then told (``core.reactions``).

Every change is counted, and the count is told with them: a page that asked before a change and is answered after it
sees which of the two is the later one. So a row stays once it is there, also with no emoji left.
"""
from __future__ import annotations

from collections.abc import Iterator, Sequence
import json

from sqlalchemy import select
from sqlalchemy.engine import Connection

from storage.models import runtime_records

_KEY = "reaction:"
AGENT = "agent"
OWNER = "owner"
_COUNT = "#"  # Beside the people in the payload; no person is called that.


def person(context) -> str:
    """Who reacts. The owner is one person at his computer and on his phone."""
    subject = getattr(context, "subject", None)
    if not subject or getattr(context, "owns_instance", False):
        return OWNER
    return f"remote:{subject}"


def _people(raw: str | None) -> tuple[dict[str, dict], int]:
    everyone = json.loads(raw) if raw else {}
    return everyone, everyone.pop(_COUNT, 0)


def _read(conn: Connection, message_id: str) -> tuple[dict[str, dict], int]:
    return _people(conn.scalar(select(runtime_records.c.payload_json).where(runtime_records.c.id == _KEY + message_id)))


def held(conn: Connection, message_id: str, who: str) -> dict:
    """What ``who`` has on this message: ``emoji``, and what the partner was told of it (``heard``, ``delivery``)."""
    return _read(conn, message_id)[0].get(who, {})


def write(conn: Connection, chat: str, message_id: str, who: str, entry: dict, at: str) -> None:
    """In a transaction that holds the write lock. An entry that says nothing is dropped.

    One whose telling has gone out stays: while that still waits, a change of his mind takes it back unheard.
    """
    everyone, count = _read(conn, message_id)
    everyone.pop(who, None)
    if any(entry.get(key) for key in ("emoji", "heard", "owed", "delivery")):
        everyone[who] = entry
    owes = any(each.get("owed") for each in everyone.values())
    conn.exec_driver_sql(
        """INSERT INTO runtime_records(id, record_type, record_key, payload_json, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET
           record_type=excluded.record_type, record_key=excluded.record_key, payload_json=excluded.payload_json,
           updated_at=excluded.updated_at""",
        (_KEY + message_id, "reaction_owed" if owes else "reaction",
         f"{chat}/{message_id}", json.dumps({**everyone, _COUNT: count + 1}, ensure_ascii=False), at, at))  # The key is unique within its type.


def owed(conn: Connection) -> Iterator[tuple[str, str, str, dict]]:
    """(chat, message, who, entry) of everything a partner is still to be told."""
    r = runtime_records.c
    for mid, key, raw in conn.execute(select(r.id, r.record_key, r.payload_json).where(r.record_type == "reaction_owed")).all():
        chat = key.partition("/")[0]
        for who, entry in _people(raw)[0].items():
            if entry.get("owed"):
                yield chat, mid.removeprefix(_KEY), who, entry


def of_a_person(conn: Connection, message_id: str) -> str | None:
    """An emoji a person has put on this message: his answer to these very words."""
    return next((each["emoji"] for who, each in _read(conn, message_id)[0].items() if who != AGENT and each.get("emoji")), None)


def attach(conn: Connection, rows: Sequence[dict], context=None) -> None:
    """``reactions`` of rows the reader may already see, in the order they were put there, and ``reactions_count``."""
    by_id = {_KEY + row["id"]: row for row in rows if row.get("id")}
    if not by_id:
        return
    r, me = runtime_records.c, person(context)
    for key, raw in conn.execute(select(r.id, r.payload_json).where(r.id.in_(by_id))).all():
        everyone, by_id[key]["reactions_count"] = _people(raw)
        shown = [{"emoji": each["emoji"], "by": AGENT if who == AGENT else "user", **({"mine": True} if who == me else {})}
                 for who, each in sorted(everyone.items(), key=lambda one: one[1].get("at") or "") if each.get("emoji")]
        if shown:
            by_id[key]["reactions"] = shown
