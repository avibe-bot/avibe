from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select, update

from core.session_turns import DeliveryRequest
from modules.agents.catalog import AGENT_BACKENDS
from storage import message_deliveries, messages_service
from storage.agent_session_rows import reserve_write_lock
from storage.db import create_sqlite_engine
from storage.models import message_deliveries as message_deliveries_table
from storage.models import (
    agent_events,
    agent_sessions,
    message_deliveries as message_deliveries_table,
    messages,
    session_turns,
)
from tests.backend_failure_retry_helpers import previous_process as _previous_process
from tests.backend_failure_retry_helpers import reserve_failure_retry, seed_failed_notice
from tests.test_session_delivery_fsm import _context, _fsm_schema_template, managers  # noqa: F401
from tests.test_ui_session_stream import _accepted_dispatch, _make_session, isolated_state  # noqa: F401
from tests.test_vibey_agent import published  # noqa: F401
from tests.ui_server_test_helpers import csrf_headers


def _with_vibey_recovery(controller, engine, tmp_path, jobs):
    """The registered Vibey adapter over ``jobs`` and its single recovery owner, as at startup."""
    from core.agent_core.messages import text
    from core.agent_core.tools.base import ToolResult
    from core.agent_core.tools.bash import settle_in_foreground
    from modules.agents.vibey import VibeyAgent
    from modules.agents.vibey.recovery import VibeyRecovery
    from modules.agents.vibey.tools import ToolSuite

    async def handed_over(_call, _job_id, _status, watch_id):
        return ToolResult((text(f"Command is still running and is now Watch {watch_id}."),))

    suite = ToolSuite(
        jobs=jobs, create_tools=lambda *_args: [], render_recovered=handed_over,
        find_job=lambda call: "job_1" if call.tool_call_id == "call_bash" else None,
        wait_recovered=lambda call, job_id, stop: settle_in_foreground(jobs, call, job_id, stop=stop),
    )
    controller.agent_service.agents["vibey"] = VibeyAgent(
        controller, engine=engine, tool_suite=suite, state_dir=tmp_path / "agent_core"
    )
    controller.vibey_recovery = VibeyRecovery(controller)


def _accepted_turn(tmp_path, *, backend, delivery="ready", native_message_id=None, jobs=None):
    """One accepted Turn through the real Delivery owner, notice dispatcher, and storage.

    With ``jobs``, startup also runs Vibey's own recovery pass first, over those jobs."""
    from core.message_dispatcher import ConsolidatedMessageDispatcher
    from core.session_turns import SessionTurnManager
    from tests.scenario_harness.message_delivery import MessageDeliveryController
    from tests.test_internal_server import _bind_test_native_start

    _scope_id, session_id = _make_session(tmp_path, agent_backend=backend)
    engine = create_sqlite_engine()
    controller = MessageDeliveryController(platform="avibe")
    controller.config.language = "zh"

    def context(sid):
        value = _context(sid)
        value.platform_specific["agent_session_target"]["agent_backend"] = backend
        return value

    manager = SessionTurnManager(controller, build_context=context)
    manager._engine = engine
    controller.session_turns = manager
    dispatcher = ConsolidatedMessageDispatcher(controller)
    controller.emit_agent_message = dispatcher.emit_agent_message
    if jobs is not None:
        _with_vibey_recovery(controller, engine, tmp_path, jobs)
    if delivery == "send_failed":
        controller.im_client.send_message = AsyncMock(side_effect=[OSError("transport offline"), "msg-recovered"])
    starts, contexts = [], []

    async def accepted(sid, ctx, text, **_kwargs):
        starts.append((sid, text))
        contexts.append(ctx)
        _bind_test_native_start(engine, ctx)

    manager._run = accepted
    original = asyncio.run(manager.deliver(
        DeliveryRequest(
            session_id=session_id, priority="p3", content="完成剩余工作，不要重复提交",
            **({"platform": "slack", "native_message_id": native_message_id} if native_message_id else {}),
        ),
        context=context(session_id),
    ))
    starts.clear()
    contexts.clear()
    return SimpleNamespace(
        manager=manager, engine=engine, session_id=session_id, turn_id=str(original.turn_id),
        context=context, starts=starts, contexts=contexts, delivery=delivery,
    )


def _restart(turn, before_restart=None):
    """``before_restart(engine, session_id, turn_id)`` writes what the previous process
    and the startup steps before Turn recovery left behind."""
    import secrets

    from core import restart_resume

    if before_restart is not None:
        before_restart(turn.engine, turn.session_id, turn.turn_id)
    restart_resume.PROCESS_TOKEN = secrets.token_hex(8)  # a new process starts
    turn.manager._active_identity = lambda *_args: None
    turn.manager._transport_can_deliver = lambda _platform: turn.delivery != "unready"
    recovery = getattr(turn.manager.controller, "vibey_recovery", None)

    async def startup():
        # The controller's order: Vibey's T2 pass, then Turn recovery of every Session.
        if recovery is not None:
            assert await recovery.start() == []
        await turn.manager.recover_durable_delivery_state(service_restart=True)

    asyncio.run(startup())


def _notices(engine, session_id):
    with engine.connect() as conn:
        return [
            row for row in messages_service.list_session_messages(conn, session_id=session_id)["messages"]
            if row["type"] == "notify"
        ]


def _restart_failure_notice(tmp_path, *, backend, delivery="ready", before_restart=None, jobs=None):
    """Recover an accepted Turn through the real notice dispatcher and storage."""
    cut = _accepted_turn(tmp_path, backend=backend, delivery=delivery, jobs=jobs)
    manager, engine, session_id = cut.manager, cut.engine, cut.session_id
    _restart(cut, before_restart)
    assert cut.starts == []
    if delivery != "ready":
        assert _notices(engine, session_id) == []
        assert asyncio.run(manager.notify_transport_ready("avibe")) == 1
    with engine.connect() as conn:
        turn = message_deliveries.get_turn(conn, cut.turn_id)
    notices = _notices(engine, session_id)
    assert turn["terminal_evidence_kind"] == "restart_runtime_missing"
    assert turn["start_receipt_outcome"] == "accepted"
    assert len(notices) == 1
    notice = notices[0]
    assert "服务在它运行期间重启" in notice["text"]
    assert notice["metadata"]["event"] == "backend_failure"
    assert notice["metadata"]["turn_id"] == turn["id"]
    assert notice["metadata"]["failure_id"] == f"turn:{turn['id']}"
    assert notice["metadata"]["backend"] == backend
    assert notice["metadata"]["detached"] is False
    assert notice["metadata"]["replayed"] is True
    # Neither another recovery pass nor another readiness hook emits a duplicate.
    asyncio.run(manager.recover_durable_delivery_state(session_id, service_restart=True))
    assert asyncio.run(manager.notify_transport_ready("avibe")) == 0
    return session_id, notice


@pytest.mark.parametrize("backend", ["claude", "codex"])
@pytest.mark.parametrize("delivery", ["ready", "unready", "send_failed"])
def test_restart_notice_retries_through_web_and_controller(isolated_state, tmp_path, monkeypatch, backend, delivery):
    """MESSAGE-DELIVERY-030: restart -> persisted notice -> Web -> one continuation."""
    import httpx
    from core import internal_server
    from tests.test_internal_server import _bind_test_native_start, _build_controller_double
    from vibe import ui_server

    session_id, notice = _restart_failure_notice(tmp_path, backend=backend, delivery=delivery)
    engine = create_sqlite_engine()
    controller = _build_controller_double()
    internal_app = internal_server.create_app(controller)
    manager = controller.session_turns
    starts = []

    async def capture_run(sid, context, text, *, logical_turn_id=None, **_kwargs):
        starts.append((sid, text))
        _bind_test_native_start(engine, context)
        manager._terminalize_durable_turn(
            logical_turn_id, "completed", settled_by="terminal_result", evidence_kind="test_terminal",
        )

    manager._run = capture_run
    transport = httpx.ASGITransport(app=internal_app)

    async def dispatch(payload):
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as internal:
            response = await internal.post("/internal/dispatch_async", json=payload)
        return {"status_code": response.status_code, "body": response.json()}

    monkeypatch.setattr("vibe.internal_client.dispatch_async", dispatch)
    client = ui_server.app.test_client()
    headers = csrf_headers(client)
    draft = client.put(
        f"/api/sessions/{session_id}/draft", headers=headers,
        json={"text": "未发送的草稿", "expected_updated_at": None},
    ).get_json()["draft"]
    url = f"/api/sessions/{session_id}/messages"
    first = client.post(url, json={"retry_for": notice["id"], "text": "repeat everything"}, headers=headers)
    duplicate = client.post(url, json={"retry_for": notice["id"]}, headers=headers)
    assert first.status_code == duplicate.status_code == 201
    assert first.get_json()["id"] == duplicate.get_json()["id"]
    assert first.get_json()["draft"] == draft
    assert first.get_json()["draft_advanced"] is False
    assert first.get_json()["retry_notice"]["content"]["failure_retry"]["state"] == "accepted"
    assert starts == [(session_id, "continue")]
    with engine.connect() as conn:
        reloaded = messages_service.get_message(conn, notice["id"])
    assert reloaded["text"] == notice["text"]
    assert reloaded["content"]["failure_retry"]["state"] == "accepted"


def _request_stop(engine, _session_id, turn_id):
    """The user pressed Stop as the service went down."""
    with engine.begin() as conn:
        turn = message_deliveries.get_turn(conn, turn_id)
        assert message_deliveries.cas_turn(
            conn, turn_id, expected_version=int(turn["version"]), expected_states=("active",),
            values={"control_mode": "stop_only"},
        )


def _then(*steps):
    def run(engine, session_id, turn_id):
        for step in steps:
            step(engine, session_id, turn_id)

    return run


def _deliveries(engine, session_id):
    with engine.connect() as conn:
        return conn.execute(
            select(message_deliveries_table.c.id).where(message_deliveries_table.c.session_id == session_id)
        ).scalars().all()


def _respond(engine, session_id, turn_id):
    """The rerun answered: one more model response (a tool call and its result) in the Turn."""
    from core.agent_core.messages import ToolCallBlock, ToolResultMessage, text
    from storage.agent_transcript import SQLiteTranscriptStore
    from tests.agent_core.fakes import assistant

    store = SQLiteTranscriptStore(engine)

    async def respond():
        call = ToolCallBlock(id="call_read", name="read", arguments={"path": "notes.md"})
        await store.append_response(session_id, assistant("", calls=(call,)), final=False, turn_id=turn_id)
        await store.append_tool_result(
            session_id, ToolResultMessage(tool_call_id=call.id, tool_name=call.name, content=(text("x"),)), details={}
        )

    asyncio.run(respond())


