"""A stopped checkpoint must be resumable by a *new* adapter over the same SQLite history."""
from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
from sqlalchemy import event

from core.agent_core.agent.checkpoint_work import Step
from core.agent_core.ai.provider import Done, ProviderError, TextDelta
from core.agent_core.harness.context import MIND_FILE, MIND_PLACEHOLDERS
from core.agent_core.messages import ThinkingBlock, ToolCallBlock, ToolResultMessage, UserMessage, text
from core.agent_core.tools.base import ToolResult
from core.agent_core.tools.read import ReadTool
from tests.agent_core.agent.test_compaction import CHECKPOINT, CHECKPOINT_BODY, block
from tests.agent_core.fakes import FakeTool, assistant
from tests.test_vibey_agent import SESSION, _Harness, _SCOPES, _insert_session, _owner_settled, engine, session  # noqa: F401
from tests.test_vibey_agent_context import _texts, _turn, tokens


class Barrier:
    """Awaitable test-side boundary. E.g. use barrier.stream as the second provider script."""

    def __init__(self):
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def hold(self):
        self.entered.set()
        await self.release.wait()

    async def stream(self, request, cancel):
        await self.hold()
        yield Done(assistant(CHECKPOINT))

    async def stop(self, harness, request, task):
        try:
            await asyncio.wait_for(self.entered.wait(), 8)
            assert await harness.agent.handle_stop(replace(request, message="stop"))
        finally:
            self.release.set()
            await asyncio.wait_for(task, 8)


def setup_checkpoint(engine, tmp_path, *steps):
    harness = _Harness(engine, tmp_path, "avibe", [[Done(assistant("noted"))], *steps])
    harness.controller.hub_limits = {"context_window": 64_000, "max_output_tokens": 4_096}
    return harness


def mind_edit(tmp_path):
    return ToolCallBlock("revise", "edit", {
        "path": str(tmp_path / "agent_core" / "scratch" / SESSION / MIND_FILE),
        "edits": [{"oldText": MIND_PLACEHOLDERS["## Agreements"], "newText": "- keep the blue umbrella"}],
    })


async def interrupt(harness, boundary):
    await _turn(harness, tokens(23_700))
    request = harness.request(tokens(26_500))
    task = asyncio.create_task(harness.agent.handle_message(request))
    await boundary.stop(harness, request, task)
    assert not any(row.kind == "compaction" for row in await harness.context_rows())
    return request


@pytest.mark.parametrize("repair", [False, True])
async def test_restart_continues_the_exact_checkpoint_step_and_keeps_later_input(engine, session, tmp_path, repair):
    boundary = Barrier()
    first = [Done(assistant("", calls=[mind_edit(tmp_path)]))]
    more = [[Done(assistant("not a checkpoint"))]] if repair else []
    harness = setup_checkpoint(engine, tmp_path, first, *more, boundary.stream)
    await interrupt(harness, boundary)
    interrupted = harness.provider.requests[-1].messages
    assert any(isinstance(m, ToolResultMessage) and not m.is_error for m in interrupted)
    # The scratch working copy is not the commit point. Simulate a partial next edit.
    mind = tmp_path / "agent_core" / "scratch" / SESSION / MIND_FILE
    mind.write_text("unfinished")
    harness.new_agent()
    harness.provider.scripts.extend([[Done(assistant(CHECKPOINT))], [Done(assistant("answered"))]])
    await _turn(harness, "later input")
    retried, chat = harness.provider.requests[-2:]
    assert retried.messages == interrupted
    assert any(isinstance(m, UserMessage) and "later input" in str(m.content) for m in chat.messages)
    (row,) = [row for row in await harness.context_rows() if row.kind == "compaction"]
    assert "keep the blue umbrella" in row.payload["mind"]
    assert row.payload["summarizer"]["rounds"] == 1
    assert _texts(harness, "result") == ["noted", "answered"]
    assert await harness.agent._transcript.checkpoint_work(SESSION) is None


async def test_stopped_after_the_final_step_resumes_publication_not_the_model(engine, session, tmp_path, monkeypatch):
    boundary = Barrier()
    harness = setup_checkpoint(engine, tmp_path, [Done(assistant(CHECKPOINT))])

    async def before_fold(_request):
        await boundary.hold()
        return ()

    monkeypatch.setattr(harness.agent.context_host, "render_state", before_fold)
    await interrupt(harness, boundary)
    work = await harness.agent._transcript.checkpoint_work(SESSION)
    assert Step.decode(work, SESSION).complete
    harness.new_agent()
    harness.provider.scripts.append([Done(assistant("answered"))])
    await _turn(harness, "after publication")
    assert len(harness.provider.requests) == 3
    assert _texts(harness, "result") == ["noted", "answered"]
    assert await harness.agent._transcript.checkpoint_work(SESSION) is None
    assert len([row for row in await harness.context_rows() if row.kind == "compaction"]) == 1


