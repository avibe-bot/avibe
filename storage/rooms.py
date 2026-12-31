"""A Session is a person, a room is where words stand.

A partner is one Session with many rooms. Its main chat is the room whose id is
the Session's own; a topic is any further one. Resolve both once, at the door,
and hand each reader the one it asks for: the person owns memory, Turns and the
queue; the room owns the shown words, title, draft and readers.

An input is remembered by the person and shown in the room. In the main chat
that is one Message. In a topic the remembered one carries ``TOPIC_INPUT`` in
its id, which keeps it out of the main chat; the shown one has the plain id,
the only one a page ever sees.
"""
from __future__ import annotations

from dataclasses import dataclass
import json

from sqlalchemy import select
from sqlalchemy.engine import Connection

from storage.agent_session_rows import (
    BOT_SESSION_ID_PREFIX,
    MAIN_BOT_SESSION_ID,
    PARTNER_TOPIC_GLOB,
    bot_handle_for_session,
    is_bot_session,
    is_bot_session_id,
    is_partner_topic,
    visible_bot_session_agent_id,
)
from storage.models import agent_sessions, message_deliveries, messages

TOPIC_INPUT = "topic:"
#: Asked twice in every Turn of a partner, so by an index over what is open, never by all there ever was.
TOPIC_PAGES = """SELECT t.id FROM agent_sessions t
    WHERE t.status = 'active' AND t.visibility = 'topic' AND json_extract(t.metadata_json, '$.partner_agent_id') = ?
    AND EXISTS (SELECT 1 FROM show_pages p WHERE p.session_id = t.id) ORDER BY t.id"""

_VALID_META = "CASE WHEN json_valid(a.metadata_json) THEN a.metadata_json END"
_HANDLE = f"json_extract({_VALID_META}, '$.bot.handle')"
_EXPLICIT_SID = f"json_extract({_VALID_META}, '$.bot.session_id')"
_FROM_CHAT_SID = f"json_extract({_VALID_META}, '$.bot.from_chat.session_id')"
_BOT_SID = f"coalesce(nullif({_EXPLICIT_SID}, ''), '{BOT_SESSION_ID_PREFIX}' || {_HANDLE})"
_BOT_OR_GONE_SID = f"coalesce(nullif({_EXPLICIT_SID}, ''), nullif({_FROM_CHAT_SID}, ''), '{BOT_SESSION_ID_PREFIX}' || {_HANDLE})"
#: For a read over the rooms of many partners, removed ones too. One room is resolved by ``place`` and ``person_of``.
MAIN_CHATS_SQL = f"SELECT '{MAIN_BOT_SESSION_ID}' AS person UNION SELECT {_BOT_SID} FROM agents a WHERE {_HANDLE} IS NOT NULL"
MAIN_CHATS_HANDLES_SQL = (
    f"SELECT '{MAIN_BOT_SESSION_ID}' AS person, 'main' AS handle UNION "
    f"SELECT {_BOT_SID} AS person, CAST({_HANDLE} AS TEXT) AS handle FROM agents a WHERE {_HANDLE} IS NOT NULL"
)
_PARTNER_OF = "json_extract(CASE WHEN json_valid(t.metadata_json) THEN t.metadata_json END, '$.partner_agent_id')"
#: The few partners first, so that who is none pays nothing for all the topics there are.
TOPICS_SQL = f"""SELECT t.id AS topic, CAST({_BOT_OR_GONE_SID} AS TEXT) AS person FROM agents a CROSS JOIN agent_sessions t
    ON t.visibility = 'topic' AND {_PARTNER_OF} = a.id WHERE {_HANDLE} IS NOT NULL
    UNION ALL SELECT t.id, t.id FROM agent_sessions t WHERE t.visibility = 'topic'
    AND NOT EXISTS (SELECT 1 FROM agents a WHERE a.id = {_PARTNER_OF} AND {_HANDLE} IS NOT NULL)"""
#: The partner's own copy ``h`` of the user's words ``m`` in a topic. Older ones are found by the key ``topic_of`` reads.
REMEMBERED_SQL = f"""h.id IN ('{TOPIC_INPUT}' || m.id, (SELECT d.message_id FROM message_deliveries d WHERE d.dedupe_key =
    'avibe:avibe:scope:' || length('avibe::channel::' || m.session_id) || ':avibe::channel::' || m.session_id || ':' || m.native_message_id))"""
