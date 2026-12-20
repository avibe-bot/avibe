"""0127 retires only scope_unread, never the scope history/cascade access path."""

from contextlib import closing
from pathlib import Path
import sqlite3

from alembic import command
import pytest

from core.chat_discovery import _scope_has_history
from storage import messages_service, migrations
from storage.db import create_sqlite_engine
from storage.models import messages
from storage.settings_service import upsert_scope
from tests.test_unread_counts_and_mark_read_perf import _capture_query_plans, _seed_ui_session

pytestmark = pytest.mark.no_sqlite_template

_PARENT = "20261220_0126"
_REVISION = "20261220_0127"
_RETIRED = "ix_messages_scope_unread"
_KEEP = {"ix_messages_scope_created", "ix_messages_session_created", "ix_messages_platform_session_created_id"}
_INSERT = (
    "INSERT INTO messages (id, scope_id, session_id, platform, author, type, content_json, metadata_json, "
    "created_at, updated_at, read_at) VALUES (?, ?, ?, 'avibe', ?, ?, '{}', '{}', '1', '1', ?)"
)


def _schema(db: sqlite3.Connection) -> dict[tuple[str, str], str | None]:
    return {(kind, name): sql for kind, name, sql in db.execute("SELECT type, name, sql FROM sqlite_master")}


def test_scope_unread_round_trip_preserves_other_ddl_and_old_writes(tmp_path: Path) -> None:
    path = tmp_path / "roundtrip.sqlite"
    migrations.run_migrations(path, revision=_PARENT)
    with closing(sqlite3.connect(path)) as db, db:
        parent = _schema(db)
        db.execute(_INSERT, ("before", None, None, "agent", "result", None))
    after = parent.copy()
    assert after.pop(("index", _RETIRED)) == "CREATE INDEX ix_messages_scope_unread ON messages (scope_id, read_at)"
    assert all(("index", name) in after for name in _KEEP)
    model_indexes = {index.name for index in messages.indexes}
    assert _RETIRED not in model_indexes and _KEEP <= model_indexes

    decision = migrations.preflight_database(path, revision=_REVISION)
    assert decision.backup_omitted and decision.compatibility_epoch == 4
    cfg = migrations.alembic_config(path)
    for step, target in enumerate((_REVISION, _PARENT, _REVISION)):
        (command.downgrade if target == _PARENT else command.upgrade)(cfg, target)
        with closing(sqlite3.connect(path)) as db, db:
            assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [(target,)]
            assert _schema(db) == (parent if target == _PARENT else after)
            if step == 0:
                db.execute(_INSERT, ("after", None, None, "agent", "result", None))
                db.execute("UPDATE messages SET read_at='2' WHERE id='before'")
            assert db.execute("SELECT id, read_at FROM messages ORDER BY id").fetchall() == [
                ("after", None), ("before", "2"),
            ]


def _assert_seek(plan: list[str], index: str, keys: str) -> None:
    assert any(step.startswith("SEARCH messages ") and f"INDEX {index} ({keys}" in step for step in plan), plan
    assert not any(step.startswith("SCAN messages") for step in plan), plan


def test_history_cascade_and_unread_plans_before_and_after_analyze(tmp_path: Path) -> None:
    path = tmp_path / "plans.sqlite"
    migrations.run_migrations(path, revision=_REVISION)
    engine = create_sqlite_engine(path)

    def check(fn, index, keys):
        # Capture real service SQL, including the UPDATE. Each connection
        # rolls back its changes so both planner states see the same data.
        result, plans = _capture_query_plans(engine, fn)
        _assert_seek([step for _, steps in plans for step in steps], index, keys)
        return result

    try:
        scopes = []
        with engine.begin() as conn:
            for i in range(32):
                scope = upsert_scope(conn, "avibe", "project", f"p{i}", now="1")
                scopes.append(scope)
                for j in range(2):
                    session = f"s{i}_{j}"
                    _seed_ui_session(conn, session, scope)
                    # One unread result, one user message and ten read rows per session.
                    conn.exec_driver_sql(_INSERT, [
                        (f"{session}_{k}", scope, session, "agent" if k % 2 else "user",
                         "result" if k % 2 else "user", "2" if k > 1 else None)
                        for k in range(12)
                    ])

        for analyzed in (False, True):
            if analyzed:
                with engine.begin() as conn:
                    conn.exec_driver_sql("ANALYZE")

            assert check(lambda c: _scope_has_history(c, scopes[0]), "ix_messages_scope_created", "scope_id=?")
            unread = "platform=? AND type=? AND author=? AND read_at=?"
            by_scope = check(
                lambda c: messages_service.unread_counts(c, platform="avibe"), "ix_messages_unread_scope", unread
            )
            by_session = check(
                lambda c: messages_service.unread_counts_by_session(c, platform="avibe"),
                "ix_messages_unread_session", unread,
            )
            assert by_scope == dict.fromkeys(scopes, 2)
            assert by_session == {f"s{i}_{j}": 1 for i in range(32) for j in range(2)}
            assert check(
                lambda c: messages_service.unread_summary(c, platform="avibe"), "ix_messages_unread_scope", unread
            ) == (by_scope, by_session)
            mark = "session_id=? AND author=? AND read_at=?"
            assert check(lambda c: messages_service.has_unread_for_mark_read(c, "s0_0"), "ix_messages_mark_read", mark)
            assert check(lambda c: messages_service.mark_session_read(c, "s0_0"), "ix_messages_mark_read", mark) == 1

            with engine.connect() as conn:
                assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
                delete = "DELETE FROM scopes WHERE id = ?"
                plan = [row[3] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + delete, (scopes[0],))]
                _assert_seek(plan, "ix_messages_scope_created", "scope_id=?")
                assert conn.exec_driver_sql(delete, (scopes[0],)).rowcount == 1
                remaining = conn.exec_driver_sql("SELECT scope_id, count(*) FROM messages GROUP BY scope_id").all()
                assert dict(remaining) == dict.fromkeys(scopes[1:], 24)
                assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []
    finally:
        engine.dispose()
