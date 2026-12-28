"""Topic `#` search and mention resolution share the reader's topic list."""
from __future__ import annotations

from sqlalchemy import update

from core.mention_resolution import (
    extract_mention_candidates,
    render_mentions_as_text,
    resolve_mentions_in_conn,
)
from storage import (
    messages_service,
    project_access_service as access,
    projects_service,
    topic_list_setting,
    workbench_sessions_service as sessions,
)
from storage.agent_session_rows import (
    WORKSPACE_NOTICE_SESSION_ID,
    resolve_workspace_notice_session,
    visible_bot_session_agent_id,
)
from storage.db import get_cached_sqlite_engine
from storage.models import agent_sessions
from tests.test_member_management_parity import management_http  # noqa: F401
from tests.test_partner_topics import partner  # noqa: F401
from tests.test_topic_list import _answer, _chat, _create, _restrict
from vibe.authorization import AuthorizationContext, instance_owner_context


def _create_topic(conn, agent_id: str, title: str, project=None) -> str:
    return sessions.create_partner_topic(
        conn,
        agent_id=agent_id,
        title=title,
        project_id=project["id"] if project else None,
        opened_from=None,
    )


def test_topic_list_search_offers_active_topics_and_chats_in_list_order(partner, management_http, tmp_path):
    """Covers untitled topics, ended topics, duplicate titles, another partner's topics,
    search across all loaded/unloaded items, LIKE escaping, and current-chat exclusion."""
    research_bot, _ = partner
    owner = management_http("owner")
    db = get_cached_sqlite_engine()

    with db.begin() as conn:
        topic_list_setting.update_settings(conn, {"enabled": True})
        main_agent_id = visible_bot_session_agent_id(conn, "ses_main")
        assert main_agent_id is not None

        proj_a = _create(conn, tmp_path / "proj_a")
        proj_b = _create(conn, tmp_path / "proj_b")
        resolve_workspace_notice_session(conn, title="Workspace notices")

        # Main partner's topics + another partner's (`research`) topics + ordinary chat
        current = _create_topic(conn, main_agent_id, "Current room")
        pinned_other = _create_topic(conn, research_bot.agent.id, "Deploy", proj_a)
        dup_main = _create_topic(conn, main_agent_id, "Deploy", proj_b)
        untitled = _create_topic(conn, main_agent_id, "")
        ended = _create_topic(conn, research_bot.agent.id, "Deploy ended", proj_a)
        special = _create_topic(conn, research_bot.agent.id, "100% check_v2", proj_b)
        ordinary = _chat(conn, proj_a, title="Ordinary chat")

        # Set deterministic visible-message timestamps (`sorted_at`) and a misleading `last_active_at`
        # to prove ordering follows `topic_list` (`pinned`, `sorted_at`, `id`), never `last_active_at`.
        _answer(conn, ordinary, "old", delivered_at="2026-12-20T01:00:00Z")
        _answer(conn, untitled, "mid", delivered_at="2026-12-20T02:00:00Z")
        _answer(conn, dup_main, "newer", delivered_at="2026-12-20T03:00:00Z")
        _answer(conn, special, "newest", delivered_at="2026-12-20T04:00:00Z")
        _answer(conn, pinned_other, "oldest-but-pinned", delivered_at="2026-12-19T00:00:00Z")
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == pinned_other)
            .values(pinned=1, last_active_at="2026-01-01T00:00:00Z")
        )
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == ordinary)
            .values(last_active_at="2099-01-01T00:00:00Z")
        )
        sessions.set_partner_topic_archived(conn, ended, True, authorization_context=instance_owner_context())

    # Empty query: pinned first, then newest sorted_at; includes untitled & another partner's
    # topics & ordinary chats; excludes current chat, ended topic, bot permanent sessions, notices.
    res = owner("GET", f"/api/topic-list/search?exclude={current}&limit=12")
    assert res.status_code == 200
    rows = res.get_json()["rows"]
    ids = [row["id"] for row in rows]
    assert ids == [pinned_other, special, dup_main, untitled, ordinary]
    assert current not in ids
    assert ended not in ids
    assert "ses_main" not in ids
    assert "ses_research" not in ids
    assert WORKSPACE_NOTICE_SESSION_ID not in ids
    # Untitled topic keeps empty/blank title (never fabricated id).
    untitled_row = next(row for row in rows if row["id"] == untitled)
    assert not (untitled_row["title"] or "").strip()
    # Every row carries the face data TopicFace needs: partner handle on partner topics
    # (never internal "topic" backend), agent_backend on ordinary chats.
    by_id = {row["id"]: row for row in rows}
    assert by_id[pinned_other]["partner"] == "research"
    assert by_id[pinned_other]["agent_backend"] is None
    assert by_id[dup_main]["partner"] == "main"
    assert by_id[dup_main]["agent_backend"] is None
    assert by_id[untitled]["partner"] == "main"
    assert by_id[untitled]["agent_backend"] is None
    assert by_id[ordinary]["partner"] is None
    assert by_id[ordinary]["agent_backend"] == "codex"

    # Duplicate titles both appear as distinct entries in list order; ended topic never appears.
    dup_res = owner("GET", f"/api/topic-list/search?q=deploy&exclude={current}&limit=12")
    assert dup_res.status_code == 200
    assert [(r["id"], r["title"]) for r in dup_res.get_json()["rows"]] == [
        (pinned_other, "Deploy"),
        (dup_main, "Deploy"),
    ]

    # Single-character and LIKE-metacharacter search match across the whole list without wildcard widening.
    esc_res = owner("GET", "/api/topic-list/search?q=100%25%20check_")
    assert esc_res.status_code == 200
    assert [r["id"] for r in esc_res.get_json()["rows"]] == [special]

    # Limit bounds and validation.
    limited = owner("GET", f"/api/topic-list/search?exclude={current}&limit=2")
    assert [r["id"] for r in limited.get_json()["rows"]] == [pinned_other, special]
    assert owner("GET", "/api/topic-list/search?limit=-1").status_code == 400


