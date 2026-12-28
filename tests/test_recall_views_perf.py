"""Query-plan, parity, and additive no-copy migration proofs for recall views (Wave 13 PR 1).

Protects:
1. Additive no-copy migration ``20261216_0120`` adding non-unique covering index
   ``ix_agent_runs_session_parent_lookup (source_kind, session_id, created_at, id,
   session_policy, source_actor)`` on ``agent_runs``.
2. ``RECALL_VIEWS["sessions"]`` resolving ``parent_session_id`` via
   ``SEARCH r USING COVERING INDEX ix_agent_runs_session_parent_lookup`` with zero
   ``TEMP B-TREE`` and zero ``agent_runs`` heap table lookups, both before and after
   ``ANALYZE``, while preserving exact semantic parity for ``source_kind``,
   ``session_policy IN ('none', 'create', 'fork')``, and ``(created_at, id)`` tie-breaking.
3. ``RECALL_VIEWS["digests"]`` keeping ``WHERE session_id = ?`` as an O(1) indexed seek
   on ``agent_sessions`` (no full-table scan or materialization barrier).
"""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3

from alembic import command
import pytest

from storage import migrations, models
from storage.db import create_sqlite_engine, dispose_cached_sqlite_engines
from storage.migration_policy import classify_migration
from storage.pagination import PageRequest
from storage.read_only_query import run_read_only_query

pytestmark = pytest.mark.no_sqlite_template

PARENT_REVISION = "20261215_0119"
INDEX_REVISION = "20261216_0120"
INDEX_NAME = "ix_agent_runs_session_parent_lookup"
INDEX_COLUMNS = ["source_kind", "session_id", "created_at", "id", "session_policy", "source_actor"]
MIGRATION_FILE = (
    Path(__file__).resolve().parents[1]
    / "storage"
    / "alembic"
    / "versions"
    / "20261216_0120_agent_runs_session_parent_lookup_index.py"
)


def _seed_recall_fixture(db_path: Path) -> None:
    now = "2026-12-16T00:00:00Z"
    sessions = [
        ("ses-none", "Created via none"),
        ("ses-create", "Created via create"),
        ("ses-fork", "Created via fork"),
        ("ses-tie", "Tie break by id"),
        ("ses-existing-only", "Only existing and non-agent runs"),
        ("ses-no-runs", "No runs at all"),
    ]
    runs = [
        # ses-none: earlier non-agent create run and earlier agent existing run must be ignored;
        # later agent/none run wins over even-later agent/create run.
        ("r-none-01", "watch", "ses-none", "create", "watch", "ses-wrong-watch", "2026-12-16T00:00:01Z"),
        ("r-none-02", "agent_run", "ses-none", "existing", "agent", "ses-wrong-existing", "2026-12-16T00:00:02Z"),
        ("r-none-03", "agent_run", "ses-none", "none", "agent", "ses-parent-none", "2026-12-16T00:00:03Z"),
        ("r-none-04", "agent_run", "ses-none", "create", "agent", "ses-later", "2026-12-16T00:00:04Z"),
        # ses-create: earlier NULL source_kind and task/callback runs must be ignored.
        ("r-cre-01", "task", "ses-create", "create", "task", "ses-wrong-task", "2026-12-16T00:00:01Z"),
        ("r-cre-02", "agent_run", "ses-create", "create", None, "ses-wrong-null", "2026-12-16T00:00:02Z"),
        ("r-cre-03", "agent_run", "ses-create", "create", "callback", "ses-wrong-cb", "2026-12-16T00:00:03Z"),
        ("r-cre-04", "agent_run", "ses-create", "create", "agent", "ses-parent-create", "2026-12-16T00:00:04Z"),
        # ses-fork: agent/fork matches.
        ("r-frk-01", "agent_run", "ses-fork", "fork", "agent", "ses-parent-fork", "2026-12-16T00:00:05Z"),
        # ses-tie: identical created_at breaks by ascending id ('r-tie-a' before 'r-tie-b').
        # Inserted out of id order so heap order differs from (created_at, id) order.
        ("r-tie-b", "agent_run", "ses-tie", "create", "agent", "ses-parent-tie-b", "2026-12-16T00:00:10Z"),
        ("r-tie-a", "agent_run", "ses-tie", "fork", "agent", "ses-parent-tie-a", "2026-12-16T00:00:10Z"),
        ("r-tie-0", "agent_run", "ses-tie", "existing", "agent", "ses-wrong-tie", "2026-12-16T00:00:01Z"),
        # ses-existing-only: no qualifying (source_kind='agent', session_policy in ('none','create','fork')) run.
        ("r-ex-01", "agent_run", "ses-existing-only", "existing", "agent", "ses-wrong-1", "2026-12-16T00:00:01Z"),
        ("r-ex-02", "agent_run", "ses-existing-only", "create", "user", "ses-wrong-2", "2026-12-16T00:00:02Z"),
    ]
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.executemany(
            "INSERT INTO agent_sessions (id, agent_backend, agent_variant, session_anchor, "
            "native_session_id, status, metadata_json, created_at, updated_at, last_active_at, "
            "title, agent_name) "
            "VALUES (?, 'vibey', 'default', ?, '', 'active', '{}', ?, ?, ?, ?, 'vibey')",
            [(sid, f"anc-{sid}", now, now, now, title) for sid, title in sessions],
        )
        conn.executemany(
            "INSERT INTO agent_runs (id, run_type, status, session_id, session_policy, "
            "source_kind, source_actor, message, metadata_json, created_at, updated_at) "
            "VALUES (?, ?, 'succeeded', ?, ?, ?, ?, 'work', '{}', ?, ?)",
            [(rid, rtype, sid, policy, skind, actor, created, created) for rid, rtype, sid, policy, skind, actor, created in runs],
        )
        conn.executemany(
            "INSERT INTO messages (id, session_id, platform, author, type, content_text, "
            "content_json, metadata_json, created_at, updated_at) "
            "VALUES (?, ?, 'avibe', ?, ?, ?, '{}', '{}', ?, ?)",
            [
                ("m-tie-u", "ses-tie", "user", "user", "Tie question", "2026-12-16T00:00:11Z", "2026-12-16T00:00:11Z"),
                ("m-tie-r", "ses-tie", "agent", "result", "Tie answer", "2026-12-16T00:00:12Z", "2026-12-16T00:00:12Z"),
                ("m-none-u", "ses-none", "user", "user", "None question", "2026-12-16T00:00:11Z", "2026-12-16T00:00:11Z"),
            ],
        )


