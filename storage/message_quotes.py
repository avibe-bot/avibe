"""Chat-local quotes. Keep offsets, never a second SQL-visible copy of revisable words."""
from contextlib import contextmanager
import json
import logging

from sqlalchemy import func, select

from storage import context_visibility, message_revisions, room_numbers
from storage.models import messages
from storage.sender_identity import attach_sender_labels

KEY = '_chat_quote'


@contextmanager
def _optional(conn):
    # Reads and single-statement writes only. Never acknowledge a lost outer write.
    lost = message_revisions.rollback_guard(conn)
    try:
        yield
    except Exception as exc:
        if lost():
            raise
        logging.getLogger(__name__).warning('Chat quote unavailable: %s', type(exc).__name__)


def _sources(conn, targets):
    from storage.messages_service import _history_by_id, _in_chat

    page = _history_by_id().columns(*messages.c).subquery()
    m = page.c
    stmt = select(m.id, m.session_id, m.scope_id, m.type, m.context_seq, m.author, m.author_id, m.created_at,
                  m.content_text, m.content_json, func.json_extract(m.metadata_json, '$.topic_unsent').label('unsent')).where(
        _in_chat(page), m.platform == 'avibe', func.json_extract(m.metadata_json, '$.delivery_suppressed').is_not(1),
        ((m.author == 'user') & (m.type == 'user')) | ((m.author == 'agent') & m.type.in_(['output', 'result'])))
    mask = context_visibility.Membership(conn.connection.driver_connection)
    try:
        rows = conn.execute(stmt, {'ids': list({mid for _, mid in targets})})
        return {(r.session_id, r.id): dict(r._mapping) for r in rows
                if (r.session_id, r.id) in targets
                and not (r.unsent == 1 and r.author == 'user')
                and mask.message(r.session_id, r.id, r.context_seq)}
    finally:
        mask.close()


def _display(row, body):
    from storage.messages_service import _FIND_PROXY_IMG_RE, normalize_transcript_text

    # Never substitute persisted display names: access to the referenced room can change.
    text = row['content_text'] or body.get('text') or ''
    shown = normalize_transcript_text(text, {**body, 'references': []}, render_link_labels=True).strip()
    attachments = body.get('attachments') or []
    if not shown and not attachments and _FIND_PROXY_IMG_RE.search(text):
        attachments = [{'kind': 'image'}]
    return shown, attachments


def _fold(text):
    return ' '.join(text.split())


def request_key(value):
    if isinstance(value, dict) and isinstance(value.get('message_id'), str):
        selection = value.get('text')
        if selection is None or isinstance(selection, str):
            return value['message_id'], _fold(selection or '')
    return None


def capture(conn, sid, value, *, previous=None):
    """False persists the negative outcome for idempotent retries."""
    if value is None:
        return None
    with _optional(conn):
        mid, selection = request_key(value) or ('', '')
        row = _sources(conn, {(sid, mid)}).get((sid, mid))
        if not row:
            return False
        body = json.loads(row['content_json'] or '{}')
        text, attachments = _display(row, body)
        if not body.get('withdrawn') and (text or attachments):
            if row['author'] == 'agent' and body.get('revision'):
                # Sending a restored draft, or saving its text again, must not move
                # the selection onto a newer revision. Never accept a client version.
                with _optional(conn):
                    raw = conn.exec_driver_sql('''SELECT payload_json FROM runtime_records WHERE id=? AND
                        updated_at=coalesce(?,(SELECT composer_draft_updated_at FROM agent_sessions WHERE id=?))''',
                        ('draft-quote:' + sid, previous, sid)).scalar()
                    old = json.loads(raw) if raw else None
                    if old and old['message_id'] == mid and old['version'] != body.get('revision'):
                        quoted = _render(conn, sid, old, row, None, True)
                        if (quoted.get('selection') or '') == selection:
                            return old
            start = _fold(text).find(selection)
            span = [start, min(len(selection), 501)] if selection and start >= 0 else None
            return dict(message_id=mid, author=row['author'], at=row['created_at'],
                        version=body.get('revision') if row['author'] == 'agent' else None, span=span)
    return False


