"""End-to-end editor save, synthetic SQLite and detached providers only."""
from __future__ import annotations

import asyncio
from dataclasses import replace
import json
import threading
from unittest.mock import AsyncMock

import pytest

from core.agent_core.ai.preview import preview_wire_request
from core.agent_core.ai.provider import ModelEndpoint, ModelRequest
from core.agent_core.messages import AssistantMessage, Origin, ThinkingBlock, ToolCallBlock, ToolResultMessage, UserMessage, text
from core.handlers import context_rewrite as api, restore_points as points_api
from core.session_turns import SessionTurnManager
from modules.agents.vibey import context_save
from storage import context_return, context_rewrite, context_versions, messages_service, restore_points
from storage import workbench_sessions_service as sessions
from tests.agent_core.fakes import assistant
from tests.test_context_return import _condense, _turn, _view, fork, transcript  # noqa: F401
from tests.test_context_rewrite import editor, request  # noqa: F401
from tests.test_context_visibility import sql
from tests.test_restore_points import _capture, _input, _save
from tests.test_session_request_preview import commit_input, preview_host  # noqa: F401
from tests.test_vibey_agent import _owner_settled, engine, session  # noqa: F401


@pytest.fixture
async def ready(editor, engine, session, transcript, monkeypatch):
    monkeypatch.setattr(points_api, 'RESTORE_POINT_RETURN_ENABLED', True)
    await commit_input(editor)
    _owner_settled(engine, editor.request)
    turns = SessionTurnManager(editor.controller)
    turns._engine = engine
    turns._resume_post_terminal = AsyncMock()
    editor.controller.session_turns = turns
    return editor


def insert(body, before=None, role='user'):
    return {'op': 'insert', 'before': before, 'role': role, 'text': body}


def change(key, body, part=0):
    return {'op': 'replace', 'id': key, 'part': part, 'text': body}


async def save(host, sid, *changes, base=None):
    base = base or (await request(host, sid))['base_head']
    return await request(host, sid, 'save', base_head=base, changes=list(changes))


async def back(host, sid, point):
    return await points_api.handle(host.controller.session_turns, {
        'session_id': sid, 'action': 'return', 'payload': {'point_id': point, 'save_present': True},
        'language': 'en', 'caller': {'kind': 'local'},
    })


@pytest.mark.parametrize('edit, returning, allowed', [
    (False, False, False), (False, True, False), (True, False, False), (True, True, True),
])
async def test_save_requires_both_release_gates(ready, session, engine, monkeypatch, edit, returning, allowed):
    assert api.CONTEXT_EDIT_ENABLED is True
    monkeypatch.setattr(api, 'CONTEXT_EDIT_ENABLED', edit)
    monkeypatch.setattr(points_api, 'RESTORE_POINT_RETURN_ENABLED', returning)
    monkeypatch.setenv('CONTEXT_EDIT_ENABLED', 'true')
    assert (await api.handle(ready.controller.session_turns, {'action': 'save'}))['code'] == 'not_owner'
    page = await request(ready, session)
    assert page['restore_points_enabled'] is True and page['save_enabled'] is allowed
    result = await save(ready, session, insert('a'), base=page['base_head'])
    if allowed:
        assert result['ok'] and (await back(ready, session, result['saved_point_id']))['ok']
    else:
        assert result == {'ok': False, 'code': 'feature_off'}
        with engine.connect() as conn:
            assert not restore_points.points(conn, session)


async def test_enabled_payload_and_busy(editor, session, engine, transcript, monkeypatch):
    monkeypatch.setattr(points_api, 'RESTORE_POINT_RETURN_ENABLED', True)
    assert (await request(editor, session, 'save'))['code'] == 'invalid_payload'
    assert (await save(editor, session, insert('a')))['code'] == 'busy'
    await commit_input(editor)
    _owner_settled(engine, editor.request)
    await transcript.append_response(session, assistant('', calls=(ToolCallBlock('c', 'read', {}),)), final=False)
    assert (await save(editor, session, insert('a'), base='old'))['code'] == 'busy'
    with engine.connect() as conn:
        assert not restore_points.points(conn, session)


