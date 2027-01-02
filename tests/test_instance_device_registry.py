"""HTTP/session contract: role filtering, same-device grouping, old cookie and rollback admission."""

import json
import time
import urllib.parse

import pytest
from sqlalchemy import event, select

from storage.db import get_cached_sqlite_engine
from storage.models import remote_device_sessions, state_meta
from storage.remote_access_authorization_service import REVOKED_BROWSER_SESSION_KEY_PREFIX
from tests.test_remote_access_vibe_cloud import _config, _session_claims
from tests.ui_server_test_helpers import csrf_headers
from vibe import remote_access, ui_server

ORIGIN = "https://alex.avibe.bot"


def mock_device_access(monkeypatch, grants):
    """Fixture issuer: serve only explicit subjects, independently of the browser's cached claims."""
    other_request = remote_access._device_json_request
    calls = []

    def request(config, method, suffix, payload=None, **kwargs):
        if suffix != 'authorization-context':
            return other_request(config, method, suffix, payload, **kwargs)
        assert method == 'POST'
        calls.append(payload.copy())
        grant = grants.get(payload['sub'])
        if grant is None:
            raise remote_access.BackendRequestError(403, {'error': 'access_denied'})
        role, source = grant
        return {**_session_claims(config, role=role), **payload, 'instance_kind': config.remote_access.vibe_cloud.instance_kind or 'personal',
                'vibe_instance_access_source': source}

    monkeypatch.setattr(remote_access, '_device_json_request', request)
    return calls


@pytest.fixture
def install(monkeypatch):
    config = _config()
    from vibe import permissions
    from types import SimpleNamespace
    monkeypatch.setattr(permissions,'_get_current_permissions',lambda *_: SimpleNamespace(source='live',
        projection={'instance':{'id':config.remote_access.vibe_cloud.instance_id},'access':{'owner':{'email':'owner@test.invalid'}}}))
    # Ingress and route handlers must see the same persisted installation.
    config.save()
    return config


def login(cfg, subject, role, *, installation=None):
    headers = {"User-Agent": "Mozilla/5.0 (Macintosh) Chrome/100.0 Safari/537.36"}
    cookie = remote_access.make_session_cookie(
        cfg, subject + "@test.invalid", subject, session_claims=_session_claims(cfg, role=role), device_headers=headers
    )
    if installation:
        c = client(cookie)
        assert report(c, installation).status_code == 200
    return cookie


def report(c, installation, **fields):
    body = dict(
        kind="iphone_app",
        display_name="Work device",
        installation_id=installation,
        aliases=[],
        app_version="1.0 (42)",
        system_version="iOS 26.1",
    )
    return c.post("/api/devices/self", base_url=ORIGIN, headers=csrf_headers(c, ORIGIN), json={**body, **fields})


def client(cookie):
    c = ui_server.app.test_client()
    c.set_cookie(remote_access.SESSION_COOKIE_NAME, cookie, domain="alex.avibe.bot")
    return c


def listing(c, origin=ORIGIN):
    response = c.get("/api/devices", base_url=origin)
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def sign_out(c, target, origin=ORIGIN):
    return c.post("/api/devices/" + target, base_url=origin, headers=csrf_headers(c, origin), json={})


def test_device_paths_follow_authenticated_offer_not_device_or_stream_claims(install, monkeypatch, caplog):
    from vibe import direct_rendezvous as direct

    clock = [time.time()]
    rv = direct.DirectRendezvous(clock=lambda: clock[0])
    monkeypatch.setattr(direct, "rendezvous", rv)
    epochs = []
    rv.set_admission_listener(lambda _peer, _ttl, epoch: epochs.append(epoch))
    server, peer = "1" * 64, "2" * 64
    rv.publish(direct.DirectEndpoint(server, ("192.168.1.2:3210",)))
    caller = client(login(install, "member", "member", installation="alpha"))
    other = client(login(install, "member", "member", installation="beta"))
    def paths():
        return {row["current"]: row["current_path"] for row in listing(caller)["mine"]}
    caplog.set_level("INFO", logger="vibe.direct_rendezvous")
    assert caller.post('/api/direct/rendezvous', base_url=ORIGIN, headers=csrf_headers(caller, ORIGIN),
                       json={"version": 1, "client_endpoint_id": peer}).get_json()["status"] == "ready"
    path = {"kind": "lan", "family": "ipv4", "rtt_ms": 8}
    epoch = epochs[-1]
    assert epoch > 0
    rv.observe_path("3" * 64, epoch, 1, "open", path)
    assert paths() == {True: None, False: None}
    rv.observe_path(peer, epoch, 1, "open", path)
    assert paths() == {True: path, False: None}
    assert peer not in json.dumps(listing(other)) and peer not in caplog.text
    rv.observe_path(peer, epoch, 1, "close", path)
    assert paths() == {True: None, False: None}
    rv.observe_path(peer, epoch, 2, "open", path)
    # The session has an independently observed tunnel. Renewing the grant
    # doesn't renew its last path measurement or hide that tunnel indefinitely.
    from types import SimpleNamespace
    from vibe.sse_broker import broker
    sid = rv._admissions[peer].session[1]
    binding = remote_access.device_binding(install)
    monkeypatch.setattr(broker, "tunnel_sessions", lambda b: {("member", sid)} if b == binding else set())
    tick = time.monotonic()
    monkeypatch.setattr(direct, "time", SimpleNamespace(monotonic=lambda: tick + 11))
    assert caller.post('/api/direct/rendezvous', base_url=ORIGIN, headers=csrf_headers(caller, ORIGIN),
                       json={"version": 1, "client_endpoint_id": peer}).get_json()["status"] == "ready"
    assert epochs[-1] == epoch and rv.is_admitted(peer)
    assert paths()[True] == {"kind": "tunnel", "family": None, "rtt_ms": None}
    rv.observe_path(peer, epoch, 2, "change", path)
    assert paths()[True] == path
    monkeypatch.setattr(broker, "tunnel_sessions", lambda b: set())
    clock[0] += direct.RENDEZVOUS_TTL_SECONDS + 1
    assert paths() == {True: None, False: None}