def wide_checkpoint(engine, tmp_path, *steps, maximum=64_000):
    harness = setup_checkpoint(engine, tmp_path, *steps)
    harness.controller.hub_limits = {"context_window": 256_000, "max_output_tokens": maximum}
    return harness


async def test_one_answer_restarts_after_the_results_without_another_request(engine, session, tmp_path, monkeypatch):
    boundary = Barrier()
    edit = mind_edit(tmp_path)
    second = ToolCallBlock("more", "edit", {
        "path": edit.arguments["path"], "edits": [{"oldText": "blue umbrella", "newText": "green umbrella"}],
    })
    harness = wide_checkpoint(engine, tmp_path, [Done(assistant(CHECKPOINT, calls=[edit, second]))],
                              [Done(assistant(block("unwanted follow-up " + CHECKPOINT_BODY)))])

    async def before_fold(_request):
        await boundary.hold()
        return ()

    monkeypatch.setattr(harness.agent.context_host, "render_state", before_fold)
    await _turn(harness, tokens(80_000))
    request = harness.request(tokens(82_000))
    await boundary.stop(harness, request, asyncio.create_task(harness.agent.handle_message(request)))
    assert len(harness.provider.requests) == 2
    prompt = harness.provider.requests[-1].messages[-1].content[0].text
    assert "Write your now in the same response as any edits" in prompt and "decided is not done or deployed" in prompt
    assert "edit them by full path, with all edit calls in one response" in prompt
    saved = Step.decode(await harness.agent._transcript.checkpoint_work(SESSION), SESSION)
    assert saved.complete and "green umbrella" in saved.files[MIND_FILE]
    answer, first, last = saved.messages
    assert answer.stop_reason == "tool_use" and (first.tool_call_id, last.tool_call_id) == ("revise", "more")
    assert not first.is_error and not last.is_error
    harness.new_agent()
    harness.provider.scripts.clear()
    harness.provider.scripts.append([Done(assistant("answered"))])
    await _turn(harness, "after publication")
    (row,) = [row for row in await harness.context_rows() if row.kind == "compaction"]
    assert row.payload["checkpoint"] == CHECKPOINT_BODY and "green umbrella" in row.payload["mind"]
    assert row.payload["summarizer"]["prompt_version"] == "checkpoint-v5.3"
    assert len(harness.provider.requests) == 3 and _texts(harness, "result") == ["noted", "answered"]
    assert await harness.agent._transcript.checkpoint_work(SESSION) is None


async def test_short_retry_resumes_its_original_prompt_on_the_wide_route(engine, session, tmp_path):
    boundary = Barrier()

    async def retry_on_short(request, cancel):
        harness.controller.hub_limits["max_output_tokens"] = 32_000
        yield ProviderError("server", "try again", True)

    harness = wide_checkpoint(engine, tmp_path, retry_on_short, [Done(assistant(CHECKPOINT, calls=[mind_edit(tmp_path)]))],
                              boundary.stream)
    await _turn(harness, tokens(80_000))
    request = harness.request(tokens(82_000))
    await boundary.stop(harness, request, asyncio.create_task(harness.agent.handle_message(request)))
    _, wide, short, interrupted = harness.provider.requests
    assert "same response as any edits" in wide.messages[-1].content[0].text
    assert short.max_tokens == 32_000 and "in your final reply" in short.messages[-1].content[0].text
    harness.controller.hub_limits["max_output_tokens"] = 64_000
    harness.new_agent()
    harness.provider.scripts.extend([[Done(assistant(CHECKPOINT))], [Done(assistant("answered"))]])
    await _turn(harness, "later input")
    assert harness.provider.requests[-2].messages == interrupted.messages
    (row,) = [row for row in await harness.context_rows() if row.kind == "compaction"]
    assert row.payload["summarizer"]["prompt_version"] == "checkpoint-v5.2" and "blue umbrella" in row.payload["mind"]


