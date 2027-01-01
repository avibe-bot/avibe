"""Large files of an ordinary mail (mail contract, part C, C4b): they wait at avibe.bot in sealed pieces until somebody wants them.

A lane of its own, one piece at a time, so that no letter ever waits for a file. The pieces are joined beside the
letter; a file is named in the letter only once it is whole and is the one the letter promised.

The files of a letter from another Avibe come the same way, by a lane and a road of their own (``core/mail_comes_down.py``). What both know of a letter's
files has one shape; `Road` says where it stands.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from base64 import urlsafe_b64encode
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from sqlalchemy import select

from core import mail, mail_files, mail_names
from core.private_fs import ensure_private_directory
from core.runtime_work import RuntimeWorkItem
from storage.agent_session_rows import reserve_write_lock
from storage.models import mail_friend_work as work, mail_letters as letters, mail_open_limits as limits

if TYPE_CHECKING:
    from core.mail_exchange_work import ExchangeWork

logger = logging.getLogger(__name__)
KEPT = timedelta(days=6)  # Theirs goes after seven at the latest. What is offered here is still there.
PER_DAY = 500 << 20  # What comes without anybody asking.
_BUDGET = _WORK = dict(backend_origin="", local_instance_id="", kind="fetch")
_SLOWEST, _LONGEST, _TRIES = 600, 3600, 3  # avibe.bot may ask for an hour. Nothing waits longer.


@dataclass(frozen=True)
class Road:
    """Where the facts of such a letter stand, and as what its wishes stand in the work table. An older version takes every row of its own kind, whatever the
    letter is, and clears away what it does not know: so the two never share one."""

    kind: str
    facts: Any

    @property
    def work(self) -> dict:
        return dict(_WORK, kind=self.kind)


ORDINARY = Road("fetch", letters.c.outside)


class _Bad(Exception):
    """What came is not what the letter promised."""


class Never(Exception):
    """It cannot be had any more, whoever asks again. ``why`` for the page; None: its days are over."""

    def __init__(self, why: str | None = None):
        super().__init__(why or "gone")
        self.why = why


class Rests(Exception):
    """Nothing is wrong with the file, and it does not count as a failure of it."""

    def __init__(self, why: str, wait: float, **more):
        super().__init__(why)
        self.why, self.wait = dict(word=why, **more), wait


def noted(letter, letter_id: str, now: datetime) -> dict:
    """In the letter's row, for as long as something of it is not here. The days count from when the pieces were left there."""
    left = min(now, datetime.fromisoformat(letter.left_at[:19] + "+00:00"))
    return dict(letter=letter_id, place=letter.place, until=(left + KEPT).isoformat(), files=[dict(item, n=n) for n, item in enumerate(letter.later)])


def _tries(wanted: dict, n: int) -> int:
    return wanted["tries"].get(str(n), 0)


def _open(facts: dict, now: datetime) -> dict[int, dict]:
    later = facts.get("later") or {}
    return {item["n"]: item for item in later.get("files", ()) if not item.get("gone") and later["until"] > now.isoformat()}


def _wanted(conn, uid: str, road: Road = ORDINARY) -> dict | None:
    raw = conn.scalar(select(work.c.payload_json).filter_by(**road.work, slot=uid))
    return json.loads(raw) if raw else None


def want(conn, uid: str, ns: list[int], now: datetime, road: Road = ORDINARY) -> None:
    """Somebody asks for these, or the letter is from a person he knows."""
    have = _wanted(conn, uid, road)
    # Whoever asks does not wait for what went wrong before with these. The others keep their times: `vibe inbox fetch` asks every few seconds.
    kept = {key: {n: value for n, value in (have or {}).get(key, {}).items() if int(n) not in ns} for key in ("tries", "rests")}
    payload = json.dumps(dict(want=sorted({*ns, *(have or {}).get("want", ())}), **kept, **(dict(owed=have["owed"]) if (have or {}).get("owed") else {}), **({} if road is ORDINARY else dict(asked=now.isoformat()))))
    if have is None:
        conn.execute(work.insert().values(**road.work, slot=uid, id=str(uuid4()), created_at=now.isoformat(), due_at=now.isoformat(), payload_json=payload))
    else:
        conn.execute(work.update().filter_by(**road.work, slot=uid).values(due_at=now.isoformat(), payload_json=payload))
    conn.execution_options(mail_friends_changed=True)