@pytest.mark.parametrize('next_subject', ['first', 'second'])
def test_conflicting_sessions_are_unattributed_and_old_epochs_cannot_rebind(install, monkeypatch, next_subject):
    from vibe import direct_rendezvous as direct

    now = [1000]
    rv = direct.DirectRendezvous(clock=lambda: now[0])
    monkeypatch.setattr(direct, 'rendezvous', rv)
    peer = 'a' * 64
    rv.publish(direct.DirectEndpoint('b' * 64, ('192.168.1.2:3210',)))
    epochs = []
    rv.set_admission_listener(lambda _peer, _ttl, epoch: epochs.append(epoch))
    first = client(login(install, 'first', 'member', installation='alpha'))
    second = client(login(install, next_subject, 'member', installation='beta'))
    def nominate(c):
        response = c.post('/api/direct/rendezvous', base_url=ORIGIN, headers=csrf_headers(c, ORIGIN),
                          json={'version': 1, 'client_endpoint_id': peer})
        assert response.get_json()['status'] == 'ready'
        return epochs[-1]
    def path_for(c):
        return next(r['current_path'] for r in listing(c)['mine'] if r['current'])
    path = {'kind': 'relay', 'family': None, 'rtt_ms': 23}
    old = nominate(first)
    rv.observe_path(peer, old, 1, 'open', path)
    assert path_for(first) == path
    now[0] += 60
    assert nominate(second) == 0 and rv.is_admitted(peer)
    assert rv.observe_path(peer, old, 2, 'open', path) == 'unknown'
    assert rv.observe_path(peer, 0, 3, 'open', path) == 'unknown'
    assert path_for(first) is None and path_for(second) is None
    # The second session renews while the key is still admitted, after the
    # first session's original deadline. A fresh connection gets that renewal's
    # epoch, not proof of which session holds the key.
    now[0] = 1001 + direct.RENDEZVOUS_TTL_SECONDS
    reconnect_epoch = nominate(second)
    rv.observe_path(peer, reconnect_epoch, 4, 'open', path)
    assert path_for(first) is None and path_for(second) is None
    assert reconnect_epoch == 0 and rv.is_admitted(peer)
    now[0] += direct.RENDEZVOUS_TTL_SECONDS + 1
    assert not rv.is_admitted(peer)
    new = nominate(second)
    assert new and new != old
    assert rv.observe_path(peer, old, 4, 'open', path) == 'unknown'
    assert path_for(second) is None
    rv.observe_path(peer, new, 5, 'open', path)
    assert path_for(first) is None and path_for(second) == path


def test_device_action_selects_binding_and_subject_not_reported_metadata(install, monkeypatch):
    owner = login(install, "owner", "owner", installation="one")
    first = login(install, "member", "member", installation="one")
    second = login(install, "member", "member", installation="one")
    member_view = listing(client(first))
    assert member_view["others"] == []
    (device,) = member_view["mine"]
    assert device["account"]["subject"] == "member" and device["current"]
    owner_view = listing(client(owner))
    host, own = owner_view["mine"]
    assert host["id"] == "host" and own["id"] != device["id"]
    assert [row["id"] for row in owner_view["others"]] == [device["id"]]
    assert sign_out(client(first), own["id"] + "/sign-out").status_code == 404
    assert sign_out(client(owner), "host/sign-out").status_code == 400
    published = []
    from vibe.sse_broker import broker

    monkeypatch.setattr(broker, "publish", lambda name, data: published.append((name, data)))
    assert_local_result(sign_out(client(owner), device["id"] + "/sign-out"), 2)
    assert len([e for e, data in published if e == "authorization.session-revoked"]) == 2
    assert remote_access.parse_session_identity(install, first) is None
    assert remote_access.parse_session_identity(install, second) is None
    assert listing(client(owner))["others"] == []


def assert_local_result(response, expected_count):
    result = response.get_json()
    assert response.status_code == 200 and result['ok'] is True
    assert result['revoked_sessions'] == expected_count
    assert all(row['local_status'] == 'ended' for row in result['sign_out_results'])


def _pre_registry_cookie(config, issued_cookie):
    # Reconstruct the released representation: a legitimate cookie but no registry entry.
    payload = json.loads(urllib.parse.unquote(issued_cookie.rsplit(".", 1)[0]))
    payload.pop("device_registered")
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(
            remote_device_sessions.delete().where(remote_device_sessions.c.session_id == payload["browser_session_id"])
        )
    return remote_access._encode_session_cookie(config.remote_access.vibe_cloud.session_secret, payload)


def test_desktop_sign_ins_that_describe_themselves_list_as_one_computer(install):
    # Each opening of an instance in the Desktop app signs in afresh, with the app's User-Agent on
    # the callback; its view of the instance then reports the computer (device_description.rs).
    def sign_in():
        return client(remote_access.make_session_cookie(
            install, "member@test.invalid", "member", session_claims=_session_claims(install, role="member"),
            device_headers={"User-Agent": "AvibeDesktop/0.4.2"},
        ))

    first, second = sign_in(), sign_in()
    rows = listing(first)["mine"]
    assert [(row["kind"], row["display_name"]) for row in rows] == [("desktop_app", "Avibe Desktop")] * 2
    computer = dict(kind="desktop_app", display_name="Studio Mac", app_version="0.4.2", system_version="macOS 26.1")
    for each in (first, second):
        assert report(each, "3f" * 32, **computer).get_json() == {"ok": True}
    (row,) = listing(first)["mine"]
    assert {key: row[key] for key in computer} == computer


def test_bulk_fence_covers_known_and_racing_renewal_preserves_caller(install):
    caller = login(install, "member", "member")
    known = login(install, "member", "member")
    known_id = remote_access.parse_session_identity(install, known)["browser_session_id"]
    racing = login(install, "member", "member")
    in_flight = remote_access.parse_session_identity(install, racing)
    unregistered = _pre_registry_cookie(install, login(install, "member", "member"))
    assert remote_access.parse_session_identity(install, unregistered) is None
    other = login(install, "owner", "owner")
    assert_local_result(sign_out(client(caller), "sign-out-others"), 2)
    raced = remote_access.renew_session_cookie(install, in_flight)
    for cookie in (unregistered, racing, raced, known):
        assert remote_access.parse_session_identity(install, cookie) is None
    # The exact SID tombstone remains recorded for previously registered sessions.
    with get_cached_sqlite_engine().connect() as conn:
        key = REVOKED_BROWSER_SESSION_KEY_PREFIX + known_id
        assert int(conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == key))) > time.time()
    for cookie in (caller, other, login(install, "member", "member")):
        assert remote_access.parse_session_identity(install, cookie)
    unseen = _pre_registry_cookie(install, login(install, "guest", "viewer"))
    assert remote_access.parse_session_identity(install, unseen) is None
    install.remote_access.vibe_cloud.instance_secret = "fixture-runtime-credential"
    install.save()
    local = ui_server.app.test_client()
    local_origin = "http://127.0.0.1:5123"
    view = listing(local, local_origin)
    assert view["bulk_action"] == "all_remote"
    assert [r["id"] for r in view["mine"][:1]] == ["host"]
    assert [r["account"]["subject"] for r in view["mine"][1:]] == ["owner"]
    assert sign_out(local, "sign-out-others", local_origin).status_code == 200
    assert remote_access.parse_session_identity(install, unseen) is None
    assert remote_access.parse_session_identity(install, caller) is None
    assert remote_access.parse_session_identity(install, other) is None


