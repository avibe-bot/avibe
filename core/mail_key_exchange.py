"""Fetching the public key list, one page of one exchange round, after everybody's letters. Asleep without the job's keys in the build."""
from __future__ import annotations

from dataclasses import asdict
import hashlib
import json
import logging
import sqlite3
import time

from core import mail, mail_friends as grants, mail_key_file, mail_key_list
from core.mail_key_file import KeyFile, NotThis, Signed, TwoLists
from core.mail_key_list import Head
from core.mail_relay import Failure, RelayError
from vibe import mail_identity as identity
from vibe.mail_custody import decode_field, encode_field

logger = logging.getLogger(__name__)
KIND = "key_list"  # In ``mail_friend_work``: the newest head we ever had, and the proof of two lists.
_EVERY, _SOON = 3600, 300
_PAGES = 200  # At once, then the hour is over. An honest list of 400,000 lines, and the end of one that comes line by line.


class KeyListExchange:
    def __init__(self, turn):
        self.turn = turn

    def run(self) -> None:
        """Whatever goes wrong here, letters are fine without it: it changes neither their state nor their turn."""
        from core.mail_exchange import _future, _now

        service, began, rest = self.turn.exchange, time.monotonic(), _EVERY
        if not mail_key_file.WITNESSES or _future(service.list_at):
            return
        service.list_pages += 1
        try:
            if self._page():
                # Three times as long for everybody else as this page has taken: a slow answer does not hold the lane.
                spent = time.monotonic() - began
                rest = 3 * spent if spent > 1 else 0
        except RelayError as exc:
            if exc.code in (Failure.NETWORK, Failure.LIMIT, Failure.UNAVAILABLE):
                rest = max(_SOON, exc.retry_after)
            # Else an avibe.bot without the list, or with a shorter one than ours.
        except (sqlite3.Error, OSError) as exc:
            rest = _SOON
            logger.warning("Mail key list: %s", type(exc).__name__)
        if rest >= _EVERY or service.list_pages >= _PAGES:
            rest, service.list_pages = _EVERY, 0  # Only an hour of rest begins the count anew.
        service.list_at = _now() + rest if rest else 0
        service.resume |= not rest

    def _file(self) -> KeyFile | None:
        turn, service = self.turn, self.turn.exchange
        if service.list_key is None:
            service.list_key = turn.relay.get().list_key
        if service.list_key is None:
            return None
        mark = mail_key_list.fingerprint(service.list_key)
        self.slot = hashlib.sha256(turn.scope.backend_origin.encode() + b"\0" + mark).hexdigest()[:16]
        file = KeyFile(identity.mail_key_path().with_name(f"mail-key-list-{self.slot}.db"), mark)
        try:
            file.newest(), file.tip()
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc):
                raise  # Busy, or a full disk.
            self._away(file)
        except sqlite3.DatabaseError:
            self._away(file)
        return file

    @staticmethod
    def _away(file: KeyFile) -> None:
        """Only for a file that is broken, and only from here: whoever reads it says that nobody counts, and leaves it where it is."""
        for end in ("", "-wal", "-shm"):
            file.path.with_name(file.path.name + end).unlink(missing_ok=True)  # It can all be fetched again.

    def _page(self) -> bool:
        """Whether there is more to ask for at once: only as long as our copy grows, and no further than the job has signed."""
        turn = self.turn
        if (file := self._file()) is None:
            return False
        tip, known = file.tip(), self._known()
        page = turn.relay.key_list(tip)
        turn.check()
        try:
            # The newest head we ever had speaks along. The file can be lost, or put back from a copy, and another list come in its place.
            true = file.take(tip, page.lines, [*page.heads, *([known] if known else [])])
        except NotThis:
            turn.exchange.list_key = None  # The next hour begins with everything asked anew.
            return False
        except TwoLists as two:
            turn.commit(self._two_lists, two)
            return False
        service, newest = turn.exchange, file.newest()
        if newest and newest != known and (not known or newest.head.n >= known.head.n and newest.head.time >= known.head.time):
            turn.commit(self._put, self.slot, _wire(newest))
            service.list_lied = None
        if true:
            return page.more and file.tip() > tip
        if service.list_lied != self.slot:
            service.list_lied = self.slot
            return False
        # Twice, and nothing was confirmed in between: it may be our own beginning that belongs to another list. Fetched anew from the
        # first line, the same answers are the proof of two lists, or simply the true one.
        file.forget()
        service.list_lied = None
        return True

    def _known(self) -> Signed | None:
        with self.turn.engine.connect() as conn:
            row = grants._entry(conn, asdict(self.turn.binding), KIND, self.slot)
        if not row:
            return None
        said = json.loads(row.payload_json)
        return Signed(Head(said["n"], decode_field(said["value"], 32), said["time"]), said["key"], decode_field(said["sig"], 64))

    def _two_lists(self, two: TwoLists) -> None:
        with self.turn.store.store._connection(write=True) as conn:
            scope, slot = asdict(self.turn.binding), self.slot + ":two"
            if not grants._entry(conn, scope, KIND, slot):  # The first proof stays.
                grants._put(conn, scope, KIND, slot, dict(ours=_wire(two.ours), theirs=_wire(two.theirs)), mail._now())
                logger.error("Mail key list: two lists were signed")

    def _put(self, slot: str, payload: dict) -> None:
        with self.turn.store.store._connection(write=True) as conn:
            grants._put(conn, asdict(self.turn.binding), KIND, slot, payload, mail._now())


def _wire(each: Signed) -> dict:
    return dict(n=each.head.n, value=encode_field(each.head.value), time=each.head.time, key=each.key, sig=encode_field(each.sig))
