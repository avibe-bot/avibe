"""Activity is part of a returned conversation, not a separate history reader."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.agent_core.harness.projection import context_view
from core.agent_core.messages import ToolCallBlock, ToolResultMessage, UserMessage, text
from core.session_handoff import build_backend_handoff
from storage import agent_activity_service as activity, agent_events_service, context_return, message_deliveries
from storage import context_versions, messages_service, restore_points
from storage.read_only_query import run_read_only_query
from tests.agent_core.fakes import assistant
from tests.fixtures import restore_rc8
from tests.test_context_return import _condense, _turn as simple_turn, transcript  # noqa: F401
from tests.test_restore_points import _capture, _input, _save, engine, session  # noqa: F401
from tests.test_tool_activity_projection import _mark, _trace
from tests.test_vibey_agent import _Harness, _turn
from vibe import ui_server


async def test_condensed_bot_activity_roundtrip(engine, monkeypatch):
    """A checkpoint retires model responses, not their Activity or linked reads."""
    from config import paths
    from core.handlers import restore_points as service
    from scripts import restore_point_guest as guest
    from tests.agent_core.agent.test_compaction import MIND_FILE, ToolResult, _batch

    original = guest.Scenario.snapshot
    seen = {}

    async def snapshot(self, stage, **options):
        rows, body = await original(self, stage, **options)
        path = self.path + '/activity'
        summary = self.client.get(path, headers=self.headers)
        assert summary.status_code == 200, stage
        groups = summary.get_json()['groups']
        details = {}

        def expand(gid):
            return self.client.get(path, params={'group_id': gid}, headers=self.headers)

        for group in groups:
            reply = expand(group['id'])
            assert reply.status_code == 200, stage
            detail = reply.get_json()
            steps = detail.pop('rows')
            assert detail == group and len(steps) == group['steps']
            details[group['id']] = steps
        seen[stage] = groups, details
        # Each Turn ends with words nobody was told: the line that says so and its empty end are two rows more.
        assert self.head() == {'A': 13, 'B': 19, 'returned A': 20, 'returned B': 21}[stage]
        assert sorted(map(len, details.values())) == ([4] if stage.endswith('A') else [1, 4]), stage
        if stage == 'A':
            steps, = details.values()
            assert [step['kind'] for step in steps] == ['assistant', 'tool_call'] * 2
            # Keep the same condensing harness but give beta its own tool group.
            source = self.h.agent._state_dir / 'scratch' / guest.SID / MIND_FILE
            copy = source.with_name('beta-only')
            copy.write_bytes(source.read_bytes())

            async def read(args, ctx):
                assert args == {'path': str(copy)}
                return ToolResult((text(copy.read_text()),))

            reader, = self.h.tools
            reader._execute = read
            self.h.provider.scripts.insert(0, _batch(ToolCallBlock('beta', 'read', {'path': str(copy)})))
        elif stage == 'B':
            # The prefix is still derivable without a second message list.
            # Only the two unsequenced aliases need explicit membership.
            with engine.connect() as conn:
                point, = restore_points.points(conn, guest.SID)
                assert point['kind'] == 'manual'
                raw = conn.exec_driver_sql('SELECT body FROM context_versions WHERE id=?', (point['version_id'],)).scalar_one()
                doc = json.loads(raw)
                assert doc['format'] == 1 and 'activity' not in doc and len(doc['activity_events']) == 2
                assert doc['compaction']['payload']['first_kept_seq'] == 9
            assert all(details[gid] == steps for gid, steps in seen['A'][1].items())
            assert 'beta-only' in str(details)
        else:
            assert seen[stage] == seen[stage[-1]]
            if stage == 'returned A':
                beta, = seen['B'][1].keys() - details.keys()
                assert expand(beta).status_code == 404 and 'beta-only' not in str(details)
        return rows, body

    monkeypatch.setattr(guest.Scenario, 'snapshot', snapshot)
    await guest.exercise(paths.get_vibe_remote_dir(), engine, 'roundtrip', flip=not service.RESTORE_POINT_RETURN_ENABLED)
    assert list(seen) == ['A', 'B', 'returned A', 'returned B']


@pytest.mark.usefixtures("the_old_way")
async def test_activity_expands_only_current_chat_turns(engine, session, transcript, tmp_path, monkeypatch):
    """The summary, lazy expansion and linked tool aliases used to read different histories."""
    client = ui_server.app.test_client()
    path = f'/api/sessions/{session}'
    harness = _Harness(engine, tmp_path, 'avibe', [])

    async def send(label):
        request = harness.request(label)
        harness.controller._native_start(request.context)
        turn = _turn(request.context)
        mid = request.context.platform_specific['delivery_id']
        await transcript.consume_input(session, mid, UserMessage((text(label),)))
        call = ToolCallBlock('reused', 'read', {'path': label})
        response = await transcript.append_response(
            session, assistant('working ' + label, calls=(call,)), final=False, turn_id=turn, metadata=_mark(turn_id=turn),
        )
        await transcript.append_tool_result(session, ToolResultMessage(call.id, 'read', (text(label),)), details={})
        with engine.begin() as conn:
            _trace(conn, response, call.id)
            agent_events_service.append(conn, session_id=session, scope_id=None, platform='avibe', event_type='tool_call',
                                        text='legacy ' + label, turn_id=turn)
        result = await transcript.append_response(session, assistant('answer ' + label), final=True, turn_id=turn)
        with engine.begin() as conn:
            message_deliveries.terminalize_turn(conn, turn, outcome='completed', settled_by='terminal_result', evidence_kind='test')
        return result.row_id

    def detail(group_id):
        return client.get(path + '/activity', params={'group_id': group_id})

    def check(*answers):
        chat = client.get(path + '/messages').get_json()['messages']
        assert [m['id'] for m in chat if m['type'] == 'result'] == list(answers)
        summary = client.get(path + '/activity').get_json()['groups']
        assert [g['anchor_message_id'] for g in summary] == list(answers)
        expanded = []
        for group in summary:
            response = detail(group['id'])
            assert response.status_code == 200
            data = response.get_json()
            rows = data.pop('rows')
            assert data == group and len(rows) == group['steps'] == 3
            expanded.append((group, rows))
        return expanded

    kept = await send('kept')
    original_kept = check(kept)
    with engine.begin() as conn:
        restore_points.set_enabled(conn, False)
    assert check(kept) == original_kept
    with engine.begin() as conn:
        restore_points.set_enabled(conn, True)
    point = _save(engine, session)
    assert check(kept) == original_kept
    lost = await send('discarded')
    original = check(kept, lost)
    back = context_return.switch(engine, session, point, save_present=True)['saved_point_id']
    with engine.begin() as conn:
        restore_points.set_enabled(conn, False)
    # Even a whole window of newer discarded rows must not evict the kept group.
    with monkeypatch.context() as patch:
        patch.setattr(activity, 'MESSAGE_SCAN_LIMIT', 3)
        patch.setattr(activity, 'EVENT_SCAN_LIMIT', 2)
        assert check(kept) == original[:1]
    assert check(kept) == original[:1]
    assert detail(original[1][0]['id']).status_code == 404
    with engine.connect() as conn:
        assert messages_service.find_in_session(conn, session_id=session, query='discarded')['total'] == 0
        assert messages_service.search_messages(conn, query='discarded')['total'] == 0
        handoff = build_backend_handoff(conn, session, {'from_backend': 'vibey'}, to_backend='codex')
        assert 'answer kept' in handoff and 'discarded' not in handoff
    query = run_read_only_query('SELECT * FROM transcript', db_path=Path(engine.url.database), page_request=None)
    assert 'answer kept' in str(query.rows) and 'discarded' not in str(query.rows)
    new = await send('new')
    branch = check(kept, new)
    assert branch[:1] == original[:1] and 'discarded' not in str(branch)
    with engine.begin() as conn:
        restore_points.set_enabled(conn, True)
    # Condense across the physical gap left by 'discarded'. A high-water
    # range would resurrect its response; model-only membership loses 'kept'.
    await _condense(transcript, session, 'condensed across a return')
    assert check(kept, new) == branch
    saved = _capture(engine, session)
    floor_doc, floor_entries = restore_rc8.decode(saved.id, saved.body)
    assert floor_doc['activity'] and floor_doc['activity_events']
    assert context_view(floor_entries) == context_view(context_versions.decode(saved.id, saved.body)[1])
    nested = _save(engine, session, version=saved)
    context_return.switch(engine, session, back, save_present=False)
    assert check(kept, lost) == original
    assert detail(branch[1][0]['id']).status_code == 404
    # A late trace for a discarded response must not reappear on the restored
    # branch. Nor should a trace without an owner attach to its last reply.
    with engine.begin() as conn:
        for metadata in ({'precedes_message_id': new}, {}):
            agent_events_service.append(
                conn, session_id=session, scope_id=None, platform='avibe', event_type='tool_call',
                text='orphan', metadata=metadata,
            )
    assert check(kept, lost) == original
    context_return.switch(engine, session, nested, save_present=False)
    assert check(kept, new) == branch
    assert detail(original[1][0]['id']).status_code == 404
    assert _capture(engine, session).id == saved.id
    query = run_read_only_query('SELECT * FROM messages', db_path=Path(engine.url.database), page_request=None)
    assert 'discarded' not in str(query.rows) and 'working kept' not in str(query.rows)
    assert 'working new' in str(query.rows)


async def test_rc8_manual_point_with_condensed_response_and_no_activity_fields(engine, session, transcript):
    from core.handlers.restore_points import _read

    await transcript.consume_input(session, _input(engine, session, 'start'), UserMessage((text('start'),)))
    call = ToolCallBlock('old', 'read', {'path': 'retained'})
    work = await transcript.append_response(session, assistant('retained work', calls=(call,)), final=False, metadata=_mark())
    await transcript.append_tool_result(session, ToolResultMessage('old', 'read', (text('found'),)), details={})
    with engine.begin() as conn:
        _trace(conn, work, call.id)
        agent_events_service.append(conn, session_id=session, scope_id=None, platform='avibe', event_type='tool_call',
                                    text='old linked', metadata={'precedes_message_id': work.row_id})
    await transcript.append_response(session, assistant('done'), final=True)
    await simple_turn(engine, transcript, session, 'later')
    await _condense(transcript, session, 'original history')
    current = _capture(engine, session)
    data = json.loads(current.body)
    legacy = context_versions.pack(current, {key: data[key] for key in (
        'format', 'units', 'compaction', 'state', 'media', 'display', 'memo_inputs',
    ) if key in data}, current.tokens)
    assert work.row_id not in legacy.body.decode()
    point = _save(engine, session, version=legacy)

    def read():
        with engine.connect() as conn:
            group, = activity.list_turn_groups(conn, session_id=session)['groups']
            return group, activity.get_turn_group(conn, session_id=session, group_id=group['id'])

    before = read()
    assert before[0]['steps'] == 3 and 'old linked' in str(before)
    await simple_turn(engine, transcript, session, 'discarded')
    back = context_return.switch(engine, session, point, save_present=True)['saved_point_id']
    assert read() == before
    with engine.connect() as conn:
        assert _read(conn, session, None, False)['present_is_point']
    assert context_return.switch(engine, session, back, save_present=True)['saved_point_id'] is None


async def test_unsequenced_activity_and_empty_trace_set_are_exact(engine, session, transcript):
    await transcript.consume_input(session, _input(engine, session, 'start'), UserMessage((text('start'),)))

    def hidden(conn, value):
        return messages_service.append(conn, scope_id=None, session_id=session, platform='avibe', author='agent',
                                       message_type='assistant', text=value)['id']

    with engine.begin() as conn:
        first = hidden(conn, 'retained narration')
    result = await transcript.append_response(session, assistant('done'), final=True)
    before = _capture(engine, session)
    point = _save(engine, session, version=before)
    with engine.begin() as conn:
        agent_events_service.append(conn, session_id=session, scope_id=None, platform='avibe', event_type='tool_call',
                                    text='late alias', metadata={'precedes_message_id': result.row_id})
    with pytest.raises(context_versions.PointError, match='stale_head'):
        _save(engine, session, version=before)
    with engine.begin() as conn:
        hidden(conn, 'late narration')
        assert 'late alias' in str(activity.get_turn_group(conn, session_id=session, group_id=first))
    context_return.switch(engine, session, point, save_present=False)
    with engine.connect() as conn:
        group, = activity.list_turn_groups(conn, session_id=session)['groups']
        detail = activity.get_turn_group(conn, session_id=session, group_id=group['id'])
        assert group['steps'] == 1 and 'retained narration' in str(detail) and 'late' not in str(detail)
        assert 'retained narration' not in str(messages_service.list_session_messages(conn, session_id=session))
