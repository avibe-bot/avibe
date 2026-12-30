"""An active Workbench End can free a runtime without retiring its quota wait."""

import asyncio
import threading
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from sqlalchemy import event

from core.services import running_agents
from core.services.running_agents import end_running_agent
from core.session_turns import DeliveryRequest, Turn
from storage import message_deliveries as store, quota_continuations as quota
from storage.models import agent_sessions
from tests.backend_failure_retry_helpers import seed_failed_notice
from tests.test_quota_continuation import SID, _claim, _evidence, _observe
from tests.test_session_delivery_fsm import (  # noqa: F401
    _context, _fsm_schema_template, _insert_queued_delivery_with_run, _seed_session, managers,
)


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
    await _bind(gate, backend, context, turn, runtime_key)
    return end


async def _bind(gate, backend, context, turn, runtime_key):
    context.platform_specific.update(turn_token=turn, agent_runtime_turn_token='runtime')
    gate._active_identity = lambda *args: (turn, 'native')
    await gate.schedule_native_start(context, backend=backend, runtime_key=runtime_key, runtime_turn_id='runtime')
    with gate._sqlite_engine().connect() as conn:
        owner = store.active_turn(conn, SID)
        assert (owner['id'], owner['state'], owner['backend']) == (turn, 'active', backend)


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
    assert len(readers) == 1 and caller not in readers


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


async def _assert_wait_retired(gate, engine, wait):
    # A busy writer can leave the accepted Stop fenced in memory before SQLite records it.
    if turn := gate._early_stop_waits.get(wait['id']):
        assert gate._stop_fences_wait(wait)
        await asyncio.wait_for(asyncio.shield(gate._early_stops[turn].task), 3)
    assert _state(engine, wait) == 'retired'


@pytest.mark.parametrize('backend', NAMESPACED)
@pytest.mark.parametrize('omit_session', [False, True])
async def test_subagent_row_recovers_session_and_stops_its_turn(managers, monkeypatch, backend, omit_session):
    gate, _, engine, _, _ = managers
    wait = _waiting(gate, backend, ANCHOR)
    await _active(gate, backend, route={'base_session_id': SUB})
    row = _row(gate, backend, SUB, monkeypatch)
    result = await _press(gate, row, omit_session=omit_session)
    assert result['ok'] and result['turn_settled']
    await _assert_wait_retired(gate, engine, wait)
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
    assert result['ok']
    await _assert_wait_retired(gate, engine, wait)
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


async def _check_interrupt(gate, cancel, turn):
    # A busy writer re-enters cancel only to record this exact interrupt.
    if note := gate._early_stops.get(turn):
        await asyncio.wait_for(asyncio.shield(note.task), 3)
    signal = gate.controller.command_handler.handle_stop
    signal.assert_awaited_once()
    assert signal.await_args.args[0].platform_specific['turn_token'] == turn
    first, *recordings = cancel.await_args_list
    assert first.args == (SID,) and first.kwargs == {'person_stop': True}
    assert all(call.kwargs['_pinned'].turn_id == turn for call in recordings)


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
    gate.controller.command_handler.handle_stop.reset_mock()
    if not live:
        monkeypatch.setattr(gate, '_probe_stop_writer', AsyncMock(side_effect=asyncio.TimeoutError()))
    assert (await _press(gate, own))['ok']
    await _check_interrupt(gate, cancel, owner['id'])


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
    _insert_queued_delivery_with_run(engine, delivery_id='next-task', text='Daily report', now=store.turn_now_iso(),
                                     run_id='daily', run_status='running', trigger='scheduled')


def _teardown(gate, backend, monkeypatch, tear):
    adapter = gate.controller.agent_service.agents[backend]
    if backend == 'claude':
        monkeypatch.setattr(running_agents, '_claude_pid_for', lambda *args: 12345)
        monkeypatch.setattr('modules.agents.claude_process_reaper._reap_pid_set', tear)
    elif backend == 'opencode':
        adapter._session_manager = SimpleNamespace(get_request_session=lambda _: ('shared', 'cwd'))
        adapter._bound_generation = lambda _: SimpleNamespace(abort_session=tear)
    else:
        adapter.end_session = tear
    return adapter


async def _settle(gate):
    with gate._sqlite_engine().connect() as conn:
        tid = store.active_turn(conn, SID)['id']
    await gate._terminalize_durable_turn_async(tid, 'canceled', settled_by='stopped', evidence_kind='terminal_result')
    await gate._resume_post_terminal(SID)