def _render(conn, sid, ref, row, subject, editable):
    mid = ref['message_id']
    result = dict(message_id=mid, number=None, author=ref['author'], at=ref['at'], author_name=None, state='withdrawn')
    if not row:
        return result
    result['number'] = row.get('number')
    body = json.loads(row['content_json'] or '{}')
    if body.get('withdrawn'):
        return result
    span = ref['span']
    if ref['version'] and body.get('revision') != ref['version']:
        saved = conn.exec_driver_sql('''SELECT display_json FROM message_revisions
            WHERE message_id=? AND revision=? AND author_session_id=?''', (mid, ref['version'], sid)).scalar()
        if saved:
            body = json.loads(saved)
            row = dict(row, content_text=None)
        else:
            span = None
    text, attachments = _display(row, body)
    if span:
        start, size = span
        text = _fold(text)[start:start + size]
    else:
        text = _fold(text.split('\n', 1)[0])
    if not text and attachments:
        item = attachments[0]
        if item.get('kind') == 'image':
            result['kind'] = 'image'
        else:
            result.update(kind='file', name=item.get('name'))
    if row['author'] == 'user' and row['author_id'] != f'remote:{subject}':
        result['author_name'] = row.get('sender_label')
    result.update(state='ok', text=text[:499] + '…' if len(text) > 500 else text)
    if editable:
        result['selection'] = text if span else None
    return result


def _answered(author, metadata):
    """The message a partner's word answers: it named it by its number. A client cannot claim one for a person's."""
    mid = metadata.get('answer_to') if author == 'agent' and isinstance(metadata, dict) else None
    return mid if isinstance(mid, str) else None


def project(conn, rows, context=None, *, editable=False):
    """Remove private fields before fallible reads. Resolve only within the parent chat."""
    pending = []
    for row in rows:
        content = row.get('content') or {}
        if isinstance(content, dict) and KEY in content:
            row['content'] = dict(content)
            ref = row['content'].pop(KEY)
            if ref is False:
                row['quote_dropped'] = True
            elif isinstance(ref, dict) and isinstance(ref.get('message_id'), str):
                pending.append((row, ref, (row.get('session_id'), ref['message_id'])))
        elif mid := _answered(row.get('author'), row.get('metadata')):
            pending.append((row, None, (row.get('session_id'), mid)))
    if pending and conn is not None:
        with _optional(conn):
            sources = _sources(conn, {key for _, _, key in pending})
            room_numbers.attach(conn, list(sources.values()))
            with _optional(conn):
                attach_sender_labels(conn, list(sources.values()))
            for row, ref, key in pending:
                with _optional(conn):
                    source = sources.get(key)
                    answers = ref is None
                    if answers:
                        if not source:
                            continue  # Nobody chose to show it, so its absence is not told either.
                        ref = dict(message_id=key[1], author=source['author'], at=source['created_at'], version=None, span=None)
                    row['quote'] = _render(conn, key[0], ref, source, getattr(context, 'subject', None), editable)
                    if answers:
                        row['quote']['answers'] = True
    return rows


def saved(conn, pairs, context=None):
    """Search hits and buffered SSE frames must not replay stale quote text."""
    from storage.messages_service import _history_by_id, _parse_json_dict

    hits = {(sid, r.get('id')): r for sid, r in pairs}
    if hits:
        with _optional(conn):
            m = _history_by_id().columns(*messages.c).subquery().c
            sources = conn.execute(select(m.session_id, m.id, m.author, m.content_json, m.metadata_json),
                                   {'ids': [mid for _, mid in hits]})
            refs = []
            for sid, mid, author, raw, meta in sources:
                if (sid, mid) not in hits:
                    continue
                if raw and KEY in raw and (ref := _parse_json_dict(raw).get(KEY)):
                    refs.append({'session_id': sid, 'id': mid, 'content': {KEY: ref}})
                elif meta and 'answer_to' in meta:
                    refs.append({'session_id': sid, 'id': mid, 'author': author, 'metadata': _parse_json_dict(meta)})
            for entry in project(conn, refs, context):
                if 'quote' in entry:
                    hits[entry['session_id'], entry['id']]['quote'] = entry['quote']


def save_draft(conn, sid, stamp, value, previous):
    key = 'draft-quote:' + sid
    with _optional(conn):
        if value is ...:
            conn.exec_driver_sql('UPDATE runtime_records SET updated_at=? WHERE id=? AND updated_at=?',
                                 (stamp, key, previous))
        elif ref := capture(conn, sid, value, previous=previous):
            conn.exec_driver_sql('''INSERT INTO runtime_records(id,record_type,record_key,payload_json,created_at,updated_at)
                VALUES (?,'draft_quote',?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                payload_json=excluded.payload_json, updated_at=excluded.updated_at''',
                (key, sid, json.dumps(ref), stamp, stamp))
        else:
            conn.exec_driver_sql('DELETE FROM runtime_records WHERE id=?', (key,))


def draft(conn, sid, stamp, context):
    with _optional(conn):
        raw = stamp and conn.exec_driver_sql('SELECT payload_json FROM runtime_records WHERE id=? AND updated_at=?',
                                             ('draft-quote:' + sid, stamp)).scalar()
        if raw:
            row = {'session_id': sid, 'content': {KEY: json.loads(raw)}}
            project(conn, [row], context, editable=True)
            if 'quote' in row:
                return {'quote': row['quote']}
    return {}
