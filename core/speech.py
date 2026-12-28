"""Committed partner speech. One writer, independent of Turn settlement."""
from __future__ import annotations

import asyncio
import copy
from dataclasses import dataclass
import hashlib
import json
import logging
from typing import Literal

from sqlalchemy.engine import Connection

from core.agent_core.tools.base import CallInstance
from core.citations import without_citation_markers
from core.im_reply import Refused, room_message_id
from core.message_output import DEFAULT_RESULT_MAX_CHARS
from core.reply_enhancer import process_reply, strip_silent_blocks
from modules.im.one_try import ONE_TRY, OneTry
from storage import context_visibility, message_deliveries as deliveries, messages_service, rooms, topic_list_setting
from storage.agent_session_rows import is_bot_session_id, reserve_write_lock, visible_bot_session_agent_id
from storage.room_numbers import WORD_TYPES, number_for
from vibe.i18n import t

#: Words said inside a write transaction, published once it committed.
SPOKEN = 'spoken_words'
#: On a row that is committed and still has to go where it is said.
TO_CARRY = 'to_carry'


@dataclass(frozen=True)
class Spoken:
    kind: Literal['room', 'session']
    destination: str
    message_id: str | None
    number: int
    answers: int | None
    ref: str


def _word(sid, mid, number, answers):
    address = rooms.address_of(sid)
    return Spoken('room' if mid else 'session', sid, mid, number, answers, f'{address}/{number}')


def spoken(conn: Connection, turn_id: str) -> list[Spoken]:
    rows = conn.exec_driver_sql('''SELECT receiver_session_id, room_message_id, number, answers
        FROM agent_messages WHERE sender_turn_id=? ORDER BY number''', (turn_id,)).all()
    return [_word(*row) for row in rows]


class RoomRefused(Refused):
    def __init__(self, code, **fields):
        super().__init__(code)
        self.fields = fields


def _reference(conn, sid, target):
    if target is None:
        return None, None
    requested = target
    if type(target) is int and 0 < target < 2**63:
        target = conn.exec_driver_sql('''SELECT room_message_id FROM agent_messages
            WHERE number=? AND receiver_session_id=? AND held_state='room' ''', (target, sid)).scalar()
    error = RoomRefused('room_wrong_answer', address=rooms.address_of(sid), number=requested)
    if not isinstance(target, str) or not target:
        raise error
    row = conn.exec_driver_sql('''SELECT id, type, context_seq FROM messages WHERE id=? AND session_id=?
        AND platform='avibe' AND coalesce(json_extract(metadata_json,'$.delivery_suppressed'),0)=0''',
        (target, sid)).first()
    if not row or row.type not in WORD_TYPES or row.id.startswith(deliveries.TOPIC_INPUT):
        raise error
    with context_visibility.scope(conn, sid) as mask:
        if mask and not mask.message(sid, row.id, row.context_seq):
            raise error
    return row.id, number_for(conn, sid, row.id)


def stopped(conn, turn):
    from core.restart_resume import stop_requested

    # A lookup alone is not a request to interrupt. Keep explicit controls and Run cancellations.
    if turn.get('control_state') == 'reconciling' and not turn.get('control_mode'):
        turn = dict(turn, control_state=None)
    return stop_requested(conn, turn)


def _agent_of(conn, sid, name):
    """Whose Turn this is, by the name its response stands under: the Session can have been given another Agent meanwhile."""
    of = conn.exec_driver_sql('SELECT agent_id, agent_name FROM agent_sessions WHERE id=?', (sid,)).first()
    if of is None or not name or name == of.agent_name:
        return tuple(of or (None, None))
    return conn.exec_driver_sql('SELECT id FROM agents WHERE name=? LIMIT 1', (name,)).scalar(), name


def _live(conn, turn_id, call):
    from storage import turn_speech

    turn = deliveries.active_turn(conn, call.session_id)
    if turn_id and turn and turn['id'] == turn_id and turn_speech.marked(conn, turn_id):
        if stopped(conn, turn):
            raise RoomRefused('room_stopped')
        # A command of another backend has none of its own; that its Turn has begun was seen before (``speech_route._call_of``).
        if call.response_seq is None or turn_speech.live_call(turn_id, call):
            return
    raise RoomRefused('room_no_live_turn', handle=rooms.address_of(call.session_id))


