"""The public list of keys: what its lines say, and since when. Rules alone: no database, no network and no clock of ours.

avibe.bot writes one line for every change of a key or a name, and never takes one back. A job outside of it signs, again and
again, how far the list went and when. So nobody is shown a key that not everybody can see, and whoever is shown another one
than before has a day in which its owner can say so. Contract B2, `bfe14e0c`.
"""
from __future__ import annotations

from bisect import bisect_left
from collections.abc import Callable, Iterable
from dataclasses import dataclass
import hashlib
import hmac
import re
from typing import NamedTuple

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

WAIT = 86_400
FIRST, NEW, NAME, GIVEN_UP, OVER, BACK = 1, 2, 3, 4, 5, 6
_PAIRS, _ENDS = (FIRST, NEW, BACK), (GIVEN_UP, OVER)
_NUMBER = re.compile("[A-Za-z0-9_-]+")
_ZERO = bytes(32)
START = _ZERO  # The value of a list without a line.


class Pair(NamedTuple):
    seal: bytes
    sign: bytes


@dataclass(frozen=True)
class Line:
    kind: int
    number: str  # The instance ID.
    pair: Pair | None
    mark: bytes | None  # Of the name. Only who has the list key and guesses the name can tell which.


@dataclass(frozen=True)
class Head:
    n: int
    value: bytes
    time: int


def _lp(value: bytes) -> bytes:
    return len(value).to_bytes(4, "big") + value


def number_in(raw: bytes) -> str | None:
    """Whom a line names, also one of a kind that is not known here."""
    size = int.from_bytes(raw[1:5], "big")
    number = raw[5:5 + size].decode("latin-1") if 0 < size <= 128 and len(raw) >= 5 + size else ""
    return number if _NUMBER.fullmatch(number) else None


def parse(raw: bytes) -> Line | None:
    """None: a line of a kind or a shape that is not known here. It has no meaning, and it does not spoil the list."""
    if (number := number_in(raw)) is None or len(raw) != 5 + (size := len(number)) + 96:
        return None
    seal, sign, mark = (raw[at:at + 32] for at in range(5 + size, len(raw), 32))
    kind, keys = raw[0], (seal != _ZERO, sign != _ZERO)
    shape = {FIRST: (True, True), NEW: (True, True), BACK: (True, True), NAME: (False, True), GIVEN_UP: (True, False)}.get(kind)
    if kind == OVER:
        shape = keys[0], False
    if shape is None or keys != (shape[0],) * 2 or (mark != _ZERO) != shape[1]:
        return None
    return Line(kind, number, Pair(seal, sign) if keys[0] else None, mark if shape[1] else None)


def link(value: bytes, raw: bytes) -> bytes:
    """The value of the list with one line more. Every line counts here as it is, also one without a meaning."""
    return hashlib.sha256(b"avibe-list:line:v1\0" + value + _lp(raw)).digest()


def mark(list_key: bytes, number: str, name: str) -> bytes:
    return hmac.digest(list_key, b"avibe-list:name:v1\0" + _lp(number.encode()) + _lp(name.encode()), "sha256")


def fingerprint(list_key: bytes) -> bytes:
    return hashlib.sha256(b"avibe-list:key-fp:v1\0" + list_key).digest()


def signed(head: Head, signature: bytes, public_key: bytes, list_key_fingerprint: bytes) -> bool:
    if len(signature) != 64 or not (0 <= head.n < 1 << 64 and 0 <= head.time < 1 << 64 and len(head.value) == 32):
        return False
    said = b"avibe-list:head:v1\0" + head.n.to_bytes(8, "big") + head.value + head.time.to_bytes(8, "big") + list_key_fingerprint
    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(signature, said)
    except (InvalidSignature, ValueError):
        return False
    return True


class Heads:
    """The signed heads that we HAVE: our own copy of the list reaches so far, with this very value."""

    def __init__(self, heads: Iterable[Head]):
        self._reach, self._times, self.newest = [], [], None  # How far it went, and since when: only where it went on.
        for head in sorted(heads, key=lambda head: head.time):
            if not self._reach or head.n > self._reach[-1]:
                self._reach.append(head.n)
                self._times.append(head.time)
            self.newest = head.time  # The one clock of the list. Neither ours nor avibe.bot's.

    def since(self, n: int) -> int | None:
        """When it was first signed that this line stands there."""
        at = bisect_left(self._reach, n)
        return self._times[at] if at < len(self._times) else None

    def stood(self, n: int, *, waits: bool) -> bool:
        since = self.since(n)
        return since is not None and (not waits or since < self.newest - WAIT)


