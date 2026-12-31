"""Focused parity, query-plan, write-lock, and query-count tests for mark-read fast path.

Protects:
1. ``messages_service.unread_summary()`` returning 100% identical results to
   ``(unread_counts(), unread_counts_by_session())`` across scopes, archived
   sessions, archived projects, background sessions, hidden/visible bots,
   workspace notices, null-scope/null-session/orphan rows, and multi-platform
   messages — using ONE fused ``UNION ALL`` query against covering index
   ``ix_messages_unread_scope`` + ``ix_messages_unread_session``.
2. ``messages_service.has_unread_for_mark_read()`` sharing the exact predicate
   of ``mark_session_read()`` (including non-``avibe`` platforms, non-badge
   agent message types, and ``until_message_id`` cutoff/tie-breaks) via
   covering index ``ix_messages_mark_read``.
3. No-op ``POST /api/sessions/<id>/mark-read`` acquiring ZERO SQLite write
   locks (succeeding even while another connection holds ``BEGIN IMMEDIATE``),
   issuing ZERO ``UPDATE`` / ``COMMIT`` statements, skipping ``before_target``,
   and returning exact 200/404 payloads.
4. Active ``POST /api/sessions/<id>/mark-read`` preserving exact updates,
   ``inbox.unread.changed`` SSE publication, and badge reconciliation —
   including when the only unread agent rows are non-``avibe`` or non-badge.
"""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3

import pytest
from sqlalchemy import event

from config import paths
from storage import messages_service, migrations
from storage.agent_session_rows import (
    WORKSPACE_NOTICE_SESSION_ID,
    WORKSPACE_NOTICE_UNREAD_METADATA_KEY,
)
from storage.db import create_sqlite_engine, dispose_cached_sqlite_engines
from storage.importer import ensure_sqlite_state
from tests.ui_server_test_helpers import csrf_headers


def _capture_sql_and_plans(engine, fn):
    """Run ``fn(conn)`` and return ``(result, [(sql, params, plan_steps)])``."""
    captured: list[tuple[str, tuple]] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _record(_conn, _cursor, statement, parameters, _context, _executemany):
        captured.append((statement, tuple(parameters)))

    try:
        with engine.connect() as conn:
            result = fn(conn)
            statements = list(captured)
            plans = [
                (
                    sql,
                    params,
                    [
                        str(row[3])
                        for row in conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {sql}", params)
                    ],
                )
                for sql, params in statements
            ]
        return result, plans
    finally:
        event.remove(engine, "before_cursor_execute", _record)


def test_screen_hint_queries_seek_supplied_keys_and_expiry(monkeypatch, tmp_path):
    from core import web_push_notifications as push
    from storage.settings_service import upsert_scope

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        scope = upsert_scope(conn, platform='avibe', scope_type='project', native_id='proj_hint',
                             now='2026-01-01T00:00:00Z')
        _seed_ui_session(conn, 'ses_hint', scope)
        row = messages_service.append(conn, scope_id=scope, session_id='ses_hint', platform='avibe',
                                      author='agent', message_type='result', text='Done')

    def report(conn):
        push.record_on_screen(conn, 'ses_hint', 'local', [row['id']])
        return push._on_screen(conn, 'ses_hint', row['id'], ['local'], '9999')

    owners, plans = _capture_sql_and_plans(engine, report)
    assert owners == {'local'}
    steps = [step for _, _, plan in plans for step in plan]
    assert any('SEARCH messages' in step and 'id=?' in step for step in steps), steps
    assert any('ix_runtime_records_type_scope_expiry' in step and 'expires_at<' in step for step in steps), steps
    assert any('SEARCH runtime_records' in step and '(id=?)' in step for step in steps), steps
    assert not any('SCAN messages' in step or 'SCAN runtime_records' in step for step in steps), steps
    engine.dispose()


