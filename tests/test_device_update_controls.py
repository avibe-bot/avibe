"""Ordinary update contracts independent of optional device storage."""
from types import SimpleNamespace

import pytest

from core import device_channel_release
from tests.ui_server_test_helpers import csrf_headers
from vibe import api, ui_server, upgrade


@pytest.mark.parametrize('switched', [False, True], ids=['released', 'switched-no-responder'])
def test_version_without_a_serving_device_generation(monkeypatch, switched):
    # A UI can accept a request without any paired, staged controller behind it.
    # Preserve the ordinary version fields; an absent key means legacy to the phone.
    ordinary = {'current': 'fixture', 'latest': 'fixture', 'has_update': False}
    monkeypatch.setattr(api, 'get_version_info', lambda: ordinary.copy())
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', switched)
    response = ui_server.app.test_client().get('/api/version', base_url='http://127.0.0.1:5123')
    assert response.status_code == 200
    payload = response.get_json()
    if switched:
        assert type(payload.get('device_channel')) is int and payload.pop('device_channel') == 0
        assert 'no-store' in response.headers['Cache-Control']
        assert int(response.headers['Retry-After']) > 0
    else:
        assert 'device_channel' not in payload
    assert payload == ordinary


def test_windows_pip_remains_a_permanent_installation_refusal(monkeypatch):
    client = ui_server.app.test_client()
    base_url = "http://127.0.0.1:5123"
    headers = csrf_headers(client, base_url)
    monkeypatch.setattr(upgrade, "is_desktop_managed_runtime", lambda *_a, **_kw: False)
    monkeypatch.setattr(api, "is_desktop_managed_runtime", lambda *_a, **_kw: False)
    monkeypatch.setattr(api.V2Config, "load", classmethod(lambda cls: SimpleNamespace(language="en")))
    monkeypatch.setattr(upgrade, "windows_pip_self_update_blocked", lambda: True)
    blocked = client.post(
        "/api/upgrade", json={"target_version": "3.2.11", "confirm_interrupt": False},
        headers=headers, base_url=base_url,
    )
    assert blocked.status_code == 200
    assert blocked.get_json() == api.self_update_refusal()
    assert blocked.get_json()["code"] == "windows_pip_install"
