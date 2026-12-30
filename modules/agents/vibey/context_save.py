"""Compile a validated plan against one private capture. No live ledger mutation.

The new base occupies a fresh sequence interval above the old physical head.
Old replay refusals keep their original positions. Old messages keep their
identities only when both their model and display bodies still belong.
"""
from __future__ import annotations

from dataclasses import asdict, replace
from datetime import datetime, timezone
import json
import re
import uuid

from sqlalchemy import select

from core.agent_core.harness.context import MemoItem, _framed, memo_text, messages_tokens, memo_item
from core.agent_core.harness.projection import context_view, is_reset_payload, open_tool_calls
from core.agent_core.messages import AssistantMessage, Origin, TextBlock, UserMessage, message_to_dict, text
from modules.agents.vibey.context_edit import ATTACHMENT_SUFFIX_RE, Block, Insertion, conversation, plan
from modules.agents.vibey.prompt_snapshot import revision
from storage import agent_transcript, context_boundary, context_return, context_rewrite, message_deliveries, messages_service
from storage import restore_points
from storage.context_versions import PointError, capture, decode, pack, save_activity
from storage.context_visibility import WORDS_AND_THEIR_CALLS, words_since_an_edit
from storage.models import messages


def base_head(sid, head, version_id, system):
    return revision([sid, asdict(head), version_id, system.selected.revision, system.route])


def _insert(item, sid, now):
    content = (text(item.text),)
    user = item.role == 'user'
    message = UserMessage(content) if user else AssistantMessage(content, Origin('context-edit', 'anthropic', 'context-edit'), 'stop')
    row = {'session_id': sid, 'context_seq': 0, 'kind': 'input' if user else 'response',
           'row_id': messages_service._new_message_id(), 'created_at': now.timestamp(), 'message': message_to_dict(message)}
    if user:
        row['input'] = {'type': 'user', 'typed': item.text}
    else:
        row['render'] = {'hosted_call_unretained': False, 'hosted_render_omitted': []}
    return row, message


def _public_text(message, old_message, lead):
    old_parts = [p for p in old_message.content if isinstance(p, TextBlock)]
    new_parts = [p for p in message.content if isinstance(p, TextBlock)]
    if not isinstance(message, UserMessage):
        return '\n'.join(p.text for p in new_parts)
    # A model input may start with a separate environment block. It was
    # never chat text and must not become a typed memo item on an edit.
    typed = lead['input']['typed']
    if typed is not None:
        if not typed:
            return ''
        for before, after in zip(reversed(old_parts), reversed(new_parts), strict=True):
            match = re.search(r'\n\n' + ATTACHMENT_SUFFIX_RE.pattern, before.text)
            body, suffix = (before.text[:match.start()], before.text[match.start():]) if match else (before.text, '')
            if body != typed and not body.endswith('\n' + typed):
                continue
            if before is after:
                return typed
            # Strip only an unchanged, proven prefix. A full replacement
            # need not retain any of the model-only metadata lines.
            prefix = body[:-len(typed)]
            return after.text.removesuffix(suffix).removeprefix(prefix)
        # Unknown legacy formatting: changing only the environment must
        # never turn that block into the text a person typed.
        if not new_parts or new_parts[-1] is old_parts[-1]:
            return typed
    if not new_parts:
        return ''
    match = ATTACHMENT_SUFFIX_RE.search(new_parts[-1].text)
    return (new_parts[-1].text[:match.start()] if match else new_parts[-1].text).rstrip('\n')


def _display_copy(sid, lead, value, now, old, home):
    user = lead['kind'] == 'input'
    data = {}
    if old:
        content = json.loads(old.content_json)
        if 'attachments' in content:
            data['attachments'] = content['attachments']
    author = 'user' if user else 'agent'
    return dict(id=lead['row_id'], session_id=sid, context_seq=lead['context_seq'],
                scope_id=old.scope_id if old else home.scope_id, platform=old.platform if old else home.platform or 'avibe',
                author=old.author if old else author, type=old.type if old else ('user' if user else 'result'),
                author_id=old.author_id if old else None, author_name=old.author_name if old else None,
                source=old.source if old else author, content_text=value, content_json=json.dumps(data, ensure_ascii=False),
                metadata_json='{"context_edited":true}', created_at=old.created_at if old else now,
                delivered_at=old.delivered_at if old else None, updated_at=now, read_at=now)


