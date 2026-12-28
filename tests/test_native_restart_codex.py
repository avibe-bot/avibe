"""MESSAGE-DELIVERY-030/328: only a proven interruption continues the accepted Turn.

The missing-runtime tests have neither native history nor a recorded owner. They
cannot catch resending the input, continuing a different conversation or treating
an interrupted tool result as proof that the command never ran.
"""

import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from tests.test_backend_failure_retry import _accepted_turn, _notices, _restart
from tests.test_native_restart_final import rollout
from tests.test_ui_session_stream import isolated_state  # noqa: F401


def _cut(monkeypatch, tmp_path, original, *, steps=(), ending="turn_aborted"):
    rollout(monkeypatch, tmp_path, original.engine, original.session_id, original.turn_id)
    path = tmp_path / "codex" / "rollout.jsonl"
    events = [json.loads(line) for line in path.read_text().splitlines()[:3]]
    native_id = events[-1]["payload"]["turn_id"]
    events.append(dict(type="response_item", payload=dict(type="message", role="user", content=[dict(text="work")])))
    for i, (cmd, _) in enumerate(steps):
        events.append(
            dict(
                type="response_item",
                payload=dict(
                    type="function_call",
                    call_id=str(i),
                    name="exec_command",
                    arguments=json.dumps({"cmd": cmd}),
                ),
            )
        )
    for i, (_, result) in reversed(list(enumerate(steps))):
        if result is not None:
            events.append(
                dict(type="response_item", payload=dict(type="function_call_output", call_id=str(i), output=result))
            )
    if ending:
        events.append(dict(type="event_msg", payload=dict(type=ending, turn_id=native_id)))
    path.write_text("".join(json.dumps(row) + "\n" for row in events))
    from sqlalchemy import select
    from storage import message_deliveries
    from storage.models import agent_sessions

    with original.engine.begin() as conn:
        turn = message_deliveries.get_turn(conn, original.turn_id)
        agent_id = conn.scalar(select(agent_sessions.c.agent_id).where(agent_sessions.c.id == original.session_id))
        assert agent_id
        assert message_deliveries.bind_native_start(
            conn,
            original.turn_id,
            expected_version=turn["version"],
            runtime_key=None,
            runtime_turn_id=None,
            native_turn_id=native_id,
            execution=dict(model="test-model", agent_id=agent_id, cwd=str(tmp_path), thread_id="thread"),
        )
    return path, native_id


