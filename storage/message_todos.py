"""Shared to-dos and private keeps. Mutations run in the caller's write transaction."""
from datetime import datetime, timedelta, timezone
import json
import re

from sqlalchemy import select

from storage import agent_session_rows as sessions, message_quotes as quotes, message_reactions as reactions, room_numbers, rooms
from storage import archive_reads, session_archive
from storage import message_deliveries as deliveries, project_access_service as access, sender_identity
from storage.models import agent_sessions, message_todos, message_keeps, scope_settings


def _now():
    return datetime.now(timezone.utc)


def _place(words):
    return reactions.on_words('', words['nth'], quotes.letters(words['text'])) if words else ''


def _passage(source, words, removing):
    if words is None:
        return None
    if not isinstance(words, dict) or type(words.get('nth')) is not int or not isinstance(words.get('text'), str):
        raise ValueError('invalid_words')
    if removing:
        return words  # The selection can be removed even when no longer in the source.
    text, nth = quotes.shown(source), words['nth']
    found = quotes.places(text)(words['text'])
    if not 0 <= nth < len(found):
        raise ValueError('message_changed')
    start, end = found[nth]
    return {'text': ' '.join(text.split())[start:end], 'nth': nth, 'of': len(found)}


def _words(source, raw):
    if raw:
        words = json.loads(raw)
        return dict(words, stands=reactions.place(quotes.places(quotes.shown(source)), words) is not None)


def _line(conn, source, words, context):
    from core.mention_resolution import render_plain_mentions_in_conn

    if words:
        return words['text']
    text = render_plain_mentions_in_conn(conn, quotes.shown(source), authorization_context=context)
    # shown() already parses links and Markdown; leave literal punctuation in names intact.
    line = next((s.strip() for s in text.replace(' | ', ' ').splitlines() if s.strip() and s.strip() != '---'), '')
    if not line:
        files = json.loads(source['content_json'] or '{}').get('attachments') or []
        return (files[0].get('name') or '') if files else ''
    end = re.search('[。！？!?]', line)
    return line[:end.start()] if end and end.start() > 4 else line


def _key(message_id, n):
    return (message_todos.c.message_id == message_id) & (message_todos.c.n == n)


def put(conn, room, message_id, n, *, by, line=None, hurry=None, ends_topic=False, note=None, words=None, anew=False) -> bool:
    old = conn.execute(select(message_todos).where(_key(message_id, n))).mappings().first()
    if old:
        if old['struck_by'] == 'moved':
            return False
        values = dict(struck_at=None, struck_by=None, why=None)
        if words:
            values.update(words_json=json.dumps(words))
        if anew:
            values.update(put_at=_now().isoformat(), put_by=by, line=None, hurry=None,
                          answered_delivery_id=None, earlier_answers_json=None)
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
    from storage import matters, message_reactions

    if not n and by == message_reactions.AGENT:
        with matters.aside(conn, message_id):
            matters.let_go(conn, message_id)
    return bool(conn.execute(message_todos.update().where(_key(message_id, n), message_todos.c.struck_at.is_(None))
                .values(struck_at=_now().isoformat(), struck_by=by, why=why)).rowcount)


def better_line(conn, message_id, n, line) -> bool:
    return bool(conn.execute(message_todos.update().where(_key(message_id, n), message_todos.c.line.is_not(line))
                .values(line=line)).rowcount)


