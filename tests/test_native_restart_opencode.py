"""MESSAGE-DELIVERY-030/328/353: a poll is not itself permission to write again."""

import asyncio
import json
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
    'cut', 'ready', 'claimed', 'other_user', 'answered', 'other_parent', 'busy', 'unknown', 'returned',
    'wire_mismatch', 'stale', 'wrong_session', 'another_directory', 'legacy', 'fork', 'tail', 'read_failed',
    'orphan', 'other_tree', 'cold', 'cold_stop', 'cold_timeout', 'cold_shutdown',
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
    # A dead server can leave Bash alive; live reattachment tests cannot
    # distinguish a managed tree stop from a crash or a different command.
    monkeypatch.setattr(servers, 'generation_records_dir', lambda: tmp_path)
    receipt = dict(generation_id=generation, stopped=True)
    if case != 'orphan':
        receipt['stopped_attempts'] = ['atm_' + 'b' * 32 if case == 'other_tree' else wire]
    if case != 'unknown':
        (tmp_path / (generation + '.stopped')).write_text(json.dumps(receipt))
    h = _build_restore_harness({sid: poll}, server, monkeypatch, session_turns=cut.manager)
    h.agent._restoring_directories = {}
    server.ensure_directory_ready = AsyncMock()
    h.agent.controller.restore_polls_on_ready_transports = lambda: h.agent.restore_active_polls({'avibe'})
    cut.manager._transport_can_deliver = lambda _: True
    cut.manager._active_identity = lambda *_: None
    cut.manager._report_interrupted_turn = AsyncMock(return_value=True)
    if case in ('ready', 'claimed'):
        # Restart again in the gap between rotation and dispatch. Only the
        # vacant receipt is safe, and this gap doesn't cost a second cut.
        from core.restart_resume import resume_dispatch
        from storage.opencode_owner import poll_owner
        with cut.engine.connect() as conn:
            before = deliveries.get_turn(conn, cut.turn_id)
        assert cut.manager._rotate_for_rerun(cut.turn_id, attempt, before['version'], poll_owner(poll.to_dict()))
        with cut.engine.connect() as conn:
            rotated = deliveries.get_turn(conn, cut.turn_id)
            receipt = resume_dispatch(conn, rotated)
        assert not rotated['native_turn_id'] and receipt['phase'] == 'ready'
        if case == 'claimed':
            assert cut.manager._claim_managed_resume(cut.turn_id, receipt)
    async def restore():
        # The old fixture always answered immediately. A cold replacement
        # must neither fail the Turn nor hold startup or miss a later Stop.
        opened = asyncio.Event()
        release = asyncio.Event()

        async def prepare(directory):
            opened.set()
            await release.wait()
            if case == 'cold_timeout':
                raise TimeoutError

        if case.startswith('cold'):
            server.ensure_directory_ready.side_effect = prepare
            server.get_session.side_effect = lambda *a, **kw: (server.get_session.return_value if release.is_set() else None)
        await asyncio.wait_for(h.agent.restore_active_polls({'avibe'}), 1)
        if case.startswith('cold'):
            cut.manager._report_interrupted_turn.assert_not_awaited()
            await asyncio.wait_for(opened.wait(), 1)
            assert not h.agent._session_manager.get_session_lock(cut.session_id).locked()
            await asyncio.wait_for(h.agent.restore_active_polls({'avibe'}), 1)
            assert not cut.starts and h.sessions.get_active_poll(sid)
            if case == 'cold_stop':
                from core.session_turns import _EarlyStop
                cut.manager._early_stops[cut.turn_id] = _EarlyStop(cut.turn_id, attempt, None)
            if case == 'cold_shutdown':
                h.agent.controller.shutdown_requested = True
            release.set()
        await asyncio.wait_for(asyncio.gather(*h.agent._lifecycle_tasks), 2)
        if case.startswith('cold'):
            server.ensure_directory_ready.assert_awaited_once_with(str(tmp_path))

    asyncio.run(restore())
    if case == 'cold_shutdown':
        assert not cut.starts and h.sessions.get_active_poll(sid)
        cut.manager._report_interrupted_turn.assert_not_awaited()
    elif case in ('cut', 'ready', 'cold'):
        assert len(cut.starts) == 1
        target, text = cut.starts[0]
        assert target == cut.session_id and cut.contexts[0].platform_specific['turn_token'] == cut.turn_id
        assert text.startswith('[Harness: Avibe stopped') and 'may have taken effect' in text
        assert 'original' not in text and 'ledger' not in text
        cut.manager._report_interrupted_turn.assert_not_awaited()
        with cut.engine.connect() as conn:
            after = deliveries.get_turn(conn, cut.turn_id)
            assert deliveries.restart_receipt(after)['restart_streak'] == 1
    else:
        assert not cut.starts
        cut.manager._report_interrupted_turn.assert_awaited_once()