def _seed_parity_fixture(db_path: Path) -> dict[str, str]:
    """Seed a matrix covering every unread inclusion/exclusion edge case."""
    now = "2026-12-15T10:00:00Z"
    scope_a = "avibe::project::proj_a"
    scope_b = "avibe::project::proj_b"
    scope_archived_proj = "avibe::project::proj_archived"
    bot_visible = "ses_visible_bot"
    bot_hidden = "ses_hidden_bot"

    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.executemany(
            "INSERT INTO scopes (id, platform, scope_type, native_id, display_name, is_private, "
            "supports_threads, metadata_json, first_seen_at, last_seen_at, updated_at) "
            "VALUES (?, 'avibe', 'project', ?, ?, 0, 1, '{}', ?, ?, ?)",
            [
                (scope_a, "proj_a", "Project A", now, now, now),
                (scope_b, "proj_b", "Project B", now, now, now),
                (scope_archived_proj, "proj_archived", "Archived Project", now, now, now),
            ],
        )
        # Mark scope_archived_proj as disabled (archived project) in scope_settings.
        conn.executemany(
            "INSERT INTO scope_settings (scope_id, enabled, settings_version, settings_json, created_at, updated_at) "
            "VALUES (?, ?, 1, '{}', ?, ?)",
            [
                (scope_a, 1, now, now),
                (scope_archived_proj, 0, now, now),
            ],
        )
        # Register one visible enabled bot and one hidden enabled bot in agents.
        conn.executemany(
            "INSERT INTO agents (id, name, normalized_name, backend, enabled, source, metadata_json, created_at, updated_at) "
            "VALUES (?, ?, ?, 'vibey', 1, 'user', ?, ?, ?)",
            [
                (
                    "agent_vis_bot",
                    "visible-bot",
                    "visible-bot",
                    '{"bot": {"handle": "visible_bot"}}',
                    now,
                    now,
                ),
                (
                    "agent_hid_bot",
                    "hidden-bot",
                    "hidden-bot",
                    '{"bot": {"handle": "hidden_bot"}}',
                    now,
                    now,
                ),
            ],
        )
        conn.executemany(
            "INSERT INTO agent_sessions (id, scope_id, agent_id, agent_backend, agent_variant, "
            "session_anchor, native_session_id, title, status, visibility, metadata_json, "
            "created_at, updated_at, last_active_at) "
            "VALUES (?, ?, ?, 'vibey', 'default', ?, '', ?, ?, ?, ?, ?, ?, ?)",
            [
                ("ses_a_fg", scope_a, None, "anc_a_fg", "A FG", "active", "foreground", "{}", now, now, now),
                ("ses_a_arch", scope_a, None, "anc_a_arch", "A Arch", "archived", "foreground", "{}", now, now, now),
                ("ses_b_fg", scope_b, None, "anc_b_fg", "B FG", "active", "foreground", "{}", now, now, now),
                ("ses_b_bg", scope_b, None, "anc_b_bg", "B BG", "active", "background", "{}", now, now, now),
                (
                    "ses_arch_proj",
                    scope_archived_proj,
                    None,
                    "anc_arch_proj",
                    "Arch Proj Ses",
                    "active",
                    "foreground",
                    "{}",
                    now,
                    now,
                    now,
                ),
                (
                    bot_visible,
                    None,
                    "agent_vis_bot",
                    "anc_vis_bot",
                    "Visible Bot",
                    "active",
                    "foreground",
                    '{"kind": "bot"}',
                    now,
                    now,
                    now,
                ),
                (
                    bot_hidden,
                    None,
                    "agent_hid_bot",
                    "anc_hid_bot",
                    "Hidden Bot",
                    "active",
                    "foreground",
                    '{"kind": "bot"}',
                    now,
                    now,
                    now,
                ),
                (
                    WORKSPACE_NOTICE_SESSION_ID,
                    None,
                    None,
                    "anc_ws_notice",
                    "Workspace Notices",
                    "active",
                    "system",
                    "{}",
                    now,
                    now,
                    now,
                ),
                *[
                    (
                        f"ses_read_filler_{i}",
                        scope_a,
                        None,
                        f"anc_filler_{i}",
                        f"Read Filler {i}",
                        "active",
                        "foreground",
                        "{}",
                        now,
                        now,
                        now,
                    )
                    for i in range(60)
                ],
            ],
        )
        ws_unread_meta = f'{{"{WORKSPACE_NOTICE_UNREAD_METADATA_KEY}": true}}'
        conn.executemany(
            "INSERT INTO messages (id, scope_id, session_id, platform, author, type, "
            "content_text, content_json, metadata_json, created_at, updated_at, read_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'body', '{}', ?, ?, ?, ?)",
            [
                # scope_a: 2 active unread, 1 archived (excluded), 1 read, 1 user, 1 non-badge assistant
                ("m_a_1", scope_a, "ses_a_fg", "avibe", "agent", "result", "{}", now, now, None),
                ("m_a_2", scope_a, "ses_a_fg", "avibe", "agent", "result", "{}", now, now, None),
                ("m_a_arch", scope_a, "ses_a_arch", "avibe", "agent", "result", "{}", now, now, None),
                ("m_a_read", scope_a, "ses_a_fg", "avibe", "agent", "result", "{}", now, now, now),
                ("m_a_user", scope_a, "ses_a_fg", "avibe", "user", "user", "{}", now, now, None),
                ("m_a_asst", scope_a, "ses_a_fg", "avibe", "agent", "assistant", "{}", now, now, None),
                # NULL scope_id on a scoped session (counted in by_session, omitted from by_scope)
                ("m_a_null_scope", None, "ses_a_fg", "avibe", "agent", "result", "{}", now, now, None),
                # NULL session_id on a scope (counted in by_scope, omitted from by_session)
                ("m_a_null_ses", scope_a, None, "avibe", "agent", "result", "{}", now, now, None),
                # scope_b: 1 active + 1 background (excluded) + 1 legacy orphan + 1 slack platform
                ("m_b_1", scope_b, "ses_b_fg", "avibe", "agent", "result", "{}", now, now, None),
                ("m_b_bg", scope_b, "ses_b_bg", "avibe", "agent", "result", "{}", now, now, None),
                ("m_b_orphan", scope_b, "ses_legacy_orphan", "avibe", "agent", "result", "{}", now, now, None),
                ("m_b_slack", scope_b, "ses_b_fg", "slack", "agent", "result", "{}", now, now, None),
                # Archived project scope (enabled=0 in scope_settings)
                ("m_ap_1", scope_archived_proj, "ses_arch_proj", "avibe", "agent", "result", "{}", now, now, None),
                # Visible and hidden bot messages (scope_id=None)
                ("m_bot_vis", None, bot_visible, "avibe", "agent", "result", "{}", now, now, None),
                ("m_bot_hid", None, bot_hidden, "avibe", "agent", "result", "{}", now, now, None),
                # Workspace notice: 1 opted-in notify + 1 historical notify (not unread) + 1 slack notify
                (
                    "m_ws_1",
                    None,
                    WORKSPACE_NOTICE_SESSION_ID,
                    "avibe",
                    "agent",
                    "notify",
                    ws_unread_meta,
                    now,
                    now,
                    None,
                ),
                (
                    "m_ws_old",
                    None,
                    WORKSPACE_NOTICE_SESSION_ID,
                    "avibe",
                    "agent",
                    "notify",
                    "{}",
                    now,
                    now,
                    None,
                ),
                (
                    "m_ws_slack",
                    None,
                    WORKSPACE_NOTICE_SESSION_ID,
                    "slack",
                    "agent",
                    "notify",
                    ws_unread_meta,
                    now,
                    now,
                    None,
                ),
            ],
        )
    return {
        "scope_a": scope_a,
        "scope_b": scope_b,
        "scope_archived_proj": scope_archived_proj,
        "bot_visible": bot_visible,
        "bot_hidden": bot_hidden,
    }


