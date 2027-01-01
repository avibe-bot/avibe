"""MESSAGE-DELIVERY-030 / 320: a native final supersedes the missing-runtime notice."""

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import update

from storage import message_deliveries, messages_service
from storage.models import agent_sessions
from tests.test_backend_failure_retry import _accepted_turn, _request_stop
from tests.test_ui_session_stream import isolated_state  # noqa: F401


@pytest.mark.parametrize("case", ["closed", "open", "other_request", "other_message", "wrong_parent", "wrong_source", "swapped", "fork"])
def test_claude_parallel_reads_require_the_whole_batch(tmp_path, monkeypatch, case):
    """MESSAGE-DELIVERY-030: sanitized 27-line Claude Code 2.1.358 capture, one result per call."""
    from modules.agents.native_sessions.claude import completed_answer, encode_project_path

    rows = [json.loads(line) for line in (Path(__file__).parent / "fixtures/claude_parallel_reads.jsonl").read_bytes().splitlines()]
    one, two, first, second = rows[18:22]
    if case == "open":
        rows.remove(first)  # The final still descends from the second result.
    elif case == "other_request":
        two["requestRef"] = "other"
    elif case == "other_message":
        two["message"]["id"] = "other"
    elif case == "wrong_parent":
        first["parentUuid"] = one["parentUuid"]
    elif case == "wrong_source":
        second["sourceToolAssistantUUID"] = one["uuid"]
    elif case == "swapped":
        first["message"], second["message"] = second["message"], first["message"]
    elif case == "fork":
        rows[-1]["parentUuid"] = first["uuid"]

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    root = rows[3]
    file = tmp_path / "projects" / encode_project_path(root["cwd"]) / (root["sessionId"] + ".jsonl")
    file.parent.mkdir(parents=True)
    file.write_text("".join(json.dumps(row) + "\n" for row in rows))
    answer = completed_answer(root["sessionId"], {"cwd": root["cwd"], "claude_input": root["uuid"]})
    assert answer == ("both reads finished" if case == "closed" else None)


@pytest.mark.parametrize("case", ["input", "call", "paired", "partial", "error", "later", "other", "question", "end", "torn"])
def test_claude_cut_needs_an_unfinished_primary_chain(tmp_path, monkeypatch, case):
    """No final alone cannot distinguish a cut from a question, a damaged file or another input."""
    from modules.agents.native_sessions.claude import interrupted_steps, encode_project_path

    rows = [json.loads(line) for line in (Path(__file__).parent / "fixtures/claude_parallel_reads.jsonl").read_bytes().splitlines()]
    root = rows[3]
    if case == "input":
        rows = rows[:18]
    elif case in {"call", "question", "torn"}:
        rows = rows[:19]
        rows[-1]["message"]["content"][0].update(
            name="AskUserQuestion" if case == "question" else "Bash", input={"command": "/bin/echo private"},
        )
    elif case == "paired":
        rows = rows[:22]
    elif case == "partial":
        rows[-1]["message"]["stop_reason"] = None
    elif case == "error":
        rows = rows[:22]
        rows[-1]["isApiErrorMessage"] = True
    elif case == "later":
        rows = rows[:22]
        rows.append(dict(root, uuid="later", parentUuid=rows[-1]["uuid"]))
    elif case == "other":
        rows = rows[:22]
        rows[-1]["cwd"] = "/other"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    file = tmp_path / "projects" / encode_project_path(root["cwd"]) / (root["sessionId"] + ".jsonl")
    file.parent.mkdir(parents=True)
    file.write_text("".join(json.dumps(row) + "\n" for row in rows) + ("{" if case == "torn" else ""))
    route = {"cwd": root["cwd"], "claude_input": root["uuid"]}
    assert interrupted_steps(root["sessionId"], route) == {"input": (), "call": ("echo",), "paired": ()}.get(case)
    assert interrupted_steps(root["sessionId"], dict(route, claude_input="missing")) is None


