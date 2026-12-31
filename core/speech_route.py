"""A controller-local foreground shell binding. The receipt outlives the binding."""
from __future__ import annotations

from contextlib import contextmanager
import json
from secrets import token_hex
import time

from core.agent_core.tools.base import CallInstance

ENV = 'AVIBE_SPEECH_CALL'
#: What every shell of another backend than Vibey carries. Nobody can tell there which command belongs to which step, so a
#: word belongs to the Turn its Session has running, also that of a process in the background (Product, 2026-12-27).
TURN = 'turn'
#: A word that is committed and still has to go out to its chat app (``carry``).
OUTWARD = 'outward'
#: In seconds. A program that runs a command has begun; only the record of it can be a moment behind.
_START_CONFIRMED_WITHIN = 5.0
#: Before the token of a shell in a Turn whose final message is what the user reads. It opens the rooms of chat apps and nothing else.
ROOMS_ONLY = 'rooms:'
#: What a command waits for where nothing runs.
ALONE = object()
_shells: dict[str, tuple[str, CallInstance]] = {}


@contextmanager
def shell_call(env, turn_id, call, *, to_user=True):
    # Only the controller loop installs/removes bindings. Workers take a single
    # snapshot after acquiring the writer. Never hold a lock across execution.
    token = ('' if to_user else ROOMS_ONLY) + json.dumps(
        [token_hex(16), call.session_id, call.response_id, call.response_seq, call.tool_call_id])
    from storage import turn_speech

    turn_speech.begin_call(turn_id, call)
    _shells[token] = (turn_id, call)
    try:
        yield {**env, ENV: token}
    finally:
        _shells.pop(token, None)
        turn_speech.end_call(turn_id, call)


def release_shell(env):
    _shells.pop(env.get(ENV), None)


def live_shell(token):
    binding = _shells.get(token)
    if binding:
        from storage.turn_speech import live_call
        if live_call(*binding):
            return binding
    return None


def _call_of(engine, token, sid, key) -> tuple[str | None, CallInstance | None]:
    """The command's token and the call it stands for; the token alone is a command that came in no Turn it could speak in.

    One of another backend speaks in the Turn its Session has running; asked again with the same key, in the one it has spoken
    in. Its first command can be quicker than the record of the start, so it waits a moment for that, and for no other Turn:
    also not for one he begins meanwhile, where nothing was running.
    """
    if token != TURN:
        return token, _identity(token) if token else None
    if not (sid and key):
        return TURN, None
    from storage import turn_speech

    until, waits_for = time.monotonic() + _START_CONFIRMED_WITHIN, None
    while True:
        with engine.connect() as conn:
            spoke_in = conn.exec_driver_sql(
                'SELECT sender_turn_id FROM agent_messages WHERE operation_key=? AND sender_session_id=?', (key, sid)).scalar()
            turn, confirmed = (spoke_in, True) if spoke_in else turn_speech.of_a_shell(conn, sid)
            if turn and waits_for == ALONE and not turn_speech.begun_by_its_program(conn, turn):
                return TURN, None
        if turn != (waits_for or turn) and waits_for != ALONE:
            return TURN, None
        if confirmed:
            return TURN, CallInstance(sid, turn, None, key)
        if time.monotonic() > until:
            return TURN, None
        waits_for = turn or ALONE  # Nothing runs: only a program that goes on by itself can be about to begin a Turn.
        time.sleep(0.1)


def _identity(token: str) -> CallInstance | None:
    # Untrusted after a restart: enough to check the fingerprint, never to write.
    try:
        _, sid, response, seq, tool = json.loads(token.removeprefix(ROOMS_ONLY))
        if all(isinstance(s, str) and s for s in (sid, response, tool)) and type(seq) is int:
            return CallInstance(sid, response, seq, tool)
    except (ValueError, TypeError, RecursionError):
        pass
    return None


def _denial(conn, sid, handle, *, stale=False, own=False):
    from storage import turn_speech
    from storage.message_deliveries import active_turn

    turn = active_turn(conn, sid)
    if turn and json.loads(turn['terminal_evidence_json'] or '{}').get('speaks_by_send') is True:
        return {'ok': False, 'code': 'room_background', 'handle': handle}
    if stale or (not turn and turn_speech.speaks(conn, sid)):
        return {'ok': False, 'code': 'room_no_live_turn', 'handle': handle}
    if own and turn and turn_speech.shows_its_final_message(conn, sid, turn['id']):
        # Its other Turns speak this way. Taken as a letter, the words would come back to itself, and he would never see them.
        return {'ok': False, 'code': 'room_final_is_read', 'handle': handle, **({'background': True} if turn_speech.in_background(conn, sid) else {})}
    return None


