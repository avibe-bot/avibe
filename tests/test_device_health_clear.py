"""Devices page full Health clear route and health_history owner flag."""

from __future__ import annotations

import pytest

from storage import device_health_registry as registry, mobile_store
from storage.mobile_store import MobileStore, mobile_store_path
from tests.test_device_health_cleanup import code_for, pair_health_install, phone
from tests.test_instance_device_registry import ORIGIN, client, install, listing, login, sign_out  # noqa: F401
from tests.test_mobile_health import upload_payload
from tests.ui_server_test_helpers import csrf_headers
from vibe import authorization, ui_server

LOCAL_ORIGIN = "http://127.0.0.1:5123"


@pytest.fixture(autouse=True)
def ready_binding(install, monkeypatch):
    pair_health_install(install, monkeypatch)


def _seed_linked_health_with_history(install):
    """Link one owner iPhone with synced history and a second queued request/pairing."""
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
        assert 'health_history' not in local.get('/api/devices', base_url=LOCAL_ORIGIN, headers=extra).get_json()
        denied = local.post("/api/devices/health/clear", base_url=LOCAL_ORIGIN, headers={**local_hdrs, **extra}, json={})
        assert denied.status_code == 403

    with monkeypatch.context() as m:
        m.setattr(authorization, "current_invocation_authority", lambda: object())
        assert 'health_history' not in listing(local, LOCAL_ORIGIN)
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
    assert 'health_history' not in listing(admin)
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


def test_clear_refuses_missing_authorization_context_before_health_admission(install, monkeypatch):
    store, _cookie, _target, _mid, _pending_id = _seed_linked_health_with_history(install)
    before_counts = _store_counts(store)
    local = ui_server.app.test_client()
    hdrs = csrf_headers(local, LOCAL_ORIGIN)
    monkeypatch.setattr(ui_server, "_request_authorization_context", lambda: None)
    denied = local.post("/api/devices/health/clear", base_url=LOCAL_ORIGIN, headers=hdrs, json={})
    assert denied.status_code == 403
    assert denied.get_json()['error'] == 'device_access_forbidden'
    assert _store_counts(store) == before_counts


def test_loopback_owner_can_clear_when_cloud_is_unreachable(install, monkeypatch):
    from vibe import permissions

    store, cookie, _target, _mid, _pending_id = _seed_linked_health_with_history(install)
    monkeypatch.setattr(
        permissions,
        "get_current_permissions",
        lambda *_: (_ for _ in ()).throw(permissions.PermissionsError("offline")),
    )

    browser, origin = ui_server.app.test_client(), LOCAL_ORIGIN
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
    assert 'health_history' not in listing(admin)
    denied = admin.post("/api/devices/health/clear", base_url=ORIGIN, headers=csrf_headers(admin, ORIGIN), json={})
    assert denied.status_code == 403
    assert denied.get_json()["error"] == "device_access_forbidden"
    assert _store_counts(store) == before_counts


