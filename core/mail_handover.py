"""A key pair of its own for each owner.

When an Avibe is handed to another owner, avibe.bot retires its pair for good. Paired again on the same computer it would stand
still for ever, so it makes a new pair by itself: once, and only where local facts say that the new pairing was a new owner's act.

Every other loss of a pair stands still and waits for a person: a new computer, a reset, a copy without the key. Where no key is
here at all, he has spoken when he opens a mailbox on this computer after this pairing: then a new pair is made, once. A key that is
here and cannot be read is no such case.
"""
from __future__ import annotations

from dataclasses import asdict
import hashlib
import json
import logging

from sqlalchemy import select

from core import mail, mail_asks, mail_friends as grants, mail_key_notices, mail_names, mail_own
from core.mail_relay import Failure, RelayError
from storage.models import mail_friend_work as work, mail_friends as friends, mail_outbox, mail_sending, state_meta
from vibe import mail_identity as identity

logger = logging.getLogger(__name__)
#: In ``mail_friend_work``: which pair avibe.bot took, under which pairing, for whom. Written only once it has taken it.
#: Beside it, while a new pair is made: from which one, and under which pairing.
#: And his own word: that he has opened a mailbox here, and under which pairing.
KIND, _MARK, _WORD = "key_pair", "handover", "by_hand"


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


def opened(conn, config) -> None:
    """The owner has opened a mailbox by hand. Nobody else comes here. Where it cannot be written down, the mailbox is not opened either:
    open and without his word it could stay dead for good."""
    from core.mail_names import Refused
    from vibe.account_session_revoke import pairing_epoch_for_identity
    from vibe.system_secrets import resolve_remote_access

    cloud, status = resolve_remote_access(config)
    if status.error:
        raise Refused("later", 503)
    if not (credentials := cloud.runtime_credentials()):
        raise Refused("not_paired")
    scope, epoch = dict(backend_origin=credentials[0], local_instance_id=credentials[1]), pairing_epoch_for_identity(*credentials)
    row = grants._entry(conn, scope, KIND, _WORD)
    said = json.loads(row.payload_json) if row else {}
    # Every opening begins anew. What an earlier one of this pairing was about to replace is not forgotten: he may still have to be told.
    grants._put(conn, scope, KIND, _WORD, dict(epoch=epoch, old=said.get("old") if said.get("epoch") == epoch else None), mail._now())


def his_word(round_, named: str | None) -> bool:
    """No key is here. Has he said that this computer is to have one? ``named``: the pair that avibe.bot holds for this Avibe.

    One word makes one pair, whatever avibe.bot answers from one time to the next: what is begun is written down, with the pair it
    replaces, before the new one is made."""
    said, candidate = _read(round_, _WORD), round_.snapshot.candidate
    if said.get("epoch") != round_.scope.pairing_epoch:
        return False
    taken = candidate is not None and candidate.key_id == named
    if not said.get("begun") and candidate and not taken:
        # From another time, and never taken. Perhaps it is refused for good, and then nothing would come of his word.
        round_.check()
        round_.snapshot = identity.drop_candidate(round_.snapshot, config=round_.config)
    begun = dict(said, begun=True, old=said.get("old") or (None if taken else named))
    if begun != said:
        def write():
            with round_.store.store._connection(write=True) as conn:
                grants._put(conn, asdict(round_.binding), KIND, _WORD, begun, mail._now())

        round_.commit(write)
    return True


def spent(round_, new) -> None:
    """avibe.bot has the pair of this computer. His word was for this one, and whoever loses it speaks again. A word that lay here for
    months would let a copy of this home make a pair by itself, and end the one that runs."""
    said = _read(round_, _WORD)
    if not said:
        return

    def write():
        with round_.store.store._connection(write=True) as conn:
            if said.get("old") not in (None, new.key_id) and said.get("epoch") == round_.scope.pairing_epoch:
                mail_key_notices.tell(conn, asdict(round_.binding), "by_hand:" + new.key_id, "mail.notice.startedAnew", round_.label, mail._now())
            conn.execute(work.delete().filter_by(**asdict(round_.binding), kind=KIND, slot=_WORD))

    round_.commit(write)


def _read(round_, slot="") -> dict:
    with round_.engine.connect() as conn:
        row = grants._entry(conn, asdict(round_.binding), KIND, slot)
        return json.loads(row.payload_json) if row else {}


