"""Local notification policy: letters nobody is told about, and letters of strangers.

No relay, pin, decision or receipt mutations. Every row here has an end, `KEEP` after it came, but for a thread in which a
partner here has written: of that nothing is deleted by itself.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import json

from sqlalchemy import case, func, select, tuple_

from core import mail, mail_comes_down, mail_enclosed, mail_fetch, mail_files, mail_key_notices
from storage.agent_messages import reserve_number
from storage.models import mail_friend_work as work, mail_friends as friends, mail_letters as letters, mail_numbers, mail_peer_refs as refs

KEEP = timedelta(days=30)
FOR_GOOD = "9999-12-31T00:00:00+00:00"  # The row stays all the same: the boxes find their letters by it.
_LOCAL = dict(backend_origin="", local_instance_id="", kind="quiet")


def keep(conn, uid, now):
    # Sparse expiry index. No address, pairing or letter contents in the work row.
    conn.execute(work.insert().values(**_LOCAL, slot=uid, id=uid, created_at=now.isoformat(),
                                      due_at=(now + KEEP).isoformat(), payload_json="{}"))
    conn.execution_options(mail_friends_changed=True)


def stay(conn, ids):
    if conn.execute(work.update().filter_by(**_LOCAL).where(work.c.slot.in_(ids), work.c.due_at != FOR_GOOD).values(due_at=FOR_GOOD)).rowcount:
        conn.execution_options(mail_friends_changed=True)


def days_again(conn, ids, now):
    """It would have stayed, and now has an end like all the others."""
    if conn.execute(work.update().filter_by(**_LOCAL, due_at=FOR_GOOD).where(work.c.slot.in_(ids)).values(due_at=(now + KEEP).isoformat())).rowcount:
        conn.execution_options(mail_friends_changed=True)


def forget(conn, ids):
    if conn.execute(work.delete().filter_by(**_LOCAL).where(work.c.slot.in_(ids))).rowcount:
        conn.execution_options(mail_friends_changed=True)


def due(now):
    return select(work.c.slot).filter_by(**_LOCAL).where(work.c.due_at <= now.isoformat()).limit(100)


def _delete(conn, ids):
    gone = letters.c.id.in_(ids) & (letters.c.quiet.is_not(None) | letters.c.stranger.is_not(None))
    for table in (mail_numbers, refs):
        conn.execute(table.delete().where(table.c.row_id.in_(select(letters.c.id).where(gone))))
    conn.execute(letters.delete().where(gone))
    forget(conn, ids)


def expire(conn, now):
    if ids := list(conn.scalars(due(now))):
        _delete(conn, ids)


def trim(conn):
    """What people nobody here knows can fill of this disk. A blocked friend's letters are not counted. Whoever was answered
    once has no more of it for that: what stays by itself has room of its own, in each thread and in all of them together. So has every
    friend's Avibe for its other partners: they come the friends' way, past the limits for strangers, and push out nobody else's."""
    c, f, stays = letters.c, friends.c, work.c.due_at == FOR_GOOD
    weight = c.size_bytes + func.coalesce(func.json_extract(c.outside, "$.disk"), 0)  # With the files that came along.
    friend = select(f.instance_id).where(f.instance_id == c.peer_instance_id, f.blocked_at.is_not(None)).exists()
    junk = c.quiet.is_not(None) & ~((c.quiet == "blocked") & c.stranger.is_(None) & friend)
    beside = c.stranger.is_not(None) & select(f.instance_id).where(f.instance_id == c.peer_instance_id, f.state.in_(("friend", "stopped"))).exists()
    for box, each, count, size in ((junk & ~stays & ~beside, None, 500, 100 << 20), (c.quiet.is_(None) & ~stays & ~beside, None, 20_000, 500 << 20),
                                   (beside & ~stays, c.peer_instance_id, 500, 100 << 20),
                                   (stays, c.thread_id, 500, 100 << 20), (stays, None, 5_000, 500 << 20)):
        order = dict(partition_by=each, order_by=(c.date.desc(), c.id.desc()))
        rows = select(c.id, func.row_number().over(**order).label("place"), func.sum(weight).over(**order).label("size")).join(
            work, work.c.slot == c.id).where(box, *(work.c[key] == value for key, value in _LOCAL.items())).subquery().c
        while ids := list(conn.scalars(select(rows.id).where((rows.place > count) | (rows.size > size)).limit(500))):
            _delete(conn, ids)


