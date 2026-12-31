"""Exceptional admission for an explicit reset, never for ordinary replay."""
from __future__ import annotations

import json
import logging
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Callable, Literal, Mapping, Sequence

from sqlalchemy import select, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import OperationalError

from core.agent_core.harness.projection import ProjectionError, open_tool_calls
from core.agent_core.harness.store import ContextEntry
from core.agent_core.messages import AssistantMessage, ToolResultMessage, has_reply, message_from_dict
from core.closing_slip import NET
from core.tool_activity import PROJECTION_KEY, capability
from storage import message_deliveries as deliveries
from storage.agent_runtime_transcript import _range
from storage.agent_session_rows import try_reserve_write_lock
from storage.agent_transcript import INPUT_TYPES, TranscriptError, ModelRowIdentity, _json_object, _next_context_seq
from storage.carry_projection import read_projection
from storage.context_boundary import latest as latest_return
from storage.delivery_states import DELIVERY_STATE_MATRIX
from storage.models import MESSAGE_TURN_ID_SQL, agent_events, agent_sessions, message_deliveries, messages, session_turns
from storage.payload_blobs import BLOB_REF_KEY, PayloadBlobError
from storage.vibey_recovery import VIBEY_RECOVERY_INPUT_PREDICATE

logger = logging.getLogger(__name__)
Refusal = Literal[
    'several_damaged_rows', 'missing_completion_facts', 'open_work', 'fork_or_return', 'lost_race', 'database_busy',
]


def _log_refusal(why: Refusal, sid: str, row_id: str) -> None:
    """Why the page only says that it did not work. Never what a row holds, nor an exception's text: it can quote it."""
    with suppress(Exception):
        logger.warning('Reset over an unreadable history refused: %s, Session=%s, row=%s', why, sid, row_id)


def _not_idle(conn: Connection, sid: str) -> Refusal | None:
    raw = conn.execute(select(agent_sessions.c.metadata_json).where(agent_sessions.c.id == sid)).scalar_one_or_none()
    meta = _json_object(raw, sid)
    if 'fork_source_session_id' in meta or 'fork_source_context_seq' in meta:
        return 'fork_or_return'
    if conn.execute(deliveries.open_turn_keys(session_turns.c.session_id == sid).limit(1)).first():
        return 'open_work'
    unresolved = [s for s, policy in DELIVERY_STATE_MATRIX.items() if policy.ordering in ('turn_owned', 'fence')]
    if conn.execute(select(message_deliveries.c.id).where(
        message_deliveries.c.session_id == sid, message_deliveries.c.state.in_(unresolved),
    ).limit(1)).first():
        return 'open_work'
    # T3 must not move an already accepted input to the far side of the cut.
    accepted = conn.execute(text(
        'SELECT 1 FROM messages CROSS JOIN message_deliveries AS d ON d.message_id = messages.id '
        f"WHERE {VIBEY_RECOVERY_INPUT_PREDICATE} AND messages.session_id = :sid AND d.state = 'accepted' LIMIT 1"
    ), {'sid': sid}).first()
    return 'open_work' if accepted else None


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


def _accepted_start(conn: Connection, sid: str, tid: str, *, completed: bool) -> int | None:
    turn = conn.execute(select(session_turns).where(session_turns.c.id == tid)).mappings().first()
    outcomes = ('completed',) if completed else ('completed', 'failed', 'canceled')
    if not (turn and turn['session_id'] == sid and turn['backend'] == 'vibey' and turn['state'] == 'terminal'
            and turn['start_receipt_outcome'] == 'accepted' and turn['terminal_at'] and turn['terminal_outcome'] in outcomes):
        return None
    return conn.execute(text(
        'SELECT m.context_seq FROM message_deliveries d JOIN messages m ON m.id=d.message_id '
        "WHERE d.id=:initial AND d.turn_id=:tid AND d.session_id=:sid AND m.session_id=:sid AND d.state='accepted'"
    ), {'initial': turn['initial_delivery_id'], 'tid': tid, 'sid': sid}).scalar_one_or_none()


def _completed(conn: Connection, sid: str, tid: str, seq: int, *, after: int = 0, before: int | None = None) -> bool:
    # Even a private final can have type assistant. Require the last response
    # of its own successfully completed Turn, independent of model JSON.
    owner = _accepted_start(conn, sid, tid, completed=True)
    if owner is None or not after < owner < (before if before is not None else seq):
        return False
    after_it = conn.execute(text(
        'SELECT author, author_name FROM messages INDEXED BY ix_messages_turn_id '
        f'WHERE ({MESSAGE_TURN_ID_SQL})=:tid AND context_seq>:seq ORDER BY context_seq LIMIT 1'
    ), {'tid': tid, 'seq': seq}).first()
    # The line that nobody was told comes only behind a response that had ended the Turn, so it proves the same.
    return after_it is None or tuple(after_it) == ('harness', NET)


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


