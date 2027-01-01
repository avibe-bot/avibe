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
from vibe.ui_server import _session_runtime_projection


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
        receipt["run_route"]["claude_written_at"] = 100.0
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
    if case == "alive":
        assert not cut.starts and not _notices(cut.engine, cut.session_id)
        assert asyncio.run(cut.manager.turn_state_async(cut.session_id))["leftover_since"]
    elif case in ("cut", "uncertain_write", "live_tool", "old_server", "unreadable_birth", "repeat"):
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


@pytest.mark.parametrize("confirmed", [True, False])
def test_person_stop_must_end_the_writer_before_releasing_next(isolated_state, tmp_path, monkeypatch, confirmed):
    # A stale-runtime release used to start the next word beside a writer
    # that the normal in-memory Stop could no longer reach.
    from modules.agents import claude_process_reaper

    cut, _ = _survivor(tmp_path, monkeypatch)
    manager, sid, tid = cut.manager, cut.session_id, cut.turn_id
    import threading

    signals = []
    state = "alive"
    entered, release = threading.Event(), threading.Event()

    def stop(owner, written_at):
        nonlocal state
        with cut.engine.connect() as conn:
            turn = store.get_turn(conn, tid)
            assert turn["state"] == "active" and store.person_stop_origin(turn)
        assert not cut.starts
        assert written_at == 100.0
        signals.append(owner)
        if confirmed:
            entered.set()
            assert release.wait(5)
            state = "gone"
        return confirmed

    monkeypatch.setattr(process_isolation, "writer_state", lambda owner: state)
    monkeypatch.setattr(claude_process_reaper, "stop_leftover_writer", stop, raising=False)

    async def exercise():
        await manager.recover_durable_delivery_state(service_restart=True)
        assert not signals
        with cut.engine.begin() as conn:
            store.enqueue_queued(conn, scope_id=None, session_id=sid, text="next")
        first = asyncio.create_task(manager.cancel(sid, person_stop=True))
        if confirmed:
            # A second Stop while this one is in the OS must neither signal
            # twice nor land on the successor when the first releases FIFO.
            assert await asyncio.to_thread(entered.wait, 3)
            second = asyncio.create_task(manager.cancel(sid, person_stop=True))
            try:
                await asyncio.sleep(0)  # The second press pins the Turn before waiting on the Stop lock.
                assert not second.done() and not cut.starts
            finally:
                release.set()
            assert (await second)["status"] == "stale_released"
        result = await first
        assert signals == [{"pid": 88, "birth": "boot:88"}]
        assert result["ok"] is confirmed
        if not confirmed:
            await manager.recover_durable_delivery_state(service_restart=True)
            assert not cut.starts and (await manager.turn_state_async(sid))["leftover_since"]
        elif sid in manager.in_flight:
            await asyncio.wait_for(manager.in_flight[sid].task, 1)

    asyncio.run(exercise())
    with cut.engine.connect() as conn:
        turn = store.get_turn(conn, tid)
        assert turn["terminal_outcome"] == ("canceled" if confirmed else None)
    assert cut.starts == ([(sid, "next")] if confirmed else [])
    assert not _notices(cut.engine, sid)


@pytest.mark.parametrize("unreadable", [False, True])
def test_hold_survives_second_loss_before_taking_final(isolated_state, tmp_path, monkeypatch, unreadable):
    from storage import messages_service

    cut, updates = _survivor(tmp_path, monkeypatch)
    sid, tid, manager = cut.session_id, cut.turn_id, cut.manager
    state = "alive"
    monkeypatch.setattr(process_isolation, "writer_state", lambda owner: state)

    async def restart():
        await manager.recover_durable_delivery_state(service_restart=True)
        return await manager.turn_state_async(sid)

    first = asyncio.run(restart())
    assert first["in_flight"] and first["foreground"] == "running" and first["leftover_since"]
    assert _session_runtime_projection(first)["leftover_since"] == first["leftover_since"]
    assert "leftover_since" not in _session_runtime_projection(first, shared_bot=True)
    assert updates == [sid]
    assert asyncio.run(restart())["leftover_since"] == first["leftover_since"]
    assert updates == [sid] and not cut.starts and not _notices(cut.engine, sid)
    state = "unknown" if unreadable else "gone"
    if unreadable:
        _immediate(cut)
    last = asyncio.run(restart())
    assert not last["in_flight"] and "leftover_since" not in _session_runtime_projection(last)
    with cut.engine.connect() as conn:
        assert store.get_turn(conn, tid)["terminal_outcome"] == ("failed" if unreadable else "completed")
        rows = messages_service.list_session_messages(conn, session_id=sid)["messages"]
        assert [r["text"] for r in rows if r["type"] == "result"] == ([] if unreadable else ["the answer"])
        if unreadable:
            # This word was never written. It must remain in FIFO for Send now,
            # not move to an unconfirmed card that omits letters and Tasks.
            word = store.get_delivery(conn, "word")
            assert word["state"] == "queued" and store.requires_explicit_start_retry(word)
            assert store.last_history_event(word)["outcome"] == "not_written"
    assert not cut.starts and bool(_notices(cut.engine, sid)) == unreadable
    if unreadable:
        async def retry():
            await restart()
            assert not cut.starts
            assert (await manager.send_now(sid, expected_delivery_id="word"))["ok"]
            if sid in manager.in_flight:
                await asyncio.wait_for(manager.in_flight[sid].task, 1)

        asyncio.run(retry())
        assert cut.starts == [(sid, "instead, inspect only")]