def _display(conn, sid, doc, altered, layout, now):
    """Splice at real transcript anchors; hidden tools and the memo have no chat slot.

    Preserve non-model notices and condensed-away display history. Keep a
    separate rank for tied timestamps, repeated insertions and later returns.
    """
    home = conn.exec_driver_sql(
        'SELECT a.scope_id,s.platform FROM agent_sessions a LEFT JOIN scopes s ON s.id=a.scope_id WHERE a.id=?', (sid,),
    ).one()
    previous = doc.get('rewrite', {})
    affected = set(previous.get('turns', ()))
    positions = dict(previous.get('positions', {}))
    originals = {}
    for mid in altered:
        positions.pop(mid, None)
        row = conn.execute(select(messages).where(messages.c.id == mid, messages.c.session_id == sid)).first()
        if row:
            originals[mid] = row
            turn = json.loads(row.metadata_json or '{}').get('turn_id')
            if turn:
                affected.add(turn)
            affected.update(conn.exec_driver_sql(
                'SELECT turn_id FROM message_deliveries WHERE message_id=? AND session_id=? AND turn_id IS NOT NULL',
                (mid, sid),
            ).scalars())
    # What it said with a call goes and stays with that call. An edited one has a new row, which the words follow.
    said = conn.exec_driver_sql(WORDS_AND_THEIR_CALLS, (sid,)).all()
    gone, followed = words_since_an_edit(doc, said) if previous and 'words' not in previous else (set(), previous.get('words', {}))
    calls = {word: call for word, call, _ in said} | followed
    in_place = {old_id: lead['row_id'] for old_id, lead, _ in layout if lead and old_id in altered}
    words = {word: in_place.get(call, call) for word, call in calls.items() if word not in gone and (call in in_place or word in followed)}
    display = set(doc['display']).difference(gone, (word for word, call in calls.items() if call in altered and call not in in_place))
    stamps = {mid: (created, delivered or created) for mid, created, delivered in conn.exec_driver_sql(
        'SELECT id,created_at,delivered_at FROM messages WHERE session_id=?', (sid,),
    ) if mid in display}
    ranks = {mid: i for i, mid in enumerate(previous.get('order', ()))}
    order = sorted(stamps, key=lambda mid: (ranks.get(mid, len(ranks)), stamps[mid][1], mid))
    rows, pending, before = [], [], {}
    for old_id, lead, value in layout:
        if lead:
            positions[lead['row_id']] = lead['context_seq']
        if old_id is None:
            pending.append(lead['row_id'])
            rows.append(_display_copy(sid, lead, value, now, None, home))
        elif old_id in display:
            if old_id in altered and lead:
                pending.append(lead['row_id'])
                rows.append(_display_copy(sid, lead, value, now, originals[old_id], home))
            before[old_id], pending = pending, []
    result = []
    for mid in order:
        result.extend(before.get(mid, ()))
        if mid not in altered:
            result.append(mid)
    result.extend(pending)
    for row in rows:
        stamps[row['id']] = (row['created_at'], row['created_at'])
    doc['display'] = sorted(result, key=lambda mid: (stamps[mid][0], mid))
    doc['rewrite'] = {'turns': sorted(affected), 'order': result, 'positions': positions,
                      'removed': sorted(set(previous.get('removed', ())) | altered), 'words': words}
    save_activity(conn, sid, doc)
    return rows, home.scope_id


