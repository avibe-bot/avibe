"""How a Session speaks to a person: a Turn keeps the policy it started with, even when a restart changes the setting."""
import json
from threading import Lock

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Connection

from storage.agent_session_rows import is_bot_session, is_partner_topic
from storage.models import agent_messages, agent_sessions, message_deliveries, messages, session_turns, state_meta
from storage.state_switches import enabled_switches


#: The final message is a slip for the system, and lost words come back once (``core.closing_slip``). Internal, read
#: with the rest when a Turn starts; off, the prompt and the end of a Turn are what they were.
_SLIP = 'experimental.closing_slip'
#: Holds back the Sessions that are no partner until their words are proven. It goes out together with the old way.
_EVERY_SESSION = 'experimental.speaks_by_send.every_session'
#: Each of the other backends has a key of its own until it has been tried with its real program. One that is not here has
#: no shell of ours, or takes its prompt only once, and keeps its final message.
OTHER_BACKENDS = ('claude', 'codex', 'opencode', 'antigravity')
_BACKEND = 'experimental.speaks_by_send.backend.'
#: A Session whose chat is in a chat app says its words there. A key of its own until that has been tried with a real app.
_CHAT_APPS = 'experimental.speaks_by_send.chat_apps'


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


def slip_enabled(conn: Connection) -> bool:
    return _SLIP in enabled_switches(conn, {_SLIP})


def set_slip(conn: Connection, enabled: bool) -> None:
    """Internal switch of the closing slip and its net, for all at once."""
    from storage.message_deliveries import turn_now_iso

    if type(enabled) is not bool:
        raise ValueError('invalid speech setting')
    values = dict(value_json=json.dumps({'enabled': enabled}), updated_at=turn_now_iso())
    conn.execute(insert(state_meta).values(key=_SLIP, **values).on_conflict_do_update(index_elements=['key'], set_=values))


def backend_speaks(conn: Connection, backend: str) -> bool:
    return backend == 'vibey' or backend in OTHER_BACKENDS and bool(enabled_switches(conn, {_BACKEND + backend}))


def set_backend(conn: Connection, backend: str, enabled: bool) -> None:
    """Internal: whether the Sessions of this backend speak like those of Vibey."""
    from storage.message_deliveries import turn_now_iso

    if type(enabled) is not bool or backend not in OTHER_BACKENDS or (enabled and not _ready()):
        raise ValueError('invalid speech setting')
    values = dict(value_json=json.dumps({'enabled': enabled}), updated_at=turn_now_iso())
    conn.execute(insert(state_meta).values(key=_BACKEND + backend, **values).on_conflict_do_update(index_elements=['key'], set_=values))


def chat_apps(conn: Connection) -> bool:
    return bool(enabled_switches(conn, {_CHAT_APPS}))


def set_chat_apps(conn: Connection, enabled: bool) -> None:
    """Internal: whether Sessions of a chat app speak like those of the Web."""
    from storage.message_deliveries import turn_now_iso

    if type(enabled) is not bool or (enabled and not _ready()):
        raise ValueError('invalid speech setting')
    values = dict(value_json=json.dumps({'enabled': enabled}), updated_at=turn_now_iso())
    conn.execute(insert(state_meta).values(key=_CHAT_APPS, **values).on_conflict_do_update(index_elements=['key'], set_=values))


def set_every_session(conn: Connection, enabled: bool) -> None:
    """Internal: whether Sessions that are no partner speak like one, where topics are on."""
    from storage.message_deliveries import turn_now_iso

    if type(enabled) is not bool or (enabled and not _ready()):
        raise ValueError('invalid speech setting')
    values = dict(value_json=json.dumps({'enabled': enabled}), updated_at=turn_now_iso())
    conn.execute(insert(state_meta).values(key=_EVERY_SESSION, **values).on_conflict_do_update(index_elements=['key'], set_=values))


