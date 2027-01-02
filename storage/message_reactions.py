"""Emojis put on a message: one of each person, one of the partner whose chat it is.

They stand beside the message in ``runtime_records`` (``reaction:<message>``) and are read with it, so whoever may
read the message sees them. What a person puts there is also a word to the partner: it is owed for a few seconds,
in which it can still be changed or taken back unheard, and then told (``core.reactions``). Where he writes meanwhile, it
goes with his words: the lines about it stand in the metadata of that message (``TICKED``), and it ``rides`` on it.

An emoji on some of the words is one more entry of the same person: the words, and which of the places where they stand is
meant. It answers the message as one on the whole does, and the partner changes neither any more. An earlier version of
Avibe does not know these entries, passes them by, and lets the message be changed. So where the words stand is looked up
anew each time: where they are gone, or stand there more or less often than before, nobody is shown an emoji on other words.

Every change is counted, and the count is told with them: a page that asked before a change and is answered after it
sees which of the two is the later one. So a row stays once it is there, also with no emoji left.
"""
from __future__ import annotations

from collections.abc import Iterator, Sequence
from hashlib import sha256
import json

from sqlalchemy import func, select
from sqlalchemy.engine import Connection

from storage import message_quotes
from storage.models import runtime_records

_KEY = "reaction:"
AGENT = "agent"
OWNER = "owner"
TICKED = "_ticked"  # In the metadata of a message of a person: what the partner reads above it. No page is shown it.
_COUNT = "#"  # Beside the people in the payload; no person is called that.
_ON = "\n"  # Who, and on which of the words. No person is called that either.
_OTHERWISE = {"emoji": "mark", "owed": "owes"}  # How an entry on words says it: under these names nobody else reads it.


def person(context) -> str:
    """Who reacts. The owner is one person at his computer and on his phone."""
    subject = getattr(context, "subject", None)
    if not subject or getattr(context, "owns_instance", False):
        return OWNER
    return f"remote:{subject}"


def on_words(who: str, nth: int, letters: str) -> str:
    """The entry of ``who`` for these words, at the ``nth`` place where they stand."""
    return f"{who}{_ON}{nth}:{sha256(letters.encode()).hexdigest()[:16]}"


def is_on_words(key: str) -> bool:
    return _ON in key


def whose(key: str) -> str:
    return key.partition(_ON)[0]


def _people(raw: str | None) -> tuple[dict[str, dict], int]:
    everyone = json.loads(raw) if raw else {}
    count = everyone.pop(_COUNT, 0)
    names = {theirs: ours for ours, theirs in _OTHERWISE.items()}
    return {key: {names.get(name, name): value for name, value in entry.items()} if _ON in key else entry for key, entry in everyone.items()}, count


def _read(conn: Connection, message_id: str) -> tuple[dict[str, dict], int]:
    return _people(conn.scalar(select(runtime_records.c.payload_json).where(runtime_records.c.id == _KEY + message_id)))


def held(conn: Connection, message_id: str, who: str) -> dict:
    """What ``who`` has on this message, or on some words (``on_words``): ``emoji``, and what the partner was told of it
    (``heard``, ``delivery``)."""
    return _read(conn, message_id)[0].get(who, {})


def write(conn: Connection, chat: str, message_id: str, who: str, entry: dict, at: str) -> None:
    """In a transaction that holds the write lock. An entry that says nothing is dropped.

    One whose telling has gone out stays: while that still waits, a change of his mind takes it back unheard.
    """
    everyone, count = _read(conn, message_id)
    everyone.pop(who, None)
    if any(entry.get(key) for key in ("emoji", "heard", "owed", "delivery", "rides")):
        everyone[who] = entry
    owes = any(each.get("owed") or each.get("rides") for each in everyone.values())
    everyone = {key: {_OTHERWISE.get(name, name): value for name, value in each.items()} if _ON in key else each for key, each in everyone.items()}
    conn.exec_driver_sql(
        """INSERT INTO runtime_records(id, record_type, record_key, payload_json, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET
           record_type=excluded.record_type, record_key=excluded.record_key, payload_json=excluded.payload_json,
           updated_at=excluded.updated_at""",
        (_KEY + message_id, "reaction_owed" if owes else "reaction",
         f"{chat}/{message_id}", json.dumps({**everyone, _COUNT: count + 1}, ensure_ascii=False), at, at))  # The key is unique within its type.


