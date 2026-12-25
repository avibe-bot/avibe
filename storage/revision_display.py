"""Public display coordinates; never infer a Message version from the current head."""
from functools import cached_property
import logging

from storage import message_revisions
from storage.agent_session_rows import is_bot_session_id, is_partner_topic
from vibe.authorization import InstanceAuthorizationError, require_room_owner


FIELDS = ('revision', 'revised_at', 'withdrawn', 'seen_revision', 'revision_restored')
PRIVATE = ('revising', 'revising_until', 'frozen_from', 'attempt_fence', '_revision_replies', 'held_revision')


def may_answer(context, sid):
    if context is None:
        return True  # internal projection; events are filtered again per reader
    if is_partner_topic(sid):
        from storage.project_access_service import partner_topic_owner
        return partner_topic_owner(context)
    return context.has_role('member')


class Projection:
    """One lazy setting read per page, including when a window has three slices."""

    def __init__(self, conn, context=None):
        self.conn = conn
        self.context = context

    @cached_property
    def enabled(self):
        if self.conn is None:
            return False
        lost_write = message_revisions.rollback_guard(self.conn)
        try:
            return (self.context is None or self.context.has_role('member')) and message_revisions.enabled(self.conn)
        except Exception:
            if lost_write():
                raise
            logging.getLogger(__name__).warning('Revision display setting unavailable')
            return False

    def take(self, content: dict, sid: str, kind: str) -> dict:
        """Move only display facts out of the decoded body, including when disabled."""
        successor = content.pop('revision_successor', None) is True
        if not successor and not any(key in content for key in (*FIELDS, *PRIVATE)):
            return {}
        number = content.get('revision')
        withdrawn = content.get('withdrawn') is True
        values = {key: content.pop(key, None) for key in FIELDS}
        for key in PRIVATE:
            content.pop(key, None)
        if not (is_bot_session_id(sid) or is_partner_topic(sid)):
            return {}
        if kind == 'output':
            # Row identity survives switch and role changes; only the display
            # coordinates belong in FIELDS, which streams may strip at delivery.
            output = {'revision_successor': True} if successor else {}
            if withdrawn and self.enabled and may_answer(self.context, sid):
                output.update(withdrawn=True, revised_at=values['revised_at'])
            return output
        if kind != 'result' or type(number) is not int or number < 1 or not self.enabled or not may_answer(self.context, sid):
            return {}
        if values['revision_restored'] is not True:
            values.pop('revision_restored')
        values['withdrawn'] = withdrawn
        return values


def seen_candidates(context, sid, items):
    if not isinstance(items, list) or not 0 < len(items) <= 20 or not (is_bot_session_id(sid) or is_partner_topic(sid)):
        return []
    try:
        require_room_owner(context)
    except InstanceAuthorizationError:
        return []
    return [(item['message_id'], item['revision']) for item in items if isinstance(item, dict)
            and isinstance(item.get('message_id'), str) and 0 < len(item['message_id']) <= 256
            and type(item.get('revision')) is int and 0 < item['revision'] < 2**63]


def mark_seen(conn, sid, items):
    """Run under the mark-read writer. Future witnesses are ignored, not proof of seeing current."""
    from storage import context_visibility

    with message_revisions.optional(conn):
        if not message_revisions.enabled(conn) or not message_revisions.revision_author(conn, sid):
            return
        with context_visibility.scope(conn, sid) as mask:
            visible = ' AND visible_message(session_id,id,context_seq)' if mask else ''
            for mid, number in items:
                conn.exec_driver_sql('''UPDATE messages SET content_json=json_set(content_json,'$.seen_revision',?)
                    WHERE id=? AND session_id=? AND platform='avibe' AND type='result' AND author='agent' AND source='agent'
                    AND json_type(content_json,'$.revision')='integer' AND json_extract(content_json,'$.revision')>1
                    AND json_extract(content_json,'$.revision')>=?
                    AND coalesce(json_extract(content_json,'$.seen_revision'),0)<?''' + visible,
                    (number, mid, sid, number, number))
