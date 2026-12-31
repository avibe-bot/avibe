"""Whether a topic can end: its partner asks (``vibe topic end``), the user decides with one of two buttons.

The question is a message of the partner in that topic with a row on the user's to-do list (``ends_topic``). It is known by
that row and a button by its place, never by its words, which stand there in the user's language: so nobody changes them, and
one that an earlier version has let its partner change (``end_topic`` is gone from it then) asks something else.
Neither button begins a Turn: the partner reads what became of it above the user's next words, there or in its main chat.
Asked more than once, all of these are one question: one decision settles each that stands.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json

from sqlalchemy import func
from sqlalchemy.engine import Connection

from storage import message_reactions, message_todos, todo_telling
from storage.messages_service import canonical_message_timestamp
from storage.models import messages
from storage.room_numbers import number_for
from vibe.i18n import t

END, GO_ON = 0, 1
#: What the partner is told, as the state of the to-do (``core.todos.line``).
ENDED, GOES_ON = "ended", "goes on"


class NotNow(Exception):
    def __init__(self, code: str, **fields) -> None:
        super().__init__(code)
        self.fields = fields


def question(sentence: str, language: str) -> tuple[str, dict]:
    """The message, and its to-do: with the two buttons, which do not stand in the text, where a sentence could hide or add one."""
    title = t("partnerTopic.end.title", language)
    return f"{title}\n\n{sentence}", {"line": title, "hurry": None, "ends": sentence,
                                      "buttons": (t("partnerTopic.end.yes", language), t("partnerTopic.end.no", language))}


def asks(conn: Connection, room: str, message_id: str) -> dict | None:
    """What this message holds, if it is such a question."""
    row = conn.exec_driver_sql(
        """SELECT m.content_json FROM message_todos t JOIN messages m ON m.id=t.message_id
           WHERE t.message_id=? AND t.n=0 AND t.ends_topic=1 AND t.session_id=?""", (message_id, room)).first()
    content = json.loads(row[0] or "{}") if row else {}
    return content if content.get("end_topic") else None


def asked(conn: Connection, room: str, most: int = -1) -> list[tuple[str, dict]]:
    """The questions of this topic and what their messages hold, the last struck first. By the index of these rows alone."""
    return [(message_id, json.loads(raw or "{}")) for message_id, raw in conn.exec_driver_sql(
        """SELECT t.message_id, m.content_json FROM message_todos t CROSS JOIN messages m ON m.id=t.message_id
           WHERE t.session_id=? AND t.ends_topic=1 ORDER BY t.struck_at DESC LIMIT ?""", (room, most))]


def decided(content: dict) -> bool | None:
    """Whether the user has ended the topic with it; None as long as they have not decided."""
    return (content.get("end_topic") or {}).get("ended")


def stays(conn: Connection, room: str, message_id: str, *, withdrawn: bool) -> bool:
    """Whether this is a question that keeps its words. Until it is decided its partner may still take it back whole."""
    content = asks(conn, room, message_id)
    return content is not None and (not withdrawn or decided(content) is not None)


def make_way(conn: Connection, room: str) -> None:
    """Before it is asked: not while something in this topic waits for the user or has not been struck, nor once more after he
    wanted to go on and has written nothing since. An older question gives way to the new one."""
    from core import reactions
    from core.todos import named

    rows = message_todos.open_in(conn, [room])
    if waiting := [named(room, number_for(conn, room, row["message_id"]), row["n"], conn=conn) for row in rows
                   if row["kind"] != "ending" or not asks(conn, room, row["message_id"])]:
        raise NotNow("open_todos", refs=", ".join(waiting))
    last = next((content for _, content in asked(conn, room, 1)), {})
    if decided(last) is False and not conn.exec_driver_sql(  # A button he pressed somewhere there is nothing he wrote.
            """SELECT 1 FROM messages WHERE session_id=? AND author='user' AND type='user' AND created_at>?
               AND CASE WHEN json_valid(metadata_json) THEN json_extract(metadata_json,'$.quick_reply_for') END IS NULL LIMIT 1""",
            (room, last["end_topic"]["at"])).first():
        raise NotNow("goes_on")
    for row in rows:
        message_todos.strike(conn, row["message_id"], 0, by="moved")
        reactions.forget(conn, room, row["message_id"], todo_telling.key(0))


def mark(conn: Connection, message_id: str, facts: dict) -> dict:
    """What a page knows the question by, beside its words: ``why``, and once it is decided ``ended`` and ``at``."""
    conn.execute(messages.update().where(messages.c.id == message_id).values(
        content_json=func.json_patch(func.coalesce(messages.c.content_json, "{}"), json.dumps({"end_topic": facts}, ensure_ascii=False))))
    return facts


def on_the_list(conn: Connection, context, room: str, message_id: str, waits: bool | None, speaker) -> list[str] | None:
    """He has changed the question's row on his list. Struck there without a button it means that he goes on, and it does not
    stand in the topic unanswered. What is decided stays so. Returns what it settled; None: a change like any other."""
    content = asks(conn, room, message_id)
    if content and decided(content) is not None:
        raise ValueError("already_handled")
    if waits is not False or not content:
        return None
    return press(conn, context, room, message_id, content["quick_replies"][GO_ON], speaker).get("settled")


def press(conn: Connection, context, room: str, message_id: str, choice: str, speaker) -> dict | None:
    """He has pressed a button of such a question, an older one too. None: this message asks something else. In his transaction,
    which holds the write lock. ``speaker`` is asked only where there is a partner to tell."""
    from core import reactions
    from storage import messages_service
    from storage.rooms import place
    from storage.workbench_sessions_service import set_partner_topic_archived

    if (content := asks(conn, room, message_id)) is None:
        return None
    options = content["quick_replies"]
    if (before := decided(content)) is not None:
        return {"outcome": "already_handled", "choice": options[END if before else GO_ON]}
    if choice not in options or not messages_service.set_quick_reply_chosen(conn, room, message_id, choice):
        return {"outcome": "stale"}
    ends, who = options.index(choice) == END, message_reactions.person(context)
    facts = {"ended": ends, "at": canonical_message_timestamp(datetime.now(timezone.utc).isoformat())}
    where, questions = place(conn, room), dict(asked(conn, room))
    settled = [each for each, held in questions.items() if held.get("end_topic") and decided(held) is None]
    for each, held in questions.items():
        # What was still to be told of any of them, this decision outruns: also that he had ended it, before it came back.
        reactions.forget(conn, where.person if decided(held) else room, each, todo_telling.key(0))
    for each in settled:
        message_todos.strike(conn, each, 0, by=who)
        mark(conn, each, facts)
    session = set_partner_topic_archived(conn, room, True, authorization_context=context) if ends else None
    if where.person:
        # He may never write in an ended topic again, so its partner reads that above his next words in the main chat.
        reactions.put(conn, where, where.person if ends else room, message_id, todo_telling.key(0), ENDED if ends else GOES_ON,
                      speaker=speaker(conn, where), words={"who": who, "quiet": True, "room": room})
    return {"outcome": "accepted", "choice": choice, "session": session, "settled": settled}