@dataclass(frozen=True)
class _ToolBatch:
    step: ModelRowIdentity
    results: tuple[ModelRowIdentity, ...]
    answer: ModelRowIdentity
    turn: str
    answered_by: str

    def settled(self, conn: Connection, sid: str) -> bool:
        if self.turn == self.answered_by:
            return _completed(conn, sid, self.turn, self.answer.seq, before=self.step.seq)
        # A new, accepted input after the results, not a transcript-only
        # restart, and an actual answer after the new run's T2 barrier.
        start = _accepted_start(conn, sid, self.turn, completed=False)
        return (start is not None and start < self.step.seq and
                _completed(conn, sid, self.answered_by, self.answer.seq, after=self.results[-1].seq))


def _raw(conn: Connection, table, row_id: str):
    return conn.execute(select(table).where(table.c.id == row_id)).mappings().first()


def _consistent(raw: str, *, result: bool, expected: list[tuple[str, str]]) -> bool:
    """A surviving identity can veto a cut, never supply the proof for it."""
    try:
        data = json.loads(raw)
        if result and BLOB_REF_KEY in data:  # Its body is lost with its blob. What is left beside it names the call.
            return [data['message']['tool_call_id']] == [call_id for call_id, _ in expected]
        message = message_from_dict((data if result else data['model'])['message'])
    except json.JSONDecodeError:
        return True
    except (KeyError, TypeError, ValueError):
        return False
    if result:
        return isinstance(message, ToolResultMessage) and [(message.tool_call_id, message.tool_name)] == expected
    return isinstance(message, AssistantMessage) and [(c.id, c.name) for c in message.tool_calls] == expected


def _tool_batch(
    conn: Connection, sid: str, rows: Sequence[ContextEntry], failed: ModelRowIdentity,
) -> _ToolBatch | None:
    """Prove one damaged step OR one damaged result, never reconstruct a call."""
    index = {r.context_seq: r for r in rows}
    first = failed.seq
    if failed.event:
        first -= 1
        while first in index and index[first].kind == 'tool_result':
            first -= 1
        if first not in index or index[first].kind != 'response':
            return None
    step = _raw(conn, messages, index[first].row_id if failed.event else failed.row_id)
    if not step or step['type'] != 'assistant' or step['source'] != 'agent' or step['author'] != 'agent':
        return None
    meta = _json_object(step['metadata_json'], step['id'])
    tid = meta.get('turn_id')
    facts = (capability(meta) or {}).get('calls')
    if not isinstance(tid, str) or not tid or not isinstance(facts, dict) or not facts:
        return None
    if not all(isinstance(f, dict) and isinstance(f.get('ended_at'), str) and f['ended_at'] for f in facts.values()):
        return None

    # Results commit in call order. When the step is lost, all the results
    # must survive. When a result is lost, its complete call list must survive.
    calls = index[first].message.tool_calls if failed.event else ()
    if failed.event and (len(calls) != len(facts) or not first < failed.seq <= first + len(calls)):
        return None
    results = []
    identities = []
    for offset in range(len(facts)):
        seq = first + 1 + offset
        if seq == failed.seq:
            result_id = failed.row_id
            identities.append((calls[offset].id, calls[offset].name))
        else:
            entry = index.get(seq)
            if entry is None or entry.kind != 'tool_result':
                return None
            result_id = entry.row_id
            result = entry.message
            if calls and (result.tool_call_id, result.tool_name) != (calls[offset].id, calls[offset].name):
                return None
            identities.append((result.tool_call_id, result.tool_name))
        raw = _raw(conn, agent_events, result_id)
        if not raw or raw['turn_id'] != tid or raw['backend'] != 'vibey' or raw['source'] != 'agent':
            return None
        if seq == failed.seq and not _consistent(raw['content_json'], result=True, expected=identities[-1:]):
            return None
        results.append(ModelRowIdentity.identify(raw))
    if {cid for cid, _ in identities} != facts.keys():
        return None
    if not failed.event and not _consistent(step['content_json'], result=False, expected=identities):
        return None
    if 'call_job_slot_v1' in meta and not any(name in ('bash', 'powershell') for _, name in identities):
        return None

    # End facts are written with results, not at dispatch: they cannot alone
    # rule out a further unrecorded call. Require a later successful model
    # response, not just a terminal Turn or a receipt from a failed reload.
    for row in reversed(rows):
        if row.context_seq <= results[-1].seq:
            break
        if row.kind != 'response' or row.message.tool_calls or row.message.stop_reason != 'stop' or not has_reply(row.message):
            continue
        request = row.payload.get('request')
        if not isinstance(request, dict) or type(request.get('tokens')) is not int or request['tokens'] <= 0:
            continue
        answer = _raw(conn, messages, row.row_id)
        data = _json_object(answer['metadata_json'], row.row_id)
        owner = data.get('turn_id')
        cap = capability(data)
        if (not isinstance(owner, str) or not owner or cap is None or 'calls' in cap or 'call_job_slot_v1' in data
                or answer['type'] not in ('assistant', 'result') or answer['source'] != 'agent' or answer['author'] != 'agent'):
            continue
        batch = _ToolBatch(ModelRowIdentity.identify(step), tuple(results), ModelRowIdentity.identify(answer), tid, owner)
        if batch.settled(conn, sid):
            return batch
    return None


