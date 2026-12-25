"""Tests for per-session Find (`GET /api/sessions/<session_id>/messages/find`)."""

from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import event

from storage import messages_service, project_access_service
from storage.db import create_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import agent_sessions, agents, messages, scopes
from storage.settings_service import upsert_scope
from vibe import ui_server
from vibe.authorization import AuthorizationContext


@pytest.fixture
def isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    yield tmp_path


def _seed_scope(conn, *, native_id: str, display_name: str = "Demo") -> str:
    now = messages_service._utc_now_iso()
    scope_id = upsert_scope(conn, platform="avibe", scope_type="project", native_id=native_id, now=now)
    conn.execute(scopes.update().where(scopes.c.id == scope_id).values(display_name=display_name))
    return scope_id


def _seed_session(conn, scope_id: str | None, session_id: str, title: str = "Chat") -> None:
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
            status="active",
            visibility="foreground",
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
    body: str,
    created_at: str,
    *,
    msg_id: str | None = None,
    message_type: str | None = None,
    source: str | None = None,
    content: dict | None = None,
    metadata: dict | None = None,
    delivered_at: str | None = None,
    author_name: str | None = None,
) -> str:
    mid = msg_id or f"msg_{uuid.uuid4().hex[:12]}"
    mtype = message_type or ("user" if author == "user" else "result")
    conn.execute(
        messages.insert().values(
            id=mid,
            scope_id=scope_id,
            session_id=session_id,
            platform="avibe",
            author=author,
            type=mtype,
            source=source or author,
            author_name=author_name,
            content_text=body,
            content_json=json.dumps(content or {}),
            metadata_json=json.dumps(metadata or {}),
            created_at=created_at,
            updated_at=created_at,
            delivered_at=delivered_at,
        )
    )
    return mid


