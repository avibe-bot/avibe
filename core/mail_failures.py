"""Sender-local failure notices. All writes belong to the caller's mailbox transaction."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Iterable

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Connection

from storage.models import mail_letters as letters, mail_outbox, runtime_records as records

WAITING = "mail_failure_waiting"
DELIVERED = "mail_failure_delivered"


def marker_id(bot: str) -> str:
    return f"mail_failure:{bot}"


def _unseen(bot: str) -> str:
    return f"mail_unseen:{bot}"


def _key(row_id: str) -> str:
    # Runtime records aren't private mail history. Never put a local or wire
    # letter ID, correspondent, reason or letter content in a notice record.
    return "mail_unseen:" + hashlib.sha256(row_id.encode()).hexdigest()


def has_unseen(conn: Connection, bot: str) -> bool:
    return bool(pending(conn, bot, first=True))


def count(conn: Connection, bot: str) -> int:
    return len(pending(conn, bot))


def arrived(conn: Connection, bot: str) -> int:
    """How many of them did arrive, only that nobody fetched some of their files."""
    ids = pending(conn, bot)
    return sum(conn.scalar(select(func.count()).select_from(mail_outbox).where(mail_outbox.c.row_id.in_(ids[at:at + 500]), mail_outbox.c.state != "failed"))
               for at in range(0, len(ids), 500))


def pending(conn: Connection, bot: str, *, first=False) -> list[str]:
    """Resolve only the dates in the private notice set, never the full sent history."""
    from core.mail import numbered
    from core.mail_enclosed import unfetched

    ids = []
    query = select(records.c.id, records.c.created_at).filter_by(record_type=_unseen(bot))
    with conn.execute(query) as notices:
        for page in notices.partitions(500):
            # Earlier versions could leave debt for unnumbered or purged letters.
            keys = {m.id for m in page}
            candidates = numbered(bot, False).where(letters.c.date.in_({m.created_at for m in page}),
                                                     (mail_outbox.c.state == "failed") | unfetched(letters.c))
            ids.extend(uid for uid in conn.scalars(candidates) if _key(uid) in keys)
            if first and ids:
                break
    return ids


def forget(conn: Connection, bot: str, row_ids: Iterable[str], *, listed: bool = False) -> None:
    keys = [_key(row_id) for row_id in row_ids]
    changed = False
    for start in range(0, len(keys), 500):
        result = conn.execute(records.delete().filter_by(record_type=_unseen(bot)).where(
            records.c.id.in_(keys[start:start + 500])))
        changed |= bool(result.rowcount)
    if not changed:
        return
    marker = records.delete().filter_by(id=marker_id(bot))
    if not has_unseen(conn, bot):
        conn.execute(marker)
    elif listed:
        # A real look, not a stale page or delivery, permits one more notice.
        rearmed = conn.execute(records.update().filter_by(id=marker_id(bot), record_type=DELIVERED).values(
            record_type=WAITING, payload_json="{}"))
        if rearmed.rowcount:
            conn.execution_options(mail_notice_wake=True)


def reconcile(conn: Connection, query, *, failed_at: str | None = None) -> None:
    """Add first failures or drop overturned / purged ones, grouped by local sender."""
    for page in conn.execute(query).partitions(500):
        grouped = defaultdict(list)
        for bot, row_id, date in page:
            grouped[bot].append((row_id, date))
        for bot, rows in grouped.items():
            if failed_at is None:
                forget(conn, bot, (row_id for row_id, _ in rows))
                continue
            # The receipt crosses into failed after this reconciliation. A delivered
            # marker owed only to historical rows must not suppress the first new one.
            if not has_unseen(conn, bot):
                conn.execute(records.delete().filter_by(id=marker_id(bot)))
            # Use the letter's creation time for the sent-index seek and order.
            # The opaque key disambiguates letters written at the same instant.
            conn.execute(insert(records).on_conflict_do_nothing(index_elements=["id"]), [
                dict(id=key, record_type=_unseen(bot), record_key=f"{date}/{key}",
                     payload_json="{}", created_at=date, updated_at=failed_at)
                for key, date in ((_key(uid), stamp) for uid, stamp in rows)
            ])
            armed = conn.execute(insert(records).values(id=marker_id(bot), record_type=WAITING, record_key=bot,
                                 payload_json="{}", created_at=failed_at, updated_at=failed_at)
                                 .on_conflict_do_nothing(index_elements=["id"]))
            if armed.rowcount:
                conn.execution_options(mail_notice_wake=True)