def _keep(conn, sid, agent, text, turn, name, platform):
    """A word of a Session of a chat app, committed before it is sent (``send_out``). Its display is written once it is there.
    ``platform``: where its Turn came from, which can also be the page."""
    from core.message_mirror import _session_row
    from storage import assistant_history, room_numbers

    session = _session_row(conn, sid)
    author_id, name = assistant_history.mirror_author(conn, agent, name or session['agent_name'], session['agent_backend'])
    row = messages_service.append(conn, scope_id=session['scope_id'], session_id=sid, platform=platform, author='agent', author_id=author_id,
        author_name=name, message_type='assistant', source='agent', text=text,
        metadata={'author_agent_id': agent, 'author_backend': session['agent_backend'], 'turn_id': turn,
                  'carried': {'ok': False, 'code': 'room_not_confirmed', 'app': platform}})
    room_numbers.give(conn, sid, row)
    row[TO_CARRY] = True
    return row


def _say(conn, sid, person, agent, parsed, native, prepared, parent, turn, name=None):
    """The word of a Session, as a row of the room it is said in."""
    from core.message_mirror import _session_row
    from core.workbench_media import rewrite_agent_media
    from storage import assistant_history, message_revisions
    from storage.revision_display import Projection

    session = _session_row(conn, person)
    body = parsed.text if not parsed.files and '/api/media/' not in parsed.text else rewrite_agent_media(
        conn, scope_id=session['scope_id'] if sid == person else None, session_id=sid, text=parsed.text, prepared=prepared)
    metadata = {'author_agent_id': agent, 'author_backend': session['agent_backend'], 'turn_id': turn}
    author_id, name = assistant_history.mirror_author(conn, agent, name or session['agent_name'], session['agent_backend'])
    content = {'kind': 'result'}
    if parsed.buttons:
        content['quick_replies'] = [b.text for b in parsed.buttons]
    if parent:
        metadata['answer_to'] = parent
    row = messages_service.append(conn, scope_id=session['scope_id'] if sid == person else None, session_id=sid, platform='avibe', author='agent',
        author_id=author_id, author_name=name, message_type='result', source='agent',
        text=body, content=content, metadata=metadata, native_message_id=native)
    if author_id and name is None:
        row['author_display_state'] = 'removed'
    display = message_revisions.receipt(conn, row, final=True, committed=False, files=bool(parsed.files),
                                        secrets=bool(parsed.secret_requests), turn_token=turn)
    if display:
        row.update(Projection(conn).take(display, sid, row['type']))
    conn.exec_driver_sql('UPDATE agent_sessions SET last_active_at=?, updated_at=? WHERE id=?',
                         (row['created_at'], row['created_at'], sid))
    return row


def _became_of(conn, row, word) -> dict:
    """The answer about a word that was carried, once and for all. Its display is written only where it stands; one that is
    kept here alone has one too (``delivery_suppressed``)."""
    app = row['platform']
    out = conn.exec_driver_sql("SELECT json_type(content_json,'$.kind') IS NOT NULL AND json_extract(metadata_json,'$.delivery_suppressed') IS NOT 1 "
                               "FROM messages WHERE id=?", (row['id'],)).scalar()
    if out:
        answer = {'ok': True, **({'app': app, 'lost_files': word.lost_files, 'silent': word.silent} if word.lost_files else {})}
    elif word.refused and not word.silent and not word.taken:
        answer = {'ok': False, 'code': 'room_refused', 'app': app, 'reason': word.refused}
    else:
        answer = {'ok': False, 'code': 'room_not_confirmed', 'app': app}
    conn.exec_driver_sql("UPDATE messages SET metadata_json=json_set(metadata_json,'$.carried',json(?)) WHERE id=?", (json.dumps(answer), row['id']))
    return answer


def became_of(conn, message_id: str) -> dict | None:
    """The same for the command that asks again; None for a word that is carried nowhere. While it is on its way nobody knows."""
    kept = conn.exec_driver_sql("SELECT json_extract(metadata_json,'$.carried') FROM messages WHERE id=?", (message_id,)).scalar()
    return json.loads(kept) if kept else None


