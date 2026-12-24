"""Private one-shot Mail lines. A local queue is not a relay binding."""
from __future__ import annotations

import json
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.engine import Connection

from storage.models import mail_friend_work as work

OPENED = "You have a mailbox now: {address}."
CLOSED = "Your mailbox is closed. You can still read your letters."
REMOVED = "Your address {address} was removed."
FRIEND = "New friend: {to}. You can write to each other."
DECLINED = "Your user did not add {to}."
UNANSWERED = "{to} has not answered the request."


def enqueue(conn: Connection, bot: str, line: str) -> None:
    from core.mail import _now

    # An empty origin cannot be a pairing. Group by Bot for the indexed
    # notice scan; equal timestamps are FIFO by SQLite's index rowid suffix.
    now, uid = _now().isoformat(), str(uuid4())
    conn.execute(work.insert().values(backend_origin="", local_instance_id=bot, kind="notice", slot=uid,
                                      id=uid, created_at=now, due_at=now, payload_json=json.dumps(line)))


def pending(bot: str):
    return select(work.c.id, work.c.payload_json).filter_by(
        backend_origin="", local_instance_id=bot, kind="notice").order_by(work.c.due_at).limit(1)


def take(conn: Connection, bot: str) -> str | None:
    row = conn.execute(pending(bot)).first()
    if row:
        conn.execute(work.delete().filter_by(id=row.id))
        return json.loads(row.payload_json)
    return None
