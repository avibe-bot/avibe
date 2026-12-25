"""Idle Workbench Disconnect reports when a Session's quota wait remains."""

import asyncio
import logging
import threading
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import event

from core.scheduled_tasks import ScheduledTaskService
from core.services import running_agents
from core.services.running_agents import end_running_agent
from core.session_turns import _EndQueueHold
from storage import message_deliveries as store
from storage import quota_continuations as quota
from storage.models import agent_sessions, session_turns
from tests.backend_failure_retry_helpers import seed_failed_notice
from tests.test_model_hub_l3 import _service as _model_hub_service
from tests.test_person_stop_contention import _recorded
from tests.test_quota_continuation import SID, _claim, _evidence, _observe
from tests.test_session_delivery_fsm import _activate, _context, _fsm_schema_template, _seed_session, managers  # noqa: F401
from tests.test_workbench_stop_wait import ANCHOR, BACKENDS, SUB, _active, _row


def _hub_backend(backend: str) -> str:
    # Antigravity is direct-only (outside MODEL_HUB_BACKENDS); an idle Antigravity
    # runtime under a Session with a Model Hub wait belongs to a managed backend.
    return "codex" if backend == "antigravity" else backend


def _wire_hub(gate, tmp_path, monkeypatch, *, backend, mode="hub"):
    hub_backend = _hub_backend(backend)
    db_path = Path(gate._sqlite_engine().url.database)
    monkeypatch.setattr("config.paths.get_sqlite_state_path", lambda: db_path)
    service = _model_hub_service(tmp_path, sources=[])
    service.store.config.agents[hub_backend].mode = mode
    scheduler = object.__new__(ScheduledTaskService)
    scheduler.controller = gate.controller
    gate.controller.model_hub_service = service
    gate.controller.scheduled_task_service = scheduler
    return service


def _seed_wait(gate, backend, *, session_id=SID, anchor=None, cut_created_at=None):
    hub_backend = _hub_backend(backend)
    anchor = anchor or session_id
    engine = gate._sqlite_engine()
    with engine.begin() as conn:
        conn.execute(
            agent_sessions.update()
            .where(agent_sessions.c.id == session_id)
            .values(
                agent_backend=hub_backend,
                model="fixture-model",
                session_anchor=anchor,
                title="Original Session",
            )
        )
        _, cut_turn, _ = seed_failed_notice(
            conn,
            session_id=session_id,
            backend=hub_backend,
            evidence=_evidence(backend=hub_backend),
        )
        if cut_created_at is not None:
            conn.execute(
                session_turns.update()
                .where(session_turns.c.id == cut_turn["id"])
                .values(created_at=cut_created_at)
            )
        wait = quota.pending(conn, session_id)
        assert wait and wait["state"] == "queued"
    gate.controller.session_turns = gate
    return wait


def _seed_intervening_turn(engine, *, session_id, backend, outcome, created_at):
    hub_backend = _hub_backend(backend)
    with engine.begin() as conn:
        row = store.insert_delivery(
            conn,
            delivery_id=store.new_delivery_id(),
            session_id=session_id,
            priority="p3",
            state="queued",
            snapshot=store.message_snapshot(
                scope_id=None,
                session_id=session_id,
                platform="avibe",
                author="user",
                source="user",
                text="follow-up message",
                message_kind="original",
            ),
            dispatch_text="follow-up message",
        )
        turn_id = store.new_turn_id()
        store.claim_start_batch(
            conn,
            turn_id=turn_id,
            session_id=session_id,
            backend=hub_backend,
            deliveries=[row],
            dispatch_text="follow-up message",
        )
        turn = store.get_turn(conn, turn_id)
        store.bind_native_start(
            conn,
            turn_id,
            expected_version=turn["version"],
            runtime_key="test-runtime",
            runtime_turn_id="test-native-turn",
            native_turn_id="test-native-turn",
        )
        store.materialize_start_acceptance(conn, turn_id=turn_id, evidence={"kind": "test_acceptance"})
        store.terminalize_turn(
            conn,
            turn_id,
            outcome=outcome,
            settled_by="terminal_result",
            evidence_kind="terminal_result",
        )
        conn.execute(session_turns.update().where(session_turns.c.id == turn_id).values(created_at=created_at))


