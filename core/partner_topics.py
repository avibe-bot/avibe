"""An owner-only history for inputs delivered to a partner's permanent Session."""
import json
import logging
from pathlib import Path
import re

from sqlalchemy import func, literal_column, or_, select

from core import topics, message_answers
from core.agent_input import is_voice_input
from core.im_reply import Refused
from storage import message_deliveries as deliveries, messages_service, project_access_service as access
from storage import message_revisions, revision_replies, topic_list, workbench_sessions_service as sessions
from storage.agent_session_rows import is_bot_session, is_partner_topic, reserve_write_lock, visible_bot_session_agent_id
from storage.models import MESSAGE_TURN_ID_SQL, agent_sessions, messages, message_deliveries

PENDING = 'partner_topic_publications'


def create(conn, context, handle, project_id):
    if not access.partner_topic_owner(context):
        raise topic_list.ListError(403, 'forbidden')
    reserve_write_lock(conn)
    topic_list.require_enabled(conn)
    sid = sessions.create_partner_topic(conn, agent_id=visible_bot_session_agent_id(conn, topics._bot(handle, conn)),
                                        title='', project_id=project_id, opened_from=None)
    return sessions.get_session(conn, sid, authorization_context=context)


def _attachment_title(files):
    for item in files:
        stem = Path(item['name']).stem.strip()
        if stem and not re.fullmatch(r'(?i)(?:image|img|photo|file|screenshot|screen shot|dsc)?[0-9_. ()-]*', stem):
            return topics.auto_title(stem)
    return ''


