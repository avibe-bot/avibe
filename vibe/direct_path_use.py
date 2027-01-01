"""How much of a remote session's traffic arrives over the direct path.

The clients can count the connections their own listener carried, and report
that with the rendezvous request (``direct_rendezvous.log_path_use``). They
cannot count what never reaches their listener: a page that stays on a
connection it made before the direct route existed sends everything through
the tunnel, and its client sees nothing of it. The instance sees every
request. So it counts, per remote session and per minute, how many requests
whose session it accepted arrived through the direct ingress and how many any
other way, and logs one line for each session and minute that had any.

``other`` is "not through the direct ingress", and no more than that. The
instance knows a request of the direct ingress by its own listener; for the
rest it checks the host name the request carries, not where the request came
from. In practice that is the tunnel, but the number is not a verified count
of tunnel traffic.

Optional page-reported reasons and return holds are separate from those counts.
A session is named in the log by a small number given in the
order sessions were first seen since this process started; nothing of its
identity is logged or kept beyond the key the number stands for. The number
is a pseudonym, not anonymity: lines with the same number are the same
session for as long as its key is kept, and a session whose key was dropped
for a newer one is numbered anew. The event socket adapter counts one stream
open as a request, but not individual frames or page reports from its handshake.
"""

from __future__ import annotations

import logging
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable

from vibe.connection_settings import suspend_elapsed

logger = logging.getLogger(__name__)

_MAX_SESSIONS = 256
_MAX_SESSIONS_PER_MINUTE = 64

_CLIENTS = frozenset({"ios", "desktop", "web"})
# Matches the existing native shell User-Agent markers (`vibe/device_metadata.py`).
_NATIVE_UA_RE = re.compile(r"\bAvibe(iOS|Desktop)/[0-9][0-9A-Za-z.+-]{0,63}")
_SESSION_KIND_CLIENTS = {
    "iphone_app": "ios",
    "desktop_app": "desktop",
    "browser": "web",
    "home_screen_app": "web",
}


def client_from_user_agent(user_agent: str | None) -> str | None:
    """Coarse client label from an existing native User-Agent marker, or None."""
    if not user_agent:
        return None
    match = _NATIVE_UA_RE.search(user_agent[:1024])
    if match is None:
        return None
    return "ios" if match.group(1) == "iOS" else "desktop"


def client_from_session_kind(kind: str | None) -> str | None:
    """Coarse client label from a registered device_registry session kind."""
    if not kind:
        return None
    return _SESSION_KIND_CLIENTS.get(kind)

_PAGE_WORDS = frozenset({
    "no_path", "on_path", "not_ready", "verdict", "spacing", "cap", "quiet_request",
    "quiet_socket", "quiet_frame", "not_ours", "asked", "idle",
})
_PAGE_FIRST_MAX_MS = 60000
_MAX_PAGE_LENGTH = max(map(len, _PAGE_WORDS)) + len(";hold=1000;first=60000;via=direct;held=1000")


def _bounded(text: str, most: int) -> int | None:
    """A plain decimal from 0 to ``most``, written as Python writes it."""
    if not (1 <= len(text) <= len(str(most)) and text.isascii() and text.isdecimal()):
        return None
    value = int(text)
    return value if value <= most and str(value) == text else None


def _page_fields(fields: list[str]) -> tuple[str, int | None, tuple[int, str, int] | None] | None:
    """Decode exactly one X-Avibe-Page field: ``word[;hold=ms][;first=ms;via=way;held=ms]``."""
    if len(fields) != 1 or len(fields[0]) > _MAX_PAGE_LENGTH:
        return None
    head, has_first, tail = fields[0].partition(";first=")
    first = None
    if has_first:
        parts = tail.split(";")
        if len(parts) != 3 or not parts[1].startswith("via=") or not parts[2].startswith("held="):
            return None
        ms, via, held = _bounded(parts[0], _PAGE_FIRST_MAX_MS), parts[1][4:], _bounded(parts[2][5:], 1000)
        if ms is None or held is None or via not in ("direct", "other"):
            return None
        first = (ms, via, held)
    word, has_hold, ms_text = head.partition(";hold=")
    if word not in _PAGE_WORDS:
        return None
    if not has_hold:
        return word, None, first
    hold = _bounded(ms_text, 1000)
    return None if hold is None else (word, hold, first)


