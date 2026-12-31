"""``vibe topic``: a partner's rooms as a directory. It writes and changes in its own, and reads those of the owner's other partners.

Everything here is for who manages the instance. A Turn that runs for somebody else is refused at the door, whichever partner it runs in.
"""
from __future__ import annotations

from argparse import Namespace
from dataclasses import dataclass
import re

from sqlalchemy import func, select

from core.bots import is_valid_handle
from storage.agent_session_rows import bot_handle_for_session, bot_session_id_for_handle
from core.caller_context import caller_context_from_env
from core.im_reply import Refused, parse_room
from core.message_mirror import _publish_event
from storage import message_quotes, messages_service, project_access_service as access, projects_service, rooms, topic_list
from storage import workbench_sessions_service as sessions
from storage.agent_session_rows import reserve_write_lock, visible_bot_session_agent_id
from storage.models import agent_sessions, scopes
from storage.room_numbers import WORD_TYPES
from vibe.authorization import default_authorization_context
from vibe.network_position import position_snapshot

ROWS = 30
#: What one ``vibe topic read`` prints at most, as ``vibe inbox read``: so many messages, so many characters.
MESSAGES, CHARACTERS = 20, 16 * 1024
_FIELDS = {
    'topic.list': {'bot', 'archived', 'all'},
    'topic.read': {'address'},
    'topic.new': {'title', 'project', 'message', 'operation_key', 'speech_call'},
    'topic.title': {'address', 'title', 'if_untitled'},
    'topic.move': {'address', 'project'},
    'topic.end': {'address', 'message', 'operation_key', 'speech_call'},
    'topic.archive': {'address'},
    'topic.restore': {'address'},
}
OPERATIONS = tuple(_FIELDS)
_FLAGS = {'archived', 'all', 'if_untitled'}
_OPTIONAL = {'bot', 'project', 'speech_call'}


class TopicRefused(Exception):
    def __init__(self, code: str, **fields):
        super().__init__(code)
        self.fields = fields


def arguments(operation: str, values: dict) -> Namespace:
    """The closed wire form. An older or newer client is told so, never half understood."""
    if operation == 'topic.title':
        values = {'if_untitled': False, **values}  # Existing clients send just the address and title.
    if values.keys() != _FIELDS[operation]:
        raise ValueError('Unknown arguments')
    for key, value in values.items():
        if not (type(value) is bool if key in _FLAGS else isinstance(value, str) or (value is None and key in _OPTIONAL)):
            raise ValueError(f'Invalid argument: {key}')
    if 'operation_key' in values and not re.fullmatch('[a-f0-9]{32}', values['operation_key']):
        raise ValueError('Invalid argument: operation_key')
    return Namespace(**values)


@dataclass(frozen=True)
class _Caller:
    authority: object
    sid: str | None
    handle: str | None


def topic_operation(operation: str, args: Namespace, invocation):
    authority = default_authorization_context()
    if not access.manages(authority):
        return {'ok': False, 'code': 'not_manager'}
    context = caller_context_from_env(invocation.caller_env)
    sid = context.session_id if context else None
    engine = invocation.stores.session_engine
    with engine.connect() as conn:
        partner = bool(sid) and visible_bot_session_agent_id(conn, sid) is not None
        caller_handle = bot_handle_for_session(conn, sid) if partner else None
    caller = _Caller(authority, sid, caller_handle)
    if not partner and operation not in ('topic.list', 'topic.read'):
        return {'ok': False, 'code': 'not_partner'}
    try:
        return {'ok': True, **_VERBS[operation](engine, caller, args, invocation)}
    except TopicRefused as exc:
        return {'ok': False, 'code': str(exc), **exc.fields}