def send(engine, sid, context, payload, reader, author, language):
    from core.web_push_notifications import WEB_PUSH_AUTHORIZATION_CONTEXTS_METADATA, web_push_authorization_context_record

    if not access.partner_topic_owner(context):
        raise topic_list.ListError(403, 'forbidden')
    content = payload.get('content') or {}
    metadata = payload.get('metadata') or {}
    if payload.get('retry_for') or payload.get('continue_on_backend'):
        raise topic_list.ListError(409, 'topic_not_runnable')
    if (not isinstance(content, dict) or not isinstance(metadata, dict) or payload.get('attachments')
            or content.get('references') or payload.get('in_reply_to')):
        raise topic_list.ListError(400, 'unsupported_content')
    attachments = content.get('attachments', [])
    if not isinstance(attachments, list) or any(
        not isinstance(item, dict) or not isinstance(item.get('token'), str) for item in attachments
    ):
        raise topic_list.ListError(400, 'unsupported_content')
    text = payload.get('text') or content.get('text') or ''
    if attachments and isinstance(text, str) and not text.strip():
        text = ''
    else:
        topics._validate_text(text)
    voice = is_voice_input(metadata)
    attachments = [{'token': token} for token in dict.fromkeys(item['token'] for item in attachments)]
    media = {'attachments': attachments} if attachments else None
    try:
        answer = message_answers.parse(payload)
    except (ValueError, TypeError, AttributeError):
        raise topic_list.ListError(400, 'invalid_answer') from None
    client_id = answer.operation_id if answer and not answer.legacy else metadata.get('client_message_id')
    from storage import message_quotes
    # A resend names one owner action across local and remote pages. Preserve
    # the actual sender below for attribution and push routing.
    actor = 'owner' if isinstance(client_id, str) and client_id.startswith('resend:') else reader
    key = deliveries.composer_delivery_key(sid, actor, client_id, text=text, content=media, quote=payload.get('quote'),
        answer_to=answer.request_id if answer else None, message_kind='quick_reply' if answer else 'original', voice=voice)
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
            row = messages_service.get_native_message(conn, platform='avibe', scope_id=None, native_message_id=mid,
                                                      authorization_context=context)
            if not row or row['session_id'] != sid:
                raise Refused('message_unavailable')
            return dict(row, duplicate=True, _draft=deliveries.get_draft_state(conn, sid, context)), old
        if attachments:
            from core.workbench_media import upload_cards

            cards = upload_cards(conn, sid, attachments)
            if len(cards) != len(attachments):
                raise topic_list.ListError(400, 'unsupported_content')
        reply = revision_replies.admission(sid, context, metadata.get('held_revision'))
        reply.unverified = True  # A failed optional lookup leaves only the owner's words.
        with message_revisions.optional(conn, invalidate=sid):
            reply.generation = message_revisions.writer_generation(conn)
            reply.load(conn, answer.request_id if answer else None)
            reply.unverified = False
        if answer and not reply.unverified:
            target_row = messages_service.get_message(conn, answer.request_id, session_id=sid)
            current = (target_row or {}).get('content', {})
            display = reply.answer_display(answer.request_id)
            options = (display or current).get('quick_replies') or []
            if current.get('quick_reply_chosen') is not None:
                raise Refused('invalid_answer')
            if (answer.revision and answer.revision != message_answers.revision(options)) or text not in options:
                if not display or reply.held or reply.current['revision'] <= 1:
                    raise Refused('invalid_answer')
                reply.unverified = True
        title = session['title'] or (topics.auto_title(text) if text else _attachment_title(cards))
        facts = {'_web_push_user_key': reader, 'client_message_id': metadata.get('client_message_id')}
        if voice:
            facts['input'] = 'voice'
        if record := web_push_authorization_context_record(reader, context):
            facts[WEB_PUSH_AUTHORIZATION_CONTEXTS_METADATA] = [record]
        display = {'attachments': cards} if attachments else {}
        if payload.get('quote') is not None:
            display[message_quotes.KEY] = message_quotes.capture(conn, sid, payload['quote'])
        row = messages_service.append(conn, scope_id=None, session_id=sid, platform='avibe', author='user',
                                      text=text, content=display,
                                      author_id=author, metadata=facts, native_message_id=mid, authorization_context=context)
        invite = not session['title'] and not session['metadata'].get('title_source')
        delivery = topics.admit_owner_input(conn, target, sid, room, title, mid, text, invite_title=invite,
                                            attachments=attachments, voice=voice)
        now = deliveries.turn_now_iso()
        with message_revisions.optional(conn, invalidate=sid) as effects:
            successor = reply.freeze(conn, delivery, answer, topic_user=row)
            if successor:
                effects['_successor'] = messages_service.get_message(conn, successor, session_id=sid)
                effects['_answered'] = messages_service.get_message(conn, reply.target, session_id=sid)
        row.update(effects)
        if answer and not reply.unverified:
            if not reply.held or reply.held == reply.current or row.get('_successor'):
                messages_service.set_quick_reply_chosen(conn, sid, answer.request_id, text)
                row['_answered'] = messages_service.get_message(conn, answer.request_id, session_id=sid)
        path = '$.pending_inputs."' + delivery['id'] + '"'
        meta = func.json_set(agent_sessions.c.metadata_json, path, func.json(json.dumps([row['id'], language])))
        if invite and not title:
            # The invitation is once-only even when there is no useful filename.
            meta = func.json_set(meta, '$.title_source', 'derived_first_prompt')
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == sid).values(
            title=title, last_active_at=now, updated_at=now, agent_status='running', metadata_json=meta))
        if not answer and payload.get('keep_draft') is not True:
            deliveries.set_draft(conn, sid, None)
            row['_draft_advanced'] = True
        row['_draft'] = deliveries.get_draft_state(conn, sid, context)
        return row, delivery


def take_back(conn, sid, mid, context, author):
    """Dismiss the author's own original, serialized with the partner's claim."""
    reserve_write_lock(conn)
    if not author or not context or not is_partner_topic(sid) or not access.can_chat_session(conn, context, sid):
        raise topic_list.ListError(404, 'not_found')
    m, s = messages.c, agent_sessions.c
    row = conn.execute(select(m.type, m.native_message_id, m.metadata_json, s.status).join_from(
        messages, agent_sessions, s.id == m.session_id).where(
        m.id == mid, m.session_id == sid, m.author == 'user',
        # Only the owner can post. Local and the verified remote author are
        # the two names for that owner; never match a different remote account.
        or_(m.author_id.in_((author, 'local')),
            (m.author_id.like('remote:%') & (m.author_id == func.json_extract(m.metadata_json, '$._web_push_user_key')))
            if author == 'local' else False),
        m.platform == 'avibe', s.visibility == 'topic')).first()
    if not row:
        raise topic_list.ListError(404, 'not_found')
    if row.type == 'topic_removed':
        return False
    if row.status != 'active' or row.type != 'user' or not row.native_message_id:
        raise topic_list.ListError(409, 'message_unavailable')
    native = deliveries.native_dedupe_key('avibe', row.native_message_id, scope_id=topics._room(sid))
    delivery = deliveries.get_delivery_by_dedupe(conn, deliveries.native_dedupe_key('avibe', native))
    if not delivery or origin(delivery) != sid:
        raise topic_list.ListError(409, 'message_unavailable')
    if delivery['state'] == 'retired':
        if json.loads(row.metadata_json or '{}').get('topic_unsent') is not True:
            raise topic_list.ListError(409, 'message_unavailable')
    else:
        # Settle silently before the generic retirement callback. A lost CAS
        # rolls back this pending-input change along with the rest of the write.
        did, target = delivery['id'], delivery['session_id']
        change = _answer(conn, sid, target, [did], '', silent=True)
        if not change or not deliveries.retire_not_written(conn, target, did, reason='topic_take_back'):
            raise topic_list.ListError(409, 'message_unavailable')
        _defer(conn, change)
    conn.execute(messages.update().where(m.id == mid).values(type='topic_removed'))
    return True