def every_session(conn: Connection) -> bool:
    from storage import topic_list_setting

    # Its own key first: while it is off, every message of an ordinary chat pays for this one read and no more.
    return _EVERY_SESSION in enabled_switches(conn, {_EVERY_SESSION}) and topic_list_setting.enabled(conn)


def held_back(conn: Connection, session_id: str) -> bool:
    """The one question about speaking that still tells a partner from any other Session. It goes out with its key.

    The name alone does not tell: ``ses_vibey`` can be an ordinary chat of the Agent vibey. Only such names ask the catalog.
    """
    return (not (is_partner_topic(session_id) or is_bot_session(conn, session_id))
            and _EVERY_SESSION not in enabled_switches(conn, {_EVERY_SESSION}))


def in_web_chat(conn, session_id) -> bool:
    """A Session of the Web, seen or in the background."""
    s = agent_sessions.c
    row = conn.execute(select(s.scope_id, s.visibility).where(s.id == session_id)).first()
    return bool(row and row.visibility in ('foreground', 'background') and (row.scope_id is None or row.scope_id.startswith('avibe::')))


def chat_app(conn, session_id) -> str | None:
    """The chat app a Session has its chat in."""
    from core.input_source import IM_PLATFORMS

    s = agent_sessions.c
    row = conn.execute(select(s.scope_id, s.visibility).where(s.id == session_id)).first()
    platform = (row.scope_id or '').partition('::')[0] if row and row.visibility in ('foreground', 'background') else ''
    return platform if platform in IM_PLATFORMS else None


def _has_a_chat(conn, session_id) -> bool:
    return in_web_chat(conn, session_id) or (chat_apps(conn) and chat_app(conn, session_id) is not None)


def _learnt_the_old_way(conn, session_id) -> str | None:
    """Whether the last thing its memory knows is that a final message is shown: then the way has changed since, and it is
    told once. So it is again where that was the way for a while in between. A fork knows what it took along.

    ``final``: that was the way. ``asker``: it spoke by send already, and only answered somebody in between who reads
    nothing but the final message. Then the next one is again shown to nobody, but its earlier ones never were.
    """
    from storage.agent_transcript import fork_link

    t, d, m = session_turns.c, message_deliveries.c, messages.c
    until, scripts = None, False
    for _ in range(20):  # A fork of a fork of a fork.
        turns = select(t.id, t.terminal_evidence_json, t.created_at).where(t.session_id == session_id, t.start_receipt_outcome == 'accepted')
        if until is not None:
            turns = turns.where(select(m.id).where(d.id == t.initial_delivery_id, m.id == d.message_id, m.context_seq <= until).exists())
        first = None  # The earliest answer to a script: what was shown since proves nothing.
        for back in range(20):
            last = conn.execute(turns.order_by(t.created_at.desc()).limit(1).offset(back)).first()
            if last is not None and json.loads(last[1]).get('speaks_by_send') is True:
                return 'asker' if scripts else None
            if last is not None and _for_its_asker(conn, last[0]):
                scripts, first = True, last[2]
            elif _showed_finals(conn, session_id, until, first):
                return 'final'
            elif last is None:
                break
        else:
            return 'asker' if scripts else None  # Nobody knows what was before so many: only what is true in any case.
        if not (link := fork_link(conn, session_id)):
            break
        session_id, until = link[0], link[1] if until is None else min(until, link[1])
    return 'final' if scripts else None  # It has only ever answered scripts: then those are its earlier ones.


def _for_its_asker(conn, turn_id) -> bool:
    """A Turn that showed its final message only because its asker reads nothing else."""
    from storage import message_deliveries as store

    return not all_reachable(conn, [row['id'] for row in store.deliveries_for_turn(conn, turn_id)])


#: Runs for whose answer nobody waits, or a Session does, which has an address. Whoever else starts one, a script on the
#: command line or a hook, reads the final message and nothing else.
_NOBODY_WAITS = frozenset({'callback', 'harness_failure_report', 'scheduler', 'vault_secret', 'watch'})


