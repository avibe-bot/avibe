"""A partner Turn keeps its speech policy even when a restart changes the setting."""
import json
from threading import Lock
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Connection

from storage.agent_session_rows import is_bot_session, is_bot_session_id
from storage.models import agent_runs, messages, session_turns, state_meta
from storage.state_switches import _enabled, enabled_switches


_SWITCH = 'experimental.speaks_by_send.'
#: The final message is a slip for the system, and lost words come back once (``core.closing_slip``). Internal, read
#: with the rest when a Turn starts; off, the prompt and the end of a Turn are what they were.
_SLIP = 'experimental.closing_slip'


def _ready() -> bool:
    try:
        from core.speech import _say, speak, spoken
        from storage.job_watch_privacy import owner_command
        from core.speech_route import send_room
        from storage.agent_messages import speech_stamp
        from storage.message_deliveries import quiet_end
    except ImportError:
        return False
    return all(callable(f) for f in (_say, speak, spoken, send_room, speech_stamp, quiet_end, owner_command))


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
    # A partner that speaks by send because of its topics has been told for that while.
    switch = {'enabled': enabled, **{key: value for key, value in _saved(conn, session_id)[2].items() if key == 'topics'}}
    if enabled and _showed_finals(conn, session_id):
        switch['pending'] = uuid4().hex
    values = dict(value_json=json.dumps(switch), updated_at=turn_now_iso())
    conn.execute(insert(state_meta).values(key=key, **values).on_conflict_do_update(index_elements=['key'], set_=values))


def slip_enabled(conn: Connection) -> bool:
    return _SLIP in enabled_switches(conn, {_SLIP})


def set_slip(conn: Connection, enabled: bool) -> None:
    """Internal switch of the closing slip and its net, for all partners at once."""
    from storage.message_deliveries import turn_now_iso

    if type(enabled) is not bool:
        raise ValueError('invalid speech setting')
    values = dict(value_json=json.dumps({'enabled': enabled}), updated_at=turn_now_iso())
    conn.execute(insert(state_meta).values(key=_SLIP, **values).on_conflict_do_update(index_elements=['key'], set_=values))


def _saved(conn, session_id):
    from storage.topic_list_setting import decode

    raw = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == _SWITCH + session_id))
    return raw, raw is not None and _enabled(raw), decode(raw)


def snapshot(conn: Connection, session_id: str, backend: str, *, topic: bool = False) -> str:
    """Where topics are on, every partner speaks by send: a final message could not say which room it is for.

    ``topic``: the Turn opens with words that waited in one while topics were switched off. They are answered there.
    """
    from storage import topic_list_setting

    if backend == 'vibey' and is_bot_session_id(session_id):
        topics = topic_list_setting.settings(conn)
        _, on, saved = _saved(conn, session_id)
        if (on or topic or topics.get('enabled') is True) and is_bot_session(conn, session_id) and _ready():
            # Each time topics come on, a partner whose finals were shown until then is told once.
            generation = topics.get('generation') or 'initial'
            pending = saved.get('pending') if on else generation if saved.get('topics') != generation else None
            facts = {'speaks_by_send': True}
            if isinstance(pending, str) and pending:
                facts['pending'] = pending
            if slip_enabled(conn):
                facts['slip'] = True
            return json.dumps(facts) if len(facts) > 1 else '{"speaks_by_send":true}'
    return '{}'


def chosen(conn: Connection, session_id: str) -> bool:
    """Whether this partner is to speak by send: by its own switch, or because topics are on."""
    from storage import topic_list_setting

    return _saved(conn, session_id)[1] or topic_list_setting.enabled(conn)


def speaks(conn: Connection, session_id: str) -> bool:
    """What the next Turn will do. A live Turn keeps the policy it started with (``marked``)."""
    return snapshot(conn, session_id, 'vibey') != '{}'


def take_transition(conn: Connection, turn: dict) -> dict:
    """Bind the setting generation to the leader's acceptance, not to a claim or prompt preview."""
    from storage.message_deliveries import _json_object, turn_now_iso

    facts = _json_object(turn['terminal_evidence_json'])
    if facts.get('speaks_by_send') is not True or not facts.get('pending'):
        return {}
    s, sid = state_meta.c, turn['session_id']
    raw, on, saved = _saved(conn, sid)
    if on:
        if saved.get('pending') != facts['pending']:
            return {}
        taken = conn.execute(update(state_meta).where(s.key == _SWITCH + sid, s.value_json == raw).values(
            value_json=func.json_remove(s.value_json, '$.pending'), updated_at=turn_now_iso()))
        return {'speaking_transition': True} if taken.rowcount else {}
    if saved.get('topics') == facts['pending']:
        return {}
    values = dict(value_json=json.dumps({'enabled': False, 'topics': facts['pending']}), updated_at=turn_now_iso())
    conn.execute(insert(state_meta).values(key=_SWITCH + sid, **values).on_conflict_do_update(index_elements=['key'], set_=values))
    return {'speaking_transition': True} if _showed_finals(conn, sid) else {}