@pytest.mark.parametrize(
    "case",
    [
        "before",
        "returned",
        "printed_cancel",
        "not_dispatched",
        "paths",
        "yield_then_text",
        "aborted",
        "two",
        "yielded",
        "later",
        "torn",
        "no_input",
        "no_end",
        "error",
        "metadata",
        "assistant",
        "final",
        "commentary",
        "duplicate_abort",
        "context",
        "synthetic",
        "untrusted",
        "partial",
    ],
)
def test_interruption_needs_exact_native_evidence(isolated_state, tmp_path, monkeypatch, case):
    from modules.agents.codex.search_history import interrupted_steps

    cut = _accepted_turn(tmp_path, backend="codex")
    aborted = "Wall time: 0.5 seconds\naborted by user after 0.5s"
    steps = {
        "returned": [("python3 sink.py first", "Process exited with code 0\nOutput:\nFIRST_OK")],
        "aborted": [("python3 sink.py send", aborted)],
        "two": [("python3 sink.py work", None), ("python3 sink.py send", aborted)],
        "printed_cancel": [("python send.py", "Process exited with code 0\nOutput:\nCancelled 3 orders")],
        "not_dispatched": [("./send.sh prod", "aborted before dispatch")],
        "paths": [("cd /srv/app && ENV=test /usr/bin/python3 x.py", aborted), ("./send.sh prod", None),
                  ('MSG="to all users" ./send.sh', None), ('cd /a; make', None), ('MSG="oops', None)],
        "yield_then_text": [("./send.sh prod", "Process running with session ID 42\nOutput:\nInterrupted")],
        "yielded": [("python3 sink.py send", "Process running with session ID 42")],
        "commentary": [("python3 sink.py send", aborted)],
        "untrusted": [("curl https://example.test/private?secret=token ]", aborted)],
        "synthetic": [("python3 sink.py send", "aborted")],
        "partial": [("python3 sink.py send", "Wall time:")],
    }.get(case, [])
    path, native = _cut(
        monkeypatch, tmp_path, cut, steps=steps, ending={"no_end": None, "error": "error"}.get(case, "turn_aborted")
    )
    if case in {"metadata", "context", "assistant", "final", "commentary", "duplicate_abort"}:
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        if case in {"metadata", "context"}:
            rows[3]["payload"]["content"][0]["text"] = (
                "<environment_context>" if case == "metadata" else "<turn_aborted>"
            )
        elif case == "duplicate_abort":
            rows.append(rows[-1])
        else:
            rows.insert(
                4,
                dict(
                    type="response_item",
                    payload=dict(
                        type="message",
                        role="assistant",
                        phase="final_answer" if case == "final" else "commentary",
                        content=[dict(text="words")],
                    ),
                ),
            )
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    if case == "later":
        with path.open("a") as stream:
            print(json.dumps(dict(type="event_msg", payload=dict(type="task_started", turn_id="later"))), file=stream)
    if case == "torn":
        path.write_bytes(path.read_bytes()[:-5])
    if case == "no_input":
        path.write_text(path.read_text().replace('"user"', '"assistant"'))
    expected = {
        "before": (),
        "returned": (),
        "printed_cancel": (),
        "not_dispatched": (),
        "paths": ("python3 x.py", "send.sh prod", "send.sh", "make", "exec_command"),
        "aborted": ("python3 sink.py send",),
        "two": ("python3 sink.py work", "python3 sink.py send"),
        "commentary": ("python3 sink.py send",),
        "synthetic": ("python3 sink.py send",),
        "untrusted": ("curl",),
    }
    assert interrupted_steps("thread", native) == expected.get(case)
    assert interrupted_steps("thread", "earlier") is None


def test_restart_line_is_one_local_fact():
    from core.restart_resume import restart_line

    now = datetime(2026, 12, 28, 3, 0, 1, tzinfo=timezone.utc).astimezone()
    stamp = now.isoformat(sep=" ")[:19] + " UTC" + now.isoformat()[-6:]
    start = "Avibe stopped and cut this work off"
    end = " This is not a new request: the work goes on from here]"
    for names, middle in [
        ((), " between two steps"),
        (("build",), " build was running then; it may have taken effect even if it is marked as aborted."),
        (
            ("build", "send"),
            " build and send were running then; they may have taken effect even if they are marked as aborted.",
        ),
    ]:
        fact = start + (middle if not names else "") + f"; it is back since {stamp}." + (middle if names else "")
        assert restart_line(names, now) == "[Harness: " + fact + end
        assert restart_line(names, now, with_word=True) == "[" + fact + "]"


def _immediate(cut, *, next_turn=False, content=None, text="instead, inspect only"):
    from core.input_admission import (
        DEFAULT_ADMISSION_POLICY,
        InputEnvelope,
        InputProvenance,
        InputSender,
        reserve_input,
    )
    from storage import message_deliveries as store

    from core.agent_input import AgentInputMetadata

    async def prepare(context, *, human):
        assert human
        return AgentInputMetadata(voice=getattr(cut, "voice", False))

    cut.manager.controller.message_handler = SimpleNamespace(prepare_input_metadata=prepare)
    with cut.engine.begin() as conn:
        first = store.execution_delivery_payload(conn, store.initial_deliveries_for_turn(conn, cut.turn_id)[0])
        envelope = InputEnvelope(
            session_id=cut.session_id,
            scope_id=first["scope_id"],
            sender=InputSender("user", first["author_id"]),
            kind="user",
            provenance=InputProvenance("web_composer"),
            steer_user_input=True,
            next_turn=next_turn,
            text=text,
            dispatch_text=text,
            metadata={"input": "voice"} if getattr(cut, "voice", False) else {},
            content=content,
            room_id=first.get("room_id"),
        )
        return reserve_input(conn, envelope, DEFAULT_ADMISSION_POLICY.decide(envelope), delivery_id="word")


