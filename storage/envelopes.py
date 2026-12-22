"""Open envelopes are explicit state, not an inference from conversation history."""
from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timezone
from functools import cache
import json
from typing import Iterable

from sqlalchemy.engine import Connection

from core.bots import bot_handle_for_session_id
from storage import context_visibility, inbox_questions, session_digest
from storage.db import try_read_index
from storage.messages_service import TRANSCRIPT_TYPES
from vibe.authorization import AuthorizationContext, InstanceAuthorizationError, require_instance_role, require_room_owner

_LIMIT = 100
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


def record_answer(conn: Connection, sid: str, mid: str) -> None:
    """Record admission under the Delivery writer lock. This never closes a row."""
    if not session_digest.enabled(conn):
        return
    stamp = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
    conn.exec_driver_sql(f'''
        UPDATE session_envelopes SET answered_at=?
        WHERE message_id=? AND session_id=? AND {_OPEN} AND (answered_at IS NULL OR answered_at<?)
    ''', (stamp, mid, sid, stamp))


def visible_target(conn, mask, sid, mid, author, kind, seq, *, context: AuthorizationContext):
    if author != 'agent' or (mask and not mask.message(sid, mid, seq)):
        return False
    if kind in TRANSCRIPT_TYPES:
        return True
    # Bot chat access does not grant access to the Owner's room receipts.
    if kind != 'assistant' or seq is not None:
        return False
    try:
        require_room_owner(context)
    except InstanceAuthorizationError:
        return False
    return bool(conn.exec_driver_sql('''
        SELECT 1 FROM messages m JOIN session_envelopes e ON e.message_id=m.id AND e.session_id=m.session_id
        WHERE m.id=? AND m.session_id=? AND m.native_message_id IS NOT NULL
          AND json_valid(m.metadata_json) AND json_type(m.metadata_json, '$.reply_tool_envelope')='true'
    ''', (mid, sid)).first())


def answer_target(conn: Connection, sid: str, mid: str) -> tuple[str | None, bool]:
    """Read a visible target's subject independently of its stale-reply exception."""
    row = conn.exec_driver_sql(
        f'SELECT subject, {_OPEN} AS is_open FROM session_envelopes WHERE message_id=? AND session_id=?',
        (mid, sid),
    ).first()
    return (row.subject, bool(row.is_open)) if row else (None, False)


def _indexed(conn, index, sql, args):
    # Don't let SQLite choose the mixed open index for a sparse category.
    # A held predecessor may not yet have these performance indexes.
    with try_read_index(index):
        return conn.exec_driver_sql(sql.format(hint=f'INDEXED BY {index}'), args)
    return conn.exec_driver_sql(sql.format(hint=''), args)


def _candidates(conn, sid):
    columns = 'message_id, session_id, subject, expects, when_, created_at, answered_at'
    yield from conn.exec_driver_sql(f'''
        SELECT {columns} FROM session_envelopes WHERE {_OPEN} AND session_id=?
        ORDER BY created_at DESC, message_id DESC LIMIT 257
    ''', (sid,))


def _rows(conn, mask, chat, limit, sid, *, context):
    from core.message_answers import revision
    rows = []
    for index, q in enumerate(_candidates(conn, sid)):
        if index == 256:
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
        if not message or not visible_target(
            conn, mask, sid, mid, message.author, message.type, message.context_seq, context=context,
        ):
            continue
        if len(rows) == limit:
            return rows, True
        options = json.loads(message.labels or '[]')
        if not all(isinstance(label, str) for label in options):
            options = []
        rows.append(dict(
            message_id=mid, session_id=sid, session_title=session.title,
            subject=q.subject, expects=q.expects, when=q.when_, created_at=q.created_at,
            answered_at=q.answered_at, revision=revision(options),
            # Labels are submission values: only presentation may shorten them.
            buttons=options[:8],
            chosen=message.chosen if isinstance(message.chosen, str) and message.chosen else None,
        ))
    return rows, False


def _reply_totals(conn, mask, sid, *, context):
    """Only for overflow: stream open keys, not history, bodies or button labels."""
    count = 0
    blocked = False
    for mid, when, author, kind, seq in _indexed(conn, 'ix_session_envelopes_asks', f'''
        SELECT e.message_id,e.when_,m.author,m.type,m.context_seq
        FROM session_envelopes e {{hint}} CROSS JOIN messages m
        WHERE e.session_id=? AND e.closed_at IS NULL AND e.expects='reply' AND e.answered_at IS NULL
          AND m.id=e.message_id AND m.session_id=e.session_id
    ''', (sid,)):
        if visible_target(conn, mask, sid, mid, author, kind, seq, context=context):
            count += 1
            blocked |= when == 'blocked'
    return count, blocked


def open_for_sessions(conn: Connection, session_ids: Iterable[str], *, context: AuthorizationContext | None = None,
                      limit: int = _LIMIT, overflow_totals: dict[str, tuple[int, bool]] | None = None) -> dict:
    context = require_instance_role(context, 'member')
    limit = max(0, min(limit, _LIMIT))
    with context_visibility.scope(conn) as mask:
        if not session_digest.enabled(conn):
            return {}
        chat, _ = _resolvers(conn, context, mask)
        ids = dict.fromkeys(sid for sid in session_ids if sid)
        pages = {sid: _rows(conn, mask, chat, limit, sid, context=context) for sid in ids}
        represented = {row['session_id'] for rows, _ in pages.values() for row in rows}
        lanes = lanes_for_sessions(conn, represented, context=context, _snapshot=nullcontext(mask))
        for rows, _ in pages.values():
            for row in rows:
                row.update(lanes[row['session_id']])
        if overflow_totals is not None:
            for sid, (_, truncated) in pages.items():
                if truncated and chat(sid):
                    overflow_totals[sid] = _reply_totals(conn, mask, sid, context=context)
        return {sid: rows for sid, (rows, _) in pages.items()}
