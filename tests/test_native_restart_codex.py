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
            execution=dict(model="test-model", agent_id=agent_id, cwd=str(tmp_path), thread_id="thread", channel="direct"),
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
        "second_input",
        "mismatched_type",
        "unterminated",
        "context",
        "synthetic",
        "untrusted",
        "partial",
        "custom_error",
        "custom_json",
        "custom_exit",
        "bad_payload",
        "bad_content",
        "bad_arguments",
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
        "mismatched_type": [("python3 sink.py send", aborted)],
        "partial": [("python3 sink.py send", "Wall time:")],
        "custom_error": [("tool", "Error: interrupted")],
        "custom_json": [("tool", '{"error":"aborted"}')],
        "custom_exit": [("tool", "Process exited with code 0")],
        "bad_arguments": [("python3", aborted)],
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
    if case == "second_input":
        rows = path.read_bytes().splitlines(keepends=True)
        path.write_bytes(b"".join(rows[:-1] + rows[-2:]))
    if case.startswith("custom_"):
        path.write_text(path.read_text().replace("exec_command", "apply_patch").replace("function_call", "custom_tool_call"))
    if case.startswith("bad_"):
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        if case == "bad_arguments":
            rows[4]["payload"]["arguments"] = "{}"
        elif case == "bad_content":
            rows[3]["payload"]["content"] = "text"
        else:
            rows[3]["payload"] = None
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    if case == "mismatched_type":
        path.write_text(path.read_text().replace('"function_call_output"', '"custom_tool_call_output"'))
    if case == "unterminated":
        path.write_bytes(path.read_bytes()[:-1])
    if case == "torn":
        path.write_bytes(path.read_bytes()[:-5])
    if case == "no_input":
        path.write_text(path.read_text().replace('"user"', '"assistant"'))
    expected = {
        "before": (),
        "returned": (),
        "printed_cancel": (),
        "not_dispatched": (),
        "paths": ("python3", "send.sh", "send.sh", "make", "exec_command"),
        "aborted": ("python3",),
        "two": ("python3", "python3"),
        "commentary": ("python3",),
        "synthetic": ("python3",),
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


def test_intervening_input_prevents_continuation(isolated_state, tmp_path, monkeypatch):
    cut = _accepted_turn(tmp_path, backend="codex")
    _cut(monkeypatch, tmp_path, cut)
    _immediate(cut)
    _restart(cut)
    assert not any("[Harness: Avibe stopped" in text for _, text in cut.starts)
    assert len(_notices(cut.engine, cut.session_id)) == 1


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
    assert "python3 was running then" in cut.starts[0][1]
    assert "sink.py" not in cut.starts[0][1]
    assert "完成剩余工作" not in cut.starts[0][1]
    assert not _notices(cut.engine, cut.session_id)


@pytest.mark.parametrize("loss", ["agent", "thread", "folder", "disabled", "archived", "backend", "input", "stop", "twice", "unknown"])
def test_native_write_fence_checks_changes_during_reopen(isolated_state, tmp_path, monkeypatch, loss):
    """The first admission cannot see an input or a rebind while the CLI is opening."""
    from sqlalchemy import update
    from storage.models import agent_sessions
    from tests.test_backend_failure_retry import _request_stop

    cut = _accepted_turn(tmp_path, backend="codex")
    _cut(monkeypatch, tmp_path, cut)
    _restart(cut)
    assert len(cut.starts) == 1
    if loss in ("agent", "thread", "folder"):
        column = {"agent": "agent_id", "thread": "native_session_id", "folder": "workdir"}[loss]
        with cut.engine.begin() as conn:
            conn.execute(update(agent_sessions).where(agent_sessions.c.id == cut.session_id).values({column: "different"}))
    elif loss in ("disabled", "archived", "backend"):
        from storage.models import agents

        values = {"disabled": {"enabled": 0}, "archived": {"archived_at": "2026-12-30T00:00:00Z"}, "backend": {"backend": "claude"}}
        agent_id = cut.contexts[0].platform_specific["native_restart"]["agent_id"]
        with cut.engine.begin() as conn:
            assert conn.execute(update(agents).where(agents.c.id == agent_id).values(**values[loss])).rowcount == 1
    elif loss == "input":
        _immediate(cut)
    elif loss == "stop":
        _request_stop(cut.engine, cut.session_id, cut.turn_id)
    else:
        asyncio.run(cut.manager.fence_native_restart(cut.contexts[0]))
        if loss == "unknown":
            _restart(cut)
            assert len(cut.starts) == 1 and len(_notices(cut.engine, cut.session_id)) == 1
            return
    with pytest.raises(RuntimeError, match="no longer owns"):
        asyncio.run(cut.manager.fence_native_restart(cut.contexts[0]))


@pytest.mark.parametrize("told", [False, True])
def test_original_speech_receipts_survive_reopen(isolated_state, tmp_path, monkeypatch, told):
    """A generation change must not reset which answer or reminder its person is owed."""
    from core.agent_output import TurnEnd, emit_output
    from core.controller import Controller
    from storage import turn_speech
    from storage.db import create_sqlite_engine

    with create_sqlite_engine().begin() as conn:
        turn_speech.set_every_session(conn, True)
        turn_speech.set_backend(conn, "codex", True)
        turn_speech.set_slip(conn, True)
    cut = _accepted_turn(tmp_path, backend="codex")
    _cut(monkeypatch, tmp_path, cut)
    sid, tid, manager = cut.session_id, cut.turn_id, cut.manager
    manager.controller._session_id_from_context = Controller._session_id_from_context
    with cut.engine.begin() as conn:
        before = turn_speech.facts(conn, tid)
        assert before["slip"] is True
        turn_speech.set_slip(conn, False)
        if told:
            conn.exec_driver_sql(
                "INSERT INTO agent_messages (room_message_id, sender_session_id, receiver_session_id, wished, "
                "held_state, reply_wanted, created_at, sender_turn_id) VALUES ('msg_answer', ?, ?, 'room', 'room', "
                "0, '9999-12-27T00:00:00Z', ?)", (sid, sid, tid),
            )
    _restart(cut)
    assert len(cut.starts) == 1
    context = cut.contexts[0]
    asyncio.run(manager.fence_native_restart(context))
    assert manager._commit_native_start_db(
        session_id=sid, logical_turn_id=tid, runtime_key="runtime", runtime_turn_id="new",
        native_turn_id="next", execution=None, handoff_id="",
    )
    with cut.engine.connect() as conn:
        assert turn_speech.facts(conn, tid) == before
    asyncio.run(emit_output(manager.controller, context, TurnEnd(text='{"doing":{"job":"ready"}}')))
    with cut.engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT line FROM session_matters WHERE session_id=? AND ended IS NULL", (sid,)).all() == [("ready",)]
        assert conn.exec_driver_sql("SELECT count(*) FROM message_deliveries WHERE dedupe_key=?", (f"closing_net:{tid}",)).scalar() == int(not told)
    assert not _notices(cut.engine, sid)


@pytest.mark.parametrize("case", ["continued", "failed", "interrupted", "cancel", "stop", "third", "after_response"])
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
    _, native_id = _cut(monkeypatch, tmp_path, cut)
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

    async def teardown():
        # The service flush alone misses two competing writers: Codex's failed
        # notification and the runner's silent release when its pipe closes.
        from unittest.mock import AsyncMock
        from core.run_settlement import SETTLED_BY_NO_TERMINAL_RESULT
        from core.services.dispatch import TurnDispatchOutcome
        from modules.agents.codex.event_handler import CodexEventHandler
        from modules.agents.codex.turn_state import CodexTurnRegistry

        controller = manager.controller
        registry = CodexTurnRegistry()
        handler = CodexEventHandler(SimpleNamespace(
            controller=controller, _turn_registry=registry, consume_user_stop_intent=lambda _: False,
            _remove_ack_reaction=AsyncMock(),
        ))
        context = cut.context(sid)
        context.platform_specific["accepted_agent_run_ids"] = [run.id]
        request = SimpleNamespace(context=context, base_session_id=sid)
        registry.register_turn(native_id, request).terminal_error = "transport closed"

        async def dispatch(controller, context, text, **kwargs):
            controller.shutdown_requested = True
            if case == "interrupted":
                await manager.release_for_service_shutdown()
            await handler._on_turn_completed({"turn": {"id": native_id, "status": case}}, request)
            return TurnDispatchOutcome(error=None, settled_by=SETTLED_BY_NO_TERMINAL_RESULT, backend_dispatch_attempted=True)

        with monkeypatch.context() as patch:
            patch.setattr("core.session_turns.dispatch_turn_with_outcome", dispatch)
            flush = AsyncMock()
            patch.setattr(manager, "_resume_post_terminal", flush)
            await type(manager)._run(manager, sid, context, "work", logical_turn_id=tid, durable_preallocated=True)
            await asyncio.wait_for(manager.in_flight[sid].task, 2)
            assert controller.runtime_release_calls == 1
            flush.assert_not_awaited()
        assert not _notices(cut.engine, sid)
        assert runs.get_run(run.id)["status"] == "running"
        with cut.engine.connect() as conn:
            assert store.get_turn(conn, tid)["state"] == "active"
        manager._shutting_down = controller.shutdown_requested = False

    async def restart():
        if case in {"failed", "interrupted"}:
            await teardown()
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
        if case in {"continued", "failed", "interrupted", "after_response"}:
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
@pytest.mark.parametrize("attempt", ["resume", "changed", "folder", "agent", "channel", "source", "ordinary"])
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
        spec["native_restart"] = dict(
            thread_id="thread", model="original", reasoning_effort=None,
            agent_id="other" if attempt == "agent" else "worker",
            cwd="elsewhere" if attempt == "folder" else str(tmp_path),
            channel="hub" if attempt == "channel" else "direct",
            source_id="other" if attempt == "source" else None,
        )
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
        assert route["channel"] == "direct"
        fence.assert_not_called()
    elif attempt != "resume":
        with pytest.raises(CodexResumeUnavailableError):
            await agent._start_turn(transport, request, "other-thread" if attempt == "changed" else "thread")
        fence.assert_not_called()
        transport.send_request.assert_not_called()
    else:
        with pytest.raises(RuntimeError, match="unknown field"):
            await agent._start_turn(transport, request, "thread")
        fence.assert_awaited_once()
        assert transport.send_request.await_count == 1
        assert transport.send_request.await_args.args[1]["input"] == [{"type": "text", "text": request.message}]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["same", "config", "read", "missing", "provider", "thread", "response", "cwd"])