def _place(conn, caller, address) -> tuple[str, str, str]:
    """(room, its partner, the address to print) of ADDRESS or ADDRESS/NUMBER, as the first line of an input shows it."""
    name = address.strip().partition('/')[0]
    if person := rooms.person_of(conn, name, gone=True):
        return name, bot_handle_for_session(conn, person), name
    if is_valid_handle(name):
        target_sid = bot_session_id_for_handle(conn, name)
        if visible_bot_session_agent_id(conn, target_sid):
            return target_sid, name, name
    try:
        parse_room(name)
    except Refused:
        raise TopicRefused('no_topic', address=name) from None
    raise TopicRefused('app_room', address=name)


def _own(conn, caller, args) -> dict:
    """The caller's own further topic, as it stands under the write lock."""
    room, handle, address = _place(conn, caller, args.address)
    if handle != caller.handle:
        raise TopicRefused('of_another', address=address, handle=handle)
    if room == caller.sid:
        raise TopicRefused('main_topic', address=address)
    return sessions.get_session(conn, room, authorization_context=caller.authority)


def _facts(conn, session) -> dict:
    project = conn.scalar(select(func.coalesce(scopes.c.display_name, scopes.c.native_id)).where(
        scopes.c.id == session['scope_id'])) if session['scope_id'] else None
    return {'address': session['id'], 'title': session['title'], 'project': project,
            'title_by': (session['metadata'] or {}).get('title_source'),
            'archived': next(iter(topic_list.put_away(conn, [session['id']])), None)}


def _words(conn, caller, room, **window) -> list[dict]:
    return messages_service.list_session_messages(
        conn, session_id=room, types=WORD_TYPES, authorization_context=caller.authority, **window)['messages']


def _who(row, own: bool, handle: str) -> str:
    return 'user' if row['author'] == 'user' else 'you' if own else handle


def _list(engine, caller, args, invocation) -> dict:
    handle = args.bot or caller.handle
    if not handle:
        raise TopicRefused('name_a_bot')
    with engine.connect() as conn:
        conn.exec_driver_sql('BEGIN')
        main = bot_session_id_for_handle(conn, handle)
        agent = visible_bot_session_agent_id(conn, main) if is_valid_handle(handle) else None
        if not agent:
            raise TopicRefused('no_bot', handle=handle)
        from storage import empty_topic

        c = agent_sessions.c
        mine = (
            c.visibility == 'topic',
            func.json_extract(c.metadata_json, '$.partner_agent_id') == agent,
            empty_topic.sql_visible_to(caller.authority),
        )
        state = c.status == ('archived' if args.archived else 'active')
        latest = func.coalesce(func.nullif(c.last_active_at, ''), c.created_at).desc()
        query = select(c.id).where(*mine, state).order_by(latest, c.id)
        ids = conn.scalars(query if args.all else query.limit(ROWS)).all()
        total = conn.scalar(select(func.count()).select_from(agent_sessions).where(*mine, state))
        archived = 0 if args.archived else conn.scalar(
            select(func.count()).select_from(agent_sessions).where(*mine, c.status == 'archived'))
        shown = ids if args.archived else [main, *ids]
        unread = messages_service.unread_counts_by_session(
            conn, platform='avibe', topics=True, include_visible_bots=True, session_ids=shown)
        todos = _todos(conn, shown) if handle == caller.handle and not args.archived else {}
        rows = []
        for sid in shown:
            row = {'address': handle, 'main': True} if sid == main else _facts(
                conn, sessions.get_session(conn, sid, authorization_context=caller.authority))
            if last := _words(conn, caller, sid, limit=1, tail=True):
                row.update(who=_who(last[0], handle == caller.handle, handle), at=last[0]['created_at'])
            rows.append({**row, 'unseen': unread.get(sid, 0), 'todos': todos.get(sid, [])})
    return {'own': handle == caller.handle, 'handle': handle, 'topics': rows, 'older': total - len(ids), 'archived': archived}


def _todos(conn, rooms_: list[str]) -> dict[str, list[dict]]:
    """What is on the user's to-do list from each of these rooms, the longest waiting first; also what they have answered."""
    from core.todos import named
    from storage import message_reactions, message_todos
    from storage.room_numbers import number_for

    out: dict[str, list[dict]] = {}
    for todo in message_todos.open_in(conn, rooms_):
        out.setdefault(todo['room'], []).append({
            'ref': named(todo['room'], number_for(conn, todo['room'], todo['message_id']), todo['n'], conn=conn), 'line': todo['line'],
            'hurry': todo.get('hurry'), 'answered_at': todo.get('answered_at'), 'theirs': todo['by'] != message_reactions.AGENT})
    return out


