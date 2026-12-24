"""An active Workbench End can free a runtime without retiring its quota wait."""

import asyncio
import threading
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import event

from core.services import running_agents
from core.services.running_agents import end_running_agent
from core.session_turns import DeliveryRequest, Turn
from storage import message_deliveries as store, quota_continuations as quota
from storage.models import agent_sessions
from tests.backend_failure_retry_helpers import seed_failed_notice
from tests.test_quota_continuation import SID, _claim, _evidence, _observe
from tests.test_session_delivery_fsm import _context, _fsm_schema_template, _seed_session, managers  # noqa: F401


BACKENDS = ['codex', 'antigravity', 'claude', 'opencode']
NAMESPACED = ['claude', 'codex', 'antigravity']
ANCHOR = 'project:one'
SUB = f'{ANCHOR}:review:worker'


def _waiting(gate, backend, anchor=SID):
    engine = gate._sqlite_engine()
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == SID).values(
            agent_backend=backend, session_anchor=anchor, title='Original Session'))
        seed_failed_notice(conn, session_id=SID, backend=backend, evidence=_evidence(backend=backend))
        wait = quota.pending(conn, SID)
        assert wait and wait['state'] == 'queued'
    gate.controller.session_turns = gate
    return wait


async def _active(gate, backend, *, context=None, runtime_key='key', route=None):
    with gate._sqlite_engine().begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == SID).values(agent_backend=backend))
    context = context or _context()
    context.platform_specific['agent_session_target']['agent_backend'] = backend
    gate.controller.session_turns = gate
    gate.controller.resolve_agent_for_context = lambda ctx: backend
    gate.controller.agent_service.handle_stop = AsyncMock(return_value=True)
    end = AsyncMock(return_value={'process_killed': True})
    gate.controller.agent_service.agents[backend] = SimpleNamespace(end_session=end)
    request = DeliveryRequest(session_id=SID, priority='p3', content='another input',
                              admission_context={'message_handler_route': route} if route else None)
    turn = (await gate.deliver(request, context=context)).turn_id
    assert turn
    context.platform_specific.update(turn_token=turn, agent_runtime_turn_token='runtime')
    gate._active_identity = lambda *args: (turn, 'native')
    await gate.schedule_native_start(context, backend=backend, runtime_key=runtime_key, runtime_turn_id='runtime')
    with gate._sqlite_engine().connect() as conn:
        owner = store.active_turn(conn, SID)
        assert (owner['id'], owner['state'], owner['backend']) == (turn, 'active', backend)
    return end


@pytest.mark.parametrize('backend', BACKENDS)
@pytest.mark.parametrize('fault', ['lookup', 'retire', 'locked', 'cancel'])
async def test_active_end_never_hides_an_unretired_wait(managers, monkeypatch, backend, fault):
    gate, _, engine, other, _ = managers
    wait = _waiting(gate, backend)
    if fault == 'locked':
        observed = _observe(gate)
        assert observed.delivery_id == wait['id']
    end = await _active(gate, backend)
    reads = []

    def fail_read(conn, cursor, sql, args, *rest):
        if sql.startswith('SELECT') and f'quota:{SID}' in args:
            reads.append(sql)
            raise RuntimeError('private wait error')

    async def press():
        return await end_running_agent(gate.controller, backend=backend, state='active', session_id=SID,
                                       base_session_id=SID)

    with monkeypatch.context() as patch, other.connect() as lock:
        if fault == 'lookup':
            event.listen(engine, 'before_cursor_execute', fail_read)
        elif fault == 'retire':
            with engine.begin() as conn:
                conn.exec_driver_sql("CREATE TRIGGER refuse AFTER UPDATE ON message_deliveries "
                                     "WHEN NEW.state='retired' BEGIN SELECT RAISE(ABORT, 'retire'); END")
        elif fault == 'locked':
            lock.exec_driver_sql('BEGIN IMMEDIATE')
            event.listen(engine, 'checkout', lambda db, *_: db.execute('PRAGMA busy_timeout=10'))
        else:
            patch.setattr(gate, 'cancel', AsyncMock(side_effect=RuntimeError('cancel failed')))
        result = await press()
        if fault == 'locked':
            note = gate._early_stops[gate._early_stop_waits[wait['id']]]
            assert gate._stop_fences_wait(wait)
    if fault == 'lookup':
        event.remove(engine, 'before_cursor_execute', fail_read)
        assert reads
    if fault == 'retire':
        with engine.begin() as conn:
            conn.exec_driver_sql('DROP TRIGGER refuse')
    with engine.connect() as conn:
        assert store.get_delivery(conn, wait['id']) == wait
    if backend in ('codex', 'antigravity'):
        end.assert_awaited_once_with(SID)
        assert result['process_killed'] is True
    if fault == 'locked':
        # The writer is free but the recorder has not yet had a chance to run.
        assert not _claim(gate, observed)
        await asyncio.wait_for(note.task, 3)
        assert result['ok'] and _state(engine, wait) == 'retired'
        return
    assert not result['ok'] and result['error'] == 'stop_failed' and 'action' not in result
    if fault == 'cancel':
        gate.controller.agent_service.handle_stop.assert_not_awaited()
    else:
        assert result['detail']['reason'] == 'quota_wait_not_canceled'
    assert (await press())['ok']
    with engine.connect() as conn:
        assert store.get_delivery(conn, wait['id'])['state'] == 'retired'


