"""Parity, routing, query-plan, and bounded-scan tests for hybrid K-way message search.

Protects:
- 100% mathematical, ordering, tie-breaking, snippet, and access-control parity
  between ``search_messages`` (hybrid FTS5 selectivity probe + exact K-way
  newest-first merge) and the authoritative single-SQL ledger scan.
- Covering prefix and range seeks on ``ix_who_messages_legacy``, keyed
  hydration, and session/type seeks for exhaustive LIKE.
- Hybrid routing between selective FTS5, high-frequency FTS5 -> K-way, and
  budget-exhaustion fallbacks.
- ``context_visibility`` masking parity for both indexed and ``interim`` rows.
- Sanitized ``DatabaseError`` fallback on FTS probe failures vs propagation of
  authoritative ledger errors.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Iterable, Optional

import pytest
from sqlalchemy import event, or_, select
from sqlalchemy.exc import DatabaseError

from core.agent_core.messages import UserMessage, text as message_text
from storage import (
    context_return,
    context_versions,
    context_visibility,
    message_search_index,
    messages_service,
    restore_points,
)
from storage.agent_transcript import SQLiteTranscriptStore
from storage.db import create_sqlite_engine, escape_sql_like
from storage.importer import ensure_sqlite_state
from storage.models import agent_sessions, agents, messages, scope_settings, scopes
from tests.test_message_search import _insert_msg, _seed_scope, _seed_session
from vibe.message_types import types_with


@pytest.fixture()
def engine(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    eng = create_sqlite_engine()
    yield eng
    eng.dispose()


def _drain_fts(engine) -> None:
    for _ in range(200):
        status = message_search_index.run_batch(engine)
        if status == "idle":
            return
        assert status == "pending"
    pytest.fail("FTS backfill did not finish within 200 batches")


def _authoritative_oracle(
    conn,
    *,
    query: str,
    platform: str = "avibe",
    types: Optional[Iterable[str]] = None,
    limit: int = 50,
    include_archived: bool = False,
    scope_ids: Optional[Iterable[str]] = None,
    include_visible_bots: bool = False,
    hidden_session_ids: Optional[Iterable[str]] = None,
) -> dict[str, Any]:
    """Reference authoritative single-SQL search implementation for exact parity checks."""
    cleaned = (query or "").strip()
    if not cleaned:
        return {"sessions": [], "total": 0, "session_count": 0}
    type_list = list(dict.fromkeys(types if types is not None else types_with("searchable")))
    if not type_list:
        return {"sessions": [], "total": 0, "session_count": 0}
    like = escape_sql_like(cleaned)
    effective_limit = min(max(int(limit), 1), 200)
    archived_filters = () if include_archived else (agent_sessions.c.status != "archived",)
    readable = messages_service._readable_session_filter(conn, scope_ids, include_visible_bots)
    hidden = messages_service._hidden_ids(hidden_session_ids)

    with context_visibility.scope(conn, None) as mask:
        stmt = (
            select(
                messages.c.id,
                messages.c.session_id,
                messages.c.author,
                messages.c.source,
                messages.c.type,
                messages.c.content_text,
                messages.c.created_at,
                agent_sessions.c.title,
                agent_sessions.c.status,
                scopes.c.native_id.label("project_id"),
                scopes.c.display_name.label("project_name"),
            )
            .select_from(
                messages.join(agent_sessions, agent_sessions.c.id == messages.c.session_id)
                .join(scopes, scopes.c.id == agent_sessions.c.scope_id, isouter=True)
                .join(scope_settings, scope_settings.c.scope_id == agent_sessions.c.scope_id, isouter=True)
            )
            .where(messages.c.platform == platform, *context_visibility.visible(mask, messages))
            .where(messages.c.type.in_(type_list))
            .where(messages.c.content_text.is_not(None))
            .where(messages.c.content_text.ilike(f"%{like}%", escape="\\"))
            .where(*archived_filters)
            .where(agent_sessions.c.visibility == "foreground")
            .where(or_(scope_settings.c.enabled.is_(None), scope_settings.c.enabled != 0))
            .order_by(messages_service.transcript_order_value(messages).desc(), messages.c.id.desc())
            .limit(effective_limit)
        )
        if readable is not None:
            stmt = stmt.where(readable)
        if hidden:
            stmt = stmt.where(messages.c.session_id.not_in(hidden))
        rows = list(conn.execute(stmt).mappings().all())

    grouped: dict[str, dict[str, Any]] = {}
    total = 0
    for row in rows:
        sid = row["session_id"]
        bucket = grouped.get(sid)
        if bucket is None:
            bucket = {
                "session_id": sid,
                "title": row["title"],
                "project_id": row["project_id"],
                "project_name": row["project_name"],
                "archived": row["status"] == "archived",
                "matches": [],
            }
            grouped[sid] = bucket
        bucket["matches"].append(
            {
                "id": row["id"],
                "author": row["author"],
                "source": row["source"],
                "type": row["type"],
                "created_at": row["created_at"],
                "snippet": messages_service.build_snippet(row["content_text"], cleaned),
            }
        )
        total += 1
    sessions = list(grouped.values())
    return {"sessions": sessions, "total": total, "session_count": len(sessions)}


def _seed_visible_bot(conn, handle: str = "helper") -> str:
    now = messages_service._utc_now_iso()
    agent_id = f"agent_bot_{handle}"
    session_id = f"bot_{handle}"
    conn.execute(
        agents.insert().values(
            id=agent_id,
            name=f"bot-{handle}",
            normalized_name=f"bot-{handle}",
            backend="vibey",
            enabled=1,
            source="custom",
            metadata_json=json.dumps({"bot": {"handle": handle}}),
            created_at=now,
            updated_at=now,
        )
    )
    conn.execute(
        agent_sessions.insert().values(
            id=session_id,
            scope_id=None,
            agent_id=agent_id,
            agent_name=f"bot-{handle}",
            agent_backend="vibey",
            agent_variant="vibey",
            session_anchor=f"bot:{handle}",
            native_session_id="",
            title=f"Bot {handle}",
            status="active",
            visibility="foreground",
            metadata_json=json.dumps({"kind": "bot", "bot_handle": handle}),
            created_at=now,
            updated_at=now,
            last_active_at=now,
        )
    )
    return session_id


def test_kway_exact_parity_across_short_queries_filters_tie_breaks_and_interim(engine):
    """K-way search matches authoritative SQL across pages, ties, interim rows, and all filters."""
    with engine.begin() as conn:
        live_scope = _seed_scope(conn, "proj_live", "Live Project")
        legacy_scope = _seed_scope(conn, "proj_legacy", "Legacy Project")
        disabled_scope = _seed_scope(conn, "proj_disabled", "Disabled Project")
        other_scope = _seed_scope(conn, "proj_other", "Other Project")

        now = messages_service._utc_now_iso()
        conn.execute(
            scope_settings.insert().values(
                scope_id=live_scope,
                enabled=1,
                settings_version=1,
                settings_json="{}",
                created_at=now,
                updated_at=now,
            )
        )
        conn.execute(
            scope_settings.insert().values(
                scope_id=disabled_scope,
                enabled=0,
                settings_version=1,
                settings_json="{}",
                created_at=now,
                updated_at=now,
            )
        )

        _seed_session(conn, live_scope, "ses_heavy_1", "Heavy 1")
        _seed_session(conn, legacy_scope, "ses_heavy_2", "Heavy 2")
        _seed_session(conn, live_scope, "ses_archived", "Archived", status="archived")
        _seed_session(conn, live_scope, "ses_bg", "Background", visibility="background")
        _seed_session(conn, live_scope, "ses_sys", "System", visibility="system")
        _seed_session(conn, disabled_scope, "ses_disabled", "Disabled Proj")
        _seed_session(conn, other_scope, "ses_other", "Other Proj")
        _seed_session(conn, live_scope, "ses_interim_only", "Interim Only")
        bot_sid = _seed_visible_bot(conn, "helper")

        # Multi-page session (> 64 rows) mixing 80% assistant noise + searchable types + ties.
        for i in range(150):
            ts = f"2026-11-01T10:{i // 60:02d}:{i % 60:02d}.000000Z"
            if i % 5 == 0:
                msg_type = ("user", "result", "harness", "annotation", "output", "vault")[(i // 5) % 6]
                text = f"重启 PR 50% value_x slash\\path École école msg-{i}"
            else:
                msg_type = "assistant"
                text = f"重启 assistant noise {i}"
            _insert_msg(
                conn,
                live_scope,
                "ses_heavy_1",
                "user" if msg_type == "user" else "agent",
                text,
                ts,
                msg_type=msg_type,
                msg_id=f"h1_{i:04d}",
            )

        # Identical timestamps across page boundary and across sessions to stress tie-breaking.
        tie_ts = "2026-11-02T00:00:00.000000Z"
        for idx, (sid, scope, mid, txt) in enumerate(
            (
                ("ses_heavy_1", live_scope, "tie_a", "重启 tie A"),
                ("ses_heavy_1", live_scope, "tie_d", "重启 tie D"),
                ("ses_heavy_2", legacy_scope, "tie_b", "重启 tie B"),
                ("ses_heavy_2", legacy_scope, "tie_e", "重启 tie E"),
                ("ses_archived", live_scope, "tie_c", "重启 tie archived C"),
                ("ses_interim_only", live_scope, "tie_f", "重启 tie interim F"),
            )
        ):
            _insert_msg(
                conn,
                scope,
                sid,
                "agent" if sid == "ses_interim_only" else "user",
                txt,
                tie_ts,
                msg_type="interim" if sid == "ses_interim_only" else "user",
                msg_id=mid,
            )

        # Late delivered_at out-of-order relative to created_at.
        _insert_msg(
            conn,
            legacy_scope,
            "ses_heavy_2",
            "user",
            "重启 late delivered_at wins",
            "2026-10-01T00:00:00.000000Z",
            delivered_at="2026-11-05T00:00:00.000000Z",
            msg_id="late_delivered",
        )
        # Interim row mixed into normal session + NULL content_text + non-avibe platform + NUL byte.
        _insert_msg(
            conn,
            legacy_scope,
            "ses_heavy_2",
            "agent",
            "重启 interim inside normal session",
            "2026-11-04T00:00:00.000000Z",
            msg_type="interim",
            msg_id="mixed_interim",
        )
        _insert_msg(
            conn,
            legacy_scope,
            "ses_heavy_2",
            "user",
            None,
            "2026-11-04T01:00:00.000000Z",
            msg_id="null_text",
        )
        _insert_msg(
            conn,
            legacy_scope,
            "ses_heavy_2",
            "user",
            "重启 on slack platform",
            "2026-11-04T02:00:00.000000Z",
            platform="slack",
            msg_id="slack_msg",
        )
        _insert_msg(
            conn,
            legacy_scope,
            "ses_heavy_2",
            "user",
            "a\x00b nul match",
            "2026-11-04T03:00:00.000000Z",
            msg_id="nul_msg",
        )
        # Rows in excluded / scoped / bot sessions.
        for sid, scope in (
            ("ses_bg", live_scope),
            ("ses_sys", live_scope),
            ("ses_disabled", disabled_scope),
            ("ses_other", other_scope),
            (bot_sid, None),
        ):
            _insert_msg(
                conn,
                scope,
                sid,
                "user",
                f"重启 PR in {sid}",
                "2026-11-03T12:00:00.000000Z",
                msg_id=f"msg_{sid}",
            )

    queries = ["重启", "PR", "50%", "value_x", "slash\\path", "Éco", "éco", "tie", "a\x00b", "zz_no_hit"]
    option_sets: list[dict[str, Any]] = [
        {"limit": 1},
        {"limit": 5},
        {"limit": 20},
        {"limit": 70},
        {"include_archived": True, "limit": 25},
        {"scope_ids": [live_scope], "limit": 25},
        {"scope_ids": [live_scope], "include_visible_bots": True, "limit": 25},
        {"scope_ids": [], "limit": 25},
        {"hidden_session_ids": ["ses_heavy_1"], "limit": 25},
        {"types": ["user", "result"], "limit": 25},
        {"types": ["interim"], "limit": 25},
        {"types": ["assistant"], "limit": 15},
        {"types": [], "limit": 15},
        {"platform": "slack", "limit": 10},
    ]

    with engine.connect() as conn:
        for query in queries:
            for opts in option_sets:
                expected = _authoritative_oracle(conn, query=query, **opts)
                actual = messages_service.search_messages(conn, query=query, **opts)
                assert actual == expected, f"Parity mismatch for query={query!r}, opts={opts!r}"
        # Verify generator hidden_session_ids works identically.
        expected_gen = _authoritative_oracle(conn, query="重启", hidden_session_ids=["ses_heavy_1"])
        actual_gen = messages_service.search_messages(
            conn, query="重启", hidden_session_ids=(sid for sid in ("ses_heavy_1",))
        )
        assert actual_gen == expected_gen


def test_hybrid_fts_routing_selective_high_frequency_and_budget_fallback(engine, monkeypatch):
    """Selective FTS stays on FTS5; high-frequency FTS routes to K-way; budget hits fall back cleanly."""
    with engine.begin() as conn:
        scope = _seed_scope(conn)
        _seed_session(conn, scope, "ses_main", "Main")
        _seed_session(conn, scope, "ses_old", "Old")

        # The searchable rows alone should exhaust a reduced budget for buriedterm.
        for i in range(80):
            _insert_msg(
                conn,
                scope,
                "ses_main",
                "user",
                f"commonterm row {i}",
                f"2026-11-10T10:{i // 60:02d}:{i % 60:02d}.000000Z",
                msg_id=f"c_{i:04d}",
            )
        for i in range(3):
            _insert_msg(
                conn,
                scope,
                "ses_old",
                "user",
                f"rareneedle row {i}",
                f"2026-10-01T00:00:0{i}.000000Z",
                msg_id=f"r_{i:04d}",
            )
        # Excluded archived hits make the probe broad. Assistant rows must
        # not consume any of the budget before the actual user match.
        _seed_session(conn, scope, "ses_buried", "Buried")
        _seed_session(conn, scope, "ses_buried_archived", "Buried Archived", status="archived")
        for i in range(25):
            _insert_msg(
                conn,
                scope,
                "ses_buried_archived",
                "user",
                f"buriedterm archived match {i}",
                f"2026-09-01T10:00:{i:02d}.000000Z",
                msg_id=f"b_arch_{i:04d}",
            )
        for i in range(70):
            _insert_msg(
                conn,
                scope,
                "ses_buried",
                "agent",
                f"buriedterm assistant noise {i}",
                f"2026-11-20T10:{i // 60:02d}:{i % 60:02d}.000000Z",
                msg_type="assistant",
                msg_id=f"b_noise_{i:04d}",
            )
        _insert_msg(
            conn,
            scope,
            "ses_buried",
            "user",
            "buriedterm real user match",
            "2026-10-01T00:00:00.000000Z",
            msg_id="b_real",
        )
        # Interim rows participate in the same ordered stream as other types.
        for i in range(4):
            _insert_msg(
                conn,
                scope,
                "ses_main",
                "agent",
                f"commonterm interim {i}",
                f"2026-11-11T00:00:0{i}.000000Z",
                msg_type="interim",
                msg_id=f"int_{i:04d}",
            )

    _drain_fts(engine)
    monkeypatch.setattr(messages_service, "_SEARCH_FTS_SELECTIVE_LIMIT", 20)

    executed: list[str] = []

    def track(conn, cursor, statement, parameters, context, executemany):
        if not statement.startswith(("SAVEPOINT", "RELEASE", "ROLLBACK", "BEGIN", "EXPLAIN")):
            executed.append(statement)

    event.listen(engine, "before_cursor_execute", track)
    try:
        with engine.connect() as conn:
            # 1. Selective 3+ char query (3 <= 20): uses FTS5 CROSS JOIN directly, zero K-way page scans.
            executed.clear()
            res_sel = messages_service.search_messages(conn, query="rareneedle", limit=10)
            assert res_sel == _authoritative_oracle(conn, query="rareneedle", limit=10)
            assert any("CROSS JOIN messages" in sql for sql in executed)
            assert not any("AS matching_id" in sql for sql in executed)

            # 2. High-frequency 3+ char query (80 > 20): probes FTS5, routes to K-way, skips FTS CROSS JOIN.
            executed.clear()
            res_hi = messages_service.search_messages(conn, query="commonterm", limit=10)
            assert res_hi == _authoritative_oracle(conn, query="commonterm", limit=10)
            assert any("message_search_fts MATCH ?" in sql for sql in executed)
            assert any("AS matching_id" in sql for sql in executed)
            assert not any("CROSS JOIN messages" in sql for sql in executed)

            # 3. High-frequency FTS query where K-way hits scan budget -> falls back to FTS CROSS JOIN.
            monkeypatch.setattr(messages_service, "_SEARCH_KWAY_MAX_SCAN_ROWS", 32)
            executed.clear()
            res_budget = messages_service.search_messages(conn, query="buriedterm", limit=10)
            assert res_budget == _authoritative_oracle(conn, query="buriedterm", limit=10)
            assert res_budget["total"] == 1
            assert any("AS matching_id" in sql for sql in executed)
            assert any("CROSS JOIN messages" in sql for sql in executed)

            # 4. Short (< 3 char) query hitting K-way scan budget -> falls back to authoritative SQL.
            executed.clear()
            res_short_fallback = messages_service.search_messages(conn, query="bu", limit=10)
            assert res_short_fallback == _authoritative_oracle(conn, query="bu", limit=10)
            assert res_short_fallback["total"] == 1
            assert any("AS matching_id" in sql for sql in executed)
            assert any("ix_messages_session_type_created_id" in sql for sql in executed)
            assert not any("message_search_fts MATCH" in sql for sql in executed)

            # 5. The only eligible searchable row fits, even with more unrelated
            # activity than the scan budget.
            executed.clear()
            opts = {"query": "bu", "types": ["user", "interim"], "hidden_session_ids": ["ses_main", "ses_old"]}
            result = messages_service.search_messages(conn, **opts)
            assert result == _authoritative_oracle(conn, **opts)
            assert result["total"] == 1
            assert sum("AS matching_id" in sql for sql in executed) == 1
            assert not any("CROSS JOIN messages" in sql for sql in executed)
    finally:
        event.remove(engine, "before_cursor_execute", track)


@pytest.mark.parametrize("analyze", [False, True])
def test_typed_pages_and_exhaustive_like_use_keyed_reads(engine, monkeypatch, analyze):
    """Neither an unrelated activity stream nor planner statistics may widen heap reads."""
    with engine.begin() as conn:
        scope = _seed_scope(conn)
        _seed_session(conn, scope, "ses_plan", "Plan Session")
        # Enough raw keys to require a continuation on both timestamp arms.
        for i in range(140):
            _insert_msg(
                conn,
                scope,
                "ses_plan",
                "user",
                "重启 match" if i == 0 else f"plain noise {i}",
                f"2026-11-01T10:{i // 60:02d}:{i % 60:02d}.000000Z",
                msg_id=f"p_{i:04d}",
                delivered_at="2026-11-02" if i % 2 else None,
            )
        for i in range(20):
            sid = f"unrelated_{i}"
            _seed_session(conn, scope, sid, visibility="background" if i % 2 else "foreground")
            conn.execute(messages.insert(), [
                dict(id=f"{sid}_{j}", scope_id=scope, session_id=sid, author="agent", platform="avibe",
                     type="assistant", content_text="重启", content_json="{}", metadata_json="{}",
                     created_at="2026-12-01", updated_at="2026-12-01")
                for j in range(75)
            ])
        _insert_msg(
            conn,
            scope,
            "ses_plan",
            "agent",
            "重启 interim",
            "2026-11-01T09:00:00.000000Z",
            msg_type="interim",
            msg_id="p_interim",
        )

        if analyze:
            conn.exec_driver_sql("ANALYZE")
        expected = _authoritative_oracle(conn, query="重启", limit=10)
        assert expected["total"] == 2

    captured: list[tuple[str, list[str]]] = []

    def explain(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith(("EXPLAIN", "SAVEPOINT", "RELEASE", "ROLLBACK", "BEGIN")):
            return
        plan = [row[3] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters)]
        captured.append((statement, plan))

    event.listen(engine, "before_cursor_execute", explain)
    try:
        with engine.connect() as conn:
            assert messages_service.search_messages(conn, query="重启", limit=10) == expected
            assert sum("AS matching_id" in sql for sql, _ in captured) == 3
            monkeypatch.setattr(messages_service, "_SEARCH_KWAY_MAX_SCAN_ROWS", 0)
            assert messages_service.search_messages(conn, query="重启", limit=10) == expected
    finally:
        event.remove(engine, "before_cursor_execute", explain)

    plans = [line for _, plan in captured for line in plan]
    assert not any("SCAN messages" in line for line in plans), plans
    assert any("COVERING INDEX ix_who_messages_legacy (author>?)" in line for line in plans)
    assert any("(created_at,id)<" in line or "created_at<" in line for line in plans), plans
    assert any("delivered_at<" in line for line in plans), plans
    assert any("ix_messages_session_type_created_id (session_id=? AND type=?)" in line for line in plans), plans
    for sql, plan in captured:
        if "AS matching_id" in sql or "WHERE id IN" in sql:
            assert any("sqlite_autoindex_messages_1 (id=?)" in line for line in plan), plan
        if "ix_who_messages_legacy" in sql:
            # The non-null arm may sort the final id term within an equal-delivery group only.
            assert not any("TEMP B-TREE FOR ORDER BY" in line for line in plan), plan
            assert all("COVERING INDEX ix_who_messages_legacy" in line for line in plan if "SEARCH messages" in line)


def test_broad_fts_includes_dirty_and_oversized_on_pages_and_fallback(engine, monkeypatch):
    with engine.begin() as conn:
        scope = _seed_scope(conn)
        _seed_session(conn, scope, "s")
        conn.execute(messages.insert(), [
            dict(id=f"m{i:04d}", session_id="s", platform="avibe", author="user", type="user",
                 content_text="frequent", content_json="{}", metadata_json="{}", created_at="1", updated_at="1")
            for i in range(1500)
        ])
        _insert_msg(conn, scope, "s", "agent", "x" * 65537 + " frequent", "2", msg_id="oversized")
    _drain_fts(engine)
    with engine.begin() as conn:
        _insert_msg(conn, scope, "s", "user", "Frequent dirty", "3", msg_id="dirty")
        expected = _authoritative_oracle(conn, query="frequent")
        assert [m["id"] for m in expected["sessions"][0]["matches"][:2]] == ["dirty", "oversized"]
        seen = []
        event.listen(conn, "before_cursor_execute", lambda c, cur, sql, *args: seen.append(sql))
        assert messages_service.search_messages(conn, query="frequent") == expected
        assert any("AS matching_id" in sql for sql in seen)
        assert not any("CROSS JOIN messages" in sql for sql in seen)
        seen.clear()
        monkeypatch.setattr(messages_service, "_SEARCH_KWAY_MAX_SCAN_ROWS", 0)
        assert messages_service.search_messages(conn, query="frequent") == expected
        assert any("message_search_dirty" in sql and "CROSS JOIN messages" in sql for sql in seen)


def test_missing_typed_indexes_keep_authoritative_search(engine):
    with engine.begin() as conn:
        scope = _seed_scope(conn)
        _seed_session(conn, scope, "s")
        _seed_session(conn, scope, "archived", status="archived")
        for sid in ("s", "archived"):
            _insert_msg(conn, scope, sid, "agent", "PR", "2", msg_id=sid, msg_type="interim")
        expected = _authoritative_oracle(conn, query="pr")
        assert expected["total"] == 1
        for index in ("ix_who_messages_legacy", "ix_messages_session_type_created_id"):
            conn.exec_driver_sql(f"DROP INDEX {index}")
            assert messages_service.search_messages(conn, query="pr") == expected


@pytest.mark.usefixtures("the_old_way")
async def test_kway_respects_context_visibility_mask_for_indexed_and_interim_rows(engine, monkeypatch):
    """Masked rows from context_return stay hidden under both short K-way and high-frequency FTS->K-way."""
    transcript = SQLiteTranscriptStore(engine)
    with engine.begin() as conn:
        restore_points.set_enabled(conn, True)
        scope = _seed_scope(conn)
        _seed_session(conn, scope, "ses_ctx", "Context Session")
        conn.execute(
            agent_sessions.update()
            .where(agent_sessions.c.id == "ses_ctx")
            .values(agent_backend="vibey")
        )
        vis_id = messages_service.append(
            conn,
            scope_id=scope,
            session_id="ses_ctx",
            platform="avibe",
            author="user",
            message_type="user",
            text="重启 visible baseline",
        )["id"]
    await transcript.consume_input("ses_ctx", vis_id, UserMessage((message_text("重启 visible baseline"),)))
    with engine.connect() as conn:
        conn.exec_driver_sql("BEGIN")
        saved_version = context_versions.capture(conn, "ses_ctx")
    with engine.begin() as conn:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        point_id = restore_points.save(conn, "ses_ctx", saved_version, kind="manual", label="before hidden")

    # Rows created after the restore point (both user + interim) that will be hidden upon return.
    with engine.begin() as conn:
        hid_user_id = messages_service.append(
            conn,
            scope_id=scope,
            session_id="ses_ctx",
            platform="avibe",
            author="user",
            message_type="user",
            text="重启 secret_masked_term",
        )["id"]
        _insert_msg(
            conn,
            scope,
            "ses_ctx",
            "agent",
            "重启 secret_masked_term interim",
            "2026-11-01T10:01:05.000000Z",
            msg_type="interim",
            msg_id="ctx_hidden_interim",
        )
    await transcript.consume_input("ses_ctx", hid_user_id, UserMessage((message_text("重启 secret_masked_term"),)))

    context_return.switch(engine, "ses_ctx", point_id, save_present=False)
    _drain_fts(engine)
    # Force even small 3+ char queries through the high-frequency FTS -> K-way path.
    monkeypatch.setattr(messages_service, "_SEARCH_FTS_SELECTIVE_LIMIT", 0)

    with engine.connect() as conn:
        for budget in (25_000, 0):
            monkeypatch.setattr(messages_service, "_SEARCH_KWAY_MAX_SCAN_ROWS", budget)
            for query in ("重启", "secret_masked_term", "visible"):
                expected = _authoritative_oracle(conn, query=query, limit=20)
                actual = messages_service.search_messages(conn, query=query, limit=20)
                assert actual == expected, query
        assert messages_service.search_messages(conn, query="secret_masked_term")["total"] == 0
        res_cn = messages_service.search_messages(conn, query="重启")
        assert [m["id"] for s in res_cn["sessions"] for m in s["matches"]] == [vis_id]


def test_fts_probe_database_error_falls_back_cleanly_and_ledger_errors_propagate(engine, caplog):
    """A corrupt FTS probe falls back cleanly without leaking query text; ledger errors still raise."""
    secret_query = "TOPSECRET_PROBE_TOKEN_99"
    with engine.begin() as conn:
        scope = _seed_scope(conn)
        _seed_session(conn, scope, "ses_ok", "OK")
        _seed_session(conn, scope, "ses_hidden", "Hidden")
        _insert_msg(conn, scope, "ses_ok", "user", secret_query, "2026-11-01T10:00:00Z", msg_id="m_ok")
        _insert_msg(conn, scope, "ses_hidden", "user", secret_query, "2026-11-01T10:01:00Z", msg_id="m_hid")
    _drain_fts(engine)

    def fail_fts_probe(conn, cursor, statement, parameters, context, executemany):
        if "message_search_fts MATCH ?" in statement:
            raise DatabaseError(statement, parameters, sqlite3.DatabaseError(f"fts broke for {secret_query}"))

    event.listen(engine, "before_cursor_execute", fail_fts_probe)
    try:
        with engine.connect() as conn:
            res = messages_service.search_messages(
                conn,
                query=secret_query,
                hidden_session_ids=(sid for sid in ("ses_hidden",)),
            )
    finally:
        event.remove(engine, "before_cursor_execute", fail_fts_probe)

    assert res["total"] == 1
    assert res["sessions"][0]["session_id"] == "ses_ok"
    assert "retrying authoritative LIKE search" in caplog.text
    assert secret_query not in caplog.text

    # Non-FTS DatabaseError on the authoritative ledger must NOT be swallowed.
    def fail_ledger_page(conn, cursor, statement, parameters, context, executemany):
        if "AS matching_id" in statement:
            raise DatabaseError(statement, parameters, sqlite3.DatabaseError("simulated ledger I/O failure"))

    event.listen(engine, "before_cursor_execute", fail_ledger_page)
    try:
        with engine.connect() as conn:
            with pytest.raises(DatabaseError):
                messages_service.search_messages(conn, query="重启")
    finally:
        event.remove(engine, "before_cursor_execute", fail_ledger_page)


def test_kway_early_termination_bounds_pages_scanned_on_deep_history(engine):
    """Newest-first K-way stops as soon as top-limit matches beat heap top, leaving old history untouched."""
    with engine.begin() as conn:
        scope = _seed_scope(conn)
        # 20 sessions with 150 older rows each (3,000 rows total, 80% assistant noise).
        for s_idx in range(20):
            sid = f"ses_hist_{s_idx:02d}"
            _seed_session(conn, scope, sid, f"Hist {s_idx}")
            for i in range(150):
                msg_type = "user" if i % 5 == 0 else "assistant"
                _insert_msg(
                    conn,
                    scope,
                    sid,
                    "user" if msg_type == "user" else "agent",
                    f"重启 old history {s_idx}-{i}",
                    f"2026-10-{1 + s_idx:02d}T{i // 60:02d}:{i % 60:02d}:00.000000Z",
                    msg_type=msg_type,
                    msg_id=f"old_{s_idx:02d}_{i:04d}",
                )
        # 3 fresh sessions with 12 recent matches newer than all 3,000 historical rows.
        for s_idx in range(3):
            sid = f"ses_fresh_{s_idx}"
            _seed_session(conn, scope, sid, f"Fresh {s_idx}")
            for i in range(4):
                _insert_msg(
                    conn,
                    scope,
                    sid,
                    "user",
                    f"重启 fresh match {s_idx}-{i}",
                    f"2026-12-01T10:0{s_idx}:0{i}.000000Z",
                    msg_id=f"fresh_{s_idx}_{i}",
                )

    page_queries = 0

    def count_pages(conn, cursor, statement, parameters, context, executemany):
        nonlocal page_queries
        if "AS matching_id" in statement:
            page_queries += 1

    event.listen(engine, "before_cursor_execute", count_pages)
    try:
        with engine.connect() as conn:
            actual = messages_service.search_messages(conn, query="重启", limit=10)
            expected = _authoritative_oracle(conn, query="重启", limit=10)
    finally:
        event.remove(engine, "before_cursor_execute", count_pages)

    assert actual == expected
    assert actual["total"] == 10
    # Only the 3 fresh sessions should be paged; the 20 older sessions must not be scanned.
    assert page_queries <= 4, f"Expected <= 4 K-way page queries, got {page_queries}"
