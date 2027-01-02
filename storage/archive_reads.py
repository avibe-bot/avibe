"""Scoped cold sources for trusted storage reads, below the normal visibility filters."""
from __future__ import annotations

from contextlib import contextmanager
from functools import wraps
import re

from sqlalchemy import event
from sqlalchemy.engine import Connection

from storage import session_archive as archive
from storage.archive_rows import KINDS, Rows, affected, registry


# Only storage-owned statements, never user SQL. Explicit physical index hints
# are invalid on a union; leave every hot statement exactly as it was.
_HINT = re.compile(r'\b(messages|agent_events|message_deliveries|session_turns)(\s+(?:AS\s+)?\w+)?\s+INDEXED BY \w+', re.I)


def _unhint(conn, cursor, statement, parameters, context, many):
    # The context-return seek in particular must see the same event history.
    statement = statement.replace('main.agent_events INDEXED BY', 'agent_events INDEXED BY')
    return _HINT.sub(r'\1\2', statement), parameters


def _locations(db, ids):
    for mid in ids:
        if not db.execute('SELECT 1 FROM main.messages WHERE id=?', (mid,)).fetchone():
            yield mid


def _owners(cold, ids, live):
    owners = set()
    for mid in ids:
        row = cold.execute('SELECT session_id FROM archived_message_loc WHERE message_id=?', (mid,)).fetchone()
        if not row or row[0] not in live:
            # A negative location isn't a proof. Verify the live message
            # frames themselves, including their exact locator membership.
            for sid, pointer in live.items():
                if sid not in owners:
                    with affected([sid]):
                        for _, rows, _ in archive.chunks(cold, sid, pointer, select_chunk=lambda kind, *_: kind == 'messages'):
                            if any(row['id'] in ids for row in rows):
                                owners.add(sid)
            break
        owners.add(row[0])
    return owners


@contextmanager
def projection(conn, sessions=None, *, ids=None, kinds=KINDS, pattern=None):
    """Pin pointer, rows, and visibility. Roll back TEMP DDL before pool reuse.

    Only readers enter this scope. Nested readers share the same connection;
    searches can additionally resolve a quoted message outside the hit frames.
    """
    # Query builders also accept statement-only executors. Leave them and
    # pre-cut hot-only reads in their original transaction mode.
    if not isinstance(conn, Connection) or not archive.participates(conn.connection.driver_connection):
        yield
        return
    db = conn.connection.driver_connection
    owner = not db.in_transaction
    if owner:
        db.execute('BEGIN')
    try:
        active = conn.info.get('archive_projection')
        if active is not None and (sessions is None or set(sessions) <= active):
            yield
            return
        if ids is not None:
            ids = set(_locations(db, ids))
            if not ids:
                yield
                return
        live = archive.pointers(db, sessions)
        if not live:
            yield
            return
        query_only = db.execute('PRAGMA query_only').fetchone()[0]
        db.execute('SAVEPOINT archive_read')
        try:
            rows = Rows(db)
            with affected(live), archive.reader(archive.archive_path(registry(db))) as cold:
                if ids is not None and sessions is None:
                    owners = _owners(cold, ids, live)
                    live = {sid: value for sid, value in live.items() if sid in owners}
                if query_only:
                    db.execute('PRAGMA query_only=OFF')
                try:
                    selected = hits = None
                    if pattern:
                        from storage.message_search_words import matching_frames
                        selected = matching_frames(db, cold, pattern, escaped=True)
                        if selected is not None:
                            hits = {sid for sid, _ in selected}

                    def include(sid, kind, idx, low, high):
                        # Prune frames, not generations: chunks still verifies
                        # each authoritative manifest and locator cardinality.
                        if hits is not None and sid not in hits:
                            return False
                        if kind == 'messages' and selected is not None:
                            return (sid, idx) in selected
                        return kind in kinds

                    rows.load(cold, live, select=include)
                    for kind in rows.columns:
                        if active is not None:
                            db.execute(f'DROP VIEW IF EXISTS temp.{kind}')
                        db.execute(f'CREATE TEMP VIEW {kind} AS SELECT * FROM {rows.union(kind)}')
                finally:
                    if query_only:
                        db.execute('PRAGMA query_only=ON')
            conn.info['archive_projection'] = set(live)
            previous = getattr(db, 'archive_inputs', {})
            if hasattr(db, '__dict__'):
                db.archive_inputs = {kind: 'temp.' + name for kind, name in rows.views.items()}
            if active is None:
                event.listen(conn, 'before_cursor_execute', _unhint, retval=True)
            try:
                yield
            finally:
                if hasattr(db, '__dict__'):
                    db.archive_inputs = previous
                if active is not None:
                    conn.info['archive_projection'] = active
                else:
                    event.remove(conn, 'before_cursor_execute', _unhint)
                    conn.info.pop('archive_projection', None)
        finally:
            if db.in_transaction:
                db.execute('ROLLBACK TO archive_read')
                db.execute('RELEASE archive_read')
    finally:
        if owner and db.in_transaction:
            db.execute('ROLLBACK')


def session(read):
    @wraps(read)
    def wrapped(conn, *args, **kwargs):
        sid = args[0] if args else kwargs.get('session_id', kwargs.get('sid'))
        with projection(conn, [sid]):
            return read(conn, *args, **kwargs)
    return wrapped


def by_id(read):
    @wraps(read)
    def wrapped(conn, message_id, **kwargs):
        sid = kwargs.get('session_id')
        with projection(conn, [sid] if sid else None, ids=[message_id]):
            return read(conn, message_id, **kwargs)
    return wrapped


def inbox(read):
    @wraps(read)
    def wrapped(conn, **kwargs):
        sid = kwargs.get('only_session')
        with projection(conn, [sid] if sid else None, kinds={'messages', 'message_deliveries', 'agent_runs', 'agent_events'}):
            return read(conn, **kwargs)
    return wrapped


def by_scope(read):
    @wraps(read)
    def wrapped(conn, *args, **kwargs):
        scope = args[0] if args else kwargs.get('scope_id')
        db = conn.connection.driver_connection
        if not archive.pointers(db):
            return read(conn, *args, **kwargs)
        sessions = [sid for sid, in db.execute('SELECT id FROM agent_sessions WHERE scope_id IS ?', (scope,))]
        with projection(conn, sessions, kinds={'messages', 'message_deliveries', 'agent_events'}):
            return read(conn, *args, **kwargs)
    return wrapped