@pytest.mark.usefixtures("the_old_way")
async def test_order_mask_and_round_trip(ready, engine, session, transcript, monkeypatch):
    from storage import room_numbers

    # The editor bulk insert bypasses append. Capture the new display ids at
    # the real allocator boundary; this ordinary project must not get numbers.
    allocated = []
    record = room_numbers.record

    def observe(conn, row):
        record(conn, row)
        allocated.append(row['id'])

    monkeypatch.setattr(room_numbers, 'record', observe)
    first = (await _view(transcript, session)).units[0].lead.row_id
    answer = await transcript.append_response(session, assistant('answer retired'), final=True)
    other = await _turn(engine, transcript, session, 'middle')
    last = await _turn(engine, transcript, session, 'last')
    before = _capture(engine, session)
    allocated.clear()
    result = await save(ready, session, insert('first', first), change(first, 'rephrased', 1),
                        insert('extra', answer.row_id, 'assistant'), change(answer.row_id, 'corrected'),
                        {'op': 'delete', 'id': other.row_id}, insert('end'))
    assert result['ok'], result
    current = _capture(engine, session)
    with engine.connect() as conn:
        stored = conn.exec_driver_sql('SELECT body FROM context_versions WHERE id=?', (result['version_id'],)).scalar()
    assert json.loads(stored) == json.loads(current.body)
    assert result['base_head'] == (await request(ready, session))['base_head']
    assert result['version_id'] == current.id
    expected = ['first', 'rephrased', 'extra', 'corrected', 'middle', 'last', 'answer last', 'end']
    assert [m.content[-1].text for m in (await _view(transcript, session)).messages] == expected
    with engine.connect() as conn:
        point, = restore_points.points(conn, session)
        assert point['kind'] == 'auto_before_edit' and point['version_id'] == before.id
        assert sessions.get_session(conn, session)['context_edited']
        assert next(s for s in sessions.list_sessions(conn)['sessions'] if s['id'] == session)['context_edited']

        def page(**options):
            return messages_service.list_session_messages(conn, session_id=session,
                                                         types=messages_service.TRANSCRIPT_TYPES, **options)['messages']

        rows = page()
        assert [r['text'] for r in rows] == expected
        assert all(row.get('edited') for row in rows[:4] + rows[-1:])
        assert allocated == [row['id'] for row in rows[:4] + rows[-1:]]
        assert all('number' not in row for row in rows)
        assert rows[-2]['id'] == last.row_id and 'edited' not in rows[-2]
        assert page(before_id=rows[3]['id'], limit=2) == rows[1:3]
        assert page(after_id=rows[3]['id'], limit=2) == rows[4:6]
        for word in ('retired', 'sensitive committed', 'answer middle'):
            assert not messages_service.find_in_session(conn, session_id=session, query=word)['total']
            assert not messages_service.search_messages(conn, query=word)['total']
    recall = sql(engine, 'SELECT id, content_text FROM messages ORDER BY context_seq')
    assert [row['content_text'] for row in recall] == expected
    assert not {first, answer.row_id, other.row_id}.intersection(row['id'] for row in recall)
    restored = await back(ready, session, result['saved_point_id'])
    assert restored['ok'] and _capture(engine, session).id == before.id
    with engine.connect() as conn:
        assert 'context_edited' not in sessions.get_session(conn, session)
    assert (await back(ready, session, restored['saved_point_id']))['ok']
    assert _capture(engine, session).id == current.id


async def test_system_target_refuses_entire_save_before_publication(ready, session, engine, tmp_path):
    path = tmp_path / 'AGENTS.md'
    path.write_text('fixture file')
    before = _capture(engine, session)
    base = (await request(ready, session))['base_head']
    obsolete = await request(ready, session, 'save', base_head=base, changes=[insert('new')], save_overrides=False)
    assert obsolete['code'] == 'invalid_payload'
    for update in ({'op': 'replace', 'id': 'file:' + str(path), 'text': 'local only'},
                   {'op': 'delete', 'id': 'agent-identity'}, insert('misplaced', 'agent-instructions')):
        assert (await save(ready, session, insert('new'), update, base=base))['code'] == 'locked_block'
    assert _capture(engine, session) == before and path.read_text() == 'fixture file'
    with engine.connect() as conn:
        assert not restore_points.points(conn, session)


async def test_return_ignores_retired_field_after_verifying_format_one_body(ready, session, engine):
    # rc8 never enabled the writer. Even an unexpected field must not be
    # interpreted, activated, copied into another version or bypass the hash.
    before = _capture(engine, session)
    doc = json.loads(before.body)
    assert 'overrides' not in doc
    doc['overrides'] = [{'unexpected': True}]
    extra = context_versions.pack(before, doc, before.tokens)
    with pytest.raises(context_versions.PointError, match='unavailable'):
        context_versions.decode(before.id, extra.body)
    assert 'overrides' not in context_versions.decode(extra.id, extra.body)[0]
    pid = _save(engine, session, version=extra)
    assert (await save(ready, session, insert('next')))['ok']
    assert (await back(ready, session, pid))['ok']
    assert _capture(engine, session).body == before.body
    with engine.connect() as conn:
        assert all('overrides' not in json.loads(body) for body, in conn.exec_driver_sql(
            'SELECT body FROM context_versions WHERE id<>?', (extra.id,)).all())