def by_itself(conn, uid: str, facts: dict, now: datetime, road: Road = ORDINARY) -> None:
    """For a letter that has woken its partner. Whoever uses a known address cannot fill the disk in a day: one count for both roads."""
    conn.execute(limits.delete().filter_by(**_BUDGET).where(limits.c.expires_at <= now.isoformat()))
    room = PER_DAY - sum(int(key.split(" ")[0]) for key in conn.scalars(select(limits.c.entry_id).filter_by(**_BUDGET)))
    ns = []
    for n, item in _open(facts, now).items():
        if item["size"] <= room:
            room -= item["size"]
            ns.append(n)
            conn.execute(limits.insert().values(**_BUDGET, entry_id=f"{item['size']} {uuid4()}", expires_at=(now + timedelta(days=1)).isoformat()))
    if ns:
        want(conn, uid, ns, now, road)


def states(conn, uid: str, facts: dict, road: Road = ORDINARY) -> list[dict]:
    """What is still not here, for a page or a partner: `waits` until somebody asks, `coming`, or `gone` for good."""
    later = facts.get("later")
    if not later:
        return []
    # Without an open mailbox no key opens anything: what was wanted waits until there is one again.
    there, wanted = _open(facts, mail._now()), (_wanted(conn, uid, road) or {}).get("want", ()) if mail_names.open_generation(conn) is not None else ()
    return [dict(n=item["n"], name=item["name"], size=item["size"],
                 **(dict(state="gone") if item["n"] not in there else dict(state="coming", here=_here(uid, item["n"])) if item["n"] in wanted else dict(state="waits")))
            for item in later["files"]]


def _here(uid: str, n: int) -> int:
    """How much of a file that is on its way lies here already."""
    try:
        return LargeFiles._beside(uid, n).stat().st_size
    except OSError:
        return 0


def _rest(wanted: dict, n: int, now: datetime) -> float:
    """For how many seconds nobody asks for this one. A time beyond the longest wait comes from a clock that was set back."""
    until = wanted.get("rests", {}).get(str(n))
    return _later(until, now) if until else 0


def _next(facts: dict, wanted: dict) -> float:
    """In how many seconds the letter has its next turn. Each file has a time of its own, so none of them holds up another."""
    now = mail._now()
    return min((*(_rest(wanted, n, now) for n in wanted["want"] if n in _open(facts, now)), *(_later(one["at"], now) for one in _owed(wanted, now))), default=0)


def _later(until: str, now: datetime) -> float:
    left = (datetime.fromisoformat(until) - now).total_seconds()
    return left if 0 < left <= _LONGEST else 0


def _owed(wanted: dict, now: datetime) -> list[dict]:
    """The files that are here, and of which avibe.bot has not heard it yet."""
    return [one for one in wanted.get("owed", ()) if one["until"] > now.isoformat()]


def _pause(facts: dict, wanted: dict, n: int, seconds: float) -> float:
    wanted["rests"] = dict(wanted.get("rests", {}), **{str(n): (mail._now() + timedelta(seconds=seconds)).isoformat()})
    return _next(facts, wanted)


def _resting(n: int, why: dict, wait: float, facts: dict, wanted: dict) -> float:
    for item in (facts.get("later") or {}).get("files", ()):
        if item["n"] == n:
            item["why"] = why
    return _pause(facts, wanted, n, wait)


def _arrived(n: int, facts: dict, wanted: dict) -> int:
    """One piece more. What went wrong before does not count any more."""
    wanted["tries"].pop(str(n), None)
    wanted.get("rests", {}).pop(str(n), None)
    for item in (facts.get("later") or {}).get("files", ()):
        if item["n"] == n:
            item.pop("why", None)
    return 0


class Beside:
    """A lane beside the exchange, which holds pairing and key. While that is not ready, nothing goes and nothing is lost."""

    seconds = 60.0

    def __init__(self, exchange: ExchangeWork):
        self.exchange = exchange
        self.engine = exchange.engine
        self.stop = None
        exchange.beside.append(self)

    def _ready(self) -> bool:
        service = self.exchange.service
        return service is not None and service.state == "ready" and not self.exchange.stopped

    def _relay(self, stop=None, **more):
        from core.mail_exchange import _Round
        from core.mail_relay import Failure, Relay, RelayError, RelayStop
        from vibe import mail_identity as identity

        service = self.exchange.service
        if service is None:
            raise RelayError(Failure.UNAVAILABLE)
        if stop is None:
            stop = self.stop = self.stop or RelayStop()
        turn = _Round(service)
        turn.snapshot = identity.read_snapshot(config=turn.config)
        if turn.snapshot.current is None:
            raise RelayError(Failure.UNAVAILABLE)
        relay = Relay(turn._credentials, turn.check_dispatch, stop=stop, **more)
        relay.deadline = time.monotonic() + self.seconds
        return relay, turn

    def close(self) -> None:
        if self.stop is not None:
            self.stop.set()


