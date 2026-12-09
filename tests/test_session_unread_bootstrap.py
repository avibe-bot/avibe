"""Focused tests for session_unread_summary and /api/sessions/<id>/bootstrap unread fields."""

from __future__ import annotations

from storage import messages_service, project_access_service, workbench_sessions_service
from storage.db import create_sqlite_engine
from tests.test_ui_project_access import (
    REMOTE_ORIGIN,
    REMOTE_PEER,
    _get,
    _intent,
    _remote_client,
    _setup_state,
    csrf_headers,
)
from vibe import api, ui_server


def test_session_unread_summary_matches_badge_count_and_tracks_earliest_outside_tail(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(
        api,
        "get_vibe_agents",
        lambda **kwargs: {"agents": [], "default_agent_name": None},
    )
    config, ids = _setup_state(tmp_path)
    sid = ids["session_a"]
    scope_id = project_access_service.project_scope_id(ids["project_a"])
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        # Clear any seed unread rows from _setup_state first.
        messages_service.mark_session_read(conn, sid)
        # Read baseline + user prompt + hidden process rows (must never count as unread).
        read_msg = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id=sid,
            platform="avibe",
            author="agent",
            message_type="result",
            text="earlier read reply",
        )
        messages_service.mark_session_read(conn, sid, until_message_id=read_msg["id"])
        messages_service.append(
            conn,
            scope_id=scope_id,
            session_id=sid,
            platform="avibe",
            author="user",
            message_type="user",
            text="user prompt",
        )
        messages_service.append(
            conn,
            scope_id=scope_id,
            session_id=sid,
            platform="avibe",
            author="agent",
            message_type="assistant",
            text="hidden narration",
        )
        # Non-avibe platform unread must not count toward avibe workbench badge/bootstrap.
        messages_service.append(
            conn,
            scope_id=scope_id,
            session_id=sid,
            platform="slack",
            author="agent",
            message_type="result",
            text="slack reply",
        )

        # 62 unread avibe agent replies (> 50-row bootstrap tail window).
        unread_ids: list[str] = []
        for idx in range(62):
            row = messages_service.append(
                conn,
                scope_id=scope_id,
                session_id=sid,
                platform="avibe",
                author="agent",
                message_type="result",
                text=f"unread reply {idx + 1}",
            )
            unread_ids.append(row["id"])

        badge = messages_service.unread_counts_by_session(conn, platform="avibe")
        summary = messages_service.session_unread_summary(conn, sid, platform="avibe")

    assert badge.get(sid) == 62
    assert summary == {
        "unread_count": badge[sid],
        "first_unread_message_id": unread_ids[0],
    }

    # Bootstrap returns the newest 50 rows, yet still reports all 62 unread and the earliest id.
    client = ui_server.app.test_client()
    boot = client.get(f"/api/sessions/{sid}/bootstrap", base_url="http://localhost")
    assert boot.status_code == 200
    payload = boot.get_json()
    assert len(payload["messages"]) == 50
    assert unread_ids[0] not in {m["id"] for m in payload["messages"]}
    assert payload["unread_count"] == 62
    assert payload["first_unread_message_id"] == unread_ids[0]

    # Mark read clears subsequent bootstrap unread summary.
    owner = _remote_client(config, role="owner", email="owner@example.com")
    mark = owner.post(
        f"/api/sessions/{sid}/mark-read",
        json={},
        base_url=REMOTE_ORIGIN,
        environ_base=REMOTE_PEER,
        headers=csrf_headers(owner, REMOTE_ORIGIN),
    )
    assert mark.status_code == 200
    boot_after = _get(owner, f"/api/sessions/{sid}/bootstrap").get_json()
    assert boot_after["unread_count"] == 0
    assert boot_after["first_unread_message_id"] is None

    # Archived sessions report 0 / None even if unread rows are present.
    with engine.begin() as conn:
        messages_service.append(
            conn,
            scope_id=scope_id,
            session_id=sid,
            platform="avibe",
            author="agent",
            message_type="result",
            text="after mark-read before archive",
        )
        workbench_sessions_service.archive_session(conn, sid)
        archived_summary = messages_service.session_unread_summary(conn, sid, platform="avibe")
    assert archived_summary == {"unread_count": 0, "first_unread_message_id": None}
    engine.dispose()


def test_bootstrap_omits_unread_boundary_for_non_owner_viewer(monkeypatch, tmp_path) -> None:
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
        messages_service.mark_session_read(conn, ids["session_a"])
        first_unread = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id=ids["session_a"],
            platform="avibe",
            author="agent",
            message_type="result",
            text="owner unread 1",
        )
        messages_service.append(
            conn,
            scope_id=scope_id,
            session_id=ids["session_a"],
            platform="avibe",
            author="agent",
            message_type="result",
            text="owner unread 2",
        )

    monkeypatch.setattr(
        api,
        "get_vibe_agents",
        lambda **kwargs: {"agents": [], "default_agent_name": None},
    )

    viewer = _remote_client(config, role="viewer", email="alice@example.com")
    viewer_resp = _get(viewer, f"/api/sessions/{ids['session_a']}/bootstrap")
    assert viewer_resp.status_code == 200
    viewer_payload = viewer_resp.get_json()
    assert viewer_payload["capabilities"] == {"can_chat": False}
    assert viewer_payload["unread_count"] == 0
    assert viewer_payload["first_unread_message_id"] is None

    owner = _remote_client(config, role="owner", email="owner@example.com")
    owner_resp = _get(owner, f"/api/sessions/{ids['session_a']}/bootstrap")
    assert owner_resp.status_code == 200
    owner_payload = owner_resp.get_json()
    assert owner_payload["capabilities"] == {"can_chat": True}
    assert owner_payload["unread_count"] == 2
    assert owner_payload["first_unread_message_id"] == first_unread["id"]
    engine.dispose()
