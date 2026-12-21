"""Read-only consumers of the independent card and topic switches. Never seed or repair them."""

import json

from sqlalchemy import select
from sqlalchemy.engine import Connection

from storage.models import state_meta
from storage.state_switches import enabled_switches


def topics_enabled(conn: Connection) -> bool:
    try:
        return bool(enabled_switches(conn, {"experimental.topics"}))
    except Exception:
        return False


def _unique(pairs: list) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate setting")
    return obj


def live_room_glob(session_id: str) -> str:
    """Validated Bot Session ids contain no GLOB metacharacters; dot terminates the handle."""
    return f"avibe::channel::{session_id}.*"


def rooms_enabled(conn: Connection) -> bool:
    try:
        raw = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == "experimental.session-whiteboard"))
        value = json.loads(raw, object_pairs_hook=_unique, parse_constant=int)
        return value.get("enabled") is True and value.get("rooms", {}).get("enabled") is True
    except Exception:
        return False
