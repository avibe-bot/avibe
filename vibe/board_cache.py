"""Short-lived, process-local sharing for the two whiteboard GETs only."""
from __future__ import annotations

from datetime import date
from threading import Condition
from time import monotonic

from sqlalchemy.engine import Connection

from storage import session_digest
from storage.background import _sqlite_read_snapshot
from vibe.authorization import AuthorizationContext

_TTL = 2.5
_ready = Condition()
_results: dict[tuple, tuple[float, dict]] = {}
_running: set[tuple] = set()
_generation = 0


def invalidate() -> None:
    """After commit, fence even the reads whose SQLite snapshots predate it."""
    global _generation
    with _ready:
        _generation += 1
        _results.clear()
        _ready.notify_all()


def read(conn: Connection, context: AuthorizationContext, language: str, *, inbox: bool = False) -> dict:
    """Run on the DB worker. Only the producer reads cards; no I/O under the lock."""
    from core.services.live_board import read_board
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
                    return cached[1]
                if key in _running:
                    _ready.wait_for(lambda: key not in _running or generation != _generation)
                    continue
                _running.add(key)
            try:
                result = open_rows(conn, context) if inbox else read_board(conn, context, language)
                with _ready:
                    if generation == _generation:
                        if len(_results) >= 32 and key not in _results:
                            del _results[next(iter(_results))]
                        _results[key] = (monotonic() + _TTL, result)
                        return result
            finally:
                with _ready:
                    _running.remove(key)
                    _ready.notify_all()
