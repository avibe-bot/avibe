"""Sender-local failure notices. All writes belong to the caller's mailbox transaction."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Iterable

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Connection

from storage.models import runtime_records as records

WAITING = "mail_failure_waiting"
DELIVERED = "mail_failure_delivered"


def marker_id(bot: str) -> str:
    return f"mail_failure:{bot}"


def _unseen(bot: str) -> str:
    return f"mail_unseen:{bot}"


def _key(row_id: str) -> str:
    # Runtime records aren't private mail history. Never put a local or wire
    # letter ID, correspondent, reason or letter content in a notice record.
    return hashlib.sha256(row_id.encode()).hexdigest()


def count(conn: Connection, bot: str) -> int:
    # The (record_type, record_key) range contains only still-unseen failures.
    return conn.scalar(select(func.count()).select_from(records).filter_by(record_type=_unseen(bot)))


def forget(conn: Connection, bot: str, row_ids: Iterable[str], *, listed: bool = False) -> None:
    keys = [_key(row_id) for row_id in row_ids]
    changed = False
    for start in range(0, len(keys), 500):
        result = conn.execute(records.delete().filter_by(record_type=_unseen(bot)).where(
            records.c.record_key.in_(keys[start:start + 500])))
        changed |= bool(result.rowcount)
    if not changed:
        return
    marker = records.delete().filter_by(id=marker_id(bot))
    if not conn.scalar(select(records.c.id).filter_by(record_type=_unseen(bot)).limit(1)):
        conn.execute(marker)
    elif listed:
        # A partial listing permits a *new* failure to start another cycle.
        # Do not send a reminder just because older rows were outside the page.
        conn.execute(marker.filter_by(record_type=DELIVERED))


def reconcile(conn: Connection, query, *, failed_at: str | None = None) -> None:
    """Add first failures or drop overturned / purged ones, grouped by local sender."""
    for page in conn.execute(query).partitions(500):
        grouped = defaultdict(list)
        for bot, row_id in page:
            grouped[bot].append(row_id)
        for bot, ids in grouped.items():
            if failed_at is None:
                forget(conn, bot, ids)
                continue
            # Separate indexed membership from the one-per-Bot delivery marker:
            # acknowledging a page never rewrites a growing list of history.
            common = dict(payload_json="{}", created_at=failed_at, updated_at=failed_at)
            conn.execute(insert(records).on_conflict_do_nothing(index_elements=["id"]), [
                dict(id=f"mail_unseen:{key}", record_type=_unseen(bot), record_key=key, **common)
                for key in map(_key, ids)
            ])
            conn.execute(insert(records).values(id=marker_id(bot), record_type=WAITING, record_key=bot, **common)
                         .on_conflict_do_nothing(index_elements=["id"]))
