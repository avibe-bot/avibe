"""Devices page full Health clear route and health_history owner flag."""

from __future__ import annotations

import pytest

from storage import device_health_registry as registry, mobile_store
from storage.mobile_store import MobileStore, mobile_store_path
from tests.test_device_health_cleanup import code_for, phone
from tests.test_instance_device_registry import ORIGIN, client, install, listing, login, sign_out  # noqa: F401
from tests.test_mobile_health import upload_payload
from tests.ui_server_test_helpers import csrf_headers
from vibe import authorization, ui_server

LOCAL_ORIGIN = "http://127.0.0.1:5123"


def _seed_linked_health_with_history(install):
    """Link one owner iPhone with synced history and a second queued request/pairing."""
    install.remote_access.vibe_cloud.instance_secret = "fixture-runtime-credential"
    install.save()
    store = MobileStore()
    cookie, viewer, target = phone(install, "owner-iphone")
    identity, payload = code_for(store, viewer)
    paired = registry.pair(store, payload, identity)
    mid = paired["device_id"]
    device = store.authenticate(paired["credential"], identity)
    store.upload(device, upload_payload(names=("steps",)))
    # Cancel initial setup request so a second pending request + pairing code can coexist.
    with store.transaction() as conn:
        setup_id = conn.execute("SELECT id FROM requests WHERE device_id=?", (mid,)).fetchone()[0]
    store.cancel_request(setup_id)
    pending_req, _ = store.create_request("health.refresh", identity, names=["steps"])
    return store, cookie, target, mid, pending_req["id"]


def _store_counts(store: MobileStore) -> dict[str, int]:
    with store.transaction() as conn:
        return {
            "active_devices": conn.execute("SELECT count(*) FROM devices WHERE revoked_at IS NULL").fetchone()[0],
            "health_days": conn.execute("SELECT count(*) FROM health_days").fetchone()[0],
            "metric_sync": conn.execute("SELECT count(*) FROM metric_sync").fetchone()[0],
            "open_requests": conn.execute("SELECT count(*) FROM requests WHERE state IN ('queued','claimed')").fetchone()[0],
            "pairings": conn.execute("SELECT count(*) FROM pairings").fetchone()[0],
            "devices_revoke_audits": conn.execute(
                "SELECT count(*) FROM accesses WHERE operation='health.revoke' AND caller='devices'"
            ).fetchone()[0],
        }


@pytest.mark.parametrize("via", ["remote", "loopback"])
def test_owner_can_clear_all_health_history_and_pairings(install, monkeypatch, via):
    store, cookie, target, _mid, _pending_id = _seed_linked_health_with_history(install)
    published = []
    monkeypatch.setattr(mobile_store, "publish_mobile_schedule_changed", lambda: published.append(True))

    browser, origin = (client(cookie), ORIGIN) if via == "remote" else (ui_server.app.test_client(), LOCAL_ORIGIN)
    before = listing(browser, origin)
    assert before["health_history"] is True
    row = next(r for r in before["mine"] if r["id"] == target)
    assert any(f["kind"] == "health" and f["on"] for f in row["functions"])

    response = browser.post("/api/devices/health/clear", base_url=origin, headers=csrf_headers(browser, origin), json={})
    assert response.status_code == 200, response.get_json()
    assert response.get_json() == {"ok": True, "purged": True}
    assert response.headers.get("Cache-Control") == "no-store"
    assert published == [True]

    counts = _store_counts(store)
    assert counts["active_devices"] == 0
    assert counts["health_days"] == 0
    assert counts["metric_sync"] == 0
    assert counts["open_requests"] == 0
    assert counts["pairings"] == 0
    assert counts["devices_revoke_audits"] == 1

    after = listing(browser, origin)
    assert after["health_history"] is False
    row_after = next(r for r in after["mine"] if r["id"] == target)
    assert not any(f["kind"] == "health" for f in row_after["functions"])


