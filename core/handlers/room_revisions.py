"""Controller authority and transaction for room.rewrite and room.withdraw."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import unicodedata

from core import topic_ending
from core.caller_context import caller_context_from_env
from core.citations import without_citation_markers
from core.message_output import DEFAULT_RESULT_MAX_CHARS
from core.reply_enhancer import process_reply
from core.send_address import AddressError, parse_address
from core.vibe_agents import VibeAgentAccessError
from storage import message_deliveries, message_reactions, message_revisions as revisions, turn_speech
from storage.agent_session_rows import is_partner_topic, reserve_write_lock
from storage.background_turn_runs import run_update_event_transaction
from storage.context_boundary import latest
from storage.rooms import as_called, person_of, spoken_in
from storage.topic_list import put_away, put_away_for
from storage.workbench_sessions_service import require_session_turn_authority
from vibe.authorization import InstanceAuthorizationError, default_authorization_context, require_instance_role


#: The example body of an offer older versions put above an input. A partner may still find it in its memory.
OFFERED_BODY = '(the whole new text, buttons included)'


def _refused(code, **fields):
    return dict(ok=False, changed=None if code == 'execution_unknown' else False, code=code, **fields)


def _replacement(text, quick_replies):
    # Copying a remembered offer verbatim must not publish its example body.
    if text.strip() == OFFERED_BODY:
        return _refused('invalid_request')
    if len(text) > DEFAULT_RESULT_MAX_CHARS:
        return _refused('invalid_text', reason='too_long', count=len(text), limit=DEFAULT_RESULT_MAX_CHARS)
    try:
        text.encode('utf-8')
    except UnicodeEncodeError:
        return _refused('invalid_text', reason='not_utf8')
    parsed = process_reply(without_citation_markers(text), include_quick_replies=quick_replies)
    # Removing a silent block can leave the separator at the very start,
    # where the ordinary button grammar lacks its required preceding LF.
    if quick_replies and parsed.text.startswith('---') and not parsed.buttons:
        block = process_reply('\n' + parsed.text)
        if block.buttons and not block.text.strip():
            return _refused('invalid_text', reason='empty')
    if parsed.files or parsed.secret_requests or revisions.held_in(parsed.text):
        return _refused('unsupported_content')
    if not any(not char.isspace() and unicodedata.category(char) not in ('Cc', 'Cf') for char in parsed.text):
        return _refused('invalid_text', reason='empty')
    display = {'kind': 'result', 'text': parsed.text}
    if parsed.buttons:
        display['quick_replies'] = [item.text for item in parsed.buttons]
    return display


def _scope(conn, sid):
    authority = default_authorization_context()
    require_instance_role(authority, 'member')
    if own := revisions.author_session(conn, sid):
        require_session_turn_authority(conn, sid, authorization_context=authority)
    return own


def _locked(conn, bot_sid, mid, base, ref, display, key):
    """``bot_sid``: the Session that changes what it said."""
    try:
        own = _scope(conn, bot_sid)
    except (LookupError, InstanceAuthorizationError, VibeAgentAccessError):
        return _refused('not_owner', ref=ref)
    if not own:
        return _refused('in_chat_app' if turn_speech.chat_app(conn, bot_sid) else 'not_partner', ref=ref)
    numbered = base is None
    if numbered:
        try:
            address = parse_address(ref)
        except AddressError:
            return _refused('invalid_request')
        if not address.answers:
            return _refused('invalid_request')
        if not (sid := spoken_in(bot_sid, as_called(conn, bot_sid, address.name), conn=conn)):
            return _refused('not_yours', ref=ref)
        if sid != bot_sid and person_of(conn, sid) == bot_sid and put_away(conn, [sid]):
            facts = put_away_for(conn, default_authorization_context(), [sid])
            return _refused('room_archived', ref=ref, **(facts[0] if facts else {'address': sid}))
        mid = conn.exec_driver_sql('''SELECT room_message_id FROM agent_messages
            WHERE number=? AND receiver_session_id=? AND sender_session_id=? AND held_state='room' ''',
            (address.answers, sid, bot_sid)).scalar_one_or_none()
    else:
        from storage.archive_reads import projection
        with projection(conn, ids=[mid]):
            sid = conn.exec_driver_sql('SELECT session_id FROM messages WHERE id=?', (mid,)).scalar()
    if not mid or (sid != bot_sid and (not is_partner_topic(sid) or revisions.author_session(conn, sid) != bot_sid)):
        return _refused('not_yours', ref=ref)
    from storage.archive_writes import rehydrate
    rehydrate(conn, sid)
    target = revisions.display_target(conn, sid, mid)
    if not target or target.type != 'result':
        return _refused('not_yours', ref=ref)
    saved = key and conn.exec_driver_sql('''SELECT receipt_json FROM message_revisions
        WHERE op_key=? AND author_session_id=? AND message_id=?''',
        (key, sid, mid)).scalar()
    # Preserve main chat's receipt retrieval after a Turn. Even a topic
    # receipt stays private outside an eligible Turn of the bound partner.
    if not saved or sid != bot_sid:
        generation = revisions.writer_generation(conn)
        if not generation:
            return _refused('disabled')
        turn = message_deliveries.active_turn(conn, bot_sid)
        if not turn or turn['state'] != 'active':
            return _refused('not_running', ref=ref)
        from core.speech import stopped

        if not saved and stopped(conn, turn):
            return _refused('stopped')
        # A topic is Web-only. A main-chat word may also stand in a chat app.
        if sid == bot_sid and not revisions.web_only(conn, bot_sid, turn['id'], require_input=True):
            return _refused('im_not_editable')
    if saved:
        return {**json.loads(saved), 'changed': False, 'replayed': True}
    if topic_ending.stays(conn, sid, mid, withdrawn=bool(display.get('withdrawn'))):
        return _refused('holds_a_card', ref=ref)
    cut = latest(conn, [(sid, None)])
    number = revisions.visible_revision(target, cut)
    head = revisions.standing(conn, sid, mid, generation, cut.event_id if cut else None, number)
    held = head and head.state == 'unsupported' and head.reason
    if held:
        if not display.get('withdrawn'):
            return _refused('unsupported_content' if held in ('attachment', 'media') else 'holds_a_card')
        if code := revisions.stays(conn, sid, mid, target, cut, held):
            return _refused(code, ref=ref)
        number = 1
    elif not head or number is None or head.revision != number:
        return _refused('superseded', ref=ref)
    if numbered:
        base, key = number, f'room:{mid}@{number}'
    if numbered and 'code' not in display and head.state in ('live', 'withdrawn'):
        # Compare the current display, never an old receipt: A → B → A is two edits.
        text, content = conn.exec_driver_sql('SELECT content_text,content_json FROM messages WHERE id=?', (mid,)).one()
        withdrawn = bool(display.get('withdrawn'))
        if (withdrawn == (head.state == 'withdrawn') and text == display['text']
                and (json.loads(content).get('quick_replies') or []) == display.get('quick_replies', [])):
            return dict(ok=True, changed=False, replayed=True, ref=ref, withdrawn=withdrawn)
    if head.freeze_delivery_id or revisions.pending_person(
            conn, bot_sid, sid if sid != bot_sid else None, target.displayed_at):
        return _refused('frozen')
    if emoji := message_reactions.of_a_person(conn, mid):
        return _refused('reacted', emoji=emoji)  # It is his answer to these words, not to others.
    if head.state != 'live' and not held:
        return _refused('superseded', ref=ref)
    if base > number:
        return _refused('invalid_request')
    if base < number:
        return _refused('stale', ref=ref, current_ref=f'{mid}@{number}')
    if 'code' in display:
        return display
    if closed := revisions.closed_by(conn, sid, target, cut):
        return _refused(closed, ref=ref)
    if held:
        revisions.begin_versions(conn, sid, mid)
    changed = revisions.change_display(conn, sid, mid, display, base=base, op_key=key)
    if changed is None:
        raise RuntimeError('Missing display under writer')
    receipt = json.loads(conn.exec_driver_sql('SELECT receipt_json FROM message_revisions WHERE message_id=? AND revision=?',
                                              (mid, changed)).scalar_one())
    if numbered:
        receipt['ref'] = ref
    return receipt


def room_operation(args, invocation) -> dict:
    caller = caller_context_from_env(invocation.caller_env)
    match = re.fullmatch(r'(msg_[a-zA-Z0-9_-]{1,252})@([1-9][0-9]{0,18})', args.ref)
    if (match and int(match[2]) >= 2**63) or args.room_command not in ('rewrite', 'withdraw'):
        return _refused('invalid_request')
    if caller is None:
        return _refused('not_partner', ref=args.ref)
    sid = caller.session_id
    mid, base = (match[1], int(match[2])) if match else (None, None)
    body = getattr(args, 'text', None)
    if args.room_command == 'rewrite':
        display = _replacement(body, invocation.stores.reply_enhancements)
    else:
        display = {'kind': 'result', 'text': '', 'withdrawn': True}
    key = match and hashlib.sha256(json.dumps([sid, mid, base, args.room_command, body], separators=(',', ':')).encode()).hexdigest()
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
