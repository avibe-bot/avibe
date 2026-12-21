"""Short-lived, process-local sharing for the whiteboard GETs only."""
from __future__ import annotations

from datetime import date
from threading import Condition
from time import monotonic

from sqlalchemy.engine import Connection

from core.services import live_board
from storage import session_digest
from storage.background import _sqlite_read_snapshot
from vibe.authorization import AuthorizationContext

_TTL = 2.5
_ready = Condition()
_results: dict[tuple, tuple[float, dict | live_board.Snapshot]] = {}
_running: set[tuple] = set()
_generation = 0


def invalidate() -> None:
    """After commit, fence even the reads whose SQLite snapshots predate it."""
    global _generation
    with _ready:
        _generation += 1
        _results.clear()
        _ready.notify_all()


def read(conn: Connection, context: AuthorizationContext, language: str, *, inbox: bool = False,
         dispatches_for: str | None = None) -> dict | None:
    """Share the board's tree across panels; always check the target outside the lock."""
    from storage.envelopes import open_rows

    while True:
        with _ready:
            generation = _generation
        with _sqlite_read_snapshot(conn):
            # The whole frozen authority includes subject, role, access source,
            # groups and revision. A role alone cannot isolate private queues.
            key = (generation, conn.engine, context, language, inbox, date.today(), session_digest.enabled(conn))
            with _ready:
                if generation != _generation:
                    continue
                cached = _results.get(key)
                if cached and cached[0] > monotonic():
                    result = cached[1]
                elif key in _running:
                    _ready.wait_for(lambda: key not in _running or generation != _generation)
                    continue
                else:
                    _running.add(key)
                    result = None
            if result is None:
                try:
                    result = open_rows(conn, context) if inbox else live_board.read_snapshot(conn, context, language)
                    with _ready:
                        if generation != _generation:
                            continue
                        if len(_results) >= 32 and key not in _results:
                            del _results[next(iter(_results))]
                        _results[key] = (monotonic() + _TTL, result)
                finally:
                    with _ready:
                        _running.remove(key)
                        _ready.notify_all()
            if isinstance(result, dict):
                return result
            if dispatches_for is None:
                return result.feed
            panel = live_board.dispatches(conn, context, result, dispatches_for)
            with _ready:
                if generation == _generation:
                    return panel
