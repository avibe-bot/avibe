"""People with an ordinary mail address in his Contacts. He alone puts them there, and nobody is asked or told.

An entry is one address, without case. It holds what he calls them and nothing that came by mail but
the name a stranger gave himself, which he saw when he added him.
"""
from __future__ import annotations

import json
import re

from sqlalchemy import func, select

from core import contact_labels, mail, mail_friends, mail_quiet
from core.mail import MailError
from core.mail_outside import NOBODY, domain_address, person
from storage.models import mail_friend_work as work, mail_letters as letters, mail_peer_refs as refs

KIND = "outside"
SOUND = ("domain", "no_rule")  # What a letter of a known address must be to count as his.


def ordinary(address: object) -> str | None:
    """The address as he may have typed it, if it is an ordinary one."""
    text = address.strip() if isinstance(address, str) else ""
    # "=?" begins an encoded word: some programs would read another address in it than stands here.
    # No domain ends in a number: `x@1.2.3.4` is a machine, and nobody takes a mail for one.
    return text if text.isascii() and "=?" not in text and domain_address(text) and re.search("[A-Za-z]", text.rpartition(".")[2]) and person(text) != NOBODY else None


def _sound(scope, address: str):
    c = letters.c
    return select(c.id).join(refs, refs.c.row_id == c.id).where(
        *(refs.c[k] == v for k, v in scope.items()), c.route == "incoming", refs.c.peer_instance_id == person(address),
        func.lower(c.from_addr) == address.lower(), func.json_extract(c.outside, "$.proof").in_(SOUND))


def entry(row, dealings=(), proof=None, labels=None) -> dict:
    """In the shape of a friend, so that his list and his card are one. `outside` tells them apart."""
    data = json.loads(row.payload_json)
    return dict(id=row.id, avibe=data["address"].rpartition("@")[2], address=data["address"], name=data.get("nickname") or data.get("name"),
                named=bool(data.get("nickname")), remark=data.get("remark"), since=row.created_at, state="friend",
                added_by=dict(kind="owner", bot=None), key_changed=None, same_owner=None, key_since=None,
                outside=dict(proof=proof), **(dict(labels=labels) if labels else {}), last=dealings[0]["last"] if dealings else None, **{"with": list(dealings)})


def find(conn, scope, uid: str):
    """An entry of the list. While its person is blocked, there is none."""
    row = conn.execute(select(work).filter_by(**scope, kind=KIND, id=uid)).first()
    return None if row and mail_friends._entry(conn, scope, "blocked", person(row.slot)) else row


def known(conn, scope, address: str) -> dict | None:
    """What the add dialog is told before he presses."""
    if mail_friends._entry(conn, scope, "blocked", person(address)):
        row, kind = mail_friends._entry(conn, scope, "blocked", person(address)), "blocked"
    else:
        row, kind = mail_friends._entry(conn, scope, KIND, address.lower()), "friend"
    if not row:
        return None
    data = json.loads(row.payload_json)
    return dict(result="known", kind=kind, id=row.id, name=data.get("nickname") or data.get("name"))


def holds(conn, scope, who: str) -> bool:
    """Whether one of his entries is this person, under whatever tag."""
    return who in {person(slot) for slot in conn.scalars(select(work.c.slot).filter_by(**scope, kind=KIND)).all()}


def add(conn, scope, address: str, now, *, nickname=None, name=None, remark=None) -> dict:
    slot = address.lower()
    if mail_friends._entry(conn, scope, "blocked", person(slot)):
        raise MailError("already_friend", avibe=address, state="blocked")
    if mail_friends._entry(conn, scope, KIND, slot):
        raise MailError("already_friend", avibe=address, state="friend")
    mail_friends._put(conn, scope, KIND, slot, dict(address=address, name=name, nickname=nickname, remark=remark), now)
    mail_friends.changed(conn)
    # What he wrote as a stranger, and really wrote, is a known person's from now on, and stays.
    c = letters.c
    mine = conn.execute(select(c.id, c.to_bot, c.read_at).where(c.id.in_(_sound(scope, slot)), c.quiet.is_(None), c.stranger.is_not(None))).all()
    mail_quiet._release(conn, mine, now, befriended=True)
    return entry(mail_friends._entry(conn, scope, KIND, slot))