@pytest.mark.parametrize("step", ["model", "tool", "handover", "partial", "running", "final"])
def test_restart_reruns_a_cut_vibey_turn_in_place_without_a_notice(isolated_state, tmp_path, step):
    """MESSAGE-DELIVERY-327 / MESSAGE-DELIVERY-330 / MESSAGE-DELIVERY-333: the same Turn reruns as a
    transcript resume of itself, with the Agent it ran with: no Delivery, no successor Turn, no
    notice. A committed handover does not stop it, a command still running is left to it, not
    handed over at startup, a failed stream's partial text is not a final reply, and a committed
    final reruns too, for its own end to deliver it. The Agent and request are the ones its
    native start recorded, the Agent found by id, even when it was cut before its first response or
    renamed since."""
    from core.agent_core.tools.base import JobStatus
    from tests.agent_core.fakes import FakeJobHost

    jobs = None
    if step == "running":
        jobs = FakeJobHost()
        jobs.states["job_1"] = JobStatus("running")
    from core.vibe_agents import VibeAgent

    cut = _accepted_turn(tmp_path, backend="vibey", jobs=jobs)
    before = _deliveries(cut.engine, cut.session_id)
    agents = {
        f"agt_{name}": VibeAgent(id=f"agt_{name}", name=name, normalized_name=name, backend="vibey")
        for name in ("worker", "reviewer")
    }
    cut.manager.controller.vibe_agent_store = SimpleNamespace(
        get=lambda name: next((agent for agent in agents.values() if agent.name == name), None),
        get_by_id=agents.get,
    )
    # The Vibey run's native start, as its adapter accepts it: it names the Agent it runs with.
    cut.manager.controller._session_id_from_context = lambda ctx: (ctx.platform_specific or {}).get(
        "agent_session_id"
    )
    accepted = cut.context(cut.session_id)
    execution = {
        "agent_id": "agt_worker", "agent_name": "worker", "model": "model-accepted",
        "reasoning_effort": "high", "system_prompt": "Review carefully.",
    }
    accepted.platform_specific.update(
        {"turn_token": cut.turn_id, "agent_session_id": cut.session_id, "vibey_execution": execution}
    )
    cut.manager.on_native_start(
        accepted, backend="vibey", runtime_key=f"runtime:{cut.turn_id}", runtime_turn_id=f"runtime-turn:{cut.turn_id}"
    )

    def switch_agent(engine, session_id, _turn_id):
        # The Session moved to another Vibey Agent while the Turn ran: that reaches the next Turn.
        # The Turn's own Agent was renamed meanwhile; its id still finds it.
        with engine.begin() as conn:
            conn.execute(update(agent_sessions).where(agent_sessions.c.id == session_id).values(agent_name="reviewer"))
        agents["agt_worker"] = VibeAgent(id="agt_worker", name="builder", normalized_name="builder", backend="vibey")

    rotate, rotated_on_loop = message_deliveries.rotate_restart_generation, []

    def rotate_where(*args, **kwargs):
        try:
            asyncio.get_running_loop()
            rotated_on_loop.append(True)
        except RuntimeError:
            rotated_on_loop.append(False)
        return rotate(*args, **kwargs)

    message_deliveries.rotate_restart_generation = rotate_where
    try:
        _restart(cut, _then(_previous_process(step), switch_agent))
    finally:
        message_deliveries.rotate_restart_generation = rotate
    # Its writer transaction takes SQLite's write lock: off the controller loop.
    assert rotated_on_loop == [False]

    if jobs is not None:
        assert jobs.watches == {}
        with cut.engine.connect() as conn:
            assert not conn.execute(
                select(agent_events.c.id).where(
                    agent_events.c.session_id == cut.session_id, agent_events.c.event_type == "tool_result"
                )
            ).first()
    # Started once, as a transcript resume of the cut Turn itself: no input, nothing replayed.
    assert cut.starts == [(cut.session_id, "")]
    [started] = cut.contexts
    assert started.platform_specific["turn_token"] == cut.turn_id
    assert started.platform_specific["vibey_resume"] is True
    assert started.platform_specific["vibey_source_turn_id"] == cut.turn_id
    assert started.platform_specific["delivery_id"] == before[0]
    assert (started.platform_specific["vibe_agent_name"], started.platform_specific["vibe_agent_id"]) == (
        "builder", "agt_worker",
    )
    # With the request it was accepted with: Agent settings edited since reach the next Turn.
    assert started.platform_specific["vibey_execution"] == execution
    assert _deliveries(cut.engine, cut.session_id) == before
    with cut.engine.connect() as conn:
        turn = message_deliveries.get_turn(conn, cut.turn_id)
        users = [
            row for row in messages_service.list_session_messages(conn, session_id=cut.session_id)["messages"]
            if row["type"] == "user"
        ]
    assert (turn["state"], turn["start_receipt_outcome"]) == ("active", "accepted")
    assert json.loads(turn["start_receipt_json"])["restart_streak"] == 1
    assert _notices(cut.engine, cut.session_id) == []
    assert [row["text"] for row in users] == ["完成剩余工作，不要重复提交"]


def _switch_off_vibey(engine, session_id, _turn_id):
    with engine.begin() as conn:
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == session_id).values(agent_backend="claude"))


def _archive(engine, session_id, _turn_id):
    with engine.begin() as conn:
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == session_id).values(status="archived"))


@pytest.mark.parametrize(
    "case",
    [
        "qualifies", "unready", "final_again", "stop", "switched", "archived", "agent_gone", "agent_unknown",
        "bound", "reset",
    ],
)
def test_a_cut_vibey_turn_that_no_longer_qualifies_keeps_the_restart_notice(isolated_state, tmp_path, case):
    """MESSAGE-DELIVERY-329: Stop, an Agent off Vibey, an archived Session, the Agent that ran the
    Turn no longer on Vibey or named nowhere (another Agent never continues its work), or the third
    restart in a row with no committed model response keep today's settlement and notice. A response
    the rerun committed resets that streak. A Turn whose final was committed stays open until its
    rerun ends it, so another restart before then reruns it again (MESSAGE-DELIVERY-333). A rerun
    waits for the surface it delivers to, as its notice would (MESSAGE-DELIVERY-327)."""
    from core.vibe_agents import VibeAgent

    cut = _accepted_turn(tmp_path, backend="vibey", delivery="unready" if case == "unready" else "ready")
    if case in {"agent_gone", "agent_unknown"}:
        # The Turn ran with ``worker``, archived since; the Session now selects ``reviewer``.
        agents = {
            "agt_worker": VibeAgent(
                id="agt_worker", name="worker", normalized_name="worker", backend="vibey",
                archived_at="2026-10-18T00:00:00Z",
            ),
            "agt_reviewer": VibeAgent(id="agt_reviewer", name="reviewer", normalized_name="reviewer", backend="vibey"),
        }
        cut.manager.controller.vibe_agent_store = SimpleNamespace(
            get=lambda name: next((agent for agent in agents.values() if agent.name == name), None),
            get_by_id=agents.get,
        )
    before = {
        "stop": _then(_previous_process("tool"), _request_stop),
        "switched": _then(_previous_process("tool"), _switch_off_vibey),
        "archived": _then(_previous_process("tool"), _archive),
        # An older release accepted it (no recorded request) and it was cut before any response.
        "agent_unknown": _previous_process("model"),
        "final_again": _previous_process("final"),
    }.get(case, _previous_process("tool"))
    _restart(cut, before)
    if case in {"bound", "reset"}:
        # The rerun dies before the model answers, twice; the third restart is the bound.
        _restart(cut, _respond if case == "reset" else None)
        _restart(cut)
    if case == "final_again":
        # The process dies again before the rerun ended the Turn.
        _restart(cut)
    if case == "unready":
        # Held, open, until its transport can deliver; the ready callback starts it.
        assert cut.starts == [] and _notices(cut.engine, cut.session_id) == []
        cut.manager._transport_can_deliver = lambda _platform: True
        assert asyncio.run(cut.manager.notify_transport_ready("avibe")) == 0

    reran = case in {"qualifies", "unready", "final_again", "reset"}
    assert len(cut.starts) == {"qualifies": 1, "unready": 1, "final_again": 2, "reset": 3, "bound": 2}.get(case, 0)
    with cut.engine.connect() as conn:
        turn = message_deliveries.get_turn(conn, cut.turn_id)
    if reran:
        assert turn["state"] == "active"
        assert json.loads(turn["start_receipt_json"])["restart_streak"] == (2 if case in {"reset", "final_again"} else 1)
        assert _notices(cut.engine, cut.session_id) == []
        return
    assert (turn["terminal_outcome"], turn["settled_by"]) == ("failed", "no_terminal_result")
    assert turn["terminal_evidence_kind"] == "restart_runtime_missing"
    if case != "archived":
        [notice] = _notices(cut.engine, cut.session_id)
        assert notice["metadata"]["turn_id"] == cut.turn_id


def _hold_restart_recovery_retry(manager):
    """Keep an armed restart-recovery retry waiting on its own wake, never a timer."""
    manager.RESTART_RECOVERY_RETRY_DELAYS = (None,)
    manager.RESTART_RECOVERY_RETRY_PERIOD = None


def _wake_restart_recovery_retry(manager, session_id):
    """Release the armed restart-recovery retry for ``session_id`` and return its Task."""
    task = manager._restart_recovery_retries.get(session_id)
    assert task is not None and not task.done()
    _loop, wake = manager._restart_recovery_wakes[session_id]
    wake.set()
    return task


@pytest.mark.parametrize("then", ["rerun", "stopped"])
def test_a_turn_waiting_for_its_steer_keeps_its_running_command_for_the_rerun(
    isolated_state, tmp_path, then
):
    """MESSAGE-DELIVERY-330: while the Turn waits open for a steer receipt startup could not
    materialize, its running command stays with it: the retry only recovers again, and the rerun
    gets the command, with no handover in between. A Turn a Stop was asked of never reruns, so it
    does not wait for the steer: it settles with the notice at once and its command ends
    (MESSAGE-DELIVERY-329)."""
    from core.agent_core.tools.base import JobStatus
    from tests import hang_guard
    from tests.agent_core.fakes import FakeJobHost

    jobs = FakeJobHost()
    jobs.states["job_1"] = JobStatus("running")
    cut = _accepted_turn(tmp_path, backend="vibey", jobs=jobs)
    _hold_restart_recovery_retry(cut.manager)
    _previous_process("running")(cut.engine, cut.session_id, cut.turn_id)
    with cut.engine.begin() as conn:
        # A steer the dead run accepted, its receipt recorded and the Delivery not materialized.
        steer = message_deliveries.insert_delivery(
            conn, delivery_id=message_deliveries.new_delivery_id(), session_id=cut.session_id, priority="p1",
            state="reserved", dispatch_text="也看一下告警",
            snapshot=message_deliveries.message_snapshot(
                scope_id=None, session_id=cut.session_id, platform="avibe", author="user", source="user",
                text="也看一下告警",
            ),
        )
        turn = message_deliveries.get_turn(conn, cut.turn_id)
        opened = message_deliveries.open_steer_attempt(
            conn, steer["id"], expected_version=int(steer["version"]), turn_id=cut.turn_id,
            attempt_id="atm_steer", expected_native_turn_id=turn["native_turn_id"],
        )
        assert message_deliveries.mark_attempt_receipt(
            conn, steer["id"], expected_version=int(opened["version"]), outcome="accepted", receipt={},
        )
    finish, lost = cut.manager._finish_steer, []

    async def lost_once(*args, **kwargs):
        if not lost:
            lost.append(args[0])
            return SimpleNamespace(state="reconciling_steer")  # its CAS was lost
        return await finish(*args, **kwargs)

    cut.manager._finish_steer = lost_once
    cut.manager._active_identity = lambda *_args: None
    if then == "stopped":
        _request_stop(cut.engine, cut.session_id, cut.turn_id)

    async def startup():
        assert await cut.manager.controller.vibey_recovery.start() == []
        await cut.manager.recover_durable_delivery_state(service_restart=True)
        assert cut.starts == [] and lost and jobs.watches == {}
        if then == "stopped":
            assert cut.session_id not in cut.manager._restart_recovery_retries
            with cut.engine.connect() as conn:
                turn = message_deliveries.get_turn(conn, cut.turn_id)
            assert (turn["state"], turn["terminal_evidence_kind"]) == ("terminal", "restart_runtime_missing")
            assert jobs.killed == ["job_1"] and len(_notices(cut.engine, cut.session_id)) == 1
            return
        _wake_restart_recovery_retry(cut.manager, cut.session_id)
        await hang_guard.until(lambda: cut.starts, "restart recovery retry to rerun the Turn")

    asyncio.run(startup())
    if then == "stopped":
        assert cut.starts == [] and jobs.watches == {}
        return

    assert cut.starts == [(cut.session_id, "")]
    assert jobs.watches == {}
    with cut.engine.connect() as conn:
        assert message_deliveries.get_delivery(conn, steer["id"])["turn_id"] == cut.turn_id


def test_a_stop_ends_the_command_of_a_turn_held_for_its_rerun_at_once(isolated_state, tmp_path):
    """MESSAGE-DELIVERY-330: a cut Turn held open for its rerun (its transport not ready yet) has
    no runtime for a Stop to reach, so the Stop settles it directly; its retry wakes at once and
    T2 ends the surviving command, as the Stop would have live, without waiting out its delay."""
    from core.agent_core.tools.base import JobStatus
    from tests.agent_core.fakes import FakeJobHost

    jobs = FakeJobHost()
    jobs.states["job_1"] = JobStatus("running")
    cut = _accepted_turn(tmp_path, backend="vibey", delivery="unready", jobs=jobs)
    _previous_process("running")(cut.engine, cut.session_id, cut.turn_id)
    cut.manager._active_identity = lambda *_args: None
    cut.manager._transport_can_deliver = lambda _platform: False

    async def startup_then_stop():
        assert await cut.manager.controller.vibey_recovery.start() == []
        await cut.manager.recover_durable_delivery_state(service_restart=True)
        # Held: the command stays with the Turn.
        assert cut.starts == [] and jobs.killed == [] and jobs.watches == {}
        cut.manager._terminalize_durable_turn(
            cut.turn_id, "canceled", settled_by="adapter_not_active", evidence_kind="stop_not_active"
        )
        for _ in range(50):
            if jobs.killed:
                break
            await asyncio.sleep(0.02)

    asyncio.run(startup_then_stop())

    assert jobs.killed == ["job_1"] and jobs.watches == {} and cut.starts == []