@pytest.mark.parametrize('backend', BACKENDS)
@pytest.mark.parametrize('behind', ['task', 'person', 'second', 'settled_during_probe'])
async def test_next_work_starts_once_after_last_teardown(managers, monkeypatch, backend, behind):
    gate, _, engine, _, starts = managers
    await _active(gate, backend)
    starts.clear()
    row = _row(gate, backend, SID, monkeypatch)
    entered, release = [asyncio.Event(), asyncio.Event()], [asyncio.Event(), asyncio.Event()]
    order = []

    async def tear(*args, **kwargs):
        index = int(entered[0].is_set())
        entered[index].set()
        await release[index].wait()
        order.append(index)
        return 1 if backend == 'claude' else {'process_killed': True}

    _teardown(gate, backend, monkeypatch, tear)
    if behind != 'person':
        _queue_task(engine)
    if behind == 'settled_during_probe':
        monkeypatch.setattr(gate, '_probe_stop_writer', lambda: _settle(gate))
    first = asyncio.create_task(_press(gate, row))
    await asyncio.wait_for(entered[0].wait(), 2)
    if behind != 'settled_during_probe':
        await _settle(gate)
    else:
        gate.controller.command_handler.handle_stop.assert_awaited_once()
    if behind == 'person':
        result = await gate.deliver(DeliveryRequest(session_id=SID, priority='p1', content='Daily report'), context=_context())
        assert result.state == 'queued' and not result.reason
    if behind == 'second':
        second = asyncio.create_task(_press(gate, row))
        await asyncio.sleep(0)
        assert not second.done()
    assert not starts
    release[0].set()
    result = await first
    assert result['ok']
    if behind == 'second':
        assert await asyncio.wait_for(second, 2) == result
        assert order == [0] and not entered[1].is_set()
    assert [text for _, text in starts] == ['Daily report']
    assert SID not in gate._resetting_conversations


@pytest.mark.parametrize('backend', ['codex', 'antigravity'])
async def test_second_press_now_idle_still_holds_the_queue(managers, monkeypatch, backend):
    gate, _, engine, _, starts = managers
    await _active(gate, backend)
    starts.clear()
    _queue_task(engine)
    row = _row(gate, backend, SID, monkeypatch)
    entered, release = [asyncio.Event(), asyncio.Event()], [asyncio.Event(), asyncio.Event()]

    async def tear(base):
        index = int(entered[0].is_set())
        entered[index].set()
        await release[index].wait()
        return {}

    adapter = _teardown(gate, backend, monkeypatch, tear)
    first = asyncio.create_task(_press(gate, row))
    await asyncio.wait_for(entered[0].wait(), 2)
    await _settle(gate)
    if backend == 'codex':
        adapter._turn_registry.get_active_turn = lambda _: False
    else:
        next(iter(adapter._sessions.values())).active_turn = None
    second = asyncio.create_task(_press(gate, row))
    await asyncio.sleep(0)
    assert not second.done() and not starts
    release[0].set()
    result = await first
    assert result['ok'] and await asyncio.wait_for(second, 2) == result
    assert len(starts) == 1 and not entered[1].is_set()
    gate.controller.command_handler.handle_stop.assert_called_once()


async def test_other_row_keeps_its_own_end_until_both_teardowns_finish(managers, monkeypatch):
    gate, _, engine, _, starts = managers
    await _active(gate, 'codex')
    starts.clear()
    _queue_task(engine)
    row = _row(gate, 'codex', SID, monkeypatch)
    other = {**row, 'base_session_id': SUB, 'composite_key': None}
    entered, release = {key: asyncio.Event() for key in (SID, SUB)}, {key: asyncio.Event() for key in (SID, SUB)}

    async def tear(base):
        entered[base].set()
        await release[base].wait()
        return {}

    agent = _teardown(gate, 'codex', monkeypatch, tear)
    first = asyncio.create_task(_press(gate, row))
    await asyncio.wait_for(entered[SID].wait(), 2)
    await _settle(gate)
    agent._turn_registry.get_active_turn = lambda _: False
    second = asyncio.create_task(_press(gate, other))
    await asyncio.wait_for(entered[SUB].wait(), 2)
    release[SID].set()
    assert (await first)['ok'] and not starts
    release[SUB].set()
    assert (await second)['ok'] and len(starts) == 1