def owed(conn: Connection, chat: str | None = None) -> Iterator[tuple[str, str, str, dict]]:
    """(chat, message, who, entry) of everything a partner is still to be told, or that is on its way with his words."""
    r = runtime_records.c
    query = select(r.id, r.record_key, r.payload_json).where(r.record_type == "reaction_owed")
    if chat is not None:
        query = query.where(r.record_key >= f"{chat}/", r.record_key < f"{chat}0")  # What follows the slash.
    for mid, key, raw in conn.execute(query).all():
        for who, entry in _people(raw)[0].items():
            if entry.get("owed") or entry.get("rides"):
                yield key.partition("/")[0], mid.removeprefix(_KEY), who, entry


def of_people(conn: Connection, message_id: str) -> list[tuple[str, dict]]:
    """The entries of people who have an emoji on this message or on some of its words now, the first one first."""
    return sorted(((who, each) for who, each in _read(conn, message_id)[0].items() if who != AGENT and each.get("emoji")),
                  key=lambda one: one[1].get("at") or "")


def of_a_person(conn: Connection, message_id: str) -> str | None:
    """An emoji a person has put on this message or on some of its words: his answer to it as it stands."""
    return next((each["emoji"] for who, each in _read(conn, message_id)[0].items() if who != AGENT and each.get("emoji")), None)


def used(conn: Connection, who: str, most: int = 50) -> list[str]:
    """The emojis ``who`` has put on messages or on words of them and not taken back, the last one first, ``most`` of them.

    Looked for on the 2,000 newest messages that have any from anybody: the ids of messages rise with time, so their own
    index tells these without a look at the others. (Copies in a topic have ids of another kind, but no page shows those,
    so none has an emoji.)
    """
    r = runtime_records.c
    newest = select(r.payload_json).where(r.id >= _KEY, r.id < "reaction;").order_by(r.id.desc()).limit(2000).subquery().c.payload_json
    name = json.dumps(who, ensure_ascii=False)[:-1]  # As it stands in the row, alone or with words behind it.
    rows = conn.scalars(select(newest).where(func.instr(newest, name) > 0).limit(4 * most)).all()
    his = [(each.get("at") or "", each["emoji"]) for raw in rows for key, each in _people(raw)[0].items() if whose(key) == who and each.get("emoji")]
    return [emoji for _, emoji in sorted(his, reverse=True)[:most]]


def marks(conn: Connection, message_id: str, who: str) -> dict[str, dict]:
    """What ``who`` has on words of this message."""
    return {key: each for key, each in _read(conn, message_id)[0].items() if _ON in key and whose(key) == who and each.get("emoji")}


def place(standing, mark: dict) -> tuple[int, int] | None:
    """Where the words of a mark stand in the shown text now (``message_quotes.places``). None where that is not certain."""
    found = standing(mark["text"])
    return found[mark["nth"]] if len(found) == mark["of"] else None


def _shown_marks(conn: Connection, row: dict, entries: list[tuple[str, dict]], me: str) -> list[dict]:
    """Their words as the message writes them: the page finds a mention by whom it names."""
    source = message_quotes.source(conn, row["session_id"], row["id"])
    if not source or row.get("withdrawn"):
        return []
    standing = message_quotes.places(message_quotes.shown(source))
    return [{"emoji": each["emoji"], "by": "user", **({"mine": True} if whose(key) == me else {}), "text": each["text"], "nth": each["nth"]}
            for key, each in entries if place(standing, each)]


def attach(conn: Connection, rows: Sequence[dict], context=None) -> None:
    """``reactions`` of rows the reader may already see, in the order they were put there, ``marks``, those on some of the
    words, and ``reactions_count``."""
    by_id = {_KEY + row["id"]: row for row in rows if row.get("id")}
    if not by_id:
        return
    r, me = runtime_records.c, person(context)
    for key, raw in conn.execute(select(r.id, r.payload_json).where(r.id.in_(by_id))).all():
        everyone, by_id[key]["reactions_count"] = _people(raw)
        there = [one for one in sorted(everyone.items(), key=lambda one: one[1].get("at") or "") if one[1].get("emoji")]
        shown = [{"emoji": each["emoji"], "by": AGENT if who == AGENT else "user", **({"mine": True} if who == me else {})}
                 for who, each in there if _ON not in who]
        if shown:
            by_id[key]["reactions"] = shown
        if (words := [one for one in there if _ON in one[0]]) and (stand := _shown_marks(conn, by_id[key], words, me)):
            by_id[key]["marks"] = stand
