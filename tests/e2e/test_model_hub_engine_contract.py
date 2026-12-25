"""What Avibe needs from the pinned CPA binary, independent of its version.

These cases run against whichever engine ``VIBE_MODEL_HUB_ENGINE_MANIFEST_PATH``
names, so one suite characterizes the shipped engine and an upgrade candidate.
Every upstream is a loopback fixture; the engine, its config and its
management API are real. Each case writes a value-free evidence summary to
``tmp_path / "evidence.json"`` so two engines' runs can be compared.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import psutil
import pytest
import yaml
from packaging.version import Version

from core.handlers.model_hub.service import ModelHubError
from tests.e2e.test_model_hub_runtime import _isolated_engine_adapter
from tests.scenario_harness.model_hub import MemoryModelHubStore, service_for
from tests.test_model_hub_l3 import _source
from tests.test_model_hub_vibey_consumer import _vibey_service
from vibe.model_hub_runtime import config as engine_config
from vibe.model_hub_runtime.client import EngineClient, EngineClientError
from vibe.model_hub_runtime.config import expected_model_names
from vibe.model_hub_runtime.state import SourceRecord


pytestmark = pytest.mark.e2e_model_hub

_UNUSED_UPSTREAM = "http://127.0.0.1:9"
_READY_SECONDS = 15.0


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _await(condition, *, what: str, seconds: float = _READY_SECONDS):
    """Wait for an engine-side effect Avibe also waits for, never longer than ``seconds``."""
    deadline = time.monotonic() + seconds
    while True:
        value = condition()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"engine never reached: {what}")
        time.sleep(0.1)


def _shape(value, depth: int = 0):
    """Keys and JSON types only, so evidence never carries a value."""
    if isinstance(value, dict):
        return {key: _shape(item, depth + 1) for key, item in sorted(value.items())} if depth < 3 else "object"
    if isinstance(value, list):
        merged: dict = {}
        for item in value:
            shaped = _shape(item, depth + 1)
            if isinstance(shaped, dict):
                merged.update(shaped)
            else:
                return [shaped]
        return [merged] if merged else []
    return type(value).__name__


def _all_protocol_sources(store) -> list[SourceRecord]:
    """One API-key Source per protocol, together using every YAML feature Avibe renders."""
    sources = []
    for index, (protocol, vendor, models, efforts, route_ids, text_only) in enumerate((
        ("openai_chat", "custom", ("chat-model", "chat-text-only"), (), (), ("chat-text-only",)),
        ("openai_responses", "custom", ("responses-model",), (("responses-model", ("low", "high")),), (), ()),
        ("anthropic", "custom", ("anthropic-model",), (), ("anthropic-routed",), ()),
        ("google", "custom", ("gemini-model",), (), (), ()),
    )):
        base_url = f"{_UNUSED_UPSTREAM}/fixture-{index}"
        credential_ref = store.store_api_key(
            f"sk-synthetic-contract-{index}", vendor=vendor, protocol=protocol, base_url=base_url,
        )
        sources.append(SourceRecord(
            source_id=f"src_contract{index:03d}",
            vendor=vendor,
            protocol=protocol,
            base_url=base_url,
            credential_ref=credential_ref,
            allowed_origins=(),
            model_ids=models,
            prefix=f"avibe-{index:024x}",
            model_reasoning_efforts=efforts,
            route_model_ids=route_ids,
            text_only_model_ids=text_only,
        ))
    return sources


def _write_evidence(tmp_path, payload) -> None:
    text = json.dumps(payload, sort_keys=True)
    (tmp_path / "evidence.json").write_text(text, encoding="utf-8")
    # One line per case, so a run's captured output compares across engines.
    print(f"EVIDENCE {os.environ.get('PYTEST_CURRENT_TEST', '').split(' ')[0]} {text}")


def _without_secret(text: str) -> tuple[dict, str]:
    document = yaml.safe_load(text)
    section = document.get("management") or document["remote-management"]
    secret = section.pop("secret-key")
    return document, secret


_PROVIDER_KEY_FAMILIES = {
    "gemini-api-key": "gemini",
    "interactions-api-key": "interactions",
    "vertex-api-key": "vertex",
    "codex-api-key": "codex",
    "claude-api-key": "claude",
    "xai-api-key": "xai",
    "meta-api-key": "meta",
    "openai-compatibility": "openai-compatibility",
}


def _secret_masked_sha(data: bytes) -> str:
    """The file's sha with the salted management-key hash masked, comparable across runs."""
    masked = re.sub(rb"(secret-key:\s*)\S+", rb"\1<secret>", data)
    return _sha(masked)


def _pick(document: dict, *paths: str):
    for path in paths:
        node = document
        for part in path.split("."):
            if not isinstance(node, dict) or part not in node:
                node = None
                break
            node = node[part]
        if node is not None:
            return node
    raise AssertionError(f"none of {paths!r} present")


def _assert_source_entry(expected: dict, actual: dict) -> None:
    """v8 wraps a family's single api-key into keys[] and may add a name; the rest is identity."""
    for key in ("prefix", "base-url", "models"):
        assert actual.get(key) == expected.get(key), key
    if "api-key" in expected:
        loaded_key = (
            actual["keys"][0].get("api-key")
            if isinstance(actual.get("keys"), list) and actual["keys"]
            else actual.get("api-key")
        )
        assert loaded_key == expected["api-key"]
    if "api-key-entries" in expected:
        loaded_entries = actual.get("api-key-entries")
        if loaded_entries is None and isinstance(actual.get("keys"), list):
            loaded_entries = [{"api-key": item.get("api-key")} for item in actual["keys"]]
        assert loaded_entries == expected["api-key-entries"]


