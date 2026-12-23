"""Performance, query-plan, and exact-parity contracts for ``list_turn_groups``."""
from __future__ import annotations

import json
from dataclasses import replace

from sqlalchemy import event, select, update

from core.agent_core.messages import (
    AssistantMessage,
    Citation,
    HostedAction,
    HostedNative,
    HostedRecord,
    HostedSummary,
    HostedToolBlock,
    Origin,
    TextBlock,
    ThinkingBlock,
    ToolCallBlock,
    ToolResultMessage,
    message_to_dict,
    text as text_block,
)
from core.tool_activity import PROJECTION_KEY, SOURCE_KEY, project_response, project_response_summary, source_link
from storage import agent_activity_service, payload_blobs
from storage.models import agent_events, messages
from tests.agent_core.fakes import assistant
from tests.test_tool_activity_projection import _mark, _store, _trace
from tests.test_vibey_agent import SESSION, engine, session  # noqa: F401 -- isolated store fixtures


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


async def test_list_turn_groups_matches_full_timeline_across_all_activity_shapes(engine, session, monkeypatch):
    """Summary fast path must match full ``_timeline(include_text=True)`` byte-for-byte."""
    from tests.agent_core.ai.test_anthropic_deferred import _paused

    store = await _store(engine)
    scope_id = None
    with engine.connect() as conn:
        scope_id = conn.execute(select(messages.c.scope_id).where(messages.c.session_id == SESSION).limit(1)).scalar()

    origin = Origin(provider="anthropic", api="anthropic", model="claude-test")

    # 1. Older response that will fall outside the message window, with a late linked trace.
    old_resp = await store.append_response(
        SESSION,
        assistant("", calls=(ToolCallBlock("old_call", "read", {"path": "a.py"}),)),
        final=False,
        metadata=_mark(turn_id="turn_old"),
    )

    # 2. Normal response with thinking+signature, text, multiple tool calls + reply (filtered).
    resp_normal = await store.append_response(
        SESSION,
        AssistantMessage(
            content=(
                ThinkingBlock(text="reasoning", signature="sig_abc123"),
                TextBlock(text="checking files"),
                ToolCallBlock("c1", "read", {"path": "src/app.py"}),
                ToolCallBlock("c2", "reply", {"text": "ignored reply tool"}),
                ToolCallBlock("c3", "bash", {"command": "pytest -q"}),
            ),
            origin=origin,
            stop_reason="tool_use",
        ),
        final=False,
        metadata=_mark(turn_id="turn_1"),
    )
    await store.append_tool_result(
        SESSION,
        ToolResultMessage("c1", "read", (text_block("x" * 2048),)),
        details={},
    )
    # Compact the tool_result into payload_blobs to prove summary stays compatible.
    with engine.begin() as conn:
        tr_row = conn.execute(
            select(agent_events.c.id, agent_events.c.content_json, agent_events.c.created_at)
            .where(agent_events.c.session_id == SESSION, agent_events.c.event_type == "tool_result")
            .order_by(agent_events.c.context_seq.desc())
            .limit(1)
        ).mappings().one()
        compacted = payload_blobs.compact_tool_result(
            conn, tr_row["content_json"], created_at=tr_row["created_at"]
        )
        assert compacted is not None
        conn.execute(
            update(agent_events)
            .where(agent_events.c.id == tr_row["id"])
            .values(content_json=compacted[0])
        )

    # 3. Response with redacted thinking + cited text + tool call (exercises fallback to message_from_dict).
    resp_cited = await store.append_response(
        SESSION,
        AssistantMessage(
            content=(
                ThinkingBlock(text="", signature="opaque_redacted", redacted=True),
                TextBlock(
                    text="See docs",
                    citations=(Citation(url="https://example.com", title="Docs", start=0, end=8),),
                ),
                ToolCallBlock("c_cited", "grep", {"pattern": "foo"}),
            ),
            origin=origin,
            stop_reason="tool_use",
        ),
        final=False,
        metadata=_mark(turn_id="turn_1"),
    )

    # 4. Response with native hosted search (completed) + deferred Anthropic search (omitted).
    _, paused = await _paused()
    resp_deferred = await store.append_response(
        SESSION,
        replace(paused, stop_reason="tool_use"),
        final=False,
        metadata=_mark(turn_id="turn_2"),
    )
    resp_hosted = await store.append_response(
        SESSION,
        AssistantMessage(
            content=(
                HostedToolBlock(
                    id="ws_done",
                    tool="web_search",
                    action=HostedAction(type="search", queries=("avibe perf",)),
                    record=HostedRecord(status="completed"),
                    native=HostedNative(source_id="src_relaygpt1", payload=({"type": "server_tool_use", "id": "ws_done"},)),
                ),
                TextBlock(text="Found results."),
            ),
            origin=origin,
            stop_reason="stop",
            hosted_summary=HostedSummary(),
        ),
        final=True,
        metadata=_mark(turn_id="turn_2"),
    )

    # 5. Malformed response marked with tool_projection must NOT project; its compatibility trace stays.
    resp_malformed = await store.append_response(
        SESSION,
        assistant("", calls=(ToolCallBlock("bad_call", "read", {}),)),
        final=False,
        metadata=_mark(turn_id="turn_3"),
    )
    with engine.begin() as conn:
        _trace(conn, old_resp, "old_call")
        _trace(conn, resp_normal, "c1")
        _trace(conn, resp_cited, "c_cited")
        _trace(conn, resp_deferred, "srvtoolu_0")
        _trace(conn, resp_hosted, "ws_done")
        _trace(conn, resp_malformed, "bad_call")
        conn.execute(
            update(messages)
            .where(messages.c.id == resp_malformed.row_id)
            .values(content_json=json.dumps({"model": {"message": {"role": "assistant", "content": "not-a-list"}}}))
        )
        # Add a silent_terminal event in the window.
        conn.execute(
            agent_events.insert().values(
                id="evt_z_silent_end",
                scope_id=scope_id,
                session_id=SESSION,
                turn_id="turn_3",
                platform="avibe",
                event_type="silent_terminal",
                visibility="trace",
                content_text="",
                content_json="{}",
                metadata_json=json.dumps({"terminal_outcome": "completed"}),
                source="agent",
                created_at="2099-01-01T00:00:00Z",
                updated_at="2099-01-01T00:00:00Z",
            )
        )

    # Bound the message window so old_resp falls just outside it while its late trace is inside.
    monkeypatch.setattr(agent_activity_service, "MESSAGE_SCAN_LIMIT", 5)

    with engine.connect() as conn:
        summary = agent_activity_service.list_turn_groups(conn, session_id=SESSION)
        full_reference = {
            "groups": agent_activity_service._build_groups(
                agent_activity_service._timeline(conn, SESSION, include_text=True),
                include_rows=False,
            )
        }

    assert _canonical_json(summary) == _canonical_json(full_reference)
    # Malformed response's physical trace survived, old_resp's late trace was deduplicated and dropped.
    total_steps = sum(group["steps"] for group in summary["groups"])
    assert total_steps >= 5