def _setup_idle_backend(gate, backend, *, session_id=SID, base=SID, active=False, events=None):
    controller = gate.controller
    controller.session_turns = gate
    key = f"{base}:/tmp"

    def record(name):
        if events is not None:
            events.append(name)

    if backend == "claude":
        client = SimpleNamespace(_vibe_agent_session_id=session_id, _vibe_runtime_base_session_id=base)
        controller.claude_sessions = {key: client}
        controller.claude_active_sessions = {key} if active else set()

        async def end_runtime(ck):
            record("teardown")
            controller.claude_sessions.pop(ck, None)
            controller.claude_active_sessions.discard(ck)
            return True

        controller.session_handler = SimpleNamespace(
            claude_sessions=controller.claude_sessions,
            cleanup_session=AsyncMock(),
        )
        controller.agent_service.agents["claude"] = SimpleNamespace(
            end_runtime_session=AsyncMock(side_effect=end_runtime)
        )
        return {"backend": "claude", "base_session_id": base, "composite_key": key}

    if backend == "codex":
        turn_state = {"active": "turn-1" if active else None}

        async def end_session(b):
            record("teardown")
            return {"interrupted": False, "process_killed": True}

        agent = SimpleNamespace(
            _session_mgr=SimpleNamespace(
                all_base_sessions=lambda: [base],
                get_cwd=lambda _: "/tmp",
                get_agent_session_id=lambda b: session_id if b == base else None,
            ),
            _turn_registry=SimpleNamespace(
                get_active_turn=lambda b: turn_state["active"] if b == base else None,
                has_pending_turn_start=lambda _b: False,
            ),
            transport_for_session=lambda _b: SimpleNamespace(is_alive=True, pid=123),
            end_session=AsyncMock(side_effect=end_session),
            _test_turn_state=turn_state,
        )
        controller.agent_service.agents["codex"] = agent
        return {"backend": "codex", "base_session_id": base, "composite_key": None}

    if backend == "opencode":
        poll_state = {"done": not active}
        task = SimpleNamespace(done=lambda: poll_state["done"], cancel=Mock())

        async def retire():
            record("teardown")
            return "stopped"

        agent = SimpleNamespace(
            _active_requests={base: task} if active else {},
            _session_manager=SimpleNamespace(
                get_request_session=lambda b: ("oc-1", "/tmp") if b == base else None,
                retire_request_session=Mock(side_effect=lambda _b: record("retire_req")),
                list_all=lambda: [],
            ),
            _session_last_activity={},
            retire_current_generation=AsyncMock(side_effect=retire),
            _test_poll_state=poll_state,
        )
        controller.agent_service.agents["opencode"] = agent
        return {"backend": "opencode", "base_session_id": base, "composite_key": None}

    assert backend == "antigravity"
    session = SimpleNamespace(
        base_session_id=base,
        agent_session_id=session_id,
        workdir="/tmp",
        client=SimpleNamespace(is_alive=True, pid=456),
        active_turn=SimpleNamespace(settled=False, request=None) if active else None,
        retired=False,
        native_session_id=None,
        current_model=None,
        turn_started_at=0,
        last_activity=0,
    )

    async def end_session(b):
        record("teardown")
        session.retired = True
        return {"interrupted": False, "process_killed": True}

    controller.agent_service.agents["antigravity"] = SimpleNamespace(
        _sessions={key: session},
        end_session=AsyncMock(side_effect=end_session),
    )
    return {"backend": "antigravity", "base_session_id": base, "composite_key": key}


def _full_wait_row(engine, delivery_id):
    with engine.connect() as conn:
        row = store.get_delivery(conn, delivery_id)
        assert row is not None
        return dict(row)


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("button_state", ["idle", "active"], ids=["disconnect-button", "stale-stop-button"])
async def test_idle_disconnect_with_quota_wait_sets_field_off_loop_and_leaves_wait_unchanged(
    managers, tmp_path, monkeypatch, backend, button_state
):
    gate, _, engine, _, _ = managers
    _wire_hub(gate, tmp_path, monkeypatch, backend=backend, mode="hub")
    wait = _seed_wait(gate, backend)
    before = _full_wait_row(engine, wait["id"])
    target = _setup_idle_backend(gate, backend)

    caller_thread = threading.get_ident()
    readers = []

    @event.listens_for(engine, "before_cursor_execute")
    def track_read(conn, cursor, sql, args, *rest):
        if sql.startswith("SELECT") and f"quota:{SID}" in args:
            readers.append(threading.get_ident())

    try:
        result = await end_running_agent(gate.controller, state=button_state, session_id=SID, **target)
    finally:
        event.remove(engine, "before_cursor_execute", track_read)

    assert result["ok"] is True
    assert result["action"] == "ended"
    assert result["quota_wait_remains"] is True
    assert len(readers) == 2 and caller_thread not in readers
    assert _full_wait_row(engine, wait["id"]) == before


@pytest.mark.parametrize("backend", BACKENDS)
async def test_idle_disconnect_without_quota_wait_omits_field(managers, tmp_path, monkeypatch, backend):
    gate, _, _, _, _ = managers
    _wire_hub(gate, tmp_path, monkeypatch, backend=backend, mode="hub")
    target = _setup_idle_backend(gate, backend)

    result = await end_running_agent(gate.controller, state="idle", session_id=SID, **target)

    assert result["ok"] is True
    assert result["action"] == "ended"
    assert "quota_wait_remains" not in result


