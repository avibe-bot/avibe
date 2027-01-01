"""Query-plan, scale, and parity regressions for Inbox feed and unread counts."""

from __future__ import annotations

import json
import time

import pytest
from sqlalchemy import event, select

from core.bots import BotService
from core.notification_categories import (
    CATEGORY_BOT,
    CATEGORY_SESSION,
    category_expression,
    current_bot_session_ids,
    current_bot_session_predicate,
    split_unread_counts,
)
from storage import message_deliveries, messages_service
from storage.agent_session_rows import (
    WORKSPACE_NOTICE_SESSION_ID,
    resolve_workspace_notice_session,
)
from storage.db import create_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import agent_sessions, agents, messages
from storage.settings_service import upsert_scope


@pytest.fixture()
def isolated_state(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    yield tmp_path


def _seed_scope(conn, native_id: str, name: str) -> str:
    now = "2026-06-01T00:00:00.000000Z"
    return upsert_scope(
        conn,
        platform="avibe",
        scope_type="project",
        native_id=native_id,
        display_name=name,
        now=now,
    )


def _seed_session(
    conn,
    session_id: str,
    *,
    scope_id: str | None,
    title: str,
    status: str = "active",
    visibility: str = "foreground",
) -> None:
    now = "2026-06-01T00:00:00.000000Z"
    conn.execute(
        agent_sessions.insert().values(
            id=session_id,
            scope_id=scope_id,
            agent_backend="vibey",
            agent_variant="default",
            session_anchor=f"anchor_{session_id}",
            native_session_id="",
            title=title,
            status=status,
            visibility=visibility,
            metadata_json="{}",
            created_at=now,
            updated_at=now,
            last_active_at=now,
        )
    )


def _insert_message(
    conn,
    *,
    msg_id: str,
    scope_id: str | None,
    session_id: str,
    author: str,
    msg_type: str,
    text: str,
    created_at: str,
    platform: str = "avibe",
    read_at: str | None = "2026-06-01T00:00:01.000000Z",
    metadata: dict | None = None,
) -> None:
    conn.execute(
        messages.insert().values(
            id=msg_id,
            scope_id=scope_id,
            session_id=session_id,
            platform=platform,
            author=author,
            type=msg_type,
            source=author,
            content_text=text,
            content_json=json.dumps({"text": text}),
            metadata_json=json.dumps(metadata or {}),
            created_at=created_at,
            updated_at=created_at,
            delivered_at=None,
            read_at=read_at,
        )
    )


def _capture_plans(engine, fn):
    statements: list[tuple[str, tuple]] = []

    def before_exec(_conn, _cursor, statement, parameters, _context, _executemany):
        statements.append((statement, tuple(parameters)))

    event.listen(engine, "before_cursor_execute", before_exec)
    try:
        with engine.connect() as conn:
            result = fn(conn)
            captured = list(statements)
            event.remove(engine, "before_cursor_execute", before_exec)
            plans = [
                (
                    sql,
                    [
                        str(row[3])
                        for row in conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
                    ],
                )
                for sql, params in captured
            ]
    finally:
        if event.contains(engine, "before_cursor_execute", before_exec):
            event.remove(engine, "before_cursor_execute", before_exec)
    return result, plans


@pytest.mark.parametrize("with_precomputed_unread", [True, False])
@pytest.mark.parametrize("with_cursor", [False, True])
def test_list_inbox_sessions_defers_display_subqueries_past_limit(
    isolated_state,
    with_precomputed_unread,
    with_cursor,
):
    """Two-stage materialized ranking must keep non-ranking subqueries out of the pre-LIMIT scan.

    Keep scope, author, identity and unread probes bounded by the winning page.
    """
    engine = create_sqlite_engine()
    try:
        with engine.begin() as conn:
            scope_p1 = _seed_scope(conn, "p1", "Project 1")
            for idx in range(5):
                sid = f"ses_plan_{idx:02d}"
                _seed_session(conn, sid, scope_id=scope_p1, title=f"S{idx}")
                _insert_message(
                    conn,
                    msg_id=f"msg_u_{idx:02d}",
                    scope_id=scope_p1,
                    session_id=sid,
                    author="user",
                    msg_type="user",
                    text="hi",
                    created_at=f"2026-06-01T00:{idx:02d}:00.000000Z",
                )
                _insert_message(
                    conn,
                    msg_id=f"msg_r_{idx:02d}",
                    scope_id=scope_p1,
                    session_id=sid,
                    author="agent",
                    msg_type="result",
                    text=f"reply {idx}",
                    created_at=f"2026-06-01T00:{idx:02d}:30.000000Z",
                    read_at=None,
                )

        cursor = "2026-06-01T00:04:30.000000Z|ses_plan_04" if with_cursor else None
        unread_map = {"ses_plan_03": 1} if with_precomputed_unread else None

        result, plans = _capture_plans(
            engine,
            lambda conn: messages_service.list_inbox_sessions(
                conn,
                unread_by_session=unread_map,
                platform="avibe",
                limit=2,
                before=cursor,
            ),
        )

        assert len(result["sessions"]) == 2
        assert len(plans) == 1
        _sql, steps = plans[0]

        ranked_scan_idx = next(i for i, s in enumerate(steps) if "SCAN inbox_ranked" in s)
        pre_limit_steps = steps[:ranked_scan_idx]
        post_limit_steps = steps[ranked_scan_idx:]

        # Stage one admits by preview; ranking seeks user input (including
        # imported read stamps) and annotations, never a tail of machine work.
        assert sum("ix_messages_inbox_agent_reply" in s for s in pre_limit_steps) == 1, pre_limit_steps
        assert any("ix_messages_mark_read (session_id=? AND author=? AND read_at=? AND <expr>>?)" in s for s in pre_limit_steps)
        assert any("ix_messages_session_type_created_id (session_id=? AND type=?)" in s for s in pre_limit_steps)
        assert any("ix_messages_inbox_activity" in s and "<expr>=?" in s for s in post_limit_steps)
        for forbidden in (
            "SEARCH scopes",
            "ix_messages_inbox_activity",
            "ix_messages_inbox_user_send",
            "ix_message_deliveries_message",
            "SEARCH session_turns",
            "ix_messages_unread_session",
            "SEARCH agents",
        ):
            assert not any(forbidden in s for s in pre_limit_steps), (forbidden, pre_limit_steps)

        # Page enrichment must not consult input or Turn history, even for a single row.
        assert any("SEARCH scopes" in s for s in post_limit_steps), post_limit_steps
        assert not any("ix_messages_inbox_user_send" in s or "message_deliveries" in s or "session_turns" in s for s in steps), steps
        assert any("LIST SUBQUERY" in s for s in post_limit_steps), post_limit_steps
        if not with_precomputed_unread:
            assert any("COVERING INDEX ix_messages_unread_session (" in s for s in post_limit_steps), post_limit_steps
        assert not any(s.startswith("SCAN messages") for s in steps), steps
    finally:
        engine.dispose()


def test_admission_reads_message_table_only_in_detail_rooms(isolated_state):
    # An index SEARCH alone does not show whether SQLite then loads a table
    # page per chat. Inspect the shared admission seek, not the page hydration.
    engine = create_sqlite_engine()
    try:
        with engine.connect() as conn:
            stamp = messages_service._latest_message_value(agent_sessions.c.id, 'avibe')
            stmt = select(stamp).select_from(agent_sessions)
            sql = str(stmt.compile(engine, compile_kwargs={'literal_binds': True}))
            plan = [r[3] for r in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + sql)]
            assert any('SEARCH detail_rooms USING COVERING INDEX ix_messages_session_type_created_id '
                       '(session_id=? AND type=?)' in step for step in plan)
            assert any('ix_messages_inbox_agent_reply' in step for step in plan)
            # A negative existence probe jumps over all message-table reads.
            root = conn.exec_driver_sql("SELECT rootpage FROM sqlite_master WHERE name='messages'").scalar_one()
            ops = conn.exec_driver_sql('EXPLAIN ' + sql).all()
            table = next(op[2] for op in ops if op[1] == 'OpenRead' and op[3] == root)
            reads = [op[0] for op in ops if op[1] == 'Column' and op[2] == table]
            assert reads and any(op[1] == 'IfNot' and op[0] < min(reads) <= max(reads) < op[3] for op in ops)
    finally:
        engine.dispose()