@pytest.mark.parametrize("case", ["refused", "mind", "block", "mixed", "save", "short", "disabled", "later"])
async def test_rejected_edit_answer_still_has_the_follow_up_and_its_repair(engine, session, tmp_path, monkeypatch, case):
    edit = mind_edit(tmp_path)
    calls = [edit]
    if case == "refused":
        calls.append(replace(edit, id="again"))  # oldText no longer matches
    elif case == "mind":
        edit.arguments["edits"][0]["newText"] = "## Mission\n- duplicate heading"
    elif case == "mixed":
        calls.append(ToolCallBlock("read", "read", {"path": edit.arguments["path"]}))
    early = block("short") if case == "block" else block("unverified " + CHECKPOINT_BODY)
    prior = [[Done(assistant("", calls=[ToolCallBlock("look", "read", {"path": edit.arguments["path"]})]))]] if case == "later" else []
    harness = wide_checkpoint(engine, tmp_path, *prior, [Done(assistant(early, calls=calls))],
                              [Done(assistant("missing block"))], [Done(assistant(CHECKPOINT))],
                              [Done(assistant("answered"))], maximum=63_999 if case == "short" else 64_000)
    if case in {"mixed", "later"}:
        harness.tools.append(ReadTool())
    elif case == "save":
        async def unavailable(*args):
            raise OSError("unavailable")

        monkeypatch.setattr(harness.agent._transcript, "save_checkpoint_work", unavailable)
    elif case == "disabled":
        (tmp_path / "disable-checkpoint-work").touch()
    await _turn(harness, tokens(80_000))
    await _turn(harness, tokens(82_000))
    _, initial, *middle, follow, repair, _ = harness.provider.requests
    assert len(middle) == len(prior)
    assert ("in your final reply" in initial.messages[-1].content[0].text) == (case in {"short", "disabled"})
    results = follow.messages[-len(calls):]
    assert [r.tool_call_id for r in results] == [call.id for call in calls]
    assert not results[0].is_error and results[-1].is_error == (case == "refused")
    assert "no <checkpoint> block" in repair.messages[-1].content[0].text
    (row,) = [row for row in await harness.context_rows() if row.kind == "compaction"]
    assert row.payload["checkpoint"] == CHECKPOINT_BODY
    assert _texts(harness, "result") == ["noted", "answered"]


async def test_stop_between_tools_rolls_back_the_whole_unfinished_step(engine, session, tmp_path, monkeypatch):
    from core.agent_core.agent.loop import Agent

    boundary = Barrier()
    first = [Done(assistant("", calls=[mind_edit(tmp_path)]))]
    edit = ToolCallBlock("second", "edit", {
        "path": mind_edit(tmp_path).arguments["path"],
        "edits": [{"oldText": "blue umbrella", "newText": "unfinished edit"}],
    })
    auxiliary = tmp_path / "agent_core" / "scratch" / SESSION / "notes.md"
    write = ToolCallBlock("new", "write", {"path": str(auxiliary), "content": "not committed"})
    next_step = [Done(assistant("", calls=[edit, write, ToolCallBlock("last", "read", {"path": "unused"})]))]
    harness = setup_checkpoint(engine, tmp_path, first, next_step)
    original = Agent._side_tool

    async def before_tool(self, call, *args, **kwargs):
        if call.id == "last":
            await self._scope.call(boundary.hold)
        return await original(self, call, *args, **kwargs)

    monkeypatch.setattr(Agent, "_side_tool", before_tool)
    await interrupt(harness, boundary)
    previous = harness.provider.requests[-1].messages
    assert not auxiliary.exists()
    harness.new_agent()
    harness.provider.scripts.extend([[Done(assistant(CHECKPOINT))], [Done(assistant("answered"))]])
    await _turn(harness, "later input")
    assert harness.provider.requests[-2].messages == previous
    (row,) = [row for row in await harness.context_rows() if row.kind == "compaction"]
    assert "blue umbrella" in row.payload["mind"] and "unfinished edit" not in row.payload["mind"]