@pytest.mark.parametrize("backend", BACKENDS)
async def test_idle_disconnect_when_wait_read_raises_omits_field_logs_once_and_keeps_ok(
    managers, tmp_path, monkeypatch, caplog, backend
):
    gate, _, engine, _, _ = managers
    _wire_hub(gate, tmp_path, monkeypatch, backend=backend, mode="hub")
    wait = _seed_wait(gate, backend)
    before = _full_wait_row(engine, wait["id"])
    events = []
    target = _setup_idle_backend(gate, backend, events=events)

    caller_thread = threading.get_ident()
    readers = []

    @event.listens_for(engine, "before_cursor_execute")
    def fail_wait_read(conn, cursor, sql, args, *rest):
        if sql.startswith("SELECT") and f"quota:{SID}" in args:
            readers.append(threading.get_ident())
            events.append("wait_read")
            raise RuntimeError("private wait read error")

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="core.services.running_agents"):
        try:
            result = await end_running_agent(gate.controller, state="idle", session_id=SID, **target)
        finally:
            event.remove(engine, "before_cursor_execute", fail_wait_read)

    assert result["ok"] is True
    assert result["action"] == "ended"
    assert "quota_wait_remains" not in result
    assert "private wait read error" not in str(result)
    assert len(readers) == 1 and caller_thread not in readers
    assert events.index("teardown") < events.index("wait_read")
    warn_records = [
        r for r in caplog.records if r.name == "core.services.running_agents" and r.levelno == logging.WARNING
    ]
    assert len(warn_records) == 1
    assert "private wait read error" not in warn_records[0].getMessage()
    assert warn_records[0].exc_info is None
    assert _full_wait_row(engine, wait["id"]) == before


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("intervening_outcome", ["completed", "failed"], ids=["answered", "failed"])
async def test_idle_disconnect_after_intervening_turn_reports_remaining_wait(
    managers, tmp_path, monkeypatch, backend, intervening_outcome
):
    gate, _, engine, _, _ = managers
    _wire_hub(gate, tmp_path, monkeypatch, backend=backend, mode="hub")
    wait = _seed_wait(gate, backend, cut_created_at="2026-12-23T01:00:00Z")
    _seed_intervening_turn(
        engine,
        session_id=SID,
        backend=backend,
        outcome=intervening_outcome,
        created_at="2026-12-23T01:01:00Z",
    )
    before = _full_wait_row(engine, wait["id"])
    assert before["state"] == "queued"
    target = _setup_idle_backend(gate, backend)

    result = await end_running_agent(gate.controller, state="idle", session_id=SID, **target)

    assert result["ok"] is True
    assert result["action"] == "ended"
    assert result["quota_wait_remains"] is True
    assert _full_wait_row(engine, wait["id"]) == before


@pytest.mark.parametrize("backend", BACKENDS)
async def test_idle_disconnect_after_second_cut_shows_field_again(managers, tmp_path, monkeypatch, backend):
    gate, _, engine, _, _ = managers
    _wire_hub(gate, tmp_path, monkeypatch, backend=backend, mode="hub")
    _seed_wait(gate, backend, cut_created_at="2026-12-23T01:00:00Z")
    _seed_intervening_turn(
        engine,
        session_id=SID,
        backend=backend,
        outcome="completed",
        created_at="2026-12-23T01:01:00Z",
    )
    wait2 = _seed_wait(gate, backend, cut_created_at="2026-12-23T01:02:00Z")
    assert len(quota.cuts(wait2)) == 2
    before = _full_wait_row(engine, wait2["id"])
    target = _setup_idle_backend(gate, backend)

    result = await end_running_agent(gate.controller, state="idle", session_id=SID, **target)

    assert result["ok"] is True
    assert result["action"] == "ended"
    assert result["quota_wait_remains"] is True
    assert _full_wait_row(engine, wait2["id"]) == before


@pytest.mark.parametrize("backend", BACKENDS)
async def test_idle_disconnect_on_direct_account_omits_field(managers, tmp_path, monkeypatch, backend):
    gate, _, engine, _, _ = managers
    _wire_hub(gate, tmp_path, monkeypatch, backend=backend, mode="direct")
    wait = _seed_wait(gate, backend)
    before = _full_wait_row(engine, wait["id"])
    target = _setup_idle_backend(gate, backend)

    result = await end_running_agent(gate.controller, state="idle", session_id=SID, **target)

    assert result["ok"] is True
    assert result["action"] == "ended"
    assert "quota_wait_remains" not in result
    assert _full_wait_row(engine, wait["id"]) == before


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize(
    "clicked_has_wait",
    [True, False],
    ids=["clicked-waits-adapter-does-not", "clicked-does-not-wait-adapter-waits"],
)
async def test_stale_click_checks_clicked_session_not_rebound_adapter(
    managers, tmp_path, monkeypatch, backend, clicked_has_wait
):
    gate, _, engine, _, _ = managers
    _wire_hub(gate, tmp_path, monkeypatch, backend=backend, mode="hub")
    other_sid = "ses_other"
    _seed_session(engine, other_sid)
    waiting_sid = SID if clicked_has_wait else other_sid
    clicked_sid = SID
    adapter_sid = other_sid
    wait = _seed_wait(gate, backend, session_id=waiting_sid)
    before = _full_wait_row(engine, wait["id"])
    target = _setup_idle_backend(gate, backend, session_id=adapter_sid, base="shared-base")

    result = await end_running_agent(gate.controller, state="idle", session_id=clicked_sid, **target)

    assert result["ok"] is True
    assert result["action"] == "ended"
    if clicked_has_wait:
        assert result["quota_wait_remains"] is True
    else:
        assert "quota_wait_remains" not in result
    assert _full_wait_row(engine, wait["id"]) == before


@pytest.mark.parametrize("backend", ["codex", "claude", "antigravity"])
async def test_unlinked_click_without_session_id_falls_back_to_adapter_session(
    managers, tmp_path, monkeypatch, backend
):
    gate, _, engine, _, _ = managers
    _wire_hub(gate, tmp_path, monkeypatch, backend=backend, mode="hub")
    wait = _seed_wait(gate, backend, session_id=SID)
    before = _full_wait_row(engine, wait["id"])
    target = _setup_idle_backend(gate, backend, session_id=SID, base="shared-base")

    result = await end_running_agent(gate.controller, state="idle", session_id=None, **target)

    assert result["ok"] is True
    assert result["action"] == "ended"
    assert result["quota_wait_remains"] is True
    assert _full_wait_row(engine, wait["id"]) == before


