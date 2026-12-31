"""A letter to an Avibe that is no friend waits for its user, as a mail to an address outside his Contacts does.

Its receipt has a state of its own, ``asks``. Whatever sends takes only what is ``waiting``, in this version and in every one before it,
so nothing can take one that asks, and no condition has to be remembered for that. His yes makes it ``waiting``, and from then on it is
a stranger's letter like every other. The question stands beside it in ``mail_friend_work``: under which pairing it was written, until
when it waits, and in which topic its card stands. A letter that asks without a question of this very pairing has nobody left to
answer it, and ends.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, func, select
from sqlalchemy.dialects.sqlite import insert

from core import mail, mail_enclosed, mail_friends as grants, mail_goes_up, mail_names
from core.mail import MailError
from core.mail_pins import Binding, blocked
from storage.models import mail_friend_work as work, mail_known as known, mail_letters as letters, mail_outbox as outbox

KIND, REASON = "send_ask", "asks_stranger"


def _question(scope: dict):
    return and_(work.c.kind == KIND, work.c.slot == outbox.c.row_id, *(work.c[key] == value for key, value in scope.items()))


def _held(scope: dict):
    """Every letter that waits for its user under this pairing."""
    return select(outbox.c.row_id).select_from(outbox.join(work, _question(scope))).where(
        outbox.c.state == "asks", *(outbox.c[key] == value for key, value in scope.items()))


def _digest(row) -> str:
    """Of everything he is shown, who writes it and whom it is for, down to the pair of keys, each part with its length before it: a yes
    is for exactly this. A name of its own in front, so that a yes to an ordinary mail is none here."""
    peer = json.loads(row.peer_json)
    whole = hashlib.sha256(b"avibe-mail:outgoing-stranger:v1\0")
    for part in (row.backend_origin, row.local_instance_id, json.loads(row.payload_json)["epoch"], row.letter_id, row.row_id, row.from_bot, row.from_addr,
                 row.to_bot, row.to_addr, *(peer[key] for key in ("instance_id", "label", "seal_key", "sign_key", "key_id")), row.wire_parent, row.subject, row.body):
        data = (part or "").encode()
        whole.update(len(data).to_bytes(8, "big") + data)
    return whole.hexdigest()


def _letter(conn, scope: dict, uid: str):
    return conn.execute(_held(scope).with_only_columns(
        outbox.c.row_id, outbox.c.letter_id, outbox.c.target_id, outbox.c.peer_json, outbox.c.backend_origin, outbox.c.local_instance_id, outbox.c.wire_parent,
        work.c.payload_json, work.c.created_at, letters.c.from_addr, letters.c.from_bot, letters.c.to_addr, letters.c.to_bot, letters.c.subject, letters.c.body,
    ).join(letters, letters.c.id == outbox.c.row_id).where(outbox.c.row_id == uid)).first()


def crowded(conn, scope: dict, bot: str) -> None:
    """Of one partner at a time, letters and mails together: a letter must not be able to talk it into filling his chat with cards."""
    from core.mail_sending import ASKING, asking

    here = _held(scope).join(letters, letters.c.id == outbox.c.row_id).where(letters.c.from_bot == bot).subquery()
    if conn.scalar(select(func.count()).select_from(here)) + asking(conn, scope, bot) >= ASKING:
        raise MailError("too_many_waiting", limit=ASKING)


def hold(conn, scope: dict, uid: str, *, epoch: str, topic: str | None, now: datetime) -> None:
    """In the transaction that writes the letter, so nobody ever sees it waiting."""
    conn.execute(outbox.update().filter_by(row_id=uid).values(state="asks", reason=REASON))
    grants._put(conn, scope, KIND, uid, dict(epoch=epoch, topic=topic), now, due=now)
    conn.execution_options(mail_friends_changed=True)


def digest(conn, scope: dict, uid: str) -> str | None:
    """What his yes has to name. Read from the letter itself each time it is shown, and once more when he answers."""
    row = _letter(conn, scope, uid)
    return _digest(row) if row else None


def _until(row) -> datetime:
    from core.mail_sending import ASKED_FOR

    return datetime.fromisoformat(row.created_at) + ASKED_FOR


def decide(conn, scope: dict, epoch: str, uid: str, whole: str, send: bool, *, label: str, sends_as: str | None = None) -> str | None:
    """His answer to the very letter he saw. None: it is none of these. The words are those of ``mail_sending.decide``."""
    row = _letter(conn, scope, uid)
    if not row:
        return None
    now = mail._now()
    if _digest(row) != whole or _until(row) <= now:
        raise MailError("changed")
    if json.loads(row.payload_json)["epoch"] != epoch:
        end(conn, scope, uid, "pairing_reset")
        return "not_sent"
    if not send:
        end(conn, scope, uid, "declined")
        return "declined"
    if sends_as is not None:  # He sends it from another address of that partner than the one that stands on the card.
        address = str(mail.Address(mail_names.sends_as(conn, row.from_bot, sends_as, label), label))
        conn.execute(letters.update().filter_by(id=uid).values(from_addr=address))
        row = _letter(conn, scope, uid)
    if refused := _forbidden(conn, scope, row, label):
        end(conn, scope, uid, refused)
        return "not_sent"
    stamp = now.isoformat()  # The day in which it has to leave begins with his yes.
    if conn.execute(outbox.update().filter_by(row_id=uid, state="asks", **scope).values(
            state=mail_goes_up.next_state(conn, scope, uid, now), reason=None, queued_at=stamp, waiting_since=stamp)).rowcount != 1:
        raise MailError("changed")  # He pressed twice, or the partner has just taken it back. One of the two holds.
    conn.execute(work.delete().filter_by(**scope, kind=KIND, slot=uid))
    key_id = json.loads(row.peer_json)["key_id"]
    # Whom he lets it write to is known to it from now on, and an answer wakes it. It never spares a card.
    conn.execute(insert(known).values(**scope, bot=row.from_bot, who=row.to_bot, key_id=key_id, since=stamp).on_conflict_do_update(
        set_=dict(key_id=key_id, since=stamp), where=known.c.key_id != key_id))
    grants.changed(conn)  # The exchange looks at once.
    conn.execution_options(mail_friends_changed=True)
    return "sending"


def _forbidden(conn, scope: dict, row, label: str) -> str | None:
    """Why it may not go by now, whoever says yes: an earlier version may have closed the mailbox and left the letter. Each try afterwards
    asks the exchange's own questions as well, also whether the key is still the one it was written for."""
    if not mail_names.strangers_released(conn):
        return "not_offered"
    if mail_names.recipient(conn, row.from_addr.partition("@")[0]) != row.from_bot or not mail._recipient_enabled(conn, row.from_bot):
        return "withdrawn"
    if row.from_addr != str(mail.Address(row.from_addr.partition("@")[0], label)):
        return "label_changed"  # He has seen it under the name that this Avibe had then.
    if blocked(conn, Binding(**scope), row.target_id):
        return "blocked"
    # A friend by now, or asked to be one: it goes all the same, and is a friend's letter there. He has said yes to it.
    return "contact_blocked" if any(grants._entry(conn, scope, "blocked", each) for each in (row.target_id, row.to_bot)) else None


