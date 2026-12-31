"""A graph Stop that has to reap Claude is still a person's Stop, not a crash."""

import asyncio
import signal
import sys
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import psutil
import pytest
from sqlalchemy import select

from core.backend_failure_retry import notice_retryable
from core.controller import Controller
from core.handlers.session_handler import SessionHandler
from core.message_context import resolve_turn_sink_key
from core.services.agent_steering import SteerOutcome, result as steer_result
from core.session_turns import DeliveryRequest
from modules.agents.base import AgentRequest
from storage import message_deliveries as store, messages_service
from storage.models import agent_runs, agent_sessions, messages
from tests.test_claude_receiver_result_settle import _build_agent
from tests.test_harness_failure_visibility import _workbench_session
from tests.test_quota_episode import _manager, episode  # noqa: F401
from tests.test_session_delivery_fsm import _context
from tests.test_turn_input_handoff import _run
from tests.test_workbench_stop_wait import SID, _active, _press, _row


@pytest.mark.skipif(sys.platform == 'win32', reason='POSIX subprocess exit codes')
@pytest.mark.asyncio
@pytest.mark.parametrize('case', [
    'term', 'caught', 'code0', 'code1', 'code15', 'stall', 'kill', 'chat', 'late',
    'missed', 'survived', 'cancel', 'crash', 'eof', 'refresh', 'unbound', 'subagent', 'changed', 'reset', 'queued', 'frozen',
])
async def test_claude_exit_settles_only_the_forced_stop_as_stopped(episode, monkeypatch, tmp_path, case):
    engine, pushes = episode
    _workbench_session(SID, project='proj_stop')
    gate = _manager(engine)
    controller = gate.controller
    controller.command_handler = SimpleNamespace(handle_stop=AsyncMock())
    context = _context()
    await _active(gate, 'claude', context=context)
    tid = context.platform_specific['turn_token']
    # The durable writer takes its settlement from the live dispatcher's Turn sink.
    controller.get_turn_sink = gate.get_turn_sink
    controller.mark_turn_complete = Controller.mark_turn_complete.__get__(controller)
    dispatcher = controller.emit_agent_message.__self__
    del dispatcher._signal_turn_complete
    gate.register_turn_sink(resolve_turn_sink_key(controller, context), on_chunk=None,
                            done_event=asyncio.Event(), turn_token=tid, context=context)
    base = f'avibe_proj_stop:{SID}'
    with monkeypatch.context() as registry:
        row = _row(gate, 'claude', base, registry)
    key = row['composite_key']
    gate._run.reset_mock()
    if case == 'caught':
        gate._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
        report = await gate.deliver(DeliveryRequest(SID, 'p1', 'report', author='harness', source='harness',
                                                    message_type='harness'), context=_context())
        assert report.state == 'accepted'
        _run(engine, 'joined', report.delivery_id)

    agent = _build_agent([])
    del agent._handle_receiver_eof  # Use the real EOF path as well as the receiver exception path.
    agent.controller.emit_agent_message = controller.emit_agent_message
    agent.controller.flush_session_bind = Controller.flush_session_bind.__get__(agent.controller)
    agent.record_model_hub_native_failure = AsyncMock()
    handler = object.__new__(SessionHandler)
    handler.controller = controller
    handler.config = controller.config
    handler.claude_sessions = controller.claude_sessions = agent.claude_sessions
    handler.claude_intentional_teardowns = {}
    handler.active_sessions = controller.claude_active_sessions
    handler.mark_session_idle = handler.active_sessions.discard
    handler.claude_error_diagnostic = lambda *a, **kw: 'process ended'
    send = AsyncMock()
    handler._get_im_client = lambda ctx: SimpleNamespace(send_message=send)
    handler._get_formatter = lambda ctx: SimpleNamespace(format_error=str)

    async def cleanup(key, *, expected_client, **kwargs):
        assert handler.claude_sessions.pop(key) is expected_client
        handler._mark_claude_teardown_intentional(key, expected_client)

    handler.cleanup_session = cleanup
    controller.session_handler = agent.session_handler = handler
    request = AgentRequest(context=context, message='work', user_message='work', working_path=str(tmp_path),
                           base_session_id=base, composite_session_id=key, session_key=SID)
    if case == 'subagent':
        request.subagent_name = 'helper'
    agent._pending_requests[key] = [request]
    entered, release = asyncio.Event(), asyncio.Event()
    child = await asyncio.create_subprocess_exec(
        sys.executable, '-I', '-S', '-c',
        'import os, select, signal, sys\n'
        'r, w = os.pipe()\n'
        'os.set_blocking(w, False)\n'
        'signal.set_wakeup_fd(w, warn_on_full_buffer=False)\n'
        'if sys.argv[1] == "kill": signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
        'elif sys.argv[1] not in ("term", "crash"): signal.signal(signal.SIGTERM, lambda *_: sys.exit(int(sys.argv[2])))\n'
        'if sys.argv[1] == "frozen":\n'
        '    import subprocess\n'
        '    print(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(8)", os.environ["HOME"]], start_new_session=True, stdout=subprocess.DEVNULL).pid, flush=True)\n'
        '    os.kill(os.getpid(), signal.SIGSTOP)\n'
        'print("ready", flush=True)\n'
        'select.select([r], [], [], 20)', case, case[4:] if case.startswith('code') else '1' if case == 'eof' else '143',
        cwd=tmp_path, env={'HOME': str(tmp_path), 'AVIBE_SESSION_ID': 'ses-claude'}, stdout=asyncio.subprocess.PIPE,
    )

    async def interrupt():
        entered.set()
        if case == 'chat':
            await child.wait()
        raise TimeoutError('no interrupt receipt')

    async def receive():
        code = await child.wait()
        if case == 'late':
            await release.wait()
        if case not in ('term', 'eof'):
            raise RuntimeError(f'Command failed with exit code {code}')
        for message in ():  # Clean EOF with no result.
            yield message

    async def stop(ctx):
        stop_request = replace(request, context=ctx)
        ok = await agent.handle_stop(stop_request)
        ctx.platform_specific['stop_failure_reason'] = stop_request.stop_failure_reason
        return ok

    client = SimpleNamespace(_transport=SimpleNamespace(_process=child), interrupt=AsyncMock(side_effect=interrupt),
                             receive_messages=receive, disconnect=AsyncMock(), _vibe_agent_session_id=SID)
    client._vibe_native_session_id = None if case == 'unbound' else 'different' if case == 'changed' else f'native-{SID}'
    agent.claude_sessions[key] = client
    controller.command_handler.handle_stop.side_effect = stop
    receiver = agent.receiver_tasks[key] = asyncio.create_task(
        agent._receive_messages(client, base, str(tmp_path), context, composite_key=key))
    tasks = [receiver]
    if case == 'stall':
        import time
        from modules.agents import claude_process_reaper as reaper

        real_signal = reaper._signal_pid

        def then_block(pid, sig, logger):
            ok = real_signal(pid, sig, logger)
            asyncio.get_running_loop().call_soon(time.sleep, 1.2)
            return ok

        monkeypatch.setattr(reaper, '_signal_pid', then_block)
    try:
        said = await asyncio.wait_for(child.stdout.readline(), 5)
        assert said == b'ready\n' or case == 'frozen'
        command = psutil.Process(int(said)) if case == 'frozen' else None  # Claude Code gives each command a group of its own.
        if case in ('crash', 'eof', 'refresh', 'unbound', 'subagent', 'changed', 'reset', 'queued'):
            if case == 'refresh':
                handler._mark_claude_teardown_intentional(key, client)
            child.terminate()
        else:
            if case == 'chat':
                tasks.append(asyncio.create_task(gate.cancel(SID, person_stop=True)))
                await asyncio.wait_for(entered.wait(), 2)
            if case in ('missed', 'survived', 'cancel'):
                def signal_stub(pid, sig, logger):
                    assert pid == child.pid
                    if case == 'cancel':
                        asyncio.current_task().cancel()  # Cancel the reaper at its first await after TERM.
                    return case != 'missed'

                monkeypatch.setattr('modules.agents.claude_process_reaper._signal_pid', signal_stub)
                if case == 'cancel':
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(_press(gate, row), 7)
                else:
                    result = await asyncio.wait_for(_press(gate, row), 7)
                    assert not result['ok']
                assert child.returncode is None
                assert not getattr(client, '_vibe_intentional_teardown', False)
                assert key not in handler.claude_intentional_teardowns
                child.terminate()
            else:
                result = await asyncio.wait_for(_press(gate, row), 7)
                if case == 'late':
                    assert result['process_killed'] and not result['ok']
                    release.set()
                else:
                    assert result['ok'] and result['process_killed'], result
        if command is not None:
            assert not command.is_running() or command.status() == psutil.STATUS_ZOMBIE
        await asyncio.wait_for(asyncio.gather(*tasks), 5)
        assert child.returncode == {
            'crash': -signal.SIGTERM, 'eof': 1,
            'term': -signal.SIGTERM, 'kill': -signal.SIGKILL, 'frozen': -signal.SIGKILL, 'code0': 0, 'code1': 1, 'code15': 15,
        }.get(case, 143)
        with engine.connect() as conn:
            turn = store.get_turn(conn, tid)
            notices = [messages_service.get_message(conn, mid) for mid in conn.scalars(select(messages.c.id).where(
                messages.c.session_id == SID, messages.c.type == 'notify'))]
            if case in ('crash', 'eof', 'missed', 'survived', 'cancel', 'unbound', 'subagent', 'changed', 'reset', 'queued'):
                assert turn['terminal_outcome'] == 'failed'
                failures = [notice for notice in notices if notice['metadata'].get('event') == 'backend_failure']
                assert len(failures) == 1
                assert [p['message_id'] for p in pushes if p['message_id'] == failures[0]['id']] == [failures[0]['id']]
                send.assert_awaited_once()
                agent.record_model_hub_native_failure.assert_awaited_once()
                assert 'claude_process_exited' not in failures[0]['metadata']
                if case in ('unbound', 'subagent', 'changed'):
                    assert not notice_retryable(failures[0])
                    return
                assert notice_retryable(failures[0])
                assert failures[0]['metadata']['turn_id'] == tid
            else:
                assert (turn['terminal_outcome'], turn['settled_by']) == (
                    'canceled', 'backend_refresh' if case == 'refresh' else 'stopped')
                assert not notices and not pushes, ([notice['text'] for notice in notices], len(pushes))
                send.assert_not_awaited()
                agent.record_model_hub_native_failure.assert_not_awaited()
            if case == 'caught':
                carry = conn.scalar(select(agent_runs.c.delivery_id).where(agent_runs.c.id == 'joined'))
                assert carry == report.delivery_id + '~carry'
                assert store.get_delivery(conn, carry)['turn_id'] != tid
        if turn['terminal_outcome'] == 'failed':
            if case in ('crash', 'eof', 'reset', 'queued'):
                await _retry_crash(engine, failures[0], turn, monkeypatch, case)
            return
        if case != 'caught':
            await gate.deliver(DeliveryRequest(SID, 'p3', 'next'), context=_context())
        assert [c.args[2] for c in gate._run.await_args_list] == ['report' if case == 'caught' else 'next']
    finally:
        release.set()
        if child.returncode is None:
            child.kill()
        await child.wait()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [
    'unbound', 'changed', 'exit', 'live', 'reset', 'rebound', 'queued', 'claimed', 'assistant', 'result',
])
async def test_claude_failure_retries_only_the_proved_conversation(episode, monkeypatch, tmp_path, case):
    """MESSAGE-DELIVERY-026: direct query and structured failures must prove the same target."""
    engine, _ = episode
    _workbench_session(SID, project='proj_stop')
    gate = _manager(engine)
    context = _context()
    await _active(gate, 'claude', context=context)
    tid = context.platform_specific['turn_token']
    if case == 'unbound':
        with engine.begin() as conn:
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == SID).values(native_session_id=''))
    client = SimpleNamespace(
        _vibe_native_session_id='different' if case == 'changed' else f'native-{SID}', _vibe_agent_session_id=SID,
        _transport=SimpleNamespace(_process=SimpleNamespace(returncode=None if case in ('live', 'assistant', 'result') else 1)),
        query=AsyncMock(side_effect=RuntimeError('write failed')),
    )
    agent = _build_agent([])
    agent.controller.emit_agent_message = gate.controller.emit_agent_message
    agent.controller.flush_session_bind = Controller.flush_session_bind.__get__(agent.controller)
    agent.session_handler.get_or_create_claude_session = AsyncMock(return_value=client)
    agent.session_handler.handle_session_error = AsyncMock(return_value=False)
    agent._prepare_message_with_files = lambda request: request.message
    agent.record_model_hub_native_failure = AsyncMock()
    request = AgentRequest(context=context, message='work', user_message='work', working_path=str(tmp_path),
                           base_session_id=SID, composite_session_id='key', session_key=SID)
    if case in ('assistant', 'result'):
        agent._pending_requests['key'] = [request]
        agent.claude_sessions['key'] = client
        message = SimpleNamespace(is_error=True, error='failed')
        if case == 'assistant':
            await agent._handle_assistant_terminal_failure(context, 'key', message, 'failed')
        else:
            await agent._handle_terminal_failure_result(client, context, 'key', message, 'failed')
    else:
        await agent.handle_message(request)
        client.query.assert_awaited_once()
    with engine.connect() as conn:
        turn = store.get_turn(conn, tid)
        assert turn['terminal_outcome'] == 'failed'
        notice, = [row for row in messages_service.list_session_messages(conn, session_id=SID)['messages']
                   if row['metadata'].get('event') == 'backend_failure']
    assert notice_retryable(notice) == (case not in ('unbound', 'changed'))
    assert 'claude_resume' not in notice['metadata']
    await _retry_crash(engine, notice, turn, monkeypatch, case)