@pytest.mark.parametrize("backend", BACKENDS)
async def test_second_press_after_failed_stop_and_failed_first_teardown_reports_wait_remains(
    managers, tmp_path, monkeypatch, backend
):
    gate, _, engine, _, _ = managers
    _wire_hub(gate, tmp_path, monkeypatch, backend=backend, mode="hub")
    wait = _seed_wait(gate, backend)
    before = _full_wait_row(engine, wait["id"])
    target = _setup_idle_backend(gate, backend, active=True)

    # First press (Stop): the active turn stops on the adapter (leaving it idle),
    # while retiring the wait fails — and on codex/antigravity the first teardown
    # also fails so the idle runtime stays alive for the second press.
    async def stop_leaves_idle(_ctx):
        if backend == "claude":
            gate.controller.claude_active_sessions.clear()
        elif backend == "codex":
            gate.controller.agent_service.agents["codex"]._test_turn_state["active"] = None
        elif backend == "opencode":
            gate.controller.agent_service.agents["opencode"]._test_poll_state["done"] = True
        elif backend == "antigravity":
            session = gate.controller.agent_service.agents["antigravity"]._sessions[target["composite_key"]]
            session.active_turn = None
        return True

    gate.controller.command_handler = SimpleNamespace(handle_stop=AsyncMock(side_effect=stop_leaves_idle))

    if backend in ("codex", "antigravity"):
        adapter = gate.controller.agent_service.agents[backend]
        real_end = adapter.end_session.side_effect
        calls = {"n": 0}

        async def fail_first_then_succeed(b):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("transient retire failure")
            return await real_end(b)

        adapter.end_session = AsyncMock(side_effect=fail_first_then_succeed)

    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TRIGGER refuse_retire BEFORE UPDATE ON message_deliveries "
            "WHEN NEW.state='retired' BEGIN SELECT RAISE(ABORT, 'retire blocked'); END"
        )
    try:
        first = await end_running_agent(gate.controller, state="active", session_id=SID, **target)
    finally:
        with engine.begin() as conn:
            conn.exec_driver_sql("DROP TRIGGER refuse_retire")

    assert first["ok"] is False
    assert _full_wait_row(engine, wait["id"]) == before

    # Second press arrives while the browser may still hold stale state="active",
    # lands in the idle path, frees the adapter, and reports that the wait remains.
    second = await end_running_agent(gate.controller, state="active", session_id=SID, **target)

    assert second["ok"] is True
    assert second["action"] == "ended"
    assert second["quota_wait_remains"] is True
    assert _full_wait_row(engine, wait["id"]) == before


@pytest.mark.parametrize("backend", BACKENDS)
async def test_idle_disconnect_without_session_id_omits_field_and_skips_wait_read(
    managers, tmp_path, monkeypatch, backend
):
    gate, _, engine, _, _ = managers
    _wire_hub(gate, tmp_path, monkeypatch, backend=backend, mode="hub")
    wait = _seed_wait(gate, backend)
    before = _full_wait_row(engine, wait["id"])
    target = _setup_idle_backend(gate, backend, session_id=None, base="unlinked-base")

    reads = []

    @event.listens_for(engine, "before_cursor_execute")
    def track_read(conn, cursor, sql, args, *rest):
        if sql.startswith("SELECT") and any(isinstance(a, str) and a.startswith("quota:") for a in args):
            reads.append(sql)

    try:
        result = await end_running_agent(gate.controller, state="idle", session_id=None, **target)
    finally:
        event.remove(engine, "before_cursor_execute", track_read)

    assert result["ok"] is True
    assert result["action"] == "ended"
    assert "quota_wait_remains" not in result
    assert reads == []
    assert _full_wait_row(engine, wait["id"]) == before


