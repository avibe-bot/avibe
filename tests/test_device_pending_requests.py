"""Tests for read-only pending device schedule requests projection & SSE wake."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from core import device_channel_release, inbox_events
from core.handlers import device_schedule, devices
from storage import device_pending_requests
from storage.db import get_cached_sqlite_engine
from storage.models import agent_sessions, device_function_settings
from tests.fixtures.device_fresh_paired import fresh_paired_home  # noqa: F401
from tests.test_device_channel_schedule_flow import flow  # noqa: F401
from tests.test_device_channel_service import enrollment  # noqa: F401
from tests.test_device_link_read_proof import channel  # noqa: F401
from vibe.authorization import AuthorizationContext, http_authorization_policy, required_workbench_event_role


def _future_iso(minutes: int = 30) -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()


def test_pending_schedule_requests_list_scoping_and_filtering(flow, monkeypatch):
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    ctx, _proof, _provider, _post = flow
    with get_cached_sqlite_engine().begin() as db:
        db.execute(
            agent_sessions.update()
            .where(agent_sessions.c.id == "source")
            .values(title="奶酪包测试会话")
        )

    events_seen = []
    sub_id = inbox_events.bus.subscribe_callback(lambda ev, data: events_seen.append((ev, data)))
    try:
        alarm_res = devices.create_request(
            ctx,
            "alarm.create",
            {"title": "早起闹钟", "at": _future_iso(45)},
        )
        second_res = devices.create_request(
            ctx,
            "alarm.create",
            {"title": "午休闹钟", "at": _future_iso(60)},
        )
    finally:
        inbox_events.bus.unsubscribe(sub_id)

    assert any(ev == inbox_events.DEVICE_REQUESTS_UPDATED_EVENT for ev, _ in events_seen)

    alarm_id = alarm_res["request"]["id"]
    second_id = second_res["request"]["id"]
    with devices._preflight_read() as conn:
        viewer_owner = ("binding", "person", True, None)
        owner_ctx = AuthorizationContext(
            instance_role="owner",
            subject="person",
            email="owner@example.com",
            instance_id="instance",
            is_remote=True,
        )
        items = device_pending_requests.list_pending(
            conn, viewer_owner, owner_ctx, "instance", "owner@example.com", pairing_epoch="epoch"
        )
        assert [i["id"] for i in items] == [second_id, alarm_id]
        assert items[0]["kind"] == "alarm"
        assert items[0]["title"] == "午休闹钟"
        assert items[0]["time_zone"] == "UTC"
        assert items[0]["session"] is not None
        assert items[0]["session"]["id"] == "source"
        assert items[0]["session"]["title"] == "奶酪包测试会话"
        assert items[1]["kind"] == "alarm"
        assert items[1]["title"] == "早起闹钟"

        # Another account (different subject) NEVER sees the owner's device pending requests.
        other_viewer = ("binding", "other-person", False, None)
        other_ctx = AuthorizationContext(
            instance_role="viewer",
            subject="other-person",
            email="other@example.com",
            instance_id="instance",
            is_remote=True,
        )
        assert (
            device_pending_requests.list_pending(
                conn, other_viewer, other_ctx, "instance", None, pairing_epoch="epoch"
            )
            == []
        )

    # Canceling one removes it immediately from pending list.
    devices.cancel_request(ctx, alarm_id)
    with devices._preflight_read() as conn:
        items_after_cancel = device_pending_requests.list_pending(
            conn, viewer_owner, owner_ctx, "instance", "owner@example.com", pairing_epoch="epoch"
        )
        assert [i["id"] for i in items_after_cancel] == [second_id]

    # Turning schedule switch off hides remaining pending creates immediately.
    with get_cached_sqlite_engine().begin() as db:
        device_id = items_after_cancel[0]["device_id"]
        db.execute(
            device_function_settings.insert().values(
                binding="binding",
                subject="person",
                device_id=device_id,
                schedule_on=0,
            )
        )
    with devices._preflight_read() as conn:
        assert (
            device_pending_requests.list_pending(
                conn, viewer_owner, owner_ctx, "instance", "owner@example.com", pairing_epoch="epoch"
            )
            == []
        )


def test_pending_schedule_requests_auth_policy_and_sse_role():
    policy = http_authorization_policy("GET", "/api/devices/requests/pending")
    assert policy.minimum_role == "viewer"
    assert required_workbench_event_role(inbox_events.DEVICE_REQUESTS_UPDATED_EVENT) == "viewer"