@pytest.mark.parametrize('backend', BACKENDS)
@pytest.mark.parametrize('base', [ANCHOR, SUB])
async def test_held_wait_cannot_start_or_be_replaced_by_the_next_task(managers, monkeypatch, backend, base):
    gate, _, engine, _, starts = managers
    wait = _waiting(gate, backend, base)
    row = _row(gate, backend, base, monkeypatch)
    observed = _observe(gate)
    _queue_task(engine)
    steps = []

    async def interrupt(ctx):
        steps.append(_claim(gate, observed))
        return True

    async def tear(*args, **kwargs):
        await gate.drain_delivery_queue(SID)
        steps.append(list(starts))
        return 1 if backend == 'claude' else {}

    adapter = _teardown(gate, backend, monkeypatch, tear)
    if backend == 'antigravity':
        first, = adapter._sessions.values()
        adapter._sessions[f'{base}:/other'] = SimpleNamespace(**{**vars(first), 'workdir': '/other', 'active_turn': None})
    gate.controller.command_handler.handle_stop.side_effect = interrupt
    assert (await _press(gate, row))['ok']
    assert steps == [None, []] and _state(engine, wait) == 'retired'
    (tid, text), = starts
    assert text == 'Daily report'
    with engine.begin() as conn:
        assert store.bind_native_start(conn, tid, expected_version=store.get_turn(conn, tid)['version'],
                                       runtime_key=base, runtime_turn_id='new', native_turn_id='new')
        assert store.materialize_start_acceptance(conn, turn_id=tid, evidence={})
        store.terminalize_turn(conn, tid, outcome='failed', settled_by='result', evidence_kind='terminal_result',
                               evidence=_evidence(backend=backend))
        assert quota.latest_cut_turn_id(quota.pending(conn, SID)) == tid


@pytest.mark.parametrize('backend', BACKENDS)
async def test_pressed_continuation_claimed_before_start_is_stopped(managers, monkeypatch, backend):
    gate, _, engine, _, starts = managers
    _waiting(gate, backend)
    row = _row(gate, backend, SID, monkeypatch)
    tid = _claim(gate, _observe(gate))
    assert tid
    assert (await _press(gate, row))['ok']
    assert not await gate._start_persisted_turn(tid, read_owner_off_loop=True)
    assert not starts and not await gate.can_continue_after_stop(SID)
    with engine.connect() as conn:
        assert not store.active_turn(conn, SID)


@pytest.mark.parametrize('reset', [False, True])
async def test_vibey_end_honors_existing_reset_owner(managers, monkeypatch, reset):
    gate, _, engine, _, starts = managers
    await _active(gate, 'vibey')
    turn, _ = starts.pop()
    _queue_task(engine)
    if reset:
        gate._resetting_conversations.add(SID)
    cancel = AsyncMock(wraps=gate.cancel)
    monkeypatch.setattr(gate, 'cancel', cancel)
    monkeypatch.setattr(gate, '_probe_stop_writer', AsyncMock(side_effect=asyncio.TimeoutError()))
    result = await end_running_agent(gate.controller, backend='vibey', state='active', session_id=SID, base_session_id=SID)
    await _check_interrupt(gate, cancel, turn)
    assert result['ok'] and result['turn_settled']
    await _settle(gate)
    assert (SID in gate._resetting_conversations) is reset
    assert len(starts) == (0 if reset else 1)


@pytest.mark.usefixtures("the_old_way")
@pytest.mark.parametrize('exit_kind', ['timeout', 'cancel', 'error', 'restart', 'send', 'changed'])
async def test_end_releases_admission_and_send_now_rechecks_the_exact_head(managers, monkeypatch, exit_kind):
    gate, restarted, engine, _, starts = managers
    await _active(gate, 'codex')
    starts.clear()
    row = _row(gate, 'codex', SID, monkeypatch)
    entered, release, canceled = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def tear(*args):
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            canceled.set()
            raise
        if exit_kind == 'error':
            raise RuntimeError('teardown failed')
        return {}

    _teardown(gate, 'codex', monkeypatch, tear)
    if exit_kind == 'timeout':
        monkeypatch.setattr(gate, 'END_ANSWER_SECONDS', 0.25)
    pressing = asyncio.create_task(_press(gate, row))
    await asyncio.wait_for(entered.wait(), 2)
    await _settle(gate)
    reply = await gate.deliver(DeliveryRequest(session_id=SID, priority='p3', content='Next'), context=_context())
    assert reply.state == 'queued' and not reply.reason and not starts
    assert (await gate.reset_bot_conversation(SID, notice='reset'))['code'] == 'session_reset_unavailable'
    if exit_kind in ('send', 'changed', 'timeout'):
        sending = asyncio.create_task(gate.send_now(SID, expected_delivery_id=reply.delivery_id))
        await asyncio.sleep(0)
        assert not sending.done() and not starts
        if exit_kind == 'changed':
            with engine.begin() as conn:
                assert store.retire_queued(conn, SID, reply.delivery_id)
            _queue_task(engine)
    if exit_kind in ('cancel', 'restart', 'timeout'):
        if exit_kind == 'timeout':
            assert await asyncio.wait_for(pressing, 2) == {'ok': False, 'error': 'stop_failed'}
            assert await asyncio.wait_for(sending, 2) == {
                'ok': False, 'code': 'session_reset_busy', 'session_id': SID,
            }
        else:
            pressing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pressing
        if exit_kind == 'restart':
            await asyncio.wait_for(gate.release_for_service_shutdown(), 2)
        assert not starts and not canceled.is_set() and SID in gate._resetting_conversations
        pending, = gate._end_tasks
        release.set()
        await asyncio.wait_for(asyncio.shield(pending), 2)
        if exit_kind == 'restart':
            assert not starts and _state(engine, {'id': reply.delivery_id}) == 'queued'
            assert await restarted.drain_delivery_queue(SID)
    else:
        release.set()
        result = await asyncio.wait_for(pressing, 2)
        assert result['ok'] is (exit_kind in ('send', 'changed'))
    if exit_kind in ('send', 'changed'):
        answer = await asyncio.wait_for(sending, 2)
        if exit_kind == 'changed':
            assert answer.get('code') == 'stale_head' or answer.get('status') == 'empty', answer
        else:
            assert answer['ok'], answer
    assert not gate._end_queue_holders and SID not in gate._resetting_conversations
    assert [text for _, text in starts] == ['Daily report' if exit_kind == 'changed' else 'Next']
    gate._resetting_conversations.add(SID)
    assert (await gate.reset_bot_conversation(SID, notice='reset'))['code'] == 'session_reset_busy'