def test_concurrent_recovery_passes_rerun_a_cut_turn_once(isolated_state, tmp_path):
    """MESSAGE-DELIVERY-327: two recovery passes over the same cut Turn (a held rerun's transport
    callback and its retry) both decide to rerun it; one rotates and reruns it, and the other,
    whose rotation lands after that rerun bound its generation, releases nothing and starts
    nothing."""
    import threading

    cut = _accepted_turn(tmp_path, backend="vibey")
    _previous_process("tool")(cut.engine, cut.session_id, cut.turn_id)
    bound, calls, lock = threading.Event(), [], threading.Lock()
    observed = threading.Barrier(2, timeout=5)
    sequence = []
    rotate = cut.manager._rotate_for_rerun

    def second_after_the_first_bound(turn_id, attempt_id, version):
        with lock:
            calls.append((turn_id, attempt_id, version))
            number = len(calls)
            sequence.append(f"pass={number}:observed=rerun:{turn_id}@{version}")
        observed.wait()  # both real decisions have been read, neither writer has run
        if number == 2:
            assert bound.wait(5), " -> ".join(sequence)
        claimed = rotate(turn_id, attempt_id, version)
        with lock:
            sequence.append(f"pass={number}:claim={claimed}")
        return claimed

    async def accepted(sid, ctx, text, **_kwargs):
        # The rerun's native start binds this process's generation, as Vibey's does.
        cut.starts.append((sid, text))
        cut.manager.on_native_start(
            ctx, backend="vibey", runtime_key=f"runtime:{sid}", runtime_turn_id=f"runtime-turn:{sid}"
        )
        sequence.append(f"rerun={cut.turn_id}:runtime-turn:{sid}")
        bound.set()

    cut.manager.controller._session_id_from_context = lambda ctx: (ctx.platform_specific or {}).get(
        "agent_session_id"
    )
    cut.manager._rotate_for_rerun = second_after_the_first_bound
    cut.manager._run = accepted
    cut.manager._active_identity = lambda *_args: None
    cut.manager._transport_can_deliver = lambda _platform: True

    async def two_passes():
        await asyncio.gather(
            *(cut.manager.recover_durable_delivery_state(cut.session_id, service_restart=True) for _ in range(2))
        )

    asyncio.run(two_passes())

    assert len(calls) == 2 and cut.starts == [(cut.session_id, "")], " -> ".join(sequence)
    assert calls[0] == calls[1], " -> ".join(sequence)
    with cut.engine.connect() as conn:
        turn = message_deliveries.get_turn(conn, cut.turn_id)
    assert turn["state"] == "active" and turn["runtime_key"] == f"runtime:{cut.session_id}"


def test_later_recovery_pass_skips_a_bound_live_rerun(isolated_state, tmp_path, monkeypatch):
    """MESSAGE-DELIVERY-327: a second pass reads the already-bound generation of a live rerun."""
    from core.run_settlement import SETTLED_BY_TERMINAL_RESULT
    from core.services.dispatch import TurnDispatchOutcome
    from tests import hang_guard

    cut = _accepted_turn(tmp_path, backend="vibey")
    _previous_process("tool")(cut.engine, cut.session_id, cut.turn_id)
    manager = cut.manager
    del manager._run  # undo the seed fixture's fake; recovery must publish its own runner
    manager._active_identity = lambda *_args: None  # exercise the runner fence, not adapter discovery
    manager._transport_can_deliver = lambda _platform: True
    manager.controller.set_agent_status = lambda *_args: None
    manager.controller._session_id_from_context = lambda ctx: ctx.platform_specific["agent_session_id"]
    sequence, dispatches = [], []

    def snapshot():
        with cut.engine.connect() as conn:
            row = message_deliveries.get_turn(conn, cut.turn_id)
        return row["version"], row["runtime_turn_id"]

    async def recover():
        bound, release = asyncio.Event(), asyncio.Event()
        runners = set()

        async def dispatch(_controller, ctx, _text, **_kwargs):
            task = asyncio.current_task()
            dispatches.append(ctx.platform_specific["turn_token"])
            live = manager.in_flight.get(cut.session_id)
            sequence.append(f"dispatch={len(dispatches)} in_flight={live is not None and live.task is task}")
            manager.on_native_start(
                ctx, backend="vibey", runtime_key="rerun-runtime", runtime_turn_id="rerun-native"
            )
            bound.set()
            await release.wait()
            return TurnDispatchOutcome(None, SETTLED_BY_TERMINAL_RESULT, True)

        monkeypatch.setattr("core.session_turns.dispatch_turn_with_outcome", dispatch)
        try:
            sequence.append(f"pass=1 before={snapshot()}")
            first = await manager.recover_durable_delivery_state(cut.session_id, service_restart=True)
            runner = manager.in_flight[cut.session_id]
            runners.add(runner.task)
            await hang_guard.within(bound.wait(), "first rerun to bind its native generation")
            before = snapshot()
            sequence.append(f"pass=1 recovered={first} bound={before}; pass=2 in_flight={not runner.task.done()}")
            assert before[1] == "rerun-native" and not runner.task.done(), " -> ".join(sequence)
            later = await manager.recover_durable_delivery_state(cut.session_id, service_restart=True)
            projected = manager.in_flight.get(cut.session_id)
            if projected is not None:
                runners.add(projected.task)
            after = snapshot()
            sequence.append(f"pass=2 recovered={later} after={after} same_runner={projected is runner}")
        finally:
            release.set()
            if runners:
                await asyncio.gather(*runners)
        assert dispatches == [cut.turn_id], " -> ".join(sequence)
        assert later == [] and after == before and projected is runner, " -> ".join(sequence)

    asyncio.run(recover())


@pytest.mark.parametrize("stop", [False, True], ids=["bound", "stop_after_bind"])
def test_recovery_delayed_by_steer_cannot_replace_or_fail_live_rerun(isolated_state, tmp_path, monkeypatch, stop):
    """MESSAGE-DELIVERY-327/329: a pass already past owner discovery resumes after another binds."""
    from core import restart_resume
    from core.run_settlement import SETTLED_BY_TERMINAL_RESULT
    from core.services.dispatch import TurnDispatchOutcome
    from tests import hang_guard

    cut = _accepted_turn(tmp_path, backend="vibey")
    _previous_process("tool")(cut.engine, cut.session_id, cut.turn_id)
    manager, sid, tid = cut.manager, cut.session_id, cut.turn_id
    del manager._run  # publish the real runner, as in the sequential case above
    manager._active_identity = lambda *_: None
    manager._transport_can_deliver = lambda _: True
    manager.controller.set_agent_status = lambda *_: None
    manager.controller._session_id_from_context = lambda ctx: ctx.platform_specific["agent_session_id"]
    steer, recover_cut = manager._recover_steer_attempts, manager._recover_restart_cut_vibey_turn

    async def exercise():
        paused, resume, bound, release = (asyncio.Event() for _ in range(4))
        outcomes = []

        async def pause_first(*args, **kwargs):
            if kwargs.get("target_turn_id") == tid and not paused.is_set():
                paused.set()
                await resume.wait()
            return await steer(*args, **kwargs)

        async def record_outcome(*args):
            outcome = await recover_cut(*args)
            outcomes.append(outcome)
            return outcome

        async def dispatch(_controller, ctx, text, **_kwargs):
            cut.starts.append((sid, text))
            manager._active_identity = lambda *_: (tid, "native")
            manager.on_native_start(ctx, backend="vibey", runtime_key="rk", runtime_turn_id="rt")
            bound.set()
            await release.wait()
            return TurnDispatchOutcome(None, SETTLED_BY_TERMINAL_RESULT, True)

        monkeypatch.setattr(manager, "_recover_steer_attempts", pause_first)
        monkeypatch.setattr(manager, "_recover_restart_cut_vibey_turn", record_outcome)
        monkeypatch.setattr("core.session_turns.dispatch_turn_with_outcome", dispatch)
        delayed = asyncio.create_task(manager.recover_durable_delivery_state(sid, service_restart=True))
        await hang_guard.within(paused.wait(), "overlapping pass to reach steer reconciliation")
        await manager.recover_durable_delivery_state(sid, service_restart=True)
        runner = manager.in_flight[sid]
        try:
            await hang_guard.within(bound.wait(), "new generation to bind")
            if stop:
                _request_stop(cut.engine, sid, tid)
            with cut.engine.connect() as conn:
                before = message_deliveries.get_turn(conn, tid)
                assert restart_resume.restart_resume_plan(conn, before) == ("unavailable" if stop else "rerun")
            assert message_deliveries.restart_receipt(before)["restart_process"] == restart_resume.PROCESS_TOKEN
            if not stop:
                # A version check alone would let this writer erase the new generation.
                assert not await asyncio.to_thread(
                    manager._rotate_for_rerun, tid, before["start_attempt_id"], before["version"],
                )
            resume.set()
            assert await delayed == []
            assert outcomes == ["rerun", "live"]
            with cut.engine.connect() as conn:
                after = message_deliveries.get_turn(conn, tid)
            assert after["version"] == before["version"] and after["state"] == "active"
            assert (after["runtime_key"], after["runtime_turn_id"], after["native_turn_id"]) == ("rk", "rt", "native")
            assert manager.in_flight[sid] is runner and not runner.task.done()
            assert cut.starts == [(sid, "")]
        finally:
            resume.set()
            release.set()
            await asyncio.gather(delayed, runner.task)

    asyncio.run(exercise())


def test_restart_retry_is_armed_only_after_status_projection(isolated_state, tmp_path, monkeypatch):
    """MESSAGE-DELIVERY-327: the pass waiting for a steer must finish before its own retry."""
    import threading

    from tests import hang_guard

    cut = _accepted_turn(tmp_path, backend="vibey")
    _previous_process("tool")(cut.engine, cut.session_id, cut.turn_id)
    manager, sid = cut.manager, cut.session_id
    _hold_restart_recovery_retry(manager)
    manager._active_identity = lambda *_: None
    wait = AsyncMock(return_value="wait")
    monkeypatch.setattr(manager, "_recover_restart_cut_vibey_turn", wait)
    project = manager.project_durable_agent_status
    entered, release = threading.Event(), threading.Event()

    def paused_projection():
        entered.set()
        hang_guard.wait(release, "release status projection")
        return project()

    monkeypatch.setattr(manager, "project_durable_agent_status", paused_projection)

    async def exercise():
        recovery = asyncio.create_task(manager.recover_durable_delivery_state(sid, service_restart=True))
        try:
            await asyncio.to_thread(hang_guard.wait, entered, "trailing status projection")
            wait.assert_awaited_once()
            assert not recovery.done() and sid not in manager._restart_recovery_retries
        finally:
            release.set()
        await recovery
        retry = manager._restart_recovery_retries[sid]
        assert not retry.done()
        retry.cancel()
        await asyncio.gather(retry, return_exceptions=True)

    asyncio.run(exercise())


def test_a_rerun_whose_setup_fails_is_retried_not_settled(isolated_state, tmp_path):
    """MESSAGE-DELIVERY-327: a transient failure setting the rerun up (its routing context, here)
    is not the Turn's: the Turn stays open, recovery retries and reruns it, and the restart counts
    once in its streak."""
    from tests import hang_guard

    cut = _accepted_turn(tmp_path, backend="vibey")
    _hold_restart_recovery_retry(cut.manager)
    _previous_process("tool")(cut.engine, cut.session_id, cut.turn_id)
    build, failed = cut.manager._delivery_context, []

    def locked_once(session_id):
        if not failed:
            failed.append(session_id)
            raise RuntimeError("database is locked")
        return build(session_id)

    cut.manager._delivery_context = locked_once
    cut.manager._active_identity = lambda *_args: None

    async def startup():
        await cut.manager.recover_durable_delivery_state(service_restart=True)
        assert cut.starts == [] and failed and _notices(cut.engine, cut.session_id) == []
        _wake_restart_recovery_retry(cut.manager, cut.session_id)
        await hang_guard.until(lambda: cut.starts, "restart recovery retry to rerun the Turn")

    asyncio.run(startup())

    assert cut.starts == [(cut.session_id, "")]
    with cut.engine.connect() as conn:
        turn = message_deliveries.get_turn(conn, cut.turn_id)
    assert turn["state"] == "active" and json.loads(turn["start_receipt_json"])["restart_streak"] == 1
    assert _notices(cut.engine, cut.session_id) == []


