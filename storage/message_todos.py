"""Shared to-dos and private keeps. Mutations run in the caller's write transaction."""
from datetime import datetime, timedelta, timezone
import json
import re

from sqlalchemy import select

from storage import agent_session_rows as sessions, message_quotes as quotes, message_reactions as reactions, rooms
from storage import project_access_service as access, sender_identity
from storage.models import message_todos, message_keeps


def _now():
    return datetime.now(timezone.utc)


def _place(words):
    return reactions.on_words('', words['nth'], quotes.letters(words['text'])) if words else ''


def _passage(source, words):
    if words is None:
        return None
    if not isinstance(words, dict) or type(words.get('nth')) is not int or not isinstance(words.get('text'), str):
        raise ValueError('invalid_words')
    text, nth = quotes.shown(source), words['nth']
    found = quotes.places(text)(words['text'])
    if not 0 <= nth < len(found):
        raise ValueError('message_changed')
    start, end = found[nth]
    return {'text': ' '.join(text.split())[start:end], 'nth': nth, 'of': len(found)}


def _line(conn, source, words, context):
    from core.mention_resolution import render_plain_mentions_in_conn

    if words:
        return words['text']
    text = render_plain_mentions_in_conn(conn, quotes.shown(source), authorization_context=context)
    line = next((s.strip() for s in re.sub('[*_`>#]', '', text).splitlines() if s.strip()), '')
    end = re.search('[。！？!?]', line)
    return line[:end.start()] if end and end.start() > 4 else line


def _key(message_id, n):
    return (message_todos.c.message_id == message_id) & (message_todos.c.n == n)


def put(conn, room, message_id, n, *, by, line=None, hurry=None, ends_topic=False, note=None, words=None) -> bool:
    old = conn.execute(select(message_todos).where(_key(message_id, n))).mappings().first()
    if old:
        if old['struck_by'] == 'moved':
            return False
        values = dict(struck_at=None, struck_by=None, why=None)
        if by == reactions.AGENT:
            values.update(line=line, hurry=hurry, ends_topic=ends_topic, note=note)
        if all(old[k] == v for k, v in values.items()):
            return False
        conn.execute(message_todos.update().where(_key(message_id, n)).values(**values))
    else:
        conn.execute(message_todos.insert().values(message_id=message_id, n=n, session_id=room, put_by=by,
            put_at=_now().isoformat(), line=line, hurry=hurry, ends_topic=ends_topic, note=note,
            words_json=json.dumps(words) if words else None))
    return True


def strike(conn, message_id, n, *, by, why=None) -> bool:
    return bool(conn.execute(message_todos.update().where(_key(message_id, n), message_todos.c.struck_at.is_(None))
                .values(struck_at=_now().isoformat(), struck_by=by, why=why)).rowcount)


def better_line(conn, message_id, n, line) -> bool:
    return bool(conn.execute(message_todos.update().where(_key(message_id, n), message_todos.c.line.is_not(line))
                .values(line=line)).rowcount)


def _room(conn, sid, context, *, todo):
    from storage import empty_topic

    row = conn.exec_driver_sql('SELECT status,title,visibility,scope_id,metadata_json FROM agent_sessions WHERE id=?', (sid,)).first()
    if not row or (context and not empty_topic.visible_to_context(row.metadata_json, context)):
        return None
    topic = sessions.is_partner_topic(sid)
    if topic:
        person = rooms.person_of(conn, sid)
        if not person:
            return None
    else:
        person = sid if sessions.visible_bot_session_agent_id(conn, sid) else None
        if not person and (todo or sessions.is_bot_session(conn, sid)):
            return None
    if context and not access.manages(context) and not access.get_effective_session_role(conn, context, sid, bot_conversation=True):
        return None
    pid = access.project_id_from_scope_id(row.scope_id)
    if todo and pid and not access.is_active_project(conn, pid):
        return None
    return dict(session_id=sid, partner=rooms.address_of(person) if person else None, topic=row.title if topic else None,
                title=row.title, ended=row.status == 'archived', archived=json.loads(row.metadata_json).get('archived') or {})