async def _retry_crash(engine, notice, turn, monkeypatch, case):
    """MESSAGE-DELIVERY-026: the real notice must authorize at most one continuation."""
    import httpx
    from core import internal_server
    from tests.test_internal_server import _bind_test_native_start, _build_controller_double
    from tests.ui_server_test_helpers import csrf_headers
    from vibe import ui_server

    controller = _build_controller_double()
    transport = httpx.ASGITransport(app=internal_server.create_app(controller))
    starts = []

    async def capture(sid, context, text, *, logical_turn_id=None, **kwargs):
        starts.append((sid, logical_turn_id, text, SessionHandler._reserved_native_session_id(context)))
        _bind_test_native_start(engine, context)
        controller.session_turns._terminalize_durable_turn(
            logical_turn_id, 'completed', settled_by='terminal_result', evidence_kind='test_terminal')

    def reset_native():
        with engine.begin() as conn:
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == SID).values(
                native_session_id='' if case == 'reset' else 'another'))

    async def dispatch(payload):
        if case == 'queued':
            reset_native()  # Between reservation and the controller's admission recheck.
        async with httpx.AsyncClient(transport=transport, base_url='http://testserver') as internal:
            response = await internal.post('/internal/dispatch_async', json=payload)
        return {'status_code': response.status_code, 'body': response.json()}

    controller.session_turns._run = capture
    if case == 'claimed':
        launch = controller.session_turns._launch_persisted_turn

        async def reset_before_launch(*args, **kwargs):
            reset_native()
            return await launch(*args, **kwargs)

        monkeypatch.setattr(controller.session_turns, '_launch_persisted_turn', reset_before_launch)
    monkeypatch.setattr('vibe.internal_client.dispatch_async', dispatch)

    def retry_twice():
        client = ui_server.app.test_client()
        headers = csrf_headers(client)
        return [client.post(f'/api/sessions/{SID}/messages', headers=headers,
                            json={'retry_for': notice['id'], 'text': 'ignored'}) for _ in range(2)]

    if case in ('reset', 'rebound'):
        reset_native()
        with engine.connect() as conn:
            assert not notice_retryable(messages_service.get_message(conn, notice['id']))
    first, second = await asyncio.to_thread(retry_twice)
    if case == 'claimed':
        assert not starts
        return
    if case in ('reset', 'rebound', 'queued', 'unbound', 'changed'):
        assert first.status_code == second.status_code == 409 and not starts, (first.get_json(), starts)
        return
    assert first.status_code == second.status_code == 201, first.get_json()
    assert first.get_json()['id'] == second.get_json()['id']
    assert 'claude_process_exited' not in first.get_json()['retry_notice']['metadata']
    with engine.connect() as conn:
        accepted = messages_service.get_message(conn, first.get_json()['id'])
        assert accepted['type'] == accepted['author'] == 'user' and accepted['text'] == 'continue'
        assert not accepted['metadata'].get('vibey_source_turn_id')
    (sid, retry_tid, text, native), = starts
    assert sid == SID and retry_tid != turn['id'] and native == f'native-{SID}'
    if case in ('live', 'assistant', 'result'):
        assert text == 'continue'
        return
    reason = 'signal 15' if case == 'crash' else 'exit code 1'
    assert text.startswith('Your previous Turn failed at ')
    assert f': the Claude Code process ended ({reason}). Retry was requested at ' in text


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['slow', 'slow_read', 'landed', 'read_fault', 'canceled'])
async def test_resume_proof_is_bounded_without_canceling_the_session_bind(episode, monkeypatch, caplog, mode):
    import logging
    import time
    from contextlib import asynccontextmanager
    from modules.agents import claude_agent

    assert claude_agent.CLAUDE_RESUME_PROOF_TIMEOUT_SECONDS == 3.0
    engine, _ = episode
    _workbench_session(SID, project='proj_stop')
    agent = _build_agent([])
    client = SimpleNamespace(_vibe_native_session_id='bound', _vibe_agent_session_id=SID,
                             _vibe_claude_resumable=True, _transport=SimpleNamespace(_process=SimpleNamespace(returncode=1)))
    request = SimpleNamespace(context=_context(), subagent_name=None)
    entered, release = asyncio.Event(), asyncio.Event()

    async def bind():
        entered.set()
        await release.wait()
        with engine.begin() as conn:
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == SID).values(
                agent_backend='claude', native_session_id='bound'))

    task = asyncio.create_task(bind())
    agent.controller._pending_session_binds = {SID: task}
    agent.controller.flush_session_bind = Controller.flush_session_bind.__get__(agent.controller)
    seen_delays: list[float | None] = []
    trip_clock = asyncio.Event()
    if mode == 'slow':
        @asynccontextmanager
        async def controllable_timeout(delay):
            seen_delays.append(delay)
            current = asyncio.current_task()
            assert current is not None
            fired = False

            async def _watch():
                nonlocal fired
                await trip_clock.wait()
                fired = True
                current.cancel()

            watcher = asyncio.create_task(_watch())
            try:
                yield
            except asyncio.CancelledError as exc:
                if fired:
                    raise TimeoutError from exc
                raise
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)

        monkeypatch.setattr(claude_agent.async_timeouts, 'timeout', controllable_timeout)
    try:
        await entered.wait()
        if mode == 'read_fault':
            monkeypatch.setattr('storage.db.get_cached_sqlite_engine', lambda **kwargs: 1 / 0)
        elif mode == 'slow_read':
            from storage import db as storage_db

            real_get_engine = storage_db.get_cached_sqlite_engine

            def delayed_engine(**kwargs):
                time.sleep(1.0)
                return real_get_engine(**kwargs)

            monkeypatch.setattr(storage_db, 'get_cached_sqlite_engine', delayed_engine)
        caplog.set_level(logging.INFO, logger='modules.agents.claude_agent')
        proof = asyncio.create_task(agent._prove_claude_resume(request, client))
        await asyncio.sleep(0)
        if mode in ('landed', 'slow_read', 'read_fault'):
            release.set()
        if mode == 'slow':
            await asyncio.sleep(0)
            trip_clock.set()
        if mode == 'canceled':
            proof.cancel()
            with pytest.raises(asyncio.CancelledError):
                await proof
        else:
            result = await asyncio.wait_for(proof, 2.5)
            assert bool(result) == (mode in ('landed', 'slow_read'))
            assert bool(getattr(client, '_vibe_claude_resumable', False)) == (mode in ('landed', 'slow_read'))
            if mode == 'slow':
                assert seen_delays == [claude_agent.CLAUDE_RESUME_PROOF_TIMEOUT_SECONDS]
                info_msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO and 'timed out' in r.getMessage()]
                assert len(info_msgs) == 1
                assert SID not in info_msgs[0] and 'bound' not in info_msgs[0] and '/' not in info_msgs[0]
    finally:
        release.set()
        await task
    with engine.connect() as conn:
        assert conn.scalar(select(agent_sessions.c.native_session_id).where(agent_sessions.c.id == SID)) == 'bound'


@pytest.mark.parametrize('code', [None, 143])
def test_caught_term_requires_the_marked_client_even_with_key_fallback(code):
    handler = object.__new__(SessionHandler)
    handler.claude_intentional_teardowns = {}
    client = SimpleNamespace()
    handler._mark_claude_teardown_intentional('key', client)
    error = RuntimeError('Cannot write to terminated process (exit code: 143)')
    assert handler._is_intentional_teardown_signal('key', error, code, client)
    assert not handler._is_intentional_teardown_signal('key', error, code, SimpleNamespace())