def _rooms(conn, ids, context, *, todo):
    from storage import empty_topic

    visible = {row.bot_agent_id: row.id for row in conn.execute(sessions._visible_bot_sessions())}
    main = set(visible.values())
    manager = not context or access.manages(context)
    topics = not context or not manager or access.can_read_partner_topic(conn, context)
    result = {}
    s, p = agent_sessions.c, scope_settings.c
    rows = conn.execute(select(s.id, s.title, s.status, s.metadata_json, s.visibility, s.agent_backend, p.enabled).select_from(
        agent_sessions.outerjoin(scope_settings, p.scope_id == s.scope_id)).where(s.id.in_(ids)))
    for sid, title, status, raw, visibility, backend, enabled in rows:
        meta, topic = json.loads(raw), sessions.is_partner_topic(sid)
        if context and not empty_topic.visible_to_context(meta, context):
            continue
        person = visible.get(meta.get('partner_agent_id')) if topic else sid if sid in main else None
        if topic and (not topics or not person):
            continue
        if todo and (enabled == 0 or sessions.session_is_runtime_owned(session_id=sid, visibility=visibility)):
            continue
        if not person and sessions.is_bot_session(conn, sid):
            continue  # The partner is gone.
        if not manager and not access.get_effective_session_role(conn, context, sid, bot_conversation=True):
            continue
        result[sid] = dict(session_id=sid, person=person or sid, partner=rooms.address_of(person, conn=conn) if person else None,
                           topic=title if topic else None,
                           title=title, agent_backend=backend, ended=status == 'archived', archived=meta.get('archived') or {})
    return result


def _answers(row):
    return [row.answered_delivery_id, *json.loads(row.earlier_answers_json or '[]')] if row.answered_delivery_id else []


def remember(conn, room, delivery_id, card, whole, passages, *, button: bool):
    """Only claims verified at admission. Keep earlier replies too: the last can be taken back."""
    targets = {(card, 0)} if card else set()
    if card and button:
        # A press answers existing whole-message marks, not a selection or a mark added later.
        t = message_todos.c
        targets.update((card, n) for n in conn.scalars(select(t.n).where(
            t.message_id == card, t.session_id == room, t.n > 0, t.words_json.is_(None))))
    for ref in (whole, *(passages or [])):
        if not ref or ref.get('letter'):
            continue
        mid = ref['message_id']
        span = ref['span']
        for row in conn.exec_driver_sql('SELECT n,words_json FROM message_todos WHERE message_id=? AND session_id=?', (mid, room)):
            if not row.n or (not span and not row.words_json):
                targets.add((mid, row.n))
            elif span and row.words_json:
                source = quotes.source(conn, room, mid)
                then = quotes._as_of(conn, room, source, json.loads(source['content_json']), ref['version']) if source else None
                if then:
                    words = json.loads(row.words_json)
                    place = reactions.place(quotes.places(quotes._display(*then)[0]), words)
                    if place and [place[0], min(501, place[1]-place[0])] == span:
                        targets.add((mid, row.n))
    for mid, n in targets:
        old = conn.execute(select(message_todos).where(_key(mid, n), message_todos.c.session_id == room)).first()
        if old and delivery_id not in (previous := _answers(old)):
            conn.execute(message_todos.update().where(_key(mid, n)).values(
                answered_delivery_id=delivery_id, earlier_answers_json=json.dumps(previous)))


def answered_in(conn, delivery_ids) -> list[str]:
    """Seek only the input in hand. When two answers queue, the latest carries the reminder."""
    t = message_todos.c
    return list(conn.scalars(select(t.message_id).where(t.answered_delivery_id.in_(delivery_ids), t.n == 0, t.struck_at.is_(None))))


def _answer_ids(conn, row):
    ids = _answers(row)
    if not row.n and not ids:
        ids = list(conn.exec_driver_sql('''SELECT delivery_id FROM message_answer_operations
            WHERE session_id=? AND request_id=? AND delivery_id IS NOT NULL''', (row.session_id, row.message_id)).scalars())
    return ids


