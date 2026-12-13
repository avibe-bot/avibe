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
from functools import lru_cache, wraps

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
        self.saved = lru_cache(maxsize=8)(self._saved)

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
        return set(document['display'])

    def message(self, sid, mid, seq):
        cut = self.cut(sid)
        if not cut or (seq or 0) > cut.seq:
            return True
        epoch = self._one('SELECT event_id FROM main.context_message_epochs WHERE message_id=?', mid)
        return cut.includes(mid, seq, epoch[0] if epoch else None, self.saved(cut.version_id))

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
        db.create_function('visible_message', 3, mask.message)
        try:
            yield mask
        finally:
            db.create_function('visible_message', 3, None)
            mask.close()
    finally:
        if begin:
            db.execute('ROLLBACK')


def masked(read):
    @wraps(read)
    def wrapped(conn, *args, **kwargs):
        with scope(conn, kwargs.get('session_id') or kwargs.get('only_session')) as mask:
            return read(conn, *args, **kwargs, _mask=mask)
    return wrapped


def visible(mask, table):
    return (func.visible_message(table.c.session_id, table.c.id, table.c.context_seq),) if mask else ()