@pytest.mark.parametrize("change", ["instructions", "tools"])
@pytest.mark.parametrize("complete", [False, True])
async def test_applied_prefix_change_invalidates_unfinished_and_complete_steps(
    engine, session, tmp_path, monkeypatch, change, complete,
):
    from config import paths

    boundary = Barrier()
    global_file = tmp_path / "home" / "AGENTS.md"
    monkeypatch.setattr(paths, "get_global_instructions_path", lambda: global_file)
    harness = setup_checkpoint(engine, tmp_path, [Done(assistant("", calls=[mind_edit(tmp_path)]))],
                               [Done(assistant(CHECKPOINT))] if complete else boundary.stream)
    if complete:
        async def before_fold(_request):
            await boundary.hold()
            return ()

        monkeypatch.setattr(harness.agent.context_host, "render_state", before_fold)
    await interrupt(harness, boundary)
    assert Step.decode(await harness.agent._transcript.checkpoint_work(SESSION), SESSION).complete == complete
    before = harness.provider.requests[-1]
    if change == "instructions":
        global_file.parent.mkdir(exist_ok=True)
        global_file.write_text("Do not retain the color of the umbrella.")
    else:
        tool = harness.tools[0]
        tool.spec = replace(tool.spec, description="New declaration for the same tool")
    harness.new_agent()
    harness.provider.scripts.extend([[Done(assistant(CHECKPOINT))], [Done(assistant("answered"))]])
    sent = len(harness.provider.requests)
    await _turn(harness, "after change")
    fresh = harness.provider.requests[sent]
    assert (before.system != fresh.system) if change == "instructions" else (before.tools != fresh.tools)
    assert len(harness.provider.requests) == sent + 2
    assert not any(isinstance(m, ToolResultMessage) for m in fresh.messages)
    (row,) = [row for row in await harness.context_rows() if row.kind == "compaction"]
    assert "blue umbrella" not in row.payload["mind"]
    assert _texts(harness, "result") == ["noted", "answered"]


@pytest.mark.parametrize("change", ["off", "smaller", "corrupt", "session", "changed_projection"])
async def test_no_resumption_on_an_incompatible_base(engine, session, tmp_path, change):
    boundary = Barrier()
    harness = setup_checkpoint(engine, tmp_path, [Done(assistant("", calls=[mind_edit(tmp_path)]))], boundary.stream)
    await interrupt(harness, boundary)
    store = harness.agent._transcript
    raw = await store.checkpoint_work(SESSION)
    step = Step.decode(raw, SESSION)
    if change == "off":
        (tmp_path / "disable-checkpoint-work").touch()
    elif change == "smaller":
        harness.controller.hub_limits["context_window"] = 63_500
    elif change == "corrupt":
        await store.save_checkpoint_work(SESSION, raw[:-10])
    elif change == "session":
        await store.save_checkpoint_work(SESSION, replace(step, base=replace(step.base, session="other")).encode())
    else:
        await store.save_checkpoint_work(SESSION, replace(step, fingerprint="another projection").encode())
    harness.new_agent()
    harness.provider.scripts.extend([[Done(assistant(CHECKPOINT))], [Done(assistant("answered"))]])
    await _turn(harness, "later input")
    assert not any(isinstance(m, ToolResultMessage) for m in harness.provider.requests[-2].messages)
    (row,) = [row for row in await harness.context_rows() if row.kind == "compaction"]
    assert "blue umbrella" not in row.payload["mind"]
    assert _texts(harness, "result") == ["noted", "answered"]


async def test_scratch_read_in_a_batch_and_after_restart_uses_the_same_saved_bytes(engine, session, tmp_path):
    boundary = Barrier()
    path = tmp_path / "agent_core" / "scratch" / SESSION / "notes.md"
    writes = (
        ToolCallBlock("one", "write", {"path": str(path), "content": "old"}),
        ToolCallBlock("two", "edit", {"path": str(path), "edits": [{"oldText": "old", "newText": "new"}]}),
        ToolCallBlock("three", "read", {"path": str(path)}),
    )
    harness = setup_checkpoint(engine, tmp_path, [Done(assistant("", calls=writes))], boundary.stream)
    harness.tools.append(ReadTool())
    await interrupt(harness, boundary)
    assert harness.provider.requests[-1].messages[-1].content[0].text == "new"
    assert path.read_text() == "new"
    path.unlink()
    harness.new_agent()
    harness.provider.scripts.extend([[Done(assistant(CHECKPOINT))], [Done(assistant("answered"))]])
    await _turn(harness, "later input")
    assert path.read_text() == "new"
    assert _texts(harness, "result") == ["noted", "answered"]


@pytest.mark.parametrize("operation", ["read", "save"])
async def test_failed_optional_store_preserves_the_synchronous_checkpoint(engine, session, tmp_path, monkeypatch, operation):
    harness = setup_checkpoint(engine, tmp_path, [Done(assistant("", calls=[mind_edit(tmp_path)]))],
                               [Done(assistant(CHECKPOINT))], [Done(assistant("answered"))])

    async def unavailable(*args):
        raise OSError("unavailable")

    method = "checkpoint_work" if operation == "read" else "save_checkpoint_work"
    monkeypatch.setattr(harness.agent._transcript, method, unavailable)
    await _turn(harness, tokens(23_700))
    await _turn(harness, tokens(26_500))
    (row,) = [row for row in await harness.context_rows() if row.kind == "compaction"]
    assert row.payload["mode"] == "normal" and "blue umbrella" in row.payload["mind"]
    assert _texts(harness, "result") == ["noted", "answered"] and not harness.rows("notify")