def _rows(sql: str, db_path: Path) -> list[dict]:
    return run_read_only_query(sql, db_path=db_path, page_request=PageRequest(page=1, limit=100)).rows


def _plan(sql: str, db_path: Path) -> list[str]:
    return [row["detail"] for row in _rows(f"EXPLAIN QUERY PLAN {sql}", db_path)]


def test_migration_0120_is_mechanically_additive_and_no_copy_on_epoch_four(tmp_path: Path) -> None:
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


def test_migration_0120_upgrade_downgrade_reupgrade_preserves_data_and_index(tmp_path: Path) -> None:
    db_path = tmp_path / "roundtrip.sqlite"
    migrations.run_migrations(db_path, revision=INDEX_REVISION)
    _seed_recall_fixture(db_path)
    cfg = migrations.alembic_config(db_path)

    def _index_columns(conn: sqlite3.Connection) -> list[str]:
        return [row[2] for row in conn.execute(f"PRAGMA index_info({INDEX_NAME})")]

    def _index_unique(conn: sqlite3.Connection) -> int | None:
        for row in conn.execute("PRAGMA index_list(agent_runs)"):
            if row[1] == INDEX_NAME:
                return int(row[2])
        return None

    with closing(sqlite3.connect(db_path)) as conn:
        assert _index_columns(conn) == INDEX_COLUMNS
        assert _index_unique(conn) == 0

    for target_rev, present in [(PARENT_REVISION, False), (INDEX_REVISION, True)]:
        (command.upgrade if present else command.downgrade)(cfg, target_rev)
        with closing(sqlite3.connect(db_path)) as conn:
            assert conn.execute("SELECT count(*) FROM agent_runs").fetchone() == (14,)
            assert _index_columns(conn) == (INDEX_COLUMNS if present else [])
            assert _index_unique(conn) == (0 if present else None)