def _answer(conn, row, body, source, decided_by, answers):
    from vibe.authorization import context_from_session_payload

    ids = _answer_ids(conn, row)
    for did in ids:
        delivery = answers.get(did) or deliveries.get_delivery(conn, did)
        if delivery and delivery['state'] != 'retired':
            snapshot = deliveries.message_for_delivery(conn, delivery) or delivery['snapshot_json']
            context = context_from_session_payload(deliveries.admitted_authority(snapshot) or {})
            return delivery['submitted_at'], reactions.person(context)
    # A choice without a Delivery has its own clock. Only the partner's row can
    # fall back to the question's date for older messages with no press time.
    pressed = body.get('quick_reply_chosen_at')
    if not row.words_json and pressed and body.get('quick_reply_chosen'):
        if not row.n or deliveries._utc_instant(pressed) > deliveries._utc_instant(row.put_at):
            return pressed, (decided_by or 'other') if body.get('end_topic') else reactions.OWNER
    if not row.n and not ids and body.get('quick_reply_chosen') is not None:
        return pressed or source['created_at'], reactions.OWNER
    if row.ends_topic and body.get('end_topic'):
        return None, None  # Its two buttons decide it, and until then it stands.
    return _by_emoji(conn, row, source)


def _by_emoji(conn, row, source):
    """The first emoji a person has there now and put there after this to-do: on the whole message, or on some of its words.
    Where the to-do is only some words, on words that reach into them. Nothing is kept of it: taken back, it waits again."""
    standing = quotes.places(quotes.shown(source)) if (there := reactions.of_people(conn, row.message_id)) else None
    mine = reactions.place(standing, json.loads(row.words_json)) if there and row.words_json else None
    for key, each in there:
        if deliveries._utc_instant(each['at']) <= deliveries._utc_instant(row.put_at):
            continue
        if reactions.is_on_words(key):
            words = reactions.place(standing, each)
            if not words or row.words_json and not (mine and words[0] < mine[1] and mine[0] < words[1]):
                continue
        return each['at'], reactions.whose(key)
    return None, None


def _rows(conn, marks, context=None, *, failed=None, cutoff=None):
    marks = list(marks)
    if not marks:
        return
    chats = _rooms(conn, {r.session_id for r in marks}, context, todo=True)
    answers = {}
    with archive_reads.snapshot(conn) as db:
        if db is not None:
            # A partner's Turn owns the Delivery even if the topic owns the
            # question. Seek that one verified answer, not the partner's chat.
            people = {sid: chat['person'] for sid, chat in chats.items()}
            live = session_archive.pointers(db, set(people.values()) | set(chats))
            kept = []
            for r in marks:
                room = r.session_id
                person = people.get(room)
                if person and (room in live or person in live) and not (failed and room in failed):
                    try:
                        for did in _answer_ids(conn, r):
                            answer = answers.get(did) or deliveries.get_delivery(conn, did) or archive_reads.native_row(
                                db, 'delivery_id', did, target=person if person in live else room)
                            if answer and answer['state'] != 'retired':
                                answers[did] = answer
                                break
                    except session_archive.ArchiveUnavailable as exc:
                        if failed is None:
                            raise session_archive.ArchiveUnavailable(sessions=[room]) from exc
                        failed.add(room)
                    latest = answers.get(r.answered_delivery_id)
                    if cutoff and not r.struck_at and latest and deliveries._utc_instant(latest['submitted_at']) < cutoff:
                        continue
                kept.append(r)
            marks = kept
        owners = {r.session_id for r in marks if r.session_id in chats}
        kinds = {'messages', 'agent_events', 'message_revisions'}
        scope = (archive_reads.projection(conn, owners, kinds=kinds) if failed is None else
                 archive_reads.list_projection(conn, owners, failed, kinds=kinds))
        with scope:
            targets = {(r.session_id, r.message_id) for r in marks if r.session_id in chats and not (failed and r.session_id in failed)}
            with quotes._sources(conn, targets, gone=True) as sources:
                yield from _render_rows(conn, marks, context, chats, sources, failed, answers)