def test_inbox_summary_uses_one_name_lookup_for_the_page(isolated_state):
    from vibe.authorization import instance_owner_context

    engine = create_sqlite_engine()
    try:
        with engine.begin() as conn:
            scope = _seed_scope(conn, 'demo', 'Demo')
            for idx in range(8):
                sid = f'sesdemo{idx}'
                _seed_session(conn, sid, scope_id=scope, title=f'Room {idx}')
                _insert_message(conn, msg_id=f'answer{idx}', session_id=sid, scope_id=scope, author='agent',
                                msg_type='result', text=f'![#<{sid}>](url)', created_at=f'2026-06-01T00:00:0{idx}Z')
        for size in (1, 4):
            page, plans = _capture_plans(engine, lambda conn: messages_service.list_inbox_sessions(
                conn, limit=size, unread_by_session={}, authorization_context=instance_owner_context()))
            assert [row['summary'] for row in page['sessions']] == [
                {'text': f'Room {7 - idx}', 'kind': 'image'} for idx in range(size)]
            assert len(plans) == 2  # One feed, one batch of names (even inside Markdown labels).
            assert 'messages' not in plans[1][0]
            # Rank stamp and preview id, plus two conditional withdrawal windows:
            # the full preview includes harness details, the visible line does not.
            assert sum('ix_messages_inbox_agent_reply' in step for step in plans[0][1]) == 4
    finally:
        engine.dispose()


