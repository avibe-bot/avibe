"""Empty topics created immediately on `+`: private to creator, reusable, silently discarded when untouched."""
from __future__ import annotations

import json

from storage import empty_topic, message_deliveries, projects_service, topic_list_setting
from storage.db import get_cached_sqlite_engine
from tests.test_core_services_sessions import isolated_state  # noqa: F401
from tests.test_member_management_parity import management_http  # noqa: F401
from vibe.authorization import AuthorizationContext
from vibe.ui_server import _workbench_event_visible_to_context, _workbench_payload_for_delivery


def _enable_topics_and_project(tmp_path):
    from core.bots import BotService

    with BotService() as service:
        service.ensure_main_bot()
    with get_cached_sqlite_engine().begin() as conn:
        topic_list_setting.update_settings(conn, {"enabled": True})
        workdir = tmp_path / "proj"
        workdir.mkdir(exist_ok=True)
        project = projects_service.create_project(conn, str(workdir))
        return project["id"]


def test_empty_partner_and_agent_topics_are_private_reusable_and_discarded_when_untouched(
    management_http, monkeypatch, tmp_path
):
    from vibe.sse_broker import broker

    pid = _enable_topics_and_project(tmp_path)
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(broker, "publish", lambda kind, data: events.append((kind, data)))

    owner = management_http("owner")
    member = management_http("member")
    viewer = management_http("viewer")

    # 1. Owner opens an empty partner topic in the Project with reuse_empty=True.
    created = owner("POST", "/api/sessions", payload={"partner": "main", "project_id": pid, "reuse_empty": True})
    assert created.status_code == 201
    sid = created.get_json()["id"]

    # SSE created event is scoped to the creator only; other Manager and Viewer do not receive it.
    assert events and events[-1][0] == "session.activity"
    raw_sse = json.dumps({"type": "session.activity", "data": events[-1][1]})
    owner_ctx = AuthorizationContext(instance_role="owner", subject="owner", is_remote=True)
    member_ctx = AuthorizationContext(instance_role="member", subject="member", is_remote=True)
    viewer_ctx = AuthorizationContext(instance_role="viewer", subject="viewer", is_remote=True)
    assert _workbench_event_visible_to_context(owner_ctx, "session.activity", raw_sse) is True
    assert _workbench_event_visible_to_context(member_ctx, "session.activity", raw_sse) is False
    assert _workbench_event_visible_to_context(viewer_ctx, "session.activity", raw_sse) is False
    delivered = json.loads(_workbench_payload_for_delivery(owner_ctx, "session.activity", raw_sse))
    assert "only_user_key" not in delivered["data"]

    # Visible in creator's topic list & GET /api/sessions/<id>, hidden from other Manager and Viewer.
    assert any(r["id"] == sid for r in owner("GET", f"/api/topic-list?open={pid}:30").get_json()["open"][pid]["rows"])
    assert owner("GET", f"/api/sessions/{sid}").status_code == 200
    assert not any(r["id"] == sid for r in member("GET", f"/api/topic-list?open={pid}:30").get_json()["open"][pid]["rows"])
    assert member("GET", f"/api/sessions/{sid}").status_code == 404
    assert not any(r["id"] == sid for r in viewer("GET", f"/api/topic-list?open={pid}:30").get_json()["open"][pid]["rows"])
    assert viewer("GET", f"/api/sessions/{sid}").status_code == 404

    # 2. Next `+` for the exact same (partner, project) reuses the leftover empty topic instead of duplicating it.
    again = owner("POST", "/api/sessions", payload={"partner": "main", "project_id": pid, "reuse_empty": True})
    assert again.status_code == 201 and again.get_json()["id"] == sid

    # A different place (root, no project) creates a distinct empty topic.
    root_topic = owner("POST", "/api/sessions", payload={"partner": "main", "project_id": None, "reuse_empty": True})
    assert root_topic.status_code == 201 and root_topic.get_json()["id"] != sid

    # 3. Another user cannot see or discard Owner's empty topic; Owner leaving untouched deletes it silently.
    assert member("DELETE", f"/api/sessions/{sid}/empty").status_code == 404
    assert owner("GET", f"/api/sessions/{sid}").status_code == 200

    disc = owner("DELETE", f"/api/sessions/{sid}/empty")
    assert disc.status_code == 200 and disc.get_json() == {"ok": True, "deleted": True}
    assert owner("GET", f"/api/sessions/{sid}").status_code == 404
    # Second discard sees the row is already gone (404).
    assert owner("DELETE", f"/api/sessions/{sid}/empty").status_code == 404

    # Temporary Agent chat in Project: same reuse + private + discard behavior, and client cannot spoof opened_empty_by.
    agent_chat = owner(
        "POST",
        "/api/sessions",
        payload={"project_id": pid, "reuse_empty": True, "metadata": {"opened_empty_by": "remote:someone-else"}},
    )
    assert agent_chat.status_code == 201
    aid = agent_chat.get_json()["id"]
    assert member("GET", f"/api/sessions/{aid}").status_code == 404
    assert owner("POST", "/api/sessions", payload={"project_id": pid, "reuse_empty": True}).get_json()["id"] == aid
    assert owner("DELETE", f"/api/sessions/{aid}/empty").get_json() == {"ok": True, "deleted": True}


