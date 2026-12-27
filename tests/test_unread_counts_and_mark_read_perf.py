"""Query-plan, migration, parity, and write-lock-release proofs for Perf Round 2 PR-1.

Protects:
1. Additive no-copy migration ``20261213_0115`` adding non-unique covering index
   ``ix_messages_unread_scope (platform, type, author, read_at, scope_id, session_id)``.
2. ``messages_service.unread_counts()`` scanning ``COVERING INDEX ix_messages_unread_scope``
   with zero table heap lookups and zero ``TEMP B-TREE FOR GROUP BY`` on all
   platform-specific and cross-platform branches while preserving exact result parity.
3. ``POST /api/sessions/<id>/mark-read`` committing and releasing SQLite's write lock
   immediately after ``mark_session_read()`` before running post-update
   ``unread_counts()`` / ``unread_counts_by_session()`` queries, while preserving
   exact response, SSE, badge reconciliation, ``until_message_id``, and 404 semantics.
"""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3

from alembic import command
import pytest
from sqlalchemy import event

from config import paths
from storage import messages_service, migrations
from storage.db import create_sqlite_engine, dispose_cached_sqlite_engines
from storage.importer import ensure_sqlite_state
from storage.migration_policy import classify_migration
from tests.ui_server_test_helpers import csrf_headers

PARENT_REVISION = "20261213_0114"
INDEX_REVISION = "20261213_0115"
INDEX_NAME = "ix_messages_unread_scope"
INDEX_COLUMNS = ["platform", "type", "author", "read_at", "scope_id", "session_id"]
MIGRATION_FILE = (
    Path(__file__).resolve().parents[1]
    / "storage"
    / "alembic"
    / "versions"
    / "20261213_0115_messages_unread_scope_index.py"
)


def _seed_unread_fixture(db_path: Path) -> dict[str, str]:
    now = "2026-12-13T10:00:00Z"
    scope_a = "avibe::project::proj_a"
    scope_b = "avibe::project::proj_b"
    scope_c = "avibe::project::proj_c"

    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.executemany(
            "INSERT INTO scopes (id, platform, scope_type, native_id, display_name, is_private, "
            "supports_threads, metadata_json, first_seen_at, last_seen_at, updated_at) "
            "VALUES (?, 'avibe', 'project', ?, ?, 0, 1, '{}', ?, ?, ?)",
            [
                (scope_a, "proj_a", "Project A", now, now, now),
                (scope_b, "proj_b", "Project B", now, now, now),
                (scope_c, "proj_c", "Project C", now, now, now),
            ],
        )
        conn.executemany(
            "INSERT INTO agent_sessions (id, scope_id, agent_backend, agent_variant, "
            "session_anchor, native_session_id, title, status, visibility, metadata_json, "
            "created_at, updated_at, last_active_at) "
            "VALUES (?, ?, 'vibey', 'default', ?, '', ?, ?, ?, '{}', ?, ?, ?)",
            [
                ("ses_a_fg", scope_a, "anchor_a_fg", "A FG", "active", "foreground", now, now, now),
                ("ses_a_hidden", scope_a, "anchor_a_hid", "A Hid", "active", "foreground", now, now, now),
                ("ses_a_arch", scope_a, "anchor_a_arch", "A Arch", "archived", "foreground", now, now, now),
                ("ses_b_fg", scope_b, "anchor_b_fg", "B FG", "active", "foreground", now, now, now),
                ("ses_b_bg", scope_b, "anchor_b_bg", "B BG", "active", "background", now, now, now),
                ("ses_c_system", scope_c, "anchor_c_system", "C System", "active", "system", now, now, now),
            ],
        )
        conn.executemany(
            "INSERT INTO messages (id, scope_id, session_id, platform, author, type, "
            "content_text, content_json, metadata_json, created_at, updated_at, read_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'body', '{}', '{}', ?, ?, ?)",
            [
                # scope_a: 2 active unread + 1 hidden unread + 1 archived (excluded) + 1 read + 1 user + 1 output
                ("m_a_1", scope_a, "ses_a_fg", "avibe", "agent", "result", now, now, None),
                ("m_a_2", scope_a, "ses_a_fg", "avibe", "agent", "result", now, now, None),
                ("m_a_hid", scope_a, "ses_a_hidden", "avibe", "agent", "result", now, now, None),
                ("m_a_arch", scope_a, "ses_a_arch", "avibe", "agent", "result", now, now, None),
                ("m_a_read", scope_a, "ses_a_fg", "avibe", "agent", "result", now, now, now),
                ("m_a_user", scope_a, "ses_a_fg", "avibe", "user", "user", now, now, None),
                ("m_a_out", scope_a, "ses_a_fg", "avibe", "agent", "output", now, now, None),
                # scope_b: 1 active unread + 1 legacy orphan unread (no agent_sessions row) + 1 background (excluded)
                ("m_b_1", scope_b, "ses_b_fg", "avibe", "agent", "result", now, now, None),
                ("m_b_orphan", scope_b, "ses_legacy_orphan", "avibe", "agent", "result", now, now, None),
                ("m_b_bg", scope_b, "ses_b_bg", "avibe", "agent", "result", now, now, None),
                # scope_c: 1 avibe unread + 1 slack unread (only visible when platform=None)
                ("m_c_1", scope_c, "ses_c_system", "avibe", "agent", "result", now, now, None),
                ("m_c_slack", scope_c, "ses_c_system", "slack", "agent", "result", now, now, None),
                # NULL scope_id: omitted from unread_counts()
                ("m_null_scope", None, "ses_a_fg", "avibe", "agent", "result", now, now, None),
            ],
        )
    return {
        "scope_a": scope_a,
        "scope_b": scope_b,
        "scope_c": scope_c,
        "hidden_session_id": "ses_a_hidden",
    }