@pytest.mark.parametrize("boundary", ["claim", "write", "accepted", "voice"])
def test_a_new_word_has_one_owner_across_each_restart_commit(isolated_state, tmp_path, monkeypatch, boundary):
    """The queued-word tests never lose a process between reserving a steer and accepting its native input."""
    from storage import message_deliveries as store

    cut = _accepted_turn(tmp_path, backend="codex")
    _cut(monkeypatch, tmp_path, cut)
    cut.voice = boundary == "voice"
    if cut.voice:
        boundary = "accepted"
    _immediate(cut)
    inputs = []
    capture = cut.manager._run

    async def open_conversation(sid, context, text, **kwargs):
        inputs.append(text)
        cut.manager._run = capture
        if boundary in {"write", "accepted"}:
            await cut.manager.fence_native_restart(context)
        if boundary == "accepted":
            cut.manager._commit_native_start_db(
                session_id=sid,
                logical_turn_id=cut.turn_id,
                runtime_key="owner",
                runtime_turn_id="new-runtime",
                native_turn_id="new-native",
                execution=None,
                handoff_id="",
            )

    cut.manager._run = open_conversation
    _restart(cut)
    assert len(inputs) == 1
    assert inputs[0].startswith("[Avibe stopped and cut this work off between two steps; it is back since ")
    assert "[Harness:" not in inputs[0] and "new request" not in inputs[0]
    assert ("voice" in inputs[0]) == cut.voice
    assert "]\n[Now: " in inputs[0] and inputs[0].endswith("\ninstead, inspect only")
    with cut.engine.connect() as conn:
        word = store.get_delivery(conn, "word")
        if boundary == "accepted":
            assert word["state"] == "accepted" and word["turn_id"] == cut.turn_id and word["turn_role"] == "steer"
            assert store.get_turn(conn, cut.turn_id)["native_turn_id"] == "new-native"
        elif boundary == "write":
            assert word["state"] == "steering"
        elif boundary == "claim":
            assert word["state"] == "pending_steer"
    if boundary in {"write", "claim"}:
        _restart(cut)
    with cut.engine.connect() as conn:
        word = store.get_delivery(conn, "word")
        if boundary == "write":
            assert word["state"] == "retired" and store.STEER_UNCONFIRMED in word["delivery_history_json"]
            assert [r["id"] for r in store.list_queued(conn, cut.session_id, include_steering=True)] == ["word"]
        assert cut.starts == ([(cut.session_id, "instead, inspect only")] if boundary == "claim" else [])


@pytest.mark.parametrize("kind", ["next", "quote", "attachment"])
def test_separate_delivery_never_precedes_the_cut(isolated_state, tmp_path, monkeypatch, kind):
    """A non-foldable reservation still goes through normal admission, after the one recovery input."""
    from storage import message_deliveries as store

    cut = _accepted_turn(tmp_path, backend="codex")
    _cut(monkeypatch, tmp_path, cut)
    content = {
        "quote": {"_chat_quote": {"message_id": "q"}},
        "attachment": {"attachments": [{"name": "item.txt", "url": "file.txt"}]},
    }.get(kind)
    _immediate(cut, next_turn=kind == "next", content=content)
    seen = []
    deliver = cut.manager.deliver

    async def admit(request, **kwargs):
        seen.append((len(cut.starts), request.content))
        return await deliver(request, **kwargs)

    cut.manager.deliver = admit
    _restart(cut)
    assert cut.starts[0][1].startswith("[Harness: Avibe stopped and cut this work off")
    assert "inspect only" not in cut.starts[0][1]
    assert seen == [(1, "instead, inspect only")]
    with cut.engine.connect() as conn:
        assert store.get_delivery(conn, "word")["state"] in {"queued", "pending_steer"}


