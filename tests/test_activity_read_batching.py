"""Activity reads batch bounded canonical seeks and cache only within one read."""
from __future__ import annotations

import json

import pytest
from sqlalchemy import event, select

from sqlalchemy.exc import OperationalError

from core.agent_core.messages import ToolCallBlock, ToolResultMessage, text
from storage import agent_activity_service, agent_events_service, tool_activity_service
from storage.models import agent_events, media_objects, messages
from tests.agent_core.fakes import assistant
from tests.test_tool_activity_projection import _mark, _store
from tests.test_vibey_agent import SESSION, _insert_session, engine, session  # noqa: F401 -- isolated store fixtures


async def test_many_responses_batch_seeks_without_changing_per_response_limits(engine, session, monkeypatch, caplog):
    store = await _store(engine)
    response = await store.append_response(
        SESSION, assistant("", calls=(ToolCallBlock("reused", "read", {}),)), final=False, metadata=_mark(),
    )
    await store.append_tool_result(SESSION, ToolResultMessage("reused", "read", (text("first result"),)), details={})
    with engine.begin() as conn:
        source = dict(conn.execute(select(messages).where(messages.c.id == response.row_id)).mappings().one())
        result = dict(conn.execute(select(agent_events).where(agent_events.c.event_type == "tool_result")).mappings().one())
        conn.execute(messages.delete().where(messages.c.id == response.row_id))
        conn.execute(agent_events.delete().where(agent_events.c.id == result["id"]))
        # Exercise three batches with tiny rows, not a load test. An extra result
        # in every interval must not defeat each response's own call-count limit.
        size = tool_activity_service._READ_BATCH_SIZE * 2 + 1
        ids = [f"response-{i:04d}" for i in range(size)]
        conn.execute(messages.insert(), [
            {**source, "id": row_id, "context_seq": response.context_seq + 3 * i}
            for i, row_id in enumerate(ids)
        ])
        _insert_session(conn, "other", source["scope_id"])
        conn.execute(messages.insert(), [
            {**source, "id": "foreign-response", "session_id": "other"},
            {**source, "id": "not-in-context", "context_seq": None},
        ])
        requested = [*ids, "foreign-response", "not-in-context"]
        old_read = select(messages.c.id).where(
            messages.c.id.in_(requested), messages.c.session_id == SESSION, messages.c.context_seq.is_not(None),
        )
        eligible = set(conn.scalars(old_read))
        assert eligible == set(ids)
        conn.execute(agent_events.insert(), [
            {**result, "id": f"result-{i:04d}-{offset}", "context_seq": response.context_seq + 3 * i + offset}
            for i in range(size) for offset in (1, 2)
        ])

    statements = []
    def capture(_conn, _cursor, statement, parameters, _context, _many):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append((statement, parameters))
    import core.tool_activity as projection
    constructed = []
    original = projection.formatter_for
    def formatter(platform):
        constructed.append(platform)
        return original(platform)
    monkeypatch.setattr(projection, "formatter_for", formatter)
    event.listen(engine, "before_cursor_execute", capture)
    try:
        with engine.connect() as conn:
            steps = tool_activity_service.response_steps(conn, session_id=SESSION, response_ids=requested)
            assert len(steps) == size
            assert {step["response_id"] for step in steps} == eligible
            assert all(step["status"] == "completed" for step in steps)
            # Messages + Turns + two bounded statements per batch, not 2*N.
            assert len(statements) == 8
            assert constructed == ["avibe"]
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    with engine.connect() as conn:
        plans = [plan[3] for sql, parameters in statements
                 for plan in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, parameters)]
        assert not any("SCAN messages" in plan or "SCAN agent_events" in plan
                       or "SCAN next_response" in plan or "TEMP B-TREE" in plan for plan in plans), plans
        assert any("SEARCH next_response" in plan and "context_seq" in plan for plan in plans), plans
        assert any("SEARCH agent_events" in plan and "context_seq" in plan for plan in plans), plans
        sql, parameters = statements[0]  # retained messages, not the later boundary seeks
        assert {row.id for row in conn.exec_driver_sql(sql, parameters)} == eligible
        read_plan = [row[3] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, parameters)]
        assert any("sqlite_autoindex_messages_1 (id=?)" in step for step in read_plan), read_plan
        retained = [dict(row) for row in conn.execute(select(messages).where(messages.c.id.in_(ids))).mappings()]
        result_map = tool_activity_service._response_results(conn, retained)
        assert all([value["id"] for value in result_map[row_id]] == [f"result-{i:04d}-1"]
                   for i, row_id in enumerate(ids))
        # A second read gets its own formatter, not a process/connection cache.
        tool_activity_service.response_steps(conn, session_id=SESSION, response_ids=ids)
        assert constructed == ["avibe", "avibe"]
        summary = agent_activity_service.list_turn_groups(conn, session_id=SESSION)
        assert sum(group["steps"] for group in summary["groups"]) == size
        detail = [agent_activity_service.get_turn_group(conn, session_id=SESSION, group_id=group["id"])
                  for group in summary["groups"]]
        assert sum(len(group["rows"]) for group in detail) == size
        # An autoindex cannot be dropped. Shadow the table on this connection
        # with identical data and a differently named unique ID index.
        conn.exec_driver_sql("CREATE TEMP TABLE messages AS SELECT * FROM main.messages")
        conn.exec_driver_sql("CREATE UNIQUE INDEX temp.other_message_id ON messages(id)")
        caplog.clear()
        assert tool_activity_service.response_steps(conn, session_id=SESSION, response_ids=requested) == steps
        assert caplog.messages == ["Missing SQLite index sqlite_autoindex_messages_1; using unhinted read"]