def turn_state(running):
    # The topic has no Turn. Its pending answers own the running mark.
    return {'foreground': 'running' if running else 'idle', 'native_turn_started': running, 'in_flight': running}


def project_pending(conn, sid, rows):
    # Probe only unsettled inputs, not history. Accepted inputs still owe an
    # answer (the topic is running) but have reached the partner.
    raw = conn.scalar(select(func.json_extract(agent_sessions.c.metadata_json, '$.pending_inputs')).where(
        agent_sessions.c.id == sid))
    pending = json.loads(raw or '{}')
    if not pending:
        return
    c = message_deliveries.c
    waiting = {pending[did][0] for did in conn.scalars(select(c.id).where(
        c.id.in_(pending.keys()), c.state.not_in(('accepted', 'retired'))))}
    for row in rows:
        if row['id'] in waiting:
            row['delivery_pending'] = True


def publish_accepted(engine, mid):
    """Clear the waiting mark after acceptance (possibly merged) or retirement."""
    from core import message_mirror

    try:
        with engine.connect() as conn:
            meta = conn.scalar(select(messages.c.metadata_json).where(messages.c.id == mid))
            ids = json.loads(meta or '{}').get('merged_delivery_ids') or [mid]
            for did in ids:
                delivery = deliveries.get_delivery(conn, did)
                if delivery and (sid := origin(delivery)):
                    native = delivery['dedupe_key'].rsplit(':', 1)[-1]
                    row = messages_service.get_native_message(conn, platform='avibe', scope_id=None, native_message_id=native)
                    if row and row['session_id'] == sid:
                        message_mirror._publish_event('message.updated', row)
    except Exception:
        logging.getLogger(__name__).exception('Could not refresh accepted topic message')


def origin(row):
    # Acceptance discards snapshot_json and may merge many inputs into one
    # message. Each Delivery keeps its own immutable room-scoped native key.
    if not row['id'].startswith(deliveries.TOPIC_INPUT):
        return None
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


def _quota_notice(turn, cut):
    """Explain this ending only. A private answer never inherits the main chat's wait."""
    from storage.quota_notices import future_reset

    if (turn['terminal_outcome'] != 'failed' or turn.get('start_receipt_outcome') != 'accepted'
            or not isinstance(cut, dict) or cut.get('cause') != 'quota_cut'
            or cut.get('turn_id') != turn['id'] or cut.get('at') != turn['terminal_at']
            or cut.get('backend') != turn['backend'] or not cut.get('source_id')):
        return None
    source = cut.get('source_label')
    if not isinstance(source, str) or not source.strip():
        return None
    notice = {'source': source, 'waiting': False}
    if future_reset(cut):
        notice['reset_at'] = cut['reset_at']
    return notice


