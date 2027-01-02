"""Return one immutable generation to its writer. The caller owns the commit."""
from __future__ import annotations

from contextlib import closing
import json
import logging
import sqlite3

from storage import session_archive as archive
from storage.archive_rows import Rows, affected, registry


def live_for_writer(conn, sid, *, ancestry=False):
    """Only a reserved writer may act on this answer. No frame I/O."""
    db = conn.connection.driver_connection
    if ancestry and archive.participates(db):
        from storage.agent_transcript import _ancestry
        return archive.pointers(db, [member for member, _ in reversed(_ancestry(conn, sid))])
    return archive.pointers(db, [sid])


def rehydrate(conn, sid, *, ancestry=False, reserved=False):
    if not sid:
        return
    from storage.agent_session_rows import reserve_write_lock

    db = conn.connection.driver_connection
    if not reserved:
        if not archive.participates(db):
            return
        reserve_write_lock(conn)
    live = live_for_writer(conn, sid, ancestry=ancestry)
    if not live:
        return
    path = archive.archive_path(registry(db))
    # A failure in the last frame must not leave even the first frame behind,
    # including when the application catches the exception inside a larger TX.
    with conn.begin_nested(), affected(live):
        rows = Rows(db)
        with archive.reader(path) as cold:
            rows.load(cold, live)
        rows.replay()
        for member, pointer in live.items():
            generation = json.loads(pointer)['generation']
            key = 'archive.gc:' + generation
            receipt = json.dumps(dict(session_id=member, **json.loads(pointer)))
            archive._require(db.execute('DELETE FROM main.state_meta WHERE key=? AND value_json=?',
                                       ('archive.live:' + member, pointer)).rowcount == 1)
            db.execute('INSERT INTO main.state_meta VALUES(?,?,CURRENT_TIMESTAMP)', (key, receipt))
            # Only a hint. Rollback to an outer savepoint can invalidate it.
            if hasattr(db, 'archive_pending'):
                db.archive_pending = True


def after_commit(db):
    """Best effort. The queue, not a Python callback, owns retry after a crash."""
    try:
        lock = archive.pair_lock(registry(db))
        lock.timeout_seconds = 0
        with lock:
            collect(db)
    except Exception:
        logging.getLogger(__name__).warning('Archive cleanup deferred', exc_info=True)


def collect(db):
    """Called outside a transaction under the physical pair lock.

    Make an actual FULL commit (not an empty checkpoint or a no-op UPDATE)
    before discarding the copy backing an earlier NORMAL commit. Keep the
    queued proof through the cold commit. No new generation can reuse a key.
    """
    from storage.archive_backup import _recover_journal

    path = archive.archive_path(registry(db))
    _recover_journal(path)
    if not archive.present(path) or path.stat().st_nlink != 1:
        return
    sync = db.execute('PRAGMA synchronous').fetchone()[0]
    try:
        db.execute('PRAGMA synchronous=FULL')
        db.execute('BEGIN IMMEDIATE')
        queue = db.execute("SELECT key,value_json FROM main.state_meta WHERE key GLOB 'archive.gc:*' LIMIT 16").fetchall()
        pending = []
        for key, receipt in queue:
            data = json.loads(receipt)
            sid, generation, digest = data['session_id'], data['generation'], data['bundle_sha256']
            if key != 'archive.gc:' + generation or archive.pointers(db, [sid]):
                continue
            db.execute('UPDATE main.state_meta SET updated_at=hex(randomblob(16)) WHERE key=?', (key,))
            pending.append((key, receipt, sid, generation, digest))
        db.execute('COMMIT')
        if not pending:
            return
        # An older WAL snapshot may still authorize a pointer even before
        # opening cold (including a caller-owned transaction). PASSIVE cannot
        # checkpoint through the FULL barrier past such a reader. Defer rather
        # than wait. In rollback mode the commit itself excluded old readers.
        busy, frames, copied = db.execute('PRAGMA main.wal_checkpoint(PASSIVE)').fetchone()
        if busy or copied != frames:
            return
        done = []
        with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=0)) as cold, cold:
            cold.execute('PRAGMA trusted_schema=OFF')
            archive.check_schema(cold)
            cold.execute('PRAGMA synchronous=FULL')
            cold.execute('BEGIN IMMEDIATE')
            for key, receipt, sid, generation, digest in pending:
                row = cold.execute('SELECT generation,bundle_sha256 FROM archived_sessions WHERE session_id=?', (sid,)).fetchone()
                if row is not None:
                    if row != (generation, digest):
                        continue
                    for table in ('archived_key_loc', 'archived_message_loc', 'archived_chunks', 'archived_sessions'):
                        cold.execute(f'DELETE FROM {table} WHERE session_id=?', (sid,))
                done.append((key, receipt))
        db.execute('BEGIN IMMEDIATE')
        db.executemany('DELETE FROM main.state_meta WHERE key=? AND value_json=?', done)
        db.execute('COMMIT')
    finally:
        if db.in_transaction:
            db.execute('ROLLBACK')
        db.execute(f'PRAGMA synchronous={sync}')
