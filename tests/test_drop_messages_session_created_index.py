"""0167 retires redundant ix_messages_session_created and ix_messages_platform_session_created_id."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3

from alembic import command
from alembic.script import ScriptDirectory
import pytest

from storage import migrations
from storage.cache_window import cache_window_sql
from storage.db import create_sqlite_engine
from storage.migration_policy import classify_migration
from storage.models import messages
from storage.settings_service import upsert_scope
from tests.test_unread_counts_and_mark_read_perf import _seed_ui_session

pytestmark = pytest.mark.no_sqlite_template

_PARENT = "20261231_0165"
_REVISION = "20270102_0167"
_RETIRED = {
    "ix_messages_session_created": (
        "CREATE INDEX ix_messages_session_created ON messages (session_id, created_at)"
    ),
    "ix_messages_platform_session_created_id": (
        "CREATE INDEX ix_messages_platform_session_created_id ON messages (platform, session_id, created_at, id)"
    ),
}
_SURVIVING = "ix_messages_session_created_id"
_INSERT = (
    "INSERT INTO messages (id, scope_id, session_id, platform, author, type, content_json, metadata_json, "
    "created_at, updated_at) VALUES (?, NULL, ?, 'avibe', 'agent', 'result', '{}', '{}', ?, ?)"
)


def _schema(db: sqlite3.Connection) -> dict[tuple[str, str], str | None]:
    return {(kind, name): sql for kind, name, sql in db.execute("SELECT type, name, sql FROM sqlite_master")}


def test_drop_session_created_is_additive_and_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "roundtrip.sqlite"
    migrations.run_migrations(path, revision=_PARENT)
    with closing(sqlite3.connect(path)) as db, db:
        parent = _schema(db)
        db.execute(_INSERT, ("m1", "ses-1", "2027-01-01T00:00:00Z", "2027-01-01T00:00:00Z"))

    after = parent.copy()
    for name, expected_sql in _RETIRED.items():
        assert after.pop(("index", name)) == expected_sql
    assert ("index", _SURVIVING) in after
    model_indexes = {index.name for index in messages.indexes}
    assert _RETIRED.keys().isdisjoint(model_indexes)
    assert _SURVIVING in model_indexes

    cfg = migrations.alembic_config(path)
    rev = ScriptDirectory.from_config(cfg).get_revision(_REVISION)
    assert rev is not None and classify_migration(rev.path).permitted == "additive"

    decision = migrations.preflight_database(path, revision=_REVISION)
    assert decision.backup_omitted and decision.compatibility_epoch == 4

    for step, target in enumerate((_REVISION, _PARENT, _REVISION)):
        (command.downgrade if target == _PARENT else command.upgrade)(cfg, target)
        with closing(sqlite3.connect(path)) as db, db:
            assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [(target,)]
            assert _schema(db) == (parent if target == _PARENT else after)
            if step == 0:
                assert migrations._compatible_schema_problem(db) is None
                db.execute(_INSERT, ("m2", "ses-1", "2027-01-02T00:00:00Z", "2027-01-02T00:00:00Z"))
            assert db.execute("SELECT id FROM messages ORDER BY created_at, id").fetchall() == [("m1",), ("m2",)] if step > 0 or target == _REVISION else [("m1",)]


def test_surviving_session_created_id_index_seeks_before_and_after_analyze(tmp_path: Path) -> None:
    path = tmp_path / "plans.sqlite"
    migrations.run_migrations(path)
    engine = create_sqlite_engine(path)
    try:
        with engine.begin() as conn:
            scope = upsert_scope(conn, "avibe", "project", "p0", now="2027-01-01T00:00:00Z")
            for s in range(5):
                _seed_ui_session(conn, f"ses-{s}", scope)
            for i in range(60):
                conn.exec_driver_sql(
                    _INSERT,
                    (f"m_{i:04d}", f"ses-{i % 5}", f"2027-01-01T00:{i:02d}:00Z", f"2027-01-01T00:{i:02d}:00Z"),
                )
            conn.exec_driver_sql(
                _INSERT,
                ("m_null", None, "2027-01-01T01:00:00Z", "2027-01-01T01:00:00Z"),
            )
        for analyzed in (False, True):
            if analyzed:
                with engine.begin() as conn:
                    conn.exec_driver_sql("ANALYZE")
            with engine.connect() as conn:
                conn.connection.driver_connection.create_function("cache_observation", 8, lambda *_: "{}")
                plan_sess = [
                    row[-1]
                    for row in conn.exec_driver_sql(
                        "EXPLAIN QUERY PLAN SELECT id FROM messages WHERE session_id = 'ses-1' ORDER BY created_at DESC LIMIT 10"
                    ).fetchall()
                ]
                assert any(_SURVIVING in step and "SEARCH messages" in step for step in plan_sess), plan_sess
                assert not any("SCAN messages" in step for step in plan_sess), plan_sess

                plan_plat_sess = [
                    row[-1]
                    for row in conn.exec_driver_sql(
                        "EXPLAIN QUERY PLAN SELECT id FROM messages WHERE platform = 'avibe' AND session_id = 'ses-1' ORDER BY created_at DESC, id DESC LIMIT 10"
                    ).fetchall()
                ]
                assert any(_SURVIVING in step and "SEARCH messages" in step for step in plan_plat_sess), plan_plat_sess
                assert not any("SCAN messages" in step for step in plan_plat_sess), plan_plat_sess

                plan_mirror = [
                    row[-1]
                    for row in conn.exec_driver_sql(
                        "EXPLAIN QUERY PLAN SELECT id FROM messages WHERE platform = 'slack' AND native_message_id = 'x' AND session_id IS NULL"
                    ).fetchall()
                ]
                assert any("SEARCH messages USING INDEX" in step for step in plan_mirror), plan_mirror
                assert not any("SCAN messages" in step for step in plan_mirror), plan_mirror

                sql = cache_window_sql(
                    datetime(2027, 1, 1, tzinfo=timezone.utc),
                    datetime(2027, 1, 2, tzinfo=timezone.utc),
                    session_id="ses-1",
                )
                plan_cw = [row[-1] for row in conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {sql}").fetchall()]
                assert any(_SURVIVING in step for step in plan_cw), plan_cw
    finally:
        engine.dispose()