def test_find_in_session_ordering_counts_filtering_and_light_normalization(isolated_state, monkeypatch):
    """Find returns chronological counts over rendered transcript rows, drops Markdown markup
    and hidden link URLs, strips result_footer, and respects include_harness."""
    def unexpected_parse(_text):
        raise AssertionError("transcript find must not parse Markdown per message")

    monkeypatch.setattr("core.reply_enhancer.markdown_display_labels", unexpected_parse)
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        scope_id = _seed_scope(conn, native_id="proj_find")
        _seed_session(conn, scope_id, "ses_main_1", "Main Chat")
        _seed_session(conn, scope_id, "ses_other", "Other Chat")

        # Chronological ordering uses coalesce(delivered_at, created_at), id.
        m1 = _insert_msg(
            conn,
            scope_id,
            "ses_main_1",
            "user",
            "Check **Release** notes and RELEASE checklist.",
            "2026-11-29T10:00:00Z",
            msg_id="m_1",
        )
        m2 = _insert_msg(
            conn,
            scope_id,
            "ses_main_1",
            "agent",
            (
                "## Release summary\n\n"
                "> See [release docs](https://hidden.example/secret_url) and `release`\n"
                "![diagram](https://cdn.example/a.png) ![proxy](/api/media/tok_secret)\n"
                "Enter $<OPENAI_SECRET_KEY>\n\n"
                "```python_fence_info\nrelease()\n```\n\n"
                "[ref]: https://hidden.example/ref_secret\n\n"
                "✅ ⏱️ 12s · 🪙 1.4k tok"
            ),
            "2026-11-29T10:01:00Z",
            msg_id="m_2",
            content={"result_footer": "✅ ⏱️ 12s · 🪙 1.4k tok"},
        )
        m_harness = _insert_msg(
            conn,
            scope_id,
            "ses_main_1",
            "harness",
            "Scheduled release check",
            "2026-11-29T10:02:00Z",
            msg_id="m_harness",
            message_type="harness",
            source="harness",
        )
        # Vault status rows render as harness rows (searchable when include_harness=True, hidden when False).
        m_vault = _insert_msg(
            conn,
            scope_id,
            "ses_main_1",
            "harness",
            "Vault release approved",
            "2026-11-29T10:02:30Z",
            msg_id="m_vault",
            message_type="vault",
            source="harness",
        )
        # Non-rendered / hidden types must never be returned.
        _insert_msg(
            conn, scope_id, "ses_main_1", "agent", "Hidden assistant release",
            "2026-11-29T10:03:00Z", msg_id="m_hidden_asst", message_type="assistant",
        )
        _insert_msg(
            conn, scope_id, "ses_main_1", "agent", "Hidden agent_initiated release",
            "2026-11-29T10:03:30Z", msg_id="m_hidden_init", message_type="agent_initiated",
        )
        _insert_msg(
            conn, scope_id, "ses_main_1", "harness", "Hidden health card release",
            "2026-11-29T10:04:00Z", msg_id="m_hidden_health", message_type="notify",
            metadata={"mobile_request": {"id": "mreq_1", "operation": "health.connect"}},
        )
        # Different session must never leak into ses_main_1.
        _insert_msg(
            conn, scope_id, "ses_other", "user", "Cross-session release",
            "2026-11-29T10:05:00Z", msg_id="m_other",
        )

    with engine.connect() as conn:
        # Empty / whitespace query returns empty result without scanning.
        assert messages_service.find_in_session(conn, session_id="ses_main_1", query="   ") == {
            "matches": [],
            "total": 0,
        }

        # Capture the exact SQL and bind parameters executed by find_in_session.
        captured_sql: list[tuple[str, object]] = []

        def _capture_sql(_conn, _cursor, statement, parameters, _context, _executemany):
            if "FROM messages" in statement and "EXPLAIN" not in statement:
                captured_sql.append((statement, parameters))

        event.listen(engine, "before_cursor_execute", _capture_sql)
        try:
            res = messages_service.find_in_session(conn, session_id="ses_main_1", query="release")
        finally:
            event.remove(engine, "before_cursor_execute", _capture_sql)

        # Case-insensitive counts across rendered transcript rows in chronological order.
        assert res == {
            "matches": [
                {"message_id": m1, "count": 2},
                {"message_id": m2, "count": 4},
                {"message_id": m_harness, "count": 1},
                {"message_id": m_vault, "count": 1},
            ],
            "total": 8,
        }

        # include_harness=False omits harness and vault rows.
        res_no_harness = messages_service.find_in_session(
            conn, session_id="ses_main_1", query="release", include_harness=False
        )
        assert res_no_harness == {
            "matches": [
                {"message_id": m1, "count": 2},
                {"message_id": m2, "count": 4},
            ],
            "total": 6,
        }

        # Markdown markup, hidden URLs, proxy media URLs, secret markers, fence info, and footer are excluded.
        assert messages_service.find_in_session(conn, session_id="ses_main_1", query="release notes") == {
            "matches": [{"message_id": m1, "count": 1}],
            "total": 1,
        }
        assert messages_service.find_in_session(conn, session_id="ses_main_1", query="diagram") == {
            "matches": [{"message_id": m2, "count": 1}],
            "total": 1,
        }
        for hidden in ("secret_url", "ref_secret", "tok_secret", "OPENAI_SECRET_KEY", "python_fence_info", "1.4k tok", "**"):
            assert messages_service.find_in_session(conn, session_id="ses_main_1", query=hidden) == {
                "matches": [],
                "total": 0,
            }

        # Query plan on the ACTUAL captured statement uses the session transcript index.
        assert captured_sql, "expected find_in_session to execute SELECT FROM messages"
        stmt_sql, stmt_params = captured_sql[0]
        raw_cur = conn.connection.driver_connection.execute(f"EXPLAIN QUERY PLAN {stmt_sql}", stmt_params)
        plan_text = " ".join(str(row) for row in raw_cur.fetchall())
        assert "ix_messages_session_transcript_id" in plan_text