def rollout(monkeypatch, tmp_path, engine, session_id, turn_id, case="final"):
    home = tmp_path / "codex"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    file = home / "rollout.jsonl"
    with engine.begin() as conn:
        native = message_deliveries.get_turn(conn, turn_id)["native_turn_id"]
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == session_id).values(native_session_id="thread"))
    db = sqlite3.connect(home / "state_5.sqlite")
    db.execute("create table threads(id text primary key, rollout_path text)")
    db.execute("insert into threads values (?,?)", ("thread", str(file)))
    db.commit()
    db.close()
    events = [
        ("session_meta", {"id": "other" if case == "wrong_thread" else "thread"}),
        ("event_msg", {"type": "task_complete", "turn_id": "earlier", "last_agent_message": "old answer"}),
        ("event_msg", {"type": "task_started", "turn_id": native}),
        (
            "response_item",
            {
                "type": "message",
                "role": "assistant",
                "phase": "final_answer",
                "content": [{"type": "output_text", "text": "the answer"}],
            },
        ),
    ]
    if case != "partial":
        events.append(
            (
                "event_msg",
                {
                    "type": "turn_aborted" if case == "abort" else "task_complete",
                    "turn_id": "other" if case == "wrong_turn" else native,
                    "last_agent_message": "the answer",
                    "error": {} if case == "error" else None,
                },
            )
        )
    events.append(("event_msg", {"type": "task_complete", "turn_id": "later", "last_agent_message": "later answer"}))
    if case == "torn":
        events.pop()
    file.write_text("".join(json.dumps(dict(type=k, payload=v)) + "\n" for k, v in events))
    if case == "torn":
        file.write_bytes(file.read_bytes()[:-5])


@pytest.mark.usefixtures("the_old_way")
@pytest.mark.parametrize("failures", [1, 99])
def test_failed_final_delivery_releases_session(isolated_state, tmp_path, monkeypatch, failures):
    from core import agent_output
    from core.controller import Controller
    from core.session_turns import DeliveryRequest

    cut = _accepted_turn(tmp_path, backend="codex")
    rollout(monkeypatch, tmp_path, cut.engine, cut.session_id, cut.turn_id)
    manager = cut.manager
    manager.controller._session_id_from_context = Controller._session_id_from_context
    manager._active_identity = lambda *_: None
    manager.RESTART_RECOVERY_RETRY_DELAYS = (0, 0)
    real = agent_output.emit_output
    attempts = 0

    async def broken(controller, context, event):
        nonlocal attempts
        if isinstance(event, agent_output.TurnEnd):
            attempts += 1
            if attempts <= failures:
                raise RuntimeError("send failed")
        return await real(controller, context, event)

    monkeypatch.setattr(agent_output, "emit_output", broken)

    async def recover():
        await manager.recover_durable_delivery_state(service_restart=True)
        await asyncio.wait_for(manager._restart_recovery_retries[cut.session_id], timeout=3)
        with cut.engine.connect() as conn:
            turn = message_deliveries.get_turn(conn, cut.turn_id)
            rows = messages_service.list_session_messages(conn, session_id=cut.session_id)["messages"]
        assert attempts == (2 if failures == 1 else 3)
        assert turn["terminal_outcome"] == ("completed" if failures == 1 else "failed")
        assert [r["type"] for r in rows if r["type"] in ("result", "notify")] == [
            "result" if failures == 1 else "notify"
        ]
        await manager.deliver(
            DeliveryRequest(session_id=cut.session_id, priority="p3", content="next"),
            context=cut.context(cut.session_id),
        )
        assert cut.starts == [(cut.session_id, "next")]

    asyncio.run(recover())


