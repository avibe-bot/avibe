"""A fresh press stops the same Turn after a failure; overlapping presses share one attempt."""

import asyncio
import json
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from sqlalchemy.exc import IntegrityError, OperationalError

from core.handlers.command_handlers import CommandHandlers
from core.session_turns import DeliveryRequest, Turn
from modules.agents.acp.agent import ConfiguredAcpAgent
from modules.agents.antigravity.agent import AntigravityAgent
from modules.agents.claude_agent import ClaudeAgent
from modules.agents.codex.agent import CodexAgent
from modules.agents.service import AgentService
from modules.agents.vibey.agent import VibeyAgent
from storage import db
from storage.models import session_turns
from tests.test_claude_agent_sessions import _StubController
from tests.test_control_writer_contention import SID, _eventually, _pending, _turn, _writer
from tests.test_opencode_stop_receipt import _agent as opencode_agent
from tests.test_session_delivery_fsm import _activate, _context, _fsm_schema_template, _row, managers  # noqa: F401
from tests.test_workbench_stop_wait import _active

BACKENDS = ("vibey", "claude", "codex", "opencode", "antigravity", "acp")
KEY = f"{SID}:/tmp"


def _adapter(backend, monkeypatch, work, hits):
    """Real handle_stop implementations with a program that ends its work on interrupt."""
    finished = asyncio.Event()

    def stop(*args):
        hits.append(args)
        finished.set()
        if backend != "opencode":  # OpenCodeAgent cancels the polling task itself.
            work.cancel()
        return True

    native = AsyncMock(side_effect=stop)
    if backend == "opencode":
        agent = opencode_agent()
        agent._active_requests[SID] = work
        agent._stopped_request_tasks = set()
        agent._session_manager.get_request_session = lambda _: ("oc", "/tmp", "key")
        agent._session_generations[SID] = SimpleNamespace(abort_session=native)
        agent.sessions.get_active_poll = Mock(return_value=None)
        monkeypatch.setattr("modules.agents.opencode.agent.emit_output", AsyncMock())
    elif backend == "vibey":
        agent = object.__new__(VibeyAgent)
        run = SimpleNamespace(stop_event=asyncio.Event(), agent=SimpleNamespace(abort=stop))
        agent._runtimes = {SID: SimpleNamespace(run=run)}
    elif backend == "codex":
        agent = object.__new__(CodexAgent)
        agent._session_mgr = SimpleNamespace(get_thread_id=lambda _: "thread")
        agent._turn_registry = SimpleNamespace(get_active_turn=lambda _: "native")
        agent._user_stopped_turn_ids = set()
        agent._event_handler = SimpleNamespace(clear_pending=lambda _: None)
        agent.transport_for_session = lambda _: SimpleNamespace(is_alive=True, send_request=native)
    elif backend == "claude":
        controller = _StubController()
        agent = ClaudeAgent(controller)
        controller.receiver_tasks[KEY] = asyncio.get_running_loop().create_future()
        controller.session_handler.active_sessions = {KEY}
        controller.claude_sessions[KEY] = SimpleNamespace(interrupt=native, disconnect=AsyncMock())
        monkeypatch.setattr("modules.agents.claude_agent.emit_output", AsyncMock())
    else:
        agent = object.__new__(AntigravityAgent if backend == "antigravity" else ConfiguredAcpAgent)
        active = SimpleNamespace(settled=False, responded=False, written=True, prompt_task=work,
                                 native_session_id="native", finished=finished)
        agent._sessions = {KEY: SimpleNamespace(client=SimpleNamespace(is_alive=True, session_cancel=native),
                                               active_turn=active, native_session_id="native")}
        agent._settle_turn_stopped = AsyncMock()
    return agent


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("first", ["control", "says_no", "raises", "hangs_then_no", "own_handler", "own_folder", "own_lock", "handoff"])
async def test_next_press_reaches_the_program(managers, monkeypatch, backend, first):
    manager, _, engine, _, _ = managers
    ctx = _context()
    await _active(manager, backend, context=ctx, runtime_key=KEY)
    tid = ctx.platform_specific["turn_token"]
    controller = manager.controller
    controller.im_client = SimpleNamespace(send_message=AsyncMock())
    controller.settings_manager = controller.sessions = controller.session_manager = SimpleNamespace()
    handler = controller.command_handler = CommandHandlers(controller)
    sh = controller.session_handler = SimpleNamespace(get_base_session_id=lambda _: SID)
    controller.resolve_agent_run_target = lambda _ctx, **kw: SimpleNamespace(workdir="/tmp")
    service = controller.agent_service = AgentService(controller)
    work = asyncio.create_task(asyncio.Event().wait())
    manager.in_flight[SID] = Turn(work, ctx, logical_turn_id=tid)
    hits = []
    agent = service.agents[backend] = _adapter(backend, monkeypatch, work, hits)
    try:
        with monkeypatch.context() as fault:
            if first in {"own_folder", "handoff"}:
                fault.setattr(controller, "resolve_agent_run_target", Mock(side_effect=TimeoutError()))
            elif first == "own_lock":
                fault.setattr(sh, "get_base_session_id", Mock(side_effect=RuntimeError("database is locked")))
            elif first == "own_handler":
                fault.setattr(handler, "handle_stop", AsyncMock(side_effect=RuntimeError()))
            elif first != "control":
                # Not every native protocol can express a refusal. Inject the
                # three negative answers at the common adapter boundary.
                async def negative(request):
                    if first == "raises":
                        raise ConnectionError()
                    if first == "hangs_then_no":
                        await asyncio.sleep(0.05)
                    request.stop_failure_reason = "refused"
                    return False

                fault.setattr(agent, "handle_stop", negative)
            answer = await manager.cancel(SID, person_stop=True, wait_for_interrupt=True)
        if first != "control":
            assert not answer["ok"] and answer["code"] in {"stop_unknown", "stop_failed"}
            assert not hits and not work.done()
            if first == "handoff":
                # Same Session and even the same agent object, but a different
                # runtime acquired it as we were resolving the second Stop.
                service._turn_gates[KEY] = SimpleNamespace(token="next", agent=agent)
                answer = await manager.cancel(SID, person_stop=True)
                assert not answer["ok"] and answer["code"] == "stop_unknown"
                assert not hits and not work.done()
                assert ctx.platform_specific["agent_runtime_turn_token"] == "runtime"
                return
            answer = await manager.cancel(SID, person_stop=True, wait_for_interrupt=True)
        await asyncio.sleep(0)
        assert answer["ok"] and len(hits) == 1 and work.cancelled()
        assert _turn(engine, tid)["control_receipt_outcome"] == "accepted"
        await manager.cancel(SID, person_stop=True)
        assert len(hits) == 1
    finally:
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)


