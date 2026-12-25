"""A controller-local foreground shell binding. The receipt outlives the binding."""
from __future__ import annotations

from contextlib import contextmanager
import json
from secrets import token_hex

from core.agent_core.tools.base import CallInstance

ENV = 'AVIBE_SPEECH_CALL'
_shells: dict[str, tuple[str, CallInstance]] = {}


@contextmanager
def shell_call(env, turn_id, call):
    # Only the controller loop installs/removes bindings. Workers take a single
    # snapshot after acquiring the writer. Never hold a lock across execution.
    token = json.dumps([token_hex(16), call.session_id, call.response_id, call.response_seq, call.tool_call_id])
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


def _identity(token: str) -> CallInstance | None:
    # Untrusted after a restart: enough to check the fingerprint, never to write.
    try:
        _, sid, response, seq, tool = json.loads(token)
        if all(isinstance(s, str) and s for s in (sid, response, tool)) and type(seq) is int:
            return CallInstance(sid, response, seq, tool)
    except (ValueError, TypeError, RecursionError):
        pass
    return None


def _denial(conn, sid, handle, *, stale=False):
    from storage.message_deliveries import active_turn
    from storage.state_switches import enabled_switches
    from storage.agent_session_rows import is_bot_session

    turn = active_turn(conn, sid)
    if turn and json.loads(turn['terminal_evidence_json'] or '{}').get('speaks_by_send') is True:
        return {'ok': False, 'code': 'room_background', 'handle': handle}
    if stale or (not turn and enabled_switches(conn, {'experimental.speaks_by_send.' + sid}) and is_bot_session(conn, sid)):
        return {'ok': False, 'code': 'room_no_live_turn', 'handle': handle}
    return None


def send_room(controller, request) -> dict | None:
    """Return None only for ordinary Agent Run admission. No room failure falls through."""
    from core.bots import bot_handle_for_session_id
    from core.caller_context import caller_context_from_env
    from core.im_reply import Refused
    from core.send_address import AddressError, room_address
    from storage.agent_session_rows import is_partner_topic, reserve_write_lock
    from storage.background import run_update_event_transaction
    from storage.db import get_cached_sqlite_engine

    args = request.arguments
    caller = caller_context_from_env(request.caller_env)
    sid = caller.session_id if caller else None
    handle = bot_handle_for_session_id(sid)
    raw = args['address']
    name, _, suffix = raw.strip().partition('/')
    token = args.get('speech_call')
    call = _identity(token) if token else None
    if call and call.session_id != sid:
        return {'ok': False, 'code': 'room_no_live_turn'}
    if not handle or not (name == handle or is_partner_topic(name)):
        return None
    engine = get_cached_sqlite_engine()
    if not token:
        with engine.connect() as conn:
            return _denial(conn, sid, handle)
    if not call:
        return {'ok': False, 'code': 'room_no_live_turn', 'handle': handle}
    try:
        address = room_address(raw, handle)
    except AddressError:
        return {'ok': False, 'code': 'room_wrong_answer', 'address': name, 'number': suffix}
    if args.get('queue') or args.get('later'):
        return {'ok': False, 'code': 'room_when', 'address': name}
    from core import speech
    from core.workbench_media import prepare_reply_media

    params = (call, name, address.answers, args['message'], args['operation_key'])
    try:
        prepared = prepare_reply_media(args['message']) if token in _shells else None
        with run_update_event_transaction(engine) as conn:
            reserve_write_lock(conn)
            binding = live_shell(token)
            if binding and binding[1] == call:
                saved = speech.speak(conn, *params, prepared=prepared,
                                     quick_replies=getattr(getattr(controller, 'config', None), 'reply_enhancements', True))
            else:
                saved = speech.prior(conn, *params)
                if not saved:
                    return _denial(conn, sid, handle, stale=True)
        return {'ok': True, 'kind': 'room', 'address': name, 'number': saved.number}
    except speech.RoomRefused as exc:
        return {'ok': False, 'code': str(exc), **exc.fields}
    except Refused as exc:
        if str(exc) == 'not_bound':
            return {'ok': False, 'code': 'room_not_found', 'address': name}
        return {'ok': False, 'code': 'room_unavailable'}