def page_sample(fields: list[str]) -> tuple[str, int | None] | None:
    """The word and the optional hold of one X-Avibe-Page field; any bad part invalidates all of it."""
    decoded = _page_fields(fields)
    return None if decoded is None else decoded[:2]


def page_first(fields: list[str]) -> tuple[int, str, int] | None:
    """A return's first answer, where the field says it: milliseconds, the way, the hold before it."""
    decoded = _page_fields(fields)
    return None if decoded is None else decoded[2]


def log_page_first(first: tuple[int, str, int]) -> None:
    """One line for a return's first answer of any kind, as the page measured it.

    Only a page that holds its requests on a return says it: the phone App's.
    """
    logger.info("direct page return first_ms=%d via=%s held_ms=%d", *first)


@dataclass(slots=True)
class _PageMinute:
    last: str
    seen: set[str] = field(default_factory=set)
    holds: int = 0
    max_ms: int = 0

    def note(self, word: str, hold: int | None) -> None:
        self.last = word
        self.seen.add(word)
        if hold is not None:
            self.holds += 1
            self.max_ms = max(self.max_ms, hold)

    def suffix(self) -> str:
        suffix = f" page_last={self.last} page_seen={','.join(sorted(self.seen))} hold_count={self.holds}"
        return suffix + (f" hold_max_ms={self.max_ms}" if self.holds else "")


@dataclass(slots=True)
class _Session:
    number: int
    majority_direct: bool | None = None
    last_request: float | None = None
    crossed_gap: bool = False
    client: str | None = None


@dataclass(slots=True)
class _Hour:
    to_direct: int = 0
    to_other: int = 0
    gap_to_direct: int = 0
    gap_to_other: int = 0

    def observe(self, counts: _Minute, session: _Session) -> None:
        if session.last_request is not None and counts.first - session.last_request > 90:
            session.crossed_gap = True
        session.last_request = counts.last
        if counts.direct == counts.other:
            return  # Traffic, but no majority. Preserve any gap until the next vote.
        direct = counts.direct > counts.other
        if session.majority_direct is not None and session.majority_direct != direct:
            if session.crossed_gap:
                if direct:
                    self.gap_to_direct += 1
                else:
                    self.gap_to_other += 1
            elif direct:
                self.to_direct += 1
            else:
                self.to_other += 1
        session.majority_direct = direct
        session.crossed_gap = False


@dataclass(slots=True)
class _Minute:
    role: str
    client: str
    session: _Session | None
    first: float
    last: float
    direct: int = 0
    other: int = 0
    page: _PageMinute | None = None


