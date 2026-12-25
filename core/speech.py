"""Committed partner speech. One writer, independent of Turn settlement."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Literal

from sqlalchemy.engine import Connection

from core.agent_core.tools.base import CallInstance
from core.bots import bot_handle_for_session_id
from core.im_reply import Refused, room_message_id
from core.message_output import DEFAULT_RESULT_MAX_CHARS
from core.reply_enhancer import process_reply, strip_silent_blocks
from storage import context_visibility, message_deliveries as deliveries, messages_service, topic_list_setting
from storage.agent_session_rows import is_partner_topic, reserve_write_lock, visible_bot_session_agent_id
from storage.room_numbers import WORD_TYPES, number_for


@dataclass(frozen=True)
class Spoken:
    kind: Literal['room', 'session']
    destination: str
    message_id: str | None
    number: int
    context_seq_of_the_call: int
    answers: int | None
    ref: str


def _word(sid, mid, number, seq, answers):
    address = bot_handle_for_session_id(sid) or sid
    return Spoken('room' if mid else 'session', sid, mid, number, seq, answers, f'{address}/{number}')


def spoken(conn: Connection, turn_id: str) -> list[Spoken]:
    rows = conn.exec_driver_sql('''SELECT receiver_session_id, room_message_id, number, call_seq, answers
        FROM agent_messages WHERE sender_turn_id=? ORDER BY number''', (turn_id,)).all()
    return [_word(*row) for row in rows]


class RoomRefused(Refused):
    def __init__(self, code, **fields):
        super().__init__(code)
        self.fields = fields


def _reference(conn, sid, target, *, native):
    if target is None:
        return None, None
    requested = target
    if type(target) is int and 0 < target < 2**63:
        native = False
        target = conn.exec_driver_sql('''SELECT room_message_id FROM agent_messages
            WHERE number=? AND receiver_session_id=? AND held_state='room' ''', (target, sid)).scalar()
    error = RoomRefused('room_wrong_answer', address=bot_handle_for_session_id(sid) or sid, number=requested)
    if not isinstance(target, str) or not target:
        raise error
    field = 'native_message_id' if native else 'id'
    row = conn.exec_driver_sql(f'''SELECT id, type, context_seq FROM messages WHERE {field}=? AND session_id=?
        AND platform='avibe' AND scope_id IS NULL AND coalesce(json_extract(metadata_json,'$.delivery_suppressed'),0)=0''',
        (target, sid)).first()
    if not row or row.type not in WORD_TYPES or row.id.startswith(deliveries.TOPIC_INPUT):
        raise error
    with context_visibility.scope(conn, sid) as mask:
        if mask and not mask.message(sid, row.id, row.context_seq):
            raise error
    return row.id, number_for(conn, sid, row.id)


def _live(conn, turn_id, call):
    from core.restart_resume import stop_requested
    from storage import turn_speech

    turn = deliveries.active_turn(conn, call.session_id)
    if turn_id and turn and turn['id'] == turn_id and turn_speech.marked(conn, turn_id):
        # A lookup alone is not a request to interrupt. Preserve explicit
        # control modes and cancellation requests on the Turn's Runs.
        if turn.get('control_state') == 'reconciling' and not turn.get('control_mode'):
            turn = dict(turn, control_state=None)
        if stop_requested(conn, turn):
            raise RoomRefused('room_stopped')
        if turn_speech.live_call(turn_id, call):
            return
    raise RoomRefused('room_no_live_turn', handle=bot_handle_for_session_id(call.session_id))


def _topic(conn, call, turn, sid, text, native, prepared, parent=None):
    from core import partner_topics

    rows = deliveries.deliveries_for_turn(conn, turn) if turn else []
    seq = call.response_seq
    inputs = {did for did in partner_topics.addressed(rows).get(sid, ())
              if (partner_topics._heard(conn, did) or seq) < seq}
    change = partner_topics._answer(conn, sid, call.session_id, inputs, text, native=native,
                                    prepared=prepared, answer_to=parent)
    if not change:
        raise Refused('not_bound')
    return change


def _main(conn, sid, agent, parsed, native, prepared, parent, turn):
    from core.message_mirror import _session_row
    from core.workbench_media import rewrite_agent_media
    from storage import assistant_history, message_revisions
    from storage.revision_display import Projection

    body = rewrite_agent_media(conn, scope_id=None, session_id=sid, text=parsed.text, prepared=prepared) if parsed.files else parsed.text
    session = _session_row(conn, sid)
    metadata = {'author_agent_id': agent, 'author_backend': session['agent_backend'], 'turn_id': turn}
    author_id, name = assistant_history.mirror_author(conn, agent, session['agent_name'], session['agent_backend'])
    content = {'kind': 'result'}
    if parsed.buttons:
        content['quick_replies'] = [b.text for b in parsed.buttons]
    if parent:
        metadata['answer_to'] = parent
    row = messages_service.append(conn, scope_id=None, session_id=sid, platform='avibe', author='agent',
        author_id=author_id, author_name=name, message_type='result', source='agent',
        text=body, content=content, metadata=metadata, native_message_id=native)
    if author_id and name is None:
        row['author_display_state'] = 'removed'
    display = message_revisions.receipt(conn, row, final=True, committed=False, files=bool(parsed.files),
                                        secrets=bool(parsed.secret_requests), author_id=agent, turn_token=turn)
    if display:
        row.update(Projection(conn).take(display, sid, row['type']))
    conn.exec_driver_sql('UPDATE agent_sessions SET last_active_at=?, updated_at=? WHERE id=?',
                         (row['created_at'], row['created_at'], sid))
    return sid, None, row


def _fingerprint(caller, address, number, text):
    identity = json.dumps([caller.response_id, caller.response_seq, caller.tool_call_id, address, number, text], separators=(',', ':'))
    return hashlib.sha256(identity.encode()).hexdigest()


def prior(conn, caller, address, number, text, key) -> Spoken | None:
    """Receipt only, including after a Stop, archive, or controller handover."""
    saved = conn.exec_driver_sql('''SELECT receiver_session_id, number, room_message_id, call_seq, answers, fingerprint
        FROM agent_messages WHERE operation_key=? AND sender_session_id=?''', (key, caller.session_id)).one_or_none()
    if not saved:
        return None
    if not saved.room_message_id or saved.fingerprint != _fingerprint(caller, address, number, text):
        raise RoomRefused('room_unavailable')
    return _word(saved.receiver_session_id, saved.room_message_id, saved.number, saved.call_seq, saved.answers)


def _after_word(conn, turn, sid, seq):
    from core import speech_debts

    speech_debts.after_word(conn, turn, sid, seq)


def _rest(conn, tid, call):
    from storage.turn_speech import set_rest

    set_rest(conn, tid, True, call=call)


def speak(conn: Connection, caller: CallInstance, address: str, number: int | str | None, text: str,
          key: str, *, native: str | None = None, prepared=None, quick_replies=True) -> Spoken | None:
    """Use run_update_event_transaction. A legacy reply already owns its receipt."""
    from core import partner_topics

    reserve_write_lock(conn)
    source = caller.session_id
    if native is None and (saved := prior(conn, caller, address, number, text, key)):
        return saved
    turn = conn.exec_driver_sql('''SELECT json_extract(metadata_json,'$.turn_id') FROM messages
        WHERE id=? AND session_id=? AND context_seq=? AND author='agent' ''',
        (caller.response_id, source, caller.response_seq)).scalar()
    if native is not None:
        # No new live-Turn, transcript or numbering prerequisite for old replies.
        marked = turn and conn.exec_driver_sql('''SELECT json_extract(terminal_evidence_json,'$.speaks_by_send')
            FROM session_turns WHERE id=?''', (turn,)).scalar()
        if not marked:
            if number and not conn.exec_driver_sql('SELECT id FROM messages WHERE session_id=? AND native_message_id=?',
                                                   (address, number)).first():
                raise Refused('unknown_reply_to')
            partner_topics._defer(conn, _topic(conn, caller, turn, address, text, native, prepared))
            return None
    from storage import turn_speech

    handle = bot_handle_for_session_id(source)
    agent = visible_bot_session_agent_id(conn, source)
    main = address == handle and native is None
    sid = source if main else address
    if not agent or not (main or is_partner_topic(sid)):
        raise RoomRefused('room_not_found', address=address)
    if not main:
        binding = conn.exec_driver_sql('''SELECT status, json_extract(metadata_json,'$.partner_agent_id') AS partner
            FROM agent_sessions WHERE id=? AND visibility='topic' ''', (sid,)).first()
        if not binding or binding.partner != agent:
            raise RoomRefused('room_not_found', address=address)
    if not key or partner_topics.PENDING not in conn.info:
        raise RoomRefused('room_unavailable')
    fingerprint = _fingerprint(caller, address, number, text)
    _live(conn, turn, caller)
    if not main and native is None:
        if binding.status != 'active':
            raise RoomRefused('room_archived', address=address)
        if not topic_list_setting.enabled(conn):
            raise RoomRefused('room_not_found', address=address)
    parent, answers = _reference(conn, sid, number, native=native is not None)
    if len(text) > DEFAULT_RESULT_MAX_CHARS:
        raise RoomRefused('room_too_long', count=len(text), limit=DEFAULT_RESULT_MAX_CHARS)
    if strip_silent_blocks(text) != text:
        raise RoomRefused('room_silent')
    parsed = process_reply(text, keep_file_links=True, include_quick_replies=quick_replies if main else True)
    if not main and parsed.secret_requests:
        raise RoomRefused('room_secret_request', address=address, handle=handle)
    if not parsed.text.strip():
        raise RoomRefused('empty_message')
    for link in parsed.files:
        if not (prepared or {}).get(link.path):
            raise RoomRefused('room_file_refused', file=link.path, reason='unavailable')
    seq = caller.response_seq
    mid = native or room_message_id(seq)
    change = (_main(conn, sid, agent, parsed, mid, prepared, parent, turn) if main else
              _topic(conn, caller, turn, sid, text, mid, prepared, parent))
    row = change[2]
    if not row or row['type'] != 'result' or not (assigned := row.get('number')):
        raise RoomRefused('room_unavailable')
    if parsed.files:
        for link in process_reply(row['text'], keep_file_links=True).files:
            raise RoomRefused('room_file_refused', file=link.path, reason='not_registered')
    stamped = conn.exec_driver_sql('''UPDATE agent_messages SET sender_turn_id=?, call_seq=?, operation_key=?,
        fingerprint=?, answers=? WHERE number=? AND receiver_session_id=? AND room_message_id=?
        AND sender_session_id=? AND operation_key IS NULL''',
        (turn, seq, key, fingerprint, answers, assigned, sid, row['id'], source))
    if stamped.rowcount != 1:
        raise RoomRefused('room_unavailable')
    turn_speech.optional(conn, _rest, turn, caller)
    turn_speech.optional(conn, _after_word, turn, sid, seq)
    partner_topics._defer(conn, change)
    return _word(sid, row['id'], assigned, seq, answers)
