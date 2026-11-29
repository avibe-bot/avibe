"""Withdrawal through the instance's canonical, throttled native ingress."""

import secrets
from sqlite3 import OperationalError

from vibe import ui_server
from vibe import ui_device_channel_routes as routes
from storage.importer import ensure_sqlite_state


def test_candidate_withdrawal_has_no_oracle_and_fails_closed_on_io_error(monkeypatch):
    ensure_sqlite_state()
    client = ui_server.app.test_client()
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
    assert ordinary.status_code == 401 and ordinary.json() == {"ok": False, "code": "unknown_credential"}
    assert client.request("DELETE", path, headers=headers, json={"code": None}).status_code == 422
    assert client.delete(path, headers={}).json() == {"ok": False, "code": "device_unauthorized"}
    assert client.delete(path + "?other=1", headers=headers).json() == {"ok": False, "code": "device_unauthorized"}

    def uncertain(*_):
        raise OperationalError("fixture: uncertain commit")

    monkeypatch.setattr(routes, "_close", uncertain)
    retry = withdraw()
    assert retry.status_code == 503 and retry.json() == {"ok": False, "code": "registry_unavailable"}