def _render_rows(conn, marks, context, chats, sources, failed, answers):
    decisions = {r.message_id: r.struck_by for r in marks if r.ends_topic and not r.n and r.struck_by != 'moved'}
    for r in marks:
        chat, source = chats.get(r.session_id), sources.get((r.session_id, r.message_id))
        if chat and failed and r.session_id in failed:
            if r.struck_at is None and not chat['ended']:
                yield dict(id=f'{r.message_id}:{r.n}', message_id=r.message_id, n=r.n, session_id=r.session_id,
                           title=chat['title'], at=r.put_at, line=None, archive_unavailable=True)
            continue
        if not chat or not source or (body := json.loads(source['content_json'] or '{}')).get('withdrawn'):
            continue
        words = _words(source, r.words_json)
        answered, who = _answer(conn, r, body, source, decisions.get(r.message_id), answers)
        state = 'struck' if r.struck_at else 'gone' if chat['ended'] else 'answered' if answered else 'waits'
        yield dict(id=f'{r.message_id}:{r.n}', message_id=r.message_id, n=r.n, room=r.session_id, state=state,
                   session_id=r.session_id, partner=chat['partner'], topic=chat['topic'], title=chat['title'],
                   agent_backend=chat['agent_backend'], kind='ending' if r.ends_topic and body.get('end_topic') else 'message',
                   line=r.line or _line(conn, source, words, context), words=words, hurry=r.hurry, by=r.put_by, at=r.put_at,
                   answered_at=answered, answered_by=who, why=r.why, note=r.note if r.ends_topic else None,
                   struck_at=r.struck_at or chat['archived'].get('at'), struck_by=r.struck_by or ('ended' if chat['ended'] else None))


def of(conn, message_id, n, context=None) -> dict | None:
    rows = conn.execute(select(message_todos).where(_key(message_id, n)))
    return next(_rows(conn, rows, context), None)


def open_on(conn, message_id) -> bool:
    """Whether something of this message stands on the list, so that an emoji on it can change a row. Also one answered so
    long ago that no page shows it, and none would know that it waits again."""
    return conn.execute(select(message_todos.c.n).where(message_todos.c.message_id == message_id, message_todos.c.struck_at.is_(None))).first() is not None


def open_in(conn, rooms) -> list[dict]:
    t = message_todos.c
    rows = conn.execute(select(message_todos).where(t.session_id.in_(rooms), t.struck_at.is_(None)))
    return [row for row in _rows(conn, rows) if row['state'] != 'gone']


def _speakers(conn, rows, context):
    keys = {row.get(k) for row in rows for k in ('by', 'struck_by', 'answered_by')}
    writers = {key: ('local' if key == reactions.OWNER else key, {}) for key in keys
               if key and (key == reactions.OWNER or key.startswith('remote:'))}
    return sender_identity.row_speakers(conn, writers, context)


def _public(conn, row, context, speakers=None):
    if not row or row['struck_by'] == 'moved':
        return None
    if speakers is None:
        speakers = _speakers(conn, [row], context)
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
                speaker = speakers.get(key) or {'kind': 'owner' if key == reactions.OWNER else 'other'}
                row[field] = {'kind': 'me'} if speaker['kind'] == 'you' else speaker
    return row


def listed(conn, context) -> dict:
    now = _now()
    today = now.astimezone().date()
    # Exclude old, delivered replies before fetching any of the messages or their rooms.
    marks = conn.exec_driver_sql('''SELECT t.* FROM message_todos t INDEXED BY ix_todos_open
        WHERE struck_at IS NULL AND NOT EXISTS (SELECT 1 FROM message_deliveries d WHERE d.id=t.answered_delivery_id
            AND d.state!='retired' AND julianday(d.submitted_at)<julianday(?))
        UNION ALL SELECT * FROM message_todos WHERE struck_at>=?''',
        ((now - timedelta(days=3)).isoformat(), (now - timedelta(days=2)).isoformat()))
    waiting, pale, struck, unavailable = [], [], [], []
    failed = set()
    rows = list(_rows(conn, marks, context, failed=failed, cutoff=now - timedelta(days=3)))
    speakers = _speakers(conn, rows, context)
    for row in rows:
        if row.get('archive_unavailable'):
            unavailable.append(row)
        elif row['state'] in ('struck', 'gone'):
            if row['struck_by'] != 'moved' and row['struck_at'] and deliveries._utc_instant(row['struck_at']).astimezone().date() == today:
                struck.append(_public(conn, row, context, speakers))
        elif not row['answered_at']:
            waiting.append(_public(conn, row, context, speakers))
        elif deliveries._utc_instant(row['answered_at']) > now - timedelta(days=3):
            pale.append(_public(conn, row, context, speakers))
    waiting.sort(key=lambda r: (('urgent', None, 'later').index(r['hurry']), r['at'], r['id']))
    pale.sort(key=lambda r: r['answered_at'], reverse=True)
    struck.sort(key=lambda r: r['struck_at'], reverse=True)
    return archive_reads.report(dict(todos=waiting+pale+unavailable, struck_today=struck, server_time=now.isoformat()), failed)