async def test_expired_end_cannot_own_a_new_press_or_release_its_queue(managers, monkeypatch, caplog):
    gate, _, engine, _, starts = managers
    await _active(gate, 'codex')
    starts.clear()
    row = _row(gate, 'codex', SID, monkeypatch)
    entered, release = [asyncio.Event(), asyncio.Event()], [asyncio.Event(), asyncio.Event()]

    async def tear(base):
        index = int(entered[0].is_set())
        entered[index].set()
        await release[index].wait()
        return {}

    _teardown(gate, 'codex', monkeypatch, tear)
    monkeypatch.setattr(gate, 'END_ANSWER_SECONDS', 0.1)
    monkeypatch.setattr(gate, 'END_QUEUE_LIMIT_SECONDS', 2)
    first = asyncio.create_task(_press(gate, row))
    await asyncio.wait_for(entered[0].wait(), 2)
    # ``rows`` drops the End with its answer, after 0.1 s; ``tasks`` keeps it until it is over.
    old = gate._end_queue_holders[SID]
    old_end, = old.tasks
    await _settle(gate)
    _queue_task(engine)
    assert await first == {'ok': False, 'error': 'stop_failed'}
    assert not starts and not old_end.done()
    await asyncio.wait_for(old.released.wait(), 5)
    await old.resumed
    assert not old_end.done() and len(starts) == 1
    assert caplog.text.count('End still running; releasing queue') == 1
    monkeypatch.setattr(gate, 'END_ANSWER_SECONDS', 2)
    monkeypatch.setattr(gate, 'END_QUEUE_LIMIT_SECONDS', 5)
    second = asyncio.create_task(_press(gate, row))
    await asyncio.wait_for(entered[1].wait(), 2)
    new = gate._end_queue_holders[SID]
    assert new is not old
    release[0].set()
    await old_end
    assert gate._end_queue_holders[SID] is new and not new.released.is_set()
    assert SID in gate._resetting_conversations and not second.done()
    release[1].set()
    assert (await second)['ok'] and new.released.is_set()
    assert SID not in gate._resetting_conversations