async def send_out(controller, engine, row, context) -> dict:
    """Carry a committed word to where its Turn came from, by the road every reply takes that does not end its Turn, and once.
    Returns what became of it."""
    from core.message_output import MessageOutput

    context = copy.copy(context)
    # Without the mark: this is a word, not a reply of the program.
    context.platform_specific = {key: value for key, value in context.platform_specific.items() if key != 'speaks_by_send'}
    word = OneTry()
    this = ONE_TRY.set(word)
    try:
        await controller.emit_agent_message(context, 'result', row['text'], output=MessageOutput(
            completes_turn=False, completes_run=False, persisted_row_id=row['id'], idempotency_key=row['id']))
    except Exception:
        logging.getLogger(__name__).warning('A word could not be carried to %s', row['platform'], exc_info=True)
    finally:
        ONE_TRY.reset(this)

    def settle():
        with engine.begin() as conn:
            return _became_of(conn, row, word)

    return await asyncio.to_thread(settle)


def publish(engine, row) -> None:
    """After commit: the word itself, the chat's place in the list, unread and push."""
    from core import message_mirror

    if row.get(TO_CARRY):
        return  # The dispatcher shows it, once it is there.
    if 'reopened' in row:
        message_mirror._publish_event('session.activity', row['reopened'])
        return
    sid = row['session_id']
    message_mirror._publish_session_message(row)
    if row['metadata'].get('event') == messages_service.TOPIC_OPENED_EVENT:
        # The line about a new topic. The topic's row in the list comes before its words.
        topic = row['content']['references'][0]['session_id']
        message_mirror._publish_event('session.activity', {'session_id': topic, 'event': 'created'})
        return
    message_mirror._publish_event('session.activity', {'session_id': sid, 'event': 'agent_activity'})
    try:
        with engine.connect() as conn:
            inbox = messages_service.get_inbox_session(conn, sid)
        message_mirror.publish_inbox_answer(row, inbox)
    except Exception:
        logging.getLogger(__name__).exception('Could not announce a committed word')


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
    return _word(saved.receiver_session_id, saved.room_message_id, saved.number, saved.answers)


def opened(conn, caller, text, key) -> Spoken | None:
    """The first words of a topic this very request opened before. Their address is found by the key alone."""
    topic = conn.exec_driver_sql('SELECT receiver_session_id FROM agent_messages WHERE operation_key=? AND sender_session_id=?',
                                 (key, caller.session_id)).scalar()
    return prior(conn, caller, topic, None, text, key) if topic else None


def open_topic(conn: Connection, caller: CallInstance, title: str, project_id: str | None, text: str, key: str, *,
               language: str = 'en', **words) -> Spoken:
    """A partner opens a topic with its first words. Whatever refuses the words leaves no topic behind."""
    from storage.workbench_sessions_service import create_partner_topic

    reserve_write_lock(conn)
    if saved := opened(conn, caller, text, key):
        return saved
    sid = create_partner_topic(conn, agent_id=visible_bot_session_agent_id(conn, caller.session_id), title=title,
                               project_id=project_id, opened_from=None, title_source='agent')
    # Its main chat says so in one quiet line. Which topic it is stands in the reference alone, which only who may
    # read the topic is given: not everybody who reads that chat may.
    line = messages_service.append(
        conn, scope_id=None, session_id=caller.session_id, platform='avibe', author='system', message_type='notify',
        text=t('partnerTopic.opened', language), content={'references': [{'kind': 'session', 'session_id': sid}]},
        read_on_insert=True, metadata={'event': messages_service.TOPIC_OPENED_EVENT})
    conn.info[SPOKEN].append(line)
    return speak(conn, caller, sid, None, text, key, **words)


