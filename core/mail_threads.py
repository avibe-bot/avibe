"""Which ordinary mails belong to one matter (agreed with the product side, 2026-12-28).

What a mail says it answers is only what it says. So it finds a thread by that and joins it only if
- it is not less proven than what stands there: among letters that a domain has proven no forger ever appears. Where the domain has no rule
  nothing can be proven, so one may stand beside the person he plays, and the page marks every such letter as unproven;
- its very address, tag and all, is in it already, and began it or stands in the user's Contacts;
- or it is somebody new who stands in Contacts, proven by his domain.
A mail that names nothing at all joins the newest matter with this person under the same subject, for thirty days.
Whatever fits nowhere begins a thread. Nothing that is already here is ever sorted anew.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from sqlalchemy import and_, func, select

from core import mail
from storage.models import mail_friend_work as work, mail_letters as letters, mail_outbox as outbox, mail_peer_refs as refs, mail_sending as sending

#: One of these before a colon says "answer", in whatever mail program. The matter is the same.
ANSWER = re.compile(r"\s*(?:re|aw|sv|antw|回复|回覆|答复|答覆)\s*(?:\[\d+\]|\(\d+\))?\s*[:：]\s*", re.I)
_PROVEN = {"domain": 2, "no_rule": 1}
_FOR = timedelta(days=30)


def matter(subject: str) -> str:
    """The subject without what stands before it in an answer, however often."""
    while found := ANSWER.match(subject):
        subject = subject[found.end():]
    return " ".join(subject.split()).casefold()


def _here(scope: dict, bot: str):
    """This partner's ordinary mail, in and out, under the present pairing."""
    c = letters.c
    came = select(refs.c.row_id).where(refs.c.row_id == c.id, *(refs.c[key] == value for key, value in scope.items())).exists()
    went = select(sending.c.row_id).where(sending.c.row_id == c.id, *(sending.c[key] == value for key, value in scope.items())).exists()
    return ((c.route == "incoming") & (c.to_bot == bot) & c.outside.is_not(None) & came) | ((c.route == "outgoing") & (c.from_bot == bot) & went)


def stands(o):
    """A letter of ours that waits, left, or may have left. Not one that was refused, taken back or declined."""
    return (o.state != "failed") | o.reason.in_(mail.UNCERTAIN)


def _written(scope: dict):
    """A partner here has written in the thread of this letter, to an ordinary address or to this very Avibe."""
    c, o, mine = letters.c, outbox.c, letters.alias("ours")
    went = select(sending.c.row_id).where(sending.c.row_id == mine.c.id, *(sending.c[key] == value for key, value in scope.items())).exists()
    return select(mine.c.id).join(outbox, o.row_id == mine.c.id).where(
        mine.c.thread_id == c.thread_id, mine.c.route == "outgoing", mine.c.from_bot == c.to_bot, stands(o),
        (c.outside.is_not(None) & went) | (c.outside.is_(None) & and_(mine.c.peer_instance_id == c.peer_instance_id, *(o[key] == value for key, value in scope.items())))).exists()


def keep_ours(conn, scope: dict, ids=None, thread: str | None = None) -> None:
    """Where a partner here has written, also what still waits, nothing a stranger wrote is deleted by its day any more."""
    from core import mail_quiet

    c = letters.c
    of = c.id.in_(ids) if thread is None else c.thread_id == thread
    if found := set(conn.scalars(select(c.id).join(refs, refs.c.row_id == c.id).where(
            of, c.route == "incoming", c.stranger.is_not(None), c.quiet.is_(None), *(refs.c[key] == value for key, value in scope.items()), _written(scope)))):
        mail_quiet.stay(conn, found)


def let_go(conn, scope: dict, now: datetime) -> None:
    """What stayed because of a letter of ours that did not go after all gets its days again. Asked every hour, wherever it ended."""
    from core import mail_quiet

    kept = select(work.c.slot).filter_by(**mail_quiet._LOCAL, due_at=mail_quiet.FOR_GOOD)
    if ids := list(conn.scalars(select(letters.c.id).where(letters.c.id.in_(kept), ~_written(scope)).limit(500))):
        mail_quiet.days_again(conn, ids, now)


def _other(row) -> str:
    return (row.to_addr if row.route == "outgoing" else row.from_addr).lower()


def _joins(conn, scope: dict, bot: str, thread: str, address: str, proof: str, known: bool) -> bool:
    c = letters.c
    rows = conn.execute(select(c.route, c.from_addr, c.to_addr, func.json_extract(c.outside, "$.proof").label("proof")).where(
        c.thread_id == thread, _here(scope, bot), c.quiet.is_(None)).order_by(c.date, c.id)).all()
    people = [_other(row) for row in rows]
    if address not in people:
        return bool(rows) and known and proof == "domain"
    return (known or people[0] == address) and _PROVEN[proof] >= max(_PROVEN.get(row.proof, 0) for row in rows)


def find(conn, scope: dict, letter, who: str, bot: str, known: bool, now: datetime) -> tuple[str, str] | None:
    """The thread of a mail that has just come, and the letter there that it answers. None: it is the first of its own."""
    if letter.proof not in _PROVEN or not bot or not letter.sender:
        return None
    c, address = letters.c, letter.sender.lower()
    if letter.refs:
        found = conn.execute(select(c.peer_message_id, c.thread_id, c.message_id).where(c.peer_message_id.in_(letter.refs), _here(scope, bot), c.quiet.is_(None))).all()
        # The newest it names, if that one is here.
        for row in sorted(found, key=lambda row: letter.refs.index(row.peer_message_id), reverse=True):
            if _joins(conn, scope, bot, row.thread_id, address, letter.proof, known):
                return row.thread_id, row.message_id
        return None  # It says what it answers, and that is not here, or not for him.
    if not (subject := matter(letter.subject)):
        return None
    # `who` is the person whatever the tag, and has the index. The matter is with this very address.
    recent = select(c.subject, c.thread_id, c.message_id, c.route, c.from_addr, c.to_addr).where(c.peer_instance_id == who, c.date > (now - _FOR).isoformat(), _here(scope, bot), c.quiet.is_(None))
    for row in conn.execute(recent.order_by(c.date.desc(), c.id.desc()).limit(200)).all():
        if _other(row) == address and matter(row.subject) == subject:
            return (row.thread_id, row.message_id) if _joins(conn, scope, bot, row.thread_id, address, letter.proof, known) else None
    return None