async def test_antigravity_idle_disconnect_after_first_subagent_turn_keeps_pinned_id_across_reuse_and_refresh(
    managers, tmp_path, monkeypatch
):
    from modules.agents.antigravity import agent as agy_mod
    from modules.agents.antigravity.agent import AntigravityAgent, AntigravityLaunchSpec
    from modules.agents.base import AgentRequest
    from storage.sessions_service import SQLiteSessionsService

    gate, _, engine, _, _ = managers
    _wire_hub(gate, tmp_path, monkeypatch, backend="antigravity", mode="hub")
    wait = _seed_wait(gate, "antigravity", anchor=ANCHOR)
    before = _full_wait_row(engine, wait["id"])

    context = _context()
    context.platform_specific["agent_session_target"].update(agent_backend="antigravity", session_anchor=ANCHOR)
    request = AgentRequest(
        context=context,
        message="hello",
        user_message="hello",
        working_path="/tmp",
        base_session_id=SUB,
        composite_session_id=f"{SUB}:/tmp",
        session_key="avibe::project::p1",
        subagent_name="review:worker",
    )

    class _FakeAcpClient:
        is_alive = True
        pid = 456
        supports_additional_directories = True
        supports_resume = True
        supports_fork = False
        agent_info: dict = {}

        def __init__(self, *_args, **_kwargs):
            pass

        def on_notification(self, _cb):
            pass

        def on_server_request(self, _cb):
            pass

        async def start(self):
            pass

        async def initialize(self, **_kwargs):
            pass

        async def session_new(self, *_args, **_kwargs):
            return {"sessionId": "native-reviewer", "configOptions": []}

        async def session_resume(self, native_id, *_args, **_kwargs):
            return {"sessionId": native_id, "configOptions": []}

        async def close(self):
            self.is_alive = False

    monkeypatch.setattr(agy_mod, "AcpClient", _FakeAcpClient)
    monkeypatch.setattr(agy_mod, "authenticate_antigravity_client", AsyncMock())
    monkeypatch.setattr(agy_mod, "record_antigravity_live_models", Mock())

    adapter = object.__new__(AntigravityAgent)
    adapter._sessions = {}
    adapter._session_locks = {}
    adapter._selection_states = {}
    adapter.antigravity_config = SimpleNamespace(auth_mode="oauth-personal")
    adapter.controller = gate.controller
    spec = AntigravityLaunchSpec(
        command=("agy",),
        cwd="/tmp",
        auth_fingerprint="fp",
        caller_env=(),
        managed_skills_env=(),
        managed_path="",
        rules_dirs=(),
        rules_digest="",
        renewal_epoch=0,
    )

    with closing(SQLiteSessionsService(Path(engine.url.database))) as service:
        def bind(key, backend, anchor, native, **kwargs):
            return service.bind_agent_session(
                scope_key=key, agent_name=backend, session_anchor=anchor, native_session_id=native, **kwargs
            )

        adapter.sessions = SimpleNamespace(
            bind_agent_session=bind,
            get_agent_session_id=lambda *_a, **_kw: None,
            get_native_session_id=lambda *_a, **_kw: None,
        )
        runtime = await adapter._get_or_create_session(
            request,
            runtime_key=request.composite_session_id,
            agent_session_id=SID,
            spec=spec,
            launch_env={},
        )
        hidden = runtime.agent_session_id
        assert hidden and hidden != SID
        assert runtime.pinned_agent_session_id == SID
        assert runtime.active_turn is None

        # Pin 1: kept on reuse of the live session.
        reused = await adapter._get_or_create_session(
            request,
            runtime_key=request.composite_session_id,
            agent_session_id=hidden,
            spec=spec,
            launch_env={},
        )
        assert reused is runtime
        assert reused.pinned_agent_session_id == SID
        assert reused.agent_session_id == hidden

        # Pin 2: kept on a catalog refresh replacing the transport.
        refreshed = await adapter._get_or_create_session(
            request,
            runtime_key=request.composite_session_id,
            agent_session_id=hidden,
            spec=spec,
            launch_env={},
            refresh=reused,
        )
        assert refreshed is not reused
        assert refreshed.pinned_agent_session_id == SID
        assert refreshed.agent_session_id == hidden

    async def end_session(_base):
        refreshed.retired = True
        return {"interrupted": False, "process_killed": True}

    adapter._sessions[refreshed.runtime_key] = refreshed
    adapter.end_session = AsyncMock(side_effect=end_session)
    gate.controller.agent_service.agents["antigravity"] = adapter

    # Without a clicked Session id (orphan strip / close-after), idle Disconnect
    # falls back to the adapter's preserved pinned Session id instead of hidden.
    result = await end_running_agent(
        gate.controller,
        backend="antigravity",
        state="idle",
        session_id=None,
        base_session_id=SUB,
        composite_key=refreshed.runtime_key,
    )

    assert result["ok"] is True
    assert result["action"] == "ended"
    assert result["quota_wait_remains"] is True
    assert _full_wait_row(engine, wait["id"]) == before


@pytest.mark.parametrize("backend", BACKENDS)
async def test_idle_disconnect_while_wait_is_being_claimed_reports_wait_remains(
    managers, tmp_path, monkeypatch, backend
):
    gate, _, engine, _, _ = managers
    _wire_hub(gate, tmp_path, monkeypatch, backend=backend, mode="hub")
    wait = _seed_wait(gate, backend, anchor=ANCHOR)
    trial = _claim(gate, _observe(gate))
    assert trial
    before = _full_wait_row(engine, wait["id"])
    assert before["state"] == "claimed"
    target = _setup_idle_backend(gate, backend, session_id=SID, base=SUB)

    result = await end_running_agent(gate.controller, state="idle", session_id=SID, **target)

    assert result["ok"] is True
    assert result["action"] == "ended"
    assert result["quota_wait_remains"] is True
    assert _full_wait_row(engine, wait["id"]) == before


@pytest.mark.parametrize("backend", BACKENDS)
async def test_idle_disconnect_with_running_continuation_omits_field(
    managers, tmp_path, monkeypatch, backend
):
    gate, _, engine, _, _ = managers
    _wire_hub(gate, tmp_path, monkeypatch, backend=backend, mode="hub")
    wait = _seed_wait(gate, backend, anchor=ANCHOR)
    trial = _claim(gate, _observe(gate))
    assert trial
    with engine.begin() as conn:
        assert store.bind_native_start(
            conn,
            trial,
            expected_version=store.get_turn(conn, trial)["version"],
            runtime_key="runtime",
            runtime_turn_id="active",
            native_turn_id=f"native-{trial}",
        )
        store.materialize_start_acceptance(conn, turn_id=trial, evidence={"kind": "fixture"})
        assert quota.pending(conn, SID) is None
        assert store.active_turn(conn, SID)["id"] == trial
    before = _full_wait_row(engine, wait["id"])
    assert before["state"] == "accepted"
    target = _setup_idle_backend(gate, backend, session_id=SID, base=SUB)

    result = await end_running_agent(gate.controller, state="idle", session_id=SID, **target)

    assert result["ok"] is True
    assert result["action"] == "ended"
    assert "quota_wait_remains" not in result
    assert _full_wait_row(engine, wait["id"]) == before


