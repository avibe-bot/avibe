from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from config.v2_config import (
    AgentsConfig,
    PlatformsConfig,
    RemoteAccessConfig,
    RuntimeConfig,
    SlackConfig,
    UiConfig,
    V2Config,
)
from core.vibe_agents import VibeAgentStore
from storage import (
    media_service,
    message_deliveries,
    messages_service,
    project_access_service,
    projects_service,
    resource_access_service,
)
from storage.db import create_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import agent_sessions, media_object_references, media_objects, scopes
from storage.workbench_sessions_service import create_session
from tests.ui_server_test_helpers import csrf_headers, remote_session_cookie
from vibe import api, internal_client, remote_access, ui_server
from vibe.authorization import AuthorizationContext
from vibe.sse_broker import broker
from vibe.ui_server import app


REMOTE_ORIGIN = "https://alex.avibe.bot"
REMOTE_PEER = {"REMOTE_ADDR": "203.0.113.10"}


def _save_config() -> V2Config:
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
    cloud.public_url = REMOTE_ORIGIN
    cloud.client_id = "vr_client_123"
    cloud.instance_id = "inst_123"
    cloud.session_secret = "session-secret"
    cloud.authorization_endpoint = "https://backend.test/oauth/authorize"
    cloud.redirect_uri = f"{REMOTE_ORIGIN}/auth/callback"
    config.save()
    return config


def _intent(project_id: str, email: str, role: str = "editor") -> dict:
    return {
        "project_id": project_id,
        "revision": 1,
        "mode": "restricted",
        "bindings": [
            {
                "principal_kind": "email",
                "principal_value": email,
                "access_role": role,
            }
        ],
    }


def _group_intent(project_id: str, group_id: str, role: str = "editor") -> dict:
    return {
        "project_id": project_id,
        "revision": 1,
        "mode": "restricted",
        "bindings": [
            {
                "principal_kind": "organization_group",
                "principal_value": group_id,
                "access_role": role,
            }
        ],
    }


def _setup_state(tmp_path) -> tuple[V2Config, dict[str, str]]:
    config = _save_config()
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    project_a_dir = tmp_path / "project-a"
    project_b_dir = tmp_path / "project-b"
    project_a_dir.mkdir()
    project_b_dir.mkdir()
    shared_media = tmp_path / "shared.txt"
    shared_media.write_text("shared media", encoding="utf-8")
    with engine.begin() as conn:
        project_a = projects_service.create_project(conn, str(project_a_dir), display_name="A")
        project_b = projects_service.create_project(conn, str(project_b_dir), display_name="B")
        session_a = create_session(conn, scope_id=project_a["scope_id"], agent_backend="codex")
        session_b = create_session(conn, scope_id=project_b["scope_id"], agent_backend="codex")
        unscoped = create_session(conn, scope_id=None, agent_backend="codex")
        for project, session in ((project_a, session_a), (project_b, session_b)):
            messages_service.append(
                conn,
                scope_id=project["scope_id"],
                session_id=session["id"],
                platform="avibe",
                author="agent",
                message_type="result",
                text="shared needle",
            )
        media_a_token = media_service.register(
            conn,
            scope_id=project_a["scope_id"],
            session_id=session_a["id"],
            kind="file",
            source="agent_reply",
            local_path=str(shared_media.resolve()),
        )
        media_b_token = media_service.register(
            conn,
            scope_id=project_b["scope_id"],
            session_id=session_b["id"],
            kind="file",
            source="agent_reply",
            local_path=str(shared_media.resolve()),
        )
        assert media_a_token != media_b_token
        project_access_service.apply_project_access_intent(
            conn,
            _intent(project_a["id"], "alice@example.com"),
        )
        project_access_service.apply_project_access_intent(
            conn,
            _group_intent(project_b["id"], "grp_beta"),
        )
    engine.dispose()
    return config, {
        "project_a": project_a["id"],
        "project_b": project_b["id"],
        "session_a": session_a["id"],
        "session_b": session_b["id"],
        "unscoped": unscoped["id"],
        "media_a": media_a_token,
        "media_b": media_b_token,
    }


def _remote_client(
    config: V2Config,
    *,
    role: str,
    email: str,
    active_org: bool = True,
):
    client = app.test_client()
    if active_org:
        cookie = remote_session_cookie(
            config,
            email,
            f"user-{role}-{email}",
            role=role,
            access_source="organization_group",
            organization_id="org-1",
            organization_member_id=f"member-{email}",
            organization_role="member",
            group_ids=[],
        )
    else:
        cookie = remote_session_cookie(config, email, f"user-{role}-{email}", role=role)
    client.set_cookie(
        remote_access.SESSION_COOKIE_NAME,
        cookie,
        domain="alex.avibe.bot",
    )
    return client


def _get(client, path: str):
    return client.get(path, base_url=REMOTE_ORIGIN, environ_base=REMOTE_PEER)


def test_on_screen_only_holds_the_readers_own_unread_reply(monkeypatch, tmp_path):
    from sqlalchemy import select

    from core import web_push_notifications as push
    from storage.models import messages, runtime_records

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    config, ids = _setup_state(tmp_path)
    client = _remote_client(config, role='viewer', email='alice@example.com')
    engine = create_sqlite_engine()
    a, b = ids['session_a'], ids['session_b']
    with engine.connect() as conn:
        replies = dict(conn.execute(select(messages.c.session_id, messages.c.id)).all())

    def report(sid, mids):
        return client.post(
            f'/api/sessions/{sid}/mark-read', base_url=REMOTE_ORIGIN, environ_base=REMOTE_PEER,
            headers=csrf_headers(client, REMOTE_ORIGIN),
            json={'mark_read': False, 'on_screen': mids, 'user_key': 'local'},
        )

    assert report(b, [replies[b]]).status_code == 404
    assert report(a, [replies[a]] * 21).status_code == 200
    with engine.connect() as conn:
        records = select(runtime_records.c.id).where(runtime_records.c.record_type == 'on_screen')
        assert not conn.execute(records).all()
    # A Turn can commit while the access snapshot is open. Upgrading that stale
    # snapshot would immediately lose the hint; sequential reports miss this race.
    from core.services import sessions

    get_session = sessions.get_session

    def commit_after_access(*args, **kwargs):
        result = get_session(*args, **kwargs)
        with engine.begin() as writer:
            writer.execute(agent_sessions.update().where(agent_sessions.c.id == a).values(
                title=agent_sessions.c.title + 'x'))
        return result

    monkeypatch.setattr(sessions, 'get_session', commit_after_access)
    for _window in range(2):
        assert report(a, [replies[a], replies[b]]).get_json()['updated'] == 0
    owner = 'remote:user-viewer-alice@example.com'
    with engine.connect() as conn:
        assert len(conn.execute(records).all()) == 2  # His, and one that somebody has it before him.
        assert conn.scalar(select(messages.c.read_at).where(messages.c.id == replies[a])) is None
        assert push._on_screen(conn, a, replies[a], [owner, 'local'], '9999') == {owner}
        assert not push._on_screen(conn, a, replies[a], [owner], '1970')  # reported after the cutoff
        assert not push._on_screen(conn, b, replies[b], [owner], '9999')
    assert push._left_on_screen(engine, a, replies[a]) > 0 and not push._left_on_screen(engine, b, replies[b])
    engine.dispose()