@pytest.mark.parametrize('backend', ['codex', 'antigravity'])
@pytest.mark.parametrize('unreadable', [False, True])
async def test_failed_stop_allows_stale_teardown_only_with_known_absence(managers, monkeypatch, backend, unreadable):
    gate, _, engine, _, _ = managers
    end = await _active(gate, backend)
    monkeypatch.setattr(gate, 'cancel', AsyncMock(side_effect=RuntimeError('stale')))
    caller = threading.get_ident()
    readers = []

    @event.listens_for(engine, 'before_cursor_execute')
    def check(conn, cursor, sql, args, *rest):
        if sql.startswith('SELECT') and f'quota:{SID}' in args:
            readers.append(threading.get_ident())
            if unreadable:
                raise RuntimeError('private wait error')

    result = await end_running_agent(gate.controller, backend=backend, state='active', session_id=SID,
                                     base_session_id=SID)
    end.assert_awaited_once_with(SID)
    assert result['process_killed'] is True
    if unreadable:
        assert not result['ok'] and result['error'] == 'stop_failed'
    else:
        assert result['ok'] and result['action'] == 'ended'
    # Pin the wait in the same snapshot as the Turn before yielding. The
    # independent verification after End must still run off the loop.
    assert len(readers) == 2 and readers[0] == caller and readers[1] != caller


@pytest.mark.parametrize('backend', ['codex', 'antigravity'])
@pytest.mark.parametrize('missing', ['turn', 'session_id', 'manager'])
async def test_stale_active_row_still_clears(managers, backend, missing):
    gate, _, _, _, _ = managers
    controller = gate.controller
    controller.session_turns = None if missing == 'manager' else gate
    controller.command_handler = None
    end = AsyncMock(return_value={})
    controller.agent_service.agents[backend] = SimpleNamespace(end_session=end)
    result = await end_running_agent(controller, backend=backend, state='active', base_session_id=SID,
                                     session_id=None if missing == 'session_id' else SID)
    end.assert_awaited_once_with(SID)
    assert result == {'ok': True, 'action': 'ended', 'backend': backend}


def _row(gate, backend, base, monkeypatch, *, native_owner=SID, request=None):
    """Expose a live adapter registry entry, not a pre-enriched button payload."""
    controller = gate.controller
    key = f'{base}:/tmp'
    agent = controller.agent_service.agents.setdefault(backend, SimpleNamespace(end_session=AsyncMock(return_value={})))
    if backend == 'claude':
        controller.claude_sessions = {key: SimpleNamespace(_vibe_agent_session_id=SID)}
        controller.claude_active_sessions = {key}
        rows = running_agents._collect_claude(controller, 1, {}, set())
    elif backend == 'codex':
        agent._session_mgr = SimpleNamespace(all_base_sessions=lambda: [base], get_cwd=lambda _: '/tmp',
                                             get_agent_session_id=lambda b: SID if b == base else None)
        agent._turn_registry = SimpleNamespace(get_active_turn=lambda b: b == base)
        agent.transport_for_session = lambda _: None
        rows = running_agents._collect_codex(controller)
    elif backend == 'antigravity':
        agent._sessions = {key: SimpleNamespace(
            base_session_id=base, agent_session_id=native_owner, workdir='/tmp', client=SimpleNamespace(is_alive=True, pid=None),
            active_turn=SimpleNamespace(settled=False, request=request), retired=False, native_session_id=None, current_model=None,
            turn_started_at=0, last_activity=0)}
        rows = running_agents._collect_antigravity(controller, 1)
    else:
        agent._active_requests = {base: SimpleNamespace(done=lambda: False, cancel=Mock())}
        rows = running_agents._collect_opencode(controller)
    monkeypatch.setattr('storage.db.get_cached_sqlite_engine', gate._sqlite_engine)
    running_agents._enrich_from_db(rows)
    row, = rows
    assert row['state'] == 'active' and row['base_session_id'] == base
    return row