def test_unread_summary_parity_and_query_plan(tmp_path: Path) -> None:
    """unread_summary must match (unread_counts, unread_counts_by_session) across all combinations."""
    db_path = tmp_path / "parity.sqlite"
    migrations.run_migrations(db_path)
    ids = _seed_parity_fixture(db_path)

    matrix = [
        ("avibe_owner", dict(platform="avibe", scope_ids=None, include_visible_bots=True, hidden_session_ids=None)),
        ("avibe_owner_hide_bot", dict(platform="avibe", scope_ids=None, include_visible_bots=True, hidden_session_ids=[ids["bot_hidden"]])),
        ("avibe_owner_hide_ws", dict(platform="avibe", scope_ids=None, include_visible_bots=True, hidden_session_ids=[WORKSPACE_NOTICE_SESSION_ID])),
        ("avibe_member_scope_a_with_bots", dict(platform="avibe", scope_ids=[ids["scope_a"]], include_visible_bots=True, hidden_session_ids=[ids["bot_hidden"]])),
        ("avibe_member_scope_a_no_bots", dict(platform="avibe", scope_ids=[ids["scope_a"]], include_visible_bots=False, hidden_session_ids=None)),
        ("avibe_member_scope_b_orphan", dict(platform="avibe", scope_ids=[ids["scope_b"]], include_visible_bots=False, hidden_session_ids=None)),
        ("avibe_member_archived_proj", dict(platform="avibe", scope_ids=[ids["scope_archived_proj"]], include_visible_bots=False, hidden_session_ids=None)),
        ("avibe_empty_scopes_no_bots", dict(platform="avibe", scope_ids=[], include_visible_bots=False, hidden_session_ids=None)),
        ("avibe_empty_scopes_with_bots", dict(platform="avibe", scope_ids=[], include_visible_bots=True, hidden_session_ids=[ids["bot_hidden"]])),
        ("all_platforms_owner", dict(platform=None, scope_ids=None, include_visible_bots=True, hidden_session_ids=None)),
        ("all_platforms_scoped", dict(platform=None, scope_ids=[ids["scope_b"]], include_visible_bots=True, hidden_session_ids=[ids["bot_hidden"]])),
    ]

    for run_analyze in (False, True):
        if run_analyze:
            with closing(sqlite3.connect(db_path)) as raw, raw:
                raw.execute("ANALYZE")
        engine = create_sqlite_engine(db_path)
        try:
            for name, kwargs in matrix:
                with engine.connect() as conn:
                    expected_counts = messages_service.unread_counts(
                        conn,
                        platform=kwargs["platform"],
                        scope_ids=kwargs["scope_ids"],
                        hidden_session_ids=kwargs["hidden_session_ids"],
                    )
                    expected_by_session = messages_service.unread_counts_by_session(
                        conn,
                        platform=kwargs["platform"],
                        scope_ids=kwargs["scope_ids"],
                        include_visible_bots=kwargs["include_visible_bots"],
                        hidden_session_ids=kwargs["hidden_session_ids"],
                    )
                (got_counts, got_by_session), plans = _capture_sql_and_plans(
                    engine,
                    lambda conn, kw=kwargs: messages_service.unread_summary(conn, **kw),
                )
                assert got_counts == expected_counts, (name, run_analyze, got_counts, expected_counts)
                assert got_by_session == expected_by_session, (
                    name,
                    run_analyze,
                    got_by_session,
                    expected_by_session,
                )

                # Verify SQL statement counts and covering-index query plans.
                messages_queries = [p for p in plans if "FROM messages" in p[0]]
                if name == "avibe_empty_scopes_no_bots":
                    assert plans == []
                    continue

                # Fused summary runs exactly ONE SQL query against messages
                # (down from 3 across unread_counts + unread_counts_by_session).
                assert len(messages_queries) == 1, (name, run_analyze, [p[0] for p in messages_queries])
                flat_steps = [step for _sql, _params, steps in messages_queries for step in steps]
                assert any(
                    "SEARCH messages USING COVERING INDEX ix_messages_unread_scope" in step
                    for step in flat_steps
                ), (name, run_analyze, flat_steps)
                assert not any(step.startswith("SCAN messages") for step in flat_steps), (
                    name,
                    run_analyze,
                    flat_steps,
                )
                assert not any("TEMP B-TREE" in step for step in flat_steps), (
                    name,
                    run_analyze,
                    flat_steps,
                )

                # Restricted scope_ids uses primary-key SEARCH on agent_sessions for candidate lookup.
                for sql, _params, steps in plans:
                    if (
                        "FROM agent_sessions" in sql
                        and "FROM messages" not in sql
                        and "JOIN agents" not in sql
                    ):
                        assert any(
                            "SEARCH agent_sessions USING INDEX sqlite_autoindex_agent_sessions_1" in step
                            for step in steps
                        ), (name, run_analyze, steps)

            # Verify generator scope_ids is consumed safely without exhaustion bugs.
            with engine.connect() as conn:
                gen_counts, gen_by_session = messages_service.unread_summary(
                    conn,
                    platform="avibe",
                    scope_ids=(s for s in [ids["scope_a"]]),
                    include_visible_bots=True,
                    hidden_session_ids=[ids["bot_hidden"]],
                )
                assert gen_counts == {ids["scope_a"]: 3}
                assert gen_by_session == {"ses_a_fg": 3, ids["bot_visible"]: 1}
        finally:
            engine.dispose()