def all_reachable(conn: Connection, delivery_ids: list[str]) -> bool:
    """Whether ``vibe send`` reaches everybody who waits for the answer to these inputs: by facts, never by a name."""
    runs = conn.exec_driver_sql(
        "SELECT r.source_kind, r.source_actor, coalesce(r.post_to, '') || coalesce(r.deliver_key, '') FROM json_each(?) d "
        "CROSS JOIN agent_runs r ON r.delivery_id = d.value", (json.dumps(delivery_ids),)).all()
    return all(not posted and (kind in _NOBODY_WAITS or (kind == 'agent' and actor)) for kind, actor, posted in runs)


def _said_in_a_topic(conn: Connection, delivery_ids: list[str]) -> bool:
    """Whether one of these inputs, or what it goes on with, was said in a topic: no final message can answer there, whoever
    else waits in the same Turn."""
    from storage import message_deliveries as store

    return any(_private(row) for did in delivery_ids if (row := store.get_delivery(conn, did)))


def _private(row) -> bool:
    from storage import message_deliveries as store, quota_continuations

    return bool(row['id'].startswith(store.TOPIC_INPUT) or (store.failure_retry_binding(row) or {}).get('retry_owner_only')
                or any(cut.get('retry_owner_only') for cut in quota_continuations.cuts(row)))


def may_join(conn: Connection, turn_id: str, delivery_ids: list[str]) -> bool:
    """An input whose sender waits for a final message has no place in a Turn that shows none. It gets a Turn of its own."""
    return not marked(conn, turn_id) or all_reachable(conn, delivery_ids)


def snapshot(conn: Connection, session_id: str, backend: str, *, delivery_ids: list[str] = (), topic: bool = False) -> str:
    """Where topics are on a Session speaks by send, in every Turn whose askers that reaches: a final message could not say
    which room it is for.

    ``topic``: the Turn opens with words that waited in one while topics were switched off. They are answered there.
    """
    from storage import topic_list_setting

    if (not backend_speaks(conn, backend) or not (topic or topic_list_setting.enabled(conn)) or held_back(conn, session_id)
            or not _has_a_chat(conn, session_id) or not _ready()
            or not (all_reachable(conn, list(delivery_ids)) or _said_in_a_topic(conn, delivery_ids))):
        return '{}'
    facts = {'speaks_by_send': True}
    if way := _learnt_the_old_way(conn, session_id):
        facts['pending'] = way
    if backend == 'vibey' and slip_enabled(conn):
        facts['slip'] = True
    return json.dumps(facts, separators=(',', ':'))


def speaks(conn: Connection, session_id: str) -> bool:
    """What the next Turn will do. A live Turn keeps the policy it started with (``marked``)."""
    backend = conn.scalar(select(agent_sessions.c.agent_backend).where(agent_sessions.c.id == session_id))
    return snapshot(conn, session_id, backend or 'vibey') != '{}'


def take_transition(conn: Connection, turn: dict) -> dict:
    """The news is told with the input that began the Turn, once it was accepted, and not to a preview."""
    facts = json.loads(turn['terminal_evidence_json'] or '{}')
    news = facts.get('speaks_by_send') is True and facts.get('pending') and not _was_told(conn, turn['id'])
    return {'speaking_transition': facts['pending'] == 'final' or 'again'} if news else {}


def news_above(conn: Connection, turn_id: str, delivery_id: str) -> str | None:
    """What stands above the input a Turn of another backend than Vibey begins with, if the way has changed. Vibey keeps its
    own memory and adds it when the input is taken in; the others keep theirs, and get it with the words."""
    from core.agent_input import SPEAKING_AGAIN_LINE, SPEAKING_TRANSITION_LINE

    turn = conn.execute(select(session_turns.c.backend, session_turns.c.initial_delivery_id).where(session_turns.c.id == turn_id)).first()
    pending = facts(conn, turn_id).get('pending')
    if not turn or turn.backend == 'vibey' or turn.initial_delivery_id != delivery_id or not pending:
        return None
    return SPEAKING_TRANSITION_LINE if pending == 'final' else SPEAKING_AGAIN_LINE


