"""The experimental whiteboard setting and latest Session self-report (not checkpoint memory)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import uuid
from typing import Iterable

from sqlalchemy.engine import Connection

_KEY = 'experimental.session-whiteboard'
_SECTIONS = {
    'digest': {'digest_cooldown_minutes': (10, lambda value: type(value) is int and 1 <= value <= 240)},
    'rooms': {'enabled': (False, lambda value: type(value) is bool)},
}


def _validated(data: dict, *, patch: bool = False) -> dict:
    if not isinstance(data, dict) or type(data.get('enabled', False)) is not bool:
        raise ValueError('invalid_payload')
    if patch and (not data or data.keys() - {'enabled', *_SECTIONS}):
        raise ValueError('invalid_payload')
    result = dict(data)
    if not patch:
        result.setdefault('enabled', False)
    for section, fields in _SECTIONS.items():
        if patch and section not in data:
            continue
        values = data.get(section, {})
        if not isinstance(values, dict) or (patch and values.keys() - fields.keys()):
            raise ValueError('invalid_payload')
        result[section] = dict(values)
        for key, (default, valid) in fields.items():
            if not valid(values.get(key, default)):
                raise ValueError('invalid_payload')
            if not patch:
                result[section].setdefault(key, default)
    return result


def settings(conn: Connection) -> dict:
    raw = conn.exec_driver_sql('SELECT value_json FROM state_meta WHERE key=?', (_KEY,)).scalar()
    try:
        return _validated(json.loads(raw) if raw is not None else {})
    except (TypeError, ValueError, RecursionError):
        logging.getLogger(__name__).warning('Invalid Session whiteboard setting; disabled')
        return _validated({})


def enabled(conn: Connection) -> bool:
    return settings(conn)['enabled']


def update_settings(conn: Connection, patch: dict) -> dict:
    """Only change supplied, known fields. Preserve future mechanisms and section keys."""
    patch = _validated(patch, patch=True)
    data = settings(conn)
    was_enabled = data['enabled']
    data['enabled'] = patch.get('enabled', data['enabled'])
    if data['enabled'] and not was_enabled and not data.get('enabled_at'):
        data['enabled_at'] = datetime.now(timezone.utc).isoformat()
    for section in _SECTIONS:
        data[section].update(patch.get(section, {}))
    conn.exec_driver_sql(
        'INSERT INTO state_meta(key,value_json,updated_at) VALUES (?,?,?) '
        'ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at',
        (_KEY, json.dumps(data), datetime.now(timezone.utc).isoformat()),
    )
    return data


def period(conn: Connection) -> timedelta:
    return timedelta(minutes=settings(conn)['digest']['digest_cooldown_minutes'])


def read_many(conn: Connection, session_ids: Iterable[str]) -> dict[str, dict]:
    ids = tuple(dict.fromkeys(session_ids))
    result = {}
    cooldown = period(conn)
    for i in range(0, len(ids), 200):
        batch = ids[i:i + 200]
        for row in conn.exec_driver_sql(
            f"SELECT * FROM session_status WHERE session_id IN ({','.join('?' for _ in batch)})", batch,
        ).mappings():
            data = dict(row)
            data['digest'] = digest = json.loads(data.pop('digest_json') or 'null')
            if digest and 'refs' in digest:
                # Only older roster readers want delimited lines. Never round-trip this
                # lossy view into the stored fields or the next model request.
                digest['refs_items'] = digest['refs']
                digest['tags']['refs'] = '\n'.join(
                    ' | '.join(r[k].replace('|', ' ') for k in ('relation', 'ref', 'text'))
                    for r in digest['refs']
                )
            started = datetime.fromisoformat(row['last_attempt_at'])
            data['cooldown_until'] = (started + cooldown).isoformat()
            # A controller crash cannot leave a permanent spinner. Calls time out after 120s.
            if data['status'] == 'refreshing' and datetime.now(timezone.utc) - started > timedelta(seconds=150):
                data.update(status='failed', error='interrupted')
            result[row['session_id']] = data
    return result


def read(conn: Connection, session_id: str) -> dict | None:
    return read_many(conn, [session_id]).get(session_id)


def reserve(conn: Connection, sid: str, now: datetime) -> bool:
    # Single indexed write. Never recreate status for an archived/deleted Session.
    config = settings(conn)
    if not config['enabled']:
        return False
    cutoff = now - timedelta(minutes=config['digest']['digest_cooldown_minutes'])
    return bool(conn.exec_driver_sql(
        "INSERT INTO session_status(session_id,last_attempt_at,status) SELECT id,?,'refreshing' "
        "FROM agent_sessions WHERE id=? AND status='active' AND agent_backend='vibey' "
        "ON CONFLICT(session_id) DO UPDATE SET last_attempt_at=excluded.last_attempt_at, "
        "status='refreshing',error=NULL WHERE session_status.last_attempt_at<=?",
        (now.isoformat(), sid, cutoff.isoformat()),
    ).rowcount)


def invalidate(conn: Connection, sid: str) -> None:
    """Drop the old conversation's answer and fence pending finishes, keeping the paid window."""
    conn.exec_driver_sql("UPDATE session_status SET digest_json=NULL, status='failed', error='stale_request' "
                         "WHERE session_id=?", (sid,))


