"""Tests for per-session Find (``GET /api/sessions/<id>/messages/find`` and
``messages_service.find_in_session``) — avibe-bot/avibe#4238.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from sqlalchemy import event

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from storage import messages_service, project_access_service
from storage.db import create_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import agent_events, agent_sessions, messages, scopes
from storage.settings_service import upsert_scope
from vibe import ui_server
from vibe.authorization import AuthorizationContext


@pytest.fixture()
def isolated_state(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    yield tmp_path


def _seed_scope(conn, native_id: str = "proj_test", display_name: str = "Test Project") -> str:
    now = messages_service._utc_now_iso()
    scope_id = upsert_scope(conn, platform="avibe", scope_type="project", native_id=native_id, now=now)
    conn.execute(scopes.update().where(scopes.c.id == scope_id).values(display_name=display_name))
    return scope_id


def _seed_session(
    conn,
    scope_id: str | None,
    session_id: str,
    title: str | None = None,
    *,
    status: str = "active",
    visibility: str = "foreground",
) -> None:
    now = messages_service._utc_now_iso()
    conn.execute(
        agent_sessions.insert().values(
            id=session_id,
            scope_id=scope_id,
            agent_backend="claude",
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


def _insert_msg(
    conn,
    scope_id: str | None,
    session_id: str,
    author: str,
    text: str | None,
    created_at: str,
    *,
    msg_type: str | None = None,
    source: str | None = None,
    msg_id: str,
    delivered_at: str | None = None,
    content: dict | None = None,
    metadata: dict | None = None,
) -> None:
    resolved_type = msg_type or ("user" if author == "user" else "result")
    conn.execute(
        messages.insert().values(
            id=msg_id,
            scope_id=scope_id,
            session_id=session_id,
            platform="avibe",
            author=author,
            type=resolved_type,
            source=source,
            content_text=text,
            content_json=json.dumps(content or {}),
            metadata_json=json.dumps(metadata or {}),
            created_at=created_at,
            updated_at=created_at,
            delivered_at=delivered_at,
            read_at=None,
        )
    )


def _valid_mobile_request() -> dict:
    return {
        "id": "mreq_" + "a1b2c3d4" * 4,
        "operation": "health.connect",
        "state": "queued",
        "created_at": "2026-11-29T10:00:00Z",
        "expires_at": "2026-11-29T10:15:00Z",
        "requires_user": True,
        "metrics": ["steps"],
        "error": None,
    }


def test_find_counts_occurrences_in_chronological_transcript_order(isolated_state):
    """Matches are returned oldest-first by ``coalesce(delivered_at, created_at), id``
    with exact non-overlapping case-insensitive occurrence counts per message."""
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        scope_id = _seed_scope(conn)
        _seed_session(conn, scope_id, "ses_find")
        _seed_session(conn, scope_id, "ses_other")

        _insert_msg(
            conn, scope_id, "ses_find", "user",
            "Release checklist before RELEASE cut",
            "2026-11-29T10:00:00Z", msg_id="m1",
        )
        # Queued message authored earlier (10:00:30) but delivered later (10:03:00) → sorts after m2.
        _insert_msg(
            conn, scope_id, "ses_find", "user",
            "Follow-up release note",
            "2026-11-29T10:00:30Z", delivered_at="2026-11-29T10:03:00Z", msg_id="m3",
        )
        _insert_msg(
            conn, scope_id, "ses_find", "agent",
            "Checked release build",
            "2026-11-29T10:01:00Z", msg_id="m2",
        )
        _insert_msg(
            conn, scope_id, "ses_find", "agent",
            "Nothing here",
            "2026-11-29T10:02:00Z", msg_id="m_none",
        )
        _insert_msg(
            conn, scope_id, "ses_other", "user",
            "release in another session",
            "2026-11-29T10:00:00Z", msg_id="m_other",
        )

    with engine.connect() as conn:
        res = messages_service.find_in_session(conn, session_id="ses_find", query="release")

    assert res == {
        "matches": [
            {"message_id": "m1", "count": 2},
            {"message_id": "m2", "count": 1},
            {"message_id": "m3", "count": 1},
        ],
        "total": 4,
    }


def test_find_matches_rendered_markdown_and_excludes_hidden_syntax_and_rows(isolated_state):
    """Rendered Markdown projection matches visible phrases across inline formatting,
    excludes invisible Markdown syntax/destinations/reference defs/proxy images/widget cards,
    keeps visible non-proxy image labels & code blocks, and mirrors chatRowKind."""
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        scope_id = _seed_scope(conn)
        _seed_session(conn, scope_id, "ses_vis")

        # Phrase spanning inline Markdown formatting & link labels
        _insert_msg(
            conn, scope_id, "ses_vis", "agent",
            "go **now** and See [docs](/hidden-secret) now",
            "2026-11-29T10:00:00Z", msg_id="m_bold_link",
        )
        # Reference link definition & nested parens in link destination
        _insert_msg(
            conn, scope_id, "ses_vis", "agent",
            "Read [guide][ref1] and [`code_label`](https://example.com/(secretword)/x)\n\n[ref1]: https://secretword.example/path",
            "2026-11-29T10:00:30Z", msg_id="m_ref_link",
        )
        # Non-proxy images render `🖼 alt` or `🖼 url`; proxy images render bitmap only
        _insert_msg(
            conn, scope_id, "ses_vis", "agent",
            "Diagram ![arch diagram](https://cdn.example/a.png), bare ![](https://cdn.example/pic_name.png), proxy ![proxy_alt](/api/media/proxy_tok)",
            "2026-11-29T10:01:00Z", msg_id="m_images",
        )
        # Fenced code block preserves literal `**` inside code, does NOT match fence info string `ts`
        _insert_msg(
            conn, scope_id, "ses_vis", "agent",
            "```typescript_fence_info\nconst x = '**literal_stars**';\n```",
            "2026-11-29T10:01:30Z", msg_id="m_fence",
        )
        # Hidden process/tool rows (assistant / agent_initiated in messages, tool_call in agent_events)
        _insert_msg(
            conn, scope_id, "ses_vis", "agent",
            "secretword inside assistant narration",
            "2026-11-29T10:02:00Z", msg_type="assistant", msg_id="m_assistant",
        )
        conn.execute(
            agent_events.insert().values(
                id="evt_tool_1",
                scope_id=scope_id,
                session_id="ses_vis",
                platform="avibe",
                event_type="tool_call",
                content_text="secretword inside tool_call output",
                content_json="{}",
                metadata_json="{}",
                created_at="2026-11-29T10:02:15Z",
                updated_at="2026-11-29T10:02:15Z",
            )
        )
        _insert_msg(
            conn, scope_id, "ses_vis", "harness",
            "secretword inside agent_initiated",
            "2026-11-29T10:02:30Z", msg_type="agent_initiated", msg_id="m_init",
        )
        # Mentions, secret request cards, and citation badges
        _insert_msg(
            conn, scope_id, "ses_vis", "agent",
            "@<bot:main> check main, provide $<OPENAI_TOKEN> now, see [cited-domain.example](https://cited.example/1)",
            "2026-11-29T10:03:00Z",
            content={
                "references": [{"kind": "bot", "handle": "main", "display_name": "Main Bot"}],
                "citations": [{"index": 1, "url": "https://cited.example/1", "label": "cited-domain.example"}],
            },
            msg_id="m_widgets",
        )
        # computer_script_notify is rendered as Markdown (agentRenderWhenEvents), NOT raw pill text
        _insert_msg(
            conn, scope_id, "ses_vis", "agent",
            "Script **alert** [open](https://hidden-script-url.example/secretword)",
            "2026-11-29T10:03:30Z",
            msg_type="notify",
            metadata={"event": "computer_script_notify"},
            msg_id="m_script_notify",
        )
        # Valid health-request notify card → excluded; malformed mobile_request → visible fallback pill
        _insert_msg(
            conn, scope_id, "ses_vis", "harness",
            "healthcard_probe valid card",
            "2026-11-29T10:04:00Z",
            msg_type="notify",
            metadata={"mobile_request": _valid_mobile_request()},
            msg_id="m_health_valid",
        )
        _insert_msg(
            conn, scope_id, "ses_vis", "harness",
            "healthcard_probe malformed fallback",
            "2026-11-29T10:04:15Z",
            msg_type="notify",
            metadata={"mobile_request": {"id": "req_1", "kind": "health"}},
            msg_id="m_health_malformed",
        )
        # content_text is None / empty -> falls back to content_json.text only (never other JSON keys)
        _insert_msg(
            conn, scope_id, "ses_vis", "agent",
            None,
            "2026-11-29T10:04:30Z",
            content={"text": "fallback_probe visible body", "extra": "fallback_probe hidden"},
            msg_id="m_json_fallback",
        )
        _insert_msg(
            conn, scope_id, "ses_vis", "agent",
            "",
            "2026-11-29T10:04:45Z",
            content={"other_only": "fallback_probe ignored"},
            msg_id="m_json_other",
        )
        # Harness row with source="harness" excluded by include_harness=False,
        # while type="harness" with source=None draws as user (kept by include_harness=False).
        _insert_msg(
            conn, scope_id, "ses_vis", "harness",
            "harness_probe real harness",
            "2026-11-29T10:05:00Z",
            msg_type="harness",
            source="harness",
            msg_id="m_harness_real",
        )
        _insert_msg(
            conn, scope_id, "ses_vis", "user",
            "harness_probe user-drawn",
            "2026-11-29T10:05:15Z",
            msg_type="harness",
            source=None,
            msg_id="m_harness_null_source",
        )
        # Structured & legacy result footers vs authored near-misses (trailing newline & non-ASCII digits)
        _insert_msg(
            conn, scope_id, "ses_vis", "agent",
            "Done.\n\n✅ ⏱️ 12s · 🪙 1.4k tok",
            "2026-11-29T10:05:30Z",
            content={"result_footer": "✅ ⏱️ 12s · 🪙 1.4k tok"},
            msg_id="m_footer_struct",
        )
        _insert_msg(
            conn, scope_id, "ses_vis", "agent",
            "Kept near-miss.\n\n✅ ⏱️ 12s\n",
            "2026-11-29T10:05:45Z",
            msg_id="m_footer_trailing_nl",
        )
        _insert_msg(
            conn, scope_id, "ses_vis", "agent",
            "Kept arabic digits.\n\n✅ ⏱️ ٣s",
            "2026-11-29T10:06:00Z",
            msg_id="m_footer_nonascii_digit",
        )

    with engine.connect() as conn:
        # Bold & link phrases match rendered text; invisible syntax & destinations do not
        assert messages_service.find_in_session(conn, session_id="ses_vis", query="go now") == {
            "matches": [{"message_id": "m_bold_link", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_vis", query="docs now") == {
            "matches": [{"message_id": "m_bold_link", "count": 1}],
            "total": 1,
        }
        # Only the literal `**` inside fenced code matches (2 occurrences in `**literal_stars**`), NOT bold markers
        assert messages_service.find_in_session(conn, session_id="ses_vis", query="**") == {
            "matches": [{"message_id": "m_fence", "count": 2}],
            "total": 2,
        }
        assert messages_service.find_in_session(conn, session_id="ses_vis", query="typescript_fence_info") == {
            "matches": [],
            "total": 0,
        }
        assert messages_service.find_in_session(conn, session_id="ses_vis", query="secretword") == {
            "matches": [],
            "total": 0,
        }
        # Non-proxy image alt and URL are visible; proxy image alt/url are not
        assert messages_service.find_in_session(conn, session_id="ses_vis", query="arch diagram") == {
            "matches": [{"message_id": "m_images", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_vis", query="pic_name.png") == {
            "matches": [{"message_id": "m_images", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_vis", query="proxy_alt") == {
            "matches": [],
            "total": 0,
        }
        assert messages_service.find_in_session(conn, session_id="ses_vis", query="proxy_tok") == {
            "matches": [],
            "total": 0,
        }
        # Widgets: mention chip skipped (only prose "main" counts once), secret card & citation badge skipped
        assert messages_service.find_in_session(conn, session_id="ses_vis", query="main") == {
            "matches": [{"message_id": "m_widgets", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_vis", query="OPENAI_TOKEN") == {
            "matches": [],
            "total": 0,
        }
        assert messages_service.find_in_session(conn, session_id="ses_vis", query="cited-domain.example") == {
            "matches": [],
            "total": 0,
        }
        # computer_script_notify renders Markdown ("Script alert" matches; hidden URL excluded above)
        assert messages_service.find_in_session(conn, session_id="ses_vis", query="Script alert") == {
            "matches": [{"message_id": "m_script_notify", "count": 1}],
            "total": 1,
        }
        # Health card valid vs malformed fallback
        assert messages_service.find_in_session(conn, session_id="ses_vis", query="healthcard_probe") == {
            "matches": [{"message_id": "m_health_malformed", "count": 1}],
            "total": 1,
        }
        # content_json.text fallback only
        assert messages_service.find_in_session(conn, session_id="ses_vis", query="fallback_probe") == {
            "matches": [{"message_id": "m_json_fallback", "count": 1}],
            "total": 1,
        }
        # Harness Hide-details parity with chatRowKind
        assert messages_service.find_in_session(
            conn, session_id="ses_vis", query="harness_probe", include_harness=True
        ) == {
            "matches": [
                {"message_id": "m_harness_real", "count": 1},
                {"message_id": "m_harness_null_source", "count": 1},
            ],
            "total": 2,
        }
        assert messages_service.find_in_session(
            conn, session_id="ses_vis", query="harness_probe", include_harness=False
        ) == {
            "matches": [{"message_id": "m_harness_null_source", "count": 1}],
            "total": 1,
        }
        # Result footers: structured stripped; trailing-newline & non-ASCII-digit near-misses retained
        assert messages_service.find_in_session(conn, session_id="ses_vis", query="1.4k tok") == {
            "matches": [],
            "total": 0,
        }
        assert messages_service.find_in_session(conn, session_id="ses_vis", query="12s") == {
            "matches": [{"message_id": "m_footer_trailing_nl", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_vis", query="٣s") == {
            "matches": [{"message_id": "m_footer_nonascii_digit", "count": 1}],
            "total": 1,
        }


def test_find_handles_cjk_unicode_case_wildcards_long_queries_and_no_cap_truncation(isolated_state):
    """CJK, Unicode case folding (including Kelvin K -> k), LIKE wildcards, very long queries,
    and >2,000 matching rows all return complete, accurate totals."""
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        scope_id = _seed_scope(conn)
        _seed_session(conn, scope_id, "ses_u")
        _insert_msg(conn, scope_id, "ses_u", "user", "发布前核对：切正式发布包", "2026-11-29T10:00:00Z", msg_id="m_zh")
        _insert_msg(conn, scope_id, "ses_u", "agent", "Café and CAFÉ and 300K", "2026-11-29T10:01:00Z", msg_id="m_accent")
        _insert_msg(conn, scope_id, "ses_u", "user", "100% done_now", "2026-11-29T10:02:00Z", msg_id="m_wild")
        _insert_msg(conn, scope_id, "ses_u", "agent", "1000 doneXnow", "2026-11-29T10:03:00Z", msg_id="m_plain")

        # Over 2,000 matching rows with 2 occurrences each → must never silently truncate
        _seed_session(conn, scope_id, "ses_large")
        rows = [
            {
                "id": f"m_{i:05d}",
                "scope_id": scope_id,
                "session_id": "ses_large",
                "platform": "avibe",
                "author": "user",
                "type": "user",
                "source": "user",
                "content_text": "hit once, hit twice",
                "content_json": "{}",
                "metadata_json": "{}",
                "created_at": f"2026-11-29T10:{(i // 60) % 60:02d}:{i % 60:02d}.{i:05d}Z",
                "updated_at": "2026-11-29T10:00:00Z",
                "delivered_at": None,
                "read_at": None,
            }
            for i in range(2050)
        ]
        conn.execute(messages.insert(), rows)

    with engine.connect() as conn:
        assert messages_service.find_in_session(conn, session_id="ses_u", query="") == {"matches": [], "total": 0}
        assert messages_service.find_in_session(conn, session_id="ses_u", query="   ") == {"matches": [], "total": 0}
        assert messages_service.find_in_session(conn, session_id="ses_u", query="发布") == {
            "matches": [{"message_id": "m_zh", "count": 2}],
            "total": 2,
        }
        assert messages_service.find_in_session(conn, session_id="ses_u", query="café") == {
            "matches": [{"message_id": "m_accent", "count": 2}],
            "total": 2,
        }
        assert messages_service.find_in_session(conn, session_id="ses_u", query="300k") == {
            "matches": [{"message_id": "m_accent", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_u", query="100%") == {
            "matches": [{"message_id": "m_wild", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_u", query="done_now") == {
            "matches": [{"message_id": "m_wild", "count": 1}],
            "total": 1,
        }
        # Very long query (>50KB SQLite LIKE limit) does not fail
        assert messages_service.find_in_session(conn, session_id="ses_u", query="x" * 60_000) == {
            "matches": [],
            "total": 0,
        }
        large_res = messages_service.find_in_session(conn, session_id="ses_large", query="hit")
        assert len(large_res["matches"]) == 2050
        assert large_res["total"] == 4100
        assert large_res["matches"][0] == {"message_id": "m_00000", "count": 2}
        assert large_res["matches"][-1] == {"message_id": "m_02049", "count": 2}


def test_find_endpoint_enforces_session_auth_archived_background_and_bot_parity(isolated_state, monkeypatch):
    """HTTP route mirrors ``GET /api/sessions/<id>/messages`` auth across archived,
    background, Bot (owner vs non-owner), and restricted-project sessions."""
    from core.services import sessions as workbench_sessions_service

    engine = create_sqlite_engine()
    with engine.begin() as conn:
        scope_a = _seed_scope(conn, native_id="proj_a", display_name="Project A")
        scope_b = _seed_scope(conn, native_id="proj_b", display_name="Project B")
        _seed_session(conn, scope_a, "ses_a", "Allowed Archived", status="archived")
        _seed_session(conn, scope_a, "ses_bg", "Background Run", visibility="background")
        _seed_session(conn, None, "ses_main", "Main Bot")
        _seed_session(conn, scope_b, "ses_b", "Forbidden")
        _insert_msg(conn, scope_a, "ses_a", "user", "needle once, needle twice", "2026-11-29T10:00:00Z", msg_id="ma1")
        _insert_msg(conn, scope_a, "ses_a", "harness", "needle harness", "2026-11-29T10:01:00Z", msg_type="harness", source="harness", msg_id="ma2")
        _insert_msg(conn, scope_a, "ses_bg", "user", "needle background", "2026-11-29T10:00:00Z", msg_id="mbg1")
        _insert_msg(conn, None, "ses_main", "user", "needle bot", "2026-11-29T10:00:00Z", msg_id="mbot1")
        _insert_msg(conn, scope_b, "ses_b", "user", "needle secret", "2026-11-29T10:00:00Z", msg_id="mb1")
        project_access_service.apply_project_access_intent(
            conn,
            {
                "project_id": "proj_b",
                "revision": 1,
                "mode": "restricted",
                "organization_id": "org_1",
                "bindings": [
                    {
                        "principal_kind": "email",
                        "principal_value": "other@example.com",
                        "access_role": "editor",
                    }
                ],
            },
        )

    client = ui_server.app.test_client()

    # Local owner can search archived, background, and Bot sessions (exact parity with /messages)
    for sid, expected_total in (("ses_a", 3), ("ses_bg", 1), ("ses_main", 1)):
        msg_status = client.get(f"/api/sessions/{sid}/messages", base_url="http://localhost").status_code
        find_res = client.get(f"/api/sessions/{sid}/messages/find?q=needle", base_url="http://localhost")
        assert find_res.status_code == msg_status == 200
        assert find_res.get_json()["total"] == expected_total

    owner_no_harness = client.get(
        "/api/sessions/ses_a/messages/find?q=needle&include_harness=0",
        base_url="http://localhost",
    )
    assert owner_no_harness.status_code == 200
    assert owner_no_harness.get_json() == {
        "matches": [{"message_id": "ma1", "count": 2}],
        "total": 2,
    }

    assert client.get("/api/sessions/ses_missing/messages/find?q=needle", base_url="http://localhost").status_code == 404

    # Remote viewer context: allowed on open project ses_a, denied (404) on restricted ses_b & unscoped Bot ses_main
    seen_contexts: list[AuthorizationContext | None] = []
    real_get_session = workbench_sessions_service.get_session

    def spy_get_session(conn, session_id, *, authorization_context=None, **kwargs):
        seen_contexts.append(authorization_context)
        return real_get_session(conn, session_id, authorization_context=authorization_context, **kwargs)

    monkeypatch.setattr(workbench_sessions_service, "get_session", spy_get_session)
    restricted_viewer = AuthorizationContext(
        subject="remote:member_1",
        email="member@example.com",
        instance_role="viewer",
        instance_access_source="organization_group",
        instance_kind="organization",
        organization_id="org_1",
        organization_member_id="mem_1",
        organization_role="member",
        is_remote=True,
    )
    for sid, expected_status in (("ses_a", 200), ("ses_bg", 200), ("ses_b", 404), ("ses_main", 404)):
        with ui_server.app.test_request_context(f"/api/sessions/{sid}/messages/find?q=needle"):
            ui_server.g.authorization_context = restricted_viewer
            resp = ui_server.sessions_messages_find(sid)
        status = resp[1] if isinstance(resp, tuple) else resp.status_code
        assert status == expected_status
    assert seen_contexts == [restricted_viewer] * 4


def test_find_query_plan_bounds_actual_sql_to_single_session_index(isolated_state):
    """Capture the exact SQL executed by ``find_in_session`` and assert ``EXPLAIN QUERY PLAN``
    uses a session-scoped index on both ASCII and cased Unicode queries."""
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        scope_id = _seed_scope(conn)
        _seed_session(conn, scope_id, "ses_plan")
        _insert_msg(conn, scope_id, "ses_plan", "user", "hello Café plan", "2026-11-29T10:00:00Z", msg_id="mp1")

    captured: list[tuple[str, object]] = []

    def _capture(_conn, _cursor, statement, parameters, _context, _executemany):
        if "FROM messages" in statement:
            captured.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", _capture)
    try:
        with engine.connect() as conn:
            assert messages_service.find_in_session(conn, session_id="ses_plan", query="plan")["total"] == 1
            assert messages_service.find_in_session(conn, session_id="ses_plan", query="café")["total"] == 1
    finally:
        event.remove(engine, "before_cursor_execute", _capture)

    assert len(captured) == 2
    with engine.connect() as conn:
        for sql, params in captured:
            plan_rows = conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
            plan_text = " ".join(str(r) for r in plan_rows)
            assert "SEARCH messages USING INDEX ix_messages_session" in plan_text
            assert "SCAN messages" not in plan_text
