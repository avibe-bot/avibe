"""0126: old writers still work and every retired access path still seeks."""

from contextlib import closing
from pathlib import Path
import sqlite3

from alembic import command
import pytest
from sqlalchemy import create_engine

from storage import migrations
from storage.models import metadata
from storage.redundant_background_indexes import REDUNDANT_BACKGROUND_INDEXES

pytestmark = pytest.mark.no_sqlite_template

_PARENT = "20261219_0125"
_REVISION = "20261220_0126"
_LEGACY = {
    "ix_background_runs_session_created": ("agent_runs", "session_id, created_at"),
    "ix_background_runs_task_created": ("agent_runs", "definition_id, created_at"),
    "ix_background_runs_status": ("agent_runs", "status"),
    "ix_background_tasks_type_enabled": ("run_definitions", "definition_type, enabled"),
    "ix_background_tasks_session": ("run_definitions", "session_id"),
    "ix_background_tasks_updated": ("run_definitions", "updated_at"),
}
_MODERN = {
    "ix_agent_runs_definition_created", "ix_agent_runs_session_status", "ix_agent_runs_source_actor",
    "ix_agent_runs_sender_status", "ix_run_definitions_session",
}
_KEEP = {
    "ix_agent_runs_session_created": ("session_id", "created_at"),
    "ix_agent_runs_definition_streak": ("definition_id", "created_at", "id"),
    "ix_agent_runs_status_created": ("status", "created_at"),
    "ix_who_runs_incoming": ("session_id", "status", "run_type", "created_at", "id"),
    "ix_who_runs_outgoing": ("source_kind", "source_actor", "status", "run_type", "session_id"),
    "ix_run_definitions_type_enabled": ("definition_type", "enabled"),
    "ix_run_definitions_session_pending": ("session_id", "enabled", "deleted_at", "retired_at"),
    "ix_run_definitions_updated": ("updated_at",),
}
_INSERT_RUN = (
    "INSERT INTO agent_runs (id, definition_id, session_id, run_type, status, source_kind, source_actor, "
    "created_at, updated_at, metadata_json) VALUES (?, ?, ?, 'agent_run', ?, 'agent', ?, ?, ?, '{}')"
)
_INSERT_DEFINITION = (
    "INSERT INTO run_definitions (id, session_id, definition_type, enabled, created_at, updated_at, metadata_json) "
    "VALUES (?, ?, ?, ?, ?, ?, '{}')"
)


def _indexes(db: sqlite3.Connection) -> dict[str, tuple[str, str | None]]:
    return {name: (table, sql) for name, table, sql in db.execute(
        "SELECT name, tbl_name, sql FROM sqlite_master WHERE type='index'"
    )}


def _keys(db: sqlite3.Connection, table: str, name: str) -> tuple[str, ...]:
    assert db.execute(
        'SELECT "unique", partial FROM pragma_index_list(?) WHERE name=?', (table, name)
    ).fetchone() == (0, 0), name
    keys = db.execute(
        'SELECT name, "desc", coll FROM pragma_index_xinfo(?) WHERE key ORDER BY seqno', (name,)
    ).fetchall()
    assert keys and all(column and not desc and coll == "BINARY" for column, desc, coll in keys), name
    return tuple(column for column, _, _ in keys)


def _assert_0126_indexes(db: sqlite3.Connection, *, check_session_created: bool = True) -> None:
    indexes = _indexes(db)
    assert (_LEGACY.keys() | _MODERN).isdisjoint(indexes)
    if check_session_created:
        assert "ix_messages_session_created" in indexes
    assert "ix_messages_session_created_id" in indexes
    assert {name: _keys(db, indexes[name][0], name) for name in _KEEP} == _KEEP


@pytest.mark.parametrize("legacy", [False, True])
def test_background_index_upgrade_and_round_trip(tmp_path: Path, legacy: bool) -> None:
    path = tmp_path / "runs.sqlite"
    migrations.run_migrations(path, revision=_PARENT)
    with closing(sqlite3.connect(path)) as db, db:
        parent = _indexes(db)
        assert _MODERN <= parent.keys() and _LEGACY.keys().isdisjoint(parent)
        if legacy:
            for name, (table, keys) in _LEGACY.items():
                db.execute(f"CREATE INDEX {name} ON {table} ({keys})")
        before = _indexes(db)
        retired = _MODERN | _LEGACY.keys() if legacy else _MODERN
        if legacy:
            assert REDUNDANT_BACKGROUND_INDEXES == {(before[name][0], name) for name in retired}
        for name in retired:
            table = before[name][0]
            prefix = _keys(db, table, name)
            assert any(before[other][0] == table and keys[:len(prefix)] == prefix
                       for other, keys in _KEEP.items()), name
        db.execute(_INSERT_RUN, ("r", "d", "s", "running", "a", "1", "1"))
        db.execute(_INSERT_DEFINITION, ("d", "s", "watch", 1, "1", "1"))

    assert migrations.preflight_database(path, revision=_REVISION).backup_omitted
    cfg = migrations.alembic_config(path)
    after = {name: ddl for name, ddl in parent.items() if name not in _MODERN}
    for step, target in enumerate((_REVISION, _PARENT, _REVISION)):
        (command.downgrade if target == _PARENT else command.upgrade)(cfg, target)
        with closing(sqlite3.connect(path)) as db, db:
            assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [(target,)]
            assert _indexes(db) == (parent if target == _PARENT else after)
            if target == _REVISION:
                _assert_0126_indexes(db)
            if step == 0:
                # Repeat the 0125 named-column writes; both rows must survive the round trip.
                db.execute(_INSERT_RUN, ("old", "d", "s", "running", "a", "1", "1"))
                db.execute(_INSERT_DEFINITION, ("old", "s", "watch", 1, "1", "1"))
            runs = db.execute("SELECT id, session_id FROM agent_runs ORDER BY id").fetchall()
            definitions = db.execute("SELECT id, session_id FROM run_definitions ORDER BY id").fetchall()
            assert runs == [("old", "s"), ("r", "s")]
            assert definitions == [("d", "s"), ("old", "s")]