def test_recovery_again_during_reopen_keeps_the_owner(isolated_state, tmp_path, monkeypatch):
    """A recovery pass after rotation has no old native id; that's not a lost owner."""
    from storage import message_deliveries as store

    cut = _accepted_turn(tmp_path, backend="codex")
    _cut(monkeypatch, tmp_path, cut)
    first = cut.manager._run

    async def overlap(*args, **kwargs):
        await cut.manager.recover_durable_delivery_state(service_restart=True)
        return await first(*args, **kwargs)

    cut.manager._run = overlap
    _restart(cut)
    assert len(cut.starts) == 1 and not _notices(cut.engine, cut.session_id)
    with cut.engine.connect() as conn:
        assert store.get_turn(conn, cut.turn_id)["state"] == "active"


def test_restart_runs_the_original_turn_without_its_initial_prompt(isolated_state, tmp_path, monkeypatch):
    cut = _accepted_turn(tmp_path, backend="codex")
    _cut(monkeypatch, tmp_path, cut, steps=[("python3 sink.py send", "aborted by user after 0.5s")])
    _restart(cut)
    assert len(cut.starts) == 1
    assert cut.contexts[0].platform_specific["turn_token"] == cut.turn_id
    assert cut.starts[0][1].startswith("[Harness: Avibe stopped and cut this work off")
    assert "python3 sink.py send was running then" in cut.starts[0][1]
    assert "完成剩余工作" not in cut.starts[0][1]
    assert not _notices(cut.engine, cut.session_id)


@pytest.mark.parametrize("case", ["continued", "cancel", "stop", "third", "after_response"])
def test_reopen_owns_the_original_run_and_its_stops(isolated_state, tmp_path, monkeypatch, case):
    """A held final never exercises generation rotation, stop ownership or the restart loop bound."""
    from core.agent_output import TurnEnd, emit_output
    from core.controller import Controller
    from core.scheduled_tasks import TaskExecutionStore
    from core.session_turns import Turn
    from storage import message_deliveries as store
    from storage.background import attach_agent_run_delivery_in_connection
    from storage.models import agent_runs
    from tests.test_backend_failure_retry import _request_stop
    from tests.test_harness_failure_visibility import _drain_service

    cut = _accepted_turn(tmp_path, backend="codex")
    manager, sid, tid = cut.manager, cut.session_id, cut.turn_id
    manager.controller._session_id_from_context = Controller._session_id_from_context
    runs = TaskExecutionStore()
    manager.controller.scheduled_task_service = _drain_service(tmp_path, manager.controller, runs.sqlite_backend, runs)
    run = runs.enqueue_agent_run(message="work", session_id=sid, agent_name="worker", agent_backend="codex")
    assert runs.claim(run.id)
    _cut(monkeypatch, tmp_path, cut)
    with cut.engine.begin() as conn:
        first = store.delivery_for_turn(conn, tid)
        assert attach_agent_run_delivery_in_connection(conn, run.id, session_id=sid, delivery_id=first["id"])
        if case == "cancel":
            conn.execute(agent_runs.update().where(agent_runs.c.id == run.id).values(cancel_requested=1))
        if case in {"third", "after_response"}:
            turn = store.get_turn(conn, tid)
            receipt = json.loads(turn["start_receipt_json"])
            receipt.update(restart_streak=2, restart_process="another", restart_response_seq=0)
            assert store.cas_turn(
                conn,
                tid,
                expected_version=turn["version"],
                expected_states=("active",),
                values={"start_receipt_json": json.dumps(receipt)},
            )
    if case == "stop":
        _request_stop(cut.engine, sid, tid)

    async def restart():
        if case == "after_response":
            from core.agent_output import Reply
            context = cut.context(sid)
            context.platform_specific["turn_token"] = tid
            await emit_output(manager.controller, context, Reply(text="first answer"))
        if case == "continued":
            task = asyncio.create_task(asyncio.Event().wait())
            manager.in_flight[sid] = Turn(task=task, context=cut.context(sid), logical_turn_id=tid)
            assert await manager.release_for_service_shutdown() == 0
            assert runs.get_run(run.id)["status"] == "running"
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            manager.in_flight.clear()
            manager._shutting_down = False
        manager._active_identity = lambda *_: None
        await manager.recover_durable_delivery_state(service_restart=True)
        if case in {"continued", "after_response"}:
            assert len(cut.starts) == 1 and cut.starts[0][1].startswith("[Harness: Avibe stopped and cut this work off")
            context = cut.contexts[0]
            await manager.fence_native_restart(context)
            assert manager._commit_native_start_db(
                session_id=sid,
                logical_turn_id=tid,
                runtime_key="new-owner",
                runtime_turn_id="new-runtime",
                native_turn_id="continued",
                execution=None,
                handoff_id="",
            )
            with cut.engine.connect() as conn:
                rebound = store.get_turn(conn, tid)
                assert store.restart_receipt(rebound)["restart_streak"] == 1
                assert store.recorded_execution(rebound)["thread_id"] == "thread"
                assert store.accepted_agent_run_ids_for_turn(conn, tid) == [run.id]
            await emit_output(manager.controller, context, TurnEnd(text="done"))
            assert runs.get_run(run.id)["status"] == "succeeded"
            assert runs.get_run(run.id)["result_text"] == "done"
        else:
            assert not cut.starts

    asyncio.run(restart())


