"""MESSAGE-DELIVERY-030/328: a cut is not a fresh Antigravity request.

The ordinary resume tests start another Turn. Exercise the lost one instead:
no initial prompt, no replay on refusal and no continuation past a result.
"""

import asyncio
from unittest.mock import AsyncMock

import pytest

from tests.helpers.antigravity_harness import make_agent_harness, make_request
from tests.test_backend_failure_retry import _accepted_turn, _restart
from tests.test_ui_session_stream import isolated_state  # noqa: F401


@pytest.mark.parametrize("case", ["present", "unknown", "probe_error", "no_evidence", "other", "stale"])
def test_interrupted_acp_requires_current_evidence_and_dead_tree(isolated_state, tmp_path, monkeypatch, case):
    from sqlalchemy import update
    from core import process_isolation
    from storage import message_deliveries as deliveries
    from storage.models import agent_sessions, session_turns

    cut = _accepted_turn(tmp_path, backend="antigravity")
    native = "antigravity:sess-1:original"
    owner = dict(pid=85001, create_time=10.0, worker_fingerprint="sha256:" + "a" * 64)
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
                thread_id="sess-1", agent_id=agent, cwd=str(tmp_path), model="model-alpha", auth_scope="personal:test"
            ),
        )

    def probe(*args, expected_identity):
        assert expected_identity.pid == owner["pid"]
        if case == "probe_error":
            raise OSError("unavailable")
        return case if case in {"present", "unknown"} else "gone"

    monkeypatch.setattr(process_isolation, "orphaned_process_tree_presence", probe)
    if case != "no_evidence":
        asyncio.run(cut.manager.record_acp_evidence(cut.turn_id, "earlier" if case == "stale" else native, owner))
    _restart(cut)
    assert not cut.starts


@pytest.mark.parametrize("message", ["say_then_wait:partial", "STEER_CHAIN", "say:done"])
def test_real_prompt_witness_expires_before_dispatch(isolated_state, tmp_path, message):
    from sqlalchemy import update
    from storage import message_deliveries as deliveries
    from storage.models import agent_sessions, session_turns

    cut = _accepted_turn(tmp_path, backend="antigravity")
    with cut.engine.begin() as conn:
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
        async with make_agent_harness(tmp_path) as h:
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

            async def record(*args):
                await original(*args)
                seen.append(witness() is not None)

            cut.manager.record_acp_evidence = record
            task = h.start_turn(req)
            if message == "say:done":
                await task
                assert seen == [True, False]
                assert h.controller.events("result")[0][1] == "done"
            else:
                await h.wait_for_signal(h.controller.token_noted, task)
                session = next(iter(h.agent._sessions.values()))
                await session.active_turn.evidence
                assert seen == [True] and witness().pid == session.client.pid
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(active())
    _restart(cut)
    if message != "say:done":
        assert len(cut.starts) == 1
        assert cut.contexts[0].platform_specific["turn_token"] == cut.turn_id
        assert cut.starts[0][1].startswith("[Harness: Avibe stopped and cut this work off; it is back since ")
        assert "Which step was running then is not known:" in cut.starts[0][1]
    else:
        assert not cut.starts


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["resume", "refusal", "other", "model", "new"])
async def test_acp_reopen_writes_only_once_to_same_session(tmp_path, case):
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
        fence = AsyncMock()
        h.agent.controller.session_turns = SimpleNamespace(fence_native_restart=fence)
        request = make_request(
            message="refuse_always_empty" if case == "refusal" else "cut fact",
            workdir=h.workdir,
            base_session_id="other" if case == "new" else first.base_session_id,
            platform_specific={"native_restart": route},
        )
        await h.agent.handle_message(request)
        prompts = h.rpcs("session/prompt")
        assert len(h.rpcs("session/new")) == 1
        if case in {"resume", "refusal"}:
            fence.assert_awaited_once()
            assert len(prompts) == 2
            assert prompts[-1]["params"]["sessionId"] == "sess-1"
            assert prompts[-1]["params"]["prompt"] == [{"type": "text", "text": request.message}]
        else:
            fence.assert_not_awaited()
            assert len(prompts) == 1
