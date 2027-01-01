"""MESSAGE-DELIVERY-030/328/353: a poll is not itself permission to write again."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update

from storage import message_deliveries as deliveries
from storage.models import agent_sessions, session_turns
from tests.test_backend_failure_retry import _accepted_turn
from tests.test_opencode_v2_recovery_f3_f6 import _build_restore_harness, _make_poll
from tests.test_ui_session_stream import isolated_state  # noqa: F401


@pytest.mark.parametrize('case', [
    'cut', 'other_user', 'answered', 'other_parent', 'busy', 'unknown', 'returned',
    'wire_mismatch', 'stale', 'wrong_session', 'another_directory', 'legacy', 'fork', 'tail', 'read_failed',
])
def test_lost_poll_hands_only_its_unfinished_command_to_the_same_turn(isolated_state, tmp_path, monkeypatch, case):
    # Live poll tests keep the original writer. Losing it used to fail even a
    # fully identified cut; resending the original input would repeat the effect.
    from modules.agents.opencode import server as servers

    cut = _accepted_turn(tmp_path, backend='opencode')
    sid, generation = 'oc_conversation', 'ocg_1234567890abcdef'
    native = f'opencode:{sid}:{generation}'
    with cut.engine.begin() as conn:
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == cut.session_id).values(native_session_id=sid))
        agent_id = conn.scalar(select(agent_sessions.c.agent_id).where(agent_sessions.c.id == cut.session_id))
        conn.execute(update(session_turns).where(session_turns.c.id == cut.turn_id).values(native_turn_id=None))
        turn = deliveries.get_turn(conn, cut.turn_id)
        attempt = turn['start_attempt_id']
        assert deliveries.bind_native_start(
            conn, cut.turn_id, expected_version=turn['version'], runtime_key=None, runtime_turn_id=None,
            native_turn_id=native, execution=dict(thread_id=sid, agent_id=agent_id, cwd=str(tmp_path),
                channel='direct', model='fixture/tea', opencode_attempt=attempt, opencode_protocol='v1',
                opencode_generation=generation, opencode_model={'providerID': 'fixture', 'modelID': 'tea'}),
        )
    poll = _make_poll(opencode_session_id=sid, base_session_id=cut.session_id, working_path=str(tmp_path),
                      generation_id=generation, attempt_id=attempt, logical_turn_id=cut.turn_id)
    poll.processing_indicator['opencode_protocol'] = 'v1'
    cut.manager._write_turn_resume_checkpoint(dict(turn_id=cut.turn_id, session_id=cut.session_id, backend='opencode',
                                                   native_session_id=sid, native_turn_id=native))
    wire = 'atm_' + 'a' * 32 if case == 'wire_mismatch' else attempt
    if case == 'wire_mismatch':
        poll.processing_indicator['opencode_attempt'] = wire
    uid = 'msg_' + wire[4:]
    tool = dict(id='prt_tool', type='tool', callID='call', tool='bash', state=dict(status='running', input={'command': 'echo x >> ledger'}))
    history = [
        dict(info=dict(id=uid, role='user', sessionID=sid), parts=[dict(type='text', id='prt_' + wire[4:], text='original')]),
        dict(info=dict(id='msg_answer', role='assistant', sessionID=sid, parentID=uid, finish='tool-calls'), parts=[tool]),
    ]
    if case == 'wrong_session':
        history[1]['info']['sessionID'] = 'another'
    if case == 'stale':
        history[0]['info']['id'] = 'msg_stale'
    if case == 'tail':
        history[1]['parts'].append(dict(type='text', text='possibly answered'))
    if case == 'other_user':
        history.append(dict(info=dict(id='msg_other', role='user', sessionID=sid), parts=[]))
    if case == 'answered':
        history.append(dict(info=dict(id='msg_end', role='assistant', sessionID=sid, parentID=uid, finish='stop'),
                            parts=[dict(type='text', text='finished')]))
    if case == 'other_parent':
        history[1]['info']['parentID'] = 'other'
    if case == 'returned':
        tool['state']['status'] = 'completed'
    server = SimpleNamespace(protocol='v1', binary_version='1.19.6', generation_id='ocg_2222222222222222',
                             active_run_sessions=set(), list_messages=AsyncMock(return_value=history),
                             get_session=AsyncMock(return_value={'id': sid, 'directory': str(tmp_path)}),
                             get_session_status=AsyncMock(return_value={'type': 'busy'} if case == 'busy' else None))
    if case == 'legacy':
        server.binary_version = None
    if case == 'read_failed':
        server.get_session_status.side_effect = OSError
    if case == 'another_directory':
        server.get_session.return_value['directory'] = '/another'
    if case == 'fork':
        server.get_session.return_value['parentID'] = 'parent'
    monkeypatch.setattr(servers, 'recorded_generation_process_state', lambda g: 'gone' if g == generation and case != 'unknown' else 'unknown')
    h = _build_restore_harness({sid: poll}, server, monkeypatch, session_turns=cut.manager)
    cut.manager._transport_can_deliver = lambda _: True
    cut.manager._active_identity = lambda *_: None
    cut.manager._report_interrupted_turn = AsyncMock(return_value=True)
    asyncio.run(h.agent.restore_active_polls({'avibe'}))
    if case == 'cut':
        assert len(cut.starts) == 1
        target, text = cut.starts[0]
        assert target == cut.session_id and cut.contexts[0].platform_specific['turn_token'] == cut.turn_id
        assert text.startswith('[Harness: Avibe stopped') and 'may have taken effect' in text
        assert 'original' not in text and 'ledger' not in text
        cut.manager._report_interrupted_turn.assert_not_awaited()
    else:
        assert not cut.starts
        cut.manager._report_interrupted_turn.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['continue', 'changed', 'stop', 'unreadable'])
async def test_only_new_fact_in_pinned_native_conversation(isolated_state, tmp_path, monkeypatch, case):
    # Recovery dispatch above doesn't reach the wire: reusing a Delivery's ID
    # there could overwrite its user message, and a missing session could fork.
    from datetime import datetime, timezone
    from core.restart_resume import restart_line
    from modules.agents.opencode import agent as adapter, server as servers
    from tests.test_opencode_stop_receipt import _process_message_agent, _process_message_request, _StubOpenCodeServer

    server = _StubOpenCodeServer()
    agent = _process_message_agent(server, SimpleNamespace(run_prompt_poll=AsyncMock(return_value=(None, False))))
    request = _process_message_request()
    request.working_path = str(tmp_path)
    request.message = restart_line(None, datetime.now(timezone.utc))
    request.vibe_agent_id = 'a1'
    previous = 'ocg_aaaabbbbccccdddd'
    attempt = 'atm_' + '1' * 32
    uid = 'msg_' + attempt[4:]
    session = 'oc_only'
    server.binary_version = '1.19.6'
    server.get_session = AsyncMock(return_value={'id': session, 'directory': request.working_path})
    server.list_messages = AsyncMock(return_value=[
        dict(info=dict(role='user', id=uid, sessionID=session), parts=[dict(type='text', id='prt_' + attempt[4:])]),
        dict(info=dict(role='assistant', id='msg_tool', parentID=uid, sessionID=session, finish='tool-calls'),
             parts=[dict(type='tool', tool='bash', callID='call', state=dict(status='running', input={'command': 'sleep 70'}))]),
    ])
    if case == 'unreadable':
        server.list_messages.side_effect = OSError
    server.get_session_status = AsyncMock(return_value=None)
    server.prompt_async = AsyncMock()
    monkeypatch.setattr(servers, 'recorded_generation_process_state', lambda g: 'gone' if g == previous else 'unknown')
    monkeypatch.setattr(adapter, 'emit_backend_failure', AsyncMock())
    agent._session_manager.get_or_create_session_id = AsyncMock(side_effect=AssertionError)
    fence = AsyncMock(side_effect=RuntimeError if case == 'stop' else None)
    agent.controller.session_turns = SimpleNamespace(fence_native_restart=fence)
    request.context.platform_specific.update(turn_token='turn', delivery_start_attempt_id=attempt, native_restart=dict(
        thread_id=session, agent_id='a1', cwd=request.working_path, model=request.vibe_agent_model,
        opencode_model={'providerID': 'fixture-provider', 'modelID': 'fixture-model'},
        channel='hub' if case == 'changed' else 'direct', opencode_protocol='v1',
        opencode_generation=previous, opencode_attempt=attempt,
    ))
    await agent.handle_message(request)
    agent._session_manager.get_or_create_session_id.assert_not_awaited()
    if case == 'continue':
        fence.assert_awaited_once()
        server.prompt_async.assert_awaited_once()
        sent = server.prompt_async.await_args.kwargs
        assert sent['text'] == request.message and sent['session_id'] == session
        assert sent['attempt_id'] and sent['attempt_id'] != attempt
        assert request.context.platform_specific['run_route']['opencode_attempt'] == sent['attempt_id']
    else:
        server.prompt_async.assert_not_awaited()
        if case == 'stop':
            fence.assert_awaited_once()