async def test_prior_steps_are_session_local_and_not_kept_across_reset(engine, session, tmp_path):
    boundary = Barrier()
    with engine.begin() as conn:
        _insert_session(conn, "ses_main", _SCOPES["avibe"])
    harness = _Harness(engine, tmp_path, "avibe", [
        [Done(assistant("noted"))], [Done(assistant("not a checkpoint"))], boundary.stream,
    ], session_id="ses_main")
    harness.controller.hub_limits = {"context_window": 64_000, "max_output_tokens": 4_096}
    await interrupt(harness, boundary)
    store = harness.agent._transcript
    assert await store.checkpoint_work("ses_main")
    assert await store.checkpoint_work(SESSION) is None
    assert (await store.reset_conversation("ses_main", notice="test reset"))["changed"]
    assert await store.checkpoint_work("ses_main") is None


async def test_terminal_rejection_does_not_replay_the_failed_repair_next_turn(engine, session, tmp_path):
    harness = setup_checkpoint(engine, tmp_path, [Done(assistant("not a checkpoint"))],
                               [Done(assistant("still invalid"))], [Done(assistant("answered"))])
    await _turn(harness, tokens(23_700))
    await _turn(harness, tokens(26_500))
    assert _texts(harness, "result") == ["noted", "answered"]
    assert await harness.agent._transcript.checkpoint_work(SESSION) is None


async def test_resumed_overflow_still_tries_a_smaller_summary(engine, session, tmp_path):
    boundary = Barrier()
    harness = setup_checkpoint(engine, tmp_path, [Done(assistant("not a checkpoint"))], boundary.stream)
    await interrupt(harness, boundary)
    harness.new_agent()
    harness.provider.scripts.extend([
        [ProviderError("overflow", "prompt is too long", False, status=400)],
        [Done(assistant(CHECKPOINT))], [Done(assistant("answered"))],
    ])
    await _turn(harness, "new input")
    assert _texts(harness, "result") == ["noted", "answered"]
    (row,) = [row for row in await harness.context_rows() if row.kind == "compaction"]
    assert row.payload["mode"] == "rolling" and row.payload["checkpoint"]


@pytest.mark.parametrize("edit", [False, True])
async def test_a_split_turn_keeps_its_input_and_rechecks_the_old_tool_results(engine, session, tmp_path, edit):
    boundary = Barrier()
    reads = [[Done(assistant(calls=[ToolCallBlock(cid, "read", {"path": "a.py"})]))] for cid in ("r1", "r2")]
    scripts = [*reads, [Done(assistant("not a checkpoint"))], boundary.stream]
    reader = FakeTool("read", result=ToolResult((text(tokens(12_000)),)))
    harness = _Harness(engine, tmp_path, "avibe", scripts, tools=[reader])
    request = harness.request("keep this instruction")
    await boundary.stop(harness, request, asyncio.create_task(harness.agent.handle_message(request)))
    interrupted = harness.provider.requests[-1].messages
    if edit:
        result = next(row for row in await harness.context_rows() if row.kind == "tool_result")
        await harness.agent._transcript.append_payload(SESSION, "context_edit", {
            "version": 1, "target_event_id": result.row_id, "reason": "fit_tool_result", "replacement": {"text": "shortened"},
        })
    harness.new_agent()
    if not edit:
        harness.provider.scripts.append([Done(assistant(CHECKPOINT))])
    harness.provider.scripts.append([Done(assistant("answered"))])
    await _turn(harness, "new input")
    chat = harness.provider.requests[-1].messages
    if edit:
        assert any(isinstance(m, ToolResultMessage) and m.content[0].text == "shortened" for m in chat)
        assert not any(row.kind == "compaction" for row in await harness.context_rows())
    else:
        assert harness.provider.requests[-2].messages == interrupted
        assert chat[0].content[-1].text == "keep this instruction"
        assert chat[1].content[0].text.startswith("<context-checkpoint>")
    assert "new input" in str(chat[-1].content)
    assert _texts(harness, "result") == ["answered"]