@pytest.mark.parametrize('proof', ['offline', 'cached', 'wrong-instance', 'former-owner', 'email-only'])
def test_remote_history_and_clear_require_current_live_owner_before_private_io(install, monkeypatch, proof):
    from types import SimpleNamespace
    from core import mobile_health_authority
    from storage import device_catalog
    from vibe import permissions

    install.remote_access.vibe_cloud.instance_secret = 'fixture-runtime-credential'
    install.save()
    c = client(login(install, 'owner', 'owner'))
    headers = csrf_headers(c, ORIGIN)

    def cloud(config):
        if proof == 'offline':
            raise permissions.PermissionsError('offline')
        owner = {'email': 'owner@test.invalid'}
        if proof != 'email-only':
            owner['user_id'] = 'new-owner' if proof == 'former-owner' else 'owner'
        return SimpleNamespace(source='cache' if proof == 'cached' else 'live', projection={
            'instance': {'id': 'new-instance' if proof == 'wrong-instance' else config.remote_access.vibe_cloud.instance_id},
            'access': {'owner': owner},
        })

    def forbidden(*args, **kwargs):
        pytest.fail('unproven caller reached Health admission or private storage')

    responses = []
    for seeded in (False, True):
        if seeded:
            store, *_ = _seed_linked_health_with_history(install)
            before = _store_counts(store)
        with monkeypatch.context() as m:
            m.setattr(permissions, 'get_current_permissions', cloud)
            m.setattr(mobile_health_authority, 'require_health_authority', forbidden)
            m.setattr(mobile_store, 'mobile_store_path', forbidden)
            m.setattr(device_catalog, 'mobile_store_path', forbidden)
            data = listing(c)
            assert 'mine' in data and 'health_history' not in data and not data['unlinked_health']
            denied = c.post('/api/devices/health/clear', base_url=ORIGIN, headers=headers, json={})
            assert denied.status_code == 403 and denied.get_json() == {'error': 'device_access_forbidden'}
            responses.append(denied.content)
        if seeded:
            assert _store_counts(store) == before
    assert responses[0] == responses[1]


def test_new_live_owner_can_clear_history_retained_from_previous_owner(install, monkeypatch):
    from types import SimpleNamespace
    from vibe import permissions

    store, *_ = _seed_linked_health_with_history(install)
    c = client(login(install, 'successor', 'owner'))
    monkeypatch.setattr(permissions, '_get_current_permissions', lambda cfg: SimpleNamespace(source='live', projection={
        'instance': {'id': cfg.remote_access.vibe_cloud.instance_id}, 'access': {'owner': {'user_id': 'successor'}},
    }))
    assert listing(c)['health_history'] is True
    result = c.post('/api/devices/health/clear', base_url=ORIGIN, headers=csrf_headers(c, ORIGIN), json={})
    assert result.status_code == 200 and _store_counts(store)['health_days'] == 0


def test_former_owner_refusal_is_independent_of_owner_read_hint(install, monkeypatch):
    from types import SimpleNamespace
    from core.handlers import mobile_health
    from storage import mobile_read_proof
    from vibe import permissions, runtime

    store, cookie, *_ = _seed_linked_health_with_history(install)
    owner = 'next-owner'
    lookups = []

    def cloud(config):
        lookups.append(owner)
        return SimpleNamespace(source='live', projection={'instance': {'id': config.remote_access.vibe_cloud.instance_id},
                               'access': {'owner': {'user_id': owner, 'email': 'owner@test.invalid'}}})

    monkeypatch.setattr(permissions, '_get_current_permissions', cloud)
    c = client(cookie)
    headers = csrf_headers(c, ORIGIN)

    def refusal():
        lookups.clear()
        response = c.post('/api/devices/health/clear', base_url=ORIGIN, headers=headers, json={})
        assert response.status_code == 403 and response.get_json() == {'error': 'device_access_forbidden'}
        assert lookups == ['next-owner']
        return response.content

    path = mobile_store_path().with_name('owner-read-proof.v1')
    assert not path.exists()
    without = refusal()
    runtime.acquire_service_instance_lock()  # Fixture home only; never start a service.
    try:
        owner = 'owner'
        mobile_health.current_identity(store)  # Promote the real linked legacy phone before the service sweep.
        mobile_health.current_identity(store, service_sweep=True)
        assert mobile_read_proof._age(mobile_read_proof._slot()) is not None
        before = _store_counts(store)
        owner = 'next-owner'
        assert refusal() == without
        assert path.exists() and mobile_read_proof._slot() == {}  # The observation still revokes the old hint.
        assert refusal() == without
        assert _store_counts(store) == before
    finally:
        runtime.release_service_instance_lock()