def test_session_unread_summary_checks_access_once_before_messages(tmp_path: Path) -> None:
    path = tmp_path / "session.sqlite"
    migrations.run_migrations(path)
    ids = _seed_parity_fixture(path)
    a, b, bot = ids["scope_a"], ids["scope_b"], ids["bot_visible"]
    # A missing Session passes exclusion but cannot satisfy a scope restriction.
    cases = [
        ("ses_a_fg", [a], False, [], 3, "m_a_1"),
        ("ses_a_fg", [b], False, [], 0, None),
        ("ses_a_fg", None, False, ["ses_a_fg"], 0, None),
        (WORKSPACE_NOTICE_SESSION_ID, None, False, [], 1, "m_ws_1"),
        ("ses_a_arch", [a], False, [], 0, None),
        ("ses_b_bg", None, False, [], 0, None),
        ("ses_legacy_orphan", None, False, [], 1, "m_b_orphan"),
        ("ses_legacy_orphan", [b], False, [], 0, None),
        (bot, [], False, [], 0, None),
        (bot, [], True, [], 1, "m_bot_vis"),
        (bot, [], True, [bot], 0, None),
    ]
    engine = create_sqlite_engine(path)
    try:
        for sid, scopes, bots, hidden, count, first in cases:
            summary, plans = _capture_sql_and_plans(
                engine, lambda c: messages_service.session_unread_summary(
                    c, sid, platform="avibe", scope_ids=scopes, include_visible_bots=bots, hidden_session_ids=hidden,
                ),
            )
            assert summary == {"unread_count": count, "first_unread_message_id": first}, sid
            reads = [sql for sql, _, _ in plans if "FROM messages" in sql]
            assert bool(reads) == bool(count), sid
            assert all("agent_sessions" not in sql for sql in reads)
            lookups = [steps for sql, _, steps in plans if "FROM agent_sessions" in sql and "JOIN agents" not in sql]
            if hidden:
                assert not lookups
            else:
                lookup, = lookups
                assert any("SEARCH agent_sessions USING INDEX sqlite_autoindex_agent_sessions_1" in s for s in lookup)
    finally:
        engine.dispose()


def test_unread_sse_projects_both_maps_in_one_snapshot(tmp_path: Path, monkeypatch) -> None:
    from core import notification_preferences
    from vibe import ui_server
    from vibe.authorization import AuthorizationContext

    path = tmp_path / "delivery.sqlite"
    migrations.run_migrations(path)
    ids = _seed_parity_fixture(path)
    engine = create_sqlite_engine(path)
    monkeypatch.setattr(ui_server, "_projects_engine", lambda: engine)
    monkeypatch.setattr(notification_preferences, "get_notification_preferences", lambda key: {})
    monkeypatch.setattr(ui_server, "_accessible_project_scope_ids_for_context", lambda c, ctx: json.loads(ctx.subject) if ctx else None)
    monkeypatch.setattr(ui_server, "_hidden_bot_session_ids", lambda c, ctx: [ids["bot_hidden"]])
    event_type = "inbox.unread.changed"
    marked = {"ses_a_fg", "ses_b_fg", ids["bot_hidden"]}
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE agent_sessions SET marked_unread_at='now' WHERE id=?", [(s,) for s in marked])
    payload = json.dumps({"type": event_type, "data": {"delta": -1, "marked_unread": list(marked), "unread_counts": {"stale": 1}}})
    a, b, bot = ids["scope_a"], ids["scope_b"], ids["bot_visible"]
    all_scopes = {a: 3, b: 2, ids["scope_archived_proj"]: 1}
    all_sessions = {
        "ses_a_fg": 3, "ses_b_fg": 1, "ses_legacy_orphan": 1, "ses_arch_proj": 1,
        WORKSPACE_NOTICE_SESSION_ID: 1, bot: 1,
    }

    def who(role, scopes):
        return AuthorizationContext(instance_role=role, is_remote=True, subject=json.dumps(scopes))

    cases = [
        (None, all_scopes, all_sessions),
        (who("member", None), all_scopes, all_sessions),
        (who(None, [a]), {a: 3}, {"ses_a_fg": 3}),
        (who("viewer", [b]), {b: 2}, {"ses_b_fg": 1, bot: 1}),
        (who("viewer", []), {}, {bot: 1}),
        (who(None, []), {}, {}),
    ]
    snapshots = []

    @event.listens_for(engine, "before_cursor_execute")
    def record(conn, cursor, sql, *args):
        if "FROM messages" in sql:
            snapshots.append(conn.connection.driver_connection.in_transaction)

    try:
        for context, scopes, sessions in cases:
            snapshots.clear()
            data = json.loads(ui_server._workbench_event_payload_for_context(context, event_type, payload))["data"]
            assert data["delta"] == -1
            assert set(data["marked_unread"]) == marked.intersection(sessions)
            assert data["unread_counts"] == scopes
            assert data["unread_by_session"] == sessions
            bot_count = sessions.get(bot, 0)
            assert data["unread_by_category"] == {"bot": bot_count, "session": sum(sessions.values()) - bot_count}
            assert data["badge_total"] == sum(sessions.values())
            assert snapshots == ([True] if sessions else [])
    finally:
        event.remove(engine, "before_cursor_execute", record)
        engine.dispose()