def _current(scope, *columns, box):
    # A reset removes references. A subsequent pairing cannot read or release
    # the old correspondence from this page, even if the same number returns.
    return (select(*columns).select_from(work).where(*(work.c[k] == v for k, v in _LOCAL.items()))
            .join(letters, letters.c.id == work.c.slot).join(refs, refs.c.row_id == letters.c.id)
            .where(refs.c.backend_origin == scope["backend_origin"], refs.c.local_instance_id == scope["local_instance_id"],
                   work.c.due_at > mail._now().isoformat(), box))


_JUNK = letters.c.quiet.is_not(None)
_BLOCKED = letters.c.quiet == "blocked"
_STRANGERS = letters.c.quiet.is_(None) & letters.c.stranger.is_not(None)


def counts(conn, book):
    """By the Avibe, and by the address, for a block may be of either."""
    c, found = letters.c, {}
    for peer, who, count in conn.execute(_current(book.scope, c.peer_instance_id, c.from_bot, func.count(), box=_BLOCKED).group_by(c.peer_instance_id, c.from_bot)):
        for each in {peer, who}:
            found[each] = found.get(each, 0) + count
    return found


def _sender(row):
    from core.mail_people import SOUND

    facts = json.loads(row.outside) if row.outside else {}
    # Whom he knows by this address, before what the writer calls himself. Who only uses the address says nothing here at all:
    # the warning names somebody, and that would be a name of the forger's own.
    contact = json.loads(row.contact) if row.contact else {}
    claimed = facts.get("name") if not contact or facts["proof"] in SOUND else None
    # His name for a contact is for the pair of keys that he has taken. Under another one the address may be somebody else's by now, and it stands alone.
    his = None if row.stranger and not facts else row.nickname or row.display_name
    name = his or contact.get("nickname") or contact.get("name") or claimed
    outside = dict(outside=dict(proof=facts["proof"], known=bool(contact))) if facts else {}
    return dict(address=row.from_addr.removesuffix(mail._SUFFIX), name=name, **outside)


def _facts(conn, row):
    """More of an ordinary mail for the one letter he has open. Never a path on this disk."""
    if not row.outside:
        return {}
    facts = json.loads(row.outside)
    return dict(cut=facts["cut"], files=[mail_files.shown(row.id, n, file) for n, file in enumerate(facts["files"])],
                missing=facts["missing"], more_missing=facts["more"], later=mail_fetch.states(conn, row.id, facts),
                **(dict(later_until=facts["later"]["until"]) if facts.get("later") else {}))


def _receiver(row, names):
    from core.mail_friend_settings import _bot

    # A name nobody has is shown as it was written.
    return _bot(names, row.to_bot) if row.to_bot else dict(bot=None, name=row.to_addr.removesuffix(mail._SUFFIX))


