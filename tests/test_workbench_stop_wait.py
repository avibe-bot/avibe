"""An active Workbench End can free a runtime without retiring its quota wait."""

import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event

from core.services.running_agents import end_running_agent
from core.session_turns import DeliveryRequest
from storage import message_deliveries as store, quota_continuations as quota
from storage.models import agent_sessions
from tests.backend_failure_retry_helpers import seed_failed_notice
from tests.test_person_stop import _enable
from tests.test_quota_continuation import SID, _evidence
from tests.test_session_delivery_fsm import _context, _fsm_schema_template, managers  # noqa: F401


async def _active(gate, backend):
    with gate._sqlite_engine().begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == SID).values(agent_backend=backend))
    context = _context()
    context.platform_specific['agent_session_target']['agent_backend'] = backend
    gate.controller.session_turns = gate
    gate.controller.resolve_agent_for_context = lambda ctx: backend
    gate.controller.agent_service.handle_stop = AsyncMock(return_value=True)
    end = AsyncMock(return_value={'process_killed': True})
    gate.controller.agent_service.agents[backend] = SimpleNamespace(end_session=end)
    request = DeliveryRequest(session_id=SID, priority='p3', content='another input')
    turn = (await gate.deliver(request, context=context)).turn_id
    assert turn
    context.platform_specific.update(turn_token=turn, agent_runtime_turn_token='runtime')
    gate._active_identity = lambda *args: (turn, 'native')
    await gate.schedule_native_start(context, backend=backend, runtime_key='key', runtime_turn_id='runtime')
    with gate._sqlite_engine().connect() as conn:
        owner = store.active_turn(conn, SID)
        assert (owner['id'], owner['state'], owner['backend']) == (turn, 'active', backend)
    return end


@pytest.mark.parametrize('backend', ['codex', 'antigravity', 'claude', 'opencode'])
@pytest.mark.parametrize('fault', ['lookup', 'retire', 'locked', 'cancel'])
async def test_active_end_never_hides_an_unretired_wait(managers, monkeypatch, backend, fault):
    gate, _, engine, other, _ = managers
    _enable(engine)
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=SID, backend=backend, evidence=_evidence(backend=backend))
        wait = quota.pending(conn, SID)
        assert wait and wait['state'] == 'queued'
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
    _enable(engine)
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
    gate, _, engine, _, _ = managers
    _enable(engine)
    controller = gate.controller
    controller.session_turns = None if missing == 'manager' else gate
    controller.command_handler = None
    end = AsyncMock(return_value={})
    controller.agent_service.agents[backend] = SimpleNamespace(end_session=end)
    result = await end_running_agent(controller, backend=backend, state='active', base_session_id=SID,
                                     session_id=None if missing == 'session_id' else SID)
    end.assert_awaited_once_with(SID)
    assert result == {'ok': True, 'action': 'ended', 'backend': backend}


@pytest.mark.parametrize('backend', ['codex', 'antigravity'])
async def test_disabled_end_reuses_stop_decision_without_reading_wait(managers, monkeypatch, backend):
    gate, _, engine, _, _ = managers
    end = await _active(gate, backend)
    cancel = AsyncMock(return_value={'ok': False, 'code': 'not_in_flight'})
    monkeypatch.setattr(gate, 'cancel', cancel)
    reads = []

    @event.listens_for(engine, 'before_cursor_execute')
    def record(conn, cursor, sql, args, *rest):
        if sql.startswith('SELECT'):
            reads.extend(key for key in args if key in ('experimental.quota_auto_continue', f'quota:{SID}'))

    result = await end_running_agent(gate.controller, backend=backend, state='active', session_id=SID,
                                     base_session_id=SID)
    cancel.assert_awaited_once_with(SID)
    end.assert_awaited_once_with(SID)
    assert result['ok'] and result['action'] == 'ended'
    assert reads == ['experimental.quota_auto_continue']
