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
        self.stuck = False
        self.start_error = None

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
        if self.start_error is not None:
            raise PairingError(self.start_error)
        if getattr(self, "hold", None) is not None:
            self.entered.set()
            self.hold.wait(5)
        self.running = {"host": bind, "port": port}
        return self._status()

    def stop(self, root):
        self.calls.append(("stop", root))
        if self.stuck:
            from avibe_device.v2 import PairingError

            raise PairingError("listener_still_running")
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


class FakeCodec:
    """The codec contract (core.voice_codec_runtime): status, install, uninstall."""

    def __init__(self, state="installed", source="shipped"):
        self.state, self.source, self.calls = state, source, []

    def status(self):
        return {"state": self.state, "source": self.source, "version": "1.5.2" if self.state == "installed" else None,
                "download_size": None}

    def install(self, progress=lambda step: None):
        self.calls.append("install")
        self.state = "installed"
        return {"ok": True, **self.status()}

    def uninstall(self):
        self.calls.append("uninstall")
        self.state = "missing"
        return {"ok": True, **self.status()}


def switch(value: bool) -> None:
    from storage import voice_hardware_setting
    from vibe import ui_server

    with ui_server._projects_engine().begin() as conn:
        voice_hardware_setting.set_enabled(conn, value)


def desired_running(model: str = "m5stack-cores3") -> bool | None:
    from storage import voice_hardware_setting
    from vibe import ui_server

    with ui_server._projects_engine().connect() as conn:
        return voice_hardware_setting.desired_running(conn, model)


@pytest.fixture
def codec(monkeypatch):
    from core import voice_codec_runtime

    fake = FakeCodec()
    for name in ("status", "install", "uninstall"):
        monkeypatch.setattr(voice_codec_runtime, name, getattr(fake, name))
    return fake


@pytest.fixture
def plugin(management_http, monkeypatch, codec):  # noqa: F811
    give_main_a_model()
    service = FakeService()
    monkeypatch.setattr(voicebox_settings, "load_plugin", lambda: (service, None))
    monkeypatch.setattr(voicebox_settings, "lan_address", lambda: "192.168.50.7")
    monkeypatch.setattr(voicebox_settings, "host_name", lambda: "Studio Mac")
    switch(True)
    def ensure(payload, **_kwargs):
        from core.control_requests import failure, result
        from core.device_listener import voicebox_change_lock
        from storage import voice_hardware_setting
        from vibe import ui_server

        assert payload["operation"] == "device.voice.listener"
        assert payload["arguments"] == {"action": "ensure", "model": "m5stack-cores3"}
        # The other process takes this lock. Holding it over IPC would deadlock.
        with voicebox_change_lock():
            with ui_server._projects_engine().connect() as conn:
                if not voice_hardware_setting.enabled(conn) or not voice_hardware_setting.desired_running(conn, "m5stack-cores3"):
                    return failure("listener_not_desired", "Not running")
            try:
                host = voicebox_settings.lan_address()
                if host is None:
                    return failure("no_lan_address", "Not running")
                service.start(voicebox_settings.state_dir(), bind=host, port=8766)
            except PairingError as error:
                return failure(error.code, "Not running")
            return result({"ok": True, "running": True})
    monkeypatch.setattr("vibe.internal_client.control_request_sync", ensure)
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
def test_a_missing_or_older_plugin_is_a_normal_state(management_http, monkeypatch, codec, reason):  # noqa: F811
    monkeypatch.setattr(voicebox_settings, "load_plugin", lambda: (None, reason))
    switch(True)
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
    assert desired_running() is True
    assert ("start", root, "192.168.50.7", 8766) in plugin.calls
    assert plugin.calls[-1] == ("status", root)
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
                                                  "bot": "main", "confirmed": False,
                                                  "model": "m5stack-cores3"}
    again = owner("POST", BASE + "/bind", payload={"code": plugin.code, "bot_id": "main"})
    assert again.status_code == 409 and again.get_json()["error"] == "occupied"
    busy = owner("POST", BASE + "/target", payload={"bot_id": "main"})
    assert busy.status_code == 409 and busy.get_json()["error"] == "stop_device_before_target_change"
    owner("POST", BASE + "/listener", payload={"action": "stop"})
    assert desired_running() is False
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
                                                  root=tmp_path / "voicebox", address=lambda: None,
                                                  codec=FakeCodec())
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