def claude_history(monkeypatch, tmp_path, engine, session_id, turn_id, case="final", *, final="the answer"):
    """Two identical prompts on one receiver; only the second UUID belongs to this Turn."""
    from uuid import uuid4

    from modules.agents.native_sessions.claude import encode_project_path

    home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    thread, anchor = str(uuid4()), str(uuid4())
    route = {"claude_input": anchor, "cwd": str(tmp_path)}
    with engine.begin() as conn:
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == session_id).values(native_session_id=thread))
        turn = message_deliveries.get_turn(conn, turn_id)
        assert message_deliveries.bind_native_start(
            conn,
            turn_id,
            expected_version=turn["version"],
            runtime_key=None,
            runtime_turn_id=None,
            native_turn_id=turn["native_turn_id"],
            execution=None if case == "old" else route,
        )
    file = home / "projects" / encode_project_path(str(tmp_path)) / f"{thread}.jsonl"
    file.parent.mkdir(parents=True)
    events = []

    def add(role, content, stop=None, uid=None):
        events.append(
            dict(
                type=role,
                uuid=uid or str(uuid4()),
                sessionId=thread,
                cwd=str(tmp_path),
                parentUuid=events[-1].get("uuid", anchor) if events else None,
                message=dict(role=role, content=content, stop_reason=stop),
            )
        )

    add("user", "same prompt")
    add("assistant", [dict(type="text", text="old answer")], "end_turn")
    add("user", "same prompt", uid=None if case == "wrong_turn" else anchor)
    if case == "non_user_anchor":
        events[-1]["type"] = "attachment"
        events[-1].pop("message")
    if case == "foreign_system":
        add("system", None)
        events[-1]["sessionId"] = str(uuid4())
    if case in {"attachment", "foreign_attachment", "missing_link"}:
        add("attachment", None)
        events[-1].pop("message")
        if case == "foreign_attachment":
            events[-1]["sessionId"] = str(uuid4())
        if case == "missing_link":
            events[-1].pop("uuid")
    if case in {"tool", "open", "wrong_call", "tool_error", "error_wrong_call", "error_then_api_error", "bad_error_flag"}:
        add("assistant", [dict(type="tool_use", id="call")], "tool_use")
        if case != "open":
            result = dict(type="tool_result", tool_use_id="other" if case in {"wrong_call", "error_wrong_call"} else "call")
            if case in {"tool_error", "error_wrong_call", "error_then_api_error"}:
                result.update(is_error=True, content="File not found")
            if case == "bad_error_flag":
                result.update(is_error=0)
            add("user", [result])
    if case in {"parallel", "split_results", "duplicate_result", "forked_results"}:
        add("assistant", [dict(type="tool_use", id=k) for k in ("one", "two")], "tool_use")
        calls = events[-1]["uuid"]
        results = [dict(type="tool_result", tool_use_id=k) for k in ("two", "one")]
        if case == "parallel":
            add("user", results)
        else:
            add("user", [results[0]])
            add("user", [results[0] if case == "duplicate_result" else results[1]])
            if case == "forked_results":
                events[-1]["parentUuid"] = calls
    if case == "later":
        add("user", "a different request")
    stop = {"error": "stop_sequence", "partial": None, "abort": "max_tokens"}.get(case, "end_turn")
    add("assistant", [dict(type="text", text=final)], stop)
    events[-1].update(
        {
            "wrong_thread": dict(sessionId=str(uuid4())),
            "wrong_folder": dict(cwd="elsewhere"),
            "branch": dict(parentUuid=events[0]["uuid"]),
            "side": dict(isSidechain=True),
            "error": dict(isApiErrorMessage=True),
            "error_then_api_error": dict(isApiErrorMessage=True),
            "synthetic": dict(error="api_error"),
        }.get(case, {})
    )
    data = "".join(json.dumps(event) + "\n" for event in events)
    file.write_text(data[:-3] if case == "torn" else data)