def read(conn, book, names, uid=None, *, strangers=False):
    """The owner's two boxes: what told nobody, and what strangers wrote. Only he sees either as a whole."""
    c, f, b, p = letters.c, friends.c, work.alias("blocked").c, work.alias("person").c
    box = _STRANGERS if strangers else _JUNK
    columns = [c.id, c.from_addr, c.to_addr, c.to_bot, c.date, c.peer_instance_id, c.quiet, c.stranger,
               *(case((f.added_by.is_not_distinct_from("@own") | (c.from_bot == f.name.concat("@").concat(f.instance_id)), column)).label(column.name)
                 for column in (f.nickname, f.display_name)), f.entry_id, f.blocked_at, f.state, b.id.label("block_id"), c.outside, p.payload_json.label("contact")]
    if uid is not None:
        columns.extend((c.subject, c.body, c.enclosed, work.c.due_at))
    query = _current(book.scope, *columns, box=box).outerjoin(friends, (f.instance_id == c.peer_instance_id) &
        (f.backend_origin == refs.c.backend_origin) & (f.local_instance_id == refs.c.local_instance_id)).outerjoin(
        b.id.table, (b.kind == "blocked") & ((b.slot == c.peer_instance_id) | (b.slot == c.from_bot)) &
        (b.backend_origin == refs.c.backend_origin) & (b.local_instance_id == refs.c.local_instance_id)).outerjoin(
        p.id.table, c.outside.is_not(None) & (p.kind == "outside") & (p.slot == func.lower(c.from_addr)) &
        (p.backend_origin == refs.c.backend_origin) & (p.local_instance_id == refs.c.local_instance_id))
    if uid is not None:
        row = conn.execute(query.where(c.id == uid)).first()
        if not row:
            raise mail.MailError("changed")
        earlier = select(c.id).select_from(refs).where(refs.c.peer_instance_id == row.peer_instance_id,
            *(refs.c[k] == v for k, v in book.scope.items())).join(
            letters, c.id == refs.c.row_id).where(c.route == "incoming", tuple_(c.date, c.id) < (row.date, row.id))
        facts, (text, came) = _facts(conn, row), (row.body, {}) if row.outside else mail_comes_down.on_page(conn, row, mine=False)
        if facts:
            from core.mail_outside import NOBODY
            from core.mail_people import holds

            facts["blockable"] = row.peer_instance_id != NOBODY and not holds(conn, book.scope, row.peer_instance_id)
        same = (c.stranger if strangers else c.quiet) == (row.stranger if strangers else row.quiet)
        older = conn.scalar(_current(book.scope, c.id, box=box & same).where(
            c.peer_instance_id == row.peer_instance_id, tuple_(c.date, c.id) < (row.date, row.id),
        ).order_by(c.date.desc(), c.id.desc()).limit(1))
        # As many as the list shows beside it when he taps the line: newer ones too, for whatever reason they lie here.
        others = conn.scalar(_current(book.scope, func.count(), box=box).where(c.peer_instance_id == row.peer_instance_id, c.id != row.id))
        return dict(id=uid, **_sender(row), to=_receiver(row, names), at=row.date, verified=True,
                    reason=row.stranger if strangers else row.quiet, friend=row.state in ("friend", "stopped"),
                    first=not row.stranger and not conn.scalar(earlier.limit(1)), subject=row.subject, text=text,
                    older=older, more=others,
                    **(dict(gone_at=None, gone_on=None) if row.due_at == FOR_GOOD else dict(
                        gone_at=row.due_at, gone_on=datetime.fromisoformat(row.due_at).date().isoformat())), **facts, **came)
    senders, count = {}, 0
    for row in conn.execute(query.order_by(c.date.desc(), c.id.desc())):
        count += 1
        reason = row.stranger if strangers else row.quiet
        # A friendship that was only asked for has an entry too, but the block stands beside it.
        blocked = (row.entry_id if row.blocked_at else row.block_id) if reason == "blocked" else None
        sender = senders.setdefault((row.peer_instance_id, reason), dict(
            id=blocked or row.id, avibe=row.from_addr.removesuffix(mail._SUFFIX).rpartition("@")[2], **_sender(row), to=[],
            letters=0, last=row.date, reason=reason, newest=row.id))
        sender["letters"] += 1
        to = _receiver(row, names)
        if to not in sender["to"]:
            sender["to"].append(to)
    return dict(count=count, senders=list(senders.values()))