async def _press(gate, row, *, omit_session=False):
    return await end_running_agent(gate.controller, state=row['state'], backend=row['backend'],
                                   base_session_id=row['base_session_id'], composite_key=row['composite_key'],
                                   session_id=None if omit_session else row['session_id'])


def _state(engine, wait):
    with engine.connect() as conn:
        return store.get_delivery(conn, wait['id'])['state']


@pytest.mark.parametrize('backend', NAMESPACED)
@pytest.mark.parametrize('omit_session', [False, True])
async def test_subagent_row_recovers_session_and_stops_its_turn(managers, monkeypatch, backend, omit_session):
    gate, _, engine, _, _ = managers
    wait = _waiting(gate, backend, ANCHOR)
    await _active(gate, backend, route={'base_session_id': SUB})
    row = _row(gate, backend, SUB, monkeypatch)
    result = await _press(gate, row, omit_session=omit_session)
    assert result['ok'] and result['turn_settled'] and _state(engine, wait) == 'retired'
    assert row['session_id'] == SID and row['title'] == 'Original Session'


@pytest.mark.parametrize('omit_session', [False, True])
async def test_first_antigravity_subagent_stop_uses_request_not_native_binding(managers, monkeypatch, omit_session):
    from modules.agents.antigravity.agent import AntigravityAgent
    from modules.agents.base import AgentRequest
    from storage.sessions_service import SQLiteSessionsService

    gate, _, engine, _, _ = managers
    wait = _waiting(gate, 'antigravity', ANCHOR)
    await _active(gate, 'antigravity', route={'base_session_id': SUB})
    context = _context()
    context.platform_specific['agent_session_target'].update(agent_backend='antigravity', session_anchor=ANCHOR)
    request = AgentRequest(context=context, message='hello', user_message='hello', working_path='/tmp',
                           base_session_id=SUB, composite_session_id=f'{SUB}:/tmp', session_key='avibe::project::p1',
                           subagent_name='review:worker')
    # Use the actual adapter bind and SQLite write, without launching a client.
    adapter = object.__new__(AntigravityAgent)
    with closing(SQLiteSessionsService(Path(engine.url.database))) as service:
        def bind(key, backend, anchor, native, **kwargs):
            return service.bind_agent_session(scope_key=key, agent_name=backend, session_anchor=anchor,
                                              native_session_id=native, **kwargs)

        adapter.sessions = SimpleNamespace(bind_agent_session=bind)
        hidden = adapter.bind_agent_session_id(request, 'native-reviewer')
        assert hidden and hidden != SID and service.get_agent_session_by_id(hidden)['session_anchor'] == SUB
    assert request.context.platform_specific['agent_session_id'] == SID
    row = _row(gate, 'antigravity', SUB, monkeypatch, native_owner=hidden, request=request)
    result = await _press(gate, row, omit_session=omit_session)
    assert result['ok'] and _state(engine, wait) == 'retired'
    assert row['session_id'] == SID and row['title'] == 'Original Session'
    runtime = gate.controller.agent_service.agents['antigravity']._sessions[row['composite_key']]
    assert runtime.agent_session_id == hidden


@pytest.mark.parametrize('backend,interrupted', [
    ('claude', True), ('codex', True), ('antigravity', True), ('codex', False), ('antigravity', False),
])
@pytest.mark.parametrize('clicked_wait', [False, True])
async def test_rebound_adapter_stops_only_the_current_session(managers, monkeypatch, backend, interrupted, clicked_wait):
    gate, _, engine, _, _ = managers
    wait = _waiting(gate, backend)
    stale_sid = 'old-session'
    _seed_session(engine, stale_sid)
    if clicked_wait:
        with engine.begin() as conn:
            seed_failed_notice(conn, session_id=stale_sid, backend=backend, evidence=_evidence(backend=backend))
            stale_wait = quota.pending(conn, stale_sid)
            assert stale_wait and stale_wait['state'] == 'queued'
    row = _row(gate, backend, SID, monkeypatch)
    row['session_id'] = stale_sid
    interrupt = gate.controller.command_handler.handle_stop
    interrupt.return_value = interrupted
    result = await _press(gate, row)
    interrupt.assert_awaited_once()
    context = interrupt.await_args.args[0]
    assert context.platform_specific['agent_session_target']['id'] == SID
    assert _state(engine, wait) == 'retired'
    if clicked_wait:
        assert _state(engine, stale_wait) == 'queued'
        assert not result['ok'] and result['error'] == 'stop_failed' and 'action' not in result
    else:
        assert result['ok'] and result['action'] == ('stopped' if interrupted else 'ended')