def _answer(conn, sid, source, inputs, text, *, failed=False, silent=False, native=None, buttons=None,
            prepared=None, quota_notice=None, person_stopped=False, answer_to=None, unsent=False):
    from core.reply_enhancer import process_reply
    from modules.agents.vibey.errors import error_text

    c = agent_sessions.c
    topic = conn.execute(select(c.metadata_json).where(c.id == sid, c.visibility == 'topic')).first()
    if not topic:
        return None
    meta = json.loads(topic.metadata_json)
    pending = meta.get('pending_inputs', {})
    # An explicit tool call is authorized by the permanent Bot identity,
    # never by a pending debt. Settlement itself owns only its accepted ids.
    agent = meta['partner_agent_id']
    if native and (not is_bot_session(conn, source) or conn.scalar(select(c.agent_id).where(c.id == source)) != agent):
        return None
    match = [did for did in inputs if did in pending]
    if not native and not match:
        return None
    lang = meta['language'] = pending[match[0]][1] if match else meta.get('language', 'en')
    for did in match:
        mid, _ = pending.pop(did)
        if unsent:
            # The topic already owns the user's text and files. Settle that same row.
            m = messages.c
            conn.execute(messages.update().where(m.id == mid, m.session_id == sid, m.author == 'user').values(
                metadata_json=func.json_set(m.metadata_json, '$.topic_unsent', func.json('true'))))
    status = 'running' if pending else 'idle'
    update = agent_sessions.update().where(c.id == sid).values(agent_status=status, metadata_json=json.dumps(meta))
    row = None
    if not silent:
        parsed = None
        if failed and (match or native) and (quota_notice or person_stopped):
            from vibe.i18n import t

            error = True
            if quota_notice:
                body = t('partnerTopic.quota', lang, source=quota_notice['source'])
                content = {'quota_notice': quota_notice}
            else:
                body, content = t('partnerTopic.personStopped', lang), {}
        else:
            parsed = process_reply(text, keep_file_links=True)
            error = failed or not parsed.text.strip()
            body = error_text(None if failed else 'empty_response', lang) if error else parsed.text
            if parsed.files and not error:
                from core.workbench_media import rewrite_agent_media

                body = rewrite_agent_media(conn, scope_id=None, session_id=sid, text=body, prepared=prepared)
            options = buttons or [item.text for item in parsed.buttons]
            content = {'quick_replies': options} if options and not error else {}
        handle = sessions.partner_handles(conn, {agent}).get(agent) or meta['partner']
        row = messages_service.append(conn, scope_id=None, session_id=sid, platform='avibe', author='agent',
            author_id=agent, author_name=handle, message_type='error' if error else 'result',
            source='agent', metadata={'author_agent_id': agent, **({'answer_to': answer_to} if answer_to else {})},
            text=body, content=content, native_message_id=native)
        message_revisions.topic_receipt(conn, row, parsed)
        update = update.values(last_active_at=row['created_at'], updated_at=row['created_at'])
    conn.execute(update)
    return sid, status, row


def reply(conn, call, sid, receipt, text, reply_to, *, prepared=None):
    from core.speech import speak

    key = 'reply:' + json.dumps([call.response_id, call.tool_call_id], separators=(',', ':'))
    return speak(conn, call, sid, reply_to, text, key, native=receipt['message_id'], prepared=prepared)


def _defer(conn, change, *, retired=None, push=True):
    if change and PENDING in conn.info:
        conn.info[PENDING].append((*change, retired, push))


def retire(conn, row, *, unsent=False):
    if sid := origin(row):
        if change := _answer(conn, sid, row['session_id'], [row['id']], '', failed=True, silent=unsent, unsent=unsent):
            _defer(conn, change, retired=row['id'], push=not unsent)


def _said(conn, turn):
    """Answers finished before the end, oldest first. A steer turned each from the Turn's last word into an earlier one."""
    m = messages.c
    return conn.execute(select(m.content_text, m.context_seq,
        func.json_extract(m.metadata_json, '$.topic_media').label('media')).where(
        m.session_id == turn['session_id'], m.id.like(deliveries.TOPIC_INPUT + '%'),
        literal_column(MESSAGE_TURN_ID_SQL) == turn['id'],
        func.json_extract(m.metadata_json, '$.topic_answer') == 1).order_by(m.context_seq)).all()


def _heard(conn, did):
    return conn.scalar(select(messages.c.context_seq).join(
        message_deliveries, message_deliveries.c.message_id == messages.c.id).where(message_deliveries.c.id == did))