def test_push_identity_survives_login_and_capability_follows_subscription(install):
    def subscribe(c, endpoint):
        return c.post(
            "/api/web-push/subscriptions",
            base_url=ORIGIN,
            headers=csrf_headers(c, ORIGIN),
            json={
                "device_id": "stable-push-id",
                "device_label": "Display only",
                "subscription": {
                    "endpoint": endpoint,
                    "keys": {"auth": "test-auth", "p256dh": "test-public"},
                },
            },
        )

    observer = client(login(install, "observer", "owner"))
    a = client(login(install, "member", "member"))
    b = client(login(install, "member", "member"))
    assert subscribe(a, "https://example.invalid/1").status_code == 200
    assert subscribe(b, "https://example.invalid/2").status_code == 200
    (device,) = listing(observer)["others"]
    assert device["display_name"] == "Chrome · macOS"
    assert device["capabilities"]["push_enabled"] is True
    assert "stable-push-id" not in json.dumps(device)
    # A bulk logout preserves the caller's shared registration. Targeting
    # the final session later disables actual delivery, not just the UI join.
    assert sign_out(a, "sign-out-others").get_json()["revoked_sessions"] == 1
    assert listing(a)["mine"][0]["capabilities"]["push_enabled"]
    from storage.web_push_service import count_enabled, disable_device_subscription

    with get_cached_sqlite_engine().begin() as conn:
        disable_device_subscription(conn, user_key="remote:member", device_id="stable-push-id")
    (disabled,) = listing(observer)["others"]
    assert disabled["id"] == device["id"] and disabled["capabilities"]["push_enabled"] is False
    assert subscribe(a, "https://example.invalid/3").status_code == 200
    assert sign_out(observer, device["id"] + "/sign-out").status_code == 200
    with get_cached_sqlite_engine().connect() as conn:
        assert count_enabled(conn, user_key="remote:member") == 0


@pytest.mark.parametrize('boundary', ['device-sign-out', 'binding-retirement'])
@pytest.mark.parametrize("path", ["/api/web-push/status", "/api/web-push/subscriptions"])
def test_inflight_push_registration_cannot_restore_signed_out_delivery(install, monkeypatch, path, boundary):
    from storage import device_registry, web_push_service

    c = client(login(install, "subject", "member"))
    data = {
        "device_id": "installation-push",
        "subscription": {
            "endpoint": "https://example.invalid/registered",
            "keys": {"auth": "test-auth", "p256dh": "test-public"},
        },
    }

    def post(route):
        return c.post(route, base_url=ORIGIN, headers=csrf_headers(c, ORIGIN), json=data)

    assert post("/api/web-push/subscriptions").status_code == 200
    target = listing(c)["mine"][0]["id"]
    original = device_registry.begin_push_change

    def revoke_before_transaction(conn, identity, *, now):
        # Force the ordering: HTTP authorization succeeded, then sign-out committed,
        # then the registration handler tries to mutate the subscription.
        if boundary == 'binding-retirement':
            device_registry.retire_binding(identity['_device_binding'], now=now)
            return original(conn, identity, now=now)
        _, count, _, _ = device_registry.sign_out(
            identity["_device_binding"],
            "subject",
            owner=False,
            caller=identity["browser_session_id"],
            device_id=target,
            now=now,
            lifetime=remote_access.SESSION_ABSOLUTE_TTL_SECONDS,
        )
        assert count == 1
        return original(conn, identity, now=now)

    monkeypatch.setattr(device_registry, "begin_push_change", revoke_before_transaction)
    assert post(path).status_code == 401
    with get_cached_sqlite_engine().connect() as conn:
        assert web_push_service.count_enabled(conn, user_key="remote:subject") == 0


def test_notification_pause_survives_sync_and_activity_stays_in_subject_scope(install):
    from storage.web_push_service import count_enabled, list_enabled

    mine = client(login(install, 'my-account', 'viewer'))
    owner = client(login(install, 'other-account', 'owner'))
    payload = {'device_id': 'synthetic-push', 'subscription': {'endpoint': 'https://example.invalid/test',
               'keys': {'auth': 'test', 'p256dh': 'test'}}}
    def send(c, method, path, data):
        return getattr(c, method)(path, base_url=ORIGIN, headers=csrf_headers(c, ORIGIN), json=data)
    assert send(mine, 'post', '/api/web-push/subscriptions', payload).status_code == 200
    ident = listing(mine)['mine'][0]['id']
    route = f'/api/devices/{ident}/notifications'
    assert send(owner, 'put', route, {'on': False}).status_code == 403
    assert send(mine, 'put', route, {'on': False}).get_json()['function']['on'] is False
    assert send(mine, 'post', '/api/web-push/subscriptions', payload).status_code == 200
    with get_cached_sqlite_engine().connect() as conn:
        assert count_enabled(conn, user_key='remote:my-account') == 1
        assert list_enabled(conn, user_key='remote:my-account') == []
    assert send(mine, 'put', route, {'on': True}).get_json()['function']['on'] is True
    items = mine.get('/api/devices/activity', base_url=ORIGIN).get_json()['items']
    assert [(e['kind'], e['device_id']) for e in items] == [('signedIn', ident)]
    assert sign_out(owner, ident + '/sign-out').status_code == 200
    items = owner.get('/api/devices/activity?device_id=' + ident, base_url=ORIGIN).get_json()['items']
    assert [e['kind'] for e in items] == ['signedOut', 'signedIn']
    assert items[0]['actor_device_id'] == listing(owner)['mine'][1]['id']


def test_self_describe_changes_only_own_session_and_checks_reports(install):
    import hashlib

    c = client(login(install, "subject", "viewer"))
    old = listing(c)["mine"][0]
    aliases = [
        {"source": "health", "id": "hc"},
        {"source": "schedule", "id": "sc"},
        {"source": "future", "id": "ignored"},
    ]
    assert report(c, "app", aliases=aliases, subject="another").status_code == 400
    assert report(c, "app", aliases=aliases).get_json() == {"ok": True}
    new = listing(c)["mine"][0]
    assert new["id"] != old["id"] and new["display_name"] == "Work device" and new["app_version"] == "1.0 (42)"
    assert sign_out(c, old["id"] + "/sign-out").status_code == 404
    assert report(c, "app", aliases=aliases).status_code == 200
    assert report(c, "app", aliases=[], display_name="Changed").status_code == 429
    assert report(c, "different", aliases=aliases).status_code == 409
    with get_cached_sqlite_engine().connect() as conn:
        assert conn.execute(
            select(remote_device_sessions.c.health_alias_hash, remote_device_sessions.c.schedule_alias)
        ).one() == (hashlib.sha256(b"hc").hexdigest(), "sc")
    response = sign_out(c, new["id"] + "/sign-out")
    assert response.status_code == 200
    cookies = [
        h for h in response.headers.getlist("Set-Cookie") if h.startswith(remote_access.SESSION_COOKIE_NAME + "=")
    ]
    assert len(cookies) == 1 and "Max-Age=0" in cookies[0]