def _attach_run(original, tmp_path, backend, *, owner='agent_run'):
    from core.scheduled_tasks import TaskExecutionStore
    from storage.background import attach_agent_run_delivery_in_connection
    from tests.test_harness_failure_visibility import _drain_service

    manager, sid = original.manager, original.session_id
    store = TaskExecutionStore()
    manager.controller.scheduled_task_service = _drain_service(
        tmp_path, manager.controller, store.sqlite_backend, store
    )
    if owner == 'watch':
        run = store.enqueue_definition_run(
            definition_id='test-watch', run_type='watch', source_kind='watch',
            session_key='avibe::channel::' + sid, session_id=sid, post_to=None, deliver_key=None,
            prompt='work', agent_name='worker', session_policy='existing',
        )
    elif owner == 'task':
        from core.scheduled_tasks_models import ScheduledTask

        definition = ScheduledTask(id='test-task', name='Tea', session_key='avibe::channel::' + sid,
                                   session_id=sid, prompt='work', agent_name='worker', schedule_type='at')
        run = store.enqueue_task_run(definition.id, task=definition)
    else:
        run = store.enqueue_agent_run(message="work", session_id=sid, agent_name="worker", agent_backend=backend)
    assert store.claim(run.id)
    with original.engine.begin() as conn:
        first = message_deliveries.delivery_for_turn(conn, original.turn_id)
        assert attach_agent_run_delivery_in_connection(conn, run.id, session_id=sid, delivery_id=first["id"])
    return store, run.id


async def _shutdown(original):
    from core.session_turns import Turn

    manager, sid = original.manager, original.session_id
    task = asyncio.create_task(asyncio.Event().wait())
    manager.in_flight[sid] = Turn(task=task, context=original.context(sid), logical_turn_id=original.turn_id)
    try:
        return await manager.release_for_service_shutdown()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        manager.in_flight.clear()
        manager._shutting_down = False


@pytest.mark.parametrize("receipt", [None, "unknown", "accepted"])
@pytest.mark.parametrize("cut", ["shutdown", "crash"])
def test_claude_primary_final_cannot_settle_or_wait_for_a_steer(isolated_state, tmp_path, monkeypatch, cut, receipt):
    """MESSAGE-DELIVERY-101: an unknown write cannot retire until its Turn has ended."""
    from core.controller import Controller
    from core.session_turns import DeliveryRequest
    from storage.models import session_turns

    original = _accepted_turn(tmp_path, backend="claude")
    manager, sid, tid = original.manager, original.session_id, original.turn_id
    manager.controller._session_id_from_context = Controller._session_id_from_context
    if cut == "shutdown":  # Only Run owners participate in the managed flush.
        store, run_id = _attach_run(original, tmp_path, "claude")
    claude_history(monkeypatch, tmp_path, original.engine, sid, tid)
    with original.engine.begin() as conn:
        steer = message_deliveries.insert_delivery(
            conn, delivery_id=message_deliveries.new_delivery_id(), session_id=sid, priority="p1",
            state="reserved", dispatch_text="also check this",
            snapshot=message_deliveries.message_snapshot(
                scope_id=None, session_id=sid, platform="avibe", author="user", source="user", text="also check this",
            ),
        )
        opened = message_deliveries.open_steer_attempt(
            conn, steer["id"], expected_version=steer["version"], turn_id=tid, attempt_id="atm_steer",
            expected_native_turn_id=message_deliveries.get_turn(conn, tid)["native_turn_id"],
        )
        if receipt:
            assert message_deliveries.mark_attempt_receipt(
                conn, steer["id"], expected_version=opened["version"], outcome=receipt, receipt={},
            )

    async def restart():
        if cut == "shutdown":
            assert await _shutdown(original) == 1
            assert store.get_run(run_id)["status"] == "failed"
        manager._active_identity = lambda *_: None
        await manager.recover_durable_delivery_state(service_restart=True)
        with original.engine.begin() as conn:
            turn = message_deliveries.get_turn(conn, tid)
            assert turn["terminal_outcome"] == "failed"
            assert sid not in manager._restart_recovery_retries
            rows = messages_service.list_session_messages(conn, session_id=sid)["messages"]
            assert not any(r["type"] == "result" for r in rows)
            if cut == "crash":
                assert len([r for r in rows if r["type"] == "notify"]) == 1
            saved = message_deliveries.get_delivery(conn, steer["id"])
            if receipt == "accepted":
                assert saved["turn_id"] == tid and saved["turn_role"] == "steer"
            else:
                assert saved["state"] == "reconciling_steer" and saved["current_receipt_outcome"] == "unknown"
                conn.execute(update(session_turns).where(session_turns.c.id == tid).values(terminal_at="2020-01-01T00:00:00Z"))
        if receipt != "accepted":
            await manager.recover_durable_delivery_state()
            with original.engine.connect() as conn:
                pending, = message_deliveries.list_queued(conn, sid, include_steering=True)
                assert pending["id"] == steer["id"] and pending["unconfirmed"] is True
        await manager.deliver(DeliveryRequest(session_id=sid, priority="p3", content="next"), context=original.context(sid))
        assert original.starts == [(sid, "next")]

    asyncio.run(restart())