@pytest.mark.parametrize("ended", ["cancelled", "failed"])
def test_a_rerun_cancelled_before_its_adapter_owns_the_command_still_ends_it(isolated_state, tmp_path, ended):
    """MESSAGE-DELIVERY-330: the rerun is published before Vibey takes the command its restart
    left running; a backend disable that cancels it in that interval still ends the command with
    the canceled Turn, and a failure there (a pre-turn step raising, which the runner turns into a
    failed Turn) hands the command to a Watch as a failed run's is: never left running unowned."""
    from core.agent_core.tools.base import JobStatus
    from core.run_settlement import SETTLED_BY_BACKEND_DISABLED
    from core.session_turns import Turn
    from tests.agent_core.fakes import FakeJobHost
    from tests.test_internal_server import _bind_test_native_start

    jobs = FakeJobHost()
    jobs.states["job_1"] = JobStatus("running")
    cut = _accepted_turn(tmp_path, backend="vibey", jobs=jobs)

    release = asyncio.Event()

    async def fails_before_its_adapter(turn_id):
        await release.wait()
        # The runner catches the failure and settles the Turn; its task ends normally.
        cut.manager._terminalize_durable_turn(
            turn_id, "failed", settled_by="no_terminal_result", evidence_kind="test_pre_turn_failure"
        )

    async def published_not_yet_adapted(sid, ctx, text, **_kwargs):
        # ``_run`` publishes the in-flight Turn; the adapter has not started yet.
        cut.starts.append((sid, text))
        _bind_test_native_start(cut.engine, ctx)
        turn_id = ctx.platform_specific["turn_token"]
        cut.manager.in_flight[sid] = Turn(
            task=asyncio.ensure_future(
                fails_before_its_adapter(turn_id) if ended == "failed" else asyncio.Event().wait()
            ),
            context=ctx, logical_turn_id=turn_id,
        )

    cut.manager._run = published_not_yet_adapted
    _previous_process("running")(cut.engine, cut.session_id, cut.turn_id)
    cut.manager._active_identity = lambda *_args: None

    async def startup():
        assert await cut.manager.controller.vibey_recovery.start() == []
        await cut.manager.recover_durable_delivery_state(service_restart=True)
        assert cut.starts == [(cut.session_id, "")] and jobs.killed == []
        if ended == "failed":
            release.set()
        else:
            # The backend is disabled: its Turns are settled and their tasks cancelled.
            cut.manager._terminalize_durable_turn(
                cut.turn_id, "canceled", settled_by=SETTLED_BY_BACKEND_DISABLED, evidence_kind="backend_disabled"
            )
            cut.manager.in_flight.pop(cut.session_id).task.cancel()
        for _ in range(100):
            if jobs.killed or jobs.watches:
                break
            await asyncio.sleep(0.02)

    asyncio.run(startup())

    if ended == "failed":
        assert jobs.killed == [] and jobs.watches == {"job_1": "watch_job_1"}
    else:
        assert jobs.killed == ["job_1"] and jobs.watches == {}


def test_a_rerun_that_exits_before_dispatching_fails_its_turn(isolated_state, tmp_path):
    """MESSAGE-DELIVERY-327: the rerun's runner finds no way to dispatch (its definitive no-write
    exit). The Turn's start was accepted before the restart and nothing else runs it, so it fails
    instead of staying open with no runner."""
    from core.run_settlement import SETTLED_BY_NO_TERMINAL_RESULT

    cut = _accepted_turn(tmp_path, backend="vibey")

    async def exits_before_dispatch(sid, ctx, text, **_kwargs):
        cut.starts.append((sid, text))
        cut.manager._settle_durable_prewrite_failure(
            ctx.platform_specific["turn_token"], outcome=SETTLED_BY_NO_TERMINAL_RESULT
        )

    cut.manager._run = exits_before_dispatch
    _restart(cut, _previous_process("tool"))

    assert cut.starts == [(cut.session_id, "")]
    with cut.engine.connect() as conn:
        turn = message_deliveries.get_turn(conn, cut.turn_id)
    assert (turn["state"], turn["terminal_outcome"]) == ("terminal", "failed")
    assert turn["terminal_evidence_kind"] == "rerun_failed_before_dispatch"


def test_restart_rerun_runs_before_input_queued_while_the_service_was_down(isolated_state, tmp_path):
    """MESSAGE-DELIVERY-331: the Turn stays the Session's active Turn, so the queued input waits
    behind its rerun, then runs."""
    cut = _accepted_turn(tmp_path, backend="vibey")

    def queue_input(engine, session_id, _turn_id):
        with engine.begin() as conn:
            message_deliveries.enqueue_queued(conn, scope_id=None, session_id=session_id, text="然后再看看日志")

    _restart(cut, _then(_previous_process("tool"), queue_input))

    assert cut.starts == [(cut.session_id, "")]
    with cut.engine.connect() as conn:
        assert [row["text"] for row in message_deliveries.list_queued(conn, cut.session_id)] == ["然后再看看日志"]
    assert asyncio.run(cut.manager.terminalize_turn(cut.turn_id))
    assert cut.starts == [(cut.session_id, ""), (cut.session_id, "然后再看看日志")]


def test_restart_notice_names_the_watch_running_the_command_and_offers_no_retry(isolated_state, tmp_path):
    """MESSAGE-DELIVERY-322: resending a command that still runs as a Watch would run its effects twice."""
    from vibe.ui_server import app

    from core.agent_core.tools.base import JobStatus
    from tests.agent_core.fakes import FakeJobHost

    jobs = FakeJobHost()
    jobs.states["job_1"] = JobStatus("running")
    # Startup's pass leaves the command to the Turn's owner, which hands it over before its notice.
    session_id, notice = _restart_failure_notice(
        tmp_path, backend="vibey", jobs=jobs, before_restart=_then(_previous_process("running"), _switch_off_vibey)
    )
    assert jobs.watches == {"job_1": "watch_job_1"}

    assert "watch_job_1" in notice["text"] and "重新发送" not in notice["text"]
    assert notice["metadata"]["watch_ids"] == ["watch_job_1"]
    client = app.test_client()
    with patch("vibe.internal_client.dispatch_async", AsyncMock()) as dispatch:
        response = client.post(
            f"/api/sessions/{session_id}/messages", headers=csrf_headers(client),
            json={"retry_for": notice["id"]},
        )
    assert response.status_code == 409
    dispatch.assert_not_awaited()


@pytest.mark.parametrize("then", ["handed_over", "stopped"])
def test_a_restart_notice_waits_until_its_running_command_is_handed_over(isolated_state, tmp_path, then):
    """MESSAGE-DELIVERY-322: with no Watch to take the command yet, the Turn stays open (T2 before
    T4): no notice without the Watch, nothing failed under a running command; the retry hands it
    over and the notice then names it. A Stop that settles the waiting Turn ends the command."""
    from core.agent_core.tools.base import JobStatus
    from tests import hang_guard
    from tests.agent_core.fakes import FakeJobHost

    jobs = FakeJobHost()
    jobs.states["job_1"] = JobStatus("running")
    attempts = []
    hand_over = jobs.hand_over

    async def locked_once(job_id):
        attempts.append(job_id)
        if len(attempts) == 1 or then == "stopped":
            raise RuntimeError("the Watch store is locked")
        return await hand_over(job_id)

    jobs.hand_over = locked_once
    cut = _accepted_turn(tmp_path, backend="vibey", jobs=jobs)
    _hold_restart_recovery_retry(cut.manager)
    _then(_previous_process("running"), _switch_off_vibey)(cut.engine, cut.session_id, cut.turn_id)
    cut.manager._active_identity = lambda *_args: None

    async def startup():
        assert await cut.manager.controller.vibey_recovery.start() == []
        await cut.manager.recover_durable_delivery_state(cut.session_id, service_restart=True)
        with cut.engine.connect() as conn:
            assert message_deliveries.get_turn(conn, cut.turn_id)["state"] == "active"
        assert _notices(cut.engine, cut.session_id) == []
        if then == "stopped":
            # The user stops the Turn while it waits; no runtime holds it, so the Stop settles it.
            with cut.engine.begin() as conn:
                message_deliveries.terminalize_turn(
                    conn, cut.turn_id, outcome="canceled", settled_by="adapter_not_active",
                    evidence_kind="stop_not_active",
                )
        retry = _wake_restart_recovery_retry(cut.manager, cut.session_id)
        await hang_guard.within(retry, "restart recovery retry to settle the Turn")

    asyncio.run(startup())

    if then == "stopped":
        # Ended as the Stop would end it, never left running as a Watch, and no notice owed.
        assert jobs.killed == ["job_1"] and jobs.watches == {}
        assert _notices(cut.engine, cut.session_id) == []
        return
    [notice] = _notices(cut.engine, cut.session_id)
    assert notice["metadata"]["watch_ids"] == ["watch_job_1"] and jobs.watches == {"job_1": "watch_job_1"}
    with cut.engine.connect() as conn:
        assert message_deliveries.get_turn(conn, cut.turn_id)["settled_by"] == "no_terminal_result"


@pytest.mark.parametrize("change", ["newer", "busy", "unlinked"])
def test_restart_notice_keeps_retry_boundary_guards(isolated_state, tmp_path, change):
    from vibe.ui_server import app

    session_id, notice = _restart_failure_notice(tmp_path, backend="codex")
    with create_sqlite_engine().begin() as conn:
        if change == "newer":
            seed_failed_notice(conn, session_id=session_id, scope_id=notice["scope_id"])
        elif change == "busy":
            message_deliveries.insert_delivery(
                conn, delivery_id=message_deliveries.new_delivery_id(),
                session_id=session_id, priority="p3", state="reserved",
                snapshot=message_deliveries.message_snapshot(
                    scope_id=notice["scope_id"], session_id=session_id, platform="avibe",
                    author="user", source="user", text="另一个请求",
                ),
                dispatch_text="另一个请求",
            )
        else:
            conn.execute(update(messages).where(messages.c.id == notice["id"]).values(metadata_json="{}"))
    client = app.test_client()
    with patch("vibe.internal_client.dispatch_async", AsyncMock()) as dispatch:
        response = client.post(
            f"/api/sessions/{session_id}/messages", headers=csrf_headers(client),
            json={"retry_for": notice["id"]},
        )
    assert response.status_code == 409
    dispatch.assert_not_awaited()


def _retry_notice(tmp_path, *, backend="claude", not_written=False, content=None):
    scope_id, session_id = _make_session(tmp_path, agent_backend=backend)
    with create_sqlite_engine().begin() as conn:
        notice, turn, inputs = seed_failed_notice(
            conn,
            session_id=session_id,
            scope_id=scope_id,
            backend=backend,
            not_written=not_written,
            content=content,
        )
    return session_id, notice, turn, inputs


