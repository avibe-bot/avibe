"""The lane that brings the files of letters up (mail contract, part F, 13 to 16b).

Nothing of what lies there is remembered here as true. After a restart, a sleep or a break it is asked anew, and only what is missing goes up again. A file
stays where it is until then, and each piece is compared with what was summed when the letter was written. No letter waits for the files of another one.
"""
from __future__ import annotations

import json
import logging
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import select

from core import mail, mail_enclosed, mail_goes_up as store, mail_names, mail_sources
from core.mail import MailError
from core.mail_fetch import Beside
from core.mail_goes_up import KIND, STATE
from core.runtime_work import RuntimeWorkItem, RuntimeWorkLane
from storage.agent_session_rows import reserve_write_lock
from storage.models import mail_friend_work as work, mail_letters as letters, mail_outbox as outbox

logger = logging.getLogger(__name__)
#: Two at a time. A slow letter does not stop a quick one: one hand is for the oldest that can go on, the other for the one with the least left.
HANDS = ("least", "oldest")
_PAUSES, _LONG, _LONGEST = (5, 30, 120, 600), 600, 3600
#: There is no room now, and nothing is wrong with the letter.
FULL = frozenset({"account_full", "too_many_letters", "receiver_full", "store_full", "day_full"})
#: Nothing that anybody waits for would change it.
ENDS = frozenset({"no_mailbox", "takes_no_files", "file_changed", "file_is_ours"})
_dials = threading.BoundedSemaphore(2)


class _Break(Exception):
    """It is tried again. ``why`` is for the page, and None where it says nothing that lasts; ``words`` are for the log."""

    def __init__(self, why: str | None = None, wait: float = 0, words: str = ""):
        super().__init__(words)
        self.why, self.wait = why, wait


@dataclass
class _Under:
    """What this process knows of one letter. `missing`: None while somebody asks."""

    peer: object = None
    places: list[str] = field(default_factory=list)
    missing: set[tuple[int, int]] | None = None
    hands: set[tuple[int, int]] = field(default_factory=set)


