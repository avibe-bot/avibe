"""An owner-only history for inputs delivered to a partner's permanent Session."""
import json
import logging

from sqlalchemy import func, select

from core import topics
from core.im_reply import Refused
from storage import message_deliveries as deliveries, messages_service, project_access_service as access
from storage import topic_list, workbench_sessions_service as sessions
from storage.agent_session_rows import is_partner_topic, reserve_write_lock, visible_bot_session_agent_id
from storage.models import agent_events, agent_sessions, messages

PENDING = 'partner_topic_publications'


def create(conn, context, handle, project_id):
    if not access.partner_topic_owner(context):
        raise topic_list.ListError(403, 'forbidden')
    reserve_write_lock(conn)
    topic_list.require_enabled(conn)
    sid = sessions.create_partner_topic(conn, agent_id=visible_bot_session_agent_id(conn, topics._bot(handle, conn)),
                                        title='', project_id=project_id, opened_from=None)
    return sessions.get_session(conn, sid, authorization_context=context)


def send(engine, sid, context, payload, reader, author, language):
    from core.web_push_notifications import WEB_PUSH_AUTHORIZATION_CONTEXTS_METADATA, web_push_authorization_context_record

    if not access.partner_topic_owner(context):
        raise topic_list.ListError(403, 'forbidden')
    content = payload.get('content') or {}
    metadata = payload.get('metadata') or {}
    if payload.get('retry_for') or payload.get('continue_on_backend'):
        raise topic_list.ListError(409, 'topic_not_runnable')
    if (not isinstance(content, dict) or not isinstance(metadata, dict) or payload.get('attachments')
            or content.get('attachments') or content.get('references') or payload.get('in_reply_to')):
        raise topic_list.ListError(400, 'unsupported_content')
    text = payload.get('text') or content.get('text')
    topics._validate_text(text)
    key = deliveries.composer_delivery_key(sid, reader, metadata.get('client_message_id'), text=text,
                                            content=None, answer_to=None, message_kind='original', voice=False)
    with engine.begin() as conn:
        reserve_write_lock(conn)
        topic_list.require_enabled(conn)
        session = sessions.get_session(conn, sid, authorization_context=context)
        if session['status'] != 'active':
            raise topic_list.ListError(409, 'session_archived')
        target = topics._bot(session['partner'], conn)
        if visible_bot_session_agent_id(conn, target) != session['metadata']['partner_agent_id']:
            raise Refused('bot_unavailable')
        room = topics._room(sid)
        mid = 'rmsg_' + key.rsplit(':', 1)[-1] if key else topics.room_message_id()
        native = deliveries.native_dedupe_key('avibe', mid, scope_id=room)
        if key and (old := deliveries.get_delivery_by_dedupe(conn, deliveries.native_dedupe_key('avibe', native))):
            row = messages_service.get_native_message(conn, platform='avibe', scope_id=None, native_message_id=mid)
            return dict(row, duplicate=True), old
        title = session['title'] or topics.auto_title(text)
        facts = {'_web_push_user_key': reader, 'client_message_id': metadata.get('client_message_id')}
        if record := web_push_authorization_context_record(reader, context):
            facts[WEB_PUSH_AUTHORIZATION_CONTEXTS_METADATA] = [record]
        row = messages_service.append(conn, scope_id=None, session_id=sid, platform='avibe', author='user',
                                      text=text, author_id=author, metadata=facts, native_message_id=mid)
        delivery = topics.admit_owner_input(conn, target, sid, room, title, mid, text)
        now = deliveries.turn_now_iso()
        pending = session['metadata'].get('pending_inputs', {})
        pending[delivery['id']] = [target, language]
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == sid).values(
            title=title, last_active_at=now, updated_at=now, agent_status='running',
            metadata_json=func.json_set(agent_sessions.c.metadata_json, '$.pending_inputs', func.json(json.dumps(pending)))))
        return row, delivery