class IngressCounts:
    """Requests by arrival path, per session and minute. Thread-safe."""

    def __init__(self, clock: Callable[[], float] = suspend_elapsed) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        # Session key -> its number in the log. The key never leaves this map.
        self._numbers: OrderedDict[Any, _Session] = OrderedDict()
        self._next_number = 1
        self._minutes: dict[int, dict[int, _Minute]] = {}
        # At most 60 * _MAX_SESSIONS_PER_MINUTE rows in an active hour.
        self._hours: dict[int, dict[int, _Hour]] = {}

    def has_client(self, session: Any) -> bool:
        """Whether this session already has a resolved client label cached."""
        with self._lock:
            history = self._numbers.get(session)
            return history is not None and history.client is not None

    def note_client(self, session: Any, client: str | None) -> None:
        """Update a known session's client label (e.g. after /api/devices/self)."""
        if client not in _CLIENTS:
            return
        with self._lock:
            history = self._numbers.get(session)
            if history is None:
                return
            history.client = client
            for sessions in self._minutes.values():
                counts = sessions.get(history.number)
                if counts is not None:
                    counts.client = client

    def note(
        self,
        session: Any,
        *,
        direct: bool,
        owner: bool,
        page: tuple[str, int | None] | None = None,
        client: str | None = None,
    ) -> None:
        """Count one request of an accepted remote session, and log the minutes that are over."""
        resolved_client = client if client in _CLIENTS else None
        with self._lock:
            # The clock is read under the lock: a minute that a drain found
            # over cannot then be counted in again and logged a second time.
            now = self._clock()
            minute = int(now // 60)
            lines = self._drain_locked(minute)
            history = self._numbers.get(session)
            if history is None:
                history = _Session(self._next_number)
                self._next_number += 1
                self._numbers[session] = history
                if len(self._numbers) > _MAX_SESSIONS:
                    self._numbers.popitem(last=False)
            else:
                self._numbers.move_to_end(session)
            if resolved_client is not None:
                history.client = resolved_client
            sessions = self._minutes.setdefault(minute, {})
            # Past the bound, the rest of the minute's sessions share one line.
            number = history.number
            if number not in sessions and len(sessions) >= _MAX_SESSIONS_PER_MINUTE:
                number = 0
                # A pooled minute cannot be compared to either neighbor.
                history.majority_direct = None
                history.last_request = None
                history.crossed_gap = False
            counts = sessions.get(number)
            if counts is None:
                role = ("owner" if owner else "member") if number else "several"
                label = (history.client or "web") if number else "several"
                counts = sessions[number] = _Minute(role, label, history if number else None, now, now)
            elif number and resolved_client is not None:
                counts.client = resolved_client
            counts.last = now
            if direct:
                counts.direct += 1
            else:
                counts.other += 1
            if number and page is not None:
                if counts.page is None:
                    counts.page = _PageMinute(page[0])
                counts.page.note(*page)
        _log(*lines)

    def flush(self) -> None:
        """Log every minute that is over; for a caller that runs when no request does."""
        with self._lock:
            lines = self._drain_locked(int(self._clock() // 60))
        _log(*lines)

    def _drain_locked(self, current: int) -> tuple[list[tuple[int, int, _Minute]], list[tuple[int, int, _Hour]]]:
        # A minute before the current one is over: nothing more is counted in it.
        lines = []
        for minute in [minute for minute in self._minutes if minute < current]:
            for number, counts in sorted(self._minutes.pop(minute).items()):
                lines.append((number, current - minute, counts))
                if counts.session is not None:
                    hour = self._hours.setdefault(minute // 60, {})
                    hour.setdefault(number, _Hour()).observe(counts, counts.session)
        hour_lines = []
        current_hour = current // 60
        for hour in [hour for hour in self._hours if hour < current_hour]:
            for number, changes in sorted(self._hours.pop(hour).items()):
                hour_lines.append((number, current_hour - hour, changes))
        return lines, hour_lines


def _log(lines: list[tuple[int, int, _Minute]], hours: list[tuple[int, int, _Hour]]) -> None:
    for number, minutes_ago, counts in lines:
        logger.info(
            "direct path_use ingress session=%d role=%s client=%s minutes_ago=%d direct=%d other=%d%s",
            number, counts.role, counts.client, minutes_ago, counts.direct, counts.other,
            counts.page.suffix() if counts.page else "",
        )

    for number, hours_ago, changes in hours:
        logger.info(
            "direct path_use hourly session=%d hours_ago=%d to_direct=%d to_other=%d gap_to_direct=%d gap_to_other=%d",
            number, hours_ago, changes.to_direct, changes.to_other, changes.gap_to_direct, changes.gap_to_other,
        )


counts = IngressCounts()
