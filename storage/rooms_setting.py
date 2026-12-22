from sqlalchemy.engine import Connection

from storage.state_switches import enabled_switches


def topics_enabled(conn: Connection) -> bool:
    try:
        return bool(enabled_switches(conn, {"experimental.topics"}))
    except Exception:
        return False