def test_local_device_administration_needs_pairing_and_direct_loopback(install, monkeypatch):
    import ipaddress

    monkeypatch.setattr(ui_server, "_local_interface_network", lambda *_: ipaddress.ip_network("192.168.2.0/24"))
    local = ui_server.app.test_client()
    loop = "http://127.0.0.1:5123"
    assert listing(local, loop)["bulk_action"] is None
    assert sign_out(local, "sign-out-others", loop).status_code == 403
    from config.v2_config import V2Config

    unbound = V2Config.default()
    unbound.ui.setup_host = install.ui.setup_host = "192.168.2.12"
    unbound.save()
    lan = dict(base_url="http://192.168.2.12:5123", environ_base={"REMOTE_ADDR": "192.168.2.50"})
    assert local.get("/api/devices", **lan).get_json()["bulk_action"] is None
    install.remote_access.vibe_cloud.instance_secret = "paired-test-instance"
    install.save()
    refused = local.get("/api/devices", **lan)
    assert refused.status_code == 503 and refused.get_json()['error'] == 'remote_access_host_mismatch'
    for headers in ({"X-Forwarded-For": "192.168.2.50"}, {"CF-Connecting-IP": "192.168.2.50"}):
        assert local.get("/api/devices", base_url=loop, headers=headers).status_code in (403, 503)


def test_declared_proxy_is_an_owner_disclosure_not_a_device_or_device_viewer(install, monkeypatch):
    install.remote_access.vibe_cloud.instance_secret = 'paired-fixture'
    install.remote_access.vibe_cloud.backend_url = 'https://backend.test'
    install.ui.trusted_public_origins = [ORIGIN, 'https://desk.example.test:8443']
    install.save()
    remote_access._replace_authorization_revision(install, 1)
    monkeypatch.setenv(ui_server.TRUSTED_PROXY_IPS_ENV, '192.0.2.0/28')
    monkeypatch.delenv(ui_server.TRUSTED_PUBLIC_ORIGINS_ENV, raising=False)
    monkeypatch.setattr(ui_server, '_desktop_computer_use_supported', lambda: False)
    checks = mock_device_access(monkeypatch, {'owner': ('owner', 'owner'), 'member': ('member', 'email')})
    field = 'unauthenticated_proxy_access'
    facts = {'origins': ['https://desk.example.test:8443'], 'peer_scope': 'range'}
    local = ui_server.app.test_client()
    loop = 'http://127.0.0.1:5123'
    owner, member = client(login(install, 'owner', 'owner')), client(login(install, 'member', 'member'))
    before = listing(owner)
    assert before[field] == listing(local, loop)[field] == facts
    assert field not in listing(member)

    def rows(payload):
        return {(group, row['id']) for group in ('mine', 'others', 'unattributed') for row in payload[group]}

    # A normal visit through the operator's declared ingress has Workbench
    # access, but does not create an account session or a device-list principal.
    before_visit = list(checks)
    visit = dict(base_url=loop, environ_base={'REMOTE_ADDR': '192.0.2.10'},
                 headers={'X-Forwarded-Host': 'desk.example.test:8443', 'X-Forwarded-Proto': 'https'})
    assert local.get('/api/session', **visit).status_code == 200
    denied = local.get('/api/devices', **visit)
    assert denied.status_code == 403 and denied.get_json() == {'error': 'device_access_forbidden'}
    direct_only = local.get('/api/desktop/local-instance', **visit)
    assert direct_only.status_code == 403 and direct_only.get_json()['error'] == 'direct_loopback_required'
    assert checks == before_visit  # The declared proxy was never a signed-in device-list principal.
    after = listing(owner)
    assert rows(after) == rows(before)
    assert not any(field in row for group in ('mine', 'others', 'unattributed') for row in after[group])
    assert '192.0.2.' not in json.dumps(after)
    assert checks == []  # Listing devices asks the issuer nothing, for anyone.


def test_demotion_is_not_overridden_by_registry_login_role(install):
    previous = client(login(install, "former-owner", "owner"))
    other = client(login(install, "other", "owner"))
    other_id = listing(other)["mine"][-1]["id"]
    login(install, "former-owner", "member")
    view = listing(previous)
    assert view["others"] == [] and all(r["account"]["subject"] == "former-owner" for r in view["mine"])
    assert any(r["account"]["login_role"] == "owner" for r in view["mine"])
    assert sign_out(previous, other_id + "/sign-out").status_code == 404


def test_idle_expiry_hides_device_but_bulk_still_writes_its_absolute_tombstone(install, monkeypatch):
    from tests.test_remote_access_vibe_cloud import _pin_clock

    start = int(time.time())
    clock = _pin_clock(monkeypatch, start)
    cookie = login(install, "member", "member")
    identity = remote_access.parse_session_identity(install, cookie)
    sid = identity["browser_session_id"]
    clock["now"] = identity["exp"]
    fresh = client(login(install, "member", "member"))
    assert len(listing(fresh)["mine"]) == 1
    assert_local_result(sign_out(fresh, "sign-out-others"), 0)
    with get_cached_sqlite_engine().connect() as conn:
        assert (
            int(
                conn.scalar(
                    select(state_meta.c.value_json).where(state_meta.c.key == REVOKED_BROWSER_SESSION_KEY_PREFIX + sid)
                )
            )
            == start + remote_access.SESSION_ABSOLUTE_TTL_SECONDS
        )


def test_enabled_push_outlives_cookie_and_only_proven_subject_can_manage_it(install, monkeypatch):
    from storage.web_push_service import upsert_subscription, count_enabled
    from tests.test_remote_access_vibe_cloud import _pin_clock

    start = int(time.time())
    clock = _pin_clock(monkeypatch, start)
    # The earlier registration was made with an owner role; later authorization
    # is member. Loopback grouping retains the historical role without granting it.
    c = client(login(install, "member", "owner"))
    payload = {"endpoint": "https://example.invalid/proven", "keys": {"auth": "fixture", "p256dh": "fixture"}}
    assert (
        c.post(
            "/api/web-push/subscriptions",
            base_url=ORIGIN,
            headers=csrf_headers(c, ORIGIN),
            json={"subscription": payload, "device_id": "same-id"},
        ).status_code
        == 200
    )
    clock["now"] += remote_access.SESSION_ABSOLUTE_TTL_SECONDS + 1
    current = client(login(install, "member", "member"))
    owner = client(login(install, "owner", "owner"))
    with get_cached_sqlite_engine().begin() as conn:
        for tag, user_key, device_id in [("legacy", "remote:member", "other-id"), ("local", "local", None)]:
            upsert_subscription(
                conn,
                user_key=user_key,
                device_id=device_id,
                payload={**payload, "endpoint": "https://example.invalid/" + tag},
            )
    (proven,) = [r for r in listing(current)["mine"] if r["push_only"]]
    assert proven["account"]["subject"] == "member" and proven["capabilities"]["push_enabled"]
    assert proven["group"] == "mine" and proven["account"]["login_role"] == "owner"
    assert listing(current)["unattributed"] == []
    install.remote_access.vibe_cloud.instance_secret = "paired-test-instance"
    install.save()
    loop_view = listing(ui_server.app.test_client(), "http://127.0.0.1:5123")
    assert [r["id"] for r in loop_view["mine"] if r["push_only"]] == [proven["id"]]
    install.remote_access.vibe_cloud.instance_secret = ""
    install.save()
    (legacy, local) = listing(owner)["unattributed"]
    for row in [legacy, local]:
        assert row["group"] == "unattributed" and row["push_only"]
        assert row["account"] is None and row["display_name"] is None
        assert sign_out(current, row["id"] + "/sign-out").status_code == 404
    stopped = sign_out(current, proven["id"] + "/sign-out")
    assert_local_result(stopped, 0)
    # A device left with notifications only is still known by its proven account and that account's role.
    assert [row["group"] for row in stopped.get_json()["sign_out_results"]] == ["mine"]
    from storage.models import remote_signout_receipt_roles as roles, remote_signout_receipts as receipts

    with get_cached_sqlite_engine().connect() as conn:
        assert conn.execute(select(receipts.c.subject, roles.c.login_role).join_from(
            receipts, roles, roles.c.receipt == receipts.c.id)).all() == [("member", "owner")]
    stopped = sign_out(owner, legacy["id"] + "/sign-out")
    assert_local_result(stopped, 0)
    assert [row["group"] for row in stopped.get_json()["sign_out_results"]] == [None]
    loop = "http://127.0.0.1:5123"
    unpaired = ui_server.app.test_client()
    (unproven,) = listing(unpaired, loop)["unattributed"]
    assert_local_result(sign_out(unpaired, unproven["id"] + "/sign-out", loop), 0)
    with get_cached_sqlite_engine().connect() as conn:
        assert count_enabled(conn) == 0


