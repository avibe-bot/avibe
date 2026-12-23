"""Sender-local failure notices. All writes belong to the caller's mailbox transaction."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Iterable

from sqlalchemy import func, select, tuple_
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
    return bool(conn.scalar(select(records.c.id).filter_by(record_type=_unseen(bot)).limit(1)))


def count(conn: Connection, bot: str) -> int:
    return conn.scalar(select(func.count()).select_from(records).filter_by(record_type=_unseen(bot)))


Seen = tuple[str, str]  # unseen record ID and time of failure, not the original send time


def seen(conn: Connection, bot: str, row_id: str) -> list[Seen]:
    key = _key(row_id)
    stamp = conn.scalar(select(records.c.updated_at).filter_by(id=key, record_type=_unseen(bot)))
    return [(key, stamp)] if stamp is not None else []


def pending(conn: Connection, bot: str, limit: int) -> tuple[dict[str, Seen], list[Seen]]:
    """Oldest unseen first. Seek the private sent index only at dates in the notice set."""
    ids, stale = {}, []
    if limit <= 0:
        return ids, stale
    query = select(records.c.id, records.c.created_at, records.c.updated_at).filter_by(
        record_type=_unseen(bot)).order_by(records.c.record_key)
    # A pre-notice binary may have purged some letters. Never tell the caller
    # their identifiers; keep walking until the page is full or the set ends.
    for page in conn.execute(query).partitions(min(limit, 500)):
        candidates = select(letters.c.id).join(mail_outbox, mail_outbox.c.row_id == letters.c.id).where(
            letters.c.from_bot == bot, letters.c.date.in_({m.created_at for m in page}),
            letters.c.route == "outgoing", mail_outbox.c.state == "failed")
        by_key = {_key(uid): uid for uid in conn.scalars(candidates)}
        for member in page:
            if member.id in by_key:
                ids[by_key[member.id]] = (member.id, member.updated_at)
                if len(ids) == limit:
                    return ids, stale
            else:
                stale.append((member.id, member.updated_at))
    return ids, stale


def forget(conn: Connection, bot: str, row_ids: Iterable[str] = (), *, observed: Iterable[Seen] = (), listed=False, stale=()) -> None:
    # Reconciliation already holds the writer. A page or receipt can only
    # acknowledge the generation it read, including on a retry after SQLITE_BUSY.
    def remove(keys, column) -> bool:
        changed = False
        for start in range(0, len(keys), 400):
            result = conn.execute(records.delete().filter_by(record_type=_unseen(bot)).where(
                column.in_(keys[start:start + 400])))
            changed |= bool(result.rowcount)
        return changed

    generation = tuple_(records.c.id, records.c.updated_at)
    changed = remove([_key(row_id) for row_id in row_ids], records.c.id)
    changed |= remove(list(observed), generation)
    cleaned = remove(stale, generation)
    if not changed and not cleaned:
        return
    marker = records.delete().filter_by(id=marker_id(bot))
    if not has_unseen(conn, bot):
        conn.execute(marker)
    elif listed and changed:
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