@pytest.mark.parametrize('case', ['stopped', 'survived', 'unreadable', 'other_generation', 'other_attempt'])
def test_stop_records_only_the_marked_command_it_saw_exit(tmp_path, monkeypatch, case):
    # Poll recovery reads a receipt; it cannot test whether the ordinary
    # stop accidentally certified a detached command it didn't actually end.
    from modules.agents.opencode import server as servers

    gen = 'ocg_1234567890abcdef'
    attempt = 'atm_' + '3' * 32
    exited = False

    def environ():
        if case == 'unreadable':
            raise servers.psutil.AccessDenied()
        return dict(AVIBE_OPENCODE_GENERATION_ID='ocg_abcdef1234567890' if case == 'other_generation' else gen,
                    AVIBE_OPENCODE_ATTEMPT='atm_' + '4' * 32 if case == 'other_attempt' else attempt)

    def stop(pid):
        nonlocal exited
        exited = case != 'survived'
        return True  # A server stop can succeed without touching the caller's group.

    child = SimpleNamespace(environ=environ, is_running=lambda: not exited, status=lambda: 'running')
    root = SimpleNamespace(children=lambda recursive: [child])
    monkeypatch.setattr(servers, 'generation_records_dir', lambda: tmp_path)
    monkeypatch.setattr(servers, '_record_process_state', lambda *a, **kw: 'live')
    monkeypatch.setattr(servers, 'psutil', SimpleNamespace(Process=lambda pid: root, Error=servers.psutil.Error,
        AccessDenied=servers.psutil.AccessDenied, STATUS_ZOMBIE=servers.psutil.STATUS_ZOMBIE))
    monkeypatch.setattr(servers, 'terminate_pid_tree_sync', stop)
    assert servers.stop_recorded_server_sync(tmp_path / (gen + '.json'), dict(
        generation_id=gen, pid=12345, active_run_sessions=['oc_only'],
    )) == servers.StopOutcome.STOPPED
    assert servers.recorded_generation_process_state(gen) == 'gone'
    assert servers.recorded_attempt_stopped(gen, attempt) == (case == 'stopped')


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [
    'shell', 'helper', 'old', 'multiple', 'other_input', 'empty', 'reused', 'survivor', 'new_call',
    'pending', 'late', 'duplicate', 'denied', 'resumed', 'changed', 'moved', 'async_stop', 'other_group',
])
async def test_managed_stop_uses_the_observed_apple_shell_only(tmp_path, monkeypatch, case):
    # The ordinary stop tests can read the child's environment. Apple shells
    # hide it. A service can still own other helpers, even with one active poll.
    from modules.agents.opencode import server as servers
    from modules.agents.opencode.poll_loop import OpenCodePollLoop
    from modules.agents.opencode.restart_resume import interrupted_prompt

    sid, gen, attempt = 'oc_one', 'ocg_1234567890abcdef', 'atm_' + '1' * 32
    monkeypatch.setattr(servers, 'generation_records_dir', lambda: tmp_path)
    monkeypatch.setattr(servers, 'sys', SimpleNamespace(platform='darwin'), raising=False)
    monkeypatch.setattr(servers, '_record_process_state', lambda *a, **kw: 'live')
    command = 'echo synthetic >> mark; sleep 70; echo finished'
    exited = False
    token = '95.0' if case == 'old' else '100.5'
    scans = 0

    def argv():
        if case == 'denied':
            raise servers.psutil.Error()
        return ['/bin/zsh', '-c', 'other' if case == 'helper' else command]

    child = SimpleNamespace(pid=43, ppid=lambda: 42, environ=lambda: {}, is_running=lambda: not exited,
        exe=lambda: '/bin/zsh', status=lambda: 'running', create_time=lambda: float(token), cmdline=argv)
    tree = [] if case == 'empty' else [child]
    if case == 'duplicate':
        tree.append(SimpleNamespace(**(vars(child) | {'pid': 44})))

    def children(recursive=False):
        nonlocal scans
        if not recursive:
            scans += 1
            if case == 'late' and scans == 1:
                return []
        return tree

    root = SimpleNamespace(children=children)
    monkeypatch.setattr(servers, 'psutil', SimpleNamespace(Process=lambda pid: root, Error=servers.psutil.Error,
        STATUS_ZOMBIE=servers.psutil.STATUS_ZOMBIE))
    monkeypatch.setattr(servers, 'os', SimpleNamespace(getpgid=lambda pid: 42 if case == 'other_group' else pid,
                                                      name='posix', path=servers.os.path))
    monkeypatch.setattr(servers.runtime, 'process_start_token', lambda pid: token)
    native = servers.OpenCodeGeneration(generation_id=gen, pid=42, port=12345, spec_digest='test',
        process_created_at=1, binary_version='1.19.6', active_run_sessions=[sid, 'other'] if case == 'multiple' else [sid])
    native.write_record()
    wire = 'atm_' + '2' * 32 if case == 'other_input' else attempt
    uid = 'msg_' + wire[4:]
    tool = dict(id='part', type='tool', tool='bash', callID='call_1', state=dict(
        status='running', input=dict(command=command), time=dict(start=100000)))
    messages = [
        dict(info=dict(id=uid, role='user', sessionID=sid), parts=[dict(type='text', id='prt_' + wire[4:])]),
        dict(info=dict(id='assistant', role='assistant', sessionID=sid, parentID=uid, time=dict(created=99000)), parts=[tool]),
    ]
    poll = _make_poll(opencode_session_id=sid, base_session_id='base', working_path=str(tmp_path),
                      generation_id=gen, attempt_id=attempt, logical_turn_id='turn')
    if case == 'resumed':
        poll.processing_indicator.update(delivery_start_attempt_id='atm_' + '9' * 32, opencode_attempt=attempt)
    # Pending and running can have the same checkpoint. Also exercise a shell
    # invisible on the first running poll, without rewriting the same evidence.
    from modules.agents.opencode import poll_loop
    monkeypatch.setattr(poll_loop, '_POLL_INTERVAL_SECONDS', 0)

    async def history(*args):
        if native.list_messages.await_count == 4:
            raise asyncio.CancelledError
        tool['state']['status'] = 'pending' if case == 'pending' and native.list_messages.await_count == 1 else 'running'
        return messages

    native.list_messages = AsyncMock(side_effect=history)
    native.refuse_pending_permissions = None
    writer = AsyncMock()
    controller = SimpleNamespace(session_turns=SimpleNamespace(record_turn_resume_checkpoint=writer))
    loop = OpenCodePollLoop(SimpleNamespace(controller=controller))
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(loop._poll_until_terminal(request=SimpleNamespace(context=SimpleNamespace()),
            server=native, session_id=sid, working_path=str(tmp_path), baseline_message_ids=set(),
            seen_tool_calls={'call_1'}, emitted_assistant_messages=set(), resume_poll_info=poll), 3)
    writer.assert_awaited_once()
    if case in ('shell', 'pending', 'late'):
        assert scans == (2 if case == 'late' else 1)
    if case == 'reused':
        token = '110.0'

    def stop(pid):
        nonlocal exited
        assert pid == 42
        exited = case != 'survivor'
        return True

    monkeypatch.setattr(servers, 'terminate_pid_tree_sync', stop)
    payload = native.record_path.read_text()
    assert 'synthetic' not in payload
    if case == 'async_stop':
        native.process_alive = lambda: True
        await servers.stop_generation(native)
    else:
        assert servers.stop_recorded_server_sync(native.record_path, json.loads(payload)) == servers.StopOutcome.STOPPED
    eligible = case in ('shell', 'pending', 'late', 'resumed', 'async_stop')
    assert servers.recorded_attempt_stopped(gen, attempt) == (eligible or case in ('new_call', 'changed', 'moved'))
    if case == 'new_call':
        tool['callID'] = 'call_2'
    if case == 'changed':
        tool['state']['input']['command'] = 'different'
    if case == 'moved':
        messages[-1]['info']['id'] = 'different'
    replacement = SimpleNamespace(protocol='v1', binary_version='1.19.6', generation_id='ocg_2222222222222222',
        get_session=AsyncMock(return_value={'id': sid, 'directory': str(tmp_path)}),
        list_messages=AsyncMock(return_value=messages), get_session_status=AsyncMock(return_value=None))
    assert await interrupted_prompt(replacement, sid, str(tmp_path), gen, attempt) == eligible


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['continue', 'descending_ids', 'changed', 'stop', 'unreadable', 'shutdown_error', 'shutdown_no_emit'])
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
    if case == 'descending_ids':
        # A first prompt cannot expose the legacy clock check mistaking a
        # smaller, later attempt ID for wrapped history and refusing to resume.
        history = server.list_messages.return_value
        earlier = 'msg_' + 'e' * 32
        history[0]['info']['time'] = {'created': 1_800_000_002_000}
        history[:0] = [
            dict(info=dict(role='user', id=earlier, sessionID=session, time={'created': 1_800_000_000_000}),
                 parts=[dict(type='text', id='prt_' + 'e' * 32)]),
            dict(info=dict(role='assistant', id='msg_done', parentID=earlier, sessionID=session, finish='stop'),
                 parts=[dict(type='text', text='done')]),
        ]
    if case == 'unreadable':
        server.list_messages.side_effect = OSError
    server.get_session_status = AsyncMock(return_value=None)
    server.prompt_async = AsyncMock()
    monkeypatch.setattr(servers, 'generation_records_dir', lambda: tmp_path)
    (tmp_path / (previous + '.stopped')).write_text(json.dumps(dict(
        generation_id=previous, stopped=True, stopped_attempts=[attempt],
    )))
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
    if case.startswith('shutdown_'):
        # A teardown error can beat task cancellation. The suppressed error
        # mustn't remove the only startup owner of an accepted Turn.
        async def teardown(*args, **kwargs):
            agent.controller.shutdown_requested = True
            if case == 'shutdown_error':
                raise OSError('transport closed')
            return None, False
        agent.controller.session_turns.preserve_native_cut = lambda tid: tid == 'turn'
        agent._poll_loop.run_prompt_poll.side_effect = teardown
    await agent.handle_message(request)
    agent._session_manager.get_or_create_session_id.assert_not_awaited()
    if case in ('continue', 'descending_ids') or case.startswith('shutdown_'):
        assert bool(agent.sessions.get_active_poll(session)) == case.startswith('shutdown_')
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