def test_ordinary_requests_are_read_only_and_reject_unregistered_cookies(install):
    unregistered = _pre_registry_cookie(install, login(install, "member", "member"))
    assert client(unregistered).get("/api/devices", base_url=ORIGIN).status_code == 401
    assert client(unregistered).get("/api/session", base_url=ORIGIN).get_json()["authenticated"] is False

    cookie = login(install, "member", "member")
    c = client(cookie)
    (row,) = listing(c)["mine"]
    assert row["current"]
    engine, observed = get_cached_sqlite_engine(), []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if "remote_device_" in statement:
            observed.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        assert listing(c)["mine"] == [row]
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert observed and all(sql.lstrip().upper().startswith("SELECT") for sql, _ in observed)
    with engine.connect() as conn:
        for sql, params in observed:
            plan = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params).all()
            assert not any("SCAN remote_device" in r[-1] or "SCAN web_push" in r[-1] for r in plan), plan


def test_a_sign_out_receipt_says_whose_device_it_was_for_each_viewer(install):
    from storage.device_account_signout import recent
    from storage.models import remote_signout_receipt_roles as roles, remote_signout_receipts as receipts
    from storage.web_push_service import upsert_subscription
    from vibe.account_session_revoke import pairing_epoch

    loop = "http://127.0.0.1:5123"
    owner = client(login(install, "owner", "owner", installation="owner-desk"))
    member = client(login(install, "member", "member", installation="member-desk"))
    login(install, "owner", "owner", installation="owner-spare")
    login(install, "member", "member", installation="member-spare")
    login(install, "partner", "owner", installation="partner-desk")  # a second account that signs in as Owner
    with get_cached_sqlite_engine().begin() as conn:
        upsert_subscription(conn, user_key="remote:member", device_id="unproven", payload={
            "endpoint": "https://example.invalid/unproven", "keys": {"auth": "fixture", "p256dh": "fixture"}})

    def other(view, group):
        (row,) = [r for r in view[group] if not r["current"] and r["id"] != "host"]
        return row["id"]

    def groups(c, origin=ORIGIN):
        return {row["device_id"]: row["group"] for row in listing(c, origin)["recent_sign_outs"]}

    def answered(response):
        assert response.status_code == 200, response.get_json()
        (result,) = response.get_json()["sign_out_results"]
        return result["group"]

    own_spare, member_spare = other(listing(owner), "mine"), other(listing(member), "mine")
    member_desk = next(r["id"] for r in listing(member)["mine"] if r["current"])
    (partner,) = [r["id"] for r in listing(owner)["others"] if r["account"]["subject"] == "partner"]
    (unproven,) = [r["id"] for r in listing(owner)["unattributed"]]
    # A signed-in viewer: by account, in the answer to the request and when read later.
    assert answered(sign_out(owner, own_spare + "/sign-out")) == "mine"
    assert answered(sign_out(owner, member_spare + "/sign-out")) == "others"
    assert groups(owner) == {own_spare: "mine", member_spare: "others"}
    # A member sees only receipts of their own devices, and they are theirs.
    assert groups(member) == {member_spare: "mine"}
    # A receipt written before the role was recorded is not sorted for anyone, whatever its name or kind says.
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(roles.delete().where(roles.c.receipt.in_(
            select(receipts.c.id).where(receipts.c.device_id == own_spare))))
    assert groups(owner) == {own_spare: None, member_spare: "others"}
    for row in listing(owner)["recent_sign_outs"]:
        assert set(row) == {"operation_id", "device_id", "kind", "display_name", "group", "local_status", "account_results"}
    # A viewer on this computer itself has no account: by the role the device signed in with.
    install.remote_access.vibe_cloud.instance_secret = "paired-test-instance"
    install.save()
    local = ui_server.app.test_client()
    assert answered(sign_out(local, partner + "/sign-out", loop)) == "mine"
    assert answered(sign_out(local, member_desk + "/sign-out", loop)) == "others"
    assert answered(sign_out(local, unproven + "/sign-out", loop)) is None  # no account was ever proven for it
    assert groups(local, loop) == {partner: "mine", member_desk: "others", unproven: None}
    # The same receipts read by the signed-in Owner: the other Owner's device is not theirs.
    with get_cached_sqlite_engine().connect() as conn:
        seen = recent(conn, pairing_epoch(install), "owner", True, int(time.time()))
    assert {row["device_id"]: row["group"] for row in seen} == {partner: "others", member_desk: "others", unproven: None}


def test_a_receipt_takes_the_role_the_list_showed_when_no_cookie_is_live(install, monkeypatch):
    from tests.test_remote_access_vibe_cloud import _pin_clock

    clock = _pin_clock(monkeypatch, int(time.time()))
    loop = "http://127.0.0.1:5123"
    first = login(install, "person", "member", installation="phone")
    c = client(first)
    payload = {"endpoint": "https://example.invalid/kept", "keys": {"auth": "fixture", "p256dh": "fixture"}}
    assert c.post("/api/web-push/subscriptions", base_url=ORIGIN, headers=csrf_headers(c, ORIGIN),
                  json={"subscription": payload, "device_id": "same-id"}).status_code == 200
    # The same device signs in again as Owner and does not register notifications again.
    second = login(install, "person", "owner", installation="phone")
    assert len(listing(client(second))["mine"]) == 2  # this computer and the one device
    clock["now"] = max(remote_access.parse_session_identity(install, cookie)["exp"] for cookie in (first, second))
    # Both cookies have idled out, neither has reached its absolute end: the list shows the notification registration.
    install.remote_access.vibe_cloud.instance_secret = "paired-test-instance"
    install.save()
    local = ui_server.app.test_client()
    view = listing(local, loop)
    (row,) = [r for r in view["mine"] + view["others"] if r["push_only"]]
    assert row["group"] == "others" and row["account"]["login_role"] == "member"
    stopped = sign_out(local, row["id"] + "/sign-out", loop)
    assert stopped.status_code == 200
    assert [r["group"] for r in stopped.get_json()["sign_out_results"]] == ["others"]
    assert [r["group"] for r in listing(local, loop)["recent_sign_outs"]] == ["others"]