def test_sessions_view_covering_index_plan_and_semantic_parity(tmp_path: Path) -> None:
    db_path = tmp_path / "parity.sqlite"
    migrations.run_migrations(db_path, revision=PARENT_REVISION)
    _seed_recall_fixture(db_path)

    sessions_sql = "SELECT session_id, parent_session_id FROM sessions ORDER BY session_id"
    before = _rows(sessions_sql, db_path)
    assert before == [
        {"session_id": "ses-create", "parent_session_id": "ses-parent-create"},
        {"session_id": "ses-existing-only", "parent_session_id": None},
        {"session_id": "ses-fork", "parent_session_id": "ses-parent-fork"},
        {"session_id": "ses-no-runs", "parent_session_id": None},
        {"session_id": "ses-none", "parent_session_id": "ses-parent-none"},
        {"session_id": "ses-tie", "parent_session_id": "ses-parent-tie-a"},
    ]

    dispose_cached_sqlite_engines(db_path)
    migrations.run_migrations(db_path, revision=INDEX_REVISION)
    dispose_cached_sqlite_engines(db_path)

    for run_analyze in (False, True):
        if run_analyze:
            with closing(sqlite3.connect(db_path)) as conn, conn:
                conn.execute("ANALYZE")
        assert _rows(sessions_sql, db_path) == before

        for query in (
            "SELECT session_id, parent_session_id FROM sessions",
            "SELECT session_id, title FROM sessions WHERE parent_session_id = 'ses-parent-tie-a'",
            "SELECT * FROM sessions WHERE session_id = 'ses-tie'",
        ):
            steps = _plan(query, db_path)
            assert any(
                f"SEARCH r USING COVERING INDEX {INDEX_NAME}" in step for step in steps
            ), (query, run_analyze, steps)
            assert not any("TEMP B-TREE" in step for step in steps), (query, run_analyze, steps)
            assert not any("SCAN r" in step or "SCAN agent_runs" in step for step in steps), (
                query,
                run_analyze,
                steps,
            )

    # Confirm SQLAlchemy metadata.create_all creates the exact same index definition.
    fresh_db = tmp_path / "models_only.sqlite"
    engine = create_sqlite_engine(fresh_db)
    try:
        models.metadata.create_all(engine)
    finally:
        engine.dispose()
    with closing(sqlite3.connect(fresh_db)) as conn:
        assert [row[2] for row in conn.execute(f"PRAGMA index_info({INDEX_NAME})")] == INDEX_COLUMNS


def test_left_join_for_one_turn_does_not_materialize_sessions(tmp_path: Path) -> None:
    db_path = tmp_path / "join.sqlite"
    migrations.run_migrations(db_path, revision=INDEX_REVISION)
    _seed_recall_fixture(db_path)
    steps = _plan(
        "SELECT t.turn_id, r.agent_name, r.backend FROM turns t "
        "LEFT JOIN sessions r ON r.session_id=t.session_id WHERE t.turn_id='one'", db_path,
    )
    assert any(step.startswith("SEARCH s USING") and "(id=?)" in step for step in steps), steps
    assert not any(step.startswith(("MATERIALIZE", "SCAN s", "SCAN agent_sessions")) for step in steps), steps


def test_digests_point_lookup_stays_indexed_seek_on_agent_sessions(tmp_path: Path) -> None:
    db_path = tmp_path / "digests.sqlite"
    migrations.run_migrations(db_path, revision=INDEX_REVISION)
    _seed_recall_fixture(db_path)

    query = "SELECT * FROM digests WHERE session_id = 'ses-tie'"
    for run_analyze in (False, True):
        if run_analyze:
            with closing(sqlite3.connect(db_path)) as conn, conn:
                conn.execute("ANALYZE")
        steps = _plan(query, db_path)
        assert any(
            step.startswith("SEARCH s USING") and "(id=?)" in step for step in steps
        ), (run_analyze, steps)
        assert not any(
            step.startswith("SCAN s") or step.startswith("SCAN agent_sessions") or step.startswith("MATERIALIZE")
            for step in steps
        ), (run_analyze, steps)
        assert any(
            f"SEARCH r USING COVERING INDEX {INDEX_NAME}" in step for step in steps
        ), (run_analyze, steps)

        rows = _rows(query, db_path)
        assert len(rows) == 1
        assert rows[0]["session_id"] == "ses-tie"
        assert rows[0]["parent_session_id"] == "ses-parent-tie-a"
        assert rows[0]["text"] == "# First input\nTie question\n\n# Latest reply\nTie answer"