def speak(conn: Connection, caller: CallInstance, address: str, number: int | str | None, text: str,
          key: str, *, prepared=None, quick_replies=True, reopen=False, there: tuple[str, str] | None = None) -> Spoken:
    """Say something in a room of the Session itself. Use run_update_event_transaction.

    An ended topic refuses the words and says who ended it. With ``reopen`` they bring it back, unread.
    ``there``: the Turn a Session of a chat app is at work in, and the platform it came from. A word goes there or nowhere.
    """
    from storage import turn_speech

    reserve_write_lock(conn)
    source = caller.session_id
    if (saved := prior(conn, caller, address, number, text, key)):
        return saved
    turn, ran = (caller.response_id, None) if caller.response_seq is None else conn.exec_driver_sql(
        '''SELECT json_extract(metadata_json,'$.turn_id'), author_name FROM messages
        WHERE id=? AND session_id=? AND context_seq=? AND author='agent' ''',
        (caller.response_id, source, caller.response_seq)).first() or (None, None)
    handle = rooms.address_of(source)
    sid = rooms.spoken_in(source, address)
    main = sid == source
    app = main and turn_speech.chat_app(conn, sid) is not None
    if app and (not there or there[0] != turn):
        raise RoomRefused('room_no_live_turn', handle=handle)
    agent, name = _agent_of(conn, source, ran)
    if not sid:
        raise RoomRefused('room_not_found', address=address)
    if not main:
        binding = conn.exec_driver_sql('''SELECT status, json_extract(metadata_json,'$.partner_agent_id') AS partner
            FROM agent_sessions WHERE id=? AND visibility='topic' ''', (sid,)).first()
        if not binding or binding.partner != agent:
            raise RoomRefused('room_not_found', address=address)
    if not key or SPOKEN not in conn.info:
        raise RoomRefused('room_unavailable')
    fingerprint = _fingerprint(caller, address, number, text)
    _live(conn, turn, caller)
    if not main:
        if binding.status != 'active':
            from storage.topic_list import put_away_for
            from storage.workbench_sessions_service import reopen_topic
            from vibe.authorization import default_authorization_context

            reader = default_authorization_context()
            if not reopen or not (back := reopen_topic(conn, sid, reader)):
                raise RoomRefused('room_archived', **(put_away_for(conn, reader, [sid]) or [{'address': address}])[0])
            conn.info[SPOKEN].append({'reopened': {'session_id': sid, 'event': 'restored', **{
                key: back[key] for key in ('scope_id', 'project_id', 'visibility')}}})
        if not topic_list_setting.enabled(conn) and sid not in rooms.topics_of_turn(conn, turn):
            raise RoomRefused('room_not_found', address=address)
    parent, answers = _reference(conn, sid, number)
    if len(text) > DEFAULT_RESULT_MAX_CHARS:
        raise RoomRefused('room_too_long', count=len(text), limit=DEFAULT_RESULT_MAX_CHARS)
    if strip_silent_blocks(text) != text:
        raise RoomRefused('room_silent')
    parsed = process_reply(without_citation_markers(text), keep_file_links=True, include_quick_replies=quick_replies)
    if not main and parsed.secret_requests:
        raise RoomRefused('room_secret_request', address=address, handle=handle)
    if not parsed.text.strip():
        raise RoomRefused('room_nothing_to_show')
    for link in parsed.files:
        if not (prepared or {}).get(link.path):
            raise RoomRefused('room_file_refused', file=link.path, reason='unavailable')
    seq = caller.response_seq
    row = (_keep(conn, sid, agent, text, turn, name, there[1]) if app else
           _say(conn, sid, source, agent, parsed, room_message_id(seq or 0), prepared, parent, turn, name))
    if not (assigned := row.get('number')):
        raise RoomRefused('room_unavailable')
    if parsed.files and not app:
        for link in process_reply(row['text'], keep_file_links=True).files:
            raise RoomRefused('room_file_refused', file=link.path, reason='not_registered')
    stamped = conn.exec_driver_sql('''UPDATE agent_messages SET sender_turn_id=?, call_seq=?, operation_key=?,
        fingerprint=?, answers=? WHERE number=? AND receiver_session_id=? AND room_message_id=?
        AND sender_session_id=? AND operation_key IS NULL''',
        (turn, seq, key, fingerprint, answers, assigned, sid, row['id'], source))
    if stamped.rowcount != 1:
        raise RoomRefused('room_unavailable')
    conn.info[SPOKEN].append(row)
    return _word(sid, row['id'], assigned, answers)