def _worked_on(conn, turn):
    """Whether the partner began another tool after its last `reply`. What it says at the end is then news he has not
    read; after a `reply` alone it is a closing remark."""
    from core.tool_activity import private_topic_reply
    from storage.payload_blobs import hydrate_tool_result

    m = messages.c
    # By the Turn's own index. Naming the Session here makes SQLite walk its whole history instead.
    for mid in conn.scalars(select(m.id).where(
            literal_column(MESSAGE_TURN_ID_SQL) == turn['id'], m.author == 'agent',
            m.context_seq.is_not(None)).order_by(m.context_seq.desc())).all():
        raw = conn.scalar(select(m.content_json).where(m.id == mid))
        content = json.loads(hydrate_tool_result(conn, raw))['model']['message']['content']
        steps = [block for block in content if block['type'] in ('tool_call', 'hosted_tool')]
        if steps:
            # Hosted work is ordered within the response. Local tools in one batch run alongside the reply.
            return steps[-1]['type'] == 'hosted_tool' or not all(
                block['type'] == 'hosted_tool' or private_topic_reply(block['name'], block['arguments']) for block in steps)
    return True


def settle(conn, turn, rows):
    rooms = addressed(rows)
    if not rooms:
        return
    facts = json.loads(turn['terminal_evidence_json'])
    if facts.get('speaks_by_send'):
        # Release accepted deliveries; no terminal text or outcome belongs to a topic.
        for sid, inputs in rooms.items():
            _defer(conn, _answer(conn, sid, turn['session_id'], inputs, '', silent=True))
        return
    failed = turn['terminal_outcome'] != 'completed'
    text = facts.get('topic_media_text') or facts.get('result_text') or ''
    silent = not failed and not text and facts.get('intentional_silence')
    if silent:
        # An answer in another topic makes an omitted topic a missed answer,
        # not a deliberate silent end. Late receipts see earlier inputs too.
        for sid, inputs in addressed(deliveries.deliveries_for_turn(conn, turn['id'])).items():
            pending = conn.scalar(select(func.json_extract(agent_sessions.c.metadata_json, '$.pending_inputs'))
                                  .where(agent_sessions.c.id == sid))
            if inputs.difference(json.loads(pending or '{}')):
                silent = False
                break
    ending = facts.get('ending')
    quota_notice = _quota_notice(turn, ending)
    # A system cancel can also settle as stopped. Only the originating control identifies a person.
    person_stopped = (turn['terminal_outcome'] == 'canceled' and turn['settled_by'] == 'stopped'
                      and ending == {'cause': 'person_stop', 'at': turn['terminal_at'], 'turn_id': turn['id']})
    said = _said(conn, turn)
    for sid, inputs in rooms.items():
        for earlier in said:
            heard = {did for did in inputs if (_heard(conn, did) or earlier.context_seq) < earlier.context_seq}
            _defer(conn, _answer(conn, sid, turn['session_id'], heard, earlier.content_text,
                                 prepared=json.loads(earlier.media) if earlier.media else None))
            inputs = inputs - heard
        last = dict(failed=failed, silent=silent, buttons=facts.get('topic_buttons'), prepared=facts.get('topic_media'),
                    quota_notice=quota_notice, person_stopped=person_stopped)
        change = _answer(conn, sid, turn['session_id'], inputs, text, **last)
        native = f'end:{turn["id"]}'
        if (not change and not silent and (failed or text.strip()) and len(rooms) == 1
                and deliveries.topic_only(conn, turn['id']) and _worked_on(conn, turn)
                and not messages_service.get_native_message(conn, platform='avibe', scope_id=None, native_message_id=native)):
            # A first word struck off his question; it must not swallow the result.
            change = _answer(conn, sid, turn['session_id'], (), text, native=native, **last)
        _defer(conn, change, push=not person_stopped)


def publish(engine, change):
    _publish(engine, *change)


def _publish(engine, sid, status, row, retired=None, push=True):
    from core import message_mirror

    if retired:
        publish_accepted(engine, retired)
    if status is not None:
        message_mirror._publish_event('session.status', {'session_id': sid, 'agent_status': status})
    if not row:
        return
    message_mirror._publish_session_message(row)
    message_mirror._publish_event('session.activity', {'session_id': sid, 'event': 'agent_activity'})
    try:
        with engine.connect() as conn:
            inbox = messages_service.get_inbox_session(conn, sid)
        if not push:
            if inbox is not None:
                message_mirror._publish_event('inbox.session.updated', inbox)
        else:
            message_mirror.publish_inbox_answer(row, inbox)
    except Exception:
        logging.getLogger(__name__).exception('Could not announce committed topic answer')