def _whose(engine, topic) -> str | None:
    """The partner who speaks in this topic, told to the owner's Agents alone."""
    from storage import project_access_service as access, rooms
    from storage.agent_session_rows import bot_handle_for_session
    from vibe.authorization import default_authorization_context

    with engine.connect() as conn:
        if access.can_read_partner_topic(conn, default_authorization_context()):
            person = rooms.person_of(conn, topic)
            return bot_handle_for_session(conn, person) if person else None
    return None


def send_room(controller, request) -> dict | None:
    """Return None only for ordinary Agent Run admission. No room failure falls through."""
    from core.caller_context import caller_context_from_env
    from core.send_address import AddressError, room_address
    from storage import rooms
    from storage.agent_session_rows import is_bot_session, is_partner_topic
    from storage.db import get_cached_sqlite_engine

    args = request.arguments
    caller = caller_context_from_env(request.caller_env)
    sid = caller.session_id if caller else None
    raw = args['address']
    name, _, suffix = raw.strip().partition('/')
    engine = get_cached_sqlite_engine()
    with engine.connect() as conn:
        handle = rooms.address_of(sid, conn=conn) if sid else None
        in_own_room = bool(rooms.spoken_in(sid, name, conn=conn)) if sid else False
        if name == sid != handle and not is_bot_session(conn, sid):
            name, raw = handle, handle + raw.strip()[len(sid):]
            in_own_room = bool(rooms.spoken_in(sid, name, conn=conn))
    token, call = _call_of(engine, args.get('speech_call'), sid, args.get('operation_key'))
    if call and call.session_id != sid:
        return {'ok': False, 'code': 'room_no_live_turn'}
    todo = args.get('todo')
    if '::' in name:
        return {'ok': False, 'code': 'todo_elsewhere'} if todo else _to_a_room(engine, sid, handle, token, call, name, suffix, args)
    if token and token.startswith(ROOMS_ONLY):
        token = call = None
    if is_partner_topic(name) and (other := _whose(engine, name)) not in (None, handle):
        return {'ok': False, 'code': 'room_of_another', 'address': name, 'handle': other}
    if not in_own_room:
        if call and name == sid and (token == TURN or live_shell(token)) and not (args.get('queue') or args.get('later')):
            # In every command's environment this name stands ready. The words came back to the partner, and he heard nothing. One that
            # has gone to the background has no user to speak to: there it stays a letter to itself.
            return {'ok': False, 'code': 'room_yourself', 'address': name, 'handle': handle}
        return None  # Another Session, or nobody: a letter.
    if not token and caller.is_a_definitions_command and name == handle:
        return None  # A script says nothing to a person. Its words wake the Session it belongs to, as they always have.
    if not token:
        with engine.connect() as conn:
            return _denial(conn, sid, handle, own=name != handle or not (args.get('queue') or args.get('later')))
    if not call:
        with engine.connect() as conn:
            read = _denial(conn, sid, handle, own=True) or {}
        return read if read.get('code') == 'room_final_is_read' else {'ok': False, 'code': 'room_no_live_turn', 'handle': handle}
    try:
        address = room_address(raw, handle)
    except AddressError:
        return {'ok': False, 'code': 'room_wrong_answer', 'address': name, 'number': suffix}
    if args.get('queue') or args.get('later'):
        return {'ok': False, 'code': 'room_when', 'address': name}
    params = (call, name, address.answers, args['message'], args['operation_key'])
    # Where a Turn came from only the Turn at work knows: a thread, a direct chat, or the page.
    live = getattr(getattr(controller, 'session_turns', None), 'in_flight', {}).get(sid)
    there = (live.logical_turn_id, live.context.platform) if live and live.context else None
    return _spoken(engine, handle, token, call, args['message'],
                   lambda speech, conn, prepared: speech.speak(
                       conn, *params, prepared=prepared, reopen=args.get('reopen', False), there=there, todo=todo,
                       quick_replies=getattr(getattr(controller, 'config', None), 'reply_enhancements', True)),
                   lambda speech, conn: speech.prior(conn, *params), live.context if there else None)


def _to_a_room(engine, sid, handle, token, call, name, suffix, args) -> dict | None:
    """A partner speaks in a room of a chat app bound to it, by the address in the line above what was said there."""
    from core.im_reply import Refused, destination, parse_room
    from storage.agent_session_rows import is_bot_session
    from storage.message_deliveries import active_turn

    with engine.connect() as conn:
        if not sid or not is_bot_session(conn, sid):
            return None  # Nobody else has such rooms.
        turn = active_turn(conn, sid)
    late = {'ok': False, 'code': 'room_background', 'handle': name} if turn else {'ok': False, 'code': 'room_no_live_turn', 'handle': handle}
    if not call:
        return late
    wrong = {'ok': False, 'code': 'room_wrong_answer', 'address': name, 'number': suffix}
    if suffix and not (suffix.isdecimal() and 0 < int(suffix) < 2**63):
        return wrong
    if args.get('queue') or args.get('later'):
        return {'ok': False, 'code': 'room_when', 'address': name}
    number = int(suffix) if suffix else None
    try:
        room = parse_room(name)
        destination(engine, sid, room, None)  # Before anything is kept. Asked again before every part (``send_to_room``).
    except Refused:
        return {'ok': False, 'code': 'room_not_bound', 'address': name}
    said = _spoken(engine, handle, token, call, args['message'],
                   lambda speech, conn, prepared: speech.speak_in_app(conn, call, room, number, args['message'], args['operation_key'], prepared=prepared),
                   lambda speech, conn: speech.prior(conn, call, name, number, args['message'], args['operation_key']))
    code = (said or {}).get('code', '')
    if said is None or code in ('room_background', 'room_no_live_turn'):
        return late
    return wrong if code == 'room_wrong_answer' else {'address': name, **said}