@pytest.mark.parametrize('transition', ['logout', 're-pair'])
def test_session_or_pairing_changed_after_live_proof_cannot_clear(install, monkeypatch, transition):
    from core.handlers import mobile_health
    from storage import device_registry
    from storage.db import get_cached_sqlite_engine
    from vibe import remote_access
    import time

    store, cookie, *_ = _seed_linked_health_with_history(install)
    before = _store_counts(store)
    c = client(cookie)
    headers = csrf_headers(c, ORIGIN)
    sid = remote_access.parse_session_identity(install, cookie)['browser_session_id']
    verify = mobile_health.live_owner

    def verify_then_change(config):
        identity = verify(config)
        if transition == 'logout':
            with get_cached_sqlite_engine().begin() as conn:
                conn.exec_driver_sql('BEGIN IMMEDIATE')
                device_registry.revoke_sid(conn, sid, int(time.time()) + 300, int(time.time()))
        else:
            install.remote_access.vibe_cloud.instance_secret = 'new-test-issuer-pairing'
            install.save()
        return identity

    monkeypatch.setattr(mobile_health, 'live_owner', verify_then_change)
    denied = c.post('/api/devices/health/clear', base_url=ORIGIN, headers=headers, json={})
    assert denied.status_code == 403
    assert denied.get_json()['error'] == ('session_revoked' if transition == 'logout' else 'device_access_forbidden')
    assert _store_counts(store) == before


def test_remote_clear_excludes_a_signout_writer_through_revoke_but_not_notification(install, monkeypatch):
    import sqlite3
    from contextlib import closing
    from config.paths import get_sqlite_state_path

    store, cookie, *_ = _seed_linked_health_with_history(install)
    c = client(cookie)
    original = MobileStore.revoke
    ordering = []

    def begin_signout():
        with closing(sqlite3.connect(get_sqlite_state_path(), timeout=0)) as conn:
            conn.execute('BEGIN IMMEDIATE')  # Same writer reservation as revoke_sid / sign_out.

    def revoke(store, **kwargs):
        with pytest.raises(sqlite3.OperationalError, match='locked'):
            begin_signout()
        ordering.append('guarded revoke')
        return original(store, **kwargs)

    def notify():
        begin_signout()
        ordering.append('unlocked notification')

    monkeypatch.setattr(MobileStore, 'revoke', revoke)
    monkeypatch.setattr(mobile_store, 'publish_mobile_schedule_changed', notify)
    response = c.post('/api/devices/health/clear', base_url=ORIGIN, headers=csrf_headers(c, ORIGIN), json={})
    assert response.status_code == 200
    assert ordering == ['guarded revoke', 'unlocked notification']
    assert not _store_counts(store)['health_days']


def test_history_probe_does_not_need_a_writer_or_initialize_the_private_store(install):
    import sqlite3
    from contextlib import closing

    path = mobile_store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # A released table with a reserved rollback-journal writer is still readable, without migrations.
    with closing(sqlite3.connect(path)) as conn:
        conn.execute('CREATE TABLE health_days (day TEXT)')
        conn.execute("INSERT INTO health_days VALUES ('2026-01-01')")
        conn.commit()
        conn.execute('BEGIN IMMEDIATE')
        assert mobile_store.has_health_history() is True
        assert conn.execute('SELECT name FROM sqlite_master').fetchall() == [('health_days',)]
        conn.rollback()
        conn.execute('BEGIN EXCLUSIVE')
        assert mobile_store.has_health_history() is None


def test_unreadable_store_preserves_device_list_with_unknown_history_and_cannot_clear(install):
    path = mobile_store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'not a sqlite database')
    c = ui_server.app.test_client()
    data = listing(c, LOCAL_ORIGIN)
    assert data['mine'][0]['id'] == 'host' and data['health_history'] is None
    response = c.post('/api/devices/health/clear', base_url=LOCAL_ORIGIN, headers=csrf_headers(c, LOCAL_ORIGIN), json={})
    assert response.status_code == 503 and response.get_json() == {'error': 'private_storage_unavailable'}
    assert path.read_bytes() == b'not a sqlite database'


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

    assert (with_data.status_code, with_data.content) == (without_data.status_code, without_data.content)
    assert with_data.status_code in (401, 403)
