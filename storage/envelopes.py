"""Open envelopes are explicit state, not an inference from conversation history."""
from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timezone
from functools import cache
import json
from typing import Iterable

from sqlalchemy.engine import Connection

from core.bots import bot_handle_for_session_id
from storage import context_visibility, inbox_questions, project_access_service, session_digest
from storage.agent_session_rows import reserve_write_lock, session_is_runtime_owned
from storage.db import try_read_index
from storage.envelope_tap_index import TAP_INDEX, TAP_KEY, TAP_PREDICATE, TAP_STAMP
from storage.messages_service import TRANSCRIPT_TYPES, canonical_message_timestamp
from vibe.authorization import AuthorizationContext, require_instance_role

_LIMIT = 100
_PROBE = 64
_OPEN = 'closed_at IS NULL'


def _resolvers(conn, context, mask):
    edge = inbox_questions.dispatch_edge(conn, mask)

    @cache
    def chat(sid):
        return inbox_questions._chat(conn, context, sid)

    @cache
    def lane(sid):
        bot = bot_handle_for_session_id(sid)
        handle, parent, title = bot, None, None
        seen, run_id = {sid}, None
        for depth in range(16):
            if handle:
                break
            link = edge(sid, run_id)
            if not link:
                break
            sid, run_id = link
            if not sid or sid in seen or not chat(sid):
                break
            seen.add(sid)
            if depth == 0:
                parent, title = sid, chat(sid).title
            handle = bot_handle_for_session_id(sid)
        return dict(bot_handle=bot, lane_bot_handle=handle, dispatched_by_session_id=parent, dispatched_by_title=title)

    return chat, lane


def lanes_for_sessions(conn: Connection, session_ids: Iterable[str], *, context: AuthorizationContext,
                       _snapshot=None) -> dict:
    context = require_instance_role(context, 'member')
    # Reuse the caller's visibility scope rather than replacing SQLite's
    # membership functions in the middle of an envelope read.
    with (_snapshot or context_visibility.scope(conn)) as mask:
        if not session_digest.enabled(conn):
            return {}
        chat, lane = _resolvers(conn, context, mask)
        return {sid: lane(sid) for sid in session_ids if chat(sid)}


def _answered_at(conn, mask, sid, mid):
    # A refusal has no delivery. A retired reservation no longer owns the answer.
    # The operation and the tap may describe the same input; prefer the latest fact.
    stamps = []
    for delivery, state, stamp in conn.exec_driver_sql('''
        SELECT d.id, d.state, d.submitted_at FROM message_answer_operations a
        JOIN message_deliveries d ON d.id=a.delivery_id AND d.session_id=a.session_id
        WHERE a.session_id=? AND a.request_id=? AND a.delivery_id IS NOT NULL LIMIT ?
    ''', (sid, mid, _PROBE)):
        if state != 'retired' and (state != 'accepted' or inbox_questions._visible_delivery(conn, mask, sid, delivery)):
            stamps.append(stamp)
    # Pre-upgrade CLI reads may lack the partial index. Never substitute a history scan.
    with try_read_index(TAP_INDEX):
        for tap, seq, stamp, source, kind in conn.exec_driver_sql(f'''
            SELECT id, context_seq, {TAP_STAMP}, source, type
            FROM messages INDEXED BY {TAP_INDEX}
            WHERE {TAP_PREDICATE} AND {TAP_KEY}=? AND session_id=?
            ORDER BY {TAP_STAMP} DESC LIMIT ?
        ''', (mid, sid, _PROBE)).all():
            if kind in TRANSCRIPT_TYPES and source != 'harness' and (not mask or mask.message(sid, tap, seq)):
                stamps.append(stamp)
                break
    # Deliveries may have second precision while Messages carry microseconds.
    return max(filter(None, map(canonical_message_timestamp, stamps)), default=None)


def visible_target(mask, sid, mid, author, kind, seq):
    return author == 'agent' and kind in TRANSCRIPT_TYPES and (not mask or mask.message(sid, mid, seq))


def is_open(conn: Connection, sid: str, mid: str) -> bool:
    """For answer admission after verifying the target's chat and branch visibility."""
    return bool(conn.exec_driver_sql(
        f'SELECT 1 FROM session_envelopes WHERE message_id=? AND session_id=? AND {_OPEN}', (mid, sid),
    ).first())


