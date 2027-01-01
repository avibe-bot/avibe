"""The lane of ordinary mail that goes out: one mail at a time, and what became of the earlier ones. And of the cards of all that waits for
its user, letters to Avibes that are no friends among them: those leave by the exchange, and only their question is handled here.

avibe.bot notes each mail before it asks Amazon, by our number for it. So the same call may be made again until there is an
answer: from its note it says what became of the first one, and never sends a second.
"""
from __future__ import annotations

import logging
import time
import traceback
from dataclasses import asdict
from datetime import datetime
from functools import partial

from sqlalchemy import select

from core import mail, mail_asks, mail_goes_up, mail_names, mail_send_cards, mail_sending as store
from core.mail_fetch import Beside
from core.mail_pins import Binding
from core.runtime_work import RuntimeWorkItem, RuntimeWorkLane
from storage.models import mail_sending as sending

logger = logging.getLogger(__name__)
_OFTEN, _SELDOM, _REST = 300, 3600, 30
#: avibe.bot's word, and the reason that is written down for the partner. The mail does not go any more.
_ENDS = {word: word for word in ("day_full", "address_full", "stopped", "label_changed", "not_yours", "kind_refused", "too_many_avibes")} | {"different_letter": "failed", "files_unreadable": "files_missing"}
#: Said before avibe.bot has looked whether it knows the mail already. An earlier try may have arrived all the same.
_UNLOOKED = frozenset({"rate_limited", "different_letter"})