#: The same from the other side: ``m`` is such a copy. A partner's own notes and a wake shown nowhere have the mark too.
IS_COPY_SQL = f"""(m.id GLOB '{TOPIC_INPUT}*' AND (EXISTS (SELECT 1 FROM messages s WHERE s.id = substr(m.id, {len(TOPIC_INPUT) + 1}))
    OR EXISTS (SELECT 1 FROM message_deliveries d WHERE d.message_id = m.id
        AND d.dedupe_key GLOB 'avibe:avibe:scope:*:avibe::channel::{PARTNER_TOPIC_GLOB}:*')))"""


@dataclass(frozen=True)
class Place:
    room: str
    #: None when the partner is gone: the room is still read, but nobody hears it.
    person: str | None

    @property
    def topic(self) -> str | None:
        """What a Delivery records: only a room other than the main chat has a name of its own."""
        return self.room if self.room != self.person else None


def place(conn: Connection, address: str) -> Place:
    return Place(address, person_of(conn, address) if is_partner_topic(address) else address)


def person_of(conn: Connection, topic: str, *, gone: bool = False) -> str | None:
    """The permanent Session of the partner who answers here, under its present handle. ``gone``: also when removed."""
    row = conn.exec_driver_sql(
        f"""SELECT a.id, {_BOT_SID}, {_BOT_OR_GONE_SID} FROM agent_sessions t
           JOIN agents a ON a.id = json_extract(t.metadata_json, '$.partner_agent_id')
           WHERE t.id = ? AND t.visibility = 'topic'""", (topic,)).first()
    if not row:
        return None
    if gone:
        return row[2] or None
    return row[1] if row[1] and visible_bot_session_agent_id(conn, row[1]) == row[0] else None


def address_of(session_id: str, *, conn: Connection | None = None) -> str:
    """How a Session's main topic is called: a partner's by its handle, any other's by its own id."""
    if conn is not None:
        return bot_handle_for_session(conn, session_id) or session_id
    return session_id.removeprefix(BOT_SESSION_ID_PREFIX) if is_bot_session_id(session_id) else session_id


def as_called(conn: Connection, session_id: str, address: str) -> str:
    """``ses_vibey`` can be an ordinary chat of the Agent vibey, and goes by its own id too. A partner's is a letter to itself."""
    called = address_of(session_id, conn=conn)
    if address == session_id != called and not is_bot_session(conn, session_id):
        return called
    return address


def spoken_in(session_id: str | None, address: str, *, conn: Connection | None = None) -> str | None:
    """WHO MAY SPEAK WHERE: a Session speaks to a person only in its own topic, a partner also in its further ones.

    The room an address of this Session names, or None: then it names somebody else, whom words reach as a letter.
    Whose a further topic is, ``person_of`` tells.
    """
    if not session_id:
        return None
    if address == address_of(session_id, conn=conn):
        return session_id
    partner = is_bot_session(conn, session_id) if conn is not None else is_bot_session_id(session_id)
    return address if partner and is_partner_topic(address) else None


def open_topic(conn: Connection, person: str | None, topic: object) -> str | None:
    """A topic of this partner that stands in the list: its own, neither it nor its Project put away."""
    from storage import project_access_service

    if not is_partner_topic(topic) or person_of(conn, topic) != person:
        return None
    project = project_access_service.get_session_project_id(conn, topic)
    if project and not project_access_service.is_active_project(conn, project):
        return None
    return conn.scalar(select(agent_sessions.c.id).where(agent_sessions.c.id == topic, agent_sessions.c.status == "active"))


def card_topic(conn: Connection, reader, person: str | None, topic: object) -> str | None:
    """The topic a card stands in, for ``reader``: who asks for it, or who looks at it.

    None is one answer for a topic that is not there and one he may not see. For showing only: what the card
    asks for, grants or wakes stays with the person's Session.
    """
    from storage import project_access_service

    return open_topic(conn, person, topic) if topic and project_access_service.can_read_partner_topic(conn, reader) else None