def _assert_migrated_survival(rendered: dict, loaded: dict) -> bool:
    """Every Avibe setting and source key survives start or CPA's v7->v8 migration.

    Start may be Avibe's v7 render (or a partial move of auth-dir); hot reload
    saves through CPA and may migrate the whole file to config-version 8. Read
    either shape. Return whether this phase is the migrated v8 shape.
    """
    migrated = loaded.get("config-version") == 8
    assert loaded.get("config-version") in (None, 8)

    loaded_access = loaded.get("access", {}).get("api-keys")
    if loaded_access is None:
        loaded_access = loaded["api-keys"]
    assert loaded_access == rendered["api-keys"]

    families = loaded.get("api-keys") if isinstance(loaded.get("api-keys"), dict) else {}
    for old, new in _PROVIDER_KEY_FAMILIES.items():
        if old not in rendered:
            continue
        value = families.get(new) if new in families else loaded.get(old)
        assert isinstance(value, list) and len(value) == len(rendered[old]), old
        for expected, actual in zip(rendered[old], value):
            _assert_source_entry(expected, actual)

    management = loaded.get("management") or loaded.get("remote-management")
    for key, value in rendered["remote-management"].items():
        assert management.get(key) == value, key

    auth_dir = loaded.get("oauth", {}).get("auth-dir") or loaded.get("auth-dir")
    assert auth_dir == rendered["auth-dir"]
    server = loaded["server"]
    assert server["server-id"] == rendered["server"]["server-id"]
    assert _pick(loaded, "server.commercial-mode", "commercial-mode") == rendered["commercial-mode"]
    assert _pick(loaded, "server.tls", "tls") == rendered["tls"]

    for key, value in rendered["oauth"]["providers"]["antigravity"].items():
        assert loaded["oauth"]["providers"]["antigravity"].get(key) == value, key
    assert _pick(loaded, "oauth.providers.aistudio.ws-auth", "ws-auth") == rendered["ws-auth"]

    checks = (
        ("routing.force-model-prefix", "force-model-prefix"),
        ("routing.retry.request-retry", "request-retry"),
        ("routing.retry.max-retry-credentials", "max-retry-credentials"),
        ("routing.retry.max-retry-interval", "max-retry-interval"),
        ("routing.cooldown.disable-cooling", "disable-cooling"),
        ("routing.cooldown.save-cooldown-status", "save-cooldown-status"),
        ("routing.cooldown.transient-error-cooldown-seconds", "transient-error-cooldown-seconds"),
        ("routing.strategy", "routing.strategy"),
        ("requests.proxy-url", "proxy-url"),
        ("requests.passthrough-headers", "passthrough-headers"),
        ("observability.logs.debug", "debug"),
        ("observability.logs.logging-to-file", "logging-to-file"),
        ("observability.logs.logs-max-total-size-mb", "logs-max-total-size-mb"),
        ("observability.logs.request-log", "request-log"),
        ("observability.usage.usage-statistics-enabled", "usage-statistics-enabled"),
        ("observability.usage.redis-usage-queue-retention-seconds", "redis-usage-queue-retention-seconds"),
        ("observability.pprof", "pprof"),
        ("multimedia.disable-image-generation", "disable-image-generation"),
        ("upstream.claude.disable-claude-cloak-mode", "disable-claude-cloak-mode"),
    )
    for v8_path, v7_path in checks:
        assert _pick(loaded, v8_path, v7_path) == _pick(rendered, v7_path), v7_path

    assert _pick(loaded, "quota-exceeded.switch-project") == rendered["quota-exceeded"]["switch-project"]
    assert _pick(loaded, "quota-exceeded.switch-preview-model") == rendered["quota-exceeded"]["switch-preview-model"]
    assert _pick(
        loaded,
        "oauth.providers.antigravity.antigravity-credits",
        "quota-exceeded.antigravity-credits",
    ) == rendered["quota-exceeded"]["antigravity-credits"]
    return migrated

