"""A reaction is put on a message at once, and what a person put there is told to the partner a little later.

For some seconds it is still his: changed or taken back meanwhile, the partner hears the last state or nothing.
Then it becomes an input like any other word of his, on the same road, that no page shows and that owes no answer.
What one person puts in one chat in quick succession is told in one input: a list answered by taps wakes nobody four times.
What he writes in the chat meanwhile takes it along: the lines stand above his words, in the one input (``along``). There
it can still be changed while his message waits, and if he takes that back it is owed again.

What he does with his to-do list goes the same way (``core.todos``): its entries are kept elsewhere, and say the state of a
to-do where one of these says an emoji. A ``quiet`` one wakes nobody and waits for his next words.
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import json
import logging

from sqlalchemy.engine import Connection

from core.first_prompt import first_words
from core.input_admission import InputEnvelope, InputProvenance, InputSender, admit_input
from core.reaction_emojis import AT_HAND, known
from storage import message_deliveries as deliveries, message_quotes, message_reactions as reactions, todo_telling
from storage.agent_session_rows import is_bot_session
from storage.messages_service import canonical_message_timestamp
from storage.room_numbers import number_for
from storage.rooms import Place, heard_id, place
from storage.workbench_sessions_service import is_session_archived

logger = logging.getLogger(__name__)

#: How long after the last one it is told, and after the first at the latest: (on a message, on some of its words). To hold,
#: select and read the next point takes a hand about twenty seconds (measured on a phone, 2026-12-27).
HOLD_SECONDS = (5.0, 30.0)
TOGETHER_SECONDS = (30.0, 90.0)
#: How often to look what has become of the words it went with.
LOOK_SECONDS = 30.0
#: Marks the input, so that no list of waiting messages shows it as one of his.
INPUT = "reaction"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _kept(key: str):
    """Where the entries of this kind are kept."""
    return reactions if todo_telling.number(key) is None else todo_telling


def _all_owed(conn: Connection, chat: str | None = None) -> list[tuple[str, str, str, dict]]:
    return [*reactions.owed(conn, chat), *todo_telling.owed(conn, chat)]


def _about_target(conn: Connection, chat: str, message_id: str, entry: dict) -> dict | None:
    room = entry.get("room") or chat  # That a topic has ended is told in the main chat, and only while it is so.
    if entry.get("emoji") == "ended" and not is_session_archived(conn, room):
        return None
    return target(conn, room, message_id, gone="who" in entry)  # A to-do stands, and can be waited for, when its message was taken out.


def _whose(key: str, entry: dict) -> str:
    return entry.get("who") or reactions.whose(key)  # A to-do is everybody's: the entry says who changed it last.


def target(conn: Connection, chat: str, message_id: str, *, gone: bool = False) -> dict | None:
    """A message somebody said in this chat, and has not taken back: the same ones that can be quoted.
    ``gone``: also one that was taken out of the chat since."""
    row = message_quotes.source(conn, chat, message_id, gone=gone)
    return None if not row or json.loads(row["content_json"] or "{}").get("withdrawn") else row


def at_hand(conn: Connection, who: str) -> list[str]:
    """The emojis in ``who``'s menu: those used most of late, of two used as often the one used last, and the usual ones
    where there are fewer. One this version does not know falls out. No fault here costs anybody what it comes with."""
    try:
        used = [emoji for each in reactions.used(conn, who) if (emoji := known(each))]
    except Exception:
        logger.warning("Could not read the emojis at hand", exc_info=True)
        used = []
    first = sorted(dict.fromkeys(used), key=lambda emoji: -used.count(emoji))  # In the order of use, which a sort keeps.
    return list(dict.fromkeys([*first, *AT_HAND]))[:len(AT_HAND)]


def put(conn: Connection, where: Place, chat: str, message_id: str, who: str, emoji: str | None, *,
        speaker: dict | None = None, words: dict | None = None, quiet: Callable[[str | None], bool] | None = None) -> bool:
    """``who`` has ``emoji`` on this message from now on, or nothing. In a transaction that holds the write lock.

    ``speaker`` says by whom and with what rights the partner is told; without it nobody is. With ``words`` it is an emoji
    on these, and ``who`` the entry for them (``message_reactions.on_words``). ``quiet`` says, given what the partner believes,
    whether this can wait for his next words.
    """
    now, kept = _now(), _kept(who)
    entry = {**kept.held(conn, message_id, who), **(words or {})}
    if entry.get("emoji") == emoji:
        return False
    entry.update(emoji=emoji, at=canonical_message_timestamp(now.isoformat()))
    believed = _arrived(conn, now, who, entry)
    if (ride := entry.get("rides")) and deliveries.words_of_his(conn, ride["on"]) != "away":
        # Above words of his that nobody has begun with: there it says so now, or nothing.
        ride["emoji"] = emoji
        if emoji == entry.get("heard"):
            entry["rides"] = None
        if quiet:
            entry["quiet"] = quiet(entry.get("heard"))
        kept.write(conn, chat, message_id, who, entry, entry["at"])
        _retell(conn, chat, ride["on"])
        return True
    if entry.get("delivery") and where.person and deliveries.retire_not_written(
            conn, where.person, entry["delivery"], reason="reaction_changed"):
        # It was still waiting: the partner never heard of it, nor of what stood in the same input. That is told anew.
        for mid, key in entry.pop("with", ()):
            other = _kept(key).held(conn, mid, key)
            if (mid, key) != (message_id, who) and other.get("delivery") == entry["delivery"]:
                other["heard"], other["delivery"] = other.pop("before", None), None
                # To-dos are everybody's: what somebody else has done to another one is told as his.
                other["owed"] = _owed(now, other.get("speaker") or speaker, key) if speaker else None
                _kept(key).write(conn, chat, mid, key, other, other["at"])
        entry["heard"], entry["delivery"] = entry.pop("before", None), None
        believed = entry["heard"]
    first, entry["owed"] = (entry.get("owed") or {}).get("since"), None
    if speaker is not None and where.person and emoji != believed:
        entry["owed"] = _owed(now, speaker, who, first)
    if quiet:
        entry["quiet"] = quiet(believed)
    kept.write(conn, chat, message_id, who, entry, entry["at"])
    return True


def forget(conn: Connection, chat: str, message_id: str, key: str) -> None:
    """The partner has changed this itself, so there is nothing to tell it any more. In a transaction that holds the write lock."""
    entry = _kept(key).held(conn, message_id, key)
    if entry:
        _kept(key).write(conn, chat, message_id, key, {}, entry["at"])
    if (ride := entry.get("rides")) and deliveries.words_of_his(conn, ride["on"]) in ("waits", "unsent"):
        _retell(conn, chat, ride["on"])  # What is on its way, or read, stands as it was sent.
    elif entry.get("delivery") and len(entry.get("with") or ()) == 1 and (person := place(conn, chat).person):
        deliveries.retire_not_written(conn, person, entry["delivery"], reason="reaction_changed")  # An input of its own that waits.


def _arrived(conn: Connection, now: datetime, key: str, entry: dict) -> str | None:
    """Where it went with words of his: read with them, or owed again. What the partner believes, or will once they are read."""
    if ride := entry.get("rides"):
        became = deliveries.words_of_his(conn, ride["on"])
        if became == "read":
            entry.update(heard=ride["emoji"], rides=None)
        elif became == "back":
            entry.update(rides=None, owed=_owed(now, ride["speaker"], key) if entry.get("emoji") != entry.get("heard") else None)
        elif became == "away":
            return ride["emoji"]
    return entry.get("heard")


def _retell(conn: Connection, chat: str, delivery_id: str) -> None:
    """The lines above this message of his, as things stand now."""
    riding = [each[1:] for each in _all_owed(conn, chat) if (each[3].get("rides") or {}).get("on") == delivery_id]
    lines = [_about(conn, chat, row, key, entry, entry["rides"]["emoji"]) for message_id, key, entry in sorted(riding, key=lambda one: one[2]["at"])
             if (row := _about_target(conn, chat, message_id, entry))]
    deliveries.tell_above(conn, delivery_id, lines)


def along(conn: Connection, chat: str, who: str) -> tuple[list[str], Callable[[str], None]]:
    """``who`` writes in this chat: the lines about what he still owes there, to stand above his words, and what binds them
    to his message once it is admitted. Also what stood above one that was never sent."""
    now, lines, goes, left = _now(), [], [], set()
    for _, message_id, key, entry in sorted(_all_owed(conn, chat), key=lambda one: one[3]["at"]):
        if _whose(key, entry) != who:
            continue
        entry["heard"] = _arrived(conn, now, key, entry)  # What is on its way he will have read before this.
        ride, row = entry.get("rides"), _about_target(conn, chat, message_id, entry)
        unsent = bool(ride) and deliveries.words_of_his(conn, ride["on"]) == "unsent"
        if row and (entry.get("owed") or unsent):
            lines.append(_about(conn, chat, row, key, entry, entry.get("emoji")))
            goes.append((message_id, key, entry, (ride or entry["owed"])["speaker"]))
            left |= {ride["on"]} if unsent else set()  # Never one on its way: that is as it was sent.

    def bind(delivery_id: str) -> None:
        for message_id, key, entry, speaker in goes:
            entry.update(owed=None, rides={"on": delivery_id, "emoji": entry.get("emoji"), "speaker": speaker})
            _kept(key).write(conn, chat, message_id, key, entry, entry["at"])
        for each in left:
            _retell(conn, chat, each)
    return lines, bind


def _about(conn: Connection, chat: str, row: dict, key: str, entry: dict, emoji: str | None) -> str:
    if (n := todo_telling.number(key)) is not None:
        from core.todos import line as of_a_todo

        return of_a_todo(conn, chat, row, n, emoji, entry.get("heard"))
    return line(conn, chat, row, emoji, entry.get("heard"), entry if "text" in entry else None)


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
    words = first_words(message_quotes.shown(row))
    return f"The user {done} {message}" + (f': "{words}"' if words else ".")


def _waiting(conn: Connection) -> list[tuple[datetime, str, list[tuple[str, str, dict]]]]:
    """(when, chat, entries) of what each person still owes to be told in each chat: once the last of it is no longer his."""
    groups: dict[tuple[str, str, bool], list] = {}
    for chat, message_id, key, entry in _all_owed(conn):
        if not entry.get("rides") and not entry.get("quiet"):
            # Emojis and to-dos never share an input: an earlier version that takes such a one back would know half of it.
            groups.setdefault((chat, _whose(key, entry), _kept(key) is todo_telling), []).append((message_id, key, entry))
    out = []
    for (chat, *_), entries in groups.items():
        dues = [datetime.fromisoformat(entry["owed"]["due"]) for *_, entry in entries]
        since = [datetime.fromisoformat(entry["owed"].get("since") or entry["owed"]["due"]) for *_, entry in entries]
        most = timedelta(seconds=TOGETHER_SECONDS[any(reactions.is_on_words(key) for _, key, _ in entries)])
        out.append((min(max(dues), min(since) + most), chat, sorted(entries, key=lambda one: one[2]["at"])))
    return out


def _riding(conn: Connection) -> list[tuple[str, str, str, dict]]:
    return [each for each in _all_owed(conn) if each[3].get("rides")]


def next_due(conn: Connection) -> float | None:
    """Seconds until there is something to do, not above zero when there is; None when nothing is owed."""
    now, riding = _now(), _riding(conn)
    if any(deliveries.words_of_his(conn, entry["rides"]["on"]) in ("read", "back") for *_, entry in riding):
        return 0.0
    return min([(when - now).total_seconds() for when, *_ in _waiting(conn)] + [LOOK_SECONDS] * bool(riding), default=None)


def tell_due(conn: Connection) -> tuple[list[dict], float | None]:
    """Turn what is due into inputs. Returns their Deliveries, and the seconds until the next is due."""
    now = _now()
    for chat, message_id, key, entry in _riding(conn):
        _arrived(conn, now, key, entry)
        if not entry.get("rides"):
            _kept(key).write(conn, chat, message_id, key, entry, entry["at"])
    told: list[dict] = []
    for when, chat, entries in _waiting(conn):
        if when > now:
            continue
        where, lines, heard = place(conn, chat), [], []
        for message_id, key, entry in entries:
            speaker = entry.pop("owed")["speaker"]
            row = _about_target(conn, chat, message_id, entry)
            if row and where.person:
                lines.append(_about(conn, chat, row, key, entry, entry.get("emoji")))
                entry["before"] = entry.get("heard")
                heard.append((message_id, key, entry))
        if lines:
            delivery = _admit(conn, where, chat, "\n".join(lines), speaker)
            together = [[message_id, key] for message_id, key, _ in heard]
            for _, key, entry in heard:
                if _kept(key) is todo_telling:
                    entry["speaker"] = speaker
                entry["heard"], entry["delivery"] = entry.get("emoji"), delivery["id"]
                entry["with"] = together
            told.append(delivery)
        for message_id, key, entry in entries:
            _kept(key).write(conn, chat, message_id, key, entry, entry["at"])
    return told, next_due(conn)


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