def answered(conn, scope: dict) -> bool:
    """Whether one that he has just let go, or whose files have just gone up, has not been tried yet: then the exchange does not wait for its next round."""
    ready = select(work.c.id).where(work.c.kind == mail_goes_up.KIND, work.c.slot == outbox.c.row_id, *(work.c[key] == value for key, value in scope.items())).exists()
    return bool(conn.scalar(select(outbox.c.row_id).filter_by(**scope, state="waiting", attempted_at=None).where(outbox.c.stranger.is_(True) | ready).limit(1)))


def end(conn, scope: dict, uid: str, reason: str) -> None:
    """It does not go. Nothing of it has left, so that is certain."""
    mail.outbox_end(conn, (outbox.c.row_id == uid) & (outbox.c.state == "asks"), reason)
    conn.execute(work.delete().filter_by(**scope, kind=KIND, slot=uid))
    conn.execution_options(mail_friends_changed=True)  # The page and the card in the chat say so at once.


def carding(conn, scope: dict, now: datetime) -> list:
    """The letters whose card is still owed, and those nobody has decided in time. Each stands due once for either."""
    found = conn.execute(_held(scope).with_only_columns(outbox.c.row_id, work.c.payload_json, work.c.created_at, letters.c.from_bot, letters.c.to_addr, letters.c.enclosed, func.substr(letters.c.body, 1, 600).label("body")).join(
        letters, letters.c.id == outbox.c.row_id).where(work.c.due_at <= now.isoformat()).order_by(work.c.due_at).limit(20)).all()
    return [_Card(row.row_id, _until(row).isoformat(), json.loads(row.payload_json)["topic"], row.from_bot, row.to_addr.removesuffix(mail._SUFFIX), _first_line(mail_enclosed.beginning(row.body, row.enclosed))) for row in found]