@pytest.mark.parametrize("change", ["archive", "backend", "thread"])
def test_hold_ends_when_the_session_changes(isolated_state, tmp_path, monkeypatch, change):
    # A cut before init may have no thread to compare. It must not hold
    # an archived chat or the replacement backend indefinitely.
    from storage.models import agent_sessions

    cut, _ = _survivor(tmp_path, monkeypatch)
    sid, tid = cut.session_id, cut.turn_id
    monkeypatch.setattr(process_isolation, "writer_state", lambda _: "alive")
    with cut.engine.begin() as conn:
        turn = store.get_turn(conn, tid)
        receipt = json.loads(turn["start_receipt_json"])
        if change != "thread":
            receipt["run_route"].pop("thread_id")
        assert store.cas_turn(conn, tid, expected_version=turn["version"], expected_states=("active",),
                              values={"start_receipt_json": json.dumps(receipt)})
    asyncio.run(cut.manager.recover_durable_delivery_state(service_restart=True))
    with cut.engine.begin() as conn:
        assert store.leftover_since(store.get_turn(conn, tid))
        values = {"archive": dict(status="archived"), "backend": dict(agent_backend="codex"),
                  "thread": dict(native_session_id="replacement")}[change]
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == sid).values(**values))
    asyncio.run(cut.manager.recover_durable_delivery_state(service_restart=True))
    with cut.engine.connect() as conn:
        assert not store.leftover_since(store.get_turn(conn, tid))
        assert not cut.starts


def test_unknown_writer_preserves_letter_and_scheduled_run(isolated_state, tmp_path, monkeypatch):
    # Retiring these as uncertain input makes both disappear: the unsent
    # composer card only carries user text. A user-only test cannot see that.
    from core.session_turns import SCHEDULED_PROVENANCE_KEY
    from storage.models import agent_runs

    cut, _ = _survivor(tmp_path, monkeypatch)
    sid = cut.session_id
    monkeypatch.setattr(process_isolation, "writer_state", lambda owner: "unknown")
    with cut.engine.begin() as conn:
        letter = store.enqueue_queued(conn, session_id=sid, scope_id=None, author="agent", source="agent",
                                      message_type="notify", text="review ready", now="2030-01-01T00:00:00Z")
        now = "2030-01-01T00:00:01Z"
        task = store.enqueue_queued(conn, session_id=sid, scope_id=None, text="scheduled check", now=now,
                                    author="harness", source="harness", message_type="harness",
                                    metadata={SCHEDULED_PROVENANCE_KEY: {"platform_specific": {
                                        "task_trigger_kind": "scheduled", "task_execution_id": "check"}}})
        conn.execute(agent_runs.insert().values(id="check", run_type="scheduled", source_kind="scheduler",
                     status="running", session_id=sid, delivery_id=task["id"], created_at=now, updated_at=now,
                     cancel_requested=0, metadata_json="{}"))
    for _ in range(2):
        asyncio.run(cut.manager.recover_durable_delivery_state(service_restart=True))
        assert not cut.starts
        with cut.engine.connect() as conn:
            assert [row["id"] for row in store.list_queued(conn, sid)] == [letter["id"], task["id"]]
            for item in (letter, task):
                assert store.requires_explicit_start_retry(store.get_delivery(conn, item["id"]))
            assert store.agent_run_ids_for_delivery(conn, task) == ["check"]