def _release(conn, rows, now, *, hand_over=False, befriended=False):
    # Only an explicit hand-over asks a partner to see a letter again.
    bots = set()
    changes = dict(quiet=None)
    if hand_over:
        # The owner vouches for it: his partner is told, whoever wrote it.
        changes.update(read_at=None, read_by_session=None, stranger=None)
    elif befriended:
        changes = dict(stranger=None)
    for start in range(0, len(rows), 500):
        ids = [row.id for row in rows[start:start + 500]]
        # An explicit release is the only way an older quiet letter enters the numbered inbox.
        numbered = set(conn.scalars(select(mail_numbers.c.row_id).where(mail_numbers.c.row_id.in_(ids))))
        for uid in ids:
            if uid not in numbered:
                conn.execute(mail_numbers.insert().values(row_id=uid, number=reserve_number(conn)))
        conn.execute(letters.update().where(letters.c.id.in_(ids)).values(**changes))
        c = letters.c
        for uid, facts in conn.execute(select(c.id, c.outside).where(
                c.id.in_(ids), c.quiet.is_(None), c.stranger.is_(None), func.json_extract(c.outside, "$.later").is_not(None))).all():
            mail_fetch.by_itself(conn, uid, json.loads(facts), now)
        for uid in conn.scalars(select(c.id).where(c.id.in_(ids), c.quiet.is_(None), c.stranger.is_(None), c.enclosed.is_not(None))).all():
            mail_comes_down.arrived(conn, uid, now)
        # A stranger's letter goes back among the strangers', for what is left of its days.
        forget(conn, set(ids).difference(conn.scalars(select(letters.c.id).where(letters.c.id.in_(ids), letters.c.stranger.is_not(None)))))
        # Do not re-arm for a different, already announced unread letter.
        for bot in {row.to_bot for row in rows[start:start + 500]} - bots:
            released = mail.numbered(bot, True).where(letters.c.id.in_(ids), mail._telling())
            if conn.scalar(released.limit(1)):
                bots.add(bot)
    for bot in bots:
        # A released letter may predate the latest delivered notice.
        if mail._recipient_enabled(conn, bot):
            mail._arm_notice(conn, bot, now.isoformat(), empty_before=True)


def befriended(conn, scope, peer, now, *, name=None):
    """What this very pair wrote as a stranger is a friend's from now on, and stays. So are the threads, both ways. ``name``: only what this
    address wrote, and what was written to it. None: everybody there, as on his own Avibes."""
    from core.mail_peer import stranger_scope

    c, known = letters.c, refs.c.peer_instance_id == stranger_scope(peer)
    who = None if name is None else f"{name}@{peer.instance_id}"
    here = _current(scope, c.id, c.to_bot, c.read_at, box=_STRANGERS).where(known)
    _release(conn, conn.execute(here if who is None else here.where(c.from_bot == who)).all(), now, befriended=True)
    between = [] if who is None else [refs.c.row_id.in_(select(c.id).where(c.peer_instance_id == peer.instance_id, (c.from_bot == who) | (c.to_bot == who)))]
    conn.execute(refs.update().where(
        known, *between, *(refs.c[k] == v for k, v in scope.items())).values(peer_instance_id=peer.instance_id))


def _block_stranger(conn, book, uid, now, *, is_owner: bool = True):
    from core import mail_own, mail_people
    from core.mail_friends import _friend, _put, contacts, require_may_lift_instance_block
    from core.mail_outside import NOBODY

    c = letters.c
    row = conn.execute(_current(book.scope, c.peer_instance_id, c.from_addr, c.outside, box=_STRANGERS).where(c.id == uid)).first()
    if not row:
        raise mail.MailError("changed")
    if row.outside:
        if row.peer_instance_id == NOBODY:
            raise mail.MailError("invalid_request")  # Everybody without a usable address, not a person.
        if mail_people.holds(conn, book.scope, row.peer_instance_id):
            raise mail.MailError("changed")  # It would block somebody he knows. That is done on the card.
        mail_people.block(conn, book.scope, row.from_addr, json.loads(row.outside).get("name"), now)
        return _hush(conn, book.scope, row.peer_instance_id)
    name, _, label = row.from_addr.removesuffix(mail._SUFFIX).partition("@")
    friend, who = _friend(conn, book.scope, row.peer_instance_id), f"{name}@{row.peer_instance_id}"
    if friend and friend.added_by == "@own":
        if not mail_own.missing(conn, book.scope, friend.instance_id):
            raise mail.MailError("changed")  # One of his own Avibes by now. Its card has the one way out, 「不是我的」.
        # Its card is hidden, and it wrote as a stranger. It goes as after its day, and is blocked like one. He has not said whose it is.
        mail_own.OwnAvibes(book).leave(conn, friend, now)
        friend = None
    if friend and friend.state in ("friend", "stopped"):
        if one := contacts(conn, book.scope, row.peer_instance_id).get(who):  # It wrote under an older key and is a friend by now.
            if not friend.blocked_at:
                change(conn, book, "block", one.id)
        else:  # Somebody else of that Avibe stands in Contacts, and is not to go with it.
            _put(conn, book.scope, "blocked", who, dict(label=label, address=name, name=None), now)
        return _hush(conn, book.scope, row.peer_instance_id, who)
    else:
        require_may_lift_instance_block(conn, book.scope, row.peer_instance_id, is_owner=is_owner)
        if friend and friend.state != "ended":
            book.remove_in(conn, friend)  # Nobody asks an Avibe he has blocked to be a friend.
        conn.execute(work.delete().filter_by(**book.scope, kind="incoming", slot=row.peer_instance_id))
        conn.execute(work.delete().filter_by(**book.scope, kind="blocked").where(work.c.slot.endswith("@" + row.peer_instance_id, autoescape=True)))  # It goes with the whole.
        _put(conn, book.scope, "blocked", row.peer_instance_id, dict(label=label, address=name, name=None), now)
    _hush(conn, book.scope, row.peer_instance_id)


