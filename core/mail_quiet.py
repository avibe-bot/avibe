"""Local notification policy. No relay, pin, decision or receipt mutations."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select, tuple_

from core import mail, mail_key_notices
from storage.agent_messages import reserve_number
from storage.models import mail_friend_work as work, mail_friends as friends, mail_letters as letters, mail_numbers, mail_peer_refs as refs

KEEP = timedelta(days=30)
_LOCAL = dict(backend_origin="", local_instance_id="", kind="quiet")


def keep(conn, uid, now):
    # Sparse expiry index. No address, pairing or letter contents in the work row.
    conn.execute(work.insert().values(**_LOCAL, slot=uid, id=uid, created_at=now.isoformat(),
                                      due_at=(now + KEEP).isoformat(), payload_json="{}"))
    conn.execution_options(mail_friends_changed=True)


def forget(conn, ids):
    if conn.execute(work.delete().filter_by(**_LOCAL).where(work.c.slot.in_(ids))).rowcount:
        conn.execution_options(mail_friends_changed=True)


def due(now):
    return select(work.c.slot).filter_by(**_LOCAL).where(work.c.due_at <= now.isoformat()).limit(100)


def expire(conn, now):
    ids = list(conn.scalars(due(now)))
    if ids:
        silent = letters.c.id.in_(ids) & (letters.c.quiet == "blocked")
        for table in (mail_numbers, refs):
            conn.execute(table.delete().where(table.c.row_id.in_(select(letters.c.id).where(silent))))
        conn.execute(letters.delete().where(silent))
        forget(conn, ids)


def _current(scope, *columns):
    # A reset removes references. A subsequent pairing cannot read or release
    # the old correspondence from this page, even if the same number returns.
    return (select(*columns).select_from(work).where(*(work.c[k] == v for k, v in _LOCAL.items()))
            .join(letters, letters.c.id == work.c.slot).join(refs, refs.c.row_id == letters.c.id)
            .where(refs.c.backend_origin == scope["backend_origin"], refs.c.local_instance_id == scope["local_instance_id"],
                   work.c.due_at > mail._now().isoformat(), letters.c.quiet == "blocked"))


def counts(conn, book):
    peer = letters.c.peer_instance_id
    return dict(conn.execute(_current(book.scope, peer, func.count()).group_by(peer)).all())


def _sender(row):
    return dict(address=row.from_addr.removesuffix(mail._SUFFIX), name=row.nickname or row.display_name)


def read(conn, book, names, uid=None):
    from core.mail_friend_settings import _bot

    c, f = letters.c, friends.c
    columns = [c.id, c.from_addr, c.to_bot, c.date, c.peer_instance_id, f.nickname, f.display_name, f.label, f.entry_id]
    if uid is not None:
        columns.extend((c.subject, c.body, work.c.due_at))
    query = _current(book.scope, *columns).join(friends, (f.instance_id == c.peer_instance_id) &
        (f.backend_origin == refs.c.backend_origin) & (f.local_instance_id == refs.c.local_instance_id))
    if uid is not None:
        row = conn.execute(query.where(c.id == uid)).first()
        if not row:
            raise mail.MailError("changed")
        earlier = select(c.id).select_from(refs).where(refs.c.peer_instance_id == row.peer_instance_id,
            *(refs.c[k] == v for k, v in book.scope.items())).join(
            letters, c.id == refs.c.row_id).where(c.route == "incoming", tuple_(c.date, c.id) < (row.date, row.id))
        older = conn.execute(_current(book.scope, c.id, func.count().over()).where(
            c.peer_instance_id == row.peer_instance_id, tuple_(c.date, c.id) < (row.date, row.id),
        ).order_by(c.date.desc(), c.id.desc()).limit(1)).first()
        return dict(id=uid, **_sender(row), to=_bot(names, row.to_bot), at=row.date, verified=True,
                    first=not conn.scalar(earlier.limit(1)), subject=row.subject, text=row.body,
                    older=older[0] if older else None, more=older[1] if older else 0,
                    gone_at=row.due_at, gone_on=datetime.fromisoformat(row.due_at).date().isoformat())
    senders, count = {}, 0
    for row in conn.execute(query.order_by(c.date.desc(), c.id.desc())):
        count += 1
        sender = senders.setdefault(row.entry_id, dict(id=row.entry_id, avibe=row.label, **_sender(row), to=[],
                                                       letters=0, last=row.date, reason="blocked", newest=row.id))
        sender["letters"] += 1
        bot = _bot(names, row.to_bot)
        if bot not in sender["to"]:
            sender["to"].append(bot)
    return dict(count=count, senders=list(senders.values()))


def _release(conn, rows, now, *, hand_over=False):
    # Only an explicit hand-over asks a partner to see a letter again.
    bots = set()
    changes = dict(quiet=None)
    if hand_over:
        changes.update(read_at=None, read_by_session=None)
    for start in range(0, len(rows), 500):
        ids = [row.id for row in rows[start:start + 500]]
        # An explicit release is the only way an older quiet letter enters the numbered inbox.
        numbered = set(conn.scalars(select(mail_numbers.c.row_id).where(mail_numbers.c.row_id.in_(ids))))
        for uid in ids:
            if uid not in numbered:
                conn.execute(mail_numbers.insert().values(row_id=uid, number=reserve_number(conn)))
        conn.execute(letters.update().where(letters.c.id.in_(ids)).values(**changes))
        forget(conn, ids)
        # Do not re-arm for a different, already announced unread letter.
        for bot in {row.to_bot for row in rows[start:start + 500]} - bots:
            released = mail.numbered(bot, True).where(letters.c.id.in_(ids), mail._unread())
            if conn.scalar(released.limit(1)):
                bots.add(bot)
    for bot in bots:
        # A released letter may predate the latest delivered notice.
        if mail._recipient_enabled(conn, bot):
            mail._arm_notice(conn, bot, now.isoformat(), empty_before=True)


def change(conn, book, action, uid):
    now = mail._now()
    candidates = _current(book.scope, letters.c.id, letters.c.to_bot, letters.c.read_at)
    if action == "hand_over":
        row = conn.execute(candidates.where(letters.c.id == uid)).first()
        if not row:
            raise mail.MailError("changed")
        if not mail._recipient_enabled(conn, row.to_bot):
            raise mail.MailError("no_partner")
        _release(conn, [row], now, hand_over=True)
        return
    row = conn.execute(select(friends).filter_by(**book.scope, entry_id=uid)).first()
    if not row and action == "unblock":
        return book.unblock_in(conn, uid)
    if not row or row.state not in ("friend", "stopped") or bool(row.blocked_at) != (action == "unblock"):
        raise mail.MailError("changed")
    if action == "unblock":
        _release(conn, conn.execute(candidates.where(letters.c.peer_instance_id == row.instance_id)).all(), now)
    else:
        # Silence asked for before the notice of a changed key went out.
        mail_key_notices.settle(conn, book.scope, row.instance_id)
    conn.execute(friends.update().filter_by(**book.scope, entry_id=uid).values(
        blocked_at=now.isoformat() if action == "block" else None))
    conn.execution_options(mail_friends_changed=True)
