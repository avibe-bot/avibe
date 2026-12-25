"""Controller authority and transaction for room.rewrite and room.withdraw."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import unicodedata

from core.caller_context import caller_context_from_env
from core.message_output import DEFAULT_RESULT_MAX_CHARS
from core.reply_enhancer import process_reply
from core.room_texts import OFFER
from core.vibe_agents import VibeAgentAccessError
from storage import message_deliveries, message_revisions as revisions
from storage.agent_session_rows import is_bot_session_id, is_partner_topic, reserve_write_lock
from storage.session_delegations import turn_took_person_input
from storage.background_turn_runs import run_update_event_transaction
from storage.context_boundary import latest
from storage.workbench_sessions_service import require_session_turn_authority
from vibe.authorization import InstanceAuthorizationError, default_authorization_context, require_room_owner


def _refused(code, *, marked: bool = False, **fields):
    out = dict(ok=False, changed=None if code == 'execution_unknown' else False, code=code, **fields)
    if marked:
        out['speaks_by_send'] = True
    return out


def _active_turn_marked(conn, sid: str) -> bool:
    from storage import turn_speech

    active = message_deliveries.active_turn(conn, sid)
    return bool(active and turn_speech.marked(conn, active["id"]))


def _replacement(text, quick_replies):
    # Copying the complete offer verbatim must not publish its example body.
    if text.strip() == OFFER.splitlines()[2].strip():
        return _refused('invalid_request')
    if len(text) > DEFAULT_RESULT_MAX_CHARS:
        return _refused('invalid_text', reason='too_long', count=len(text), limit=DEFAULT_RESULT_MAX_CHARS)
    try:
        text.encode('utf-8')
    except UnicodeEncodeError:
        return _refused('invalid_text', reason='not_utf8')
    parsed = process_reply(text, include_quick_replies=quick_replies)
    # Removing a silent block can leave the separator at the very start,
    # where the ordinary button grammar lacks its required preceding LF.
    if quick_replies and parsed.text.startswith('---') and not parsed.buttons:
        block = process_reply('\n' + parsed.text)
        if block.buttons and not block.text.strip():
            return _refused('invalid_text', reason='empty')
    if (parsed.files or parsed.secret_requests
            or any(marker in text for marker in ('file://', '/api/media/', '![', '$<'))):
        return _refused('unsupported_content')
    if not any(not char.isspace() and unicodedata.category(char) not in ('Cc', 'Cf') for char in parsed.text):
        return _refused('invalid_text', reason='empty')
    display = {'kind': 'result', 'text': parsed.text}
    if parsed.buttons:
        display['quick_replies'] = [item.text for item in parsed.buttons]
    return display


def _scope(conn, sid):
    authority = default_authorization_context()
    try:
        require_room_owner(authority)
        author = revisions.revision_author(conn, sid)
        if author:
            require_session_turn_authority(conn, sid, authorization_context=authority)
        return author
    except (LookupError, InstanceAuthorizationError, VibeAgentAccessError):
        return None


def _locked(conn, bot_sid, mid, base, ref, display, key):
    author = _scope(conn, bot_sid) if is_bot_session_id(bot_sid) else None
    if not author:
        return _refused('inactive', ref=ref)
    sid = conn.exec_driver_sql('SELECT session_id FROM messages WHERE id=?', (mid,)).scalar()
    if sid != bot_sid and (not is_partner_topic(sid) or revisions.revision_author(conn, sid) != author):
        return _refused('inactive', ref=ref)
    target = revisions.display_target(conn, sid, mid)
    if not target or target.author_id != author or target.type != 'result':
        return _refused('inactive', ref=ref)
    saved = conn.exec_driver_sql('''SELECT receipt_json FROM message_revisions
        WHERE op_key=? AND author_session_id=? AND author_agent_id=? AND message_id=?''',
        (key, sid, author, mid)).scalar()
    # Preserve main chat's receipt retrieval after a Turn. Even a topic
    # receipt stays private outside an eligible Turn of the bound partner.
    marked = False
    if not saved or sid != bot_sid:
        generation = revisions.writer_generation(conn)
        if not generation:
            return _refused('disabled')
        turn = message_deliveries.active_turn(conn, bot_sid)
        if not turn or turn['state'] != 'active':
            return _refused('inactive', ref=ref)
        from storage import turn_speech

        marked = turn_speech.marked(conn, turn['id'])
        if not revisions.web_only(conn, bot_sid, turn['id'], require_input=True):
            return _refused('im_not_editable', marked=marked)
        if sid == bot_sid and message_deliveries.topic_only(conn, turn['id']):
            return _refused('inactive', ref=ref, marked=marked)
        if sid != bot_sid and turn_took_person_input(conn, turn['id']):
            return _refused('inactive', ref=ref, marked=marked)
    if saved:
        receipt = {**json.loads(saved), 'changed': False, 'replayed': True}
        if marked or _active_turn_marked(conn, bot_sid):
            receipt['speaks_by_send'] = True
        return receipt
    cut = latest(conn, [(sid, None)])
    number = revisions.visible_revision(target, author, cut)
    head = conn.exec_driver_sql('''SELECT state, revision, freeze_delivery_id, reason FROM message_revision_heads
        WHERE session_id=? AND message_id=? AND author_agent_id=? AND generation=? AND root_event_id IS ?''',
        (sid, mid, author, generation, cut.event_id if cut else None)).first()
    if head and head.freeze_delivery_id:
        return _refused('frozen', marked=marked)
    if head and head.state == 'unsupported' and head.reason:
        return _refused('unsupported_content', marked=marked)
    if not head or number is None or head.state != 'live' or head.revision != number:
        return _refused('superseded', ref=ref, marked=marked)
    if base > number:
        return _refused('invalid_request', marked=marked)
    if base < number:
        return _refused('stale', ref=ref, current_ref=f'{mid}@{number}', marked=marked)
    if 'code' in display:
        return {**display, 'speaks_by_send': True} if marked else display
    if not revisions.unanswered(conn, sid, target, cut):
        return _refused('superseded', ref=ref, marked=marked)
    changed = revisions.change_display(conn, sid, mid, display, base=base, op_key=key)
    if changed is None:
        raise RuntimeError('Missing display under writer')
    receipt = revisions.change_receipt(mid, changed, bool(display.get('withdrawn')))
    if marked:
        receipt['speaks_by_send'] = True
    return receipt


def room_operation(args, invocation) -> dict:
    caller = caller_context_from_env(invocation.caller_env)
    match = re.fullmatch(r'(msg_[a-zA-Z0-9_-]{1,252})@([1-9][0-9]{0,18})', args.ref)
    if not match or int(match[2]) >= 2**63 or args.room_command not in ('rewrite', 'withdraw'):
        return _refused('invalid_request')
    if caller is None:
        return _refused('inactive', ref=args.ref)
    sid, mid, base = caller.session_id, match[1], int(match[2])
    body = getattr(args, 'text', None)
    if args.room_command == 'rewrite':
        display = _replacement(body, invocation.stores.reply_enhancements)
    else:
        display = {'kind': 'result', 'text': '', 'withdrawn': True}
    key = hashlib.sha256(json.dumps([sid, mid, base, args.room_command, body], separators=(',', ':')).encode()).hexdigest()
    # A failure while committing cannot be represented as a certain rollback.
    committing = False
    try:
        with run_update_event_transaction(invocation.stores.session_engine) as conn:
            reserve_write_lock(conn)
            result = _locked(conn, sid, mid, base, args.ref, display, key)
            committing = True
        return result
    except Exception as exc:
        logging.getLogger(__name__).warning('Room transaction failed: %s', type(exc).__name__)
        return _refused('execution_unknown' if committing else 'service_unavailable')
