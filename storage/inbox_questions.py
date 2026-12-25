"""Inbox evidence, never an answer or a grant. All probes share the caller's read snapshot."""
from __future__ import annotations

from functools import cache

from sqlalchemy.engine import Connection

from storage import project_access_service
from storage.agent_session_rows import INBOX_SESSION_VISIBILITIES, session_openable_in_chat
from storage.messages_service import TRANSCRIPT_TYPES
from storage.rooms import TOPIC_INPUT
from vibe.authorization import AuthorizationContext

_PROBE = 64


def _placeholders(values):
    return ','.join('?' for _ in values)


def _chat(conn, context, sid):
    row = conn.exec_driver_sql('''
        SELECT s.title, s.visibility, p.scope_type FROM agent_sessions s LEFT JOIN scopes p ON p.id=s.scope_id
        WHERE s.id=? AND s.status!='archived'
    ''', (sid,)).first()
    if not row or not session_openable_in_chat(session_id=sid, scope_native_type=row.scope_type):
        return None
    if project_access_service.get_effective_session_role(conn, context, sid, bot_conversation=True):
        return row
    return None


def _order(mask, sid, mid, stamp):
    return (mask.transcript_order(sid, mid, stamp) if mask else stamp, mid)


def _humans(conn, mask, sid, since=''):
    # Two index ranges implement coalesce(delivered_at,created_at) without
    # scanning the Session. A rewrite can also reorder the saved prefix.
    if mask and mask.rewrite(sid):
        since = ''
    for predicate in ('delivered_at >= ?', 'delivered_at IS NULL AND created_at >= ?'):
        rows = conn.exec_driver_sql(f'''
            SELECT id, context_seq, coalesce(delivered_at,created_at), source,
                   CASE WHEN json_valid(metadata_json) THEN json_extract(metadata_json,'$.quick_reply_for') END
            FROM messages INDEXED BY ix_who_messages_legacy
            WHERE author='user' AND session_id=? AND type IN ({_placeholders(TRANSCRIPT_TYPES)})
            AND {predicate} AND id NOT LIKE '{TOPIC_INPUT}%' LIMIT ?
        ''', (sid, *TRANSCRIPT_TYPES, since, _PROBE + 1)).all()
        for index, (mid, seq, stamp, source, link) in enumerate(rows):
            if index == _PROBE:
                yield None  # Unable to prove absence on this branch.
                return
            if source != 'harness' and (not mask or mask.message(sid, mid, seq)):
                yield _order(mask, sid, mid, stamp), link


def _visible_delivery(conn, mask, sid, delivery_id):
    # Same ownership proof as context_recall: the Turn survived any edit and
    # the accepted Message belongs to the current conversation branch.
    if not mask or not mask.returned(sid):
        return True
    row = conn.exec_driver_sql('''
        SELECT d.turn_id, m.id, m.context_seq FROM message_deliveries d
        JOIN messages m ON m.id=d.message_id AND m.session_id=d.session_id
        WHERE d.id=? AND d.session_id=?
    ''', (delivery_id, sid)).first()
    return bool(row and mask.intact_turn(sid, row.turn_id) and mask.context(sid, row.id, row.context_seq))


def dispatch_edge(conn: Connection, mask):
    """Resolve the creation or named Run parent in this snapshot. Check each chat separately."""
    @cache
    def edge(sid, run_id):
        if run_id:
            row = conn.exec_driver_sql('''
                SELECT session_id, source_kind, source_actor, parent_run_id, delivery_id FROM agent_runs WHERE id=?
            ''', (run_id,)).first()
            if not row or row.session_id != sid or not _visible_delivery(conn, mask, sid, row.delivery_id):
                return None
            return (row.source_actor, row.parent_run_id) if row.source_kind == 'agent' else ()
        # Same creation parent as the sessions recall view; never search
        # unbounded history or guess from the latest sender on a reused chat.
        rows = conn.exec_driver_sql('''
            SELECT session_policy, source_actor, parent_run_id, delivery_id FROM agent_runs
            INDEXED BY ix_agent_runs_session_parent_lookup WHERE source_kind='agent' AND session_id=?
            ORDER BY created_at,id LIMIT ?
        ''', (sid, _PROBE + 1)).all()
        for index, (policy, actor, parent, delivery_id) in enumerate(rows):
            if index == _PROBE:
                return None
            if policy in ('none', 'create', 'fork') and _visible_delivery(conn, mask, sid, delivery_id):
                return actor, parent
        return ()

    return edge


def vault_destination(conn: Connection, context: AuthorizationContext, mask):
    """Return a per-list resolver. Never use a callback address as ancestry."""
    edge = dispatch_edge(conn, mask)

    @cache
    def chat(sid):
        return _chat(conn, context, sid)

    @cache
    def human(sid):
        return next(_humans(conn, mask, sid), False)

    @cache
    def resolve(sid, run_id):
        seen = set()
        nearest = None
        for _ in range(16):
            if not sid or sid in seen or not chat(sid):
                return None
            if seen and not nearest and chat(sid).visibility in INBOX_SESSION_VISIBILITIES:
                spoke = human(sid)
                if spoke is None:
                    return None
                if spoke:
                    nearest = sid
            seen.add(sid)
            parent = edge(sid, run_id)
            if parent is None:
                return None
            if not parent:
                return nearest
            sid, run_id = parent
        return None

    return resolve