def test_engine_keeps_avibe_config_content_across_start_and_hot_reload(tmp_path, monkeypatch) -> None:
    """The engine applies Avibe's settings, allowing CPA's documented v7->v8 save migration.

    CPA may re-encode YAML, migrate v7 sections to the v8 layout, hash the
    management key and persist its own server identity. The identity must
    survive reload, every Avibe setting and source key must survive both loads,
    and the key held by Avibe must still authenticate. A future v8-native
    renderer can tighten this back to byte equality.
    """
    written: dict[str, str] = {}
    original_write = engine_config.write_atomic

    def recording_write(path, text, *args, **kwargs):
        written[str(path)] = text
        return original_write(path, text, *args, **kwargs)

    monkeypatch.setattr(engine_config, "write_atomic", recording_write)
    sent: list[str] = []
    original_put = EngineClient.put_config_yaml

    def recording_put(self, text, **kwargs):
        sent.append(text)
        return original_put(self, text, **kwargs)

    monkeypatch.setattr(EngineClient, "put_config_yaml", recording_put)

    with _isolated_engine_adapter(tmp_path, monkeypatch) as adapter:
        store = adapter.state_store
        store.replace_sources(_all_protocol_sources(store))
        connection = adapter.supervisor.ensure_running()
        expects_id = Version(adapter.supervisor.installer.status()["version"]) >= Version("8.1.2")
        [config_path] = list(store.root.glob("instances/*/config.yaml"))
        start_text = written[str(config_path)]
        client = EngineClient(connection)
        expected = expected_model_names(store.list_sources(), store, "1")
        _await(
            lambda: all(client.list_model_names(timeout=1.0).get(model) == name for model, name in expected.items()),
            what="start projection listed",
        )
        after_start = config_path.read_bytes()

        previous = store.list_sources()
        store.set_models("src_contract000", ("chat-model", "chat-text-only", "chat-added"))
        adapter.supervisor.reload_config_if_running(previous)
        [reload_text] = sent
        settings = client.management_request("GET", "/config")
        after_reload = config_path.read_bytes()

    evidence = {}
    server_ids = []
    for phase, avibe_text, on_disk in (("start", start_text, after_start), ("reload", reload_text, after_reload)):
        rendered, plaintext = _without_secret(avibe_text)
        loaded, stored = _without_secret(on_disk.decode())
        # Avibe supplies the same instance identity on every render. Check the
        # effective identity as well as full document equality after load.
        server_id = loaded.get("server", {}).get("server-id")
        if expects_id:
            assert isinstance(server_id, str) and uuid.UUID(server_id).version == 4
            assert str(uuid.UUID(server_id)) == server_id
        else:
            assert "server" not in rendered and "server" not in loaded
        server_ids.append(server_id)
        migrated = _assert_migrated_survival(rendered, loaded)
        evidence[phase] = {
            "avibe_sha": _sha(avibe_text.encode()),
            "file_sha": _sha(on_disk),
            "file_bytes_equal_avibe": on_disk == avibe_text.encode(),
            "file_secret_masked_sha": _secret_masked_sha(on_disk),
            "stored_secret_kind": "bcrypt" if stored.startswith(("$2a$", "$2b$", "$2y$")) else (
                "plaintext" if stored == plaintext else "other"),
            "migrated_to_v8": migrated,
            "settings_survived": True,
        }
    evidence["stable_server_id"] = server_ids[0] == server_ids[1]
    evidence["get_config_shape"] = _shape(settings)
    _write_evidence(tmp_path, evidence)
    assert evidence["stable_server_id"], "hot reload changed the engine server identity"
    assert not evidence["start"]["migrated_to_v8"], evidence["start"]
    assert evidence["reload"]["migrated_to_v8"], evidence["reload"]
    for phase in ("start", "reload"):
        assert evidence[phase]["stored_secret_kind"] in {"bcrypt", "plaintext"}, evidence[phase]
    # The settings Avibe relies on were read, not dropped as unknown keys.
    assert _pick(settings, "routing.retry.request-retry", "request-retry") == 0
    assert _pick(settings, "routing.cooldown.disable-cooling", "disable-cooling") is True
    assert _pick(settings, "routing.force-model-prefix", "force-model-prefix") is True
    assert _pick(settings, "routing.strategy") == "fill-first"