@pytest.mark.parametrize('busy', [False, True])
async def test_slow_claude_interrupt_keeps_its_receiver_and_does_not_confirm_unknown_stop(managers, monkeypatch, busy):
    from tests.test_claude_receiver_result_settle import DeliveryReceipt, _build_agent, _ResultMessage

    gate, _, engine, _, starts = managers
    context = _context()
    await _active(gate, 'claude', context=context)
    starts.clear()
    row = _row(gate, 'claude', SID, monkeypatch)
    key = row['composite_key']
    agent = _build_agent([])
    agent._pending_requests[key] = [SimpleNamespace(context=context)]
    agent.emit_result_message = AsyncMock(return_value=DeliveryReceipt(None))
    entered, give_up, ready, seen, finish = (asyncio.Event() for _ in range(5))

    async def interrupt():
        entered.set()
        await give_up.wait()
        raise TimeoutError('no interrupt receipt')

    async def receive():
        await ready.wait()
        yield _ResultMessage()
        seen.set()
        await finish.wait()

    client = SimpleNamespace(interrupt=AsyncMock(side_effect=interrupt), receive_messages=receive, disconnect=AsyncMock())
    agent.claude_sessions[key] = client
    agent.session_handler.active_sessions = {key}
    receiver = agent.receiver_tasks[key] = asyncio.create_task(
        agent._receive_messages(client, SID, '/tmp', context, composite_key=key))

    async def stop(ctx):
        request = SimpleNamespace(context=ctx, composite_session_id=key, stop_failure_reason=None)
        ok = await agent.handle_stop(request)
        ctx.platform_specific['stop_failure_reason'] = request.stop_failure_reason
        return ok

    gate.controller.command_handler.handle_stop.side_effect = stop
    if busy:
        monkeypatch.setattr(gate, '_probe_stop_writer', AsyncMock(side_effect=asyncio.TimeoutError()))
    monkeypatch.setattr(gate, 'END_ANSWER_SECONDS', 0.15)
    try:
        first = asyncio.create_task(_press(gate, row))
        await asyncio.wait_for(entered.wait(), 2)
        with engine.connect() as conn:
            tid = store.active_turn(conn, SID)['id']
        assert await first == {'ok': False, 'error': 'stop_failed'}
        assert gate.controller.command_handler.handle_stop.await_count == 1
        with engine.connect() as conn:
            assert store.active_turn(conn, SID)['id'] == tid
        assert key in agent._steering_closing_keys()
        end, = gate._end_tasks
        give_up.set()
        assert not (await asyncio.wait_for(asyncio.shield(end), 4))['ok']
        assert key not in agent._steering_closing_keys() and key in agent._ambiguous_interrupt_keys()
        # Without a PID and without a receipt or a terminal Turn, End cannot confirm success.
        monkeypatch.setattr(gate, 'END_ANSWER_SECONDS', 3)
        again = await _press(gate, row)
        assert not again['ok'] and again['error'] == 'stop_failed', again
        client.interrupt.assert_awaited_once()  # End frees the runtime, it does not ask the silent client again
        reply = await gate.deliver(DeliveryRequest(session_id=SID, priority='p3', content='Next'), context=_context())
        assert reply.state == 'queued' and not starts
        ready.set()
        await asyncio.wait_for(seen.wait(), 2)
        agent.emit_result_message.assert_awaited_once()
        assert key not in agent._ambiguous_interrupt_keys()
        await gate._terminalize_durable_turn_async(tid, 'completed', settled_by='result', evidence_kind='terminal_result')
        await gate._resume_post_terminal(SID)
        assert [text for _, text in starts] == ['Next']
        assert not gate._signaling_stops and not gate._room_stops and not gate._early_stops
    finally:
        give_up.set()
        ready.set()
        finish.set()
        await asyncio.wait_for(receiver, 2)


@pytest.mark.parametrize('outcome', ['released', 'unreadable', 'still_running', 'late_accept'])
async def test_graph_frees_runtime_but_checks_the_turn_after_joining_chat_stop(managers, monkeypatch, outcome):
    gate, _, engine, _, _ = managers
    teardown = await _active(gate, 'codex')
    row = _row(gate, 'codex', SID, monkeypatch)
    entered, accept = asyncio.Event(), asyncio.Event()

    async def interrupt(ctx):
        entered.set()
        await accept.wait()
        return True

    async def tear(base):
        if outcome in ('released', 'unreadable'):
            await _settle(gate)
        if outcome == 'late_accept':
            accept.set()
        return {'process_killed': True}

    teardown.side_effect = tear
    gate.controller.command_handler.handle_stop.side_effect = interrupt
    first = asyncio.create_task(gate.cancel(SID, person_stop=True))
    await asyncio.wait_for(entered.wait(), 2)
    caller, readers = threading.get_ident(), []
    cancel = gate.cancel

    def fail_receipt(conn, cursor, sql, args, *rest):
        if not readers and sql.startswith('SELECT') and 'session_turns' in sql:
            readers.append(threading.get_ident())
            raise RuntimeError('receipt unavailable')

    async def cancel_then_fault(*args, **kwargs):
        joined = await cancel(*args, **kwargs)
        assert joined.get('status') == 'cancel_requested'
        event.listen(engine, 'before_cursor_execute', fail_receipt)
        return joined

    try:
        with monkeypatch.context() as patch:
            if outcome == 'unreadable':
                patch.setattr(gate, 'cancel', cancel_then_fault)
            result = await asyncio.wait_for(_press(gate, row), 4)
        assert bool(readers) is (outcome == 'unreadable') and caller not in readers
        teardown.assert_awaited_once_with(SID)
        assert result['process_killed']
        if outcome in ('released', 'late_accept'):
            assert result['ok'], result
        else:
            assert not result['ok'] and result['error'] == 'stop_failed' and 'action' not in result
        if outcome == 'still_running':
            with engine.connect() as conn:
                assert store.active_turn(conn, SID)['control_state'] == 'interrupting'
    finally:
        if event.contains(engine, 'before_cursor_execute', fail_receipt):
            event.remove(engine, 'before_cursor_execute', fail_receipt)
        accept.set()
        await asyncio.wait_for(first, 2)
    gate.controller.command_handler.handle_stop.assert_awaited_once()


