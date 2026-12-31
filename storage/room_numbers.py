"""Number visible partner-room rows in the same transaction as their first display."""
from __future__ import annotations

import json
import logging

from sqlalchemy.engine import Connection

from storage.agent_session_rows import is_partner_topic
from storage.optional_step import StepFailed, optional_step


# Room addresses name words, not every line the transcript renders.
WORD_TYPES = frozenset({'user', 'output', 'result'})


def number_for(conn: Connection, room_session_id: str, message_id: str) -> int | None:
    """A number is a reference, not authority. Call only after verifying room access."""
    return conn.exec_driver_sql('''SELECT number FROM agent_messages
        WHERE room_message_id=? AND receiver_session_id=?''', (message_id, room_session_id)).scalar_one_or_none()


def of_web_chat(row) -> bool:
    """A message of a Web chat. A partner's has no Project, any other Session's may have one."""
    return row.get('platform', 'avibe') == 'avibe' and str(row.get('scope_id') or 'avibe::').startswith('avibe::')


def record(conn: Connection, row: dict) -> None:
    """Called only after winning the Message insert or a visibility transition."""
    sid = row.get('session_id')
    if not sid or not of_web_chat(row) or row['type'] not in WORD_TYPES or row['id'].startswith('topic:'):
        return
    try:
        with optional_step(conn):
            number = _allocate(conn, sid, row)
    except StepFailed:
        logging.getLogger(__name__).warning('Room number unavailable for Message=%s', row['id'])
        return
    if number is not None:
        row['number'] = number


def _speaks(conn, sid, row) -> bool:
    """A word said in a Turn that speaks is numbered because of that Turn: the switch can have changed since it began, and
    without a number the word would be refused while its final message is shown to nobody."""
    from storage import turn_speech

    if turn_speech.held_back(conn, sid):
        turn = json.loads(row.get('metadata_json') or '{}').get('turn_id') if row['author'] == 'agent' else None
        if not turn or not turn_speech.marked(conn, turn):
            return False
    return turn_speech.in_web_chat(conn, sid) or turn_speech.chat_app(conn, sid) is not None


def _allocate(conn, sid, row):
    if is_partner_topic(sid):
        sender = conn.exec_driver_sql('''SELECT b.id FROM agent_sessions t
            JOIN agents a ON a.id=json_extract(t.metadata_json,'$.partner_agent_id')
            JOIN agent_sessions b ON b.id=coalesce(nullif(json_extract(a.metadata_json,'$.bot.session_id'),''),
                'ses_'||json_extract(a.metadata_json,'$.bot.handle')) AND b.agent_id=a.id
            WHERE t.id=? AND t.visibility='topic' ''', (sid,)).scalar()
        if not sender:
            return
    elif _speaks(conn, sid, row):
        sender = sid
    else:
        return
    return _insert(conn, sid, row, sender)


def _insert(conn, sid, row, sender):
    # A non-mail state also excludes these references from a previous binary's
    # reverse-address validation. No Agent Run, letter body or waiting work.
    result = conn.exec_driver_sql('''INSERT INTO agent_messages
            (room_message_id, sender_session_id, receiver_session_id, wished, held_state, reply_wanted, created_at)
        SELECT ?, ?, ?, 'room', 'room', 0, ?
        WHERE NOT EXISTS (SELECT 1 FROM agent_messages WHERE room_message_id=? AND receiver_session_id=?)''',
        (row['id'], sender if row['author'] == 'agent' else None, sid, row['created_at'], row['id'], sid))
    return result.lastrowid if result.rowcount else number_for(conn, sid, row['id'])


def reserve(conn: Connection, room: str, message_id: str) -> None:
    """The number of words that are about to be given to a program which keeps its own memory: it reads them only once, so
    their number has to stand above them then. The Message takes it over when the words are taken in."""
    from config.json_time import utc_now_iso_z

    try:
        with optional_step(conn):
            _allocate(conn, room, {'id': message_id, 'author': 'user', 'type': 'user', 'created_at': utc_now_iso_z()})
    except StepFailed:
        logging.getLogger(__name__).warning('Room number unavailable ahead of Message=%s', message_id)


def heard_in_app(conn: Connection, partner: str, delivery_id: str) -> int | None:
    """The number of what somebody says to a partner in a room of a chat app. It has no Message a page shows, so it gets its
    number when it comes in. Without one its line names the room alone, and is answered there."""
    from config.json_time import utc_now_iso_z

    try:
        with optional_step(conn):
            return _insert(conn, partner, {'id': delivery_id, 'author': 'user', 'created_at': utc_now_iso_z()}, None)
    except StepFailed:
        logging.getLogger(__name__).warning('Room number unavailable for Delivery=%s', delivery_id)
        return None


def older(conn: Connection, sid: str, row: dict) -> None:
    """A message from before this chat had numbers goes on the to-do list: it needs one now, to be named by."""
    from storage.rooms import place

    try:
        with optional_step(conn):
            _insert(conn, sid, row, place(conn, sid).person)
    except StepFailed:
        logging.getLogger(__name__).warning('Room number unavailable for older Message=%s', row['id'])


def release(conn: Connection, number: int, message_id: str) -> None:
    conn.exec_driver_sql('DELETE FROM agent_messages WHERE number=? AND room_message_id=? AND sender_session_id IS NULL', (number, message_id))


def give(conn: Connection, sid: str, row: dict) -> None:
    """The number of a word a Session says in a chat app: it is not shown yet, so no display gives it one."""
    if number := _allocate(conn, sid, row):
        row['number'] = number


def promoted(conn: Connection, mid: str) -> None:
    try:
        with optional_step(conn):
            row = conn.exec_driver_sql('''SELECT id, session_id, scope_id, platform, author, type, created_at
                FROM messages WHERE id=?''', (mid,)).mappings().first()
    except StepFailed:
        logging.getLogger(__name__).warning('Room promotion lookup failed for Message=%s', mid)
        return
    if row:
        record(conn, dict(row))


def attach(conn: Connection, rows: list[dict], sid: str | None = None) -> None:
    """One indexed batch for a reader's already-authorized window, never a query per row."""
    by_id = {}
    for row in rows:
        room = sid or row.get('session_id')
        # Find supplies the room explicitly and filters before dropping type.
        eligible = row['type'] in WORD_TYPES if 'type' in row else sid is not None
        if eligible and room and of_web_chat(row):
            by_id[row.get('id') or row['message_id']] = (room, row)
    if not by_id:
        return
    def lookup():
        return conn.exec_driver_sql('''SELECT n.room_message_id, n.receiver_session_id, n.number
            FROM json_each(?) ids CROSS JOIN agent_messages n ON n.room_message_id=ids.value''',
            (json.dumps(list(by_id)),)).all()

    if conn.connection.driver_connection.in_transaction:
        try:
            with optional_step(conn):
                refs = lookup()
        except StepFailed:
            logging.getLogger(__name__).warning('Room numbers unavailable inside transaction')
            return
    else:
        # Do not start a writer, pin a snapshot or catch an uncertain savepoint cleanup.
        try:
            refs = lookup()
        except Exception:
            logging.getLogger(__name__).warning('Room numbers unavailable on read')
            return
    for mid, room, number in refs:
        expected, row = by_id[mid]
        if room == expected:
            row['number'] = number
