"""Tests for per-session Find (``GET /api/sessions/<id>/messages/find`` and
``messages_service.find_in_session``) — avibe-bot/avibe#4238.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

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


def test_find_counts_occurrences_in_chronological_transcript_order(isolated_state):
    """Matches are returned oldest-first by ``coalesce(delivered_at, created_at), id``
    with exact non-overlapping case-insensitive occurrence counts per message."""
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        scope_id = _seed_scope(conn)
        _seed_session(conn, scope_id, "ses_find")
        _seed_session(conn, scope_id, "ses_other")

        # Older message: 2 occurrences (mixed case)
        _insert_msg(
            conn, scope_id, "ses_find", "user",
            "Release checklist before RELEASE cut",
            "2026-11-29T10:00:00Z", msg_id="m1",
        )
        # Queued message authored earlier (10:00:30) but delivered later (10:03:00) → sorts after m2!
        _insert_msg(
            conn, scope_id, "ses_find", "user",
            "Follow-up release note",
            "2026-11-29T10:00:30Z", delivered_at="2026-11-29T10:03:00Z", msg_id="m3",
        )
        # Middle reply: 1 occurrence + non-overlapping "aaa" test separately
        _insert_msg(
            conn, scope_id, "ses_find", "agent",
            "Checked release build",
            "2026-11-29T10:01:00Z", msg_id="m2",
        )
        # Non-matching message
        _insert_msg(
            conn, scope_id, "ses_find", "agent",
            "Nothing here",
            "2026-11-29T10:02:00Z", msg_id="m_none",
        )
        # Another session's match must never leak in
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


def test_find_excludes_hidden_rows_and_unrendered_text(isolated_state):
    """Hidden activity/tool rows, result_footer hover tails, hidden Markdown URLs,
    health-request notify cards, and Bot hidden harness rows do not count."""
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        scope_id = _seed_scope(conn)
        _seed_session(conn, scope_id, "ses_vis")

        # Visible user message → counts (1)
        _insert_msg(
            conn, scope_id, "ses_vis", "user",
            "Check secretword in visible prose",
            "2026-11-29T10:00:00Z", msg_id="m_user",
        )
        # Hidden process/tool rows (assistant / agent_initiated in messages, tool_call in agent_events) → excluded
        _insert_msg(
            conn, scope_id, "ses_vis", "agent",
            "secretword inside assistant narration",
            "2026-11-29T10:01:00Z", msg_type="assistant", msg_id="m_assistant",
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
                created_at="2026-11-29T10:01:30Z",
                updated_at="2026-11-29T10:01:30Z",
            )
        )
        _insert_msg(
            conn, scope_id, "ses_vis", "harness",
            "secretword inside agent_initiated",
            "2026-11-29T10:01:45Z", msg_type="agent_initiated", msg_id="m_init",
        )
        # Hidden Markdown link destination & image URL → excluded; inline code & bare URL kept
        _insert_msg(
            conn, scope_id, "ses_vis", "agent",
            "See [docs](https://example.com/secretword) and ![img](/api/media/secretword)",
            "2026-11-29T10:02:00Z", msg_id="m_md_hidden",
        )
        _insert_msg(
            conn, scope_id, "ses_vis", "agent",
            "Inline code `secretword` and bare https://example.com/secretword",
            "2026-11-29T10:02:30Z", msg_id="m_md_visible",
        )
        # Structured result_footer stripped so footer-only text does not match
        _insert_msg(
            conn, scope_id, "ses_vis", "agent",
            "Done.\n\n✅ ⏱️ 12s · 🪙 1.4k tok",
            "2026-11-29T10:03:00Z",
            content={"result_footer": "✅ ⏱️ 12s · 🪙 1.4k tok"},
            msg_id="m_footer",
        )
        # Structured health request notify card (does not render content_text) → excluded
        _insert_msg(
            conn, scope_id, "ses_vis", "harness",
            "secretword raw health text",
            "2026-11-29T10:03:30Z",
            msg_type="notify",
            metadata={"mobile_request": {"id": "req_1", "kind": "health"}},
            msg_id="m_health",
        )
        # Harness row: included by default, excluded when include_harness=False
        _insert_msg(
            conn, scope_id, "ses_vis", "harness",
            "secretword harness prompt",
            "2026-11-29T10:04:00Z",
            msg_type="harness",
            source="harness",
            msg_id="m_harness",
        )

    with engine.connect() as conn:
        default_res = messages_service.find_in_session(conn, session_id="ses_vis", query="secretword")
        hide_harness_res = messages_service.find_in_session(
            conn, session_id="ses_vis", query="secretword", include_harness=False
        )
        footer_res = messages_service.find_in_session(conn, session_id="ses_vis", query="1.4k tok")

    assert default_res == {
        "matches": [
            {"message_id": "m_user", "count": 1},
            {"message_id": "m_md_visible", "count": 2},
            {"message_id": "m_harness", "count": 1},
        ],
        "total": 4,
    }
    assert hide_harness_res == {
        "matches": [
            {"message_id": "m_user", "count": 1},
            {"message_id": "m_md_visible", "count": 2},
        ],
        "total": 3,
    }
    assert footer_res == {"matches": [], "total": 0}


def test_find_handles_cjk_unicode_case_wildcards_and_empty_query(isolated_state):
    """CJK, non-ASCII case folding, SQL LIKE wildcards, and empty queries behave accurately."""
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        scope_id = _seed_scope(conn)
        _seed_session(conn, scope_id, "ses_u")
        _insert_msg(conn, scope_id, "ses_u", "user", "发布前核对：切正式发布包", "2026-11-29T10:00:00Z", msg_id="m_zh")
        _insert_msg(conn, scope_id, "ses_u", "agent", "Café and CAFÉ", "2026-11-29T10:01:00Z", msg_id="m_accent")
        _insert_msg(conn, scope_id, "ses_u", "user", "100% done_now", "2026-11-29T10:02:00Z", msg_id="m_wild")
        _insert_msg(conn, scope_id, "ses_u", "agent", "1000 doneXnow", "2026-11-29T10:03:00Z", msg_id="m_plain")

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
        assert messages_service.find_in_session(conn, session_id="ses_u", query="100%") == {
            "matches": [{"message_id": "m_wild", "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_u", query="done_now") == {
            "matches": [{"message_id": "m_wild", "count": 1}],
            "total": 1,
        }


def test_find_endpoint_enforces_session_auth_and_works_on_archived_sessions(isolated_state, monkeypatch):
    """HTTP route mirrors ``GET /api/sessions/<id>/messages`` auth (404 on unknown or
    unauthorized session) and allows reading archived/background sessions."""
    from core.services import sessions as workbench_sessions_service

    engine = create_sqlite_engine()
    with engine.begin() as conn:
        scope_a = _seed_scope(conn, native_id="proj_a", display_name="Project A")
        scope_b = _seed_scope(conn, native_id="proj_b", display_name="Project B")
        _seed_session(conn, scope_a, "ses_a", "Allowed", status="archived")
        _seed_session(conn, scope_b, "ses_b", "Forbidden")
        _insert_msg(conn, scope_a, "ses_a", "user", "needle once, needle twice", "2026-11-29T10:00:00Z", msg_id="ma1")
        _insert_msg(conn, scope_a, "ses_a", "harness", "needle harness", "2026-11-29T10:01:00Z", msg_type="harness", source="harness", msg_id="ma2")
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

    # Local owner can search archived session ses_a and gets 404 for missing session
    owner_res = client.get("/api/sessions/ses_a/messages/find?q=needle", base_url="http://localhost")
    assert owner_res.status_code == 200
    assert owner_res.get_json() == {
        "matches": [
            {"message_id": "ma1", "count": 2},
            {"message_id": "ma2", "count": 1},
        ],
        "total": 3,
    }

    owner_no_harness = client.get(
        "/api/sessions/ses_a/messages/find?q=needle&include_harness=0",
        base_url="http://localhost",
    )
    assert owner_no_harness.status_code == 200
    assert owner_no_harness.get_json() == {
        "matches": [{"message_id": "ma1", "count": 2}],
        "total": 2,
    }

    missing = client.get("/api/sessions/ses_missing/messages/find?q=needle", base_url="http://localhost")
    assert missing.status_code == 404

    # AuthorizationContext forwarded into get_session: non-manager without project grant gets 404.
    seen_contexts: list[AuthorizationContext | None] = []
    real_get_session = workbench_sessions_service.get_session

    def spy_get_session(conn, session_id, *, authorization_context=None, **kwargs):
        seen_contexts.append(authorization_context)
        return real_get_session(conn, session_id, authorization_context=authorization_context, **kwargs)

    monkeypatch.setattr(workbench_sessions_service, "get_session", spy_get_session)
    restricted = AuthorizationContext(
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
    with ui_server.app.test_request_context("/api/sessions/ses_a/messages/find?q=needle"):
        ui_server.g.authorization_context = restricted
        allowed_resp = ui_server.sessions_messages_find("ses_a")
    allowed_status = allowed_resp[1] if isinstance(allowed_resp, tuple) else allowed_resp.status_code
    assert allowed_status == 200

    with ui_server.app.test_request_context("/api/sessions/ses_b/messages/find?q=needle"):
        ui_server.g.authorization_context = restricted
        denied_resp = ui_server.sessions_messages_find("ses_b")
    denied_status = denied_resp[1] if isinstance(denied_resp, tuple) else denied_resp.status_code
    assert denied_status == 404
    assert seen_contexts == [restricted, restricted]


def test_find_query_plan_bounds_scan_to_single_session_index(isolated_state):
    """Query plan must reach ``messages`` via a session-scoped index, never a full table scan."""
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        scope_id = _seed_scope(conn)
        _seed_session(conn, scope_id, "ses_plan")
        _insert_msg(conn, scope_id, "ses_plan", "user", "hello plan", "2026-11-29T10:00:00Z", msg_id="mp1")

    with engine.connect() as conn:
        placeholders = ", ".join(f"'{t}'" for t in messages_service.TRANSCRIPT_TYPES)
        plan_rows = conn.exec_driver_sql(
            f"EXPLAIN QUERY PLAN SELECT id FROM messages "
            f"WHERE session_id = 'ses_plan' AND type IN ({placeholders}) "
            f"AND content_text IS NOT NULL AND lower(content_text) LIKE '%plan%' ESCAPE '\\' "
            f"ORDER BY coalesce(delivered_at, created_at) ASC, id ASC"
        ).fetchall()
    plan_text = " ".join(str(r) for r in plan_rows)
    assert "SEARCH messages USING INDEX ix_messages_session" in plan_text
    assert "SCAN messages" not in plan_text