@pytest.mark.parametrize('unreadable', [False, True])
def test_adapter_row_missing_from_storage_is_unlinked_only_after_a_successful_read(managers, monkeypatch, unreadable):
    gate, _, engine, _, _ = managers
    _row(gate, 'codex', SID, monkeypatch)
    row, = running_agents._collect_codex(gate.controller)
    assert row['session_id'] == SID
    with engine.begin() as conn:
        conn.execute(agent_sessions.delete().where(agent_sessions.c.id == SID))
    if unreadable:
        @event.listens_for(engine, 'before_cursor_execute')
        def fail(conn, cursor, sql, args, *rest):
            if 'FROM agent_sessions' in sql:
                raise RuntimeError('unavailable')
    running_agents._enrich_from_db([row])
    assert row['session_id'] == (SID if unreadable else None)


@pytest.mark.parametrize('backend', BACKENDS)
async def test_successful_interrupt_cannot_mask_an_unreadable_wait_after_stop(managers, monkeypatch, backend):
    gate, _, engine, _, _ = managers
    await _active(gate, backend)
    row = _row(gate, backend, SID, monkeypatch)
    interrupt = gate.controller.command_handler.handle_stop
    reads = []

    def fail_after_stop(conn, cursor, sql, args, *rest):
        if interrupt.await_count and sql.startswith('SELECT') and f'quota:{SID}' in args:
            reads.append(threading.get_ident())
            raise RuntimeError('private wait error')

    event.listen(engine, 'before_cursor_execute', fail_after_stop)
    try:
        result = await _press(gate, row)
    finally:
        event.remove(engine, 'before_cursor_execute', fail_after_stop)
    interrupt.assert_awaited_once()
    assert not result['ok'] and result['error'] == 'stop_failed' and 'action' not in result
    assert reads and threading.get_ident() not in reads and 'private wait error' not in str(result)


@pytest.mark.parametrize('backend,failed_read,with_wait', [
    *((backend, n, True) for n in (1, 2) for backend in BACKENDS),
    pytest.param('codex', 1, False, id='no-wait'),
])
async def test_unknown_durable_owner_still_interrupts_but_never_reports_success(
    managers, monkeypatch, backend, failed_read, with_wait,
):
    gate, _, engine, _, _ = managers
    wait = _waiting(gate, backend) if with_wait else None
    await _active(gate, backend)
    row = _row(gate, backend, SID, monkeypatch)
    assert SID not in gate.in_flight
    observed = []

    def fail_once(conn, cursor, sql, args, *rest):
        if 'FROM session_turns' in sql and SID in args:
            observed.append(sql)
            if len(observed) == failed_read:
                raise RuntimeError('private owner read failure')

    event.listen(engine, 'before_cursor_execute', fail_once)
    try:
        first = await _press(gate, row)
    finally:
        event.remove(engine, 'before_cursor_execute', fail_once)
    assert len(observed) >= failed_read and not first['ok'] and first['error'] == 'stop_failed'
    gate.controller.command_handler.handle_stop.assert_awaited_once()
    if wait is None:
        assert not await gate.can_continue_after_stop(SID)
    else:
        assert _state(engine, wait) == 'queued'
        assert (await _press(gate, row))['ok'] and _state(engine, wait) == 'retired'


