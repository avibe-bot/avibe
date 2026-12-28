"""Our own copy of the public key list. Everything in it is public and can be fetched again, so it is a file of its own: no part of
the database, of its backups or of what a Bot may ask.

A page from avibe.bot is taken as a whole or not at all. What counts is only what a signed head covers and our own arithmetic
confirms. Contract B2 and its additions, draft 4.
"""
from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
import hmac
from pathlib import Path
import sqlite3
from typing import NamedTuple

from core.mail_key_list import START, Head, Heads, Line, link, mark, number_in, parse, signed

#: The public halves of the job that signs how far the list goes: the one in use, and the one that is kept offline. As long as there is
#: none in the build, nothing is fetched and nothing is written.
WITNESSES: tuple[bytes, ...] = ()
_LONGEST = 1024  # Of a kind that is not known here, too: it does not spoil the list. Ours have at most 229.

_TABLES = """
CREATE TABLE IF NOT EXISTS lines (n INTEGER PRIMARY KEY, number TEXT, raw BLOB NOT NULL, value BLOB NOT NULL);
CREATE INDEX IF NOT EXISTS lines_of ON lines (number, n) WHERE number IS NOT NULL;
CREATE TABLE IF NOT EXISTS heads (time INTEGER, n INTEGER, value BLOB NOT NULL, key INTEGER NOT NULL, sig BLOB NOT NULL, PRIMARY KEY (time, n));
"""


class Signed(NamedTuple):
    head: Head
    key: int
    sig: bytes


class NotThis(ValueError):
    """The page does not follow on what we have, or is none. Nothing of it was taken."""


class TwoLists(Exception):
    """The job has signed two lists that are not one the beginning of the other. Both words together are the proof."""

    def __init__(self, ours: Signed, theirs: Signed):
        super().__init__("two lists")
        self.ours, self.theirs = ours, theirs


