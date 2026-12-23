"""Workbench placement, authorization and the one Inbox count."""
from storage import messages_service, projects_service, topic_list_setting, workbench_sessions_service as sessions
from storage.db import get_cached_sqlite_engine
from tests.test_member_management_parity import management_http  # noqa: F401


def test_only_owner_changes_the_instance_flag(management_http, monkeypatch):
    from vibe.sse_broker import broker

    path = "/api/settings/experimental/topic-list"
    changes = []
    monkeypatch.setattr(broker, "publish", lambda kind, data: changes.append((kind, data)))
    for role in ("viewer", "member"):
        client = management_http(role)
        for verb in ("GET", "PUT"):
            assert client(verb, path, payload={"enabled": True}).status_code == 403
    owner = management_http("owner")
    assert "topic_list" not in owner("GET", "/api/session").get_json()
    assert owner("GET", path).get_json() == {"enabled": False}
    assert owner("PUT", path, payload={"enabled": 1}).status_code == 400
    assert not changes
    assert owner("PUT", path, payload={"enabled": True}).get_json() == {"enabled": True}
    assert changes == [("experiments.changed", {"topic_list": True})]
    assert management_http("viewer")("GET", "/api/session").get_json()["topic_list"] is True


def test_first_frame_and_its_continuations(management_http, tmp_path):
    owner = management_http("owner")
    url = "/api/topic-list"
    assert owner("GET", url).status_code == 409
    with get_cached_sqlite_engine().begin() as conn:
        topic_list_setting.update_settings(conn, {"enabled": True})
        project = projects_service.create_project(conn, str(tmp_path))
        pid = project["id"]
        scope = project["scope_id"]
        chat = sessions.create_session(conn, scope_id=scope, agent_backend="codex")
        answer = messages_service.append(conn, platform="avibe", session_id=chat["id"], scope_id=scope,
                                         author="agent", message_type="result", text="\n## Answer\nMore")
    assert owner("GET", "/api/session").get_json()["topic_list"] is True
    snapshot = owner("GET", f"{url}?open={pid}:5").get_json()
    row, = snapshot["open"][pid]["rows"]
    assert row["sentence"]["text"] == "Answer"
    assert row["sentence"]["message_id"] == answer["id"]
    assert snapshot["unread_projects"] == {chat["id"]: pid}
    assert row["unread"] == snapshot["projects"][0]["unread"] == 1
    assert owner("GET", f"{url}/page?place={pid}").get_json()["rows"] == [row]
    assert owner("GET", f"{url}/row/{chat['id']}").get_json() == {"row": row}
    session_url = f"/api/sessions/{chat['id']}"
    assert owner("PATCH", session_url, payload={"project_id": None, "title": "x"}).status_code == 400
    moved = owner("PATCH", session_url, payload={"project_id": None}).get_json()["row"]
    assert moved["project_id"] is None and moved["unread"] == 1
    refused = owner("PATCH", session_url, payload={"project_id": pid})
    assert (refused.status_code, refused.get_json()["code"]) == (409, "project_shared")
    accepted = owner("PATCH", session_url, payload={"project_id": pid, "confirm_shared": True})
    assert accepted.get_json()["row"]["project_id"] == pid