@pytest.mark.parametrize(('provider', 'protocol', 'signature', 'proof'), [
    ('anthropic', 'anthropic', 'signed-proof', b'signed-proof'),
    ('openai', 'openai_responses', '{"type":"reasoning","id":"rs_1","encrypted_content":"opaque"}', b'opaque'),
    ('google', 'google', 'b3BhcXVl', b'b3BhcXVl'),
])
async def test_signed_wire(ready, engine, session, transcript, provider, protocol, signature, proof):
    origin = Origin(provider, protocol, 'fixture')
    endpoint = ModelEndpoint(protocol, 'http://model.invalid', origin.model, '', provider=provider)

    async def wire(messages):
        request = ModelRequest(endpoint=endpoint, system='same', tools=(), max_tokens=256, cache='none', messages=messages)
        return (await preview_wire_request(request, gateway=True)).body

    call = ToolCallBlock('call_1', 'read', {'path': 'original'})
    signed = ThinkingBlock('think', signature)
    owner = AssistantMessage((signed, call), origin, 'tool_use')
    tool = await transcript.append_response(session, owner, final=False)
    result = ToolResultMessage(call.id, call.name, (text('retired-result'),))
    event = await transcript.append_tool_result(session, result, details={'legacy': 'retired-result'})
    await transcript.append_payload(session, 'context_edit', {'version': 1, 'target_event_id': event.row_id,
                                    'replacement': {'text': 'pruned'}, 'reason': 'fit_tool_result'})
    aid = await transcript.append_response(session, AssistantMessage((signed, text('retired-answer')), origin, 'stop'), final=True)
    mid = _input(engine, session, 'retired-user')
    await transcript.consume_input(session, mid, UserMessage((text('retired-user'),)))
    deleted = await transcript.append_response(session, assistant('retired-middle'), final=True)
    pair = await transcript.append_response(session, assistant('', calls=(call,)), final=False)
    await transcript.append_tool_result(session, result, details={})
    initial = await _view(transcript, session)
    original = await wire(initial.messages)
    first = initial.units[0].lead.row_id
    changes = [insert('top', first), change(tool.row_id, 'fixed result', 1), change(aid.row_id, 'fixed answer'),
               insert('middle', mid), change(mid, 'fixed user'), {'op': 'delete', 'id': deleted.row_id},
               {'op': 'delete', 'id': pair.row_id}, insert('bottom', role='assistant')]
    preview = await request(ready, session, 'preview-edit', changes=changes)
    assert {w['code'] for w in preview['warnings']} == {'adjacent_role', 'assistant_reasoning_dropped'}
    saved = await save(ready, session, *changes)
    assert saved['ok'], saved
    view = await _view(transcript, session)
    expected = (UserMessage((text('top'),)), initial.messages[0], owner, replace(result, content=(text('fixed result'),)),
                AssistantMessage((text('fixed answer'),), origin, 'stop'), UserMessage((text('middle'),)),
                UserMessage((text('fixed user'),)), AssistantMessage((text('bottom'),), Origin('context-edit', 'anthropic', 'context-edit'), 'stop'))
    assert view.messages == expected
    actual = await wire(view.messages)
    assert actual == await wire(expected) and proof in actual and b'retired' not in actual
    assert 'retired' not in _capture(engine, session).body.decode()
    assert (await back(ready, session, saved['saved_point_id']))['ok']
    assert await wire((await _view(transcript, session)).messages) == original


async def test_compaction_dependencies_and_fork(ready, engine, session, transcript, fork):
    await _turn(engine, transcript, session, 'tail')
    checkpoint = await _condense(transcript, session, 'retired memo')
    start = await _view(transcript, session)
    first = start.units[0].lead.row_id
    assert start.pinned == 1
    result = await save(ready, session, change(first, 'new typed', 1), insert('pinned', first),
                        insert('prefix answer', checkpoint.row_id, 'assistant'))
    assert result['ok'], result
    after = await _view(transcript, session)
    assert after.pinned == 3
    assert [m.content[-1].text for m in after.messages[:3]] == ['pinned', 'new typed', 'prefix answer']
    payload = after.compaction.payload
    assert payload['memo'][0]['seq'] == after.units[1].seq and payload['memo'][0]['text'] == 'new typed'
    assert payload['kept_inputs'] == [u.seq for u in after.units[:2]]
    assert f'- (#{after.units[1].seq}) new typed' in after.checkpoint.content[0].text
    assert '(#1) one' not in after.checkpoint.content[0].text
    assert _capture(engine, session).id == result['version_id']
    edit = await save(ready, session, change(checkpoint.row_id, 'new memo'))
    assert edit['ok'], edit
    current = await _view(transcript, session)
    assert current.checkpoint.content[0].text == 'new memo'
    assert 'retired memo' not in str(sql(engine, 'SELECT * FROM digests'))
    assert 'retired memo' not in _capture(engine, session).body.decode()
    child = fork(session)
    assert (await _view(transcript, child)).messages == current.messages
    deleted = await save(ready, session, {'op': 'delete', 'id': current.compaction.row_id})
    assert deleted['ok'] and not (await _view(transcript, session)).checkpoint
    assert (await _view(transcript, child)).messages == current.messages
    await _turn(engine, transcript, session, 'after edit')
    await _condense(transcript, session, 'after condensing')
    assert 'retired memo' not in str((await _view(transcript, session)).messages)


@pytest.mark.parametrize('mode, skipped', [('normal', 0), ('rolling', 1)])  # The second says that something was left out.
async def test_drop_memo_dependencies_and_replay_refusal(ready, engine, session, transcript, mode, skipped):
    from core.agent_core.harness.context import CarriedSkill, compaction_payload, memo_item, skill_candidates

    await _turn(engine, transcript, session, 'tail')
    start = await _view(transcript, session)
    first = start.units[0].lead.row_id
    payload = compaction_payload(start, 1, mode=mode, reason='threshold', checkpoint='before', state=[],
                                 earlier_record=None, tokens_before=5000, threshold=1000, window=32000, skipped=skipped,
                                 summarizer=None, usage=None, memo=[memo_item(1, 'obsolete words')], turn_inputs=[1],
                                 skills=[CarriedSkill('old-skill', 'r', 1., 'obsolete-skill-body')])
    assert ('did not fit when this was written' in payload['summary']) == bool(skipped)
    payload.update(files_read=['obsolete-in'], files_modified=['obsolete-out'], files_modified_omitted=True)
    checkpoint = await transcript.append_payload(session, 'compaction', payload)
    await transcript.append_payload(session, 'replay_refusal', {
        'version': 1, 'source_identity': 'route', 'payloads': ['signature'],
    })
    assert (await _view(transcript, session)).opaque_refused == {('route', 'signature')}
    changed = await save(ready, session, {'op': 'delete', 'id': first})
    view = await _view(transcript, session)
    assert changed['ok'] and 'obsolete words' not in view.checkpoint.content[0].text
    assert view.opaque_refused == {('route', 'signature')}
    saved = await save(ready, session, change(checkpoint.row_id, 'new'))
    assert saved['ok'] and b'obsolete' not in _capture(engine, session).body
    current = await _view(transcript, session)
    assert not skill_candidates(current, 0)
    assert not current.compaction.payload['files_modified_omitted']
    await _turn(engine, transcript, session, 'next')
    await _condense(transcript, session, 'after')
    assert b'obsolete' not in _capture(engine, session).body
    assert (await back(ready, session, saved['saved_point_id']))['ok']
    assert (await _view(transcript, session)).opaque_refused == {('route', 'signature')}