@dataclass(frozen=True)
class Standing:
    """What the list says of one number, for whoever has ``pinned`` or nothing. `pair`: letters may be sealed to it. `coming`: another one was
    shown last and has its day still to wait, with the moment from which it counts. Then there is NO `pair`: not the one before either."""

    pair: Pair | None = None
    coming: tuple[Pair, int] | None = None
    ended: int | None = None  # GIVEN_UP or OVER, if no pair was shown since.


class _Shown:
    """The pairs of one number, line by line. What the last one says holds, and what was overtaken never comes to count."""

    def __init__(self):
        self.last: tuple[Pair, int, int] | None = None  # The pair, on which line it was shown, and of what kind that is.
        self.ended: int | None = None
        self.others = False  # Whether the number had another pair before that one.
        self._ever: set[Pair] = set()
        self._stood: set[Pair] = set()  # On a line 01 or 02 since the last end. Only these can be brought back.
        self._over: set[Pair] = set()  # Ended, for good. Whoever found the lost computer has it too.

    def take(self, n: int, line: Line, accepts: Callable[[Pair], bool]) -> bool:
        """False: the line has no meaning."""
        good = line.pair is not None and accepts(line.pair)
        if line.kind in _ENDS:
            self._over |= self._stood | ({line.pair} - {None})
            self.last, self.ended, self._stood = None, line.kind, set()
        elif line.kind in _PAIRS:
            if not good:
                return False
            if line.pair in self._over or line.kind == BACK and line.pair not in self._stood:
                self._ever.add(line.pair)  # It brings nothing back. That it was shown is reason enough to wait with another one.
                return False
            if line.kind != BACK:
                self._stood.add(line.pair)
            if not self.last or self.last[0] != line.pair:  # The same one again changes nothing, and begins no new day.
                self.last, self.ended, self.others = (line.pair, n, line.kind), None, bool(self._ever - {line.pair})
        if good:
            self._ever.add(line.pair)
        return True


def standing(lines: Iterable[tuple[int, Line]], heads: Heads, *, elsewhere: Callable[[int, Line], bool], pinned: Pair | None = None,
             accepts: Callable[[Pair], bool] = lambda pair: True) -> Standing:
    """``lines``: those of this one number, with their places, in order. ``elsewhere``: whether the name in this line ever belonged to
    another number before it; who does not know the name says yes. ``accepts``: avault's word on a pair.

    Somebody new gets a pair only if the one that was shown LAST counts. So a false one that its owner answers within the day reaches
    nobody, in whatever order avibe.bot writes its lines."""
    shown, named = _Shown(), {}
    for n, line in lines:
        if heads.since(n) is None:
            break  # Nobody has signed yet that it stands there.
        shown.take(n, line, accepts)
        named[n] = line
    if not shown.last:
        return Standing(ended=shown.ended)
    pair, n, kind = shown.last
    waits = pair != pinned if kind == BACK else shown.others or elsewhere(n, named[n])
    if heads.stood(n, waits=waits):
        return Standing(pair)
    return Standing(coming=(pair, heads.since(n) + WAIT + 1))


def holder(lines: Iterable[tuple[int, Line]], heads: Heads, called: Callable[[Line], bool],
           accepts: Callable[[Pair], bool] = lambda pair: True) -> str | None:
    """Whose number a name leads to: whoever was given it LAST, once that counts. ``lines``: all of the list. ``called``: whether this line
    gives its number that name.

    A name that belonged to somebody else before waits a day. Whoever takes another name, or is over, has left it at once: then it
    leads to nobody, and never back to somebody of before."""
    last: tuple[str, int, bool] | None = None  # The number, on which line, and whether it was another one's before.
    had: set[str] = set()
    shown: dict[str, _Shown] = {}
    for n, line in lines:
        if heads.since(n) is None:
            break
        if not shown.setdefault(line.number, _Shown()).take(n, line, accepts):
            continue
        if line.mark and called(line):
            if not last or last[0] != line.number:
                last = line.number, n, bool(had - {line.number})
            had.add(line.number)
        elif last and last[0] == line.number and (line.mark or line.kind == OVER):
            last = None
    return last[0] if last and heads.stood(last[1], waits=last[2]) else None