@pytest.mark.parametrize('state', ['idle', None], ids=['disconnect', 'close-after'])
async def test_owner_read_failure_does_not_block_idle_teardown(managers, monkeypatch, state):
    gate, _, engine, _, _ = managers
    wait = _waiting(gate, 'codex')
    _row(gate, 'codex', SID, monkeypatch)
    adapter = gate.controller.agent_service.agents['codex']
    adapter._turn_registry.get_active_turn = lambda base: None
    monkeypatch.setattr(store, 'active_turn', Mock(side_effect=RuntimeError('owner unavailable')))
    result = await end_running_agent(gate.controller, backend='codex', state=state, session_id=SID, base_session_id=SID)
    store.active_turn.assert_called_once()
    assert result['ok'] and result['action'] == 'ended'
    adapter.end_session.assert_awaited_once_with(SID)
    gate.controller.command_handler.handle_stop.assert_not_awaited()
    assert _state(engine, wait) == 'queued'


async def test_active_adapter_after_cut_interrupts_before_the_writer_is_free(managers, monkeypatch):
    gate, _, engine, other, _ = managers
    wait = _waiting(gate, 'codex')
    row = _row(gate, 'codex', SID, monkeypatch)
    with engine.connect() as conn:
        assert store.active_turn(conn, SID) is None
    interrupted = asyncio.Event()

    async def interrupt(ctx):
        interrupted.set()
        return True

    gate.controller.command_handler.handle_stop.side_effect = interrupt
    with other.connect() as writer:
        writer.exec_driver_sql('BEGIN IMMEDIATE')
        press = asyncio.create_task(_press(gate, row))
        try:
            await asyncio.wait_for(interrupted.wait(), 2)
            assert _state(engine, wait) == 'queued'
        finally:
            writer.rollback()
            result = await asyncio.wait_for(press, 3)
    assert result['ok'] and _state(engine, wait) == 'retired'


@pytest.mark.parametrize('backend', BACKENDS)
@pytest.mark.parametrize('fault', [False, True])
async def test_active_adapter_after_cut_retires_only_the_wait(managers, monkeypatch, backend, fault):
    gate, _, engine, _, _ = managers
    wait = _waiting(gate, backend)
    row = _row(gate, backend, SID, monkeypatch)
    assert row['session_id'] == SID
    with engine.connect() as conn:
        assert store.active_turn(conn, SID) is None
    if fault:
        with engine.begin() as conn:
            conn.exec_driver_sql("CREATE TRIGGER refuse BEFORE UPDATE ON message_deliveries "
                                 "WHEN NEW.state='retired' BEGIN SELECT RAISE(ABORT, 'retire'); END")
        first = await _press(gate, row)
        assert not first['ok'] and first['error'] == 'stop_failed' and 'action' not in first
        assert _state(engine, wait) == 'queued'
        with engine.begin() as conn:
            conn.exec_driver_sql('DROP TRIGGER refuse')
    result = await _press(gate, row)
    assert result['ok'] and _state(engine, wait) == 'retired'
    gate.controller.command_handler.handle_stop.assert_awaited()


@pytest.mark.parametrize('backend', NAMESPACED)
@pytest.mark.parametrize('turn_base, other_base', [(ANCHOR, SUB), (SUB, ANCHOR)])
@pytest.mark.parametrize('live', [False, True])
async def test_neighbor_cannot_stop_main_or_subagent_turn(managers, monkeypatch, backend, turn_base, other_base, live):
    gate, _, engine, _, _ = managers
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == SID).values(session_anchor=ANCHOR))
    context = _context()
    context.platform_specific['agent_session_target']['session_anchor'] = ANCHOR
    context.platform_specific['backend_base_session_id'] = turn_base
    await _active(gate, backend, context=context, runtime_key='key' if live else f'{turn_base}:/tmp')
    with engine.connect() as conn:
        owner = store.active_turn(conn, SID)
    if live:
        gate.in_flight[SID] = Turn(task=asyncio.get_running_loop().create_future(), context=context,
                                   logical_turn_id=owner['id'])
    cancel = AsyncMock(wraps=gate.cancel)
    monkeypatch.setattr(gate, 'cancel', cancel)
    other = _row(gate, backend, other_base, monkeypatch)
    other['session_id'] = SID  # Even a client that knows the Session must not cancel the other base.
    assert (await _press(gate, other))['ok']
    cancel.assert_not_awaited()
    with engine.connect() as conn:
        assert store.active_turn(conn, SID) == owner
    own = _row(gate, backend, turn_base, monkeypatch)
    assert (await _press(gate, own))['ok']
    pin = cancel.await_args.kwargs['_pinned']
    cancel.assert_awaited_once_with(SID, person_stop=True, _pinned=pin)
    assert pin.matches(owner)


