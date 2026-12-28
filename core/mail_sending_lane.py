"""The lane of ordinary mail that goes out: one mail at a time, and what became of the earlier ones.

avibe.bot notes each mail before it asks Amazon, by our number for it. So the same call may be made again until there is an
answer: from its note it says what became of the first one, and never sends a second.
"""
from __future__ import annotations

import logging
import time
from dataclasses import asdict
from datetime import datetime, timedelta

from sqlalchemy import func, select

from core import mail, mail_names, mail_sending as store
from core.mail_fetch import Beside
from core.mail_pins import Binding
from core.runtime_work import RuntimeWorkItem, RuntimeWorkLane
from storage.models import mail_sending as sending

logger = logging.getLogger(__name__)
_OFTEN, _SELDOM, _REST = 300, 3600, 30
#: avibe.bot's word, and the reason that is written down for the partner. The mail does not go any more.
_ENDS = {word: word for word in ("day_full", "address_full", "stopped", "label_changed", "not_yours", "kind_refused", "too_many_avibes")} | {"different_letter": "failed"}


class OutgoingMail(Beside):
    seconds = 150.0

    def __init__(self, exchange):
        super().__init__(exchange)
        self.asked_at = 0.0
        self.rest_until = 0.0

    def _here(self) -> tuple[Binding, str] | None:
        scope = self.exchange.service._scope if self._ready() else None
        return (Binding(scope[0].backend_origin, scope[0].instance_id), scope[2]) if scope else None

    def scan(self, *, limit: int, occupied: frozenset[str], cursor: str | None) -> tuple[list[RuntimeWorkItem], bool]:
        if occupied or time.monotonic() < self.rest_until or not (here := self._here()):
            return [], False
        with self.engine.connect() as conn:
            if not mail_names.sending_released(conn):
                return [], False
            now, scope = mail._now(), asdict(here[0])
            if not store.due(conn, scope, now) and not self._outcomes_due(conn, scope, now):
                return [], False
        return [RuntimeWorkItem("mail_sending", "mail_sending")], False

    def _outcomes_due(self, conn, scope: dict, now: datetime) -> bool:
        newest, since = store.newest_open(conn, scope, now), now.timestamp() - self.asked_at
        if not newest:
            return False
        return not 0 <= since < (_OFTEN if newest > (now - timedelta(days=3)).isoformat() else _SELDOM)

    async def process(self, item: RuntimeWorkItem) -> None:
        delay = await self.exchange.supervisor.run_sync(self.step)
        if delay is not None:
            self.exchange.supervisor.notify_lane_after(RuntimeWorkLane.MAIL_SENDING, delay)

    def step(self) -> float | None:
        """One mail, or the outcomes. When the next try is due, if there is one."""
        if not (here := self._here()):
            return None
        scope = asdict(here[0])
        try:
            with self.engine.connect() as conn:
                uid = store.due(conn, scope, mail._now())
                asks = not uid and self._outcomes_due(conn, scope, mail._now())
            if uid:
                self._send(*here, uid)
            elif asks:
                self._ask(here[0])
        except Exception as exc:  # Never its words: they may hold the mail.
            logger.warning("Ordinary mail waits: %s", type(exc).__name__)
            self.rest_until = time.monotonic() + _REST
            return _REST
        with self.engine.connect() as conn:
            next_at = conn.scalar(store._waiting(scope).with_only_columns(func.min(sending.c.due_at)))
        return None if not next_at else min(3600.0, max(0.0, (datetime.fromisoformat(next_at) - mail._now()).total_seconds()))

    def _send(self, binding: Binding, label: str, uid: str) -> None:
        from core.mail_relay import Failure, RelayError, Unsent

        letters = mail.MailStore(self.exchange.service.engine)
        relay, turn = self._relay()
        leaves = turn.commit(store.leaving, letters, binding, label, uid)
        if not leaves:
            return
        call, tries = leaves
        try:
            said = relay.send_outside(turn.snapshot.current.key_id, call, before_write=lambda deadline: turn.commit(store.parted, letters, uid))
        except Unsent as no:
            if no.word in _ENDS:
                store.not_out(letters, uid, reason=_ENDS[no.word], why=no.why)
            elif no.word == "again" and tries <= 3:  # Its place at Amazon is made with the first mail.
                store.not_out(letters, uid, wait=1)
            else:
                store.not_out(letters, uid, wait=max(no.retry_after, 3600 if no.word == "not_offered" else 60))
        except RelayError as exc:
            if exc.code == Failure.INVALID:
                logger.warning("avibe.bot does not take an ordinary mail as it is written")
                store.not_out(letters, uid, reason="failed")
            elif not exc.code.uncertain_after_write:
                store.not_out(letters, uid, wait=3600 if exc.code == Failure.ABSENT else None)
        else:
            with letters._connection(write=True, history=True, durable=True) as conn:
                store.settle(conn, uid, said.state, said.reason, said.message_id)

    def _ask(self, binding: Binding) -> None:
        self.asked_at = mail._now().timestamp()  # Also when it fails: the next time is soon enough.
        letters, scope = mail.MailStore(self.exchange.service.engine), asdict(binding)
        with self.engine.connect() as conn:
            after = conn.scalar(select(func.max(sending.c.change)).filter_by(**scope)) or 0
        relay, turn = self._relay()
        for _ in range(20):
            found, last, more, until = relay.outside_outcomes(after)
            if last < after:  # avibe.bot has begun to count anew. A state never goes back, so all of it may come again.
                after = 0
                continue
            with letters._connection(write=True, history=True, durable=True) as conn:
                for one in found:
                    if uid := conn.scalar(select(sending.c.row_id).filter_by(**scope, letter_id=one.letter_id)):
                        store.settle(conn, uid, one.state, one.reason, one.message_id, one.change)
                store.remember(conn, until)
                store.give_up(conn, scope, mail._now())
            if not more or not found:
                return
            after = found[-1].change
