"""Withdrawal through the instance's canonical, throttled native ingress."""

import secrets
from sqlite3 import OperationalError

from vibe import ui_server
from vibe import ui_device_channel_routes as routes
from tests.fixtures.device_fresh_paired import fresh_paired_home  # noqa: F401
from tests.fixtures.device_serving_origin import serving_device_origin  # noqa: F401


def test_inactive_release_registers_no_channel_and_opens_no_storage(monkeypatch):
    import pytest
    from core import device_channel_release
    from core.handlers import devices
    from core.mobile_health_contract import MobileError

    from vibe.authorization import required_instance_role
    assert not device_channel_release.SHIPS_V1
    assert required_instance_role('POST', routes.SIGNED_LINK_PATH) == 'owner'
    paths = {route.path for route in ui_server.app.routes}
    assert paths.isdisjoint({routes.SIGNED_LINK_PATH, routes.REDEEM_PATH, routes.MANIFEST_PATH, routes.LINK_PATH})
    def unexpected(*args):
        pytest.fail('disabled service reached storage or owner authority')
    monkeypatch.setattr(devices, 'get_cached_sqlite_engine', unexpected)
    monkeypatch.setattr(devices, 'live_owner', unexpected)
    monkeypatch.setattr(routes, 'get_cached_sqlite_engine', unexpected)
    for service, args in [(devices.issue_link, (None, None, {})), (devices.redeem_link, ({}, None)),
                          (devices.report_manifest, ('', {})), (routes._close, ('', None))]:
        with pytest.raises(MobileError) as refusal:
            service(*args)
        assert refusal.value.status == 404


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