@pytest.mark.parametrize("subject", ["owner", "never-seen"])
@pytest.mark.parametrize("with_ref", [False, True], ids=["inline-only", "with-ref"])
def test_unregistered_session_cookie_is_refused_across_all_surfaces(install, monkeypatch, subject, with_ref):
    """Remote sessions must be recorded in the device register; unrecorded cookies never register themselves."""
    from storage import device_registry
    from storage.models import remote_access_authorizations
    from vibe.show_live_authority import InstanceStreamFence, ShowAccessEnded, ShowFence
    from vibe.sse_broker import broker

    owner_cookie = login(install, "owner", "owner")
    owner_identity = remote_access.parse_session_identity(install, owner_cookie)
    assert owner_identity is not None
    owner_devices_before = listing(client(owner_cookie))["mine"]

    now = int(time.time())
    cloud = install.remote_access.vibe_cloud
    unlisted_sid = f"unlisted-{subject}-{int(with_ref)}-" + "a" * 16
    cookie_payload = {
        "email": f"{subject}@test.invalid",
        "sub": subject,
        "instance_id": cloud.instance_id,
        "iat": now,
        "exp": now + 3600,
        "auth_time": now,
        "claims_issued_at": now,
        "browser_session_id": unlisted_sid,
        **_session_claims(install, role="owner"),
    }
    if with_ref:
        cookie_payload["authorization_ref"] = owner_identity["authorization_ref"]
    cookie = remote_access._encode_session_cookie(cloud.session_secret, cookie_payload)
    c = client(cookie)

    for _ in range(10):
        page = c.get("/show/ses_example/", base_url=ORIGIN, headers={"Accept": "text/html"})
        assert page.status_code == 302 and page.headers["Location"].startswith("/auth/login")

        api = c.get("/api/devices", base_url=ORIGIN)
        assert api.status_code == 401 and api.get_json()["error"] == "remote_access_login_required"

        session_view = c.get("/api/session", base_url=ORIGIN)
        assert session_view.status_code == 200 and session_view.get_json()["authenticated"] is False

        token = c.get("/api/cloud/token", base_url=ORIGIN)
        assert token.status_code == 401 and token.get_json()["error"] == "remote_access_login_required"

        sse = c.get("/api/events", base_url=ORIGIN)
        assert sse.status_code == 401

        with pytest.raises(ShowAccessEnded) as ws_ended:
            InstanceStreamFence.admit(cookie, "alex.avibe.bot")
        assert ws_ended.value.state == "invalid_identity"

        with pytest.raises(ShowAccessEnded) as show_ended:
            ShowFence.remote("ses_example", cookie, "alex.avibe.bot")
        assert show_ended.value.state == "invalid_identity"

    published = []
    monkeypatch.setattr(broker, "publish", lambda name, data: published.append((name, data)))
    logout = c.post("/auth/logout", base_url=ORIGIN, json={}, headers=csrf_headers(c, ORIGIN))
    assert logout.status_code == 200
    assert published == []

    with get_cached_sqlite_engine().connect() as conn:
        assert unlisted_sid not in conn.scalars(select(remote_device_sessions.c.session_id)).all()
        assert conn.scalar(
            select(state_meta.c.key).where(state_meta.c.key == REVOKED_BROWSER_SESSION_KEY_PREFIX + unlisted_sid)
        ) is None
        if subject == "never-seen":
            assert conn.scalar(
                select(remote_access_authorizations.c.id).where(remote_access_authorizations.c.subject == subject)
            ) is None

    assert listing(client(owner_cookie))["mine"] == owner_devices_before

    with pytest.raises(PermissionError, match="session_registration_requires_sign_in"):
        device_registry.record_session(
            remote_access.device_binding(install),
            cookie_payload,
            "owner",
            {"kind": "browser"},
            expires_at=now + 3600,
            now=now,
            fresh=False,
        )
    with pytest.raises(PermissionError, match="session_registration_requires_sign_in"):
        remote_access.register_device_session(
            install,
            cookie_payload,
            _session_claims(install, role="owner"),
            {},
            fresh=False,
        )