def test_sparse_typed_tail_merges_two_ordered_seeks(engine, session, caplog):
    types = ("tool_call", "silent_terminal")
    with engine.begin() as conn:
        # Tied timestamps across types straddle the cutoff. Most of the session
        # is unrelated, including rows newer than all the qualifying events.
        conn.execute(agent_events.insert(), [
            {"id": f"event-{i:03d}", "event_type": types[i % 2] if i < 8 else "other",
             "session_id": SESSION, "platform": "avibe", "created_at": f"t{i // 4:03d}",
             "updated_at": "now", "content_json": "{}", "metadata_json": "{}"}
            for i in range(256)
        ])
        for limit in (3, 2000):
            old_tail = select(agent_events.c.id).where(
                agent_events.c.session_id == SESSION, agent_events.c.event_type.in_(types),
            ).order_by(agent_events.c.created_at.desc(), agent_events.c.id.desc()).limit(limit)
            expected = list(reversed(conn.scalars(old_tail).all()))
            statements = []
            def capture(_conn, _cursor, sql, parameters, _context, _many):
                if sql.lstrip().upper().startswith("SELECT"):
                    statements.append((sql, parameters))
            event.listen(conn, "before_cursor_execute", capture)
            try:
                rows = agent_events_service.list_session_events(
                    conn, session_id=SESSION, event_types=types, limit=limit, newest_first=True,
                )
            finally:
                event.remove(conn, "before_cursor_execute", capture)
            assert [row["id"] for row in rows] == expected
            [(sql, parameters)] = statements
            plan = [row[3] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, parameters)]
            assert sum("ix_agent_events_session_type_created_id (session_id=? AND event_type=?)" in s for s in plan) == 2, plan
            assert not any("TEMP B-TREE" in step or "SCAN agent_events" in step for step in plan), plan

        conn.exec_driver_sql("DROP INDEX ix_agent_events_session_type_created_id")
        caplog.clear()
        # Even a failed prepare inside the reader's savepoint leaves the same
        # transaction usable for the fallback, including our uncommitted rows.
        recovered = agent_events_service.list_session_events(
            conn, session_id=SESSION, event_types=types, limit=3, newest_first=True,
        )
        assert recovered == rows[-3:]
        assert caplog.messages == ["Missing SQLite index ix_agent_events_session_type_created_id; using unhinted read"]


def test_unrelated_activity_read_errors_propagate(engine, caplog):
    with engine.connect() as conn:
        # Simulate another prepare failure rather than mocking the DBAPI error.
        conn.exec_driver_sql("CREATE TEMP VIEW messages AS SELECT * FROM absent_messages")
        conn.exec_driver_sql("CREATE TEMP VIEW agent_events AS SELECT * FROM absent_events")
        caplog.clear()
        with pytest.raises(OperationalError, match="no such table: .*absent_messages"):
            tool_activity_service.response_steps(conn, session_id=SESSION, response_ids=("id",))
        with pytest.raises(OperationalError, match="no such table: .*absent_events"):
            agent_events_service.list_session_events(
                conn, session_id=SESSION, event_types=("tool_call", "silent_terminal"), limit=3, newest_first=True,
            )
        assert not caplog.messages