async def test_warm_pending_file_and_im_insert(ready, engine, session, tmp_path):
    from modules.agents.vibey.prompt_snapshot import decide
    from tests.test_vibey_agent import _SCOPES

    with engine.begin() as conn:
        conn.exec_driver_sql('UPDATE agent_sessions SET scope_id=? WHERE id=?', (_SCOPES['telegram'], session))
    path = tmp_path / 'AGENTS.md'
    path.write_text('old instructions')
    agent = ready.harness.agent
    system = await agent.list_system_blocks(session)
    state = decide(None, system.selected, now=1., route=system.route, checkpoint_seq=0, cold=False).state
    assert agent.prompt_snapshots.save(session, state, snapshot=True)
    path.write_text('new instructions')
    assert 'old instructions' in (await agent.list_system_blocks(session)).selected.system
    result = await save(ready, session, insert('im-only'))
    assert result['ok'] and result['base_head'] == (await request(ready, session))['base_head']
    assert 'new instructions' in (await agent.list_system_blocks(session)).selected.system
    with engine.connect() as conn:
        row = conn.exec_driver_sql("SELECT * FROM messages WHERE content_text='im-only'").one()
        assert row.platform == 'telegram' and row.scope_id == _SCOPES['telegram']
        assert row.created_at == row.updated_at == row.read_at == messages_service.canonical_message_timestamp(row.created_at)


async def test_model_headers_never_become_typed_words(ready, engine, session, transcript, tmp_path):
    from core.agent_core.messages import ImageBlock
    from core.agent_input import AgentInputMetadata
    from modules.agents.vibey.media import MediaSnapshots

    token = await MediaSnapshots(engine, tmp_path / 'images').snapshot(b'image bytes', 'image/png', session_id=session)
    env = text('<environment>old</environment>')
    image = _input(engine, session, '')
    await transcript.consume_input(session, image, UserMessage((env, ImageBlock('image/png', token))))
    header = AgentInputMetadata(user_id='u1', user_name='Alice', source='web').render('', None)
    mid = _input(engine, session, 'typed')
    await transcript.consume_input(session, mid, UserMessage((env, text(header + 'typed'))))
    assert (await save(ready, session, change(image, 'env-only'), change(mid, 'env-change')))['ok']
    units = json.loads(_capture(engine, session).body)['units']
    assert [unit[0]['input']['typed'] for unit in units[-2:]] == ['', 'typed']
    result = await save(ready, session, change(units[-1][0]['row_id'], header + 'corrected', 1))
    assert result['ok']
    assert json.loads(_capture(engine, session).body)['units'][-1][0]['input']['typed'] == 'corrected'
    with engine.connect() as conn:
        rows = messages_service.list_session_messages(conn, session_id=session)['messages']
        assert [row['text'] for row in rows[-2:]] == ['', 'corrected']


@pytest.mark.parametrize(('has_handoff', 'with_file'), [(False, False), (True, False), (True, True)])
async def test_spoken_guidance_never_becomes_typed_words_after_edits(
    ready, engine, session, transcript, has_handoff, with_file,
):
    from core.agent_input import AgentInputMetadata
    from core.session_handoff import render_backend_handoff
    from modules.im.base import FileAttachment

    handoff = render_backend_handoff(
        session, {'from_backend': 'codex'}, to_backend='vibey', messages=[], has_older=False, open_work=[],
    ) if has_handoff else None
    quoted = '\n\n[Avibe handoff]\nquoted by the user\n[End of Avibe handoff]\n\n---'
    body = '看我今天的 todo？' + quoted
    mid = _input(engine, session, body)
    files = [FileAttachment('todo.txt', 'text/plain', local_path='/fixture/todo.txt')] if with_file else []
    suffix = '\n\n[User Attachments]\n- File: /fixture/todo.txt (text/plain)' if with_file else ''
    rendered = await ready.harness.agent._render_input(
        session, body, files, AgentInputMetadata(user_id='u1', user_name='Alice', source='web',
                                                original_hardware_input=True, handoff=handoff),
    )
    consumed = await transcript.consume_input(session, mid, rendered)
    assert 'one short spoken sentence' in consumed.message.content[0].text

    async def editor_body():
        detail = await request(ready, session, 'detail', id=mid)
        part = detail['parts'][0]
        return part.get('edit_text', part['text'])

    model_body = await editor_body()
    if handoff:
        assert model_body.startswith(handoff + '\n\n')
    # Edit the words in place twice, replace the whole body including its
    # model header, and then edit that plain text again.
    for edited_words, keep_prefix in (
        ('看我明天的 todo？' + quoted, True), ('看我后天的 todo？' + quoted, True),
        ('本周有什么？', False), ('下周有什么？', False),
    ):
        edited = model_body.replace(body, edited_words, 1) if keep_prefix else edited_words
        result = await save(ready, session, change(mid, edited))
        assert result['ok'], result
        lead = json.loads(_capture(engine, session).body)['units'][-1][0]
        assert lead['input']['typed'] == edited_words
        mid = lead['row_id']
        with engine.connect() as conn:
            row = next(row for row in messages_service.list_session_messages(conn, session_id=session)['messages']
                       if row['id'] == mid)
            assert row['text'] == edited_words
        model_body = await editor_body()
        assert model_body == edited
        model_input = (await _view(transcript, session)).messages[-1].content[0].text
        assert model_input == edited + suffix
        body = edited_words


