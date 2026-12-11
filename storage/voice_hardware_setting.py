"""The Experimental switch for voice hardware (Settings › Experimental), instance-wide."""

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Connection

from storage.models import state_meta

_KEY = "experimental.voice_hardware.enabled"


def enabled(conn: Connection) -> bool:
    """Only the stored JSON boolean true turns it on; an absent row is off."""
    return conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == _KEY)) == "true"


def set_enabled(conn: Connection, value: bool) -> None:
    if not isinstance(value, bool):
        raise ValueError("enabled must be a boolean")
    stmt = insert(state_meta).values(
        key=_KEY,
        value_json="true" if value else "false",
        updated_at=datetime.now(timezone.utc).isoformat(),
    )
    conn.execute(stmt.on_conflict_do_update(
        index_elements=[state_meta.c.key],
        set_={"value_json": stmt.excluded.value_json, "updated_at": stmt.excluded.updated_at},
    ))
