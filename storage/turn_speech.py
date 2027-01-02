"""How a Session speaks to a person: a Turn keeps the policy it started with, even when a restart changes the setting."""
import json
from threading import Lock

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Connection

from modules.agents.catalog import NATIVE_CLI_BACKENDS
from storage.agent_session_rows import is_bot_session, is_partner_topic
from storage.models import agent_messages, agent_sessions, message_deliveries, messages, runtime_records, session_turns, state_meta
from storage.state_switches import switched_off


#: On for everybody since 3.3.0, after a day on the owner's machine each: speaking by ``vibe send`` in every Session of the Web,
#: whatever program runs it, and the closing slip. A key only switches it off, and is the way back for one version.

#: The final message is a slip for the system (``core.closing_slip``). Read with the rest when a Turn starts; off, the prompt is
#: what it was. That lost words come back once does not hang on it.
_SLIP = 'experimental.closing_slip'
#: The Sessions that are no partner. It goes out together with the old way.
_EVERY_SESSION = 'experimental.speaks_by_send.every_session'
#: Each of the other backends has a key of its own. One that is not here has no shell of ours, or takes its prompt only once, and
#: keeps its final message.
OTHER_BACKENDS = NATIVE_CLI_BACKENDS
_BACKEND = 'experimental.speaks_by_send.backend.'
#: Set by Avibe itself where the program that runs here cannot tell a command which chat calls it.
_NAMELESS = 'speaks_by_send.tells_who_calls.'
#: A Session whose chat is in a chat app says its words there. On for everybody since 3.3.0; the key is the way back for one version.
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
    return _SLIP not in switched_off(conn, {_SLIP})


def set_slip(conn: Connection, enabled: bool) -> None:
    """Internal switch of the closing slip, for all at once."""
    from storage.message_deliveries import turn_now_iso

    if type(enabled) is not bool:
        raise ValueError('invalid speech setting')
    values = dict(value_json=json.dumps({'enabled': enabled}), updated_at=turn_now_iso())
    conn.execute(insert(state_meta).values(key=_SLIP, **values).on_conflict_do_update(index_elements=['key'], set_=values))


def backend_speaks(conn: Connection, backend: str) -> bool:
    return backend == 'vibey' or backend in OTHER_BACKENDS and not switched_off(conn, {_BACKEND + backend, _NAMELESS + backend})


def note_program(engine, backend: str, tells_who_calls: bool) -> None:
    """What the program of this backend can do, as it starts. Nothing is written where that is known."""
    from storage.agent_session_rows import reserve_write_lock
    from storage.message_deliveries import turn_now_iso

    key = _NAMELESS + backend
    with engine.connect() as conn:
        if _on(conn, key) == tells_who_calls:
            return
    with engine.begin() as conn:
        reserve_write_lock(conn)
        values = dict(value_json=json.dumps({'enabled': tells_who_calls}), updated_at=turn_now_iso())
        conn.execute(insert(state_meta).values(key=key, **values).on_conflict_do_update(index_elements=['key'], set_=values))


def set_backend(conn: Connection, backend: str, enabled: bool) -> None:
    """Internal: whether the Sessions of this backend speak like those of Vibey."""
    from storage.message_deliveries import turn_now_iso

    if type(enabled) is not bool or backend not in OTHER_BACKENDS or (enabled and not _ready()):
        raise ValueError('invalid speech setting')
    values = dict(value_json=json.dumps({'enabled': enabled}), updated_at=turn_now_iso())
    conn.execute(insert(state_meta).values(key=_BACKEND + backend, **values).on_conflict_do_update(index_elements=['key'], set_=values))


def chat_apps(conn: Connection) -> bool:
    return _on(conn, _CHAT_APPS)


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


def _on(conn: Connection, key: str) -> bool:
    return not switched_off(conn, {key})


def every_session(conn: Connection) -> bool:
    return _on(conn, _EVERY_SESSION)


def _a_partners(conn: Connection, session_id: str) -> bool:
    return is_partner_topic(session_id) or is_bot_session(conn, session_id)


def keeps_topics(conn: Connection, session_id: str, backend: str) -> bool:
    """Whether what was cut in a partner's topic may go on here. A partner that has become an ordinary chat again is shared like
    any other, and it can speak by ``vibe send`` all the same."""
    return _a_partners(conn, session_id) and speaks_in_snapshot(snapshot(conn, session_id, backend))


def held_back(conn: Connection, session_id: str) -> bool:
    """The one question about speaking that still tells a partner from any other Session. It goes out with its key.

    The name alone does not tell: ``ses_vibey`` can be an ordinary chat of the Agent vibey. Only such names ask the catalog.
    """
    return not _a_partners(conn, session_id) and not every_session(conn)


