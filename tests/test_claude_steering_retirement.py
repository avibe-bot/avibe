"""Claude's next native write must outlive the receiver, not inherit its fences."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from claude_agent_sdk import AssistantMessage

from core.backend_failure_retry import _continuation_input
from core.handlers.session_handler import SessionHandler
from core.input_admission import InputEnvelope, InputProvenance, InputSender
from core.runtime_activation import RuntimeActivationRegistry
from core.services.running_agents import _end_claude
from modules import claude_sdk_compat as sdk
from modules.agents.base import AgentRequest
from modules.agents.claude_agent import ClaudeAgent
from modules.agents.service import AgentService
from modules.claude_client import ClaudeClient
from modules.im import MessageContext
from tests.test_claude_cli_path import _Controller


class ResultMessage:
    subtype = 'success'
    def __init__(self, result='ok'):
        self.result = result
    duration_ms = 1
    origin = {'kind': 'human'}


class Client:
    def __init__(self, options):
        self.options = options
        self._transport = SimpleNamespace(_process=SimpleNamespace(returncode=None))
        self.writes = []
        self.frames = asyncio.Queue()

    async def connect(self):
        pass

    async def disconnect(self):
        self.frames.put_nowait(None)

    async def query(self, stream, *, session_id):
        self.writes.extend([frame['message']['content'] async for frame in stream])

    async def receive_messages(self):
        while (frame := await self.frames.get()) is not None:
            if isinstance(frame, Exception):
                raise frame
            yield frame


@pytest.fixture
async def runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(sdk, 'ClaudeSDKClient', Client)
    c = _Controller(tmp_path)
    c.claude_client = ClaudeClient(c.config.claude)
    c.im_client.send_message = AsyncMock()
    c.im_client.formatter = c.claude_client.formatter
    c.answers = asyncio.Queue()
    c.hold_failure = None

    async def emit(context, kind, text, **options):
        if kind == 'result':
            c.agent_service.release_runtime_turn(context)
            if text:
                c.answers.put_nowait(text)
            elif c.hold_failure is not None:
                await c.hold_failure.wait()

    c.emit_agent_message = AsyncMock(side_effect=emit)
    c.runtime_activation = RuntimeActivationRegistry()
    c.session_handler = SessionHandler(c)
    c.agent_service = AgentService(c)
    agent = ClaudeAgent(c)
    c.agent_service.register(agent)
    key = f'slack_C123:{tmp_path}'

    async def send(text, *, native=None):
        target = {'agent_backend': 'claude', 'native_session_id': native, 'id': 'sesk8m4q2p7x'}
        context = MessageContext(user_id='U123', channel_id='C123',
                                 platform_specific={'agent_session_target': target} if native else {})
        request = AgentRequest(context, text, text, str(tmp_path), 'slack_C123', key, 'test::C123',
                               vibe_agent_model='claude-opus-4-6')
        await c.agent_service.handle_message('claude', request)
        return c.claude_sessions[key]

    try:
        yield c, agent, key, send
    finally:
        await c.session_handler.cleanup_session(key)


@pytest.mark.asyncio
@pytest.mark.parametrize('ending', ['crash', 'waiting', 'eof', 'read', 'buffer', 'broken'])
async def test_receiver_retirement_allows_the_next_native_writes(runtime, ending):
    c, agent, key, send = runtime
    old = await send('first')
    receiver = c.receiver_tasks[key]
    assert old.writes == ['first']
    waiting = None
    if ending == 'waiting':
        c.hold_failure = asyncio.Event()
        waiting = asyncio.create_task(send('second'))
        await asyncio.sleep(0)
        assert not waiting.done() and old.writes == ['first']
    if ending in ('crash', 'waiting', 'eof'):
        old._transport._process.returncode = -9
    error = {'read': 'read() called while another coroutine is already waiting',
             'buffer': sdk.CLAUDE_SDK_BUFFER_ERROR_TEXT, 'broken': 'Connection lost'}.get(ending, 'process exited')
    old.frames.put_nowait(None if ending == 'eof' else RuntimeError(error))
    try:
        if waiting:
            new = await asyncio.wait_for(waiting, 3)
            assert not receiver.done() and new.writes == ['second']
        else:
            await asyncio.wait_for(receiver, 3)
            new = await asyncio.wait_for(send('second'), 3)
    finally:
        if waiting:
            c.hold_failure.set()
            await asyncio.wait_for(receiver, 3)
    assert not c.runtime_activation.is_current(old._vibe_runtime_activation_identity)
    assert new is not old and new.writes == ['second']
    assert [r.text for r in agent._native_input_receipts[key]] == ['second']
    new.frames.put_nowait(ResultMessage())
    assert await asyncio.wait_for(send('third'), 3) is new
    assert new.writes == ['second', 'third']
    new.frames.put_nowait(ResultMessage('third done'))
    assert [await asyncio.wait_for(c.answers.get(), 3) for _ in range(2)] == ['ok', 'third done']


@pytest.mark.asyncio
@pytest.mark.parametrize('before,with_text', [('text', True), ('text', False), ('text-tool', False), ('tool', False)])
async def test_crash_does_not_preface_replace_or_silence_the_next_answer(runtime, before, with_text):
    c, _, key, send = runtime
    old = await send('first')
    if 'text' in before:
        old.frames.put_nowait(AssistantMessage(content=[sdk.TextBlock(text='unfinished')], model='test'))
    if 'tool' in before:
        tool = sdk.ToolUseBlock(id='t1', name='Read', input={'file_path': 'example.txt'})
        old.frames.put_nowait(AssistantMessage(content=[tool], model='test'))
    old._transport._process.returncode = -9
    old.frames.put_nowait(RuntimeError('process exited'))
    await asyncio.wait_for(c.receiver_tasks[key], 3)
    c.emit_agent_message.reset_mock()
    new = await send('second')
    assert new is not old and new.writes == ['second']
    if with_text:
        new.frames.put_nowait(AssistantMessage(content=[sdk.TextBlock(text='new answer')], model='test'))
    new.frames.put_nowait(ResultMessage('new answer'))
    assert await asyncio.wait_for(c.answers.get(), 3) == 'new answer'
    assert [call.args[1:3] for call in c.emit_agent_message.await_args_list] == [('result', 'new answer')]


@pytest.mark.asyncio
async def test_late_graph_end_cannot_close_a_vacant_key_during_replacement(runtime):
    c, _, key, send = runtime
    old = await send('first')
    old.frames.put_nowait(ResultMessage())
    await asyncio.wait_for(c.answers.get(), 3)
    interrupting, interrupted = asyncio.Event(), asyncio.Event()
    detached, disconnected = asyncio.Event(), asyncio.Event()

    async def interrupt():
        interrupting.set()
        await interrupted.wait()
        raise RuntimeError('closed')

    async def disconnect():
        detached.set()
        await disconnected.wait()
        old.frames.put_nowait(None)

    old.interrupt, old.disconnect = interrupt, disconnect
    end = asyncio.create_task(_end_claude(c, key, None))
    await asyncio.wait_for(interrupting.wait(), 3)
    close = asyncio.create_task(c.session_handler.cleanup_session(key, expected_client=old))
    try:
        await asyncio.wait_for(detached.wait(), 3)
        # Queue creation before End resumes, both behind the disconnect's generation lock.
        second = asyncio.create_task(send('second'))
        interrupted.set()
        await asyncio.sleep(0)
        assert key not in c.claude_sessions and not second.done()
    finally:
        interrupted.set()
        disconnected.set()
    new, _, _ = await asyncio.wait_for(asyncio.gather(second, close, end), 3)
    assert new is not old and new.writes == ['second']
    for text in ('third', 'fourth'):
        new.frames.put_nowait(ResultMessage())
        assert await asyncio.wait_for(send(text), 3) is new
    assert new.writes == ['second', 'third', 'fourth']
    new.frames.put_nowait(ResultMessage())
    assert [await asyncio.wait_for(c.answers.get(), 3) for _ in range(3)] == ['ok'] * 3


@pytest.mark.asyncio
async def test_crash_retry_then_an_ordinary_message_are_answered_once(runtime):
    """MESSAGE-DELIVERY-026: follow the continuation past admission to the SDK."""
    c, _, key, send = runtime
    native = 'native-one'
    old = await send('first', native=native)
    old._transport._process.returncode = -9
    old.frames.put_nowait(RuntimeError('process exited'))
    await asyncio.wait_for(c.receiver_tasks[key], 3)
    retry = _continuation_input(
        InputEnvelope(session_id='sesk8m4q2p7x', scope_id=None, sender=InputSender('user'), kind='user',
                      provenance=InputProvenance(source='failure_retry')),
        {'backend': 'claude', 'claude_exit_code': old._transport._process.returncode,
         'terminal_at': '2026-01-01T00:00:00Z'}, {}, 'en',
    )
    new = await send(retry.dispatch_text, native=native)
    assert new is not old and new.options.resume == native
    assert new.writes == [retry.dispatch_text]
    next_message = asyncio.create_task(send('next', native=native))
    await asyncio.sleep(0)
    assert not next_message.done()
    new.frames.put_nowait(ResultMessage('continued'))
    assert await asyncio.wait_for(next_message, 3) is new
    new.frames.put_nowait(ResultMessage('next done'))
    assert [await asyncio.wait_for(c.answers.get(), 3) for _ in range(2)] == ['continued', 'next done']
    assert new.writes == [retry.dispatch_text, 'next'] and c.answers.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize('ending', ['idle', 'graph', 'fallback'])
async def test_direct_retirement_drops_only_that_clients_steering_state(runtime, ending):
    c, agent, key, send = runtime
    old = await send('first')
    old.frames.put_nowait(ResultMessage())
    await asyncio.wait_for(c.answers.get(), 3)
    agent._mark_steering_closing(key)
    if ending == 'idle':
        c.session_handler.session_last_activity[key] = 0
        assert await c.session_handler.evict_idle_sessions(1) == 1
    else:
        if ending == 'fallback':
            c.agent_service.agents.pop('claude')
        assert (await _end_claude(c, key, None))['ok']
        c.agent_service.register(agent)
    assert key not in agent._steering_closing and key not in agent._steering_locks
    new = await send('second')
    assert new is not old and new.writes == ['second']
    lock = agent._steering_lock(key)
    receipt, = agent._native_input_receipts[key]
    agent._mark_steering_closing(key)
    await c.session_handler.handle_session_error(key, MessageContext(user_id='U123', channel_id='C123'),
                                                 RuntimeError('Connection lost'), client=old)
    assert c.claude_sessions[key] is new and key in agent._steering_closing
    assert agent._steering_lock(key) is lock and agent._native_input_receipts[key][0] is receipt


@pytest.mark.asyncio
async def test_detach_during_admission_drains_old_lock_before_replacement(runtime):
    c, agent, key, send = runtime
    old = await send('first')
    old.frames.put_nowait(ResultMessage())
    await asyncio.wait_for(c.answers.get(), 3)
    lock = agent._steering_lock(key)
    async with lock:
        agent._mark_steering_closing(key)
        await c.session_handler.cleanup_session(key, expected_client=old)
        assert agent._steering_lock(key) is lock and key in agent._steering_closing
        new = await c.session_handler.get_or_create_claude_session(
            MessageContext(user_id='U123', channel_id='C123'), subagent_model='claude-opus-4-6',
        )
        waiting = asyncio.create_task(send('replacement'))
        await asyncio.sleep(0)
        assert not new.writes
    assert await asyncio.wait_for(waiting, 3) is new
    assert agent._steering_lock(key) is not lock and new.writes == ['replacement']
    assert [r.text for r in agent._native_input_receipts[key]] == ['replacement']


@pytest.mark.asyncio
async def test_a_result_in_replay_is_not_answered_once_its_client_is_gone(runtime):
    """Stop and End drop the closing mark before the disconnect, so the mark no longer holds this Result."""
    c, agent, key, send = runtime
    old = await send('first')
    inside, go = asyncio.Event(), asyncio.Event()

    receiver = c.receiver_tasks[key]
    flush = agent._flush_buffered_assistant_messages

    async def replay(*args, **kwargs):
        inside.set()
        await go.wait()
        return await flush(*args, **kwargs)

    async def slow_disconnect():
        old.frames.put_nowait(None)
        go.set()
        await asyncio.wait_for(asyncio.shield(receiver), 3)

    agent._flush_buffered_assistant_messages = replay
    old.disconnect = slow_disconnect
    old.frames.put_nowait(ResultMessage('too late'))
    await asyncio.wait_for(inside.wait(), 3)
    assert (await asyncio.wait_for(_end_claude(c, key, None), 5))['ok']
    assert receiver.done() and not receiver.cancelled()
    assert c.answers.empty()
