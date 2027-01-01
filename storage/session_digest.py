"""What is left of the Session status cards: clearing a stored one, and pruning their runs."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy.engine import Connection


def invalidate(conn: Connection, sid: str) -> None:
    """Drop the old conversation's answer and fence pending finishes, keeping the paid window."""
    conn.exec_driver_sql("UPDATE session_status SET digest_json=NULL, status='failed', error='stale_request' "
                         "WHERE session_id=?", (sid,))


_PRUNE_RUNS = '''DELETE FROM session_digest_runs WHERE rowid IN (
    SELECT rowid FROM session_digest_runs WHERE started_at < ? ORDER BY started_at LIMIT 500
)'''


def maintain_runs(engine, *, now: datetime | None = None) -> int:
    """Prune one indexed page per maintenance tick, not an unbounded writer transaction."""
    cutoff = ((now or datetime.now(timezone.utc)).astimezone(timezone.utc) - timedelta(days=90)).isoformat()
    with engine.begin() as conn:
        return int(conn.exec_driver_sql(_PRUNE_RUNS, (cutoff,)).rowcount or 0)