def test_one_visibility_rule_for_offering_and_resolution(partner, management_http, tmp_path):
    """A reader is offered and gets resolved only what they can read in their own topic list."""
    research_bot, _ = partner
    owner = management_http("owner")
    member = management_http("member")
    viewer = management_http("viewer")
    db = get_cached_sqlite_engine()

    with db.begin() as conn:
        topic_list_setting.update_settings(conn, {"enabled": True})
        main_agent_id = visible_bot_session_agent_id(conn, "ses_main")
        assert main_agent_id is not None

        shared = _create(conn, tmp_path / "shared")
        private = _create(conn, tmp_path / "private")
        closed = _create(conn, tmp_path / "closed")
        _restrict(conn, private, ["someone-else"])

        root_topic = _create_topic(conn, main_agent_id, "Root secret")
        shared_topic = _create_topic(conn, research_bot.agent.id, "Shared research", shared)
        untitled_shared = _create_topic(conn, main_agent_id, "", shared)
        private_topic = _create_topic(conn, main_agent_id, "Restricted topic", private)
        closed_topic = _create_topic(conn, main_agent_id, "Closed project topic", closed)
        ended_shared = _create_topic(conn, research_bot.agent.id, "Ended shared", shared)
        old_session = _chat(conn, shared, title="Old ordinary session")
        chat_room = _chat(conn, shared, title="Discussion")

        sessions.set_partner_topic_archived(conn, ended_shared, True, authorization_context=instance_owner_context())
        projects_service.archive_project(conn, closed["id"])

        # User message referencing root secret topic, shared topic, untitled topic, ended topic, and old #<ses...>
        messages_service.append(
            conn,
            scope_id=shared["scope_id"],
            session_id=chat_room,
            platform="avibe",
            author="user",
            source="web",
            message_type="user",
            delivered_at="2026-12-20T01:00:00Z",
            text=(
                f"Check #<{root_topic}>, #<{shared_topic}>, #<{untitled_shared}>, "
                f"#<{ended_shared}>, #<{private_topic}>, and #<{old_session}>."
            ),
            content={
                "references": [
                    {"kind": "session", "session_id": root_topic, "title": "Root secret"},
                    {"kind": "session", "session_id": shared_topic, "title": "Shared research"},
                    {"kind": "session", "session_id": untitled_shared, "title": None},
                    {"kind": "session", "session_id": ended_shared, "title": "Ended shared"},
                    {"kind": "session", "session_id": private_topic, "title": "Restricted topic"},
                    {"kind": "session", "session_id": old_session, "title": "Old ordinary session"},
                ]
            },
        )
        # Agent reply with both bracketed and bare #top... and old #<ses...>
        messages_service.append(
            conn,
            scope_id=shared["scope_id"],
            session_id=chat_room,
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            delivered_at="2026-12-20T02:00:00Z",
            text=(
                f"Look at #{shared_topic}（`#{root_topic}`）, #<{ended_shared}>, "
                f"#<{private_topic}>, and #<{old_session}>."
            ),
        )

    # Search offering: Owner and Member see active topics in root + active projects (not ended, not closed project).
    expected_manager_ids = {root_topic, shared_topic, untitled_shared, private_topic, old_session, chat_room}
    assert {r["id"] for r in owner("GET", "/api/topic-list/search?limit=50").get_json()["rows"]} == expected_manager_ids
    assert {r["id"] for r in member("GET", "/api/topic-list/search?limit=50").get_json()["rows"]} == expected_manager_ids
    assert closed_topic not in {r["id"] for r in owner("GET", "/api/topic-list/search?limit=50").get_json()["rows"]}

    # Viewer sees ONLY active topics and sessions in the shared active project,
    # with partner handles on shared partner topics and backend only on ordinary chats.
    viewer_rows = viewer("GET", "/api/topic-list/search?limit=50").get_json()["rows"]
    assert {r["id"] for r in viewer_rows} == {shared_topic, untitled_shared, old_session, chat_room}
    viewer_by_id = {r["id"]: r for r in viewer_rows}
    assert viewer_by_id[shared_topic]["partner"] == "research"
    assert viewer_by_id[shared_topic]["agent_backend"] is None
    assert viewer_by_id[old_session]["partner"] is None
    assert viewer_by_id[old_session]["agent_backend"] == "codex"
    assert viewer("GET", "/api/topic-list/search?q=Root").get_json()["rows"] == []
    assert viewer("GET", "/api/topic-list/search?q=Restricted").get_json()["rows"] == []

    # Transcript resolution: Owner resolves all readable topics & old session; Viewer drops unauthorized topics completely.
    owner_msgs = owner("GET", f"/api/sessions/{chat_room}/messages").get_json()["messages"]
    viewer_msgs = viewer("GET", f"/api/sessions/{chat_room}/messages").get_json()["messages"]

    owner_user_refs = {r["session_id"]: r for r in owner_msgs[0]["content"]["references"]}
    assert set(owner_user_refs) == {root_topic, shared_topic, untitled_shared, ended_shared, private_topic, old_session}
    assert owner_user_refs[untitled_shared] == {
        "kind": "session",
        "session_id": untitled_shared,
        "title": None,
        "openable": True,
    }
    assert owner_user_refs[ended_shared]["openable"] is True
    assert owner_user_refs[old_session]["openable"] is True

    viewer_user_refs = {r["session_id"]: r for r in viewer_msgs[0]["content"]["references"]}
    assert set(viewer_user_refs) == {shared_topic, untitled_shared, ended_shared, old_session}
    assert root_topic not in viewer_user_refs
    assert private_topic not in viewer_user_refs

    # Agent reply: bare #top... and backticked bare `#top...` resolve per reader.
    owner_agent_refs = {r["session_id"]: r for r in owner_msgs[1]["content"]["references"]}
    assert set(owner_agent_refs) == {shared_topic, root_topic, ended_shared, private_topic, old_session}
    viewer_agent_refs = {r["session_id"]: r for r in viewer_msgs[1]["content"]["references"]}
    assert set(viewer_agent_refs) == {shared_topic, ended_shared, old_session}
    assert root_topic not in viewer_agent_refs
    assert private_topic not in viewer_agent_refs

    # Unknown reader (e.g. IM) resolves old #<ses...> but never exposes a partner topic.
    with db.connect() as conn:
        resolved_anon = resolve_mentions_in_conn(
            conn,
            session_ids=[root_topic, shared_topic, old_session],
            authorization_context=None,
        )
        assert set(resolved_anon.sessions) == {old_session}
        rendered = render_mentions_as_text(f"See #{shared_topic} and #<{old_session}>.", resolved_anon)
        assert rendered == f"See #{shared_topic} and Old ordinary session."

    # Bare non-topic #top words are never extracted as topic ids.
    sids, _, _ = extract_mention_candidates(
        f"Check #top, #topic, #top10, /#{shared_topic}, and #{shared_topic}.",
        include_bare_sessions=True,
    )
    assert sids == [shared_topic]

    # Revoking Viewer's access to the shared project withdraws both search and resolution immediately.
    with db.begin() as conn:
        access.apply_project_access_intent(
            conn,
            {"project_id": shared["id"], "mode": "restricted", "revision": 1, "bindings": []},
        )
    assert viewer("GET", "/api/topic-list/search?limit=50").get_json()["rows"] == []
    with db.connect() as conn:
        revoked_ctx = AuthorizationContext(instance_role="viewer", is_remote=True, email="viewer@example.com")
        assert resolve_mentions_in_conn(conn, session_ids=[shared_topic], authorization_context=revoked_ctx).sessions == {}


