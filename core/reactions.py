"""A reaction is put on a message at once, and what a person put there is told to the partner a little later.

For ``HOLD_SECONDS`` it is still his: changed or taken back meanwhile, the partner hears the last state or nothing.
Then it becomes an input like any other word of his, on the same road, that no page shows and that owes no answer.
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

HOLD_SECONDS = 5.0
#: Marks the input, so that no list of waiting messages shows it as one of his.
INPUT = "reaction"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def target(conn: Connection, chat: str, message_id: str) -> dict | None:
    """A message somebody said in this chat, and has not taken back: the same ones that can be quoted."""
    row = message_quotes.source(conn, chat, message_id)
    return None if not row or json.loads(row["content_json"] or "{}").get("withdrawn") else row


def put(conn: Connection, where: Place, chat: str, message_id: str, who: str, emoji: str | None, *,
        speaker: dict | None = None) -> bool:
    """``who`` has ``emoji`` on this message from now on, or nothing. In a transaction that holds the write lock.

    ``speaker`` says by whom and with what rights the partner is told; without it nobody is.
    """
    now = _now()
    entry = reactions.held(conn, message_id, who)
    if entry.get("emoji") == emoji:
        return False
    entry.update(emoji=emoji, at=canonical_message_timestamp(now.isoformat()))
    if entry.get("delivery") and where.person and deliveries.retire_not_written(
            conn, where.person, entry["delivery"], reason="reaction_changed"):
        # It was still waiting: the partner never heard of it.
        entry["heard"], entry["delivery"] = entry.pop("before", None), None
    entry["owed"] = None
    if speaker is not None and where.person and emoji != entry.get("heard"):
        entry["owed"] = {"due": (now + timedelta(seconds=HOLD_SECONDS)).isoformat(), "speaker": speaker}
    reactions.write(conn, chat, message_id, who, entry, entry["at"])
    return True


def line(conn: Connection, chat: str, row: dict, emoji: str | None, before: str | None) -> str:
    """``before`` is what the partner believes to stand there: with two lines "put" it would believe in both."""
    number = number_for(conn, chat, row["id"])
    message = ("your" if row["author"] == "agent" else "the user's") + " message" + (f" {number}" if number else "")
    words = first_line_quote(message_quotes.shown(row))
    done = f"took {before} back from" if not emoji else f"changed {before} to {emoji} on" if before else f"put {emoji} on"
    return f"The user {done} {message}" + (f': "{words}"' if words else ".")


def next_due(conn: Connection) -> float | None:
    """Seconds until the next one is due, not above zero when one is; None when nothing is owed."""
    now = _now()
    return min(((datetime.fromisoformat(entry["owed"]["due"]) - now).total_seconds() for *_, entry in reactions.owed(conn)), default=None)


def tell_due(conn: Connection) -> tuple[list[dict], float | None]:
    """Turn what is due into inputs. Returns their Deliveries, and the seconds until the next is due."""
    now, told, wait = _now(), [], None
    for chat, message_id, who, entry in list(reactions.owed(conn)):
        left = (datetime.fromisoformat(entry["owed"]["due"]) - now).total_seconds()
        if left > 0:
            wait = left if wait is None else min(wait, left)
            continue
        speaker = entry.pop("owed")["speaker"]
        row, where = target(conn, chat, message_id), place(conn, chat)
        if row and where.person:
            entry["before"] = entry.get("heard")
            delivery = _admit(conn, where, chat, line(conn, chat, row, entry.get("emoji"), entry["before"]), speaker)
            entry["heard"], entry["delivery"] = entry.get("emoji"), delivery["id"]
            told.append(delivery)
        reactions.write(conn, chat, message_id, who, entry, entry["at"])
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