def _first_line(body: str) -> str:
    """Letters between Avibes have no subject. Where a mail shows its own, their first line stands, no longer than one."""
    return next((line.strip() for line in body.splitlines() if line.strip()), "")[:mail.MAX_SUBJECT_CHARS]


@dataclass(frozen=True)
class _Card:
    """What the card of an ordinary mail has, for the lane that shows both."""

    row_id: str
    until: str
    topic: str | None
    from_bot: str
    to_addr: str
    subject: str


def next_at(conn, scope: dict) -> str | None:
    return conn.scalar(_held(scope).with_only_columns(func.min(work.c.due_at)))


def carded(store: mail.MailStore, uid: str, *, scope: dict) -> None:
    with store._connection(write=True, history=True) as conn:
        if row := _letter(conn, scope, uid):
            conn.execute(work.update().filter_by(**scope, kind=KIND, slot=uid).values(due_at=_until(row).isoformat()))


def undecided(store: mail.MailStore, uid: str, *, scope: dict) -> None:
    with store._connection(write=True, history=True) as conn:
        row = _letter(conn, scope, uid)
        if row and _until(row) <= mail._now():
            end(conn, scope, uid, "undecided")


def lost(conn, scope: dict, epoch: str) -> bool:
    """Whether there is one of those that `orphans` ends. Asked with every look of the lane, on the index of the states."""
    return bool(conn.scalar(select(outbox.c.row_id).where(outbox.c.state == "asks", ~_asked(scope, epoch) | _shut_out(scope)).limit(1)))


def _shut_out(scope: dict):
    """He has blocked that Avibe or that address since, wherever he did it: its thread is gone from his page, so he cannot answer this any more."""
    shut = work.alias("shut")
    to = select(letters.c.to_bot).where(letters.c.id == outbox.c.row_id).scalar_subquery()
    return select(shut.c.id).where(shut.c.kind == "blocked", (shut.c.slot == outbox.c.target_id) | (shut.c.slot == to), *(shut.c[key] == value for key, value in scope.items())).exists()


def _asked(scope: dict, epoch: str):
    return select(work.c.id).where(_question(scope), func.json_extract(work.c.payload_json, "$.epoch") == epoch).exists()


def orphans(conn, scope: dict, epoch: str) -> None:
    """Nobody answers these any more: written under another pairing or for another owner, or an earlier version has taken their question
    away with everything else and left the letter. Asked by what is missing, for such a receipt may name no pairing at all."""
    if lost(conn, scope, epoch):
        mail.outbox_end(conn, (outbox.c.state == "asks") & _shut_out(scope), "contact_blocked")
        mail.outbox_end(conn, (outbox.c.state == "asks") & ~_asked(scope, epoch), "pairing_reset")
        conn.execution_options(mail_friends_changed=True)
    # And a question whose letter has ended some other way: taken back, its mailbox closed, its receiver blocked. Until then it lies
    # here seen by nobody, for every reader asks for a letter in that state beside it.
    conn.execute(work.delete().where(work.c.kind == KIND, ~select(outbox.c.row_id).where(outbox.c.row_id == work.c.slot, outbox.c.state == "asks").exists()))
