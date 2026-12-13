"""Activity is part of a returned conversation, not a separate history reader."""
from __future__ import annotations

from pathlib import Path

from core.agent_core.messages import ToolCallBlock, ToolResultMessage, UserMessage, text
from core.session_handoff import build_backend_handoff
from storage import agent_activity_service as activity, agent_events_service, context_return, message_deliveries
from storage import messages_service, restore_points
from storage.read_only_query import run_read_only_query
from tests.agent_core.fakes import assistant
from tests.test_context_return import transcript  # noqa: F401
from tests.test_restore_points import _save, engine, session  # noqa: F401
from tests.test_tool_activity_projection import _mark, _trace
from tests.test_vibey_agent import _Harness, _turn
from vibe import ui_server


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
    point = _save(engine, session)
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
