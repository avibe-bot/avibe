"""Advice is a Session property, independent of activity and conversation resets."""

from datetime import datetime

from sqlalchemy.engine import Connection

from storage.agent_session_rows import reserve_write_lock


def set_when(conn: Connection, sid: str, line: str, now: datetime) -> None:
    if line.strip() and (len(line) > 200 or not line.isprintable()):
        raise ValueError("invalid_when")
    reserve_write_lock(conn)
    if not line.strip():
        conn.exec_driver_sql("DELETE FROM session_message_when WHERE session_id=?", (sid,))
        return
    conn.exec_driver_sql("""
        INSERT INTO session_message_when(session_id,line,set_at)
        SELECT id,?,? FROM agent_sessions WHERE id=? AND status='active'
        ON CONFLICT(session_id) DO UPDATE SET line=excluded.line, set_at=excluded.set_at
        WHERE line<>excluded.line
    """, (line, now.isoformat(), sid))


def message_when(conn: Connection, number: int) -> str | None:
    """Called after numbering and before commit, for either spelling and all timings."""
    return conn.exec_driver_sql("""
        SELECT w.line FROM agent_messages m JOIN session_message_when w ON w.session_id=m.receiver_session_id
        WHERE m.number=? AND m.sender_session_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM agent_messages p WHERE p.sender_session_id=m.sender_session_id
              AND p.receiver_session_id=m.receiver_session_id AND p.created_at>=w.set_at AND p.number<m.number)
    """, (number,)).scalar()
