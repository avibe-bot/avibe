"""Stop at the app-server wire: interrupt alone leaves unified-exec terminals alive."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from modules.agents.codex.agent import CodexAgent
from modules.agents.codex.event_handler import CodexEventHandler
from modules.agents.codex.transport import CodexTransport
from modules.agents.codex.turn_state import CodexTurnRegistry


class Server:
    """Deliver notifications in pipe order, with Avibe's output worker still busy."""

    def __init__(self):
        self.transport = CodexTransport('codex', '.')
        self.transport._process = SimpleNamespace(returncode=None, stdin=self)
        self.transport._initialized = True
        self.transport.on_notification(AsyncMock())
        self.running = set()
        self.targets = []
        self.interrupt = asyncio.Event()
        self.interrupt_id = None
        self.terminate_reply = {'result': {'terminated': True}}

    async def command(self, turn, pid, *, thread='thread', source='unifiedExecStartup', ended=False):
        item = {'type': 'commandExecution', 'id': f'call-{turn}-{pid}', 'source': source, 'processId': pid}
        if ended:
            self.running.remove((thread, pid))
        elif source == 'unifiedExecStartup':
            self.running.add((thread, pid))
        await self.transport._dispatch({'method': 'item/completed' if ended else 'item/started',
                                        'params': {'threadId': thread, 'turnId': turn, 'item': item}})

    async def finish(self, turn, status, *, thread='thread'):
        await self.transport._dispatch({'method': 'turn/completed',
                                        'params': {'threadId': thread, 'turn': {'id': turn, 'status': status}}})

    def is_closing(self):
        return False

    def write(self, payload):
        self.message = json.loads(payload)

    async def drain(self):
        message = self.message
        method, params = message['method'], message['params']
        if method == 'turn/interrupt':
            assert params == {'threadId': self.thread, 'turnId': 'now'}
            self.interrupt_id = message['id']
            self.interrupt.set()
        elif method == 'thread/backgroundTerminals/terminate':
            target = params['threadId'], params['processId']
            self.targets.append(target)
            if self.terminate_reply is None:
                return
            if self.terminate_reply.get('result', {}).get('terminated') is True:
                self.running.remove(target)
            await self.transport._dispatch({'id': message['id'], **self.terminate_reply})
        elif method == 'turn/start':
            await self.command('next', '4000')
            await self.transport._dispatch({'id': message['id'], 'result': {'turn': {'id': 'next'}}})
        else:
            pytest.fail(f'Unexpected RPC: {method}')

    async def stop(self, thread='thread'):
        self.thread = thread
        self.interrupt.clear()
        agent = object.__new__(CodexAgent)
        agent._turn_registry = CodexTurnRegistry()
        agent._event_handler = CodexEventHandler(agent)
        agent._session_mgr = SimpleNamespace(get_thread_id=lambda _: thread)
        agent._user_stopped_turn_ids = set()
        agent._remove_ack_reaction = AsyncMock()
        agent.controller = SimpleNamespace(emit_agent_message=AsyncMock())
        agent.transport_for_session = lambda _: self.transport
        request = SimpleNamespace(base_session_id='session', context=object())
        agent._turn_registry.register_turn('now', request)
        task = asyncio.create_task(agent.handle_stop(request))
        await asyncio.wait_for(self.interrupt.wait(), 1)
        return task


async def until(condition):
    async def wait():
        while not condition():
            await asyncio.sleep(0.01)
    await asyncio.wait_for(wait(), 3)


@pytest.mark.parametrize('notification_first', [True, False])
async def test_stop_ends_only_outstanding_commands_started_by_the_interrupted_turn(notification_first):
    server = Server()
    await server.command('old', '1000')
    await server.finish('old', 'completed')
    await server.command('now', '1000', source='unifiedExecInteraction')
    await server.command('now', '2000', thread='another')
    await server.command('now', '2000')
    await server.command('now', '2100')
    stop = await server.stop()
    await server.command('now', '3000')
    await server.command('now', '2100', ended=True)
    if notification_first:
        await server.finish('now', 'interrupted')
    await server.transport._dispatch({'id': server.interrupt_id, 'result': {}})
    assert await asyncio.wait_for(stop, 1)
    await server.transport.send_request('turn/start', {'threadId': 'thread'})
    if not notification_first:
        await server.finish('now', 'interrupted')
    await until(lambda: len(server.targets) >= 2)
    assert sorted(server.targets) == [('thread', '2000'), ('thread', '3000')]
    assert server.running == {('thread', '1000'), ('another', '2000'), ('thread', '4000')}