def test_session_register_requires_matching_binding_subject_and_unexpired_row(install, monkeypatch):
    """A register row authorizes only its own binding, subject, and session id while unexpired."""
    from tests.test_remote_access_vibe_cloud import _pin_clock
    from vibe.sse_broker import broker

    base = int(time.time())
    clock = _pin_clock(monkeypatch, base)
    owner_cookie = login(install, "owner", "owner")
    owner_ref = remote_access.parse_session_identity(install, owner_cookie)["authorization_ref"]
    viewer_cookie = login(install, "viewer", "viewer")
    viewer_identity = remote_access.parse_session_identity(install, viewer_cookie)
    assert viewer_identity is not None
    viewer_sid = viewer_identity["browser_session_id"]

    # Link a device proof to the viewer session so mismatch logouts can be checked against it.
    with get_cached_sqlite_engine().begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO remote_device_proofs("
            "id,digest,binding,generation,subject,email,confirmed_role,access_source,kind,display_name,"
            "custody,first_used_at,last_used_at,renewed_at,preexisting,revoked_at"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "proof-viewer-1", "digest-viewer-1", remote_access.device_binding(install), 1,
                "viewer", "viewer@test.invalid", "member", "email", "browser", "Chrome",
                "cookie", base, base, base, 0, None,
            ),
        )
        conn.exec_driver_sql(
            "UPDATE remote_device_sessions SET proof_id=? WHERE session_id=?",
            ("proof-viewer-1", viewer_sid),
        )

    published = []
    monkeypatch.setattr(broker, "publish", lambda name, data: published.append((name, data)))

    def assert_logout_is_noop(cookie_value):
        published.clear()
        c = client(cookie_value)
        response = c.post("/auth/logout", base_url=ORIGIN, json={}, headers=csrf_headers(c, ORIGIN))
        assert response.status_code == 200
        assert published == []
        with get_cached_sqlite_engine().connect() as conn:
            assert conn.scalar(
                select(state_meta.c.key).where(state_meta.c.key == REVOKED_BROWSER_SESSION_KEY_PREFIX + viewer_sid)
            ) is None
            assert conn.exec_driver_sql(
                "SELECT revoked_at FROM remote_device_proofs WHERE id=?", ("proof-viewer-1",)
            ).scalar_one() is None

    cloud = install.remote_access.vibe_cloud
    # Reusing a live viewer's session id under a different subject is refused on admission and logout.
    mismatched_subject = remote_access._encode_session_cookie(cloud.session_secret, {
        "email": "owner@test.invalid",
        "sub": "owner",
        "instance_id": cloud.instance_id,
        "iat": base,
        "exp": base + 3600,
        "auth_time": base,
        "claims_issued_at": base,
        "browser_session_id": viewer_sid,
        "authorization_ref": owner_ref,
    })
    assert remote_access.parse_session_identity(install, mismatched_subject) is None
    assert client(mismatched_subject).get("/api/devices", base_url=ORIGIN).status_code == 401
    assert_logout_is_noop(mismatched_subject)
    assert remote_access.parse_session_identity(install, viewer_cookie) is not None

    # Wrong binding on a real live row refuses admission and logout while clock and deadlines are current.
    clock["now"] = base + 10
    with get_cached_sqlite_engine().begin() as conn:
        updated = conn.execute(
            remote_device_sessions.update()
            .where(remote_device_sessions.c.session_id == viewer_sid)
            .values(binding="other-binding")
        )
        assert updated.rowcount == 1
    assert remote_access.parse_session_identity(install, viewer_cookie) is None
    assert client(viewer_cookie).get("/api/devices", base_url=ORIGIN).status_code == 401
    assert_logout_is_noop(viewer_cookie)
    with get_cached_sqlite_engine().begin() as conn:
        restored = conn.execute(
            remote_device_sessions.update()
            .where(remote_device_sessions.c.session_id == viewer_sid)
            .values(binding=remote_access.device_binding(install))
        )
        assert restored.rowcount == 1
    assert remote_access.parse_session_identity(install, viewer_cookie) is not None

    # Advancing past the row's cookie_exp refuses even a freshly signed cookie for the same sid,
    # and logout on the idle-expired row writes no tombstone and publishes no revocation.
    with get_cached_sqlite_engine().connect() as conn:
        row_cookie_exp, _row_expires_at = conn.execute(
            select(remote_device_sessions.c.cookie_exp, remote_device_sessions.c.expires_at)
            .where(remote_device_sessions.c.session_id == viewer_sid)
        ).one()
    clock["now"] = row_cookie_exp
    re_dated = remote_access._encode_session_cookie(cloud.session_secret, {
        "email": "viewer@test.invalid",
        "sub": "viewer",
        "instance_id": cloud.instance_id,
        "iat": row_cookie_exp,
        "exp": row_cookie_exp + 3600,
        "auth_time": base,
        "claims_issued_at": base,
        "browser_session_id": viewer_sid,
        "authorization_ref": viewer_identity["authorization_ref"],
    })
    assert remote_access.parse_session_identity(install, re_dated) is None
    assert_logout_is_noop(re_dated)

    # Isolate the row's absolute deadline while both the cookie and cookie_exp stay future:
    # admitted immediately before equality, refused on admission and logout at equality.
    short_cap = base + 11
    with get_cached_sqlite_engine().begin() as conn:
        capped = conn.execute(
            remote_device_sessions.update()
            .where(remote_device_sessions.c.session_id == viewer_sid)
            .values(cookie_exp=row_cookie_exp, expires_at=short_cap)
        )
        assert capped.rowcount == 1
    clock["now"] = short_cap - 1
    assert remote_access.parse_session_identity(install, viewer_cookie) is not None
    clock["now"] = short_cap
    assert remote_access.parse_session_identity(install, viewer_cookie) is None
    assert_logout_is_noop(viewer_cookie)


def test_viewer_cookie_extra_claims_and_email_do_not_override_stored_record(install):
    """Authorization fields and email always come from the stored record, never extra cookie keys."""
    from vibe.authorization import context_from_session_payload

    viewer_cookie = login(install, "viewer1", "viewer")
    raw_body = json.loads(urllib.parse.unquote(viewer_cookie.rsplit(".", 1)[0]))
    cloud = install.remote_access.vibe_cloud
    now = int(time.time())
    augmented = remote_access._encode_session_cookie(
        cloud.session_secret,
        {
            **raw_body,
            "email": "owner@example.com",
            "vibe_group_ids": ["admins"],
            "vibe_organization_id": "org_other",
            "vibe_organization_member_id": "mem_other",
            "vibe_organization_role": "owner",
            "vibe_membership_version": "99",
            "vibe_instance_role": "owner",
            "vibe_instance_access_source": "owner",
            "vibe_instance_kind": "personal",
            "claims_issued_at": now + 86400,
        },
    )

    identity = remote_access.parse_session_identity(install, augmented)
    assert identity is not None
    for forbidden in (*remote_access._SESSION_AUTHORIZATION_CLAIM_KEYS, "vibe_instance_kind"):
        assert forbidden not in identity

    resolution = remote_access.resolve_current_authorization(install, identity)
    assert resolution.current and resolution.payload is not None
    payload = resolution.payload
    assert payload["email"] == "viewer1@test.invalid"
    assert payload["vibe_instance_role"] == "viewer"
    assert payload.get("vibe_group_ids") is None
    assert payload.get("vibe_organization_role") is None
    assert payload.get("vibe_organization_id") is None
    assert payload.get("vibe_instance_kind") is None
    assert payload["claims_issued_at"] <= now

    context = context_from_session_payload(payload)
    assert context.email == "viewer1@test.invalid"
    assert context.instance_role == "viewer"
    assert context.group_ids == frozenset()
    assert context.organization_role is None
    assert not context.can_chat and not context.is_instance_owner

    session_body = client(augmented).get("/api/session", base_url=ORIGIN).get_json()
    assert session_body["authenticated"] is True
    assert session_body["email"] == "viewer1@test.invalid"
    assert session_body["instance_role"] == "viewer"

    # A stored authorization row without an email never falls back to the cookie's email.
    from storage.models import remote_access_authorizations

    with get_cached_sqlite_engine().begin() as conn:
        cleared = conn.execute(
            remote_access_authorizations.update()
            .where(remote_access_authorizations.c.id == identity["authorization_ref"])
            .values(email="")
        )
        assert cleared.rowcount == 1
    missing_email = remote_access.resolve_current_authorization(install, identity)
    assert missing_email.current is False and missing_email.state == "unavailable"


def test_registered_session_without_stored_authorization_record_ignores_inline_claims(install):
    """Even for a registered session id, inline claims never substitute for a stored authorization record."""
    from storage.models import remote_access_authorizations

    cookie = login(install, "member", "member")
    identity = remote_access.parse_session_identity(install, cookie)
    assert identity is not None
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(
            remote_access_authorizations.delete().where(
                remote_access_authorizations.c.subject == "member"
            )
        )
    cloud = install.remote_access.vibe_cloud
    inline_cookie = remote_access._encode_session_cookie(cloud.session_secret, {
        "email": "member@test.invalid",
        "sub": "member",
        "instance_id": cloud.instance_id,
        "iat": identity["iat"],
        "exp": identity["exp"],
        "auth_time": identity["auth_time"],
        "claims_issued_at": identity["iat"],
        "browser_session_id": identity["browser_session_id"],
        "authorization_ref": identity["authorization_ref"],
        **_session_claims(install, role="owner"),
    })
    assert remote_access.parse_session_cookie(install, inline_cookie, road=None) is None
    assert client(inline_cookie).get("/api/devices", base_url=ORIGIN).status_code == 401
    with get_cached_sqlite_engine().connect() as conn:
        assert conn.scalar(
            select(remote_access_authorizations.c.id).where(remote_access_authorizations.c.subject == "member")
        ) is None


