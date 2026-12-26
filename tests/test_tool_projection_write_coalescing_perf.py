"""Write-coalescing and invariant tests for canonical Vibey tool-activity projection.

Contracts protected:
1. Tool display facts (``started_at``, ``ended_at``, ``duration_ms``) fold atomically
   into ``append_tool_result``'s existing FULL transaction (1 dirty commit per
   non-hosted tool call instead of 3; 0 write transactions on ``ToolStarted`` and
   non-hosted ``ToolFinished`` when within the 60s activity-rank window).
2. ``ToolStarted`` publishes a live ``running`` SSE overlay in memory without
   writing SQLite, and never downgrades already settled/terminal steps.
3. Parallel tool calls in a single response group preserve all sibling facts.
4. Settlement races do not overwrite already committed display facts.
5. Cancelled tools before ``append_tool_result`` still project ``interrupted``
   once their Turn becomes terminal.
6. Direct ``_on_event(run, ToolFinished(...))`` callers with
   ``display_facts_committed=False`` fall back cleanly in a single write commit
   for both non-hosted and hosted calls.
7. Read-only projection/mirror paths still rank stale sessions (>60s) once and
   skip write transactions for recently active or archived sessions.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import Mock

import pytest
from sqlalchemy import event, select

from core.agent_core.agent.events import ToolFinished, ToolStarted
from core.agent_core.ai.provider import Done
from core.agent_core.messages import (
    HostedCost,
    HostedRecord,
    HostedResult,
    HostedSource,
    Origin,
    ProxyExecution,
    ToolCallBlock,
    ToolResultMessage,
    UserMessage,
    text,
)
from core.agent_core.tools.base import ToolResult, ToolSpec
from modules.im.formatters.avibe_formatter import AvibeFormatter
from storage import message_deliveries, messages_service, tool_activity_service
from storage.agent_transcript import SQLiteTranscriptStore
from storage.models import agent_sessions, messages
from storage.workbench_sessions_service import (
    AGENT_ACTIVITY_RANK_INTERVAL_SECONDS,
    needs_session_agent_activity_touch,
)
from tests.agent_core.fakes import FakeTool, assistant
from tests.test_vibey_agent import (  # noqa: F401 -- shared isolated real-store/Delivery harness
    SESSION,
    _Harness,
    _turn,
    engine,
    published,
    session,
)


def _mark(**fields: Any) -> dict[str, Any]:
    return {
        "tool_projection": {
            "version": 1,
            "backend": "vibey",
            "platform": "avibe",
            "cwd": "/work",
            "language": "en",
            **fields,
        }
    }


def _fresh_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stale_iso() -> str:
    return (
        datetime.now(timezone.utc) - timedelta(seconds=AGENT_ACTIVITY_RANK_INTERVAL_SECONDS + 120)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")


class _WriteCounter:
    """Count SQLite commits, dirty commits, and targeted write statements on an Engine."""

    def __init__(self, eng) -> None:
        self._engine = eng
        self.commits = 0
        self.dirty_commits = 0
        self.update_messages_metadata = 0
        self.update_agent_sessions = 0
        self.insert_agent_events = 0
        self._changes_at_begin: dict[int, int] = {}

    def __enter__(self) -> "_WriteCounter":
        event.listen(self._engine, "begin", self._on_begin)
        event.listen(self._engine, "commit", self._on_commit)
        event.listen(self._engine, "before_cursor_execute", self._on_exec)
        return self

    def __exit__(self, *_exc: Any) -> None:
        event.remove(self._engine, "begin", self._on_begin)
        event.remove(self._engine, "commit", self._on_commit)
        event.remove(self._engine, "before_cursor_execute", self._on_exec)

    def _on_begin(self, conn) -> None:
        self._changes_at_begin[id(conn)] = conn.connection.driver_connection.total_changes

    def _on_commit(self, conn) -> None:
        self.commits += 1
        before = self._changes_at_begin.pop(id(conn), None)
        after = conn.connection.driver_connection.total_changes
        if before is None or after > before:
            self.dirty_commits += 1

    def _on_exec(self, _conn, _cursor, statement: str, _parameters, _context, _many) -> None:
        normalized = " ".join(statement.lstrip().split()).upper()
        if normalized.startswith("UPDATE MESSAGES") and "METADATA_JSON" in normalized:
            self.update_messages_metadata += 1
        elif normalized.startswith("UPDATE AGENT_SESSIONS"):
            self.update_agent_sessions += 1
        elif normalized.startswith("INSERT INTO AGENT_EVENTS"):
            self.insert_agent_events += 1


class _GatedConcurrentTool:
    """Tool that pauses until released, supporting concurrent group testing."""

    def __init__(self, name: str, *, concurrent: bool = False) -> None:
        self.spec = ToolSpec(name, "gated test tool", {"type": "object", "properties": {"id": {"type": "string"}}})
        self.concurrent = concurrent
        self.started_calls: list[str] = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def execute(self, arguments: dict[str, Any], ctx: Any) -> ToolResult:
        self.started_calls.append(ctx.tool_call_id)
        self.entered.set()
        await self.release.wait()
        return ToolResult((text(f"ok:{ctx.tool_call_id}"),), details={})


async def _init_store(eng) -> SQLiteTranscriptStore:
    store = SQLiteTranscriptStore(eng)
    with eng.begin() as conn:
        scope = conn.execute(select(agent_sessions.c.scope_id).where(agent_sessions.c.id == SESSION)).scalar()
        row = messages_service.append(
            conn,
            session_id=SESSION,
            scope_id=scope,
            platform="avibe",
            author="user",
            message_type="user",
            text="go",
        )
    await store.consume_input(SESSION, row["id"], UserMessage((text("go"),)))
    return store


@pytest.fixture()
def shared_engine(engine, monkeypatch):
    """Route ``core.message_mirror`` through the test's instrumented ``engine`` so
    ``_WriteCounter(engine)`` observes every SQLite statement across both
    ``SQLiteTranscriptStore`` and ``core.message_mirror``."""
    monkeypatch.setattr("core.message_mirror.get_cached_sqlite_engine", lambda *_a, **_kw: engine)
    return engine


@pytest.mark.usefixtures("historical_parent_graph")
@pytest.mark.usefixtures("precut_registry")
async def test_tool_calls_coalesce_display_facts_and_emit_zero_write_running_sse(
    shared_engine, session, tmp_path, published, monkeypatch
):
    """A slow tool emits live ``running`` SSE with 0 SQLite writes on ToolStarted,
    then commits tool_result + display facts in a single FULL transaction."""
    engine = shared_engine
    monkeypatch.setattr("storage.compatibility.VERIFIED_COMPACT_WRITER_EPOCH", 3)
    monkeypatch.setattr("core.message_mirror._activity_streaming_enabled", lambda: True)
    with engine.begin() as conn:
        fresh = _fresh_iso()
        conn.execute(
            agent_sessions.update()
            .where(agent_sessions.c.id == SESSION)
            .values(last_active_at=fresh, updated_at=fresh)
        )

    tool = _GatedConcurrentTool("slow_echo", concurrent=False)
    call = ToolCallBlock("call_slow", "slow_echo", {"id": "1"})
    harness = _Harness(
        engine,
        tmp_path,
        "avibe",
        [[Done(assistant("", calls=(call,)))], [Done(assistant("all done"))]],
        tools=[tool],
    )
    harness.controller.im_client.formatter = AvibeFormatter()

    running_seen = asyncio.Event()
    orig_on_event = harness.agent._on_event
    tool_started_counter = _WriteCounter(engine)

    async def observe_event(run, ev):
        if isinstance(ev, ToolStarted) and ev.tool_call_id == "call_slow":
            with tool_started_counter:
                await orig_on_event(run, ev)
            running_seen.set()
            return
        await orig_on_event(run, ev)

    monkeypatch.setattr(harness.agent, "_on_event", observe_event)

    request = harness.request("run slow")
    turn_task = asyncio.create_task(harness.agent.handle_message(request))
    try:
        await asyncio.wait_for(tool.entered.wait(), timeout=5)
        await asyncio.wait_for(running_seen.wait(), timeout=5)

        # ToolStarted itself MUST open 0 write transactions and perform 0 SQLite commits.
        assert tool_started_counter.commits == 0
        assert tool_started_counter.dirty_commits == 0
        assert tool_started_counter.update_messages_metadata == 0

        # While the tool is still executing, ToolStarted MUST have published a live
        # ``running`` SSE event without writing started_at to SQLite.
        live_before_finish = [
            payload for topic, payload in published if topic == "message.new" and payload.get("type") == "tool_call"
        ]
        assert live_before_finish, "expected live tool_call SSE events during ToolStarted"
        latest_live = live_before_finish[-1]
        assert latest_live["content"]["activity"]["status"] == "running"
        assert latest_live["content"]["activity"]["started_at"] is not None
        assert latest_live["updated_at"] == latest_live["content"]["activity"]["started_at"]

        with engine.connect() as conn:
            resp = conn.execute(
                select(messages).where(messages.c.session_id == SESSION, messages.c.type == "assistant")
            ).mappings().one()
            cap = json.loads(resp["metadata_json"])["tool_projection"]
            assert "calls" not in cap, f"ToolStarted must not write display facts to SQLite: {cap}"

        # Now measure the completion phase (tool finishes -> append_tool_result -> ToolFinished -> final reply).
        with _WriteCounter(engine) as counter:
            tool.release.set()
            await asyncio.wait_for(turn_task, timeout=5)

        # Exactly 1 metadata_json update for tool display facts (folded into append_tool_result)
        # + 1 for finalizing the final result message row = 2 total (NOT 3!).
        # Only 1 agent_sessions touch (riding the final result message's persist_agent_message);
        # 0 touches from tool projection or ToolFinished.
        assert counter.update_messages_metadata == 2
        assert counter.update_agent_sessions == 1
    finally:
        tool.release.set()
        if not turn_task.done():
            await turn_task

    with engine.connect() as conn:
        [step] = tool_activity_service.response_steps(conn, session_id=SESSION, response_ids=(resp["id"],))
        assert step["status"] == "completed"
        assert step["started_at"] == latest_live["content"]["activity"]["started_at"]
        assert step["ended_at"] is not None
        assert step["duration_ms"] is not None and step["duration_ms"] >= 0

    live_all = [
        payload for topic, payload in published if topic == "message.new" and payload.get("type") == "tool_call"
    ]
    assert live_all[-1]["content"]["activity"]["status"] == "completed"
    assert live_all[-1]["content"]["activity"]["started_at"] == step["started_at"]
    assert live_all[-1]["content"]["activity"]["ended_at"] == step["ended_at"]
    assert live_all[-1]["content"]["activity"]["duration_ms"] == step["duration_ms"]


@pytest.mark.usefixtures("historical_parent_graph")
@pytest.mark.usefixtures("precut_registry")
async def test_multi_tool_turn_scales_at_one_dirty_commit_per_tool_call(
    shared_engine, session, tmp_path, published, monkeypatch
):
    """Per-tool write amplification stays at 1 dirty commit per tool call across a 10-tool turn."""
    engine = shared_engine
    monkeypatch.setattr("storage.compatibility.VERIFIED_COMPACT_WRITER_EPOCH", 3)
    monkeypatch.setattr("core.message_mirror._activity_streaming_enabled", lambda: True)
    with engine.begin() as conn:
        fresh = _fresh_iso()
        conn.execute(
            agent_sessions.update()
            .where(agent_sessions.c.id == SESSION)
            .values(last_active_at=fresh, updated_at=fresh)
        )

    num_tools = 10
    calls = tuple(ToolCallBlock(f"c_{i}", "echo", {"n": i}) for i in range(num_tools))
    harness = _Harness(
        engine,
        tmp_path,
        "avibe",
        [[Done(assistant("", calls=calls))], [Done(assistant("done"))]],
        tools=[FakeTool("echo")],
    )
    harness.controller.im_client.formatter = AvibeFormatter()

    request = harness.request("batch of 10")
    with _WriteCounter(engine) as counter:
        await harness.agent.handle_message(request)

    # 10 tool calls in 1 response:
    # - 1 consume_input + 1 tool response + 10 tool_result (with folded metadata_json)
    #   + 1 final response + 1 final display mirror + 1 seen sign (once a message) + Turn lifecycle <= 18 dirty commits.
    # Pre-fix would execute 20 extra standalone publish_tool_projection commits + 40 session touches!
    assert counter.update_messages_metadata == num_tools + 1  # 10 folded tool updates + 1 final result row
    assert counter.dirty_commits <= num_tools + 8
    assert counter.commits <= num_tools + 11
    assert counter.update_agent_sessions == 1  # only the final result message; 0 across all 10 tools!


async def test_live_facts_overlay_never_downgrades_settled_or_interrupted_steps(
    shared_engine, session, tmp_path, published, monkeypatch
):
    """A delayed ToolStarted arriving after completion/failure/interruption must never
    downgrade the step back to ``running`` or open a write transaction."""
    engine = shared_engine
    monkeypatch.setattr("core.message_mirror._activity_streaming_enabled", lambda: True)
    with engine.begin() as conn:
        fresh = _fresh_iso()
        conn.execute(
            agent_sessions.update()
            .where(agent_sessions.c.id == SESSION)
            .values(last_active_at=fresh, updated_at=fresh)
        )

    harness = _Harness(engine, tmp_path, "avibe", [])
    request = harness.request("race")
    harness.controller._native_start(request.context)
    turn_id = _turn(request.context)

    store = SQLiteTranscriptStore(engine)
    await store.consume_input(SESSION, request.context.platform_specific["delivery_id"], UserMessage((text("race"),)))
    calls = (
        ToolCallBlock("c_ok", "echo", {}),
        ToolCallBlock("c_err", "echo", {}),
        ToolCallBlock("c_int", "echo", {}),
    )
    response = await store.append_response(
        SESSION, assistant("", calls=calls), final=False, metadata=_mark(), turn_id=turn_id,
    )
    await store.append_tool_result_with_display_facts(
        SESSION,
        ToolResultMessage("c_ok", "echo", (text("ok"),), is_error=False),
        details={},
        response_id=response.row_id,
        display_facts={
            "started_at": "2026-12-16T01:00:00+00:00",
            "ended_at": "2026-12-16T01:00:01+00:00",
            "duration_ms": 1000,
        },
        turn_id=turn_id,
    )
    await store.append_tool_result_with_display_facts(
        SESSION,
        ToolResultMessage("c_err", "echo", (text("boom"),), is_error=True),
        details={},
        response_id=response.row_id,
        display_facts={
            "started_at": "2026-12-16T01:00:02+00:00",
            "ended_at": "2026-12-16T01:00:03+00:00",
            "duration_ms": 1000,
        },
        turn_id=turn_id,
    )
    with engine.begin() as conn:
        message_deliveries.terminalize_turn(conn, turn_id, outcome="canceled", settled_by="test", evidence_kind="test")

    published.clear()
    with _WriteCounter(engine) as counter:
        for cid in ("c_ok", "c_err", "c_int"):
            await harness.controller.message_dispatcher.publish_tool_projection(
                request.context,
                response.row_id,
                call_id=cid,
                live_facts={"started_at": "2026-12-16T09:99:99+00:00"},
                unhosted_only=True,
            )

    assert counter.commits == 0
    assert counter.dirty_commits == 0
    by_id = {
        payload["id"]: payload
        for topic, payload in published
        if topic == "message.new" and payload.get("type") == "tool_call"
    }
    assert by_id[f"tool:{response.row_id}:c_ok"]["content"]["activity"]["status"] == "completed"
    assert by_id[f"tool:{response.row_id}:c_ok"]["content"]["activity"]["started_at"] == "2026-12-16T01:00:00+00:00"
    assert by_id[f"tool:{response.row_id}:c_err"]["content"]["activity"]["status"] == "failed"
    assert by_id[f"tool:{response.row_id}:c_err"]["content"]["activity"]["started_at"] == "2026-12-16T01:00:02+00:00"
    assert by_id[f"tool:{response.row_id}:c_int"]["content"]["activity"]["status"] == "interrupted"
    assert by_id[f"tool:{response.row_id}:c_int"]["content"]["activity"]["started_at"] is None


@pytest.mark.usefixtures("historical_parent_graph")
@pytest.mark.usefixtures("precut_registry")
async def test_parallel_tool_calls_preserve_all_sibling_display_facts(
    shared_engine, session, tmp_path, published, monkeypatch
):
    """Concurrent calls in one response group each stamp their own display facts without clobbering siblings."""
    engine = shared_engine
    monkeypatch.setattr("storage.compatibility.VERIFIED_COMPACT_WRITER_EPOCH", 3)
    monkeypatch.setattr("core.message_mirror._activity_streaming_enabled", lambda: True)
    with engine.begin() as conn:
        fresh = _fresh_iso()
        conn.execute(
            agent_sessions.update()
            .where(agent_sessions.c.id == SESSION)
            .values(last_active_at=fresh, updated_at=fresh)
        )

    tool = _GatedConcurrentTool("par_echo", concurrent=True)
    calls = (
        ToolCallBlock("par_1", "par_echo", {"id": "1"}),
        ToolCallBlock("par_2", "par_echo", {"id": "2"}),
        ToolCallBlock("par_3", "par_echo", {"id": "3"}),
    )
    harness = _Harness(
        engine,
        tmp_path,
        "avibe",
        [[Done(assistant("", calls=calls))], [Done(assistant("done"))]],
        tools=[tool],
    )
    harness.controller.im_client.formatter = AvibeFormatter()

    async def release_when_all_started():
        for _ in range(200):
            if len(tool.started_calls) == 3:
                break
            await asyncio.sleep(0.01)
        tool.release.set()

    releaser = asyncio.create_task(release_when_all_started())
    try:
        with _WriteCounter(engine) as counter:
            await harness.agent.handle_message(harness.request("parallel"))
    finally:
        tool.release.set()
        await releaser

    assert sorted(tool.started_calls) == ["par_1", "par_2", "par_3"]
    assert counter.update_messages_metadata == 4  # 3 folded tool calls + 1 final message
    assert counter.update_agent_sessions == 1  # only the final result message; 0 across all 3 tools!
    with engine.connect() as conn:
        resp = conn.execute(
            select(messages).where(messages.c.session_id == SESSION, messages.c.type == "assistant")
        ).mappings().one()
        cap_calls = json.loads(resp["metadata_json"])["tool_projection"]["calls"]
        assert set(cap_calls.keys()) == {"par_1", "par_2", "par_3"}
        steps = tool_activity_service.response_steps(conn, session_id=SESSION, response_ids=(resp["id"],))
        assert [s["call_id"] for s in steps] == ["par_1", "par_2", "par_3"]
        for s in steps:
            assert s["status"] == "completed"
            assert s["started_at"] is not None
            assert s["ended_at"] is not None
            assert s["duration_ms"] is not None and s["duration_ms"] >= 0


async def test_settlement_race_preserves_existing_display_facts(engine, session):
    """A racing second ``append_tool_result_with_display_facts`` for an already settled call
    returns the first entry and never overwrites committed display facts."""
    store = await _init_store(engine)
    call = ToolCallBlock("race_call", "echo", {})
    response = await store.append_response(SESSION, assistant("", calls=(call,)), final=False, metadata=_mark())

    first_facts = {
        "started_at": "2026-12-01T00:00:00+00:00",
        "ended_at": "2026-12-01T00:00:01+00:00",
        "duration_ms": 1000,
    }
    first = await store.append_tool_result_with_display_facts(
        SESSION,
        ToolResultMessage("race_call", "echo", (text("winner"),)),
        details={},
        response_id=response.row_id,
        display_facts=first_facts,
    )

    second = await store.append_tool_result_with_display_facts(
        SESSION,
        ToolResultMessage("race_call", "echo", (text("loser"),)),
        details={},
        response_id=response.row_id,
        display_facts={
            "started_at": "2026-12-16T12:00:00+00:00",
            "ended_at": "2026-12-16T12:00:05+00:00",
            "duration_ms": 5000,
        },
    )

    assert second.row_id == first.row_id
    with engine.connect() as conn:
        [step] = tool_activity_service.response_steps(conn, session_id=SESSION, response_ids=(response.row_id,))
        assert step["started_at"] == first_facts["started_at"]
        assert step["ended_at"] == first_facts["ended_at"]
        assert step["duration_ms"] == 1000


async def test_direct_tool_finished_fallback_coalesces_writes_for_non_hosted_and_hosted(
    shared_engine, session, tmp_path, published, monkeypatch
):
    """Direct ``_on_event(run, ToolFinished(..., display_facts_committed=False))`` callers
    still persist display facts and publish, using a single write commit per call."""
    from modules.agents.vibey.agent import _Run

    engine = shared_engine

    monkeypatch.setattr("storage.compatibility.VERIFIED_COMPACT_WRITER_EPOCH", 3)
    monkeypatch.setattr("core.message_mirror._activity_streaming_enabled", lambda: True)
    with engine.begin() as conn:
        fresh = _fresh_iso()
        conn.execute(
            agent_sessions.update()
            .where(agent_sessions.c.id == SESSION)
            .values(last_active_at=fresh, updated_at=fresh)
        )

    harness = _Harness(engine, tmp_path, "avibe", [[Done(assistant("hello"))]])
    harness.controller.im_client.formatter = AvibeFormatter()
    await harness.agent.handle_message(harness.request("seed"))

    # 1. Non-hosted direct ToolFinished fallback (with prior ToolStarted -> preserves started_at!)
    non_hosted_call = ToolCallBlock("direct_nh", "echo", {"x": 1})
    nh_resp = await harness.agent.store._store.append_response(
        SESSION, assistant("", calls=(non_hosted_call,)), final=False, metadata=_mark(),
    )
    nh_entry = await harness.agent.store.append_tool_result(
        SESSION, ToolResultMessage("direct_nh", "echo", (text("ok"),)), details={},
    )
    run = _Run(request=harness.request("direct"), session_id=SESSION, turn_id="t1", instance="test")
    run.tool_calls[non_hosted_call.id] = non_hosted_call
    run.tool_responses[non_hosted_call.id] = nh_resp.row_id

    started_nh = "2026-12-16T03:00:00+00:00"
    await harness.agent._on_event(
        run, ToolStarted("t1", 0, non_hosted_call.id, "echo", '{"x": 1}', started_at=started_nh),
    )
    published.clear()
    with _WriteCounter(engine) as nh_counter:
        await harness.agent._on_event(run, ToolFinished("t1", 1, non_hosted_call.id, nh_entry.row_id, False))

    assert nh_counter.commits == 1
    assert nh_counter.update_messages_metadata == 1
    with engine.connect() as conn:
        [step] = tool_activity_service.response_steps(conn, session_id=SESSION, response_ids=(nh_resp.row_id,))
        assert step["status"] == "completed"
        assert step["started_at"] == started_nh
        assert step["ended_at"] is not None
        assert step["duration_ms"] is not None and step["duration_ms"] >= 0
    live_nh = [p for t, p in published if t == "message.new" and p.get("id") == step["id"]]
    assert live_nh and live_nh[-1]["content"]["activity"]["status"] == "completed"
    assert live_nh[-1]["content"]["activity"]["started_at"] == started_nh

    # 2. Hosted direct ToolFinished fallback with HostedResult (merges started_at + ended_at + source_names/states into 1 commit)
    hosted_call = ToolCallBlock("direct_h", "x_search", {"query": "avibe"})
    h_resp = await harness.agent.store._store.append_response(
        SESSION, assistant("", calls=(hosted_call,)), final=False, metadata=_mark(),
    )
    h_result = ToolResultMessage(
        tool_call_id="direct_h",
        tool_name="x_search",
        content=(text("1 post"),),
        hosted=HostedResult(
            record=HostedRecord(status="completed", sources=(HostedSource(url="https://x.com/a/1"),)),
            execution=ProxyExecution(
                executor_origin=Origin(provider="xai", api="openai_responses", model="grok-4.6"),
                executor_source_id="src_grok0001",
                executor_billing="metered",
                cost=HostedCost(basis="reported", usd=0.05),
            ),
        ),
    )
    h_entry = await harness.agent.store.append_tool_result(SESSION, h_result, details={})
    run.tool_calls[hosted_call.id] = hosted_call
    run.tool_responses[hosted_call.id] = h_resp.row_id

    started_h = "2026-12-16T03:01:00+00:00"
    await harness.agent._on_event(
        run, ToolStarted("t1", 2, hosted_call.id, "x_search", '{"query": "avibe"}', started_at=started_h),
    )
    with _WriteCounter(engine) as h_counter:
        await harness.agent._on_event(run, ToolFinished("t1", 3, hosted_call.id, h_entry.row_id, False))

    assert h_counter.commits == 1
    assert h_counter.update_messages_metadata == 1
    with engine.connect() as conn:
        [h_step] = tool_activity_service.response_steps(conn, session_id=SESSION, response_ids=(h_resp.row_id,))
        assert h_step["status"] == "completed"
        assert h_step["started_at"] == started_h
        assert h_step["ended_at"] is not None
        assert h_step["duration_ms"] is not None and h_step["duration_ms"] >= 0

    # 3. Hosted-named call without HostedResult (early exit in _emit_proxy_hosted still persists fallback facts)
    hosted_err_call = ToolCallBlock("direct_herr", "x_search", {"query": "fail"})
    herr_resp = await harness.agent.store._store.append_response(
        SESSION, assistant("", calls=(hosted_err_call,)), final=False, metadata=_mark(),
    )
    herr_entry = await harness.agent.store.append_tool_result(
        SESSION, ToolResultMessage("direct_herr", "x_search", (text("unavailable"),), is_error=True), details={},
    )
    run.tool_calls[hosted_err_call.id] = hosted_err_call
    run.tool_responses[hosted_err_call.id] = herr_resp.row_id

    with _WriteCounter(engine) as herr_counter:
        await harness.agent._on_event(run, ToolFinished("t1", 3, hosted_err_call.id, herr_entry.row_id, True))

    assert herr_counter.commits == 1
    assert herr_counter.update_messages_metadata == 1
    with engine.connect() as conn:
        [herr_step] = tool_activity_service.response_steps(conn, session_id=SESSION, response_ids=(herr_resp.row_id,))
        assert herr_step["status"] == "failed"
        assert herr_step["ended_at"] is not None


@pytest.mark.parametrize(
    ("platform", "show_activity", "suppressed", "streaming"),
    [("avibe", True, False, True), ("avibe", False, False, False),
     ("avibe", True, True, False), ("telegram", True, False, False)],
)
async def test_read_only_projection_ranks_stale_session_once_and_skips_fresh_or_archived(
    shared_engine, session, tmp_path, published, monkeypatch, platform, show_activity, suppressed, streaming,
):
    """Only project for live subscribers or to establish whether a stale session has a visible step."""
    engine = shared_engine
    monkeypatch.setattr("core.message_mirror._activity_streaming_enabled", lambda: show_activity)
    store = await _init_store(engine)
    text_only = await store.append_response(SESSION, assistant("no tools"), final=False, metadata=_mark())
    response = await store.append_response(
        SESSION, assistant("", calls=(ToolCallBlock("c1", "echo", {}),)), final=False, metadata=_mark(),
    )
    harness = _Harness(engine, tmp_path, platform, [])
    request = harness.request("rank check")
    request.context.platform_specific["suppress_delivery"] = suppressed
    project = Mock(wraps=tool_activity_service.response_steps)
    monkeypatch.setattr(tool_activity_service, "response_steps", project)

    # Stale active session -> needs touch -> 1 commit + session.activity event
    stale = _stale_iso()
    with engine.begin() as conn:
        conn.execute(
            agent_sessions.update()
            .where(agent_sessions.c.id == SESSION)
            .values(status="active", last_active_at=stale, updated_at=stale)
        )
        assert needs_session_agent_activity_touch(conn, SESSION) is True
        scope_id = conn.execute(select(agent_sessions.c.scope_id).where(agent_sessions.c.id == SESSION)).scalar_one()

    published.clear()
    with _WriteCounter(engine) as empty_counter:
        for row_id, call_id in [("missing", None), (text_only.row_id, None), (response.row_id, "other")]:
            await harness.controller.message_dispatcher.publish_tool_projection(request.context, row_id, call_id=call_id)
    assert empty_counter.commits == 0
    assert published == []

    with _WriteCounter(engine) as stale_counter:
        await harness.controller.message_dispatcher.publish_tool_projection(
            request.context, response.row_id, call_id="c1",
        )
    assert stale_counter.commits == 1
    assert stale_counter.dirty_commits == 1
    assert stale_counter.update_agent_sessions == 1
    rank_event = {"session_id": SESSION, "scope_id": scope_id, "event": "agent_activity"}
    assert [p for t, p in published if t == "session.activity"] == ([rank_event] if platform == "avibe" else [])
    assert [p["type"] for t, p in published if t == "message.new"] == (["tool_call"] if streaming else [])

    # Immediately after (within 60s) -> needs touch is False -> 0 commits
    with engine.connect() as conn:
        assert needs_session_agent_activity_touch(conn, SESSION) is False

    project.reset_mock()
    published.clear()
    with _WriteCounter(engine) as fresh_counter:
        await harness.controller.message_dispatcher.publish_tool_projection(
            request.context, response.row_id, call_id="c1",
        )
    assert fresh_counter.commits == 0
    assert fresh_counter.dirty_commits == 0
    assert fresh_counter.update_agent_sessions == 0
    assert project.call_count == int(streaming)
    assert [topic for topic, _ in published] == (["message.new"] if streaming else [])

    # Archived stale session -> never touched -> 0 commits
    with engine.begin() as conn:
        conn.execute(
            agent_sessions.update()
            .where(agent_sessions.c.id == SESSION)
            .values(status="archived", last_active_at=stale, updated_at=stale)
        )
        assert needs_session_agent_activity_touch(conn, SESSION) is False

    project.reset_mock()
    published.clear()
    with _WriteCounter(engine) as archived_counter:
        await harness.controller.message_dispatcher.publish_tool_projection(
            request.context, response.row_id, call_id="c1",
        )
    assert archived_counter.commits == 0
    assert archived_counter.update_agent_sessions == 0
    assert project.call_count == int(streaming)
    assert [topic for topic, _ in published] == (["message.new"] if streaming else [])


async def test_cancelled_tool_before_commit_projects_interrupted_on_terminal_turn(
    shared_engine, session, tmp_path, published, monkeypatch
):
    """A tool that emitted ToolStarted (live running SSE, 0 DB writes) and was cancelled
    before ``append_tool_result`` still projects ``interrupted`` once its Turn terminates."""
    engine = shared_engine
    monkeypatch.setattr("core.message_mirror._activity_streaming_enabled", lambda: True)
    with engine.begin() as conn:
        fresh = _fresh_iso()
        conn.execute(
            agent_sessions.update()
            .where(agent_sessions.c.id == SESSION)
            .values(last_active_at=fresh, updated_at=fresh)
        )

    harness = _Harness(engine, tmp_path, "avibe", [])
    request = harness.request("cancel mid-tool")
    harness.controller._native_start(request.context)
    turn_id = _turn(request.context)

    store = SQLiteTranscriptStore(engine)
    await store.consume_input(
        SESSION, request.context.platform_specific["delivery_id"], UserMessage((text("cancel mid-tool"),)),
    )
    response = await store.append_response(
        SESSION,
        assistant("", calls=(ToolCallBlock("c_cancel", "echo", {}),)),
        final=False,
        metadata=_mark(),
        turn_id=turn_id,
    )

    published.clear()
    with _WriteCounter(engine) as start_counter:
        await harness.controller.message_dispatcher.publish_tool_projection(
            request.context,
            response.row_id,
            call_id="c_cancel",
            live_facts={"started_at": "2026-12-16T02:00:00+00:00"},
            unhosted_only=True,
        )
    assert start_counter.commits == 0
    live = [p for t, p in published if t == "message.new" and p.get("type") == "tool_call"]
    assert live and live[-1]["content"]["activity"]["status"] == "running"

    # Turn terminates before append_tool_result ever runs.
    with engine.begin() as conn:
        message_deliveries.terminalize_turn(conn, turn_id, outcome="canceled", settled_by="test", evidence_kind="test")

    with engine.connect() as conn:
        [step] = tool_activity_service.response_steps(conn, session_id=SESSION, response_ids=(response.row_id,))
        assert step["status"] == "interrupted"
        assert step["started_at"] is None
        assert step["ended_at"] is None


async def test_publish_tool_projection_facts_reserves_write_lock_before_read_and_survives_concurrent_writer(
    shared_engine, session, tmp_path, published, monkeypatch
):
    """``publish_tool_projection(facts=...)`` acquires SQLite's write lock up front
    (``BEGIN IMMEDIATE``) before ``record_display_facts`` reads ``messages.metadata_json``,
    so concurrent ``append_tool_result_with_display_facts`` writes serialize cleanly via
    ``busy_timeout`` without ``SQLITE_BUSY_SNAPSHOT`` or clobbered sibling facts."""
    engine = shared_engine
    monkeypatch.setattr("core.message_mirror._activity_streaming_enabled", lambda: True)
    store = await _init_store(engine)
    calls = (
        ToolCallBlock("hosted_call", "x_search", {"query": "q"}),
        ToolCallBlock("sibling_call", "echo", {"v": 1}),
    )
    response = await store.append_response(
        SESSION, assistant("", calls=calls), final=False, metadata=_mark(),
    )
    harness = _Harness(engine, tmp_path, "avibe", [])
    request = harness.request("concurrent metadata writes")

    # 1. Verify BEGIN IMMEDIATE runs BEFORE record_display_facts's SELECT metadata_json.
    statements: list[str] = []

    def capture(_conn, _cursor, statement: str, _parameters, _context, _many) -> None:
        statements.append(" ".join(statement.lstrip().split()).upper())

    event.listen(engine, "before_cursor_execute", capture)
    try:
        await harness.controller.message_dispatcher.publish_tool_projection(
            request.context,
            response.row_id,
            call_id="hosted_call",
            facts={"source_names": {"src_1": "Grok"}},
            publish=False,
        )
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    begin_imm_idx = next((i for i, s in enumerate(statements) if s == "BEGIN IMMEDIATE"), None)
    select_meta_idx = next(
        (i for i, s in enumerate(statements) if s.startswith("SELECT MESSAGES.METADATA_JSON")), None
    )
    assert begin_imm_idx is not None, f"expected BEGIN IMMEDIATE before metadata read, got: {statements}"
    assert select_meta_idx is not None and begin_imm_idx < select_meta_idx, statements

    # 2. Exercise concurrent producer-side append_tool_result_with_display_facts alongside
    #    publish_tool_projection(facts=...) on the same response row across multiple iterations.
    await asyncio.gather(
        store.append_tool_result_with_display_facts(
            SESSION,
            ToolResultMessage("sibling_call", "echo", (text("ok"),)),
            details={},
            response_id=response.row_id,
            display_facts={
                "started_at": "2026-12-16T04:00:00+00:00",
                "ended_at": "2026-12-16T04:00:01+00:00",
                "duration_ms": 1000,
            },
        ),
        harness.controller.message_dispatcher.publish_tool_projection(
            request.context,
            response.row_id,
            call_id="hosted_call",
            facts={"source_names": {"src_1": "Grok"}, "source_states": {"src_1": {"enabled": True}}},
            publish=False,
        ),
    )

    with engine.connect() as conn:
        raw_meta = conn.execute(select(messages.c.metadata_json).where(messages.c.id == response.row_id)).scalar()
        cap_calls = json.loads(raw_meta)["tool_projection"]["calls"]
        assert cap_calls["sibling_call"]["started_at"] == "2026-12-16T04:00:00+00:00"
        assert cap_calls["sibling_call"]["duration_ms"] == 1000
        assert cap_calls["hosted_call"]["source_names"] == {"src_1": "Grok"}
        assert cap_calls["hosted_call"]["source_states"] == {"src_1": {"enabled": True}}


@pytest.mark.parametrize(
    ("stop_reason", "started_at_committed", "expect_db_write"),
    [
        ("error", False, True),
        ("aborted", False, True),
        ("error", True, False),
        ("aborted", True, False),
        ("tool_use", False, False),
    ],
)
async def test_tool_started_persists_only_uncommitted_error_or_aborted_responses(
    shared_engine, session, tmp_path, published, monkeypatch, stop_reason, started_at_committed, expect_db_write
):
    """Direct ``VibeyAgent._on_event(ToolStarted)`` persists ``started_at`` ONLY when
    ``stop_reason in ('error', 'aborted')`` and ``started_at_committed=False``; already-
    committed starts never double-write, and normal ``tool_use`` stays 0-write."""
    from modules.agents.vibey.agent import _Run

    engine = shared_engine
    monkeypatch.setattr("storage.compatibility.VERIFIED_COMPACT_WRITER_EPOCH", 3)
    monkeypatch.setattr("core.message_mirror._activity_streaming_enabled", lambda: True)
    with engine.begin() as conn:
        fresh = _fresh_iso()
        conn.execute(
            agent_sessions.update()
            .where(agent_sessions.c.id == SESSION)
            .values(last_active_at=fresh, updated_at=fresh)
        )

    harness = _Harness(engine, tmp_path, "avibe", [])
    harness.controller.im_client.formatter = AvibeFormatter()
    request = harness.request("direct start")
    harness.controller._native_start(request.context)
    turn_id = _turn(request.context)
    store = SQLiteTranscriptStore(engine)
    await store.consume_input(
        SESSION, request.context.platform_specific["delivery_id"], UserMessage((text("direct start"),)),
    )

    call = ToolCallBlock("c_start", "echo", {"k": "v"})
    msg = assistant("", calls=(call,), stop_reason=stop_reason)
    resp = await store.append_response(SESSION, msg, final=False, metadata=_mark(), turn_id=turn_id)
    run = _Run(request=request, session_id=SESSION, turn_id=turn_id, instance="test")
    run.responses[resp.row_id] = msg
    run.tool_calls[call.id] = call
    run.tool_responses[call.id] = resp.row_id

    started_iso = "2026-12-16T05:00:00+00:00"
    published.clear()
    with _WriteCounter(engine) as counter:
        await harness.agent._on_event(
            run,
            ToolStarted(
                turn_id,
                1,
                call.id,
                "echo",
                '{"k": "v"}',
                started_at=started_iso,
                started_at_committed=started_at_committed,
            ),
        )

    with engine.connect() as conn:
        raw_meta = conn.execute(select(messages.c.metadata_json).where(messages.c.id == resp.row_id)).scalar()
        cap = json.loads(raw_meta)["tool_projection"]
        persisted_start = cap.get("calls", {}).get(call.id, {}).get("started_at")

    if expect_db_write:
        assert counter.commits == 1
        assert counter.update_messages_metadata == 1
        assert persisted_start == started_iso
    else:
        assert counter.commits == 0
        assert counter.update_messages_metadata == 0
        assert persisted_start is None

    live = [p for t, p in published if t == "message.new" and p.get("type") == "tool_call"]
    assert live and live[-1]["content"]["activity"]["status"] == "running"
    assert live[-1]["content"]["activity"]["started_at"] == started_iso


@pytest.mark.parametrize("ordering", ["narration_first", "tool_result_first"])
async def test_narration_write_committed_row_reserves_write_lock_and_preserves_tool_display_facts(
    shared_engine, session, tmp_path, published, monkeypatch, ordering
):
    """P2 regression for #5656: ``_persist_agent_message_attempt(existing_row_id=...)``
    must acquire SQLite's write lock (``BEGIN IMMEDIATE``) before ``_write_committed_row``
    reads and updates ``messages.metadata_json``, so concurrent ``append_tool_result_with_display_facts``
    commits never get clobbered in either commit order."""
    import threading

    engine = shared_engine
    monkeypatch.setattr("storage.compatibility.VERIFIED_COMPACT_WRITER_EPOCH", 3)
    monkeypatch.setattr("core.message_mirror._activity_streaming_enabled", lambda: True)

    loop = asyncio.get_running_loop()
    loop_tid = threading.get_ident()
    release_tool = asyncio.Event()
    entered_append = threading.Event()
    tool_result_committed = asyncio.Event()
    tx_observations: list[tuple[str, bool]] = []
    order_observations: list[tuple[bool, bool, bool, bool]] = []
    statements: list[str] = []
    recorded_durations: list[int | None] = []

    async def run_tool(_args, _ctx):
        if ordering == "narration_first":
            await asyncio.wait_for(release_tool.wait(), timeout=5)
        return ToolResult((text("ok"),))

    call = ToolCallBlock("demo", "echo", {"test": "yes"})
    harness = _Harness(
        engine,
        tmp_path,
        "avibe",
        [[Done(assistant("Looking now.", calls=(call,)))], [Done(assistant("All done."))]],
        tools=[FakeTool("echo", execute=run_tool)],
    )
    harness.controller.im_client.formatter = AvibeFormatter()

    orig_append_tool_result = harness.agent.store._store.append_tool_result

    async def observed_append_tool_result(*args, **kwargs):
        entered_append.set()
        row = await orig_append_tool_result(*args, **kwargs)
        with engine.connect() as c:
            recorded_durations.append(
                c.exec_driver_sql(
                    "SELECT json_extract(metadata_json, '$.tool_projection.calls.demo.duration_ms') "
                    "FROM messages WHERE type = 'assistant'"
                ).scalar()
            )
        tool_result_committed.set()
        return row

    monkeypatch.setattr(harness.agent.store._store, "append_tool_result", observed_append_tool_result)

    orig_emit_narration = harness.agent._emit_narration

    async def delayed_narration(run, row_id):
        if ordering == "tool_result_first":
            # Wait specifically for append_tool_result (not consume_input / append_response) to commit.
            await asyncio.wait_for(tool_result_committed.wait(), timeout=5)
        await orig_emit_narration(run, row_id)

    monkeypatch.setattr(harness.agent, "_emit_narration", delayed_narration)

    saw_narration_update = False

    def before_exec(conn, _cursor, statement: str, _parameters, _context, _many) -> None:
        nonlocal saw_narration_update
        norm = " ".join(statement.lstrip().split()).upper()
        statements.append(norm)
        in_tx = bool(conn.connection.driver_connection.in_transaction)
        if norm.startswith("SELECT MESSAGES.ID") and "MESSAGES.AUTHOR =" in norm:
            tx_observations.append(("select", in_tx))
        elif not saw_narration_update and norm.startswith("UPDATE MESSAGES SET") and "CONTENT_JSON" in norm and "METADATA_JSON" in norm:
            saw_narration_update = True
            tx_observations.append(("update", in_tx))
            loop.call_soon_threadsafe(release_tool.set)
            order_observations.append(
                (
                    threading.get_ident() != loop_tid,
                    in_tx,
                    entered_append.wait(2.0),
                    tool_result_committed.is_set(),
                )
            )

    event.listen(engine, "before_cursor_execute", before_exec)
    try:
        await asyncio.wait_for(harness.agent.handle_message(harness.request("please check")), timeout=10)
    finally:
        release_tool.set()
        event.remove(engine, "before_cursor_execute", before_exec)

    # 1. _write_committed_row MUST run inside an active transaction (BEGIN IMMEDIATE) at
    #    both SELECT and UPDATE (pre-fix in_transaction was False at SELECT/UPDATE).
    assert ("select", True) in tx_observations, tx_observations
    assert ("update", True) in tx_observations, tx_observations
    assert order_observations == [(True, True, True, ordering == "tool_result_first")], order_observations
    select_idx = next(
        i for i, s in enumerate(statements) if s.startswith("SELECT MESSAGES.ID") and "MESSAGES.AUTHOR =" in s
    )
    assert any(s == "BEGIN IMMEDIATE" for s in statements[:select_idx]), statements[:select_idx + 1]

    # 2. Both narration text AND tool display facts survive intact in both commit orders.
    assistant_row = harness.rows("assistant")[0]
    assert assistant_row["content_text"] == "Looking now."
    with engine.connect() as conn:
        [step] = tool_activity_service.response_steps(conn, session_id=session, response_ids=(assistant_row["id"],))
    assert step["status"] == "completed"
    assert step["started_at"] is not None
    assert step["ended_at"] is not None
    assert step["duration_ms"] is not None and recorded_durations == [step["duration_ms"]]


async def test_final_reply_with_file_link_does_not_hold_write_lock_during_first_media_resolve(
    shared_engine, session, tmp_path, published, monkeypatch
):
    """P2 regression: ``_persist_agent_message_attempt(existing_row_id=...)`` must acquire
    ``reserve_write_lock(conn)`` right before ``_write_committed_row`` — AFTER
    ``rewrite_agent_media``'s first filesystem ``Path.resolve()`` — so a final reply
    with a ``file://`` link never holds SQLite's write lock across filesystem I/O."""
    from contextlib import closing
    from pathlib import Path
    import sqlite3
    import threading

    from core import message_mirror, workbench_media

    engine = shared_engine
    original_attempt = message_mirror._persist_agent_message_attempt
    worker = threading.local()

    def track_attempt(ctx, canonical_type, body, **kw):
        worker.row = kw.get("existing_row_id")
        worker.kind = canonical_type
        return original_attempt(ctx, canonical_type, body, **kw)

    monkeypatch.setattr(message_mirror, "_persist_agent_message_attempt", track_attempt)

    report = tmp_path / "report.txt"
    report.write_text("fixture only")
    body = f"[report]({report.as_uri()})"
    harness = _Harness(engine, tmp_path, "avibe", [[Done(assistant(body))]])

    loop_tid = threading.get_ident()
    observations: list[tuple[str, bool, bool, bool, str]] = []
    orig_rewrite = workbench_media.rewrite_agent_media

    def track_rewrite(conn, **kw):
        worker.connection = conn
        try:
            return orig_rewrite(conn, **kw)
        finally:
            worker.connection = None

    monkeypatch.setattr(workbench_media, "rewrite_agent_media", track_rewrite)

    orig_resolve = Path.resolve
    db_path = Path(engine.url.database).resolve(strict=True)

    def probe_resolve(self, *args, **kwargs):
        conn = getattr(worker, "connection", None)
        if self == report and conn is not None and not observations:
            owns_tx = bool(conn.connection.driver_connection.in_transaction)
            with closing(sqlite3.connect(str(db_path), timeout=0)) as other:
                try:
                    other.execute("BEGIN IMMEDIATE")
                    other.rollback()
                    lock_result = "acquired"
                except sqlite3.OperationalError as exc:
                    lock_result = str(exc)
            observations.append(
                (worker.kind, bool(worker.row), threading.get_ident() != loop_tid, owns_tx, lock_result)
            )
        return orig_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", probe_resolve)

    await asyncio.wait_for(harness.agent.handle_message(harness.request("check")), timeout=10)

    assert len(observations) == 1, observations
    assert observations[0][1:3] == (True, True), observations
    assert observations[0][3:] == (False, "acquired"), observations
    assert "/api/media/" in harness.rows("result")[0]["content_text"]