@pytest.mark.parametrize("backend,history", [("codex", rollout), ("claude", claude_history)])
@pytest.mark.parametrize("cut", ["shutdown", "crash"])
def test_completed_native_run_survives_restart(isolated_state, tmp_path, monkeypatch, cut, backend, history):
    from core.controller import Controller

    original = _accepted_turn(tmp_path, backend=backend)
    manager, sid, tid = original.manager, original.session_id, original.turn_id
    manager.controller._session_id_from_context = Controller._session_id_from_context
    store, run_id = _attach_run(original, tmp_path, backend)
    history(monkeypatch, tmp_path, original.engine, sid, tid)

    async def restart():
        if cut == "shutdown":
            assert await _shutdown(original) == 0
            assert store.get_run(run_id)["status"] == "running"
        manager._active_identity = lambda *_: None
        await manager.recover_durable_delivery_state(service_restart=True)

    asyncio.run(restart())
    row = store.get_run(run_id)
    assert row["status"] == "succeeded"
    assert row["result_text"] == "the answer"
    assert not original.starts


@pytest.mark.usefixtures("the_old_way")
@pytest.mark.parametrize(
    "case",
    [
        "final",
        "reply",
        "delivered",
        "unready",
        "stop",
        "wrong_thread",
        "wrong_turn",
        "partial",
        "error",
        "abort",
        "torn",
    ],
)
@pytest.mark.parametrize("backend,history", [("codex", rollout), ("claude", claude_history)])
def test_recover_exact_completed_native_turn(isolated_state, tmp_path, monkeypatch, case, backend, history):
    cut = _accepted_turn(tmp_path, backend=backend)
    history(monkeypatch, tmp_path, cut.engine, cut.session_id, cut.turn_id, case)
    manager = cut.manager
    from core.controller import Controller

    manager.controller._session_id_from_context = Controller._session_id_from_context
    manager._active_identity = lambda *_: None
    manager._transport_can_deliver = lambda _: case != "unready"

    async def start():
        if case == "stop":
            _request_stop(cut.engine, cut.session_id, cut.turn_id)
        if case in {"reply", "delivered"}:
            from core.agent_output import Reply, TurnEnd, emit_output
            from core.message_output import MessageOutput

            context = cut.context(cut.session_id)
            context.platform_specific["turn_token"] = cut.turn_id
            await emit_output(
                manager.controller, context, Reply("progress", output=MessageOutput(idempotency_key="msg_2"))
            )
        if case == "delivered":
            # Crash between the existing dispatcher's display write and Turn settlement.
            with monkeypatch.context() as patch:
                patch.setattr(manager, "on_terminal_delivery_complete", lambda *_: None)
                await emit_output(manager.controller, context, TurnEnd(text="the answer"))
        await asyncio.gather(*(manager.recover_durable_delivery_state(service_restart=True) for _ in range(2)))
        if case == "unready":
            with cut.engine.connect() as conn:
                assert message_deliveries.get_turn(conn, cut.turn_id)["state"] == "active"
            manager._transport_can_deliver = lambda _: True
            await manager.notify_transport_ready("avibe")
        await manager.recover_durable_delivery_state(service_restart=True)

    asyncio.run(start())
    with cut.engine.connect() as conn:
        turn = message_deliveries.get_turn(conn, cut.turn_id)
        rows = messages_service.list_session_messages(conn, session_id=cut.session_id)["messages"]
    assert not cut.starts
    results = [r["text"] for r in rows if r["type"] == "result"]
    if case in {"final", "unready", "reply", "delivered"}:
        assert turn["terminal_outcome"] == "completed"
        assert results == (["progress", "the answer"] if case in {"reply", "delivered"} else ["the answer"])
        assert not any(r["type"] == "notify" for r in rows)
    else:
        assert turn["terminal_outcome"] != "completed"
        assert not results


