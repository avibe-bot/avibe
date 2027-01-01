"""MESSAGE-DELIVERY-030: only a proven cut can continue in the original conversation."""
import asyncio
import json

import pytest

from core import process_isolation
from core.controller import Controller
from storage import message_deliveries as store
from tests.test_backend_failure_retry import _accepted_turn, _notices
from tests.test_native_restart_codex import _immediate
from tests.test_native_restart_final import claude_history
from tests.test_ui_session_stream import isolated_state  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [None, "model", "permission", "source", "thread", "client", "stop"])
async def test_reopen_checks_actual_writer_after_fence(monkeypatch, change):
    # Admission alone doesn't catch a replacement or a Stop during the
    # storage wait. Observe the actual SDK stream, not just the runner text.
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from core.native_dispatch_phase import DISPATCH_PHASE_PREWRITE, backend_dispatch_attempted, set_dispatch_phase
    from modules.agents.claude_agent import ClaudeAgent
    from tests.test_claude_agent_sessions import _StubController

    controller = _StubController()
    key = "test:/work"
    route = dict(agent_id="agent", cwd="/work", thread_id="thread", model="model", channel="direct",
                 source_id=None, reasoning_effort="high", permission_mode="mode", disallowed_tools=["denied"])
    context = SimpleNamespace(platform_specific={
        "turn_token": "turn", "native_restart": route,
        "agent_session_target": {"id": "session", "agent_backend": "claude", "native_session_id": "thread"},
    })
    set_dispatch_phase(context, DISPATCH_PHASE_PREWRITE)
    sent = []

    async def query(stream, **kwargs):
        sent.extend([item async for item in stream])

    client = SimpleNamespace(
        query=query, _vibe_native_session_id="thread", _vibe_current_model="model", _vibe_reasoning_effort="high",
        _vibe_agent_session_id="session", _transport=SimpleNamespace(_process=SimpleNamespace(pid=12345)),
        options=SimpleNamespace(permission_mode="mode", disallowed_tools=["denied"]),
    )
    controller.session_handler = SimpleNamespace(get_or_create_claude_session=AsyncMock(return_value=client))
    agent = ClaudeAgent(controller)
    agent.claude_sessions[key] = client
    agent._delete_ack = AsyncMock()
    agent._receive_messages = AsyncMock()
    monkeypatch.setattr(process_isolation, "capture_writer", lambda *args: {"pid": 12345})

    async def fence(ctx):
        assert backend_dispatch_attempted(ctx) is False
        if change == "model":
            client._vibe_current_model = "changed"
        elif change == "permission":
            client.options.disallowed_tools = []
        elif change == "source":
            route["source_id"] = "different"
        elif change == "thread":
            client._vibe_native_session_id = "other"
        elif change == "client":
            agent.claude_sessions[key] = object()
        elif change == "stop":
            raise RuntimeError("stop won")

    controller.session_turns = SimpleNamespace(fence_native_restart=AsyncMock(side_effect=fence))
    request = SimpleNamespace(
        context=context, message="[Harness: restart fact]", working_path="/work", base_session_id="test",
        composite_session_id=key, session_key="test", vibe_agent_id="agent", vibe_agent_model="model",
        input_metadata=None, files=None, subagent_name=None, subagent_model=None, subagent_reasoning_effort=None,
        ack_message_id=None, ack_reaction_message_id=None, ack_reaction_emoji=None,
    )
    if change:
        with pytest.raises(RuntimeError):
            await agent.handle_message(request)
        assert not sent and backend_dispatch_attempted(context) is False
    else:
        await agent.handle_message(request)
        await asyncio.sleep(0)
        assert [item["message"]["content"] for item in sent] == [request.message]
        assert sent[0]["uuid"] == context.platform_specific["run_route"]["claude_input"]
    controller.session_turns.fence_native_restart.assert_awaited_once_with(context)


def _survivor(tmp_path, monkeypatch):
    # Use direct delivery: a send-only Agent owes a separate closing reminder.
    from storage import turn_speech
    from storage.db import create_sqlite_engine

    with create_sqlite_engine().begin() as conn:
        turn_speech.set_backend(conn, "claude", False)
    cut = _accepted_turn(tmp_path, backend="claude")
    sid, tid, manager = cut.session_id, cut.turn_id, cut.manager
    claude_history(monkeypatch, tmp_path, cut.engine, sid, tid)
    manager.controller._session_id_from_context = Controller._session_id_from_context
    manager._active_identity = lambda *_: None
    manager._transport_can_deliver = lambda _: True
    updates = []
    monkeypatch.setattr(manager, "_publish_queue_update", updates.append)
    with cut.engine.begin() as conn:
        turn = store.get_turn(conn, tid)
        receipt = json.loads(turn["start_receipt_json"])
        receipt["run_route"]["thread_id"] = manager._native_thread(conn, sid, "claude")
        receipt["run_route"]["claude_writer"] = {"pid": 88, "birth": "boot:88"}
        assert store.cas_turn(conn, tid, expected_version=turn["version"], expected_states=("active",),
                              values={"start_receipt_json": json.dumps(receipt)})

    return cut, updates