def _capture_query_plans(engine, fn):
    statements: list[tuple[str, tuple]] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _record(_conn, _cursor, statement, parameters, _context, _executemany):
        statements.append((statement, tuple(parameters)))

    try:
        with engine.connect() as conn:
            result = fn(conn)
            captured = list(statements)
            plans = [
                (
                    sql,
                    [str(row[3]) for row in conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {sql}", params)],
                )
                for sql, params in captured
            ]
        return result, plans
    finally:
        event.remove(engine, "before_cursor_execute", _record)


@pytest.mark.no_sqlite_template
def test_migration_0115_is_mechanically_additive_and_no_copy_on_epoch_four(tmp_path: Path) -> None:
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


@pytest.mark.no_sqlite_template
def test_migration_0115_upgrade_downgrade_reupgrade_preserves_data_and_index(tmp_path: Path) -> None:
    db_path = tmp_path / "roundtrip.sqlite"
    migrations.run_migrations(db_path, revision=INDEX_REVISION)
    _seed_unread_fixture(db_path)
    cfg = migrations.alembic_config(db_path)

    def _index_columns(conn: sqlite3.Connection) -> list[str]:
        return [row[2] for row in conn.execute(f"PRAGMA index_info({INDEX_NAME})")]

    def _index_unique(conn: sqlite3.Connection) -> int | None:
        for row in conn.execute("PRAGMA index_list(messages)"):
            if row[1] == INDEX_NAME:
                return int(row[2])
        return None

    with closing(sqlite3.connect(db_path)) as conn:
        assert _index_columns(conn) == INDEX_COLUMNS
        assert _index_unique(conn) == 0

    for target_rev, present in [(PARENT_REVISION, False), (INDEX_REVISION, True)]:
        (command.upgrade if present else command.downgrade)(cfg, target_rev)
        with closing(sqlite3.connect(db_path)) as conn:
            assert conn.execute("SELECT count(*) FROM messages").fetchone() == (13,)
            assert _index_columns(conn) == (INDEX_COLUMNS if present else [])
            assert _index_unique(conn) == (0 if present else None)


@pytest.mark.no_sqlite_template
def test_unread_counts_covering_index_plan_and_parity(tmp_path: Path) -> None:
    db_path = tmp_path / "parity.sqlite"
    # Exercise current readers on current schema, toggling just the index under test.
    migrations.run_migrations(db_path)
    with closing(sqlite3.connect(db_path)) as db, db:
        ddl = db.execute("SELECT sql FROM sqlite_master WHERE name=?", (INDEX_NAME,)).fetchone()[0]
        db.execute(f"DROP INDEX {INDEX_NAME}")
    ids = _seed_unread_fixture(db_path)

    cases = {
        "avibe_all": dict(platform="avibe"),
        "avibe_scoped": dict(platform="avibe", scope_ids=[ids["scope_a"], ids["scope_b"]]),
        "avibe_hidden": dict(platform="avibe", hidden_session_ids=[ids["hidden_session_id"]]),
        "avibe_scoped_hidden": dict(
            platform="avibe",
            scope_ids=[ids["scope_a"], ids["scope_b"]],
            hidden_session_ids=[ids["hidden_session_id"]],
        ),
        "all_platforms": dict(platform=None),
    }

    def _eval_all() -> tuple[dict[str, dict[str, int]], dict[str, list[str]]]:
        engine = create_sqlite_engine(db_path)
        try:
            results: dict[str, dict[str, int]] = {}
            plans_by_case: dict[str, list[str]] = {}
            for name, kwargs in cases.items():
                res, plans = _capture_query_plans(
                    engine,
                    lambda conn, kw=kwargs: messages_service.unread_counts(conn, **kw),
                )
                assert all("HAVING" in sql for sql, _ in plans if "FROM messages" in sql), name
                results[name] = res
                plans_by_case[name] = [step for _sql, steps in plans for step in steps]
            return results, plans_by_case
        finally:
            engine.dispose()

    before_results, _ = _eval_all()
    assert before_results == {
        "avibe_all": {ids["scope_a"]: 3, ids["scope_b"]: 2, ids["scope_c"]: 1},
        "avibe_scoped": {ids["scope_a"]: 3, ids["scope_b"]: 2},
        "avibe_hidden": {ids["scope_a"]: 2, ids["scope_b"]: 2, ids["scope_c"]: 1},
        "avibe_scoped_hidden": {ids["scope_a"]: 2, ids["scope_b"]: 2},
        "all_platforms": {ids["scope_a"]: 3, ids["scope_b"]: 2, ids["scope_c"]: 2},
    }

    dispose_cached_sqlite_engines(db_path)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(ddl)
    dispose_cached_sqlite_engines(db_path)

    # Verify both without ANALYZE and after ANALYZE so stats cannot flip the plan.
    for run_analyze in (False, True):
        if run_analyze:
            with closing(sqlite3.connect(db_path)) as conn, conn:
                conn.execute("ANALYZE")
        after_results, after_plans = _eval_all()
        assert after_results == before_results

        for name, steps in after_plans.items():
            assert any(
                f"SEARCH messages USING COVERING INDEX {INDEX_NAME}" in step for step in steps
            ), (name, run_analyze, steps)
            assert not any(step.startswith("SCAN messages") for step in steps), (name, run_analyze, steps)
            assert not any("TEMP B-TREE" in step for step in steps), (name, run_analyze, steps)

    # Confirm unread_counts_by_session still picks ix_messages_unread_session cleanly.
    engine = create_sqlite_engine(db_path)
    try:
        by_session, session_plans = _capture_query_plans(
            engine,
            lambda conn: messages_service.unread_counts_by_session(conn, platform="avibe"),
        )
        assert by_session == {
            "ses_a_fg": 3,
            "ses_a_hidden": 1,
            "ses_b_fg": 1,
            "ses_legacy_orphan": 1,
            "ses_c_system": 1,
        }
        flat_steps = [step for _sql, steps in session_plans for step in steps]
        assert any("COVERING INDEX ix_messages_unread_session" in step for step in flat_steps), flat_steps
        assert not any("TEMP B-TREE" in step for step in flat_steps), flat_steps
    finally:
        engine.dispose()


@pytest.fixture()
def isolated_ui_state(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    yield tmp_path
    dispose_cached_sqlite_engines()


def _seed_ui_session(conn, session_id: str, scope_id: str) -> None:
    from storage.messages_service import _utc_now_iso
    from storage.models import agent_sessions

    now = _utc_now_iso()
    conn.execute(
        agent_sessions.insert().values(
            id=session_id,
            scope_id=scope_id,
            agent_backend="vibey",
            agent_variant="default",
            session_anchor=f"anchor_{session_id}",
            native_session_id="",
            title=session_id,
            status="active",
            visibility="foreground",
            metadata_json="{}",
            created_at=now,
            updated_at=now,
            last_active_at=now,
        )
    )


def test_sessions_mark_read_releases_write_lock_before_post_update_unread_queries(
    isolated_ui_state: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent SQLite writers must not block while sessions_mark_read computes unread counts."""
    from core.bots import BotService
    from storage.projects_service import create_project
    from vibe.sse_broker import broker
    from vibe.ui_server import app

    with BotService() as bots:
        main_bot = bots.ensure_main_bot()

    engine = create_sqlite_engine()
    try:
        with engine.begin() as conn:
            proj_a_dir = isolated_ui_state / "proj_a"
            proj_b_dir = isolated_ui_state / "proj_b"
            proj_a_dir.mkdir()
            proj_b_dir.mkdir()
            proj_a = create_project(conn, str(proj_a_dir), display_name="Proj A")
            proj_b = create_project(conn, str(proj_b_dir), display_name="Proj B")
            _seed_ui_session(conn, "ses_a", proj_a["scope_id"])
            _seed_ui_session(conn, "ses_b", proj_b["scope_id"])
            messages_service.append(
                conn, scope_id=proj_a["scope_id"], session_id="ses_a",
                platform="avibe", author="agent", message_type="result", text="reply A1",
            )
            messages_service.append(
                conn, scope_id=proj_a["scope_id"], session_id="ses_a",
                platform="avibe", author="agent", message_type="result", text="reply A2",
            )
            messages_service.append(
                conn, scope_id=proj_b["scope_id"], session_id="ses_b",
                platform="avibe", author="agent", message_type="result", text="reply B1",
            )
            messages_service.append(
                conn, scope_id=None, session_id=main_bot.session_id,
                platform="avibe", author="agent", message_type="result", text="bot reply",
            )
    finally:
        engine.dispose()

    db_path = paths.get_sqlite_state_path()
    probe_events: list[str] = []

    def _assert_sqlite_write_lock_free(stage: str) -> None:
        # With busy_timeout=0, BEGIN IMMEDIATE raises sqlite3.OperationalError
        # ("database is locked") immediately if sessions_mark_read still holds
        # SQLite's RESERVED write lock.
        raw = sqlite3.connect(db_path, timeout=0.0, isolation_level=None)
        try:
            raw.execute("PRAGMA busy_timeout = 0")
            raw.execute("BEGIN IMMEDIATE")
            raw.execute(
                "INSERT OR REPLACE INTO state_meta (key, value_json, updated_at) "
                "VALUES (?, 'true', '2026-12-13T00:00:00Z')",
                (f"perf_mark_read_lock_probe:{stage}",),
            )
            raw.execute("COMMIT")
            probe_events.append(stage)
        finally:
            raw.close()

    real_unread_summary = messages_service.unread_summary

    def _wrapped_unread_summary(*args, **kwargs):
        _assert_sqlite_write_lock_free("unread_summary")
        return real_unread_summary(*args, **kwargs)

    published: list[tuple[str, dict]] = []
    reconciled: list[tuple] = []
    monkeypatch.setattr(messages_service, "unread_summary", _wrapped_unread_summary)
    monkeypatch.setattr(broker, "publish", lambda topic, data: published.append((topic, data)))
    monkeypatch.setattr(
        "core.web_push_notifications.schedule_badge_reconciliation",
        lambda user_key, auth_ctx: reconciled.append((user_key, auth_ctx)),
    )

    client = app.test_client()
    base_url = "http://127.0.0.1:5123"
    resp = client.post(
        "/api/sessions/ses_a/mark-read",
        json={},
        base_url=base_url,
        headers=csrf_headers(client, base_url),
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert probe_events == ["unread_summary"]
    assert body == {
        "updated": 2,
        "marked_unread": [],
        "unread_counts": {proj_b["scope_id"]: 1},
        "unread_by_session": {"ses_b": 1, main_bot.session_id: 1},
        "category_by_session": {"ses_b": "session", main_bot.session_id: "bot"},
        "unread_by_category": {"bot": 1, "session": 1},
        "badge_total": 2,
    }
    assert published == [
        (
            "inbox.unread.changed",
            {
                "session_id": "ses_a",
                "scope_id": proj_a["scope_id"],
                "delta": -2,
                "marked_unread": [],
                "unread_counts": {proj_b["scope_id"]: 1},
                "unread_by_session": {"ses_b": 1, main_bot.session_id: 1},
                "category_by_session": {"ses_b": "session", main_bot.session_id: "bot"},
                "unread_by_category": {"bot": 1, "session": 1},
                "badge_total": 2,
            },
        )
    ]
    assert len(reconciled) == 1


def test_sessions_mark_read_partial_idempotent_muted_and_404_parity(
    isolated_ui_state: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core.notification_preferences import set_notification_preferences
    from storage.projects_service import create_project
    from vibe.sse_broker import broker
    from vibe.ui_server import app

    engine = create_sqlite_engine()
    try:
        with engine.begin() as conn:
            proj_dir = isolated_ui_state / "proj_edge"
            proj_dir.mkdir()
            proj = create_project(conn, str(proj_dir), display_name="Proj Edge")
            _seed_ui_session(conn, "ses_edge", proj["scope_id"])
            m1 = messages_service.append(
                conn, scope_id=proj["scope_id"], session_id="ses_edge",
                platform="avibe", author="agent", message_type="result", text="first",
            )
            messages_service.append(
                conn, scope_id=proj["scope_id"], session_id="ses_edge",
                platform="avibe", author="agent", message_type="result", text="second",
            )
    finally:
        engine.dispose()

    published: list[tuple[str, dict]] = []
    reconciled: list[tuple] = []
    monkeypatch.setattr(broker, "publish", lambda topic, data: published.append((topic, data)))
    monkeypatch.setattr(
        "core.web_push_notifications.schedule_badge_reconciliation",
        lambda user_key, auth_ctx: reconciled.append((user_key, auth_ctx)),
    )

    client = app.test_client()
    base_url = "http://127.0.0.1:5123"
    headers = csrf_headers(client, base_url)

    # 1. Partial mark-read via until_message_id marks only the first message.
    resp = client.post(
        "/api/sessions/ses_edge/mark-read",
        json={"until_message_id": m1["id"]},
        base_url=base_url,
        headers=headers,
    )
    assert resp.status_code == 200
    assert resp.get_json() == {
        "updated": 1,
        "marked_unread": [],
        "unread_counts": {proj["scope_id"]: 1},
        "unread_by_session": {"ses_edge": 1},
        "category_by_session": {"ses_edge": "session"},
        "unread_by_category": {"bot": 0, "session": 1},
        "badge_total": 1,
    }
    assert len(published) == 1
    assert len(reconciled) == 1

    # 2. Muted sessions preference: marking the remaining message read publishes
    # SSE (updated == 1) but does not schedule badge reconciliation because
    # previous_badge_total == current_badge_total == 0.
    set_notification_preferences("local", {"sessions": False})
    published.clear()
    reconciled.clear()
    resp = client.post(
        "/api/sessions/ses_edge/mark-read",
        json={},
        base_url=base_url,
        headers=headers,
    )
    assert resp.status_code == 200
    assert resp.get_json() == {
        "updated": 1,
        "marked_unread": [],
        "unread_counts": {},
        "unread_by_session": {},
        "category_by_session": {},
        "unread_by_category": {"bot": 0, "session": 0},
        "badge_total": 0,
    }
    assert len(published) == 1
    assert reconciled == []

    # 3. Repeat mark-read when already read (updated == 0): exact payload shape,
    # no SSE publish, no badge reconciliation.
    published.clear()
    reconciled.clear()
    resp = client.post(
        "/api/sessions/ses_edge/mark-read",
        json={},
        base_url=base_url,
        headers=headers,
    )
    assert resp.status_code == 200
    assert resp.get_json() == {
        "updated": 0,
        "marked_unread": [],
        "unread_counts": {},
        "unread_by_session": {},
        "category_by_session": {},
        "unread_by_category": {"bot": 0, "session": 0},
        "badge_total": 0,
    }
    assert published == []
    assert reconciled == []

    # 4. Unknown session returns 404 without running post-update aggregate reads.
    post_read_calls = 0
    real_unread_summary = messages_service.unread_summary

    def _spy_unread_summary(*args, **kwargs):
        nonlocal post_read_calls
        post_read_calls += 1
        return real_unread_summary(*args, **kwargs)

    monkeypatch.setattr(messages_service, "unread_summary", _spy_unread_summary)
    resp = client.post(
        "/api/sessions/nonexistent_session_id/mark-read",
        json={},
        base_url=base_url,
        headers=headers,
    )
    assert resp.status_code == 404
    assert "error" in resp.get_json()
    assert post_read_calls == 0
    assert published == []
    assert reconciled == []
