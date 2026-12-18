"""Query-plan, parity, and additive no-copy migration proofs for hot SQLite indexes."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3

from alembic import command
import pytest
from sqlalchemy import case, event, func, literal, or_, select
from sqlalchemy.dialects import sqlite as sqlite_dialect

from core.handlers.cache_metrics import report as cache_report
from storage import (
    agent_events_retention,
    live_activity_service,
    migrations,
    skill_observability,
    vault_service,
    workbench_sessions_service,
)
from storage.background import SQLiteBackgroundTaskStore
from storage.cache_metrics import CACHE_VIEWS, cache_observation, upload_receipts
from storage.db import create_sqlite_engine, dispose_cached_sqlite_engines
from storage.migration_policy import classify_migration
from storage.models import agent_events, agent_runs, metadata, session_turns, vault_requests
from storage.read_only_query import run_read_only_query
from vibe.authorization import instance_owner_context

pytestmark = pytest.mark.no_sqlite_template

PARENT_REVISION = "20261201_0107"
INDEX_REVISION = "20261209_0108"
MIGRATION_FILE = (
    Path(__file__).resolve().parents[1]
    / "storage"
    / "alembic"
    / "versions"
    / "20261209_0108_sqlite_hot_query_indexes.py"
)
NEW_INDEXES: dict[str, tuple[str, list[str]]] = {
    "ix_agent_events_created_visibility_type": (
        "agent_events",
        ["created_at", "visibility", "event_type"],
    ),
    "ix_messages_author_type_created_context": (
        "messages",
        ["author", "type", "created_at", "context_seq"],
    ),
    "ix_vault_audit_secret_event_ts_id": (
        "vault_audit",
        ["secret_name", "event", "ts", "id"],
    ),
    "ix_agent_runs_definition_type_updated_id": (
        "agent_runs",
        ["definition_id", "run_type", "updated_at", "id"],
    ),
    "ix_vault_requests_status_expires": (
        "vault_requests",
        ["status", "expires_at"],
    ),
}


def _explain(conn: sqlite3.Connection, sql: str) -> list[str]:
    return [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql)]


def _compile_sqlite(stmt) -> str:
    return str(stmt.compile(dialect=sqlite_dialect.dialect(), compile_kwargs={"literal_binds": True}))


def _register_cache_views(conn: sqlite3.Connection) -> None:
    conn.create_function("cache_observation", 8, cache_observation, deterministic=True)
    conn.create_function("upload_receipts", 1, upload_receipts, deterministic=True)
    conn.create_function("cache_valuation", 4, lambda *_: "{}", deterministic=True)
    for name, sql in CACHE_VIEWS.items():
        conn.execute(f"CREATE TEMP VIEW {name} AS {sql}")


def _seed_parity_fixture(db_path: Path) -> None:
    cache_payload = {
        "version": 1,
        "started_at": 1790812860,
        "provider": "anthropic",
        "protocol": "anthropic",
        "model": "claude-test",
        "lifetime_s": 300,
        "idle_s": 10,
        "expected_read": 100,
        "expected_read_basis": "reported_input",
        "reusable_tokens": 100,
        "previous_input_tokens": 100,
        "writes_by_ttl": {"5m": 10},
        "cache_write_basis": "reported",
        "successful_wires": [
            {"body_bytes": 512, "source_id": "src_fixture001", "source_kind": "subscription"}
        ],
        "causes": [],
    }
    usage_payload = {
        "input_tokens": 5,
        "output_tokens": 12,
        "cache_read_tokens": 100,
        "cache_write_tokens": 10,
    }
    msg_body = {
        "model": {
            "version": 1,
            "cache": cache_payload,
            "message": {
                "role": "assistant",
                "content": [],
                "origin": {"provider": "anthropic", "api": "anthropic", "model": "claude-test"},
                "stop_reason": "stop",
                "usage": usage_payload,
            },
        }
    }
    with closing(sqlite3.connect(db_path)) as conn, conn:
        for sid in ("ses-target", "ses-delivery", "ses-other", "ses-starting"):
            conn.execute(
                "INSERT INTO agent_sessions (id, agent_backend, agent_variant, session_anchor, "
                "native_session_id, status, metadata_json, created_at, updated_at, last_active_at, "
                "title, agent_name) VALUES (?, 'vibey', 'default', ?, '', 'active', '{}', "
                "'2026-10-01T00:00:00Z', '2026-10-01T00:00:00Z', '2026-10-01T00:00:00Z', ?, 'vibey')",
                (sid, sid, sid),
            )
        conn.executemany(
            "INSERT INTO messages (id, session_id, platform, author, type, content_text, content_json, "
            "metadata_json, created_at, updated_at, context_seq) VALUES (?, ?, 'avibe', ?, ?, '', ?, '{}', ?, ?, ?)",
            [
                ("m-in-window", "ses-target", "agent", "result", json.dumps(msg_body), "2026-10-01T00:01:00Z", "2026-10-01T00:01:00Z", 1),
                ("m-malformed", "ses-target", "agent", "result", "{not-json", "2026-10-01T00:02:00Z", "2026-10-01T00:02:00Z", 2),
                ("m-null-seq", "ses-target", "agent", "result", json.dumps(msg_body), "2026-10-01T00:03:00Z", "2026-10-01T00:03:00Z", None),
                ("m-old", "ses-other", "agent", "result", json.dumps(msg_body), "2026-09-01T00:01:00Z", "2026-09-01T00:01:00Z", 1),
            ],
        )
        conn.executemany(
            "INSERT INTO agent_events (id, session_id, platform, event_type, visibility, content_json, "
            "metadata_json, created_at, updated_at) VALUES (?, ?, 'avibe', ?, ?, ?, '{}', ?, ?)",
            [
                (
                    "ev-attempt",
                    "ses-target",
                    "model_attempt",
                    "audit",
                    json.dumps({"cache": cache_payload, "usage": usage_payload}),
                    "2026-10-01T00:01:30Z",
                    "2026-10-01T00:01:30Z",
                ),
                (
                    "ev-bot-handle",
                    None,
                    "bot_handle_request",
                    "audit",
                    json.dumps({"cache": {"version": 1, "successful_wires": cache_payload["successful_wires"]}}),
                    "2026-10-01T00:01:45Z",
                    "2026-10-01T00:01:45Z",
                ),
                (
                    "ev-fork",
                    "ses-target",
                    "fork_turn",
                    "audit",
                    json.dumps({"cache_attempts": [{"cache": cache_payload, "usage": usage_payload}]}),
                    "2026-10-01T00:02:30Z",
                    "2026-10-01T00:02:30Z",
                ),
                (
                    "ev-malformed",
                    "ses-target",
                    "model_attempt",
                    "audit",
                    "{broken",
                    "2026-10-01T00:02:45Z",
                    "2026-10-01T00:02:45Z",
                ),
                (
                    "ev-prompt",
                    "ses-target",
                    "prompt.applied",
                    "trace",
                    json.dumps({"tier": 1, "wait_s": 0.5}),
                    "2026-10-01T00:03:00Z",
                    "2026-10-01T00:03:00Z",
                ),
                (
                    "ev-tool-noise",
                    "ses-other",
                    "tool_call",
                    "trace",
                    json.dumps({"tool": "bash"}),
                    "2026-09-15T00:00:00Z",
                    "2026-09-15T00:00:00Z",
                ),
            ],
        )
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.executemany(
            "INSERT INTO session_turns (id, session_id, initial_delivery_id, state, backend, "
            "start_attempt_id, start_receipt_outcome, dispatch_text, dispatch_sha256, "
            "terminal_outcome, terminal_at, created_at, updated_at, started_at) "
            "VALUES (?, ?, ?, ?, 'vibey', ?, ?, 'hi', 'sha', ?, ?, ?, ?, ?)",
            [
                ("turn-old", "ses-target", "del-old", "terminal", "att-old", "accepted", "completed", "2026-10-01T00:00:10Z", "2026-10-01T00:00:00Z", "2026-10-01T00:00:10Z", "2026-10-01T00:00:00Z"),
                ("turn-active-target", "ses-target", "del-t", "active", "att-t", "accepted", None, None, "2026-10-01T00:05:00Z", "2026-10-01T00:05:00Z", "2026-10-01T00:05:00Z"),
                ("turn-active-delivery", "ses-delivery", "del-d", "active", "att-d", "accepted", None, None, "2026-10-01T00:05:00Z", "2026-10-01T00:05:00Z", "2026-10-01T00:05:00Z"),
                ("turn-active-other", "ses-other", "del-o", "active", "att-o", "accepted", None, None, "2026-10-01T00:05:00Z", "2026-10-01T00:05:00Z", "2026-10-01T00:05:00Z"),
                ("turn-starting", "ses-starting", "del-s", "starting", "att-s", None, None, None, "2026-10-01T00:05:00Z", "2026-10-01T00:05:00Z", "2026-10-01T00:05:00Z"),
            ],
        )
        conn.executemany(
            "INSERT INTO vault_requests (id, request_type, secret_name, requester, delivery, status, created_at, expires_at) "
            "VALUES (?, 'access', 'API_KEY', ?, ?, ?, ?, ?)",
            [
                ("vr-malformed", "{bad-json", "{also-bad", "pending", "2026-10-01T00:01:00Z", "2026-10-08T00:01:00Z"),
                ("vr-scalar", '"not-an-object"', "123", "pending", "2026-10-01T00:01:30Z", "2026-10-08T00:01:30Z"),
                ("vr-requester", json.dumps({"session_id": "ses-target"}), None, "pending", "2026-10-01T00:02:00Z", "2026-10-08T00:00:30Z"),
                ("vr-delivery", None, json.dumps({"session_id": "ses-delivery"}), "pending", "2026-10-01T00:02:30Z", "2026-10-08T00:02:00Z"),
                ("vr-fulfilled", json.dumps({"session_id": "ses-other"}), None, "fulfilled", "2026-10-01T00:00:00Z", "2026-10-07T00:00:00Z"),
            ],
        )
        tombstone = {
            "_resource_access_snapshot": {
                "version": 1,
                "resources": [{"name": "API_KEY", "resource_id": "sec_1", "policy": {"access_level": "private"}}],
            }
        }
        conn.executemany(
            "INSERT INTO vault_audit (id, ts, event, secret_name, requester, delivery) VALUES (?, ?, ?, ?, '{}', ?)",
            [
                ("va-del-old", "2026-10-01T00:00:01Z", "deleted", "API_KEY", json.dumps(tombstone)),
                ("va-use-1", "2026-10-01T00:01:00Z", "delivered", "API_KEY", "{}"),
                ("va-use-2", "2026-10-01T00:02:00Z", "delivered", "API_KEY", "{}"),
            ],
        )
        conn.executemany(
            "INSERT INTO agent_runs (id, definition_id, run_type, status, created_at, updated_at, metadata_json) "
            "VALUES (?, 'def-watch-1', ?, ?, ?, ?, '{}')",
            [
                ("run-w1", "watch", "succeeded", "2026-10-01T00:01:00Z", "2026-10-01T00:01:00Z"),
                ("run-rt-old", "watch_runtime", "failed", "2026-10-01T00:02:00Z", "2026-10-01T00:02:00Z"),
                ("run-rt-new", "watch_runtime", "running", "2026-10-01T00:03:00Z", "2026-10-01T00:03:00Z"),
            ],
        )


_JOB_INDEX = "ix_run_definitions_unreleased_job_watch"
_OWNER_INDEX = "ix_run_definitions_job_owner"
_INSERT_WATCH = (
    "INSERT INTO run_definitions (id, definition_type, enabled, created_at, updated_at, metadata_json) "
    "VALUES (?, 'watch', 0, '2026-12-17', '2026-12-17', ?)"
)


def test_unreleased_job_watch_plans_and_malformed_writes(tmp_path: Path) -> None:
    path = tmp_path / "watch.sqlite"
    migrations.run_migrations(path)
    with closing(sqlite3.connect(path)) as db, db:
        db.executemany(_INSERT_WATCH, [
            ("b", '{"watch_target":{"kind":"job","job_id":"two"}}'),
            ("a", '{"watch_target":{"kind":"job","job_id":"one","released_at":null}}'),
            ("released", '{"watch_target":{"kind":"job","job_id":"old","released_at":"yesterday"}}'),
            ("plain", '{}'),
            ("broken", '{bad'),
            ("changed", '{"watch_target":{"kind":"job","job_id":"gone"}}'),
        ])
        db.execute("UPDATE run_definitions SET metadata_json = 'broken' WHERE id = 'changed'")
        db.execute("UPDATE run_definitions SET deleted_at = 'today' WHERE id = 'a'")

    plans = []

    def explain(conn, cursor, statement, parameters, context, executemany):
        # Keep the actual binds: compiling with literal_binds could hide a broken index match.
        if "FROM run_definitions" in statement:
            plans.append([row[3] for row in cursor.execute("EXPLAIN QUERY PLAN " + statement, parameters)])

    with closing(SQLiteBackgroundTaskStore(path)) as store:
        event.listen(store.engine, "before_cursor_execute", explain)
        try:
            assert [row["id"] for row in store.list_job_watch_targets()] == ["a", "b"]
            assert store.unsettled_job_watches(["one", "old", "gone"]) == {"one"}
        finally:
            event.remove(store.engine, "before_cursor_execute", explain)
        assert store.find_job_watch("old") == "released"
    assert len(plans) == 2
    for plan in plans:
        assert any(_JOB_INDEX in step for step in plan), plan
    assert not any("TEMP B-TREE" in step for step in plans[0]), plans[0]


def test_job_watch_owner_seek_is_bounded_with_released_history(tmp_path: Path) -> None:
    path = tmp_path / "owners.sqlite"
    migrations.run_migrations(path)

    def historical_metadata(i: int) -> str:
        if i % 2:
            return json.dumps({"watch_target": {"kind": "job", "job_id": f"job{i}", "released_at": "then"}})
        return "{bad" if i % 10 == 0 else "{}"

    with closing(sqlite3.connect(path)) as db, db:
        db.executemany(_INSERT_WATCH, ((f"w{i}", historical_metadata(i)) for i in range(6000)))

    # Use the real lookup's SQL and binds: literal_binds would hide a matcher regression.
    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if "FROM run_definitions" in statement:
            statements.append((statement, parameters))

    with closing(SQLiteBackgroundTaskStore(path, read_only=True)) as store:
        event.listen(store.engine, "before_cursor_execute", capture)
        try:
            assert store.find_job_watch("job5999") == "w5999"
            assert store.find_job_watch("absent") is None
        finally:
            event.remove(store.engine, "before_cursor_execute", capture)
    assert len(statements) == 2
    with closing(sqlite3.connect(path)) as db:
        for analyzed in (False, True):
            if analyzed:
                db.execute("ANALYZE")
            for (sql, params), job_id in zip(statements, ("job5999", "absent")):
                assert params == (job_id,)
                plan = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + sql, params)]
                assert any(f"SEARCH run_definitions USING INDEX {_OWNER_INDEX} (<expr>=?)" in p for p in plan), plan
                assert not any("TEMP B-TREE" in p for p in plan), plan
                # Abort even a SEARCH that walks an unbounded slice of the expression index.
                db.set_progress_handler(lambda: 1, 200)
                try:
                    db.execute(sql, params).fetchall()
                finally:
                    db.set_progress_handler(None, 0)


def test_job_watch_owner_parity_across_upgrade_and_old_writes(tmp_path: Path) -> None:
    path = tmp_path / "adopt.sqlite"
    migrations.run_migrations(path, revision="20261217_0122")

    def job(value, **extra):
        return json.dumps({"watch_target": {"kind": "job", "job_id": value, **extra}})

    with closing(sqlite3.connect(path)) as db, db:
        db.executemany(_INSERT_WATCH, [
            ("live", job("live' OR 1=1 --")), ("paused", job("paused")), ("done", job("done")),
            ("removed", job("removed")), ("released", job("released", released_at="yesterday")),
            ("z", job("shared")), ("b", job("shared", released_at="then")), ("a", job("shared")),
            ("broken", "{bad"), ("scalar", "null"), ("array", "[]"), ("missing", "{}"),
            ("number", job(123)), ("empty", job("")), ("scheduled", job("not-watch")),
            ("other", '{"watch_target":{"kind":"other","job_id":"not-job"}}'),
        ])
        db.execute("UPDATE run_definitions SET enabled=1 WHERE id='live'")
        db.execute("UPDATE run_definitions SET retired_at='then', last_finished_at='then' WHERE id='done'")
        db.execute("UPDATE run_definitions SET deleted_at='then' WHERE id IN ('removed','b')")
        db.execute("UPDATE run_definitions SET created_at='2026-12-18' WHERE id='a'")
        db.execute("UPDATE run_definitions SET definition_type='scheduled' WHERE id='scheduled'")

    # The read-only predecessor path must return the same owners without installing an index.
    for upgraded in (False, True):
        if upgraded:
            command.upgrade(migrations.alembic_config(path), "20261218_0123")
            with closing(sqlite3.connect(path)) as db, db:
                db.executemany(_INSERT_WATCH, [("bad", "no JSON"), ("null", "null"), ("old", job("old"))])
                db.execute("UPDATE run_definitions SET metadata_json='{bad' WHERE id='old'")
                db.execute("UPDATE run_definitions SET metadata_json=? WHERE id='bad'", (job("new"),))
        with closing(SQLiteBackgroundTaskStore(path, read_only=True)) as store:
            assert store.find_job_watch("live' OR 1=1 --") == "live"
            for owner in ("paused", "done", "removed", "released"):
                assert store.find_job_watch(owner) == owner
            assert store.find_job_watch("shared") == "b"
            for invalid in ("not-watch", "not-job", "123", "", 123, None, "old"):
                assert store.find_job_watch(invalid) is None
            assert store.find_job_watch("new") == ("bad" if upgraded else None)

    # The shipped column is NOT NULL. Isolate the index on a nullable table
    # to exercise SQL NULL (as distinct from JSON null) without relaxing it.
    with closing(sqlite3.connect(path)) as db, closing(sqlite3.connect(":memory:")) as nullable:
        ddl = db.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (_OWNER_INDEX,)).fetchone()[0]
        nullable.execute("CREATE TABLE run_definitions(id, definition_type, enabled, created_at, updated_at, metadata_json)")
        nullable.execute(ddl)
        nullable.executemany(_INSERT_WATCH, [("empty", None), ("owner", job("active"))])
        nullable.execute("UPDATE run_definitions SET metadata_json=NULL WHERE id='owner'")
        assert nullable.execute("PRAGMA integrity_check").fetchone() == ("ok",)


@pytest.mark.parametrize(("parent", "revision", "index"), [
    ("20261216_0120", "20261217_0121", _JOB_INDEX),
    ("20261217_0122", "20261218_0123", _OWNER_INDEX),
])
def test_job_watch_index_matches_fresh_schema_and_round_trips(tmp_path: Path, parent, revision, index) -> None:
    ddl = "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?"
    engine = create_sqlite_engine(tmp_path / "fresh.sqlite")
    try:
        metadata.create_all(engine)
        with engine.connect() as conn:
            fresh = conn.exec_driver_sql(ddl, (index,)).scalar_one()
    finally:
        engine.dispose()

    path = tmp_path / "upgrade.sqlite"
    migrations.run_migrations(path, revision=parent)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(_INSERT_WATCH, ("legacy", "{bad"))
        db.execute(_INSERT_WATCH, ("owned", '{"watch_target":{"kind":"job","job_id":"live"}}'))
    assert migrations.preflight_database(path, revision=revision).backup_omitted
    cfg = migrations.alembic_config(path)
    for target in (revision, parent, revision):
        if target == parent:
            command.downgrade(cfg, target)
        else:
            command.upgrade(cfg, target)
        with closing(sqlite3.connect(path)) as db:
            assert db.execute(ddl, (index,)).fetchone() == (None if target == parent else (fresh,))
            assert db.execute("SELECT metadata_json FROM run_definitions WHERE id = 'legacy'").fetchone() == ("{bad",)
        if target == parent:
            # A read-only caller cannot install the index on a pre-upgrade database.
            with closing(SQLiteBackgroundTaskStore(path, read_only=True)) as store:
                assert [row["id"] for row in store.list_job_watch_targets()] == ["owned"]
                assert store.unsettled_job_watches(["live"]) == {"live"}
                assert store.find_job_watch("live") == "owned"


def test_migration_is_mechanically_additive_and_no_copy_on_epoch_four(tmp_path: Path) -> None:
    classification = classify_migration(MIGRATION_FILE)
    assert classification.declared == "additive"
    assert classification.permitted == "additive", classification.reason

    db_path = tmp_path / "state" / "vibe.sqlite"
    migrations.run_migrations(db_path, revision=PARENT_REVISION)
    dispose_cached_sqlite_engines(db_path)

    decision = migrations.preflight_database(db_path, revision=INDEX_REVISION)
    assert decision.backup_omitted is True
    assert decision.compatibility_epoch == 4

    migrations.run_migrations(db_path, revision=INDEX_REVISION)
    assert not (db_path.parent / "backups").exists()
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [(INDEX_REVISION,)]
        assert conn.execute("SELECT value_json FROM state_meta WHERE key = 'compatibility_epoch'").fetchone() == ("4",)


def test_upgrade_downgrade_reupgrade_preserves_data_and_indexes(tmp_path: Path) -> None:
    db_path = tmp_path / "roundtrip.sqlite"
    migrations.run_migrations(db_path, revision=INDEX_REVISION)
    _seed_parity_fixture(db_path)
    cfg = migrations.alembic_config(db_path)

    def _index_columns(conn: sqlite3.Connection, name: str) -> list[str]:
        return [row[2] for row in conn.execute(f"PRAGMA index_info({name})")]

    for target_rev, present in [(PARENT_REVISION, False), (INDEX_REVISION, True)]:
        (command.upgrade if present else command.downgrade)(cfg, target_rev)
        with closing(sqlite3.connect(db_path)) as conn:
            assert conn.execute("SELECT count(*) FROM messages").fetchone() == (4,)
            assert conn.execute("SELECT count(*) FROM agent_events").fetchone() == (6,)
            assert conn.execute("SELECT count(*) FROM vault_audit").fetchone() == (3,)
            assert conn.execute("SELECT count(*) FROM vault_requests").fetchone() == (5,)
            for index_name, (_table, expected_cols) in NEW_INDEXES.items():
                assert _index_columns(conn, index_name) == (expected_cols if present else [])


def test_explain_query_plan_uses_indexed_search_without_hijacking_existing_indexes(tmp_path: Path) -> None:
    db_path = tmp_path / "plans.sqlite"
    migrations.run_migrations(db_path, revision=INDEX_REVISION)
    _seed_parity_fixture(db_path)

    with closing(sqlite3.connect(db_path)) as conn:
        _register_cache_views(conn)

        # 1. Time-windowed request_uploads: all three _cache_rows legs use SEARCH ... USING INDEX.
        plan_uploads_window = _explain(
            conn,
            "SELECT * FROM request_uploads WHERE at >= '2026-10-01T00:00:00Z' AND at < '2026-10-02T00:00:00Z'",
        )
        assert any(
            "SEARCH m USING INDEX ix_messages_author_type_created_context" in line
            and "created_at>? AND created_at<?" in line
            for line in plan_uploads_window
        ), plan_uploads_window
        assert sum(
            "SEARCH a USING INDEX ix_agent_events_created_visibility_type" in line
            and "created_at>? AND created_at<?" in line
            for line in plan_uploads_window
        ) == 2, plan_uploads_window
        assert not any(line.startswith(("SCAN m", "SCAN a")) for line in plan_uploads_window), plan_uploads_window

        # 2. Session-scoped request_uploads & cache_requests: all three legs use SEARCH.
        for sql in (
            "SELECT * FROM request_uploads WHERE session_id = 'ses-target'",
            "SELECT * FROM cache_requests WHERE session_id = 'ses-target'",
        ):
            plan_session = _explain(conn, sql)
            assert not any(line.startswith(("SCAN m", "SCAN a")) for line in plan_session), plan_session
            assert sum(line.startswith(("SEARCH m USING INDEX", "SEARCH a USING INDEX")) for line in plan_session) == 3

        # 3. Prompt freshness events query in core/handlers/cache_metrics.py.
        plan_prompt = _explain(
            conn,
            "SELECT session_id, event_type, created_at, content_json FROM agent_events "
            "WHERE event_type IN ('prompt.pending', 'prompt.applied') "
            "AND created_at >= '2026-10-01T00:00:00Z' AND created_at < '2026-10-02T00:00:00Z'",
        )
        assert any(
            "SEARCH agent_events USING INDEX ix_agent_events_created_visibility_type" in line
            and "created_at>? AND created_at<?" in line
            for line in plan_prompt
        ), plan_prompt
        assert not any(line.startswith("SCAN agent_events") for line in plan_prompt), plan_prompt

        # 4. Existing partial indexes on agent_events remain unhijacked (skill & trace retention).
        plan_skill = _explain(
            conn,
            "SELECT id FROM agent_events WHERE "
            + str(skill_observability.SKILL_TRACE_FILTER)
            + " AND datetime(created_at) IS NOT NULL AND created_at < '2026-10-02T00:00:00Z' LIMIT 1000",
        )
        assert any("ix_agent_events_skill_created_id" in line for line in plan_skill), plan_skill
        plan_trace = _explain(
            conn,
            _compile_sqlite(
                select(agent_events.c.id).where(agent_events_retention.eligible_filter("2026-10-02T00:00:00Z"))
            ),
        )
        assert any("ix_agent_events_trace_retention" in line for line in plan_trace), plan_trace

        # 5. vault_audit deleted tombstone lookup: covering index, zero TEMP B-TREE.
        plan_audit = _explain(
            conn,
            "SELECT id FROM vault_audit WHERE secret_name = 'API_KEY' AND event = 'deleted' "
            "ORDER BY ts DESC, id DESC LIMIT 1",
        )
        assert any("SEARCH vault_audit USING COVERING INDEX ix_vault_audit_secret_event_ts_id" in line for line in plan_audit), plan_audit
        assert not any("TEMP B-TREE" in line for line in plan_audit), plan_audit

        # 6. agent_runs watch_runtime status lookup: index seek with zero TEMP B-TREE.
        plan_watch_rt = _explain(
            conn,
            "SELECT status FROM agent_runs WHERE run_type = 'watch_runtime' AND definition_id = 'def-watch-1' "
            "ORDER BY updated_at DESC, id DESC LIMIT 1",
        )
        assert any(
            "SEARCH agent_runs USING INDEX ix_agent_runs_definition_type_updated_id" in line
            for line in plan_watch_rt
        ), plan_watch_rt
        assert not any("TEMP B-TREE" in line for line in plan_watch_rt), plan_watch_rt

        # 7. live_activity_service and workbench _open_turn_for_session use live-only partial indexes.
        live_turn_stmt = select(session_turns).where(
            session_turns.c.session_id == "ses-target",
            session_turns.c.state.in_(
                [literal("starting", literal_execute=True), literal("active", literal_execute=True)]
            ),
        )
        plan_live_turn = _explain(conn, _compile_sqlite(live_turn_stmt))
        assert any(
            "SEARCH session_turns USING INDEX uq_session_turns_live_session (session_id=?)" in line
            for line in plan_live_turn
        ), plan_live_turn

        plan_open_turn = _explain(
            conn, _compile_sqlite(workbench_sessions_service._open_turn_for_session("ses-target"))
        )
        assert any("uq_session_turns_live_session" in line for line in plan_open_turn), plan_open_turn
        assert any("uq_session_turns_waiting_successor" in line for line in plan_open_turn), plan_open_turn

        # 8. live_activity_service vault_requests pending lookup: indexed search (zero SCAN).
        vault_stmt = (
            select(vault_requests.c.id)
            .where(
                vault_requests.c.status == "pending",
                or_(
                    case(
                        (
                            func.json_valid(vault_requests.c.requester) == 1,
                            func.json_extract(vault_requests.c.requester, "$.session_id"),
                        )
                    ) == "ses-target",
                    case(
                        (
                            func.json_valid(vault_requests.c.delivery) == 1,
                            func.json_extract(vault_requests.c.delivery, "$.session_id"),
                        )
                    ) == "ses-target",
                ),
            )
            .limit(1)
        )
        plan_vault_pending = _explain(conn, _compile_sqlite(vault_stmt))
        assert any("SEARCH vault_requests USING INDEX" in line for line in plan_vault_pending), plan_vault_pending
        assert not any(line.startswith("SCAN vault_requests") for line in plan_vault_pending), plan_vault_pending

        # 9. vault_requests pending next expiry: covering index, zero TEMP B-TREE.
        plan_vault_exp = _explain(
            conn,
            "SELECT expires_at FROM vault_requests WHERE status = 'pending' AND expires_at IS NOT NULL "
            "ORDER BY expires_at LIMIT 1",
        )
        assert any(
            "SEARCH vault_requests USING COVERING INDEX ix_vault_requests_status_expires" in line
            for line in plan_vault_exp
        ), plan_vault_exp
        assert not any("TEMP B-TREE" in line for line in plan_vault_exp), plan_vault_exp


def test_result_parity_before_and_after_indexes_with_malformed_json_edges(tmp_path: Path) -> None:
    db_path = tmp_path / "parity.sqlite"
    migrations.run_migrations(db_path, revision=PARENT_REVISION)
    _seed_parity_fixture(db_path)

    since = datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc)
    until = datetime(2026, 10, 2, 0, 0, tzinfo=timezone.utc)
    now_ts = int(since.timestamp()) + 600

    def _collect_results() -> dict[str, object]:
        engine = create_sqlite_engine(db_path)
        try:
            with engine.connect() as conn:
                snapshots = {
                    sid: live_activity_service.snapshot(conn, sid, now_ts, pending_question=False)
                    for sid in ("ses-target", "ses-delivery", "ses-other", "ses-starting")
                }
                open_turns = {
                    sid: conn.execute(workbench_sessions_service._open_turn_for_session(sid)).first() is not None
                    for sid in ("ses-target", "ses-starting")
                }
                tombstone = vault_service._deleted_audit_policy_snapshot(conn, "API_KEY", tombstone_policies={})
                watch_rt = conn.execute(
                    select(agent_runs.c.status)
                    .where(agent_runs.c.run_type == "watch_runtime", agent_runs.c.definition_id == "def-watch-1")
                    .order_by(agent_runs.c.updated_at.desc(), agent_runs.c.id.desc())
                    .limit(1)
                ).scalar_one_or_none()
                next_expiry = conn.execute(
                    select(vault_requests.c.expires_at)
                    .where(vault_requests.c.status == "pending", vault_requests.c.expires_at.is_not(None))
                    .order_by(vault_requests.c.expires_at)
                    .limit(1)
                ).scalar_one_or_none()
        finally:
            engine.dispose()

        owner = instance_owner_context()
        uploads_window = run_read_only_query(
            "SELECT request_id, session_id, purpose, successful_wires FROM request_uploads "
            "WHERE at >= '2026-10-01T00:00:00Z' AND at < '2026-10-02T00:00:00Z' ORDER BY request_id",
            page_request=None,
            db_path=db_path,
            user_context=owner,
        ).rows
        uploads_session = run_read_only_query(
            "SELECT request_id, session_id, purpose, successful_wires FROM request_uploads "
            "WHERE session_id = 'ses-target' ORDER BY request_id",
            page_request=None,
            db_path=db_path,
            user_context=owner,
        ).rows
        cache_all = cache_report(
            since=since,
            until=until,
            session_id=None,
            model=None,
            user_context=owner,
            db_path=db_path,
        )
        cache_session = cache_report(
            since=since,
            until=until,
            session_id="ses-target",
            model=None,
            user_context=owner,
            db_path=db_path,
        )
        return {
            "snapshots": snapshots,
            "open_turns": open_turns,
            "tombstone": tombstone,
            "watch_rt": watch_rt,
            "next_expiry": next_expiry,
            "uploads_window": uploads_window,
            "uploads_session": uploads_session,
            "cache_all": cache_all,
            "cache_session": cache_session,
        }

    before = _collect_results()
    assert before["snapshots"]["ses-target"]["phase"] == "needsYou"
    assert before["snapshots"]["ses-delivery"]["phase"] == "needsYou"
    assert before["snapshots"]["ses-other"]["phase"] == "working"
    assert before["snapshots"]["ses-starting"] is None
    assert before["open_turns"] == {"ses-target": True, "ses-starting": True}
    assert before["tombstone"] == (True, {"access_level": "private"})
    assert before["watch_rt"] == "running"
    assert before["next_expiry"] == "2026-10-08T00:00:30Z"

    dispose_cached_sqlite_engines(db_path)
    migrations.run_migrations(db_path, revision=INDEX_REVISION)
    dispose_cached_sqlite_engines(db_path)

    after = _collect_results()
    assert after == before