@pytest.mark.parametrize("case", ["cut", "unknown", "alive", "torn", "changed_thread", "input", "uncertain_write",
                                  "live_tool", "old_server", "unreadable_birth", "repeat"])
def test_restart_decides_on_the_original_turn(isolated_state, tmp_path, monkeypatch, case):
    # Exercise startup rather than just the history reader. The same durable
    # input must never be submitted a second time, even across a lost receipt.
    from sqlalchemy import select
    from storage.models import agent_sessions
    from tests.test_backend_failure_retry import _restart

    cut, _ = _survivor(tmp_path, monkeypatch)
    file, = (tmp_path / "claude" / "projects").glob("*/*.jsonl")
    rows = file.read_text().splitlines()
    last = json.loads(rows[-1])
    last["message"].update(stop_reason="tool_use", content=[dict(
        type="tool_use", id="call-1", name="Bash", input={"command": "python3 sink.py write"},
    )])
    file.write_text("\n".join([*rows[:-1], json.dumps(last)]) + ("" if case == "torn" else "\n"))
    with cut.engine.begin() as conn:
        turn = store.get_turn(conn, cut.turn_id)
        receipt = json.loads(turn["start_receipt_json"])
        route = receipt["run_route"]
        route.update(agent_id=conn.scalar(select(agent_sessions.c.agent_id).where(agent_sessions.c.id == cut.session_id)),
                     model="test-model", channel="direct", permission_mode="mode", disallowed_tools=[],
                     claude_written_at=100.0)
        route["claude_writer"]["worker_fingerprint"] = process_isolation.fingerprint_process_marker("fixture")
        if case == "changed_thread":
            route["thread_id"] = "other"
        assert store.cas_turn(conn, cut.turn_id, expected_version=turn["version"], expected_states=("active",),
                              values={"start_receipt_json": json.dumps(receipt)})
    monkeypatch.setattr(process_isolation, "writer_state", lambda owner: case if case in ("unknown", "alive") else "gone")
    # A marked process isn't necessarily part of this cut: an earlier
    # server could even have the same executable as the open command.
    from types import SimpleNamespace
    from vibe import runtime

    marked = []
    if case in ("live_tool", "old_server", "unreadable_birth"):
        marked.append(SimpleNamespace(pid=89, name=lambda: "python3", is_running=lambda: True, status=lambda: "running"))
    monkeypatch.setattr(process_isolation, "processes_carrying_marker", lambda *args, **kwargs: marked)
    monkeypatch.setattr(runtime, "process_start_seconds", lambda pid: {"live_tool": 110, "old_server": 90}.get(case))
    if case == "input":
        _immediate(cut)
    _restart(cut)
    if case in ("cut", "uncertain_write", "live_tool", "old_server", "unreadable_birth", "repeat"):
        assert len(cut.starts) == 1
        assert cut.contexts[0].platform_specific["turn_token"] == cut.turn_id
        fact = cut.starts[0][1]
        assert "sink.py" not in fact and "完成剩余工作" not in fact
        assert ("python3 is still running" in fact) == (case == "live_tool")
        assert ("A command may still be running." in fact) == (case == "unreadable_birth")
        if case != "live_tool":
            assert "python3 was running then" in fact
        assert not _notices(cut.engine, cut.session_id)
        if case == "repeat":
            # Unlike losing an uncertain write, cutting a re-bound generation
            # earns one continuation of its own, subject to the streak limit.
            from uuid import uuid4

            for generation in (2, 3):
                asyncio.run(cut.manager.fence_native_restart(cut.contexts[-1]))
                anchor = str(uuid4())
                second = dict(route, claude_input=anchor, claude_writer=dict(route["claude_writer"], pid=88 + generation))
                with cut.engine.begin() as conn:
                    turn = store.get_turn(conn, cut.turn_id)
                    assert store.bind_native_start(
                        conn, cut.turn_id, expected_version=turn["version"], runtime_key="same",
                        runtime_turn_id=f"runtime-{generation}", native_turn_id=f"native-{generation}", execution=second,
                    )
                with file.open("a") as stream:
                    stream.write(json.dumps(dict(last, type="user", uuid=anchor, parentUuid=last["uuid"],
                                                 message=dict(role="user", content=cut.starts[-1][1]))) + "\n")
                _restart(cut)
                assert len(cut.starts) == 2
                assert len(_notices(cut.engine, cut.session_id)) == generation - 2
                if generation == 2:
                    assert cut.contexts[-1].platform_specific["native_restart"]["claude_input"] == anchor
                    assert "between two steps" in cut.starts[-1][1]
        if case == "uncertain_write":
            asyncio.run(cut.manager.fence_native_restart(cut.contexts[0]))
            _restart(cut)
            assert len(cut.starts) == 1 and len(_notices(cut.engine, cut.session_id)) == 1
    else:
        assert all("[Harness: Avibe stopped" not in text for _, text in cut.starts)
        assert len(_notices(cut.engine, cut.session_id)) == 1