def origin(row):
    # Acceptance discards snapshot_json and may merge many inputs into one
    # message. Each Delivery keeps its own immutable room-scoped native key.
    key = row.get('dedupe_key') or ''
    head, _, tail = key.partition(':avibe::channel::')
    sid, _, mid = tail.partition(':')
    if is_partner_topic(sid) and mid:
        native = deliveries.native_dedupe_key('avibe', mid, scope_id=topics._room(sid))
        if key == deliveries.native_dedupe_key('avibe', native):
            return sid


def addressed(rows):
    result = {}
    for row in rows:
        if row['state'] == 'accepted' and (sid := origin(row)):
            result.setdefault(sid, set()).add(row['id'])
    return result


def _answer(conn, sid, source, inputs, text, *, failed=False, silent=False, native=None):
    from core.reply_enhancer import process_reply
    from modules.agents.vibey.errors import error_text

    c = agent_sessions.c
    topic = conn.execute(select(c.metadata_json, c.scope_id).where(c.id == sid, c.visibility == 'topic')).first()
    if not topic:
        return None
    meta = json.loads(topic.metadata_json)
    pending = meta.get('pending_inputs', {})
    match = [did for did in inputs if did in pending and pending[did][0] == source]
    if not match:
        return None
    lang = pending[match[0]][1]
    for did in match:
        del pending[did]
    status = 'running' if pending else 'idle'
    changes = {'agent_status': status, 'metadata_json': json.dumps(meta)}
    row = None
    if not silent:
        parsed = process_reply(text, include_quick_replies=True)
        error = failed or not parsed.text.strip()
        body = error_text(None if failed else 'empty_response', lang) if error else parsed.text
        buttons = {'quick_replies': [item.text for item in parsed.buttons]} if parsed.buttons and not error else {}
        row = messages_service.append(conn, scope_id=topic.scope_id, session_id=sid, platform='avibe', author='agent',
            author_id=meta['partner_agent_id'], author_name=meta['partner'], message_type='error' if error else 'result',
            text=body, content=buttons, native_message_id=native)
        changes.update(last_active_at=row['created_at'], updated_at=row['created_at'])
    conn.execute(agent_sessions.update().where(c.id == sid).values(**changes))
    return sid, status, row


def reply(conn, call, sid, receipt, text, reply_to):
    turn = conn.scalar(select(func.json_extract(messages.c.metadata_json, '$.turn_id')).where(
        messages.c.id == call.response_id, messages.c.session_id == call.session_id))
    rows = deliveries.deliveries_for_turn(conn, turn) if turn else []
    if reply_to and not conn.scalar(select(messages.c.id).where(messages.c.session_id == sid,
                                                                messages.c.native_message_id == reply_to)):
        raise Refused('unknown_reply_to')
    change = _answer(conn, sid, call.session_id, addressed(rows).get(sid, ()), text, native=receipt['message_id'])
    if not change:
        raise Refused('not_bound')
    return change


def settle(conn, turn, rows):
    rooms = addressed(rows)
    if not rooms:
        return
    facts = json.loads(turn['terminal_evidence_json'])
    failed = turn['terminal_outcome'] != 'completed'
    text = facts.get('result_text') or ''
    silent = not failed and not text and conn.scalar(select(agent_events.c.id).where(
        agent_events.c.turn_id == turn['id'], agent_events.c.event_type == 'silent_terminal').limit(1))
    for sid, inputs in rooms.items():
        change = _answer(conn, sid, turn['session_id'], inputs, text, failed=failed, silent=silent)
        if change and PENDING in conn.info:
            conn.info[PENDING].append(change)


def publish(engine, change):
    from core import message_mirror

    sid, status, row = change
    message_mirror._publish_event('session.status', {'session_id': sid, 'agent_status': status})
    if not row:
        return
    message_mirror._publish_session_message(row)
    message_mirror._publish_event('session.activity', {'session_id': sid, 'event': 'agent_activity'})
    try:
        with engine.connect() as conn:
            inbox = messages_service.get_inbox_session(conn, sid)
        message_mirror.publish_inbox_answer(row, inbox)
    except Exception:
        logging.getLogger(__name__).exception('Could not announce committed topic answer')