def reported(conn, book, uid):
    """A stranger's letter as he reports it to avibe.bot, just blocked or not: what the page shows him of it. No file, and not whom it was for."""
    from core import mail_people
    from core.mail_friends import _friend, stands
    from core.mail_outside import NOBODY

    c = letters.c
    row = conn.execute(_current(book.scope, c.from_addr, c.peer_instance_id, c.date, c.subject, c.body, c.outside, c.enclosed,
                                box=c.stranger.is_not(None)).where(c.id == uid)).first()
    if not row:
        raise mail.MailError("changed")
    # Somebody whom he knows can have written it all the same: nothing proved it, or it was under another key. Where that contact has stopped because of
    # the key, it is not known who wrote, and he may report it.
    name, friend = row.from_addr.partition("@")[0], _friend(conn, book.scope, row.peer_instance_id)
    if mail_people.holds(conn, book.scope, row.peer_instance_id) or friend and friend.state == "friend" and stands(conn, book.scope, friend, name):
        raise mail.MailError("changed")
    if row.peer_instance_id == NOBODY:
        raise mail.MailError("invalid_request")  # Without a usable address it names nobody.
    who = dict(address=row.from_addr) if row.outside else dict(instance_id=row.peer_instance_id, name=name)
    # Our own number for it. The one it came with is its writer's, and could be words of his.
    return {"letter_id": uid, "received_at": row.date, "from": who, "subject": row.subject,
            "text": mail_enclosed.of(row.body, row.enclosed)[0]}


def _hush(conn, scope, peer, who=None):
    """What a stranger wrote goes with the block on him. ``who``: only this address of that Avibe."""
    c = letters.c
    mine = list(conn.scalars(_current(scope, c.id, box=_STRANGERS).where(c.peer_instance_id == peer, *([c.from_bot == who] if who else []))))
    for start in range(0, len(mine), 500):
        part = mine[start:start + 500]
        conn.execute(letters.update().where(c.id.in_(part)).values(quiet="blocked"))
        days_again(conn, part, mail._now())  # Junk has an end, whoever answered it once.
    conn.execution_options(mail_friends_changed=True)


def put_away(conn, ids, now):
    """Letters that were a friend's, and are nobody's he knows any more."""
    for start in range(0, len(ids), 500):
        part = ids[start:start + 500]
        conn.execute(letters.update().where(letters.c.id.in_(part)).values(quiet="blocked"))
        for uid in part:
            keep(conn, uid, now)


def _unblock_stranger(conn, book, uid, candidates, now, *, is_owner: bool = True):
    from core.mail_friends import _entry, require_may_lift_instance_block
    from core.mail_threads import keep_ours

    peer = conn.scalar(select(work.c.slot).filter_by(**book.scope, kind="blocked", id=uid))
    require_may_lift_instance_block(conn, book.scope, peer, is_owner=is_owner)
    if whole := conn.scalar(select(friends.c.entry_id).filter_by(**book.scope, instance_id=(peer or "").rpartition("@")[2]).where(friends.c.blocked_at.is_not(None))):
        change(conn, book, "unblock", whole, is_owner=is_owner)  # That covers this address too. As its card says, he lets go both.
    # One address, while its whole Avibe is shut as well, as after 「不是我的」: only that one word goes. What it wrote stays where the other block holds it.
    shut = "@" in (peer or "") and _entry(conn, book.scope, "blocked", peer.rpartition("@")[2])
    rows = [] if shut else conn.execute(candidates.where((letters.c.peer_instance_id == peer) | (letters.c.from_bot == peer))).all()
    _release(conn, rows, now)
    book.unblock_in(conn, uid, is_owner=is_owner)  # Last: where the address goes back into Contacts, what it wrote meanwhile is a contact's.
    keep_ours(conn, book.scope, {row.id for row in rows})


