"""Persist write-time message-envelope state for later open reads."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import unicodedata

from sqlalchemy import bindparam, delete, exists, func, select, tuple_, update
from sqlalchemy.engine import Connection, Engine

from config.json_time import utc_now as _utc_now
from storage.models import messages, session_envelopes

CLOSED_RETENTION_DAYS = 30
DELETE_BATCH_ROWS = 500


def _clean_subject_value(value: str) -> str:
    return " ".join("".join(
        char
        for char in str(value or "")
        if char.isspace()
        or not (
            unicodedata.category(char) in {"Cc", "Cs", "Co"}
            or (unicodedata.category(char) == "Cf" and char not in {"\u200c", "\u200d"})
        )
    ).split())


def subject_key(value: str) -> str:
    """Return the stable matching key for an envelope subject."""
    return _clean_subject_value(value).casefold()


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def record(
    conn: Connection,
    *,
    message_id: str | None,
    session_id: str | None,
    envelope: dict[str, str],
    created_at: str,
    allow_open: bool = True,
    close_witness_id: str | None = None,
) -> bool | None:
    """Apply one envelope and return the explicit close result, if requested.

    ``message_id`` may be absent for an envelope-only output. Such a turn has no
    visible message row, but its author-side close still takes effect.
    """
    if not session_id:
        return False if envelope.get("closes") else None
    if message_id and conn.execute(
        select(session_envelopes.c.message_id).where(session_envelopes.c.message_id == message_id)
    ).first() is not None:
        return

    # Without a committed message a silent output cannot supersede a subject:
    # only its explicit close is actionable.
    subject = envelope.get("subject", "") if (message_id and allow_open) else ""
    subject_key_value = subject_key(subject)
    closes_key = subject_key(envelope.get("closes", ""))
    close_keys = {key for key in (subject_key_value, closes_key) if key}
    matched = None
    if close_keys:
        closed = conn.execute(
            update(session_envelopes)
            .where(session_envelopes.c.session_id == session_id)
            .where(session_envelopes.c.closed_at.is_(None))
            .where(session_envelopes.c.created_at <= created_at)
            .where(session_envelopes.c.subject_key.in_(close_keys))
            .values(
                closed_at=created_at,
                closed_by="author",
                # Silent tool calls keep per-call evidence on their model response,
                # not in a display envelope shared by the entire response.
                closed_by_message_id=message_id or close_witness_id,
            )
            .returning(session_envelopes.c.subject_key)
        ).scalars().all()
        # Rowcount conflates a same-subject update with the requested close.
        # Measure only keys actually closed in this transaction.
        if closes_key:
            matched = closes_key in closed
            if message_id:
                conn.execute(update(messages).where(messages.c.id == message_id).values(
                    content_json=func.json_set(
                        messages.c.content_json, "$.envelope.closes_matched", func.json("true" if matched else "false"),
                    ),
                ))
    if not subject or not message_id:
        return matched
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
    return matched


def delete_for_session(conn: Connection, session_id: str) -> int:
    """Delete envelope history when a Session is hard-deleted."""
    return int(conn.execute(
        delete(session_envelopes).where(session_envelopes.c.session_id == session_id)
    ).rowcount or 0)


def maintain(
    engine: Engine, *, cursor: tuple[str, str] | None = None, now: datetime | None = None,
) -> tuple[str, str] | None:
    """Inspect at most one page each of closed and open rows per worker tick.

    The controller keeps the last inspected open key, even when no rows were
    deleted. Restarting or reaching the end simply restarts the sweep.
    """
    cutoff = _iso((now or _utc_now()) - timedelta(days=CLOSED_RETENTION_DAYS))
    c = session_envelopes.c
    missing = ~exists(select(messages.c.id).where(messages.c.id == c.message_id))
    open_page = select(c.created_at, c.message_id, missing.label("orphan")).where(c.closed_at.is_(None))
    if cursor:
        open_page = open_page.where(tuple_(c.created_at, c.message_id) > cursor)
    with engine.connect() as conn:
        page = conn.execute(open_page.order_by(c.created_at, c.message_id).limit(DELETE_BATCH_ROWS)).all()
        expired = conn.execute(
            select(c.message_id).where(c.closed_at < cutoff).order_by(c.closed_at).limit(DELETE_BATCH_ROWS)
        ).scalars().all()
    # Only primary-key candidates can be visited under the writer lock. Recheck
    # eligibility there so a concurrent close or restore cannot lose a live row.
    by_id = delete(session_envelopes).where(c.message_id == bindparam("candidate"))
    orphans = [{"candidate": row.message_id} for row in page if row.orphan]
    if expired or orphans:
        with engine.begin() as conn:
            if expired:
                conn.execute(by_id.where(c.closed_at < cutoff), [{"candidate": key} for key in expired])
            if orphans:
                conn.execute(by_id.where(c.closed_at.is_(None), missing), orphans)
    return (page[-1].created_at, page[-1].message_id) if len(page) == DELETE_BATCH_ROWS else None