def test_a_retry_press_input_is_never_a_find_or_search_hit(isolated_state):
    """The input a Retry press admits draws no row (its notice's button says Retried), so neither
    in-chat Find nor global search lands on it; other Harness rows still match."""
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        scope_id = _seed_scope(conn, native_id="proj_retry_find")
        _seed_session(conn, scope_id, "ses_retry")
        watch = _insert_msg(
            conn, scope_id, "ses_retry", "harness", "Watch retried the deploy", "2026-12-23T10:00:00Z",
            message_type="harness", source="harness", author_name="watch",
        )
        unnamed = _insert_msg(
            conn, scope_id, "ses_retry", "harness", "Callback: retried once", "2026-12-23T10:00:30Z",
            message_type="harness", source="harness",
        )
        _insert_msg(
            conn, scope_id, "ses_retry", "harness", "Retried", "2026-12-23T10:01:00Z",
            message_type="harness", source="harness", author_name="retry",
        )

    with engine.connect() as conn:
        assert messages_service.find_in_session(conn, session_id="ses_retry", query="retried") == {
            "matches": [{"message_id": watch, "count": 1}, {"message_id": unnamed, "count": 1}],
            "total": 2,
        }
        found = messages_service.search_messages(conn, query="retried")
        assert sorted(m["id"] for s in found["sessions"] for m in s["matches"]) == sorted([watch, unnamed])
        assert found["total"] == 2


def test_the_line_a_session_goes_on_with_is_never_a_find_or_search_hit(isolated_state):
    """The chat shows a sentence of its own there, not the stored text for the Agent. The answer beside
    it matches, and so does whatever a person of that name wrote."""
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        scope_id = _seed_scope(conn, native_id="proj_goes_on_find")
        _seed_session(conn, scope_id, "ses_goes_on")
        _insert_msg(
            conn, scope_id, "ses_goes_on", "harness", "Go on with whatever is still open", "2026-12-25T10:00:00Z",
            message_type="harness", source="harness", author_name="failure_continuation",
        )
        answer = _insert_msg(
            conn, scope_id, "ses_goes_on", "agent", "Two reviews are still open", "2026-12-25T10:01:00Z",
            message_type="result", source="agent",
        )
        person = _insert_msg(
            conn, scope_id, "ses_goes_on", "user", "Is the shop still open?", "2026-12-25T10:02:00Z",
            message_type="user", source="user", author_name="failure_continuation",
        )

    with engine.connect() as conn:
        assert messages_service.find_in_session(conn, session_id="ses_goes_on", query="still open") == {
            "matches": [{"message_id": answer, "count": 1}, {"message_id": person, "count": 1}],
            "total": 2,
        }
        found = messages_service.search_messages(conn, query="still open")
        assert sorted(m["id"] for s in found["sessions"] for m in s["matches"]) == sorted([answer, person])
        assert found["total"] == 2