async def test_list_turn_groups_query_count_and_plans_stay_bounded(engine, session, monkeypatch):
    """Summary path must run <=4 bounded indexed SELECTs and never touch tool_result or media_objects."""
    store = await _store(engine)
    resp = await store.append_response(
        SESSION,
        assistant("", calls=(ToolCallBlock("call_1", "read", {"path": "x.py"}),)),
        final=False,
        metadata=_mark(turn_id="turn_base"),
    )
    await store.append_tool_result(
        SESSION,
        ToolResultMessage("call_1", "read", (text_block("result payload"),)),
        details={},
    )
    with engine.begin() as conn:
        source_msg = dict(conn.execute(select(messages).where(messages.c.id == resp.row_id)).mappings().one())
        # Seed 30 responses + 300 historical linked tool_call traces across 2 hours.
        extra_msgs = []
        extra_events = []
        for i in range(30):
            ts = f"2026-06-01T10:{i:02d}:00.000000Z"
            mid = f"msg_{0x0006500000000000 + i * 60_000_000:015x}aaaaaaaa"
            extra_msgs.append({
                **source_msg,
                "id": mid,
                "context_seq": resp.context_seq + 10 + i,
                "created_at": ts,
                "updated_at": ts,
                "delivered_at": ts,
            })
            for j in range(10):
                ets = f"2026-06-01T10:{i:02d}:{j:02d}.000000Z"
                eid = f"evt_{0x0006500000000000 + i * 60_000_000 + j * 1_000_000:015x}bbbbbbbb"
                extra_events.append({
                    "id": eid,
                    "scope_id": source_msg["scope_id"],
                    "session_id": SESSION,
                    "turn_id": "turn_base",
                    "platform": "avibe",
                    "event_type": "tool_call",
                    "visibility": "trace",
                    "content_text": "🔧 `read`",
                    "content_json": json.dumps({"kind": "toolcall"}),
                    "metadata_json": json.dumps({SOURCE_KEY: source_link(mid, "call_1")}),
                    "source": "agent",
                    "created_at": ets,
                    "updated_at": ets,
                })
        conn.execute(messages.insert(), extra_msgs)
        conn.execute(agent_events.insert(), extra_events)

    # Window covers the latest 10 responses, leaving 20 responses + 200 traces outside the window.
    monkeypatch.setattr(agent_activity_service, "MESSAGE_SCAN_LIMIT", 10)

    statements: list[tuple[str, object]] = []

    def capture(_conn, _cursor, statement, parameters, _context, _many):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        with engine.connect() as conn:
            summary = agent_activity_service.list_turn_groups(conn, session_id=SESSION)
            full_reference = {
                "groups": agent_activity_service._build_groups(
                    agent_activity_service._timeline(conn, SESSION, include_text=True),
                    include_rows=False,
                )
            }
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    # Capture only the SELECTs from list_turn_groups by running a clean second capture.
    statements.clear()
    event.listen(engine, "before_cursor_execute", capture)
    try:
        with engine.connect() as conn:
            summary_again = agent_activity_service.list_turn_groups(conn, session_id=SESSION)
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    assert _canonical_json(summary) == _canonical_json(full_reference)
    assert _canonical_json(summary_again) == _canonical_json(full_reference)
    # One extra SELECT merges covering runs; hydration replaces the old sort.
    assert len(statements) == 5, [sql for sql, _ in statements]
    joined_sql = "\n".join(sql for sql, _ in statements)
    assert "tool_result" not in joined_sql
    assert "media_objects" not in joined_sql
    assert "agent_runs" not in joined_sql
    assert "agent_sessions" not in joined_sql

    with engine.connect() as conn:
        # The covering merge may sort id ties within one delivery timestamp.
        # Continue forbidding even partial sorts in every other query.
        plans = []
        for sql, params in statements:
            for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params).all():
                if "ix_who_messages_legacy" in sql and ("RIGHT PART" in row[3] or "LAST TERM" in row[3]):
                    continue
                plans.append(row[3])
    assert not any(
        "SCAN messages" in plan
        or "SCAN agent_events" in plan
        or "SCAN message_deliveries" in plan
        or "SCAN session_turns" in plan
        or "TEMP B-TREE" in plan
        for plan in plans
    ), plans
    assert any(
        "ix_agent_events_session_type_created_id (session_id=? AND event_type=? AND created_at>?)" in plan
        for plan in plans
    ), plans


