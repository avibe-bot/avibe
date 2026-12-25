"""A partner Turn keeps its speech policy even when a restart changes the setting."""
import json
import logging
from threading import Lock
from uuid import uuid4

from storage.optional_step import StepFailed, optional_step

from sqlalchemy import func, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Connection

from storage.agent_session_rows import is_bot_session, is_bot_session_id
from storage.models import messages, session_turns, state_meta
from storage.state_switches import _enabled, enabled_switches


_SWITCH = 'experimental.speaks_by_send.'


def _ready() -> bool:
    try:
        from core.speech import _main, speak, spoken
        from core.speech_debts import carry, finish, reminder_rooms
        from core.speech_route import send_room
        from storage.agent_messages import speech_stamp
    except ImportError:
        return False
    return all(callable(f) for f in (_main, speak, spoken, send_room, speech_stamp, carry, finish, reminder_rooms))


def set_enabled(conn: Connection, session_id: str, enabled: bool) -> None:
    """Internal switch. An idempotent enable must not re-arm the first input."""
    from storage.agent_session_rows import reserve_write_lock
    from storage.message_deliveries import turn_now_iso

    reserve_write_lock(conn)
    if type(enabled) is not bool or not is_bot_session(conn, session_id) or (enabled and not _ready()):
        raise ValueError('invalid speech setting')
    key = _SWITCH + session_id
    if bool(enabled_switches(conn, {key})) == enabled:
        return
    switch = {'enabled': enabled}
    m = messages.c
    prior = select(m.id).where(m.session_id == session_id, m.author == 'agent', m.type.in_(('result', 'output')))
    if enabled and conn.scalar(prior.limit(1)) is not None:
        switch['pending'] = uuid4().hex
    values = dict(value_json=json.dumps(switch), updated_at=turn_now_iso())
    conn.execute(insert(state_meta).values(key=key, **values).on_conflict_do_update(index_elements=['key'], set_=values))


def snapshot(conn: Connection, session_id: str, backend: str) -> str:
    if backend == 'vibey' and is_bot_session_id(session_id):
        raw = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == _SWITCH + session_id))
        if raw and _enabled(raw) and is_bot_session(conn, session_id) and _ready():
            pending = json.loads(raw).get('pending')
            if isinstance(pending, str) and pending:
                return json.dumps({'speaks_by_send': True, 'pending': pending})
            return '{"speaks_by_send":true}'
    return '{}'


def take_transition(conn: Connection, turn: dict) -> dict:
    """Bind the setting generation to the leader's acceptance, not to a claim or prompt preview."""
    from storage.message_deliveries import _json_object, turn_now_iso

    facts = _json_object(turn['terminal_evidence_json'])
    if facts.get('speaks_by_send') is not True or not facts.get('pending'):
        return {}
    s = state_meta.c
    raw = conn.scalar(select(s.value_json).where(s.key == _SWITCH + turn['session_id']))
    if not raw or not _enabled(raw) or json.loads(raw).get('pending') != facts['pending']:
        return {}
    taken = conn.execute(update(state_meta).where(
        s.key == _SWITCH + turn['session_id'], s.value_json == raw,
    ).values(value_json=func.json_remove(s.value_json, '$.pending'), updated_at=turn_now_iso()))
    return {'speaking_transition': True} if taken.rowcount else {}


def first_input(conn: Connection, message_id: str) -> bool:
    from storage import message_deliveries as store

    row = store.get_delivery(conn, message_id)
    return bool(row and row.get('message_id') == message_id and any(
        isinstance(e, dict) and e.get('speaking_transition') is True and e.get('outcome') == 'accepted'
        for e in store._history(row['delivery_history_json'])['events']))


def _facts(conn, turn_id):
    if not turn_id:
        return {}
    t = session_turns.c
    return json.loads(conn.scalar(select(t.terminal_evidence_json).where(t.id == turn_id)) or '{}')


def marked(conn: Connection, turn_id: str) -> bool:
    """Read only the exact Turn. Its start receipt can change when native work resumes."""
    return _facts(conn, turn_id).get('speaks_by_send') is True


def read(engine, tid, key):
    with engine.connect() as conn:
        return _facts(conn, tid).get(key) is True


# Only live calls are process-local. The controller runs the tools and the command
# writer on different threads. Never hold this lock across SQLite or an await.
_lock, _live, _last, _sending = Lock(), {}, {}, set()


def begin_call(turn_id, call):
    with _lock:
        _last[turn_id] = call
        _live.setdefault(turn_id, set()).add(call)


def end_call(turn_id, call):
    with _lock:
        active = _live.get(turn_id, set())
        active.discard(call)
        _sending.discard((turn_id, call))
        if not active:
            _live.pop(turn_id, None)
            _last.pop(turn_id, None)


def live_call(turn_id, call):
    with _lock:
        return call in _live.get(turn_id, ())


def optional(conn, fn, *args):
    events = conn.info.get('speech_events', [])
    before = len(events)
    try:
        with optional_step(conn):
            return fn(conn, *args)
    except StepFailed:
        del events[before:]
        logging.getLogger(__name__).exception('Speech projection failed: %s', fn.__name__)
