"""Read live state_meta switches without seeding, repairing or coercing values."""

import json

from sqlalchemy import select
from sqlalchemy.engine import Connection

from storage.models import state_meta


def _unique(pairs: list) -> dict:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Duplicate setting")
    return value


def _enabled(raw: str) -> bool:
    try:
        value = json.loads(raw, object_pairs_hook=_unique, parse_constant=int)
        return isinstance(value, dict) and value.get("enabled") is True
    except (TypeError, ValueError, RecursionError):
        return False


def enabled_switches(conn: Connection, keys: set[str]) -> set[str]:
    """One indexed lookup for the requested keys; a malformed setting disables only itself."""
    if not keys:
        return set()
    rows = conn.execute(select(state_meta.c.key, state_meta.c.value_json).where(state_meta.c.key.in_(keys)))
    return {key for key, raw in rows if _enabled(raw)}
