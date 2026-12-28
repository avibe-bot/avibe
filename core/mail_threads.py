"""Which ordinary mails belong to one matter (agreed with the product side, 2026-12-28).

What a mail says it answers is only what it says. So it finds a thread by that and joins it only if
- it is not less proven than what stands there: a forger never appears among the letters of the person he plays;
- it is from the person the thread is with, or from somebody else who stands in the user's Contacts.
A mail that names nothing at all joins the newest matter with this person under the same subject, for thirty days.
Whatever fits nowhere begins a thread. Nothing that is already here is ever sorted anew.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from sqlalchemy import func, select

from storage.models import mail_letters as letters, mail_peer_refs as refs, mail_sending as sending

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


def keep_ours(conn, scope: dict, ids=None, thread: str | None = None) -> None:
    """Where a partner here has written, also what still waits, nothing a stranger wrote is deleted by itself any more."""
    from core import mail_quiet

    c, mine = letters.c, letters.alias("ours")
    went = select(sending.c.row_id).where(sending.c.row_id == mine.c.id, *(sending.c[key] == value for key, value in scope.items())).exists()
    written = select(mine.c.id).where(mine.c.thread_id == c.thread_id, mine.c.route == "outgoing", mine.c.from_bot == c.to_bot, went).exists()
    of = c.id.in_(ids) if thread is None else c.thread_id == thread
    if found := set(conn.scalars(select(c.id).join(refs, refs.c.row_id == c.id).where(
            of, c.route == "incoming", c.outside.is_not(None), c.stranger.is_not(None), c.quiet.is_(None), *(refs.c[key] == value for key, value in scope.items()), written))):
        mail_quiet.stay(conn, found)


def _joins(conn, scope: dict, bot: str, thread: str, who: str, proof: str, known: bool) -> bool:
    c = letters.c
    rows = conn.execute(select(c.peer_instance_id, func.json_extract(c.outside, "$.proof")).where(c.thread_id == thread, _here(scope, bot), c.quiet.is_(None))).all()
    return bool(rows) and _PROVEN[proof] >= max(_PROVEN.get(row[1], 0) for row in rows) and (known or any(row.peer_instance_id == who for row in rows))


def find(conn, scope: dict, letter, who: str, bot: str, known: bool, now: datetime) -> tuple[str, str] | None:
    """The thread of a mail that has just come, and the letter there that it answers. None: it is the first of its own."""
    if letter.proof not in _PROVEN or not bot:
        return None
    c = letters.c
    if letter.refs:
        found = conn.execute(select(c.peer_message_id, c.thread_id, c.message_id).where(c.peer_message_id.in_(letter.refs), _here(scope, bot), c.quiet.is_(None))).all()
        # The newest it names, if that one is here.
        for row in sorted(found, key=lambda row: letter.refs.index(row.peer_message_id), reverse=True):
            if _joins(conn, scope, bot, row.thread_id, who, letter.proof, known):
                return row.thread_id, row.message_id
        return None  # It says what it answers, and that is not here, or not for him.
    if not (subject := matter(letter.subject)):
        return None
    recent = select(c.subject, c.thread_id, c.message_id).where(c.peer_instance_id == who, c.date > (now - _FOR).isoformat(), _here(scope, bot), c.quiet.is_(None))
    for row in conn.execute(recent.order_by(c.date.desc(), c.id.desc()).limit(200)):
        if matter(row.subject) == subject:
            return (row.thread_id, row.message_id) if _joins(conn, scope, bot, row.thread_id, who, letter.proof, known) else None
    return None