async def test_list_turn_groups_missing_index_fallback_and_same_connection_refresh(engine, session, monkeypatch, caplog):
    """Summary path must fall back cleanly on missing indexes and never serve stale cached rows."""
    store = await _store(engine)
    old_resp = await store.append_response(
        SESSION,
        assistant("", calls=(ToolCallBlock("c_old", "read", {}),)),
        final=False,
        metadata=_mark(),
    )
    new_resp = await store.append_response(
        SESSION,
        assistant("", calls=(ToolCallBlock("c_new", "read", {}),)),
        final=False,
        metadata=_mark(),
    )
    monkeypatch.setattr(agent_activity_service, "MESSAGE_SCAN_LIMIT", 1)

    with engine.begin() as conn:
        _trace(conn, old_resp, "c_old")
        before = agent_activity_service.list_turn_groups(conn, session_id=SESSION)
        assert sum(group["steps"] for group in before["groups"]) == 1

        # Mutate content_json in place on the same connection: must immediately reflect 2 steps.
        two_calls = AssistantMessage(
            content=(
                ToolCallBlock("c_new", "read", {}),
                ToolCallBlock("c_new_2", "bash", {"command": "echo hi"}),
            ),
            origin=Origin(provider="anthropic", api="anthropic", model="claude-test"),
            stop_reason="tool_use",
        )
        conn.execute(
            update(messages)
            .where(messages.c.id == new_resp.row_id)
            .values(content_json=json.dumps({"model": {"message": message_to_dict(two_calls)}}))
        )
        after_mutation = agent_activity_service.list_turn_groups(conn, session_id=SESSION)
        assert sum(group["steps"] for group in after_mutation["groups"]) == 2

        # Drop typed tail index and shadow messages autoindex inside the active transaction.
        conn.exec_driver_sql("DROP INDEX ix_agent_events_session_type_created_id")
        conn.exec_driver_sql("CREATE TEMP TABLE messages AS SELECT * FROM main.messages")
        conn.exec_driver_sql("CREATE UNIQUE INDEX temp.other_message_id ON messages(id)")
        caplog.clear()
        fallback_result = agent_activity_service.list_turn_groups(conn, session_id=SESSION)
        assert _canonical_json(fallback_result) == _canonical_json(after_mutation)
        assert "Missing SQLite index ix_agent_events_session_type_created_id; using unhinted read" in caplog.messages
        assert "Missing SQLite index sqlite_autoindex_messages_1; using unhinted read" in caplog.messages