def test_status_names_the_model_the_computer_and_the_plugin(management_http, plugin, codec):  # noqa: F811
    body = management_http("owner")("GET", BASE).get_json()
    assert body["enabled"] is True and body["model"] == "m5stack-cores3"
    assert body["models"] == [{"id": "m5stack-cores3", "name": "M5Stack CoreS3"}]
    assert body["host_name"] == "Studio Mac"
    assert body["plugin"] == {"state": "installed", "source": "shipped", "version": "1.5.2", "download_size": None}
    explicit = management_http("owner")("GET", BASE + "?model=m5stack-cores3").get_json()
    assert explicit["model"] == "m5stack-cores3"
    unknown = management_http("owner")("GET", BASE + "?model=other-board")
    assert unknown.status_code == 400 and unknown.get_json()["error"] == "unknown_model"
    stranger = management_http("owner")("POST", BASE + "/listener", payload={"action": "start", "model": "other"})
    assert stranger.status_code == 400 and stranger.get_json()["error"] == "unknown_model"
    assert plugin.running is None


def test_the_released_pairing_directory_is_m5stack_cores3s():
    """Pairings made before models existed stay where they are, as M5Stack CoreS3's."""
    assert voicebox_settings.state_dir("m5stack-cores3") == paths.get_state_dir() / "voicebox"
    assert voicebox_settings.state_dir() == voicebox_settings.state_dir("m5stack-cores3")


def test_switch_off_stops_the_connection_point_and_keeps_plugin_and_pairing(management_http, plugin, codec):  # noqa: F811
    owner = management_http("owner")
    owner("POST", BASE + "/listener", payload={"action": "start"})
    plugin.binding = {"binding_id": "b" * 32, "device_id": "02:00:00:00:00:01", "bot": "main", "confirmed_at": None}
    off = owner("PUT", BASE + "/enabled", payload={"enabled": False})
    assert off.status_code == 200 and off.get_json()["enabled"] is False
    assert desired_running() is False
    assert plugin.running is None and plugin.binding is not None and codec.calls == []
    for method, route, payload in ROUTES[1:]:
        refused = owner(method, route, payload=payload)
        assert refused.status_code == 409 and refused.get_json()["error"] == "voice_hardware_off", route
    install = owner("POST", BASE + "/plugin", payload={"action": "install"})
    assert install.status_code == 409 and install.get_json()["error"] == "voice_hardware_off"
    on = owner("PUT", BASE + "/enabled", payload={"enabled": True}).get_json()
    assert on["enabled"] and on["paired"]  # The same pairing, untouched.
    assert owner("PUT", BASE + "/enabled", payload={"enabled": "yes"}).status_code == 400


def test_a_listener_that_will_not_stop_keeps_the_switch_on_and_the_codec(management_http, plugin, codec):  # noqa: F811
    """Off must mean no device can talk: a stop that fails is reported, and nothing is recorded."""
    owner = management_http("owner")
    owner("POST", BASE + "/listener", payload={"action": "start"})
    plugin.stuck = True
    off = owner("PUT", BASE + "/enabled", payload={"enabled": False})
    assert off.status_code == 409 and off.get_json()["error"] == "listener_still_running"
    assert owner("GET", BASE).get_json()["enabled"] is True
    removed = owner("POST", BASE + "/plugin", payload={"action": "uninstall"})
    assert removed.status_code == 409 and removed.get_json()["error"] == "listener_still_running"
    assert codec.calls == []  # The codec stays while its listener may still be using it.
    plugin.stuck = False
    assert owner("PUT", BASE + "/enabled", payload={"enabled": False}).get_json()["enabled"] is False