def test_find_mentions_are_caller_scoped_and_http_auth_matches_messages(isolated_state, monkeypatch):
    """Mention resolution uses caller AuthorizationContext (never leaking restricted session
    titles), and GET /api/sessions/<id>/messages/find enforces the same RBAC/Bot rules as /messages."""
    from config.v2_config import (
        AgentsConfig,
        PlatformsConfig,
        RemoteAccessConfig,
        RuntimeConfig,
        SlackConfig,
        UiConfig,
        V2Config,
    )
    from tests.ui_server_test_helpers import remote_session_cookie
    from vibe import remote_access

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
        _seed_session(conn, scope_secret, "sessecret001", "Classified Roadmap")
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
        _insert_msg(
            conn,
            scope_open,
            "sesopen00001",
            "agent",
            "Check #<sessecret001> with @<agent:vibey> for details.",
            "2026-11-29T10:00:00Z",
            msg_id="m_mentions",
        )
        # Persisted formerly-open reference on an agent row with NO other resolvable target:
        # after grant revocation, the stale sidecar title MUST NOT leak to a restricted viewer.
        _insert_msg(
            conn,
            scope_open,
            "sesopen00001",
            "agent",
            "Only #<sessecret001> here.",
            "2026-11-29T10:00:10Z",
            msg_id="m_stale_agent_ref",
            content={
                "references": [
                    {
                        "kind": "session",
                        "session_id": "sessecret001",
                        "title": "Classified Roadmap",
                        "openable": True,
                    }
                ]
            },
        )
        # Persisted user-row references for a revoked session and an unauthorized Bot:
        # neither stale title nor stale Bot display_name may substitute for a restricted viewer.
        _insert_msg(
            conn,
            scope_open,
            "sesopen00001",
            "user",
            "Ask @<bot:main> about #<sessecret001>.",
            "2026-11-29T10:00:20Z",
            msg_id="m_stale_user_ref",
            content={
                "references": [
                    {"kind": "bot", "handle": "main", "display_name": "SecretBotAlias"},
                    {"kind": "session", "session_id": "sessecret001", "title": "Classified Roadmap"},
                ]
            },
        )
        _insert_msg(conn, scope_secret, "sessecret001", "user", "top_secret_hit", "2026-11-29T10:00:00Z", msg_id="m_sec")
        _insert_msg(conn, None, "sesunscoped1", "user", "unscoped_needle", "2026-11-29T10:00:00Z", msg_id="m_unscoped")
        _insert_msg(conn, None, "ses_main", "user", "unscoped_needle", "2026-11-29T10:00:00Z", msg_id="m_bot")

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
        # Owner resolves both the session title (across all 3 rows) and agent name.
        assert messages_service.find_in_session(
            conn, session_id="sesopen00001", query="Classified Roadmap", authorization_context=None
        ) == {
            "matches": [
                {"message_id": "m_mentions", "count": 1},
                {"message_id": "m_stale_agent_ref", "count": 1},
                {"message_id": "m_stale_user_ref", "count": 1},
            ],
            "total": 3,
        }
        assert messages_service.find_in_session(
            conn, session_id="sesopen00001", query="@vibey", authorization_context=None
        ) == {"matches": [{"message_id": "m_mentions", "count": 1}], "total": 1}

        # Restricted viewer MUST NOT see the restricted session's title or stale Bot display name
        # leaked through persisted references (including when no other target resolves on the row).
        assert messages_service.find_in_session(
            conn, session_id="sesopen00001", query="Classified Roadmap", authorization_context=restricted_viewer
        ) == {"matches": [], "total": 0}
        assert messages_service.find_in_session(
            conn, session_id="sesopen00001", query="SecretBotAlias", authorization_context=restricted_viewer
        ) == {"matches": [], "total": 0}

    # Real HTTP auth/RBAC middleware checks.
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

    # Accessible unscoped session -> 200.
    ok_resp = client.get(
        "/api/sessions/sesunscoped1/messages/find?q=unscoped_needle",
        base_url=remote_origin,
        environ_base=remote_peer,
    )
    assert ok_resp.status_code == 200
    assert ok_resp.get_json() == {"matches": [{"message_id": "m_unscoped", "count": 1}], "total": 1}

    # Unknown session -> 404.
    missing_resp = client.get(
        "/api/sessions/ses_missing/messages/find?q=unscoped_needle",
        base_url=remote_origin,
        environ_base=remote_peer,
    )
    assert missing_resp.status_code == 404

    # Bot session -> 404 for non-owner member (matches /messages boundary).
    bot_resp = client.get(
        "/api/sessions/ses_main/messages/find?q=unscoped_needle",
        base_url=remote_origin,
        environ_base=remote_peer,
    )
    assert bot_resp.status_code == 404

    # Restricted project session -> 404 for non-bound viewer (while open project -> 200).
    viewer_cookie = remote_session_cookie(
        config,
        "viewer@example.com",
        "user-viewer-1",
        role="viewer",
        access_source="organization_group",
        organization_id="org_1",
        organization_member_id="mem_v1",
        organization_role="member",
        group_ids=[],
    )
    client.set_cookie(remote_access.SESSION_COOKIE_NAME, viewer_cookie, domain="alex.avibe.bot")
    secret_resp = client.get(
        "/api/sessions/sessecret001/messages/find?q=top_secret_hit",
        base_url=remote_origin,
        environ_base=remote_peer,
    )
    assert secret_resp.status_code == 404
    open_resp = client.get(
        "/api/sessions/sesopen00001/messages/find?q=Classified%20Roadmap",
        base_url=remote_origin,
        environ_base=remote_peer,
    )
    assert open_resp.status_code == 200
    assert open_resp.get_json() == {"matches": [], "total": 0}
