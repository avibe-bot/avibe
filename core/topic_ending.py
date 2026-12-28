"""Whether a topic can end: its partner asks (``vibe topic end``), the user decides with one of two buttons.

The question is a message of the partner in that topic with a row on the user's to-do list (``ends_topic``). It is known by
that row and a button by its place, never by its words, which stand there in the user's language. Neither button begins a
Turn: the partner reads what became of it above the user's next words, there or in its main chat.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json

from sqlalchemy import func, select
from sqlalchemy.engine import Connection

from storage import message_reactions, message_todos, todo_telling
from storage.models import message_todos as table, messages
from storage.room_numbers import number_for
from vibe.i18n import t

END, GO_ON = 0, 1
#: What the partner is told, as the state of the to-do (``core.todos.line``).
ENDED, GOES_ON = "ended", "goes on"


class NotNow(Exception):
    def __init__(self, code: str, **fields) -> None:
        super().__init__(code)
        self.fields = fields


def question(sentence: str, language: str) -> tuple[str, str]:
    """The message, and its line on the list."""
    title = t("partnerTopic.end.title", language)
    return f"{title}\n\n{sentence}\n\n---\n[{t('partnerTopic.end.yes', language)}] | [{t('partnerTopic.end.no', language)}]", title


def make_way(conn: Connection, room: str) -> None:
    """Before it is asked: not while something in this topic waits for the user or has not been struck, nor once more after he
    wanted to go on and has written nothing since. An older question gives way to the new one."""
    from core.todos import named

    rows = message_todos.open_in(conn, [room])
    if waiting := [named(room, number_for(conn, room, row["message_id"]), row["n"]) for row in rows if row["kind"] != "ending"]:
        raise NotNow("open_todos", refs=", ".join(waiting))
    last = conn.execute(
        select(table.c.struck_at, messages.c.content_json).join(messages, messages.c.id == table.c.message_id)
        .where(table.c.session_id == room, table.c.ends_topic == 1, table.c.struck_by.not_in((message_reactions.AGENT, "moved")))
        .order_by(table.c.struck_at.desc()).limit(1)).first()
    if last and not conn.execute(select(messages.c.id).where(
            messages.c.session_id == room, messages.c.author == "user", messages.c.type == "user",
            messages.c.created_at > last.struck_at).limit(1)).first():
        raise NotNow("goes_on")
    for row in rows:
        message_todos.strike(conn, row["message_id"], 0, by="moved")


def mark(conn: Connection, message_id: str, facts: dict) -> dict:
    """What a page knows the question by, beside its words: ``why``, and once it is decided ``ended`` and ``at``."""
    conn.execute(messages.update().where(messages.c.id == message_id).values(
        content_json=func.json_patch(func.coalesce(messages.c.content_json, "{}"), json.dumps({"end_topic": facts}, ensure_ascii=False))))
    return facts


def swiped(conn: Connection, context, room: str, message_id: str, speaker) -> None:
    """He has struck the question off his list without pressing a button: so he goes on, and it does not stand there unanswered."""
    options = json.loads(conn.scalar(select(messages.c.content_json).where(messages.c.id == message_id)) or "{}").get("quick_replies") or []
    if len(options) > GO_ON:
        press(conn, context, room, message_id, options[GO_ON], speaker)


def press(conn: Connection, context, room: str, message_id: str, choice: str, speaker) -> dict | None:
    """He has pressed a button of such a question, an older one too. None: this message asks something else. In his transaction,
    which holds the write lock. ``speaker`` is asked only where there is a partner to tell."""
    from core import reactions
    from storage import messages_service
    from storage.rooms import place
    from storage.workbench_sessions_service import set_partner_topic_archived

    row = conn.execute(select(table.c.ends_topic, messages.c.content_json).join(messages, messages.c.id == table.c.message_id).where(
        table.c.message_id == message_id, table.c.n == 0, table.c.session_id == room)).first()
    if not row or not row.ends_topic:
        return None
    options = json.loads(row.content_json or "{}").get("quick_replies") or []
    if choice not in options[:2]:
        return {"outcome": "stale"}
    if not messages_service.set_quick_reply_chosen(conn, room, message_id, choice):
        return {"outcome": "already_handled", "choice": messages_service.get_quick_reply_chosen(conn, room, message_id)}
    ends, who = options.index(choice) == END, message_reactions.person(context)
    for each in {message_id, *(one["message_id"] for one in message_todos.open_in(conn, [room]) if one["kind"] == "ending")}:
        message_todos.strike(conn, each, 0, by=who)
    mark(conn, message_id, {"ended": ends, "at": datetime.now(timezone.utc).isoformat()})
    session = set_partner_topic_archived(conn, room, True, authorization_context=context) if ends else None
    where = place(conn, room)
    if where.person:
        # He may never write in an ended topic again, so its partner reads that above his next words in the main chat.
        reactions.put(conn, where, where.person if ends else room, message_id, todo_telling.key(0), ENDED if ends else GOES_ON,
                      speaker=speaker(conn, where), words={"who": who, "quiet": True, "room": room})
    return {"outcome": "accepted", "choice": choice, "session": session}