def _rows(conn, marks, context=None):
    marks = list(marks)
    targets = {(r.session_id, r.message_id) for r in marks}
    if not targets:
        return
    sources = quotes._sources(conn, targets)
    chats = {sid: _room(conn, sid, context, todo=True) for sid, _ in targets}
    for r in marks:
        chat, source = chats[r.session_id], sources.get((r.session_id, r.message_id))
        if not chat or not source or (body := json.loads(source['content_json'] or '{}')).get('withdrawn'):
            continue
        words = json.loads(r.words_json) if r.words_json else None
        answered = source['created_at'] if not r.n and body.get('quick_reply_chosen') is not None else None
        state = 'struck' if r.struck_at else 'gone' if chat['ended'] else 'answered' if answered else 'waits'
        yield dict(id=f'{r.message_id}:{r.n}', message_id=r.message_id, n=r.n, room=r.session_id, state=state,
                   session_id=r.session_id, partner=chat['partner'], topic=chat['topic'], kind='ending' if r.ends_topic else 'message',
                   line=r.line or _line(conn, source, words, context), words=words, hurry=r.hurry, by=r.put_by, at=r.put_at,
                   answered_at=answered, answered_by=reactions.OWNER if answered else None, why=r.why,
                   struck_at=r.struck_at or chat['archived'].get('at'), struck_by=r.struck_by or ('ended' if chat['ended'] else None))


def of(conn, message_id, n, context=None) -> dict | None:
    rows = conn.execute(select(message_todos).where(_key(message_id, n)))
    return next(_rows(conn, rows, context), None)


def open_in(conn, rooms) -> list[dict]:
    t = message_todos.c
    rows = conn.execute(select(message_todos).where(t.session_id.in_(rooms), t.struck_at.is_(None)))
    return [row for row in _rows(conn, rows) if row['state'] != 'gone']


def _public(conn, row, context):
    if not row or row['struck_by'] == 'moved':
        return None
    row.pop('room')
    if row.pop('state') in ('waits', 'answered'):
        for field in ('why', 'struck_at', 'struck_by'):
            del row[field]
    for field in ('by', 'answered_by', 'struck_by'):
        if key := row.get(field):
            if key == reactions.person(context):
                row[field] = {'kind': 'me'}
            elif key in (reactions.AGENT, 'ended'):
                row[field] = {'kind': 'partner' if key == reactions.AGENT else 'ended'}
            else:
                subject = key.removeprefix('remote:')
                labels = sender_identity.resolve_sender_labels(conn, [subject], instance_id=context.instance_id or '')
                row[field] = {'kind': 'person', 'name': labels.get(subject, '')}
    return row


def listed(conn, context) -> dict:
    now = _now()
    today = now.astimezone().date()
    t = message_todos.c
    marks = conn.execute(select(message_todos).where(t.struck_at.is_(None)).union_all(
        select(message_todos).where(t.struck_at >= (now - timedelta(days=2)).isoformat())))
    waiting, pale, struck = [], [], []
    for row in _rows(conn, marks, context):
        if row['state'] in ('struck', 'gone'):
            if row['struck_by'] != 'moved' and row['struck_at'] and datetime.fromisoformat(row['struck_at']).astimezone().date() == today:
                struck.append(_public(conn, row, context))
        elif not row['answered_at']:
            waiting.append(_public(conn, row, context))
        elif datetime.fromisoformat(row['answered_at']) > now - timedelta(days=3):
            pale.append(_public(conn, row, context))
    waiting.sort(key=lambda r: (('urgent', None, 'later').index(r['hurry']), r['at'], r['id']))
    pale.sort(key=lambda r: r['answered_at'], reverse=True)
    struck.sort(key=lambda r: r['struck_at'], reverse=True)
    return dict(todos=waiting+pale, struck_today=struck, server_time=now.isoformat())


