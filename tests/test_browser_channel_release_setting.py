"""Browser access uses one durable choice and the existing owner boundary."""

import json
from sqlite3 import OperationalError
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from starlette.routing import WebSocketRoute
from starlette.testclient import TestClient

from config import V2Config, paths
from config.v2_config import RemoteAccessConfig
from core import browser_channel_runtime, device_channel_release, internal_server
from storage import browser_channel_lifecycle as lifecycle
from storage.device_channel_registry import settings_writer
from storage.importer import ensure_sqlite_state
from tests.ui_server_test_helpers import _mock_interface, _save_config, csrf_headers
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
    assert client.get(SETTING).get_json() == {"enabled": False, "activation": "off", "can_enable": True}
    assert client.get(CONNECTION_PATH).status_code == 404
    assert client.put(SETTING, json={"enabled": True}).status_code == 403
    csrf = csrf_headers(client)
    for payload in ({"enabled": "true"}, {"enabled": True, "legacy": True}):
        assert client.put(SETTING, json=payload, headers=csrf).status_code == 400
    assert client.put(SETTING, json={"enabled": True}, headers=csrf).get_json() == {
        "enabled": True, "activation": "restart_required", "can_enable": True, "decision_id": lifecycle.read().id,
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
        assert response.get_json() == {"enabled": True, "activation": expected, "can_enable": True, "decision_id": transition.id}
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
    assert lifecycle.read() == transition
    response = ui_server.app.test_client().get(SETTING)
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    view = response.get_json()
    assert view["enabled"] and view["decision_id"] == transition.id
    assert view["blocked"] in {"config", "unpaired"}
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
    opened = setting.save_choice(True, OWNER).transition
    monkeypatch.setattr(setting, "release_ready", lambda: False)
    internal_client.health_identity.return_value = None
    assert client.get(SETTING).get_json()["decision_id"] == opened.id
    result = client.put(SETTING, json={"enabled": False, "decision_id": opened.id}, headers=csrf)
    assert result.get_json() == {"enabled": False, "activation": "off", "can_enable": False, "closure": "closed"}
    assert client.get(SETTING).get_json() == {"enabled": False, "activation": "off", "can_enable": False}


def test_close_applies_immediately_and_each_open_requires_its_own_generation():
    initial = setting.save_choice(True, OWNER).transition
    device_channel_release.configure_browser_channel_at_startup()
    close_one = setting.save_choice(False, OWNER, expected_decision=initial.id).transition
    assert not device_channel_release.browser_account_channel_available()
    assert setting.save_choice(False, OWNER).transition == close_one
    open_again = setting.save_choice(True, OWNER).transition
    with pytest.raises(setting.DecisionChanged):
        setting.save_choice(False, OWNER, expected_decision=initial.id)
    assert lifecycle.read() == open_again
    assert not device_channel_release.browser_account_channel_available()
    device_channel_release.configure_browser_channel_at_startup()
    assert device_channel_release.browser_account_channel_available()
    close_two = setting.save_choice(False, OWNER, expected_decision=open_again.id).transition
    assert len({initial.id, close_one.id, open_again.id, close_two.id}) == 4
    assert lifecycle.read() == close_two and close_two.phase == "off"
    assert not device_channel_release.browser_account_channel_available()


def test_historical_retirement_does_not_touch_current_decision():
    from storage.device_registry import retire_binding

    on = setting.save_choice(True, OWNER).transition
    retire_binding("historical-not-current", epoch="historic", now=1)
    assert lifecycle.read() == on
    off = setting.save_choice(False, OWNER, expected_decision=on.id).transition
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


def test_never_enabled_with_config_damage_or_db_busy_stays_hidden(monkeypatch):
    client = ui_server.app.test_client()
    csrf = csrf_headers(client)
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_EXTENSION_READY", False)
    monkeypatch.setattr(setting, "release_ready", lambda: False)
    with monkeypatch.context() as damaged:
        config = Mock(side_effect=setting.ConfigRepairRequired)
        damaged.setattr(setting, "_trusted_config", config)
        assert client.get(SETTING).get_json() == {"enabled": False, "activation": "off", "can_enable": False}
        assert client.put(SETTING, json={"enabled": False}, headers=csrf).status_code == 200
        config.assert_not_called()
    monkeypatch.setattr(setting.lifecycle, "read", Mock(side_effect=OperationalError("database is locked")))
    busy = client.get(SETTING)
    assert busy.status_code == 503 and busy.get_json() == {"code": "browser_channel_settings_unavailable"}
    assert client.put(SETTING, json={"enabled": False}, headers=csrf).status_code == 503


def test_direct_loopback_can_close_a_saved_decision_with_malformed_config():
    client = ui_server.app.test_client()
    csrf = csrf_headers(client)
    chosen = setting.save_choice(True, OWNER).transition
    paths.get_config_path().write_text("{")
    assert client.get(SETTING).get_json()["decision_id"] == chosen.id
    response = client.put(SETTING, json={"enabled": False, "decision_id": chosen.id}, headers=csrf)
    assert response.status_code == 200 and response.get_json()["closure"] == "closed"
    assert lifecycle.read().phase == "off"


@pytest.mark.parametrize("ingress", ["local_proxy", "lan_setup"])
def test_non_loopback_local_owner_cannot_close_the_recorded_decision(ingress, monkeypatch):
    chosen = setting.save_choice(True, OWNER).transition
    config = V2Config.load()
    if ingress == "lan_setup":
        host, peer = "192.168.70.5", "192.168.70.20"
        config.ui.setup_host = host
        config.remote_access = RemoteAccessConfig()
        _mock_interface(monkeypatch, host, 24)
        base_url = origin = f"http://{host}"
        forwarded = {}
    else:
        peer = "192.168.70.20"
        monkeypatch.setenv(ui_server.TRUSTED_PROXY_IPS_ENV, peer)
        base_url = "http://127.0.0.1"
        origin = "https://workbench.example.test"
        config.ui.trusted_public_origins = [origin]
        forwarded = {"X-Forwarded-Host": "workbench.example.test", "X-Forwarded-Proto": "https"}
    config.save()
    client = TestClient(ui_server.app, base_url=base_url, client=(peer, 54678))
    csrf = client.get("/api/csrf-token", headers=forwarded)
    assert csrf.status_code == 200, csrf.text
    token = csrf.json()["csrf_token"]
    current = client.get(SETTING, headers=forwarded)
    assert current.status_code == 200, current.text
    assert current.json()["decision_id"] == chosen.id
    response = client.put(
        SETTING, json={"enabled": False, "decision_id": chosen.id},
        headers={**forwarded, "Origin": origin, "X-Vibe-CSRF-Token": token,
                 "Cookie": f"vibe_csrf_token={token}"},
    )
    assert response.status_code == 403 and response.json() == {"ok": False, "code": "not_owner"}
    assert lifecycle.read() == chosen


def test_paused_and_unpaired_config_keeps_known_off_available_without_repair():
    client = ui_server.app.test_client()
    csrf = csrf_headers(client)
    opened = setting.save_choice(True, OWNER).transition
    config = V2Config.load()
    config.remote_access.vibe_cloud.enabled = False
    config.save()
    paused = client.get(SETTING).get_json()
    assert paused["blocked"] == "paused" and paused["enabled"] and not paused["can_enable"]
    assert paused["decision_id"] == opened.id
    assert client.put(SETTING, json={"enabled": False, "decision_id": opened.id}, headers=csrf).get_json()["closure"] == "closed"
    config = V2Config.load()
    config.remote_access.vibe_cloud.instance_id = ""
    config.save()
    assert client.get(SETTING).get_json() == {"enabled": False, "activation": "off", "can_enable": False}
    refused = client.put(SETTING, json={"enabled": True}, headers=csrf)
    assert refused.status_code == 409 and refused.get_json()["code"] == "browser_channel_pairing_unavailable"


def test_binding_changes_allow_fresh_choice_but_not_off_from_old_page():
    from storage.device_registry import retire_binding

    client = ui_server.app.test_client()
    csrf = csrf_headers(client)
    prior = setting.save_choice(True, OWNER).transition
    config = V2Config.load()
    config.remote_access.vibe_cloud.instance_id = "replacement-instance"
    config.save()
    mismatched = client.get(SETTING).get_json()
    assert mismatched["enabled"] and mismatched["blocked"] == "pairing_changed"
    assert client.put(SETTING, json={"enabled": True}, headers=csrf).status_code == 409
    retire_binding(prior.scope[1], epoch=prior.scope[2], now=1)
    assert client.get(SETTING).get_json() == {"enabled": False, "activation": "off", "can_enable": True}
    enabled = client.put(SETTING, json={"enabled": True}, headers=csrf).get_json()
    assert enabled["enabled"] and enabled["decision_id"] != prior.id
    refused = client.put(SETTING, json={"enabled": False, "decision_id": prior.id}, headers=csrf)
    assert refused.status_code == 409 and refused.get_json()["code"] == "browser_channel_decision_changed"
    assert lifecycle.read().id == enabled["decision_id"]
    assert client.put(
        SETTING, json={"enabled": False, "decision_id": enabled["decision_id"]}, headers=csrf,
    ).get_json()["closure"] == "closed"
