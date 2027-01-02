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

    # Deterministic monotonic clock: starts at 100.0, jumps past the 10s deadline on the second read (inside progress()).
    ticks = iter([100.0, 110.5, 111.0, 112.0])
    monkeypatch.setattr(read_only_query.time, "monotonic", lambda: next(ticks, 120.0))

    with pytest.raises(ReadOnlyQueryError, match=r"Query timed out after 10s\.") as exc_info:
        run_read_only_query(
            "SELECT COUNT(*) AS n FROM messages WHERE created_at >= '2027-01-02T00:00:00Z'",
            db_path=db_path,
            page_request=None,
        )
    assert exc_info.value.code == "query_timeout"
    assert exc_info.value.hint is not None
    assert "messages has no standalone index on created_at" in exc_info.value.hint
    assert "author IN ('user','agent','system') AND created_at" in exc_info.value.hint
    assert "session_id" in exc_info.value.hint

    # Explicit timeout_seconds=None disables the wall-clock deadline (still bounded by step_limit).
    result = run_read_only_query(
        "SELECT COUNT(*) AS n FROM messages WHERE created_at >= '2027-01-02T00:00:00Z'",
        db_path=db_path,
        page_request=None,
        timeout_seconds=None,
    )
    assert result.rows == [{"n": 4000}]


def test_read_only_query_timeout_hint_covers_transcript_and_step_limit(tmp_path: Path) -> None:
    from storage.read_only_query import _interrupted_hint

    transcript_hint = _interrupted_hint("SELECT * FROM transcript WHERE text LIKE '%foo%'")
    assert "session_id" in transcript_hint
    assert "topic" in transcript_hint
    assert "LIKE" in transcript_hint

    events_hint = _interrupted_hint("SELECT * FROM tool_calls WHERE name = 'bash'")
    assert "session_id" in events_hint
    assert "event_type" in events_hint

    generic_hint = _interrupted_hint("WITH RECURSIVE c(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM c) SELECT x FROM c")
    assert "leading indexed filter" in generic_hint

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