def test_busy_database_refuses_request_without_signing_out_client(install):
    """A temporarily locked database refuses requests with 503 and leaves the client signed in."""
    import sqlite3
    import threading
    from config import paths
    from storage import db

    cookie = remote_access.make_session_cookie(
        install,
        "owner@test.invalid",
        "owner",
        session_claims=_session_claims(install, role="owner"),
        device_headers={"User-Agent": "AvibeIOS/1.0"},
    )
    c = client(cookie)
    assert c.get("/api/devices", base_url=ORIGIN).status_code == 200

    # Exercise a real SQLite EXCLUSIVE lock blocking readers past busy_timeout.
    db_path = paths.get_sqlite_state_path()
    db.dispose_cached_sqlite_engines()
    with sqlite3.connect(db_path, isolation_level=None) as setup:
        setup.execute("PRAGMA journal_mode = DELETE")
    engine = get_cached_sqlite_engine()

    @event.listens_for(engine, "connect")
    def _short_timeout(dbapi_connection, _record):
        dbapi_connection.execute("PRAGMA journal_mode = DELETE")
        dbapi_connection.execute("PRAGMA busy_timeout = 150")

    with engine.connect() as warm:
        warm.exec_driver_sql("SELECT 1")

    locked = threading.Event()
    release = threading.Event()

    def hold_exclusive_lock():
        holder = sqlite3.connect(db_path, isolation_level=None)
        try:
            holder.execute("BEGIN EXCLUSIVE")
            locked.set()
            release.wait(timeout=10.0)
        finally:
            if holder.in_transaction:
                holder.execute("ROLLBACK")
            holder.close()

    thread = threading.Thread(target=hold_exclusive_lock, daemon=True)
    thread.start()
    assert locked.wait(timeout=2.0)
    try:
        api = c.get("/api/devices", base_url=ORIGIN)
        assert api.status_code == 503
        assert api.get_json() == {"ok": False, "error": "remote_access_authorization_unavailable"}
        assert not any(
            h.startswith(remote_access.SESSION_COOKIE_NAME + "=")
            for h in api.headers.getlist("Set-Cookie")
        )

        session_view = c.get("/api/session", base_url=ORIGIN)
        assert session_view.status_code == 200
        body = session_view.get_json()
        assert body["authenticated"] is True
        assert body["authorization_state"] == "unavailable"
        assert not any(
            h.startswith(remote_access.SESSION_COOKIE_NAME + "=")
            for h in session_view.headers.getlist("Set-Cookie")
        )

        token = c.get("/api/cloud/token", base_url=ORIGIN)
        assert token.status_code == 503
        assert token.get_json()["error"] == "remote_access_authorization_unavailable"
    finally:
        release.set()
        thread.join(timeout=2.0)
        event.remove(engine, "connect", _short_timeout)
        db.dispose_cached_sqlite_engines()

    # After the lock clears, the exact same client cookie is still signed in.
    assert c.get("/api/devices", base_url=ORIGIN).status_code == 200
    after = c.get("/api/session", base_url=ORIGIN).get_json()
    assert after["authenticated"] is True and after["authorization_state"] == "current"


@pytest.mark.parametrize("instance_kind", ["personal", "organization"])
def test_cookie_never_outlives_its_register_row_across_renewals(install, monkeypatch, instance_kind):
    """Across every renewal up to the 90-day cap, the register row lasts at least as long as the cookie."""
    from tests.test_remote_access_vibe_cloud import _pin_clock

    day = 24 * 60 * 60
    start = 1_800_000_000
    clock = _pin_clock(monkeypatch, start)
    install.remote_access.vibe_cloud.instance_kind = instance_kind
    install.save()
    cookie = login(install, "member", "member")
    sid = remote_access.parse_session_identity(install, cookie)["browser_session_id"]

    # Pre-flag cookies whose row was already recorded stay admitted and renew cleanly.
    payload = json.loads(urllib.parse.unquote(cookie.rsplit(".", 1)[0]))
    payload.pop("device_registered", None)
    without_flag = remote_access._encode_session_cookie(install.remote_access.vibe_cloud.session_secret, payload)
    assert remote_access.parse_session_identity(install, without_flag) is not None

    cap = start + remote_access.SESSION_ABSOLUTE_TTL_SECONDS
    while clock["now"] + day + 1 < cap:
        clock["now"] += day + 1
        identity = remote_access.parse_session_identity(install, cookie)
        assert identity is not None
        if remote_access.session_needs_renewal(identity, now=clock["now"], instance_kind=instance_kind):
            cookie = remote_access.renew_session_cookie(install, identity)
            identity = remote_access.parse_session_identity(install, cookie)
            assert identity is not None
        with get_cached_sqlite_engine().connect() as conn:
            row_cookie_exp, row_expires_at = conn.execute(
                select(remote_device_sessions.c.cookie_exp, remote_device_sessions.c.expires_at)
                .where(remote_device_sessions.c.session_id == sid)
            ).one()
        assert row_cookie_exp >= identity["exp"]
        assert row_expires_at == cap and row_expires_at >= identity["exp"]

    clock["now"] = cap - 1
    assert remote_access.parse_session_identity(install, cookie) is not None
    clock["now"] = cap
    assert remote_access.parse_session_identity(install, cookie) is None


@pytest.mark.parametrize("instance_kind", ["personal", "organization"])
def test_six_concurrent_page_requests_keep_registered_session_admitted(install, instance_kind):
    """Six parallel requests from one signed-in page all pass without disturbing the register row."""
    from concurrent.futures import ThreadPoolExecutor

    cloud = install.remote_access.vibe_cloud
    cloud.instance_kind = instance_kind
    cloud.instance_secret = "fixture-runtime-credential"
    cloud.backend_url = "https://backend.test"
    install.save()
    assert remote_access.binding_is_ready(install)
    remote_access._replace_authorization_revision(install, 41)
    claims = {
        **_session_claims(install, role="owner"),
        "vibe_instance_authorization_revision": 41,
    }
    if instance_kind == "organization":
        claims.update({
            "vibe_organization_id": "org_test",
            "vibe_organization_member_id": "mem_owner",
            "vibe_organization_role": "admin",
            "vibe_group_ids": [],
        })
    cookie = remote_access.make_session_cookie(
        install,
        "owner@test.invalid",
        "owner",
        session_claims=claims,
    )

    def fetch(path):
        response = client(cookie).get(path, base_url=ORIGIN)
        return response.status_code, response.get_json()

    paths_to_hit = ["/api/session", "/api/devices", "/api/session", "/api/devices", "/api/session", "/api/devices"]
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(fetch, paths_to_hit))
    assert [status for status, _ in results] == [200] * 6
    for path, (_status, body) in zip(paths_to_hit, results):
        if path == "/api/session":
            assert body["authenticated"] is True and body["authorization_state"] == "current"