@pytest.mark.parametrize("backend", BACKENDS)
async def test_idle_disconnect_when_wait_accepted_during_teardown_omits_field(
    managers, tmp_path, monkeypatch, backend
):
    gate, _, engine, _, _ = managers
    _wire_hub(gate, tmp_path, monkeypatch, backend=backend, mode="hub")
    wait = _seed_wait(gate, backend)
    observed = _observe(gate)
    assert observed.delivery_id == wait["id"]
    target = _setup_idle_backend(gate, backend)

    def accept_during_teardown():
        trial = _claim(gate, observed)
        assert trial
        with engine.begin() as conn:
            assert store.bind_native_start(
                conn,
                trial,
                expected_version=store.get_turn(conn, trial)["version"],
                runtime_key="runtime",
                runtime_turn_id="active",
                native_turn_id=f"native-{trial}",
            )
            store.materialize_start_acceptance(conn, turn_id=trial, evidence={"kind": "fixture"})

    if backend == "claude":
        agent = gate.controller.agent_service.agents["claude"]
        orig = agent.end_runtime_session.side_effect

        async def wrapped(ck):
            accept_during_teardown()
            return await orig(ck)

        agent.end_runtime_session = AsyncMock(side_effect=wrapped)
    elif backend in ("codex", "antigravity"):
        agent = gate.controller.agent_service.agents[backend]
        orig = agent.end_session.side_effect

        async def wrapped(b):
            accept_during_teardown()
            return await orig(b)

        agent.end_session = AsyncMock(side_effect=wrapped)
    else:
        agent = gate.controller.agent_service.agents["opencode"]
        orig = agent.retire_current_generation.side_effect

        async def wrapped():
            accept_during_teardown()
            return await orig()

        agent.retire_current_generation = AsyncMock(side_effect=wrapped)

    result = await end_running_agent(gate.controller, state="idle", session_id=SID, **target)

    assert result["ok"] is True
    assert result["action"] == "ended"
    assert "quota_wait_remains" not in result
    assert _full_wait_row(engine, wait["id"])["state"] == "accepted"


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("running", [False, True], ids=["beside-turn", "running-continuation"])
async def test_idle_disconnect_after_accepted_stop_waiting_for_db_omits_field(
    managers, tmp_path, monkeypatch, backend, running
):
    gate, _, engine, other, _ = managers
    _wire_hub(gate, tmp_path, monkeypatch, backend=backend, mode="hub")
    wait = _seed_wait(gate, backend, anchor=ANCHOR)
    if running:
        tid = _claim(gate, _observe(gate))
        assert tid
        with engine.begin() as conn:
            assert store.bind_native_start(
                conn,
                tid,
                expected_version=store.get_turn(conn, tid)["version"],
                runtime_key="runtime",
                runtime_turn_id="active",
                native_turn_id=f"native-{tid}",
            )
            store.materialize_start_acceptance(conn, turn_id=tid, evidence={"kind": "fixture"})
        gate._active_identity = lambda _backend, _sid, logical_id: (logical_id, f"native-{logical_id}")
    else:
        tid, _ = await _activate(gate, text="separate work")
    before = _full_wait_row(engine, wait["id"])
    target = _setup_idle_backend(gate, backend, session_id=SID, base=SUB)

    with other.connect() as lock:
        lock.exec_driver_sql("BEGIN IMMEDIATE")
        stop = await gate.cancel(SID, person_stop=True)
        assert stop["interrupt_accepted"] is True
        assert _full_wait_row(engine, wait["id"]) == before

        result = await end_running_agent(gate.controller, state="idle", session_id=SID, **target)

    await _recorded(gate, tid)
    assert result["ok"] is True
    assert result["action"] == "ended"
    assert "quota_wait_remains" not in result


def _install_end_hold(gate, session_id: str) -> _EndQueueHold:
    loop = asyncio.get_running_loop()
    hold = _EndQueueHold()
    hold.expiry = loop.call_later(gate.END_QUEUE_LIMIT_SECONDS, gate._release_end_hold, session_id, hold)
    gate._end_queue_holders[session_id] = hold
    gate._resetting_conversations.add(session_id)
    return hold


def _wrap_idle_teardown(gate, backend: str, wrapper):
    agent = gate.controller.agent_service.agents[backend]
    if backend == "claude":
        orig = agent.end_runtime_session.side_effect

        async def _call(ck):
            return await wrapper(lambda: orig(ck))

        mock = AsyncMock(side_effect=_call)
        agent.end_runtime_session = mock
        return mock
    if backend in ("codex", "antigravity"):
        orig = agent.end_session.side_effect

        async def _call(b):
            return await wrapper(lambda: orig(b))

        mock = AsyncMock(side_effect=_call)
        agent.end_session = mock
        return mock
    assert backend == "opencode"
    orig = agent.retire_current_generation.side_effect

    async def _call():
        return await wrapper(orig)

    mock = AsyncMock(side_effect=_call)
    agent.retire_current_generation = mock
    return mock


