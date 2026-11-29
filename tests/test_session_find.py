"""Tests for per-session Find (``GET /api/sessions/<id>/messages/find`` and
``messages_service.find_in_session``) — avibe-bot/avibe#4238.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest
from sqlalchemy import event

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from storage import messages_service, project_access_service
from storage.db import create_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import agent_events, agent_sessions, agents, messages, scopes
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


def test_find_handles_unhashable_health_card_gfm_cjk_citations_and_warm_cache(isolated_state, monkeypatch):
    """Valid-id malformed health cards never raise TypeError; tokenizer-level GFM/CJK/footnotes/
    file-links, unit-validated citation spans without source corruption, and scan-resistant
    projection caching (including heading-only rows and scans above capacity) all behave accurately."""
    engine = create_sqlite_engine()
    identical_links_text = (
        "First [cited.example](https://cited.example/1) and second [cited.example](https://cited.example/1)"
    )
    first_start = len("First ".encode("utf-16-le")) // 2
    first_end = first_start + len("[cited.example](https://cited.example/1)".encode("utf-16-le")) // 2
    valid_digest = hashlib.sha256(identical_links_text.encode("utf-16-le")).hexdigest()

    emph_cite_text = "*[EmphSource](https://cited.example/2)* tail"
    emph_start = len("*".encode("utf-16-le")) // 2
    emph_end = emph_start + len("[EmphSource](https://cited.example/2)".encode("utf-16-le")) // 2
    emph_digest = hashlib.sha256(emph_cite_text.encode("utf-16-le")).hexdigest()

    stale_text = "Ordinary [stale.example](https://stale.example/1) link"
    mixed_text = "Mixed [mixed.example](https://mixed.example/1) link"
    mixed_start = len("Mixed ".encode("utf-16-le")) // 2
    mixed_end = mixed_start + len("[mixed.example](https://mixed.example/1)".encode("utf-16-le")) // 2
    mixed_digest = hashlib.sha256(mixed_text.encode("utf-16-le")).hexdigest()

    with engine.begin() as conn:
        scope_id = _seed_scope(conn)
        _seed_session(conn, scope_id, "ses_gfm")

        # Valid mreq_ id but unhashable list/dict operation & state -> must not raise TypeError
        _insert_msg(
            conn, scope_id, "ses_gfm", "harness",
            "unhashable_health_fallback visible pill",
            "2026-11-29T10:00:00Z",
            msg_type="notify",
            metadata={
                "mobile_request": {
                    "id": "mreq_" + "deadbeef" * 4,
                    "operation": ["health.connect"],
                    "state": {"bad": True},
                    "requires_user": True,
                    "created_at": "2026-11-29T10:00:00Z",
                    "expires_at": "2026-11-29T10:15:00Z",
                    "metrics": ["steps"],
                }
            },
            msg_id="m_unhashable_health",
        )
        # CJK emphasis, invalid whitespace CJK stars, task list (real vs code vs escaped),
        # single-tilde strike vs escaped tilde, case-insensitive first-def-wins footnotes,
        # file:/// link, and heading + email (must still cache!)
        _insert_msg(
            conn, scope_id, "ses_gfm", "agent",
            (
                "## Results for user@example.com\n\n"
                "中文**「強調」**结束 and 中文**「重要」**B and A**“quoted”**B and invalid ** 「空格」 ** end\n\n"
                "<div>**html_bold** [html_docs](/html_url) &amp;</div>\n\n"
                "> ```\n"
                "> [^quoted_code_fn]: literal_quoted_code_def\n"
                "> ```\n\n"
                "- # [x] Heading task\n"
                "- [x] Ready task\n"
                "- `[x]` code task\n"
                "- \\[x] escaped task\n"
                "- [ ] Open task\n\n"
                "Drop ~single_strike~ and keep \\~esc_tilde\\~, open [OpenReport](file:///tmp/hidden_path.md), "
                "keep [spoofed_cite](avibe-citation:example), and verify Claim[^FN1].\n\n"
                "> [^fn1]: visible footnote body [^fn2]\n"
                "[^fn2]: chained second footnote\n"
                "[^FN1]: ignored duplicate body\n\n"
                "[^unused_fn]: unused lead\n\n"
                "    unused_blank_continuation_hidden"
            ),
            "2026-11-29T10:01:00Z",
            msg_id="m_dialect",
        )
        # Bound AND legacy citations inside referenced footnote bodies must also be skipped
        fn_cite_text = (
            "Check note[^c1].\n\n"
            "[^c1]: See [FnBoundSource](https://cited.example/fn1)"
        )
        fn_start = len("Check note[^c1].\n\n[^c1]: See ".encode("utf-16-le")) // 2
        fn_end = fn_start + len("[FnBoundSource](https://cited.example/fn1)".encode("utf-16-le")) // 2
        fn_digest = hashlib.sha256(fn_cite_text.encode("utf-16-le")).hexdigest()
        _insert_msg(
            conn, scope_id, "ses_gfm", "agent",
            fn_cite_text,
            "2026-11-29T10:03:50Z",
            content={
                "citations": [
                    {
                        "index": 1,
                        "url": "https://cited.example/fn1",
                        "label": "FnBoundSource",
                        "spans": [[fn_start, fn_end]],
                        "body_sha256": fn_digest,
                    }
                ]
            },
            msg_id="m_fn_bound_cite",
        )
        _insert_msg(
            conn, scope_id, "ses_gfm", "agent",
            "Check legacy note[^c2].\n\n[^c2]: See [FnLegacySource](https://cited.example/fn2)",
            "2026-11-29T10:03:55Z",
            content={
                "citations": [
                    {
                        "index": 1,
                        "url": "https://cited.example/fn2",
                        "label": "FnLegacySource",
                    }
                ]
            },
            msg_id="m_fn_legacy_cite",
        )
        # Explicit spans: null claims invalid provenance -> rejected as a unit (not legacy fallback!)
        _insert_msg(
            conn, scope_id, "ses_gfm", "agent",
            "NullSpans [nullspans.example](https://nullspans.example/1)",
            "2026-11-29T10:03:45Z",
            content={
                "citations": [
                    {
                        "index": 1,
                        "url": "https://nullspans.example/1",
                        "label": "nullspans.example",
                        "spans": None,
                    }
                ]
            },
            msg_id="m_null_spans_cite",
        )
        # Unclosed fenced code block must NOT have `~hello~` rewritten to `~~hello~~`
        _insert_msg(
            conn, scope_id, "ses_gfm", "agent",
            "```sh\necho ~hello_fence~\n",
            "2026-11-29T10:01:30Z",
            msg_id="m_unclosed_fence",
        )
        # Bound citation on ONLY the first of two identical links -> second stays searchable
        _insert_msg(
            conn, scope_id, "ses_gfm", "agent",
            identical_links_text,
            "2026-11-29T10:02:00Z",
            content={
                "citations": [
                    {
                        "index": 1,
                        "url": "https://cited.example/1",
                        "label": "cited.example",
                        "spans": [[first_start, first_end]],
                        "body_sha256": valid_digest,
                    }
                ]
            },
            msg_id="m_bound_cite",
        )
        # Cited link wrapped in emphasis `*[EmphSource](url)* tail` -> must NOT emit stray `**`
        _insert_msg(
            conn, scope_id, "ses_gfm", "agent",
            emph_cite_text,
            "2026-11-29T10:02:30Z",
            content={
                "citations": [
                    {
                        "index": 1,
                        "url": "https://cited.example/2",
                        "label": "EmphSource",
                        "spans": [[emph_start, emph_end]],
                        "body_sha256": emph_digest,
                    }
                ]
            },
            msg_id="m_emph_cite",
        )
        # Stale digest -> must NOT suppress ordinary link text
        _insert_msg(
            conn, scope_id, "ses_gfm", "agent",
            stale_text,
            "2026-11-29T10:03:00Z",
            content={
                "citations": [
                    {
                        "index": 1,
                        "url": "https://stale.example/1",
                        "label": "stale.example",
                        "spans": [[9, 48]],
                        "body_sha256": "0" * 64,
                    }
                ]
            },
            msg_id="m_stale_cite",
        )
        # Mixed bound + legacy sidecar -> rejected as a unit (link remains searchable)
        _insert_msg(
            conn, scope_id, "ses_gfm", "agent",
            mixed_text,
            "2026-11-29T10:03:30Z",
            content={
                "citations": [
                    {
                        "index": 1,
                        "url": "https://mixed.example/1",
                        "label": "mixed.example",
                        "spans": [[mixed_start, mixed_end]],
                        "body_sha256": mixed_digest,
                    },
                    {
                        "index": 2,
                        "url": "https://mixed.example/1",
                        "label": "mixed.example",
                    },
                ]
            },
            msg_id="m_mixed_cite",
        )
        # Contextual final sigma (ΟΣ -> ος)
        _insert_msg(
            conn, scope_id, "ses_gfm", "agent",
            "ΚΟΣΜΟΣ",
            "2026-11-29T10:04:00Z",
            msg_id="m_sigma",
        )

    messages_service._FIND_PROJECTION_CACHE.clear()
    parse_calls = 0
    real_parse = messages_service._FIND_MARKDOWN.parse

    def spy_parse(*args, **kwargs):
        nonlocal parse_calls
        parse_calls += 1
        return real_parse(*args, **kwargs)

    monkeypatch.setattr(messages_service._FIND_MARKDOWN, "parse", spy_parse)

    with engine.connect() as conn:
        assert messages_service.find_in_session(conn, session_id="ses_gfm", query="unhashable_health_fallback") == {
            "matches": [{"message_id": "m_unhashable_health", "count": 1}],
            "total": 1,
        }
        assert parse_calls > 0
        warm_before = parse_calls

        # Warm repeated queries (including heading `## Results` and `user@example.com` row) incur 0 parses!
        assert messages_service.find_in_session(conn, session_id="ses_gfm", query="中文「強調」结束") == {
            "matches": [{"message_id": "m_dialect", "count": 1}],
            "total": 1,
        }
        # Mixed CJK/Latin flanking `中文**「重要」**B` projects without stars; all-Latin `A**“quoted”**B` stays verbatim
        assert messages_service.find_in_session(conn, session_id="ses_gfm", query="中文「重要」B") == {
            "matches": [{"message_id": "m_dialect", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_gfm", query="A**“quoted”**B") == {
            "matches": [{"message_id": "m_dialect", "count": 1}],
            "total": 1,
        }
        # Raw HTML block is preserved verbatim as inert text (NO Markdown reparsing inside it!)
        assert messages_service.find_in_session(conn, session_id="ses_gfm", query="<div>**html_bold** [html_docs](/html_url) &amp;</div>") == {
            "matches": [{"message_id": "m_dialect", "count": 1}],
            "total": 1,
        }
        # Blockquoted fenced code containing `[^quoted_code_fn]: ...` stays visible; unused blank continuation stays hidden
        assert messages_service.find_in_session(conn, session_id="ses_gfm", query="literal_quoted_code_def") == {
            "matches": [{"message_id": "m_dialect", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_gfm", query="unused_blank_continuation_hidden") == {
            "matches": [],
            "total": 0,
        }
        # Bound and legacy citations inside referenced footnote bodies are skipped
        assert messages_service.find_in_session(conn, session_id="ses_gfm", query="FnBoundSource") == {
            "matches": [],
            "total": 0,
        }
        assert messages_service.find_in_session(conn, session_id="ses_gfm", query="FnLegacySource") == {
            "matches": [],
            "total": 0,
        }
        # Invalid whitespace-padded `** 「空格」 **`, all-Latin `A**“quoted”**B`, and raw HTML `**html_bold**` keep literal `**` (6 hits);
        # `*[EmphSource](url)*` has NO `**`
        assert messages_service.find_in_session(conn, session_id="ses_gfm", query="**") == {
            "matches": [{"message_id": "m_dialect", "count": 6}],
            "total": 6,
        }
        # Real `- [x] Ready task` strips `[x]`, while `- # [x] Heading`, `` `[x]` ``, and `\[x]` stay searchable (3 hits)
        assert messages_service.find_in_session(conn, session_id="ses_gfm", query="[x]") == {
            "matches": [{"message_id": "m_dialect", "count": 3}],
            "total": 3,
        }
        assert messages_service.find_in_session(conn, session_id="ses_gfm", query="Ready task") == {
            "matches": [{"message_id": "m_dialect", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_gfm", query="Drop single_strike and keep ~esc_tilde~") == {
            "matches": [{"message_id": "m_dialect", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_gfm", query="echo ~hello_fence~") == {
            "matches": [{"message_id": "m_unclosed_fence", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_gfm", query="OpenReport") == {
            "matches": [{"message_id": "m_dialect", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_gfm", query="spoofed_cite") == {
            "matches": [{"message_id": "m_dialect", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_gfm", query="hidden_path.md") == {
            "matches": [],
            "total": 0,
        }
        # Case-insensitive first-def-wins blockquote footnote + recursive note-to-note reference (`2`)
        assert messages_service.find_in_session(conn, session_id="ses_gfm", query="Claim1.") == {
            "matches": [{"message_id": "m_dialect", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_gfm", query="Claim.") == {
            "matches": [],
            "total": 0,
        }
        assert messages_service.find_in_session(conn, session_id="ses_gfm", query="visible footnote body 2") == {
            "matches": [{"message_id": "m_dialect", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_gfm", query="chained second footnote") == {
            "matches": [{"message_id": "m_dialect", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_gfm", query="ignored duplicate body") == {
            "matches": [],
            "total": 0,
        }
        # Citations: bound single-link, emphasized cited link, stale digest, mixed sidecar, and spans: null
        assert messages_service.find_in_session(conn, session_id="ses_gfm", query="cited.example") == {
            "matches": [{"message_id": "m_bound_cite", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_gfm", query="EmphSource") == {
            "matches": [],
            "total": 0,
        }
        assert messages_service.find_in_session(conn, session_id="ses_gfm", query="stale.example") == {
            "matches": [{"message_id": "m_stale_cite", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_gfm", query="mixed.example") == {
            "matches": [{"message_id": "m_mixed_cite", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_gfm", query="nullspans.example") == {
            "matches": [{"message_id": "m_null_spans_cite", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_gfm", query="ος") == {
            "matches": [{"message_id": "m_sigma", "count": 1}],
            "total": 1,
        }
        assert parse_calls == warm_before

    # Scan-resistant cache check: (a) 3 static rows through a 2-slot cache retain hits, and
    # (b) warming session B (d,e,f) after warming session A (a,b,c) in a 3-slot cache ages out A!
    tiny_cache = messages_service._ScanResistantProjectionCache(max_entries=2, max_bytes=1024 * 1024)
    monkeypatch.setattr(messages_service, "_FIND_PROJECTION_CACHE", tiny_cache)
    with engine.begin() as conn:
        scope_id = _seed_scope(conn, native_id="proj_scan")
        _seed_session(conn, scope_id, "ses_scan_a")
        _seed_session(conn, scope_id, "ses_scan_b")
        for idx in range(3):
            _insert_msg(conn, scope_id, "ses_scan_a", "agent", f"## Row A{idx} scan_hit", f"2026-11-29T11:00:0{idx}Z", msg_id=f"msa_{idx}")
            _insert_msg(conn, scope_id, "ses_scan_b", "agent", f"## Row B{idx} scan_hit", f"2026-11-29T11:01:0{idx}Z", msg_id=f"msb_{idx}")

    parse_calls = 0
    with engine.connect() as conn:
        assert messages_service.find_in_session(conn, session_id="ses_scan_a", query="scan_hit")["total"] == 3
        first_pass = parse_calls
        assert first_pass == 3
        assert messages_service.find_in_session(conn, session_id="ses_scan_a", query="scan_hit")["total"] == 3
        assert parse_calls - first_pass < 3

    three_slot = messages_service._ScanResistantProjectionCache(max_entries=3, max_bytes=1024 * 1024)
    monkeypatch.setattr(messages_service, "_FIND_PROJECTION_CACHE", three_slot)
    parse_calls = 0
    with engine.connect() as conn:
        # Warm session A twice
        messages_service.find_in_session(conn, session_id="ses_scan_a", query="scan_hit")
        messages_service.find_in_session(conn, session_id="ses_scan_a", query="scan_hit")
        # Scan session B three times: pass 3 MUST hit all 3 rows of B (0 parses!)
        messages_service.find_in_session(conn, session_id="ses_scan_b", query="scan_hit")
        messages_service.find_in_session(conn, session_id="ses_scan_b", query="scan_hit")
        before_third_b = parse_calls
        assert messages_service.find_in_session(conn, session_id="ses_scan_b", query="scan_hit")["total"] == 3
        assert parse_calls == before_third_b


def test_find_parser_level_footnotes_preserve_literal_containers_refs_and_linear_work(isolated_state, monkeypatch):
    """Parser-level GFM footnote handling preserves apparent definitions inside literal containers
    (list-nested fenced code, multiline `<pre>` HTML blocks), resolves enclosing document reference
    definitions inside footnote bodies, and scans blank-line runs in strictly linear time."""
    from markdown_it.rules_block.state_block import StateBlock

    engine = create_sqlite_engine()
    with engine.begin() as conn:
        scope_id = _seed_scope(conn, native_id="proj_fn_parser")
        _seed_session(conn, scope_id, "ses_fn_parser")
        # 1. List item whose fenced code block contains ONLY `[^doc]: shown-in-code`
        _insert_msg(
            conn,
            scope_id,
            "ses_fn_parser",
            "agent",
            "- ```md\n  [^doc]: shown-in-code\n  ```",
            "2026-11-29T10:00:00Z",
            msg_id="m_list_fence",
        )
        # 2. Multiline `<pre>` HTML block containing `[^doc]: shown-in-pre`
        _insert_msg(
            conn,
            scope_id,
            "ses_fn_parser",
            "agent",
            "<pre>\n[^doc]: shown-in-pre\n</pre>",
            "2026-11-29T10:01:00Z",
            msg_id="m_pre_html",
        )
        # 3. Footnote body referencing an enclosing document link reference definition `[url]: /hidden`
        _insert_msg(
            conn,
            scope_id,
            "ses_fn_parser",
            "agent",
            "See[^x].\n\n[^x]: uses [docs][url].\n\n[url]: /hidden",
            "2026-11-29T10:02:00Z",
            msg_id="m_ref_in_fn",
        )
        # 4. Non-paragraph child blocks (heading, hr, HTML block) in both unused and used
        # footnote definitions must NOT lazily absorb an unindented line on the next line.
        _insert_msg(
            conn,
            scope_id,
            "ses_fn_parser",
            "agent",
            "[^unused_h]: # UnusedHead\nVisible after unused heading\n\n[^unused_hr]: ---\nVisible after unused hr",
            "2026-11-29T10:03:00Z",
            msg_id="m_unused_nonpara",
        )
        _insert_msg(
            conn,
            scope_id,
            "ses_fn_parser",
            "agent",
            "Ref[^used_h] and[^used_html].\n\n[^used_h]: # UsedHead\nVisible after used heading\n\n[^used_html]: <div>InsideHtml</div>\nVisible after used html",
            "2026-11-29T10:04:00Z",
            msg_id="m_used_nonpara",
        )
        # 5. Deeply nested footnote definitions followed by a normal paragraph in the SAME row,
        # plus an unrelated sibling row: must honor maxNesting without RecursionError and keep
        # both the trailing paragraph in this row and sibling rows searchable.
        deep_nested = (
            "[^0]: "
            + " ".join(f"[^{i}]:" for i in range(1, 40))
            + " deep_leaf\n\nVisible after deep footnotes."
        )
        _insert_msg(
            conn,
            scope_id,
            "ses_fn_parser",
            "agent",
            deep_nested,
            "2026-11-29T10:05:00Z",
            msg_id="m_deep_nested_fn",
        )
        _insert_msg(
            conn,
            scope_id,
            "ses_fn_parser",
            "agent",
            "Unrelated sibling row stays searchable",
            "2026-11-29T10:06:00Z",
            msg_id="m_unrelated_sibling",
        )

    with engine.connect() as conn:
        assert messages_service.find_in_session(conn, session_id="ses_fn_parser", query="[^doc]: shown-in-code") == {
            "matches": [{"message_id": "m_list_fence", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_fn_parser", query="[^doc]: shown-in-pre") == {
            "matches": [{"message_id": "m_pre_html", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_fn_parser", query="uses docs.") == {
            "matches": [{"message_id": "m_ref_in_fn", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_fn_parser", query="[docs][url]") == {
            "matches": [],
            "total": 0,
        }
        assert messages_service.find_in_session(conn, session_id="ses_fn_parser", query="/hidden") == {
            "matches": [],
            "total": 0,
        }
        assert messages_service.find_in_session(conn, session_id="ses_fn_parser", query="Visible after unused heading") == {
            "matches": [{"message_id": "m_unused_nonpara", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_fn_parser", query="UnusedHead") == {
            "matches": [],
            "total": 0,
        }
        assert messages_service.find_in_session(conn, session_id="ses_fn_parser", query="Visible after unused hr") == {
            "matches": [{"message_id": "m_unused_nonpara", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_fn_parser", query="Visible after used heading") == {
            "matches": [{"message_id": "m_used_nonpara", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_fn_parser", query="UsedHead") == {
            "matches": [{"message_id": "m_used_nonpara", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_fn_parser", query="Visible after used html") == {
            "matches": [{"message_id": "m_used_nonpara", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_fn_parser", query="<div>InsideHtml</div>") == {
            "matches": [{"message_id": "m_used_nonpara", "count": 1}],
            "total": 1,
        }

        # Enforce a small maxNesting budget and confirm Find completes cleanly and still finds sibling rows.
        small_md = messages_service._build_find_markdown()
        small_md.options.maxNesting = 4
        monkeypatch.setattr(messages_service, "_FIND_MARKDOWN", small_md)
        monkeypatch.setattr(
            messages_service,
            "_FIND_PROJECTION_CACHE",
            messages_service._ScanResistantProjectionCache(max_entries=64, max_bytes=1024 * 1024),
        )
        assert messages_service.find_in_session(conn, session_id="ses_fn_parser", query="Visible after deep footnotes.") == {
            "matches": [{"message_id": "m_deep_nested_fn", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_fn_parser", query="Unrelated sibling row") == {
            "matches": [{"message_id": "m_unrelated_sibling", "count": 1}],
            "total": 1,
        }

    # 6. Assert linear (not quadratic) line inspection across 8 / 16 / 32 / 64 blank lines
    # preceding an indented footnote continuation.
    orig_skip = StateBlock.skipEmptyLines
    counts: dict[int, int] = {}
    for blanks in (8, 16, 32, 64):
        scanned = 0

        def _counted_skip(self: StateBlock, from_pos: int) -> int:
            nonlocal scanned
            res = orig_skip(self, from_pos)
            scanned += (res - from_pos) + 1
            return res

        monkeypatch.setattr(StateBlock, "skipEmptyLines", _counted_skip)
        doc = "See[^a].\n\n[^a]: first" + ("\n" * (blanks + 1)) + "    second\n\nAfter"
        blocks = messages_service._markdown_visible_blocks(doc)
        assert blocks == ["See1.", "After", "first", "second"]
        counts[blanks] = scanned

    assert counts[16] - counts[8] == 8
    assert counts[32] - counts[16] == 16
    assert counts[64] - counts[32] == 32


def test_find_live_mention_enrichment_is_caller_scoped_and_bot_is_denied_over_http(isolated_state, monkeypatch):
    """Live mention enrichment respects caller AuthorizationContext, ordinary link labels in agent
    replies preserve escaped `<…>` markers, user marker-destination links keep visible labels, and
    a real authenticated remote non-owner member HTTP client gets 200 on unscoped vs 404 on Bot."""
    from config.v2_config import (
        AgentsConfig,
        PlatformsConfig,
        RemoteAccessConfig,
        RuntimeConfig,
        SlackConfig,
        UiConfig,
        V2Config,
    )
    from vibe import remote_access
    from tests.ui_server_test_helpers import remote_session_cookie

    remote_origin = "https://alex.avibe.bot"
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
    with engine.begin() as conn:
        scope_open = _seed_scope(conn, native_id="proj_open", display_name="Open")
        scope_secret = _seed_scope(conn, native_id="proj_secret", display_name="Secret")
        _seed_session(conn, scope_open, "sesopen00001", "Open Chat")
        _seed_session(conn, scope_secret, "sessecret001", "Secret Target")
        _seed_session(conn, None, "sesunscoped1", "Unscoped Plain")
        _seed_session(conn, None, "ses_main", "Main Bot")
        now = messages_service._utc_now_iso()
        conn.execute(
            agents.insert().values(
                id="agt_vibey",
                name="vibey",
                normalized_name="vibey",
                description="Vibey",
                backend="vibey",
                enabled=1,
                source="builtin",
                metadata_json="{}",
                created_at=now,
                updated_at=now,
            )
        )
        project_access_service.apply_project_access_intent(
            conn,
            {
                "project_id": "proj_secret",
                "revision": 1,
                "mode": "restricted",
                "organization_id": "org_1",
                "bindings": [
                    {
                        "principal_kind": "email",
                        "principal_value": "only-owner@example.com",
                        "access_role": "editor",
                    }
                ],
            },
        )
        # Agent reply: bare #sessecret001, mixed-case @<agent:Vibey>, marker-dest link,
        # image with marker destination (must keep alt `diagram_alt`), ordinary link with
        # `#<sesabc>`, and inline code `#<sescode>` inside link label (no backslash added!).
        _insert_msg(
            conn, scope_open, "sesopen00001", "agent",
            (
                "See #sessecret001, #< sessecret001 >, @<agent:Vibey>, [jump](#<sessecret001>), "
                "![diagram_alt](#<sessecret001>), "
                "[see #<sesabc>](https://example.com), and [code `#<sescode>`](https://example.com)"
            ),
            "2026-11-29T10:00:00Z",
            msg_id="m_live_mention",
        )
        # User message with a references sidecar and a marker-destination link: user rows do NOT
        # rewrite marker-destination links, so `KeepLabel` stays visible and searchable.
        _insert_msg(
            conn, scope_open, "sesopen00001", "user",
            "[KeepLabel](#<sesopen00001>) and @<agent:vibey>",
            "2026-11-29T10:01:00Z",
            content={"references": [{"kind": "session", "session_id": "sesopen00001", "title": "Open Chat"}]},
            msg_id="m_user_marker_link",
        )
        _insert_msg(conn, None, "sesunscoped1", "user", "unscoped_needle", "2026-11-29T10:00:00Z", msg_id="mu1")
        _insert_msg(conn, None, "ses_main", "user", "unscoped_needle", "2026-11-29T10:00:00Z", msg_id="mbot_only")

    restricted_viewer = AuthorizationContext(
        subject="remote:viewer_1",
        email="viewer@example.com",
        instance_role="viewer",
        instance_access_source="organization_group",
        instance_kind="organization",
        organization_id="org_1",
        organization_member_id="mem_v1",
        organization_role="member",
        is_remote=True,
    )

    with engine.connect() as conn:
        # Owner resolves sessecret001 & normalized @<agent:Vibey> to chips; ordinary link label keeps #<sesabc>
        assert messages_service.find_in_session(
            conn, session_id="sesopen00001", query="sessecret001", authorization_context=None
        ) == {"matches": [], "total": 0}
        assert messages_service.find_in_session(
            conn, session_id="sesopen00001", query="vibey", authorization_context=None
        ) == {"matches": [], "total": 0}
        assert messages_service.find_in_session(
            conn, session_id="sesopen00001", query="see #<sesabc>", authorization_context=None
        ) == {"matches": [{"message_id": "m_live_mention", "count": 1}], "total": 1}
        assert messages_service.find_in_session(
            conn, session_id="sesopen00001", query="code #<sescode>", authorization_context=None
        ) == {"matches": [{"message_id": "m_live_mention", "count": 1}], "total": 1}
        assert messages_service.find_in_session(
            conn, session_id="sesopen00001", query="diagram_alt", authorization_context=None
        ) == {"matches": [{"message_id": "m_live_mention", "count": 1}], "total": 1}
        assert messages_service.find_in_session(
            conn, session_id="sesopen00001", query="avibe-mention", authorization_context=None
        ) == {"matches": [], "total": 0}
        assert messages_service.find_in_session(
            conn, session_id="sesopen00001", query="KeepLabel", authorization_context=None
        ) == {"matches": [{"message_id": "m_user_marker_link", "count": 1}], "total": 1}

        # Restricted viewer cannot resolve sessecret001 -> bare #sessecret001 and #< sessecret001 >
        # both stay visible plain text!
        viewer_res = messages_service.find_in_session(
            conn, session_id="sesopen00001", query="sessecret001", authorization_context=restricted_viewer
        )
        assert viewer_res == {"matches": [{"message_id": "m_live_mention", "count": 2}], "total": 2}
        assert messages_service.find_in_session(
            conn, session_id="sesopen00001", query="#< sessecret001 >", authorization_context=restricted_viewer
        ) == {"matches": [{"message_id": "m_live_mention", "count": 1}], "total": 1}

    # Real authenticated HTTP middleware test for non-owner instance manager (`member` role):
    # ordinary unscoped session returns 200 while Bot session `ses_main` returns 404.
    client = ui_server.app.test_client()
    member_cookie = remote_session_cookie(
        config,
        "mgr@example.com",
        "user-member-mgr",
        role="member",
        access_source="organization_group",
        organization_id="org_1",
        organization_member_id="member-mgr",
        organization_role="member",
        group_ids=[],
    )
    client.set_cookie(remote_access.SESSION_COOKIE_NAME, member_cookie, domain="alex.avibe.bot")

    plain_http = client.get(
        "/api/sessions/sesunscoped1/messages/find?q=unscoped_needle",
        base_url=remote_origin,
        environ_base=remote_peer,
    )
    assert plain_http.status_code == 200
    assert plain_http.get_json() == {"matches": [{"message_id": "mu1", "count": 1}], "total": 1}

    bot_http = client.get(
        "/api/sessions/ses_main/messages/find?q=unscoped_needle",
        base_url=remote_origin,
        environ_base=remote_peer,
    )
    assert bot_http.status_code == 404