def test_inbox_batches_topic_identity_and_keeps_saved_handle_without_a_partner(isolated_state):
    engine = create_sqlite_engine()
    try:
        with engine.begin() as conn:
            for idx in range(5):
                sid = f"top_missing_{idx}"
                _seed_session(conn, sid, scope_id=None, title="Topic", visibility="topic")
                conn.execute(agent_sessions.update().where(agent_sessions.c.id == sid).values(
                    agent_backend="topic", metadata_json=json.dumps({"partner": f"old{idx}", "partner_agent_id": f"gone{idx}"}),
                ))
                _insert_message(conn, msg_id=f"answer_{idx}", session_id=sid, scope_id=None, author="agent",
                                msg_type="result", text="hello", created_at=f"2026-06-01T00:00:0{idx}Z")
        page, plans = _capture_plans(engine, lambda conn: messages_service.list_inbox_sessions(conn, topics=True))
        assert [(row["partner"], row["agent_backend"]) for row in page["sessions"]] == [
            (f"old{idx}", "topic") for idx in reversed(range(5))
        ]
        assert len(plans) <= 3  # Feed, handles and visible backends, regardless of partner count.
    finally:
        engine.dispose()


def test_list_inbox_sessions_omits_materialized_hint_before_sqlite_3_35(
    isolated_state,
    monkeypatch,
):
    """Pre-3.35 SQLite lacks ``AS MATERIALIZED`` syntax; the fallback must omit it
    from every staged CTE while returning identical rows and preserving single-query execution.
    """
    engine = create_sqlite_engine()
    try:
        with engine.begin() as conn:
            scope_p1 = _seed_scope(conn, "p_legacy", "Legacy SQLite")
            for idx in range(4):
                sid = f"ses_leg_{idx:02d}"
                _seed_session(conn, sid, scope_id=scope_p1, title=f"L{idx}")
                _insert_message(
                    conn,
                    msg_id=f"msg_leg_u_{idx:02d}",
                    scope_id=scope_p1,
                    session_id=sid,
                    author="user",
                    msg_type="user",
                    text="hi",
                    created_at=f"2026-06-01T00:{idx:02d}:00.000000Z",
                )
                _insert_message(
                    conn,
                    msg_id=f"msg_leg_r_{idx:02d}",
                    scope_id=scope_p1,
                    session_id=sid,
                    author="agent",
                    msg_type="result",
                    text=f"reply {idx}",
                    created_at=f"2026-06-01T00:{idx:02d}:30.000000Z",
                    read_at=None if idx == 2 else f"2026-06-01T00:{idx:02d}:31.000000Z",
                )

        cursor = "2026-06-01T00:03:30.000000Z|ses_leg_03"
        with engine.connect() as conn:
            expected_page1 = messages_service.list_inbox_sessions(conn, platform="avibe", limit=2)
            expected_page2 = messages_service.list_inbox_sessions(
                conn, platform="avibe", limit=2, before=cursor
            )

        monkeypatch.setattr(engine.dialect, "server_version_info", (3, 34, 1))
        page1, plans1 = _capture_plans(
            engine,
            lambda conn: messages_service.list_inbox_sessions(conn, platform="avibe", limit=2),
        )
        page2, plans2 = _capture_plans(
            engine,
            lambda conn: messages_service.list_inbox_sessions(
                conn, platform="avibe", limit=2, before=cursor
            ),
        )

        assert page1 == expected_page1
        assert page2 == expected_page2
        assert len(plans1) == 1
        assert len(plans2) == 1
        assert "MATERIALIZED" not in plans1[0][0].upper(), plans1[0][0]
        assert "MATERIALIZED" not in plans2[0][0].upper(), plans2[0][0]
    finally:
        engine.dispose()


