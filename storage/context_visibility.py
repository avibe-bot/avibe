"""Conversation visibility. Never apply this to delivery, recovery or settlement.

One read snapshot owns both the membership decisions and the selected rows.
No cache survives a read, including on a pooled connection. The only history
read is the indexed newest *local* return; a fork shows its own local rows.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from functools import cache, lru_cache, wraps

from sqlalchemy import func

from storage.context_boundary import Boundary, _SEEK


def has_returns(db: sqlite3.Connection) -> bool:
    # Old databases, including pre-context Delivery migration fixtures, may
    # not have context_seq. Every switch pins a root in the same commit.
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='context_roots'").fetchone()
                and db.execute("SELECT 1 FROM context_roots LIMIT 1").fetchone())


class Membership:
    """Only fixed, parameterized lookups may read private tables from a SQL callback."""

    def __init__(self, db: sqlite3.Connection):
        self.db = db
        self.lookup = False
        self.cut = lru_cache(maxsize=512)(self._cut)
        # One parse per distinct version, even with interleaved Sessions.
        # Retain only IDs, bounded by the store budget, never bodies.
        self.saved = cache(self._saved)
        self.rewrites = {}

    def _one(self, sql, key):
        self.lookup = True
        try:
            return self.db.execute(sql, (key,)).fetchone()
        finally:
            self.lookup = False

    def _cut(self, sid):
        row = self._one(_SEEK + 'ORDER BY context_seq DESC LIMIT 1', sid)
        return Boundary.from_row(sid, row) if row else None

    def _saved(self, version):
        row = self._one('SELECT body FROM main.context_versions WHERE id=?', version)
        if not row or hashlib.sha256(row[0]).hexdigest() != version:
            raise ValueError('Invalid context version')
        document = json.loads(row[0])
        if document['format'] != 1:
            raise ValueError('Invalid context version')
        # A context input (e.g. agent_initiated) can own a Turn without
        # being a Web transcript row. Keep both proofs, never infer one
        # from untrusted metadata or from sequence ranges before the cut.
        units = (*document['units'], document.get('memo_inputs', ()))
        context = {r['row_id'] for unit in units for r in unit if r['kind'] in ('input', 'response')}
        if 'rewrite' in document:
            edit = document['rewrite']
            self.rewrites[version] = (set(edit['turns']), {mid: i for i, mid in enumerate(edit['order'])}, edit['positions'])
        return set(document['display']), context

    def rewrite(self, sid):
        cut = self.cut(sid)
        if cut:
            self.saved(cut.version_id)
            return self.rewrites.get(cut.version_id)

    def intact_turn(self, sid, turn):
        edit = self.rewrite(sid)
        return not edit or turn not in edit[0]

    def position(self, sid, mid, seq):
        edit = self.rewrite(sid)
        return edit[2].get(mid, seq) if edit else seq

    def transcript_order(self, sid, mid, stamp):
        edit = self.rewrite(sid)
        if not edit:
            return stamp
        rank = edit[1].get(mid)
        return f'0{rank:016d}' if rank is not None else '1' + stamp

    def message(self, sid, mid, seq, *, context=False):
        cut = self.cut(sid)
        if not cut or (seq or 0) > cut.seq:
            return True
        display, units = self.saved(cut.version_id)
        if mid in display or (context and mid in units):
            return True
        # Epoch-only membership is for display inserts and promotions, not
        # earlier model entries. The latter are immutable and sequenced.
        if seq is not None:
            return False
        epoch = self._one('SELECT event_id FROM main.context_message_epochs WHERE message_id=?', mid)
        return bool(epoch and epoch[0] == cut.event_id)

    def context(self, sid, mid, seq):
        return self.message(sid, mid, seq, context=True)

    def returned(self, sid):
        return self.cut(sid) is not None

    def suffix(self, sid, seq):
        cut = self.cut(sid)
        return not cut or (seq or 0) > cut.seq

    def close(self):
        self.saved.cache_clear()
        self.cut.cache_clear()
        self.db = None


@contextmanager
def scope(conn, sid=None):
    """Pin multi-query windows even under sqlite3's legacy SELECT transaction mode."""
    db = conn.connection.driver_connection
    begin = not db.in_transaction
    if begin:
        db.execute('BEGIN')
    try:
        if not has_returns(db):
            yield None
            return
        mask = Membership(db)
        if sid is not None and not mask.cut(sid):
            mask.close()
            yield None
            return
        db.create_function('intact_turn', 2, mask.intact_turn)
        db.create_function('transcript_order', 3, mask.transcript_order)
        db.create_function('visible_message', 3, mask.message)
        db.create_function('visible_context', 3, mask.context)
        try:
            yield mask
        finally:
            db.create_function('transcript_order', 3, None)
            db.create_function('intact_turn', 2, None)
            db.create_function('visible_context', 3, None)
            db.create_function('visible_message', 3, None)
            mask.close()
    finally:
        if begin:
            db.execute('ROLLBACK')


def masked(read):
    @wraps(read)
    def wrapped(conn, *args, **kwargs):
        sid = args[0] if args else kwargs.get('session_id') or kwargs.get('only_session')
        with scope(conn, sid) as mask:
            return read(conn, *args, **kwargs, _mask=mask)
    return wrapped


def visible(mask, table, *, context=False):
    check = func.visible_context if context else func.visible_message
    return (check(table.c.session_id, table.c.id, table.c.context_seq),) if mask else ()