@pytest.mark.parametrize("steps, running, expected", [
    (("python3",), {"python3"}, "python3 is still running; it may have taken effect even if it is marked as aborted."),
    (("python3",), None, "python3 was running then; it may have taken effect even if it is marked as aborted. "
                         "A command may still be running."),
    ((), None, "A command may still be running."),
    (("python3", "python3"), {"python3"}, "python3 and python3 were running then; they may have taken effect even if "
                                          "they are marked as aborted. A command may still be running."),
])
def test_cut_fact_retains_effect_warning_when_the_live_command_is_unclear(steps, running, expected):
    # A name shared by two commands can't prove that both survived.
    from datetime import datetime, timezone
    from core.restart_resume import restart_line

    now = datetime(2026, 12, 28, 3, 0, 1, tzinfo=timezone.utc).astimezone()
    stamp = now.isoformat(sep=" ")[:19] + " UTC" + now.isoformat()[-6:]
    where = "" if steps else " between two steps"
    assert restart_line(steps, now, frozenset(running) if running else None) == (
        f"[Harness: Avibe stopped and cut this work off{where}; it is back since {stamp}. {expected} "
        "This is not a new request: the work goes on from here]"
    )


def test_init_may_bind_only_the_accepted_input_once(isolated_state, tmp_path, monkeypatch):
    # A new CLI has no thread id at query time. Unlike final-only recovery,
    # a reopen must not infer it later from a possibly changed Session binding.
    cut, _ = _survivor(tmp_path, monkeypatch)
    with cut.engine.begin() as conn:
        turn = store.get_turn(conn, cut.turn_id)
        receipt = json.loads(turn["start_receipt_json"])
        route = receipt["run_route"]
        original = route.pop("thread_id")
        assert store.cas_turn(conn, cut.turn_id, expected_version=turn["version"], expected_states=("active",),
                              values={"start_receipt_json": json.dumps(receipt)})

    async def init():
        await cut.manager.record_claude_thread(cut.turn_id, "other-input", "wrong")
        await cut.manager.record_claude_thread(cut.turn_id, route["claude_input"], original)
        await cut.manager.record_claude_thread(cut.turn_id, route["claude_input"], "conflict")

    asyncio.run(init())
    with cut.engine.connect() as conn:
        assert store.recorded_execution(store.get_turn(conn, cut.turn_id)) == dict(route, thread_id=original)


def test_only_a_new_generation_can_replace_the_primary(isolated_state, tmp_path, monkeypatch):
    # setdefault on run_route carried a dead writer and the original UUID
    # through rebind. A later cut would read the wrong primary's chain.
    cut, _ = _survivor(tmp_path, monkeypatch)
    with cut.engine.begin() as conn:
        turn = store.get_turn(conn, cut.turn_id)
        first = store.recorded_execution(turn)
        second = dict(first, claude_input="continuation", claude_writer={"pid": 89, "birth": "boot:89"})
        rotated = store.rotate_restart_generation(conn, cut.turn_id, expected_version=turn["version"],
                                                  streak=1, response_seq=None)
        assert rotated and store.recorded_execution(rotated) == first
        for execution in (second, first):
            rotated = store.bind_native_start(conn, cut.turn_id, expected_version=rotated["version"],
                                              runtime_key="new", runtime_turn_id="next", native_turn_id="new-native",
                                              execution=execution)
            assert rotated and store.recorded_execution(rotated) == second