def _showed_finals(conn, session_id) -> bool:
    m = messages.c
    prior = select(m.id).where(m.session_id == session_id, m.author == 'agent', m.type.in_(('result', 'output')))
    return conn.scalar(prior.limit(1)) is not None


def first_input(conn: Connection, message_id: str) -> bool:
    from storage import message_deliveries as store

    row = store.get_delivery(conn, message_id)
    return bool(row and row.get('message_id') == message_id and any(
        isinstance(e, dict) and e.get('speaking_transition') is True and e.get('outcome') == 'accepted'
        for e in store._history(row['delivery_history_json'])['events']))


def facts(conn, turn_id):
    if not turn_id:
        return {}
    t = session_turns.c
    return json.loads(conn.scalar(select(t.terminal_evidence_json).where(t.id == turn_id)) or '{}')


def marked(conn: Connection, turn_id: str) -> bool:
    """Read only the exact Turn. Its start receipt can change when native work resumes."""
    return facts(conn, turn_id).get('speaks_by_send') is True


def keep_slip(conn: Connection, turn_id: str, asked: bool) -> bool:
    """Whether the texts of this Turn are read for a slip: it is on, and the prompt this Turn really has asks for one.

    A prompt still in the cache can be older than the switch. Then a Session's own JSON is its own.
    """
    on = facts(conn, turn_id).get('slip') is True
    if on and not asked:
        t = session_turns.c
        conn.execute(update(session_turns).where(t.id == turn_id).values(
            terminal_evidence_json=func.json_remove(t.terminal_evidence_json, '$.slip')))
    return on and asked


def read(engine, tid, key):
    with engine.connect() as conn:
        return facts(conn, tid).get(key) is True


def private_retry(conn: Connection, turn_id: str) -> bool:
    """Only server-owned Delivery history can carry private authority into a retry."""
    from storage import message_deliveries as store, quota_continuations

    if not marked(conn, turn_id):
        return False
    turn = store.get_turn(conn, turn_id)
    rows = store.deliveries_for_turn(conn, turn_id)
    if turn['terminal_outcome'] == 'not_written':
        rows = rows + store.historical_initial_deliveries(conn, turn)
    return turn['initial_delivery_id'].startswith(store.TOPIC_INPUT) or any(
        row['id'].startswith(store.TOPIC_INPUT) or (store.failure_retry_binding(row) or {}).get('retry_owner_only')
        or any(cut.get('retry_owner_only') for cut in quota_continuations.cuts(row))
        for row in rows)


def private_question(conn: Connection, turn_id: str) -> str | None:
    """The topic message this work answers, also through a Retry or a wait for the quota."""
    from storage import message_deliveries as store, quota_continuations
    from storage.rooms import shown_id

    turns, seen = [turn_id], set()
    while turns and len(seen) < 9:
        tid = turns.pop()
        if not tid or tid in seen:
            continue
        seen.add(tid)
        turn = store.get_turn(conn, tid)
        if not turn:
            continue
        rows = store.deliveries_for_turn(conn, tid)
        initial = turn['initial_delivery_id']
        if not any(row['id'] == initial for row in rows):
            if detached := store.get_delivery(conn, initial):
                rows.insert(0, detached)
        for row in rows:
            if row['room_id']:
                return shown_id(row['id'])
            turns.append((store.failure_retry_binding(row) or {}).get('source_turn_id'))
            turns += [cut.get('cut_turn_id') for cut in quota_continuations.cuts(row)]
    return None


def live_marked(conn: Connection, session_id: str) -> bool:
    """Whether words can still be answered where they were said. True when no Turn runs: the next one will."""
    from storage.message_deliveries import active_turn

    turn = active_turn(conn, session_id)
    return turn is None or marked(conn, turn['id'])


def run_outcome(conn: Connection, run_id: str) -> dict | None:
    from storage.session_delegations import dispatched_turn_query

    turn = conn.execute(dispatched_turn_query(run_id)).mappings().first()
    if not turn or not json.loads(turn['terminal_evidence_json']).get('speaks_by_send'):
        return None
    from core.speech import spoken

    run = conn.execute(select(agent_runs).where(agent_runs.c.id == run_id)).mappings().one()
    sender = run['source_actor'] if run['source_kind'] == 'agent' else None
    numbers = [s.number for s in spoken(conn, turn['id']) if sender and s.kind == 'session' and s.destination == sender]
    return {'handle': run['session_id'].removeprefix('ses_'), 'numbers': numbers, 'addressed': bool(sender)}


# Only live calls are process-local. The controller runs the tools and the command
# writer on different threads. Never hold this lock across SQLite or an await.
_lock, _live = Lock(), {}


def begin_call(turn_id, call):
    with _lock:
        _live.setdefault(turn_id, set()).add(call)


def end_call(turn_id, call):
    with _lock:
        active = _live.get(turn_id, set())
        active.discard(call)
        if not active:
            _live.pop(turn_id, None)


def live_call(turn_id, call):
    with _lock:
        return call in _live.get(turn_id, ())