def test_member_guest_and_delegated_callers_are_refused(install, monkeypatch):
    store, cookie, _target, _mid, _pending_id = _seed_linked_health_with_history(install)
    before_counts = _store_counts(store)

    # Member is refused and does not receive health_history in GET /api/devices.
    member = client(login(install, "member", "member"))
    member_list = listing(member)
    assert "health_history" not in member_list
    member_resp = member.post("/api/devices/health/clear", base_url=ORIGIN, headers=csrf_headers(member, ORIGIN), json={})
    assert member_resp.status_code == 403

    # Unauthenticated remote guest is refused.
    guest = ui_server.app.test_client()
    guest_resp = guest.post("/api/devices/health/clear", base_url=ORIGIN, headers={"Origin": ORIGIN}, json={})
    assert guest_resp.status_code == 401

    # Delegated / agent callers are refused even from loopback or owner session.
    local = ui_server.app.test_client()
    local_hdrs = csrf_headers(local, LOCAL_ORIGIN)
    for extra in ({"X-Avibe-Delegated-Caller": "1"}, {"X-Vibe-Delegated-Change": "1"}):
        denied = local.post("/api/devices/health/clear", base_url=LOCAL_ORIGIN, headers={**local_hdrs, **extra}, json={})
        assert denied.status_code == 403

    with monkeypatch.context() as m:
        m.setattr(authorization, "current_invocation_authority", lambda: object())
        denied = local.post("/api/devices/health/clear", base_url=LOCAL_ORIGIN, headers=local_hdrs, json={})
        assert denied.status_code == 403

    # Missing Origin and invalid CSRF are refused.
    owner = client(cookie)
    owner_hdrs = csrf_headers(owner, ORIGIN)
    assert owner.post("/api/devices/health/clear", base_url=ORIGIN, headers={ui_server.CSRF_HEADER_NAME: owner_hdrs[ui_server.CSRF_HEADER_NAME]}, json={}).status_code == 403
    assert owner.post("/api/devices/health/clear", base_url=ORIGIN, headers={**owner_hdrs, ui_server.CSRF_HEADER_NAME: "wrong"}, json={}).status_code == 403

    # A revoked owner browser session is refused even if its cookie was signed.
    from sqlalchemy import update
    from storage.db import get_cached_sqlite_engine
    from storage.models import remote_device_sessions as sessions
    from vibe import remote_access

    sid = remote_access.parse_session_identity(install, cookie)["browser_session_id"]
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(update(sessions).where(sessions.c.session_id == sid).values(cookie_exp=0))
    revoked_resp = owner.post("/api/devices/health/clear", base_url=ORIGIN, headers=owner_hdrs, json={})
    assert revoked_resp.status_code == 403
    assert revoked_resp.get_json()["error"] == "session_revoked"

    # Nothing was purged by any refused caller.
    assert _store_counts(store) == before_counts


def test_targeted_health_revoke_keeps_history_until_clear(install):
    store, cookie, target, _mid, _pending_id = _seed_linked_health_with_history(install)
    owner = client(cookie)

    # Targeted revoke ends this phone's link but keeps synced history.
    revoke = sign_out(owner, target + "/health/revoke")
    assert revoke.status_code == 200, revoke.get_json()
    counts_after_revoke = _store_counts(store)
    assert counts_after_revoke["active_devices"] == 0
    assert counts_after_revoke["health_days"] > 0

    # GET /api/devices still tells the owner that Health history exists with no phone linked.
    mid_list = listing(owner)
    assert mid_list["health_history"] is True
    assert mid_list["unlinked_health"] == []
    row = next(r for r in mid_list["mine"] if r["id"] == target)
    assert not any(f["kind"] == "health" for f in row["functions"])

    # Clear removes the kept history and flips health_history to False.
    clear = owner.post("/api/devices/health/clear", base_url=ORIGIN, headers=csrf_headers(owner, ORIGIN), json={})
    assert clear.status_code == 200, clear.get_json()
    assert _store_counts(store)["health_days"] == 0
    assert listing(owner)["health_history"] is False


def test_maintenance_admin_with_owner_role_cannot_see_or_clear_health_history(install):
    from tests.test_remote_access_vibe_cloud import _session_claims
    from vibe import remote_access

    store, _cookie, _target, _mid, _pending_id = _seed_linked_health_with_history(install)
    before_counts = _store_counts(store)

    # An email-granted maintenance administrator holds role="owner" without owning Health.
    claims = {**_session_claims(install, role="owner"), "vibe_instance_access_source": "email"}
    admin_cookie = remote_access.make_session_cookie(
        install,
        "admin@test.invalid",
        "admin",
        session_claims=claims,
        device_headers={"User-Agent": "Mozilla/5.0 (Macintosh) Chrome/131.0 Safari/537.36"},
    )
    admin = client(admin_cookie)
    assert listing(admin)["health_history"] is False
    denied = admin.post("/api/devices/health/clear", base_url=ORIGIN, headers=csrf_headers(admin, ORIGIN), json={})
    assert denied.status_code == 403
    assert denied.get_json()["error"] == "device_access_forbidden"
    assert _store_counts(store) == before_counts


def test_absent_mobile_store_reports_false_and_clear_does_not_create_store(install):
    install.remote_access.vibe_cloud.instance_secret = "fixture-runtime-credential"
    install.save()
    owner = client(login(install, "owner", "owner"))
    assert not mobile_store_path().exists()
    assert listing(owner)["health_history"] is False
    assert not mobile_store_path().exists()

    clear = owner.post("/api/devices/health/clear", base_url=ORIGIN, headers=csrf_headers(owner, ORIGIN), json={})
    assert clear.status_code == 200
    assert clear.get_json() == {"ok": True, "purged": True}
    assert not mobile_store_path().exists()