def test_mark_read_badge_change_schedules_best_effort_owner_reconciliation(
    monkeypatch,
    tmp_path,
) -> None:
    from core import web_push_notifications

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config, ids = _setup_state(tmp_path)
    client = _remote_client(config, role="viewer", email="alice@example.com")
    calls = []

    def fail_after_schedule(user_key, context):
        calls.append((user_key, context))
        raise RuntimeError("fixture scheduler failure")

    monkeypatch.setattr(
        web_push_notifications,
        "schedule_badge_reconciliation",
        fail_after_schedule,
    )

    response = client.post(
        f"/api/sessions/{ids['session_a']}/mark-read",
        base_url=REMOTE_ORIGIN,
        environ_base=REMOTE_PEER,
        headers=csrf_headers(client, REMOTE_ORIGIN),
        json={},
    )

    assert response.status_code == 200
    assert response.get_json()["updated"] == 1
    assert response.get_json()["badge_total"] == 0
    assert len(calls) == 1
    assert calls[0][0] == "remote:user-viewer-alice@example.com"
    assert calls[0][1] is not None
    assert calls[0][1].subject == "user-viewer-alice@example.com"

    def mark(sid):
        return client.post(f'/api/sessions/{sid}/mark-unread', base_url=REMOTE_ORIGIN, environ_base=REMOTE_PEER,
                           headers=csrf_headers(client, REMOTE_ORIGIN))

    assert mark(ids['session_b']).status_code == 404
    marked = mark(ids['session_a']).get_json()
    assert marked['marked_unread'] == [ids['session_a']]
    assert marked['unread_counts'] == {f"avibe::project::{ids['project_a']}": 1}
    assert _get(client, '/api/inbox').get_json()['marked_unread'] == [ids['session_a']]


@pytest.mark.asyncio
async def test_mark_read_publishes_with_unscoped_unread_session(monkeypatch, tmp_path) -> None:
    """Scope badges omit unplaced replies; session maps and delivery retain them."""
    import asyncio

    from core import web_push_notifications
    from vibe import sse_broker

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    _config, ids = _setup_state(tmp_path)
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        messages_service.append(
            conn,
            scope_id=None,
            session_id=ids["unscoped"],
            platform="avibe",
            author="agent",
            message_type="result",
            text="Unplaced session reply",
        )
        scope_b = conn.execute(
            scopes.select().where(scopes.c.native_id == ids["project_b"])
        ).mappings().one()["id"]
    engine.dispose()

    event_broker = sse_broker.SSEBroker()
    monkeypatch.setattr(sse_broker, "broker", event_broker)
    reconciliations = []
    monkeypatch.setattr(
        web_push_notifications,
        "schedule_badge_reconciliation",
        lambda *args: reconciliations.append(args),
    )
    client = app.test_client()
    sub_id, queue = event_broker.subscribe()
    try:
        for session_id, remaining in (
            (ids["session_a"], {ids["session_b"]: 1, ids["unscoped"]: 1}),
            (ids["unscoped"], {ids["session_b"]: 1}),
        ):
            response = await asyncio.to_thread(
                client.post,
                f"/api/sessions/{session_id}/mark-read",
                headers=csrf_headers(client),
                json={},
            )
            assert response.status_code == 200
            result = response.get_json()
            assert result["updated"] == 1
            assert result["unread_counts"] == {scope_b: 1}
            assert result["unread_by_session"] == remaining
            assert result["unread_by_category"] == {"bot": 0, "session": len(remaining)}
            assert result["badge_total"] == len(remaining)
            event_type, payload = await asyncio.wait_for(queue.get(), timeout=1)
            assert event_type == "inbox.unread.changed"
            data = json.loads(payload)["data"]
            assert data == {
                "session_id": session_id,
                "scope_id": None if session_id == ids["unscoped"] else f"avibe::project::{ids['project_a']}",
                "delta": -1,
                **{key: value for key, value in result.items() if key != "updated"},
            }
            inbox = await asyncio.to_thread(client.get, "/api/inbox")
            assert inbox.status_code == 200
            assert inbox.get_json()["unread_by_session"] == remaining
            assert inbox.get_json()["badge_total"] == len(remaining)
        assert len(reconciliations) == 2
    finally:
        event_broker.unsubscribe(sub_id)


def test_mark_read_without_badge_change_does_not_schedule_reconciliation(
    monkeypatch,
    tmp_path,
) -> None:
    from core import web_push_notifications
    from core.notification_preferences import set_notification_preferences

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config, ids = _setup_state(tmp_path)
    client = _remote_client(config, role="viewer", email="alice@example.com")
    user_key = "remote:user-viewer-alice@example.com"
    set_notification_preferences(user_key, {"enabled": False})
    calls = []
    monkeypatch.setattr(
        web_push_notifications,
        "schedule_badge_reconciliation",
        lambda *args: calls.append(args),
    )

    response = client.post(
        f"/api/sessions/{ids['session_a']}/mark-read",
        base_url=REMOTE_ORIGIN,
        environ_base=REMOTE_PEER,
        headers=csrf_headers(client, REMOTE_ORIGIN),
        json={},
    )

    assert response.status_code == 200
    assert response.get_json()["updated"] == 1
    assert response.get_json()["badge_total"] == 0
    assert calls == []