def _showed_finals(conn, session_id, until=None, before=None) -> bool:
    """``until``: only those a fork took along. ``before``: only those from before it began to answer scripts.
    A word that was sent is none, and has no place in the memory of its Session."""
    m, a = messages.c, agent_messages.c
    sent = select(a.number).where(a.room_message_id == m.id, a.sender_turn_id.is_not(None)).exists()
    prior = select(m.id).where(m.session_id == session_id, m.author == 'agent', m.type.in_(('result', 'output')), ~sent)
    if until is not None:
        prior = prior.where(m.context_seq <= until)
    if before is not None:
        prior = prior.where(m.created_at < before)
    return conn.scalar(prior.limit(1)) is not None


def _tells(row) -> bool | str | None:
    """The news this input was told with: True, that the way has changed; ``again``, that it is what it was before."""
    from storage import message_deliveries as store

    return next((e['speaking_transition'] for e in store._history(row['delivery_history_json'])['events']
                 if isinstance(e, dict) and e.get('speaking_transition') in (True, 'again') and e.get('outcome') == 'accepted'), None)


def _was_told(conn, turn_id) -> bool:
    """An input that joins the Turn later does not hear it again."""
    from storage import message_deliveries as store

    return any(_tells(row) for row in store.deliveries_for_turn(conn, turn_id))


def first_input(conn: Connection, message_id: str) -> bool | str:
    from storage import message_deliveries as store

    row = store.get_delivery(conn, message_id)
    return bool(row and row.get('message_id') == message_id) and (_tells(row) or False)


def facts(conn, turn_id):
    if not turn_id:
        return {}
    t = session_turns.c
    return json.loads(conn.scalar(select(t.terminal_evidence_json).where(t.id == turn_id)) or '{}')


def marked(conn: Connection, turn_id: str) -> bool:
    """Read only the exact Turn. Its start receipt can change when native work resumes."""
    return facts(conn, turn_id).get('speaks_by_send') is True


def of_a_shell(conn: Connection, session_id: str) -> str | None:
    """The Turn a command of another backend than Vibey speaks in: the one its Session has running. Only once its program has
    confirmed the start: until then it can turn out never to have begun, and a command left over from before would speak in it."""
    from storage.message_deliveries import active_turn

    turn = active_turn(conn, session_id)
    return turn['id'] if turn and turn['backend'] != 'vibey' and turn['state'] == 'active' and marked(conn, turn['id']) else None


def carry_on(conn: Connection, turn_id: str, speaks: bool) -> None:
    """A Turn its program has begun by itself goes on with the prompt and the shell of the one before, whatever the switch says
    by now. No input stands above it, so no news either."""
    conn.execute(session_turns.update().where(session_turns.c.id == turn_id).values(
        terminal_evidence_json='{"speaks_by_send":true}' if speaks else '{}'))


def keep_slip(conn: Connection, turn_id: str, asked: bool) -> bool:
    """Whether the texts of this Turn are read for a slip: it is on, and the prompt this Turn really has asks for one.

    A prompt still in the cache can be older than the switch. Then a Session's own JSON is its own.
    """
    on = facts(conn, turn_id).get('slip') is True
    if on and not asked:
        from storage.message_deliveries import forget_turn_fact

        forget_turn_fact(conn, turn_id, 'slip')
    return on and asked


def read(engine, tid, key):
    with engine.connect() as conn:
        return facts(conn, tid).get(key) is True


def private_retry(conn: Connection, turn_id: str) -> bool:
    """Only server-owned Delivery history can carry private authority into a retry."""
    from storage import message_deliveries as store

    if not marked(conn, turn_id):
        return False
    turn = store.get_turn(conn, turn_id)
    rows = store.deliveries_for_turn(conn, turn_id)
    if turn['terminal_outcome'] == 'not_written':
        rows = rows + store.historical_initial_deliveries(conn, turn)
    return turn['initial_delivery_id'].startswith(store.TOPIC_INPUT) or any(_private(row) for row in rows)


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