class KeyFile:
    """Lines are taken only as far as a signed head says that the list goes. So avibe.bot cannot fill the disk with others, and what was
    a lie of its shows at the latest where that head is reached. Without such a head there is not even a file."""

    def __init__(self, path: Path, fingerprint: bytes, witnesses: Sequence[bytes] | None = None):
        self.path, self.fingerprint = path, fingerprint
        self.witnesses = WITNESSES if witnesses is None else tuple(witnesses)

    @contextmanager
    def _open(self, *, write: bool = False) -> Iterator[sqlite3.Connection | None]:
        # Reading never makes the file: an empty one in its place would look like a broken one.
        try:
            db = sqlite3.connect(self.path.absolute().as_uri() + ("?mode=rwc" if write else "?mode=rw"), uri=True, timeout=5, isolation_level=None)
        except sqlite3.OperationalError:
            if write or self.path.exists():
                raise
            db = None
        if db is None:
            yield None
            return
        try:
            if write:
                db.executescript("PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;" + _TABLES)
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")
        finally:
            db.close()

    def _signed(self, each: Signed) -> bool:
        return 1 <= each.key <= len(self.witnesses) and signed(each.head, each.sig, self.witnesses[each.key - 1], self.fingerprint)

    def tip(self) -> int:
        with self._open() as db:
            return _tip(db)[0] if db else 0

    def take(self, start: int, lines: Sequence[bytes], heads: Sequence[Signed]) -> bool:
        """One page, beginning after line ``start``. False: lines that we had taken were a lie of avibe.bot, and are gone."""
        good = [each for each in heads if self._signed(each)]
        if not good:
            return True
        with self._open(write=True) as db:
            n, value = _tip(db)
            if start != n or any(not raw or len(raw) > _LONGEST for raw in lines):
                raise NotThis
            rows = []
            for raw in lines[:max(0, max(each.head.n for each in good) - n)]:
                n, value = n + 1, link(value, raw)
                rows.append((n, number_in(raw), raw, value))
            db.executemany("INSERT INTO lines VALUES (?,?,?,?)", rows)
            had = [Signed(Head(at, value, time), key, sig) for time, at, value, key, sig in db.execute("SELECT * FROM heads ORDER BY time, n")]
            said, ours = {}, [*had]
            for each in [*had, *good]:  # Two words about the same line, wherever our own lines go.
                if said.setdefault(each.head.n, each).head.value != each.head.value:
                    raise TwoLists(said[each.head.n], each)
            longest = None
            for each in sorted([*had, *good], key=lambda each: (each.head.time, each.head.n)):
                if longest and each.head.n < longest.head.n:
                    raise TwoLists(longest, each)  # Later and shorter: an honest job never signs that.
                longest = each if not longest or each.head.n > longest.head.n else longest
            wrong = []
            for each in good:
                if each.head.n <= n:  # Of what a later page brings it speaks again with that one.
                    (ours if _value(db, each.head.n) == each.head.value else wrong).append(each)
            reach = max((each.head.n for each in ours), default=0)
            for each in wrong:
                if each.head.n <= reach:
                    raise TwoLists(next(other for other in ours if other.head.n >= each.head.n), each)
            lie = bool(wrong) and max(each.head.n for each in good) <= n  # As long as a longer head is still to be reached, it may be the proof of two lists.
            if lie:
                db.execute("DELETE FROM lines WHERE n>?", (reach,))
            for time, at, value, key, sig in sorted((each.head.time, each.head.n, each.head.value, each.key, each.sig) for each in ours[len(had):]):
                db.execute("INSERT OR IGNORE INTO heads VALUES (?,?,?,?,?)", (time, at, value, key, sig))
            # Of the hours in which nothing was added only the first and the last say something.
            db.execute("DELETE FROM heads WHERE (time, n) NOT IN (SELECT min(time), n FROM heads GROUP BY n UNION SELECT max(time), n FROM heads GROUP BY n)")
            return not lie

    def forget(self) -> None:
        """Everything, to be fetched anew. Never by taking the file away: whoever still has it open would read the old one together with
        the side files of the new one, and be told that all is well."""
        with self._open(write=True) as db:
            db.execute("DELETE FROM lines")
            db.execute("DELETE FROM heads")

    def newest(self) -> Signed | None:
        with self._open() as db:
            row = db and db.execute("SELECT n, value, time, key, sig FROM heads ORDER BY time DESC, n DESC LIMIT 1").fetchone()
            return Signed(Head(*row[:3]), *row[3:]) if row else None

    def heads(self) -> Heads:
        with self._open() as db:
            return Heads(Head(n, value, time) for time, n, value in (db.execute("SELECT time, n, value FROM heads") if db else ()))

    def of(self, number: str) -> list[tuple[int, Line]]:
        with self._open() as db:
            return _meant(db.execute("SELECT n, raw FROM lines WHERE number=? ORDER BY n", (number,)) if db else ())

    def strange(self, number: str) -> list[int]:
        """Lines that name this number and whose kind or shape is not known here: an Avibe too old to read them."""
        with self._open() as db:
            return [n for n, raw in (db.execute("SELECT n, raw FROM lines WHERE number=? ORDER BY n", (number,)) if db else ()) if parse(raw) is None]

    def all(self) -> Iterator[tuple[int, Line]]:
        """Every line with a meaning, in order."""
        with self._open() as db:
            for n, raw in db.execute("SELECT n, raw FROM lines WHERE number IS NOT NULL ORDER BY n") if db else ():
                if line := parse(raw):
                    yield n, line

    def named(self, list_key: bytes, name: str) -> list[tuple[int, Line]]:
        """All lines of every number that was ever given this name. Only who tries them all can say which: a line tells nobody its name."""
        with self._open() as db:
            numbers = {number for number, said in (db.execute("SELECT number, substr(raw, -32) FROM lines WHERE number IS NOT NULL") if db else ())
                       if hmac.compare_digest(said, mark(list_key, number, name))}
            return sorted(each for number in numbers for each in _meant(db.execute("SELECT n, raw FROM lines WHERE number=?", (number,))))


def _meant(rows) -> list[tuple[int, Line]]:
    return [(n, line) for n, raw in rows if (line := parse(raw))]


def _tip(db: sqlite3.Connection) -> tuple[int, bytes]:
    return db.execute("SELECT n, value FROM lines ORDER BY n DESC LIMIT 1").fetchone() or (0, START)


def _value(db: sqlite3.Connection, n: int) -> bytes:
    """What our own arithmetic says of the list up to this line."""
    return db.execute("SELECT value FROM lines WHERE n=?", (n,)).fetchone()[0] if n else START
