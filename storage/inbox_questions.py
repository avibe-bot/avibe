"""Inbox evidence, never an answer or a grant. All probes share the caller's read snapshot."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from functools import cache

from sqlalchemy.engine import Connection

from storage import context_visibility, project_access_service
from storage.agent_session_rows import INBOX_SESSION_VISIBILITIES, session_openable_in_chat
from storage.delivery_states import DELIVERY_STATE_MATRIX
from storage.messages_service import TRANSCRIPT_TYPES
from storage.models import MESSAGE_TURN_ID_SQL
from vibe.authorization import AuthorizationContext, require_instance_role

_WINDOW = 2048
_LIMIT = 100
_PROBE = 64
_LIVE = tuple(state for state, policy in DELIVERY_STATE_MATRIX.items() if policy.ordering != 'terminal')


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
            AND {predicate} LIMIT ?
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


def _unanswered(conn, mask, q):
    # Only a bound operation can win. Refusals have NULL delivery_id;
    # retirement releases the reservation (core.message_answers.prepare).
    bound = conn.exec_driver_sql('''
        SELECT d.state, d.id FROM message_answer_operations a
        JOIN message_deliveries d ON d.id=a.delivery_id AND d.session_id=a.session_id
        WHERE a.session_id=? AND a.request_id=? AND a.delivery_id IS NOT NULL LIMIT ?
    ''', (q.session_id, q.id, _PROBE + 1)).all()
    for index, (state, delivery_id) in enumerate(bound):
        if index == _PROBE:
            return None
        if state == 'retired':
            continue
        if state == 'accepted' and not _visible_delivery(conn, mask, q.session_id, delivery_id):
            continue
        return False
    # A human submission is already in flight, even if queued before the
    # question. As in answer admission, don't count its own claimed start.
    pending = conn.exec_driver_sql(f'''
        SELECT state, turn_id, json_extract(snapshot_json,'$.author'), json_extract(snapshot_json,'$.source')
        FROM message_deliveries WHERE session_id=? AND state IN ({_placeholders(_LIVE)}) LIMIT ?
    ''', (q.session_id, *_LIVE, _PROBE + 1)).all()
    for index, (state, turn, author, source) in enumerate(pending):
        if index == _PROBE:
            return None
        if author == 'user' and source != 'harness' and not (state == 'claimed' and turn and turn == q.turn_id):
            return False
    order = _order(mask, q.session_id, q.id, q.stamp)
    for human in _humans(conn, mask, q.session_id, q.stamp):
        if human is None:
            return None
        if human[0] > order or human[1] == q.id:
            return False
    return True


def list_questions(conn: Connection, context: AuthorizationContext) -> dict:
    from storage.revision_display import FIELDS, Projection

    context = require_instance_role(context, 'member')
    revisions = Projection(conn, context)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
    items = []
    truncated = False
    with context_visibility.scope(conn) as mask:
        # LIMIT physical rows *before* checking for buttons, even in an
        # instance with no questions. Never bring model bodies into Python.
        recent = conn.exec_driver_sql(f'''
            SELECT id, session_id, type, created_at, coalesce(delivered_at,created_at) AS stamp,
                context_seq, {MESSAGE_TURN_ID_SQL} AS turn_id,
                CASE WHEN json_valid(content_json) THEN CASE WHEN json_type(content_json,'$.quick_replies')='array'
                    THEN json_extract(content_json,'$.quick_replies') END END AS labels,
                CASE WHEN json_valid(content_json) THEN coalesce(json_extract(content_json,'$.quick_reply_chosen'),
                    json_extract(content_json,'$.quick_reply_answer_kind')) END AS handled,
                CASE WHEN json_valid(content_json) THEN CASE WHEN json_type(content_json,'$.quick_replies')='array'
                    THEN json_extract(content_json, '$.revision', '$.revised_at', '$.withdrawn', '$.seen_revision') END END AS coordinates
            FROM messages INDEXED BY ix_messages_author_created WHERE author='agent' AND created_at>=?
            ORDER BY created_at DESC, rowid DESC LIMIT ?
        ''', (cutoff, _WINDOW + 1)).all()
        for index, q in enumerate(recent):
            if index == _WINDOW:
                truncated = True
                break
            if not q.session_id or q.type not in TRANSCRIPT_TYPES or q.handled is not None or not q.labels:
                continue
            chat = _chat(conn, context, q.session_id)
            if not chat or chat.visibility not in INBOX_SESSION_VISIBILITIES:
                continue
            if mask and not mask.message(q.session_id, q.id, q.context_seq):
                continue
            labels = json.loads(q.labels)
            if not isinstance(labels, list) or not labels or not all(isinstance(x, str) for x in labels):
                continue
            unanswered = _unanswered(conn, mask, q)
            if unanswered is None:
                truncated = True
            if not unanswered:
                continue
            if len(items) == _LIMIT:
                truncated = True
                break
            body = dict(zip(FIELDS, json.loads(q.coordinates)))
            items.append({
                **revisions.take(body, q.session_id, q.type),
                'message_id': q.id, 'session_id': q.session_id, 'session_title': chat.title,
                'created_at': q.created_at, 'labels': [label[:80] for label in labels[:8]],
                'certainty': {'im_tap': 'unlinked_text', 'intent': 'unknown'},
            })
    return {'ok': True, 'questions': items, 'truncated': truncated}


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