@pytest.mark.parametrize("backend", ["opencode", "claude"])
async def test_session_handoff_while_waiting_for_the_adapter_lock(managers, monkeypatch, backend):
    manager, _, _, _, _ = managers
    ctx = _context()
    await _active(manager, backend, context=ctx, runtime_key=KEY)
    tid = ctx.platform_specific["turn_token"]
    old, successor = (asyncio.create_task(asyncio.Event().wait()) for _ in range(2))
    hits = []
    agent = _adapter(backend, monkeypatch, old, hits)
    manager.in_flight[SID] = Turn(old, ctx, logical_turn_id=tid)
    lock = agent._session_manager.get_session_lock(SID) if backend == "opencode" else agent._steering_lock(KEY)
    entered = asyncio.Event()

    async def signal(captured):
        entered.set()
        return await agent.handle_stop(SimpleNamespace(context=captured, base_session_id=SID, composite_session_id=KEY))

    try:
        manager.controller.command_handler.handle_stop.return_value = False
        assert not (await manager.cancel(SID, person_stop=True))["ok"]
        manager.controller.command_handler.handle_stop = signal
        async with lock:
            retry = asyncio.create_task(manager.cancel(SID, person_stop=True))
            await asyncio.wait_for(entered.wait(), 2)
            if backend == "opencode":
                agent._active_requests[SID] = successor
            else:
                new = _context()
                new.platform_specific["turn_token"] = "next"
                agent._pending_requests[KEY] = [SimpleNamespace(context=new)]
        assert not (await asyncio.wait_for(retry, 2))["ok"]
        assert not hits and not successor.done()
    finally:
        old.cancel()
        successor.cancel()
        await asyncio.gather(old, successor, return_exceptions=True)


@pytest.mark.parametrize("state,outcome", [("reconciling", "unknown"), ("interrupting", None), ("waiting_terminal", "accepted")])
async def test_restored_owner_after_restart(managers, state, outcome):
    manager, restarted, engine, _, _ = managers
    tid, _ = await _activate(manager)
    with engine.begin() as conn:
        conn.execute(session_turns.update().where(session_turns.c.id == tid).values(
            control_state=state, control_mode="stop_only", control_attempt_id="old", control_receipt_outcome=outcome))
    restarted._active_identity = manager._active_identity
    signal = restarted.controller.command_handler.handle_stop
    result = await restarted.cancel(SID, person_stop=True)
    assert result["ok"] and not result.get("joined_existing_interrupt")
    assert signal.await_count == (0 if outcome == "accepted" else 1)
    assert _turn(engine, tid)["control_receipt_outcome"] == "accepted"