def _spoken(engine, handle, token, call, text, say, found, context=None) -> dict:
    """Words of a foreground command: ``say`` while its call lives, later only ``found``, what it said already."""
    from core import speech
    from core.im_reply import Refused
    from core.workbench_media import prepare_reply_media
    from storage import turn_speech
    from storage.agent_session_rows import reserve_write_lock
    from storage.background import run_update_event_transaction

    try:
        prepared = prepare_reply_media(text) if token == TURN or token in _shells else None
        with run_update_event_transaction(engine) as conn:
            reserve_write_lock(conn)
            # ``say`` asks itself whether the Turn still runs; a command of Vibey has to be running too.
            if token == TURN or ((binding := live_shell(token)) and binding[1] == call):
                word = say(speech, conn, prepared)
            elif not (word := found(speech, conn)):
                return _denial(conn, call.session_id, handle, stale=True)
            new = [row for row in conn.info[speech.SPOKEN] if row.get(speech.TO_CARRY)]
            said = {'ok': True, 'kind': 'room', 'address': word.ref.rpartition('/')[0], 'number': word.number,
                    **({'instead': word.instead} if word.instead else {})}
            if not new and (became := speech.became_of(conn, word.message_id)):
                return {**said, **became} if became['ok'] else became
        return {**said, OUTWARD: (new[0], context)} if new else said
    except speech.RoomRefused as exc:
        return {'ok': False, 'code': str(exc), **exc.fields}
    except Refused as exc:
        return {'ok': False, 'code': str(exc) if str(exc).startswith('room_') else 'room_unavailable'}


async def carry(controller, answer: dict) -> dict:
    """Send what ``send_room`` has committed for a chat app, and say whether it got there."""
    from core import speech
    from storage.db import get_cached_sqlite_engine

    (row, context), engine = answer.pop(OUTWARD), get_cached_sqlite_engine()
    room = row[speech.TO_CARRY]
    if room is True:
        became = await speech.send_out(controller, engine, row, context)
    else:
        became = {'address': answer['address'], **await speech.send_to_room(controller, engine, row, *room)}
    return {**answer, **became} if became['ok'] else became


def ask_to_end(engine, sid, handle, args, *, room, sentence, language) -> dict:
    """``vibe topic end``: the question to the user, on his to-do list, or nothing."""
    from core import topic_ending

    text, todo = topic_ending.question(sentence, language)
    token, call = _call_of(engine, args.speech_call, sid, args.operation_key)
    if token and token.startswith(ROOMS_ONLY):
        token = call = None  # As in ``open_topic``.
    if not call or call.session_id != sid:
        with engine.connect() as conn:
            return _denial(conn, sid, handle, own=True) or {'ok': False, 'code': 'room_no_live_turn', 'handle': handle}

    def ask(speech, conn, prepared):
        if saved := speech.prior(conn, call, room, None, text, args.operation_key):
            return saved
        topic_ending.make_way(conn, room)
        return speech.speak(conn, call, room, None, text, args.operation_key, prepared=prepared, quick_replies=False, todo=todo)

    try:
        return _spoken(engine, handle, token, call, text, ask,
                       lambda speech, conn: speech.prior(conn, call, room, None, text, args.operation_key))
    except topic_ending.NotNow as exc:
        return {'ok': False, 'code': str(exc), **exc.fields}


def open_topic(engine, sid, handle, args, *, project_id, quick_replies, language) -> dict:
    """``vibe topic new``: the topic and its first words, or neither."""
    token, call = _call_of(engine, args.speech_call, sid, args.operation_key)
    if token and token.startswith(ROOMS_ONLY):
        token = call = None  # A shell that speaks in rooms of chat apps alone, as in ``send_room``.
    if not call or call.session_id != sid:
        with engine.connect() as conn:
            return _denial(conn, sid, handle, own=True) or {'ok': False, 'code': 'room_no_live_turn', 'handle': handle}
    return _spoken(engine, handle, token, call, args.message,
                   lambda speech, conn, prepared: speech.open_topic(
                       conn, call, args.title, project_id, args.message, args.operation_key,
                       language=language, prepared=prepared, quick_replies=quick_replies),
                   lambda speech, conn: speech.opened(conn, call, args.message, args.operation_key))