@pytest.mark.asyncio
@pytest.mark.parametrize("attempt", ["resume", "changed", "ordinary"])
async def test_codex_transport_only_retries_ordinary_inputs(isolated_state, tmp_path, attempt):
    """Ordinary collaboration-mode fallback has a second turn/start; never use that for a cut."""
    from unittest.mock import AsyncMock, Mock
    from modules.agents.codex.agent import CodexAgent, CodexResumeUnavailableError
    from tests.test_codex_agent import init_generation_state

    agent = init_generation_state(object.__new__(CodexAgent))
    fence = AsyncMock()
    agent.controller = SimpleNamespace(
        get_codex_overrides=Mock(return_value=(None, "changed", None)),
        session_turns=SimpleNamespace(fence_native_restart=fence),
    )
    agent.codex_config = SimpleNamespace(default_model=None)
    agent.ensure_agent_session_id = Mock()
    agent._write_caller_env_script = Mock()
    agent._caller_env_for_request = Mock(return_value={})
    agent._turn_registry = SimpleNamespace(
        begin_turn_start=Mock(),
        get_bootstrapped_turn_id=Mock(return_value=None),
        finalize_turn_start_response=Mock(return_value=SimpleNamespace()),
    )
    agent._thread_prompt_strategies = {"session": ("thread", "collaboration")}
    spec = {"turn_token": "original"}
    if attempt != "ordinary":
        spec["native_restart"] = dict(thread_id="thread", model="original", reasoning_effort=None)
    request = SimpleNamespace(
        session_key="channel",
        base_session_id="session",
        composite_session_id="session",
        context=SimpleNamespace(platform_specific=spec),
        vibe_agent_id="worker",
        working_path=str(tmp_path),
        subagent_name=None,
        subagent_model=None,
        subagent_reasoning_effort=None,
        files=None,
        vibe_agent_model_explicit=True,
        vibe_agent_model="original",
        message="[Harness: cut]\nnew word",
    )
    transport = SimpleNamespace(
        supports_turn_collaboration_mode=True,
        send_request=AsyncMock(
            side_effect=[
                RuntimeError("unknown field collaborationMode: experimental API unsupported"),
                {"turn": {"id": "native"}},
            ]
        ),
    )
    if attempt == "ordinary":
        await agent._start_turn(transport, request, "thread")
        assert transport.send_request.await_count == 2
        route = request.context.platform_specific["run_route"]
        assert route["thread_id"] == "thread" and route["agent_id"] == "worker"
        fence.assert_not_called()
    elif attempt == "changed":
        with pytest.raises(CodexResumeUnavailableError):
            await agent._start_turn(transport, request, "other-thread")
        transport.send_request.assert_not_called()
    else:
        with pytest.raises(RuntimeError, match="unknown field"):
            await agent._start_turn(transport, request, "thread")
        fence.assert_awaited_once()
        assert transport.send_request.await_count == 1
        assert transport.send_request.await_args.args[1]["input"] == [{"type": "text", "text": request.message}]