@pytest.mark.parametrize("operation", ["return", "fork", "slim", "delete"])
async def test_lifetime_of_unfinished_work(engine, session, tmp_path, operation):
    from storage import restore_points, sqlite_slimming
    from storage.context_return import switch
    from storage.models import agent_sessions
    from storage.sessions_service import RECLAIM_PAUSE, _delete_agent_session_rows
    from tests.test_agent_transcript import _fork
    from tests.test_restore_points import _save

    boundary = Barrier()
    harness = setup_checkpoint(engine, tmp_path, [Done(assistant("not a checkpoint"))], boundary.stream)
    answer = replace(assistant("noted"), content=(ThinkingBlock("thought", "signature" * 100), text("noted")))
    harness.provider.scripts[0] = [Done(answer)]
    request = await interrupt(harness, boundary)
    _owner_settled(engine, request)
    store = harness.agent._transcript
    work = await store.checkpoint_work(session)
    assert work
    if operation == "return":
        with engine.begin() as conn:
            restore_points.set_enabled(conn, True)
        point = _save(engine, session)
        switch(engine, session, point, save_present=False)
        assert await store.checkpoint_work(session) is None
    elif operation == "fork":
        with engine.begin() as conn:
            _fork(conn, "ses_fork", _SCOPES["avibe"], session)
        assert await store.load("ses_fork")
        assert await store.checkpoint_work("ses_fork") is None
        assert await store.checkpoint_work(session) == work
    elif operation == "delete":
        with engine.begin() as conn:
            query = agent_sessions.select().with_only_columns(agent_sessions.c.id).where(agent_sessions.c.id == session)
            _delete_agent_session_rows(conn, query, reclaim_mode=RECLAIM_PAUSE, reclaim_reason=None)
        assert await store.checkpoint_work(session) is None
    else:
        with engine.begin() as conn:
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == session).values(status="archived"))
        sqlite_slimming.run_slim(engine, compact=False)
        with engine.begin() as conn:
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == session).values(status="active"))
        harness.new_agent()
        harness.provider.scripts.extend([[Done(assistant(CHECKPOINT))], [Done(assistant("answered"))]])
        await _turn(harness, "new input")
        assert not any("not a checkpoint" in str(m.content) for m in harness.provider.requests[-2].messages)
        assert _texts(harness, "result") == ["noted", "answered"]


async def test_an_accepted_steer_during_resume_is_in_the_chat_once_not_the_checkpoint(engine, session, tmp_path):
    from tests.test_vibey_resume_ownership import _accepted_steer

    first, second = Barrier(), Barrier()
    harness = setup_checkpoint(engine, tmp_path, [Done(assistant("not a checkpoint"))], first.stream)
    await interrupt(harness, first)
    harness.new_agent()
    harness.provider.scripts.extend([second.stream, [Done(assistant("answered"))]])
    request = harness.request("new input")
    task = asyncio.create_task(harness.agent.handle_message(request))
    try:
        await asyncio.wait_for(second.entered.wait(), 8)
        await _accepted_steer(harness, request, "steer after freeze")
    finally:
        second.release.set()
        await asyncio.wait_for(task, 8)
    resumed, chat = harness.provider.requests[-2:]
    assert "steer after freeze" not in str(resumed.messages)
    assert str(chat.messages).count("steer after freeze") == 1
    assert _texts(harness, "result") == ["noted", "answered"]


async def test_partial_stream_cannot_become_a_saved_step(engine, session, tmp_path):
    boundary = Barrier()

    async def partial(request, cancel):
        yield TextDelta(0, "unfinished")
        await boundary.hold()

    harness = setup_checkpoint(engine, tmp_path, [Done(assistant("not a checkpoint"))], partial)
    await interrupt(harness, boundary)
    saved = Step.decode(await harness.agent._transcript.checkpoint_work(SESSION), SESSION)
    assert not saved.complete and saved.repair
    assert "unfinished" not in str(saved.messages)
    assert _texts(harness, "result") == ["noted"]


async def test_work_lookup_is_one_keyed_query_per_run(engine, session, tmp_path):
    harness = setup_checkpoint(engine, tmp_path)
    queries = []

    def record(_conn, _cursor, sql, params, _ctx, _many):
        if sql.lstrip().upper().startswith("SELECT") and "state_meta" in sql and "checkpoint_work:" in str(params):
            queries.append((sql, params))

    event.listen(engine, "after_cursor_execute", record)
    try:
        await _turn(harness, "small input")
    finally:
        event.remove(engine, "after_cursor_execute", record)
    (query,) = queries
    with engine.connect() as conn:
        plan = " ".join(r[3] for r in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + query[0], query[1]))
    assert "SEARCH state_meta" in plan and "SCAN" not in plan and "TEMP B-TREE" not in plan


