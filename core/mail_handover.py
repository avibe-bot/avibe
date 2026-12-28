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

from core import mail, mail_friends as grants, mail_key_notices
from core.mail_relay import Failure, RelayError
from storage.models import mail_outbox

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
    """After a registration, once for each pairing."""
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
            grants._put(conn, asdict(round_.binding), KIND, "", dict(key_id=key_id, epoch=epoch, owner=owner), mail._now())

    round_.commit(write)


def owed(round_, current) -> bool:
    """avibe.bot has no key of ours and refuses this pair for good. May we make another?"""
    fact = _fact(round_)
    epoch, owner = fact.get("epoch"), fact.get("owner")
    return bool(epoch and owner and fact.get("key_id") == current.key_id and epoch != round_.scope.pairing_epoch
                and not round_.commit(round_.store.has_held, current.key_id) and _owner(round_.config) != owner)


def taken(round_, old, new) -> None:
    """avibe.bot has the new pair. What still waits here was written for the owner before, and does not go out in this one's name."""
    scope, c = asdict(round_.binding), mail_outbox.c

    def write():
        with round_.store.store._connection(write=True) as conn:
            mail.outbox_end(conn, c.state.in_(("waiting", "held")) & (c.backend_origin == scope["backend_origin"])
                            & (c.local_instance_id == scope["local_instance_id"]), "pairing_reset")
            mail_key_notices.tell(conn, scope, KIND, "mail.notice.newPair", round_.label, mail._now())

    round_.commit(write)
    logger.warning("Mail key pair replaced after a change of owner: %s, now %s", old.key_id[:8], new.key_id[:8])
