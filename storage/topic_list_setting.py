"""The Workbench topic-list opt-in, shared between UI and controller."""
import json
from threading import Lock
from weakref import WeakKeyDictionary
from datetime import datetime, timezone

from sqlalchemy.engine import Connection, Engine

from storage.agent_session_rows import reserve_write_lock

KEY = "experimental.topic-list"
# Only the UI process publishes the projected events and accepts a PUT. Read
# once on subscription (not per message), update after commit. Never consulted
# for access decisions or writes.
_event_flags = WeakKeyDictionary()
_writer = Lock()


class InvalidSetting(ValueError):
    pass


def events_enabled(engine: Engine) -> bool:
    return _event_flags.get(engine, False)


def subscribe(engine: Engine) -> None:
    with engine.connect() as conn:
        _event_flags.setdefault(engine, enabled(conn))


def apply(engine: Engine, patch: dict) -> dict:
    with _writer:
        with engine.begin() as conn:
            reserve_write_lock(conn)
            result = update_settings(conn, patch)
        _event_flags[engine] = result["enabled"]
    return result


def enabled(conn: Connection) -> bool:
    raw = conn.exec_driver_sql("SELECT value_json FROM state_meta WHERE key=?", (KEY,)).scalar()
    try:
        data = json.loads(raw) if raw else None
    except (ValueError, TypeError, RecursionError):
        return False
    return isinstance(data, dict) and data.get("enabled") is True


def update_settings(conn: Connection, patch: dict) -> dict:
    if not isinstance(patch, dict) or set(patch) != {"enabled"} or type(patch["enabled"]) is not bool:
        raise InvalidSetting("invalid_payload")
    conn.exec_driver_sql(
        "INSERT INTO state_meta(key,value_json,updated_at) VALUES (?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at",
        (KEY, json.dumps(patch), datetime.now(timezone.utc).isoformat()),
    )
    return patch
