"""The store in which the sealed files of letters wait (mail contract, part F, 16a, 16b, 18). avibe.bot gives an address for one piece and ten minutes.

Whoever holds an address can use it, so none of them stands in an error or a log. What is said here is never "it lies there": that is avibe.bot's to say,
by the store's own list.
"""
from __future__ import annotations

import http.client
import re
import threading
import time
from enum import Enum

from core.mail_relay import RelayError, RelayStop, _connection, _interrupt, _reach
from vibe import remote_access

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


class _TooSlow(OSError):
    pass


class _Clock:
    """Fifty minutes. Asleep only the clock of the day goes on: that is no slow line, but the address is over."""

    def __init__(self):
        self.awake, self.day = time.monotonic(), time.time()

    def look(self) -> None:
        if time.monotonic() - self.awake > _PIECE:
            raise _TooSlow
        if time.time() - self.day > _PIECE:
            raise TimeoutError


class _Body:
    """In small blocks, so that a line which stands still is noticed after a minute and not after fifty."""

    def __init__(self, sealed: bytes, clock: _Clock):
        self.left, self.clock = memoryview(sealed), clock

    def read(self, _size: int = -1) -> memoryview:
        self.clock.look()
        block, self.left = self.left[:_BLOCK], self.left[_BLOCK:]
        return block


def _dial(origin: str, deadline: float, handoff):
    """As avibe.bot itself is reached: a proxy gets the name, and wherever the name leads, the certificate decides."""
    host, proxy = origin.removeprefix("https://"), remote_access._validated_backend_proxy_url(origin)
    hosts = (host,) if proxy else tuple(map(str, remote_access._resolve_pairing_backend_addresses(host, 443)))
    target = remote_access._ValidatedPairingBackend(base_url=origin, hostname=host, port=443, host_header=host, connect_hosts=hosts, requires_proxy=bool(proxy))
    return _reach(target, proxy, deadline, handoff)


def put(address: str, sealed: bytes, stop: RelayStop) -> Answer:
    """One sealed piece to the one address that is made for it. No redirect is followed, and nothing is tried twice here."""
    where = _ADDRESS.fullmatch(address)
    if not where or len(address) > 2048:
        return Answer.UNKNOWN  # Not a word of avibe.bot that we know. Nothing goes there.
    host, path = where.groups()
    try:
        conn, _ = _connection(f"https://{host}", time.monotonic() + _CONNECT, stop, slots=_DIALS, dial=_dial)
    except RelayError:
        return Answer.UNKNOWN
    try:
        stop.on_stop(lambda sock=conn.sock: _interrupt(sock))
        conn.sock.settimeout(_STILL)
        conn.request("PUT", path, _Body(sealed, _Clock()), {"Host": host, "Content-Length": str(len(sealed)), "If-None-Match": "*", "Connection": "close"})
        # A minute for all of its answer, not for each line of it.
        late = threading.Timer(_STILL, _interrupt, args=(conn.sock,))
        late.daemon = True
        late.start()
        try:
            status = conn.getresponse().status
        finally:
            late.cancel()
    except _TooSlow:
        return Answer.TOO_SLOW
    except (OSError, ValueError, http.client.HTTPException):
        return Answer.UNKNOWN
    finally:
        stop.on_stop(None)
        conn.close()
    return {200: Answer.ASK, 412: Answer.ASK, 403: Answer.NOT_NOW}.get(status, Answer.UNKNOWN)
