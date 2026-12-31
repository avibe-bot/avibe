"""Seen: the eyes on the last message of his in a chat, from the moment this instance has it.

One pointer per chat. It comes with the Delivery, so for every backend, and at first says only that the message waits here
(``waits``): what the partner says meanwhile answers something else. ``earlier`` are his messages ahead of it that wait too,
newest first, and the last one that does not, as it stands: he may take the later one back. Once the message was taken in, words answer it. Vibey
knows when a request with it left (``read``). The others have taken in what their Turn began with; what was put into a
running Turn of theirs may be read late, so it waits until that Turn is over. Then the pointer is over too, and the eyes go.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import logging

from sqlalchemy import case, delete, func, or_, select
from sqlalchemy.engine import Connection

from config.json_time import parse_iso_datetime
from storage.message_deliveries import active_turn
from storage.models import message_deliveries, messages, runtime_records
from storage.rooms import person_of, room_of, shown_id

logger = logging.getLogger(__name__)
_KEY = "seen:"
#: What a Stop puts back in the queue goes out as a hidden copy of the message he wrote.
_COPY = "~carry"
#: In the id of every input that was made of another: such a copy, and what holds a place while a quota is used up.
_MADE = "~"
_EARLIER = 20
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
    # Asked for who wrote them too, SQLite reads every message a person ever wrote, from three inputs on.
    rows = conn.execute(select(m.id, m.session_id, m.platform, m.author, m.type, _place()).where(m.id.in_(_written(conn, inputs)))).mappings().all()
    return {row["session_id"]: row["id"] for row in sorted(filter(_his, rows), key=lambda row: (row["place"], row["id"]))}


def _place():
    from storage.messages_service import transcript_order_value

    return transcript_order_value().label("place")


def _his(snapshot: Mapping) -> bool:
    return (snapshot.get("platform"), snapshot.get("author"), snapshot.get("type")) == ("avibe", "user", "user")


def _entries(pointer: dict | None) -> list[dict]:
    """His messages of the chat that the pointer knows, the last one first."""
    return [] if not pointer else [{key: value for key, value in pointer.items() if key != "earlier"}, *pointer.get("earlier", ())]


def _pointer(entries: list[dict]) -> dict:
    """One for each message. What was taken in has all that came before it behind it."""
    seen, kept = set(), []
    for each in entries:
        if each["message_id"] not in seen:
            seen.add(each["message_id"])
            kept.append(each)
            if not each.get("waits"):
                break
    return {**kept[0], **({"earlier": kept[1:_EARLIER]} if len(kept) > 1 else {})}


@contextmanager
def aside(conn: Connection):
    """A sign costs no message: the write it goes along with stands, whatever becomes of it."""
    from storage.optional_step import StepFailed, optional_step

    try:
        with optional_step(conn):
            yield
    except StepFailed:
        logger.warning("Could not note where the eyes stand", exc_info=True)


def arrived(conn: Connection, delivery: Mapping, snapshot: Mapping) -> None:
    """This instance has his message now, or has again what a Stop put back after its Turn was called over."""
    chat, now = room_of(delivery), _now()
    if _COPY in delivery["id"]:
        entries, parts = _entries(_held(conn, chat)), _written(conn, [delivery["id"]])
        # One that still waited was never taken in: what was said since answers something else.
        back = [each for each in entries if each.get("over") and each["message_id"] in parts
                and (each.get("waits") or not _answered(conn, chat, each["at"]))]
        if not back:
            return
        for each in back:
            del each["over"]
            each.update(at=now, waits=True)
    elif _his(snapshot) and _MADE not in delivery["id"]:
        entries = [{"message_id": shown_id(delivery["id"]), "at": now, "waits": True}, *_entries(_held(conn, chat))]
    else:
        return
    _hold(conn, chat, delivery["session_id"], _pointer(entries), now)


def accepted(conn: Connection, rows: Sequence[Mapping], message_id: str, *, began: str | None = None) -> None:
    """These inputs stand in the chat as one message from now on. ``began``: when the Turn that begins with them did, of a
    backend that does not tell when it reads. Whatever it says comes after that. When its program had them is noted later,
    and can be later than its first word."""
    from storage.messages_service import canonical_message_timestamp

    chat = room_of(rows[0])
    entries, parts = _entries(_held(conn, chat)), _written(conn, [row["id"] for row in rows])
    mine = [each for each in entries if each["message_id"] in parts]
    if not mine:
        return
    for each in mine:
        if not any(_COPY in row["id"] for row in rows):
            each["message_id"] = shown_id(message_id)
        if began:
            each["at"] = max(each["at"], canonical_message_timestamp(began))
            for state in ("waits", "over"):
                each.pop(state, None)
    _hold(conn, chat, rows[0]["session_id"], _pointer(entries), entries[0]["at"])


def went_out(conn: Connection, chat: str, message_id: str, at: str) -> bool:
    """A request left with this message. Whether the eyes are on it. Within the Turn that took it in, one more request with it
    says nothing new. With a later Turn, as after a Stop, it goes out anew, however it stood."""
    pointer = _held(conn, chat)
    entries = _entries(pointer)
    mine = next((each for each in entries if each["message_id"] == message_id), None)
    if mine:
        if not mine.get("waits") and _runs(conn, chat, mine["at"]):
            return False
        for state in ("waits", "over"):
            mine.pop(state, None)
        mine.update(at=max(at, mine["at"]), read=True)
    else:
        if entries and entries[0].get("waits"):
            return False
        held = pointer["message_id"] if pointer else ""
        places = {row.id: (row.place, row.id) for row in conn.execute(
            select(messages.c.id, _place()).where(messages.c.id.in_([held, message_id])))}
        if message_id not in places or places.get(held, ("",)) > places[message_id]:
            return False
        entries = [{"message_id": message_id, "at": at, "read": True}]
    _hold(conn, chat, person_of(conn, chat) or chat, _pointer(entries), at)
    return entries[0]["message_id"] == message_id


def joined(conn: Connection, inputs: Sequence[str]) -> tuple[list[str], list[str]]:
    """Of the inputs a program took into its running Turn: the messages of those that stand as that Turn's, and the inputs
    whose acceptance is not noted yet. One whose Turn is over is neither: nothing would ever take its eyes away again."""
    d, stand, not_yet = message_deliveries.c, [], []
    for row in conn.execute(select(d.id, d.session_id, d.state, d.turn_id, d.message_id).where(d.id.in_(inputs)).order_by(d.submitted_at, d.id)):
        if row.state == "accepted":
            live = active_turn(conn, row.session_id)
            if live and live["id"] == row.turn_id:
                stand.append(row.message_id or row.id)
        elif row.state != "retired":
            not_yet.append(row.id)
    return stand, not_yet


def turn_over(conn: Connection, session_id: str, turn_id: str | None) -> list[str]:
    """A Turn of this Agent has ended: what it took in is over, and what a Stop put back waits again. The messages of his
    whose eyes change with it."""
    changed, now = [], _now()
    for chat, pointer in open_for(conn, session_id):
        entries = _entries(pointer)
        after = [_after(conn, session_id, turn_id, chat, each, now) for each in entries]
        if after == entries:
            continue
        _hold(conn, chat, session_id, _pointer(after), now)
        head = entries[0]
        if after[0] != head and not (after[0].get("over") and not head.get("waits") and _answered(conn, chat, head["at"])):
            changed.append(head["message_id"])
    return changed


def _after(conn: Connection, session_id: str, turn_id: str | None, chat: str, entry: dict, now: str) -> dict:
    """How this message of his stands after that Turn, or now."""
    if entry.get("over"):
        return entry
    last = _last_input(conn, chat, entry["message_id"])
    if last and last.state not in ("accepted", "retired"):
        if entry.get("waits"):
            return entry
        return {**entry, "over": True} if _answered(conn, chat, entry["at"]) else {"message_id": entry["message_id"], "at": now, "waits": True}
    live = active_turn(conn, session_id)  # The next one may have it already.
    return entry if last and live and last.state == "accepted" and last.turn_id == live["id"] != turn_id else {**entry, "over": True}


def open_for(conn: Connection, session_id: str) -> list[tuple[str, dict]]:
    """The chats of this Agent in which a message of his is open. Asked after every Turn, so by the index over the Agent: with
    ``record_type`` as a term the planner would read the pointers of all chats."""
    r = runtime_records.c
    rows = conn.execute(select(r.record_type, r.record_key, r.payload_json).where(r.scope_id.is_(None), r.session_anchor == session_id)).all()
    return [(row.record_key, pointer) for row in rows if row.record_type == "seen" and (pointer := _read(row.payload_json)) and not pointer.get("over")]


def _last_input(conn: Connection, chat: str, message_id: str):
    """The input that carries this message now: itself, or the last copy that was put back."""
    from storage.rooms import heard_id

    d, first = message_deliveries.c, heard_id(chat, message_id)
    return conn.execute(select(d.id, d.state, d.turn_id).where(
        or_(d.id == first, d.id.between(first + _COPY, first + _COPY + "~~"))).order_by(func.length(d.id).desc()).limit(1)).first()


def taken_back(conn: Connection, delivery: Mapping) -> None:
    """An input that waited will not go out. The eyes go to his message before it, as that one stands."""
    chat = room_of(delivery)
    entries = _entries(_held(conn, chat))
    parts = _written(conn, [delivery["id"]]) if entries else ()
    left = [each for each in entries if not (each.get("waits") and each["message_id"] in parts)]
    if len(left) == len(entries):
        return
    now = _now()
    if left and left[0] is not entries[0]:
        head = _after(conn, delivery["session_id"], None, chat, left[0], now)
        over = head.get("over") or not head.get("waits") and _answered(conn, chat, head["at"])
        # A later moment is what every page believes, also that it is over: one may still show it as it stood before.
        left = [{**head, "at": now, **({"over": True} if over else {})}, *left[1:]]
    if left:
        _hold(conn, chat, delivery["session_id"], _pointer(left), now)
    else:
        from storage.room_journal import touch_message
        touch_message(conn, entries[0]['message_id'])
        conn.execute(delete(runtime_records).where(runtime_records.c.id == _KEY + chat))


def points_at(conn: Connection, chat: str) -> str | None:
    pointer = _held(conn, chat)
    return pointer and pointer["message_id"]


def _open(conn: Connection) -> list[tuple[str, dict]]:
    r = runtime_records.c
    over = case((func.json_valid(r.payload_json), func.json_extract(r.payload_json, "$.over")))
    opened = conn.execute(select(r.record_key, r.payload_json).where(r.record_type == "seen", over.is_(None))).all()
    return [(chat, pointer) for chat, raw in opened if (pointer := _read(raw))]


def standing(conn: Connection) -> dict[str, dict]:
    """The chats whose eyes stand now, with their pointers: neither answered nor given an emoji, by an Agent that is at it. The
    same as the page finds in an open chat, but for a message that waits where nobody works, and one that a crash took with
    it: beside his message the eyes stay, in a list they would say so for days. Few pointers are open at a time."""
    from storage.message_reactions import AGENT, held

    lately = (parse_iso_datetime(_now()) - timedelta(hours=_LIST_HOURS)).isoformat()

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


def _read(raw: str | None) -> dict | None:
    """A damaged record is none: it stops no message and no page, and his next message writes it anew."""
    try:
        pointer = json.loads(raw or "null")
        return pointer if isinstance(pointer, dict) and pointer["message_id"] and pointer["at"] else None
    except (ValueError, KeyError):
        return None


def _held(conn: Connection, chat: str) -> dict | None:
    r = runtime_records.c
    return _read(conn.scalar(select(r.payload_json).where(r.id == _KEY + chat)))


def _hold(conn: Connection, chat: str, session_id: str, pointer: dict, at: str) -> None:
    """``session_anchor``: whose Turn decides about it, for as long as it is open."""
    from storage.room_journal import touch_message
    previous = points_at(conn, chat)
    if previous and previous != pointer['message_id']:
        touch_message(conn, previous)
    touch_message(conn, pointer['message_id'])
    conn.exec_driver_sql(
        """INSERT INTO runtime_records(id, record_type, record_key, session_anchor, payload_json, created_at, updated_at)
           VALUES (?, 'seen', ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET session_anchor=excluded.session_anchor,
           payload_json=excluded.payload_json, updated_at=excluded.updated_at""",
        (_KEY + chat, chat, None if pointer.get("over") else session_id, json.dumps(pointer), at, at))


def attach(conn: Connection, rows: Iterable[dict]) -> None:
    """``seen_at`` on the message its chat points at, and what is known of it: that it still waits (``seen_waits``), that a
    request left with it (``seen_read``), that its Turn is over (``seen_over``). For rows the reader may already see."""
    rows = list(rows)
    chats = {_KEY + row["session_id"] for row in rows if row.get("session_id") and row.get("author") == "user"}
    if not chats:
        return
    r = runtime_records.c
    seen = {held["message_id"]: held for held in map(_read, conn.scalars(select(r.payload_json).where(r.id.in_(chats)))) if held}
    for row in rows:
        # Inputs that a Turn has claimed together are shown as one before their Message is there.
        parts = (row.get("metadata") or {}).get("merged_delivery_ids") or ()
        if pointer := next(filter(None, map(seen.get, (row.get("id"), *map(shown_id, parts)))), None):
            row["seen_at"] = pointer["at"]
            row.update({f"seen_{each}": True for each in ("waits", "read", "over") if pointer.get(each)})