@pytest.mark.parametrize("wire_role", ["member", "editor"])
def test_active_org_member_can_use_every_project_runtime_surface(
    monkeypatch, tmp_path, wire_role
) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config, ids = _setup_state(tmp_path)
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        conn.execute(
            scopes.update()
            .where(scopes.c.native_id == ids["project_a"])
            .values(metadata_json=json.dumps({"host_path_hint": "/private/host"}))
        )
    client = _remote_client(config, role=wire_role, email="alice@example.com")
    monkeypatch.setattr(
        api,
        "list_show_pages",
        lambda **_kwargs: {
            "ok": True,
            "count": 3,
            "pages": [
                {"session_id": ids["session_a"]},
                {"session_id": ids["session_b"]},
                {"session_id": ids["unscoped"]},
            ],
        },
    )

    session_info = _get(client, "/api/session").get_json()
    assert session_info["instance_role"] == "member"

    project_rows = _get(client, "/api/projects").get_json()["projects"]
    assert {row["id"] for row in project_rows} == {ids["project_a"], ids["project_b"]}
    project_a = next(row for row in project_rows if row["id"] == ids["project_a"])
    assert project_a["folder_path"] == str((tmp_path / "project-a").resolve())
    assert project_a["metadata"] == {"host_path_hint": "/private/host"}
    assert project_a["capabilities"] == {"can_chat": True, "has_folder": True}
    sessions = _get(client, "/api/sessions?status=active").get_json()["sessions"]
    assert {row["id"] for row in sessions} == {
        ids["session_a"],
        ids["session_b"],
        ids["unscoped"],
    }
    sessions_by_id = {row["id"]: row for row in sessions}
    local_sessions = app.test_client().get(
        "/api/sessions?status=active",
        base_url="http://localhost",
    ).get_json()["sessions"]
    local_sessions_by_id = {row["id"]: row for row in local_sessions}
    for session_id in (ids["session_a"], ids["session_b"], ids["unscoped"]):
        assert sessions_by_id[session_id]["workdir"] == local_sessions_by_id[session_id]["workdir"]
        assert sessions_by_id[session_id]["metadata"] == local_sessions_by_id[session_id]["metadata"]
    assert _get(client, f"/api/projects/{ids['project_a']}").status_code == 200
    assert _get(client, f"/api/projects/{ids['project_b']}").status_code == 200
    session = _get(client, f"/api/sessions/{ids['session_a']}").get_json()
    assert session["workdir"] == str((tmp_path / "project-a").resolve())
    assert session["metadata"] == {"created_via": "workbench"}
    assert session["capabilities"] == {"can_chat": True}
    assert _get(client, f"/api/sessions/{ids['session_a']}/messages").status_code == 200
    assert _get(client, f"/api/sessions/{ids['session_b']}/messages").status_code == 200
    assert _get(client, f"/api/sessions/{ids['session_a']}/messages/find?q=needle").status_code == 200
    assert _get(client, f"/api/sessions/{ids['session_b']}/messages/find?q=needle").status_code == 200
    assert _get(client, f"/api/sessions/{ids['unscoped']}").status_code == 200

    search = _get(client, "/api/search/messages?q=needle").get_json()
    assert {row["session_id"] for row in search["sessions"]} == {
        ids["session_a"],
        ids["session_b"],
    }
    inbox = _get(client, "/api/inbox").get_json()
    assert {ids["session_a"], ids["session_b"]} <= {row["session_id"] for row in inbox["sessions"]}
    assert set(inbox["unread_by_session"]) == {ids["session_a"], ids["session_b"]}
    media_response = _get(client, f"/api/media/{ids['media_a']}")
    assert media_response.status_code == 200
    assert media_response.headers["Cache-Control"] == "private, no-cache"
    assert media_response.headers["Vary"] == "Cookie"
    assert media_response.headers.get("ETag")
    assert _get(client, f"/api/media/{ids['media_b']}").status_code == 200
    show_pages = _get(client, "/api/show-pages").get_json()
    assert {page["session_id"] for page in show_pages["pages"]} == {
        ids["session_a"],
        ids["session_b"],
        ids["unscoped"],
    }
    assert show_pages["count"] == 3

    published = []
    monkeypatch.setattr(broker, "publish", lambda event_type, data: published.append((event_type, data)))
    headers = csrf_headers(client, REMOTE_ORIGIN)
    mark_read = client.post(
        f"/api/sessions/{ids['session_a']}/mark-read",
        base_url=REMOTE_ORIGIN,
        environ_base=REMOTE_PEER,
        headers=headers,
        json={},
    )
    assert mark_read.status_code == 200

    allowed_action = client.post(
        f"/api/sessions/{ids['session_a']}/attachments",
        base_url=REMOTE_ORIGIN,
        environ_base=REMOTE_PEER,
        headers=headers,
        json={},
    )
    other_action = client.post(
        f"/api/sessions/{ids['session_b']}/attachments",
        base_url=REMOTE_ORIGIN,
        environ_base=REMOTE_PEER,
        headers=headers,
        json={},
    )
    # Empty JSON is rejected by the upload parser, but the request must reach
    # the endpoint rather than being stopped by the remote execution gate.
    assert allowed_action.status_code != 403 or allowed_action.get_json().get("code") != "remote_execution_disabled"
    assert other_action.status_code != 403 or other_action.get_json().get("code") != "remote_execution_disabled"

    # Control: a Viewer with an Editor project binding stays capped at Viewer
    # and strictly scoped to the bound project.
    viewer = _remote_client(config, role="viewer", email="alice@example.com")
    viewer_projects = _get(viewer, "/api/projects").get_json()["projects"]
    assert {row["id"] for row in viewer_projects} == {ids["project_a"]}
    assert viewer_projects[0]["folder_path"] == ""
    assert viewer_projects[0]["metadata"] == {}
    assert viewer_projects[0]["capabilities"] == {"can_chat": False, "has_folder": True}
    assert {row["id"] for row in _get(viewer, "/api/sessions?status=active").get_json()["sessions"]} == {
        ids["session_a"]
    }
    assert _get(viewer, f"/api/projects/{ids['project_b']}").status_code == 404
    assert _get(viewer, f"/api/sessions/{ids['session_b']}/messages").status_code == 404
    assert _get(viewer, f"/api/sessions/{ids['unscoped']}").status_code == 404
    assert _get(viewer, f"/api/media/{ids['media_a']}").status_code == 200
    assert _get(viewer, f"/api/media/{ids['media_b']}").status_code == 404
    assert (
        viewer.post(
            f"/api/sessions/{ids['session_a']}/attachments",
            base_url=REMOTE_ORIGIN,
            environ_base=REMOTE_PEER,
            headers=csrf_headers(viewer, REMOTE_ORIGIN),
            json={},
        ).status_code
        == 403
    )