def finish(conn: Connection, sid: str, started: datetime, *, digest: dict | None, error: str | None) -> bool:
    if not digest and not error:
        error = 'interrupted'
    return bool(conn.exec_driver_sql(
        "UPDATE session_status SET status=?,error=?,digest_json=COALESCE(?,digest_json) "
        "WHERE session_id=? AND status='refreshing' AND last_attempt_at=?",
        ('failed' if error else 'ready', error, json.dumps(digest) if digest and not error else None,
         sid, started.isoformat()),
    ).rowcount)


_PRUNE_RUNS = '''DELETE FROM session_digest_runs WHERE rowid IN (
    SELECT rowid FROM session_digest_runs WHERE started_at < ? ORDER BY started_at LIMIT 500
)'''


def maintain_runs(engine, *, now: datetime | None = None) -> int:
    """Prune one indexed page per maintenance tick, not an unbounded writer transaction."""
    cutoff = ((now or datetime.now(timezone.utc)).astimezone(timezone.utc) - timedelta(days=90)).isoformat()
    with engine.begin() as conn:
        return int(conn.exec_driver_sql(_PRUNE_RUNS, (cutoff,)).rowcount or 0)


def record_run(
    conn: Connection,
    *,
    session_id: str,
    started_at: datetime,
    finished_at: datetime,
    outcome: str,
    model: str,
    usage: dict | None = None,
    seconds: float | None = None,
    open_rows_handed_in: int = 0,
) -> None:
    """Append one digest attempt for the read-only whiteboard cost report."""
    usage = usage or {}
    conn.exec_driver_sql(
        'INSERT INTO session_digest_runs('
        'id,session_id,started_at,finished_at,outcome,model,fresh_tokens,cache_read_tokens,'
        'cache_write_tokens,output_tokens,seconds,open_rows_handed_in) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
        (
            uuid.uuid4().hex,
            session_id,
            started_at.isoformat(),
            finished_at.isoformat(),
            outcome,
            model or '',
            int(usage.get('input_tokens') or 0),
            int(usage.get('cache_read_tokens') or 0),
            int(usage.get('cache_write_tokens') or 0),
            int(usage.get('output_tokens') or 0),
            float(seconds if seconds is not None else max(0.0, (finished_at - started_at).total_seconds())),
            int(open_rows_handed_in),
        ),
    )


def withdraw(conn: Connection, sid: str, started: datetime, previous: dict | None) -> None:
    """Hub refused locally, without admitting any upstream attempt."""
    match = " WHERE session_id=? AND status='refreshing' AND last_attempt_at=?"
    if previous:
        conn.exec_driver_sql('UPDATE session_status SET status=?,error=?,last_attempt_at=?' + match,
                             (previous['status'], previous['error'], previous['last_attempt_at'], sid, started.isoformat()))
    else:
        conn.exec_driver_sql('DELETE FROM session_status' + match, (sid, started.isoformat()))