def test_has_unread_for_mark_read_parity_and_query_plan(tmp_path: Path) -> None:
    """has_unread_for_mark_read matches mark_session_read across platforms, types, and cutoffs."""
    db_path = tmp_path / "mark_read_predicate.sqlite"
    migrations.run_migrations(db_path)
    now_t1 = "2026-12-15T10:00:01Z"
    now_t2 = "2026-12-15T10:00:02Z"
    now_t3 = "2026-12-15T10:00:03Z"

    with closing(sqlite3.connect(db_path)) as raw, raw:
        raw.execute("PRAGMA foreign_keys = OFF")
        raw.executemany(
            "INSERT INTO messages (id, scope_id, session_id, platform, author, type, "
            "content_text, content_json, metadata_json, created_at, updated_at, read_at) "
            "VALUES (?, 'scope_1', ?, ?, ?, ?, 'body', '{}', '{}', ?, ?, ?)",
            [
                # ses_user_only: only unread user message -> must be False / 0
                ("m_u1", "ses_user_only", "avibe", "user", "user", now_t1, now_t1, None),
                # ses_all_read: agent result already read -> must be False / 0
                ("m_r1", "ses_all_read", "avibe", "agent", "result", now_t1, now_t1, now_t1),
                # ses_non_badge: only non-avibe + non-badge agent rows -> must be True / 2
                ("m_nb_slack", "ses_non_badge", "slack", "agent", "result", now_t1, now_t1, None),
                ("m_nb_asst", "ses_non_badge", "avibe", "agent", "assistant", now_t2, now_t2, None),
                # ses_cutoff: read anchor at t1, two unread rows sharing timestamp t2 (tie-break on id), one at t3
                ("m_c_0", "ses_cutoff", "avibe", "agent", "result", now_t1, now_t1, now_t1),
                ("m_c_1", "ses_cutoff", "avibe", "agent", "result", now_t2, now_t2, None),
                ("m_c_2", "ses_cutoff", "avibe", "agent", "result", now_t2, now_t2, None),
                ("m_c_3", "ses_cutoff", "avibe", "agent", "result", now_t3, now_t3, None),
            ],
        )

    for run_analyze in (False, True):
        if run_analyze:
            with closing(sqlite3.connect(db_path)) as raw, raw:
                raw.execute("ANALYZE")
        engine = create_sqlite_engine(db_path)
        try:
            # Verify covering-index query plans on both no-until and with-until paths.
            val_user_only, plans_no_until = _capture_sql_and_plans(
                engine,
                lambda conn: messages_service.has_unread_for_mark_read(conn, "ses_user_only"),
            )
            assert val_user_only is False
            steps_no_until = [s for _sql, _p, steps in plans_no_until for s in steps]
            assert any(
                "SEARCH messages USING COVERING INDEX ix_messages_mark_read" in s
                for s in steps_no_until
            ), (run_analyze, steps_no_until)
            assert not any(s.startswith("SCAN messages") for s in steps_no_until), steps_no_until

            val_before_unread, plans_with_until = _capture_sql_and_plans(
                engine,
                lambda conn: messages_service.has_unread_for_mark_read(
                    conn, "ses_cutoff", until_message_id="m_c_0"
                ),
            )
            assert val_before_unread is False
            steps_with_until = [s for _sql, _p, steps in plans_with_until for s in steps]
            assert any(
                "SEARCH messages USING" in s
                and "INDEX ix_messages_mark_read" in s
                and "<expr><" in s
                for s in steps_with_until
            ), (run_analyze, steps_with_until)
            assert not any(s.startswith("SCAN messages") for s in steps_with_until), steps_with_until

            with engine.connect() as conn:
                assert messages_service.has_unread_for_mark_read(conn, "ses_all_read") is False
                assert messages_service.has_unread_for_mark_read(conn, "ses_non_badge") is True
                # Tie-break on same timestamp t2: until m_c_1 matches m_c_1 (True)
                assert (
                    messages_service.has_unread_for_mark_read(
                        conn, "ses_cutoff", until_message_id="m_c_1"
                    )
                    is True
                )
                # Unknown until_message_id falls back to all unread rows in session (True)
                assert (
                    messages_service.has_unread_for_mark_read(
                        conn, "ses_cutoff", until_message_id="nonexistent_msg_id"
                    )
                    is True
                )
        finally:
            engine.dispose()

    # Verify actual mark_session_read UPDATE query plans and rowcounts match every case.
    engine = create_sqlite_engine(db_path)
    try:
        with engine.begin() as conn:
            assert messages_service.mark_session_read(conn, "ses_user_only") == 0
            assert messages_service.mark_session_read(conn, "ses_all_read") == 0
            assert messages_service.mark_session_read(conn, "ses_non_badge") == 2
            assert messages_service.has_unread_for_mark_read(conn, "ses_non_badge") is False

            # Cutoff before any unread -> 0
            assert messages_service.mark_session_read(conn, "ses_cutoff", until_message_id="m_c_0") == 0
            # Tie-break cutoff m_c_1 -> updates ONLY m_c_1, leaving m_c_2 and m_c_3 unread
            assert messages_service.mark_session_read(conn, "ses_cutoff", until_message_id="m_c_1") == 1
            assert (
                messages_service.has_unread_for_mark_read(
                    conn, "ses_cutoff", until_message_id="m_c_1"
                )
                is False
            )
            assert (
                messages_service.has_unread_for_mark_read(
                    conn, "ses_cutoff", until_message_id="m_c_2"
                )
                is True
            )
            # Unknown until_message_id marks remaining 2 rows
            assert (
                messages_service.mark_session_read(
                    conn, "ses_cutoff", until_message_id="nonexistent_msg_id"
                )
                == 2
            )
            assert messages_service.has_unread_for_mark_read(conn, "ses_cutoff") is False

        # No-op calls, including a known cutoff, do not issue an UPDATE.
        for sid in ("ses_cutoff", "empty"):
            updated, plans = _capture_sql_and_plans(
                engine, lambda c: messages_service.mark_session_read(c, sid, until_message_id="m_c_2")
            )
            assert updated == 0
            assert not any(sql.startswith("UPDATE") for sql, _, _ in plans)
    finally:
        engine.dispose()