def keeps(conn, context) -> dict:
    result, chats = [], {}
    rows = conn.exec_driver_sql('''SELECT k.*,m.session_id FROM message_keeps k CROSS JOIN messages m
        ON m.id=k.message_id WHERE k.person=? ORDER BY k.kept_at DESC''', (reactions.person(context),))
    for r in rows:
        if r.session_id not in chats:
            chats[r.session_id] = _room(conn, r.session_id, context, todo=False)
        if not (chat := chats[r.session_id]):
            continue
        source = quotes.source(conn, r.session_id, r.message_id)
        if not source or json.loads(source['content_json'] or '{}').get('withdrawn'):
            continue
        words = json.loads(r.words_json) if r.words_json else None
        result.append(dict(id=r.message_id+r.place, message_id=r.message_id, session_id=r.session_id, title=chat['title'],
                           partner=chat['partner'], topic=chat['topic'], line=_line(conn, source, words, context), words=words, at=r.kept_at))
        if len(result) == 500:
            break
    return {'keeps': result}


def change(conn, context, room, mid, data, *, todo, tell=None):
    """``tell``: says to the partner what a person has done here, given what it was before (``core.todos.changed``)."""
    from core.reactions import target

    sessions.reserve_write_lock(conn)
    chat = _room(conn, room, context, todo=todo)
    if not chat or not (source := target(conn, room, mid)):
        raise LookupError
    if todo and chat['ended']:
        raise ValueError('topic_ended')
    if not isinstance(data, dict):
        raise ValueError('invalid_request')
    who = reactions.person(context)
    words = _passage(source, data.get('words'))
    place = _place(words)
    if not todo:
        if type(data.get('kept')) is not bool:
            raise ValueError('invalid_request')
        if data['kept']:
            stmt = message_keeps.insert().prefix_with('OR IGNORE').values(person=who, message_id=mid, place=place,
                    kept_at=_now().isoformat(), words_json=json.dumps(words) if words else None)
        else:
            k = message_keeps.c
            stmt = message_keeps.delete().where(k.person == who, k.message_id == mid, k.place == place)
        return {'kept': data['kept']}, bool(conn.execute(stmt).rowcount)
    if ('waits' in data) == ('hurry' in data) or type(data.get('waits', True)) is not bool or data.get('hurry') not in (None, 'urgent', 'later'):
        raise ValueError('invalid_request')
    if 'n' in data:
        n = data['n']
        if words or type(n) is not int or not 0 <= n < 2**63:
            raise ValueError('invalid_request')
        if not conn.execute(select(message_todos.c.n).where(_key(mid, n))).first():
            raise LookupError
    else:
        rows = conn.exec_driver_sql('SELECT n,words_json FROM message_todos WHERE message_id=? AND n>0 ORDER BY n', (mid,)).all()
        n = next((i for i, raw in rows if _place(json.loads(raw) if raw else None) == place), None)
        if n is None:
            if not data.get('waits'):
                return {'todo': None, 'changed': False}, False
            n = rows[-1].n+1 if rows else 1
    before = of(conn, mid, n) if tell else None
    if 'hurry' in data:
        changed = bool(conn.execute(message_todos.update().where(_key(mid, n), message_todos.c.hurry.is_not(data['hurry']))
                                    .values(hurry=data['hurry'])).rowcount)
    elif data['waits']:
        changed = put(conn, room, mid, n, by=who, words=words)
    else:
        changed = strike(conn, mid, n, by=who)
    if changed and tell:
        tell(n, before)
    return {'todo': _public(conn, of(conn, mid, n, context), context), 'changed': changed}, changed


def publish(engine, room) -> None:
    from vibe.sse_broker import broker

    broker.publish('todos.changed', {'session_id': room})