def _all_of(conn, book, uid, thread):
    """Everything of the same sender that lies there for the same reason, or what of it stands in the same thread."""
    c = letters.c
    row = conn.execute(_current(book.scope, c.peer_instance_id, c.quiet, c.thread_id, c.to_bot, box=_JUNK).where(c.id == uid)).first()
    if not row:
        raise mail.MailError("changed")
    here = (c.thread_id == row.thread_id, c.to_bot == row.to_bot) if thread else ()
    rows = conn.execute(_current(book.scope, c.id, c.to_bot, c.read_at, box=_JUNK).where(
        c.peer_instance_id == row.peer_instance_id, c.quiet == row.quiet, *here)).all()
    kept = [row for row in rows if mail._recipient_enabled(conn, row.to_bot)]
    if not kept:
        raise mail.MailError("no_partner")
    return kept


def _block_address(conn, book, one, now):
    """Somebody else of that Avibe stands in Contacts and stays there. So it is this address alone, and he can have it back as it was."""
    from core.mail_friends import _put, take_out

    who = f"{one.name}@{one.row.instance_id}"
    take_out(conn, book.scope, one, reason="contact_blocked")
    _put(conn, book.scope, "blocked", who, dict(label=one.row.label, address=one.name, name=one.shown, was=dict(nickname=one.nickname, remark=one.remark)), now, uid=one.id)
    _hush(conn, book.scope, one.row.instance_id, who)


def change(conn, book, action, uid, *, everything=False, thread=False, is_owner: bool = True):
    from core.mail_friends import contact, contacts

    now = mail._now()
    if action == "hand_over" and (everything or thread):
        _release(conn, _all_of(conn, book, uid, thread), now, hand_over=True)
        return
    candidates = _current(book.scope, letters.c.id, letters.c.to_bot, letters.c.read_at,
                          box=_JUNK if action == "hand_over" else _BLOCKED)
    if action == "hand_over":
        row = conn.execute(candidates.where(letters.c.id == uid)).first()
        if not row:
            raise mail.MailError("changed")
        if not mail._recipient_enabled(conn, row.to_bot):
            raise mail.MailError("no_partner")
        _release(conn, [row], now, hand_over=True)
        return
    row = conn.execute(select(friends).filter_by(**book.scope, entry_id=uid)).first()
    if action == "block" and (one := contact(conn, book.scope, uid)) and len(contacts(conn, book.scope, one.row.instance_id)) > 1:
        return _block_address(conn, book, one, now)
    if not row:
        return (
            _unblock_stranger(conn, book, uid, candidates, now, is_owner=is_owner)
            if action == "unblock"
            else _block_stranger(conn, book, uid, now, is_owner=is_owner)
        )
    if row.state not in ("friend", "stopped") or bool(row.blocked_at) != (action == "unblock"):
        raise mail.MailError("changed")
    if action == "unblock":
        alone = work.alias("alone").c  # Whom of that Avibe he has blocked by the one address stays blocked.
        his = select(alone.id).where(*(alone[k] == v for k, v in book.scope.items()), alone.kind == "blocked", alone.slot == letters.c.from_bot).exists()
        _release(conn, conn.execute(candidates.where(letters.c.peer_instance_id == row.instance_id, ~his)).all(), now)
    else:
        # Silence asked for before the notice of a changed key went out.
        mail_key_notices.settle(conn, book.scope, row.instance_id)
    conn.execute(friends.update().filter_by(**book.scope, entry_id=uid).values(
        blocked_at=now.isoformat() if action == "block" else None))
    conn.execution_options(mail_friends_changed=True)