async def test_message_handler_subagent_runtime_to_stop(managers, monkeypatch):
    from core.handlers.command_handlers import CommandHandlers
    from core.handlers.message_handler import MessageHandler
    from tests.test_message_handler_typing import _StubController, _StubSessionHandler

    gate, _, engine, _, _ = managers
    wait = _waiting(gate, 'claude', 'base-session')
    controller = _StubController(platform='avibe', ack_mode='reaction', typing_result=True)
    controller.session_handler = _StubSessionHandler()
    handler = MessageHandler(controller)
    handler.set_session_handler(controller.session_handler)
    context = _context()
    context.message_id = 'subagent-message'
    target = dict(session_anchor='base-session', agent_name='reviewer-agent', agent_backend='claude',
                  agent_variant='reviewer')
    context.platform_specific.update(
        agent_session_target=dict(target, id=SID),
        agent_run_target=dict(target, platform='avibe', settings_key=SID, session_key=f'avibe::{SID}', workdir='/tmp',
                              source='human', scope_id='avibe::project::proj', scope_type='project', agent_session_id=SID),
    )
    gate.controller.resolve_agent_for_context = lambda ctx: 'claude'
    admission = await gate.deliver(DeliveryRequest(session_id=SID, priority='p3', content='hello'), context=_context())
    assert admission.turn_id
    context.platform_specific.update(turn_token=admission.turn_id, agent_runtime_turn_token='runtime')
    gate.in_flight[SID] = Turn(task=asyncio.get_running_loop().create_future(), context=context,
                               logical_turn_id=admission.turn_id)
    await handler.handle_user_message(context, 'hello')
    (backend, request), = controller.agent_service.requests
    assert request.base_session_id == 'base-session:reviewer'
    gate._active_identity = lambda *args: (admission.turn_id, 'native')
    await gate.schedule_native_start(context, backend=backend, runtime_key=request.composite_session_id,
                                     runtime_turn_id='runtime')
    gate.controller.command_handler = CommandHandlers(controller)
    row = _row(gate, backend, request.base_session_id, monkeypatch)
    result = await _press(gate, row)
    assert result['ok'] and result['turn_settled'] and _state(engine, wait) == 'retired'
    (stopped_backend, stopped), = controller.agent_service.stop_requests
    assert (stopped_backend, stopped.base_session_id) == (backend, request.base_session_id)


def _queue_task(engine):
    from tests.test_session_delivery_fsm import _insert_queued_delivery_with_run

    _insert_queued_delivery_with_run(engine, delivery_id='next-task', text='Daily report', now=store.turn_now_iso(),
                                     run_id='daily', run_status='running', trigger='scheduled')


def _start_task(engine, backend, base):
    tid = store.new_turn_id()
    with engine.begin() as conn:
        row = store.claimable_fifo_head(conn, SID)
        assert row['id'] == 'next-task'
        store.claim_start_batch(conn, turn_id=tid, session_id=SID, backend=backend, deliveries=[row], dispatch_text='Daily report')
        assert store.bind_native_start(conn, tid, expected_version=store.get_turn(conn, tid)['version'],
                                       runtime_key=f'{base}:/tmp', runtime_turn_id='new', native_turn_id='new')
        assert store.materialize_start_acceptance(conn, turn_id=tid, evidence={})
    return tid


@pytest.mark.parametrize('backend', BACKENDS)
@pytest.mark.parametrize('base', [ANCHOR, SUB])
@pytest.mark.parametrize('cut', [False, True])
async def test_graph_stop_leaves_released_task_and_its_own_wait_alone(managers, monkeypatch, backend, base, cut):
    gate, _, engine, _, _ = managers
    original = _waiting(gate, backend, base)
    row = _row(gate, backend, base, monkeypatch)
    _queue_task(engine)
    assert row['session_id'] == SID
    adapter = gate.controller.agent_service.agents[backend]
    reap = AsyncMock(return_value=1)
    monkeypatch.setattr(running_agents, '_claude_pid_for', lambda *args: 12345)
    monkeypatch.setattr('modules.agents.claude_process_reaper._reap_pid_set', reap)
    abort = AsyncMock()
    if backend == 'opencode':
        adapter._session_manager = SimpleNamespace(get_request_session=lambda _: ('shared', 'cwd'))
        adapter._bound_generation = lambda _: SimpleNamespace(abort_session=abort)
    stop = running_agents._stop_active_agent
    started = []

    async def release(*args, **kwargs):
        result = await stop(*args, **kwargs)
        assert _state(engine, original) == 'retired'
        tid = _start_task(engine, backend, base)
        started.append(tid)
        if cut:
            with engine.begin() as conn:
                assert store.terminalize_turn(conn, tid, outcome='failed', settled_by='result',
                                              evidence_kind='terminal_result', evidence=_evidence(backend=backend))['quota_owner']
        return result

    monkeypatch.setattr(running_agents, '_stop_active_agent', release)
    result = await _press(gate, row)
    assert result['ok'], result
    gate.controller.command_handler.handle_stop.assert_awaited_once()
    if not cut:
        adapter.end_session.assert_not_awaited()
        reap.assert_not_awaited()
        abort.assert_not_awaited()
        assert result['action'] == 'ended'
        if backend == 'opencode':
            adapter._active_requests[base].cancel.assert_not_called()
    with engine.connect() as conn:
        if cut:
            assert quota.latest_cut_turn_id(quota.pending(conn, SID)) == started[0]
        else:
            assert store.active_turn(conn, SID)['id'] == started[0]


