"""The files of a letter that wait to go up (mail contract, part F, 11 to 15). The letter waits for them in a state of its own, ``files``, which no older
version takes, and becomes one like every other when avibe.bot has said that all of them lie there (``core/mail_goes_up_lane.py``).

They stand beside the letter in the work table, under the pairing it was written in: how it names each, where each lies on this computer, and what it was
when the letter was written. How much of it has gone is there for the page alone.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

from sqlalchemy import select

from core import mail_friends
from core.mail_sources import Source
from storage.models import mail_friend_work as work, mail_outbox as outbox

KIND, STATE = "goes_up", "files"
OPEN = False  # Asleep, until what goes up can also come down.
TRIED_FOR = timedelta(days=7)


@dataclass(frozen=True)
class Parcel:
    """The files of a letter that is about to be written: how it names them, and where each lies on this computer."""

    uid: str
    names: tuple[str, ...]
    sources: tuple[Source, ...]


@dataclass(frozen=True)
class Row:
    uid: str
    created_at: str
    due_at: str
    said: dict
    state: str | None
    letter_id: str | None
    target_id: str | None
    stranger: bool

    @property
    def left(self) -> int:
        return sum(each["size"] for each in self.said["files"]) - self.said["gone"]

    def source(self, n: int) -> Source:
        each = self.said["files"][n]
        return Source(each["path"], each["size"], each["sha256"], tuple(each["sums"]))


def keep(conn, scope: dict, parcel: Parcel, now: datetime) -> None:
    """In the transaction that writes the letter."""
    files = [dict(asdict(source), name=name) for name, source in zip(parcel.names, parcel.sources)]
    mail_friends._put(conn, scope, KIND, parcel.uid, dict(files=files, until=(now + TRIED_FOR).isoformat(), gone=0, tries=0, why=None), now, due=now)
    mail_friends.changed(conn)


def payload(conn, scope: dict, uid: str) -> dict | None:
    raw = conn.scalar(select(work.c.payload_json).filter_by(**scope, kind=KIND, slot=uid).where(work.c.due_at.is_not(None)))
    return json.loads(raw) if raw else None


def save(conn, scope: dict, uid: str, said: dict, due: datetime) -> None:
    conn.execute(work.update().filter_by(**scope, kind=KIND, slot=uid).values(payload_json=json.dumps(said, separators=(",", ":")), due_at=due.isoformat()))
    conn.execution_options(mail_friends_changed=True)


def next_state(conn, scope: dict, uid: str, now: datetime) -> str:
    """After his yes: the days in which its files have to go up begin with it."""
    said = payload(conn, scope, uid)
    if said is None:
        return "waiting"
    save(conn, scope, uid, dict(said, until=(now + TRIED_FOR).isoformat()), now)
    return STATE


def all_there(conn, scope: dict, uid: str, key_id: str, now: datetime) -> bool:
    """avibe.bot has said that all of it lies there. From here on it is a letter like every other, and its day begins."""
    said, stamp = payload(conn, scope, uid), now.isoformat()
    if said is None or conn.execute(outbox.update().filter_by(**scope, row_id=uid, state=STATE).values(state="waiting", queued_at=stamp, waiting_since=stamp)).rowcount != 1:
        return False
    save(conn, scope, uid, dict(said, key_id=key_id, gone=sum(each["size"] for each in said["files"]), tries=0, why=None), now)
    return True


def again(conn, scope: dict, uid: str, key_id: str, now: datetime) -> bool:
    """Its files are sealed for a key that the receiver has no more, and it has never been tried: they go up once more. The one way back."""
    said = payload(conn, scope, uid)
    if said is None or said.get("key_id") in (None, key_id):
        return False
    conn.execute(outbox.update().filter_by(**scope, row_id=uid, state="waiting", attempted_at=None).values(state=STATE, sealed=None, sealed_for=None, sealed_at=None))
    save(conn, scope, uid, dict(said, key_id=None, gone=0, until=(now + TRIED_FOR).isoformat()), now)
    return True


def rows(conn, scope: dict) -> list[Row]:
    o, w = outbox.c, work.c
    found = conn.execute(select(w.slot, w.created_at, w.due_at, w.payload_json, o.state, o.letter_id, o.target_id, o.stranger).select_from(
        work.outerjoin(outbox, o.row_id == w.slot)).where(
        w.kind == KIND, w.due_at.is_not(None), *(w[key] == value for key, value in scope.items()))).all()
    return [Row(row.slot, row.created_at, row.due_at, json.loads(row.payload_json), row.state, row.letter_id, row.target_id, bool(row.stranger)) for row in found]


def orphans(scope: dict):
    """Its files are not known here any more: an older version has cleared them away, or a reset has."""
    return select(outbox.c.row_id).filter_by(**scope, state=STATE).where(~select(work.c.id).where(
        work.c.kind == KIND, work.c.slot == outbox.c.row_id, work.c.due_at.is_not(None), *(work.c[key] == value for key, value in scope.items())).exists())