@pytest.mark.parametrize('backend', BACKENDS)
@pytest.mark.parametrize('prior', ['timeout', 'no_queue', 'lost_receipt', 'restart', 'busy', 'second'])
async def test_end_can_free_work_after_an_unanswered_stop(managers, monkeypatch, backend, prior):
    gate, restarted, engine, _, starts = managers
    await _active(gate, backend)
    starts.clear()
    row = _row(gate, backend, SID, monkeypatch)
    if prior != 'no_queue':
        _queue_task(engine)
    entered, closed = asyncio.Event(), asyncio.Event()
    tears = []

    async def interrupt(ctx):
        entered.set()
        if prior in ('busy', 'second'):
            await closed.wait()
        ctx.platform_specific['stop_failure_reason'] = 'interrupt_failed'
        return False

    async def tear(*args, **kwargs):
        tears.append(bool(starts))
        if not closed.is_set():
            closed.set()
            await _settle(gate)
        return 1 if backend == 'claude' else {'process_killed': True}

    signal = gate.controller.command_handler.handle_stop
    signal.side_effect = interrupt
    if prior == 'busy':
        monkeypatch.setattr(gate, '_probe_stop_writer', AsyncMock(side_effect=asyncio.TimeoutError()))
    if prior == 'lost_receipt':
        with engine.begin() as conn:
            conn.exec_driver_sql("CREATE TRIGGER lost BEFORE UPDATE OF control_receipt_outcome ON session_turns "
                                 "WHEN NEW.control_receipt_outcome='unknown' BEGIN SELECT RAISE(ABORT, 'lost'); END")
    if prior in ('busy', 'second'):
        monkeypatch.setattr(gate, 'END_ANSWER_SECONDS', 0.2)
        first = asyncio.create_task(_press(gate, row))
        await asyncio.wait_for(entered.wait(), 2)
        assert await first == {'ok': False, 'error': 'stop_failed'}
        assert not starts and not closed.is_set()
        monkeypatch.setattr(gate, 'END_ANSWER_SECONDS', 3)
    else:
        if prior == 'lost_receipt':
            from sqlalchemy.exc import IntegrityError

            with pytest.raises(IntegrityError, match='lost'):
                await gate.cancel(SID, person_stop=True)
            with engine.begin() as conn:
                conn.exec_driver_sql('DROP TRIGGER lost')
        else:
            assert not (await gate.cancel(SID, person_stop=True))['ok']
        with engine.connect() as conn:
            owner = store.active_turn(conn, SID)
            assert owner['control_receipt_outcome'] == (None if prior == 'lost_receipt' else 'unknown')
        if prior == 'restart':
            gate = restarted
            gate.controller.session_turns = gate
            gate._active_identity = lambda *_: (owner['id'], owner['native_turn_id'])
            row = _row(gate, backend, SID, monkeypatch)

    _teardown(gate, backend, monkeypatch, tear)
    try:
        result = await asyncio.wait_for(_press(gate, row), 4)
        assert closed.is_set() and result['ok'], result
    finally:
        closed.set()
        await asyncio.wait_for(asyncio.gather(*list(gate._end_tasks)), 4)
    assert tears and not any(tears)
    signal.assert_awaited_once()
    assert [text for _, text in starts] == ([] if prior == 'no_queue' else ['Daily report'])
    with engine.connect() as conn:
        owner = store.active_turn(conn, SID)
        if starts:
            assert owner['id'] == starts[0][0] and owner['control_attempt_id'] is None
        else:
            assert owner is None