async def test_service_shutdown_gateway_failure_keeps_last_complete_step(engine, session, tmp_path, monkeypatch):
    harness = setup_checkpoint(engine, tmp_path, [Done(assistant("", calls=[mind_edit(tmp_path)]))])
    await _turn(harness, tokens(23_700))
    stopping = asyncio.Event()
    seen = []

    async def gateway(request, cancel):
        seen.append(await harness.agent._transcript.checkpoint_work(SESSION))
        harness.controller.shutdown_requested = True
        yield ProviderError("server", "gateway closed", False)

    cut = harness.agent._cut_by_service_stop

    def observe(turn):
        if cut(turn):
            stopping.set()
            return True
        return False

    monkeypatch.setattr(harness.agent, "_cut_by_service_stop", observe)
    harness.provider.scripts.extend([gateway, [ProviderError("server", "gateway closed", False)]])
    request = harness.request(tokens(26_500))
    task = asyncio.create_task(harness.agent.handle_message(request))
    try:
        await asyncio.wait_for(stopping.wait(), 8)
        assert not task.done() and not harness.rows("notify")
        assert seen[0] and await harness.agent._transcript.checkpoint_work(SESSION) == seen[0]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    from storage import message_deliveries

    harness.controller.shutdown_requested = False
    turn_id = request.context.platform_specific["turn_token"]
    with engine.begin() as conn:
        turn = message_deliveries.get_turn(conn, turn_id)
        assert message_deliveries.rotate_restart_generation(
            conn, turn_id, expected_version=int(turn["version"]), streak=1, response_seq=0,
        )
    request.context.platform_specific.update({"vibey_resume": True, "vibey_source_turn_id": turn_id})
    harness.new_agent()
    harness.provider.scripts.clear()
    harness.provider.scripts.extend([[Done(assistant(CHECKPOINT))], [Done(assistant("answered"))]])
    await harness.agent.handle_message(replace(request, message="", user_message=""))
    assert _texts(harness, "result") == ["noted", "answered"]
    assert any(isinstance(m, ToolResultMessage) for m in harness.provider.requests[-2].messages)


async def test_repeated_publication_failure_cannot_wedge_the_next_turn(engine, session, tmp_path):
    bad = CHECKPOINT.replace("tersely", "tersely \ud83d")
    harness = setup_checkpoint(engine, tmp_path, [Done(assistant(bad))])
    await _turn(harness, tokens(23_700))
    await _turn(harness, tokens(26_500))
    assert Step.decode(await harness.agent._transcript.checkpoint_work(SESSION), SESSION).complete
    harness.new_agent()
    harness.provider.scripts.extend([[Done(assistant(CHECKPOINT))], [Done(assistant("answered"))]])
    await _turn(harness, "new input")
    assert _texts(harness, "result") == ["noted", "answered"]
    assert await harness.agent._transcript.checkpoint_work(SESSION) is None
    assert len([row for row in await harness.context_rows() if row.kind == "compaction"]) == 1


async def test_unrestorable_scratch_still_gets_ordinary_overflow_relief(engine, session, tmp_path):
    boundary = Barrier()
    path = tmp_path / "agent_core" / "scratch" / SESSION / "notes.md"
    write = ToolCallBlock("one", "write", {"path": str(path), "content": "note"})
    harness = setup_checkpoint(engine, tmp_path, [Done(assistant("", calls=[write, mind_edit(tmp_path)]))], boundary.stream)
    await interrupt(harness, boundary)
    path.unlink()
    path.mkdir()
    harness.new_agent()
    harness.provider.scripts.extend([[Done(assistant(CHECKPOINT))], [Done(assistant("answered"))]])
    await _turn(harness, tokens(9_000))
    (row,) = [row for row in await harness.context_rows() if row.kind == "compaction"]
    assert row.payload["mode"] == "rolling" and row.payload["checkpoint"]
    assert _texts(harness, "result") == ["noted", "answered"]