def keeps(conn, context) -> dict:
    # Only a keep has a hot owner witness. It is not authority to read the
    # message: recheck the reader's access, live pointer and actual row.
    who = reactions.person(context)
    result = []
    failed = set()
    with archive_reads.snapshot(conn) as db:
        rows = conn.exec_driver_sql('''SELECT k.*, coalesce(m.session_id, json_extract(w.value_json, '$'),
            (SELECT t.session_id FROM message_todos t WHERE t.message_id=k.message_id LIMIT 1),
            (SELECT n.receiver_session_id FROM agent_messages n WHERE n.room_message_id=k.message_id LIMIT 1)) AS session_id
            FROM message_keeps k LEFT JOIN main.messages m ON m.id=k.message_id
            LEFT JOIN state_meta w ON w.key='archive.keep:'||k.message_id
            WHERE k.person=? ORDER BY k.kept_at DESC''', (who,)).mappings().all()
        unplaced = {r['message_id'] for r in rows if not r['session_id']}
        resolved = {}
        if unplaced and db is not None:
            from storage.archive_rows import registry
            try:
                with session_archive.reader(session_archive.archive_path(registry(db))) as cold:
                    for mid in unplaced:
                        loc = cold.execute('SELECT session_id FROM archived_message_loc WHERE message_id=?', (mid,)).fetchone()
                        if loc and session_archive.pointers(db, [loc[0]]):
                            resolved[mid] = loc[0]
            except session_archive.ArchiveUnavailable:
                pass  # An orphaned keep names no owner. Never blame all live rooms.
        ids = {r['session_id'] or resolved.get(r['message_id']) for r in rows} - {None}
        chats = _rooms(conn, ids, context, todo=False) if ids else {}
        archived = session_archive.pointers(db, chats) if db is not None else {}
        with archive_reads.list_projection(conn, chats, failed, kinds={'messages', 'agent_events', 'message_revisions'}):
            for r in rows:
                mid = r['message_id']
                sid = r['session_id'] or resolved.get(mid)
                item = dict(id=mid+r['place'], message_id=mid, at=r['kept_at'])
                if sid and sid not in chats:
                    continue
                if sid in failed:
                    result.append(dict(item, session_id=sid, title=chats[sid]['title'], line=None, archive_unavailable=True))
                elif not sid or not (source := quotes.source(conn, sid, mid, gone=True)):
                    # Only an archived chat can have lost sight of its message. Anywhere else it was deleted
                    # with its chat, and such a keep stays as silent as it always was.
                    if sid in archived:
                        result.append(dict(item, not_found=True))
                elif not json.loads(source['content_json'] or '{}').get('withdrawn'):
                    words = _words(source, r['words_json'])
                    chat = chats[sid]
                    result.append(dict(item, session_id=sid, title=chat['title'], partner=chat['partner'], topic=chat['topic'],
                                       agent_backend=chat['agent_backend'], line=_line(conn, source, words, context), words=words))
                if len(result) == 500:
                    break
    return archive_reads.report({'keeps': result}, {r['session_id'] for r in result if r.get('archive_unavailable')})


