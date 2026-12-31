"""MESSAGE-DELIVERY-030/328: a cut is not a fresh Antigravity request.

The ordinary resume tests start another Turn. Exercise the lost one instead:
no initial prompt, no replay on refusal and no continuation past a result.
"""

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from tests.helpers.antigravity_harness import make_agent_harness, make_request
from tests.test_backend_failure_retry import _accepted_turn, _restart
from tests.test_ui_session_stream import isolated_state  # noqa: F401


@pytest.mark.parametrize(
    "case",
    [
        "present",
        "unknown",
        "probe_error",
        "no_evidence",
        "other",
        "stale",
        "server",
        "helper",
        "node",
        "curl",
        "build",
        "updated_writer",
        "script_writer",
        "script_flags",
        "vanished",
        "denied",
        "foreign",
        "script_server",
        "no_exe",
        "rebind",
        "closed_rebind",
        "old_birth",
        "unreadable",
        "recorded_result",
        "second_cut",
        "no_new_activity",
        "uncertain_write",
        "next_input",
        "immediate_input",
    ],
)
def test_interrupted_acp_requires_current_evidence_and_no_writer(isolated_state, tmp_path, monkeypatch, case):
    from sqlalchemy import update
    from core import process_isolation
    from storage import message_deliveries as deliveries
    from storage.models import agent_sessions, session_turns

    cut = _accepted_turn(tmp_path, backend="antigravity")
    native = "antigravity:sess-1:original"
    writer = "/install/agy.js" if case.startswith("script_") else "/install/agy"
    owner = dict(pid=85001, create_time=10.0, worker_fingerprint="sha256:" + "a" * 64, writer=writer)
    with cut.engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == cut.session_id)
            .values(native_session_id="different" if case == "other" else "sess-1")
        )
        agent = conn.scalar(
            agent_sessions.select()
            .with_only_columns(agent_sessions.c.agent_id)
            .where(agent_sessions.c.id == cut.session_id)
        )
        conn.execute(update(session_turns).where(session_turns.c.id == cut.turn_id).values(native_turn_id=None))
        turn = deliveries.get_turn(conn, cut.turn_id)
        assert deliveries.bind_native_start(
            conn,
            cut.turn_id,
            expected_version=turn["version"],
            runtime_key=None,
            runtime_turn_id=None,
            native_turn_id=native,
            execution=dict(
                thread_id="sess-1", agent_id=agent, cwd=str(tmp_path), model="model-alpha", auth_scope="personal:test",
                channel="native_cli",
            ),
        )

    from types import SimpleNamespace

    def probe(pid, *, expected_identity=None):
        assert pid == owner["pid"]
        if expected_identity is not None:
            assert expected_identity.create_time == owner["create_time"]
            assert expected_identity.worker_fingerprint == owner["worker_fingerprint"]
        if case == "probe_error":
            raise OSError("unavailable")
        return {"present": "alive", "unknown": "unknown", "foreign": "foreign"}.get(case, "gone")

    def survivors(marker, *, unreadable_may_match):
        assert marker == owner["worker_fingerprint"]
        exe = {
            "helper": "agy",
            "server": "python3",
            "old_birth": "python3",
            "node": "node",
            "curl": "curl",
            "build": "make",
            "updated_writer": "agy (deleted)",
            "script_writer": "node",
            "script_flags": "node",
            "vanished": "python3",
            "denied": "node",
            "script_server": "node",
            "no_exe": "",
            "unreadable": "",
        }.get(case)
        if exe is None:
            return []
        # An interpreter may take an option value before its script. A marked
        # command can also exit between the marker scan and the executable read.
        def image():
            import psutil

            if case == "vanished":
                raise psutil.NoSuchProcess(85002)
            if case == "denied":
                raise psutil.AccessDenied(85002)
            return "/bin/" + exe if exe else ""

        child = SimpleNamespace(
            exe=image,
            create_time=lambda: 8 if case == "old_birth" else 12,
            is_running=lambda: True,
            cmdline=lambda: [exe, writer, "acp"] if case == "script_writer" else [exe, "/other/vite.js", "serve"],
        )
        if case == "script_flags":
            child.cmdline = lambda: [exe, "-r", "preload.js", writer, "acp"]
        if case in {"unreadable", "denied"} and unreadable_may_match(child):
            raise PermissionError("unknown owner")
        return [child]

    monkeypatch.setattr(process_isolation, "probe_process_liveness", probe)
    monkeypatch.setattr(process_isolation, "processes_carrying_marker", survivors)
    if case == "server":
        # A previous adapter recorded its first prompt update; startup is the
        # boundary under test, not the current adapter's receipt writer.
        import json

        with cut.engine.begin() as conn:
            receipt = json.loads(deliveries.get_turn(conn, cut.turn_id)["start_receipt_json"])
            receipt["acp_owner"] = owner
            conn.execute(update(session_turns).where(session_turns.c.id == cut.turn_id).values(
                start_receipt_json=json.dumps(receipt),
            ))
    elif case != "no_evidence":
        asyncio.run(cut.manager.record_acp_evidence(cut.turn_id, "earlier" if case == "stale" else native, owner))
    if case in {"rebind", "closed_rebind"}:
        # Reconciliation of a live identity rebinds the same generation. It must
        # preserve both a first response and a close that prevents late reopening.
        if case == "closed_rebind":
            asyncio.run(cut.manager.record_acp_evidence(cut.turn_id, native, None))
        cut.manager._active_identity = lambda *_: (cut.turn_id, native)
        asyncio.run(cut.manager.recover_durable_delivery_state(service_restart=True))
        assert not cut.starts
        if case == "closed_rebind":
            asyncio.run(cut.manager.record_acp_evidence(cut.turn_id, native, owner))
    if case == "recorded_result":
        # A crash after dispatch but before the terminal commit, with a failed close mark.
        from core.agent_output import Reply, emit_output

        context = cut.context(cut.session_id)
        context.platform_specific["turn_token"] = cut.turn_id
        asyncio.run(emit_output(cut.manager.controller, context, Reply(text="done")))
        with cut.engine.connect() as conn:
            turn = deliveries.get_turn(conn, cut.turn_id)
            assert turn["state"] == "active" and deliveries.interrupted_acp_owner(turn, "sess-1")
            assert deliveries.acp_result_recorded(conn, turn)
    if case in {"next_input", "immediate_input"}:
        from tests.test_native_restart_codex import _immediate

        _immediate(cut, next_turn=case == "next_input")
    _restart(cut)
    if case == "immediate_input":
        assert not any("[Harness: Avibe stopped" in message for _, message in cut.starts)
        return
    if case in {"second_cut", "no_new_activity", "uncertain_write", "next_input"}:
        # One cut cannot show a reused receipt admitting the same write twice,
        # nor a predecessor's mark authorizing a lost successor without activity.
        assert len(cut.starts) == 1 and cut.starts[0][1].startswith("[Harness: Avibe stopped")
        context, = cut.contexts
        assert context.platform_specific["turn_token"] == cut.turn_id
        asyncio.run(cut.manager.fence_native_restart(context))
        if case == "next_input":
            assert "instead, inspect only" not in cut.starts[0][1]
            return
        if case != "uncertain_write":
            second = "antigravity:sess-1:successor"
            assert cut.manager._commit_native_start_db(
                session_id=cut.session_id, logical_turn_id=cut.turn_id, runtime_key="new",
                runtime_turn_id="new-runtime", native_turn_id=second, execution=None, handoff_id="",
            )
            asyncio.run(cut.manager.record_acp_evidence(cut.turn_id, native, owner))
            if case == "second_cut":
                asyncio.run(cut.manager.record_acp_evidence(cut.turn_id, second, owner))
        _restart(cut)
        assert len(cut.starts) == (2 if case == "second_cut" else 1)
        assert all(c.platform_specific["turn_token"] == cut.turn_id for c in cut.contexts)
        return
    assert len(cut.starts) == int(case in {"server", "node", "curl", "build", "script_server", "rebind", "vanished"})


