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
def snapshot(conn):
    """Pin hot probes, access checks and projection together, never a subsequent write."""
    # Query builders also accept statement-only executors. Leave them and
    # pre-cut hot-only reads in their original transaction mode.
    if not isinstance(conn, Connection) or not archive.participates(conn.connection.driver_connection):
        yield None
        return
    db = conn.connection.driver_connection
    owner = not db.in_transaction
    if owner:
        db.execute('BEGIN')
    try:
        yield db
    finally:
        if owner and db.in_transaction:
            db.execute('ROLLBACK')


def native_row(db, namespace, key, *, target=None):
    """A hit is a hint, not a receipt. Never project a whole scope for dedup.

    This is a cross-chat probe after a hot miss. Loss of the sibling must
    not disable unrelated hot admissions. A known cold target, or a live
    pointer matching the probe, instead requires successful verification.
    """
    if db is None or not db.execute("SELECT 1 FROM main.state_meta WHERE key GLOB 'archive.live:*' LIMIT 1").fetchone():
        return None
    kind = {'msg_native': 'messages', 'delivery_dedupe': 'message_deliveries'}[namespace]
    required = archive.pointers(db, [target])
    try:
        with archive.reader(archive.archive_path(registry(db))) as cold:
            hits = cold.execute('SELECT session_id,kind,chunk_idx FROM archived_key_loc WHERE namespace=? AND key=?',
                                (namespace, key))
            for sid, table, index in hits:
                pointer = archive.pointers(db, [sid]).get(sid)
                if pointer is None:
                    continue
                with affected([sid]):
                    archive._require(table == kind)
                    def select(k, i, *_):
                        return k == kind and i == index

                    matches = [row for _, rows, _ in archive.chunks(cold, sid, pointer, select_chunk=select)
                               for row in rows if archive.lookup_key(kind, row) == (namespace, key)]
                    archive._require(len(matches) == 1)
                    row = matches[0]
                    if not db.execute(f'SELECT 1 FROM main.{kind} WHERE id=?', (row['id'],)).fetchone():
                        return row
    except archive.ArchiveUnavailable as exc:
        if exc.session_id:
            raise
        if required:
            raise archive.ArchiveUnavailable(sessions=required) from exc
    return None


class _Projection(Rows):
    """Extend the parent's TEMP tables inside a savepoint, without replacing views.

    SQLite rolls the added rows and tables back on exit. Keep the corresponding
    Python metadata local too. A pruned search covers frames, not whole kinds.
    """
    def __init__(self, db, parent):
        super().__init__(db)
        self.complete = set()
        self.partial = set()
        if parent is not None:
            self.prefix = parent.prefix
            self.columns.update(parent.columns)
            self.keys.update(parent.keys)
            self.views.update(parent.views)
            self.complete.update(parent.complete)
            self.partial.update(parent.partial)

    def extend(self, cold, live, kinds, pattern):
        selected = hits = None
        if pattern:
            from storage.message_search_words import matching_frames
            selected = matching_frames(self.db, cold, pattern, escaped=True)
            if selected is not None:
                hits = {sid for sid, _ in selected}

        def include(sid, kind, idx, low, high):
            if kind not in kinds or (sid, kind) in self.complete or (sid, kind, idx) in self.partial:
                return False
            if selected is not None:
                if sid not in hits or (kind == 'messages' and (sid, idx) not in selected):
                    return False
                self.partial.add((sid, kind, idx))
            return True

        self.load(cold, live, select=include)
        if selected is None:
            self.complete.update((sid, kind) for sid in live for kind in kinds)
        for kind in self.columns:
            if kind not in self.views:
                self.db.execute(f'CREATE TEMP VIEW {kind} AS SELECT * FROM {self.union(kind)}')


@contextmanager
def projection(conn, sessions=None, *, ids=None, kinds=KINDS, pattern=None, readable=None):
    """Pin pointer, rows, and visibility. Roll back TEMP DDL before pool reuse."""
    with snapshot(conn) as db:
        if db is None:
            yield
            return
        active = conn.info.get('archive_projection')
        if ids is not None:
            ids = set(_locations(db, ids))
            if not ids:
                yield
                return
        live = archive.pointers(db, sessions)
        if live and readable is not None:
            allowed = readable(set(live))
            live = {sid: p for sid, p in live.items() if sid in allowed}
        if active is not None and sessions is not None:
            live = {sid: p for sid, p in live.items() if any((sid, k) not in active.complete for k in kinds)}
        if not live:
            yield
            return
        query_only = db.execute('PRAGMA query_only').fetchone()[0]
        db.execute('SAVEPOINT archive_read')
        try:
            rows = _Projection(db, active)
            with affected(live), archive.reader(archive.archive_path(registry(db))) as cold:
                if ids is not None and sessions is None:
                    owners = _owners(cold, ids, live)
                    live = {sid: value for sid, value in live.items() if sid in owners}
                if query_only:
                    db.execute('PRAGMA query_only=OFF')
                try:
                    rows.extend(cold, live, kinds, pattern)
                finally:
                    if query_only:
                        db.execute('PRAGMA query_only=ON')
            conn.info['archive_projection'] = rows
            previous = getattr(db, 'archive_inputs', {})
            if hasattr(db, '__dict__'):
                db.archive_inputs = {**previous, **{kind: 'temp.' + name for kind, name in rows.views.items()}}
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


@contextmanager
def eligible(conn, statement, *, kinds, pattern=None):
    """Only an owner selected by the caller's own access predicates can raise."""
    with snapshot(conn) as db:
        if db is None or not (live := archive.pointers(db)):
            yield False
            return
        owners = set(conn.execute(statement).scalars()).intersection(live)
        with projection(conn, owners, kinds=kinds, pattern=pattern):
            yield bool(owners)


def by_scope(read):
    @wraps(read)
    def wrapped(conn, *args, **kwargs):
        scope = args[0] if args else kwargs.get('scope_id')
        with snapshot(conn) as db:
            if db is None or not archive.pointers(db):
                return read(conn, *args, **kwargs)
            sessions = [sid for sid, in db.execute('SELECT id FROM agent_sessions WHERE scope_id IS ?', (scope,))]
            with projection(conn, sessions, kinds={'messages', 'message_deliveries', 'agent_events'}):
                return read(conn, *args, **kwargs)
    return wrapped