def test_switch_off_disables_topic_search_and_topic_resolution(partner, management_http, tmp_path):
    """With the topic list switched off, search returns 409, /api/sessions stays sessions-only,
    old #<ses...> keeps resolving, and #<top...> never resolves."""
    research_bot, _ = partner
    owner = management_http("owner")
    db = get_cached_sqlite_engine()

    with db.begin() as conn:
        topic_list_setting.update_settings(conn, {"enabled": True})
        proj = _create(conn, tmp_path / "proj")
        topic_id = _create_topic(conn, research_bot.agent.id, "Hidden when off", proj)
        old_session = _chat(conn, proj, title="Legacy session")
        chat_room = _chat(conn, proj, title="Room")
        messages_service.append(
            conn,
            scope_id=proj["scope_id"],
            session_id=chat_room,
            platform="avibe",
            author="user",
            source="web",
            message_type="user",
            text=f"See #<{topic_id}> and #<{old_session}>.",
            content={
                "references": [
                    {"kind": "session", "session_id": topic_id, "title": "Hidden when off"},
                    {"kind": "session", "session_id": old_session, "title": "Legacy session"},
                ]
            },
        )
        topic_list_setting.update_settings(conn, {"enabled": False})

    disabled = owner("GET", "/api/topic-list/search")
    assert disabled.status_code == 409
    assert disabled.get_json() == {"code": "topic_list_disabled"}

    legacy_ids = {s["id"] for s in owner("GET", "/api/sessions?status=active").get_json()["sessions"]}
    assert old_session in legacy_ids
    assert topic_id not in legacy_ids

    msgs = owner("GET", f"/api/sessions/{chat_room}/messages").get_json()["messages"]
    refs = msgs[0]["content"]["references"]
    assert refs == [{"kind": "session", "session_id": old_session, "title": "Legacy session", "openable": True}]