def remember(round_) -> None:
    """After a registration, once for each pairing. With a new pair for a new owner, he is told in the same step, so once."""
    from core.mail_exchange import _future

    key_id, epoch, service = round_.snapshot.current.key_id, round_.scope.pairing_epoch, round_.exchange
    spent(round_, round_.snapshot.current)  # He opened another one while all was well.
    fact = _read(round_)
    if fact.get("owner") and (fact.get("key_id"), fact.get("epoch")) == (key_id, epoch) or _future(service.owner_at):
        return
    try:
        owner = _owner(round_.config)
        # A computer that was paired before still hears who the owner is, after a transfer too. Whoever is asked for its key does
        # not: so if avibe.bot has this very pair now, nobody else was the owner a moment ago.
        record = round_.relay.get()
    except RelayError as exc:
        if exc.code in (Failure.REBIND, Failure.UNAUTHORIZED, Failure.ABSENT):
            raise
        # Letters go on without it. Asked again later, for without the fact there is never a new pair.
        service.owner_at = mail._now().timestamp() + 900
        return
    if not record.on or record.key_id != key_id:
        service.active = None
        return

    def write():
        with round_.store.store._connection(write=True) as conn:
            mark = grants._entry(conn, asdict(round_.binding), KIND, _MARK)
            if mark and json.loads(mark.payload_json).get("taken") == key_id:  # It says what `taken` did, and nothing else changes a pair so.
                mail_key_notices.tell(conn, asdict(round_.binding), "handover:" + key_id, "mail.notice.newPair", round_.label, mail._now())
            conn.execute(work.delete().filter_by(**asdict(round_.binding), kind=KIND, slot=_MARK))
            grants._put(conn, asdict(round_.binding), KIND, "", dict(key_id=key_id, epoch=epoch, owner=owner), mail._now())

    round_.commit(write)


def under_way(round_, current) -> tuple[bool, bool]:
    """Whether a handover of this very pair made the candidate, and whether it was under this pairing."""
    mark = _read(round_, _MARK)
    ours = mark.get("old") == current.key_id
    return ours, ours and mark.get("epoch") == round_.scope.pairing_epoch


def begin(round_, current) -> None:
    """Before the candidate is made: whatever comes between leaves no candidate that nobody knows the reason of."""
    with round_.store.store._connection(write=True) as conn:
        grants._put(conn, asdict(round_.binding), KIND, _MARK, dict(old=current.key_id, epoch=round_.scope.pairing_epoch), mail._now())


def owed(round_, current) -> bool:
    """avibe.bot has no key of ours and refuses this pair for good. May we make another?"""
    fact = _read(round_)
    epoch, owner = fact.get("epoch"), fact.get("owner")
    return bool(epoch and owner and fact.get("key_id") == current.key_id and epoch != round_.scope.pairing_epoch
                and not round_.commit(round_.store.has_held, current.key_id) and _owner(round_.config) != owner)


def taken(round_, old, new) -> None:
    """avibe.bot has the new pair. Nothing that still waits here speaks for the owner before in this one's name: his letters, his
    requests, a yes that never went out. And the group of his other Avibes was his. Once, also when a cut brings us here again."""
    scope, c, book = asdict(round_.binding), mail_outbox.c, round_.friends.store
    mark = _read(round_, _MARK)
    if mark.get("taken") == new.key_id:
        return

    def write():
        with round_.store.store._connection(write=True) as conn:
            mail.outbox_end(conn, c.state.in_(mail.NOT_GONE) & (c.backend_origin == scope["backend_origin"])
                            & (c.local_instance_id == scope["local_instance_id"]), "pairing_reset")
            mail.outbox_end(conn, (c.state == "waiting") & c.row_id.in_(select(mail_sending.c.row_id).where(
                mail_sending.c.pairing_epoch != round_.scope.pairing_epoch)), "pairing_reset")  # Ordinary mail has its pairing beside it.
            mail_asks.orphans(conn, scope, round_.scope.pairing_epoch)  # Their question too is of the owner before.
            conn.execute(state_meta.delete().filter_by(key=mail_names.SENDING_WORD))  # avibe.bot counts for each owner anew.
            unsent = select(work.c.slot).filter_by(**scope).where(work.c.kind.in_(("request", "yes")))
            for row in conn.execute(select(friends).filter_by(**scope).where(
                    friends.c.state.in_(("asked", "no_answer")) | friends.c.instance_id.in_(unsent))).all():
                book.remove_in(conn, row)
            mail_own.OwnAvibes(book).let_go(conn)
            grants._put(conn, scope, KIND, _MARK, dict(mark, taken=new.key_id), mail._now())

    round_.commit(write)
    logger.warning("Mail key pair replaced after a change of owner: %s, now %s", old.key_id[:8], new.key_id[:8])