def _jwt(claims: dict) -> str:
    def part(value: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    return f"{part({'alg': 'none', 'typ': 'JWT'})}.{part(claims)}.c2lnbmF0dXJl"


@contextmanager
def _capturing_server():
    seen: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server API
            seen.append({"path": self.path, "authorization": self.headers.get("Authorization")})
            body = b'{"fixture":"quota"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Fixture", "yes")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _call(client: EngineClient, method: str, path: str, **kwargs):
    try:
        return {"ok": True, "body": client.management_request(method, path, **kwargs)}
    except EngineClientError as exc:
        return {"ok": False, "status": exc.status_code, "error_type": exc.error_type}


def test_engine_management_surface_avibe_reads(tmp_path, monkeypatch) -> None:
    """Every /v0/management call Avibe makes answers with the fields Avibe reads."""
    access_token = "synthetic-access-token-contract"
    account_id = "acct-synthetic-contract"
    auth_name = "codex-contract-fixture.json"
    grant = {
        "type": "codex",
        "access_token": access_token,
        "refresh_token": "",
        "id_token": _jwt({
            "email": "fixture@example.invalid",
            "https://api.openai.com/auth": {"chatgpt_account_id": account_id, "chatgpt_plan_type": "plus"},
        }),
        "account_id": account_id,
        "email": "fixture@example.invalid",
        "expired": "2099-01-01T00:00:00Z",
        "last_refresh": "2026-01-01T00:00:00Z",
    }
    evidence: dict = {}
    with contextlib.ExitStack() as stack:
        upstream, seen = stack.enter_context(_capturing_server())
        google, _ = stack.enter_context(_antigravity_upstream("delayed_success"))
        adapter = stack.enter_context(_isolated_engine_adapter(
            tmp_path, monkeypatch, extra_engine_env={"ANTIGRAVITY_MODEL_ENDPOINT_URL": google},
        ))
        client = EngineClient(adapter.supervisor.ensure_running())
        adapter.state_store.write_oauth_auth_file(auth_name, grant)

        def listed():
            files = client.management_request("GET", "/auth-files").get("files") or []
            return next((item for item in files if item.get("name") == auth_name), None)

        record = _await(listed, what="auth file listed")
        evidence["auth_files_item"] = _shape(record)
        assert record.get("auth_index")
        assert (record.get("provider") or record.get("type")) == "codex"
        assert (record.get("id_token") or {}).get("chatgpt_account_id") == account_id

        models = _call(client, "GET", "/auth-files/models", query={"name": auth_name})
        evidence["auth_files_models"] = {"ok": models["ok"], "shape": _shape(models.get("body"))}
        assert models["ok"] and isinstance(models["body"].get("models"), list) and models["body"]["models"]

        prefix = "avibe-" + "c" * 24
        patched = _call(client, "PATCH", "/auth-files/fields", payload={"name": auth_name, "prefix": prefix})
        evidence["auth_files_fields"] = {"ok": patched["ok"], "shape": _shape(patched.get("body"))}
        assert patched["ok"]
        _await(
            lambda: any(model.startswith(f"{prefix}/") for model in client.list_model_ids(timeout=1.0)),
            what="prefixed OAuth models listed",
        )

        called = _call(client, "POST", "/api-call", payload={
            "auth_index": record["auth_index"],
            "method": "GET",
            "url": f"{upstream}/quota",
            "header": {"Authorization": "Bearer $TOKEN$"},
        })
        evidence["api_call"] = {"ok": called["ok"], "shape": _shape(called.get("body"))}
        assert called["ok"] and called["body"].get("status_code") == 200
        assert seen and seen[-1]["authorization"] == f"Bearer {access_token}"

        flows = {}
        # A redirect login binds the vendor's fixed callback port on this host,
        # so these run only where the network belongs to the test (see
        # test_oauth_callback_forwarder_is_loopback_only_and_optional).
        redirect_logins = ("/codex-auth-url", "/anthropic-auth-url")
        for endpoint in redirect_logins if os.environ.get("AVIBE_E2E_ISOLATED_NETWORK") == "1" else ():
            started = _call(client, "GET", endpoint, query={"is_webui": "true"})
            assert started["ok"], (endpoint, started)
            state = started["body"].get("state")
            assert state and (started["body"].get("url") or started["body"].get("verification_uri"))
            waiting = _call(client, "GET", "/get-auth-status", query={"state": state})
            refused = _call(client, "POST", "/oauth-callback", payload={
                "provider": "codex" if "codex" in endpoint else "anthropic",
                "state": "not-" + state,
                "code": "synthetic-code",
            })
            cancelled = _call(client, "DELETE", "/oauth-session", query={"state": state})
            after_cancel = _call(client, "GET", "/get-auth-status", query={"state": state})
            flows[endpoint] = {
                "start": _shape(started["body"]),
                "status_waiting": waiting.get("body", waiting),
                "callback_wrong_state": {"ok": refused["ok"], "status": refused.get("status")},
                "cancel": {"ok": cancelled["ok"], "status": cancelled.get("status")},
                "status_after_cancel": after_cancel.get("body", after_cancel),
            }
            assert waiting["ok"] and waiting["body"].get("status") == "wait"
            assert cancelled["ok"]
        evidence["oauth"] = flows

        deleted = _call(client, "DELETE", "/auth-files", query={"name": auth_name})
        evidence["auth_files_delete"] = {"ok": deleted["ok"], "shape": _shape(deleted.get("body"))}
        assert deleted["ok"]
        _await(lambda: listed() is None, what="auth file removed")

        # Characterization only: whether a freshly loaded Gemini (Antigravity)
        # grant lists models before its entitlement probe has answered. The
        # probe goes to a loopback stand-in for Google, never to Google.
        antigravity = "antigravity-contract-fixture.json"
        adapter.state_store.write_oauth_auth_file(antigravity, _antigravity_grant(google))
        _await(
            lambda: any(item.get("name") == antigravity
                        for item in client.management_request("GET", "/auth-files").get("files") or []),
            what="antigravity auth file listed",
        )
        counts = []
        for _ in range(5):
            listing = _call(client, "GET", "/auth-files/models", query={"name": antigravity})
            counts.append(len((listing.get("body") or {}).get("models") or []))
            time.sleep(1)
        evidence["antigravity_models_first_5s"] = counts
    _write_evidence(tmp_path, evidence)


def _engine_listeners(adapter, port: int) -> set[str]:
    """The addresses the test-owned engine itself listens on at ``port``.

    The vendors' callback ports are fixed, so another process on this host may
    hold one; reading the engine's own sockets never touches that process.
    """
    record = json.loads((adapter.state_store.root / "engine-process.json").read_text(encoding="utf-8"))
    [engine] = record["engines"]
    return {
        connection.laddr.ip
        for connection in psutil.Process(engine["pid"]).net_connections(kind="tcp")
        if connection.status == psutil.CONN_LISTEN and connection.laddr.port == port
    }


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def test_oauth_callback_forwarder_is_loopback_only_and_optional(tmp_path, monkeypatch) -> None:
    """A redirect login relays its callback on loopback only, and starts without the relay.

    Scenario: AUTH-SETUP-130 (the engine half). Codex's forwarder must listen
    on 127.0.0.1 and nowhere else. With Claude's fixed port already taken, the
    login still starts and waits for a pasted callback, and the engine holds no
    listener there.

    The vendors' callback ports are fixed, so the engine and this test bind real
    host ports; a login in a service on the same host could collide with them.
    It runs only where the network belongs to the test: set
    AVIBE_E2E_ISOLATED_NETWORK=1 in an isolated environment such as the Incus
    regression env.
    """
    if os.environ.get("AVIBE_E2E_ISOLATED_NETWORK") != "1":
        pytest.skip("binds the vendors' fixed OAuth callback ports; set AVIBE_E2E_ISOLATED_NETWORK=1 to run")
    if not _port_free(1455):
        pytest.skip("Codex's fixed OAuth callback port 1455 is in use on this host")
    evidence: dict = {}
    with _isolated_engine_adapter(tmp_path, monkeypatch) as adapter:
        client = EngineClient(adapter.supervisor.ensure_running())

        started = _call(client, "GET", "/codex-auth-url", query={"is_webui": "true"})
        assert started["ok"], started
        state = started["body"]["state"]
        # The forwarder listens before the engine answers the start.
        evidence["codex_forwarder_listens_on"] = sorted(_engine_listeners(adapter, 1455))
        assert evidence["codex_forwarder_listens_on"] == ["127.0.0.1"], evidence
        assert _call(client, "DELETE", "/oauth-session", query={"state": state})["ok"]

        with contextlib.ExitStack() as stack:
            if _port_free(54545):
                holder = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
                holder.bind(("127.0.0.1", 54545))
                holder.listen()
            started = _call(client, "GET", "/anthropic-auth-url", query={"is_webui": "true"})
            evidence["anthropic_port_taken"] = {"ok": started["ok"], "status": started.get("status")}
            assert started["ok"], started
            assert started["body"].get("url")
            assert _engine_listeners(adapter, 54545) == set()
            state = started["body"]["state"]
            waiting = _call(client, "GET", "/get-auth-status", query={"state": state})
            assert waiting["ok"] and waiting["body"].get("status") == "wait", waiting
            assert _call(client, "DELETE", "/oauth-session", query={"state": state})["ok"]
    _write_evidence(tmp_path, evidence)


# The engine's embedded Antigravity catalog (models.json at v8.0.23). The
# fixture's entitlement answer names all of them except one, so a narrowing
# that the probe applies is observable.
_ANTIGRAVITY_IDS = (
    "claude-opus-4-6-thinking", "claude-sonnet-4-6", "claude-opus-5-5-high", "claude-sonnet-5-5-high",
    "gemini-3.6-flash-high", "gemini-3.7-flash-high", "gemini-3.8-flash-high", "gemini-3-flash",
    "gemini-3.1-flash-image", "gemini-pro-agent", "gemini-3.1-pro-low", "gpt-oss-120b-medium",
    "gemini-3.1-flash-lite", "gemini-3.5-flash-lite",
)
_ANTIGRAVITY_NOT_ENTITLED = "gemini-3.1-flash-lite"
_ANTIGRAVITY_PROBE_DELAY = 3.0
_ANTIGRAVITY_PREFIX = "avibe-" + "a" * 24


@contextmanager
def _antigravity_upstream(probe: str):
    """Google's Antigravity endpoints on loopback: entitlement probe plus generation."""
    seen: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - http.server API
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append({"path": self.path, "at": time.monotonic()})
            if self.path.startswith("/v1internal:fetchAvailableModels"):
                if probe == "failure":
                    body, status = b'{"error":{"code":503,"message":"fixture outage"}}', 503
                else:
                    if probe == "delayed_success":
                        time.sleep(_ANTIGRAVITY_PROBE_DELAY)
                    entitled = [model for model in _ANTIGRAVITY_IDS if model != _ANTIGRAVITY_NOT_ENTITLED]
                    body = json.dumps({"models": {model: {} for model in entitled}}).encode()
                    status = 200
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if probe == "native":
                seen[-1]["body"] = json.loads(raw)
            chunk = {"response": {"candidates": [{"content": {"role": "model", "parts": [{"text": "ok"}]},
                                                  "finishReason": "STOP"}],
                                  "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1,
                                                    "totalTokenCount": 2}}}
            body = b"data: " + json.dumps(chunk).encode() + b"\n\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _antigravity_grant(upstream: str, *, prefix: str | None = None) -> dict:
    grant = {
        "type": "antigravity",
        "access_token": "synthetic-antigravity-token",
        "refresh_token": "",
        "email": "fixture@example.invalid",
        "project_id": "synthetic-project",
        "expired": "2099-01-01T00:00:00Z",
        "base_url": upstream,  # Used by older CPA pins before the environment override.
    }
    if prefix:
        grant["prefix"] = prefix
    return grant