def in_web_chat(conn, session_id) -> bool:
    """A Session of the Web, seen or in the background."""
    s = agent_sessions.c
    row = conn.execute(select(s.scope_id, s.visibility).where(s.id == session_id)).first()
    return bool(row and row.visibility in ('foreground', 'background') and (row.scope_id is None or row.scope_id.startswith('avibe::')))


def in_background(conn, session_id) -> bool:
    return conn.scalar(select(agent_sessions.c.visibility).where(agent_sessions.c.id == session_id)) == 'background'


def chat_app(conn, session_id) -> str | None:
    """The chat app a Session has its chat in. One in the background has nobody there."""
    from core.input_source import IM_PLATFORMS

    s = agent_sessions.c
    row = conn.execute(select(s.scope_id, s.visibility).where(s.id == session_id)).first()
    platform = (row.scope_id or '').partition('::')[0] if row and row.visibility == 'foreground' else ''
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
    return not _without_address(conn, delivery_ids, 'delivery_id')


def reads_the_final_message(conn: Connection, run_ids: list[str]) -> list[str]:
    """Those of these Runs whose asker has nothing else to read: a script on the command line has no address. It can come into
    a Turn that speaks only where a program is still at work in the background (``_as_before``)."""
    return _without_address(conn, run_ids, 'id')


def posted(conn: Connection, run_ids: list[str]) -> bool:
    """Whether one of these Runs was told to post its result (``post_to``, ``deliver_key``). Every Run has a place it would go to."""
    return conn.exec_driver_sql("SELECT 1 FROM json_each(?) d CROSS JOIN agent_runs r ON r.id = d.value "
                                "WHERE coalesce(r.post_to, '') || coalesce(r.deliver_key, '') <> '' LIMIT 1", (json.dumps(run_ids),)).scalar() is not None


def _without_address(conn: Connection, ids: list[str], column: str) -> list[str]:
    runs = conn.exec_driver_sql(
        "SELECT r.id, r.source_kind, r.source_actor, coalesce(r.post_to, '') || coalesce(r.deliver_key, ''), "
        "CASE WHEN r.source_kind = 'cli' AND json_valid(r.metadata_json) THEN json_type(r.metadata_json, '$.no_reply') = 'true' END "
        f"FROM json_each(?) d CROSS JOIN agent_runs r ON r.{column} = d.value", (json.dumps(ids),)).all()
    # A command-line letter can waive its answer. An explicit destination still needs the result.
    return [run for run, kind, actor, posted, waived in runs if posted or not (waived or kind in _NOBODY_WAITS or (kind == 'agent' and actor))]


def final_is_read(conn: Connection, session_id: str, sources: list[dict]) -> dict[str, str]:
    """The fact for the line of an input that has no address, in a Session that otherwise speaks with ``vibe send``: its Turn has
    the old way, and the Session remembers the other one. In the background the user sees none of its messages come in."""
    from core.speaking_texts import FINAL_IS_ITS_ANSWER, FINAL_IS_SEEN, FINAL_IS_THE_ANSWER

    asked = {str(spec.get('task_execution_id')): spec.get('source_kind') == 'cli' and spec.get('no_reply') is not True for spec in sources}
    without = reads_the_final_message(conn, list(asked)) if asked else []
    if not without or posted(conn, without) or not speaks_otherwise(conn, session_id):
        return {}
    if in_background(conn, session_id):
        return {run: FINAL_IS_THE_ANSWER for run in without if asked[run]}
    return {run: FINAL_IS_ITS_ANSWER if asked[run] else FINAL_IS_SEEN for run in without}


def shows_its_final_message(conn: Connection, session_id: str, turn_id: str) -> bool:
    """Whether the user reads the final message of this unmarked Turn, in a Session that otherwise speaks with ``vibe send`` or
    did so before a switch was turned back: it goes on as it remembers. The result of a Run can be posted somewhere else instead."""
    from storage import message_deliveries as store

    without = _without_address(conn, [row['id'] for row in store.deliveries_for_turn(conn, turn_id)], 'delivery_id')
    # Of a Turn that has heard only a topic nobody is shown the final message, whatever holds its way.
    return ((speaks_otherwise(conn, session_id) or _has_spoken(conn, session_id))
            and not (without and posted(conn, without)) and not store.topic_only(conn, turn_id))