@pytest.mark.parametrize('behind', ['person', 'task'])
async def test_stop_joins_the_ending_turn_without_stopping_its_successor(managers, monkeypatch, behind):
    gate, _, engine, _, starts = managers
    await _active(gate, 'codex')
    old, _ = starts.pop()
    if behind == 'task':
        _queue_task(engine)
    else:
        queued = await gate.deliver(DeliveryRequest(session_id=SID, priority='p3', content='Next'), context=_context())
        assert queued.state == 'queued'
    join = gate._join_session_terminal

    async def finish(session_id):
        monkeypatch.setattr(gate, '_join_session_terminal', join)
        await gate._terminalize_durable_turn_async(old, 'completed', settled_by='result', evidence_kind='terminal_result')
        await gate._resume_post_terminal(SID)
        await _bind(gate, 'codex', _context(), starts[0][0], 'next')
        await join(session_id)

    monkeypatch.setattr(gate, '_join_session_terminal', finish)
    monkeypatch.setattr(gate, '_probe_stop_writer', AsyncMock(return_value=None))
    signal = gate.controller.command_handler.handle_stop
    result = await gate.cancel(SID, person_stop=True)
    signal.assert_not_awaited()
    assert result == {'ok': True, 'session_id': SID, 'status': 'stale_released', 'successor_running': True}
    with engine.connect() as conn:
        owner = store.active_turn(conn, SID)
        assert owner['id'] == starts[0][0] and owner['control_attempt_id'] is None
    assert (await gate.cancel(SID, person_stop=True))['ok']
    signal.assert_awaited_once()
    assert signal.await_args.args[0].platform_specific['turn_token'] == starts[0][0]


@pytest.mark.parametrize('backend,behind,pause', [
    ('codex', 'person', 'lookup'), ('codex', 'person', 'retire'), ('antigravity', 'task', 'retire'),
    ('codex', 'task', 'signal'), ('antigravity', 'task', 'signal'), ('codex', 'person', 'receipt'),
])
async def test_end_that_lost_its_hold_cannot_tear_down_the_next_runtime(managers, monkeypatch, backend, behind, pause):
    gate, _, engine, _, starts = managers
    teardown = await _active(gate, backend)
    old, _ = starts.pop()
    if behind == 'task':
        _queue_task(engine)
    else:
        queued = await gate.deliver(DeliveryRequest(session_id=SID, priority='p3', content='Next'), context=_context())
        assert queued.state == 'queued'
    row = _row(gate, backend, SID, monkeypatch)
    entered, release = asyncio.Event(), asyncio.Event()
    signal = gate.controller.command_handler.handle_stop
    # Exercise the ordinary writer path, not the early interrupt and pinned recorder.
    monkeypatch.setattr(gate, '_probe_stop_writer', AsyncMock(return_value=None))

    async def interrupt(ctx):
        entered.set()
        await release.wait()
        return True

    if pause == 'signal':
        signal.side_effect = interrupt
    elif pause == 'receipt':
        record = gate._record_interrupt_receipt

        async def delayed(*args):
            entered.set()
            await release.wait()
            return await record(*args)

        monkeypatch.setattr(gate, '_record_interrupt_receipt', delayed)
    else:
        # The graph reads the owner off-loop if another Turn is signaling.
        if pause == 'lookup':
            monkeypatch.setitem(gate._signaling_stops, 'other', object())
        operation = running_agents._load_durable_owner if pause == 'lookup' else quota.cancel_queued
        off_loop = asyncio.to_thread

        async def delayed(fn, *args, **kwargs):
            if getattr(fn, 'func', fn) is operation:
                entered.set()
                await release.wait()
            return await off_loop(fn, *args, **kwargs)

        monkeypatch.setattr(asyncio, 'to_thread', delayed)
    monkeypatch.setattr(gate, 'END_ANSWER_SECONDS', 0.1)
    pressing = asyncio.create_task(_press(gate, row))
    await asyncio.wait_for(entered.wait(), 2)
    hold = gate._end_queue_holders[SID]
    task, = hold.tasks
    assert not (await pressing)['ok']
    await _settle(gate)
    assert not starts
    gate._release_end_hold(SID, hold)
    await hold.resumed
    assert len(starts) == 1
    await _bind(gate, backend, _context(), starts[0][0], 'next-key')
    release.set()
    assert not (await asyncio.wait_for(task, 2))['ok']
    expected = [old] if pause in ('signal', 'receipt') else []
    assert [call.args[0].platform_specific['turn_token'] for call in signal.await_args_list] == expected
    teardown.assert_not_awaited()
    with engine.connect() as conn:
        owner = store.active_turn(conn, SID)
        assert owner['id'] == starts[0][0] and owner['control_attempt_id'] is None