async def test_batch_boundary_outside_retained_ids_and_same_connection_refresh(engine, session):
    store = await _store(engine)
    first = await store.append_response(
        SESSION, assistant("", calls=(ToolCallBlock("same", "read", {}),)), final=False, metadata=_mark(),
    )
    barrier = await store.append_response(
        SESSION, assistant("", calls=(ToolCallBlock("same", "read", {}),)), final=False,
    )
    await store.append_tool_result(SESSION, ToolResultMessage("same", "read", (text("barrier result"),)), details={})
    last = await store.append_response(
        SESSION, assistant("", calls=(ToolCallBlock("same", "read", {}),)), final=False, metadata=_mark(),
    )
    with engine.begin() as conn:
        conn.execute(messages.update().where(messages.c.id == barrier.row_id).values(content_json='{"model":[]}'))
        retained = (first.row_id, last.row_id)
        before = tool_activity_service.response_steps(conn, session_id=SESSION, response_ids=retained)
        assert {step["status"] for step in before} == {"unknown"}
        result = dict(conn.execute(select(agent_events).where(agent_events.c.event_type == "tool_result")).mappings().one())
        conn.execute(agent_events.insert().values(
            **{**result, "id": "last-result", "context_seq": last.context_seq + 1},
        ))
        after = tool_activity_service.response_steps(conn, session_id=SESSION, response_ids=retained)
        assert {step["response_id"]: step["status"] for step in after} == {
            first.row_id: "unknown", last.row_id: "completed",
        }
        # A result correction is visible without reopening the connection either.
        payload = json.loads(result["content_json"])
        payload["message"]["is_error"] = True
        conn.execute(agent_events.update().where(agent_events.c.id == "last-result").values(content_json=json.dumps(payload)))
        corrected = tool_activity_service.response_steps(conn, session_id=SESSION, response_ids=retained)
        assert {step["response_id"]: step["status"] for step in corrected} == {
            first.row_id: "unknown", last.row_id: "failed",
        }
        # A deletion between the window read and boundary lookup is not evidence
        # of an open interval. In particular it cannot borrow the barrier's result.
        snapshots = [dict(row) for row in conn.execute(select(messages).where(messages.c.id.in_(retained))).mappings()]
        conn.execute(messages.delete().where(messages.c.id == first.row_id))
        results = tool_activity_service._response_results(conn, snapshots)
        assert results[first.row_id] == []
        assert [row["id"] for row in results[last.row_id]] == ["last-result"]
        conn.execute(messages.delete().where(messages.c.id == last.row_id))
        assert tool_activity_service._response_results(conn, snapshots) == {row_id: [] for row_id in retained}


@pytest.mark.parametrize("analyzed", [False, True])
async def test_activity_delivery_lookup_is_message_keyed_for_full_window(engine, session, analyzed):
    """Planner statistics must not turn a bounded IN lookup into a state scan."""
    await _store(engine)
    with engine.begin() as conn:
        source = dict(conn.execute(select(messages).where(messages.c.session_id == SESSION)).mappings().one())
        conn.execute(messages.insert(), [
            {**source, "id": f"message-{i:04d}'quoted", "context_seq": None}
            for i in range(500)
        ])
        if analyzed:
            conn.exec_driver_sql("ANALYZE")
    statements = []
    def capture(_conn, _cursor, statement, parameters, _context, _many):
        if "FROM message_deliveries INDEXED BY" in statement:
            statements.append((statement, parameters))
    event.listen(engine, "before_cursor_execute", capture)
    try:
        with engine.connect() as conn:
            agent_activity_service.list_turn_groups(conn, session_id=SESSION)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    [(sql, parameters)] = statements
    assert len(parameters) == 500
    assert "'quoted" not in sql  # IDs are always bound, never interpolated.
    with engine.connect() as conn:
        plans = [row[3] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, parameters)]
    assert any("SEARCH message_deliveries USING INDEX ix_message_deliveries_message (message_id=?)" in plan
               for plan in plans), plans
    assert not any("SCAN message_deliveries" in plan or "recovery_owner" in plan or "TEMP B-TREE" in plan
                   for plan in plans), plans


async def test_media_batches_seek_tokens_not_session_history(engine, session, monkeypatch):
    store = await _store(engine)
    response = await store.append_response(SESSION, assistant(""), final=False, metadata=_mark())
    with engine.begin() as conn:
        source = dict(conn.execute(select(messages).where(messages.c.id == response.row_id)).mappings().one())
        images = [{"path": f"image-{i}"} for i in range(65)]
        tokens = {image["path"]: f"token-{i}" for i, image in enumerate(images)}
        conn.execute(media_objects.insert(), [
            {"token": token, "session_id": SESSION, "scope_id": source["scope_id"],
             "kind": "image", "source": "agent_context", "local_path": path,
             "created_at": source["created_at"]}
            for path, token in tokens.items()
        ])
    projected = {"session_id": SESSION, "scope_id": source["scope_id"], "platform": "avibe",
                 "content": {"hosted": {"images": images}}, "_media_tokens": tokens}
    # Only the named reply is hidden. A media-only step need not identify a
    # tool to keep its images and their bounded token lookup.
    monkeypatch.setattr(tool_activity_service, "project_response", lambda *args, **kwargs: [
        {**projected, "name": "reply"}, projected,
    ])
    statements = []
    def capture(_conn, _cursor, statement, parameters, _context, _many):
        if "FROM media_objects" in statement:
            statements.append((statement, parameters))
    event.listen(engine, "before_cursor_execute", capture)
    try:
        with engine.connect() as conn:
            [step] = tool_activity_service.response_steps(conn, session_id=SESSION, response_ids=[response.row_id])
            assert all(image["media_url"] == f"/api/media/{tokens[image['path']]}"
                       for image in step["content"]["hosted"]["images"])
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert len(statements) == 2
    with engine.connect() as conn:
        plans = [row[3] for sql, parameters in statements
                 for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, parameters)]
    assert len(plans) == 2
    assert all("SEARCH media_objects USING INDEX sqlite_autoindex_media_objects_1 (token=?)" == plan
               for plan in plans), plans