class GoesUp(Beside):
    """One piece at each step, so that after each it is asked anew who is next, and whether the letter still waits."""

    seconds = 60.0

    def __init__(self, exchange):
        super().__init__(exchange)
        self.stops: dict[str, object] = {}
        self._closed = False
        self.guard = threading.Lock()
        self.known: dict[str, _Under] = {}

    def _stop(self, hand: str):
        with self.guard:
            stop = self.stops.get(hand)
            if stop is None:
                from core.mail_relay import RelayStop

                stop = RelayStop()
                if self._closed:
                    stop.set()
                self.stops[hand] = stop
            return stop

    def close(self) -> None:
        with self.guard:
            self._closed = True
            stops = list(self.stops.values())
        for stop in stops:
            stop.set()

    def _scope(self) -> dict | None:
        scope = self.exchange.service._scope if self._ready() else None
        return dict(backend_origin=scope[0].backend_origin, local_instance_id=scope[0].instance_id) if scope else None

    def scan(self, *, limit: int, occupied: frozenset[str], cursor: str | None) -> tuple[list[RuntimeWorkItem], bool]:
        if not store.OPEN or not (scope := self._scope()):
            return [], False
        with self.engine.connect() as conn:
            if store.switched_off(conn):
                return [], False
            rows, lost = self._rows(conn, scope), conn.scalar(store.orphans(scope).limit(1))
        there = [hand for hand in HANDS if hand not in occupied and (self._next(hand, rows, take=False) or lost)]
        return [RuntimeWorkItem(hand, hand) for hand in there][:limit], False

    @staticmethod
    def _rows(conn, scope: dict) -> list[store.Row]:
        """An ordinary mail rests, its files too, while none may go out from this computer."""
        rows = store.rows(conn, scope)
        return rows if mail_names.sending_released(conn) else [row for row in rows if not row.ordinary or row.state != STATE]

    async def process(self, item: RuntimeWorkItem) -> None:
        delay = await self.exchange.supervisor.run_sync(lambda: self.step(item.partition_key))
        if delay is not None:
            self.exchange.supervisor.notify_lane_after(RuntimeWorkLane.MAIL_FILES_UP, delay)

    # Who is next. Under the guard, and never with a question to anybody in it.

    def _next(self, hand: str, rows: Sequence[store.Row], *, take: bool) -> tuple[store.Row, object] | None:
        now = mail._now().isoformat()
        with self.guard:
            for uid in set(self.known) - {row.uid for row in rows if row.state == STATE}:
                if not self.known[uid].hands and self.known[uid].missing is not None:
                    del self.known[uid]
            for row in sorted(rows, key=lambda row: (row.created_at, row.uid) if hand == "oldest" else (row.left, row.uid)):
                if row.state in ("asks", "waiting") or row.state == STATE and row.due_at > now:
                    continue
                job = self._job(row, take)
                if job:
                    return row, job
        return None

    def _job(self, row: store.Row, take: bool) -> object:
        under = self.known.get(row.uid)
        if row.state != STATE or under is None:
            if under is not None:
                return None  # Somebody holds a piece of it, and lets go in a moment.
            if take:
                self.known[row.uid] = _Under()
            return "begin" if row.state == STATE else "over"
        if under.missing is None:
            return None
        if under.missing:
            piece = min(under.missing)
            if take:
                under.missing.discard(piece)
                under.hands.add(piece)
            return piece
        if under.hands:
            return None
        if take:
            under.missing = None
        return "whole"

    # One step.

    def step(self, hand: str) -> float | None:
        """When to look again, if everything that is left has a pause."""
        if not (scope := self._scope()):
            return None
        with self.engine.connect() as conn:
            if store.switched_off(conn):
                return None
            rows, lost = self._rows(conn, scope), conn.scalars(store.orphans(scope)).all()
        if lost:
            self._write(lambda conn: mail.outbox_end(conn, outbox.c.row_id.in_(lost) & (outbox.c.state == STATE), "failed"))
        found = self._next(hand, rows, take=True)
        if found:
            row, job = found
            under = self.known[row.uid]
            try:
                self._do(hand, scope, row, under, job)
            except Exception as exc:
                self._stopped(scope, row, under, job, exc)
        with self.engine.connect() as conn:
            now, dues = mail._now(), [datetime.fromisoformat(row.due_at) for row in self._rows(conn, scope) if row.state == STATE]
        return max(1.0, (min(dues) - now).total_seconds()) if dues and min(dues) > now else None

    def _write(self, change) -> object:
        with mail.transaction(self.engine) as conn:
            reserve_write_lock(conn)
            return change(conn)

    def _forget(self, uid: str, under: _Under) -> None:
        with self.guard:
            if self.known.get(uid) is under:
                del self.known[uid]

    def _do(self, hand: str, scope: dict, row: store.Row, under: _Under, job) -> None:
        if job == "over":
            self._over(hand, scope, row)
            self._forget(row.uid, under)
            return
        if row.said["until"] <= mail._now().isoformat():
            self._end(scope, row, under, "not_up")
            return
        relay, turn = self._line(hand)
        key_id = turn.snapshot.current.key_id
        if job == "begin":
            from core.mail_relay import NoFiles

            peer = None  # An ordinary mail: whether it may go is asked where it leaves.
            if not row.ordinary:
                peer, can = relay.lookup_files(instance_id=row.target_id, stranger=row.stranger)
                turn.validate_target(peer)
                if not turn.commit(turn.store.may_go_up, row.letter_id, peer):
                    self._forget(row.uid, under)  # It has ended, or he has been asked about a key.
                    return
                if not can:
                    raise NoFiles("takes_no_files")
            under.peer, under.places = peer, relay.begin_files(key_id, peer, row.letter_id, [mail_enclosed.lies(each["size"]) for each in row.said["files"]])
            if not row.said.get("begun"):
                self._note(scope, row.uid, begun=True)
        if job in ("begin", "whole"):
            self._whole(scope, row, under, relay, turn, key_id, first=job == "begin")
        else:
            self._piece(hand, scope, row, under, relay, turn, key_id, job)

    def _line(self, hand: str):
        return self._relay(stop=self._stop(hand), dial_slots=_dials, takes_files=True)

    def _whole(self, scope, row, under, relay, turn, key_id, *, first: bool) -> None:
        """The store's own list decides: what is missing goes up, and when nothing is, the letter goes."""
        from core.mail_relay import Failure, NoFiles, RelayError
        from vibe.mail_pieces import Piece

        try:
            relay.whole_files(key_id, row.letter_id)
        except NoFiles as no:
            if no.word != "files_missing":
                raise
            pieces = {(n, place) for n, each in enumerate(row.said["files"]) for place in range(len(each["sums"]))}
            if not set(no.missing) <= pieces:
                raise RelayError(Failure.PROTOCOL) from None
            left = sum(Piece(row.letter_id, row.said["files"][n]["sha256"], place, row.said["files"][n]["size"]).length for n, place in no.missing)
            self._note(scope, row.uid, gone=sum(each["size"] for each in row.said["files"]) - left)
            with self.guard:
                under.missing = set(no.missing)
            if not first:
                raise _Break(words="the store has not all that it took") from None
            return
        turn.commit(self._write, lambda conn: store.all_there(conn, scope, row.uid, mail._now()))
        self._forget(row.uid, under)

    def _piece(self, hand, scope, row, under, relay, turn, key_id, job) -> None:
        from core import mail_store
        from vibe import mail_identity as identity
        from vibe.mail_pieces import Piece

        n, place = job
        each = row.said["files"][n]
        piece = Piece(row.letter_id, each["sha256"], place, each["size"])
        address = relay.put_files(key_id, under.places[n], [place])[place]
        if address is not None:
            try:
                data = mail_sources.read(row.source(n), place)
            except MailError as exc:  # By the name that the letter gives it. On the disk it may have one that he has never seen.
                raise MailError(exc.code, name=each["name"]) from None
            sealed = identity.seal_piece(turn.snapshot, recipient=turn._recipient(under.peer) if under.peer else None, piece=piece, data=data, config=turn.config)
            del data
            said = mail_store.put(address, sealed, self._stop(hand), mail_store.signs(lambda: self._note(scope, row.uid, moved=mail._now().isoformat())))
            if said.answer != mail_store.Answer.ASK:  # Unknown: the next try begins with the question whether it lies there.
                why = {
                    mail_store.Answer.TOO_SLOW: ("too_slow", _LONG),
                    mail_store.Answer.NOT_NOW: ("store_refuses", 0),
                    mail_store.Answer.NO_WAY: ("store_unknown", _LONGEST),
                }
                raise _Break(*why.get(said.answer, (None, 0)), said.why)
        with self.guard:
            under.hands.discard(job)
        self._note(scope, row.uid, arrived=piece.length)

    def _note(self, scope: dict, uid: str, *, arrived: int = 0, wait: float = 0, **said) -> None:
        def change(conn):
            have = store.payload(conn, scope, uid)
            if have is None or conn.scalar(select(outbox.c.state).where(store._of(scope, uid))) != STATE:
                return  # Ended meanwhile. Why stands there already.
            if arrived:
                have.update(gone=min(have["gone"] + arrived, sum(each["size"] for each in have["files"])), tries=0, why=None, moved=mail._now().isoformat())
            store.save(conn, scope, uid, have | said, mail._now() + timedelta(seconds=wait))

        self._write(change)

    def _stopped(self, scope, row, under, job, exc: Exception) -> None:
        """What becomes of a letter whose step did not end well. Its pause holds up nobody else."""
        from core.mail_relay import Failure, NoFiles, RelayError
        from vibe import mail_custody as custody

        why, wait, name = None, 0.0, None
        word = exc.word if isinstance(exc, NoFiles) else exc.code if isinstance(exc, MailError) else None
        if isinstance(exc, RelayError) and exc.code == Failure.NO_MAILBOX:  # The directory says what `files/begin` would say.
            word = "no_mailbox"
        if row.ordinary and word == "takes_no_files":  # avibe.bot takes none of these now. It has before, or this mail would not wait here.
            word, exc = None, _Break("store_refuses", _LONG)
        if word in ENDS:
            self._end(scope, row, under, word, name=getattr(exc, "details", {}).get("name"))
            return
        if word in ("files_too_large", "other_files"):  # Not by an honest hand: what the letter names was looked at before it was written.
            self._end(scope, row, under, "failed")
            return
        if word in FULL:
            why, wait = word, max(_LONG, getattr(exc, "retry_after", 0))
        elif word == "no_such_file":  # Deleted, or on a disk that is not there now. Nobody can tell.
            why, wait, name = word, _LONG, exc.details.get("name")
        elif isinstance(exc, _Break):
            why, wait = exc.why, exc.wait
        elif isinstance(exc, RelayError):
            wait = exc.retry_after
        elif isinstance(exc, custody.MailCustodyError):
            wait = _LONG if exc.authorization_required else 0
        with self.guard:
            if isinstance(job, tuple) and not isinstance(exc, NoFiles):
                under.hands.discard(job)
                if under.missing is not None:
                    under.missing.add(job)
            elif under.missing is None or isinstance(exc, NoFiles):  # Its places are gone, or nobody knows: from the beginning.
                under.hands.discard(job)
                if self.known.get(row.uid) is under:
                    del self.known[row.uid]
        with self.engine.connect() as conn:
            tries = (store.payload(conn, scope, row.uid) or row.said)["tries"]
        if not tries:  # Once in a row of failures, and never of which letter or where.
            words = str(exc) if isinstance(exc, _Break) else f"avibe.bot, {exc.code.value} {exc.why}".strip() if isinstance(exc, RelayError) else type(exc).__name__
            logger.info("The files of a letter wait: %s", word or words)
        self._note(scope, row.uid, wait=min(max(wait, _PAUSES[min(tries, len(_PAUSES) - 1)]), _LONGEST), tries=tries + 1, why=why and dict(word=why, **(dict(name=name) if name else {})))

    def _end(self, scope, row, under, reason: str, *, name: str | None = None) -> None:
        """Nothing of the letter itself has left, so that is certain. What lies there is dropped with the next step."""
        def change(conn):
            mail.outbox_end(conn, (outbox.c.row_id == row.uid) & (outbox.c.state == STATE), reason)
            have = store.payload(conn, scope, row.uid)
            if have is not None:
                store.save(conn, scope, row.uid, have | dict(why=dict(word=reason, **(dict(name=name) if name else {}))), mail._now())

        self._write(change)
        self._forget(row.uid, under)

    def _over(self, hand, scope, row) -> None:
        """The letter went, was taken back, or ended. avibe.bot keeps what nobody drops for two days, so this is said once."""
        if row.state == "failed" and row.said.get("begun"):
            try:
                relay, turn = self._line(hand)
                relay.drop_files(turn.snapshot.current.key_id, row.letter_id)
            except Exception as exc:
                logger.info("The files of a letter that does not go were not dropped: %s", type(exc).__name__)

        def change(conn):
            mine = work.c.kind == KIND, work.c.slot == row.uid, *(work.c[key] == value for key, value in scope.items())
            why = row.said.get("why") if row.state == "failed" else None
            if why and conn.scalar(select(letters.c.id).where(letters.c.id == row.uid)):  # For its page: which file it was.
                conn.execute(work.update().where(*mine).values(due_at=None, payload_json=json.dumps(dict(why=why, gone=row.said["gone"]))))
            else:
                conn.execute(work.delete().where(*mine))

        self._write(change)