@pytest.mark.parametrize(
    "mode", ["writing", "tool", "returned", "locked", "timeout", "shutdown", "rollback", "rollback_chat",
             "responded_shutdown", "slow_notifications", "early_eof"]
)
def test_real_prompt_witness_expires_before_dispatch(isolated_state, tmp_path, monkeypatch, mode):
    from core import process_isolation
    from core.agent_output import TurnEnd, emit_output
    from core.controller import Controller
    from core.scheduled_tasks import TaskExecutionStore
    from core.session_turns import Turn
    from core.vibe_agents import VibeAgentStore
    from storage.background import attach_agent_run_delivery_in_connection
    from tests.test_harness_failure_visibility import _drain_service
    from tests.test_backend_failure_retry import _notices

    monkeypatch.setattr(process_isolation, "processes_carrying_marker", lambda _, **kw: [])
    finishes = mode in {"returned", "responded_shutdown", "slow_notifications", "locked", "timeout"}
    message = "say_then_wait:partial" if mode in {"writing", "early_eof"} else "STEER_CHAIN"
    from sqlalchemy import update
    from storage import message_deliveries as deliveries
    from storage.models import agent_sessions, session_turns

    cut = _accepted_turn(tmp_path, backend="antigravity")
    manager, sid, tid = cut.manager, cut.session_id, cut.turn_id
    manager.controller._session_id_from_context = Controller._session_id_from_context
    manager.controller.vibe_agent_store = VibeAgentStore()
    runs = TaskExecutionStore()
    manager.controller.scheduled_task_service = _drain_service(tmp_path, manager.controller, runs.sqlite_backend, runs)
    run = None
    if mode != "rollback_chat":
        run = runs.enqueue_agent_run(message="work", session_id=sid, agent_name="worker", agent_backend="antigravity")
        assert runs.claim(run.id)
    with cut.engine.begin() as conn:
        first = deliveries.delivery_for_turn(conn, tid)
        if run:
            assert attach_agent_run_delivery_in_connection(conn, run.id, session_id=sid, delivery_id=first["id"])
        conn.execute(
            update(agent_sessions).where(agent_sessions.c.id == cut.session_id).values(native_session_id="sess-1")
        )
        agent = conn.scalar(
            agent_sessions.select()
            .with_only_columns(agent_sessions.c.agent_id)
            .where(agent_sessions.c.id == cut.session_id)
        )
        conn.execute(update(session_turns).where(session_turns.c.id == cut.turn_id).values(native_turn_id=None))

    def witness():
        with cut.engine.connect() as conn:
            return deliveries.interrupted_acp_owner(deliveries.get_turn(conn, cut.turn_id), "sess-1")

    async def active():
        async with make_agent_harness(tmp_path, workdir=tmp_path) as h:
            h.controller.session_turns = cut.manager
            req = make_request(message=message, workdir=h.workdir, platform_specific={"turn_token": cut.turn_id})
            req.vibe_agent_id = agent

            def started(ctx, **kwargs):
                turn = next(iter(h.agent._sessions.values())).active_turn
                with cut.engine.begin() as conn:
                    assert deliveries.bind_native_start(
                        conn,
                        cut.turn_id,
                        expected_version=deliveries.get_turn(conn, cut.turn_id)["version"],
                        runtime_key=None,
                        runtime_turn_id=None,
                        native_turn_id="antigravity:sess-1:" + turn.turn_id,
                        execution=ctx.platform_specific["run_route"],
                    )

            h.controller.agent_service.mark_runtime_turn_started = started
            seen = []
            original = cut.manager.record_acp_evidence

            closing = asyncio.Event()
            release = asyncio.Event()

            async def record(*args):
                if args[-1] is None and mode == "responded_shutdown":
                    closing.set()
                    await release.wait()
                if args[-1] is None and mode in {"locked", "timeout"}:
                    if mode == "timeout":
                        await asyncio.Event().wait()
                    raise OSError("writer locked")
                await original(*args)
                seen.append(witness() is not None)

            cut.manager.record_acp_evidence = record
            task = h.start_turn(req)
            await h.wait_for_signal(h.controller.token_noted, task)
            session = next(iter(h.agent._sessions.values()))
            await session.active_turn.evidence
            assert seen == [True] and witness()["pid"] == session.client.pid
            assert witness()["writer"] == str(Path(session.spec.command[0]).resolve())
            if finishes:
                # A one-packet reply can arrive before its updates have drained;
                # establish an open witness before releasing the response.
                finish = {"sessionId": session.native_session_id, "action": "finish", "text": "done"}
                if mode == "slow_notifications":
                    # The close-receipt case below has already consumed the text.
                    # Here the tool update ahead of that text outlasts shutdown's
                    # wait, although end_turn is already in the client.
                    blocked, received = asyncio.Event(), asyncio.Event()
                    emit = h.agent._emit_turn_update

                    async def slow_emit(*args):
                        if getattr(args[-1], "status", None) == "completed":
                            blocked.set()
                            await release.wait()
                        await emit(*args)

                    monkeypatch.setattr(h.agent, "_emit_turn_update", slow_emit)
                    sent = asyncio.create_task(session.client.send_request("test/steer", finish, on_response=received.set))
                    try:
                        await asyncio.wait_for(asyncio.gather(blocked.wait(), received.wait()), 4)
                        assert session.active_turn.prompt_task in session.active_turn.responded_prompts
                        await asyncio.wait_for(h.agent.shutdown_runtime(), 4)
                    finally:
                        release.set()
                        await sent
                else:
                    await session.client.send_request("test/steer", finish)
                if mode == "responded_shutdown":
                    # Previous shutdown tests had no final at the cut. Block the
                    # close receipt after the response, before either path delivers.
                    await asyncio.wait_for(h.wait_for_signal(closing, task), 4)
                    asyncio.get_running_loop().call_soon(release.set)
                    await h.agent.shutdown_runtime()
                await task
                assert seen == ([True] if mode in {"locked", "timeout"} else [True, False])
                assert [event[1] for event in h.controller.events("result")] == ["done"]
                if mode == "slow_notifications":
                    assert session.retired and not session.client.is_alive
                if mode in {"locked", "timeout"}:
                    context = cut.context(sid)
                    context.platform_specific["turn_token"] = tid
                    await emit_output(manager.controller, context, TurnEnd(text=h.controller.events("result")[0][1]))
                    assert runs.get_run(run.id)["status"] == "succeeded"
            else:
                if mode == "early_eof":
                    # The gateway can go before runtime teardown. The live error
                    # path would publish partial narration and clear the indicator.
                    h.controller.shutdown_requested = True
                    h.agent._remove_ack_reaction = AsyncMock()
                    session.client._process.stdin.close()
                    await asyncio.wait_for(task, 5)
                    assert not h.controller.events("assistant") and not h.controller.events("result")
                    h.agent._remove_ack_reaction.assert_not_awaited()
                elif mode in {"shutdown", "rollback", "rollback_chat"}:
                    manager.in_flight[sid] = Turn(task=task, context=req.context, logical_turn_id=tid)
                    assert await manager.release_for_service_shutdown() == 0
                    await h.agent.shutdown_runtime()
                    await asyncio.gather(task, return_exceptions=True)
                    assert not h.controller.events("result")
                    if run:
                        assert runs.get_run(run.id)["status"] == "running"
                    manager.in_flight.clear()
                    manager._shutting_down = False
                else:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    asyncio.run(active())
    if mode.startswith("rollback"):
        # Read the same durable Turn with the previous release's eligibility set.
        monkeypatch.setattr(deliveries, "RESTART_BACKENDS", frozenset({"vibey", "codex"}))
        with cut.engine.begin() as conn:
            deliveries.enqueue_queued(conn, scope_id=None, session_id=sid, text="next")
    manager._restart_ready_at = datetime(2026, 12, 31, 13, 38, 0, tzinfo=timezone.utc)
    _restart(cut)
    if mode.startswith("rollback"):
        if run:
            stored = runs.get_run(run.id)
            assert stored["status"] == "failed" and stored["error"]
        else:
            assert len(_notices(cut.engine, sid)) == 1
        with cut.engine.connect() as conn:
            assert deliveries.get_turn(conn, tid)["state"] == "terminal"
        assert cut.starts == [(sid, "next")]
        assert cut.contexts[0].platform_specific["turn_token"] != tid
    elif not finishes:
        assert len(cut.starts) == 1
        assert cut.contexts[0].platform_specific["turn_token"] == cut.turn_id
        # A letter or topic reply may already have reached its reader. Check
        # the entire input: a prefix cannot rule out a claim of non-delivery.
        assert cut.starts[0][1] == (
            "[Harness: Avibe stopped and cut this work off; it is back since 2026-12-31 13:38:00 UTC+00:00. "
            "Which step was running then is not known: a command may have taken effect. "
            "This is not a new request: the work goes on from here]"
        )
        # Unknown steps are a native restart, not a Vibey job handoff.
        assert cut.contexts[0].platform_specific["vibe_agent_id"] == agent
        assert "vibey_execution" not in cut.contexts[0].platform_specific
        assert "vibey_resume" not in cut.contexts[0].platform_specific
        if mode == "shutdown":

            async def finish():
                context = cut.contexts[0]
                await manager.fence_native_restart(context)
                assert manager._commit_native_start_db(
                    session_id=sid,
                    logical_turn_id=tid,
                    runtime_key="new",
                    runtime_turn_id="new-runtime",
                    native_turn_id="antigravity:sess-1:second",
                    execution=None,
                    handoff_id="",
                )
                with cut.engine.connect() as conn:
                    assert deliveries.accepted_agent_run_ids_for_turn(conn, tid) == [run.id]
                    assert witness() is None
                await emit_output(manager.controller, context, TurnEnd(text="finished"))

            asyncio.run(finish())
            stored = runs.get_run(run.id)
            assert stored["status"] == "succeeded" and stored["result_text"] == "finished"
    else:
        assert not cut.starts


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["resume", "refusal", "other", "model", "new", "auth_scope", "wrong_reply"])
async def test_acp_reopen_writes_only_once_to_same_session(tmp_path, case):
    import json
    from types import SimpleNamespace

    async with make_agent_harness(tmp_path, record_rpc=True) as h:
        first = make_request(message="original", workdir=h.workdir)
        first.vibe_agent_id = "test-agent"
        await h.agent.handle_message(first)
        route = first.context.platform_specific["run_route"]
        assert route["thread_id"] == "sess-1"
        await h.agent._close_session(next(iter(h.agent._sessions.values())))
        if case == "other":
            route["thread_id"] = "other"
        if case == "model":
            route["model"] = "model-beta"
        if case == "auth_scope":
            # The saved route predates a sign-in change, not a change of Agent or model.
            route["auth_scope"] = "personal:previous-generation"
        if case == "wrong_reply":
            # Unlike a stale local binding, this reaches session/resume with the
            # right id. The peer answers that request with a different id.
            state = json.loads(h.state_file.read_text(encoding="utf-8"))
            state["sessions"]["sess-1"]["sessionId"] = "sess-2"
            h.state_file.write_text(json.dumps(state), encoding="utf-8")
        fence = AsyncMock()
        h.agent.controller.session_turns = SimpleNamespace(fence_native_restart=fence)
        request = make_request(
            message="refuse_always_empty" if case == "refusal" else "cut fact",
            workdir=h.workdir,
            base_session_id="other" if case == "new" else first.base_session_id,
            platform_specific={
                "native_restart": route,
                "agent_session_target": {
                    "id": first.context.platform_specific["agent_session_id"], "agent_backend": "antigravity",
                    "native_session_id": None if case == "new" else "sess-1",
                },
            },
        )
        request.vibe_agent_id = "test-agent"
        await h.agent.handle_message(request)
        prompts = h.rpcs("session/prompt")
        assert len(h.rpcs("session/new")) == 1
        if case == "auth_scope":
            assert not h.rpcs("session/resume") and len(h.launches()) == 1
        if case == "wrong_reply":
            assert [r["params"]["sessionId"] for r in h.rpcs("session/resume")] == ["sess-1"]
            assert not h.agent._sessions  # Do not retain the peer's other chat, even without a prompt.
        if case in {"resume", "refusal"}:
            fence.assert_awaited_once()
            assert len(prompts) == 2
            assert prompts[-1]["params"]["sessionId"] == "sess-1"
            assert prompts[-1]["params"]["prompt"] == [{"type": "text", "text": request.message}]
        else:
            fence.assert_not_awaited()
            assert len(prompts) == 1
