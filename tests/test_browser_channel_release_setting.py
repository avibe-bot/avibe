"""Browser access uses one durable choice and the existing owner boundary."""

import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from starlette.routing import WebSocketRoute

from config import V2Config, paths
from core import browser_channel_runtime, device_channel_release, internal_server
from storage import browser_channel_lifecycle as lifecycle
from storage.device_channel_registry import settings_writer
from storage.importer import ensure_sqlite_state
from tests.ui_server_test_helpers import _save_config, csrf_headers
from vibe import browser_channel_setting as setting, cli, internal_client, ui_server
from vibe.ui_browser_account_channel import CONNECTION_PATH
from vibe.ui_browser_channel_routes import SOCKET_PATH, TICKET_PATH

SETTING = "/api/settings/browser-extension"
IPC_PATH = "/internal/browser-channel/{operation}"
OWNER = SimpleNamespace(can_change_owner_machine_settings=True, is_remote=False)
CONTROLLER = "1" * 32
UI = "2" * 32


@pytest.fixture(autouse=True)
def isolated_startup(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(device_channel_release, "_browser_account_generation", None)
    monkeypatch.setattr(ui_server.app.router, "routes", ui_server.app.router.routes.copy())
    monkeypatch.setattr(setting, "release_ready", lambda: True)
    monkeypatch.setattr(browser_channel_runtime, "owner", lambda role: UI if role == "ui" else CONTROLLER)
    monkeypatch.setattr(internal_client, "health_identity", AsyncMock(return_value={
        "browser_account_loaded_generation": False, "browser_account_owner": CONTROLLER,
    }))
    _save_config(tmp_path, paired=True)
    ensure_sqlite_state()


def test_default_and_startup_route_boundary():
    device_channel_release.configure_browser_channel_at_startup()
    ui_server._register_browser_routes(ui_server.app)
    assert not device_channel_release.browser_channel_enabled()
    assert not any(route.path == CONNECTION_PATH for route in ui_server.app.routes)
    assert IPC_PATH not in {route.path for route in internal_server.create_app(Mock()).routes}

    client = ui_server.app.test_client()
    assert client.get(SETTING).get_json() == {"enabled": False, "activation": "applied", "can_enable": True}
    assert client.get(CONNECTION_PATH).status_code == 404
    assert client.put(SETTING, json={"enabled": True}).status_code == 403
    csrf = csrf_headers(client)
    for payload in ({"enabled": "true"}, {"enabled": True, "legacy": True}):
        assert client.put(SETTING, json=payload, headers=csrf).status_code == 400
    assert client.put(SETTING, json={"enabled": True}, headers=csrf).get_json() == {
        "enabled": True, "activation": "restart_required", "can_enable": True,
    }
    assert lifecycle.read().phase == "on"
    assert "browser_account_channel_enabled" not in client.get("/api/config").get_json()["runtime"]
    assert client.post("/api/config", json={"show_duration": False}, headers=csrf).status_code == 200
    assert setting.read_choice().enabled
    assert client.get(CONNECTION_PATH).status_code == 404
    assert not device_channel_release.browser_channel_enabled()
    device_channel_release.configure_browser_channel_at_startup()
    ui_server._register_browser_routes(ui_server.app)
    public = {route.path for route in ui_server.app.routes}
    assert CONNECTION_PATH in public and TICKET_PATH not in public
    assert not any(isinstance(route, WebSocketRoute) and route.path == SOCKET_PATH for route in ui_server.app.routes)
    assert IPC_PATH in {route.path for route in internal_server.create_app(Mock()).routes}
    assert client.get(SETTING).get_json()["activation"] == "restart_required"
    internal_client.health_identity.return_value["browser_account_loaded_generation"] = lifecycle.read().id
    assert client.get(SETTING).get_json()["activation"] == "applied"


def test_saved_on_with_missing_or_wrong_peer_generation(monkeypatch):
    transition = setting.save_choice(True, OWNER).transition
    device_channel_release.configure_browser_channel_at_startup()
    client = ui_server.app.test_client()
    cases = (
        (None, "unknown"),
        ({"browser_account_owner": CONTROLLER}, "unknown"),
        ({"browser_account_owner": CONTROLLER, "browser_account_loaded_generation": "3" * 32}, "restart_required"),
        ({"browser_account_loaded_generation": transition.id}, "unknown"),
        ({"browser_account_owner": CONTROLLER, "browser_account_loaded_generation": transition.id}, "applied"),
    )
    for health, expected in cases:
        internal_client.health_identity.return_value = health
        response = client.get(SETTING)
        assert response.get_json() == {"enabled": True, "activation": expected, "can_enable": True}
        assert response.headers["Cache-Control"] == "no-store"


def test_tab_help_follows_the_saved_owner_setting(monkeypatch, capsys):
    parser = cli.build_parser
    calls = []

    def build(**options):
        calls.append(options)
        return parser(**options)

    monkeypatch.setattr(cli, "cache_running_vibe_path", lambda: None)
    monkeypatch.setattr(cli, "build_parser", build)
    monkeypatch.setattr(sys, "argv", ["vibe", "device", "tab", "--help"])
    for enabled in False, True:
        if enabled:
            setting.save_choice(True, OWNER)
        with pytest.raises(SystemExit) as result:
            cli.main()
        assert result.value.code == (0 if enabled else 2)
        assert ("snapshot" in capsys.readouterr().out) == enabled
    assert calls == [{}, {"account_browser": True}]


@pytest.mark.parametrize("damage", ["missing", "malformed", "recovered", "empty_scope"])
def test_invalid_scope_pauses_without_certifying_a_close(damage):
    transition = setting.save_choice(True, OWNER).transition
    device_channel_release.configure_browser_channel_at_startup()
    path = paths.get_config_path()
    saved = path.read_bytes()
    if damage == "missing":
        path.unlink()
    elif damage == "malformed":
        path.write_text("{")
    elif damage == "recovered":
        bad = json.loads(saved)
        bad["runtime"]["skill_observability_enabled"] = "invalid"
        path.write_text(json.dumps(bad))
    else:
        bad = V2Config.load()
        bad.remote_access.vibe_cloud.instance_id = ""
        bad.save()
    assert not device_channel_release.browser_account_channel_available()
    with pytest.raises(setting.ConfigRepairRequired):
        setting.save_choice(False, OWNER)
    assert lifecycle.read() == transition
    response = ui_server.app.test_client().get(SETTING)
    assert response.status_code == 409 and response.headers["Cache-Control"] == "no-store"
    path.write_bytes(saved)
    assert setting.read_choice().enabled
    assert device_channel_release.browser_account_channel_available()


def test_release_not_ready_does_not_hide_close(monkeypatch):
    client = ui_server.app.test_client()
    csrf = csrf_headers(client)
    with monkeypatch.context() as unavailable:
        unavailable.setattr(setting, "release_ready", lambda: False)
        assert not client.get(SETTING).get_json()["can_enable"]
        refused = client.put(SETTING, json={"enabled": True}, headers=csrf)
        assert refused.status_code == 409 and refused.get_json()["code"] == "browser_channel_release_not_ready"
    setting.save_choice(True, OWNER)
    monkeypatch.setattr(setting, "release_ready", lambda: False)
    internal_client.health_identity.return_value = None
    assert client.get(SETTING).get_json()["enabled"]
    result = client.put(SETTING, json={"enabled": False}, headers=csrf)
    assert result.get_json() == {"enabled": False, "activation": "applied", "can_enable": False, "closure": "closed"}


def test_close_applies_immediately_and_each_open_requires_its_own_generation():
    initial = setting.save_choice(True, OWNER).transition
    device_channel_release.configure_browser_channel_at_startup()
    close_one = setting.save_choice(False, OWNER).transition
    assert not device_channel_release.browser_account_channel_available()
    assert setting.save_choice(False, OWNER).transition == close_one
    open_again = setting.save_choice(True, OWNER).transition
    assert not device_channel_release.browser_account_channel_available()
    device_channel_release.configure_browser_channel_at_startup()
    assert device_channel_release.browser_account_channel_available()
    close_two = setting.save_choice(False, OWNER).transition
    assert len({initial.id, close_one.id, open_again.id, close_two.id}) == 4
    assert lifecycle.read() == close_two and close_two.phase == "off"
    assert not device_channel_release.browser_account_channel_available()


def test_historical_retirement_does_not_touch_current_decision():
    from storage.device_registry import retire_binding

    on = setting.save_choice(True, OWNER).transition
    retire_binding("historical-not-current", epoch="historic", now=1)
    assert lifecycle.read() == on
    off = setting.save_choice(False, OWNER).transition
    retire_binding("historical-not-current", epoch="historic", now=1)
    assert lifecycle.read() == off
    retire_binding(off.scope[1], epoch=off.scope[2], now=1)
    assert lifecycle.read() == off
    assert setting.read_choice().transition is None


def test_first_enable_does_not_sweep(monkeypatch):
    sweep = Mock(side_effect=AssertionError("first enable swept grants"))
    monkeypatch.setattr(lifecycle, "end_instance_grants", sweep)
    with settings_writer() as db:
        assert lifecycle.read(db) is None
    assert setting.save_choice(True, OWNER).enabled
    sweep.assert_not_called()