def commit_reset(
    engine: Engine, sid: str, end: int, failed: ModelRowIdentity, work: Callable[[Connection], dict[str, Any]],
) -> dict[str, Any]:
    """Cut past a damaged row, or refuse as busy and log why, after the transaction."""
    result = _cut_or_why_not(engine, sid, end, failed, work)
    if isinstance(result, dict):
        if result.get('code') == 'session_reset_busy':
            _log_refusal('open_work', sid, failed.row_id)
        return result
    _log_refusal(result, sid, failed.row_id)
    return {'ok': False, 'code': 'session_reset_busy'}


def _cut_or_why_not(
    engine: Engine, sid: str, end: int, failed: ModelRowIdentity, work: Callable[[Connection], dict[str, Any]],
) -> dict[str, Any] | Refusal:
    """Read off-lock; fence the same Session and every rejected row again at publication."""
    chain = [(sid, None)]
    try:
        with engine.begin() as conn:
            if not conn.connection.dbapi_connection.in_transaction:
                conn.exec_driver_sql('BEGIN')
            if failed.session_id != sid:
                return 'fork_or_return'
            if why := _not_idle(conn, sid):
                return why
            if _next_context_seq(conn, sid) != end:
                return 'lost_race'
            projection = read_projection(conn, chain)
            if projection.boundary is not None:
                return 'fork_or_return'
            rejected = []
            rows = _range(conn, chain, projection=projection, rejected=rejected)
            seen = [ModelRowIdentity.identify(row) for row in rejected]
            if failed not in seen:
                return 'lost_race'
            batch = None
            if failed.event or not all('event_type' not in row and _settled(conn, sid, row) for row in rejected):
                if len(seen) != 1:
                    return 'several_damaged_rows'
                batch = _tool_batch(conn, sid, rows, failed)
                if batch is None:
                    return 'missing_completion_facts'
                seen = [batch.step, *batch.results, batch.answer]
                rows = [r for r in rows if not batch.step.seq <= r.context_seq <= batch.results[-1].seq]
            if open_tool_calls(rows):
                return 'open_work'

        # A foreign commit during the long read must not starve this Session.
        # Calls and results are append-only: new work changes the end or its
        # owner. Recheck those, the lineage and the exact exceptions by key.
        with engine.begin() as conn:
            if not try_reserve_write_lock(conn):
                return 'database_busy'
            if why := _not_idle(conn, sid):
                return why
            if _next_context_seq(conn, sid) != end:
                return 'lost_race'
            if latest_return(conn, chain) is not None:
                return 'fork_or_return'
            if batch is not None and not batch.settled(conn, sid):
                return 'lost_race'
            for known in seen:
                row = _raw(conn, agent_events if known.event else messages, known.row_id)
                if row is None or ModelRowIdentity.identify(row) != known:
                    return 'lost_race'
                if batch is None and row['type'] not in INPUT_TYPES:
                    tid = _json_object(row['metadata_json'], known.row_id)['turn_id']
                    if not _completed(conn, sid, tid, known.seq):
                        return 'lost_race'
            return work(conn)
    except OperationalError:
        return 'database_busy'
    except (TranscriptError, ProjectionError, PayloadBlobError):
        return 'missing_completion_facts'