def _accept_trial(gate, engine, base):
    trial = _claim(gate, _observe(gate))
    assert trial
    with engine.begin() as conn:
        assert store.bind_native_start(conn, trial, expected_version=store.get_turn(conn, trial)['version'],
                                       runtime_key=f'{base}:/tmp', runtime_turn_id='runtime', native_turn_id='native')
        assert store.materialize_start_acceptance(conn, turn_id=trial, evidence={'kind': 'fixture'})
        assert not quota.pending(conn, SID)
    return trial


@pytest.mark.parametrize('backend', BACKENDS)
@pytest.mark.parametrize('base', [ANCHOR, SUB])
async def test_claim_of_pressed_wait_during_interrupt_is_still_stopped(managers, monkeypatch, backend, base):
    gate, other, engine, _, _ = managers
    wait = _waiting(gate, backend, base)
    row = _row(gate, backend, base, monkeypatch)
    trials = []

    async def interrupt(ctx):
        trials.append(_accept_trial(other, engine, base))
        return True

    gate.controller.command_handler.handle_stop.side_effect = interrupt
    result = await _press(gate, row)
    assert len(trials) == 1 and _state(engine, wait) == 'accepted'
    assert result['ok'] and result['action'] == 'stopped', result
    assert not await gate.can_continue_after_stop(SID)


@pytest.mark.parametrize('stage', ['queued', 'accepted', 'unreadable'])
async def test_replacement_before_fallback_retirement(managers, monkeypatch, stage):
    gate, other, engine, _, _ = managers
    wait = _waiting(gate, 'codex')
    row = _row(gate, 'codex', SID, monkeypatch)
    _queue_task(engine)
    end = gate.controller.agent_service.agents['codex'].end_session
    targets = []

    async def interrupt(ctx):
        assert quota.cancel_queued(engine, SID, wait['id'])
        tid = _start_task(engine, 'codex', SID)
        with engine.begin() as conn:
            targets.append(store.terminalize_turn(conn, tid, outcome='failed', settled_by='result',
                                                  evidence_kind='terminal_result', evidence=_evidence())['quota_owner'])
        if stage != 'queued':
            targets.append(_accept_trial(other, engine, SID))
        if stage == 'unreadable':
            read = store.get_delivery

            def fail_once(*args, **kwargs):
                monkeypatch.setattr(store, 'get_delivery', read)
                raise RuntimeError('unknown lineage')

            monkeypatch.setattr(store, 'get_delivery', fail_once)
        return True

    gate.controller.command_handler.handle_stop.side_effect = interrupt
    result = await _press(gate, row)
    assert len(targets) == (1 if stage == 'queued' else 2)
    if stage == 'unreadable':
        assert not result['ok'] and result['error'] == 'stop_failed'
    else:
        assert result['ok'], result
        assert await gate.can_continue_after_stop(SID)
    if stage != 'queued':
        end.assert_not_awaited()
        with engine.connect() as conn:
            assert store.active_turn(conn, SID)['id'] == targets[-1]


