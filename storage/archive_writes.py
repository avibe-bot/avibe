"""Return one immutable generation to its writer. The caller owns the commit."""
from __future__ import annotations

from contextlib import closing
import json
import logging
import sqlite3
import weakref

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


def install_purge_hooks(db):
    """Cover actual DELETEs, including bulk SQL. No change to the stored schema.

    Scope deletion SET NULLs the session's scope_id: capture owners BEFORE
    that FK runs. Supersession and dismissal are UPDATEs, never purges.
    """
    # Before the representation cut there is no purge work. In particular,
    # don't leave dependent TEMP schema on a connection rebuilding state_meta.
    if getattr(db, 'archive_hooks', False) or not archive.participates(db):
        return
    if db.execute("""SELECT count(*) FROM main.sqlite_schema WHERE type='table'
                       AND name IN ('agent_sessions','scopes','state_meta')""").fetchone()[0] != 3:
        return
    owner = weakref.ref(db)

    def pending():
        owner().archive_pending = True
        return 1

    if not getattr(db, 'archive_callback', False):
        db.create_function('archive_pending', 0, pending)
        db.archive_callback = True
    for table, keys in [('agent_sessions', "'archive.live:'||OLD.id"),
                        ('scopes', "SELECT 'archive.live:'||id FROM main.agent_sessions WHERE scope_id=OLD.id")]:
        db.execute(f"""CREATE TEMP TRIGGER IF NOT EXISTS retire_{table}_archive BEFORE DELETE ON main.{table}
            BEGIN
              INSERT INTO state_meta(key,value_json,updated_at)
                SELECT 'archive.gc:'||json_extract(value_json,'$.generation'),
                       json_set(value_json,'$.session_id',substr(key,14),'$.purged',1),CURRENT_TIMESTAMP
                FROM main.state_meta WHERE key IN ({keys});
              SELECT archive_pending() WHERE changes()>0;
              DELETE FROM state_meta WHERE key IN ({keys});
            END""")
    # A rollback can undo transactional TEMP DDL. Cache only durable installs.
    db.archive_hooks = not db.in_transaction


def after_commit(db):
    """Best effort. The queue, not a Python callback, owns retry after a crash."""
    try:
        lock = archive.pair_lock(registry(db))
        lock.timeout_seconds = 0
        with lock:
            collect(db)
    except Exception:
        logging.getLogger(__name__).warning('Archive cleanup deferred', exc_info=True)


def _purge_words(db, path, sid, receipt):
    # The index deliberately survives moving its source. Trust only IDs
    # authenticated by the retiring generation, never an orphan locator.
    with archive.reader(path) as cold:
        if not cold.execute('SELECT 1 FROM archived_sessions WHERE session_id=?', (sid,)).fetchone():
            return  # Lost the ack after committing the cold delete.
        for _, rows, _ in archive.chunks(cold, sid, receipt, select_chunk=lambda kind, *_: kind == 'messages'):
            db.execute('BEGIN IMMEDIATE')
            db.executemany('''DELETE FROM main.message_search_words WHERE message_id=? AND NOT EXISTS
                (SELECT 1 FROM main.messages WHERE id=?)''', [(row['id'], row['id']) for row in rows])
            db.execute('COMMIT')


def collect(db, *, after='archive.gc:'):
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
        queue = db.execute("""SELECT key,value_json FROM main.state_meta
            WHERE key>? AND key<'archive.gc;' ORDER BY key LIMIT 16""", (after,)).fetchall()
        following = queue[-1][0] if len(queue) == 16 else None
        pending = []
        for key, receipt in queue:
            try:
                data = json.loads(receipt)
                sid, generation, digest = data['session_id'], data['generation'], data['bundle_sha256']
                if not all(isinstance(v, str) and v for v in (sid, generation, digest)):
                    continue
            except (ValueError, TypeError, KeyError, RecursionError):
                continue
            if key != 'archive.gc:' + generation or archive.pointers(db, [sid]):
                continue
            db.execute('UPDATE main.state_meta SET updated_at=hex(randomblob(16)) WHERE key=?', (key,))
            pending.append((key, receipt, sid, generation, digest))
        db.execute('COMMIT')
        if not pending:
            return following
        # An older WAL snapshot may still authorize a pointer even before
        # opening cold (including a caller-owned transaction). PASSIVE cannot
        # checkpoint through the FULL barrier past such a reader. Defer rather
        # than wait. In rollback mode the commit itself excluded old readers.
        busy, frames, copied = db.execute('PRAGMA main.wal_checkpoint(PASSIVE)').fetchone()
        if busy or copied != frames:
            return
        done = []
        for item in pending.copy():
            _, receipt, sid, _, _ = item
            if json.loads(receipt).get('purged') == 1:
                try:
                    _purge_words(db, path, sid, receipt)
                except archive.ArchiveUnavailable as exc:
                    if db.in_transaction:
                        db.execute('ROLLBACK')
                    if not exc.damaged:
                        pending.remove(item)  # Retry busy or unreadable storage.
                        continue
                    # An explicit purge already committed. Do not infer message
                    # IDs from corrupt frames; still require the exact generation below.
                    logging.getLogger(__name__).warning(
                        'Archive purge: damaged generation %s; search index cleanup incomplete', item[3])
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
        return following
    finally:
        if db.in_transaction:
            db.execute('ROLLBACK')
        db.execute(f'PRAGMA synchronous={sync}')