@pytest.mark.parametrize("told", [False, True])
@pytest.mark.parametrize("prose", ["", "The answer.\n"])
def test_recovered_claude_slip_uses_the_original_turn_marks(isolated_state, tmp_path, monkeypatch, told, prose):
    """Unlike live delivery, the new controller must rebuild the context before ending this Turn."""
    from core.controller import Controller
    from storage import turn_speech
    from storage.db import create_sqlite_engine

    with create_sqlite_engine().begin() as conn:
        turn_speech.set_every_session(conn, True)
        turn_speech.set_backend(conn, "claude", True)
        turn_speech.set_slip(conn, True)
    cut = _accepted_turn(tmp_path, backend="claude")
    sid, tid, manager = cut.session_id, cut.turn_id, cut.manager
    manager.controller._session_id_from_context = Controller._session_id_from_context
    manager._active_identity = lambda *_: None
    with cut.engine.begin() as conn:
        assert turn_speech.facts(conn, tid)["slip"] is True
        turn_speech.set_slip(conn, False)
        if told:
            conn.exec_driver_sql(
                "INSERT INTO agent_messages (room_message_id, sender_session_id, receiver_session_id, wished, "
                "held_state, reply_wanted, created_at, sender_turn_id) VALUES ('msg_answer', ?, ?, 'room', 'room', "
                "0, '9999-12-27T00:00:00Z', ?)", (sid, sid, tid),
            )
    claude_history(monkeypatch, tmp_path, cut.engine, sid, tid, final=prose + '{"doing":{"job":"ready"}}')

    async def restart():
        # Re-enter recovery for the same cut. A second full service loss would
        # interrupt the new Turn that the reminder may legitimately have begun.
        await asyncio.gather(*(manager.recover_durable_delivery_state(service_restart=True) for _ in range(2)))

    asyncio.run(restart())
    with cut.engine.connect() as conn:
        assert message_deliveries.get_turn(conn, tid)["terminal_outcome"] == "completed"
        assert conn.exec_driver_sql("SELECT line FROM session_matters WHERE session_id=? AND ended IS NULL", (sid,)).all() == [("ready",)]
        assert conn.exec_driver_sql("SELECT count(*) FROM message_deliveries WHERE dedupe_key=?", (f"closing_net:{tid}",)).scalar() == int(not told)
        assert [r[0] for r in conn.exec_driver_sql(
            "SELECT content_text FROM messages WHERE session_id=? AND type='assistant'", (sid,),
        )] == ([prose.strip()] if prose else [])
        rows = messages_service.list_session_messages(conn, session_id=sid)["messages"]
        assert not any(r["type"] in {"result", "notify"} or '"doing"' in r["text"] for r in rows)


@pytest.mark.parametrize(
    "case", ["old", "wrong_folder", "tool", "open", "wrong_call", "later", "branch", "side", "synthetic",
             "attachment", "foreign_attachment", "missing_link", "non_user_anchor", "foreign_system",
             "tool_error", "error_wrong_call", "error_then_api_error", "bad_error_flag",
             "parallel", "split_results", "duplicate_result", "forked_results"]
)
def test_claude_final_requires_a_single_closed_primary_chain(isolated_state, tmp_path, monkeypatch, case):
    cut = _accepted_turn(tmp_path, backend="claude")
    claude_history(monkeypatch, tmp_path, cut.engine, cut.session_id, cut.turn_id, case)
    answer = cut.manager._native_final(cut.turn_id)
    if case in {"tool", "attachment", "tool_error", "parallel", "split_results"}:
        assert answer and answer[2] == "the answer"
    else:
        assert answer is None
