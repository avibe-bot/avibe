"""Committed partner speech. One writer, independent of Turn settlement."""
from __future__ import annotations

import asyncio
import copy
from dataclasses import dataclass, replace
import hashlib
import json
import logging
from typing import Literal

from sqlalchemy.engine import Connection

from core.agent_core.tools.base import CallInstance
from core.citations import without_citation_markers
from core.im_reply import Refused, room_message_id
from core.message_output import DEFAULT_RESULT_MAX_CHARS
from core.reply_enhancer import QuickReplyButton, process_reply, strip_silent_blocks
from modules.im.one_try import ONE_TRY, OneTry
from storage import context_visibility, message_deliveries as deliveries, messages_service, rooms, topic_list_setting
from storage.agent_session_rows import is_bot_session, reserve_write_lock, visible_bot_session_agent_id
from storage.room_numbers import WORD_TYPES, number_for
from vibe.i18n import t

#: Words said inside a write transaction, published once it committed.
SPOKEN = 'spoken_words'
#: On a row that is committed and still has to go where it is said.
TO_CARRY = 'to_carry'
#: On a row that went on the user's to-do list with its words.
ON_THE_LIST = 'on_the_list'


#: On its row: the room of a chat app a partner has said it in.
APP_ROOM = 'app_room'
#: What the app never had, by its own word or because nothing was sent.
_NOT_THERE = frozenset({'room_refused', 'room_not_bound', 'room_unready', 'room_stopped'})


@dataclass(frozen=True)
class Spoken:
    #: ``app``: to people too, in a room of a chat app. No page shows its message.
    kind: Literal['room', 'session', 'app']
    destination: str
    message_id: str | None
    number: int
    answers: int | None
    ref: str
    #: The to-do of its own whose place this one takes.
    instead: int | None = None


def _word(sid, mid, number, answers, app_room=None):
    kind = 'app' if app_room else 'room' if mid else 'session'
    return Spoken(kind, sid, mid, number, answers, f'{app_room or rooms.address_of(sid)}/{number}')


def spoken(conn: Connection, turn_id: str, since: str | None = None) -> list[Spoken]:
    """What it has said in this Turn, or only ``since`` then. A word a chat app has refused was said to nobody."""
    rows = conn.exec_driver_sql(f'''SELECT n.receiver_session_id, n.room_message_id, n.number, n.answers,
        json_extract(m.metadata_json, '$.{APP_ROOM}'), json_extract(m.metadata_json, '$.carried.code')
        FROM agent_messages n LEFT JOIN messages m ON m.id=n.room_message_id WHERE n.sender_turn_id=? AND n.created_at > ? ORDER BY n.number''', (turn_id, since or '')).all()
    return [_word(*row[:5]) for row in rows if row[5] not in _NOT_THERE]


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


def _live(conn, turn_id, call, *, marked=True):
    """``marked``: a word to the user belongs to a Turn that speaks by send. In any other its final message is what he reads."""
    from storage import turn_speech

    turn = deliveries.active_turn(conn, call.session_id)
    if turn_id and turn and turn['id'] == turn_id and (not marked or turn_speech.marked(conn, turn_id)):
        if stopped(conn, turn):
            raise RoomRefused('room_stopped')
        # A command of another backend has none of its own; that its Turn has begun was seen before (``speech_route._call_of``).
        if call.response_seq is None or turn_speech.live_call(turn_id, call):
            return
    raise RoomRefused('room_no_live_turn', handle=rooms.address_of(call.session_id))


