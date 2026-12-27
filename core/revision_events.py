"""Revision display effects. The transaction keeps IDs, never a stale copy of words."""
from __future__ import annotations

import logging

from core import inbox_events
from storage import context_visibility, messages_service
from storage.message_revisions import author_session


log = logging.getLogger(__name__)
PENDING = 'revision_message_changes'


def defer(conn, sid, mid, *, revision=None, new=False, preview=True, consumed_unread=False, unread=False, words=False):
    """Only an explicit post-commit transaction scope may collect effects."""
    changes = conn.info.get(PENDING)
    if changes is not None:
        changes[sid, mid] = dict(revision=revision, new=new, preview=preview, consumed_unread=consumed_unread, unread=unread, words=words)


def _emit(topic, data):
    try:
        if inbox_events.is_controller_process():
            inbox_events.bus.publish(topic, data)
        else:
            from vibe.sse_broker import broker
            broker.publish(topic, data)
    except Exception:
        log.warning('Revision notification unavailable: %s', topic)


def _became_unread(engine, sid, mid, still, scope):
    if still:
        from core.web_push_notifications import ring_again

        _emit('inbox.unread.changed', {'session_id': sid, 'scope_id': scope, 'delta': 1})
        ring_again(engine, sid, mid)


def publish(engine, sid, mid, *, revision=None, new=False, preview=True, consumed_unread=False, unread=False, words=False):
    """Re-read after commit; a rolled-back savepoint/deleted source must not announce a change."""
    try:
        with engine.connect() as conn, context_visibility.scope(conn, sid) as mask:
            if not author_session(conn, sid):
                return
            record = conn.exec_driver_sql('''SELECT * FROM messages WHERE id=? AND session_id=? AND platform='avibe'
                AND author='agent' AND type=?''', (mid, sid, 'output' if new else 'result')).mappings().first()
            if not record or (mask and not mask.message(sid, mid, record['context_seq'])):
                return
            content = messages_service._parse_json_dict(record['content_json'])
            if revision is not None and content.get('revision') != revision:
                # A later change tells of the words. That this one made it unread nobody else tells.
                _became_unread(engine, sid, mid, unread and not record['read_at'], record['scope_id'])
                return
            row = messages_service.get_message(conn, mid, session_id=sid)
            if not row or row['metadata'].get('delivery_suppressed'):
                return
            card = messages_service.get_inbox_session(conn, sid) if preview else None
        _emit('message.new' if new else 'message.updated', row)
        if card:
            _emit('inbox.session.updated', card)
        if consumed_unread and record['read_at'] and content.get('withdrawn'):
            _emit('inbox.unread.changed', {'session_id': sid, 'scope_id': record['scope_id'], 'delta': -1})
        if unread and not record['read_at']:
            _became_unread(engine, sid, mid, True, record['scope_id'])
        elif words and not record['read_at']:
            from core.web_push_notifications import new_words

            new_words(engine, sid, mid)
    except Exception as exc:
        log.warning('Could not publish committed revision: %s', type(exc).__name__)