def _engine_chat(client: EngineClient, model: str) -> tuple[int, str]:
    request = urllib.request.Request(
        client.connection.base_url + "/v1/chat/completions",
        data=json.dumps({"model": model, "messages": [{"role": "user", "content": "x"}]}).encode(),
        headers={"Authorization": f"Bearer {client.connection.gateway_token}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, response.read().decode(errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode(errors="replace")


def _antigravity_timeline(client: EngineClient, auth_name: str, started: float, *, seconds: float) -> list[dict]:
    """Listing and routing, sampled from the moment the grant is loaded."""
    entitled = f"{_ANTIGRAVITY_PREFIX}/gemini-3-flash"
    excluded = f"{_ANTIGRAVITY_PREFIX}/{_ANTIGRAVITY_NOT_ENTITLED}"
    samples = []
    deadline = started + seconds
    while time.monotonic() < deadline:
        listing = _call(client, "GET", "/auth-files/models", query={"name": auth_name})
        # A prefixed grant lists its routed IDs; compare the upstream model names.
        ids = {str(item.get("id")).rsplit("/", 1)[-1] for item in (listing.get("body") or {}).get("models") or []}
        samples.append({
            "t": round(time.monotonic() - started, 2),
            "listed": len(ids),
            "excluded_listed": _ANTIGRAVITY_NOT_ENTITLED in ids,
            "entitled_status": _engine_chat(client, entitled)[0],
            "excluded_status": _engine_chat(client, excluded)[0],
        })
        time.sleep(0.5)
    return samples


@pytest.mark.parametrize("probe", ["delayed_success", "failure"])
def test_antigravity_grant_routes_at_once_and_narrows_when_the_probe_answers(tmp_path, monkeypatch, probe) -> None:
    """A Gemini (Antigravity) grant routes from the moment the engine loads it.

    Avibe discovers a new grant's models right after the OAuth flow and routes
    to them right after every engine start. Since v8.0.14 the stock engine
    lists nothing until its per-account entitlement probe answers; Avibe's
    engine patch registers the static catalog meanwhile, the probe narrows it,
    and a failed probe leaves it in place (router-for-me/CLIProxyAPI#6531).
    """
    auth_name = "antigravity-window-fixture.json"
    evidence: dict = {"probe": probe}
    with (
        _antigravity_upstream(probe) as (upstream, seen),
        _isolated_engine_adapter(
            tmp_path, monkeypatch, extra_engine_env={"ANTIGRAVITY_MODEL_ENDPOINT_URL": upstream},
        ) as adapter,
    ):
        client = EngineClient(adapter.supervisor.ensure_running())
        adapter.state_store.write_oauth_auth_file(auth_name, _antigravity_grant(upstream, prefix=_ANTIGRAVITY_PREFIX))
        loaded = time.monotonic()
        _await(
            lambda: any(item.get("name") == auth_name
                        for item in client.management_request("GET", "/auth-files").get("files") or []),
            what="antigravity grant listed",
        )
        evidence["after_grant_load"] = _antigravity_timeline(
            client, auth_name, loaded, seconds=_ANTIGRAVITY_PROBE_DELAY + 5)
        adapter.supervisor.stop()
        restarted = time.monotonic()
        client = EngineClient(adapter.supervisor.ensure_running())
        evidence["after_engine_restart"] = _antigravity_timeline(
            client, auth_name, restarted, seconds=_ANTIGRAVITY_PROBE_DELAY + 5)
        evidence["probe_calls"] = sum(1 for item in seen if "fetchAvailableModels" in item["path"])
    _write_evidence(tmp_path, evidence)
    for phase in ("after_grant_load", "after_engine_restart"):
        samples = evidence[phase]
        assert samples[0]["listed"] > 0 and samples[0]["entitled_status"] == 200, (phase, samples)
        assert all(sample["entitled_status"] == 200 for sample in samples), (phase, samples)
        if probe == "delayed_success":
            final = samples[-1]
            assert not final["excluded_listed"] and final["excluded_status"] == 400, (phase, samples)
        else:
            assert all(sample["excluded_listed"] and sample["excluded_status"] == 200 for sample in samples), (
                phase, samples)


async def _refresh(service, source_id: str) -> dict:
    try:
        result = await service.refresh_source(source_id)
        outcome = {"ok": True, "models": sorted(model["id"] for model in result["source"].get("models") or [])}
    except ModelHubError as exc:
        outcome = {"ok": False, "error": exc.code}
    state = service._source(service.store.load(), source_id).state
    return {**outcome, "source_state": [state.status, state.detail_key]}


async def test_antigravity_source_refresh_right_after_engine_start(tmp_path, monkeypatch) -> None:
    """A Gemini subscription Source refreshed right after the engine starts keeps its models."""
    auth_name = "antigravity-refresh-fixture.json"
    with (
        _antigravity_upstream("delayed_success") as (upstream, seen),
        _isolated_engine_adapter(
            tmp_path, monkeypatch, extra_engine_env={"ANTIGRAVITY_MODEL_ENDPOINT_URL": upstream},
        ) as adapter,
    ):
        adapter.state_store.write_oauth_auth_file(auth_name, _antigravity_grant(upstream))
        source = _source("src_gemini0001", "Gemini subscription", vendor="gemini", protocol="google",
                         model_id="gemini-3-flash")
        source.kind = "subscription"
        source.billing = "monthly"
        source.credential_ref = adapter.state_store.bind_oauth_credential("src_gemini0001", "gemini", auth_name)
        config = _vibey_service(tmp_path, [source]).store.config
        service = service_for(tmp_path, MemoryModelHubStore(config), adapter)
        await service.runtime_start()
        started = time.monotonic()
        first = await _refresh(service, "src_gemini0001")
        first["after_seconds"] = round(time.monotonic() - started, 2)
        client = adapter.supervisor.client_if_running()

        def narrowed():
            listing = client.management_request("GET", "/auth-files/models", query={"name": auth_name})
            ids = {item.get("id") for item in listing.get("models") or []}
            return ids and _ANTIGRAVITY_NOT_ENTITLED not in ids

        await asyncio.to_thread(_await, narrowed, what="entitlement narrowing applied")
        narrowed_after = round(time.monotonic() - started, 2)
        second = await _refresh(service, "src_gemini0001")
    _write_evidence(tmp_path, {"refresh_at_start": first, "narrowed_after_seconds": narrowed_after,
                               "refresh_after_narrowing": second})
    assert first["ok"] and "gemini-3-flash" in first["models"], first
    assert second["ok"] and _ANTIGRAVITY_NOT_ENTITLED not in second["models"], second
    assert second["source_state"][0] == "standby", second


async def test_gemini_subscription_keeps_agent_tools_and_effort_on_the_native_wire(tmp_path, monkeypatch):
    """MH-HOSTED-001: the real executor still wraps functions without enabling mixed Google Search."""
    from core.agent_core.ai.google import GoogleAdapter
    from core.agent_core.ai.provider import Done, ModelRequest
    from core.agent_core.cancel import CancelToken
    from core.agent_core.messages import TextBlock, UserMessage
    from core.agent_core.tools.base import ToolSpec
    from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
    from modules.agents.model_hub import ModelHubRuntimeRouter
    from modules.agents.vibey.models import selection_from_hop
    from vibe.model_hub_runtime.adapter import hub_subscription_serving_protocol

    name = "antigravity-native-fixture.json"
    with (
        _antigravity_upstream("native") as (upstream, seen),
        _isolated_engine_adapter(
            tmp_path, monkeypatch, extra_engine_env={"ANTIGRAVITY_MODEL_ENDPOINT_URL": upstream},
        ) as adapter,
    ):
        source = _source("src_gemini0001", "Gemini", vendor="gemini", model_id="gemini-3-flash",
                         protocol=hub_subscription_serving_protocol("gemini"))
        source.kind, source.billing = "subscription", "monthly"
        state = adapter.state_store
        source.credential_ref = state.bind_oauth_credential(source.id, source.vendor, name)
        prefix = state.credential_metadata(source.credential_ref)["prefix"]
        state.write_oauth_auth_file(name, _antigravity_grant(upstream, prefix=prefix))
        store = MemoryModelHubStore(_vibey_service(tmp_path, [source]).store.config)
        service = service_for(tmp_path, store, adapter)
        await service.runtime_start()
        gateway = ModelHubTurnGateway(service)
        provider = GoogleAdapter(gateway=True)
        try:
            router = ModelHubRuntimeRouter(service=service, turn_gateway=gateway)
            hop = await router.resolve_hop("menu-alias", process_scope="vibey:native", turn_id="native")
            endpoint = selection_from_hop(hop).endpoint
            assert endpoint.protocol == "google" and endpoint.hosted_tools["web_search"].mode == "proxy"
            request = ModelRequest(
                endpoint, "fixture instructions", (UserMessage((TextBlock(text="hello"),)),),
                (ToolSpec("read", "Read a file", {"type": "object"}),), 8192, reasoning_effort="high",
            )
            events = [event async for event in provider.stream(request, CancelToken())]
            assert isinstance(events[-1], Done), events[-1]
            assert events[-1].message.content[0].text == "ok"
            body, = [item["body"] for item in seen if "streamGenerateContent" in item["path"]]
            assert body["model"] == "gemini-3-flash" and body["requestType"] == "custom_agent"
            sent = body["request"]
            assert sent["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "HIGH", "includeThoughts": True}
            assert "fixture instructions" in sent["systemInstruction"]["parts"][0]["text"]
            assert any(fn["name"] == "call_mcp_tool" for t in sent["tools"] for fn in t["functionDeclarations"])
            assert not any("googleSearch" in tool for tool in sent["tools"])
        finally:
            await provider.aclose()
            await gateway.close()


_CLAUDE_THREAD_MODELS = (
    "claude-opus-5-6",
    "claude-sonnet-5-6",
    "claude-opus-5-5",
    "claude-fable-5-1",
    "claude-fable-5-2",
    "claude-sonnet-5-5",
    "claude-haiku-5-5",
)
_CLAUDE_THREAD_SIGNATURE = (
    "CAISqwIKiAEIEBgCKkBHRlRBsNiptQUWfPoOhuQKwi5LnncZVO9bB5jqOs76D7uBtgktML0zqJtNmLHXHHcgD6lk4MQu4QBXzFd1lbC3Mg5jbGF1ZGUtZmFibGUtNTgBQgh0aGlua2luZ1okZDk3NDM5NzUtNGJiMC00OTM2LTllMjgtZDViMGQyMWJkYzQ4EgxCGh+XVFFFeySAjtAaDL/A1LltGu6MMJ+eXSIwsN0oBpDrqLv22UBfkMnTotnIbkvkOyb9xZHgigG6OZVHaI3gThm+maLKmgO5PrFLKlDFYp+YZksy/wKwszJlnLTPzAK+NUlfzagOE1ymtZTXhAYK260XyFYmg/te/C231+Fr/hoX+EJoUBnrn0gD7hqMISOT+TaFEuOXYsN517GfaxgB"
)


def test_claude_thread_create_and_two_continues_carry_one_thinking_policy(tmp_path, monkeypatch) -> None:
    """Every packaged engine keeps Claude thread thinking identical from create through two continues.

    This replaces the old engine-SHA mirror test: it drives the real packaged engine (or the
    candidate named by ``VIBE_MODEL_HUB_ENGINE_MANIFEST_PATH``) through a loopback Anthropic
    upstream that refuses a continuation whose ``thinking`` differs from its create.
    """
    seen: list[dict[str, Any]] = []
    state: dict[str, dict[str, Any]] = {}
    lock = threading.Lock()
    counter = {"n": 0}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - http.server API
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            body = json.loads(raw)
            thread = body.get("thread") if isinstance(body.get("thread"), dict) else {}
            thinking = body.get("thinking")
            with lock:
                counter["n"] += 1
                message_id = f"msg_thread_{counter['n']}"
                kind = str(thread.get("type") or "")
                previous = str(thread.get("previous_message_id") or "")
                create_thinking = state.get(previous) if kind == "continue" and previous else None
                refused = kind == "continue" and create_thinking != thinking
                if kind == "create" or (kind == "continue" and not refused):
                    state[message_id] = thinking
                seen.append({
                    "path": self.path,
                    "kind": kind,
                    "thinking": thinking,
                    "refused": refused,
                    "status": 400 if refused else 200,
                })
            if refused:
                payload = {
                    "type": "error",
                    "error": {
                        "type": "invalid_request_error",
                        "message": (
                            "thread: these fields differ from the request that created the thread: thinking. "
                            "Keep them the same or start a new thread."
                        ),
                    },
                }
                encoded = json.dumps(payload).encode()
                self.send_response(400)
            else:
                payload = {
                    "id": message_id,
                    "type": "message",
                    "role": "assistant",
                    "model": body.get("model", "claude-opus-5-6"),
                    "content": [{"type": "text", "text": "ok"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                }
                encoded = json.dumps(payload).encode()
                self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        upstream = f"http://127.0.0.1:{server.server_address[1]}"
        with _isolated_engine_adapter(tmp_path, monkeypatch) as adapter:
            store = adapter.state_store
            credential_ref = store.store_api_key(
                "sk-synthetic-thread-contract", vendor="custom", protocol="anthropic", base_url=upstream,
            )
            source = SourceRecord(
                source_id="src_thread0001",
                vendor="custom",
                protocol="anthropic",
                base_url=upstream,
                credential_ref=credential_ref,
                allowed_origins=(),
                model_ids=_CLAUDE_THREAD_MODELS,
                prefix="avibe-thread",
                model_reasoning_efforts=(),
                route_model_ids=(),
                text_only_model_ids=(),
            )
            store.replace_sources([source])
            client = EngineClient(adapter.supervisor.ensure_running())
            signed_history = [
                {"role": "user", "content": [{"type": "text", "text": "start"}]},
                {"role": "assistant", "content": [
                    {"type": "thinking", "thinking": "earlier", "signature": _CLAUDE_THREAD_SIGNATURE},
                    {"type": "text", "text": "answer"},
                ]},
                {"role": "user", "content": [{"type": "text", "text": "go"}]},
            ]
            statuses: dict[str, list[int]] = {}
            for model in _CLAUDE_THREAD_MODELS:
                routed = f"{source.prefix}/{model}"
                previous_id = ""
                outcomes: list[int] = []
                for index, text in enumerate(("create", "one", "two")):
                    body: dict[str, Any] = {
                        "model": routed,
                        "max_tokens": 64,
                        "stream": False,
                        "thinking": {"type": "adaptive"},
                    }
                    if index == 0:
                        body["messages"] = signed_history
                        body["thread"] = {"type": "create"}
                    else:
                        body["messages"] = [{"role": "user", "content": [{"type": "text", "text": text}]}]
                        body["thread"] = {"type": "continue", "previous_message_id": previous_id}
                    http_request = urllib.request.Request(
                        client.connection.base_url + "/v1/messages",
                        data=json.dumps(body).encode(),
                        headers={
                            "Authorization": f"Bearer {client.connection.gateway_token}",
                            "Content-Type": "application/json",
                            "anthropic-version": "2023-06-01",
                            "anthropic-beta": "message-threads-2026-08-12",
                        },
                        method="POST",
                    )
                    try:
                        with urllib.request.urlopen(http_request, timeout=20) as response:
                            status = response.status
                            payload = json.loads(response.read().decode())
                    except urllib.error.HTTPError as exc:
                        status = exc.code
                        payload = json.loads(exc.read().decode(errors="replace") or "{}")
                    outcomes.append(status)
                    previous_id = str(payload.get("id") or "")
                    assert previous_id, (model, index, status, payload)
                statuses[model] = outcomes
            _write_evidence(tmp_path, {"statuses": statuses, "requests": seen})
            for model, outcomes in statuses.items():
                assert outcomes == [200, 200, 200], (model, outcomes, seen)
            expected_thinking = {
                "type": "adaptive",
                "block_binding": {"prefix_mismatch_behavior": "drop_block"},
            }
            assert [item["thinking"] for item in seen] == [expected_thinking] * (len(_CLAUDE_THREAD_MODELS) * 3)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
