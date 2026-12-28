"""Our own copy of the public key list. Everything in it is public and can be fetched again, so it is a file of its own: no part of
the database, of its backups or of what a Bot may ask.

A page from avibe.bot is taken as a whole or not at all. What counts is only what a signed head covers and our own arithmetic
confirms. Contract B2 and its additions, draft 3.
"""
from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
import hmac
from pathlib import Path
import sqlite3
from typing import NamedTuple

from core.mail_key_list import START, Head, Heads, Line, link, mark, parse, signed

#: The public halves of the job that signs how far the list goes: the one in use, and the one that is kept offline. As long as there is
#: none in the build, nothing is fetched and nothing is written.
WITNESSES: tuple[bytes, ...] = ()
_LONGEST = 5 + 128 + 96

_TABLES = """
CREATE TABLE IF NOT EXISTS lines (n INTEGER PRIMARY KEY, number TEXT, raw BLOB NOT NULL, value BLOB NOT NULL);
CREATE INDEX IF NOT EXISTS lines_of ON lines (number, n) WHERE number IS NOT NULL;
CREATE TABLE IF NOT EXISTS heads (time INTEGER PRIMARY KEY, n INTEGER NOT NULL, value BLOB NOT NULL, key INTEGER NOT NULL, sig BLOB NOT NULL);
"""


class Signed(NamedTuple):
    head: Head
    key: int
    sig: bytes


class NotThis(ValueError):
    """The page does not follow on what we have, or is none. Nothing of it was taken."""


class TwoLists(Exception):
    """The job has signed something else than what we were shown. ``settled``: also where it had signed ours before."""

    def __init__(self, theirs: Signed, *, settled: bool):
        super().__init__("two lists")
        self.theirs, self.settled = theirs, settled


class KeyFile:
    def __init__(self, path: Path, fingerprint: bytes, witnesses: Sequence[bytes] | None = None):
        self.path, self.fingerprint = path, fingerprint
        self.witnesses = WITNESSES if witnesses is None else tuple(witnesses)

    @contextmanager
    def _open(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        try:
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
            return _tip(db)[0]

    def take(self, start: int, lines: Sequence[bytes], heads: Sequence[Signed]) -> int:
        """One page, beginning after line ``start``. Returns how far the list goes now."""
        good = [each for each in heads if self._signed(each)]
        with self._open(write=True) as db:
            n, value = _tip(db)
            if start != n or any(not raw or len(raw) > _LONGEST for raw in lines):
                raise NotThis
            rows = []
            for raw in lines:
                n, value, line = n + 1, link(value, raw), parse(raw)
                rows.append((n, line and line.number, raw, value))
            db.executemany("INSERT INTO lines VALUES (?,?,?,?)", rows)
            for each in sorted(good, key=lambda each: each.head.time):
                head = each.head
                if head.n > n:
                    continue  # It speaks of lines that a later page brings, and comes again with that one.
                ours = db.execute("SELECT value FROM lines WHERE n=?", (head.n,)).fetchone()[0] if head.n else START
                if ours != head.value:
                    had = db.execute("SELECT max(n) FROM heads").fetchone()[0]
                    raise TwoLists(each, settled=had is not None and head.n <= had)
                before, after = (db.execute(f"SELECT n FROM heads WHERE time{sign}? ORDER BY time {order} LIMIT 1", (head.time,)).fetchone()
                                 for sign, order in (("<=", "DESC"), (">=", "ASC")))
                if before and before[0] > head.n or after and after[0] < head.n:
                    continue  # The job never signs a shorter list later. It proves nothing here, and nothing is said against ours.
                db.execute("INSERT OR IGNORE INTO heads VALUES (?,?,?,?,?)", (head.time, head.n, head.value, each.key, each.sig))
            # Of the hours in which nothing was added only the first and the last say something.
            db.execute("DELETE FROM heads WHERE time NOT IN (SELECT min(time) FROM heads GROUP BY n UNION SELECT max(time) FROM heads GROUP BY n)")
            return n

    def forget_unsigned(self) -> int:
        """Lines that nobody has signed may have been a lie of avibe.bot. Back to where the job's word reaches."""
        with self._open(write=True) as db:
            had = db.execute("SELECT max(n) FROM heads").fetchone()[0] or 0
            db.execute("DELETE FROM lines WHERE n>?", (had,))
            return had

    def heads(self) -> Heads:
        with self._open() as db:
            return Heads(Head(n, value, time) for time, n, value in db.execute("SELECT time, n, value FROM heads"))

    def newest(self) -> Head | None:
        with self._open() as db:
            row = db.execute("SELECT n, value, time FROM heads ORDER BY time DESC LIMIT 1").fetchone()
            return Head(*row) if row else None

    def value(self, n: int) -> bytes | None:
        """What our own arithmetic says of the list up to this line, if we have it."""
        with self._open() as db:
            return (db.execute("SELECT value FROM lines WHERE n=?", (n,)).fetchone() or (None,))[0] if n else START

    def of(self, number: str) -> list[tuple[int, Line]]:
        with self._open() as db:
            return [(n, parse(raw)) for n, raw in db.execute("SELECT n, raw FROM lines WHERE number=? ORDER BY n", (number,))]

    def all(self) -> Iterator[tuple[int, Line]]:
        """Every line with a meaning, in order."""
        with self._open() as db:
            for n, raw in db.execute("SELECT n, raw FROM lines WHERE number IS NOT NULL ORDER BY n"):
                yield n, parse(raw)

    def named(self, list_key: bytes, name: str) -> list[tuple[int, Line]]:
        """All lines of every number that was ever given this name. Only who tries them all can say which: a line tells nobody its name."""
        with self._open() as db:
            numbers = {number for number, said in db.execute("SELECT number, substr(raw, -32) FROM lines WHERE number IS NOT NULL")
                       if hmac.compare_digest(said, mark(list_key, number, name))}
            return sorted((n, parse(raw)) for number in numbers for n, raw in db.execute("SELECT n, raw FROM lines WHERE number=?", (number,)))


def _tip(db: sqlite3.Connection) -> tuple[int, bytes]:
    return db.execute("SELECT n, value FROM lines ORDER BY n DESC LIMIT 1").fetchone() or (0, START)