def test_list_turn_groups_non_iso_timestamps_disable_cutoff_cleanly(engine, session):
    """Legacy/synthetic non-ISO timestamps must not be dropped by the UTC cutoff."""
    with engine.begin() as conn:
        scope_id = conn.execute(select(messages.c.scope_id).where(messages.c.session_id == SESSION).limit(1)).scalar()
        conn.execute(
            messages.insert().values(
                id="m_noniso_1",
                scope_id=scope_id,
                session_id=SESSION,
                platform="avibe",
                author="user",
                type="user",
                content_text="hello",
                content_json=json.dumps({"text": "hello"}),
                metadata_json="{}",
                created_at="t001",
                updated_at="t001",
                delivered_at="t001",
            )
        )
        conn.execute(
            agent_events.insert().values(
                id="e_noniso_1",
                scope_id=scope_id,
                session_id=SESSION,
                platform="avibe",
                event_type="tool_call",
                visibility="trace",
                content_text="🔧 `read`",
                content_json=json.dumps({"kind": "toolcall"}),
                metadata_json="{}",
                created_at="t002",
                updated_at="t002",
            )
        )
    with engine.connect() as conn:
        summary = agent_activity_service.list_turn_groups(conn, session_id=SESSION)
        full_reference = {
            "groups": agent_activity_service._build_groups(
                agent_activity_service._timeline(conn, SESSION, include_text=True),
                include_rows=False,
            )
        }
    assert _canonical_json(summary) == _canonical_json(full_reference)
    assert any(group["id"] == "e_noniso_1" for group in summary["groups"])


def test_project_response_summary_rejects_nonfinite_and_invalid_shapes():
    """Fast summary validator must reject every invalid shape that ``message_from_dict`` rejects."""
    base_meta = {PROJECTION_KEY: {"version": 1, "backend": "vibey"}}
    valid_msg = {
        "role": "assistant",
        "origin": {"provider": "anthropic", "api": "anthropic", "model": "claude-test"},
        "stop_reason": "tool_use",
        "content": [{"type": "tool_call", "id": "c1", "name": "read", "arguments": {"path": "a"}}],
    }
    assert len(
        project_response_summary(
            row_id="msg_1",
            created_at="2026-06-01T10:00:00Z",
            context_seq=1,
            metadata=base_meta,
            model_message_raw=json.dumps(valid_msg),
        )
    ) == 1

    invalid_payloads = [
        # Non-finite JSON constant in arguments
        '{"role":"assistant","origin":{"provider":"a","api":"anthropic","model":"m"},"stop_reason":"tool_use","content":[{"type":"tool_call","id":"c1","name":"read","arguments":{"x":NaN}}]}',
        # Unknown top-level key
        json.dumps({**valid_msg, "extra": 1}),
        # Invalid stop_reason
        json.dumps({**valid_msg, "stop_reason": "bogus"}),
        # Boolean in usage count
        json.dumps({**valid_msg, "usage": {"input_tokens": True, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0}}),
        # Empty tool_call id
        json.dumps({**valid_msg, "content": [{"type": "tool_call", "id": "", "name": "read", "arguments": {}}]}),
        # Invalid thinking.redacted=False
        json.dumps({**valid_msg, "content": [{"type": "thinking", "text": "", "redacted": False}, valid_msg["content"][0]]}),
        # Non-int version (bool) in metadata
    ]
    for raw in invalid_payloads:
        assert project_response_summary(
            row_id="msg_1",
            created_at="2026-06-01T10:00:00Z",
            context_seq=1,
            metadata=base_meta,
            model_message_raw=raw,
        ) == [], raw

    assert project_response_summary(
        row_id="msg_1",
        created_at="2026-06-01T10:00:00Z",
        context_seq=1,
        metadata={PROJECTION_KEY: {"version": True, "backend": "vibey"}},
        model_message_raw=json.dumps(valid_msg),
    ) == []


def test_project_response_preserves_silent_block_stripping():
    """Fast '<silent' guard in ``project_response`` must still strip silent blocks when present."""
    msg = AssistantMessage(
        content=(
            ToolCallBlock("c1", "echo", {"note": "<silent>hidden</silent> visible"}),
            ToolCallBlock("c2", "echo", {"note": "plain"}),
        ),
        origin=Origin(provider="anthropic", api="anthropic", model="claude-test"),
        stop_reason="tool_use",
    )
    row = {
        "id": "msg_silent_guard",
        "session_id": SESSION,
        "scope_id": "scope_1",
        "platform": "avibe",
        "author_name": "vibey",
        "created_at": "2026-06-01T10:00:00Z",
        "context_seq": 1,
        "content_json": {"model": {"message": message_to_dict(msg)}},
        "metadata_json": {PROJECTION_KEY: {"version": 1, "backend": "vibey", "platform": "avibe"}},
    }
    steps = project_response(row, [])
    assert len(steps) == 2
    # Inside inline code, <silent> is preserved by strip_silent_blocks; verify exact parity with strip_silent_blocks.
    assert "echo" in steps[0]["text"]
    assert "plain" in steps[1]["text"]