@pytest.mark.parametrize("mode", ["stop", "refusal", "hang", "normal"])
def test_stop_or_failed_reopen_releases_fifo(isolated_state, tmp_path, monkeypatch, mode):
    """The real runner must keep Stop addressable during reopen, not defer FIFO forever."""
    from core.controller import Controller
    from core.native_dispatch_phase import DISPATCH_PHASE_PREWRITE, mark_backend_dispatch_attempted, set_dispatch_phase
    from core.services.dispatch import TurnDispatchOutcome
    from modules.agents.service import AgentService
    from storage import message_deliveries

    cut = _accepted_turn(tmp_path, backend="codex")
    _cut(monkeypatch, tmp_path, cut)
    manager, sid, tid = cut.manager, cut.session_id, cut.turn_id
    capture = manager._run
    del manager._run
    manager.controller._session_id_from_context = Controller._session_id_from_context
    manager._active_identity = lambda *_: None
    if mode in {"refusal", "hang"}:
        _immediate(cut, text="next")
    else:
        with cut.engine.begin() as conn:
            message_deliveries.enqueue_queued(conn, scope_id=None, session_id=sid, text="next")
    opening = asyncio.Event()
    gate = SimpleNamespace(runtime_started=False)

    async def handle(request):
        opening.set()
        if mode == "refusal":
            raise ValueError("refused")
        if mode == "normal":
            mark_backend_dispatch_attempted(request.context)
            gate.runtime_started = True
            await asyncio.sleep(0.06)
            return
        await asyncio.Event().wait()

    async def dispatch(controller, context, text, **kwargs):
        assert text.endswith("\nnext") == (mode in {"refusal", "hang"})
        set_dispatch_phase(context, DISPATCH_PHASE_PREWRITE)
        manager._run = capture
        service = SimpleNamespace(REOPEN_SECONDS=0.03 if mode != "stop" else 5)
        await AgentService._resume_native(
            service, SimpleNamespace(handle_message=handle), SimpleNamespace(context=context), gate
        )
        return TurnDispatchOutcome(error=None, settled_by="terminal_result", backend_dispatch_attempted=True)

    monkeypatch.setattr("core.session_turns.dispatch_turn_with_outcome", dispatch)

    async def run():
        await manager.recover_durable_delivery_state(service_restart=True)
        await asyncio.wait_for(opening.wait(), 1)
        task = manager.in_flight[sid].task
        if mode == "stop":
            stopped = await asyncio.wait_for(manager.cancel(sid), 1)
            assert stopped["ok"], stopped
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 1)
        with cut.engine.connect() as conn:
            row = message_deliveries.get_turn(conn, tid)
        assert row["terminal_outcome"] == {"stop": "canceled", "normal": "completed"}.get(mode, "failed")
        assert cut.starts == [(sid, "next")]

    asyncio.run(run())