@pytest.mark.parametrize("second", ["off", "uninstall", "stop"])
def test_changes_wait_for_a_start_in_progress_and_then_stop_it(monkeypatch, plugin, codec, second):  # noqa: F811
    """A start that read the switch as on cannot leave a listener running after an off, uninstall or
    stop that came while it was starting has succeeded.

    Requests run concurrently in the server (each in its own worker thread); this drives the two
    critical sections from two threads directly, since the test client serializes requests."""
    import threading

    from vibe import ui_server
    from vibe.voicebox_settings import VoiceboxSettings

    from storage import voice_hardware_setting
    from core.control_requests import result
    from core.device_listener import voicebox_change_lock

    monkeypatch.setattr(ui_server, "_voicebox_settings",
                        lambda model=None: VoiceboxSettings([], model=model, enabled=True))
    def ensure(payload, **kwargs):
        with voicebox_change_lock():
            plugin.start(voicebox_settings.state_dir(), bind="192.168.50.7", port=8766)
        return result({"ok": True, "running": True})
    monkeypatch.setattr("vibe.internal_client.control_request_sync", ensure)
    plugin.hold, plugin.entered = threading.Event(), threading.Event()
    starting = threading.Thread(target=lambda: ui_server._voicebox_change("start"))
    starting.start()
    assert plugin.entered.wait(5)  # The start read the switch as on and is now starting.
    act = {"off": lambda: ui_server._voicebox_switch(False),
           "uninstall": lambda: ui_server._voicebox_change("uninstall"),
           "stop": lambda: ui_server._voicebox_change("stop")}[second]
    switching = threading.Thread(target=act)
    switching.start()
    switching.join(0.5)
    assert switching.is_alive()  # It waits for the start already under way.
    plugin.hold.set()
    starting.join(5)
    switching.join(5)
    assert not switching.is_alive()
    assert plugin.running is None  # It ran after the start, so it stopped that listener.
    with ui_server._projects_engine().connect() as conn:
        assert voice_hardware_setting.enabled(conn) is (second != "off")
    assert codec.state == ("missing" if second == "uninstall" else "installed")


def test_start_failure_preserves_owner_intent_and_reports_not_running(management_http, plugin):  # noqa: F811
    """The Owner can retry a failed launch; persisting intent never means it is running."""
    plugin.start_error = "listener_failed"
    response = management_http("owner")("POST", BASE + "/listener", payload={"action": "start"})
    assert response.status_code == 503
    assert response.get_json()["ok"] is False
    assert plugin.running is None and desired_running() is True


def _ensure_outcome(monkeypatch, outcome):
    from core.control_requests import failure
    from vibe import internal_client

    def ensure(payload, **_kwargs):
        if isinstance(outcome, type) and issubclass(outcome, Exception):
            raise outcome("synthetic")
        return failure(outcome, "Not running")

    monkeypatch.setattr(internal_client, "control_request_sync", ensure)


@pytest.mark.parametrize("outcome, code, status", [
    # The Controller may have acted: the page re-reads status; the Owner's intent stays.
    ("InternalServerTimeout", "listener_unconfirmed", 504),
    ("InternalServerUnavailable", "listener_failed", 503),
    ("ControlIpcDescriptorError", "listener_failed", 503),
    ("busy", "busy", 409),
    ("caller_unverified", "caller_unverified", 409),
    ("listener_not_desired", "listener_not_desired", 409),
    # Pre-handler refusals and codes this host does not define never become a 500.
    ("service_unavailable", "listener_failed", 503),
    ("deadline_expired", "listener_failed", 503),
    ("failed", "listener_failed", 503),
    ("some_future_code", "listener_failed", 503),
])
def test_ensure_outcomes_are_defined_and_keep_owner_intent(management_http, plugin, monkeypatch,  # noqa: F811
                                                           outcome, code, status):
    from core import control_ipc
    from vibe import internal_client

    errors = {"InternalServerTimeout": internal_client.InternalServerTimeout,
              "InternalServerUnavailable": internal_client.InternalServerUnavailable,
              "ControlIpcDescriptorError": control_ipc.ControlIpcDescriptorError}
    _ensure_outcome(monkeypatch, errors.get(outcome, outcome))
    response = management_http("owner")("POST", BASE + "/listener", payload={"action": "start"})
    assert response.status_code == status
    assert response.get_json() == {"ok": False, "error": code}
    assert desired_running() is True and plugin.running is None


def test_uninstall_waits_out_an_accepted_install_job(management_http, plugin, codec, monkeypatch):  # noqa: F811
    """An install job accepted before the uninstall, not yet holding the codec lock, would reinstall
    right after an uninstall reported success: the uninstall answers busy and removes nothing."""
    from vibe import api

    owner = management_http("owner")
    jobs = {"status": "running"}
    monkeypatch.setattr(api, "get_agent_install_job",
                        lambda job_id=None, *, backend=None: {"job_id": "j1", "backend": backend, **jobs})
    refused = owner("POST", BASE + "/plugin", payload={"action": "uninstall"})
    assert refused.status_code == 409 and refused.get_json()["error"] == "busy"
    assert codec.calls == []
    jobs["status"] = "succeeded"
    assert owner("POST", BASE + "/plugin", payload={"action": "uninstall"}).status_code == 200
    assert codec.calls == ["uninstall"]


