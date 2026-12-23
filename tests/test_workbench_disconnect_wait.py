"""Idle Workbench Disconnect reports when a Session's quota wait remains."""

import logging
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import event

from core.services.running_agents import end_running_agent
from storage import message_deliveries as store
from tests.test_quota_continuation import SID
from tests.test_session_delivery_fsm import _fsm_schema_template, managers  # noqa: F401
from tests.test_workbench_stop_wait import BACKENDS, _waiting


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
        controller.agent_service.agents["claude"] = SimpleNamespace(end_runtime_session=AsyncMock(side_effect=end_runtime))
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
    managers, backend, button_state
):
    gate, _, engine, _, _ = managers
    wait = _waiting(gate, backend)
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
    assert len(readers) == 1 and caller_thread not in readers
    assert _full_wait_row(engine, wait["id"]) == before


@pytest.mark.parametrize("backend", BACKENDS)
async def test_idle_disconnect_without_quota_wait_omits_field(managers, backend):
    gate, _, _, _, _ = managers
    target = _setup_idle_backend(gate, backend)

    result = await end_running_agent(gate.controller, state="idle", session_id=SID, **target)

    assert result["ok"] is True
    assert result["action"] == "ended"
    assert "quota_wait_remains" not in result


@pytest.mark.parametrize("backend", BACKENDS)
async def test_idle_disconnect_when_wait_read_raises_omits_field_logs_once_and_keeps_ok(
    managers, caplog, backend
):
    gate, _, engine, _, _ = managers
    wait = _waiting(gate, backend)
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
    warn_records = [r for r in caplog.records if r.name == "core.services.running_agents" and r.levelno == logging.WARNING]
    assert len(warn_records) == 1
    assert _full_wait_row(engine, wait["id"]) == before


@pytest.mark.parametrize("backend", BACKENDS)
async def test_second_press_after_failed_stop_landing_in_idle_path_reports_wait_remains(managers, backend):
    gate, _, engine, _, _ = managers
    wait = _waiting(gate, backend)
    before = _full_wait_row(engine, wait["id"])
    target = _setup_idle_backend(gate, backend, active=True)

    # First press (Stop): the active turn stops on the adapter (leaving it idle),
    # while the wait cannot be retired (and for codex/antigravity the first
    # teardown also fails so the idle runtime stays alive for the second press).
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
async def test_idle_disconnect_without_session_id_omits_field_and_skips_wait_read(managers, monkeypatch, backend):
    gate, _, engine, _, _ = managers
    wait = _waiting(gate, backend)
    before = _full_wait_row(engine, wait["id"])
    target = _setup_idle_backend(gate, backend, session_id=None, base="unlinked-base")
    spy = AsyncMock(wraps=gate.has_quota_wait)
    monkeypatch.setattr(gate, "has_quota_wait", spy)

    result = await end_running_agent(gate.controller, state="idle", session_id=None, **target)

    assert result["ok"] is True
    assert result["action"] == "ended"
    assert "quota_wait_remains" not in result
    spy.assert_not_awaited()
    assert _full_wait_row(engine, wait["id"]) == before