async def test_watch_arrival_resumes_after_edit(ready, engine, session, transcript, monkeypatch):
    from core.session_turns import DeliveryRequest
    from tests.test_session_delivery_fsm import _Controller, _context

    def build(target):
        context = _context(target)
        context.platform_specific['agent_session_target']['agent_backend'] = 'vibey'
        return context

    controller = _Controller()
    controller.agent_service.agents['vibey'] = ready.harness.agent
    turns = SessionTurnManager(controller, build_context=build)
    turns._engine = engine
    ready.controller.session_turns = turns
    starts = []

    async def start(target, context, content, **kwargs):
        starts.append((target, content, (await _view(transcript, session)).messages[-1].content[-1].text))

    turns._run = start
    entered, release = threading.Event(), threading.Event()
    original = api.save

    def hold(*args):
        entered.set()
        assert release.wait(5)
        return original(*args)

    monkeypatch.setattr(api, 'save', hold)
    task = asyncio.create_task(save(ready, session, insert('before-watch')))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        delivered = await turns.deliver(DeliveryRequest(session_id=session, priority='p0', content='watch',
                                        author='harness', source='harness', message_type='harness'))
        assert delivered.state == 'queued' and not starts
    finally:
        release.set()
    assert (await asyncio.wait_for(task, 5))['ok']
    assert starts == [(session, 'watch', 'before-watch')]


async def test_attachment_and_parallel_batch(ready, engine, session, transcript, tmp_path):
    from core.agent_core.messages import ImageBlock
    from modules.agents.vibey.media import MediaSnapshots

    token = await MediaSnapshots(engine, tmp_path / 'images').snapshot(b'image bytes', 'image/png', session_id=session)
    attachment = ImageBlock('image/png', token)
    user = _input(engine, session, 'body')
    suffix = '\n\n[User Attachments]\n- File: /fixture/file'
    await transcript.consume_input(session, user, UserMessage((text('body' + suffix), attachment)))
    calls = (ToolCallBlock('a', 'read', {'z': 0, 'a': 1}, signature='proof'), ToolCallBlock('b', 'echo', {}))
    lead = await transcript.append_response(session, assistant('', calls=calls), final=False)
    for call in reversed(calls):
        await transcript.append_tool_result(session, ToolResultMessage(call.id, call.name, (text(call.id),)), details={})
    details = await request(ready, session, 'detail', id=lead.row_id)
    part = next(i for i, p in enumerate(details['parts']) if p.get('text') == 'a')
    saved = await save(ready, session, change(user, 'fresh'), change(lead.row_id, 'new', part))
    assert saved['ok'] and _capture(engine, session).id == saved['version_id']
    view = await _view(transcript, session)
    assert view.messages[1].content == (text('fresh' + suffix), attachment)
    assert view.messages[2].tool_calls == calls
    assert [result.content[0].text for result in view.messages[-2:]] == ['new', 'b']
    assert 'proof' not in str(await request(ready, session, 'detail', id=view.units[-1].lead.row_id))


async def test_stale_busy_gates_and_atomicity(ready, engine, session, transcript, monkeypatch):
    base = (await request(ready, session))['base_head']
    turns = ready.controller.session_turns
    turns.in_flight[session] = object()
    assert (await save(ready, session, insert('x'), base=base))['code'] == 'busy'
    turns.in_flight.pop(session)
    async with ready.harness.agent._held(session):
        assert (await save(ready, session, insert('x'), base=base))['code'] == 'busy'
    with engine.begin() as conn:
        restore_points.set_enabled(conn, False)
    page = await request(ready, session)
    assert page['restore_points_enabled'] is False and page['save_enabled'] is False
    assert (await save(ready, session, insert('x'), base=base))['code'] == 'needs_restore_points'
    with engine.begin() as conn:
        restore_points.set_enabled(conn, True)
    await _turn(engine, transcript, session, 'new')
    assert (await save(ready, session, insert('x'), base=base))['code'] == 'stale_head'
    original = context_save._compile

    def race(*args):
        candidate = original(*args)
        with engine.begin() as conn:
            # Invalidate the captured display revision before BEGIN IMMEDIATE.
            restore_points.set_enabled(conn, False)
            restore_points.set_enabled(conn, True)
        return candidate

    with monkeypatch.context() as patch:
        patch.setattr(context_save, '_compile', race)
        assert (await save(ready, session, insert('x')))['code'] == 'stale_head'
    before = _capture(engine, session)
    with monkeypatch.context() as patch:
        patch.setattr(restore_points, 'MAX_BYTES', len(before.body) + restore_points.LABEL_BYTES + 1200)
        assert (await save(ready, session, insert('x')))['code'] == 'limit'
    assert before == _capture(engine, session)
    with engine.connect() as conn:
        for table in ('restore_points', 'context_roots', 'context_versions', 'restore_point_budget'):
            assert not conn.exec_driver_sql(f'SELECT * FROM {table}').first()
        assert not conn.exec_driver_sql("SELECT id FROM messages WHERE content_text='x'").first()