def _keep(conn, sid, agent, text, turn, name, platform, app_room=None):
    """A word for a chat app, committed before it is sent (``send_out``). Its display is written once it is there.
    ``platform``: where its Turn came from, which can also be the page. ``app_room``: a partner says it in a room bound to it."""
    from core.message_mirror import _session_row
    from storage import assistant_history, room_numbers

    session = _session_row(conn, sid)
    author_id, name = assistant_history.mirror_author(conn, agent, name or session['agent_name'], session['agent_backend'])
    # The page has the command among its steps, and shows no second copy of the words (``activity_message_filter``).
    room = {APP_ROOM: app_room.to_key(), 'reply_tool_envelope': True} if app_room else {}
    row = messages_service.append(conn, scope_id=session['scope_id'], session_id=sid, platform='avibe' if app_room else platform, author='agent',
        author_id=author_id, author_name=name, message_type='assistant', source='agent', text=text, private_topic=bool(app_room),
        metadata={'author_agent_id': agent, 'author_backend': session['agent_backend'], 'turn_id': turn, **room,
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
        answer = {'ok': True, **({'app': app, **lost} if (lost := word.files_lost()) else {})}
    elif word.refused and not word.silent and not word.sent:
        answer = {'ok': False, 'code': 'room_refused', 'app': app, 'reason': word.refused}
    else:
        answer = {'ok': False, 'code': 'room_not_confirmed', 'app': app}
    return _became(conn, row, answer, word)


def _became(conn, row, answer, word) -> dict:
    """Kept with the word, and beside it the app's own ids of what is there: the one proof of what became of it."""
    conn.exec_driver_sql("UPDATE messages SET metadata_json=json_set(metadata_json,'$.carried',json(?),'$.carried_ids',json(?)) WHERE id=?",
                         (json.dumps(answer), json.dumps(word.sent), row['id']))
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


def _became_of_a_room(word, app, there, parts) -> dict:
    """The same for a partner's word in a room of a chat app: all of its text, some of it, or nothing. Files that go without a
    text are there when one of them is."""
    stopped = word.stopped and (code if (code := str(word.stopped)).startswith('room_') else 'room_not_bound')
    if there == parts and word.sent:
        return {'ok': True, **({'app': app, **lost} if (lost := word.files_lost()) else {})}
    if there:
        return {'ok': False, 'code': 'room_partly', 'app': app, 'there': there, 'parts': parts, **word.files_lost(),
                **({} if word.silent else {'stopped': stopped} if stopped else {'reason': word.refused})}
    if word.silent:
        return {'ok': False, 'code': 'room_not_confirmed', 'app': app}
    if stopped:
        return {'ok': False, 'code': stopped, 'app': app}
    return {'ok': False, 'code': 'room_refused', 'app': app, 'reason': word.refused or next((f.why for f in word.lost_files if isinstance(f.why, str)), None)}


async def send_to_room(controller, engine, row, turn, room, reply_to) -> dict:
    """Say a committed word in a room of a chat app, once. Whether it may go there is asked again before every part."""
    from core.im_reply import destination

    sid, app = row['session_id'], room.platform
    client, word = controller.im_clients.get(app), OneTry()

    def connected():
        if client is None or controller.im_clients.get(app) is not client or not controller.is_im_transport_ready(app):
            raise Refused('room_unready')

    def still():
        there = destination(engine, sid, room, reply_to)
        with engine.connect() as conn:
            now = deliveries.active_turn(conn, sid)
            if not now or now['id'] != turn or stopped(conn, now):
                raise Refused('room_stopped')
        return there

    async def may_go():
        connected()
        if (await asyncio.to_thread(still)).channel_id != target.channel_id:
            raise Refused('room_not_bound')

    this = ONE_TRY.set(word)
    there, parts = 0, 1
    try:
        connected()
        target = await asyncio.to_thread(destination, engine, sid, room, reply_to)
        if app in ('slack', 'lark'):  # Both hang an answer below the first message of its thread, files too.
            target.thread_id, reply_to_there = target.thread_id or reply_to, None
        else:
            reply_to_there = reply_to if app == 'telegram' else None
        word.may_go = may_go
        there, parts = await controller.message_dispatcher.say_in_room(client, target, row['text'], reply_to=reply_to_there)
    except Refused as exc:
        word.stopped = exc
    except Exception:
        word.silent = True
        logging.getLogger(__name__).warning('A word could not be said in %s', app, exc_info=True)
    finally:
        ONE_TRY.reset(this)

    def settle():
        with engine.begin() as conn:
            return _became(conn, row, _became_of_a_room(word, app, there, parts), word)

    return await asyncio.to_thread(settle)


def _emit_lifecycle(topic: str, payload: dict) -> None:
    """Publish a quiet topic-lifecycle event from whichever process committed it.

    Controller writes fan out through ``inbox_events.bus`` -> ``inbox_bridge`` -> browser SSE broker;
    UI-server HTTP writes (first words, archive, Undo) have no local bus subscriber and publish straight
    to the browser ``SSEBroker``, matching ``core.revision_events._emit``.
    """
    from core import inbox_events, message_mirror

    if inbox_events.is_controller_process():
        message_mirror._publish_event(topic, payload)
        return
    try:
        from vibe.sse_broker import broker

        broker.publish(topic, payload)
    except Exception:
        logging.getLogger(__name__).exception('Could not announce a committed topic lifecycle event')


def publish(engine, row) -> None:
    """After commit: the word itself, the chat's place in the list, unread and push."""
    from core import message_mirror

    if row.get(TO_CARRY):
        return  # The dispatcher shows it, once it is there.
    if row.get('removed') is True:
        _emit_lifecycle('message.updated', {
            'id': row['id'], 'session_id': row['session_id'], 'type': 'notify', 'removed': True,
        })
        return
    if (row.get('metadata') or {}).get('event') in messages_service.TOPIC_LIFECYCLE_EVENTS:
        _emit_lifecycle('message.new', row)
        if row['metadata'].get('event') == messages_service.TOPIC_OPENED_EVENT and row.pop('_announce_created', False):
            # The line about a new topic. The topic's row in the list comes before its words.
            topic = row['content']['references'][0]['session_id']
            _emit_lifecycle('session.activity', {'session_id': topic, 'event': 'created'})
        return
    if 'reopened' in row:
        message_mirror._publish_event('session.activity', row['reopened'])
        return
    sid, on_the_list = row['session_id'], row.pop(ON_THE_LIST, False)
    message_mirror._publish_session_message(row)
    message_mirror._publish_event('session.activity', {'session_id': sid, 'event': 'agent_activity'})
    try:
        with engine.connect() as conn:
            inbox = messages_service.get_inbox_session(conn, sid)
        message_mirror.publish_inbox_answer(row, inbox)
        if on_the_list:
            from storage import message_todos

            message_todos.publish(engine, sid)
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
    return _word(saved.receiver_session_id, saved.room_message_id, saved.number, saved.answers, address if '::' in address else None)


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
                               project_id=project_id, opened_from=None, title_source='agent',
                               opened_line_emitted=True)
    # Its main chat says so in one quiet line. Which topic it is stands in the reference alone, which only who may
    # read the topic is given: not everybody who reads that chat may.
    line = messages_service.append(
        conn, scope_id=None, session_id=caller.session_id, platform='avibe', author='system', message_type='notify',
        text=t('partnerTopic.opened', language), content={'references': [{'kind': 'session', 'session_id': sid}]},
        read_on_insert=True, metadata={'event': messages_service.TOPIC_OPENED_EVENT, 'actor_kind': 'partner'})
    line['_announce_created'] = True
    conn.info[SPOKEN].append(line)
    return speak(conn, caller, sid, None, text, key, **words)


def bring_out(conn: Connection, source: str, turn: str, unsaid, *, prepared) -> dict:
    """What a Session wrote for a person where nobody reads it, as a word of its own (``core.closing_slip.unsaid``). No command of it
    asks, so nothing is refused to one here: a file that cannot be shown stays the link it was. Returns the row."""
    from core.closing_slip import NET
    from core.im_reply import answered, parse_room

    agent, name = _agent_of(conn, source, None)
    caller, key = CallInstance(source, turn, unsaid.place, NET), f'{NET}:{turn}'
    fingerprint, answers = _fingerprint(caller, unsaid.address, unsaid.number, unsaid.words), unsaid.number
    if unsaid.app:
        sid, room = source, parse_room(unsaid.address)
        native = answered(conn, source, unsaid.address, unsaid.number) if unsaid.number else None
        row = _keep(conn, source, agent, unsaid.words, turn, name, room.platform, app_room=room)
        row[TO_CARRY] = (turn, room, native)
    else:
        parsed = process_reply(without_citation_markers(unsaid.words), keep_file_links=True)
        # A card that asks for a secret stands in the main chat alone.
        sid = source if parsed.secret_requests else rooms.spoken_in(source, unsaid.address)
        if not sid or sid != source and conn.exec_driver_sql('SELECT status FROM agent_sessions WHERE id=?', (sid,)).scalar() != 'active':
            raise RoomRefused('room_not_found', address=unsaid.address)  # He has ended the topic, or it is gone.
        try:
            parent, answers = _reference(conn, sid, unsaid.number)
        except RoomRefused:
            parent = answers = None
        row = _say(conn, sid, source, agent, parsed, room_message_id(unsaid.place or 0), prepared, parent, turn, name)
    if not row.get('number'):
        raise RoomRefused('room_unavailable')
    _stamp(conn, caller, turn, row, sid, key, fingerprint, answers)
    return row


def _stands_there(conn, source, sid, text) -> Spoken | None:
    """These very words were brought out for it, and are the last thing said in this room: a command that comes late says them
    no second time."""
    from core.closing_slip import NET

    word = conn.exec_driver_sql('''SELECT n.number, n.answers, n.operation_key, m.id, m.content_text, m.created_at FROM agent_messages n
        JOIN messages m ON m.id=n.room_message_id WHERE n.sender_session_id=? AND n.receiver_session_id=? ORDER BY n.created_at DESC LIMIT 1''',
        (source, sid)).first()
    if (word and (word.operation_key or '').startswith(f'{NET}:') and (word.content_text or '').strip() == text.strip() and not conn.exec_driver_sql(
            "SELECT 1 FROM messages WHERE session_id=? AND created_at>? AND author='user' LIMIT 1", (sid, word.created_at)).first()):
        return _word(sid, word.id, word.number, word.answers)
    return None


def _turn_of(conn, caller):
    """The Turn a command runs in, and the name its response stands under."""
    return (caller.response_id, None) if caller.response_seq is None else conn.exec_driver_sql(
        '''SELECT json_extract(metadata_json,'$.turn_id'), author_name FROM messages
        WHERE id=? AND session_id=? AND context_seq=? AND author='agent' ''',
        (caller.response_id, caller.session_id, caller.response_seq)).first() or (None, None)


def _read(text, prepared, *, quick_replies):
    """The words as people will see them. What cannot be shown anywhere is refused before anything is kept."""
    if len(text) > DEFAULT_RESULT_MAX_CHARS:
        raise RoomRefused('room_too_long', count=len(text), limit=DEFAULT_RESULT_MAX_CHARS)
    if strip_silent_blocks(text) != text:
        raise RoomRefused('room_silent')
    parsed = process_reply(without_citation_markers(text), keep_file_links=True, include_quick_replies=quick_replies)
    if not parsed.text.strip():
        raise RoomRefused('room_nothing_to_show')
    for link in parsed.files:
        if not (prepared or {}).get(link.path):
            raise RoomRefused('room_file_refused', file=link.path, reason='unavailable')
    return parsed


def _stamp(conn, caller, turn, row, sid, key, fingerprint, answers):
    """From here on this very request is known by its key, and says its words no second time."""
    stamped = conn.exec_driver_sql('''UPDATE agent_messages SET sender_turn_id=?, call_seq=?, operation_key=?,
        fingerprint=?, answers=? WHERE number=? AND receiver_session_id=? AND room_message_id=?
        AND sender_session_id=? AND operation_key IS NULL''',
        (turn, caller.response_seq, key, fingerprint, answers, row['number'], sid, row['id'], caller.session_id))
    if stamped.rowcount != 1:
        raise RoomRefused('room_unavailable')
    conn.info[SPOKEN].append(row)


def speak_in_app(conn: Connection, caller: CallInstance, room, number: int | None, text: str, key: str, *, prepared=None) -> Spoken:
    """A partner says something in a room of a chat app bound to it. Committed here, said there by ``send_to_room``."""
    from core.im_reply import answered

    reserve_write_lock(conn)
    source, address = caller.session_id, room.to_key()
    if (saved := prior(conn, caller, address, number, text, key)):
        return saved
    turn, ran = _turn_of(conn, caller)
    if not key or SPOKEN not in conn.info:
        raise RoomRefused('room_unavailable')
    _live(conn, turn, caller, marked=False)
    native = answered(conn, source, address, number) if number else None
    if _read(text, prepared, quick_replies=False).secret_requests:
        raise RoomRefused('room_secret_request', address=address, handle=rooms.address_of(source))
    agent, name = _agent_of(conn, source, ran)
    row = _keep(conn, source, agent, text, turn, name, room.platform, app_room=room)
    if not row.get('number'):
        raise RoomRefused('room_unavailable')
    row[TO_CARRY] = (turn, room, native)
    _stamp(conn, caller, turn, row, source, key, _fingerprint(caller, address, number, text), number)
    return _word(source, row['id'], row['number'], number, address)


def speak(conn: Connection, caller: CallInstance, address: str, number: int | str | None, text: str,
          key: str, *, prepared=None, quick_replies=True, reopen=False, there: tuple[str, str] | None = None,
          todo: dict | None = None) -> Spoken:
    """Say something in a room of the Session itself. Use run_update_event_transaction.

    An ended topic refuses the words and says who ended it. With ``reopen`` they bring it back, unread.
    ``there``: the Turn a Session of a chat app is at work in, and the platform it came from. A word goes there or nowhere.
    ``todo``: the message goes on the user's to-do list with this line (``core.todos``), or neither is there.
    """
    from storage import turn_speech

    reserve_write_lock(conn)
    source = caller.session_id
    if (saved := prior(conn, caller, address, number, text, key)):
        return saved
    turn, ran = _turn_of(conn, caller)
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
    if todo and (app or not is_bot_session(conn, source)):  # By the catalog: ``ses_vibey`` can be an ordinary chat.
        raise RoomRefused('todo_elsewhere')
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
    parsed = _read(text, prepared, quick_replies=quick_replies)
    if todo and 'buttons' in todo:
        parsed = replace(parsed, buttons=[QuickReplyButton(text=each) for each in todo['buttons']])
    if not main and parsed.secret_requests:
        raise RoomRefused('room_secret_request', address=address, handle=handle)
    if not app and not todo and (there_already := _stands_there(conn, source, sid, parsed.text)):
        return there_already
    row = (_keep(conn, sid, agent, text, turn, name, there[1]) if app else
           _say(conn, sid, source, agent, parsed, room_message_id(caller.response_seq or 0), prepared, parent, turn, name))
    if not (assigned := row.get('number')):
        raise RoomRefused('room_unavailable')
    if parsed.files and not app:
        for link in process_reply(row['text'], keep_file_links=True).files:
            raise RoomRefused('room_file_refused', file=link.path, reason='not_registered')
    _stamp(conn, caller, turn, row, sid, key, fingerprint, answers)
    word = _word(sid, row['id'], assigned, answers)
    if todo:
        from core.todos import put_with

        row[ON_THE_LIST], word = True, replace(word, instead=put_with(conn, sid, row, parent, todo))
    return word
