from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from storage.pagination import PageRequest
from storage.read_only_query import ReadOnlyQueryError, run_read_only_query


def _seed_db(path: Path) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute("create table runs (id text primary key, status text, created_at text)")
        for index in range(25):
            conn.execute(
                "insert into runs (id, status, created_at) values (?, ?, ?)",
                (f"run-{index:02d}", "succeeded", f"2026-05-25T00:{index:02d}:00+00:00"),
            )
        conn.commit()


def test_read_only_query_pages_select_results(tmp_path: Path) -> None:
    db_path = tmp_path / "state.sqlite"
    _seed_db(db_path)

    result = run_read_only_query(
        "select id, status from runs order by created_at desc",
        db_path=db_path,
        page_request=PageRequest(page=1, limit=20),
    )

    assert result.columns == ["id", "status"]
    assert len(result.rows) == 20
    assert result.rows[0]["id"] == "run-24"
    assert result.pagination.has_more is True
    assert result.pagination.next_page == 2


@pytest.mark.parametrize("table", ["message_todos", "message_keeps"])
def test_newer_message_marks_are_private_after_rollback(tmp_path: Path, table: str) -> None:
    path = tmp_path / "state.sqlite"
    with sqlite3.connect(path) as conn:
        conn.execute(f"CREATE TABLE {table} (message_id TEXT)")
        conn.execute(f"INSERT INTO {table} VALUES ('private')")
    with pytest.raises(ReadOnlyQueryError, match="prohibited|authorized"):
        run_read_only_query(f"SELECT message_id FROM {table}", db_path=path, page_request=PageRequest())


def test_read_only_query_rejects_writes(tmp_path: Path) -> None:
    db_path = tmp_path / "state.sqlite"
    _seed_db(db_path)

    try:
        run_read_only_query("delete from runs", db_path=db_path, page_request=PageRequest())
    except ReadOnlyQueryError as exc:
        assert exc.code == "query_failed"
    else:
        raise AssertionError("write SQL should be rejected")

    with sqlite3.connect(db_path) as conn:
        assert conn.execute("select count(*) from runs").fetchone()[0] == 25


def test_read_only_query_allows_only_schema_pragmas(tmp_path: Path) -> None:
    db_path = tmp_path / "state.sqlite"
    _seed_db(db_path)

    for sql in ("PRAGMA table_info(runs)", "select name from pragma_table_info('runs')"):
        result = run_read_only_query(sql, db_path=db_path, page_request=PageRequest())
        assert [row["name"] for row in result.rows] == ["id", "status", "created_at"]

    for sql in ("pragma query_only = off", "pragma writable_schema = on", "select * from pragma_query_only"):
        try:
            run_read_only_query(sql, db_path=db_path, page_request=PageRequest())
        except ReadOnlyQueryError as exc:
            assert exc.code == "query_failed"
            assert exc.hint.startswith("Only schema PRAGMAs are allowed")
        else:
            raise AssertionError(f"{sql!r} should be rejected")


def test_read_only_query_rejects_multiple_statements(tmp_path: Path) -> None:
    db_path = tmp_path / "state.sqlite"
    _seed_db(db_path)

    with pytest.raises(ReadOnlyQueryError, match="one statement") as exc_info:
        run_read_only_query("select 1; select 2", db_path=db_path, page_request=PageRequest())
    assert exc_info.value.code == "query_failed"


def test_read_only_query_notes_tool_results_view_for_agent_events(tmp_path: Path) -> None:
    db_path = tmp_path / "state.sqlite"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "create table agent_events (id text primary key, session_id text, event_type text, content_json text)"
        )
        conn.execute(
            "insert into agent_events values ('ev1', 'ses1', 'tool_result', '{\"content_blob_ref\":\"abc\"}')"
        )
        conn.commit()

    res = run_read_only_query(
        "select id from agent_events where event_type = 'tool_result'",
        db_path=db_path,
        page_request=PageRequest(),
    )
    assert res.note is not None
    assert "tool_results" in res.note

    other = run_read_only_query(
        "select id from agent_events where event_type = 'tool_call'",
        db_path=db_path,
        page_request=PageRequest(),
    )
    assert other.note is None


def test_read_only_query_wall_clock_timeout_and_leading_filter_hints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from storage import read_only_query

    db_path = tmp_path / "state.sqlite"
    with sqlite3.connect(db_path) as conn:
        conn.execute("create table messages (id text primary key, session_id text, author text, scope_id text, created_at text)")
        conn.executemany(
            "insert into messages values (?, ?, 'user', 'sc1', '2027-01-02T00:00:00Z')",
            [(f"m{i}", f"s{i % 10}") for i in range(4000)],
        )
        conn.commit()

    # Deterministic monotonic clock: starts at 100.0, jumps past the 30s deadline on the second read (inside progress()).
    ticks = iter([100.0, 130.5, 131.0, 132.0])
    monkeypatch.setattr(read_only_query.time, "monotonic", lambda: next(ticks, 140.0))

    with pytest.raises(ReadOnlyQueryError, match=r"Query timed out after 30s\.") as exc_info:
        run_read_only_query(
            "SELECT COUNT(*) AS n FROM messages WHERE created_at >= '2027-01-02T00:00:00Z'",
            db_path=db_path,
            page_request=None,
        )
    assert exc_info.value.code == "query_timeout"
    assert exc_info.value.hint is not None
    assert "messages has no standalone index on created_at" in exc_info.value.hint
    assert "Find the session_id in digests first" in exc_info.value.hint
    assert "author IN ('user','agent','system','harness') AND created_at" in exc_info.value.hint
    assert "session_id" in exc_info.value.hint

    # Explicit timeout_seconds=None disables the wall-clock deadline (still bounded by step_limit).
    result = run_read_only_query(
        "SELECT COUNT(*) AS n FROM messages WHERE created_at >= '2027-01-02T00:00:00Z'",
        db_path=db_path,
        page_request=None,
        timeout_seconds=None,
    )
    assert result.rows == [{"n": 4000}]


