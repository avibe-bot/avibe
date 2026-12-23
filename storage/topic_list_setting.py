"""The Workbench topic-list opt-in, shared between UI and controller."""
import json
from datetime import datetime, timezone

from sqlalchemy.engine import Connection

KEY = "experimental.topic-list"


def enabled(conn: Connection) -> bool:
    raw = conn.exec_driver_sql("SELECT value_json FROM state_meta WHERE key=?", (KEY,)).scalar()
    try:
        data = json.loads(raw) if raw else None
    except (ValueError, TypeError, RecursionError):
        return False
    return isinstance(data, dict) and data.get("enabled") is True


def update_settings(conn: Connection, patch: dict) -> dict:
    if not isinstance(patch, dict) or set(patch) != {"enabled"} or type(patch["enabled"]) is not bool:
        raise ValueError("invalid_payload")
    conn.exec_driver_sql(
        "INSERT INTO state_meta(key,value_json,updated_at) VALUES (?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at",
        (KEY, json.dumps(patch), datetime.now(timezone.utc).isoformat()),
    )
    return patch