class OutgoingMail(Beside):
    seconds = 150.0

    def __init__(self, exchange):
        super().__init__(exchange)
        self.asked_at = 0.0
        self.rest_until = 0.0
        self.cards_rest_until = 0.0  # Of its own: a card that cannot be shown keeps no other mail waiting.

    def _here(self) -> tuple[Binding, str] | None:
        scope = self.exchange.service._scope if self._ready() else None
        return (Binding(scope[0].backend_origin, scope[0].instance_id), scope[2]) if scope else None

    def _epoch(self) -> str:
        return self.exchange.service._scope[0].pairing_epoch

    def scan(self, *, limit: int, occupied: frozenset[str], cursor: str | None) -> tuple[list[RuntimeWorkItem], bool]:
        if occupied or time.monotonic() < self.rest_until or not (here := self._here()):
            return [], False
        with self.engine.connect() as conn:
            now, scope = mail._now(), asdict(here[0])
            asks = time.monotonic() >= self.cards_rest_until and (mail_asks.lost(conn, scope, self._epoch()) or mail_asks.carding(conn, scope, now))
            if not asks and not mail_names.sending_released(conn):
                return [], False
            if not (asks or store.due(conn, scope, now) or time.monotonic() >= self.cards_rest_until and store.carding(conn, scope, now) or self._outcomes_due(conn, scope, now) or store.unsettled(conn, scope, now)):
                return [], False
        return [RuntimeWorkItem("mail_sending", "mail_sending")], False

    def _outcomes_due(self, conn, scope: dict, now: datetime) -> bool:
        """Also where nothing has left yet: the same answer says whether avibe.bot sends for this Avibe at all. Once an hour, sooner while
        there is something to hear or it has never said."""
        days = store.told_until(conn, scope, now)
        soon = "open" not in store.word(conn) if days is None else days < 3
        return not 0 <= now.timestamp() - self.asked_at < (_OFTEN if soon else _SELDOM)

    async def process(self, item: RuntimeWorkItem) -> None:
        await self._cards()
        delay = await self.exchange.supervisor.run_sync(self.step)
        if delay is not None:
            self.exchange.supervisor.notify_lane_after(RuntimeWorkLane.MAIL_SENDING, delay)

    async def _cards(self) -> None:
        """Into the partner's chat, once for each mail that waits for its user; or its end, when nobody has decided in time."""
        if time.monotonic() < self.cards_rest_until:
            return
        run, letters = self.exchange.supervisor.run_sync, mail.MailStore(self.exchange.service.engine)
        try:
            for row, undecided, carded in await run(self._owed):
                if row.until <= mail._now().isoformat():
                    await run(partial(undecided, letters, row.row_id))
                elif self.exchange._translate and await mail_send_cards.post(letters.engine, row, self.exchange._translate):
                    await run(partial(carded, letters, row.row_id))
                else:
                    self.cards_rest_until = time.monotonic() + _REST  # Still owed, and so are the others. A later round tries again.
                    return
        except Exception as exc:
            at = traceback.extract_tb(exc.__traceback__)[-1]  # Where, never what: the words of an exception may be those of a mail.
            logger.warning("A mail waits for its user, and its card could not be shown: %s at %s:%s", type(exc).__name__, at.name, at.lineno)
            self.cards_rest_until = time.monotonic() + _REST

    def _owed(self) -> list:
        """Each with the two ways to go on: its days are over, or its card stands."""
        if not (here := self._here()):
            return []
        scope, epoch = asdict(here[0]), self._epoch()
        with self.engine.connect() as conn:
            lost, cards = mail_asks.lost(conn, scope, epoch), mail_asks.carding(conn, scope, mail._now())
            mails = store.carding(conn, scope, mail._now()) if mail_names.sending_released(conn) else []
        if lost:
            with mail.MailStore(self.engine)._connection(write=True, history=True) as conn:
                mail_asks.orphans(conn, scope, epoch)
        return [(row, store.undecided, store.carded) for row in mails] + [
            (row, partial(mail_asks.undecided, scope=scope), partial(mail_asks.carded, scope=scope)) for row in cards]

    def step(self) -> float | None:
        """One mail, or the outcomes. When the next try is due, if there is one."""
        if not (here := self._here()):
            return None
        scope = asdict(here[0])
        try:
            with self.engine.connect() as conn:
                if not mail_names.sending_released(conn):
                    return self._next(conn, scope, mails=False)
                old = store.unsettled(conn, scope, mail._now())
            if old:  # Needs nobody else's word.
                store.give_up(mail.MailStore(self.exchange.service.engine), scope)
            with self.engine.connect() as conn:
                uid = store.due(conn, scope, mail._now())
                asks = not uid and self._outcomes_due(conn, scope, mail._now())
            if uid:
                self._send(*here, uid)
            elif asks:
                self._ask(here[0])
        except Exception as exc:  # Never its words: they may hold the mail.
            from core.mail_relay import RelayError

            why = exc.why or exc.code.value if isinstance(exc, RelayError) else type(exc).__name__  # Our own words for what went wrong.
            logger.warning("Ordinary mail waits: %s", why)
            self.rest_until = time.monotonic() + _REST
            return _REST
        with self.engine.connect() as conn:
            return self._next(conn, scope, mails=True)

    def _next(self, conn, scope: dict, *, mails: bool) -> float | None:
        def until(at: str) -> float:
            return max(0.0, (datetime.fromisoformat(at) - mail._now()).total_seconds())

        waits = [until(at)] if mails and (at := store.next_at(conn, scope, "ready", "sending")) else []
        for at in (mail_asks.next_at(conn, scope), store.next_at(conn, scope, "asks") if mails else None):
            if at:  # Woken before its rest is over, the lane would find nothing to do and wake nobody again.
                waits.append(max(until(at), self.cards_rest_until - time.monotonic()))
        return min(3600.0, *waits) if waits else None

    def _send(self, binding: Binding, label: str, uid: str) -> None:
        from core.mail_relay import Failure, RelayError, Unsent

        letters = mail.MailStore(self.exchange.service.engine)
        with self.engine.connect() as conn:
            seen = conn.scalar(select(sending.c.approved_at).filter_by(row_id=uid))
        unheard = None  # Or how long to wait for the word that is missing.
        if not seen:
            # His user has not pressed Send for this very mail. So avibe.bot is asked first, each time, whether somebody has reported one
            # meanwhile: then he sees this one before it goes. Without an answer it does not go, but everything else that ends it holds.
            try:
                unheard = None if self._ask(binding) else 3600.0
            except RelayError as exc:
                unheard = float(exc.retry_after or 0)
        relay, turn = self._relay()
        mine = (binding, turn.scope.pairing_epoch, label, uid)
        leaves = turn.commit(store.leaving, letters, *mine, unheard=unheard)
        if not leaves:
            return
        call, tries, earlier = leaves
        wait = min(3600, 15 * 2 ** (tries - 1))
        try:
            said = relay.send_outside(turn.snapshot.current.key_id, call, before_write=lambda deadline: turn.commit(store.parted, letters, *mine))
        except store.NoLonger:
            return
        except Unsent as no:
            never = not earlier or no.word not in _UNLOOKED
            if no.word in _ENDS:
                store.after_no(letters, uid, never=never, reason=_ENDS[no.word], why=no.why)
            elif no.word == "files_missing" and never:
                store.up_again(letters, binding, uid)
            elif no.word == "again" and tries <= 3:  # Its place at Amazon is made with the first mail.
                store.after_no(letters, uid, never=never, wait=1)
            else:
                store.after_no(letters, uid, never=never, wait=max(no.retry_after, 3600 if no.word == "not_offered" else 60))
        except RelayError as exc:
            if exc.code == Failure.INVALID:
                logger.warning("avibe.bot does not take an ordinary mail as it is written: %s", uid)
                store.after_no(letters, uid, never=not earlier, reason="failed")
            elif exc.code.uncertain_after_write:
                store.later(letters, uid, wait)
                self.asked_at = 0.0  # avibe.bot may know already what became of it.
            else:
                store.after_no(letters, uid, never=not earlier, wait=3600 if exc.code == Failure.ABSENT else max(wait, exc.retry_after))
        else:
            with letters._connection(write=True, history=True, durable=True) as conn:
                store.settle(conn, uid, said.state, said.reason, said.message_id)

    def _ask(self, binding: Binding) -> bool:
        """What avibe.bot knows about the mails of this Avibe. No: it sends none for it now, and that is remembered."""
        from core.mail_relay import Failure, RelayError

        self.asked_at = mail._now().timestamp()  # Also when it fails: the next time is soon enough.
        letters, scope = mail.MailStore(self.exchange.service.engine), asdict(binding)
        with self.engine.connect() as conn:
            after = store.word(conn).get("after") or 0
        relay, turn = self._relay()

        relay.takes_files = mail_goes_up.can(self.engine, turn.config)  # Only who can seal a file hears that larger ones may go up first.

        def told(found, until, after, lays):
            with letters._connection(write=True, history=True, durable=True) as conn:
                for one in found:
                    if uid := conn.scalar(select(sending.c.row_id).filter_by(**scope, letter_id=one.letter_id)):
                        store.settle(conn, uid, one.state, one.reason, one.message_id, one.change)
                store.remember(conn, until, after, of=turn.scope.pairing_epoch, lays=lays)

        def shut():
            with letters._connection(write=True) as conn:
                had = store.word(conn)
                store.remember(conn, had.get("ask_until"), had.get("after") or 0, open_=False, of=turn.scope.pairing_epoch)

        for _ in range(20):
            try:
                found, last, more, until, lays = relay.outside_outcomes(after)
            except RelayError as exc:
                if exc.code == Failure.ABSENT:  # Not for this Avibe, not now. Nothing it knows of earlier mails is forgotten.
                    turn.commit(shut)
                    return False
                raise
            if last < after:  # avibe.bot has begun to count anew. A state never goes back, so all of it may come again.
                after = 0
                continue
            after = found[-1].change if more and found else last
            turn.commit(told, found, until, after, lays)  # Unpaired meanwhile, it is a word for somebody else.
            if not more or not found:
                break
        return True