def test_draft_edit_or_message_keeps_topic_and_promotes_visibility(management_http, monkeypatch, tmp_path):
    from vibe.sse_broker import broker

    pid = _enable_topics_and_project(tmp_path)
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(broker, "publish", lambda kind, data: events.append((kind, data)))

    owner = management_http("owner")
    member = management_http("member")

    # 1. Unsent draft keeps the empty topic alive on discard, while STILL hiding it from others.
    r1 = owner("POST", "/api/sessions", payload={"partner": "main", "project_id": pid, "reuse_empty": True})
    sid_draft = r1.get_json()["id"]
    with get_cached_sqlite_engine().begin() as conn:
        message_deliveries.set_draft(conn, sid_draft, "half written thought")
    assert owner("DELETE", f"/api/sessions/{sid_draft}/empty").get_json() == {"ok": True, "deleted": False}
    assert member("GET", f"/api/sessions/{sid_draft}").status_code == 404
    # Because it has a draft, next `+` opens a fresh topic rather than hijacking the drafted one.
    r2 = owner("POST", "/api/sessions", payload={"partner": "main", "project_id": pid, "reuse_empty": True})
    sid_edit = r2.get_json()["id"]
    assert sid_edit != sid_draft

    # 2. Explicit setting (PATCH title / pin) clears opened_empty_by, notifies others, and prevents empty discard.
    events.clear()
    patched = owner("PATCH", f"/api/sessions/{sid_edit}", payload={"title": "Named early"})
    assert patched.status_code == 200
    assert member("GET", f"/api/sessions/{sid_edit}").status_code == 200
    assert owner("DELETE", f"/api/sessions/{sid_edit}/empty").get_json() == {"ok": True, "deleted": False}
    assert any(k == "session.activity" and d.get("event") == "created" and "only_user_key" not in d for k, d in events)

    # 3. Direct message under way (mark_non_empty / delivery row) wins over discard_if_empty.
    r3 = owner("POST", "/api/sessions", payload={"project_id": pid, "reuse_empty": True})
    sid_msg = r3.get_json()["id"]
    with get_cached_sqlite_engine().begin() as conn:
        assert empty_topic.mark_non_empty(conn, sid_msg) is True
        assert empty_topic.mark_non_empty(conn, sid_msg) is False
    assert member("GET", f"/api/sessions/{sid_msg}").status_code == 200
    assert owner("DELETE", f"/api/sessions/{sid_msg}/empty").get_json() == {"ok": True, "deleted": False}