async def test_restart_requires_verified_provider_and_thread(isolated_state, tmp_path, case):
    """Ordinary resume may tolerate missing provider evidence or move a thread. Automatic input cannot."""
    from unittest.mock import AsyncMock, Mock
    from modules.agents.codex.agent import CodexAgent, CodexResumeUnavailableError
    from tests.test_codex_agent import init_generation_state

    agent = init_generation_state(object.__new__(CodexAgent))
    agent.controller = SimpleNamespace(config=SimpleNamespace(platform="avibe"))
    agent.codex_config = SimpleNamespace(default_model=None)
    agent._session_mgr = SimpleNamespace(set_thread_id=Mock())
    agent.bind_agent_session_id = Mock()
    agent._inject_caller_env_config = Mock(return_value=("", False))
    agent._caller_env_for_request = Mock(return_value={})
    agent.sessions = SimpleNamespace(get_agent_session_id=Mock(return_value="thread"), ensure_agent_session_id=Mock(return_value="session"))
    request = SimpleNamespace(
        working_path=str(tmp_path), base_session_id="session", session_key="project", subagent_name=None,
        context=SimpleNamespace(platform="avibe", user_id="u", channel_id="c", thread_id=None,
                                platform_specific={"native_restart": {"thread_id": "thread", "cwd": str(tmp_path)}}),
    )
    thread = dict(id="other" if case == "thread" else "thread", modelProvider="custom")
    if case == "missing":
        del thread["modelProvider"]
    response = dict(id="thread", modelProvider="other" if case == "response" else "custom",
                    cwd="elsewhere" if case == "cwd" else str(tmp_path))
    send = AsyncMock(side_effect=[
        ValueError() if case == "config" else {"config": {"model_provider": "other" if case == "provider" else "custom"}},
        ValueError() if case == "read" else {"thread": thread},
        {"thread": response},
    ])
    transport = SimpleNamespace(send_request=send)
    if case == "same":
        assert await agent._start_or_resume_thread(transport, request) == "thread"
    else:
        with pytest.raises(CodexResumeUnavailableError):
            await agent._start_or_resume_thread(transport, request)
        agent._session_mgr.set_thread_id.assert_not_called()
    methods = ["config/read"]
    if case != "config":
        methods.append("thread/read")
    if case in ("same", "response", "cwd"):
        methods.append("thread/resume")
    assert [call.args[0] for call in send.await_args_list] == methods
    agent.bind_agent_session_id.assert_not_called()