def test_read_only_query_timeout_hint_covers_views_step_limit_and_cache_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json
    from types import SimpleNamespace
    from core.handlers import cache_metrics
    from storage.db import create_sqlite_engine
    from storage.models import metadata
    from storage.read_only_query import _interrupted_hint
    from vibe import cli_data_runs

    digests_hint = _interrupted_hint("SELECT * FROM digests WHERE text LIKE '%foo%'")
    assert "agent_name" in digests_hint
    assert "session_id" in digests_hint
    assert "Start from digests" not in digests_hint

    transcript_hint = _interrupted_hint("SELECT * FROM transcript WHERE text LIKE '%foo%'")
    assert "digests" in transcript_hint
    assert "session_id" in transcript_hint
    assert "topic's id goes in session_id" in transcript_hint
    assert "strftime('%Y-%m-%dT%H:%M:%S', 'now', '-1 hour')" in transcript_hint
    assert "topic = " not in transcript_hint

    tool_calls_hint = _interrupted_hint("SELECT * FROM tool_calls WHERE name = 'bash'")
    assert "session_id" in tool_calls_hint
    assert "event_type" not in tool_calls_hint

    events_hint = _interrupted_hint("SELECT * FROM agent_events WHERE event_type = 'tool_call'")
    assert "created_at >= '...'" in events_hint
    assert "session_id" in events_hint

    turns_hint = _interrupted_hint("SELECT * FROM turns WHERE outcome = 'done'")
    assert "turn_id = '...'" in turns_hint
    assert " or id = " not in turns_hint

    session_turns_hint = _interrupted_hint("SELECT * FROM session_turns WHERE terminal_outcome = 'done'")
    assert "id = '...'" in session_turns_hint

    generic_hint = _interrupted_hint("WITH RECURSIVE c(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM c) SELECT x FROM c")
    assert "leading indexed filter" in generic_hint

    # Execute every hinted filter against a real schema built from storage.models.metadata
    # and verify none fail with 'no such column' and all use indexed plans.
    real_db = tmp_path / "real_schema.sqlite"
    engine = create_sqlite_engine(real_db)
    try:
        metadata.create_all(engine)
    finally:
        engine.dispose()

    hinted_queries = [
        ("messages by session_id", "SELECT id FROM messages WHERE session_id = 'ses_1' LIMIT 5"),
        ("messages by author+created_at", "SELECT COUNT(*) FROM messages WHERE author IN ('user','agent','system','harness') AND created_at >= '2027-01-02T00:00:00Z'"),
        ("messages by scope_id+created_at", "SELECT id FROM messages WHERE scope_id = 'sc_1' AND created_at >= '2027-01-02T00:00:00Z' LIMIT 5"),
        ("transcript by session_id", "SELECT message_id FROM transcript WHERE session_id = 'top_1' LIMIT 5"),
        ("transcript by recent at", "SELECT message_id FROM transcript WHERE at >= '2027-01-02T00:00:00Z' ORDER BY at LIMIT 5"),
        ("tool_calls by session_id", "SELECT id FROM tool_calls WHERE session_id = 'ses_1' LIMIT 5"),
        ("agent_events by created_at", "SELECT id FROM agent_events WHERE created_at >= '2027-01-02T00:00:00Z' LIMIT 5"),
        ("tool_results by session_id", "SELECT id FROM tool_results WHERE session_id = 'ses_1' LIMIT 5"),
        ("turns by turn_id", "SELECT turn_id FROM turns WHERE turn_id = 't_1' LIMIT 5"),
        ("session_turns by id", "SELECT id FROM session_turns WHERE id = 't_1' LIMIT 5"),
        ("agent_runs by status", "SELECT id FROM agent_runs WHERE status = 'running' LIMIT 5"),
    ]
    for label, sql in hinted_queries:
        res = run_read_only_query(sql, db_path=real_db, page_request=None)
        assert isinstance(res.rows, list), label
        plan = run_read_only_query("EXPLAIN QUERY PLAN " + sql, db_path=real_db, page_request=None).rows
        details = " ".join(str(r.get("detail", "")) for r in plan)
        assert "SEARCH" in details or "INDEX" in details, f"{label} plan had no index seek: {details}"

    # Verify the ISO-8601 'T' time-window filter excludes an earlier row from the SAME UTC day (>1h ago)
    # while keeping a row inside the last hour (unlike datetime('now','-1 hour') whose space sorts before 'T').
    from datetime import datetime, timedelta, timezone

    now_utc = datetime.now(timezone.utc)
    same_day_recent = "2026-06-15T15:30:00Z"
    same_day_earlier = "2026-06-15T13:00:00Z"
    with sqlite3.connect(real_db) as conn:
        conn.execute(
            "INSERT INTO agent_sessions (id, agent_backend, agent_variant, session_anchor, native_session_id, status, metadata_json, created_at, updated_at, last_active_at) "
            "VALUES ('ses_iso', 'vibey', 'default', 'anchor_iso', 'ses_iso', 'active', '{}', '2026-06-15T00:00:00Z', '2026-06-15T00:00:00Z', '2026-06-15T15:30:00Z')"
        )
        for mid, ts in (
            ("m_recent", (now_utc - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")),
            ("m_old_live", (now_utc - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")),
            ("m_fixed_recent", same_day_recent),
            ("m_fixed_earlier", same_day_earlier),
        ):
            conn.execute(
                "INSERT INTO messages (id, session_id, platform, author, type, source, content_text, created_at, updated_at, metadata_json, content_json) "
                "VALUES (?, 'ses_iso', 'avibe', 'user', 'user', 'user', 'watch list test', ?, ?, '{}', '{}')",
                (mid, ts, ts),
            )
        conn.commit()
    fixed_rows = run_read_only_query(
        "SELECT message_id FROM transcript "
        "WHERE at >= strftime('%Y-%m-%dT%H:%M:%S', '2026-06-15T15:40:00Z', '-1 hour') "
        "AND at <= '2026-06-15T15:40:00Z' AND text LIKE '%watch list%' ORDER BY at DESC",
        db_path=real_db,
        page_request=None,
    ).rows
    assert [r["message_id"] for r in fixed_rows] == ["m_fixed_recent"]
    # Contrast: datetime(...) with a space would have wrongly returned m_fixed_earlier from the same day.
    broken_space_rows = run_read_only_query(
        "SELECT message_id FROM transcript "
        "WHERE at >= datetime('2026-06-15T15:40:00Z', '-1 hour') "
        "AND at <= '2026-06-15T15:40:00Z' AND text LIKE '%watch list%' ORDER BY at DESC",
        db_path=real_db,
        page_request=None,
    ).rows
    assert [r["message_id"] for r in broken_space_rows] == ["m_fixed_recent", "m_fixed_earlier"]
    live_rows = run_read_only_query(
        "SELECT message_id FROM transcript "
        "WHERE at >= strftime('%Y-%m-%dT%H:%M:%S', 'now', '-1 hour') "
        "AND text LIKE '%watch list%' ORDER BY at DESC",
        db_path=real_db,
        page_request=None,
    ).rows
    live_ids = {r["message_id"] for r in live_rows}
    assert "m_recent" in live_ids
    assert "m_old_live" not in live_ids

    # Verify step-limit interruption and invalid timeout validation before monkeypatching _query.
    db_path = tmp_path / "state.sqlite"
    _seed_db(db_path)
    with pytest.raises(ReadOnlyQueryError) as exc_info:
        run_read_only_query(
            "WITH RECURSIVE c(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM c WHERE x < 1000000) SELECT COUNT(*) FROM c",
            db_path=db_path,
            page_request=None,
            step_limit=2,
            timeout_seconds=None,
        )
    assert exc_info.value.code == "query_interrupted"
    assert exc_info.value.hint is not None
    assert "leading indexed filter" in exc_info.value.hint

    for bad in (0, -1, float("nan"), float("inf"), True):
        with pytest.raises(ValueError, match="timeout_seconds"):
            run_read_only_query("SELECT 1", db_path=db_path, page_request=None, timeout_seconds=bad)  # type: ignore[arg-type]

    # Verify cache_metrics.report passes its explicit finite timeout (30s) to _query,
    # and cmd_data_cache replaces SQL advice with CLI-flag advice on query_timeout.
    seen_timeouts: list[float | None] = []

    def _fake_query(_sql, **kwargs):
        seen_timeouts.append(kwargs.get("timeout_seconds"))
        raise ReadOnlyQueryError("Query timed out after 30s.", code="query_timeout", hint="SQL hint")

    monkeypatch.setattr("storage.read_only_query._query", _fake_query)
    args = SimpleNamespace(since="7d", until=None, session_id=None, model=None, creation_window=False, lookback_hours=None, print_sql=False)
    assert cli_data_runs.cmd_data_cache(args) == 1
    assert seen_timeouts == [cache_metrics.CACHE_REPORT_TIMEOUT_SECONDS]
    captured = capsys.readouterr()
    out = json.loads(captured.err or captured.out)
    assert out["code"] == "query_timeout"
    assert "--session-id <id>" in out["hint"]
    assert "--creation-window" in out["hint"]
    assert "whatever --since or --model says" in out["hint"]
    assert "SELECT" not in out["hint"]