@pytest.mark.parametrize("can_manage", [True, False])
def test_retry_notice_preserves_authorized_local_details(isolated_state, tmp_path, monkeypatch, can_manage):
    # Retry replaces the existing UI row from its POST reply/event. A default
    # public reload used to erase the only snapshot when provenance is absent.
    from types import SimpleNamespace
    from vibe import ui_server
    from vibe.sse_broker import broker

    session_id, notice, _turn, _inputs = _retry_notice(tmp_path, backend="vibey")
    detail = "[Errno 28] No space left on device"
    with create_sqlite_engine().begin() as conn:
        conn.execute(
            update(messages).where(messages.c.id == notice["id"]).values(
                metadata_json=json.dumps({**notice["metadata"], "local_error_detail": detail}),
            )
        )
    monkeypatch.setattr(ui_server, "_has_runtime_management_access", lambda _context: can_manage)
    published = []
    monkeypatch.setattr(broker, "publish", lambda event, data: published.append((event, data)))
    client = ui_server.app.test_client()
    with patch("vibe.internal_client.dispatch_async", _accepted_dispatch(session_id)) as dispatch:
        response = client.post(
            f"/api/sessions/{session_id}/messages", headers=csrf_headers(client),
            json={"retry_for": notice["id"]},
        )
    assert response.status_code == 201
    assert detail not in dispatch.await_args.args[0]["text"]
    returned = response.get_json()["retry_notice"]
    assert ("local_error_detail" in returned["metadata"]) is can_manage
    if can_manage:
        assert returned["metadata"]["local_error_detail"] == detail
    event, internal = next((event, data) for event, data in published if event == "message.updated")
    assert internal["metadata"]["local_error_detail"] == detail
    projected = ui_server._workbench_event_payload_for_context(
        SimpleNamespace(), event, json.dumps({"type": event, "data": internal}),
    )
    assert ("local_error_detail" in json.loads(projected)["data"]["metadata"]) is can_manage


@pytest.mark.parametrize("backend", AGENT_BACKENDS)
def test_failure_retry_canonical_continue_and_draft(isolated_state, tmp_path, backend):
    from vibe.ui_server import app

    session_id, notice, _turn, _inputs = _retry_notice(tmp_path, backend=backend)
    client = app.test_client()
    headers = csrf_headers(client)
    draft = client.put(
        f"/api/sessions/{session_id}/draft",
        headers=headers,
        json={"text": "不要丢掉这段草稿", "expected_updated_at": None},
    ).get_json()["draft"]
    dispatch = _accepted_dispatch(session_id)
    with patch("vibe.internal_client.dispatch_async", dispatch):
        response = client.post(
            f"/api/sessions/{session_id}/messages",
            headers=headers,
            json={
                "retry_for": notice["id"],
                "text": "replay everything",
                "content": {"attachments": [{"token": "forged"}]},
                "metadata": {"quick_reply_for": "forged", "resource_user_context": {}},
            },
        )
    assert response.status_code == 201
    body = response.get_json()
    if backend == "vibey":
        assert body["type"] == body["source"] == body["author"] == "harness"
        assert body["text"] == "Retried"
        assert "Backend interrupted. Retry was requested at " in dispatch.await_args.args[0]["text"]
        assert "vibey_resume" not in body["metadata"]
    else:
        assert body["text"] == "continue"
    assert body["draft"] == draft
    assert body["retry_notice"]["content"]["failure_retry"]["state"] == "accepted"
    assert dispatch.await_args.args[0]["files"] == []
    with create_sqlite_engine().connect() as conn:
        reloaded = messages_service.list_session_messages(conn, session_id=session_id)
    persisted = next(row for row in reloaded["messages"] if row["id"] == notice["id"])
    assert persisted["content"]["failure_retry"]["state"] == "accepted"


@pytest.mark.parametrize("exception_name", ["InternalServerTimeout", "InternalServerUnavailable"])
def test_failure_retry_dispatch_loss(isolated_state, tmp_path, exception_name):
    from vibe import internal_client
    from vibe.ui_server import app

    session_id, notice, _turn, _inputs = _retry_notice(tmp_path)
    client = app.test_client()
    headers = csrf_headers(client)
    url = f"/api/sessions/{session_id}/messages"
    with patch("vibe.internal_client.dispatch_async", side_effect=getattr(internal_client, exception_name)("offline")):
        failed = client.post(url, headers=headers, json={"retry_for": notice["id"]})
    assert failed.status_code in {502, 504}
    first_id = failed.get_json()["id"]
    with patch("vibe.internal_client.dispatch_async", _accepted_dispatch(session_id)):
        recovered = client.post(url, headers=headers, json={"retry_for": notice["id"]})
    assert recovered.status_code == 201
    assert (recovered.get_json()["id"] == first_id) is (exception_name == "InternalServerTimeout")
    with create_sqlite_engine().connect() as conn:
        visible = messages_service.list_session_messages(conn, session_id=session_id)["messages"]
    assert sum(row["text"] == "continue" for row in visible) == 1


@pytest.mark.parametrize("change", ["ordinary", "detached", "unlinked", "wrong_session", "stopped", "unknown", "newer"])
def test_failure_retry_invalid_or_stale_notice(isolated_state, tmp_path, change):
    from vibe.ui_server import app

    session_id, notice, turn, _inputs = _retry_notice(tmp_path)
    with create_sqlite_engine().begin() as conn:
        meta = dict(notice["metadata"])
        if change == "ordinary":
            meta["event"] = "progress"
        elif change == "detached":
            meta["detached"] = True
        elif change == "unlinked":
            meta.pop("turn_id")
        elif change == "wrong_session":
            meta["turn_id"] = "trn_missing"
        elif change == "stopped":
            conn.execute(
                update(session_turns).where(session_turns.c.id == turn["id"]).values(terminal_outcome="canceled")
            )
        elif change == "unknown":
            conn.execute(
                update(session_turns).where(session_turns.c.id == turn["id"]).values(start_receipt_outcome="unknown")
            )
        elif change == "newer":
            seed_failed_notice(conn, session_id=session_id, scope_id=notice["scope_id"], backend="claude")
        conn.execute(update(messages).where(messages.c.id == notice["id"]).values(metadata_json=json.dumps(meta)))
    client = app.test_client()
    with patch("vibe.internal_client.dispatch_async", AsyncMock()) as dispatch:
        response = client.post(
            f"/api/sessions/{session_id}/messages",
            headers=csrf_headers(client),
            json={"retry_for": notice["id"]},
        )
    assert response.status_code == 409
    dispatch.assert_not_awaited()


def test_failure_retry_retains_prompt_and_attachment(isolated_state, tmp_path):
    from vibe.ui_server import app

    session_id, notice, _turn, inputs = _retry_notice(
        tmp_path,
        not_written=True,
        content={"attachments": [{"token": "server-owned-token", "name": "中文.png"}]},
    )

    async def dispatch(payload):
        assert payload["message_id"] == inputs[0]["id"]
        assert payload["text"] == "检查这张图"
        assert payload["files"] == [{"path": "/isolated/中文.png"}]
        return {"status_code": 202, "body": {"delivery_state": "queued", "queued": True}}

    client = app.test_client()
    with (
        patch("vibe.internal_client.dispatch_async", side_effect=dispatch),
        patch(
            "core.workbench_media.resolve_attachment_specs", return_value=[{"path": "/isolated/中文.png"}]
        ) as resolve,
    ):
        response = client.post(
            f"/api/sessions/{session_id}/messages",
            headers=csrf_headers(client),
            json={"retry_for": notice["id"]},
        )
    assert response.status_code == 202
    assert resolve.call_args.kwargs["attachments"][0]["token"] == "server-owned-token"
    with create_sqlite_engine().connect() as conn:
        retained = message_deliveries.get_delivery(conn, inputs[0]["id"])
    assert retained["snapshot_json"] == inputs[0]["snapshot_json"]


def test_failure_retry_concurrent_clicks_have_one_owner(managers):
    """MESSAGE-DELIVERY-027: duplicate notice clicks share one native start."""
    manager_a, manager_b, engine_a, engine_b, starts = managers
    with engine_a.begin() as conn:
        notice, _turn, _inputs = seed_failed_notice(conn, session_id="ses_fsm")

    def reserve(engine):
        with engine.begin() as conn:
            reserve_write_lock(conn)
            return reserve_failure_retry(conn, notice)

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(reserve, [engine_a, engine_b]))
    assert results[0]["id"] == results[1]["id"]

    async def admit_both():
        await asyncio.gather(
            *[
                manager.deliver(
                    DeliveryRequest(
                        session_id="ses_fsm",
                        priority="p3",
                        content="forged",
                        delivery_id=results[0]["id"],
                    ),
                    context=_context(),
                )
                for manager in [manager_a, manager_b]
            ]
        )

    asyncio.run(admit_both())
    assert len(starts) == 1
    assert starts[0][1] == "continue"


@pytest.mark.parametrize("new_work", ["reserved", "active", "completed"])
def test_failure_retry_admission_rejects_newer_work(managers, new_work):
    manager, _other, engine, _engine_b, starts = managers
    with engine.begin() as conn:
        notice, _turn, _inputs = seed_failed_notice(conn, session_id="ses_fsm")
        retry = reserve_failure_retry(conn, notice)
        if new_work == "reserved":
            message_deliveries.insert_delivery(
                conn,
                delivery_id=message_deliveries.new_delivery_id(),
                session_id="ses_fsm",
                priority="p3",
                state="reserved",
                snapshot=message_deliveries.message_snapshot(
                    scope_id=None, session_id="ses_fsm", platform="avibe", author="user", source="user", text="new task"
                ),
                dispatch_text="new task",
            )
        else:
            _notice, newer, _inputs = seed_failed_notice(conn, session_id="ses_fsm")
            if new_work == "active":
                conn.execute(
                    update(session_turns)
                    .where(session_turns.c.id == newer["id"])
                    .values(
                        state="active",
                        terminal_outcome=None,
                        terminal_at=None,
                    )
                )
    result = asyncio.run(
        manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p3", content="continue", delivery_id=retry["id"]),
            context=_context(),
        )
    )
    assert result.state == "retired"
    assert result.reason in {"retry_stale", "retry_pending_input"}
    assert starts == []


@pytest.mark.parametrize("texts", [["原输入"], ["原输入一", "原输入二"]])
def test_failure_retry_unwritten_original_batch(managers, texts):
    manager, _other, engine, _engine_b, starts = managers
    with engine.begin() as conn:
        notice, _turn, originals = seed_failed_notice(
            conn,
            session_id="ses_fsm",
            not_written=True,
            texts=texts,
        )
        retry = reserve_failure_retry(conn, notice)
    assert retry["id"] == originals[0]["id"]
    result = asyncio.run(
        manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p3", content="continue", delivery_id=retry["id"]),
            context=_context(),
        )
    )
    assert result.state == "claimed"
    assert len(starts) == 1
    assert all(text in starts[0][1] for text in texts)
    assert "continue" not in starts[0][1]


@pytest.mark.parametrize("backend", AGENT_BACKENDS)
@pytest.mark.parametrize("not_written", [False, True])
def test_failure_retry_web_controller_round_trip(isolated_state, tmp_path, monkeypatch, not_written, backend):
    """MESSAGE-DELIVERY-026: the real Web and controller must agree about retry provenance."""
    import httpx
    from core import internal_server
    from tests.test_internal_server import _bind_test_native_start, _build_controller_double
    from vibe import ui_server

    session_id, notice, _turn, _inputs = _retry_notice(tmp_path, backend=backend, not_written=not_written)
    engine = create_sqlite_engine()
    controller = _build_controller_double()
    internal_app = internal_server.create_app(controller)
    manager = controller.session_turns
    starts = []
    contexts = []

    async def capture_run(sid, context, text, *, logical_turn_id=None, **kwargs):
        starts.append((sid, text))
        contexts.append(context)
        _bind_test_native_start(engine, context)
        manager._terminalize_durable_turn(
            logical_turn_id,
            "completed",
            settled_by="terminal_result",
            evidence_kind="test_terminal",
        )

    manager._run = capture_run
    transport = httpx.ASGITransport(app=internal_app)

    async def dispatch(payload):
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as internal:
            response = await internal.post("/internal/dispatch_async", json=payload)
        return {"status_code": response.status_code, "body": response.json()}

    monkeypatch.setattr("vibe.internal_client.dispatch_async", dispatch)
    from core.services import settings as settings_service
    monkeypatch.setattr(settings_service, "load_config_or_default", lambda: SimpleNamespace(language="zh"))
    client = ui_server.app.test_client()
    headers = {**csrf_headers(client), "Accept-Language": "en-US"}
    url = f"/api/sessions/{session_id}/messages"
    first = client.post(
        url, json={"retry_for": notice["id"], "text": "不要重放工具调用", "metadata": {"vibey_resume": False}},
        headers=headers,
    )
    duplicate = client.post(url, json={"retry_for": notice["id"]}, headers=headers)
    assert first.status_code == duplicate.status_code == 201
    assert first.get_json()["id"] == duplicate.get_json()["id"]
    facts = backend == "vibey" and not not_written
    if facts:
        from datetime import datetime
        from core.agent_input import format_harness_time, harness_label

        failed_at = format_harness_time(datetime.fromisoformat(_turn["terminal_at"].replace("Z", "+00:00")).astimezone())
        assert first.get_json()["text"] == duplicate.get_json()["text"] == "已重试"
        assert len(starts) == 1
        assert starts[0][1].startswith(f"Your previous Turn failed at {failed_at}: Backend interrupted. Retry was requested at ")
        assert harness_label(contexts[0].platform_specific) == "retry"
    else:
        assert starts == [(session_id, "检查这张图" if not_written else "continue")]
    assert contexts[0].platform_specific["vibey_resume"] is False
    assert contexts[0].platform_specific["vibey_source_turn_id"] == (_turn["id"] if facts else None)
    with engine.connect() as conn:
        accepted = messages_service.get_message(conn, first.get_json()["id"])
        retry = message_deliveries.get_delivery(conn, first.get_json()["id"])
    assert retry["state"] == "accepted"
    assert accepted["type"] == ("harness" if facts else "user")