@pytest.mark.parametrize(("parent", "revision", "retired"), [
    (_PARENT, _REVISION, "ix_agent_runs_session_status"),
    (_REVISION, "20261220_0127", "ix_messages_scope_unread"),
])
def test_only_fresh_bootstrap_reclaims_retired_index_pages(
    tmp_path: Path, monkeypatch, parent: str, revision: str, retired: str,
) -> None:
    existing = tmp_path / "existing.sqlite"
    migrations.run_migrations(existing, revision=parent)
    with closing(sqlite3.connect(existing)) as db, db:
        assert retired in _indexes(db)
        db.execute(_INSERT_RUN, ("r", "d", "s", "running", "a", "1", "1"))
        db.execute(
            "INSERT INTO messages (id, platform, author, type, content_json, metadata_json, created_at, updated_at) "
            "VALUES ('m', 'avibe', 'agent', 'result', '{}', '{}', '1', '1')"
        )

    # The API checks the fresh result, but cannot detect vacuum work added to
    # existing upgrades. Observe real SQLite statements on both paths.
    vacuums = []
    connect = sqlite3.connect

    def traced_connect(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(lambda sql: vacuums.append(sql) if "incremental_vacuum" in sql.lower() else None)
        return db

    monkeypatch.setattr(sqlite3, "connect", traced_connect)
    monkeypatch.setattr(sqlite3.dbapi2, "connect", traced_connect)
    fresh = tmp_path / "fresh.sqlite"
    migrations.run_migrations(fresh, revision=revision)
    with closing(sqlite3.connect(fresh)) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (revision,)
        assert retired not in _indexes(db)
        assert db.execute("PRAGMA auto_vacuum").fetchone() == (2,)
        assert db.execute("PRAGMA freelist_count").fetchone() == (0,)
    assert vacuums

    vacuums.clear()
    migrations.run_migrations(existing, revision=revision)
    with closing(sqlite3.connect(existing)) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (revision,)
        assert retired not in _indexes(db)
        assert db.execute("PRAGMA auto_vacuum").fetchone() == (2,)
        assert db.execute("PRAGMA freelist_count").fetchone()[0] > 0
    assert not vacuums


def test_model_created_background_indexes_match_upgrade(tmp_path: Path) -> None:
    path = tmp_path / "models.sqlite"
    engine = create_engine(f"sqlite:///{path}")
    try:
        metadata.create_all(engine)
    finally:
        engine.dispose()
    with closing(sqlite3.connect(path)) as db:
        _assert_0126_indexes(db, check_session_created=False)


def test_surviving_background_indexes_seek_before_and_after_analyze(tmp_path: Path) -> None:
    path = tmp_path / "plans.sqlite"
    migrations.run_migrations(path, revision=_REVISION)
    with closing(sqlite3.connect(path)) as db:
        _assert_0126_indexes(db)
        for i in range(1000):
            timestamp = f"2026-12-20T00:{i // 60:02}:{i % 60:02}Z"
            status = ("running", "queued", "succeeded", "failed", "canceled")[i % 5]
            db.execute(_INSERT_RUN, (i, i % 53, i % 101, status, i % 31, timestamp, timestamp))
            db.execute(_INSERT_DEFINITION, (i, i % 101, "watch" if i % 3 else "scheduled", i % 2, timestamp, timestamp))

        cases = [
            ("agent_runs", "definition_id=? ORDER BY created_at", (1,), "ix_agent_runs_definition_streak"),
            ("agent_runs", "session_id=? AND status=?", (1, "queued"), "ix_who_runs_incoming"),
            ("agent_runs", "source_kind=? AND source_actor=?", ("agent", 1), "ix_who_runs_outgoing"),
            ("agent_runs", "source_kind=? AND source_actor=? AND status=?",
             ("agent", 1, "queued"), "ix_who_runs_outgoing"),
            ("agent_runs", "status=?", ("running",), "ix_agent_runs_status_created"),
            ("agent_runs", "session_id=? ORDER BY created_at", (1,), "ix_agent_runs_session_created"),
            ("run_definitions", "session_id=?", (1,), "ix_run_definitions_session_pending"),
            ("run_definitions", "definition_type=? AND enabled=?", ("scheduled", 1), "ix_run_definitions_type_enabled"),
            ("run_definitions", "updated_at>=?", ("2026-12-20T00:15:00Z",), "ix_run_definitions_updated"),
        ]
        for analyzed in (False, True):
            if analyzed:
                db.execute("ANALYZE")
            for table, predicate, params, index in cases:
                sql = f"EXPLAIN QUERY PLAN SELECT * FROM {table} WHERE {predicate}"
                plan = [row[3] for row in db.execute(sql, params)]
                keys = predicate.partition(" ORDER BY")[0].replace(">=", ">")
                assert any(f"SEARCH {table} USING INDEX {index} ({keys})" in step for step in plan), (analyzed, plan)
                assert not any("SCAN " in step or "TEMP B-TREE" in step for step in plan), plan