async def test_cancellation_holds_writer_until_commit(ready, engine, session, monkeypatch):
    started, release = threading.Event(), threading.Event()
    original = context_return.activate

    def hold(*args):
        original(*args)
        started.set()
        assert release.wait(8)

    monkeypatch.setattr(context_return, 'activate', hold)
    task = asyncio.create_task(save(ready, session, insert('once')))
    turns = ready.controller.session_turns
    try:
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        assert session in turns._point_writers and not task.done()
        with engine.connect() as conn:
            assert not restore_points.points(conn, session)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert session not in turns._point_writers
    with engine.connect() as conn:
        assert len(restore_points.points(conn, session)) == 1
        assert conn.exec_driver_sql("SELECT count(*) FROM messages WHERE content_text='once'").scalar() == 1


@pytest.mark.usefixtures("the_old_way")
async def test_activity_and_legacy_copies_follow_deleted_pair(ready, engine, session, transcript):
    from storage import agent_activity_service as activity, agent_events_service
    from tests.test_tool_activity_projection import _mark, _trace
    from tests.test_vibey_agent import _turn as turn_id

    turn = turn_id(ready.request.context)
    call = ToolCallBlock('one', 'read', {'path': 'removed'})
    lead = await transcript.append_response(session, assistant('removed work', calls=(call,)), final=False,
                                            turn_id=turn, metadata=_mark(turn_id=turn))
    await transcript.append_tool_result(session, ToolResultMessage(call.id, call.name, (text('removed result'),)), details={})
    with engine.begin() as conn:
        _trace(conn, lead, call.id, text='removed linked')
        agent_events_service.append(conn, session_id=session, scope_id=None, platform='avibe', event_type='tool_call',
                                    text='removed legacy', turn_id=turn)
        conn.exec_driver_sql('INSERT INTO session_turn_replies VALUES (?,?,?)', (turn, 'removed copy', 'now'))
    await transcript.append_response(session, assistant('answer'), final=True, turn_id=turn)

    def groups():
        with engine.connect() as conn:
            summary = activity.list_turn_groups(conn, session_id=session)['groups']
            return [(g, activity.get_turn_group(conn, session_id=session, group_id=g['id'])) for g in summary]

    with engine.begin() as conn:
        context_rewrite.set_enabled(conn, False)
    original = groups()
    assert len(original) == 1 and 'removed legacy' in str(original)
    with engine.begin() as conn:
        context_rewrite.set_enabled(conn, True)
    assert groups() == original
    saved = await save(ready, session, {'op': 'delete', 'id': lead.row_id})
    assert saved['ok'] and not groups()
    assert json.loads(_capture(engine, session).body)['rewrite']['removed'] == [lead.row_id]
    # Deleting just the pair leaves a real terminal and the accepted input.
    # Neither a later edit nor folding the shortened Turn can revive its work.
    await _turn(engine, transcript, session, 'tail')
    await _condense(transcript, session, 'after deletion')
    assert (await save(ready, session, insert('unrelated')))['ok'] and not groups()
    assert json.loads(_capture(engine, session).body)['rewrite']['removed'] == [lead.row_id]
    with engine.connect() as conn:
        assert activity.get_turn_group(conn, session_id=session, group_id=original[0][0]['id']) is None
    for table in ('messages', 'session_turn_replies', 'session_turns', 'tool_calls', 'turns', 'agent_events'):
        assert 'removed' not in str(sql(engine, f'SELECT * FROM {table}'))
    assert (await back(ready, session, saved['saved_point_id']))['ok']
    assert groups() == original
    # A rewrite moves the checkpoint to a synthetic interval. Earlier
    # condensed work and both its linked and Turn-only aliases still belong.
    tail = await _turn(engine, transcript, session, 'new tail')
    await _condense(transcript, session, 'unrelated checkpoint')
    assert groups() == original
    edited = await save(ready, session, change(tail.row_id, 'corrected tail'))
    assert edited['ok'] and groups() == original
    from tests.fixtures import restore_rc8
    from core.agent_core.harness.projection import context_view

    version = _capture(engine, session)
    assert version.id == edited['version_id']
    doc, entries = restore_rc8.decode(version.id, version.body)
    assert doc['rewrite']['removed'] == [tail.row_id] and lead.row_id in doc['activity']
    assert doc['activity_events'] and context_view(entries).messages == (await _view(transcript, session)).messages
    assert (await back(ready, session, edited['saved_point_id']))['ok']
    assert groups() == original


async def _says(engine, transcript, sid, *words):
    """One response with a `vibe send` for each of these words, as ``core.speech.speak`` leaves them: the word is no row of the
    context, and names the place of the response."""
    calls = tuple(ToolCallBlock(f'say_{word}', 'bash', {'command': f'vibe send <<< {word}'}) for word in words)
    lead = await transcript.append_response(sid, assistant('', calls=calls), final=False)
    with engine.begin() as conn:
        for word in words:
            row = messages_service.append(conn, scope_id=None, session_id=sid, platform='avibe', author='agent', source='agent', message_type='result', text=word)
            conn.exec_driver_sql("INSERT INTO agent_messages (room_message_id, sender_session_id, receiver_session_id, wished, held_state, reply_wanted, created_at, call_seq) "
                                 "VALUES (?, ?, ?, 'room', 'room', 0, ?, ?) ON CONFLICT (room_message_id, receiver_session_id) WHERE room_message_id IS NOT NULL "
                                 "DO UPDATE SET call_seq=excluded.call_seq", (row['id'], sid, sid, row['created_at'], lead.context_seq))
    for call in calls:
        await transcript.append_tool_result(sid, ToolResultMessage(call.id, call.name, (text('Sent.'),)), details={})
    return lead