def _remap_memo(payload, moved, deleted, changed):
    memo = []
    for entry in payload['memo']:
        row = moved.get(entry['seq'])
        if row:
            typed = row.get('input', {}).get('typed')
            if typed is not None:
                if row['row_id'] in changed:
                    memo.append(asdict(memo_item(row['context_seq'], typed)))
                else:
                    memo.append({**entry, 'seq': row['context_seq']})
        elif entry['seq'] not in deleted:
            memo.append(entry)
    memo.sort(key=lambda entry: entry['seq'])
    if memo == payload['memo']:
        return False
    # Match the renderer's exact framed section immediately before the
    # saved checkpoint and artifacts. Never parse headings inside arbitrary
    # user, mind or skill text. Fail closed on an unrecognized old format.
    prior = _framed(memo_text([MemoItem(**item) for item in payload['memo']]))
    revised = _framed(memo_text([MemoItem(**item) for item in memo]))
    tail = '\n\n' + (_framed(payload['checkpoint']) + '\n\n' if payload['checkpoint'] else '') + '<artifacts>'
    prefix, marker, rest = payload['summary'].partition(prior + tail)
    if not marker:
        raise PointError('unavailable')
    payload.update(memo=memo, summary=prefix + revised + tail + rest)
    return True


def _compile(conn, sid, present, doc, history, proposal, now):
    units = {unit[0]['row_id']: unit for unit in doc['units']}
    original = {item.id: item for item in history}
    kept = {item.id for item in proposal.conversation if isinstance(item, Block)}
    altered = set(units).intersection(original).difference(kept)
    # Include failed provider attempts as immutable history, never addressable
    # by a change. Preserve their order relative to the next retained unit.
    hidden = {}
    pending = []
    for key in units:
        if key not in original:
            pending.append(units[key])
        elif key in kept:
            hidden[key], pending = pending, []
    seq = present.head

    def place(row):
        nonlocal seq
        seq += 1
        row.update(session_id=sid, context_seq=seq)

    checkpoint = doc['compaction']
    reset = checkpoint and is_reset_payload(checkpoint['context_seq'], checkpoint['payload'])
    if reset:
        place(checkpoint)
        checkpoint['payload']['first_kept_seq'] = seq
    elif checkpoint and checkpoint['row_id'] not in kept:
        doc['compaction'] = checkpoint = None
        doc.pop('memo_inputs', None)
    layout, ordered, renamed, moved, expected = [], [], {}, {}, []

    def append(unit):
        for row in unit:
            place(row)
            if 'edit' in row:
                place(row['edit'])
        ordered.append(unit)

    memo_index = None
    for item in proposal.conversation:
        if isinstance(item, Insertion):
            row, message = _insert(item, sid, now)
            append([row])
            expected.append(message)
            layout.append((None, row, item.text))
            continue
        expected.extend(item.messages)
        old = original[item.id]
        if item.kind == 'memo':
            memo_index = len(expected) - 1
            payload = checkpoint['payload']
            if item is not old:
                # The new free-form summary replaces every previous alternate
                # rendering. Never feed old memo/mind text to the next cut.
                value = item.messages[0].content[0].text
                payload.update(summary=value, checkpoint=value, mind='', mind_truncated=False, memo=[],
                               files_read=[], files_read_omitted=False, files_modified=[], files_modified_omitted=False,
                               skills=[], skills_omitted=False, skills_carried=[])
                checkpoint['row_id'] = uuid.uuid4().hex
                doc.pop('memo_inputs', None)
                payload['summarized_to_seq'] = present.head
            place(checkpoint)
            payload['first_kept_seq'] = seq
            payload['kept_inputs'] = [u[0]['context_seq'] for u in ordered if u[0]['kind'] == 'input']
            responses = [u[0]['context_seq'] for u in ordered if u[0]['kind'] == 'response']
            payload.pop('kept_responses', None)
            if responses:
                payload['kept_responses'] = responses
            continue
        for failed in hidden.get(item.id, ()):
            append(failed)
        unit = units[item.id]
        lead = unit[0]
        old_seq = lead['context_seq']
        value = None
        if item is not old:
            # Even a result-only change retires the original response's
            # physical ID: linked traces can contain the entire old result.
            altered.add(item.id)
            lead['row_id'] = renamed[item.id] = messages_service._new_message_id()
            value = _public_text(item.messages[0], old.messages[0], lead)
            if 'input' in lead and lead['input']['type'] == 'user':
                lead['input']['typed'] = value
            for row, before, after in zip(unit, old.messages, item.messages, strict=True):
                if before is after:
                    continue
                row['message'] = message_to_dict(after)
                if row['kind'] == 'tool_result':
                    row['row_id'] = uuid.uuid4().hex
                    row.pop('edit', None)
                    row.pop('payload', None)
        append(unit)
        moved[old_seq] = lead
        layout.append((item.id, lead, value))
    for failed in pending:
        append(failed)
    if doc['state']:
        place(doc['state'])
    if checkpoint and 'memo' in checkpoint['payload']:
        payload = checkpoint['payload']
        deleted = {units[mid][0]['context_seq'] for mid in altered - renamed.keys()}
        if _remap_memo(payload, moved, deleted, set(renamed.values())):
            if memo_index is None:
                raise PointError('unavailable')
            expected[memo_index] = UserMessage((text(payload['summary']), *expected[memo_index].content[1:]))
    doc['units'] = ordered
    for unit in ordered:
        render = unit[0].get('render', {})
        if 'hosted_render_omitted' in render:
            render['hosted_render_omitted'] = [renamed.get(mid, mid) for mid in render['hosted_render_omitted']
                                               if mid not in altered or mid in renamed]
    rows, scope_id = _display(conn, sid, doc, altered, layout, messages_service.canonical_message_timestamp(now))
    # Mirror capture order, including unsummarized inputs outside the
    # current projection. References alone do not grant media access.
    media = doc['media']
    doc['media'] = {block['media_token']: media[block['media_token']]
                    for unit in (*ordered, doc.get('memo_inputs', ())) for row in unit
                    for block in row['message']['content'] if block['type'] == 'image'}
    version = pack(present, doc, 0)
    _, entries = decode(version.id, version.body)
    view = context_view(entries, originals=True)
    if open_tool_calls(entries) or [m for b in conversation(view) for m in b.messages] != expected:
        raise PointError('unavailable')
    return replace(version, tokens=messages_tokens(view.messages)), view, rows, seq + 1, scope_id