async def test_failed_end_waits_for_terminal_writer_that_saw_the_closed_queue(managers, monkeypatch):
    gate, _, engine, _, starts = managers
    await _active(gate, 'codex')
    starts.clear()
    row = _row(gate, 'codex', SID, monkeypatch)
    _queue_task(engine)
    with engine.connect() as conn:
        tid = store.active_turn(conn, SID)['id']
    loop = asyncio.get_running_loop()
    blocked, release = asyncio.Event(), threading.Event()
    write = gate._run_terminalize_transaction
    pending = []

    def delayed(**kwargs):
        loop.call_soon_threadsafe(blocked.set)
        assert release.wait(4)
        return write(**kwargs)

    async def fail(base):
        pending.append(asyncio.create_task(gate._terminalize_durable_turn_async(
            tid, 'canceled', settled_by='stopped', evidence_kind='terminal_result')))
        await asyncio.wait_for(blocked.wait(), 2)
        raise RuntimeError('teardown failed')

    monkeypatch.setattr(gate, '_run_terminalize_transaction', delayed)
    _teardown(gate, 'codex', monkeypatch, fail)
    pressing = asyncio.create_task(_press(gate, row))
    try:
        await asyncio.wait_for(blocked.wait(), 2)
        await asyncio.sleep(0.1)
        assert not starts
    finally:
        release.set()
    assert not (await asyncio.wait_for(pressing, 3))['ok']
    assert (await pending[0])['successor_turn_id'] is None
    assert [text for _, text in starts] == ['Daily report']


@contextmanager
def _live_successor(gate):
    """The original poll is external. Only the queued successor has a local runner."""
    capture = gate._run
    task = asyncio.get_running_loop().create_future()

    async def run(session_id, context, text, **kwargs):
        await capture(session_id, context, text, **kwargs)
        gate.in_flight[session_id] = Turn(task, context, logical_turn_id=kwargs['logical_turn_id'],
                                          delivery_id=kwargs['delivery_id'])

    try:
        with patch.object(gate, '_run', run):
            yield
    finally:
        task.cancel()
        if (turn := gate.in_flight.get(SID)) and turn.task is task:
            gate.in_flight.pop(SID)


async def test_rechecking_a_stopped_queue_does_not_launch_the_same_turn_twice(managers):
    """Both the terminal receipt and Stop can resume the queue before the successor replies."""
    gate, _, engine, _, starts = managers
    await _active(gate, 'opencode')
    starts.clear()
    _queue_task(engine)
    with _live_successor(gate):
        await _settle(gate)
        first, = starts
        await gate._resume_post_terminal(SID)
        assert starts == [first] and first[1] == 'Daily report'
        assert gate.in_flight[SID].logical_turn_id == first[0]
    assert SID not in gate.in_flight


@pytest.mark.parametrize('outcome', ['refused', 'timeout', 'accepted'])
async def test_opencode_local_poll_cancellation_does_not_prove_remote_abort(managers, monkeypatch, outcome):
    gate, _, engine, _, starts = managers
    await _active(gate, 'opencode')
    starts.clear()
    row = _row(gate, 'opencode', SID, monkeypatch)
    _queue_task(engine)

    async def refused(ctx):
        ctx.platform_specific['stop_failure_reason'] = 'refused'
        return False

    async def poll():
        try:
            await asyncio.Event().wait()
        finally:
            await _settle(gate)

    abort = AsyncMock(return_value=outcome == 'accepted')
    if outcome == 'timeout':
        abort.side_effect = asyncio.TimeoutError()
    gate.controller.command_handler.handle_stop.side_effect = refused
    adapter = _teardown(gate, 'opencode', monkeypatch, abort)
    task = adapter._active_requests[SID] = asyncio.create_task(poll())
    try:
        with _live_successor(gate):
            result = await _press(gate, row)
        abort.assert_awaited_once_with('shared', 'cwd')
        assert task.cancelled() and [text for _, text in starts] == ['Daily report']
        assert result['ok'] is (outcome == 'accepted'), result
        if not result['ok']:
            assert result['error'] == 'stop_failed' and 'action' not in result
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_late_stop_receipt_is_shared_and_a_later_press_can_confirm_it(managers, monkeypatch):
    gate, _, _, _, _ = managers
    await _active(gate, 'claude')
    row = _row(gate, 'claude', SID, monkeypatch)
    entered, accept = asyncio.Event(), asyncio.Event()

    async def interrupt(ctx):
        entered.set()
        await accept.wait()
        return True

    gate.controller.command_handler.handle_stop.side_effect = interrupt
    monkeypatch.setattr(gate, 'END_ANSWER_SECONDS', 0.15)
    first = asyncio.create_task(_press(gate, row))
    await asyncio.wait_for(entered.wait(), 2)
    assert not (await first)['ok']
    monkeypatch.setattr(gate, 'END_ANSWER_SECONDS', 2)
    second = asyncio.create_task(_press(gate, row))
    await asyncio.sleep(0)
    assert not second.done()
    accept.set()
    assert (await second)['ok']
    assert (await _press(gate, row))['ok']
    gate.controller.command_handler.handle_stop.assert_awaited_once()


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
