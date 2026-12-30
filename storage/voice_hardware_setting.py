"""The Experimental switch for voice hardware (Settings › Experimental), instance-wide."""

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Connection

from storage.models import state_meta

PENDING_KEY = "experimental.voice_hardware.cores3.pending.v1"
_ENABLED_KEY = "experimental.voice_hardware.enabled"
_DESIRED_RUNNING_PREFIX = "experimental.voice_hardware.desired_running."


def _desired_running_key(model: str) -> str:
    return _DESIRED_RUNNING_PREFIX + model


def enabled(conn: Connection) -> bool:
    """Only the stored JSON boolean true turns it on; an absent row is off."""
    return conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == _ENABLED_KEY)) == "true"


def enabled_stamp(conn: Connection) -> str | None:
    """An extra invalidation hint for older writers, never proof of continuity."""
    return conn.scalar(select(state_meta.c.updated_at).where(
        state_meta.c.key == _ENABLED_KEY, state_meta.c.value_json == "true"))


def set_enabled(conn: Connection, value: bool) -> None:
    if not isinstance(value, bool):
        raise ValueError("enabled must be a boolean")
    if not value:
        conn.execute(state_meta.delete().where(state_meta.c.key == PENDING_KEY))
    stmt = insert(state_meta).values(
        key=_ENABLED_KEY,
        value_json="true" if value else "false",
        updated_at=datetime.now(timezone.utc).isoformat(),
    )
    conn.execute(stmt.on_conflict_do_update(
        index_elements=[state_meta.c.key],
        set_={"value_json": stmt.excluded.value_json, "updated_at": stmt.excluded.updated_at},
        # An already enabled row still has the same recovery scope.
        where=state_meta.c.value_json.is_not("true") if value else None,
    ))


def desired_running(conn: Connection, model: str) -> bool | None:
    """Return the durable listener intent, or None for a released row with no intent yet.

    Unknown values fail closed. Startup may migrate only the genuinely absent case after it has
    independently confirmed an installed, paired device.
    """
    value = conn.scalar(
        select(state_meta.c.value_json).where(state_meta.c.key == _desired_running_key(model))
    )
    if value is None:
        return None
    return value == "true" if value in {"true", "false"} else False


def set_desired_running(conn: Connection, model: str, value: bool) -> None:
    if not isinstance(value, bool):
        raise ValueError("desired_running must be a boolean")
    stmt = insert(state_meta).values(
        key=_desired_running_key(model),
        value_json="true" if value else "false",
        updated_at=datetime.now(timezone.utc).isoformat(),
    )
    conn.execute(stmt.on_conflict_do_update(
        index_elements=[state_meta.c.key],
        set_={"value_json": stmt.excluded.value_json, "updated_at": stmt.excluded.updated_at},
    ))