def test_switch_and_plugin_routes_are_owner_only(management_http, plugin, codec):  # noqa: F811
    for role in ("member", "editor", "viewer"):
        request = management_http(role)
        for method, route, payload in (("PUT", BASE + "/enabled", {"enabled": False}),
                                       ("POST", BASE + "/plugin", {"action": "install"}),
                                       ("POST", BASE + "/plugin", {"action": "uninstall"}),
                                       ("GET", BASE + "/plugin/0123", None)):
            response = request(method, route, payload=payload)
            assert response.status_code == 403, (role, route)
    assert codec.calls == [] and plugin.calls == []


def test_pairing_needs_the_plugin_and_install_runs_as_a_job(management_http, plugin, codec, monkeypatch):  # noqa: F811
    from vibe import api

    owner = management_http("owner")
    codec.state = "missing"
    body = owner("GET", BASE).get_json()
    assert body["installed"] is False and body["plugin"]["state"] == "missing"
    refused = owner("POST", BASE + "/listener", payload={"action": "start"})
    assert refused.status_code == 409 and refused.get_json()["error"] == "plugin_not_installed"
    started = []
    monkeypatch.setattr(api, "start_dependency_install_job", lambda dep: started.append(dep) or {"job_id": "j1"})
    job = owner("POST", BASE + "/plugin", payload={"action": "install", "model": "m5stack-cores3"})
    assert job.status_code == 200 and job.get_json()["job"] == {"job_id": "j1"} and started == ["voice-hardware"]
    codec.state = "installed"
    removed = owner("POST", BASE + "/plugin", payload={"action": "uninstall"}).get_json()
    assert removed["plugin"]["state"] == "missing" and codec.calls == ["uninstall"]
    assert ("stop", plugin.calls[-1][1]) == plugin.calls[-1][:2]  # The connection point stopped first.


def test_unsupported_platform_offers_no_install(management_http, plugin, codec, monkeypatch):  # noqa: F811
    from vibe import api

    codec.state, codec.source = "unsupported", None
    owner = management_http("owner")
    body = owner("GET", BASE).get_json()
    assert body["plugin"]["state"] == "unsupported" and body["installed"] is False
    monkeypatch.setattr(api, "start_dependency_install_job", lambda dep: pytest.fail("no install on this platform"))
    refused = owner("POST", BASE + "/plugin", payload={"action": "install"})
    assert refused.status_code == 409 and refused.get_json()["error"] == "unsupported_platform"


def test_install_job_reports_steps_and_one_plain_failure(monkeypatch):
    import time

    from core import voice_codec_runtime
    from vibe import api

    def failing(progress):
        progress("download")
        return {"ok": False, "error": "offline"}

    monkeypatch.setattr(voice_codec_runtime, "install", failing)
    job = api.start_dependency_install_job("voice-hardware")
    assert {"step", "error"} <= set(job)
    for _ in range(200):
        current = api.get_agent_install_job(job["job_id"])
        if current["status"] != "running":
            break
        time.sleep(0.01)
    assert current["status"] == "failed" and current["error"] == "offline" and current["step"] == "download"


def test_install_job_is_polled_through_the_owner_route(management_http, plugin, codec):  # noqa: F811
    import time

    owner = management_http("owner")
    codec.state = "missing"
    job = owner("POST", BASE + "/plugin", payload={"action": "install"}).get_json()["job"]
    for _ in range(200):
        polled = owner("GET", BASE + f"/plugin/{job['job_id']}").get_json()["job"]
        if polled["status"] != "running":
            break
        time.sleep(0.01)
    assert polled["status"] == "succeeded" and polled["plugin"]["state"] == "installed"
    assert owner("GET", BASE + "/plugin/nope").status_code == 404
    assert owner("POST", "/api/dependencies/voice-hardware/install").status_code == 400  # Not the generic route.


def test_every_nameable_ensure_refusal_has_a_defined_status():
    assert voicebox_settings.ENSURE_REFUSALS <= voicebox_settings.ERROR_STATUS.keys()
    assert all(voicebox_settings.ERROR_STATUS[code] < 500 or code in {"listener_failed", "listener_unconfirmed"}
               for code in voicebox_settings.ENSURE_REFUSALS)
    assert voicebox_settings.ERROR_STATUS["listener_unconfirmed"] == 504
