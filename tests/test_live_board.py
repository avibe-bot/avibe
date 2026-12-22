from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

from storage.models import agents, session_turns
from tests.test_who import session

MIDNIGHT = datetime(2026, 11, 11).astimezone(timezone.utc)
OLD = MIDNIGHT - timedelta(seconds=1)


def _stamp(dt):
    return dt.strftime('%Y-%m-%dT%H:%M:%S.%fZ')


def _turn(conn, sid, outcome='completed', *, at=MIDNIGHT, evidence=None, kind=None, settled_by=None):
    tid = sid + _stamp(at)
    conn.execute(session_turns.insert().values(
        id=tid, session_id=sid, initial_delivery_id=tid, state='terminal' if outcome else 'active',
        backend='vibey', start_attempt_id=tid, dispatch_text='go', dispatch_sha256='hash',
        start_receipt_outcome='not_written' if outcome == 'not_written' else 'accepted',
        created_at=_stamp(at), updated_at=_stamp(at), started_at=_stamp(at),
        terminal_at=_stamp(at) if outcome else None, terminal_outcome=outcome,
        terminal_evidence_kind=kind, terminal_evidence_json=json.dumps(evidence or {}), settled_by=settled_by,
    ))


def _bot(db, handle, name):
    sid = 'ses_' + handle
    session(db, sid, at=_stamp(OLD))
    db.execute(agents.insert().values(
        id=handle, name=handle, normalized_name=handle, backend='vibey', enabled=1, source='user',
        metadata_json=json.dumps({'bot': {'display_name': name, 'handle': handle}}),
        created_at=_stamp(OLD), updated_at=_stamp(OLD),
    ))
    db.exec_driver_sql('UPDATE agent_sessions SET agent_id=?,metadata_json=? WHERE id=?', (handle, '{"kind":"bot"}', sid))
    return sid
