"""Fetching the public key list, one page of one exchange round, after everybody's letters. Asleep without the job's keys in the build."""
from __future__ import annotations

from dataclasses import asdict
import hashlib
import json
import logging
import sqlite3

from core import mail, mail_friends as grants, mail_key_file, mail_key_list
from core.mail_key_file import KeyFile, NotThis, TwoLists
from core.mail_relay import Failure, RelayError
from vibe import mail_identity as identity
from vibe.mail_custody import encode_field

logger = logging.getLogger(__name__)
KIND = "key_list"  # In ``mail_friend_work``: the newest head we ever had, and two lists that the job has signed.
_EVERY, _SOON = 3600, 300


class KeyListExchange:
    def __init__(self, turn):
        self.turn = turn

    def run(self) -> None:
        from core.mail_exchange import _future, _now

        service = self.turn.exchange
        if not mail_key_file.WITNESSES or _future(service.list_at):
            return
        service.list_at = _now() + _EVERY
        try:
            more = self._page()
        except RelayError as exc:
            if exc.code == Failure.NETWORK:
                service.list_at = 0
                raise  # For everybody. The delay of this piece of work says when it is tried again.
            if exc.code in (Failure.LIMIT, Failure.UNAVAILABLE):
                service.list_at = _now() + max(_SOON, exc.retry_after)
            return  # Or an avibe.bot without the list, or with a shorter one than ours. Letters are fine without it.
        if more:
            service.list_at, service.resume = 0, True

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
            file.tip()
        except sqlite3.DatabaseError as exc:
            if isinstance(exc, sqlite3.OperationalError):
                raise  # Busy, or a full disk.
            for end in ("", "-wal", "-shm"):
                file.path.with_name(file.path.name + end).unlink(missing_ok=True)  # It can all be fetched again.
        return file

    def _page(self) -> bool:
        """Whether there is more to ask for at once."""
        from core.mail_exchange import _future, _now

        turn, service = self.turn, self.turn.exchange
        if (file := self._file()) is None:
            return False
        tip = file.tip()
        page = turn.relay.key_list(tip)
        turn.check()
        try:
            new = file.take(tip, page.lines, page.heads)
        except NotThis:
            service.list_key = None  # Nothing in it can be used. The next hour begins with everything asked anew.
            return False
        except TwoLists as two:
            if two.settled:
                self._two_lists(two.theirs)
            elif not _future(service.list_forgot):
                # What nobody had signed was a lie, or that of an older avibe.bot. Once an hour, so that nobody can keep us at it.
                service.list_forgot = _now() + _EVERY
                return file.forget_unsigned() < tip
            return False
        self._remember(file)
        return page.more and new > tip

    def _remember(self, file: KeyFile) -> None:
        """The newest head lies in the database too. The file can be lost, or put back from a copy, and an older list must not pass for the newest."""
        scope = asdict(self.turn.binding)
        with self.turn.engine.connect() as conn:
            row = grants._entry(conn, scope, KIND, self.slot)
        known, newest = json.loads(row.payload_json) if row else None, file.newest()
        if known and (ours := file.value(known["n"])) is not None and encode_field(ours) != known["value"]:
            return self._two_lists(None)
        if newest and (not known or newest.time > known["time"]):
            self.turn.commit(self._put, self.slot, dict(n=newest.n, value=encode_field(newest.value), time=newest.time))

    def _two_lists(self, theirs) -> None:
        said = dict(n=theirs.head.n, value=encode_field(theirs.head.value), time=theirs.head.time, key=theirs.key, sig=encode_field(theirs.sig)) if theirs else {}
        self.turn.commit(self._put, self.slot + ":two", said)
        logger.error("Mail key list: two lists were signed for the same line")

    def _put(self, slot: str, payload: dict) -> None:
        with self.turn.store.store._connection(write=True) as conn:
            grants._put(conn, asdict(self.turn.binding), KIND, slot, payload, mail._now())
