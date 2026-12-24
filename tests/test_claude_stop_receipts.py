"""Interrupt failures: one backend receipt or one notice, never both."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core.session_turns import DeliveryRequest, Turn
from modules.agents.base import AgentRequest
from modules.agents.vibey.agent import VibeyAgent
from tests.test_claude_receiver_result_settle import _build_agent
from tests.test_im_stop_response import _slash_context, _slash_handler
from tests.test_quota_episode import _accept, _manager, episode  # noqa: F401
from tests.test_session_delivery_fsm import _context, _fsm_schema_template, managers  # noqa: F401
from tests.test_workbench_stop_wait import SID, _active, _press, _row


@pytest.mark.asyncio
@pytest.mark.parametrize('path', ['graph', 'chat', 'legacy', 'command', 'replace', 'pending'])
async def test_interrupt_failure_has_one_reporter(managers, monkeypatch, path):
    gate, _, _, _, _ = managers
    reported = asyncio.Event()
    agent = _build_agent([])
    interrupt = AsyncMock(side_effect=TimeoutError())
    key = f'{SID}:/tmp'
    agent.claude_sessions[key] = SimpleNamespace(interrupt=interrupt)

    async def stop(ctx, *args):
        request = AgentRequest(context=ctx, message='', user_message='', working_path='/tmp',
                               base_session_id=SID, composite_session_id=key, session_key=SID)
        ok = await agent.handle_stop(request)
        ctx.platform_specific['stop_failure_reason'] = request.stop_failure_reason
        reported.set()
        return ok

    gate.controller.command_handler.handle_stop.side_effect = stop
    if path == 'command':
        handler, _, send = _slash_handler(cancel_result={'ok': False, 'code': 'stop_failed'},
                                           handle_stop_mock=AsyncMock(side_effect=stop))
        assert not await handler.handle_im_stop(_slash_context())
        send.assert_awaited_once()
    elif path == 'graph':
        gate.controller.session_turns = gate
        row = _row(gate, 'claude', SID, monkeypatch)
        gate.controller.session_handler = agent.session_handler
        result = await _press(gate, row)
        assert not result['ok'] and result['error'] == 'interrupt_failed'
    elif path == 'legacy':
        result = await gate._cancel_legacy_turn(SID, Turn(task=asyncio.current_task(), context=_context()))
        assert not result['ok'] and result['code'] == 'stop_failed'
    else:
        if path == 'pending':
            ctx = _context()
            start = await gate.deliver(DeliveryRequest(SID, 'p3', 'old'), context=ctx)
            ctx.platform_specific.update(turn_token=start.turn_id, agent_runtime_turn_token='runtime')
            gate._active_identity = lambda *args: (start.turn_id, 'native')
        else:
            await _active(gate, 'claude')
        if path == 'chat':
            result = await gate.cancel(SID, person_stop=True)
            assert not result['ok'] and result['code'] == 'stop_unknown'
        else:
            result = await gate.deliver(DeliveryRequest(SID, 'p0', 'replace'), context=_context())
            if path == 'pending':
                assert result.state == 'interrupt_waiting'
                await gate.schedule_native_start(ctx, backend='codex', runtime_key='key', runtime_turn_id='runtime')
                await asyncio.wait_for(reported.wait(), 2)
            else:
                assert result.state == 'reconciling'
    interrupt.assert_awaited_once()
    assert agent.controller.emit_agent_message.await_count == int(path in ('replace', 'pending'))


@pytest.mark.asyncio
@pytest.mark.parametrize('unsupported', [False, True])
async def test_dead_process_does_not_report_still_working(unsupported):
    agent = _build_agent([])
    client = SimpleNamespace(_transport=SimpleNamespace(_process=SimpleNamespace(returncode=0)))
    if not unsupported:
        client.interrupt = AsyncMock(side_effect=BrokenPipeError())
    agent.claude_sessions['key'] = client
    request = AgentRequest(context=_context(), message='', user_message='', working_path='/tmp',
                           base_session_id=SID, composite_session_id='key', session_key=SID)
    assert not await agent.handle_stop(request)
    agent.controller.emit_agent_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_bot_reset_returns_one_failed_stop_receipt(episode):
    # Conversation reset is Vibey-only; its caller, not Claude, owns the refusal.
    engine, pushes = episode
    gate = _manager(engine)
    gate.controller.agent_service.agents['vibey'] = object.__new__(VibeyAgent)
    gate.controller.command_handler = SimpleNamespace(handle_stop=AsyncMock(return_value=False))
    await _accept(gate, 'ses_main', person='old')
    result = await gate.reset_bot_conversation('ses_main', notice='reset')
    assert result == {'ok': False, 'session_id': 'ses_main', 'code': 'session_reset_stop_failed'}
    gate.controller.command_handler.handle_stop.assert_awaited_once()
    assert not pushes
