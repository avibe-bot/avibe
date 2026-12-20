"""Persist write-time message-envelope state for later open reads."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, exists, select, update
from sqlalchemy.engine import Connection, Engine

from config.json_time import utc_now as _utc_now
from storage.models import messages, session_envelopes

CLOSED_RETENTION_DAYS = 30
DELETE_BATCH_ROWS = 500


def subject_key(value: str) -> str:
    """Return the stable matching key for an envelope subject."""
    return " ".join(str(value or "").casefold().split())


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def record(
    conn: Connection,
    *,
    message_id: str | None,
    session_id: str | None,
    envelope: dict[str, str],
    created_at: str,
) -> None:
    """Apply one author's envelope, closing matching open rows and opening one if named.

    ``message_id`` may be absent for an envelope-only output. Such a turn has no
    visible message row, but its author-side close still takes effect.
    """
    if not session_id:
        return
    if message_id and conn.execute(
        select(session_envelopes.c.message_id).where(session_envelopes.c.message_id == message_id)
    ).first() is not None:
        return

    subject = str(envelope.get("subject") or "")
    subject_key_value = subject_key(subject) if subject else ""
    closes_key = subject_key(str(envelope.get("closes") or ""))
    close_keys = {key for key in (subject_key_value, closes_key) if key}
    if close_keys:
        conn.execute(
            update(session_envelopes)
            .where(session_envelopes.c.session_id == session_id)
            .where(session_envelopes.c.closed_at.is_(None))
            .where(session_envelopes.c.subject_key.in_(close_keys))
            .values(
                closed_at=created_at,
                closed_by="author",
                closed_by_message_id=message_id,
            )
        )
    if not subject or not message_id:
        return
    conn.execute(
        session_envelopes.insert().values(
            message_id=message_id,
            session_id=session_id,
            subject=subject,
            subject_key=subject_key_value,
            expects=envelope.get("expects", "reply"),
            when_=envelope.get("when", "whenever"),
            created_at=created_at,
            closed_at=None,
            closed_by=None,
            closed_by_message_id=None,
        )
    )


def delete_for_session(conn: Connection, session_id: str) -> int:
    """Delete envelope history when a Session is hard-deleted."""
    return int(conn.execute(
        delete(session_envelopes).where(session_envelopes.c.session_id == session_id)
    ).rowcount or 0)


def maintain(engine: Engine, *, now: datetime | None = None, max_batches: int = 4) -> int:
    """Bounded maintenance for closed history and open rows orphaned by messages."""
    cutoff = _iso((now or _utc_now()) - timedelta(days=CLOSED_RETENTION_DAYS))
    removed = 0
    for _ in range(max_batches):
        with engine.begin() as conn:
            ids = select(session_envelopes.c.message_id).where(
                (session_envelopes.c.closed_at.is_not(None) & (session_envelopes.c.closed_at < cutoff))
                | (
                    session_envelopes.c.closed_at.is_(None)
                    & ~exists(select(messages.c.id).where(messages.c.id == session_envelopes.c.message_id))
                )
            ).limit(DELETE_BATCH_ROWS)
            count = conn.execute(
                delete(session_envelopes).where(session_envelopes.c.message_id.in_(ids))
            ).rowcount or 0
        removed += int(count)
        if count < DELETE_BATCH_ROWS:
            break
    return removed