def card_topic_unnamed(conn: Connection, reader, person: str | None, begun: str | None = None) -> str | None:
    """The topic for a card whose partner named none: where the person it works for spoke last in this Turn, so where he
    waits.

    ``begun`` is the message the Turn of the command began with: a command in the background may outlive that Turn, and
    another one may be running, which then has nothing to do with it. None is the main chat, also when he did not
    speak in the Turn at all, or it began in a chat app, whose message ids are not ours. A mark on a Show Page is
    speaking too; an emoji on a message only where he said nothing else. What somebody else says in the main chat
    meanwhile does not move his card. A Turn that carries on another one, after a wait for the quota or a Retry, has no
    words of his: they stand in that one.
    """
    from core.show_session_events import SHOW_TRIGGER_KIND
    from storage import project_access_service
    from storage.message_deliveries import active_turn
    from storage.message_revisions import work_of
    from storage.resource_access_service import RESOURCE_USER_CONTEXT_METADATA_KEY, resource_user_context_from_metadata
    from vibe.authorization import instance_owner_context, same_person

    if not is_bot_session(conn, person) or not project_access_service.can_read_partner_topic(conn, reader):
        return None
    d, m = message_deliveries.c, messages.c
    if begun:
        turn = conn.scalar(select(d.turn_id).where(d.message_id == begun, d.session_id == person).limit(1))
    else:  # Some backends do not say it.
        turn = (active_turn(conn, person) or {}).get("id")
    if not turn:
        return None
    said = [row for one in work_of(conn, turn) for row in conn.execute(
        select(d.id, d.room_id, d.dedupe_key, m.metadata_json).join(messages, m.id == d.message_id)
        .where(d.turn_id == one, d.state == "accepted",
               (m.author == "user") | ((m.author == "harness") & m.author_name.in_(SHOW_TRIGGER_KIND.values())))
        .order_by(d.turn_position.desc())
    ).mappings()]
    for row, said_by in sorted(((row, json.loads(row["metadata_json"] or "{}")) for row in said),
                               key=lambda each: each[1].get("reaction") is True):
        # Without a snapshot it was said at this machine. One that no longer holds is somebody unknown.
        who = (resource_user_context_from_metadata(said_by) if RESOURCE_USER_CONTEXT_METADATA_KEY in said_by
               else instance_owner_context())
        if project_access_service.manages(who) and same_person(who, reader):
            return open_topic(conn, person, topic_of(row))
    return None


def card_stands_in(conn: Connection, reader, person: str | None, topic: object) -> str | None:
    """What a partner is told: the topic its card stands in, or its handle. None where the reader has no topics to tell of."""
    from storage import project_access_service

    if not is_bot_session(conn, person) or not project_access_service.can_read_partner_topic(conn, reader):
        return None
    return card_topic(conn, reader, person, topic) or bot_handle_for_session(conn, person)


def queue_of(conn: Connection, room: str) -> str | None:
    """The Session whose queue holds what was said here. A removed partner's still does, so the words stay to read."""
    return person_of(conn, room, gone=True) if is_partner_topic(room) else room


def topics_of(conn: Connection, person: str) -> list[str]:
    agent = visible_bot_session_agent_id(conn, person)
    return conn.exec_driver_sql(
        """SELECT id FROM agent_sessions WHERE visibility = 'topic'
           AND json_extract(metadata_json, '$.partner_agent_id') = ? ORDER BY id""", (agent,)).scalars().all() if agent else []


def topic_pages(conn: Connection, person: str) -> list[str]:
    """Those of this partner's open topics that have a Show Page. Only a partner is looked up, by what is open now."""
    agent = visible_bot_session_agent_id(conn, person)
    return conn.exec_driver_sql(TOPIC_PAGES, (agent,)).scalars().all() if agent else []


def topics_of_turn(conn: Connection, turn_id: str) -> list[str]:
    """Every topic whose words this Turn took, or was about to take."""
    d = message_deliveries.c
    rows = conn.execute(select(d.id, d.room_id, d.dedupe_key).where(
        d.turn_id == turn_id, d.id.like(TOPIC_INPUT + "%")).order_by(d.turn_position)).mappings()
    return list(dict.fromkeys(topic for row in rows if (topic := topic_of(row))))


def room_of(delivery) -> str:
    return delivery.get("room_id") or delivery["session_id"]


def topic_of(delivery) -> str | None:
    """The topic of an input, also of one taken in before Deliveries named it: then its key does."""
    if delivery.get("room_id") or not delivery["id"].startswith(TOPIC_INPUT):
        return delivery.get("room_id")
    topic = (delivery.get("dedupe_key") or "").partition(":avibe::channel::")[2].partition(":")[0]
    return topic if is_partner_topic(topic) else None


def shown_id(message_id: str) -> str:
    return message_id.removeprefix(TOPIC_INPUT)


def heard_id(room: str, message_id: str) -> str:
    return TOPIC_INPUT + message_id if is_partner_topic(room) and not message_id.startswith(TOPIC_INPUT) else message_id
