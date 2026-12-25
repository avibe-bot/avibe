"""The strangers' lane of one exchange round. After friends, a few letters at a time, on budgets of its own."""
from __future__ import annotations

from dataclasses import dataclass, field

from core import mail_names, mail_notice
from core.mail_relay import Failure, RelayError, Stranger
from core.mail_peer import Opened
from core.mail_strangers import StrangerStore
from vibe import mail_custody as custody, mail_identity as identity

AT_ONCE = 8  # A friend's ring must not wait for a long page of strangers.
_FULL, _LOCKED, _ABSENT = 60, 300, 3600


@dataclass
class Hand:
    """Leased rows that wait for their turn. Nobody else opens them, so an old lease does no harm.
    Never kept over a change of the key."""

    revision: str
    rows: list[Stranger] = field(default_factory=list)
    rest: float = 0.0


class StrangerExchange:
    def __init__(self, turn):
        self.turn = turn
        self.store = StrangerStore(turn.store)
        self.locked = False

    def run(self) -> None:
        turn, service = self.turn, self.turn.exchange
        from core.mail_exchange import _future

        with turn.engine.connect() as conn:
            if not mail_names.strangers_released(conn):
                service.strangers = None
                return
        if service.strangers and service.strangers.revision != turn.snapshot.revision:
            service.strangers = None
        try:
            if service.strangers or self._pull():
                if not _future(service.strangers.rest):
                    self._open(service.strangers)
        except RelayError as exc:
            if exc.code != Failure.ABSENT:
                raise
            service.strangers = None
            self._rest(_ABSENT)  # An older avibe.bot, or we are off its list. Friends' letters go on.

    def _rest(self, seconds: float) -> None:
        from core.mail_exchange import _now

        self.turn.exchange.strangers_at = _now() + seconds

    def _pull(self) -> bool:
        from core.mail_exchange import _future

        turn, service = self.turn, self.turn.exchange
        if _future(service.strangers_at) or not turn.relay.available("strangers/pull"):
            return False
        if not self.store.room():
            self._rest(_FULL)
            return False
        rows, delay = turn.relay.pull_strangers(turn.snapshot.current.key_id)
        self._rest(0 if rows else delay)
        if rows:
            service.strangers = Hand(turn.snapshot.revision, list(rows))
        return bool(rows)

    def _open(self, hand: Hand) -> None:
        from core.mail_exchange import _now

        turn, service = self.turn, self.turn.exchange
        done: list[Stranger] = []
        hand.rest = 0.0
        try:
            for row in hand.rows[:AT_ONCE]:
                if service.submitting.is_set():
                    break
                if not self.store.room():
                    hand.rest = _now() + _FULL
                    break
                if not turn.relay.available("strangers/lookup"):
                    # Every opening is counted, and without the directory it decides nothing.
                    hand.rest = _now() + _FULL
                    break
                if turn.work("stranger", self._take, row, item=row.id):
                    done.append(row)
                elif self.locked:
                    # The next one would fare no better, and every try is counted.
                    hand.rest = _now() + _LOCKED
                    service.delays.pop(("stranger", row.id), None)
                    break
                elif turn.network_failed:
                    break
                hand.rows.pop(0)  # What is undecided comes back with another lease.
        finally:
            if not hand.rows:
                service.strangers = None
            elif not hand.rest and not turn.network_failed:
                service.resume = True
            if done:
                turn.check()
                turn.relay.ack_strangers(turn.snapshot.current.key_id, done)

    def _take(self, row: Stranger) -> None:
        turn = self.turn
        turn.commit(self.store.reserve)
        turn.check()
        try:
            opened = identity.open_letter(turn.snapshot, addressed_key_id=row.key_id, letter=row.letter, config=turn.config)
            if isinstance(opened, custody.MailOpenUnavailable):
                # No decision about the letter: the row stays.
                raise custody.MailCustodyError(authorization_required=opened.authorization_required)
        except custody.MailCustodyError:
            self.locked = True
            raise
        if isinstance(opened, custody.MailOpenRejected):
            return
        facts = Opened(row.key_id, row.letter["letter_id"], opened.kind, opened.sender_id, opened.sender_seal_key,
                       opened.sender_sign_key, opened.sender_key_id)
        directory = None
        if self.store.unknown(facts):
            try:
                directory = turn.outside(turn.relay.lookup_stranger, instance_id=facts.sender_id)
            except RelayError as exc:
                if exc.code != Failure.NO_MAILBOX:
                    raise
        taken = turn.commit(self.store.receive, facts, opened.content, directory)
        if taken.wakes:
            mail_notice.notify_arrival(turn.engine, taken.wakes)
