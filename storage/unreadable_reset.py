"""Exceptional admission for an explicit reset, never for ordinary replay."""
from __future__ import annotations

import json
from typing import Any, Callable, Mapping

from sqlalchemy import select, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import OperationalError

from core.agent_core.harness.projection import ProjectionError, open_tool_calls
from core.tool_activity import PROJECTION_KEY, capability
from storage import message_deliveries as deliveries
from storage.agent_runtime_transcript import _range
from storage.agent_session_rows import try_reserve_write_lock
from storage.agent_transcript import INPUT_TYPES, TranscriptError, UnreadableModelRow, _json_object, _next_context_seq
from storage.carry_projection import read_projection
from storage.context_boundary import latest as latest_return
from storage.delivery_states import DELIVERY_STATE_MATRIX
from storage.models import MESSAGE_TURN_ID_SQL, agent_sessions, message_deliveries, messages, session_turns
from storage.payload_blobs import PayloadBlobError
from storage.vibey_recovery import VIBEY_RECOVERY_INPUT_PREDICATE


def _idle(conn: Connection, sid: str) -> bool:
    raw = conn.execute(select(agent_sessions.c.metadata_json).where(agent_sessions.c.id == sid)).scalar_one_or_none()
    meta = _json_object(raw, sid)
    if 'fork_source_session_id' in meta or 'fork_source_context_seq' in meta:
        return False
    if conn.execute(deliveries.open_turn_keys(session_turns.c.session_id == sid).limit(1)).first():
        return False
    unresolved = [s for s, policy in DELIVERY_STATE_MATRIX.items() if policy.ordering in ('turn_owned', 'fence')]
    if conn.execute(select(message_deliveries.c.id).where(
        message_deliveries.c.session_id == sid, message_deliveries.c.state.in_(unresolved),
    ).limit(1)).first():
        return False
    # T3 must not move an already accepted input to the far side of the cut.
    return conn.execute(text(
        'SELECT 1 FROM messages CROSS JOIN message_deliveries AS d ON d.message_id = messages.id '
        f"WHERE {VIBEY_RECOVERY_INPUT_PREDICATE} AND messages.session_id = :sid AND d.state = 'accepted' LIMIT 1"
    ), {'sid': sid}).first() is None


def _settled(conn: Connection, sid: str, row: Mapping[str, Any]) -> bool:
    meta = _json_object(row['metadata_json'], row['id'])
    if 'call_job_slot_v1' in meta:
        return False
    if row['type'] in INPUT_TYPES:
        # Inputs cannot own calls. Do not rely on that if the row contradicts itself.
        return PROJECTION_KEY not in meta and row['source'] != 'agent'
    tid = meta.get('turn_id')
    projection = capability(meta)
    if (row['type'] not in ('assistant', 'result') or row['author'] != 'agent' or row['source'] != 'agent'
            or not isinstance(tid, str) or not tid or projection is None or 'calls' in projection):
        return False
    return _no_call_evidence(row['content_json']) and _completed(conn, sid, tid, row['context_seq'])


def _completed(conn: Connection, sid: str, tid: str, seq: int) -> bool:
    # Even a private final can have type assistant. Require the last response
    # of its own successfully completed Turn, independent of model JSON.
    turn = conn.execute(select(session_turns).where(session_turns.c.id == tid)).mappings().first()
    if not (turn and turn['session_id'] == sid and turn['backend'] == 'vibey' and turn['state'] == 'terminal'
            and turn['start_receipt_outcome'] == 'accepted' and turn['terminal_outcome'] == 'completed'
            and turn['terminal_at']):
        return False
    owner = conn.execute(text(
        'SELECT m.context_seq FROM message_deliveries d JOIN messages m ON m.id=d.message_id '
        "WHERE d.id=:initial AND d.turn_id=:tid AND d.session_id=:sid AND m.session_id=:sid AND d.state='accepted'"
    ), {'initial': turn['initial_delivery_id'], 'tid': tid, 'sid': sid}).scalar_one_or_none()
    if owner is None or owner >= seq:
        return False
    return conn.execute(text(
        'SELECT 1 FROM messages INDEXED BY ix_messages_turn_id '
        f'WHERE ({MESSAGE_TURN_ID_SQL})=:tid AND context_seq>:seq LIMIT 1'
    ), {'tid': tid, 'seq': seq}).first() is None


def _no_call_evidence(raw: str) -> bool:
    # Never use a future version's body as positive evidence. A recognizable
    # call or an unfamiliar block shape can veto the independent proof.
    try:
        body = json.loads(raw)
    except json.JSONDecodeError:
        return True
    except (TypeError, ValueError):
        return False
    model = body.get('model') if isinstance(body, dict) else None
    message = model.get('message') if isinstance(model, dict) else None
    blocks = message.get('content') if isinstance(message, dict) else None
    return (isinstance(blocks, list) and message.get('role') == 'assistant'
            and all(isinstance(b, dict) and b.get('type') == 'text' for b in blocks))


def commit_reset(
    engine: Engine, sid: str, end: int, failed: UnreadableModelRow, work: Callable[[Connection], dict[str, Any]],
) -> dict[str, Any]:
    """Read off-lock; fence the same Session and every rejected row again at publication."""
    busy = {'ok': False, 'code': 'session_reset_busy'}
    chain = [(sid, None)]
    try:
        with engine.begin() as conn:
            if not conn.connection.dbapi_connection.in_transaction:
                conn.exec_driver_sql('BEGIN')
            if failed.session_id != sid or not _idle(conn, sid) or _next_context_seq(conn, sid) != end:
                return busy
            projection = read_projection(conn, chain)
            if projection.boundary is not None:
                return busy
            rejected = []
            rows = _range(conn, chain, projection=projection, rejected=rejected)
            seen = [UnreadableModelRow.identify(row) for row in rejected]
            if failed not in seen or open_tool_calls(rows) or not all(_settled(conn, sid, row) for row in rejected):
                return busy

        # A foreign commit during the long read must not starve this Session.
        # Calls and results are append-only: new work changes the end or its
        # owner. Recheck those, the lineage and the exact exceptions by key.
        with engine.begin() as conn:
            if not try_reserve_write_lock(conn):
                return busy
            if not _idle(conn, sid) or _next_context_seq(conn, sid) != end or latest_return(conn, chain) is not None:
                return busy
            for known in seen:
                row = conn.execute(select(messages).where(messages.c.id == known.row_id)).mappings().first()
                if row is None or UnreadableModelRow.identify(row) != known:
                    return busy
                if row['type'] not in INPUT_TYPES:
                    tid = _json_object(row['metadata_json'], known.row_id)['turn_id']
                    if not _completed(conn, sid, tid, known.seq):
                        return busy
            return work(conn)
    except (OperationalError, TranscriptError, ProjectionError, PayloadBlobError):
        return busy