def test_mark_read_batches_only_matching_ids_after_analyze(tmp_path: Path) -> None:
    path = tmp_path / "batches.sqlite"
    migrations.run_migrations(path)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA foreign_keys = OFF")
        # 1,205 through the anchor, plus a later id at the same delivered/created
        # time, a user message and thousands of already-read agent messages.
        db.executemany(
            "INSERT INTO messages (id, session_id, platform, author, type, content_json, metadata_json, "
            "created_at, delivered_at, updated_at, read_at) "
            "VALUES (?, 'large', ?, ?, 'result', '{}', '{}', ?, ?, 'old', ?)",
            [
                (f"m{i:05}", "slack" if i % 2 else "avibe", "user" if i == 1206 else "agent",
                 "1" if i % 2 else "2", "2" if i % 2 else None, "old" if i > 1206 else None)
                for i in range(8000)
            ],
        )
        db.execute("ANALYZE")

    def mark(conn):
        count = messages_service.mark_session_read(conn, "large", until_message_id="m01204")
        stamps = conn.exec_driver_sql(
            "SELECT read_at, updated_at, count(*) FROM messages WHERE id <= 'm01204' GROUP BY read_at, updated_at"
        ).all()
        assert len(stamps) == 1
        read, updated, n = stamps[0]
        assert read == updated and read not in (None, "old") and n == 1205
        assert conn.exec_driver_sql(
            "SELECT id FROM messages WHERE read_at IS NULL ORDER BY id"
        ).scalars().all() == ["m01205", "m01206"]
        return count

    engine = create_sqlite_engine(path)
    try:
        count, plans = _capture_sql_and_plans(engine, mark)
        assert count == 1205
        # Exclude our two verification reads. Only one anchor lookup per call.
        anchor, *batches, reminder = plans[:-2]
        assert "agent_sessions.marked_unread_at" in reminder[0]
        assert anchor[1] == ("m01204",)
        assert len(batches) == 6
        for _, _, steps in batches:
            assert not any(step.startswith("SCAN messages") for step in steps), steps
        # SQLite 3.45 omits COVERING for this expression-index range seek.
        mark_range = "ix_messages_mark_read (session_id=? AND author=? AND read_at=? AND <expr><?"
        mark_seeks = (f"SEARCH messages USING INDEX {mark_range}", f"SEARCH messages USING COVERING INDEX {mark_range}")
        for _, _, steps in batches[::2]:
            assert any(step.startswith(mark_seeks) for step in steps), steps
        for sql, params, steps in batches[1::2]:
            assert sql.startswith("UPDATE messages") and len(params) <= 502
            assert any("SEARCH messages USING INDEX sqlite_autoindex_messages_1 (id=?)" in step for step in steps), steps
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


