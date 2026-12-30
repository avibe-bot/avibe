"""Seen: the eyes on the last message of his in a chat, from the moment this instance has it.

One pointer per chat. It comes with the Delivery, so for every backend, and at first says only that the message waits here
(``waits``): what the partner says meanwhile answers something else. Once the message was taken in, words answer it. Vibey
knows when a request with it left (``read``). The others have taken in what their Turn began with; what was put into a
running Turn of theirs may be read late, so it waits until that Turn is over. Then the pointer is over too, and the eyes go.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
import json

from sqlalchemy import case, delete, func, or_, select
from sqlalchemy.engine import Connection

from storage.message_deliveries import active_turn
from storage.models import message_deliveries, messages, runtime_records
from storage.rooms import person_of, room_of, shown_id

_KEY = "seen:"
#: What a Stop puts back in the queue goes out as a hidden copy of the message he wrote.
_COPY = "~carry"
#: How long a row of a list shows the eyes of a message that waits where nobody is at work.
_LIST_HOURS = 1


def _now() -> str:
    from storage.messages_service import canonical_message_timestamp

    return canonical_message_timestamp(datetime.now(timezone.utc).isoformat())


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


def _his(snapshot: Mapping) -> bool:
    return (snapshot.get("platform"), snapshot.get("author"), snapshot.get("type")) == ("avibe", "user", "user")


def arrived(conn: Connection, delivery: Mapping, snapshot: Mapping) -> None:
    """This instance has his message now."""
    if _his(snapshot) and _COPY not in delivery["id"]:
        now = _now()
        _hold(conn, room_of(delivery), {"message_id": shown_id(delivery["id"]), "at": now, "waits": True}, now)


def accepted(conn: Connection, rows: Sequence[Mapping], message_id: str, *, begins: bool) -> None:
    """These inputs stand in the chat as one message from now on. ``begins``: a Turn of a backend that does not tell when it
    reads begins with them, so whatever it says comes after them."""
    chat = room_of(rows[0])
    pointer = _held(conn, chat)
    if not pointer or pointer["message_id"] not in _written(conn, [row["id"] for row in rows]):
        return
    if not any(_COPY in row["id"] for row in rows):
        pointer["message_id"] = shown_id(message_id)
    if begins:
        pointer = {"message_id": pointer["message_id"], "at": max(pointer["at"], _handed(conn, message_id) or "")}
    _hold(conn, chat, pointer, pointer["at"])


def _handed(conn: Connection, message_id: str) -> str | None:
    return conn.scalar(select(messages.c.delivered_at).where(messages.c.id == message_id))


def went_out(conn: Connection, chat: str, message_id: str, at: str) -> bool:
    """A request left with this message, unless the chat points at a later one. What a Stop put back goes out anew."""
    pointer = _held(conn, chat)
    if pointer and pointer["message_id"] == message_id:
        if not pointer.get("waits") and not pointer.get("over"):
            return False
        at = max(at, pointer["at"])
    else:
        if pointer and pointer.get("waits") and not pointer.get("over"):
            return False
        held = pointer["message_id"] if pointer else ""
        places = {row.id: (row.place, row.id) for row in conn.execute(
            select(messages.c.id, _place()).where(messages.c.id.in_([held, message_id])))}
        if message_id not in places or places.get(held, ("",)) > places[message_id]:
            return False
    _hold(conn, chat, {"message_id": message_id, "at": at, "read": True}, at)
    return True


def turn_over(conn: Connection, session_id: str, turn_id: str | None) -> list[str]:
    """A Turn of this Agent has ended: what it took in is over, and what a Stop put back waits again. The messages of his
    whose eyes change with it."""
    changed, now = [], _now()
    for chat, pointer in open_for(conn, session_id):
        last = _last_input(conn, chat, pointer["message_id"])
        answered = not pointer.get("waits") and _answered(conn, chat, pointer["at"])
        if last and last.state not in ("accepted", "retired") and not answered:
            if pointer.get("waits"):
                continue
            pointer = {"message_id": pointer["message_id"], "at": now, "waits": True}
        elif last and last.state == "accepted" and last.turn_id != turn_id and _runs_now(conn, session_id, last.turn_id):
            continue  # The next one has it already.
        else:
            pointer["over"] = True
        _hold(conn, chat, pointer, now)
        if not answered:
            changed.append(pointer["message_id"])
    return changed


def open_for(conn: Connection, session_id: str) -> list[tuple[str, dict]]:
    """The chats of this Agent in which a message of his is still open."""
    return [(chat, pointer) for chat, pointer in _open(conn) if (person_of(conn, chat) or chat) == session_id]


def _runs_now(conn: Connection, session_id: str, turn_id: str) -> bool:
    turn = active_turn(conn, session_id)
    return turn is not None and turn["id"] == turn_id


def _last_input(conn: Connection, chat: str, message_id: str):
    """The input that carries this message now: itself, or the last copy that was put back."""
    from storage.rooms import heard_id

    d, first = message_deliveries.c, heard_id(chat, message_id)
    return conn.execute(select(d.id, d.state, d.turn_id).where(
        or_(d.id == first, d.id.between(first + _COPY, first + _COPY + "~~"))).order_by(func.length(d.id).desc()).limit(1)).first()


def taken_back(conn: Connection, delivery: Mapping) -> None:
    """An input that waited will not go out. The eyes go to his message before it, if that waits too or is being worked on."""
    chat = room_of(delivery)
    pointer = _held(conn, chat)
    if not pointer or not pointer.get("waits") or pointer["message_id"] not in _written(conn, [delivery["id"]]):
        return
    d, person = message_deliveries.c, delivery["session_id"]
    waiting = conn.execute(select(d.id, d.snapshot_json).where(
        d.session_id == person, func.coalesce(d.room_id, d.session_id) == chat, d.id != delivery["id"],
        d.state.not_in(("accepted", "retired"))).order_by(d.submitted_at.desc(), d.id.desc()))
    before = next((row.id for row in waiting if _his(json.loads(row.snapshot_json or "{}")) and _COPY not in row.id), None)
    if before is None and (turn := active_turn(conn, person)):
        before = said(conn, list(conn.scalars(select(d.id).where(d.turn_id == turn["id"], d.state == "accepted")))).get(chat)
        if before and _answered(conn, chat, _handed(conn, before) or ""):
            before = None
    if before is None:
        conn.execute(delete(runtime_records).where(runtime_records.c.id == _KEY + chat))
    else:
        now = _now()
        _hold(conn, chat, {"message_id": shown_id(before), "at": now, "waits": True}, now)


def _open(conn: Connection) -> list[tuple[str, dict]]:
    r = runtime_records.c
    opened = conn.execute(select(r.record_key, r.payload_json).where(
        r.record_type == "seen", func.json_extract(r.payload_json, "$.over").is_(None))).all()
    return [(chat, json.loads(raw)) for chat, raw in opened]


def standing(conn: Connection) -> dict[str, dict]:
    """The chats whose eyes stand now, with their pointers: neither answered nor given an emoji, by an Agent that is at it. The
    same as the page finds in an open chat, but for a message that waits where nobody works, and one that a crash took with
    it: beside his message the eyes stay, in a list they would say so for days. Few pointers are open at a time."""
    from storage.message_reactions import AGENT, held

    lately = (datetime.fromisoformat(_now()) - timedelta(hours=_LIST_HOURS)).isoformat()

    def stands(chat: str, pointer: dict) -> bool:
        if pointer.get("waits"):
            return pointer["at"] > lately or active_turn(conn, person_of(conn, chat) or chat) is not None
        return _runs(conn, chat, pointer["at"]) and not _answered(conn, chat, pointer["at"])

    return {chat: pointer for chat, pointer in _open(conn)
            if not held(conn, pointer["message_id"], AGENT).get("emoji") and stands(chat, pointer)}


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


def attach(conn: Connection, rows: Iterable[dict]) -> None:
    """``seen_at`` on the message its chat points at, and what is known of it: that it still waits (``seen_waits``), that a
    request left with it (``seen_read``), that its Turn is over (``seen_over``). For rows the reader may already see."""
    rows = list(rows)
    chats = {_KEY + row["session_id"] for row in rows if row.get("session_id") and row.get("author") == "user"}
    if not chats:
        return
    r = runtime_records.c
    seen = {held["message_id"]: held for held in map(json.loads, conn.scalars(select(r.payload_json).where(r.id.in_(chats))))}
    for row in rows:
        # Inputs that a Turn has claimed together are shown as one before their Message is there.
        parts = (row.get("metadata") or {}).get("merged_delivery_ids") or ()
        if pointer := next(filter(None, map(seen.get, (row.get("id"), *map(shown_id, parts)))), None):
            row["seen_at"] = pointer["at"]
            row.update({f"seen_{each}": True for each in ("waits", "read", "over") if pointer.get(each)})