def _keep_time(at) -> str:
    """Undo sends the original GET value. Keep the UTC spelling used by the ordered index."""
    now = _now()
    if isinstance(at, str) and len(at) <= 32 and at.endswith('+00:00'):
        try:
            then = datetime.fromisoformat(at)
            if then.isoformat() == at and then <= now:
                return at
        except ValueError:
            pass
    return now.isoformat()


def change(conn, context, room, mid, data, *, todo, tell=None):
    """``tell``: says to the partner what a person has done here, given what it was before (``core.todos.changed``).
    What was taken out of the chat since can lose its mark, and gets no new one."""
    from core.reactions import target

    sessions.reserve_write_lock(conn)
    chat = _rooms(conn, [room], context, todo=todo).get(room)
    if not chat or not (source := target(conn, room, mid, gone=True)):
        raise LookupError
    there = bool(target(conn, room, mid))
    if todo and chat['ended']:
        raise ValueError('topic_ended')
    if not isinstance(data, dict):
        raise ValueError('invalid_request')
    who = reactions.person(context)
    words = _passage(source, data.get('words'), data.get('waits' if todo else 'kept') is False)
    place = _place(words)
    if not todo:
        if type(data.get('kept')) is not bool:
            raise ValueError('invalid_request')
        if data['kept']:
            if not there and 'at' not in data:  # Undo names the time it was kept at.
                raise LookupError
            from sqlalchemy.dialects.sqlite import insert

            stmt = insert(message_keeps).values(person=who, message_id=mid, place=place,
                    kept_at=_keep_time(data.get('at')), words_json=json.dumps(words) if words else None)
            if 'at' in data:
                stmt = stmt.on_conflict_do_nothing()
            else:
                stmt = stmt.on_conflict_do_update(set_={'words_json': stmt.excluded.words_json},
                        where=message_keeps.c.words_json.is_not(stmt.excluded.words_json))
        else:
            k = message_keeps.c
            stmt = message_keeps.delete().where(k.person == who, k.message_id == mid, k.place == place)
        changed = bool(conn.execute(stmt).rowcount)
        if data['kept']:
            conn.exec_driver_sql('''INSERT INTO state_meta(key,value_json,updated_at) VALUES(?,?,CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at''',
                ('archive.keep:' + mid, json.dumps(room)))
        else:
            conn.exec_driver_sql('''DELETE FROM state_meta WHERE key=? AND NOT EXISTS (
                SELECT 1 FROM message_keeps WHERE message_id=?)''', ('archive.keep:' + mid, mid))
        return {'kept': data['kept']}, changed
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
            if not there:
                raise LookupError
            n = rows[-1].n+1 if rows else 1
    before = of(conn, mid, n)
    if 'hurry' in data:
        changed = bool(conn.execute(message_todos.update().where(_key(mid, n), message_todos.c.hurry.is_not(data['hurry']))
                                    .values(hurry=data['hurry'])).rowcount)
    elif data['waits']:
        # Re-selecting a finished or expired mark starts over; restoring by number does not.
        answered = before and before['answered_at']
        aged = answered and deliveries._utc_instant(answered) <= _now() - timedelta(days=3)
        anew = 'n' not in data and bool(before and (before['struck_at'] or aged))
        changed = put(conn, room, mid, n, by=who, words=words, anew=anew)
        if room_numbers.number_for(conn, room, mid) is None:
            room_numbers.older(conn, room, dict(source))
    else:
        changed = strike(conn, mid, n, by=who)
    if changed and tell:
        tell(n, before)
    return {'todo': _public(conn, of(conn, mid, n, context), context), 'changed': changed}, changed


def publish(engine, room) -> None:
    """From the page's process, or from the service, where a partner puts something in or strikes it."""
    from core.speech import _emit_lifecycle

    _emit_lifecycle('todos.changed', {'session_id': room})
