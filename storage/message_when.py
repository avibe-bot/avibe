"""Session advice is independent of both activity status and conversation resets."""

import logging

from sqlalchemy.engine import Connection

from config.json_time import utc_now
from storage.agent_session_rows import reserve_write_lock
from storage.optional_step import StepFailed, optional_step


def set_when(conn: Connection, sid: str, line: str) -> None:
    trimmed = line.strip()
    if trimmed and (len(trimmed) > 200 or not line.isprintable()):
        raise ValueError('invalid_when')
    reserve_write_lock(conn)
    if not conn.exec_driver_sql("SELECT 1 FROM agent_sessions WHERE id=? AND status='active'", (sid,)).first():
        raise LookupError(sid)
    if not trimmed:
        conn.exec_driver_sql('DELETE FROM session_message_when WHERE session_id=?', (sid,))
        return
    conn.exec_driver_sql('''
        INSERT INTO session_message_when(session_id,line,set_at) VALUES (?,?,?)
        ON CONFLICT(session_id) DO UPDATE SET line=excluded.line,set_at=excluded.set_at
        WHERE line<>excluded.line
    ''', (sid, trimmed, utc_now().isoformat()))


def message_when(conn: Connection, number: int) -> str | None:
    """The envelope already owns the writer. Only the first send since the change gets the advice."""
    try:
        with optional_step(conn):
            return conn.exec_driver_sql('''
                SELECT w.line FROM agent_messages m JOIN session_message_when w ON w.session_id=m.receiver_session_id
                WHERE m.number=? AND m.sender_session_id IS NOT NULL AND NOT EXISTS (
                    SELECT 1 FROM agent_messages p WHERE p.sender_session_id=m.sender_session_id
                      AND p.receiver_session_id=m.receiver_session_id AND p.created_at>=w.set_at AND p.number<m.number)
            ''', (number,)).scalar()
    except StepFailed:
        logging.getLogger(__name__).warning('Advice unavailable for message=%s', number)
        return None