def test_unread_counts_by_session_filters_excluded_sessions_per_group_and_keeps_orphans(
    isolated_state,
):
    """Unscoped unread counts must exclude archived/background sessions in HAVING (once per
    distinct session_id group) while preserving legacy orphan messages; scoped unread counts
    must fold status/visibility into the readable-session index lookup.
    """
    engine = create_sqlite_engine()
    try:
        with engine.begin() as conn:
            scope_keep = _seed_scope(conn, "p_keep", "Keep")
            scope_other = _seed_scope(conn, "p_other", "Other")
            _seed_session(conn, "ses_fg", scope_id=scope_keep, title="FG")
            _seed_session(
                conn,
                "ses_bg",
                scope_id=scope_keep,
                title="BG",
                visibility="background",
            )
            _seed_session(
                conn,
                "ses_arch",
                scope_id=scope_keep,
                title="Arch",
                status="archived",
            )
            _seed_session(conn, "ses_other", scope_id=scope_other, title="Other")
            resolve_workspace_notice_session(conn)

            _insert_message(
                conn,
                msg_id="msg_fg_1",
                scope_id=scope_keep,
                session_id="ses_fg",
                author="agent",
                msg_type="result",
                text="fg unread",
                created_at="2026-06-01T00:01:00.000000Z",
                read_at=None,
            )
            for idx in range(25):
                _insert_message(
                    conn,
                    msg_id=f"msg_bg_{idx:02d}",
                    scope_id=scope_keep,
                    session_id="ses_bg",
                    author="agent",
                    msg_type="result",
                    text=f"bg unread {idx}",
                    created_at=f"2026-06-01T00:02:{idx:02d}.000000Z",
                    read_at=None,
                )
            _insert_message(
                conn,
                msg_id="msg_arch_1",
                scope_id=scope_keep,
                session_id="ses_arch",
                author="agent",
                msg_type="result",
                text="arch unread",
                created_at="2026-06-01T00:03:00.000000Z",
                read_at=None,
            )
            _insert_message(
                conn,
                msg_id="msg_other_1",
                scope_id=scope_other,
                session_id="ses_other",
                author="agent",
                msg_type="result",
                text="other unread",
                created_at="2026-06-01T00:04:00.000000Z",
                read_at=None,
            )
            messages_service.append(
                conn,
                scope_id=None,
                session_id=WORKSPACE_NOTICE_SESSION_ID,
                platform="avibe",
                author="agent",
                message_type="notify",
                text="Workspace notice",
            )

        # Legacy orphan message whose session_id does not exist in agent_sessions
        # (matches pre-FK historical rows that _session_not_excluded preserves).
        with engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
            try:
                _insert_message(
                    conn,
                    msg_id="msg_orphan_1",
                    scope_id=None,
                    session_id="ses_legacy_orphan",
                    author="agent",
                    msg_type="result",
                    text="orphan unread",
                    created_at="2026-06-01T00:05:00.000000Z",
                    read_at=None,
                )
                conn.commit()
            finally:
                conn.exec_driver_sql("PRAGMA foreign_keys = ON")
                conn.commit()

        unscoped_counts, unscoped_plans = _capture_plans(
            engine,
            lambda conn: messages_service.unread_counts_by_session(conn, platform="avibe"),
        )
        assert unscoped_counts == {
            "ses_fg": 1,
            "ses_other": 1,
            "ses_legacy_orphan": 1,
            WORKSPACE_NOTICE_SESSION_ID: 1,
        }
        # Exclusion predicate sits in HAVING (post-GROUP BY) rather than WHERE
        # and filters excluded sessions via covering index seeks (no table scan).
        catalog_sql, catalog_steps = unscoped_plans[0]
        assert "HAVING " in catalog_sql and "NOT IN (" in catalog_sql.split("HAVING ", 1)[1], catalog_sql
        # The admission CTE checks archived history once. Only the outer message
        # query must avoid a per-message session check before grouping.
        prefix, outer = catalog_sql.split("SELECT messages.session_id,", 1)
        assert prefix.count("FROM agent_sessions AS ") == 1, catalog_sql
        assert "WHERE" in outer and "agent_sessions" not in outer.split("GROUP BY")[0], catalog_sql
        assert not any(
            "B-TREE FOR GROUP BY" in s or s.startswith("SCAN messages") or "SCAN agent_sessions" in s
            for s in catalog_steps
        ), catalog_steps
        assert any("COVERING INDEX ix_agent_sessions_status_visibility_activity" in s for s in catalog_steps), catalog_steps

        scoped_counts, scoped_plans = _capture_plans(
            engine,
            lambda conn: messages_service.unread_counts_by_session(
                conn,
                platform="avibe",
                scope_ids=[scope_keep],
                include_visible_bots=False,
            ),
        )
        assert scoped_counts == {"ses_fg": 1}
        scoped_sql, scoped_steps = scoped_plans[0]
        assert "HAVING" not in scoped_sql, scoped_sql
        assert not any(
            "SCAN messages" in s or "SCAN agent_sessions" in s or "TEMP B-TREE" in s
            for s in scoped_steps
        ), scoped_steps
    finally:
        engine.dispose()


