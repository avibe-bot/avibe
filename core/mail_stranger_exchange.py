"""The strangers' lane of one exchange round. After friends, a few letters at a time, on budgets of its own."""
from __future__ import annotations

from dataclasses import dataclass, field

from core import mail_names, mail_notice
from core.mail_relay import Failure, RelayError, Stranger
from core.mail_peer import Opened
from core.mail_strangers import StrangerStore
from vibe import mail_custody as custody, mail_identity as identity

AT_ONCE = 8  # A friend's ring must not wait for a long page of strangers.
_REST = 3600


@dataclass
class Hand:
    """Leased rows that wait for their turn. Never kept over a change of the key."""

    revision: str
    rows: list[Stranger] = field(default_factory=list)


class StrangerExchange:
    def __init__(self, turn):
        self.turn = turn
        self.store = StrangerStore(turn.store)

    def run(self) -> None:
        turn, service = self.turn, self.turn.exchange
        from core.mail_exchange import _future, _now

        with turn.engine.connect() as conn:
            if not mail_names.strangers_released(conn):
                service.strangers = None
                return
        key = turn.snapshot.current.key_id
        if service.strangers and service.strangers.revision != turn.snapshot.revision:
            service.strangers = None
        if not service.strangers:
            if _future(service.strangers_at) or not turn.relay.available("strangers/pull"):
                return
            if not self.store.room():
                service.strangers_at = _now() + 60
                return
            try:
                rows, delay = turn.relay.pull_strangers(key)
            except RelayError as exc:
                if exc.code != Failure.ABSENT:
                    raise
                service.strangers_at = _now() + _REST  # An older avibe.bot. Friends' letters go on.
                return
            service.strangers_at = 0 if rows else _now() + delay
            if not rows:
                return
            service.strangers = Hand(turn.snapshot.revision, list(rows))
        done: list[Stranger] = []
        try:
            for row in service.strangers.rows[:AT_ONCE]:
                if service.submitting.is_set() or not self.store.room():
                    break
                if turn.work("stranger", self._take, row, item=row.id):
                    done.append(row)
                elif turn.network_failed or ("stranger", row.id) not in service.delays:
                    break
        finally:
            # What is undecided comes back with another lease. Nothing waits here for long.
            service.strangers.rows = service.strangers.rows[AT_ONCE:]
            if not service.strangers.rows:
                service.strangers = None
            if done:
                turn.check()
                turn.relay.ack_strangers(key, done)
        service.resume = service.resume or bool(service.strangers)

    def _take(self, row: Stranger) -> None:
        turn = self.turn
        turn.commit(self.store.reserve)
        turn.check()
        opened = identity.open_letter(turn.snapshot, addressed_key_id=row.key_id, letter=row.letter, config=turn.config)
        if isinstance(opened, custody.MailOpenUnavailable):
            # No decision about the letter: the row stays, and the next ones would fare no better.
            raise custody.MailCustodyError(authorization_required=opened.authorization_required)
        if isinstance(opened, custody.MailOpenRejected):
            return
        facts = Opened(row.key_id, row.letter["letter_id"], opened.kind, opened.sender_id, opened.sender_seal_key,
                       opened.sender_sign_key, opened.sender_key_id)
        directory = None
        if self.store.unknown(facts):
            try:
                directory = turn.relay.lookup_stranger(facts.sender_id)
            except RelayError as exc:
                if exc.code == Failure.ABSENT:
                    raise RelayError(Failure.UNAVAILABLE) from None
                if exc.code != Failure.NO_MAILBOX:
                    raise
        taken = turn.commit(self.store.receive, facts, opened.content, directory)
        if taken.wakes:
            mail_notice.notify_arrival(turn.engine, taken.wakes)