def _read(engine, caller, args, invocation) -> dict:
    with engine.connect() as conn:
        conn.exec_driver_sql('BEGIN')
        room, handle, address = _place(conn, caller, args.address)
        upto = args.address.strip().partition('/')[2]
        if upto:
            mid = conn.exec_driver_sql('SELECT room_message_id FROM agent_messages WHERE number=? AND receiver_session_id=?',
                                       (int(upto), room)).scalar() if re.fullmatch('[1-9][0-9]{0,17}', upto) else upto
            rows = _words(conn, caller, room, around_id=mid, limit=MESSAGES) if mid else []
            end = next((n for n, row in enumerate(rows, 1) if row['id'] == mid), 0)
            if not end:
                raise TopicRefused('no_message', address=address, number=upto)
            rows, newer = rows[:end], len(rows) - end  # At most ``MESSAGES``.
        else:
            rows, newer = _words(conn, caller, room, limit=MESSAGES + 1, tail=True), 0
        own, size, kept = handle == caller.handle, 0, []
        for row in reversed(rows):
            size += len(row['text'] or '')
            if kept and (size > CHARACTERS or len(kept) == MESSAGES):
                break
            kept.insert(0, row)
        answers = dict(conn.exec_driver_sql(
            f"SELECT number, answers FROM agent_messages WHERE number IN ({','.join('?' * len(kept))}) AND receiver_session_id=?",
            (*[row.get('number') for row in kept], room)).all())
        older = rows[-len(kept) - 1] if len(rows) > len(kept) else None
        place = {'address': address, 'main': True} if room == bot_session_id_for_handle(conn, handle) else _facts(
            conn, sessions.get_session(conn, room, authorization_context=caller.authority))
    return {**place, 'handle': handle, 'own': own, 'older': older and (older.get('number') or older['id']),
            'newer': f'{newer} or more' if newer == MESSAGES else newer, 'messages': [{
        'number': row.get('number'), 'who': _who(row, own, handle), 'at': row['created_at'], 'text': row['text'] or '',
        'quotes': (row.get('quote') or {}).get('number') or answers.get(row.get('number')),
        'quoted': message_quotes.line(address, row['quote']) if row.get('quote') and not row['quote'].get('answers') else None,
        'withdrawn': row['content'].get('withdrawn') is True,
        'files': [str(item.get('name') or item.get('kind') or 'file') for item in row['content'].get('attachments') or ()],
    } for row in kept]}


def _project(conn, caller, name: str | None) -> dict | None:
    if name is None:
        return None
    try:
        project = projects_service.resolve_project_target(conn, name, require_workdir=False,
                                                          authorization_context=caller.authority)
    except LookupError:
        raise TopicRefused('no_project', project=name) from None
    try:
        readers = topic_list.readers(conn, project['id'], position_snapshot())
    except topic_list.ListError:
        readers = None
    return {**project, 'readers': readers}


def _placed(project) -> dict:
    return {'project': project and project['name'], 'readers': project['readers'] if project else 0}


def _title(raw: str) -> str:
    if title := ' '.join(raw.split()):
        return title
    raise TopicRefused('no_title')


def _new(engine, caller, args, invocation) -> dict:
    from core.mention_resolution import _configured_language
    from core.speech_route import open_topic

    args.title = _title(args.title)
    language = _configured_language()  # Read the configuration before any write lock.
    with engine.connect() as conn:
        project = _project(conn, caller, args.project)
    outcome = open_topic(engine, caller.sid, caller.handle, args, project_id=project and project['id'],
                         quick_replies=invocation.stores.reply_enhancements, language=language)
    if not outcome.pop('ok'):
        raise TopicRefused(outcome.pop('code'), **outcome)
    return {**outcome, 'title': args.title, **_placed(project)}


