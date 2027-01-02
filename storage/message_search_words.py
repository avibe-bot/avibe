"""A compact copy of what messages say, so that a search for any word reads the words and nothing else.

A row of ``messages`` also carries its raw content, and reading them all for one word takes over a minute on a large
database. The copy is an accelerator: triggers on ``messages`` keep it in step inside the writer's own transaction, and
this module only fills in what was there before. Until that is done, and wherever the tables are missing, a search reads
``messages``: slower, with the same rows.
"""
from __future__ import annotations

from pathlib import Path
from shutil import disk_usage
import time
from threading import Event

from sqlalchemy import Engine, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import OperationalError
from sqlalchemy.sql.selectable import Subquery

from core.read_attribution import track_read_op
from storage.db import _is_sqlite_busy
from storage.message_search_index import (
    _BACKGROUND_MAINTENANCE_BUSY_TIMEOUT_MS, _BATCH_YIELD_SECONDS, _capped_busy_timeout, _compute_contention_backoff, _has_table,
)

BATCH_SIZE = 64
PASS_SECONDS = 5.0
#: The copy is as large as all that was ever said. It is made only where that much is no matter, and stops before it is.
ROOM_BYTES = 2 * 1024 ** 3
#: The copy is worth nothing without the triggers that keep it in step.
_KEPT_SQL = "(SELECT count(*) FROM main.sqlite_schema WHERE type = 'trigger' AND tbl_name = 'messages' AND name GLOB 'message_search_words_*') = 3"
#: Whether the copy holds every word. Asked in the reader's own transaction.
READY_SQL = f"SELECT 1 FROM main.message_search_words_state WHERE id = 1 AND ready = 1 AND {_KEPT_SQL}"


def run_batch(engine: Engine) -> str:
    """Copy one step of older messages: ``pending`` while there are more, ``busy`` when a writer was first, ``no_room``
    while the disk is short."""
    with engine.connect() as conn:
        if not _has_table(conn, "message_search_words_state") or not conn.exec_driver_sql(f"SELECT {_KEPT_SQL}").scalar():
            return "unsupported"
        state = conn.exec_driver_sql("SELECT cursor, ready FROM message_search_words_state WHERE id = 1").first()
        if state is not None and state.ready == 1:
            return "idle"
        if disk_usage(Path(engine.url.database).parent).free < ROOM_BYTES:
            return "no_room"
        cursor = state.cursor if state is not None else None
        after = "id > ?" if cursor is not None else "id >= ?"  # From the very first id.
        # Read from the disk before the lock, so that a writer waits for the writing only.
        ids = [row[0] for row in conn.exec_driver_sql(
            f"SELECT id, length(content_text) FROM messages WHERE {after} ORDER BY id LIMIT ?", (cursor or "", BATCH_SIZE)).all()]
        with _capped_busy_timeout(conn, _BACKGROUND_MAINTENANCE_BUSY_TIMEOUT_MS):
            try:
                conn.exec_driver_sql("BEGIN IMMEDIATE")
                conn.exec_driver_sql("INSERT OR IGNORE INTO message_search_words_state (id) VALUES (1)")
                # Another process may have worked meanwhile. Only the step that starts where this one read may go on.
                moved = conn.exec_driver_sql(
                    "UPDATE message_search_words_state SET cursor = ?, ready = ? WHERE id = 1 AND ready = 0 AND cursor IS ?",
                    (ids[-1] if ids else cursor, int(len(ids) < BATCH_SIZE), cursor)).rowcount
                if not moved:
                    conn.rollback()
                    return "pending"
                if ids:
                    # The rows as they are now. What was written since stands there already, by the trigger.
                    conn.exec_driver_sql(
                        "INSERT OR IGNORE INTO message_search_words (message_id, text) SELECT id, content_text FROM messages"
                        f" WHERE {after} AND id <= ? AND content_text != '' ORDER BY id", (cursor or "", ids[-1]))
                conn.commit()
                return "pending" if len(ids) == BATCH_SIZE else "idle"
            except OperationalError as exc:
                if conn.in_transaction():
                    conn.rollback()
                if _is_sqlite_busy(exc):
                    return "busy"
                raise


def can_filter(db, pattern, escape=''):
    return (db.execute("SELECT 1 FROM main.sqlite_schema WHERE name='message_search_words_state'").fetchone() is not None
            and db.execute(READY_SQL).fetchone() is not None
            and not db.execute("SELECT '' LIKE ?" + escape, (pattern,)).fetchone()[0])


def matching_frames(db, cold, pattern, *, escaped=False):
    """A necessary condition only. Keep the original LIKE on the real rows.

    An empty string has no words row. An incomplete index or a predicate
    admitting that string cannot prove that a frame has no match.
    """
    escape = " ESCAPE '\\'" if escaped else ''
    if not can_filter(db, pattern, escape):
        return None
    if db is cold:
        matches = db.execute('''SELECT DISTINCT l.session_id,l.chunk_idx FROM main.message_search_words w
            CROSS JOIN archive.archived_message_loc l ON l.message_id=w.message_id WHERE w.text LIKE ?''' + escape, (pattern,))
        return set(map(tuple, matches))
    hits = db.execute('SELECT message_id FROM main.message_search_words WHERE text LIKE ?' + escape, (pattern,))
    return {tuple(loc) for mid, in hits if (loc := cold.execute(
        'SELECT session_id,chunk_idx FROM archived_message_loc WHERE message_id=?', (mid,)).fetchone())}


def messages_with(conn: Connection, like_pattern: str) -> Subquery | None:
    """The messages that have a word, found in the copy; None while it is not full. Who may see them is the caller's part."""
    from storage.models import messages

    if not _has_table(conn, "message_search_words_state") or not conn.exec_driver_sql(READY_SQL).first():
        return None
    # CROSS JOIN keeps the order: the words first. What the message says decides, not the copy.
    return text("""
        SELECT messages.* FROM message_search_words AS w
        CROSS JOIN messages ON messages.id = w.message_id AND messages.content_text = w.text
        WHERE w.text LIKE :word_pattern ESCAPE '\\'
    """).bindparams(word_pattern=like_pattern).columns(*messages.c).subquery("search_messages")


@track_read_op("fts_maintenance")
def run_pass(engine: Engine, *, cancel_event: Event | None = None) -> str:
    """Background maintenance: a few seconds of small steps, giving way to every writer."""
    deadline, refused = time.monotonic() + PASS_SECONDS, 0
    while True:
        if cancel_event is not None and cancel_event.is_set():
            return "cancelled"
        status = run_batch(engine)
        refused = refused + 1 if status == "busy" else 0
        if status not in {"pending", "busy"}:
            return status
        pause = _compute_contention_backoff(refused) if refused else _BATCH_YIELD_SECONDS
        if time.monotonic() + pause >= deadline:
            return "pending"
        if cancel_event is not None:
            cancel_event.wait(pause)
        else:
            time.sleep(pause)