@pytest.mark.parametrize('late', ['reuse', 'closed', 'completed'])
async def test_command_gone_while_termination_waits_for_the_pipe(late, caplog):
    server = Server()
    await server.command('now', '2000')
    stop = await server.stop()
    async with server.transport._write_lock:
        await server.finish('now', 'interrupted')
        await server.transport._dispatch({'id': server.interrupt_id, 'result': {}})
        assert await asyncio.wait_for(stop, 1)
        await until(lambda: server.transport._pending)
        if late == 'reuse':
            await server.command('next', '2000')
        elif late == 'closed':
            await server.transport._dispatch({'method': 'thread/closed', 'params': {'threadId': 'thread'}})
        else:
            await server.command('now', '2000', ended=True)
    await until(lambda: not server.transport._pending)
    assert not server.targets
    assert 'may still be running' not in caplog.text


@pytest.mark.parametrize('joined', [False, True])
async def test_interrupt_still_takes_effect_after_its_caller_was_cancelled(joined):
    server = Server()
    await server.command('now', '2000')
    stop = await server.stop()
    first = server.interrupt_id
    second = await server.stop() if joined else None
    stop.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stop
    await server.finish('now', 'interrupted')
    await server.transport._dispatch({'id': first, 'result': {}})
    if second:
        await server.transport._dispatch({'id': server.interrupt_id, 'result': {}})
        assert await second
    await until(lambda: server.targets)
    assert server.targets == [('thread', '2000')]


async def test_unloaded_thread_does_not_disable_stop_for_the_other_sessions(caplog):
    server = Server()
    for thread, reply in [('gone', {'error': {'code': -32600, 'message': 'thread not found: gone'}}),
                          ('live', {'result': {'terminated': True}})]:
        server.terminate_reply = reply
        await server.command('now', '2000', thread=thread)
        stop = await server.stop(thread)
        await server.finish('now', 'interrupted', thread=thread)
        await server.transport._dispatch({'id': server.interrupt_id, 'result': {}})
        assert await stop
        await until(lambda: not server.transport._terminal_tasks)
    assert server.targets == [('gone', '2000'), ('live', '2000')]
    assert caplog.text.count('may still be running') == 1


@pytest.mark.parametrize('outcome', ['refused', 'completed', 'failed'])
async def test_no_termination_if_interrupt_refused_or_normal_end_won(outcome):
    server = Server()
    await server.command('now', '2000')
    stop = await server.stop()
    if outcome == 'refused':
        await server.transport._dispatch({'id': server.interrupt_id, 'error': {'code': -32602}})
        assert not await stop
        await server.finish('now', 'interrupted')  # Not our interrupt.
    else:
        await server.transport._dispatch({'id': server.interrupt_id, 'result': {}})
        assert await stop
        await server.finish('now', outcome)
    await asyncio.sleep(0.05)
    assert not server.targets
    assert server.running == {('thread', '2000')}


@pytest.mark.parametrize('reply', [None, {'error': {'code': -32601}}, {'error': {'code': -32000}},
                                   {'error': {'code': -32600, 'message': 'Invalid request: unknown variant'}},
                                   {'result': {'terminated': False}}, {'result': {}}])
async def test_unconfirmed_termination_warns_without_holding_stop_or_next_turn(reply, caplog):
    server = Server()
    server.terminate_reply = reply
    await server.command('now', '2000')
    await server.command('now', '3000')
    stop = await server.stop()
    await server.finish('now', 'interrupted')
    await server.transport._dispatch({'id': server.interrupt_id, 'result': {}})
    assert await asyncio.wait_for(stop, 1)
    await until(lambda: server.targets)
    result = await asyncio.wait_for(server.transport.send_request('turn/start', {'threadId': 'thread'}), 1)
    assert result['turn']['id'] == 'next'
    await until(lambda: 'may still be running' in caplog.text and not server.transport._pending)
    if reply and reply.get('error', {}).get('code') in (-32600, -32601):
        assert caplog.text.count('may still be running') == 1
    else:
        assert sorted(server.targets) == [('thread', '2000'), ('thread', '3000')]
    assert server.transport.is_initialized
    assert ('thread', '4000') in server.running