@pytest.mark.parametrize(("reason", "expected"), [
    ("暂时不可用。", "暂时不可用"), ("service\n unavailable. ", "service unavailable"),
    ("x" * 300, "x" * 300), ("x" * 301, "x" * 299 + "…"),
])
def test_retry_facts_use_one_short_public_reason(isolated_state, tmp_path, monkeypatch, reason, expected):
    from core.services import settings as settings_service
    from vibe.ui_server import app

    monkeypatch.setattr(settings_service, "load_config_or_default", lambda: SimpleNamespace(language="zh"))
    sid, notice, _, _ = _retry_notice(tmp_path, backend="vibey")
    with create_sqlite_engine().begin() as conn:
        conn.execute(update(messages).where(messages.c.id == notice["id"]).values(content_text=reason))
    client = app.test_client()
    with patch("vibe.internal_client.dispatch_async", _accepted_dispatch(sid)) as dispatch:
        response = client.post(f"/api/sessions/{sid}/messages", headers=csrf_headers(client), json={"retry_for": notice["id"]})
    assert response.get_json()["text"] == "已重试"
    assert f": {expected}. Retry was requested at " in dispatch.await_args.args[0]["text"]


@pytest.mark.parametrize("scenario", ["held", "switched", "legacy_retry", "new_input"])
async def test_retry_wakes_held_work_through_fifo(isolated_state, tmp_path, published, monkeypatch, scenario):
    """MESSAGE-DELIVERY-026: the controller must send real successors, not the old assistant tail."""
    import httpx
    from dataclasses import replace
    from core import internal_server
    from core.agent_core.ai.provider import Done, ProviderError
    from core.agent_core.messages import UserMessage
    from storage.models import agent_runs
    from tests.agent_core.fakes import assistant
    from tests.test_internal_server import _build_controller_double
    from tests.test_turn_input_handoff import _record
    from tests.test_vibey_agent import _Harness, _SCOPES, _turn

    scope, sid = _make_session(tmp_path, agent_backend="vibey")
    monkeypatch.setitem(_SCOPES, "avibe", scope)
    engine = create_sqlite_engine()
    failed = [ProviderError("invalid_request", "refused", False)]
    harness = _Harness(engine, tmp_path, "avibe", [
        [Done(assistant("old reply"))], failed, failed, [Done(assistant("one"))], [Done(assistant("two"))],
    ], session_id=sid)
    await harness.agent.handle_message(harness.request("old task"))
    with engine.begin() as conn:
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == sid).values(model="old"))
    for kind, body in [("scheduled", "older task"), ("agent_run", "real work")]:
        request = harness.request(body, author="harness", author_name=kind, metadata={
            "scheduled_provenance": {"platform_specific": {"task_trigger_kind": kind}},
        })
        await harness.agent.handle_message(request)
        with engine.begin() as conn:
            turn_id = _turn(request.context)
            initial = message_deliveries.get_turn(conn, turn_id)["initial_delivery_id"]
            now = message_deliveries.utc_now_iso()
            conn.execute(agent_runs.insert().values(
                id=kind, run_type=kind, session_id=sid, status="running", created_at=now, updated_at=now,
                delivery_id=initial, cancel_requested=0, metadata_json="{}",
            ))
            message_deliveries.terminalize_turn(
                conn, turn_id, outcome="failed", settled_by="terminal_result", evidence_kind="terminal_result",
                evidence={"output_provenance": {"unprocessed_model_route_failure": True, "outage_route": ["vibey", "old"]}},
            )
            notice = next(row for row in messages_service.list_session_messages(conn, session_id=sid)["messages"]
                          if row["type"] == "notify" and row["metadata"].get("turn_id") == turn_id)
    switched = scenario != "held"
    with engine.begin() as conn:
        if switched:
            conn.execute(update(agent_sessions).where(agent_sessions.c.id == sid).values(model="new"))
        if scenario == "legacy_retry":
            # A released version attempted a textless resume. Its own failure notice is now the latest.
            control = message_deliveries.insert_delivery(
                conn, delivery_id="legacy", session_id=sid, priority="p3", state="queued", dispatch_text="",
                snapshot=message_deliveries.message_snapshot(
                    scope_id=scope, session_id=sid, platform="avibe", author="harness", source="harness",
                    message_type="agent_initiated", text=None,
                    metadata={"vibey_resume": True, "vibey_source_turn_id": turn_id},
                ),
            )
            message_deliveries.claim_start_batch(
                conn, turn_id="cut", session_id=sid, backend="vibey", deliveries=[control], dispatch_text="",
            )
            message_deliveries.bind_native_start(
                conn, "cut", expected_version=message_deliveries.get_turn(conn, "cut")["version"],
                runtime_key="legacy", runtime_turn_id="cut", native_turn_id="cut",
            )
            message_deliveries.materialize_start_acceptance(conn, turn_id="cut", evidence={})
            message_deliveries.terminalize_turn(
                conn, "cut", outcome="failed", settled_by="terminal_result", evidence_kind="terminal_result",
            )
            notice = messages_service.append(
                conn, session_id=sid, scope_id=scope, platform="avibe", author="agent", source="agent",
                message_type="notify", text="Rejected",
                metadata={"event": "backend_failure", "turn_id": "cut", "failure_id": "turn:cut"},
            )
        retry = reserve_failure_retry(conn, notice)
        assert retry["id"] == initial + "~carry"
        assert reserve_failure_retry(conn, notice)["id"] == retry["id"]
        assert message_deliveries.failure_retry_binding(retry, unclaimed_only=True) is None
        if scenario == "new_input":
            message_deliveries.enqueue_queued(conn, scope_id=scope, session_id=sid, text="newer input")
    controller = _build_controller_double()
    app = internal_server.create_app(controller)
    manager = controller.session_turns
    controller.scheduled_task_service = SimpleNamespace(_failure_notice_route=lambda _: ("vibey", "new" if switched else "old"))
    controller.model_hub_service = SimpleNamespace(held_trial_matches_route=AsyncMock(side_effect=lambda *args, route: args == route))
    settlements = []

    async def run(sid, context, text, *, logical_turn_id, **kwargs):
        await harness.agent.handle_message(replace(request, context=context, message=text, user_message=text))
        owned = context.platform_specific["accepted_agent_run_ids"]
        assert _record(engine, owned, logical_turn_id, "completed") == {run: "succeeded" for run in owned}
        assert manager._terminalize_durable_turn(
            logical_turn_id, "completed", settled_by="terminal_result", evidence_kind="test",
        )["changed"]
        settlements.append(owned)

    manager._run = run
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        for attempt in range(2):
            if attempt and not switched:
                with engine.begin() as conn:
                    duplicate = reserve_failure_retry(conn, notice)
                    assert duplicate["id"] == retry["id"]
                    assert message_deliveries.failure_retry_state(duplicate) == "queued"
            response = await client.post("/internal/dispatch_async", json={"session_id": sid, "user_message_id": retry["id"]})
            assert response.status_code == 202, response.text
    if scenario == "new_input":
        with engine.connect() as conn:
            assert message_deliveries.outage_route(conn, message_deliveries.get_delivery(conn, retry["id"])) == ("vibey", "old")
        assert not settlements
        return
    if not switched:
        with engine.connect() as conn:
            displayed = messages_service.get_message(conn, notice["id"])
            assert displayed["content"]["failure_retry"]["state"] == "queued"
        controller.model_hub_service.held_trial_matches_route.assert_awaited_once()
    # The narrow runner above omits the ordinary post-terminal FIFO wake.
    await manager._resume_post_terminal(sid)
    outgoing = harness.provider.requests[3:]
    assert len(outgoing) == (2 if switched else 0)
    assert settlements == ([["scheduled"], ["agent_run"]] if switched else [])
    if switched:
        for wire, expected in zip(outgoing, ["older task", "real work"]):
            assert isinstance(wire.messages[-1], UserMessage)
            assert wire.messages[-1].content[-1].text.endswith(expected)
        inputs = [m.content[-1].text for m in outgoing[-1].messages if isinstance(m, UserMessage)]
        assert inputs == ["old task", "older task", "real work"]
    with engine.connect() as conn:
        assert len(message_deliveries.list_queued(conn, sid)) == (0 if switched else 2)
    if not switched:
        # Only recovery may take these inputs. The Retry neither displaced
        # the older Run nor left a reservation that blocks a later trial.
        route = ("vibey", "old")
        controller.model_hub_service.route_eligible_for_held_trial = AsyncMock(return_value=True)
        for _ in range(2):
            _, candidates = manager._outage_candidates(route)
            head = candidates[0]
            assert await manager.recover_outage_head(SimpleNamespace(
                session_id=sid, delivery_id=head["id"], delivery_version=head["version"], outage_route=route,
            ))
        assert settlements == [["scheduled"], ["agent_run"]]
        with engine.connect() as conn:
            displayed = messages_service.get_message(conn, notice["id"])
            assert displayed["content"]["failure_retry"]["state"] == "accepted"


@pytest.mark.parametrize("sibling_state", ["held", "ready"])
async def test_retry_tracks_the_still_waiting_sibling(isolated_state, tmp_path, sibling_state):
    """An outage trial can take just one sibling between the reservation and the wake."""
    import httpx
    from core import internal_server
    from tests.test_internal_server import _build_controller_double
    from tests.test_turn_input_handoff import _complete
    from storage import message_deliveries as store

    scope, sid = _make_session(tmp_path, agent_backend="vibey")
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        rows = [store.insert_delivery(
            conn, delivery_id=name, session_id=sid, priority="p3", state="queued", dispatch_text=name,
            snapshot=store.message_snapshot(scope_id=scope, session_id=sid, platform="avibe", author="harness",
                                            source="harness", message_type="harness", text=name),
        ) for name in ("first", "second")]
        store.claim_start_batch(conn, turn_id="source", session_id=sid, backend="vibey", deliveries=rows,
                                dispatch_text="first\nsecond")
        store.bind_native_start(conn, "source", expected_version=store.get_turn(conn, "source")["version"],
                                runtime_key="test", runtime_turn_id="source", native_turn_id="source")
        store.materialize_start_acceptance(conn, turn_id="source", evidence={})
        store.terminalize_turn(
            conn, "source", outcome="failed", settled_by="terminal_result", evidence_kind="terminal_result",
            evidence={"output_provenance": {"unprocessed_model_route_failure": True, "outage_route": ["vibey", "old"]}},
        )
        notice = messages_service.append(
            conn, session_id=sid, scope_id=scope, platform="avibe", author="agent", source="agent",
            message_type="notify", text="Refused",
            metadata={"backend": "vibey", "event": "backend_failure", "failure_id": "turn:source", "turn_id": "source"},
        )
        sibling = store.get_delivery(conn, "second~carry")
        store.cas_delivery(conn, sibling["id"], expected_version=sibling["version"], expected_states=("queued",),
                           values={}, history_event={"kind": "outage_binding_changed" if sibling_state == "held"
                                                     else store.TURN_CARRY_RELEASE_KIND})
    workspace = _workspace_notice_for(notice)
    assert workspace["content"]["failure_source"] == {"session_id": sid, "retry": True}
    with engine.begin() as conn:
        work = {**workspace, "session_id": sid}
        first = reserve_failure_retry(conn, work)
        assert first["id"] == "first~carry"
        store.claim_start_batch(conn, turn_id="trial", session_id=sid, backend="vibey", deliveries=[first], dispatch_text="first")
        _complete(conn, "trial")
        second = reserve_failure_retry(conn, work)
        assert second["id"] == "second~carry"
        assert store.waiting_for_external_input(second) == (sibling_state == "held")
    # The original in-flight dispatch still names the accepted first sibling.
    controller = _build_controller_double()
    app = internal_server.create_app(controller)
    controller.session_turns.drain_delivery_queue = AsyncMock()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.post("/internal/dispatch_async", json={"session_id": sid, "user_message_id": first["id"]})
        assert response.status_code == 202
    controller.session_turns.drain_delivery_queue.assert_awaited_once_with(sid)
    with engine.connect() as conn:
        assert not store.waiting_for_external_input(store.get_delivery(conn, second["id"]))