def given_name(conn, scope, address: str) -> str | None:
    """What the writer of the newest letter from there calls himself."""
    c = letters.c
    return conn.scalar(select(func.json_extract(c.outside, "$.name")).where(c.id.in_(_sound(scope, address))).order_by(c.date.desc(), c.id.desc()).limit(1))


def edit(conn, row, data) -> None:
    payload = json.loads(row.payload_json)
    if "name" in data:
        payload["nickname"] = data["name"] or None
    if "remark" in data:
        payload["remark"] = data["remark"] or None
    conn.execute(work.update().where(work.c.id == row.id).values(payload_json=json.dumps(payload, separators=(",", ":"))))
    mail_friends.changed(conn)


def remove(conn, row) -> None:
    """His letters stay where they are; the next one is a stranger's again."""
    conn.execute(work.delete().where(work.c.id == row.id))
    contact_labels.forget(conn, dict(backend_origin=row.backend_origin, local_instance_id=row.local_instance_id), slot=row.slot)
    mail_friends.changed(conn)


def block(conn, scope, address: str, name: str | None, now) -> None:
    """The person, whatever stands behind a plus. An entry in Contacts stays, and counts again after the block."""
    local, _, domain = person(address).rpartition("@")
    mail_friends._put(conn, scope, "blocked", person(address), dict(label=domain, address=local, name=name), now)


def between(scope, address: str, bot: str | None = None):
    """The letters of the card: known when they came, or let through by him since."""
    c = letters.c
    query = _sound(scope, address).where(c.quiet.is_(None), c.stranger.is_(None))
    return query.where(c.to_bot == bot) if bot else query.where(c.to_bot != "")


def let_in(scope, *columns):
    """Every ordinary mail that lies neither with the strangers nor in junk, whoever wrote it: also one that he handed over, the answer
    of somebody a partner here wrote to first, and what somebody wrote whom he has taken out of Contacts. Nobody who is blocked."""
    c, shut = letters.c, work.alias("shut")
    return select(*columns).select_from(letters).join(refs, refs.c.row_id == c.id).where(
        *(refs.c[k] == v for k, v in scope.items()), c.route == "incoming", c.to_bot != "", c.outside.is_not(None), c.quiet.is_(None), c.stranger.is_(None),
        ~select(shut.c.id).where(*(shut.c[k] == v for k, v in scope.items()), shut.c.kind == "blocked", shut.c.slot == c.peer_instance_id).exists())


def everybody(scope, *columns):
    """`between` for all his people at once: by the entry, not by the address it was asked for."""
    return let_in(scope, *columns).join(work, work.c.slot == func.lower(letters.c.from_addr)).where(
        *(work.c[k] == v for k, v in scope.items()), work.c.kind == KIND, func.json_extract(letters.c.outside, "$.proof").in_(SOUND))


def listed(conn, scope, names) -> list[dict]:
    from core.mail_friend_settings import _bot

    rows = conn.execute(select(work).filter_by(**scope, kind=KIND)).all()
    if not rows:
        return []
    shut = set(conn.scalars(select(work.c.slot).filter_by(**scope, kind="blocked")))
    c, result, labels = letters.c, [], contact_labels.of(conn, scope)
    for row in rows:
        if person(row.slot) in shut:
            continue
        mine = between(scope, row.slot).with_only_columns(c.to_bot, func.count(), func.max(c.date)).group_by(c.to_bot).order_by(func.max(c.date).desc())
        dealings = [dict(**_bot(names, bot), letters=count, last=last) for bot, count, last in conn.execute(mine)]
        newest = _sound(scope, row.slot).with_only_columns(func.json_extract(c.outside, "$.proof")).order_by(c.date.desc(), c.id.desc()).limit(1)
        result.append(entry(row, dealings, conn.scalar(newest), labels.get(row.slot)))
    return sorted(result, key=lambda item: (item["last"] or "", item["since"]), reverse=True)