@pytest.mark.parametrize("mode", ["stop", "held", "refusal", "hang", "normal"])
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
        assert text.startswith("[Harness: Avibe stopped")
        set_dispatch_phase(context, DISPATCH_PHASE_PREWRITE)
        manager._run = capture
        service = SimpleNamespace(REOPEN_SECONDS=0.03 if mode != "stop" else 5)
        await AgentService._resume_native(
            service, SimpleNamespace(handle_message=handle), SimpleNamespace(context=context), gate
        )
        return TurnDispatchOutcome(error=None, settled_by="terminal_result", backend_dispatch_attempted=True)

    monkeypatch.setattr("core.session_turns.dispatch_turn_with_outcome", dispatch)

    async def run():
        if mode == "held":
            manager.hold_startup_dispatches()
        await manager.recover_durable_delivery_state(service_restart=True)
        if mode == "held":
            from core.native_dispatch_phase import backend_dispatch_attempted

            assert backend_dispatch_attempted(manager.in_flight[sid].context) is False
            manager._run = capture
        else:
            await asyncio.wait_for(opening.wait(), 1)
        task = manager.in_flight[sid].task
        if mode in ("stop", "held"):
            stopped = await asyncio.wait_for(manager.cancel(sid, person_stop=True), 1)
            assert stopped["ok"], stopped
        if mode == "held":
            manager.release_startup_dispatches()
            assert not opening.is_set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 1)
        with cut.engine.connect() as conn:
            row = message_deliveries.get_turn(conn, tid)
        assert row["terminal_outcome"] == {"stop": "canceled", "held": "canceled", "normal": "completed"}.get(mode, "failed")
        assert cut.starts == [(sid, "next")]

    asyncio.run(run())