def test_clear_uses_shared_mobile_health_authority_when_present(install, monkeypatch):
    import sys
    from types import ModuleType
    from core.mobile_health_contract import MobileError

    store, _cookie, _target, _mid, _pending_id = _seed_linked_health_with_history(install)
    before_counts = _store_counts(store)
    seen = []

    fake_module = ModuleType("core.mobile_health_authority")

    def fake_require(context):
        seen.append(context)
        raise MobileError("health_owner_session_required", 403)

    fake_module.require_health_authority = fake_require
    monkeypatch.setitem(sys.modules, "core.mobile_health_authority", fake_module)

    local = ui_server.app.test_client()
    denied = local.post("/api/devices/health/clear", base_url=LOCAL_ORIGIN, headers=csrf_headers(local, LOCAL_ORIGIN), json={})
    assert denied.status_code == 403
    assert denied.get_json()["error"] == "health_owner_session_required"
    assert len(seen) == 1 and seen[0] is not None
    assert _store_counts(store) == before_counts


@pytest.mark.parametrize("via", ["loopback", "remote"])
def test_owner_can_clear_when_cloud_is_unreachable(install, monkeypatch, via):
    from vibe import permissions

    store, cookie, _target, _mid, _pending_id = _seed_linked_health_with_history(install)
    monkeypatch.setattr(
        permissions,
        "get_current_permissions",
        lambda *_: (_ for _ in ()).throw(permissions.PermissionsError("offline")),
    )

    browser, origin = (client(cookie), ORIGIN) if via == "remote" else (ui_server.app.test_client(), LOCAL_ORIGIN)
    assert listing(browser, origin)["health_history"] is True
    response = browser.post("/api/devices/health/clear", base_url=origin, headers=csrf_headers(browser, origin), json={})
    assert response.status_code == 200, response.get_json()
    assert response.get_json() == {"ok": True, "purged": True}
    counts = _store_counts(store)
    assert counts["active_devices"] == 0 and counts["health_days"] == 0 and counts["pairings"] == 0
    assert listing(browser, origin)["health_history"] is False


def test_maintenance_admin_is_still_refused_when_cloud_is_unreachable(install, monkeypatch):
    from tests.test_remote_access_vibe_cloud import _session_claims
    from vibe import permissions, remote_access

    store, _cookie, _target, _mid, _pending_id = _seed_linked_health_with_history(install)
    before_counts = _store_counts(store)
    monkeypatch.setattr(
        permissions,
        "get_current_permissions",
        lambda *_: (_ for _ in ()).throw(permissions.PermissionsError("offline")),
    )
    claims = {**_session_claims(install, role="owner"), "vibe_instance_access_source": "email"}
    admin = client(remote_access.make_session_cookie(install, "admin@test.invalid", "admin", session_claims=claims))
    assert listing(admin)["health_history"] is False
    denied = admin.post("/api/devices/health/clear", base_url=ORIGIN, headers=csrf_headers(admin, ORIGIN), json={})
    assert denied.status_code == 403
    assert denied.get_json()["error"] == "device_access_forbidden"
    assert _store_counts(store) == before_counts


@pytest.mark.parametrize("caller_kind", ["member", "guest", "maintenance_admin", "delegated_header", "bad_csrf"])
def test_refusal_responses_are_identical_with_and_without_health_data(install, caller_kind):
    from tests.test_remote_access_vibe_cloud import _session_claims
    from vibe import remote_access

    def invoke():
        if caller_kind == "member":
            c = client(login(install, "member", "member"))
            return c.post("/api/devices/health/clear", base_url=ORIGIN, headers=csrf_headers(c, ORIGIN), json={})
        if caller_kind == "guest":
            c = ui_server.app.test_client()
            return c.post("/api/devices/health/clear", base_url=ORIGIN, headers={"Origin": ORIGIN}, json={})
        if caller_kind == "maintenance_admin":
            claims = {**_session_claims(install, role="owner"), "vibe_instance_access_source": "email"}
            c = client(remote_access.make_session_cookie(install, "admin@test.invalid", "admin", session_claims=claims))
            return c.post("/api/devices/health/clear", base_url=ORIGIN, headers=csrf_headers(c, ORIGIN), json={})
        if caller_kind == "delegated_header":
            c = ui_server.app.test_client()
            return c.post(
                "/api/devices/health/clear",
                base_url=LOCAL_ORIGIN,
                headers={**csrf_headers(c, LOCAL_ORIGIN), "X-Avibe-Delegated-Caller": "1"},
                json={},
            )
        c = client(login(install, "owner", "owner"))
        hdrs = csrf_headers(c, ORIGIN)
        return c.post("/api/devices/health/clear", base_url=ORIGIN, headers={**hdrs, ui_server.CSRF_HEADER_NAME: "wrong"}, json={})

    # Without any mobile store / Health data on disk:
    assert not mobile_store_path().exists()
    without_data = invoke()
    assert not mobile_store_path().exists()

    # With synced Health history and linked phone:
    store, _cookie, _target, _mid, _pending_id = _seed_linked_health_with_history(install)
    before_counts = _store_counts(store)
    with_data = invoke()
    assert _store_counts(store) == before_counts

    assert (with_data.status_code, with_data.get_json()) == (without_data.status_code, without_data.get_json())
    assert with_data.status_code in (401, 403)