class LargeFiles(Beside):
    """Fetches what waits at avibe.bot."""

    road = ORDINARY

    @staticmethod
    def _full() -> int:
        """How long every piece but the last is."""
        from core.mail_outside import PIECE

        return PIECE

    def _open_here(self, conn) -> bool:
        return mail_names.outside_released(conn)

    def scan(self, *, limit: int, occupied: frozenset[str], cursor: str | None) -> tuple[list[RuntimeWorkItem], bool]:
        # There is one item, always the same, so a cursor says nothing: after a piece the next one is due at once.
        if occupied or not self._ready():
            return [], False
        with self.engine.connect() as conn:
            if not self._open_here(conn) or not conn.scalar(self._due(work.c.slot)):
                return [], False
        return [RuntimeWorkItem(self.road.kind, self.road.kind)], False

    def _due(self, *columns):
        now = mail._now()  # A time beyond the longest wait comes from a clock that was set back.
        return select(*columns).filter_by(**self.road.work).where(
            (work.c.due_at <= now.isoformat()) | (work.c.due_at > (now + timedelta(seconds=_LONGEST + 60)).isoformat())).order_by(work.c.due_at).limit(1)

    async def process(self, item: RuntimeWorkItem) -> None:
        await self.exchange.supervisor.run_sync(self.step)

    def _write(self, uid: str, change) -> None:
        """`change` gets the letter's facts as they are now and what is wanted of it; what it returns is wanted next."""
        now = mail._now()
        with mail.transaction(self.engine) as conn:
            reserve_write_lock(conn)
            raw, wanted = conn.scalar(select(self.road.facts).where(letters.c.id == uid)), _wanted(conn, uid, self.road)
            if wanted is None:
                return
            row = work.update().filter_by(**self.road.work, slot=uid)
            if not raw:  # Its letter is gone.
                conn.execute(work.delete().filter_by(**self.road.work, slot=uid))
                return
            facts = json.loads(raw)
            wait = min(change(facts, wanted) or 0, _LONGEST)
            if facts != json.loads(raw):
                if not facts["later"]["files"]:
                    del facts["later"]
                conn.execute(letters.update().where(letters.c.id == uid).values({self.road.facts: json.dumps(facts, ensure_ascii=False)}))
            wanted["want"] = [n for n in wanted["want"] if n in _open(facts, now)]
            if wanted["want"] or _owed(wanted, now):
                conn.execute(row.values(due_at=(now + timedelta(seconds=wait)).isoformat(), payload_json=json.dumps(wanted)))
            else:
                conn.execute(work.delete().filter_by(**self.road.work, slot=uid))

    def step(self) -> None:
        """One piece of one file."""
        with self.engine.connect() as conn:
            row = conn.execute(self._due(work.c.slot, work.c.payload_json)).first()
            if not row:
                return
            uid, raw = row.slot, conn.scalar(select(self.road.facts).where(letters.c.id == row.slot))
        facts, wanted = json.loads(raw) if raw else {}, json.loads(row.payload_json)
        now = mail._now()
        if one := next((one for one in _owed(wanted, now) if not _later(one["at"], now)), None):
            return self._say_done(uid, one)
        there = [item for n, item in _open(facts, now).items() if n in wanted["want"]]
        # The one that went wrong least often: a file that never works does not hold up the others.
        item = min((item for item in there if not _rest(wanted, item["n"], now)), key=lambda item: (_tries(wanted, item["n"]), item["n"]), default=None)
        if item is None:
            self._write(uid, _next)
            if there:
                return
            for beside in self._beside(uid, 0).parent.glob(".coming-*"):
                beside.unlink(missing_ok=True)
            return
        try:
            self._piece(uid, facts["later"], item)
        except _Bad:
            self._lost(uid, item["n"], once=True)
        except Never as never:
            self._lost(uid, item["n"], why=never.why)
        except Rests as rests:
            self._write(uid, partial(_resting, item["n"], rests.why, rests.wait))
        except Exception as exc:
            from core.mail_relay import Failure, RelayError

            if isinstance(exc, RelayError) and exc.code == Failure.GONE:
                self._lost(uid, item["n"])
                return
            if not isinstance(exc, RelayError):
                logger.warning("A large file of a letter waits: %s", type(exc).__name__)

            asked = getattr(exc, "retry_after", 0)
            self._write(uid, lambda facts, wanted: max(asked, self._failed(facts, wanted, item["n"])))

    @staticmethod
    def _failed(facts, wanted, n: int) -> float:
        """One more for this file. The next one has its turn at once, if its own time has come."""
        wanted["tries"] = dict(wanted["tries"], **{str(n): min(_tries(wanted, n) + 1, 10)})
        return _pause(facts, wanted, n, min(_SLOWEST, 15 * 2 ** _tries(wanted, n)))

    def _lost(self, uid: str, n: int, *, once=False, why: str | None = None) -> None:
        """Gone for good; `once`: only when it has happened a few times, for a fault may have been on the way."""
        def gone(facts, wanted):
            for item in (facts.get("later") or {}).get("files", ()):
                if item["n"] == n:
                    item["bad"] = item.get("bad", 0) + 1
                    item["gone"] = not once or item["bad"] >= _TRIES
                    if why:
                        item["why"] = dict(word=why)
            return self._failed(facts, wanted, n)

        self._write(uid, gone)
        with self.engine.connect() as conn:
            raw = conn.scalar(select(self.road.facts).where(letters.c.id == uid))
        if n not in _open(json.loads(raw or "{}"), mail._now()):
            self._beside(uid, n).unlink(missing_ok=True)

    @staticmethod
    def _beside(uid: str, n: int):
        return mail_files.root().resolve() / uid / f".coming-{n}"

    def _piece(self, uid: str, later: dict, item: dict) -> None:
        path, pieces, full = self._beside(uid, item["n"]), item["pieces"], self._full()
        ensure_private_directory(mail_files.root())
        ensure_private_directory(path.parent)
        with open(os.open(path, os.O_RDWR | os.O_CREAT, 0o600), "r+b") as file:
            # What lies there is whole pieces, except where a write was interrupted.
            size = os.fstat(file.fileno()).st_size
            piece = min(size // full, len(pieces) - 1)
            if size != piece * full:  # Else its time would move with a try that brings nothing (`mail_comes_down._moved`).
                file.truncate(piece * full)
            file.seek(piece * full)
            file.write(self._fetched(later, item, piece))
            # What lies there is counted by its length alone: after a power cut that can be right and the bytes nothing.
            file.flush()
            os.fsync(file.fileno())
            if piece + 1 < len(pieces):
                self._write(uid, partial(_arrived, item["n"]))
                return
            file.seek(0)
            whole = hashlib.sha256()
            while block := file.read(1 << 20):
                whole.update(block)
            digest = whole.digest()
        if urlsafe_b64encode(digest).decode().rstrip("=") != item["sha256"]:
            path.unlink()
            raise _Bad  # Each piece was the right one, so this disk is to blame. Again from the beginning.
        self._keep(uid, later, item, path)
        self._drop(uid, later, item)

    def _keep(self, uid: str, later: dict, item: dict, path) -> None:
        places = []

        def keep(facts, wanted):
            waiting = (facts.get("later") or {}).get("files", [])
            left = [i for i in waiting if i["n"] != item["n"]]
            if len(left) == len(waiting):
                return
            places.append(mail_files.join(uid, item["name"], path))
            facts["later"]["files"] = left
            # Not counted against the box: somebody wanted it, and it goes with its letter. Else it would push other letters out.
            facts["files"].append(dict(name=item["name"], type=item["type"], size=item["size"], path=str(places[0])))
            self._owe(later, item, wanted)

        try:
            self._write(uid, keep)
        except BaseException:
            for place in places:
                os.replace(place, path)  # No letter names it. The next try takes it from where it was.
            raise

    def _fetched(self, later: dict, item: dict, piece: int) -> bytes:
        from core.mail_outside import GATEWAY, GATEWAY_KEYS, PIECE, parse_piece
        from vibe import mail_custody as custody, mail_identity as identity

        relay, turn = self._relay()
        key_id, letter_id = turn.snapshot.current.key_id, item["pieces"][piece]
        sealed = relay.piece(key_id, later["place"], letter_id)
        opened = identity.open_letter(turn.snapshot, addressed_key_id=key_id, letter=sealed, config=turn.config)
        if isinstance(opened, custody.MailOpenUnavailable):
            raise custody.MailCustodyError(authorization_required=opened.authorization_required)
        last = piece + 1 == len(item["pieces"])
        try:
            if isinstance(opened, custody.MailOpenRejected) or opened.kind != 2 or opened.sender_id != GATEWAY or opened.sender_sign_key not in GATEWAY_KEYS:
                raise ValueError
            return parse_piece(opened.content, later["letter"], item["sha256"], piece, item["size"] - piece * PIECE if last else PIECE)
        except (ValueError, TypeError, RecursionError):
            raise _Bad from None  # Sealed for a key that is gone, or not the piece that was asked for.

    def _owe(self, later: dict, item: dict, wanted: dict) -> None:
        """What avibe.bot still has to hear of a file that is here now, noted with the file itself. Of an ordinary mail nobody asks for it."""

    def _drop(self, _uid: str, later: dict, item: dict) -> None:
        """A courtesy to avibe.bot. What nobody ends there goes by itself."""
        try:
            relay, turn = self._relay()
            relay.drop_pieces(turn.snapshot.current.key_id, later["place"], item["pieces"])
        except Exception as exc:
            logger.info("The pieces of a file that is here were not dropped: %s", type(exc).__name__)