def test_web_retry_of_quota_wait_is_a_wake_not_an_empty_submission(isolated_state, tmp_path, monkeypatch):
    from storage import quota_continuations as quota
    from storage.models import state_meta
    from tests.test_internal_server import _dispatch_round_trip
    from tests.test_quota_continuation import _evidence
    from vibe import ui_server

    scope, sid = _make_session(tmp_path, agent_backend="codex")
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        conn.execute(state_meta.insert().values(key="experimental.quota_auto_continue", value_json='{"enabled":true}',
                                                updated_at=message_deliveries.turn_now_iso()))
        notice, _, _ = seed_failed_notice(conn, scope_id=scope, session_id=sid, evidence=_evidence())
        owner = quota.pending(conn, sid)
    wakes = []
    monkeypatch.setattr(quota, "wake", lambda *_: wakes.append(True))

    async def dispatch(payload):
        assert payload == {"session_id": sid, "user_message_id": owner["id"]}
        response = await _dispatch_round_trip(payload)
        return {"status_code": response.status_code, "body": response.json()}

    monkeypatch.setattr("vibe.internal_client.dispatch_async", dispatch)
    client = ui_server.app.test_client()
    response = client.post(f"/api/sessions/{sid}/messages", json={"retry_for": notice["id"]}, headers=csrf_headers(client))
    assert response.status_code == 202 and response.get_json()["id"] == owner["id"]
    assert wakes == [True]
    with engine.connect() as conn:
        assert quota.pending(conn, sid) == owner and not owner["dispatch_text"]


@pytest.mark.parametrize("quota_cut", [False, True])
def test_retry_fact_keeps_web_bot_identity_without_becoming_new_carried_work(isolated_state, tmp_path, quota_cut):
    from core.backend_failure_retry import reserve_retry
    from core.input_admission import InputEnvelope, InputProvenance, InputSender
    from storage import message_deliveries as store

    sid, notice, _, _ = _retry_notice(tmp_path, backend="vibey")
    identity = {"sub": "sender"}
    with create_sqlite_engine().begin() as conn:
        retry = reserve_retry(conn, session_id=sid, notice_id=notice["id"], envelope=InputEnvelope(
            session_id=sid, scope_id=notice["scope_id"], sender=InputSender("user"), kind="user",
            provenance=InputProvenance(source="failure_retry"), to_bot=True,
            metadata={"resource_user_context": {store.WEB_BOT_CONVERSATION: identity}},
        ))
        assert store.web_bot_conversation_identity(retry) == identity
        unrelated = {**retry, **store.delivery_payload(retry), "author_name": "scheduled"}
        assert store.web_bot_conversation_identity(unrelated) is None
        store.claim_start_batch(conn, turn_id="retry", session_id=sid, backend="vibey", deliveries=[retry],
                                dispatch_text=retry["dispatch_text"])
        store.bind_native_start(conn, "retry", expected_version=store.get_turn(conn, "retry")["version"],
                                runtime_key="test", runtime_turn_id="retry", native_turn_id="retry")
        accepted, = store.materialize_start_acceptance(conn, turn_id="retry", evidence={})
        evidence = {"output_provenance": {"error_kind": "network"}}
        if quota_cut:
            from storage import quota_continuations as quota
            from storage.models import state_meta
            from tests.test_quota_continuation import _evidence

            conn.execute(state_meta.insert().values(key="experimental.quota_auto_continue", value_json='{"enabled":true}',
                                                    updated_at=store.turn_now_iso()))
            evidence = _evidence(backend="vibey")
            # The same accepted Harness Message, without its server Retry binding,
            # must not convert a copied member identity into Bot authority.
            turn = store.get_turn(conn, "retry")
            cut = quota.ending(conn, turn, evidence["quota_cut"], store.turn_now_iso())
            assert cut and quota.reserve(conn, turn, [{**accepted, "delivery_history_json": "{}"}], cut) is None
        store.terminalize_turn(conn, "retry", outcome="failed", settled_by="terminal_result", evidence_kind="terminal_result",
                               evidence=evidence)
        if quota_cut:
            assert store.web_bot_conversation_identity(quota.pending(conn, sid)) == identity
        assert store.list_queued(conn, sid) == []


@pytest.mark.parametrize("change", ["newer_turn", "backend_after_unwritten_start"])
def test_failure_retry_queue_drain_rechecks_the_boundary(managers, change):
    """MESSAGE-DELIVERY-028: revalidate a real retry after its queue wait.

    Once a start was claimed, no-write recovery belongs to the Turn FSM rather
    than the notice's unclaimed-retry guard. That path still must not dispatch a
    Vibey-specific retry to a newly selected native backend.
    """
    manager, _other, engine, _engine_b, starts = managers
    backend = "codex" if change == "newer_turn" else "vibey"

    def context(sid):
        value = _context(sid)
        value.platform_specific["agent_session_target"]["agent_backend"] = backend
        return value

    manager.bind_context(context)
    with engine.begin() as conn:
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == "ses_fsm").values(agent_backend=backend))
        notice, _turn, _inputs = seed_failed_notice(conn, session_id="ses_fsm", backend=backend)
        retry = reserve_failure_retry(conn, notice)

    async def queue_then_drain():
        nonlocal backend
        if change == "newer_turn":
            manager.begin_backend_drain(backend)
        admitted = await manager.deliver(manager._request_from_delivery(retry), context=context("ses_fsm"))
        if change == "newer_turn":
            assert admitted.state == "queued"
            with engine.begin() as conn:
                seed_failed_notice(conn, session_id="ses_fsm")
            await manager.end_backend_drain(backend)
        else:
            assert admitted.state == "claimed"
            assert [text for _turn, text in starts] == [retry["dispatch_text"]]
            manager._terminalize_durable_turn(
                admitted.turn_id, "not_written", settled_by="pre_write_failure",
                evidence_kind="definitive_prewrite_failure",
            )
            starts.clear()
            backend = "opencode"
            with engine.begin() as conn:
                queued = message_deliveries.get_delivery(conn, retry["id"])
                assert queued["state"] == "queued"
                assert message_deliveries.failure_retry_binding(queued, unclaimed_only=True) is None
                conn.execute(update(agent_sessions).where(agent_sessions.c.id == "ses_fsm").values(agent_backend=backend))
                # No-write recovery must refuse at the FIFO claim, not after creating a Turn.
                before = set(conn.execute(select(session_turns.c.id)).scalars())
            await manager.drain_delivery_queue("ses_fsm")
            with engine.connect() as conn:
                assert set(conn.execute(select(session_turns.c.id)).scalars()) == before

    asyncio.run(queue_then_drain())
    with engine.connect() as conn:
        assert message_deliveries.get_delivery(conn, retry["id"])["state"] == "retired"
    assert starts == []


@pytest.mark.parametrize("restriction", ["archived", "access", "cross_session"])
def test_failure_retry_keeps_session_access_gates(isolated_state, tmp_path, restriction):
    from core.services import sessions
    from storage.models import agent_sessions
    from vibe.ui_server import app

    session_id, notice, _turn, _inputs = _retry_notice(tmp_path)
    with create_sqlite_engine().begin() as conn:
        if restriction == "archived":
            conn.execute(update(agent_sessions).where(agent_sessions.c.id == session_id).values(status="archived"))
        elif restriction == "cross_session":
            original = sessions.get_session(conn, session_id)
            session_id = sessions.create_session(
                conn,
                scope_id=notice["scope_id"],
                agent_backend="claude",
                agent_id=original["agent_id"],
                agent_name=original["agent_name"],
            )["id"]
    client = app.test_client()
    with (
        patch("vibe.internal_client.dispatch_async", AsyncMock()) as dispatch,
        patch(
            "core.vibe_agents.ensure_session_agent_access",
            side_effect=PermissionError("denied") if restriction == "access" else None,
        ),
    ):
        response = client.post(
            f"/api/sessions/{session_id}/messages",
            headers=csrf_headers(client),
            json={"retry_for": notice["id"]},
        )
    assert response.status_code == (403 if restriction == "access" else 409)
    dispatch.assert_not_awaited()


def test_unwritten_retry_remains_clickable_when_controller_cannot_be_reached(isolated_state, tmp_path):
    from vibe import internal_client, ui_server

    session_id, notice, _turn, _inputs = _retry_notice(tmp_path, not_written=True)
    client = ui_server.app.test_client()
    with patch("vibe.internal_client.dispatch_async", side_effect=internal_client.InternalServerUnavailable("offline")):
        response = client.post(
            f"/api/sessions/{session_id}/messages", headers=csrf_headers(client),
            json={"retry_for": notice["id"]},
        )
    assert response.status_code == 502
    assert response.get_json()["retry_notice"]["content"]["failure_retry"]["state"] == "reserved"
    with create_sqlite_engine().connect() as conn:
        persisted = messages_service.get_message(conn, notice["id"])
    assert persisted["content"]["failure_retry"]["state"] == "reserved"


def test_stale_retry_releases_a_newer_input_waiting_behind_its_reservation(managers):
    manager, _other, engine, _engine_b, starts = managers
    with engine.begin() as conn:
        notice, _turn, _inputs = seed_failed_notice(conn, session_id="ses_fsm")
        retry = reserve_failure_retry(conn, notice)

    async def admit():
        newer = await manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p3", content="new task"),
            context=_context(),
        )
        assert newer.state == "queued"  # the reserved retry is an ordering fence
        refused = await manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p3", content="continue", delivery_id=retry["id"]),
            context=_context(),
        )
        assert refused.state == "retired"
        assert refused.turn_id is None

    asyncio.run(admit())
    assert len(starts) == 1
    assert starts[0][1] == "new task"