def test_badge_reads_bot_identities_without_profiles_or_promoted_projects(isolated_state):
    engine = create_sqlite_engine()
    try:
        with engine.begin() as conn:
            for name, fields in (
                ("ordinary", {}), ("blank", {"handle": " "}), ("kept", {"session_id": " chat ", "from_chat": {"project_id": "p"}}),
                ("gone", {"removed_at": "then"}), ("disabled", {}), ("archived", {}),
            ):
                conn.execute(agents.insert().values(
                    id=name, name=name, normalized_name=name, backend="vibey", source="user", enabled=int(name != "disabled"),
                    archived_at="then" if name == "archived" else None, created_at="then", updated_at="then",
                    metadata_json=json.dumps({"bot": {"handle": name, **fields}}), system_prompt="not a badge field",
                ))
        ids, plans = _capture_plans(engine, current_bot_session_ids)
        assert ids == {"ses_ordinary", "chat"}
        assert len(plans) == 1 and "system_prompt" not in plans[0][0], plans
        with engine.begin() as conn:
            conn.execute(agents.update().where(agents.c.id == "kept").values(enabled=0))
            assert current_bot_session_ids(conn) == {"ses_ordinary"}
    finally:
        engine.dispose()


def test_current_bot_session_predicate_non_correlated_and_null_safe(isolated_state):
    """Bot classification must materialize active bot session ids once (LIST SUBQUERY)
    and keep both positive and negated predicates NULL-safe for nullable columns.
    """
    engine = create_sqlite_engine()
    try:
        with BotService() as service:
            main_bot = service.ensure_main_bot()
            removed_bot = service.create_bot(display_name="RemovedBot", handle="removed-bot")
            disabled_bot = service.create_bot(display_name="DisabledBot", handle="disabled-bot")
            service.remove_bot(removed_bot.handle)

        with engine.begin() as conn:
            conn.execute(
                agents.update()
                .where(agents.c.id == disabled_bot.agent.id)
                .values(enabled=0)
            )
            scope_bot = _seed_scope(conn, "p_bot", "Bot Test")
            _seed_session(conn, "ses_ordinary", scope_id=scope_bot, title="Ordinary")
            # Insert a message with NULL session_id to test nullable column behavior.
            conn.execute(
                messages.insert().values(
                    id="msg_null_sess",
                    scope_id=scope_bot,
                    session_id=None,
                    platform="avibe",
                    author="agent",
                    type="result",
                    source="agent",
                    content_text="null session",
                    content_json='{"text":"null session"}',
                    metadata_json="{}",
                    created_at="2026-06-01T00:00:00.000000Z",
                    updated_at="2026-06-01T00:00:00.000000Z",
                )
            )
            for sid in (main_bot.session_id, removed_bot.session_id, disabled_bot.session_id, "ses_ordinary"):
                _insert_message(
                    conn,
                    msg_id=f"msg_{sid}",
                    scope_id=None,
                    session_id=sid,
                    author="agent",
                    msg_type="result",
                    text=sid,
                    created_at="2026-06-01T00:00:01.000000Z",
                )

        def run_checks(conn):
            cat_rows = dict(
                conn.execute(
                    select(messages.c.id, category_expression(messages.c.session_id))
                ).all()
            )
            bot_only = [
                r[0]
                for r in conn.execute(
                    select(messages.c.id).where(current_bot_session_predicate(messages.c.session_id))
                ).all()
            ]
            non_bot = {
                r[0]
                for r in conn.execute(
                    select(messages.c.id).where(~current_bot_session_predicate(messages.c.session_id))
                ).all()
            }
            return cat_rows, bot_only, non_bot

        (cat_rows, bot_only, non_bot), plans = _capture_plans(engine, run_checks)
        assert cat_rows == {
            f"msg_{main_bot.session_id}": CATEGORY_BOT,
            f"msg_{removed_bot.session_id}": CATEGORY_SESSION,
            f"msg_{disabled_bot.session_id}": CATEGORY_SESSION,
            "msg_ses_ordinary": CATEGORY_SESSION,
            "msg_null_sess": CATEGORY_SESSION,
        }
        assert bot_only == [f"msg_{main_bot.session_id}"]
        assert non_bot == {
            f"msg_{removed_bot.session_id}",
            f"msg_{disabled_bot.session_id}",
            "msg_ses_ordinary",
            "msg_null_sess",
        }
        # Every statement uses a non-correlated LIST SUBQUERY rather than CORRELATED SCALAR SUBQUERY.
        for _sql, steps in plans:
            assert any("LIST SUBQUERY" in s for s in steps), steps
            assert not any("CORRELATED SCALAR SUBQUERY" in s for s in steps), steps
    finally:
        engine.dispose()