def _accept_wait(gate, engine, observed):
    trial = _claim(gate, observed)
    assert trial
    with engine.begin() as conn:
        assert store.bind_native_start(
            conn,
            trial,
            expected_version=store.get_turn(conn, trial)["version"],
            runtime_key="runtime",
            runtime_turn_id="active",
            native_turn_id=f"native-{trial}",
        )
        store.materialize_start_acceptance(conn, turn_id=trial, evidence={"kind": "fixture"})
    return trial


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("with_hold", [False, True], ids=["without-hold", "with-hold"])
async def test_idle_disconnect_beside_real_wait_with_and_without_hold(
    managers, tmp_path, monkeypatch, backend, with_hold
):
    gate, _, engine, _, _ = managers
    _wire_hub(gate, tmp_path, monkeypatch, backend=backend, mode="hub")
    wait = _seed_wait(gate, backend)
    before = _full_wait_row(engine, wait["id"])
    target = _setup_idle_backend(gate, backend)
    if with_hold:
        _install_end_hold(gate, SID)

    observed_hold_state = []
    real_check = gate.can_continue_after_stop

    async def spy_check(sid):
        observed_hold_state.append((sid in gate._end_queue_holders, sid in gate._resetting_conversations))
        return await real_check(sid)

    monkeypatch.setattr(gate, "can_continue_after_stop", spy_check)

    result = await end_running_agent(gate.controller, state="idle", session_id=SID, **target)

    assert result["ok"] is True
    assert result["action"] == "ended"
    assert result["quota_wait_remains"] is True
    assert observed_hold_state == [(False, False)]
    assert _full_wait_row(engine, wait["id"]) == before


@pytest.mark.parametrize("backend", BACKENDS)
async def test_double_click_idle_disconnect_under_hold_does_not_mutate_shared_result(
    managers, tmp_path, monkeypatch, backend
):
    gate, _, engine, _, _ = managers
    _wire_hub(gate, tmp_path, monkeypatch, backend=backend, mode="hub")
    wait = _seed_wait(gate, backend)
    before = _full_wait_row(engine, wait["id"])
    target = _setup_idle_backend(gate, backend)
    _install_end_hold(gate, SID)

    entered, release = asyncio.Event(), asyncio.Event()

    async def gated_teardown(call_orig):
        entered.set()
        await release.wait()
        return await call_orig()

    teardown_mock = _wrap_idle_teardown(gate, backend, gated_teardown)
    shared_results = []
    real_hold = gate.hold_queue_during_end

    async def capture_hold(*args, **kwargs):
        res = await real_hold(*args, **kwargs)
        shared_results.append(res)
        return res

    monkeypatch.setattr(gate, "hold_queue_during_end", capture_hold)

    first_task = asyncio.create_task(end_running_agent(gate.controller, state="idle", session_id=SID, **target))
    await asyncio.wait_for(entered.wait(), 2)
    second_task = asyncio.create_task(end_running_agent(gate.controller, state="idle", session_id=SID, **target))
    await asyncio.sleep(0)
    release.set()

    first, second = await asyncio.gather(first_task, second_task)

    teardown_mock.assert_awaited_once()
    assert len(shared_results) == 2 and shared_results[0] is shared_results[1]
    assert "quota_wait_remains" not in shared_results[0]
    assert first["ok"] is True and first["action"] == "ended" and first["quota_wait_remains"] is True
    assert second["ok"] is True and second["action"] == "ended" and second["quota_wait_remains"] is True
    assert first is not second and first is not shared_results[0] and second is not shared_results[0]
    assert _full_wait_row(engine, wait["id"]) == before


async def test_double_click_idle_disconnect_split_wait_does_not_leak_field_across_callers(
    managers, tmp_path, monkeypatch
):
    gate, _, engine, _, _ = managers
    _wire_hub(gate, tmp_path, monkeypatch, backend="codex", mode="hub")
    wait = _seed_wait(gate, "codex")
    observed = _observe(gate)
    target = _setup_idle_backend(gate, "codex")
    _install_end_hold(gate, SID)

    entered, release = asyncio.Event(), asyncio.Event()

    async def gated_teardown(call_orig):
        entered.set()
        await release.wait()
        return await call_orig()

    _wrap_idle_teardown(gate, "codex", gated_teardown)

    check_count = 0
    allow_second_check = asyncio.Event()
    real_remains = running_agents._quota_wait_remains

    async def staggered_remains(controller, sid):
        nonlocal check_count
        check_count += 1
        if check_count == 1:
            ans = await real_remains(controller, sid)
            _accept_wait(gate, engine, observed)
            allow_second_check.set()
            return ans
        await asyncio.wait_for(allow_second_check.wait(), 2)
        return await real_remains(controller, sid)

    monkeypatch.setattr(running_agents, "_quota_wait_remains", staggered_remains)

    first_task = asyncio.create_task(end_running_agent(gate.controller, state="idle", session_id=SID, **target))
    await asyncio.wait_for(entered.wait(), 2)
    second_task = asyncio.create_task(end_running_agent(gate.controller, state="idle", session_id=SID, **target))
    await asyncio.sleep(0)
    release.set()

    first, second = await asyncio.gather(first_task, second_task)

    assert first["ok"] is True and first["action"] == "ended" and first.get("quota_wait_remains") is True
    assert second["ok"] is True and second["action"] == "ended" and "quota_wait_remains" not in second
    assert _full_wait_row(engine, wait["id"])["state"] == "accepted"