@pytest.mark.parametrize('accepted', [False, True])
async def test_antigravity_stop_does_not_walk_a_second_directory(managers, monkeypatch, accepted):
    gate, _, engine, _, _ = managers
    wait = _waiting(gate, 'antigravity')
    row = _row(gate, 'antigravity', SID, monkeypatch)
    adapter = gate.controller.agent_service.agents['antigravity']
    first, = adapter._sessions.values()
    second = SimpleNamespace(**vars(first))
    second.workdir, second.active_turn = '/other', None
    adapter._sessions[f'{SID}:/other'] = second

    async def interrupt(ctx):
        first.active_turn.settled = accepted
        return accepted

    gate.controller.command_handler.handle_stop.side_effect = interrupt
    result = await _press(gate, row)
    adapter.end_session.assert_not_awaited()
    assert _state(engine, wait) == 'retired'
    if not accepted:
        assert not result['ok'] and result['error'] == 'stop_failed'
        return
    assert result['ok'] and result['action'] == 'ended' and not result.get('process_killed')
    rows = running_agents._collect_antigravity(gate.controller, 2)
    assert [r['state'] for r in rows] == ['idle', 'idle']
    assert (await _press(gate, rows[0]))['ok']
    adapter.end_session.assert_awaited_once_with(SID)


@pytest.mark.parametrize('recorded', [False, True])
async def test_multi_directory_end_needs_a_stopped_turn_not_just_an_interrupt(managers, monkeypatch, recorded):
    gate, _, engine, _, _ = managers
    await _active(gate, 'antigravity')
    row = _row(gate, 'antigravity', SID, monkeypatch)
    adapter = gate.controller.agent_service.agents['antigravity']
    adapter._sessions[f'{SID}:/other'] = SimpleNamespace(base_session_id=SID, active_turn=None)
    if not recorded:
        monkeypatch.setattr(gate, 'cancel', AsyncMock(return_value={'ok': True, 'status': 'cancel_requested'}))
    result = await _press(gate, row)
    adapter.end_session.assert_not_awaited()
    with engine.connect() as conn:
        assert bool(store.active_turn(conn, SID)['control_mode']) is recorded
    if recorded:
        assert result['ok'] and result['action'] == 'ended'
    else:
        assert not result['ok'] and result['error'] == 'stop_failed'


async def test_live_turn_finishes_during_writer_probe_before_next_task_cuts(managers, monkeypatch):
    gate, _, engine, _, _ = managers
    await _active(gate, 'codex')
    _queue_task(engine)
    row = _row(gate, 'codex', SID, monkeypatch)
    targets = []

    async def switch():
        with engine.begin() as conn:
            tid = store.active_turn(conn, SID)['id']
            assert store.terminalize_turn(conn, tid, outcome='completed', settled_by='result',
                                          evidence_kind='terminal_result', evidence={})['changed']
        targets.append(_start_task(engine, 'codex', SID))
        with engine.begin() as conn:
            assert store.terminalize_turn(conn, targets[0], outcome='failed', settled_by='result',
                                          evidence_kind='terminal_result', evidence=_evidence())['quota_owner']

    monkeypatch.setattr(gate, '_probe_stop_writer', switch)
    result = await _press(gate, row)
    assert result['ok'] and len(targets) == 1
    with engine.connect() as conn:
        assert quota.latest_cut_turn_id(quota.pending(conn, SID)) == targets[0]


async def test_accepted_continuation_during_teardown_is_not_an_ended_session(managers, monkeypatch):
    gate, other, engine, _, _ = managers
    wait = _waiting(gate, 'codex')
    row = _row(gate, 'codex', SID, monkeypatch)
    gate.controller.command_handler.handle_stop.return_value = False
    observed = _observe(other)
    assert observed.delivery_id == wait['id']

    async def accept(base):
        trial = _claim(other, observed)
        with engine.begin() as conn:
            assert store.bind_native_start(conn, trial, expected_version=store.get_turn(conn, trial)['version'],
                                           runtime_key='key', runtime_turn_id='runtime', native_turn_id='native')
            store.materialize_start_acceptance(conn, turn_id=trial, evidence={'kind': 'fixture'})
            assert not quota.pending(conn, SID) and store.active_turn(conn, SID)['id'] == trial
        return {'process_killed': True}

    # Model failure of queued retirement, not failure of the final wait lookup.
    with monkeypatch.context() as patch:
        patch.setattr(quota, 'cancel_queued', Mock(side_effect=RuntimeError('writer busy')))
        patch.setattr(gate.controller.agent_service.agents['codex'], 'end_session', accept)
        result = await _press(gate, row)
    assert _state(engine, wait) == 'accepted'
    assert not result['ok'] and result['error'] == 'stop_failed' and result['process_killed']
    assert (await _press(gate, row))['ok']
