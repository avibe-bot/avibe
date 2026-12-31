"""Private one-shot Mail lines. A local queue is not a relay binding."""
from __future__ import annotations

import json
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.engine import Connection

from storage.models import mail_friend_work as work

OPENED = "You have a mailbox now: {address}."
ADDED = "You have another address now: {address}."
ADDED_NOTE = "You have another address now: {address} (note: {note})."
CLOSED = "Your mailbox was closed. `vibe inbox --all` and `vibe outbox --all` still show the letters of the last 30 days."
REMOVED = "Your address {address} was removed."
FRIEND = "New in your user's contacts: {to}."
DECLINED = "Your user did not add {to}."
_AGAIN = "again:"


def _queue(bot: str):
    return dict(backend_origin="", local_instance_id=bot, kind="notice")


def clear(conn: Connection, bot: str) -> None:
    conn.execute(work.delete().filter_by(**_queue(bot)))


def mailbox(conn: Connection, bot: str, template: str, address="", note=None, *, refresh=False) -> None:
    from vibe.mail_cli import _quote_subject

    slot = "mailbox:" + address.partition("@")[0]
    added = slot + ":added"
    prior = work.delete().filter_by(**_queue(bot))
    if template in (OPENED, CLOSED):
        prior = prior.where(work.c.slot.startswith("mailbox:"))
    elif refresh:  # Only an undelivered addition mentions the note.
        prior = prior.filter_by(slot=added)
    else:
        prior = prior.where(work.c.slot.in_((slot, added)))
    if not conn.execute(prior).rowcount and refresh:
        return
    if template == ADDED:
        slot = added
        if note:
            template, note = ADDED_NOTE, _quote_subject(note)
    enqueue(conn, bot, template.format(address=address, note=note), slot=slot)


def enqueue(conn: Connection, bot: str, line: str, *, slot=None, at: str | None = None) -> None:
    from core.mail import _now

    # An empty origin cannot be a pairing. Group by Bot for the indexed
    # notice scan; equal timestamps are FIFO by SQLite's index rowid suffix.
    now, uid = at or _now().isoformat(), str(uuid4())
    conn.execute(work.insert().values(**_queue(bot), slot=slot or uid,
                                      id=uid, created_at=now, due_at=now, payload_json=json.dumps(line)))


def give_back(conn: Connection, bot: str, line: str, at: str) -> None:
    """One that was refused before it was read. It goes in the place it had, and once more only: `given_back` says of the next one that it is such a line."""
    enqueue(conn, bot, line, slot=_AGAIN + str(uuid4()), at=at)


def pending(bot: str):
    return select(work.c.id, work.c.payload_json, work.c.slot).filter_by(**_queue(bot)).order_by(work.c.due_at).limit(1)


def given_back(conn: Connection, bot: str) -> bool:
    row = conn.execute(pending(bot)).first()
    return bool(row and row.slot.startswith(_AGAIN))


def take(conn: Connection, bot: str) -> str | None:
    row = conn.execute(pending(bot)).first()
    if row:
        conn.execute(work.delete().filter_by(id=row.id))
        return json.loads(row.payload_json)
    return None
