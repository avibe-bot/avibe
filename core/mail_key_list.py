"""The public list of keys: what its lines say, and since when. Rules alone: no database, no network and no clock of ours.

avibe.bot writes one line for every change of a key or a name, and never takes one back. A job outside of it signs, again and
again, how far the list went and when. So nobody is shown a key that not everybody can see, and whoever is shown another one
than before has a day in which its owner can say so. Contract B2, `bfe14e0c`.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
import hashlib
import hmac
from typing import NamedTuple

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

WAIT = 86_400
FIRST, NEW, NAME, GIVEN_UP, OVER, BACK = 1, 2, 3, 4, 5, 6
_PAIRS, _ENDS = (FIRST, NEW, BACK), (GIVEN_UP, OVER)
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


def parse(raw: bytes) -> Line | None:
    """None: a line of a kind or a shape that is not known here. It has no meaning, and it does not spoil the list."""
    size = int.from_bytes(raw[1:5], "big")
    if not raw or not 0 < size <= 128 or len(raw) != 5 + size + 96:
        return None
    try:
        number = raw[5:5 + size].decode("ascii")
    except UnicodeDecodeError:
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
        self._heads = sorted(heads, key=lambda head: head.time)

    @property
    def newest(self) -> int | None:
        """The one clock of the list. Neither ours nor avibe.bot's."""
        return self._heads[-1].time if self._heads else None

    def since(self, n: int) -> int | None:
        """When it was first signed that this line stands there."""
        return next((head.time for head in self._heads if head.n >= n), None)

    def stood(self, n: int, *, waits: bool) -> bool:
        since = self.since(n)
        return since is not None and (not waits or since < self.newest - WAIT)


@dataclass(frozen=True)
class Standing:
    """What the list says of one number. `coming`: the pair shown last, where it does not count yet, and from when it does for certain.
    Whoever has another pair pinned than these stops at once; nobody is written to under `coming`."""

    pair: Pair | None = None
    coming: tuple[Pair, int] | None = None
    ended: int | None = None  # GIVEN_UP or OVER, if nothing counts since.


def standing(lines: Iterable[tuple[int, Line]], heads: Heads, *, elsewhere: Callable[[int, Line], bool], pinned: Pair | None = None,
             accepts: Callable[[Pair], bool] = lambda pair: True) -> Standing:
    """``lines``: those of this one number, with their places, in order. ``elsewhere``: whether the name in this line ever belonged to
    another number before it; who does not know the name says yes. ``accepts``: avault's word on a pair."""
    pair = coming = ended = None
    ever: set[Pair] = set()
    since_end: dict[Pair, bool] = {}  # What stood on a line 01 or 02 since the last end, and whether a later 02 pushed it out.
    for n, line in lines:
        if heads.since(n) is None:
            break  # Nobody has signed yet that it stands there.
        if line.pair and not accepts(line.pair):
            if line.kind not in _ENDS:
                continue  # It has no meaning. An end has one, whatever it says of the pair.
        elif line.kind in _ENDS:
            ever |= {line.pair} - {None}
        if line.kind in _ENDS:
            pair, coming, ended, since_end = None, None, line.kind, {}
            continue
        if line.kind not in _PAIRS:
            continue
        if line.kind == BACK:
            if not since_end.get(line.pair):
                ever.add(line.pair)  # It brings nothing back. That it was shown is reason enough to wait with another one.
                continue
            waits, since_end[line.pair] = line.pair != pinned, False
        else:
            waits = bool(ever - {line.pair}) or elsewhere(n, line)
            if line.kind == NEW:
                since_end = {was: pushed or was != line.pair for was, pushed in since_end.items()}
            since_end[line.pair] = False
        ever.add(line.pair)
        if heads.stood(n, waits=waits):
            pair, coming, ended = line.pair, None, None
        else:
            if line.kind == BACK:
                # Its owner says that the pair of a later line is not his. Nobody new gets that one, nor his own before its day.
                pair = None
            coming = line.pair, heads.since(n) + WAIT + 1
    return Standing(pair, coming, ended)


def holder(lines: Iterable[tuple[int, Line]], heads: Heads, called: Callable[[Line], bool]) -> str | None:
    """Whose number a name leads to. ``lines``: all of the list. ``called``: whether this line gives its number that name.

    A name that belonged to somebody else before waits a day. Whoever takes another name, or is over, has left it at once: then it
    leads to nobody, and never back to somebody of before."""
    found, had, pairs = None, set(), {}
    for n, line in lines:
        if heads.since(n) is None:
            break
        if line.kind == OVER:
            found = None if found == line.number else found
        elif line.mark and called(line):
            changed = line.kind != NAME and bool(pairs.get(line.number, set()) - {line.pair})
            if heads.stood(n, waits=changed or line.kind == BACK or bool(had - {line.number})):
                found = line.number
            elif found != line.number:
                found = None  # Two claim it, and the day in which the first one can speak is not over.
            had.add(line.number)
        elif line.mark and found == line.number:
            found = None
        if line.pair:
            pairs.setdefault(line.number, set()).add(line.pair)
    return found