async def test_press_during_a_failed_signal_is_not_a_retry(managers):
    manager, _, _, _, _ = managers
    await _activate(manager)
    entered, release = asyncio.Event(), asyncio.Event()

    async def stop(ctx):
        entered.set()
        await release.wait()
        return signal.await_count > 1

    signal = manager.controller.command_handler.handle_stop = AsyncMock(side_effect=stop)
    first = asyncio.create_task(manager.cancel(SID, person_stop=True))
    await asyncio.wait_for(entered.wait(), 2)
    await asyncio.sleep(0.01)
    # The first receipt lands during the second press's writer probe.
    async def probe():
        release.set()
        assert not (await first)["ok"]

    manager._probe_stop_writer = probe
    second = await manager.cancel(SID, person_stop=True)
    assert not second["ok"] and second["code"] == "stop_unknown"
    signal.assert_awaited_once()
    assert (await manager.cancel(SID, person_stop=True))["ok"] and signal.await_count == 2


@pytest.mark.parametrize("replacement", [None, "agent", "user"])
async def test_receipt_outlives_press_and_is_not_replayed(managers, monkeypatch, replacement):
    manager, _, engine, other, starts = managers
    tid, _ = await _activate(manager)
    monkeypatch.setattr(db, "SQLITE_BUSY_TIMEOUT_MS", 80)

    async def stop(ctx):
        hold()
        return True

    signal = manager.controller.command_handler.handle_stop = AsyncMock(side_effect=stop)
    with _writer(other) as (hold, released):
        if replacement:
            request = DeliveryRequest(SID, "p0", "next", source=replacement, author=replacement)
            with pytest.raises(OperationalError) as busy:
                await manager.deliver(request, context=_context())
            assert db._is_sqlite_busy(busy.value)
        else:
            assert (await manager.cancel(SID, person_stop=True))["interrupt_accepted"]
        row = _turn(engine, tid)
        assert not released.is_set() and row["control_state"] == "interrupting"
        assert not await manager._run_pending_interrupt(SID, tid)
        # One press while the receipt writer is blocked. Joining an accepted
        # signal is not enough when Stop must also supersede a replacement.
        answer = await asyncio.wait_for(manager.cancel(SID, person_stop=True), 1)
        assert not released.is_set()
        if replacement:
            assert not answer["ok"] and answer["code"] == "stop_unknown"
        else:
            assert answer["ok"]
    await _eventually(lambda: _turn(engine, tid)["control_receipt_outcome"] == "accepted")
    assert (await manager.cancel(SID, person_stop=True))["ok"]
    signal.assert_awaited_once()
    if replacement:
        delivery = _row(engine, row["control_successor_delivery_id"])
        assert delivery["state"] == ("retired" if replacement == "agent" else "queued")
        result = await manager._terminalize_durable_turn_async(tid, "canceled", settled_by="stopped")
        if result.get("successor_turn_id"):
            await manager._start_persisted_turn(result["successor_turn_id"])
        else:
            await manager._resume_post_terminal(SID)
        assert [text for _, text in starts] == (["primary"] if replacement == "agent" else ["primary", "next"])


async def test_stop_defers_workdir_check_before_signaling_the_program(managers, monkeypatch):
    from core.controller import Controller
    from tests.test_quota_continuation import _im_stop

    manager, _, engine, _, _ = managers
    await _activate(manager)
    signal = AsyncMock(return_value=True)
    _im_stop(manager, signal)
    controller = manager.controller
    controller.sqlite_engine = engine
    controller.resolve_agent_run_target = partial(Controller.resolve_agent_run_target, controller)
    # A silent volume must not hold up the interrupt, even without a cached target.
    probe = Mock(side_effect=TimeoutError())
    monkeypatch.setattr("core.services.agent_run_target.ensure_workdir", probe)
    assert (await manager.cancel(SID, person_stop=True))["ok"]
    probe.assert_not_called()
    signal.assert_awaited_once()


@pytest.mark.parametrize("accepted", [True, False])
async def test_recovery_can_still_settle_a_lost_terminal(managers, accepted):
    manager, _, engine, _, _ = managers
    tid, _ = await _activate(manager)

    async def stop(ctx):
        if signal.await_count == 1:
            if not accepted:
                raise TimeoutError("lookup failed")
            return True
        ctx.platform_specific["stop_failure_reason"] = "not_active"
        return False

    signal = manager.controller.command_handler.handle_stop = AsyncMock(side_effect=stop)
    await manager.cancel(SID, person_stop=True)
    assert await manager._run_pending_interrupt(SID, tid)
    assert _turn(engine, tid)["settled_by"] == "adapter_not_active"