def test_member_operates_restricted_projects_by_id_and_folder(monkeypatch, tmp_path) -> None:
    """Member list/detail/reuse/mutation share current-instance scope."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config, ids = _setup_state(tmp_path)
    client = _remote_client(config, role="member", email="carol@example.com")
    headers = csrf_headers(client, REMOTE_ORIGIN)
    assert {row["id"] for row in _get(client, "/api/projects").get_json()["projects"]} == {
        ids["project_a"], ids["project_b"]
    }
    engine = create_sqlite_engine()
    with engine.connect() as conn:
        before = [project_access_service.get_project_policy(conn, ids[key]) for key in ("project_a", "project_b")]
    for key, folder in (("project_a", "project-a"), ("project_b", "project-b")):
        project_id = ids[key]
        assert _get(client, f"/api/projects/{project_id}").status_code == 200
        reused = client.post(
            "/api/projects", base_url=REMOTE_ORIGIN, environ_base=REMOTE_PEER,
            headers=headers, json={"folder_path": str(tmp_path / folder)},
        )
        assert reused.status_code == 201
        assert reused.get_json()["id"] == project_id
        changed = client.patch(
            f"/api/projects/{project_id}", base_url=REMOTE_ORIGIN, environ_base=REMOTE_PEER,
            headers=headers, json={"display_name": "成员管理"},
        )
        assert changed.status_code == 200
        assert changed.get_json()["display_name"] == "成员管理"
    with engine.connect() as conn:
        assert [project_access_service.get_project_policy(conn, ids[key]) for key in ("project_a", "project_b")] == before
    for key in ("project_a", "project_b"):
        assert client.delete(
            f"/api/projects/{ids[key]}", base_url=REMOTE_ORIGIN, environ_base=REMOTE_PEER,
            headers=headers,
        ).status_code == 200
    engine.dispose()


def test_session_bootstrap_uses_effective_project_chat_role(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config, ids = _setup_state(tmp_path)
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        project_access_service.apply_project_access_intent(
            conn,
            {
                **_intent(ids["project_a"], "alice@example.com", role="viewer"),
                "revision": 2,
            },
        )
        scope_id = project_access_service.project_scope_id(ids["project_a"])
        message_deliveries.enqueue_queued(
            conn,
            scope_id=scope_id,
            session_id=ids["session_a"],
            text="editor-only queued prompt",
        )
        message_deliveries.set_draft(
            conn,
            ids["session_a"],
            "owner-only draft",
        )
    with engine.connect() as conn:
        draft_state = message_deliveries.get_draft_state(conn, ids["session_a"])
    assert draft_state["updated_at"]

    monkeypatch.setattr(
        api,
        "get_vibe_agents",
        lambda **kwargs: {
            "agents": [{"name": "member-agent", "backend": "codex", "enabled": True}],
            "default_agent_name": "member-agent",
        },
    )
    viewer = _remote_client(config, role="viewer", email="alice@example.com")

    def _assert_viewer_read_only() -> None:
        viewer_project = _get(viewer, f"/api/projects/{ids['project_a']}").get_json()
        assert viewer_project["capabilities"] == {"can_chat": False, "has_folder": True}
        assert viewer_project["folder_path"] == ""
        assert viewer_project["metadata"] == {}

        viewer_session = _get(viewer, f"/api/sessions/{ids['session_a']}")
        assert viewer_session.status_code == 200
        assert viewer_session.get_json()["capabilities"] == {"can_chat": False}
        assert viewer_session.get_json()["id"] == ids["session_a"]

        viewer_bootstrap = _get(viewer, f"/api/sessions/{ids['session_a']}/bootstrap")
        assert viewer_bootstrap.status_code == 200
        assert _get(viewer, f"/api/sessions/{ids['session_a']}/messages/find?q=needle").status_code == 200
        assert _get(viewer, f"/api/sessions/{ids['session_b']}/messages/find?q=needle").status_code == 404
        viewer_payload = viewer_bootstrap.get_json()
        assert viewer_payload["capabilities"] == {"can_chat": False}
        assert viewer_payload["agents"] == []
        assert viewer_payload["default_agent_name"] is None
        assert viewer_payload["queued"] == []
        assert viewer_payload["draft"] == {"text": ""}
        assert [message["text"] for message in viewer_payload["messages"]] == ["shared needle"]
        assert viewer_payload["session"]["workdir"] is None
        assert viewer_payload["session"]["metadata"] == {}
        # Viewers receive the non-sensitive runtime UI projection; Owner/Member
        # management data stays absent, and cloud pairing appears only as a boolean.
        assert viewer_payload["config"]["ui"]["chat_message_font_size"]
        assert set(viewer_payload["config"]) == set(api._EDITOR_CONFIG_WRITE_FIELDS) | set(
            api._NON_OWNER_CONFIG_CONTEXT_FIELDS
        )
        assert viewer_payload["config"]["remote_access"] == {"vibe_cloud": {"paired": False}}
        assert _get(viewer, f"/api/sessions/{ids['session_a']}/draft").status_code == 403

    _assert_viewer_read_only()

    # Upgrading the Project binding to "editor" must still cap an Instance Viewer at Viewer.
    with engine.begin() as conn:
        project_access_service.apply_project_access_intent(
            conn,
            {
                **_intent(ids["project_a"], "alice@example.com", role="editor"),
                "revision": 3,
            },
        )
    _assert_viewer_read_only()

    member = _remote_client(config, role="member", email="alice@example.com")
    member_session = _get(member, f"/api/sessions/{ids['session_a']}")
    assert member_session.status_code == 200
    assert member_session.get_json()["capabilities"] == {"can_chat": True}

    member_bootstrap = _get(member, f"/api/sessions/{ids['session_a']}/bootstrap")
    assert member_bootstrap.status_code == 200
    member_payload = member_bootstrap.get_json()
    assert member_payload["capabilities"] == {"can_chat": True}
    assert member_payload["agents"][0]["name"] == "member-agent"
    assert member_payload["default_agent_name"] == "member-agent"
    assert member_payload["queued"][0]["text"] == "editor-only queued prompt"
    assert member_payload["draft"] == {"text": "", "updated_at": None}
    assert member_payload["config"]["runtime"]["default_cwd"] == "."
    assert "agents" in member_payload["config"]
    assert "memory" not in member_payload["config"]

    owner = _remote_client(config, role="owner", email="owner@example.com")
    owner_payload = _get(owner, f"/api/sessions/{ids['session_a']}/bootstrap").get_json()
    assert owner_payload["config"]["runtime"]["default_cwd"] == "."
    assert "agents" in owner_payload["config"]
    assert "memory" not in owner_payload["config"]
    assert "remote_access" in owner_payload["config"]

    local_payload = app.test_client().get(
        f"/api/sessions/{ids['session_a']}/bootstrap",
        base_url="http://localhost",
    ).get_json()
    assert local_payload["config"]["runtime"]["default_cwd"] == "."

    draft_get = _get(member, f"/api/sessions/{ids['session_a']}/draft")
    draft_put = member.put(
        f"/api/sessions/{ids['session_a']}/draft",
        base_url=REMOTE_ORIGIN,
        environ_base=REMOTE_PEER,
        headers=csrf_headers(member, REMOTE_ORIGIN),
        json={
            "text": "remote overwrite",
            "expected_updated_at": draft_state["updated_at"],
        },
    )
    assert draft_get.status_code == 200
    assert draft_get.get_json() == {"text": "", "updated_at": None}
    assert draft_put.status_code == 200
    with engine.connect() as conn:
        assert message_deliveries.get_draft_state(conn, ids["session_a"]) == draft_state
    member_project = _get(member, f"/api/projects/{ids['project_a']}").get_json()
    assert member_project["capabilities"] == {"can_chat": True, "has_folder": True}


def test_viewer_cannot_write_config_while_member_and_legacy_editor_save_valid_patches(
    monkeypatch, tmp_path
) -> None:
    """Viewers are refused at the HTTP role gate; Members validate and save patches."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config, _ids = _setup_state(tmp_path)

    viewer = _remote_client(config, role="viewer", email="viewer@example.com")
    viewer_headers = csrf_headers(viewer, REMOTE_ORIGIN)
    for payload in (
        {"ack_mode": "reaction"},
        {"slack": {"bot_token": "stolen-credential"}},
        {"runtime": {"default_cwd": "/tmp/viewer-should-not-write"}},
    ):
        refused = viewer.post(
            "/api/config",
            base_url=REMOTE_ORIGIN,
            environ_base=REMOTE_PEER,
            headers=viewer_headers,
            json=payload,
        )
        assert refused.status_code == 403
        assert refused.get_json()["error"] == "instance_access_forbidden"
    assert V2Config.load().ack_mode == "typing"
    assert V2Config.load().slack.bot_token == ""
    assert V2Config.load().runtime.default_cwd == "."

    for wire_role in ("member", "editor"):
        client = _remote_client(config, role=wire_role, email=f"{wire_role}@example.com")
        headers = csrf_headers(client, REMOTE_ORIGIN)
        invalid = client.post(
            "/api/config",
            base_url=REMOTE_ORIGIN,
            environ_base=REMOTE_PEER,
            headers=headers,
            json={"ack_mode": "not-a-mode"},
        )
        assert invalid.status_code == 400
        accepted = client.post(
            "/api/config",
            base_url=REMOTE_ORIGIN,
            environ_base=REMOTE_PEER,
            headers=headers,
            json={"ack_mode": "reaction", "memory": {"enabled": {"malformed": True}}},
        )
        assert accepted.status_code == 200
        assert V2Config.load().ack_mode == "reaction"
        assert not hasattr(V2Config.load(), "memory")


def test_config_write_requires_an_object_body_whatever_the_role(monkeypatch, tmp_path) -> None:
    """A config write is a patch object, and a body that is not one is refused.

    Stated over the JSON value space rather than over the shapes a review
    happened to name: the route decoded the body with the usual ``request.json
    or {}``, which turned every falsy value — including a missing body — into
    an empty patch, so a malformed write persisted nothing and still answered
    200. Member (and legacy wire editor) and Owner share the same object-body
    contract; Viewer is refused before parsing.
    """
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config, _ids = _setup_state(tmp_path)
    member = _remote_client(config, role="member", email="alice@example.com")
    viewer = _remote_client(config, role="viewer", email="viewer@example.com")
    owner = app.test_client()
    member_headers = {**csrf_headers(member, REMOTE_ORIGIN), "Content-Type": "application/json"}
    viewer_headers = {**csrf_headers(viewer, REMOTE_ORIGIN), "Content-Type": "application/json"}
    owner_headers = {**csrf_headers(owner, "http://localhost"), "Content-Type": "application/json"}

    def _post_body(body):
        return (
            member.post(
                "/api/config",
                base_url=REMOTE_ORIGIN,
                environ_base=REMOTE_PEER,
                headers=member_headers,
                content=json.dumps(body),
            ),
            owner.post(
                "/api/config",
                base_url="http://localhost",
                headers=owner_headers,
                content=json.dumps(body),
            ),
        )

    for body in (None, [], [1], "", "text", 0, 1, False, True):
        member_response, owner_response = _post_body(body)
        assert member_response.status_code == 400, body
        assert member_response.get_json()["error"] == "Config payload must be an object", body
        assert owner_response.status_code == 400, body
        assert owner_response.get_json()["error"] == "Config payload must be an object", body

    # An empty object is a valid no-op patch, so the refusals above cannot be
    # produced by a route that has started refusing every body.
    member_response, owner_response = _post_body({})
    assert member_response.status_code == 200
    assert owner_response.status_code == 200
    assert (
        viewer.post(
            "/api/config",
            base_url=REMOTE_ORIGIN,
            environ_base=REMOTE_PEER,
            headers=viewer_headers,
            content=json.dumps({}),
        ).status_code
        == 403
    )
    assert V2Config.load().ack_mode == "typing"