@pytest.mark.parametrize("bound", [False, True])
def test_continue_on_vibey_moves_the_session_and_runs_the_unwritten_message(isolated_state, tmp_path, monkeypatch, bound):
    """A message that never reached its disabled Agent continues on the built-in Vibey
    Agent: one request moves the session (the same switch, with its handoff when the
    session had a conversation) and runs that exact message there. The move and the
    retry commit together, so a notice whose input did reach the old backend refuses
    both and leaves the session where it was."""
    from core.vibe_agents import VibeAgentStore
    from vibe.ui_server import app

    # The Model Hub supplies Vibey a model unless a step below says otherwise.
    monkeypatch.setattr("vibe.ui_server._backend_supply_blocked", lambda _backend: False)
    store = VibeAgentStore()
    try:
        vibey = store.ensure_builtin_default_agent(backend="vibey")
    finally:
        store.close()
    session_id, notice, _turn, _inputs = _retry_notice(tmp_path, backend="codex", not_written=True)
    if bound:
        with create_sqlite_engine().begin() as conn:
            conn.execute(
                update(agent_sessions).where(agent_sessions.c.id == session_id).values(native_session_id="codex-thread")
            )
    client = app.test_client()
    headers = csrf_headers(client)
    url = f"/api/sessions/{session_id}/messages"
    idle = AsyncMock(return_value={"status_code": 200, "body": {"ok": True, "in_flight": False}})

    assert client.post(url, headers=headers, json={"continue_on_backend": "vibey", "text": "x"}).status_code == 400
    continue_body = {"retry_for": notice["id"], "continue_on_backend": "vibey"}
    # The retry action offers only Vibey, not an arbitrary backend switch.
    invalid = client.post(url, headers=headers, json={**continue_body, "continue_on_backend": "claude"})
    assert invalid.status_code == 400 and invalid.get_json()["error"] == "invalid continue_on_backend"
    from core.vibe_agents import VibeAgentAccessError

    with patch("core.vibe_agents.ensure_agent_selection_access", side_effect=VibeAgentAccessError("denied")):
        assert client.post(url, headers=headers, json=continue_body).status_code == 403
    # A notice offered while Vibey could run may be clicked after it no longer can.
    with patch("vibe.ui_server._backend_supply_blocked", return_value=True):
        stale = client.post(url, headers=headers, json=continue_body)
    assert (stale.status_code, stale.get_json()["code"]) == (409, "continue_agent_unavailable")
    # Without the controller there is nothing to run the input: nothing moves.
    from vibe import internal_client

    with patch("vibe.internal_client.turn_state", AsyncMock(side_effect=internal_client.InternalServerUnavailable("down"))):
        offline = client.post(url, headers=headers, json=continue_body)
    assert (offline.status_code, offline.get_json()["code"]) == (503, "controller_unavailable")
    with create_sqlite_engine().connect() as conn:
        assert conn.execute(
            select(agent_sessions.c.agent_backend).where(agent_sessions.c.id == session_id)
        ).scalar_one() == "codex"
    dispatch = AsyncMock(return_value={"status_code": 202, "body": {"delivery_state": "queued", "queued": True}})
    with (
        patch("vibe.internal_client.turn_state", idle),
        patch("vibe.internal_client.dispatch_async", dispatch),
        # The session's own Agent may be deleted and unusable by this caller: the
        # continuation never runs it, so only the target Agent's access counts.
        patch("core.vibe_agents.ensure_session_agent_access", side_effect=PermissionError("deleted Agent")),
    ):
        response = client.post(url, headers=headers, json=continue_body)
    assert response.status_code == 202
    assert dispatch.await_args.args[0]["message_id"] == _inputs[0]["id"]
    assert dispatch.await_args.args[0]["text"] == "检查这张图"
    with create_sqlite_engine().connect() as conn:
        session = conn.execute(select(agent_sessions).where(agent_sessions.c.id == session_id)).mappings().one()
    assert (session["agent_backend"], session["agent_name"]) == ("vibey", vibey.name)
    assert ("backend_handoff" in json.loads(session["metadata_json"])) is bound

    # A repeated click resolves to that retry and does not move the session again,
    # even after the user picked another Vibey Agent.
    with create_sqlite_engine().begin() as conn:
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == session_id).values(agent_name="vibey-helper"))
    with patch("vibe.internal_client.turn_state", idle), patch("vibe.internal_client.dispatch_async", dispatch):
        again = client.post(url, headers=headers, json=continue_body)
    assert again.status_code in {201, 202}
    with create_sqlite_engine().connect() as conn:
        assert conn.execute(
            select(agent_sessions.c.agent_name).where(agent_sessions.c.id == session_id)
        ).scalar_one() == "vibey-helper"
    # Already on the target backend, the action still needs the controller.
    with patch("vibe.internal_client.turn_state", AsyncMock(side_effect=internal_client.InternalServerUnavailable("down"))):
        same_backend = client.post(url, headers=headers, json=continue_body)
    assert (same_backend.status_code, same_backend.get_json()["code"]) == (503, "controller_unavailable")


def test_continue_on_vibey_refuses_a_message_the_old_backend_already_ran(isolated_state, tmp_path, monkeypatch):
    """The move and the retry commit together: a continuation of a turn that reached
    the old backend belongs to it, so both are refused and the session stays put."""
    from core.vibe_agents import VibeAgentStore
    from vibe.ui_server import app

    monkeypatch.setattr("vibe.ui_server._backend_supply_blocked", lambda _backend: False)
    store = VibeAgentStore()
    try:
        store.ensure_builtin_default_agent(backend="vibey")
    finally:
        store.close()
    failed_session, failed_notice, _turn, _inputs = _retry_notice(tmp_path, backend="codex")
    client = app.test_client()
    headers = csrf_headers(client)
    idle = AsyncMock(return_value={"status_code": 200, "body": {"ok": True, "in_flight": False}})
    with patch("vibe.internal_client.turn_state", idle), patch("vibe.internal_client.dispatch_async", AsyncMock()) as never:
        refused = client.post(
            f"/api/sessions/{failed_session}/messages",
            headers=headers,
            json={"retry_for": failed_notice["id"], "continue_on_backend": "vibey"},
        )
    assert refused.status_code == 409
    assert refused.get_json()["code"] == "retry_not_available"
    never.assert_not_awaited()
    with create_sqlite_engine().connect() as conn:
        unchanged = conn.execute(
            select(agent_sessions.c.agent_backend).where(agent_sessions.c.id == failed_session)
        ).scalar_one()
    assert unchanged == "codex"


def _workspace_notice_for(notice, *, run_id=None):
    """The same failure, reported only to the workspace Session (no Session of its own to reach)."""
    from storage.agent_session_rows import resolve_workspace_notice_session

    with create_sqlite_engine().begin() as conn:
        workspace = resolve_workspace_notice_session(conn)
        conn.execute(update(messages).where(messages.c.id == notice["id"]).values(session_id=None))
        return messages_service.append(
            conn,
            session_id=workspace,
            scope_id=None,
            platform="avibe",
            author="agent",
            source="agent",
            message_type="notify",
            text="Backend interrupted",
            # Cross-Session reports carry no turn_id: the failure_id names the Turn.
            metadata={
                "event": "backend_failure",
                "backend": notice["metadata"]["backend"],
                "failure_id": notice["metadata"]["failure_id"],
                **({"run_id": run_id} if run_id else {}),
            },
        )


def test_workspace_notice_names_its_session_and_retries_there(isolated_state, tmp_path):
    """Owner, 11-18: a 工作区通知 error opens its Session and retries it, through the chat page's retry."""
    from vibe.ui_server import app

    session_id, notice, _turn, _inputs = _retry_notice(tmp_path)
    workspace_notice = _workspace_notice_for(notice)
    # The live ``message.new`` payload names it too, not only a later read.
    assert workspace_notice["content"]["failure_source"] == {"session_id": session_id, "retry": True}
    with create_sqlite_engine().connect() as conn:
        shown = messages_service.get_message(conn, workspace_notice["id"])
    assert shown["content"]["failure_source"] == {"session_id": session_id, "retry": True}

    client = app.test_client()
    headers = csrf_headers(client)
    with patch("vibe.internal_client.dispatch_async", _accepted_dispatch(session_id)):
        # The workspace Session itself takes no retry; the Session the failure names does.
        refused = client.post(
            f"/api/sessions/{workspace_notice['session_id']}/messages",
            headers=headers, json={"retry_for": workspace_notice["id"]},
        )
        response = client.post(
            f"/api/sessions/{session_id}/messages", headers=headers, json={"retry_for": workspace_notice["id"]},
        )
        again = client.post(
            f"/api/sessions/{session_id}/messages", headers=headers, json={"retry_for": workspace_notice["id"]},
        )
    assert refused.status_code >= 400
    assert response.status_code == 201
    assert again.get_json()["id"] == response.get_json()["id"]
    with create_sqlite_engine().connect() as conn:
        shown = messages_service.get_message(conn, workspace_notice["id"])
    # Started: the retry is the notice's, and no second one is offered.
    assert shown["content"]["failure_retry"]["state"] == "accepted"
    assert shown["content"]["failure_source"] == {"session_id": session_id, "retry": False}
    # The stored row keeps only the retry link: whether it can be retried is read, never stored.
    with create_sqlite_engine().connect() as conn:
        stored = json.loads(conn.execute(
            select(messages.c.content_json).where(messages.c.id == workspace_notice["id"])
        ).scalar_one())
    assert "failure_source" not in stored


@pytest.mark.parametrize("run_status", [None, "queued", "failed"])
def test_workspace_notice_of_an_unwritten_input_offers_retry(isolated_state, tmp_path, run_status):
    """The input that never reached the backend stays queued for the retry; it is not work in the way.

    Found on regression: an input bound to an Agent Run that already ended can never start (the start
    claim retires it), so no Retry is offered for it.
    """
    from storage.models import agent_runs

    session_id, notice, _turn, inputs = _retry_notice(tmp_path, not_written=True)
    if run_status:
        with create_sqlite_engine().begin() as conn:
            conn.execute(agent_runs.insert().values(
                id="run_bg", run_type="agent_run", status=run_status, session_id=session_id, metadata_json="{}",
                delivery_id=inputs[0]["id"], created_at="2026-11-18T00:00:00Z", updated_at="2026-11-18T00:00:00Z",
            ))
    workspace_notice = _workspace_notice_for(notice)
    assert workspace_notice["content"]["failure_source"] == {"session_id": session_id, "retry": run_status != "failed"}


def test_workspace_thread_reads_when_an_unwritten_input_is_gone(isolated_state, tmp_path):
    """Found on regression: the read must not fail where the retry would refuse (``retry_original_unavailable``)."""
    session_id, notice, _turn, inputs = _retry_notice(tmp_path, not_written=True)
    with create_sqlite_engine().begin() as conn:
        conn.execute(update(message_deliveries_table).where(message_deliveries_table.c.id == inputs[0]["id"]).values(state="retired"))
    workspace_notice = _workspace_notice_for(notice)
    assert workspace_notice["content"]["failure_source"] == {"session_id": session_id, "retry": False}
    with create_sqlite_engine().connect() as conn:
        page = messages_service.list_session_messages(conn, session_id=workspace_notice["session_id"])
    assert [row["id"] for row in page["messages"]] == [workspace_notice["id"]]


@pytest.mark.parametrize("gate", ["detached", "watch_ids", "harness_source"])
def test_workspace_notice_that_the_press_would_refuse_offers_no_retry(isolated_state, tmp_path, gate):
    """The read applies the same notice checks as the press, so it draws no Retry the press refuses."""
    session_id, notice, _turn, _inputs = _retry_notice(tmp_path)
    workspace_notice = _workspace_notice_for(notice)
    with create_sqlite_engine().begin() as conn:
        if gate == "harness_source":
            conn.execute(update(messages).where(messages.c.id == workspace_notice["id"]).values(source="harness"))
        else:
            meta = {**workspace_notice["metadata"], gate: True if gate == "detached" else ["wat_1"]}
            conn.execute(update(messages).where(messages.c.id == workspace_notice["id"]).values(metadata_json=json.dumps(meta)))
        shown = messages_service.get_message(conn, workspace_notice["id"])
    assert shown["content"]["failure_source"] == {"session_id": session_id, "retry": False}


def test_workspace_notice_another_session_cannot_claim(isolated_state, tmp_path):
    from vibe.ui_server import app

    session_id, notice, _turn, _inputs = _retry_notice(tmp_path)
    workspace_notice = _workspace_notice_for(notice)
    other_session = "sesotherws01"
    with create_sqlite_engine().begin() as conn:
        row = dict(conn.execute(select(agent_sessions).where(agent_sessions.c.id == session_id)).mappings().one())
        conn.execute(agent_sessions.insert().values({**row, "id": other_session, "session_anchor": other_session}))
    client = app.test_client()
    with patch("vibe.internal_client.dispatch_async", AsyncMock()) as dispatch:
        response = client.post(
            f"/api/sessions/{other_session}/messages",
            headers=csrf_headers(client),
            json={"retry_for": workspace_notice["id"]},
        )
    assert response.status_code == 409
    dispatch.assert_not_awaited()


def test_workspace_notice_without_a_turn_opens_but_does_not_retry(isolated_state, tmp_path):
    from storage.models import agent_runs

    session_id, notice, _turn, _inputs = _retry_notice(tmp_path)
    with create_sqlite_engine().begin() as conn:
        conn.execute(agent_runs.insert().values(
            id="run_ws", run_type="agent_run", status="failed", session_id=session_id, metadata_json="{}",
            created_at="2026-11-18T00:00:00Z", updated_at="2026-11-18T00:00:00Z",
        ))
    workspace_notice = _workspace_notice_for({**notice, "metadata": {**notice["metadata"], "failure_id": "run:run_ws"}}, run_id="run_ws")
    with create_sqlite_engine().connect() as conn:
        shown = messages_service.get_message(conn, workspace_notice["id"])
    assert shown["content"]["failure_source"] == {"session_id": session_id, "retry": False}