def _check(conn, sid):
    if not context_rewrite.enabled(conn):
        raise PointError('feature_off')
    if not restore_points.enabled(conn):
        raise PointError('needs_restore_points')
    if message_deliveries.active_turn(conn, sid):
        raise PointError('busy')


def save(engine, sid, expected, system, payload):
    with engine.connect() as conn:
        conn.exec_driver_sql('BEGIN')
        _check(conn, sid)
        if context_rewrite.head(conn, sid) != expected:
            raise PointError('stale_head')
        present = capture(conn, sid)
        boundary = context_boundary.latest(conn, agent_transcript._ancestry(conn, sid))
        if base_head(sid, expected, boundary.version_id if boundary else None, system) != payload['base_head']:
            raise PointError('stale_head')
        doc, entries = decode(present.id, present.body)
        history = conversation(context_view(entries, originals=True))
        proposal = plan(system, history, payload['changes'])
        version, view, rows, seq, scope_id = _compile(conn, sid, present, doc, history, proposal, datetime.now(timezone.utc))
        # A return resets route clocks. The next detached read selects the fresh candidate.
        fresh = replace(system, selected=system.candidate)
        new_base = base_head(sid, replace(expected, head=seq, carry=''), version.id, fresh)
    with engine.begin() as conn:
        conn.exec_driver_sql('BEGIN IMMEDIATE')
        _check(conn, sid)
        session = restore_points.check_head(conn, sid, present)
        if session['scope_id'] != scope_id:
            raise PointError('stale_head')
        restore_points.stage(conn, version)
        if rows:
            from storage import room_numbers

            conn.execute(messages.insert(), rows)
            # Replacement ids live on a new branch. Reusing the original's
            # number would redirect an old quote and break return to the point.
            for row in rows:
                room_numbers.record(conn, row)
        context_return.activate(conn, session, seq, version.id, doc, view)
        point = restore_points.insert_point(conn, sid, present, kind='auto_before_edit', label=None)
        return {'version_id': version.id, 'saved_point_id': point, 'context_seq': seq, 'context_edited': True,
                'base_head': new_base}