def test_noop_mark_read_skips_write_lock_even_under_active_writer_and_cuts_queries(
    isolated_ui_state: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No-op mark-read must take 0 write transactions and succeed while another writer holds BEGIN IMMEDIATE."""
    from core.bots import BotService
    from storage.db import get_cached_sqlite_engine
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
            _seed_ui_session(conn, "ses_clean", proj_a["scope_id"])
            _seed_ui_session(conn, "ses_other", proj_b["scope_id"])
            # ses_clean has an already-read agent reply + an unread user prompt (not agent)
            messages_service.append(
                conn,
                scope_id=proj_a["scope_id"],
                session_id="ses_clean",
                platform="avibe",
                author="agent",
                message_type="result",
                text="already read",
                read_at="2026-12-15T09:00:00Z",
            )
            messages_service.append(
                conn,
                scope_id=proj_a["scope_id"],
                session_id="ses_clean",
                platform="avibe",
                author="user",
                message_type="user",
                text="user prompt",
            )
            # Other sessions still have unread counts that must appear in the response
            messages_service.append(
                conn,
                scope_id=proj_b["scope_id"],
                session_id="ses_other",
                platform="avibe",
                author="agent",
                message_type="result",
                text="unread B",
            )
            messages_service.append(
                conn,
                scope_id=None,
                session_id=main_bot.session_id,
                platform="avibe",
                author="agent",
                message_type="result",
                text="unread bot",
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

    # Warm cached engine and attach SQL statement observer.
    cached_engine = get_cached_sqlite_engine()
    sql_log: list[str] = []

    @event.listens_for(cached_engine, "before_cursor_execute")
    def _log_sql(_conn, _cursor, statement, _parameters, _context, _executemany):
        sql_log.append(statement)

    # Hold SQLite's RESERVED write lock on an independent connection!
    # If mark-read attempts ANY write transaction / UPDATE, it would block for
    # busy_timeout (5s) and raise OperationalError("database is locked").
    db_path = paths.get_sqlite_state_path()
    blocker = sqlite3.connect(db_path, timeout=0.0, isolation_level=None)
    try:
        blocker.execute("BEGIN IMMEDIATE")
        resp = client.post(
            "/api/sessions/ses_clean/mark-read",
            json={},
            base_url=base_url,
            headers=headers,
        )
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()
        event.remove(cached_engine, "before_cursor_execute", _log_sql)

    assert resp.status_code == 200
    assert resp.get_json() == {
        "updated": 0,
        "marked_unread": [],
        "unread_counts": {proj_b["scope_id"]: 1},
        "unread_by_session": {"ses_other": 1, main_bot.session_id: 1},
        "category_by_session": {"ses_other": "session", main_bot.session_id: "bot"},
        "unread_by_category": {"bot": 1, "session": 1},
        "badge_total": 2,
    }
    assert published == []
    assert reconciled == []

    # Assert ZERO write statements and fused query count (2 messages statements:
    # 1 has_unread_for_mark_read + 1 fused unread_summary; vs 6 before).
    upper_sql = [s.strip().upper() for s in sql_log]
    assert not any(s.startswith(("UPDATE", "INSERT", "DELETE", "BEGIN IMMEDIATE")) for s in upper_sql), sql_log
    messages_stmts = [s for s in sql_log if "FROM messages" in s or "UPDATE messages" in s]
    assert len(messages_stmts) == 2, messages_stmts


def test_active_mark_read_handles_non_badge_multi_platform_and_until_cutoff(
    isolated_ui_state: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Active mark-read updates non-avibe/non-badge rows, respects until_message_id, and reduces queries."""
    from storage.db import get_cached_sqlite_engine
    from storage.projects_service import create_project
    from vibe.sse_broker import broker
    from vibe.ui_server import app

    engine = create_sqlite_engine()
    try:
        with engine.begin() as conn:
            proj_dir = isolated_ui_state / "proj_active"
            proj_dir.mkdir()
            proj = create_project(conn, str(proj_dir), display_name="Proj Active")
            _seed_ui_session(conn, "ses_non_badge", proj["scope_id"])
            _seed_ui_session(conn, "ses_cutoff", proj["scope_id"])

            # ses_non_badge has 0 avibe badge rows, but 2 agent rows that mark_session_read MUST clear:
            # one slack result + one avibe assistant row.
            messages_service.append(
                conn,
                scope_id=proj["scope_id"],
                session_id="ses_non_badge",
                platform="slack",
                author="agent",
                message_type="result",
                text="slack reply",
            )
            messages_service.append(
                conn,
                scope_id=proj["scope_id"],
                session_id="ses_non_badge",
                platform="avibe",
                author="agent",
                message_type="assistant",
                text="internal assistant row",
            )

            # ses_cutoff has two unread avibe result messages.
            m1 = messages_service.append(
                conn,
                scope_id=proj["scope_id"],
                session_id="ses_cutoff",
                platform="avibe",
                author="agent",
                message_type="result",
                text="first unread",
            )
            messages_service.append(
                conn,
                scope_id=proj["scope_id"],
                session_id="ses_cutoff",
                platform="avibe",
                author="agent",
                message_type="result",
                text="second unread",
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
    cached_engine = get_cached_sqlite_engine()

    # 1. ses_non_badge: avibe badge count is 0, yet mark-read MUST still update
    #    both non-badge/other-platform rows, publish SSE, and skip badge reconciliation.
    resp1 = client.post(
        "/api/sessions/ses_non_badge/mark-read",
        json={},
        base_url=base_url,
        headers=headers,
    )
    assert resp1.status_code == 200
    assert resp1.get_json() == {
        "updated": 2,
        "marked_unread": [],
        "unread_counts": {proj["scope_id"]: 2},
        "unread_by_session": {"ses_cutoff": 2},
        "category_by_session": {"ses_cutoff": "session"},
        "unread_by_category": {"bot": 0, "session": 2},
        "badge_total": 2,
    }
    assert len(published) == 1
    assert published[0][0] == "inbox.unread.changed"
    assert published[0][1]["delta"] == -2
    assert reconciled == []

    # 2. Active mark-read with until_message_id=m1["id"] updates only m1, publishes SSE,
    #    and reconciles badge (2 -> 1). Count messages queries on the active path.
    published.clear()
    reconciled.clear()
    active_sql: list[str] = []

    @event.listens_for(cached_engine, "before_cursor_execute")
    def _log_active(_conn, _cursor, statement, _parameters, _context, _executemany):
        active_sql.append(statement)

    try:
        resp2 = client.post(
            "/api/sessions/ses_cutoff/mark-read",
            json={"until_message_id": m1["id"]},
            base_url=base_url,
            headers=headers,
        )
    finally:
        event.remove(cached_engine, "before_cursor_execute", _log_active)

    assert resp2.status_code == 200
    assert resp2.get_json() == {
        "updated": 1,
        "marked_unread": [],
        "unread_counts": {proj["scope_id"]: 1},
        "unread_by_session": {"ses_cutoff": 1},
        "category_by_session": {"ses_cutoff": "session"},
        "unread_by_category": {"bot": 0, "session": 1},
        "badge_total": 1,
    }
    assert len(published) == 1
    assert published[0][1]["delta"] == -1
    assert len(reconciled) == 1
    assert any(s.strip().upper().startswith("UPDATE MESSAGES") for s in active_sql)
    # Active path with until_message_id:
    # 1 anchor + 1 has_unread_for_mark_read + 1 before_target count (its probes are the arms of one statement)
    # + 1 anchor + 1 ID batch + 1 UPDATE + 1 fused unread_summary = 7 messages queries
    # (1 fused unread scan instead of 3 post-commit queries).
    active_messages_stmts = [
        s for s in active_sql if "FROM messages" in s or "UPDATE messages" in s
    ]
    assert len(active_messages_stmts) == 7, active_messages_stmts
    assert active_messages_stmts[2].count("UNION ALL") == 2  # plus the Session reminder arm
    # The writer lock is taken before the ID batch is read.
    assert active_messages_stmts[4].startswith("SELECT messages.id")
    assert active_sql.index("BEGIN IMMEDIATE") < active_sql.index(active_messages_stmts[4])

    # 3. Re-posting with the same until_message_id=m1["id"] is now a no-op even though
    #    m2 is still unread! Must acquire ZERO write locks and succeed while another writer holds BEGIN IMMEDIATE.
    published.clear()
    reconciled.clear()
    repeat_sql: list[str] = []

    @event.listens_for(cached_engine, "before_cursor_execute")
    def _log_repeat(_conn, _cursor, statement, _parameters, _context, _executemany):
        repeat_sql.append(statement)

    db_path = paths.get_sqlite_state_path()
    blocker = sqlite3.connect(db_path, timeout=0.0, isolation_level=None)
    try:
        blocker.execute("BEGIN IMMEDIATE")
        resp3 = client.post(
            "/api/sessions/ses_cutoff/mark-read",
            json={"until_message_id": m1["id"]},
            base_url=base_url,
            headers=headers,
        )
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()
        event.remove(cached_engine, "before_cursor_execute", _log_repeat)

    assert resp3.status_code == 200
    assert resp3.get_json() == {
        "updated": 0,
        "marked_unread": [],
        "unread_counts": {proj["scope_id"]: 1},
        "unread_by_session": {"ses_cutoff": 1},
        "category_by_session": {"ses_cutoff": "session"},
        "unread_by_category": {"bot": 0, "session": 1},
        "badge_total": 1,
    }
    assert published == []
    assert reconciled == []
    assert not any(
        s.strip().upper().startswith(("UPDATE", "INSERT", "DELETE", "BEGIN IMMEDIATE"))
        for s in repeat_sql
    ), repeat_sql

    # 4. Active mark-read WITHOUT until_message_id marks remaining m2:
    #    1 has_unread + 1 before_target + 1 ID batch + 1 UPDATE + 1 fused unread_summary = 5 messages queries.
    published.clear()
    reconciled.clear()
    active_no_until_sql: list[str] = []

    @event.listens_for(cached_engine, "before_cursor_execute")
    def _log_active_no_until(_conn, _cursor, statement, _parameters, _context, _executemany):
        active_no_until_sql.append(statement)

    try:
        resp_m2 = client.post(
            "/api/sessions/ses_cutoff/mark-read",
            json={},
            base_url=base_url,
            headers=headers,
        )
    finally:
        event.remove(cached_engine, "before_cursor_execute", _log_active_no_until)

    assert resp_m2.status_code == 200
    assert resp_m2.get_json() == {
        "updated": 1,
        "marked_unread": [],
        "unread_counts": {},
        "unread_by_session": {},
        "category_by_session": {},
        "unread_by_category": {"bot": 0, "session": 0},
        "badge_total": 0,
    }
    assert len(published) == 1
    assert len(reconciled) == 1
    active_no_until_messages = [
        s for s in active_no_until_sql if "FROM messages" in s or "UPDATE messages" in s
    ]
    assert len(active_no_until_messages) == 5, active_no_until_messages

    # 5. Unknown session still returns 404 with ZERO write statements.
    unknown_sql: list[str] = []

    @event.listens_for(cached_engine, "before_cursor_execute")
    def _log_unknown(_conn, _cursor, statement, _parameters, _context, _executemany):
        unknown_sql.append(statement)

    try:
        resp4 = client.post(
            "/api/sessions/does_not_exist/mark-read",
            json={},
            base_url=base_url,
            headers=headers,
        )
    finally:
        event.remove(cached_engine, "before_cursor_execute", _log_unknown)

    assert resp4.status_code == 404
    assert "error" in resp4.get_json()
    assert not any(
        s.strip().upper().startswith(("UPDATE", "INSERT", "DELETE", "BEGIN IMMEDIATE"))
        for s in unknown_sql
    ), unknown_sql


def test_unauthorized_mark_read_returns_404_without_write_lock_or_unread_scan(
    isolated_ui_state: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unauthorized member gets 404 without probing unread messages or acquiring a write lock."""
    from config.v2_config import (
        AgentsConfig,
        PlatformsConfig,
        RemoteAccessConfig,
        RuntimeConfig,
        SlackConfig,
        UiConfig,
        V2Config,
    )
    from storage import project_access_service
    from storage.db import get_cached_sqlite_engine
    from storage.projects_service import create_project
    from tests.ui_server_test_helpers import remote_session_cookie
    from vibe import remote_access
    from vibe.ui_server import app

    remote_origin = "https://member.avibe.bot"
    remote_peer = {"REMOTE_ADDR": "203.0.113.10"}

    config = V2Config(
        mode="self_host",
        version="v2",
        platform="slack",
        platforms=PlatformsConfig(enabled=["slack"], primary="slack"),
        slack=SlackConfig(bot_token=""),
        runtime=RuntimeConfig(default_cwd="."),
        agents=AgentsConfig(),
        ui=UiConfig(),
        remote_access=RemoteAccessConfig(),
    )
    cloud = config.remote_access.vibe_cloud
    cloud.enabled = True
    cloud.public_url = remote_origin
    cloud.client_id = "vr_client_123"
    cloud.instance_id = "inst_123"
    cloud.session_secret = "session-secret"
    cloud.authorization_endpoint = "https://backend.test/oauth/authorize"
    cloud.redirect_uri = f"{remote_origin}/auth/callback"
    config.save()

    engine = create_sqlite_engine()
    try:
        with engine.begin() as conn:
            proj_dir = isolated_ui_state / "proj_private"
            proj_dir.mkdir()
            proj = create_project(conn, str(proj_dir), display_name="Private Project")
            project_access_service.apply_project_access_intent(
                conn,
                {
                    "project_id": proj["id"],
                    "revision": 1,
                    "mode": "restricted",
                    "bindings": [
                        {
                            "principal_kind": "email",
                            "principal_value": "alice@example.com",
                            "access_role": "editor",
                        }
                    ],
                },
            )
            _seed_ui_session(conn, "ses_private", proj["scope_id"])
            messages_service.append(
                conn,
                scope_id=proj["scope_id"],
                session_id="ses_private",
                platform="avibe",
                author="agent",
                message_type="result",
                text="secret unread",
            )
    finally:
        engine.dispose()

    client = app.test_client()
    cookie_value = remote_session_cookie(
        config,
        "outsider@example.com",
        "user-viewer-outsider@example.com",
        role="viewer",
        access_source="organization_group",
        organization_id="org-1",
        organization_member_id="member-outsider",
        organization_role="member",
        group_ids=[],
    )
    client.set_cookie(
        remote_access.SESSION_COOKIE_NAME,
        cookie_value,
        domain="member.avibe.bot",
    )
    headers = csrf_headers(client, remote_origin)
    # Its first request writes the device down, once and never waiting for the store: tests/test_known_devices.py.
    assert client.get("/api/devices", base_url=remote_origin, environ_base=remote_peer).status_code in (200, 403)

    unread_summary_calls = 0
    real_unread_summary = messages_service.unread_summary

    def _spy_unread_summary(*args, **kwargs):
        nonlocal unread_summary_calls
        unread_summary_calls += 1
        return real_unread_summary(*args, **kwargs)

    monkeypatch.setattr(messages_service, "unread_summary", _spy_unread_summary)

    cached_engine = get_cached_sqlite_engine()
    sql_log: list[str] = []

    @event.listens_for(cached_engine, "before_cursor_execute")
    def _log_unauth(_conn, _cursor, statement, _parameters, _context, _executemany):
        sql_log.append(statement)

    db_path = paths.get_sqlite_state_path()
    blocker = sqlite3.connect(db_path, timeout=0.0, isolation_level=None)
    try:
        blocker.execute("BEGIN IMMEDIATE")
        resp = client.post(
            "/api/sessions/ses_private/mark-read",
            json={},
            base_url=remote_origin,
            environ_base=remote_peer,
            headers=headers,
        )
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()
        event.remove(cached_engine, "before_cursor_execute", _log_unauth)

    assert resp.status_code == 404
    assert unread_summary_calls == 0
    assert not any(
        s.strip().upper().startswith(("UPDATE", "INSERT", "DELETE", "BEGIN IMMEDIATE"))
        for s in sql_log
    ), sql_log
    assert not any("FROM messages" in s for s in sql_log), sql_log