def _heard(engine, sid):
    """What stands on the page. The search in the chat, the search of all, and what the Agent finds of itself say the same."""
    with engine.connect() as conn:
        shown = [row['text'] for row in messages_service.list_session_messages(
            conn, session_id=sid, types=messages_service.TRANSCRIPT_TYPES)['messages'] if row['author'] == 'agent' and row['text'].startswith('word')]
        found = [word for word in ('word one', 'word two', 'word three', 'word late') if messages_service.find_in_session(conn, session_id=sid, query=word)['total']]
        assert found == [word for word in ('word one', 'word two', 'word three', 'word late') if messages_service.search_messages(conn, query=word)['total']]
    own = [row['text'] for row in sql(engine, f"SELECT text FROM transcript WHERE session_id = '{sid}' AND text LIKE 'word%' ORDER BY at")]
    assert sorted(shown) == sorted(found) == sorted(own)
    return shown


async def test_what_was_said_with_a_call_goes_and_comes_back_with_it(ready, engine, session, transcript):
    """The owner took an afternoon out of a chat, and the Agent's four answers stood on without his questions (2026-12-30)."""
    from storage import message_reactions, message_todos

    one, two = await _says(engine, transcript, session, 'word one'), await _says(engine, transcript, session, 'word two', 'word three')
    await transcript.append_response(session, assistant('{}'), final=True)
    with engine.begin() as conn:
        word = conn.exec_driver_sql("SELECT id FROM messages WHERE content_text = 'word two'").scalar()
        conn.exec_driver_sql("INSERT INTO message_keeps (person, message_id, place, kept_at) VALUES (?, ?, '', '2026-12-30T00:00:00Z')", (message_reactions.OWNER, word))
    assert _heard(engine, session) == ['word one', 'word two', 'word three']
    saved = await save(ready, session, {'op': 'delete', 'id': two.row_id})  # A part of the Turn alone.
    assert saved['ok'] and _heard(engine, session) == ['word one']
    with engine.connect() as conn:  # What he has kept he finds all the same.
        assert [row['line'] for row in message_todos.keeps(conn, None)['keeps']] == ['word two']
    await _says(engine, transcript, session, 'word late')  # And it goes on speaking.
    await transcript.append_response(session, assistant('{}'), final=True)
    assert _heard(engine, session) == ['word one', 'word late']
    again = await save(ready, session, {'op': 'delete', 'id': one.row_id})
    assert again['ok'] and _heard(engine, session) == ['word late']
    assert (await back(ready, session, again['saved_point_id']))['ok'] and _heard(engine, session) == ['word one', 'word late']
    assert (await back(ready, session, saved['saved_point_id']))['ok'] and _heard(engine, session) == ['word one', 'word two', 'word three']


async def test_an_edited_call_keeps_what_was_said_until_it_goes_itself(ready, engine, session, transcript):
    lead = await _says(engine, transcript, session, 'word one')
    await transcript.append_response(session, assistant('{}'), final=True)
    edited = await save(ready, session, change(lead.row_id, 'Sent, and shortened.', 1))
    assert edited['ok'], edited
    assert _heard(engine, session) == ['word one']
    assert (await save(ready, session, insert('something else')))['ok'] and _heard(engine, session) == ['word one']
    new = next(unit[0]['row_id'] for unit in json.loads(_capture(engine, session).body)['units'] if 'shortened' in json.dumps(unit))
    assert new != lead.row_id
    gone = await save(ready, session, {'op': 'delete', 'id': new})
    assert gone['ok'] and _heard(engine, session) == []


def _written_as_before(monkeypatch, engine):
    """The writer of a version until 2026-12-30: it knew nothing of words, and left them all on the page."""
    for module in (context_save, context_versions):
        def before(head, document, tokens, pack=module.pack):
            if document.get('rewrite', {}).pop('words', None) is not None:
                with engine.connect() as conn:
                    words = conn.exec_driver_sql("SELECT id FROM messages WHERE content_text LIKE 'word%'").scalars().all()
                document['display'] = [*document['display'], *(mid for mid in words if mid not in document['display'])]
            return pack(head, document, tokens)

        monkeypatch.setattr(module, 'pack', before)


@pytest.mark.parametrize('how', ['taken out', 'edited'])
async def test_a_version_saved_before_words_were_asked_about_shows_none_without_its_call(ready, engine, session, transcript, monkeypatch, how):
    """They are there on somebody's machine, and nobody writes in them."""
    one, two = await _says(engine, transcript, session, 'word one'), await _says(engine, transcript, session, 'word two')
    await transcript.append_response(session, assistant('{}'), final=True)
    with monkeypatch.context() as older:
        _written_as_before(older, engine)
        saved = await save(ready, session, {'op': 'delete', 'id': two.row_id} if how == 'taken out' else change(two.row_id, 'Sent, and shortened.', 1))
        assert saved['ok'], saved
        old = _save(engine, session)
    left = ['word one'] if how == 'taken out' else ['word one', 'word two']
    assert _heard(engine, session) == left
    # The next edit writes it down, and the way back is what it was.
    assert (await save(ready, session, insert('something else')))['ok'] and _heard(engine, session) == left
    assert (await back(ready, session, saved['saved_point_id']))['ok'] and _heard(engine, session) == ['word one', 'word two']
    with engine.connect() as conn:
        assert points_api._read(conn, session, old, None)['messages_removed'] == 2 - len(left)
    assert (await back(ready, session, old))['ok'] and _heard(engine, session) == left