@pytest.mark.parametrize("failure", ["exception", "plain_false", "interrupt_failed"])
async def test_failed_recovery_cannot_erase_acceptance(managers, failure):
    manager, _, engine, _, _ = managers
    tid, _ = await _activate(manager)

    async def stop(ctx):
        if signal.await_count == 1:
            return True
        if signal.await_count == 2:
            if failure == "exception":
                raise TimeoutError
            if failure == "interrupt_failed":
                ctx.platform_specific["stop_failure_reason"] = failure
        else:
            ctx.platform_specific["stop_failure_reason"] = "not_active"
        return False

    signal = manager.controller.command_handler.handle_stop = AsyncMock(side_effect=stop)
    assert (await manager.cancel(SID, person_stop=True))["ok"]
    assert await manager._run_pending_interrupt(SID, tid)
    assert (await manager.cancel(SID, person_stop=True))["ok"]
    assert signal.await_count == 2 and _turn(engine, tid)["control_receipt_outcome"] == "accepted"
    assert await manager._run_pending_interrupt(SID, tid)
    assert _turn(engine, tid)["settled_by"] == "adapter_not_active"


@pytest.mark.parametrize("first", ["replacement", "recovery", "person_input", "letter", "busy"])
async def test_accepted_interrupt_after_receipt_rollback(managers, first):
    manager, _, engine, other, starts = managers
    tid, _ = await _activate(manager)
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TRIGGER nor AFTER UPDATE ON session_turns "
                             "WHEN NEW.control_state='waiting_terminal' BEGIN SELECT RAISE(ABORT,'receipt'); END")
    with pytest.raises(IntegrityError, match="receipt"):
        if first == "recovery":
            _pending(engine, tid)
            await manager._run_pending_interrupt(SID, tid)
        else:
            request = DeliveryRequest(SID, "p0", "next")
            if first == "letter":
                request = DeliveryRequest(SID, "p0", "letter", source="agent", author="agent")
            await manager.deliver(request, context=_context())
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP TRIGGER nor")
    if first in {"person_input", "letter"}:
        # Nobody pressed Stop: acceptance alone must not retire or downgrade a P0.
        successor = _turn(engine, tid)["control_successor_turn_id"]
        result = await manager._terminalize_durable_turn_async(tid, "canceled", settled_by="stopped")
        assert result.get("successor_turn_id") == successor and successor
        await manager._start_persisted_turn(successor)
        assert starts == [(tid, "primary"), (successor, request.content)]
        return
    if first == "busy":
        with _writer(other) as (hold, released):
            hold()
            answer = await asyncio.wait_for(manager.cancel(SID, person_stop=True), 1)
            assert not released.is_set() and not answer["ok"] and answer["code"] == "stop_unknown"
    assert (await manager.cancel(SID, person_stop=True))["ok"]
    manager.controller.command_handler.handle_stop.assert_awaited_once()
    assert _turn(engine, tid)["control_receipt_outcome"] == "accepted"


@pytest.mark.parametrize("first", ["replacement", "reset"])
@pytest.mark.parametrize("busy", [False, True, "terminal_first"])
async def test_fresh_signal_belongs_to_the_person_not_the_failed_control(managers, first, busy):
    manager, _, engine, other, _ = managers
    tid, _ = await _activate(manager)
    manager.controller.command_handler.handle_stop.side_effect = [False, True]
    if first == "replacement":
        await manager.deliver(DeliveryRequest(SID, "p0", "next"), context=_context())
    else:
        await manager.cancel(SID, reset_turn_id=tid)
    if busy:
        if busy == "terminal_first":
            manager._record_early_stop = AsyncMock()
        with _writer(other) as (hold, released):
            hold()
            assert (await manager.cancel(SID, person_stop=True))["interrupt_accepted"]
            assert not released.is_set()
        if busy != "terminal_first":
            await _eventually(lambda: _turn(engine, tid)["control_receipt_outcome"] == "accepted")
    else:
        assert (await manager.cancel(SID, person_stop=True))["ok"]
    await manager._terminalize_durable_turn_async(tid, "canceled", settled_by="stopped")
    assert json.loads(_turn(engine, tid)["terminal_evidence_json"])["ending"]["cause"] == "person_stop"


async def test_failed_press_while_writer_stays_locked(managers, monkeypatch):
    manager, _, engine, other, _ = managers
    tid, _ = await _activate(manager)
    monkeypatch.setattr(db, "SQLITE_BUSY_TIMEOUT_MS", 80)
    signal = manager.controller.command_handler.handle_stop = AsyncMock(side_effect=[False, True])
    with _writer(other) as (hold, released):
        hold()
        result = await asyncio.wait_for(manager.cancel(SID, person_stop=True), 1)
        assert not released.is_set() and not result["ok"] and result["code"] == "stop_unknown"
        assert signal.await_count == 1
        assert (await asyncio.wait_for(manager.cancel(SID, person_stop=True), 1))["interrupt_accepted"]
        assert not released.is_set() and signal.await_count == 2
    await _eventually(lambda: _turn(engine, tid)["control_receipt_outcome"] == "accepted")
    assert signal.await_count == 2
