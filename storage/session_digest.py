"""The experimental whiteboard setting."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging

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


def invalidate(conn: Connection, sid: str) -> None:
    """Drop the old conversation's answer and fence pending finishes, keeping the paid window."""
    conn.exec_driver_sql("UPDATE session_status SET digest_json=NULL, status='failed', error='stale_request' "
                         "WHERE session_id=?", (sid,))


_PRUNE_RUNS = '''DELETE FROM session_digest_runs WHERE rowid IN (
    SELECT rowid FROM session_digest_runs WHERE started_at < ? ORDER BY started_at LIMIT 500
)'''


def maintain_runs(engine, *, now: datetime | None = None) -> int:
    """Prune one indexed page per maintenance tick, not an unbounded writer transaction."""
    cutoff = ((now or datetime.now(timezone.utc)).astimezone(timezone.utc) - timedelta(days=90)).isoformat()
    with engine.begin() as conn:
        return int(conn.exec_driver_sql(_PRUNE_RUNS, (cutoff,)).rowcount or 0)
