"""Conversation visibility. Never apply this to delivery, recovery or settlement.

One read snapshot owns both the membership decisions and the selected rows.
No cache survives a read, including on a pooled connection. Indexed local
return seeks do not follow a fork's inherited context into its parent's Chat.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from functools import cache, lru_cache, wraps

from sqlalchemy import func

from storage.context_boundary import Boundary, _SEEK
from vibe.message_types import spec_for, types_with


# Only hidden Activity rows can need a proof besides the Web transcript.
# In particular, carry supersedes Harness inputs, never these two kinds
# (assistant responses and agent_initiated Turn openers).
ACTIVITY_ONLY = tuple(kind for kind in types_with('activityRole')
                      if not spec_for(kind)['transcript'] and spec_for(kind)['activityRole'] != 'none')


#: The words a Session has said in its own chat with ``vibe send``, each with the response that sent it. They are no rows of its
#: context: the number of that response is all that ties them to it.
WORDS_AND_THEIR_CALLS = (
    "SELECT n.room_message_id, c.id, c.created_at FROM main.agent_messages n CROSS JOIN main.messages c ON c.session_id = n.sender_session_id AND c.context_seq = n.call_seq "
    "WHERE n.sender_session_id = ? AND n.receiver_session_id = n.sender_session_id AND n.room_message_id IS NOT NULL AND n.call_seq IS NOT NULL")


def _moment(at):
    """To the millisecond: what an entry of a version and its row say of the same time."""
    return round(datetime.fromisoformat(at.replace('Z', '+00:00')).timestamp() if isinstance(at, str) else at, 3)


def words_of_an_edit(document, sid, ask):
    """What a version knows of these words: those that went with their call, and those whose call was edited, each with the row that
    stands for it now. ``ask``: runs a statement.

    One saved before an edit asked about them (2026-12) says nothing, and only what is certain counts there. An edited call has a row
    of the very same time in its place. One that is missing was taken out, unless a memo can have folded it: that is so for all
    before the memo and before the first response it kept, and their words stay.
    """
    edit = document.get('rewrite')
    if edit is None or 'words' in edit:
        return set(), edit['words'] if edit else {}
    removed, memo = set(edit.get('removed', ())), document['compaction']
    now = {_moment(row['created_at']): row['row_id'] for unit in document['units'] for row in unit if row['kind'] == 'response'}
    since = min((_moment(memo['created_at']), *now)) if memo else 0
    gone, words = set(), {}
    for word, call, at in ask(WORDS_AND_THEIR_CALLS, (sid,)):
        if call in removed:
            if row := now.get(_moment(at)):
                words[word] = row
            elif _moment(at) > since:
                gone.add(word)
    return gone, words


def folded_before(document):
    # Published format-1 points have no physical head. The checkpoint does
    # prove its condensed prefix, but editor positions are synthetic.
    checkpoint = document.get('compaction')
    return checkpoint['payload']['first_kept_seq'] if checkpoint and 'rewrite' not in document else 0


def has_returns(db: sqlite3.Connection) -> bool:
    # Old databases, including pre-context Delivery migration fixtures, may
    # not have context_seq. Every switch pins a root in the same commit.
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='context_roots'").fetchone()
                and db.execute("SELECT 1 FROM context_roots LIMIT 1").fetchone())


class Membership:
    """Only fixed, parameterized lookups may read private tables from a SQL callback."""

    def __init__(self, db: sqlite3.Connection, inputs=None):
        self.db = db
        self.inputs = inputs or (getattr(db, 'archive_inputs', {}) if isinstance(db, sqlite3.Connection) else {})
        self.seek = _SEEK
        if 'agent_events' in self.inputs:
            self.seek = _SEEK.replace('main.agent_events INDEXED BY ix_agent_events_session_type_context_seq', self.inputs['agent_events'])
        self.lookup = False
        self.cut = lru_cache(maxsize=512)(self._cut)
        # One parse per distinct version, even with interleaved Sessions.
        # Retain only IDs, bounded by the store budget, never bodies.
        self.saved = cache(self._saved)
        self.rewrites = {}
        self.unasked = {}
        self.left_behind = cache(self._left_behind)
        self.activity_history = {}
        self.traces = {}
        self.first_return = cache(self._first_return)

    def _one(self, sql, key):
        self.lookup = True
        try:
            return self.db.execute(sql, (key,)).fetchone()
        finally:
            self.lookup = False

    def _cut(self, sid):
        row = self._one(self.seek + 'ORDER BY context_seq DESC LIMIT 1', sid)
        return Boundary.from_row(sid, row) if row else None

    def _first_return(self, sid):
        # A later checkpoint may span abandoned branches. Its sequence
        # alone cannot prove which earlier responses belonged to it.
        return self._one(self.seek + 'ORDER BY context_seq ASC LIMIT 1', sid)[1]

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
        self.activity_history[version] = (folded_before(document), set(document.get('activity', ())))
        if 'activity_events' in document:
            self.traces[version] = set(document['activity_events'])
        if 'rewrite' in document:
            edit = document['rewrite']
            self.rewrites[version] = (set(edit['turns']), {mid: i for i, mid in enumerate(edit['order'])}, edit['positions'])
            if 'words' not in edit:  # No bodies: only what the rule reads.
                self.unasked[version] = {'rewrite': {'removed': edit.get('removed', ())}, 'compaction': document['compaction'] and {
                    'created_at': document['compaction']['created_at']}, 'units': [
                    [{key: r[key] for key in ('kind', 'row_id', 'created_at')} for r in unit] for unit in document['units']]}
        return set(document['display']), context

    def _left_behind(self, sid, version):
        self.saved(version)
        if version not in self.unasked:
            return frozenset()
        self.lookup = True
        try:
            def ask(sql, args):
                return self.db.execute(sql.replace('main.messages', self.inputs.get('messages', 'main.messages')), args)
            return words_of_an_edit(self.unasked[version], sid, ask)[0]
        finally:
            self.lookup = False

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
        if not context and isinstance(mid, str) and mid.startswith('bot-profile:'):
            return True
        display, units = self.saved(cut.version_id)
        if mid in display or (context and mid in units):
            return seq is not None or mid not in self.left_behind(sid, cut.version_id)
        # Epoch-only membership is for display inserts and promotions, not
        # earlier model entries. The latter are immutable and sequenced.
        if seq is not None:
            return False
        epoch = self._one('SELECT event_id FROM main.context_message_epochs WHERE message_id=?', mid)
        return bool(epoch and epoch[0] == cut.event_id)

    def context(self, sid, mid, seq):
        return self.message(sid, mid, seq, context=True)

    def activity(self, sid, mid, seq, kind):
        if self.context(sid, mid, seq):
            return True
        if kind not in ACTIVITY_ONLY:
            return False
        before, extra = self.activity_history[self.cut(sid).version_id]
        return mid in extra or (seq is not None and 0 < seq < before <= self.first_return(sid))

    def trace_ids(self, sid):
        cut = self.cut(sid)
        self.saved(cut.version_id)
        return self.traces.get(cut.version_id)

    def activity_trace(self, sid, eid, mid, seq):
        # Old bodies can prove ownership only. New bodies must also prove
        # the trace existed at save, unless its owner is in the live suffix.
        ids = self.trace_ids(sid)
        if mid is None:
            # A legacy IM boundary may have neither a Turn nor a response.
            # Only an explicit snapshot proves it; an edit invalidates that
            # proof because no owner can show the trace survived the change.
            return ids is not None and eid in ids and not self.rewrite(sid)
        if ids is None or eid in ids or self.suffix(sid, seq):
            return True
        if seq is not None:
            return False
        epoch = self._one('SELECT event_id FROM main.context_message_epochs WHERE message_id=?', mid)
        return bool(epoch and epoch[0] == self.cut(sid).event_id)

    def returned(self, sid):
        return self.cut(sid) is not None

    def suffix(self, sid, seq):
        cut = self.cut(sid)
        return not cut or (seq or 0) > cut.seq

    def close(self):
        self.saved.cache_clear()
        self.left_behind.cache_clear()
        self.first_return.cache_clear()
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
        db.create_function('visible_activity', 4, mask.activity)
        db.create_function('activity_trace', 4, mask.activity_trace)
        try:
            yield mask
        finally:
            db.create_function('activity_trace', 4, None)
            db.create_function('visible_activity', 4, None)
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


def visible_activity(mask, table):
    return (func.visible_activity(table.c.session_id, table.c.id, table.c.context_seq, table.c.type),) if mask else ()


def visible(mask, table, *, context=False):
    check = func.visible_context if context else func.visible_message
    return (check(table.c.session_id, table.c.id, table.c.context_seq),) if mask else ()
