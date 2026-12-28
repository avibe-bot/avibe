"""A key pair of its own for each owner.

When an Avibe is handed to another owner, avibe.bot retires its pair for good. Paired again on the same computer it would stand
still for ever, so it makes a new pair by itself: once, and only where local facts say that the new pairing was a new owner's act.
Every other loss of a pair still stands still and waits for a person.
"""
from __future__ import annotations

from dataclasses import asdict
import hashlib
import json
import logging

from sqlalchemy import select

from core import mail, mail_friends as grants, mail_key_notices, mail_own
from core.mail_relay import Failure, RelayError
from storage.models import mail_friend_work as work, mail_friends as friends, mail_outbox

logger = logging.getLogger(__name__)
#: In ``mail_friend_work``: which pair avibe.bot took, under which pairing, for whom. Written only once it has taken it.
KIND = "key_pair"


def _owner(config) -> str:
    """Whom avibe.bot names as the owner. It is its word: this guards against a mistake, and the new pairing against avibe.bot."""
    from core.handlers.mobile_health import live_owner
    from storage.mobile_store import MobileError

    try:
        subject = live_owner(config)["owner_subject"]
    except MobileError:
        subject = None
    if not subject:
        raise RelayError(Failure.UNAVAILABLE)
    return hashlib.sha256(subject.encode()).hexdigest()


def _fact(round_) -> dict:
    with round_.engine.connect() as conn:
        row = grants._entry(conn, asdict(round_.binding), KIND, "")
        return json.loads(row.payload_json) if row else {}


def remember(round_) -> None:
    """After a registration, once for each pairing. With a new pair for a new owner, he is told in the same step, so once."""
    key_id, epoch = round_.snapshot.current.key_id, round_.scope.pairing_epoch
    fact = _fact(round_)
    service = round_.exchange
    if (fact.get("key_id"), fact.get("epoch")) == (key_id, epoch) or service.owner_at > mail._now().timestamp():
        return
    try:
        owner = _owner(round_.config)
    except RelayError:  # Letters go on without it. Asked again later, for without the fact there is never a new pair.
        service.owner_at = mail._now().timestamp() + 900
        return

    def write():
        with round_.store.store._connection(write=True) as conn:
            if fact and fact.get("key_id") != key_id and fact.get("owner") != owner:
                mail_key_notices.tell(conn, asdict(round_.binding), KIND, "mail.notice.newPair", round_.label, mail._now())
            grants._put(conn, asdict(round_.binding), KIND, "", dict(key_id=key_id, epoch=epoch, owner=owner), mail._now())

    round_.commit(write)


def owed(round_, current) -> bool:
    """avibe.bot has no key of ours and refuses this pair for good. May we make another?"""
    fact = _fact(round_)
    epoch, owner = fact.get("epoch"), fact.get("owner")
    return bool(epoch and owner and fact.get("key_id") == current.key_id and epoch != round_.scope.pairing_epoch
                and not round_.commit(round_.store.has_held, current.key_id) and _owner(round_.config) != owner)


def taken(round_, old, new) -> None:
    """avibe.bot has the new pair. Nothing that still waits here speaks for the owner before in this one's name: his letters, his
    requests, a yes that never went out. And the group of his other Avibes was his. May run again after a cut."""
    scope, c, book = asdict(round_.binding), mail_outbox.c, round_.friends.store

    def write():
        with round_.store.store._connection(write=True) as conn:
            mail.outbox_end(conn, c.state.in_(("waiting", "held")) & (c.backend_origin == scope["backend_origin"])
                            & (c.local_instance_id == scope["local_instance_id"]), "pairing_reset")
            unsent = select(work.c.slot).filter_by(**scope).where(work.c.kind.in_(("request", "yes")))
            for row in conn.execute(select(friends).filter_by(**scope).where(
                    friends.c.state.in_(("asked", "no_answer")) | friends.c.instance_id.in_(unsent))).all():
                book.remove_in(conn, row)
            mail_own.OwnAvibes(book).let_go(conn)

    round_.commit(write)
    logger.warning("Mail key pair replaced after a change of owner: %s, now %s", old.key_id[:8], new.key_id[:8])
