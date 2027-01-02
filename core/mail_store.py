"""The store in which the sealed files of letters wait (mail contract, part F, 16a, 16b, 18). avibe.bot gives an address for one piece and ten minutes.

Whoever holds an address can use it, so none of them stands in an error or a log. What is said here is never "it lies there": that is avibe.bot's to say,
by the store's own list.
"""
from __future__ import annotations

import contextlib
import http.client
import re
import threading
import time
from enum import Enum
from typing import NamedTuple

from core.mail_relay import RelayError, RelayStop, _connection, _interrupt, _reach

#: Its own, or one door of ours before it, should the store's name not be reached from somewhere. No other host of ours: every Avibe has its address there.
_ADDRESS = re.compile(r"https://([0-9a-f]{32}\.r2\.cloudflarestorage\.com|files\.avibe\.bot)(/[A-Za-z0-9._~%/-]+\?[A-Za-z0-9._~%&=+-]+)")
_CONNECT, _STILL, _PIECE = 30, 60, 50 * 60  # Seconds: until there is a line; in which nothing moves; for one piece.
_BLOCK = 64 * 1024
_DIALS = threading.BoundedSemaphore(4)


class Answer(Enum):
    ASK = "ask"  # It says that it has it. avibe.bot says whether that is so.
    NOT_NOW = "not now"  # It takes nothing by this address. Not the other side's fault.
    TOO_SLOW = "too slow"
    UNKNOWN = "unknown"  # It may lie there, or not.
    NO_WAY = "no way"  # The address is of a form that this version does not know. Nothing was dialled, and trying again changes nothing.


class Said(NamedTuple):
    answer: Answer
    why: str = ""  # A few words for the log: what broke, never where.


class _TooSlow(OSError):
    pass


class _Clock:
    """Fifty minutes, or as many seconds as its asker has patience. Asleep only the clock of the day goes on: that is no slow line, but the address is over."""

    def __init__(self, patience: float | None = None):
        self.awake, self.day, self.patience = time.monotonic(), time.time(), patience

    def look(self) -> None:
        awake = time.monotonic() - self.awake
        if self.patience is not None and awake > self.patience:
            raise _TooSlow("a line that crawls")
        if awake > _PIECE:
            raise _TooSlow("fifty minutes for one piece")
        if time.time() - self.day > _PIECE:
            raise TimeoutError


class _Body:
    """In small blocks, so that a line which stands still is noticed after a minute and not after fifty."""

    def __init__(self, sealed: bytes, clock: _Clock, moving):
        self.left, self.clock, self.moving = memoryview(sealed), clock, moving

    def read(self, _size: int = -1) -> memoryview:
        self.clock.look()
        self.moving()
        block, self.left = self.left[:_BLOCK], self.left[_BLOCK:]
        return block


def _dial(origin: str, deadline: float, handoff):
    """As avibe.bot itself is reached: a proxy gets the name, and wherever the name leads, the certificate decides."""
    from vibe import remote_access

    host, proxy = origin.removeprefix("https://"), remote_access._validated_backend_proxy_url(origin)
    hosts = (host,) if proxy else tuple(map(str, remote_access._resolve_pairing_backend_addresses(host, 443)))
    target = remote_access._ValidatedPairingBackend(base_url=origin, hostname=host, port=443, host_header=host, connect_hosts=hosts, requires_proxy=bool(proxy))
    return _reach(target, proxy, deadline, handoff)


def _talk(address: str, stop: RelayStop, method: str, more: dict[str, str], act, body=None) -> tuple[Said, object]:
    """One question to the one address that is made for it. No redirect is followed, and nothing is tried twice here. ``act`` gets the answer to a yes."""
    where = _ADDRESS.fullmatch(address)
    if not where or len(address) > 2048:
        return Said(Answer.NO_WAY, "an address that this version does not know"), None
    host, path = where.groups()
    try:
        conn, _ = _connection(f"https://{host}", time.monotonic() + _CONNECT, stop, slots=_DIALS, dial=_dial)
    except RelayError as exc:
        return Said(Answer.UNKNOWN, f"no line: {exc.why or 'stopped'}"), None
    try:
        stop.on_stop(lambda sock=conn.sock: _interrupt(sock))
        conn.sock.settimeout(_STILL)
        conn.request(method, path, body, {"Host": host, **more, "Connection": "close"})
        # A minute for all of its answer, not for each line of it.
        late = threading.Timer(_STILL, _interrupt, args=(conn.sock,))
        late.daemon = True
        late.start()
        try:
            response = conn.getresponse()
        finally:
            late.cancel()
        # 401: the key that the address was signed with has ended. So the steward stops all of it at once.
        said = Said({200: Answer.ASK, 412: Answer.ASK, 401: Answer.NOT_NOW, 403: Answer.NOT_NOW}.get(response.status, Answer.UNKNOWN), f"the store says {response.status}")
        return said, act(response) if act and response.status == 200 else None
    except _TooSlow as exc:
        return Said(Answer.TOO_SLOW, str(exc)), None
    except (OSError, ValueError, http.client.HTTPException) as exc:
        return Said(Answer.UNKNOWN, f"broken line: {type(exc).__name__}"), None
    finally:
        stop.on_stop(None)
        conn.close()


def signs(tell, every: float = 60):
    """``moving`` for the two below: they call it with each block, and it tells that no more than once in so many seconds. A piece may take fifty minutes on a
    slow line, and only this tells it from one that hangs. It is a sign and no more: that it could not be given breaks nothing."""
    last = time.monotonic()

    def moving() -> None:
        nonlocal last
        if time.monotonic() - last >= every:
            last = time.monotonic()
            with contextlib.suppress(Exception):
                tell()

    return moving


def put(address: str, sealed: bytes, stop: RelayStop, moving=lambda: None) -> Said:
    """One sealed piece, and only where nothing lies yet."""
    return _talk(address, stop, "PUT", {"Content-Length": str(len(sealed)), "If-None-Match": "*"}, None, _Body(sealed, _Clock(), moving))[0]


def get(address: str, length: int, stop: RelayStop, moving=lambda: None, patience: float | None = None) -> bytes | Said:
    """One sealed piece of exactly that length. Whether it is the right one only its seal says."""
    clock = _Clock(patience)

    def read(response) -> bytes | None:
        data = bytearray()
        while len(data) <= length:
            clock.look()
            moving()
            block = response.read1(min(_BLOCK, length + 1 - len(data)))
            if not block:
                break
            data += block
        return bytes(data) if len(data) == length else None

    said, data = _talk(address, stop, "GET", {"Accept-Encoding": "identity"}, read)
    if data is not None:
        return data
    return Said(Answer.UNKNOWN, "a piece of another length") if said.answer == Answer.ASK else said