@pytest.mark.parametrize("backend", BACKENDS)
async def test_wait_taken_up_between_hold_release_and_read_omits_field(
    managers, tmp_path, monkeypatch, backend
):
    gate, _, engine, _, _ = managers
    _wire_hub(gate, tmp_path, monkeypatch, backend=backend, mode="hub")
    wait = _seed_wait(gate, backend)
    observed = _observe(gate)
    target = _setup_idle_backend(gate, backend)
    _install_end_hold(gate, SID)

    async def take_up_on_release(_sid):
        _accept_wait(gate, engine, observed)

    monkeypatch.setattr(gate, "_resume_post_terminal", take_up_on_release)

    result = await end_running_agent(gate.controller, state="idle", session_id=SID, **target)

    assert result["ok"] is True
    assert result["action"] == "ended"
    assert "quota_wait_remains" not in result
    assert _full_wait_row(engine, wait["id"])["state"] == "accepted"


@pytest.mark.parametrize("backend", BACKENDS)
async def test_failed_idle_disconnect_omits_quota_wait_field(managers, tmp_path, monkeypatch, backend):
    gate, _, engine, _, _ = managers
    _wire_hub(gate, tmp_path, monkeypatch, backend=backend, mode="hub")
    wait = _seed_wait(gate, backend)
    before = _full_wait_row(engine, wait["id"])
    target = _setup_idle_backend(gate, backend)

    async def fail_teardown(_call_orig):
        raise RuntimeError("teardown failed")

    _wrap_idle_teardown(gate, backend, fail_teardown)
    spy = AsyncMock(wraps=running_agents._quota_wait_remains)
    monkeypatch.setattr(running_agents, "_quota_wait_remains", spy)

    result = await end_running_agent(gate.controller, state="idle", session_id=SID, **target)

    assert result["ok"] is False
    assert "quota_wait_remains" not in result
    spy.assert_not_awaited()
    assert _full_wait_row(engine, wait["id"]) == before


@pytest.mark.parametrize(
    "case",
    ["opencode_refused_abort", "unanswered_earlier_stop", "active_stopped", "stale_active_ended"],
)
async def test_active_and_failed_stop_answers_omit_quota_wait_field(managers, tmp_path, monkeypatch, case):
    gate, _, engine, _, _ = managers
    backend = "opencode" if case == "opencode_refused_abort" else "codex"
    _wire_hub(gate, tmp_path, monkeypatch, backend=backend, mode="hub")
    spy = AsyncMock(wraps=running_agents._quota_wait_remains)
    monkeypatch.setattr(running_agents, "_quota_wait_remains", spy)

    if case == "opencode_refused_abort":
        _seed_wait(gate, "opencode")
        await _active(gate, "opencode")
        row = _row(gate, "opencode", SID, monkeypatch)

        async def refused(ctx):
            ctx.platform_specific["stop_failure_reason"] = "refused"
            return False

        gate.controller.command_handler.handle_stop.side_effect = refused
        adapter = gate.controller.agent_service.agents["opencode"]
        adapter._session_manager = SimpleNamespace(get_request_session=lambda _: ("shared", "cwd"))
        adapter._bound_generation = lambda _: SimpleNamespace(abort_session=AsyncMock(return_value=False))
        monkeypatch.setattr(running_agents, "_turn_over", AsyncMock(return_value=True))
        task = adapter._active_requests[SID] = asyncio.create_task(asyncio.Event().wait())
        try:
            result = await end_running_agent(
                gate.controller,
                backend="opencode",
                state="active",
                session_id=SID,
                base_session_id=row["base_session_id"],
            )
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert result["ok"] is False and result["error"] == "stop_failed"
    elif case == "unanswered_earlier_stop":
        _seed_wait(gate, "codex")
        await _active(gate, "codex")
        with engine.connect() as conn:
            tid = store.active_turn(conn, SID)["id"]
        gate._signaling_stops[tid] = object()
        monkeypatch.setattr(running_agents, "_turn_over", AsyncMock(return_value=False))
        result = await end_running_agent(
            gate.controller, backend="codex", state="active", session_id=SID, base_session_id=SID
        )
        gate._signaling_stops.pop(tid, None)
        assert result["ok"] is False and result["error"] == "stop_failed"
    elif case == "active_stopped":
        _seed_wait(gate, "codex")
        await _active(gate, "codex")
        result = await end_running_agent(
            gate.controller, backend="codex", state="active", session_id=SID, base_session_id=SID
        )
        assert result["ok"] is True and result["action"] == "stopped"
    else:
        assert case == "stale_active_ended"
        gate.controller.session_turns = gate
        gate.controller.command_handler = None
        gate.controller.agent_service.agents["codex"] = SimpleNamespace(end_session=AsyncMock(return_value={}))
        result = await end_running_agent(
            gate.controller, backend="codex", state="active", session_id=SID, base_session_id=SID
        )
        assert result["ok"] is True and result["action"] == "ended"

    assert "quota_wait_remains" not in result
    spy.assert_not_awaited()