async def test_resumed_grow_probe_can_still_roll_after_parent_overflow(engine, session, tmp_path):
    boundary = Barrier()
    length = [Done(assistant("x", stop_reason="length"))]
    harness = setup_checkpoint(engine, tmp_path, length, [Done(assistant("ok1"))])
    harness.controller.hub_limits = {"context_window": 200_000, "max_output_tokens": None}
    await _turn(harness, tokens(80_000))
    await _turn(harness, tokens(90_000))
    assert (await harness.agent._transcript.load_for_run(SESSION)).checkpoint_lengths["action"] == "grow"
    harness.provider.scripts.extend([[Done(assistant("", calls=[mind_edit(tmp_path)]))], boundary.stream])
    request = harness.request("three")
    await boundary.stop(harness, request, asyncio.create_task(harness.agent.handle_message(request)))
    harness.new_agent()
    harness.provider.scripts.extend([length, [ProviderError("overflow", "prompt is too long", False, status=400)],
                                     [Done(assistant(CHECKPOINT))], [Done(assistant("answered"))]])
    await _turn(harness, "four")
    (row,) = [row for row in await harness.context_rows() if row.kind == "compaction"]
    assert row.payload["mode"] == "rolling" and row.payload["checkpoint"]
    assert _texts(harness, "result") == ["noted", "ok1", "answered"]


async def test_transient_lookup_failure_is_not_a_changed_projection(engine, session, tmp_path, monkeypatch):
    boundary = Barrier()
    harness = setup_checkpoint(engine, tmp_path, [Done(assistant("", calls=[mind_edit(tmp_path)]))], boundary.stream)
    await interrupt(harness, boundary)
    harness.new_agent()
    lookup = harness.agent.context_host.user_messages
    failed = False

    def busy_once(ids):
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("busy")
        return lookup(ids)

    monkeypatch.setattr(harness.agent.context_host, "user_messages", busy_once)
    harness.provider.scripts.extend([[Done(assistant(CHECKPOINT))], [Done(assistant("answered"))]])
    await _turn(harness, "new input")
    (row,) = [row for row in await harness.context_rows() if row.kind == "compaction"]
    assert failed and "blue umbrella" in row.payload["mind"]
    assert _texts(harness, "result") == ["noted", "answered"]


class Fault(Exception):
    pass


async def fail_each_statement(engine, action, verify):
    """Raise *after* each executed statement on the real store, before the transaction can commit."""
    for target in range(1, 80):
        seen = 0

        def inject(_conn, _cursor, statement, _params, _ctx, _many):
            nonlocal seen
            seen += 1
            if seen == target:
                raise Fault(statement.split()[0])

        event.listen(engine, "after_cursor_execute", inject)
        try:
            await action()
        except Fault:
            pass
        else:
            assert seen and seen < target
            return seen
        finally:
            event.remove(engine, "after_cursor_execute", inject)
        await verify()
    pytest.fail("unbounded transaction")


async def test_step_and_publication_rollback_at_every_statement(engine, session, tmp_path):
    from storage.models import session_digests

    boundary = Barrier()
    harness = setup_checkpoint(engine, tmp_path, [Done(assistant("", calls=[mind_edit(tmp_path)]))], boundary.stream)
    await interrupt(harness, boundary)
    store = harness.agent._transcript
    raw = await store.checkpoint_work(SESSION)
    assert raw
    replacement = replace(Step.decode(raw, SESSION), closed=True).encode()

    async def preceding_step():
        assert await store.checkpoint_work(SESSION) == raw

    assert await fail_each_statement(engine, lambda: store.save_checkpoint_work(SESSION, replacement), preceding_step)
    assert await store.checkpoint_work(SESSION) == replacement
    await store.save_checkpoint_work(SESSION, raw)
    harness.new_agent()
    harness.provider.scripts.extend([[Done(assistant(CHECKPOINT))], [Done(assistant("answered"))]])
    commit = harness.agent.store.append_payloads
    checked = []

    async def publish(sid, entries):
        if not any(kind == "compaction" for kind, _ in entries):
            return await commit(sid, entries)
        ready = await store.checkpoint_work(sid)
        assert Step.decode(ready, sid).complete
        committed = []

        async def attempt():
            committed.extend(await commit(sid, entries))

        async def unpublished():
            assert await store.checkpoint_work(sid) == ready
            assert not any(row.kind == "compaction" for row in await harness.context_rows())
            with engine.connect() as conn:
                assert not conn.execute(session_digests.select().where(session_digests.c.session_id == sid)).first()

        checked.append(await fail_each_statement(engine, attempt, unpublished))
        return committed

    harness.agent.store.append_payloads = publish
    await _turn(harness, "later input")
    assert checked and checked[0] >= 3
    assert await store.checkpoint_work(SESSION) is None
    assert _texts(harness, "result") == ["noted", "answered"]
    assert len([row for row in await harness.context_rows() if row.kind == "compaction"]) == 1