@pytest.mark.parametrize('condensed', ['by this version', 'by the one before'])
@pytest.mark.parametrize('how', ['taken out', 'edited'])
async def test_a_memo_over_an_old_edit_costs_no_word_its_place(ready, engine, session, transcript, monkeypatch, how, condensed):
    """An edited response leaves the units too, when a memo folds it. That is no proof that it was taken out."""
    one, two = await _says(engine, transcript, session, 'word one'), await _says(engine, transcript, session, 'word two')
    await transcript.append_response(session, assistant('{}'), final=True)
    with monkeypatch.context() as older:
        _written_as_before(older, engine)
        assert (await save(ready, session, {'op': 'delete', 'id': two.row_id} if how == 'taken out' else change(two.row_id, 'Sent, and shortened.', 1)))['ok']
        left = ['word one'] if how == 'taken out' else ['word one', 'word two']
        for n in range(3):
            await _turn(engine, transcript, session, f'more {n}')
        await _condense(transcript, session, 'the memo')
        assert _heard(engine, session) == left
        old = _save(engine, session) if condensed == 'by the one before' else None
    later = await save(ready, session, insert('something else'))
    assert later['ok'] and _heard(engine, session) == left
    assert (await back(ready, session, later['saved_point_id']))['ok'] and _heard(engine, session) == left
    if old:  # Here nobody can tell any more. A word too many is the smaller harm.
        assert (await back(ready, session, old))['ok'] and _heard(engine, session) == ['word one', 'word two']


async def test_what_was_taken_out_of_the_part_a_memo_kept_is_gone_for_certain(ready, engine, session, transcript, monkeypatch):
    """Older than the memo, and later than a response the memo kept: no memo has folded it."""
    await _says(engine, transcript, session, 'word one')
    await transcript.append_response(session, assistant('{}'), final=True)
    for n in range(3):
        await _turn(engine, transcript, session, f'more {n}')
    first = await transcript.append_response(session, assistant('kept'), final=False)
    two = await _says(engine, transcript, session, 'word two')
    await _condense(transcript, session, 'the memo')
    await transcript.append_response(session, assistant('{}'), final=True)
    responses = [row['row_id'] for unit in json.loads(_capture(engine, session).body)['units'] for row in unit if row['kind'] == 'response']
    assert responses[:2] == [first.row_id, two.row_id]
    with monkeypatch.context() as older:
        _written_as_before(older, engine)
        assert (await save(ready, session, {'op': 'delete', 'id': two.row_id}))['ok']
    assert _heard(engine, session) == ['word one']


async def test_the_memo_that_is_left_alone_keeps_nothing_said_after_it(ready, engine, session, transcript, monkeypatch):
    """The very chat of 2026-12-30: all since the memo was taken out, and the memo alone is left."""
    await _says(engine, transcript, session, 'word one')
    await transcript.append_response(session, assistant('{}'), final=True)
    for n in range(3):
        await _turn(engine, transcript, session, f'more {n}')
    await _condense(transcript, session, 'the memo')
    await _says(engine, transcript, session, 'word two')
    await transcript.append_response(session, assistant('{}'), final=True)
    rest = [block['id'] for block in (await request(ready, session))['blocks'] if block['kind'] not in ('system', 'memo')]
    with monkeypatch.context() as older:
        _written_as_before(older, engine)
        saved = await save(ready, session, *({'op': 'delete', 'id': key} for key in rest))
    assert saved['ok'] and not json.loads(_capture(engine, session).body)['units'] and _heard(engine, session) == ['word one']
    with engine.connect() as conn:  # What a return would take off the page is counted as the page shows it.
        assert points_api._read(conn, session, saved['saved_point_id'], None)['messages_removed'] == 0
    await _says(engine, transcript, session, 'word late')
    await transcript.append_response(session, assistant('{}'), final=True)
    with engine.connect() as conn:
        assert points_api._read(conn, session, saved['saved_point_id'], None)['messages_removed'] == 2  # The word, and the last message.
    assert (await back(ready, session, saved['saved_point_id']))['ok'] and _heard(engine, session) == ['word one', 'word two']


async def test_back_at_a_point_only_what_was_said_until_then_stands(ready, engine, session, transcript):
    await _says(engine, transcript, session, 'word one')
    await transcript.append_response(session, assistant('{}'), final=True)
    point = _save(engine, session)
    await _says(engine, transcript, session, 'word two')
    await transcript.append_response(session, assistant('{}'), final=True)
    returned = await back(ready, session, point)
    assert returned['ok'] and _heard(engine, session) == ['word one']
    await _says(engine, transcript, session, 'word late')
    assert _heard(engine, session) == ['word one', 'word late']


def test_context_edit_and_public_text_keep_image_attachment_suffix_immutable():
    from core.agent_core.messages import ImageBlock
    from modules.agents.vibey.context_edit import Block
    from modules.agents.vibey.context_save import _public_text

    suffix = "\n\n[User Attachments]\n- Image: /fixture/pic.png (image/png, 42 bytes)"
    old_msg = UserMessage((text("look at this" + suffix), ImageBlock("image/png", "tok1")))
    block = Block("m1", "user", (old_msg,))
    parts = block.detail()["parts"]
    assert parts[0]["editable"] is True and parts[0]["edit_text"] == "look at this"
    edited = block.edited({0: "updated"})
    assert edited.messages[0].content[0].text == "updated" + suffix
    assert _public_text(edited.messages[0], old_msg, {"input": {"typed": "look at this"}}) == "updated"
    assert _public_text(edited.messages[0], old_msg, {"input": {"typed": None}}) == "updated"