def _has_spoken(conn: Connection, session_id: str) -> bool:
    """Whether this Session ever said something in its own chat with ``vibe send``, or one it was forked from: it remembers that as
    its own. By the pair of who wrote to whom, so its letters to others, thousands of them, are not looked at. One to itself is not
    that, nor a final message with a number: only what the command said carries its Turn."""
    from storage.agent_transcript import _ancestry

    a = agent_messages.c
    return any(conn.scalar(select(a.number).where(
        a.sender_session_id == member, a.receiver_session_id == member,
        a.room_message_id.is_not(None), a.sender_turn_id.is_not(None)).limit(1)) is not None for member, _ in _ancestry(conn, session_id))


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
    if backend != 'vibey' and _runs_on(conn, session_id):
        return _as_before(conn, session_id)
    from_topic = topic or _said_in_a_topic(conn, list(delivery_ids))
    if (not _speaks(conn, session_id, backend)
            or not (all_reachable(conn, list(delivery_ids)) or from_topic)):
        return json.dumps({'partner_private': True}, separators=(',', ':')) if from_topic else '{}'
    facts = {'speaks_by_send': True}
    if from_topic and not _a_partners(conn, session_id):
        facts['partner_private'] = True
    if way := _learnt_the_old_way(conn, session_id):
        facts['pending'] = way
    if slip_enabled(conn):
        facts['slip'] = True
    return json.dumps(facts, separators=(',', ':'))


def _speaks(conn: Connection, session_id: str, backend: str) -> bool:
    return bool(backend_speaks(conn, backend) and not held_back(conn, session_id)
                and _has_a_chat(conn, session_id) and _ready())


def begun_by_its_program(conn: Connection, turn_id: str) -> bool:
    """Nobody asked for this Turn: something its program had in the background is done, or it had set itself an alarm."""
    return conn.exec_driver_sql("""SELECT m.type FROM session_turns t JOIN message_deliveries d ON d.id=t.initial_delivery_id
        JOIN messages m ON m.id=d.message_id WHERE t.id=?""", (turn_id,)).scalar() == 'agent_initiated'


def _runs_on(conn: Connection, session_id: str) -> bool:
    """Whether something the program of this Session has started in the background still runs. Such a program is not started
    anew for the next Turn: that would end the work. So it keeps the prompt and the shell it has."""
    from storage.session_activities import ACTIVITY_RECORD_TYPE

    rows = conn.execute(select(runtime_records.c.record_type, runtime_records.c.payload_json).where(
        runtime_records.c.scope_id.is_(None), runtime_records.c.session_anchor == session_id)).all()
    return any(row.record_type == ACTIVITY_RECORD_TYPE and json.loads(row.payload_json or '{}').get('phase') == 'active' for row in rows)


#: One step back in ix_session_turns_session_created: it runs while the writer's lock is held, and a chat has thousands of Turns.
LAST_TURN = ("SELECT id FROM session_turns WHERE session_id=? AND +state IN ('active','terminal') AND +started_at IS NOT NULL "
             "ORDER BY created_at DESC, id DESC LIMIT 1")


def _as_before(conn: Connection, session_id: str) -> str:
    """The way of the Turn before, whatever the switch says and whoever asks. It takes effect once that work is over."""
    last = conn.exec_driver_sql(LAST_TURN, (session_id,)).scalar()
    return as_it_goes_on(facts(conn, last))


def as_it_goes_on(before: dict) -> str:
    """Of the facts of a Turn those that hold for one its program goes on in: how it speaks, and what its last message is."""
    kept = {key: True for key in ('speaks_by_send', 'slip') if before.get('speaks_by_send') is True and before.get(key) is True}
    if before.get('partner_private') is True:
        kept['partner_private'] = True
    return json.dumps(kept, separators=(',', ':'))


def speaks_in_snapshot(raw: str) -> bool:
    """Whether a ``snapshot()`` payload actually enables ``speaks_by_send`` (not privacy-only ``partner_private``)."""
    try:
        return json.loads(raw).get('speaks_by_send') is True
    except (TypeError, ValueError):
        return False


def speaks(conn: Connection, session_id: str) -> bool:
    """What the next Turn will do. A live Turn keeps the policy it started with (``marked``)."""
    return speaks_in_snapshot(snapshot(conn, session_id, _backend(conn, session_id)))


def speaks_otherwise(conn: Connection, session_id: str) -> bool:
    """What this Session does as a rule: also while work of its program in the background holds the way of the Turn before."""
    return _speaks(conn, session_id, _backend(conn, session_id))


def _backend(conn: Connection, session_id: str) -> str:
    return conn.scalar(select(agent_sessions.c.agent_backend).where(agent_sessions.c.id == session_id)) or 'vibey'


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


def of_a_shell(conn: Connection, session_id: str) -> tuple[str | None, bool]:
    """The Turn a command of another backend than Vibey speaks in: the one its Session has running, and whether it may already.
    Only once its program has confirmed the start: until then the Turn can turn out never to have begun, and a command left
    over from before would speak in it."""
    from storage.message_deliveries import active_turn

    turn = active_turn(conn, session_id)
    if not turn or turn['backend'] == 'vibey' or not marked(conn, turn['id']):
        return None, False
    return turn['id'], turn['state'] == 'active'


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

    if not facts(conn, turn_id).keys() & {'speaks_by_send', 'partner_private'}:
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
