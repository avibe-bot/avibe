"""「邮件」: one list of the letters the owner may read, newest first.

It opens nothing new. Each row comes from the same condition that opens its letter: `mail_friend_settings._between` for friends,
`mail_people` for people he knows, `mail_quiet._current` for strangers and junk. Read only: nobody's read state changes.
"""
from __future__ import annotations

import json

from sqlalchemy import func, select, tuple_

from core import mail, mail_friend_settings as settings, mail_people, mail_quiet
from core.mail import MailError
from storage.models import mail_friend_work as work, mail_friends as friends, mail_letters as letters, mail_outbox as outbox

PAGE = 30
BOXES = ("all", "strangers", "junk")
_FIRST = 140


def _of(table, scope):
    return [table.c[k] == v for k, v in scope.items()]


def _whose(conn, scope, card):
    """What a card stands for: the kind, and whom its letters name as their writer."""
    if friend := conn.execute(select(friends).filter_by(**scope, entry_id=card)).first():
        return "friend", friend.instance_id
    row = conn.execute(select(work).filter_by(**scope, id=card).where(work.c.kind.in_((mail_people.KIND, "blocked")))).first()
    if not row:
        raise MailError("changed")
    return row.kind, row.slot


def _sources(scope, box, whose, bot, strangers):
    c = letters.c
    kind, who = whose or (None, None)
    if box == "all":
        if kind in (None, "friend"):
            for route, side in (("incoming", c.to_bot), ("outgoing", c.from_bot)):
                query = settings._between(scope, route, c.date, c.id).join(friends, friends.c.instance_id == c.peer_instance_id).where(
                    *_of(friends, scope), friends.c.blocked_at.is_(None), friends.c.state.in_(("friend", "stopped")),
                    side == bot if bot else side != "")
                yield query.where(friends.c.instance_id == who) if who else query
        if kind in (None, mail_people.KIND):
            query = mail_people.everybody(scope, c.date, c.id)
            query = query.where(work.c.slot == who) if who else query
            yield query.where(c.to_bot == bot) if bot else query
    if box != "all" or not whose and strangers:
        query = mail_quiet._current(scope, c.date, c.id, box=mail_quiet._JUNK if box == "junk" else mail_quiet._STRANGERS)
        if whose:
            query = query.where(c.peer_instance_id == (mail_people.person(who) if kind == mail_people.KIND else who))
        yield query.where(c.to_bot == bot) if bot else query


def page(conn, book, names, *, box="all", card=None, bot=None, before=None, strangers=True) -> dict:
    """`next` is where the following page begins. It names a place in the order, so a letter that is gone does no harm."""
    c, o, f, p, b = letters.c, outbox.c, friends.c, work.alias("person").c, work.alias("blocked").c
    scope, order = book.scope, (c.date.desc(), c.id.desc())
    whose = _whose(conn, scope, card) if card else None
    found = []
    for query in _sources(scope, box, whose, bot, strangers):
        if before:
            query = query.where(tuple_(c.date, c.id) < tuple(before.split("|", 1)))
        found += conn.execute(query.order_by(*order).limit(PAGE + 1)).all()
    found = sorted({(row.date, row.id) for row in found}, reverse=True)
    shown = [uid for _, uid in found[:PAGE]]
    # Whole letters are read for one page only. The names stand beside them as in the two boxes.
    query = select(c.id, c.date, c.route, c.from_addr, c.to_addr, c.from_bot, c.to_bot, c.subject, func.substr(c.body, 1, 600).label("body"),
                   c.read_at, c.quiet, c.stranger, c.outside, o.state, o.reason, o.attempted_at, o.accepted_at, f.nickname, f.display_name,
                   f.entry_id, p.id.label("person_id"), p.payload_json.label("contact"), b.id.label("block_id")).select_from(letters).outerjoin(
        outbox, o.row_id == c.id).outerjoin(
        friends, (f.instance_id == c.peer_instance_id) & (f.backend_origin == scope["backend_origin"])
        & (f.local_instance_id == scope["local_instance_id"])).outerjoin(
        p.id.table, c.outside.is_not(None) & (p.kind == mail_people.KIND) & (p.slot == func.lower(c.from_addr))
        & (p.backend_origin == scope["backend_origin"]) & (p.local_instance_id == scope["local_instance_id"])).outerjoin(
        b.id.table, (b.kind == "blocked") & (b.slot == c.peer_instance_id)
        & (b.backend_origin == scope["backend_origin"]) & (b.local_instance_id == scope["local_instance_id"]))
    rows = [_row(row, names) for row in conn.execute(query.where(c.id.in_(shown)).order_by(*order))]
    return dict(letters=rows, next="|".join(found[PAGE - 1]) if len(found) > PAGE else None)


def _row(row, names) -> dict:
    mine, facts = row.route == "outgoing", json.loads(row.outside) if row.outside else None
    place = "letters" if mine or not row.quiet and not row.stranger else "junk" if row.quiet else "strangers"
    if mine:
        who = dict(address=row.to_addr.removesuffix(mail._SUFFIX), name=row.nickname or row.display_name)
        partner = settings._bot(names, row.from_bot)
    else:
        who, partner = mail_quiet._sender(row), mail_quiet._receiver(row, names)
    # Only a letter that counts as his is shown under his card. Whoever merely uses the address of somebody known is an address.
    if place == "letters":
        who["kind"], who["id"] = ("person", row.person_id) if facts else ("friend", row.entry_id)
    else:
        who["kind"] = "address" if facts else "friend" if row.entry_id and not row.stranger else "stranger"
        who["id"] = row.entry_id if who["kind"] == "friend" else row.block_id
        if facts and row.contact and facts["proof"] not in mail_people.SOUND:
            # His own name for somebody is never lent to a mail that only uses the address. The warning says it, as `known`.
            who["known"], who["name"] = who["name"], None
    return dict(id=row.id, at=row.date, mine=mine, box=place, who=who, partner=partner, title=row.subject,
                first=" ".join(row.body.split())[:_FIRST], files=len(facts["files"]) if facts else 0, read=bool(row.read_at),
                **(settings.sent_state(row) if mine else dict(state=None, reason=row.quiet or row.stranger, uncertain=False)))
