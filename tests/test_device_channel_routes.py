"""Withdrawal through the instance's canonical, throttled native ingress."""

import secrets
from sqlite3 import OperationalError

from vibe import ui_server
from vibe import ui_device_channel_routes as routes
from tests.fixtures.device_fresh_paired import fresh_paired_home  # noqa: F401
from tests.fixtures.device_serving_origin import serving_device_origin  # noqa: F401


def test_shipping_release_registers_native_routes_and_signed_self_routes():
    from core import device_channel_release
    from vibe.authorization import required_instance_role

    assert device_channel_release.SHIPS_V1 is True
    # The HTTP floor is any signed role; the handler checks the exact live SID and installation.
    for path in (routes.SIGNED_LINK_PATH, routes.SIGNED_APPROVAL_PATH):
        assert required_instance_role('POST', path) == 'viewer'
    # Self-initiated Health connect is strictly Owner-only at both HTTP and handler boundaries.
    assert required_instance_role('POST', routes.SIGNED_HEALTH_CONNECT_PATH) == 'owner'
    registered = {(method, route.path) for route in ui_server.app.routes for method in (getattr(route, 'methods', ()) or ())}
    assert routes.CHANNEL_NATIVE_ROUTES | {
        ('POST', routes.SIGNED_LINK_PATH),
        ('POST', routes.SIGNED_APPROVAL_PATH),
        ('POST', routes.SIGNED_HEALTH_CONNECT_PATH),
    } <= registered


def test_unproved_listener_refuses_native_work_without_forgetting_pair(monkeypatch):
    from tests.device_channel_fixture import enable_channel
    from core.handlers import devices

    enable_channel(monkeypatch)
    def unexpected(*args, **kwargs):
        raise AssertionError('unproved listener dispatched a phone operation')
    monkeypatch.setattr(devices, 'redeem_link', unexpected)
    monkeypatch.setattr(routes, '_close', unexpected)
    client = ui_server.app.test_client()
    for method, path in sorted(routes.CHANNEL_NATIVE_ROUTES):
        response = client.request(method, path, headers={'Authorization': 'Bearer ' + secrets.token_urlsafe(32)}, json={})
        assert response.status_code == 503, (method, path, response.content)
        assert response.json() == {'ok': False, 'code': 'device_channel_not_ready', 'device_channel': 0}
        assert response.headers['cache-control'] == 'no-store' and int(response.headers['retry-after']) > 0
    assert client.post(routes.REDEEM_PATH + '?invalid=1', json={}).status_code == 401


def test_candidate_withdrawal_has_no_oracle_and_fails_closed_on_io_error(monkeypatch, serving_device_origin, request):
    import httpx
    from vibe import api
    from tests.device_channel_fixture import enable_channel
    enable_channel(monkeypatch)
    client = httpx.Client(base_url=serving_device_origin, trust_env=False)
    request.addfinalizer(client.close)
    # Version metadata is orthogonal to proving this listener; never consult the release index here.
    monkeypatch.setattr(api, 'get_version_info', lambda: {'current': 'fixture'})
    version = client.get('/api/version')
    assert version.status_code == 200 and version.json()['device_channel'] == 1
    path = "/api/device/v1/link"
    token = secrets.token_urlsafe(32)
    headers = {"Authorization": "Bearer " + token}
    data = {"code": secrets.token_urlsafe(32)}

    def withdraw():
        return client.request("DELETE", path, headers=headers, json=data)

    response = withdraw()
    assert response.status_code == 204 and response.content == b""
    assert response.headers["cache-control"] == "no-store"
    ordinary = client.delete(path, headers=headers)
    assert ordinary.status_code == 401 and ordinary.json() == {'ok': False, 'code': 'unknown_credential', 'device_channel': 1}
    assert client.request("DELETE", path, headers=headers, json={"code": None}).status_code == 422
    assert client.delete(path, headers={}).json() == {'ok': False, 'code': 'device_unauthorized', 'device_channel': 1}
    assert client.delete(path + "?other=1", headers=headers).json() == {"ok": False, "code": "device_unauthorized"}

    def uncertain(*_):
        raise OperationalError("fixture: uncertain commit")

    monkeypatch.setattr(routes, "_close", uncertain)
    retry = withdraw()
    assert retry.status_code == 503 and retry.json() == {'ok': False, 'code': 'registry_unavailable', 'device_channel': 1}
