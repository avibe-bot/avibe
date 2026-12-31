"""A journal of *which* rows to read again, never of what a reader may see."""
from __future__ import annotations

from dataclasses import dataclass
import sqlite3
from threading import Event
import time

from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import OperationalError


@dataclass(frozen=True)
class Position:
    incarnation: str
    floor: int
    head: int

    def cursor(self, seq: int) -> str:
        return f"{self.incarnation}.{seq}"

    def resume(self, cursor: str) -> int | None:
        generation, _, number = cursor.partition(".")
        if generation == self.incarnation and 0 < len(number) <= 19 and number.isascii() and number.isdecimal():
            seq = int(number)
            if self.floor <= seq <= self.head:
                return seq
        return None


def position(conn: Connection) -> Position:
    # The last retained row can itself expire. The floor keeps the committed
    # head in that case; AUTOINCREMENT keeps the next write strictly above it.
    return Position(*conn.exec_driver_sql(
        "SELECT incarnation, floor_seq, coalesce((SELECT max(seq) FROM sync_changes), floor_seq) "
        "FROM sync_state WHERE id=1"
    ).one())


_MESSAGE_SEQ = ("SELECT seq FROM sync_changes WHERE session_id IS ? AND entity_id=? "
                "AND kind='message' AND message_type=?")
_ROOM_SEQ = "SELECT seq FROM sync_changes WHERE session_id=? ORDER BY seq DESC LIMIT 1"


def stamp_insert(conn: Connection, row: dict) -> None:
    """Before commit, never at publish time: the next edit may already be in flight."""
    try:
        seq = conn.exec_driver_sql(_MESSAGE_SEQ, (row['session_id'], row['id'], row['type'])).scalar()
    except OperationalError as error:
        if 'no such table: sync_changes' not in str(error.orig):
            raise
        return  # Generic message writes also run against pre-journal schemas.
    if seq is not None:
        row['seq'] = seq


def stamp_activity(conn: Connection, session_id: str, fields: dict) -> None:
    """Hint for the list row being projected, not a sequence for the lifecycle event."""
    if seq := conn.exec_driver_sql(_ROOM_SEQ, (session_id,)).scalar():
        fields['seq'] = seq


def rotate_on_restore(staged: sqlite3.Connection) -> bool:
    """Never change the saved copy or the live database before the atomic swap."""
    if staged.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='sync_state'").fetchone():
        with staged:
            if staged.execute("UPDATE sync_state SET incarnation=lower(hex(randomblob(16))) WHERE id=1").rowcount != 1:
                raise sqlite3.OperationalError("Missing room journal generation")
        return True
    return False


def touch_message(conn: Connection, message_id: str) -> None:
    """A derived display value changed. Called inside the source write transaction."""
    conn.exec_driver_sql(
        "INSERT INTO sync_changes (kind, session_id, entity_id, message_type, changed_at) "
        "SELECT 'message', session_id, id, type, CAST(strftime('%s','now') AS INTEGER) FROM messages WHERE id=?",
        (message_id,),
    )


def invalidate_history(conn: Connection, session_id: str) -> None:
    """A context return can change membership and ordering without a message write."""
    conn.exec_driver_sql(
        "INSERT INTO sync_changes (kind, session_id, changed_at) VALUES ('reset', ?, CAST(strftime('%s','now') AS INTEGER))",
        (session_id,),
    )


_BATCH = 500
_PREFIX = "SELECT seq, changed_at FROM sync_changes WHERE seq > 0 ORDER BY seq LIMIT ?"


def prune(engine: Engine, *, cancel_event: Event | None = None) -> int:
    """Drop only an expired prefix. Clock rollback delays pruning, never loses changes."""
    cutoff = int(time.time()) - 30 * 86400
    removed = 0
    for _ in range(10):
        if cancel_event is not None and cancel_event.is_set():
            break
        with engine.connect() as conn:
            first = conn.exec_driver_sql(_PREFIX, (1,)).first()
            if first is None or first.changed_at >= cutoff:
                break
            # Skip the writer entirely on an idle tick. Recheck the prefix
            # under the lock instead of upgrading a stale WAL read snapshot.
            conn.rollback()
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            through = None
            for seq, stamp in conn.exec_driver_sql(_PREFIX, (_BATCH,)).all():
                if stamp >= cutoff:
                    break
                through = seq
            if through is None:
                break
            # A simultaneous coalescing write always has a higher sequence.
            count = conn.exec_driver_sql("DELETE FROM sync_changes WHERE seq<=?", (through,)).rowcount
            conn.exec_driver_sql("UPDATE sync_state SET floor_seq=max(floor_seq, ?) WHERE id=1", (through,))
            conn.commit()
        removed += count
        if count < _BATCH:
            break
    return removed