def _rename(engine, caller, args, invocation) -> dict:
    title = _title(args.title)
    with engine.begin() as conn:
        reserve_write_lock(conn)
        session = _own(conn, caller, args)
        _active(conn, session)
        given = session['title'] if session['metadata'].get('title_source') == 'user' and title != session['title'] else None
        session, updated = sessions.update_from_agent(
            conn, session, if_untitled=args.if_untitled, title=title, authorization_context=caller.authority)
    if updated:
        _publish_event('session.activity', {'session_id': session['id'], 'scope_id': session['scope_id'], 'event': 'updated',
                                            'title': session['title'], 'visibility': session['visibility'], 'pinned': bool(session['pinned'])})
    return {'address': session['id'], 'title': session['title'], 'users_title': given, 'updated': updated}


def _move(engine, caller, args, invocation) -> dict:
    with engine.begin() as conn:
        reserve_write_lock(conn)
        session = _own(conn, caller, args)
        _active(conn, session)
        project = _project(conn, caller, args.project)
        try:
            _, event = topic_list.move(conn, caller.authority, session['id'], {
                'project_id': project and project['id'], 'confirm_shared': True}, position_snapshot(), actor=f'agent:{caller.sid}')
        except topic_list.ListError as exc:
            raise TopicRefused(exc.code, address=session['id'], project=project and project['name']) from None
    if event:
        _publish_event('session.activity', event)
    return {'address': session['id'], 'title': session['title'], **_placed(project)}


def _active(conn, session) -> None:
    if session['status'] != 'active':
        raise TopicRefused('topic_archived', **topic_list.put_away(conn, [session['id']])[0])


def _end(engine, caller, args, invocation) -> dict:
    """The user is asked whether the topic can end, and decides (``core.topic_ending``)."""
    from core.mention_resolution import _configured_language
    from core.speech_route import ask_to_end

    sentence = ' '.join(args.message.split())
    if not re.search(r'\w', sentence):
        raise TopicRefused('no_sentence')
    language = _configured_language()  # Read the configuration before any write lock.
    with engine.connect() as conn:
        session = _own(conn, caller, args)
        # Asked again because the answer was lost, it finds its question, also where he has ended the topic since.
        if not conn.exec_driver_sql('SELECT 1 FROM agent_messages WHERE operation_key=? AND sender_session_id=?',
                                    (args.operation_key, caller.sid)).first():
            _active(conn, session)
    outcome = ask_to_end(engine, caller.sid, caller.handle, args, room=session['id'], sentence=sentence, language=language)
    if not outcome.pop('ok'):
        raise TopicRefused(outcome.pop('code'), **{'address': session['id'], **outcome})
    return {**outcome, 'title': session['title']}


def _only_the_user(engine, caller, args, invocation) -> dict:
    with engine.connect() as conn:
        raise TopicRefused('ask_the_user', address=_own(conn, caller, args)['id'])


def _restore(engine, caller, args, invocation) -> dict:
    with engine.begin() as conn:
        reserve_write_lock(conn)
        session = _own(conn, caller, args)
        facts = _facts(conn, session)
        try:
            if session['status'] == 'archived':
                sessions.set_partner_topic_archived(conn, session['id'], False, authorization_context=caller.authority, by_partner=True)
        except sessions.RestoreError:
            raise TopicRefused('project_archived', address=session['id'], project=facts['project']) from None
    _publish_event('session.activity', {
        'session_id': session['id'], 'scope_id': session['scope_id'], 'event': 'restored',
        'visibility': session['visibility'], 'project_id': session['project_id']})
    return {'address': session['id'], 'title': session['title']}


_VERBS = {
    'topic.list': _list,
    'topic.read': _read,
    'topic.new': _new,
    'topic.title': _rename,
    'topic.move': _move,
    'topic.end': _end,
    'topic.archive': _only_the_user,
    'topic.restore': _restore,
}