def _rows(conn, mask, chat, limit, sid=None):
    from core.message_answers import revision
    where, args = ('', ()) if sid is None else ('AND session_id=?', (sid,))
    # Limit physical open candidates too, even if a caller cannot read any of them.
    window = 2048 if sid is None else 256
    candidates = conn.exec_driver_sql(f'''
        SELECT message_id, session_id, subject, expects, when_, created_at FROM session_envelopes
        WHERE {_OPEN} {where} ORDER BY created_at DESC, message_id DESC LIMIT ?
    ''', (*args, window + 1)).all()
    rows = []
    for index, q in enumerate(candidates):
        if index == window:
            return rows, True
        sid, mid = q.session_id, q.message_id
        session = chat(sid)
        if not session:
            continue
        message = conn.exec_driver_sql('''
            SELECT author, type, context_seq,
                CASE WHEN json_valid(content_json) THEN CASE WHEN json_type(content_json,'$.quick_replies')='array'
                    THEN json_extract(content_json,'$.quick_replies') END END AS labels,
                CASE WHEN json_valid(content_json) THEN json_extract(content_json,'$.quick_reply_chosen') END AS chosen
            FROM messages WHERE id=? AND session_id=?
        ''', (mid, sid)).first()
        if not message or not visible_target(mask, sid, mid, message.author, message.type, message.context_seq):
            continue
        if len(rows) == limit:
            return rows, True
        options = json.loads(message.labels or '[]')
        if not all(isinstance(label, str) for label in options):
            options = []
        rows.append(dict(
            message_id=mid, session_id=sid, session_title=session.title,
            subject=q.subject, expects=q.expects, when=q.when_, created_at=q.created_at,
            answered_at=_answered_at(conn, mask, sid, mid), revision=revision(options),
            buttons=[label[:80] for label in options[:8]],
            chosen=message.chosen[:80] if isinstance(message.chosen, str) and message.chosen else None,
        ))
    return rows, False


def open_rows(conn: Connection, context: AuthorizationContext, limit: int = _LIMIT) -> dict:
    return open_for_sessions(conn, None, context=context, limit=limit)


def open_for_sessions(conn: Connection, session_ids: Iterable[str] | None, *, context: AuthorizationContext | None = None,
                      limit: int = _LIMIT) -> dict:
    """Named Sessions get independent pages; None selects one global inbox page.

    Keep both on the same visibility snapshot through lane projection. HTTP callers
    must pass the reader; internal readers may use invocation authority.
    """
    context = require_instance_role(context, 'member')
    limit = max(0, min(limit, _LIMIT))
    with context_visibility.scope(conn) as mask:
        if not session_digest.enabled(conn):
            return {'enabled': False, 'rows': []} if session_ids is None else {}
        chat, _ = _resolvers(conn, context, mask)
        ids = [None] if session_ids is None else dict.fromkeys(sid for sid in session_ids if sid)
        pages = {sid: _rows(conn, mask, chat, limit, sid) for sid in ids}
        represented = {row['session_id'] for rows, _ in pages.values() for row in rows}
        lanes = lanes_for_sessions(conn, represented, context=context, _snapshot=nullcontext(mask))
        for rows, _ in pages.values():
            for row in rows:
                row.update(lanes[row['session_id']])
        if session_ids is None:
            rows, truncated = pages[None]
            return {'enabled': True, 'rows': rows, 'truncated': truncated}
        return {sid: rows for sid, (rows, _) in pages.items()}


def change(conn: Connection, context: AuthorizationContext, mid: str, *, reopen: bool, check_target) -> str:
    """Recheck the same permission as sending under the same writer lock as the change."""
    context = require_instance_role(context, 'member')
    reserve_write_lock(conn)
    with context_visibility.scope(conn) as mask:
        if not session_digest.enabled(conn):
            return 'not_found'
        row = conn.exec_driver_sql('''
            SELECT e.session_id, e.closed_by, e.subject_key, m.author, m.type, m.context_seq
            FROM session_envelopes e JOIN messages m ON m.id=e.message_id AND m.session_id=e.session_id
            WHERE e.message_id=?
        ''', (mid,)).first()
        if not row:
            return 'not_found'
        sid = row.session_id
        chat = inbox_questions._chat(conn, context, sid)
        if (not chat or session_is_runtime_owned(session_id=sid, visibility=chat.visibility)
                or not visible_target(mask, sid, mid, row.author, row.type, row.context_seq)
                or not project_access_service.can_chat_session(conn, context, sid, bot_conversation=True)):
            return 'not_found'
        check_target(conn, sid)
        if reopen:
            if row.closed_by != 'owner' or conn.exec_driver_sql(
                f'SELECT 1 FROM session_envelopes WHERE session_id=? AND {_OPEN} AND subject_key=? LIMIT 1',
                (sid, row.subject_key),
            ).first():
                return 'author_closed'
            conn.exec_driver_sql('''
                UPDATE session_envelopes SET closed_at=NULL, closed_by=NULL, closed_by_message_id=NULL WHERE message_id=?
            ''', (mid,))
        else:
            now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
            conn.exec_driver_sql(f'''
                UPDATE session_envelopes SET closed_at=?, closed_by='owner' WHERE message_id=? AND {_OPEN}
            ''', (now, mid))
        return 'ok'
