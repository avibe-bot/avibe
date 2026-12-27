"""A reaction is put on a message at once, and what a person put there is told to the partner a little later.

For some seconds it is still his: changed or taken back meanwhile, the partner hears the last state or nothing.
Then it becomes an input like any other word of his, on the same road, that no page shows and that owes no answer.
What one person puts in one chat in quick succession is told in one input: a list answered by taps wakes nobody four times.
What he writes meanwhile takes it along, ahead of his words.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

from sqlalchemy.engine import Connection

from core.input_admission import InputEnvelope, InputProvenance, InputSender, admit_input
from core.revision_reply_lines import first_line_quote
from storage import message_deliveries as deliveries, message_quotes, message_reactions as reactions
from storage.agent_session_rows import is_bot_session
from storage.messages_service import canonical_message_timestamp
from storage.room_numbers import number_for
from storage.rooms import Place, heard_id, place

#: How long after the last one it is told, and after the first at the latest: (on a message, on some of its words). To hold,
#: select and read the next point takes a hand about twenty seconds (measured on a phone, 2026-12-27).
HOLD_SECONDS = (5.0, 30.0)
TOGETHER_SECONDS = (30.0, 90.0)
#: Marks the input, so that no list of waiting messages shows it as one of his.
INPUT = "reaction"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def target(conn: Connection, chat: str, message_id: str) -> dict | None:
    """A message somebody said in this chat, and has not taken back: the same ones that can be quoted."""
    row = message_quotes.source(conn, chat, message_id)
    return None if not row or json.loads(row["content_json"] or "{}").get("withdrawn") else row


def put(conn: Connection, where: Place, chat: str, message_id: str, who: str, emoji: str | None, *,
        speaker: dict | None = None, words: dict | None = None) -> bool:
    """``who`` has ``emoji`` on this message from now on, or nothing. In a transaction that holds the write lock.

    ``speaker`` says by whom and with what rights the partner is told; without it nobody is. With ``words`` it is an emoji
    on these, and ``who`` the entry for them (``message_reactions.on_words``).
    """
    now = _now()
    entry = {**reactions.held(conn, message_id, who), **(words or {})}
    if entry.get("emoji") == emoji:
        return False
    entry.update(emoji=emoji, at=canonical_message_timestamp(now.isoformat()))
    if entry.get("delivery") and where.person and deliveries.retire_not_written(
            conn, where.person, entry["delivery"], reason="reaction_changed"):
        # It was still waiting: the partner never heard of it, nor of what stood in the same input. That is told anew.
        for mid, key in entry.pop("with", ()):
            other = reactions.held(conn, mid, key)
            if (mid, key) != (message_id, who) and other.get("delivery") == entry["delivery"]:
                other["heard"], other["delivery"] = other.pop("before", None), None
                other["owed"] = _owed(now, speaker, key) if speaker else None
                reactions.write(conn, chat, mid, key, other, other["at"])
        entry["heard"], entry["delivery"] = entry.pop("before", None), None
    first, entry["owed"] = (entry.get("owed") or {}).get("since"), None
    if speaker is not None and where.person and emoji != entry.get("heard"):
        entry["owed"] = _owed(now, speaker, who, first)
    reactions.write(conn, chat, message_id, who, entry, entry["at"])
    return True


def _owed(now: datetime, speaker: dict, key: str, since: str | None = None) -> dict:
    """To be told once it has been his for a while. ``since``: from when on the partner might have heard something of it."""
    return {"due": (now + timedelta(seconds=HOLD_SECONDS[reactions.is_on_words(key)])).isoformat(), "since": since or now.isoformat(), "speaker": speaker}


def put_on_words(conn: Connection, where: Place, chat: str, row: dict, who: str, emoji: str | None, text: str, nth: int, *,
                 speaker: dict | None = None) -> bool | None:
    """``who`` has ``emoji`` on these words of the message, at the ``nth`` place where they stand. None where they do not.

    One for each passage: a passage of his that reaches into these words gives way.
    """
    shown = message_quotes.shown(row)
    standing = message_quotes.places(shown)
    found = standing(text)
    if not 0 <= nth < len(found):
        return None
    start, end = found[nth]
    exact = " ".join(shown.split())[start:end]
    mine = reactions.on_words(who, nth, message_quotes.letters(exact))
    changed = False
    if (old := reactions.held(conn, row["id"], mine)).get("emoji") and not reactions.place(standing, old):
        reactions.write(conn, chat, row["id"], mine, {}, old["at"])  # The words around it have changed since: this is a new one.
    for key, other in reactions.marks(conn, row["id"], who).items() if emoji else ():
        place_ = reactions.place(standing, other)
        if key != mine and place_ and place_[0] < end and start < place_[1]:
            changed |= put(conn, where, chat, row["id"], key, None, speaker=speaker)
    return put(conn, where, chat, row["id"], mine, emoji, speaker=speaker, words={"text": exact, "nth": nth, "of": len(found)}) or changed


def line(conn: Connection, chat: str, row: dict, emoji: str | None, before: str | None, mark: dict | None = None) -> str:
    """``before`` is what the partner believes to stand there: with two lines "put" it would believe in both. ``mark``: the
    entry of an emoji on some of the words. They are named whole, for he may mean each one, and where they stand there more
    than once also which, for ✅ on the second "yes" is no yes to the first."""
    number = number_for(conn, chat, row["id"])
    message = ("your" if row["author"] == "agent" else "the user's") + " message" + (f" {number}" if number else "")
    done = f"took {before} back from" if not emoji else f"changed {before} to {emoji} on" if before else f"put {emoji} on"
    if mark:
        shown = message_quotes.shown(row)
        there = reactions.place(message_quotes.places(shown), mark)
        which = message_quotes.which(shown, *there, mark["nth"], mark["of"]) if there else ""
        return f"The user {done} \"{mark['text'].replace(chr(34), chr(39))}\"{which} in {message}."
    words = first_line_quote(message_quotes.shown(row))
    return f"The user {done} {message}" + (f': "{words}"' if words else ".")


def _waiting(conn: Connection, writes: tuple[str, str] | None = None) -> list[tuple[datetime, str, list[tuple[str, str, dict]]]]:
    """(when, chat, entries) of what each person still owes to be told in each chat: once the last of it is no longer his,
    or now, where he ``writes`` (chat, who)."""
    groups: dict[tuple[str, str], list] = {}
    for chat, message_id, key, entry in reactions.owed(conn):
        groups.setdefault((chat, reactions.whose(key)), []).append((message_id, key, entry))
    out = []
    for (chat, who), entries in groups.items():
        if writes:
            if (chat, who) == writes:
                out.append((_now(), chat, sorted(entries, key=lambda one: one[2]["at"])))
            continue
        dues = [datetime.fromisoformat(entry["owed"]["due"]) for *_, entry in entries]
        since = [datetime.fromisoformat(entry["owed"].get("since") or entry["owed"]["due"]) for *_, entry in entries]
        out.append((min(max(dues), min(since) + timedelta(seconds=TOGETHER_SECONDS[any(reactions.is_on_words(key) for _, key, _ in entries)])), chat, sorted(entries, key=lambda one: one[2]["at"])))
    return out


def next_due(conn: Connection) -> float | None:
    """Seconds until the next is due, not above zero when one is; None when nothing is owed."""
    now = _now()
    return min(((when - now).total_seconds() for when, *_ in _waiting(conn)), default=None)


def tell_due(conn: Connection, writes: tuple[str, str] | None = None) -> tuple[list[dict], float | None]:
    """Turn what is due into inputs, or what this person still owes in this chat, for he ``writes`` there. Returns their
    Deliveries, and the seconds until the next is due."""
    told, wait, waiting = [], None, _waiting(conn, writes)
    now = _now()
    for when, chat, entries in waiting:
        left = (when - now).total_seconds()
        if left > 0:
            wait = left if wait is None else min(wait, left)
            continue
        where, lines, heard = place(conn, chat), [], []
        for message_id, key, entry in entries:
            speaker = entry.pop("owed")["speaker"]
            row = target(conn, chat, message_id)
            if row and where.person:
                entry["before"] = entry.get("heard")
                lines.append(line(conn, chat, row, entry.get("emoji"), entry["before"], entry if "text" in entry else None))
                heard.append((message_id, key, entry))
        if lines:
            delivery = _admit(conn, where, chat, "\n".join(lines), speaker)
            together = [[message_id, key] for message_id, key, _ in heard]
            for *_, entry in heard:
                entry["heard"], entry["delivery"] = entry.get("emoji"), delivery["id"]
                entry["with"] = together
            told.append(delivery)
        for message_id, key, entry in entries:
            reactions.write(conn, chat, message_id, key, entry, entry["at"])
    return told, wait


def _admit(conn: Connection, where: Place, chat: str, text: str, speaker: dict) -> dict:
    from storage import turn_speech

    return admit_input(conn, InputEnvelope(
        session_id=where.person, room_id=where.topic, scope_id=speaker.get("scope_id"),
        sender=InputSender("user", speaker.get("author_id"), speaker.get("author_name")),
        kind="agent_initiated",  # Read, and shown nowhere.
        provenance=InputProvenance(source="web_composer"),
        dispatch_text=text, text=text, metadata={**(speaker.get("metadata") or {}), INPUT: True},
        to_bot=is_bot_session(conn, where.person),
        next_turn=bool(where.topic and not turn_speech.live_marked(conn, where.person)),
        steer_user_input=bool(speaker.get("steer")),
    ), delivery_id=heard_id(chat, deliveries.new_delivery_id())).delivery