def test_archived_project_invalidates_retained_remote_urls(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config, ids = _setup_state(tmp_path)
    published = []
    monkeypatch.setattr(
        broker,
        "publish",
        lambda event_type, data: published.append((event_type, data)),
    )
    local = app.test_client()
    archive = local.delete(
        f"/api/projects/{ids['project_a']}",
        base_url="http://localhost",
        headers=csrf_headers(local, "http://localhost"),
    )
    assert archive.status_code == 200
    assert (
        "authorization.changed",
        {"project_ids": [ids["project_a"]]},
    ) in published

    monkeypatch.setattr(
        api,
        "list_show_pages",
        lambda **_kwargs: {
            "ok": True,
            "count": 1,
            "pages": [{"session_id": ids["session_a"]}],
        },
    )
    client = _remote_client(config, role="viewer", email="alice@example.com")

    assert _get(client, "/api/projects").get_json()["projects"] == []
    archived_project = _get(client, f"/api/projects/{ids['project_a']}")
    assert archived_project.status_code == 404
    assert _get(client, f"/api/sessions/{ids['session_a']}/messages").status_code == 404
    assert _get(client, f"/api/media/{ids['media_a']}").status_code == 404
    assert _get(client, "/api/show-pages").get_json()["pages"] == [
        {"session_id": ids["session_a"]}
    ]

    response = client.post(
        f"/api/sessions/{ids['session_a']}/attachments",
        base_url=REMOTE_ORIGIN,
        environ_base=REMOTE_PEER,
        headers=csrf_headers(client, REMOTE_ORIGIN),
        json={},
    )
    assert response.status_code == 403

    member = _remote_client(config, role="member", email="alice@example.com")
    assert {row["id"] for row in _get(member, "/api/projects").get_json()["projects"]} == {
        ids["project_b"]
    }
    assert _get(member, f"/api/projects/{ids['project_a']}").status_code == 200


def test_legacy_media_token_uses_all_migrated_session_references(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config, ids = _setup_state(tmp_path)
    engine = create_sqlite_engine()
    token = "legacy-shared-token"
    with engine.begin() as conn:
        original = media_service.get_by_token(conn, ids["media_a"])
        assert original is not None
        conn.execute(media_objects.insert().values(**{**original, "token": token}))
        conn.execute(
            media_object_references.insert(),
            [
                {
                    "token": token,
                    "session_id": ids["session_a"],
                    "created_at": original["created_at"],
                },
                {
                    "token": token,
                    "session_id": ids["session_b"],
                    "created_at": original["created_at"],
                },
            ],
        )

    alice = _remote_client(config, role="viewer", email="alice@example.com")
    beta = _remote_client(config, role="viewer", email="beta@example.com")
    beta.set_cookie(
        remote_access.SESSION_COOKIE_NAME,
        remote_session_cookie(
            config,
            "beta@example.com",
            "user-beta",
            role="viewer",
            organization_id="org_beta",
            organization_member_id="member_beta",
            organization_role="member",
            group_ids=["grp_beta"],
        ),
        domain="alex.avibe.bot",
    )
    unmatched = _remote_client(config, role="viewer", email="guest@example.net")

    assert _get(alice, f"/api/media/{token}").status_code == 200
    assert _get(beta, f"/api/media/{token}").status_code == 200
    assert _get(unmatched, f"/api/media/{token}").status_code == 404


@pytest.mark.parametrize("wire_role", ["member", "editor"])
def test_remote_member_message_persists_authoritative_identity_and_dispatches(
    monkeypatch,
    tmp_path,
    wire_role,
) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config, ids = _setup_state(tmp_path)
    engine = create_sqlite_engine()
    client = _remote_client(config, role=wire_role, email="alice@example.com")
    expected_subject = f"user-{wire_role}-alice@example.com"
    store = VibeAgentStore()
    try:
        agent = store.create(name="remote-member-agent", backend="codex")
        with store.engine.begin() as conn:
            resource_access_service.ensure_resource_policy(
                conn,
                resource_kind="agent",
                resource_id=agent.id,
                organization_id=None,
                owner_user_id=expected_subject,
                access_level="private",
            )
    finally:
        store.close()
    with engine.begin() as conn:
        conn.execute(
            agent_sessions.update()
            .where(agent_sessions.c.id == ids["session_a"])
            .values(agent_id=agent.id, agent_name=agent.name)
        )

    with engine.connect() as conn:
        before_ids = {
            row["id"]
            for row in messages_service.list_session_messages(
                conn,
                session_id=ids["session_a"],
                limit=500,
            )["messages"]
        }

    dispatch_calls = []

    async def dispatch_async(payload):
        dispatch_calls.append(payload)
        return {"status_code": 202, "body": {"delivery_state": "queued"}}

    monkeypatch.setattr(internal_client, "dispatch_async", dispatch_async)
    response = client.post(
        f"/api/sessions/{ids['session_a']}/messages",
        base_url=REMOTE_ORIGIN,
        environ_base=REMOTE_PEER,
        headers=csrf_headers(client, REMOTE_ORIGIN),
        json={
            "text": "Run it",
            "metadata": {
                "_web_push_authorization_contexts": [
                    {"user_key": "remote:spoofed", "email": "spoofed@example.com"}
                ],
                "resource_user_context": {
                    "sub": "spoofed",
                    "vibe_instance_role": "owner",
                    "vibe_instance_access_source": "owner",
                },
            },
        },
    )

    assert response.status_code == 202
    assert len(dispatch_calls) == 1
    assert dispatch_calls[0]["text"] == "Run it"
    with engine.connect() as conn:
        stored = message_deliveries.get_delivery(conn, response.get_json()["id"])
        after_ids = {
            row["id"]
            for row in messages_service.list_session_messages(
                conn,
                session_id=ids["session_a"],
                limit=500,
            )["messages"]
        }
    assert stored is not None
    stored_metadata = message_deliveries.delivery_payload(stored)["metadata"]
    assert stored_metadata["resource_user_context"]["sub"] == expected_subject
    assert stored_metadata["resource_user_context"]["vibe_instance_role"] == "member"
    assert stored_metadata["_web_push_authorization_contexts"][0]["sub"] == expected_subject
    assert "spoofed" not in json.dumps(stored_metadata)
    assert after_ids == before_ids


def test_lsync_023_session_access_digest_changes_when_the_reader_loses_a_project(monkeypatch, tmp_path) -> None:
    """LSYNC-023: ``/api/session`` tells the remote reader what it may read, so a
    client that missed the ``authorization.changed`` for a lost project (every
    tab closed, or its stream down) still notices it at its next session check."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config, ids = _setup_state(tmp_path)
    alice = _remote_client(config, role="viewer", email="alice@example.com")
    first = _get(alice, "/api/session").get_json()["access_digest"]
    assert first
    assert _get(alice, "/api/session").get_json()["access_digest"] == first

    engine = create_sqlite_engine()
    with engine.begin() as conn:
        # Project A's only binding now names someone else.
        result = project_access_service.apply_project_access_intent(
            conn,
            {**_intent(ids["project_a"], "bob@example.com"), "revision": 2},
        )
        assert result.outcome == "applied"
    engine.dispose()

    assert _get(alice, "/api/session").get_json()["access_digest"] != first


def test_viewer_no_match_owner_and_local_matrix(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config, ids = _setup_state(tmp_path)
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        conn.execute(
            scopes.update()
            .where(scopes.c.native_id == ids["project_a"])
            .values(metadata_json=json.dumps({"host_path_hint": "/private/host"}))
        )
        conn.execute(
            agent_sessions.update()
            .where(agent_sessions.c.id == ids["session_a"])
            .values(
                workdir=str((tmp_path / "project-a").resolve()),
                metadata_json=json.dumps({"host_session_hint": "/private/session"}),
            )
        )
    engine.dispose()

    viewer = _remote_client(config, role="viewer", email="alice@example.com")
    viewer_projects = _get(viewer, "/api/projects").get_json()["projects"]
    viewer_project = next(row for row in viewer_projects if row["id"] == ids["project_a"])
    assert viewer_project["folder_path"] == ""
    assert viewer_project["metadata"] == {}
    viewer_project_detail = _get(viewer, f"/api/projects/{ids['project_a']}").get_json()
    assert viewer_project_detail["folder_path"] == ""
    assert viewer_project_detail["metadata"] == {}
    assert _get(viewer, f"/api/sessions/{ids['session_a']}").status_code == 200
    assert _get(viewer, f"/api/sessions/{ids['session_b']}").status_code == 404
    assert _get(viewer, f"/api/sessions/{ids['session_a']}/messages/find?q=needle").status_code == 200
    assert _get(viewer, f"/api/sessions/{ids['session_b']}/messages/find?q=needle").status_code == 404
    headers = csrf_headers(viewer, REMOTE_ORIGIN)
    mark_read = viewer.post(
        f"/api/sessions/{ids['session_a']}/mark-read",
        base_url=REMOTE_ORIGIN,
        environ_base=REMOTE_PEER,
        headers=headers,
        json={},
    )
    assert mark_read.status_code == 200
    for action in ("messages", "attachments", "cancel"):
        response = viewer.post(
            f"/api/sessions/{ids['session_a']}/{action}",
            base_url=REMOTE_ORIGIN,
            environ_base=REMOTE_PEER,
            headers=headers,
            json={"text": "viewer must not send"} if action == "messages" else {},
        )
        assert response.status_code == 403
    assert viewer.post(
        "/api/sessions",
        base_url=REMOTE_ORIGIN,
        environ_base=REMOTE_PEER,
        headers=headers,
        json={"project_id": ids["project_a"]},
    ).status_code == 403

    no_match = _remote_client(
        config,
        role="viewer",
        email="guest@example.net",
        active_org=False,
    )
    assert _get(no_match, "/api/projects").status_code == 200
    assert _get(no_match, "/api/projects").get_json()["projects"] == []
    assert _get(no_match, "/api/sessions").status_code == 200
    assert _get(no_match, f"/api/sessions/{ids['session_a']}").status_code == 404
    no_match_headers = csrf_headers(no_match, REMOTE_ORIGIN)
    denied = no_match.post(
        "/api/sessions",
        base_url=REMOTE_ORIGIN,
        environ_base=REMOTE_PEER,
        headers={**no_match_headers, "Accept-Language": "zh-CN,zh;q=0.9"},
        json={"project_id": ids["project_a"]},
    )
    assert denied.status_code == 403

    organization_viewer = app.test_client()
    organization_viewer.set_cookie(
        remote_access.SESSION_COOKIE_NAME,
        remote_session_cookie(
            config,
            "viewer@example.net",
            "user-org-viewer",
            role="viewer",
            access_source="organization_group",
            organization_id="org_beta",
            organization_member_id="member_beta",
            organization_role="member",
            group_ids=["grp_beta"],
        ),
        domain="alex.avibe.bot",
    )
    assert {row["id"] for row in _get(organization_viewer, "/api/projects").get_json()["projects"]} == {
        ids["project_b"]
    }
    assert _get(organization_viewer, f"/api/sessions/{ids['session_b']}").status_code == 200
    assert _get(organization_viewer, f"/api/sessions/{ids['session_b']}").get_json()["capabilities"] == {
        "can_chat": False
    }
    assert _get(organization_viewer, f"/api/sessions/{ids['session_a']}").status_code == 404
    assert _get(organization_viewer, f"/api/media/{ids['media_b']}").status_code == 200
    assert _get(organization_viewer, f"/api/media/{ids['media_a']}").status_code == 404

    organization_member = app.test_client()
    organization_member.set_cookie(
        remote_access.SESSION_COOKIE_NAME,
        remote_session_cookie(
            config,
            "member@example.net",
            "user-org-member",
            role="member",
            access_source="organization_group",
            organization_id="org_beta",
            organization_member_id="member_beta",
            organization_role="member",
            group_ids=["grp_beta"],
        ),
        domain="alex.avibe.bot",
    )
    assert {row["id"] for row in _get(organization_member, "/api/projects").get_json()["projects"]} == {
        ids["project_a"],
        ids["project_b"],
    }
    assert _get(organization_member, f"/api/sessions/{ids['session_b']}").status_code == 200
    assert _get(organization_member, f"/api/sessions/{ids['session_a']}").status_code == 200
    assert _get(organization_member, f"/api/media/{ids['media_b']}").status_code == 200
    assert _get(organization_member, f"/api/media/{ids['media_a']}").status_code == 200

    owner = _remote_client(config, role="owner", email="owner@example.com")
    owner_projects = _get(owner, "/api/projects").get_json()["projects"]
    assert {row["id"] for row in owner_projects} == {
        ids["project_a"],
        ids["project_b"],
    }
    owner_project_a = next(row for row in owner_projects if row["id"] == ids["project_a"])
    assert owner_project_a["folder_path"] == str((tmp_path / "project-a").resolve())
    assert owner_project_a["metadata"] == {"host_path_hint": "/private/host"}
    owner_project = _get(owner, f"/api/projects/{ids['project_a']}").get_json()
    assert owner_project["folder_path"] == str((tmp_path / "project-a").resolve())
    assert owner_project["metadata"] == {"host_path_hint": "/private/host"}
    owner_bootstrap = _get(owner, "/api/workbench/projects-bootstrap").get_json()
    bootstrap_project_a = next(
        row for row in owner_bootstrap["projects"] if row["id"] == ids["project_a"]
    )
    assert bootstrap_project_a["folder_path"] == str((tmp_path / "project-a").resolve())
    assert bootstrap_project_a["metadata"] == {"host_path_hint": "/private/host"}
    owner_sessions = _get(owner, "/api/sessions").get_json()["sessions"]
    owner_session_a = next(row for row in owner_sessions if row["id"] == ids["session_a"])
    assert owner_session_a["workdir"] == str((tmp_path / "project-a").resolve())
    assert owner_session_a["metadata"] == {"host_session_hint": "/private/session"}
    owner_session_a = _get(owner, f"/api/sessions/{ids['session_a']}").get_json()
    assert owner_session_a["workdir"] == str((tmp_path / "project-a").resolve())
    assert owner_session_a["metadata"] == {"host_session_hint": "/private/session"}
    assert _get(owner, f"/api/sessions/{ids['unscoped']}").status_code == 200

    local = app.test_client()
    local_projects = local.get("/api/projects", base_url="http://localhost").get_json()["projects"]
    assert {row["id"] for row in local_projects} == {ids["project_a"], ids["project_b"]}
    local_project_a = next(row for row in local_projects if row["id"] == ids["project_a"])
    assert local_project_a["folder_path"] == str((tmp_path / "project-a").resolve())
    assert local_project_a["metadata"] == {"host_path_hint": "/private/host"}
    local_session_a = local.get(
        f"/api/sessions/{ids['session_a']}",
        base_url="http://localhost",
    ).get_json()
    assert local_session_a["workdir"] == str((tmp_path / "project-a").resolve())
    assert local_session_a["metadata"] == {"host_session_hint": "/private/session"}
    assert local.get(f"/api/sessions/{ids['unscoped']}", base_url="http://localhost").status_code == 200


def test_show_page_payload_redacts_path_for_viewers(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config, ids = _setup_state(tmp_path)
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        project_access_service.apply_project_access_intent(
            conn,
            {
                **_intent(ids["project_a"], "alice@example.com", role="viewer"),
                "revision": 2,
            },
        )
    monkeypatch.setattr(
        api,
        "list_show_pages",
        lambda **_kwargs: {
            "ok": True,
            "count": 1,
            "pages": [{"session_id": ids["session_a"], "path": "/private/show-page"}],
        },
    )

    viewer = _remote_client(config, role="viewer", email="alice@example.com")
    viewer_page = _get(viewer, "/api/show-pages").get_json()["pages"][0]
    assert "path" not in viewer_page

    # Even with an editor project binding, an Instance Viewer stays capped at Viewer.
    with engine.begin() as conn:
        project_access_service.apply_project_access_intent(
            conn,
            {
                **_intent(ids["project_a"], "alice@example.com", role="editor"),
                "revision": 3,
            },
        )
    viewer_page_with_editor_binding = _get(viewer, "/api/show-pages").get_json()["pages"][0]
    assert "path" not in viewer_page_with_editor_binding

    member = _remote_client(config, role="member", email="alice@example.com")
    member_page = _get(member, "/api/show-pages").get_json()["pages"][0]
    assert member_page["path"] == "/private/show-page"

    legacy_editor = _remote_client(config, role="editor", email="alice@example.com")
    legacy_editor_page = _get(legacy_editor, "/api/show-pages").get_json()["pages"][0]
    assert legacy_editor_page["path"] == "/private/show-page"

    owner = _remote_client(config, role="owner", email="owner@example.com")
    owner_page = _get(owner, "/api/show-pages").get_json()["pages"][0]
    assert owner_page["path"] == "/private/show-page"


def test_show_page_mutation_payload_redacts_direct_and_nested_pages(monkeypatch) -> None:
    context = AuthorizationContext(
        instance_role="viewer",
        email="alice@example.com",
        subject="user-viewer",
        is_remote=True,
    )

    class _Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_exc_info):
            return False

    class _Engine:
        def connect(self):
            return _Connection()

    monkeypatch.setattr(ui_server, "_projects_engine", lambda: _Engine())
    monkeypatch.setattr(
        project_access_service,
        "get_effective_session_role",
        lambda _conn, _context, _session_id: "viewer",
    )
    monkeypatch.setattr(
        project_access_service,
        "get_session_project_id",
        lambda _conn, _session_id: "project-1",
    )
    monkeypatch.setattr(project_access_service, "session_exists", lambda _conn, _session_id: True)
    monkeypatch.setattr(
        resource_access_service,
        "can_manage_resource_acl",
        lambda _context, _kind, _resource_id, *, connection: False,
    )

    direct = ui_server._show_page_response_for_request(
        {"ok": True, "session_id": "session-a", "path": "/private/page"},
        context,
    )
    nested = ui_server._show_page_response_for_request(
        {
            "ok": True,
            "page": {"session_id": "session-a", "path": "/private/page"},
        },
        context,
    )

    assert "path" not in direct
    assert "path" not in nested["page"]


def test_show_page_payload_preserves_path_for_non_project_page_owner(monkeypatch) -> None:
    context = AuthorizationContext(
        instance_role="member",
        email="alice@example.com",
        subject="user-member",
        is_remote=True,
    )

    class _Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_exc_info):
            return False

    class _Engine:
        def connect(self):
            return _Connection()

    monkeypatch.setattr(ui_server, "_projects_engine", lambda: _Engine())
    monkeypatch.setattr(
        project_access_service,
        "get_effective_session_role",
        lambda _conn, _context, _session_id: None,
    )
    monkeypatch.setattr(
        project_access_service,
        "get_session_project_id",
        lambda _conn, _session_id: None,
    )
    monkeypatch.setattr(project_access_service, "session_exists", lambda _conn, _session_id: True)
    monkeypatch.setattr(
        resource_access_service,
        "can_manage_resource_acl",
        lambda _context, _kind, _resource_id, *, connection: True,
    )

    payload = ui_server._show_page_response_for_request(
        {"ok": True, "session_id": "im-session", "path": "/private/page"},
        context,
    )

    assert payload["path"] == "/private/page"


def test_show_page_payload_project_viewer_redacts_path_at_connection_and_request_boundaries(
    monkeypatch,
) -> None:
    viewer_context = AuthorizationContext(
        instance_role="viewer",
        email="alice@example.com",
        subject="user-viewer",
        is_remote=True,
    )
    member_context = AuthorizationContext(
        instance_role="member",
        email="alice@example.com",
        subject="user-member",
        is_remote=True,
    )

    class _Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_exc_info):
            return False

    class _Engine:
        def connect(self):
            return _Connection()

    monkeypatch.setattr(ui_server, "_projects_engine", lambda: _Engine())
    monkeypatch.setattr(
        project_access_service,
        "get_effective_session_role",
        lambda _conn, _context, _session_id: "viewer",
    )
    monkeypatch.setattr(
        project_access_service,
        "get_session_project_id",
        lambda _conn, _session_id: "project-1",
    )
    monkeypatch.setattr(project_access_service, "session_exists", lambda _conn, _session_id: True)

    viewer_payload = ui_server._show_page_response_for_request(
        {"ok": True, "session_id": "project-session", "path": "/private/page"},
        viewer_context,
    )
    assert "path" not in viewer_payload

    # Direct connection-level check ensures a project-attached session never falls
    # through to the unscoped `project_id is None` branch.
    connection_payload = ui_server._show_page_payload_for_connection(
        {"ok": True, "session_id": "project-session", "path": "/private/page"},
        member_context,
        _Connection(),
    )
    assert "path" not in connection_payload


def test_show_page_payload_does_not_treat_inaccessible_project_as_unscoped(monkeypatch) -> None:
    viewer_context = AuthorizationContext(
        instance_role="viewer",
        email="alice@example.com",
        subject="user-viewer",
        is_remote=True,
    )
    member_context = AuthorizationContext(
        instance_role="member",
        email="alice@example.com",
        subject="user-member",
        is_remote=True,
    )

    class _Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_exc_info):
            return False

    class _Engine:
        def connect(self):
            return _Connection()

    monkeypatch.setattr(ui_server, "_projects_engine", lambda: _Engine())
    monkeypatch.setattr(
        project_access_service,
        "get_effective_session_role",
        lambda _conn, _context, _session_id: None,
    )
    monkeypatch.setattr(
        project_access_service,
        "get_session_project_id",
        lambda _conn, _session_id: "project-removed-binding",
    )
    monkeypatch.setattr(project_access_service, "session_exists", lambda _conn, _session_id: True)

    payload = ui_server._show_page_response_for_request(
        {"ok": True, "session_id": "project-session", "path": "/private/page"},
        viewer_context,
    )
    assert "path" not in payload

    connection_payload = ui_server._show_page_payload_for_connection(
        {"ok": True, "session_id": "project-session", "path": "/private/page"},
        member_context,
        _Connection(),
    )
    assert "path" not in connection_payload


def test_show_page_payload_redacts_path_when_session_is_missing(monkeypatch) -> None:
    context = AuthorizationContext(
        instance_role="viewer",
        email="alice@example.com",
        subject="user-viewer",
        is_remote=True,
    )

    class _Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_exc_info):
            return False

    class _Engine:
        def connect(self):
            return _Connection()

    monkeypatch.setattr(ui_server, "_projects_engine", lambda: _Engine())
    monkeypatch.setattr(project_access_service, "session_exists", lambda _conn, _session_id: False)

    payload = ui_server._show_page_response_for_request(
        {"ok": True, "session_id": "deleted-session", "path": "/private/page"},
        context,
    )

    assert "path" not in payload


def test_retry_notice_update_stream_keeps_remote_session_acl(monkeypatch, tmp_path) -> None:
    import asyncio

    from vibe.sse_broker import broker
    from vibe.ui_compat import g

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    _config, ids = _setup_state(tmp_path)
    context = AuthorizationContext(
        instance_role="viewer",
        email="alice@example.com",
        subject="user-viewer",
        instance_access_source="organization_group",
        organization_id="org-1",
        organization_member_id="member-1",
        organization_role="member",
        is_remote=True,
    )
    visible = {
        "id": "notice",
        "session_id": ids["session_a"],
        "content": {"failure_retry": {"delivery_id": "retry-delivery", "state": "queued"}},
    }

    async def collect():
        with ui_server.app.test_request_context("/api/events"):
            g.authorization_context = context
            response = await ui_server.workbench_events()
            iterator = response.body_iterator.__aiter__()
            try:
                for _ in range(3):
                    await iterator.__anext__()
                broker.publish("message.updated", {**visible, "session_id": ids["session_b"]})
                broker.publish("message.updated", {**visible, "session_id": "missing-session"})
                broker.publish("message.updated", visible)
                return await asyncio.wait_for(iterator.__anext__(), timeout=1)
            finally:
                await iterator.aclose()

    frame = asyncio.run(collect())
    if isinstance(frame, bytes):
        frame = frame.decode("utf-8")
    assert "event: message.updated\n" in frame
    data = next(line.removeprefix("data: ") for line in frame.splitlines() if line.startswith("data: "))
    assert json.loads(data)["data"] == visible


def test_project_access_filters_sse_and_show_websocket(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config, ids = _setup_state(tmp_path)
    context = AuthorizationContext(
        instance_role="viewer",
        email="alice@example.com",
        subject="user-viewer",
        instance_access_source="organization_group",
        organization_id="org-1",
        organization_member_id="member-1",
        organization_role="member",
        is_remote=True,
    )
    visible_payload = json.dumps({"type": "session.status", "data": {"session_id": ids["session_a"]}})
    hidden_payload = json.dumps({"type": "session.status", "data": {"session_id": ids["session_b"]}})
    assert ui_server._workbench_event_visible_to_context(context, "session.status", visible_payload) is True
    assert ui_server._workbench_event_visible_to_context(context, "session.status", hidden_payload) is False
    assert ui_server._workbench_event_visible_to_context(
        context,
        "authorization.changed",
        json.dumps({"type": "authorization.changed", "data": {"project_ids": []}}),
    ) is True

    member_context = AuthorizationContext(
        instance_role="member",
        email="alice@example.com",
        subject="user-member",
        instance_access_source="organization_group",
        organization_id="org-1",
        organization_member_id="member-1",
        organization_role="member",
        is_remote=True,
    )
    assert ui_server._workbench_event_visible_to_context(member_context, "session.status", hidden_payload) is True

    cookie = remote_session_cookie(
        config,
        "alice@example.com",
        "user-viewer",
        role="viewer",
        access_source="organization_group",
        organization_id="org-1",
        organization_member_id="member-1",
        organization_role="member",
        group_ids=["grp_beta"],
    )
    websocket = SimpleNamespace(
        client=SimpleNamespace(host="203.0.113.10"),
        headers={"host": "alex.avibe.bot"},
        cookies={remote_access.SESSION_COOKIE_NAME: cookie},
        url=SimpleNamespace(scheme="wss"),
    )
    assert ui_server._show_runtime_websocket_authorized(
        websocket,
        minimum_role="viewer",
        project_session_id=ids["session_a"],
    ) is True
    # §3.2: /show admission follows the Instance role alone, independent of the
    # Project ACL, so the show websocket authorizes a page outside the caller's
    # Project access exactly like an in-Project one (a Viewer enters every page).
    assert ui_server._show_runtime_websocket_authorized(
        websocket,
        minimum_role="viewer",
        project_session_id=ids["session_b"],
    ) is True


def test_terminal_websocket_requires_member_role_without_a_project(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config, _ids = _setup_state(tmp_path)
    viewer_cookie = remote_session_cookie(
        config,
        "viewer@example.com",
        "user-viewer",
        role="viewer",
        access_source="organization_group",
        organization_id="org-1",
        organization_member_id="member-viewer",
        organization_role="member",
        group_ids=["grp_beta"],
    )
    member_cookie = remote_session_cookie(
        config,
        "alice@example.com",
        "user-member",
        role="member",
        access_source="organization_group",
        organization_id="org-1",
        organization_member_id="member-1",
        organization_role="member",
        group_ids=["grp_beta"],
    )
    legacy_editor_cookie = remote_session_cookie(
        config,
        "legacy@example.com",
        "user-legacy-editor",
        role="editor",
        access_source="organization_group",
        organization_id="org-1",
        organization_member_id="member-legacy",
        organization_role="member",
        group_ids=["grp_beta"],
    )
    viewer_socket = SimpleNamespace(
        client=SimpleNamespace(host="203.0.113.10"),
        headers={"host": "alex.avibe.bot"},
        cookies={remote_access.SESSION_COOKIE_NAME: viewer_cookie},
        url=SimpleNamespace(scheme="wss"),
    )
    member_socket = SimpleNamespace(
        client=SimpleNamespace(host="203.0.113.10"),
        headers={"host": "alex.avibe.bot"},
        cookies={remote_access.SESSION_COOKIE_NAME: member_cookie},
        url=SimpleNamespace(scheme="wss"),
    )
    legacy_editor_socket = SimpleNamespace(
        client=SimpleNamespace(host="203.0.113.10"),
        headers={"host": "alex.avibe.bot"},
        cookies={remote_access.SESSION_COOKIE_NAME: legacy_editor_cookie},
        url=SimpleNamespace(scheme="wss"),
    )
    assert ui_server._show_runtime_websocket_authorized(
        viewer_socket,
        minimum_role="member",
    ) is False
    assert ui_server._show_runtime_websocket_authorized(
        member_socket,
        minimum_role="member",
    ) is True
    assert ui_server._show_runtime_websocket_authorized(
        legacy_editor_socket,
        minimum_role="member",
    ) is True
