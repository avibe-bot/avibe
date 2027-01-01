"""The user's own words on those in Contacts, people and partners alike. They group a list and nothing else follows from them.

Those of the partners here lie in one ``state_meta`` value by the handle, not in the Bot record: an earlier version, and the repair
of the main Bot, write that one anew without what they do not know. Those of somebody outside lie beside his note, one row of
``mail_friend_work`` for each address ("name@number" of another Avibe, an ordinary address in lower case). Earlier versions pass
over both, and nothing of them ever goes out. One is ``{word: when it was first made}``, so every list has them in the order he made them; one that nobody
carries is nowhere, so there is nothing to manage.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
import re
from uuid import uuid4

from sqlalchemy import select, tuple_
from sqlalchemy.dialects.sqlite import insert

from storage.models import mail_friend_work as work, state_meta

KIND = "labels"
HERE = "contacts.labels"
LONGEST = 16  # As the field of the page.
MOST = 20  # On one card.
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]")


def clean(raw: object) -> dict[str, str]:
    """As they were written. What cannot be read is no label, and stops no page."""
    return {word: at for word, at in raw.items() if isinstance(word, str) and isinstance(at, str)} if isinstance(raw, dict) else {}


def _read(text: str | None) -> object:
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


def ordered(labels: dict[str, str]) -> list[str]:
    return sorted(labels, key=lambda word: (labels[word], word))


def _words(raw: object) -> list[str]:
    if not isinstance(raw, list) or len(raw) > MOST or not all(isinstance(word, str) for word in raw):
        raise ValueError("Labels are a list of words.")
    words = [" ".join(word.split()) for word in raw]
    if not all(word and len(word) <= LONGEST and not _CONTROL.search(word) for word in words):
        raise ValueError(f"A label is one line of 1 to {LONGEST} characters.")
    return words


def asked(raw: object) -> tuple[list[str], list[str]]:
    """What a page or a command asks for, ``{"give": [...], "take": [...]}``: a change, so two who write at once lose nothing."""
    if not isinstance(raw, dict) or not raw or raw.keys() - {"give", "take"}:
        raise ValueError("Give or take a label.")
    give, take = _words(raw.get("give", [])), _words(raw.get("take", []))
    if not give and not take:
        raise ValueError("Give or take a label.")
    if {word.casefold() for word in give} & {word.casefold() for word in take}:
        raise ValueError("The same label is given and taken.")
    return give, take


def _in_use(conn) -> dict[str, tuple[str, str]]:
    """Every label there is, however its letters are written: (when it was made, the word)."""
    c, outside, last = work.c, [], None
    # Every one of the few owners of such rows by one look into the key, and of each only its labels: the table also has a row for each quiet letter.
    whose = select(c.backend_origin, c.local_instance_id).order_by(c.backend_origin, c.local_instance_id).limit(1)
    while owner := conn.execute(whose if last is None else whose.where(tuple_(c.backend_origin, c.local_instance_id) > tuple_(*last))).first():
        last = tuple(owner)
        outside += [clean(_read(raw)) for raw in conn.scalars(select(c.payload_json).where(c.backend_origin == last[0], c.local_instance_id == last[1], c.kind == KIND))]
    found: dict[str, tuple[str, str]] = {}
    for labels in (*here(conn).values(), *outside):
        for word, at in labels.items():
            found[word.casefold()] = min((at, word), found.get(word.casefold(), (at, word)))
    return found


def change(conn, before: dict[str, str], raw: object) -> dict[str, str]:
    """``before`` with what is asked for. A label that somebody carries already is that one, not a second one."""
    give, take = asked(raw)
    gone = {word.casefold() for word in take}
    after = {word: at for word, at in before.items() if word.casefold() not in gone}
    has, known, now = {word.casefold() for word in after}, _in_use(conn) if give else {}, datetime.now(timezone.utc).isoformat()
    for word in give:
        if word.casefold() not in has:
            at, word = known.get(word.casefold(), (now, word))
            after[word] = at
            has.add(word.casefold())
    if len(after) > MOST and len(after) > len(before):
        raise ValueError(f"One card has at most {MOST} labels.")
    return after


# Of the partners here


def here(conn) -> dict[str, dict[str, str]]:
    """By the handle, which is never another's. A Bot whose role was removed has them again when it is set anew."""
    raw = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == HERE))
    kept = _read(raw)
    return {handle: clean(labels) for handle, labels in kept.items()} if isinstance(kept, dict) else {}


def edit_here(conn, handle: str, raw: object) -> None:
    kept = here(conn)
    kept[handle] = change(conn, kept.get(handle, {}), raw)
    values = dict(value_json=json.dumps({each: labels for each, labels in kept.items() if labels}, separators=(",", ":")), updated_at=datetime.now(timezone.utc).isoformat())
    conn.execute(insert(state_meta).values(key=HERE, **values).on_conflict_do_update(index_elements=[state_meta.c.key], set_=values))


# Of those outside


def of(conn, scope) -> dict[str, dict[str, str]]:
    """By the address. Also of some who stand in Contacts no more: whoever reads goes by who stands there."""
    return {row.slot: clean(_read(row.payload_json)) for row in conn.execute(select(work.c.slot, work.c.payload_json).filter_by(**scope, kind=KIND))}


def one(conn, scope, slot: str) -> dict[str, str]:
    return clean(_read(conn.scalar(select(work.c.payload_json).filter_by(**scope, kind=KIND, slot=slot))))


def edit(conn, scope, slot: str, raw: object) -> None:
    after = change(conn, one(conn, scope, slot), raw)
    conn.execute(work.delete().filter_by(**scope, kind=KIND, slot=slot))
    if after:
        conn.execute(work.insert().values(**scope, kind=KIND, slot=slot, id=str(uuid4()), created_at=datetime.now(timezone.utc).isoformat(),
                                          payload_json=json.dumps(after, separators=(",", ":"))))


def _at(instance: str):
    return work.c.slot.endswith("@" + instance, autoescape=True)


def rest(conn, scope, now: datetime, lifetime: timedelta, *, slot: str | None = None, instance: str | None = None) -> None:
    """He took somebody out, or everybody there: his words stay a while, should he want him back. `sweep` looks who is there by then."""
    whose = work.c.slot == slot if slot is not None else _at(instance)
    conn.execute(work.update().filter_by(**scope, kind=KIND).where(whose).values(due_at=(now + lifetime).isoformat()))


def forget(conn, scope, *, slot: str | None = None, instance: str | None = None) -> None:
    conn.execute(work.delete().filter_by(**scope, kind=KIND).where(work.c.slot == slot if slot is not None else _at(instance)))


def sweep(conn, scope, now: datetime, standing) -> None:
    """``standing``: whether this one is in Contacts, or was put aside with a block and may come back. He keeps his."""
    due = work.c.due_at <= now.isoformat()
    slots = conn.scalars(select(work.c.slot).filter_by(**scope, kind=KIND).where(due)).all()
    if not slots:
        return
    stands = standing()
    for slot in slots:
        mine = work.c.slot == slot
        if stands(slot):
            conn.execute(work.update().filter_by(**scope, kind=KIND).where(mine).values(due_at=None))
        else:
            conn.execute(work.delete().filter_by(**scope, kind=KIND).where(mine))
