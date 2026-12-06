"""Settings › Experimental › Voice hardware: Owner-only routes over the plugin's code-pairing contract.

The plugin is optional and separately packaged; these routes are exercised with a contract double
(the same operations, argument names and error codes as ``avibe_device.v2_service``) and, when the
real plugin package exposes that contract, against it on loopback.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from config import paths
from tests.test_member_management_parity import management_http  # noqa: F401 - fixture
from vibe import voicebox_settings

BASE = "/api/settings/experimental/voicebox"
ROUTES = [("GET", BASE, None), ("POST", BASE + "/listener", {"action": "start"}),
          ("POST", BASE + "/bind", {"code": "123456", "bot_id": "main"}),
          ("POST", BASE + "/target", {"bot_id": "main"}),
          ("DELETE", BASE + "/pairing", {"binding_id": "0" * 32}),
          ("POST", BASE + "/reset", {"confirm": "reset"})]


class PairingError(ValueError):
    def __init__(self, code, **detail):
        super().__init__(code)
        self.code = code
        self.detail = detail


class FakeService:
    """In-memory stand-in honoring the v2 host contract, recording every call and its root."""

    API_VERSION = 2
    OPERATIONS = ("status", "start", "stop", "bind", "target", "unpair", "reset")

    def __init__(self):
        self.calls = []
        self.running = None
        self.binding = None
        self.code = "042137"
        self.unavailable = False

    def _status(self):
        if self.unavailable:
            return {"version": 2, "state": "unavailable", "paired": False, "binding": None,
                    "listener": self.running, "descriptor": None}
        return {"version": 2, "paired": self.binding is not None, "binding": self.binding,
                "listener": self.running, "descriptor": None if self.running is None else
                f"https://{self.running['host']}:{self.running['port']}/device/v2#{'A' * 43}"}

    def status(self, root):
        self.calls.append(("status", root))
        return self._status()

    def start(self, root, *, bind, port):
        self.calls.append(("start", root, bind, port))
        self.running = {"host": bind, "port": port}
        return self._status()

    def stop(self, root):
        self.calls.append(("stop", root))
        self.running = None
        return self._status()

    def bind(self, root, *, code, bot):
        self.calls.append(("bind", root, bot))
        if self.binding is not None:
            raise PairingError("occupied")
        if code != self.code or self.running is None:
            raise PairingError("wrong_or_expired")
        self.binding = {"binding_id": "b" * 32, "device_id": "02:00:00:00:00:01", "bot": bot,
                        "created_at": 1.0, "confirmed_at": None}
        return self._status()

    def target(self, root, *, bot):
        self.calls.append(("target", root, bot))
        if self.running is not None:
            raise PairingError("stop_device_before_target_change")
        self.binding = {**self.binding, "bot": bot}
        return self._status()

    def reset(self, root):
        self.calls.append(("reset", root))
        if self.running is not None:
            raise PairingError("stop_listener_first")
        self.unavailable, self.binding = False, None
        return self._status()

    def unpair(self, root, *, binding_id):
        self.calls.append(("unpair", root, binding_id))
        if self.binding is None or self.binding["binding_id"] != binding_id:
            raise PairingError("binding_changed")
        self.binding = None
        return self._status()


def give_main_a_model():
    """Installs create main from the built-in Vibey Agent with its model; an empty test home has none."""
    from core.vibe_agents import VibeAgentStore

    store = VibeAgentStore()
    store.update(store.ensure_main_bot_agent().name, model="synthetic-model")


@pytest.fixture
def plugin(management_http, monkeypatch):  # noqa: F811
    give_main_a_model()
    service = FakeService()
    monkeypatch.setattr(voicebox_settings, "load_plugin", lambda: (service, None))
    monkeypatch.setattr(voicebox_settings, "lan_address", lambda: "192.168.50.7")
    return service


@pytest.mark.parametrize("role", ["member", "editor", "viewer"])
def test_every_route_is_owner_only(management_http, plugin, role):  # noqa: F811
    request = management_http(role)
    for method, route, payload in ROUTES:
        response = request(method, route, payload=payload)
        assert response.status_code == 403, (role, method, route)
        assert response.get_json()["required_role"] == "owner"
    assert plugin.calls == []


def test_handler_verifies_the_owner_even_if_the_route_policy_were_wider(management_http, plugin, monkeypatch):  # noqa: F811
    from vibe import authorization, ui_server

    def lenient(method, path):
        return authorization.HttpAuthorizationPolicy("member")

    monkeypatch.setattr(ui_server, "http_authorization_policy", lenient, raising=False)
    monkeypatch.setattr(authorization, "http_authorization_policy", lenient)
    request = management_http("member")
    for method, route, payload in ROUTES:
        response = request(method, route, payload=payload)
        assert response.status_code == 403 and response.get_json()["error"] == "instance_access_forbidden"
    assert plugin.calls == []


@pytest.mark.parametrize("reason", ["missing", "outdated"])
def test_a_missing_or_older_plugin_is_a_normal_state(management_http, monkeypatch, reason):  # noqa: F811
    monkeypatch.setattr(voicebox_settings, "load_plugin", lambda: (None, reason))
    owner = management_http("owner")
    response = owner("GET", BASE)
    assert response.status_code == 200
    body = response.get_json()
    assert body["installed"] is False and body["reason"] == reason
    assert owner("POST", BASE + "/listener", payload={"action": "start"}).get_json()["error"] == "plugin_unsupported"


def test_owner_pairs_through_the_contract_without_any_secret_in_responses(management_http, plugin, caplog):  # noqa: F811
    owner = management_http("owner")
    first = owner("GET", BASE).get_json()
    assert first["installed"] and not first["running"] and not first["paired"]
    assert [call[0] for call in plugin.calls] == ["status"]  # Opening the page changes nothing.
    root = plugin.calls[0][1]
    assert root == paths.get_state_dir() / "voicebox"  # This instance's private directory.
    assert Path(root) != Path.home() / ".avibe-device"
    started = owner("POST", BASE + "/listener", payload={"action": "start"}).get_json()
    assert started["running"] and started["ota_address"].startswith("https://192.168.50.7:8766/device/v2#")
    assert plugin.calls[-1] == ("start", root, "192.168.50.7", 8766)
    wrong = owner("POST", BASE + "/bind", payload={"code": "000000", "bot_id": "main"})
    assert wrong.status_code == 422 and wrong.get_json() == {"ok": False, "error": "wrong_or_expired"}
    malformed = owner("POST", BASE + "/bind", payload={"code": "12345", "bot_id": "main"})
    assert malformed.status_code == 422 and plugin.calls[-1][0] == "bind"  # Rejected before the plugin.
    stranger = owner("POST", BASE + "/bind", payload={"code": plugin.code, "bot_id": "nobody"})
    assert stranger.status_code == 400 and stranger.get_json()["error"] == "invalid_bot"
    bound = owner("POST", BASE + "/bind", payload={"code": plugin.code, "bot_id": "main"})
    assert bound.status_code == 200
    body = bound.get_json()
    assert body["paired"] and body["binding"] == {"binding_id": "b" * 32, "device_id": "02:00:00:00:00:01",
                                                  "bot": "main", "confirmed": False}
    again = owner("POST", BASE + "/bind", payload={"code": plugin.code, "bot_id": "main"})
    assert again.status_code == 409 and again.get_json()["error"] == "occupied"
    busy = owner("POST", BASE + "/target", payload={"bot_id": "main"})
    assert busy.status_code == 409 and busy.get_json()["error"] == "stop_device_before_target_change"
    owner("POST", BASE + "/listener", payload={"action": "stop"})
    assert owner("POST", BASE + "/target", payload={"bot_id": "main"}).status_code == 200
    stale = owner("DELETE", BASE + "/pairing", payload={"binding_id": "c" * 32})
    assert stale.status_code == 409 and stale.get_json()["error"] == "binding_changed"
    assert plugin.binding is not None
    gone = owner("DELETE", BASE + "/pairing", payload={"binding_id": "b" * 32})
    assert gone.status_code == 200 and gone.get_json()["paired"] is False
    transcript = json.dumps([body]) + caplog.text
    assert plugin.code not in transcript
    assert all(root == call[1] for call in plugin.calls)


@pytest.mark.parametrize("route, payload", [
    (BASE + "/listener", {"action": "restart"}),
    (BASE + "/listener", {"action": "start", "state_dir": "/tmp/elsewhere"}),
    (BASE + "/bind", {"code": "123456"}),
    (BASE + "/bind", {"code": 123456, "bot_id": "main"}),
    (BASE + "/target", {"bot_id": ["main"]}),
])
def test_requests_are_allowlisted(management_http, plugin, route, payload):  # noqa: F811
    response = management_http("owner")("POST", route, payload=payload)
    assert response.status_code == 400 and response.get_json()["error"] == "invalid_request"
    assert all(call[0] == "status" for call in plugin.calls)


def test_no_lan_address_refuses_to_start(management_http, plugin, monkeypatch):  # noqa: F811
    monkeypatch.setattr(voicebox_settings, "lan_address", lambda: None)
    response = management_http("owner")("POST", BASE + "/listener", payload={"action": "start"})
    assert response.status_code == 409 and response.get_json()["error"] == "no_lan_address"
    assert plugin.running is None


def test_plugin_errors_leave_only_their_code(management_http, plugin, monkeypatch):  # noqa: F811
    def leaky(root, **kwargs):
        raise PairingError("something_internal", secret="should-not-leak")

    monkeypatch.setattr(plugin, "status", leaky)
    response = management_http("owner")("GET", BASE)
    assert response.status_code == 500
    assert response.get_json() == {"ok": False, "error": "voicebox_unavailable"}


def test_lan_address_is_private_ipv4_only(monkeypatch):
    import socket as socket_module

    class Probe:
        def __init__(self, *args):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def connect(self, address):
            pass

        def getsockname(self):
            return ("203.0.113.9", 1)

    monkeypatch.setattr(socket_module, "socket", Probe)
    monkeypatch.setitem(__import__("sys").modules, "psutil", type("P", (), {"net_if_addrs": staticmethod(
        lambda: {"en0": [type("A", (), {"family": socket_module.AF_INET, "address": "169.254.1.2"})(),
                         type("A", (), {"family": socket_module.AF_INET, "address": "10.0.0.8"})()]})}))
    assert voicebox_settings.lan_address() == "10.0.0.8"


def test_real_plugin_contract(tmp_path, monkeypatch):
    """The in-repo plugin exposes the v2 host contract this page needs."""
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "packaging" / "avibe-device"))
    service, reason = voicebox_settings.load_plugin()
    assert service is not None, f"in-repo plugin does not satisfy the settings contract: {reason}"
    settings = voicebox_settings.VoiceboxSettings([{"handle": "main", "display_name": "Vibey"}],
                                                  root=tmp_path / "voicebox", address=lambda: None)
    status = settings.status()
    assert status["installed"] and not status["paired"] and not status["running"]
    with pytest.raises(voicebox_settings.VoiceboxError) as refused:
        settings.bind("123456", "main")
    assert refused.value.code == "wrong_or_expired"
    with pytest.raises(voicebox_settings.VoiceboxError) as stale:
        settings.unpair("0" * 32)
    assert stale.value.code == "binding_changed"


def test_reset_is_explicit_and_only_way_out_of_an_unavailable_state(management_http, plugin):  # noqa: F811
    owner = management_http("owner")
    plugin.unavailable = True
    body = owner("GET", BASE).get_json()
    assert body["installed"] and body["state_unavailable"] and not body["paired"]
    assert owner("POST", BASE + "/reset", payload={"confirm": "yes"}).status_code == 400
    assert all(call[0] == "status" for call in plugin.calls)  # Nothing reset without the token.
    plugin.running = {"host": "192.168.50.7", "port": 8766}
    busy = owner("POST", BASE + "/reset", payload={"confirm": "reset"})
    assert busy.status_code == 409 and busy.get_json()["error"] == "stop_listener_first"
    plugin.running = None
    done = owner("POST", BASE + "/reset", payload={"confirm": "reset"}).get_json()
    assert done["ok"] and not done["state_unavailable"]


def test_only_bots_voice_can_talk_with_are_offered_or_accepted(management_http, plugin, monkeypatch):  # noqa: F811
    """The page and the voice runtime share one eligibility rule (core.bots.voice_target_refusal)."""
    from dataclasses import replace

    from core import bots as bot_module

    real_list = bot_module.BotService.list_bots

    def with_ineligible(self, *, authorization_context=None):
        found = real_list(self, authorization_context=authorization_context)
        main = next(bot for bot in found if bot.handle == "main")
        variants = {"coder": {"backend": "codex"}, "off": {"enabled": False}, "blank": {"model": " "}}
        return found + [replace(main, handle=handle, display_name=handle, agent=replace(main.agent, **change))
                        for handle, change in variants.items()]

    monkeypatch.setattr(bot_module.BotService, "list_bots", with_ineligible)
    owner = management_http("owner")
    base = "/api/settings/experimental/voicebox"
    offered = {bot["id"] for bot in owner("GET", base).get_json()["bots"]}
    assert "main" in offered and offered.isdisjoint({"coder", "off", "blank"})
    for handle in ("coder", "off", "blank"):
        refused = owner("POST", base + "/bind", payload={"code": "123456", "bot_id": handle})
        assert refused.status_code == 400 and refused.get_json()["error"] == "invalid_bot"
        refused = owner("POST", base + "/target", payload={"bot_id": handle})
        assert refused.status_code == 400 and refused.get_json()["error"] == "invalid_bot"
    assert not any(call[0] in {"bind", "target"} for call in plugin.calls)


@pytest.mark.parametrize(("change", "refusal"), [
    ({}, None), ({"backend": "codex"}, "device_target_backend"), ({"backend": "claude"}, "device_target_backend"),
    ({"enabled": False}, "device_target_disabled"), ({"archived_at": "2026-01-01T00:00:00Z"}, "device_target_disabled"),
    ({"model": ""}, "device_target_model"), ({"model": None}, "device_target_model"),
])
def test_voice_target_refusal(change, refusal):
    from dataclasses import fields, replace

    from core.bots import voice_target_refusal
    from core.vibe_agents import VibeAgent

    base = {f.name: None for f in fields(VibeAgent)}
    agent = VibeAgent(**{**base, "name": "main", "backend": "vibey", "model": "gpt", "enabled": True})
    assert voice_target_refusal(replace(agent, **change)) == refusal