def test_inbox_scale_parity_across_filters_pagination_and_rbac(isolated_state):
    """Realistic multi-scope/multi-session parity & scale regression test.

    Exercises pagination, unread_only, category, platform=None, only_session,
    RBAC scope/hidden filters, linked/unlinked turn state, detached completions,
    large non-top-30 message bodies, and background unread noise.
    """
    engine = create_sqlite_engine()
    try:
        with BotService() as service:
            main_bot = service.ensure_main_bot()
            extra_bot = service.create_bot(display_name="HelperBot", handle="helper-bot")

        large_blob = "X" * 8192
        with engine.begin() as conn:
            scope_a = _seed_scope(conn, "p_a", "Alpha")
            scope_b = _seed_scope(conn, "p_b", "Beta")

            # 120 foreground sessions with replies (60 in p_a, 60 in p_b)
            # Older ones carry large message blobs that must never be touched for top-30.
            expected_order: list[str] = []
            for idx in range(120):
                sid = f"ses_fg_{idx:03d}"
                scope_id = scope_a if idx % 2 == 0 else scope_b
                _seed_session(conn, sid, scope_id=scope_id, title=f"Session {idx}")
                ts_u = f"2026-06-01T{idx // 60:02d}:{idx % 60:02d}:00.000000Z"
                ts_r = f"2026-06-01T{idx // 60:02d}:{idx % 60:02d}:30.000000Z"
                body = f"reply-{idx}" if idx >= 90 else f"old-{idx}-{large_blob}"
                is_unread = idx in {119, 115, 40, 10}
                _insert_message(
                    conn,
                    msg_id=f"msg_fg_u_{idx:03d}",
                    scope_id=scope_id,
                    session_id=sid,
                    author="user",
                    msg_type="user",
                    text=f"prompt-{idx}",
                    created_at=ts_u,
                )
                _insert_message(
                    conn,
                    msg_id=f"msg_fg_r_{idx:03d}",
                    scope_id=scope_id,
                    session_id=sid,
                    author="agent",
                    msg_type="result",
                    text=body,
                    created_at=ts_r,
                    read_at=None if is_unread else ts_r,
                )
                expected_order.append(sid)

            # 120 foreground sessions WITHOUT any preview reply (must be excluded).
            for idx in range(120):
                sid = f"ses_empty_{idx:03d}"
                _seed_session(conn, sid, scope_id=scope_a, title=f"Empty {idx}")
                _insert_message(
                    conn,
                    msg_id=f"msg_empty_u_{idx:03d}",
                    scope_id=scope_a,
                    session_id=sid,
                    author="user",
                    msg_type="user",
                    text="no reply yet",
                    created_at=f"2026-06-02T00:{idx % 60:02d}:00.000000Z",
                )

            # 100 background sessions with 15 unread rows each (= 1,500 background unread rows).
            for idx in range(100):
                sid = f"ses_bg_{idx:03d}"
                _seed_session(
                    conn,
                    sid,
                    scope_id=scope_a,
                    title=f"BG {idx}",
                    visibility="background",
                )
                for m_idx in range(15):
                    _insert_message(
                        conn,
                        msg_id=f"msg_bg_{idx:03d}_{m_idx:02d}",
                        scope_id=scope_a,
                        session_id=sid,
                        author="agent",
                        msg_type="result",
                        text="bg noise",
                        created_at=f"2026-06-03T00:{idx % 60:02d}:{m_idx:02d}.000000Z",
                        read_at=None,
                    )

            # Archived foreground session with unread reply (must be excluded).
            _seed_session(
                conn,
                "ses_archived",
                scope_id=scope_a,
                title="Archived",
                status="archived",
            )
            _insert_message(
                conn,
                msg_id="msg_archived_r",
                scope_id=scope_a,
                session_id="ses_archived",
                author="agent",
                msg_type="result",
                text="archived reply",
                created_at="2026-06-04T00:00:00.000000Z",
                read_at=None,
            )

            # Active bots (newest activity!)
            _insert_message(
                conn,
                msg_id="msg_bot_main",
                scope_id=None,
                session_id=main_bot.session_id,
                author="agent",
                msg_type="result",
                text="main bot reply",
                created_at="2026-06-05T00:00:00.000000Z",
                read_at=None,
            )
            _insert_message(
                conn,
                msg_id="msg_bot_extra",
                scope_id=None,
                session_id=extra_bot.session_id,
                author="agent",
                msg_type="result",
                text="extra bot reply",
                created_at="2026-06-04T23:59:00.000000Z",
                read_at="2026-06-04T23:59:01.000000Z",
            )

            # External-platform session (visible only when platform=None)
            _seed_session(conn, "ses_slack_only", scope_id=scope_a, title="Slack")
            _insert_message(
                conn,
                msg_id="msg_slack_r",
                scope_id=scope_a,
                session_id="ses_slack_only",
                author="agent",
                msg_type="result",
                text="slack reply",
                created_at="2099-06-05T01:00:00.000000Z",
                platform="slack",
                read_at=None,
            )

            # A session with an active linked turn on top of a prior reply.
            _seed_session(conn, "ses_active_turn", scope_id=scope_a, title="ActiveTurn")
            _insert_message(
                conn,
                msg_id="msg_act_r0",
                scope_id=scope_a,
                session_id="ses_active_turn",
                author="agent",
                msg_type="result",
                text="prior reply",
                created_at="2026-06-04T12:00:00.000000Z",
            )
            delivery = message_deliveries.insert_delivery(
                conn,
                delivery_id="msg_act_u1",
                session_id="ses_active_turn",
                priority="p3",
                state="reserved",
                snapshot=message_deliveries.message_snapshot(
                    scope_id=scope_a,
                    session_id="ses_active_turn",
                    platform="avibe",
                    author="user",
                    source="user",
                    text="working...",
                ),
                dispatch_text="working...",
                now="2026-06-04T12:01:00.000000Z",
            )
            claimed = message_deliveries.claim_start_batch(
                conn,
                turn_id="trn_act_1",
                session_id="ses_active_turn",
                backend="vibey",
                deliveries=[delivery],
                dispatch_text="working...",
                attempt_id="atm_act_1",
            )
            assert message_deliveries.bind_native_start(
                conn,
                "trn_act_1",
                expected_version=int(claimed["turn"]["version"]),
                runtime_key="rt-act",
                runtime_turn_id="rt-turn-act",
                native_turn_id="nat-turn-act",
            ) is not None
            assert message_deliveries.materialize_start_acceptance(
                conn,
                turn_id="trn_act_1",
                evidence={"kind": "native_start"},
            )

        with engine.connect() as conn:
            conn.exec_driver_sql("BEGIN")
            t0 = time.perf_counter()
            per_session = messages_service.unread_counts_by_session(conn, platform="avibe")
            p1 = messages_service.list_inbox_sessions(
                conn,
                unread_by_session=per_session,
                platform="avibe",
                limit=30,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0

            # Sanity check: synthetic scale inbox stays well under 500ms even on loaded CI.
            assert elapsed_ms < 500.0, f"unexpectedly slow synthetic inbox: {elapsed_ms:.1f} ms"

            # Unread counts exclude all 1,500 background rows and archived row.
            assert per_session == {
                main_bot.session_id: 1,
                "ses_fg_119": 1,
                "ses_fg_115": 1,
                "ses_fg_040": 1,
                "ses_fg_010": 1,
            }
            assert split_unread_counts(per_session, bot_session_ids=current_bot_session_ids(conn)) == {
                CATEGORY_BOT: 1,
                CATEGORY_SESSION: 4,
            }

            # Exact parity between precomputed unread_by_session and SQL-computed unread_count.
            p1_no_map = messages_service.list_inbox_sessions(conn, platform="avibe", limit=30)
            assert p1 == p1_no_map

            # An active turn leaves the prior reply as the preview.
            by_id = {row["session_id"]: row for row in p1["sessions"]}
            assert by_id["ses_active_turn"]["preview_text"] == "prior reply"
            assert by_id[main_bot.session_id]["category"] == CATEGORY_BOT
            assert by_id["ses_fg_119"]["category"] == CATEGORY_SESSION

            # Full keyset pagination walks all 123 avibe sessions with zero gaps/duplicates.
            collected: list[str] = [row["session_id"] for row in p1["sessions"]]
            cursor = p1["next_cursor"]
            assert cursor is not None
            while cursor is not None:
                page = messages_service.list_inbox_sessions(
                    conn,
                    unread_by_session=per_session,
                    platform="avibe",
                    limit=30,
                    before=cursor,
                )
                collected.extend(row["session_id"] for row in page["sessions"])
                cursor = page["next_cursor"]
            assert len(collected) == 123
            assert len(set(collected)) == 123
            assert collected[0] == "ses_active_turn" or collected[0] == main_bot.session_id
            assert set(collected) == set(expected_order) | {
                main_bot.session_id,
                extra_bot.session_id,
                "ses_active_turn",
            }

            # unread_only=True matches identically with and without unread_by_session.
            unread_with_map = messages_service.list_inbox_sessions(
                conn,
                unread_by_session=per_session,
                platform="avibe",
                unread_only=True,
                limit=30,
            )
            unread_without_map = messages_service.list_inbox_sessions(
                conn,
                platform="avibe",
                unread_only=True,
                limit=30,
            )
            assert unread_with_map == unread_without_map
            assert [row["session_id"] for row in unread_with_map["sessions"]] == [
                main_bot.session_id,
                "ses_fg_119",
                "ses_fg_115",
                "ses_fg_040",
                "ses_fg_010",
            ]

            # Category filters.
            bots_page = messages_service.list_inbox_sessions(
                conn, unread_by_session=per_session, platform="avibe", category="bot", limit=30
            )
            assert [row["session_id"] for row in bots_page["sessions"]] == [
                main_bot.session_id,
                extra_bot.session_id,
            ]
            assert all(row["category"] == CATEGORY_BOT for row in bots_page["sessions"])

            sessions_page = messages_service.list_inbox_sessions(
                conn, unread_by_session=per_session, platform="avibe", category="session", limit=30
            )
            assert all(row["category"] == CATEGORY_SESSION for row in sessions_page["sessions"])
            assert main_bot.session_id not in {row["session_id"] for row in sessions_page["sessions"]}

            # platform=None includes slack session at top.
            all_platforms = messages_service.list_inbox_sessions(conn, platform=None, limit=5)
            assert all_platforms["sessions"][0]["session_id"] == "ses_slack_only"

            # only_session fetches an old session past the top-30 window.
            old_row = messages_service.list_inbox_sessions(
                conn,
                unread_by_session=per_session,
                platform="avibe",
                only_session="ses_fg_005",
                limit=1,
            )
            assert [row["session_id"] for row in old_row["sessions"]] == ["ses_fg_005"]
            assert old_row["next_cursor"] is None

            # RBAC scope_ids + include_visible_bots + hidden_session_ids.
            scoped_unread = messages_service.unread_counts_by_session(
                conn,
                platform="avibe",
                scope_ids=[scope_a],
                include_visible_bots=True,
                hidden_session_ids=[extra_bot.session_id],
            )
            assert scoped_unread == {
                main_bot.session_id: 1,
                "ses_fg_040": 1,
                "ses_fg_010": 1,
            }
            scoped_feed = messages_service.list_inbox_sessions(
                conn,
                unread_by_session=scoped_unread,
                platform="avibe",
                scope_ids=[scope_a],
                include_visible_bots=True,
                hidden_session_ids=[extra_bot.session_id],
                limit=30,
            )
            scoped_ids = {row["session_id"] for row in scoped_feed["sessions"]}
            assert main_bot.session_id in scoped_ids
            assert extra_bot.session_id not in scoped_ids
            assert all(
                row["scope_id"] in (None, scope_a) for row in scoped_feed["sessions"]
            )
    finally:
        engine.dispose()
