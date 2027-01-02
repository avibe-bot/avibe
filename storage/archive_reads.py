"""Scoped cold sources for trusted storage reads, below the normal visibility filters."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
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
    checked = False
    for mid in ids:
        row = cold.execute('SELECT session_id FROM archived_message_loc WHERE message_id=?', (mid,)).fetchone()
        if not row or row[0] not in live:
            # A missing locator is a clean miss only if every authorized
            # manifest accounts for exactly the number of indexed messages.
            # A deficit is damage, never evidence that the message vanished.
            if not checked:
                for sid, pointer in live.items():
                    if sid not in owners:
                        with affected([sid]):
                            archive.manifest_for(cold, sid, pointer)
                checked = True
            continue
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
    kind = {'msg_native': 'messages', 'delivery_dedupe': 'message_deliveries', 'delivery_id': 'message_deliveries'}[namespace]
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
                               for row in rows if (namespace, key) in archive.lookup_keys(kind, row)]
                    archive._require(len(matches) == 1)
                    row = matches[0]
                    if not db.execute(f'SELECT 1 FROM main.{kind} WHERE id=?', (row['id'],)).fetchone():
                        return row
            # A valid schema alone is not proof we searched the right generation.
            for sid, pointer in required.items():
                with affected([sid]):
                    archive.manifest_for(cold, sid, pointer)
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
def projection(conn, sessions=None, *, ids=None, kinds=KINDS, pattern=None):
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
            if not query_only:
                db.execute('PRAGMA query_only=ON')
            try:
                yield
            finally:
                if not query_only:
                    db.execute('PRAGMA query_only=OFF')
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


def summary(failed):
    if failed:
        return dict(code=archive.ArchiveUnavailable.code, affected_session_ids=sorted(failed),
                    recovery_action=archive.ArchiveUnavailable.recovery_action)
    return None


def report(result, failed):
    if failed:
        result['archive_unavailable'] = summary(failed)
    return result


@contextmanager
def list_projection(conn, owners, failed, *, kinds, pattern=None):
    """Isolate only failed owners. Never catch an exception from the caller.

    A bad last frame rolls back its entire staging savepoint. Don't show a
    prefix of that chat. Retry with the remaining authorized owners only.
    """
    pending = set(owners) - failed
    with ExitStack() as stack:
        while pending:
            try:
                stack.enter_context(projection(conn, pending, kinds=kinds, pattern=pattern))
                break
            except archive.ArchiveUnavailable as exc:
                excluded = pending.intersection(exc.affected_session_ids)
                if not excluded:
                    raise
                failed.update(excluded)
                pending -= excluded
        yield pending


@contextmanager
def eligible(conn, statement, *, kinds, failed, pattern=None):
    """Only an owner selected by the caller's own access predicates can raise."""
    with snapshot(conn) as db:
        if db is None or not (live := archive.pointers(db)):
            yield False
            return
        owners = set(conn.execute(statement).scalars()).intersection(live)
        with list_projection(conn, owners, failed, kinds=kinds, pattern=pattern) as available:
            yield bool(available)


def _upper_bounds(db, live, failed):
    bounds = []
    try:
        with archive.reader(archive.archive_path(registry(db))) as cold:
            for sid, pointer in live.items():
                try:
                    with affected([sid]):
                        _, meta = archive.manifest_for(cold, sid, pointer)
                        high = max((row[3] for row in meta if row[0] == 'messages'), default=None)
                        if high:
                            bounds.append((high, sid))
                except archive.ArchiveUnavailable:
                    failed.add(sid)
    except archive.ArchiveUnavailable:
        failed.update(live)
        return []
    return sorted(bounds, reverse=True)


@contextmanager
def inbox_page(conn, owners, ranking, size, target, failed):
    """Use the exact hot ranking and authenticated clock bounds to prune.

    Only messages can affect the ranking. Load potential winners in bounded
    windows, stopping once even the next upper bound loses to the lookahead.
    Hidden types, cursor and platform can make a bound loose; never use it as
    a replacement for the real rank. Expand other kinds only for winners.
    """
    kinds = {'messages', 'message_deliveries', 'agent_runs', 'agent_events', 'message_revisions'}
    with snapshot(conn) as db, ExitStack() as stack:
        if db is None or not (live := archive.pointers(db, [target] if target else None)):
            yield
            return
        allowed = set(conn.execute(owners).scalars()).intersection(live)
        if target or not allowed:
            with projection(conn, allowed, kinds=kinds):
                yield
            return
        bounds = _upper_bounds(db, {sid: live[sid] for sid in allowed}, failed)
        winners = conn.execute(ranking).all()
        for start in range(0, len(bounds), size):
            cutoff = (winners[-1].last_activity_at, winners[-1].session_id) if len(winners) == size else None
            batch = [sid for high, sid in bounds[start:start + size] if not cutoff or (high, sid) >= cutoff]
            if not batch:
                break
            stack.enter_context(list_projection(conn, batch, failed, kinds={'messages'}))
            winners = conn.execute(ranking).all()
        page = {row.session_id for row in winners}.intersection(allowed)
        with list_projection(conn, page, failed, kinds=kinds):
            yield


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
