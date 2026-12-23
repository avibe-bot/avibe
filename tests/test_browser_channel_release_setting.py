"""The owner setting selects the existing encrypted channel on process start."""

import json
from pathlib import Path
import sys
from unittest.mock import Mock

from fastapi.testclient import TestClient
from starlette.routing import WebSocketRoute
import pytest

from config import V2Config, paths
from core import device_channel_release, internal_server
from tests.ui_server_test_helpers import csrf_headers
from vibe import cli, ui_server
from vibe.ui_browser_account_channel import CONNECTION_PATH, EXTENSION_ORIGINS_ENV
from vibe.ui_browser_channel_routes import SOCKET_PATH, TICKET_PATH

SETTING = "/api/settings/browser-extension"
IPC_PATH = "/internal/browser-channel/{operation}"
EXTENSION = "chrome-extension://" + "a" * 32


@pytest.fixture(autouse=True)
def isolated_startup(monkeypatch):
    monkeypatch.setattr(device_channel_release, "_browser_account_opt_in", False)
    monkeypatch.setattr(ui_server.app.router, "routes", ui_server.app.router.routes.copy())
    monkeypatch.setenv(EXTENSION_ORIGINS_ENV, EXTENSION)


def test_legacy_config_default_and_local_owner_restart_boundary():
    config = V2Config.default()
    config.save()
    path = paths.get_config_path()
    old = json.loads(path.read_text())
    del old["runtime"]["browser_account_channel_enabled"]
    path.write_text(json.dumps(old))

    device_channel_release.configure_browser_channel_at_startup()
    ui_server._register_browser_routes(ui_server.app)
    assert not device_channel_release.browser_channel_enabled()
    assert not any(route.path == CONNECTION_PATH for route in ui_server.app.routes)
    assert IPC_PATH not in {route.path for route in internal_server.create_app(Mock()).routes}

    client = ui_server.app.test_client()
    assert client.get(SETTING).get_json() == {"enabled": False}
    assert client.get(CONNECTION_PATH).status_code == 404
    assert client.put(SETTING, json={"enabled": True}).status_code == 403
    csrf = csrf_headers(client)
    for payload in ({"enabled": "true"}, {"enabled": True, "legacy": True}):
        assert client.put(SETTING, json=payload, headers=csrf).status_code == 400
    assert client.put(SETTING, json={"enabled": True}, headers=csrf).get_json() == {"enabled": True}
    assert V2Config.load().runtime.browser_account_channel_enabled is True
    assert client.get(SETTING).get_json() == {"enabled": True}
    assert "browser_account_channel_enabled" not in client.get("/api/config").get_json()["runtime"]
    assert client.post("/api/config", json={"show_duration": False}, headers=csrf).status_code == 200
    assert V2Config.load().runtime.browser_account_channel_enabled is True
    assert client.get(CONNECTION_PATH).status_code == 404
    assert not device_channel_release.browser_channel_enabled()

    # Construct both real routing tables in the next process configuration.
    device_channel_release.configure_browser_channel_at_startup()
    ui_server._register_browser_routes(ui_server.app)
    assert not device_channel_release.SHIPS_BROWSER_CONNECTION
    public = {route.path for route in ui_server.app.routes}
    assert CONNECTION_PATH in public and TICKET_PATH not in public
    assert not any(isinstance(route, WebSocketRoute) and route.path == SOCKET_PATH for route in ui_server.app.routes)
    assert IPC_PATH in {route.path for route in internal_server.create_app(Mock()).routes}
    # The GET reaches the guarded route before the SPA fallback. A missing
    # extension origin is still rejected; the configured origin gets CORS.
    assert client.get(CONNECTION_PATH).status_code == 403
    with TestClient(ui_server.app, base_url="https://127.0.0.1", client=("127.0.0.1", 55000)) as https:
        response = https.options(CONNECTION_PATH, headers={
            "Origin": EXTENSION, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type",
        })
    assert response.status_code == 204
    assert response.headers["access-control-allow-origin"] == EXTENSION

    assert client.put(SETTING, json={"enabled": False}, headers=csrf).get_json() == {"enabled": False}
    assert device_channel_release.browser_account_channel_enabled()
    device_channel_release.configure_browser_channel_at_startup()
    assert not device_channel_release.browser_account_channel_enabled()


def test_tab_help_follows_the_saved_owner_setting(monkeypatch, capsys):
    config = V2Config.default()
    build_parser = cli.build_parser
    calls = []

    def build(**options):
        calls.append(options)
        return build_parser(**options)

    monkeypatch.setattr(cli, "cache_running_vibe_path", lambda: None)
    monkeypatch.setattr(cli, "build_parser", build)
    monkeypatch.setattr(sys, "argv", ["vibe", "device", "tab", "--help"])
    for enabled in (False, True):
        config.runtime.browser_account_channel_enabled = enabled
        config.save()
        with pytest.raises(SystemExit) as result:
            cli.main()
        output = capsys.readouterr()
        assert result.value.code == (0 if enabled else 2)
        assert ("snapshot" in output.out) == enabled
    assert calls == [{}, {"account_browser": True}]


@pytest.mark.parametrize("bad_input", ["missing", "malformed_json", "invalid_type", "unreadable"])
def test_config_read_failure_fails_closed(bad_input, monkeypatch):
    config = V2Config.default()
    config.runtime.browser_account_channel_enabled = True
    config.save()
    path: Path = paths.get_config_path()
    if bad_input == "missing":
        path.unlink()
    elif bad_input == "malformed_json":
        path.write_text("{")
    elif bad_input == "invalid_type":
        payload = json.loads(path.read_text())
        payload["runtime"]["browser_account_channel_enabled"] = "true"
        path.write_text(json.dumps(payload))
        assert V2Config.load().runtime.browser_account_channel_enabled is False
    else:
        def unreadable(*args, **kwargs):
            raise PermissionError
        monkeypatch.setattr(V2Config, "load", unreadable)
    assert device_channel_release.configured_browser_account_channel() is False
    device_channel_release.configure_browser_channel_at_startup()
    assert not device_channel_release.browser_account_channel_enabled()

    default_parser = cli.build_parser()
    monkeypatch.setattr(cli, "cache_running_vibe_path", lambda: None)
    monkeypatch.setattr(cli, "build_parser", lambda: default_parser)
    monkeypatch.setattr(sys, "argv", ["vibe", "device", "tab", "--help"])
    with pytest.raises(SystemExit) as result:
        cli.main()
    assert result.value.code == 2
