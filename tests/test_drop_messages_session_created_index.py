"""0169 retires redundant ix_messages_session_created and ix_messages_platform_session_created_id."""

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

_PARENT = "20270102_0168"
_REVISION = "20270102_0169"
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
                db.execute(_INSERT, ("m2", "ses-1", "2027-01-02T00:00:00Z", "2027-01-02T00:00:00Z"))
            assert db.execute("SELECT id FROM messages ORDER BY created_at, id").fetchall() == [("m1",), ("m2",)] if step > 0 or target == _REVISION else [("m1",)]

    # The compatibility check compares to today's model (including later tables),
    # not the frozen 0169 schema verified above. The retired indexes stay absent.
    command.upgrade(cfg, "head")
    with closing(sqlite3.connect(path)) as db:
        assert not any(("index", name) in _schema(db) for name in _RETIRED)
        assert migrations._compatible_schema_problem(db) is None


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
                        "EXPLAIN QUERY PLAN UPDATE messages SET session_id = 'ses-1' "
                        "WHERE platform = 'slack' AND scope_id = :scope_id AND scope_id IS NOT NULL "
                        "AND native_message_id = 'x' AND native_message_id IS NOT NULL AND session_id IS NULL",
                        {"scope_id": scope},
                    ).fetchall()
                ]
                assert any(
                    "SEARCH messages USING INDEX uq_messages_platform_scope_native "
                    "(platform=? AND scope_id=? AND native_message_id=?)" in step
                    for step in plan_mirror
                ), plan_mirror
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


def test_link_inbound_message_session_seeks_unique_scope_native_index_under_history(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Real link_inbound_message_session UPDATE seeks uq_messages_platform_scope_native before/after ANALYZE."""
    from sqlalchemy import event

    from core import message_mirror

    path = tmp_path / "mirror_plan.sqlite"
    migrations.run_migrations(path)
    engine = create_sqlite_engine(path)
    try:
        with engine.begin() as conn:
            slack_scope = upsert_scope(conn, "slack", "channel", "C123", now="2027-01-01T00:00:00Z")
            other_scope = upsert_scope(conn, "telegram", "channel", "T999", now="2027-01-01T00:00:00Z")
            _seed_ui_session(conn, "ses-linked", slack_scope)
            _seed_ui_session(conn, "ses-target", slack_scope)
            # 799 linked Slack messages + 200 unrelated unlinked messages + 2 unlinked Slack targets
            rows = [
                (
                    f"sl_{i:04d}",
                    slack_scope,
                    "ses-linked",
                    "slack",
                    f"n_{i:04d}",
                    f"2027-01-01T00:{i // 60:02d}:{i % 60:02d}Z",
                    f"2027-01-01T00:{i // 60:02d}:{i % 60:02d}Z",
                )
                for i in range(799)
            ]
            rows.extend(
                (
                    f"tg_{i:04d}",
                    other_scope,
                    None,
                    "telegram",
                    f"u_{i:04d}",
                    f"2027-01-01T00:{i // 60:02d}:{i % 60:02d}Z",
                    f"2027-01-01T00:{i // 60:02d}:{i % 60:02d}Z",
                )
                for i in range(200)
            )
            rows.append(("target_pre", slack_scope, None, "slack", "nat-pre", "2027-01-01T02:00:00Z", "2027-01-01T02:00:00Z"))
            rows.append(("target_post", slack_scope, None, "slack", "nat-post", "2027-01-01T02:01:00Z", "2027-01-01T02:01:00Z"))
            conn.exec_driver_sql(
                "INSERT INTO messages (id, scope_id, session_id, platform, author, type, native_message_id, "
                "content_json, metadata_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'user', 'user', ?, '{}', '{}', ?, ?)",
                rows,
            )

        monkeypatch.setattr(message_mirror, "get_cached_sqlite_engine", lambda: engine)
        plans: list[list[str]] = []

        def _capture_update_plan(conn, _cursor, statement, parameters, _context, _executemany):
            if statement.lstrip().upper().startswith("UPDATE MESSAGES "):
                cur = conn.connection.driver_connection.cursor()
                try:
                    cur.execute("EXPLAIN QUERY PLAN " + statement, parameters)
                    plans.append([row[-1] for row in cur.fetchall()])
                finally:
                    cur.close()

        event.listen(engine, "before_cursor_execute", _capture_update_plan)
        try:
            # Before ANALYZE (with explicit scope_id from scope_id_for_context)
            assert message_mirror.link_inbound_message_session(
                platform="slack", native_message_id="nat-pre", session_id="ses-target", scope_id=slack_scope
            )
            # After ANALYZE (even without explicit scope_id — resolves via agent_sessions PK)
            with engine.begin() as conn:
                conn.exec_driver_sql("ANALYZE")
            assert message_mirror.link_inbound_message_session(
                platform="slack", native_message_id="nat-post", session_id="ses-target"
            )
        finally:
            event.remove(engine, "before_cursor_execute", _capture_update_plan)

        assert len(plans) == 2, plans
        for plan in plans:
            assert any(
                "SEARCH messages USING INDEX uq_messages_platform_scope_native "
                "(platform=? AND scope_id=? AND native_message_id=?)" in step
                for step in plan
            ), plan
            assert not any("SCAN messages" in step for step in plan), plan

        with engine.connect() as conn:
            linked = conn.exec_driver_sql(
                "SELECT id, session_id FROM messages WHERE id IN ('target_pre', 'target_post') ORDER BY id"
            ).fetchall()
            assert linked == [("target_post", "ses-target"), ("target_pre", "ses-target")]
            still_unlinked = conn.exec_driver_sql(
                "SELECT COUNT(*) FROM messages WHERE platform = 'telegram' AND session_id IS NULL"
            ).scalar_one()
            assert still_unlinked == 200
    finally:
        engine.dispose()
