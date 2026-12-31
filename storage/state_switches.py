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


def _enabled(raw: str) -> bool | None:
    """What it says, None where it cannot be read."""
    try:
        value = json.loads(raw, object_pairs_hook=_unique, parse_constant=int)
    except (TypeError, ValueError, RecursionError):
        return None
    said = value.get("enabled") if isinstance(value, dict) else None
    return said if isinstance(said, bool) else None


def enabled_switches(conn: Connection, keys: set[str]) -> set[str]:
    """One indexed lookup for the requested keys; a malformed setting disables only itself."""
    return _those(conn, keys, True)


def switched_off(conn: Connection, keys: set[str]) -> set[str]:
    """Those of them somebody has switched off, for what is on by default. A malformed setting says nothing."""
    return _those(conn, keys, False)


def _those(conn: Connection, keys: set[str], said: bool) -> set[str]:
    if not keys:
        return set()
    rows = conn.execute(select(state_meta.c.key, state_meta.c.value_json).where(state_meta.c.key.in_(keys)))
    return {key for key, raw in rows if _enabled(raw) is said}
