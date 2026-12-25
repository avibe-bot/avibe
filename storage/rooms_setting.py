import json

from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Connection

from storage.agent_session_rows import reserve_write_lock
from storage.models import state_meta
from storage.state_switches import enabled_switches

TOPICS_KEY = "experimental.topics"


def topics_enabled(conn: Connection) -> bool:
    try:
        if not enabled_switches(conn, {TOPICS_KEY}):
            return False
        # A hand-edited row must not override a partner's speech policy.
        from storage import turn_speech

        return not turn_speech.in_use(conn)
    except Exception:
        return False


def set_topics_enabled(conn: Connection, enabled: bool) -> None:
    """Internal switch for legacy topics, not the partner topic list."""
    from storage import turn_speech
    from storage.message_deliveries import turn_now_iso

    if type(enabled) is not bool:
        raise ValueError("enabled must be a boolean")
    reserve_write_lock(conn)
    if enabled and turn_speech.in_use(conn):
        raise ValueError("Turn off partner speech by send and wait for marked Turns to end before enabling experimental.topics.")
    values = dict(value_json=json.dumps({"enabled": enabled}), updated_at=turn_now_iso())
    stmt = insert(state_meta).values(key=TOPICS_KEY, **values)
    conn.execute(stmt.on_conflict_do_update(index_elements=["key"], set_=values))
