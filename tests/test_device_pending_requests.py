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


def test_pending_schedule_requests_http_route_owner_and_non_owner(monkeypatch):
    """Real HTTP route test for GET /api/devices/requests/pending (owner, non-owner, direct loopback)."""
    import hashlib
    import secrets
    import time
    from types import SimpleNamespace

    from core.handlers import device_schedule
    from storage import device_channel_registry as links, device_cutover as cut, device_request_store as queue
    from storage.models import remote_device_sessions, state_meta
    from tests.device_channel_fixture import accept_instance_account
    from tests.fixtures.device_serving_origin import serving_paired_origin
    from tests.test_device_health_clear import remember_owner
    from tests.test_instance_device_registry import ORIGIN, client, login, mock_device_access
    from tests.test_remote_access_vibe_cloud import _config
    from vibe import permissions, remote_access, ui_server
    from vibe.account_session_revoke import pairing_epoch

    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    cfg = _config()
    cfg.remote_access.vibe_cloud.instance_secret = "test-instance-secret"
    cfg.remote_access.vibe_cloud.instance_kind = "personal"
    monkeypatch.setattr(
        permissions,
        "_get_current_permissions",
        lambda *_: SimpleNamespace(
            source="live",
            projection={
                "instance": {"id": cfg.remote_access.vibe_cloud.instance_id},
                "access": {"owner": {"email": "owner@test.invalid"}},
            },
        ),
    )
    cfg.save()

    binding = remote_access.device_binding(cfg)
    instance_id = cfg.remote_access.vibe_cloud.instance_id
    epoch = pairing_epoch(cfg)
    assert epoch

    with serving_paired_origin(monkeypatch, cfg):
        owner_cookie = login(cfg, "owner", "owner")
        member_cookie = login(cfg, "member", "viewer")
        mock_device_access(monkeypatch, {"owner": ("owner", "owner"), "member": ("viewer", "email")})
        accept_instance_account(instance_id, "owner", "owner")
        assert client(owner_cookie).get("/api/session", base_url=ORIGIN).status_code == 200

        now_int = int(time.time())
        link_epoch = secrets.token_hex(16)
        device_id = "dev_http_route_test"
        with get_cached_sqlite_engine().begin() as db:
            import json as _json

            db.execute(
                agent_sessions.insert().values(
                    id="ses_http_test",
                    title="奶酪包路由测试",
                    agent_backend="fixture",
                    agent_variant="default",
                    session_anchor="ses_http_test",
                    native_session_id="ses_http_test",
                    status="active",
                    metadata_json="{}",
                    created_at="2026-01-01T00:00:00Z",
                    updated_at="2026-01-01T00:00:00Z",
                )
            )

            db.execute(
                links.links.insert().values(
                    device_id=device_id,
                    instance_id=instance_id,
                    pairing_epoch=epoch,
                    binding=binding,
                    subject="owner",
                    epoch=link_epoch,
                    credential_hash=hashlib.sha256(b"test-token").hexdigest(),
                    last_seen=now_int,
                    revoked_at=None,
                    manifest=_json.dumps({"capabilities": {"alarm": {}, "reminder": {}}}),
                    display_name="iPhone 17 Pro",
                    grant_revision=1,
                )
            )
            # Mark owner's remote session on this device_id so direct-loopback owner owns the link too.
            db.execute(
                remote_device_sessions.update()
                .where(remote_device_sessions.c.subject == "owner")
                .values(device_id=device_id)
            )
            store = cut.open_paired_source(db).mobile_store(create=True)
            identity = queue.install(store)
            db.execute(
                state_meta.insert().values(
                    key=device_schedule._QUEUE_KEY,
                    value_json=_json.dumps(identity),
                    updated_at=queue._instant(time.time()),
                )
            )
            with store.transaction() as private:
                target = queue.Target(
                    epoch=link_epoch,
                    device_id=device_id,
                    name="iPhone 17 Pro",
                    instance=instance_id,
                    subject="owner",
                    grant_revision=1,
                    binding=binding,
                )
                req, _ = queue.create(
                    private,
                    target,
                    "alarm.create",
                    {
                        "title": "HTTP Route Alarm",
                        "fire_at": (datetime.now(timezone.utc) + timedelta(minutes=45))
                        .isoformat(timespec="milliseconds")
                        .replace("+00:00", "Z"),
                        "time_zone": "Asia/Shanghai",
                    },
                    "ses_http_test",
                    time.time(),
                )
                req_id = req["id"]

        # 1. Remote owner viewer succeeds with 200 and sees the pending alarm.
        owner_resp = client(owner_cookie).get("/api/devices/requests/pending", base_url=ORIGIN)
        assert owner_resp.status_code == 200, owner_resp.get_data(as_text=True)
        assert "no-store" in (owner_resp.headers.get("Cache-Control") or "")
        owner_items = owner_resp.get_json()["requests"]
        assert [item["id"] for item in owner_items] == [req_id], f"owner_resp={owner_items}"
        assert owner_items[0]["title"] == "HTTP Route Alarm"

        # 2. Remote non-owner viewer succeeds with 200 and NEVER sees the owner's device request.
        member_resp = client(member_cookie).get("/api/devices/requests/pending", base_url=ORIGIN)
        assert member_resp.status_code == 200, member_resp.get_data(as_text=True)
        assert "no-store" in (member_resp.headers.get("Cache-Control") or "")
        assert member_resp.get_json() == {"requests": []}

        # 3a. Cold direct loopback (no remembered owner yet) succeeds with 200 and no-store (never 500).
        local = ui_server.app.test_client()
        cold_loopback = local.get("/api/devices/requests/pending", base_url="http://127.0.0.1:5123")
        assert cold_loopback.status_code == 200, cold_loopback.get_data(as_text=True)
        assert "no-store" in (cold_loopback.headers.get("Cache-Control") or "")
        assert cold_loopback.get_json() == {"requests": []}

        # 3b. Direct loopback owner with remembered owner projection returns the pending alarm.
        remember_owner(cfg)
        loopback_resp = local.get("/api/devices/requests/pending", base_url="http://127.0.0.1:5123")
        assert loopback_resp.status_code == 200, loopback_resp.get_data(as_text=True)
        assert "no-store" in (loopback_resp.headers.get("Cache-Control") or "")
        assert [item["id"] for item in loopback_resp.get_json()["requests"]] == [req_id]
