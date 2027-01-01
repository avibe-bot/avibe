from __future__ import annotations

import asyncio
import json
import socket
import sys
from types import SimpleNamespace

import httpx
from fastapi.testclient import TestClient
import pytest

from core import internal_server
from core.computer_use import (
    COMPUTER_USE_DESKTOP_SNAPSHOT_SHA256,
    COMPUTER_USE_FILE_PICKER_SNAPSHOT_SHA256,
    ComputerUseStatus,
)
from vibe import desktop_runtime, internal_client, ui_server
from vibe.ui_server import app
from tests.ui_server_test_helpers import csrf_headers


@pytest.fixture(params=["macos", "windows", "linux", "unknown"])
def host_platform(request, monkeypatch):
    """Make API expectations explicit, independent of the test runner OS."""
    monkeypatch.setattr(ui_server, "_desktop_host_platform", lambda: request.param)
    return request.param


@pytest.mark.parametrize("sys_platform,windows_schema", [("darwin", 0), ("linux", 1), ("win32", 0), ("win32", 1)])
def test_controller_ipc_owns_desktop_capability_and_identity(monkeypatch, sys_platform, windows_schema) -> None:
    """The UI process must not infer support from its own package version."""
    from core import computer_use

    controller = SimpleNamespace(controller_id="controller-test")
    client = TestClient(internal_server.create_app(controller))
    monkeypatch.setattr(internal_server, "os", SimpleNamespace(name="nt" if sys_platform == "win32" else "posix"))
    monkeypatch.setattr(internal_server, "sys", SimpleNamespace(platform=sys_platform))
    monkeypatch.setattr(computer_use, "COMPUTER_USE_WINDOWS_SCHEMA_VERSION", windows_schema)
    monkeypatch.setattr(computer_use.platform_module, "machine", lambda: "AMD64")
    response = client.get("/internal/desktop/capabilities")
    assert response.status_code == 200
    expected = {"computer_use_schema": 1, "computer_use_tool_profile": "session-display-v1", "controller_id": "controller-test"}
    if sys_platform == "darwin":
        expected["computer_use_desktop_profile"] = "mac-desktop-control-v2"
        expected["computer_use_file_picker_profile"] = "mac-file-picker-v1"
    if sys_platform == "win32":
        expected["computer_use_windows_schema"] = windows_schema
        if windows_schema == 1:
            expected["computer_use_desktop_profile"] = "win-desktop-control-v1"
    assert response.json() == expected


@pytest.mark.parametrize("host,expected", [("macos", "mac-desktop-control-v2"), ("windows", "win-desktop-control-v1")])
@pytest.mark.parametrize("profile", [
    None, "session-display-v1", "mac-desktop-control-v1", "mac-desktop-control-v2", "win-desktop-control-v1",
])
def test_desktop_setting_support_requires_the_current_desktop_profile(monkeypatch, host, expected, profile) -> None:
    monkeypatch.setattr(ui_server, "_desktop_host_platform", lambda: host)
    monkeypatch.setattr(ui_server, "desktop_computer_use_shell_is_live", lambda: True)

    async def capabilities():
        return {} if profile is None else {"computer_use_desktop_profile": profile}

    monkeypatch.setattr(internal_client, "desktop_capabilities", capabilities)
    assert asyncio.run(ui_server._desktop_control_setting_supported()) is (profile == expected)


@pytest.mark.parametrize("os_name,schema,machine", [("posix", 0, "AMD64"), ("nt", 1, "ARM64"), ("nt", 1, "x86")])
def test_windows_desktop_setting_rejects_rollback_and_unsupported_hosts(monkeypatch, os_name, schema, machine):
    from core import computer_use

    monkeypatch.setattr(ui_server, "_desktop_host_platform", lambda: "windows")
    monkeypatch.setattr(ui_server, "os", SimpleNamespace(name=os_name))
    monkeypatch.setattr(computer_use, "COMPUTER_USE_WINDOWS_SCHEMA_VERSION", schema)
    monkeypatch.setattr(computer_use.platform_module, "machine", lambda: machine)
    monkeypatch.setattr(ui_server, "desktop_computer_use_shell_is_live", lambda: False)
    assert asyncio.run(ui_server._desktop_control_setting_availability()) == {
        "supported": False, "available": False, "reason": "unsupported_host",
    }


@pytest.mark.parametrize("status,reason,expected", [
    ("needs_permission", "accessibility", "unavailable"),
    ("needs_permission", "screen_recording", "unavailable"),
    ("unavailable", "permission_required", "unavailable"),
    ("off", "toggle_off", "computer_use_off"),
    ("unavailable", "pipe_unverified", "computer_use_state_unverified"),
    ("unavailable", "session_locked", "session_locked"),
    ("unavailable", "shell_not_running", "desktop_runtime_unavailable"),
    ("ready", None, None),
    ("ready", None, "desktop_profile_unavailable"),
])
def test_windows_setting_requires_windows_snapshot_and_never_requests_macos_grants(
    monkeypatch, status, reason, expected,
) -> None:
    from core.computer_use import COMPUTER_USE_WINDOWS_DESKTOP_SNAPSHOT_SHA256

    monkeypatch.setattr(ui_server, "_desktop_host_platform", lambda: "windows")
    monkeypatch.setattr(ui_server, "desktop_computer_use_shell_is_live", lambda: True)

    async def capabilities():
        return {"computer_use_desktop_profile": "win-desktop-control-v1"}

    monkeypatch.setattr(internal_client, "desktop_capabilities", capabilities)
    digest = (COMPUTER_USE_DESKTOP_SNAPSHOT_SHA256 if expected == "desktop_profile_unavailable"
              else COMPUTER_USE_WINDOWS_DESKTOP_SNAPSHOT_SHA256)
    state = SimpleNamespace(tool_snapshot=SimpleNamespace(sha256=digest))
    monkeypatch.setattr("core.computer_use.effective_computer_use_status", lambda: ComputerUseStatus(status, reason, state))
    assert asyncio.run(ui_server._desktop_control_setting_availability()) == {
        "supported": True, "available": expected is None, "reason": expected,
    }


@pytest.mark.parametrize("permission", ["accessibility", "screen_recording"])
def test_desktop_setting_availability_blocks_missing_macos_permission(
    monkeypatch,
    permission,
) -> None:
    monkeypatch.setattr(ui_server, "_desktop_host_platform", lambda: "macos")
    monkeypatch.setattr(ui_server, "desktop_computer_use_shell_is_live", lambda: True)

    async def capabilities():
        return {"computer_use_desktop_profile": "mac-desktop-control-v2"}

    monkeypatch.setattr(internal_client, "desktop_capabilities", capabilities)
    monkeypatch.setattr(
        "core.computer_use.effective_computer_use_status",
        lambda: ComputerUseStatus("needs_permission", permission),
    )

    assert asyncio.run(ui_server._desktop_control_setting_availability()) == {
        "supported": True,
        "available": False,
        "reason": permission,
    }


@pytest.mark.parametrize("picker_marker", [None, "mac-file-picker-v1"])
@pytest.mark.parametrize(
    ("snapshot_sha256", "expected"),
    [
        (
            "0" * 64,
            {"supported": True, "available": False, "reason": "desktop_profile_unavailable"},
        ),
        (
            COMPUTER_USE_DESKTOP_SNAPSHOT_SHA256,
            {"supported": True, "available": True, "reason": None},
        ),
        (COMPUTER_USE_FILE_PICKER_SNAPSHOT_SHA256, None),
        (None, {"supported": True, "available": False, "reason": "desktop_profile_unavailable"}),
    ],
)
def test_desktop_setting_availability_requires_an_approved_ready_snapshot(
    monkeypatch,
    snapshot_sha256,
    expected,
    picker_marker,
) -> None:
    monkeypatch.setattr(ui_server, "_desktop_host_platform", lambda: "macos")
    monkeypatch.setattr(ui_server, "desktop_computer_use_shell_is_live", lambda: True)

    async def capabilities():
        payload = {"computer_use_desktop_profile": "mac-desktop-control-v2"}
        if picker_marker is not None:
            payload["computer_use_file_picker_profile"] = picker_marker
        return payload

    monkeypatch.setattr(internal_client, "desktop_capabilities", capabilities)
    if snapshot_sha256 == COMPUTER_USE_FILE_PICKER_SNAPSHOT_SHA256:
        available = picker_marker == "mac-file-picker-v1"
        expected = {"supported": True, "available": available,
                    "reason": None if available else "desktop_profile_unavailable"}
    state = (
        None
        if snapshot_sha256 is None
        else SimpleNamespace(tool_snapshot=SimpleNamespace(sha256=snapshot_sha256))
    )
    monkeypatch.setattr(
        "core.computer_use.effective_computer_use_status",
        lambda: ComputerUseStatus("ready", None, state),
    )

    assert asyncio.run(ui_server._desktop_control_setting_availability()) == expected


@pytest.mark.parametrize(
    ("status", "reason", "expected_reason"),
    [
        ("off", "never_enabled", "computer_use_off"),
        ("off", "toggle_off", "computer_use_off"),
        ("unavailable", "state_unverified", "computer_use_state_unverified"),
        ("unavailable", "invalid_state_file", "computer_use_state_unverified"),
        ("unavailable", "snapshot_invalid", "computer_use_state_unverified"),
        ("unavailable", "shell_not_running", "desktop_runtime_unavailable"),
        ("unavailable", "daemon_unreachable", "desktop_runtime_unavailable"),
    ],
)
def test_desktop_setting_availability_explains_computer_use_state(
    monkeypatch,
    status,
    reason,
    expected_reason,
) -> None:
    monkeypatch.setattr(ui_server, "_desktop_host_platform", lambda: "macos")
    monkeypatch.setattr(ui_server, "desktop_computer_use_shell_is_live", lambda: True)

    async def capabilities():
        return {"computer_use_desktop_profile": "mac-desktop-control-v2"}

    monkeypatch.setattr(internal_client, "desktop_capabilities", capabilities)
    monkeypatch.setattr(
        "core.computer_use.effective_computer_use_status",
        lambda: ComputerUseStatus(status, reason),
    )

    assert asyncio.run(ui_server._desktop_control_setting_availability()) == {
        "supported": True,
        "available": False,
        "reason": expected_reason,
    }


def test_desktop_setting_keeps_an_enabled_switch_visible_when_runtime_is_down(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        ui_server,
        "_desktop_control_setting_availability",
        lambda: asyncio.sleep(
            0,
            result={
                "supported": True,
                "available": False,
                "reason": "desktop_runtime_unavailable",
            },
        ),
    )
    monkeypatch.setattr(
        "config.v2_config.V2Config.load",
        lambda *args, **kwargs: SimpleNamespace(
            runtime=SimpleNamespace(computer_use_desktop_enabled=True),
        ),
    )

    response = app.test_client().get(
        "/api/settings/computer-use/full-desktop",
        base_url="http://127.0.0.1:5123",
    )

    assert response.status_code == 200
    assert response.get_json() == {
        "supported": True,
        "available": False,
        "reason": "desktop_runtime_unavailable",
        "enabled": True,
    }


@pytest.mark.parametrize(
    ("method", "payload", "availability", "expected_status", "expected_body"),
    [
        (
            "PUT",
            {"enabled": True},
            {"supported": True, "available": False, "reason": "screen_recording"},
            409,
            {
                "ok": False,
                "code": "desktop_control_unavailable",
                "reason": "screen_recording",
            },
        ),
        (
            "PUT",
            {},
            {"supported": True, "available": True, "reason": None},
            400,
            {"ok": False, "code": "invalid_payload"},
        ),
    ],
)
def test_desktop_setting_reports_unavailable_and_invalid_payload_paths(
    monkeypatch,
    method,
    payload,
    availability,
    expected_status,
    expected_body,
) -> None:
    monkeypatch.setattr(
        ui_server,
        "_desktop_control_setting_availability",
        lambda: asyncio.sleep(0, result=availability),
    )
    client = app.test_client()
    response = client.request(
        method,
        "/api/settings/computer-use/full-desktop",
        json=payload,
        headers=csrf_headers(client, base_url="http://127.0.0.1:5123"),
        base_url="http://127.0.0.1:5123",
    )
    assert response.status_code == expected_status
    assert response.get_json() == expected_body


def test_desktop_policy_protects_configured_cloud_origins(monkeypatch) -> None:
    from config.v2_config import V2Config
    from core.computer_desktop import _protected_origins

    config = V2Config.default()
    config.ui.setup_host = "localhost"
    config.remote_access.vibe_cloud.public_url = "https://custom.example.test/"
    config.remote_access.vibe_cloud.backend_url = "https://backend.example.test/api"
    monkeypatch.setattr("core.computer_desktop.socket.gethostname", lambda: "fixture")
    monkeypatch.setattr("core.computer_desktop.psutil.net_if_addrs", lambda: {"Ethernet": [
        SimpleNamespace(family=socket.AF_INET, address="192.0.2.15"),
        SimpleNamespace(family=socket.AF_INET6, address="fe80::1%11"),
    ]})

    origins = _protected_origins(config, [5123])

    assert "https://custom.example.test" in origins
    assert "https://backend.example.test" in origins
    assert {"http://fixture:5123", "http://192.0.2.15:5123", "https://[fe80::1]:5123"} <= set(origins)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file identity and DACL")
def test_windows_policy_is_private_on_first_publish_and_replacement(tmp_path, monkeypatch):
    from config.v2_config import V2Config
    from core import computer_desktop
    from core.private_fs import windows_security

    cfg = tmp_path / "config.json"
    cfg.write_text("{}", encoding="utf-8")
    config = V2Config.default()
    config.runtime.computer_use_desktop_enabled = True
    monkeypatch.setattr(computer_desktop, "get_config_path", lambda: cfg)
    monkeypatch.setattr(computer_desktop.V2Config, "load", lambda *args, **kwargs: config)
    state = tmp_path / "computer-use.json"
    policy = tmp_path / "desktop-control-policy.json"
    for _ in range(2):
        assert computer_desktop.publish_desktop_policy(state)
        windows_security().validate_path(policy)
        assert json.loads(policy.read_bytes())["configuration_stamp"] == computer_desktop._config_stamp(cfg)


def test_publish_desktop_policy_binds_the_config_revision_and_fails_closed(
    monkeypatch,
    tmp_path,
) -> None:
    from config.v2_config import V2Config
    from core import computer_desktop

    config_path = tmp_path / "config.json"
    config_path.write_text("fixture", encoding="utf-8")
    config = V2Config.default()
    config.runtime.computer_use_desktop_enabled = True
    config.ui.setup_port = 5123
    stamp = [1, 2, 3, 4, 5, 6, 7]
    writes: list[tuple[object, str]] = []

    monkeypatch.setattr(computer_desktop.sys, "platform", "darwin")
    monkeypatch.setattr(computer_desktop, "get_config_path", lambda: config_path)
    monkeypatch.setattr(computer_desktop.V2Config, "load", lambda *args, **kwargs: config)
    monkeypatch.setattr(computer_desktop, "_config_stamp", lambda _path: stamp)
    monkeypatch.setattr(
        computer_desktop,
        "write_atomic",
        lambda path, payload: writes.append((path, payload)),
    )
    monkeypatch.setattr(computer_desktop.psutil, "net_if_addrs", lambda: {})

    state_path = tmp_path / "computer-use.json"
    assert computer_desktop.publish_desktop_policy(state_path) is True
    assert len(writes) == 1
    path, raw = writes[0]
    assert path == tmp_path / computer_desktop.DESKTOP_POLICY_FILE
    payload = json.loads(raw)
    assert payload["enabled"] is True
    assert payload["configuration_path"] == str(config_path)
    assert payload["configuration_stamp"] == stamp
    assert payload["protected_local_ports"] == [5123]

    config.runtime.computer_use_desktop_enabled = False
    writes.clear()
    assert computer_desktop.publish_desktop_policy(state_path) is False
    assert writes == []


def test_old_controller_unknown_endpoint_maps_to_schema_zero(monkeypatch) -> None:
    """A released pre-feature Controller is definitively unsupported."""

    endpoint = SimpleNamespace(
        base_url="http://controller",
        headers={},
        descriptor=None,
    )

    async def resolve(_socket_path):
        return endpoint

    monkeypatch.setattr(internal_client, "_resolve_endpoint_async", resolve)
    monkeypatch.setattr(
        internal_client,
        "_async_transport",
        lambda _endpoint: httpx.MockTransport(
            lambda _request: httpx.Response(404, json={"detail": "Not Found"})
        ),
    )

    assert asyncio.run(internal_client.desktop_capabilities()) == {
        "computer_use_schema": 0,
        "controller_id": "legacy",
    }


@pytest.mark.parametrize("windows_schema", [None, 0, 1, True, "1", -1])
def test_internal_client_preserves_valid_windows_capability_and_refuses_malformed(monkeypatch, windows_schema):
    endpoint = SimpleNamespace(base_url="http://controller", headers={}, descriptor=None)

    async def resolve(_socket_path):
        return endpoint

    payload = {"computer_use_schema": 1, "controller_id": "test"}
    if windows_schema is not None:
        payload["computer_use_windows_schema"] = windows_schema
    monkeypatch.setattr(internal_client, "_resolve_endpoint_async", resolve)
    monkeypatch.setattr(internal_client, "_async_transport", lambda _endpoint: httpx.MockTransport(
        lambda _request: httpx.Response(200, json=payload)
    ))
    if windows_schema is True or windows_schema == "1" or windows_schema == -1:
        with pytest.raises(internal_client.InternalServerUnavailable):
            asyncio.run(internal_client.desktop_capabilities())
    else:
        assert asyncio.run(internal_client.desktop_capabilities()) == payload


@pytest.mark.parametrize("profile", [None, "unknown", "session-display-v1", True, {"path": "/untrusted"}])
def test_ui_desktop_capabilities_are_forwarded_from_controller(monkeypatch, profile) -> None:
    """Only the exact profile crosses Controller IPC and the shell's HTTP boundary."""
    legacy = {"computer_use_schema": 1, "controller_id": "controller-test"}
    payload = {**legacy, "snapshot_path": "/untrusted", "computer_use_desktop_profile": "win-desktop-control-v1",
               "computer_use_windows_schema": 1}
    if profile is not None:
        payload["computer_use_tool_profile"] = profile
    endpoint = SimpleNamespace(base_url="http://controller", headers={}, descriptor=None)

    async def resolve(_socket_path):
        return endpoint

    monkeypatch.setattr(internal_client, "_resolve_endpoint_async", resolve)
    monkeypatch.setattr(internal_client, "_async_transport", lambda _: httpx.MockTransport(
        lambda _: httpx.Response(200, json=payload)
    ))
    response = app.test_client().get(
        "/api/desktop/capabilities",
        base_url="http://127.0.0.1:5123",
    )
    assert response.status_code == 200
    expected = dict(legacy, computer_use_windows_schema=1)
    if profile == "session-display-v1":
        expected["computer_use_desktop_profile"] = "win-desktop-control-v1"
        expected["computer_use_tool_profile"] = profile
    assert response.get_json() == expected
    assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize(
    ("failure", "error"),
    [
        (internal_client.InternalServerTimeout("slow"), "controller_timeout"),
        (
            internal_client.InternalServerUnavailable("offline"),
            "controller_unavailable",
        ),
    ],
)
def test_ui_desktop_capabilities_classify_transient_controller_failures(
    monkeypatch,
    failure,
    error,
) -> None:
    """Transient Controller failures stay non-definitive for the native cache."""

    async def capabilities():
        raise failure

    monkeypatch.setattr(internal_client, "desktop_capabilities", capabilities)
    response = app.test_client().get(
        "/api/desktop/capabilities",
        base_url="http://127.0.0.1:5123",
    )
    assert response.status_code == 503
    assert response.get_json() == {
        "ok": False,
        "error": error,
    }


def test_workbench_status_supports_adopted_runtime_when_native_shell_is_live(
    monkeypatch, host_platform,
) -> None:
    """An untagged adopted Runtime still consumes the live shell state."""

    monkeypatch.setattr(
        desktop_runtime,
        "desktop_caller_provenance",
        lambda: frozenset(),
    )
    monkeypatch.setattr(
        ui_server,
        "desktop_computer_use_shell_is_live",
        lambda: True,
    )
    monkeypatch.setattr(
        ui_server,
        "effective_computer_use_status",
        lambda: ComputerUseStatus("needs_permission", "screen_recording"),
    )
    response = app.test_client().get(
        "/api/desktop/computer-use/status",
        base_url="http://127.0.0.1:5123",
    )
    assert response.status_code == 200
    assert response.get_json() == {
        "supported": True,
        "status": "needs_permission",
        "reason": "screen_recording",
        "enabled": None,
        "host_platform": host_platform,
    }
    assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize(
    ("status", "reason"),
    [("off", "never_enabled"), ("unavailable", "invalid_state_file")],
)
def test_workbench_keeps_first_install_and_recovery_visible_for_live_shell(
    monkeypatch, status, reason, host_platform
):
    monkeypatch.setattr(ui_server, "desktop_computer_use_shell_is_live", lambda: True)
    monkeypatch.setattr(
        ui_server,
        "effective_computer_use_status",
        lambda: ComputerUseStatus(status, reason),
    )

    response = app.test_client().get(
        "/api/desktop/computer-use/status",
        base_url="http://127.0.0.1:5123",
    )

    assert response.status_code == 200
    assert response.get_json() == {
        "supported": True,
        "status": status,
        "reason": reason,
        "enabled": False if reason == "never_enabled" else None,
        "host_platform": host_platform,
    }


def test_workbench_status_supports_shell_started_runtime_from_the_same_state_source(
    monkeypatch, host_platform,
) -> None:
    monkeypatch.setattr(
        desktop_runtime,
        "desktop_caller_provenance",
        lambda: frozenset({"desktop-runtime"}),
    )
    monkeypatch.setattr(
        ui_server,
        "desktop_computer_use_shell_is_live",
        lambda: True,
    )
    monkeypatch.setattr(
        ui_server,
        "effective_computer_use_status",
        lambda: ComputerUseStatus("off", "toggle_off"),
    )
    response = app.test_client().get(
        "/api/desktop/computer-use/status",
        base_url="http://127.0.0.1:5123",
    )
    assert response.status_code == 200
    assert response.get_json() == {
        "supported": True,
        "status": "off",
        "reason": "toggle_off",
        "enabled": None,  # phase alone is not a readable state record
        "host_platform": host_platform,
    }
    assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize(
    ("controller_identity", "expected_status", "expected_reason"),
    [
        ({"service": "vibe-remote-internal"}, "ready", None),
        (None, "unavailable", "controller_unavailable"),
    ],
)
def test_workbench_ready_status_reflects_controller_ipc_health(
    monkeypatch,
    controller_identity,
    expected_status,
    expected_reason,
    host_platform,
) -> None:
    monkeypatch.setattr(ui_server, "desktop_computer_use_shell_is_live", lambda: True)
    monkeypatch.setattr(
        ui_server,
        "effective_computer_use_status",
        lambda: ComputerUseStatus("ready", None),
    )

    async def controller_health():
        return controller_identity

    monkeypatch.setattr(
        internal_client,
        "health_identity",
        controller_health,
    )

    response = app.test_client().get(
        "/api/desktop/computer-use/status",
        base_url="http://127.0.0.1:5123",
    )

    assert response.status_code == 200
    assert response.get_json() == {
        "supported": True,
        "status": expected_status,
        "reason": expected_reason,
        "enabled": None,
        "host_platform": host_platform,
    }
    assert response.headers["Cache-Control"] == "no-store"


def test_workbench_status_hides_computer_use_without_live_native_shell(
    monkeypatch, host_platform,
) -> None:
    monkeypatch.setattr(
        desktop_runtime,
        "desktop_caller_provenance",
        lambda: frozenset({"desktop-runtime"}),
    )
    monkeypatch.setattr(
        ui_server,
        "desktop_computer_use_shell_is_live",
        lambda: False,
    )
    response = app.test_client().get(
        "/api/desktop/computer-use/status",
        base_url="http://127.0.0.1:5123",
    )
    assert response.status_code == 200
    assert response.get_json() == {
        "supported": False,
        "status": "unavailable",
        "reason": "unsupported_host",
        "enabled": None,
        "host_platform": host_platform,
    }
    assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize(
    ("platform", "os_name", "expected"),
    [("darwin", "posix", "macos"), ("win32", "nt", "windows"),
     ("linux", "posix", "linux"), ("freebsd14", "posix", "unknown")],
)
def test_host_platform_is_derived_from_server_process(monkeypatch, platform, os_name, expected):
    monkeypatch.setattr(ui_server, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(ui_server, "os", SimpleNamespace(name=os_name))
    assert ui_server._desktop_host_platform() == expected


def test_workbench_status_reports_server_host_platform_for_unsupported_windows_host(
    monkeypatch,
) -> None:
    monkeypatch.setattr(ui_server, "_desktop_host_platform", lambda: "windows")
    # Exercise the actual Windows rollback guard, not a fake supported result.
    from core import computer_use

    monkeypatch.setattr(computer_use, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(computer_use.platform_module, "machine", lambda: "AMD64")
    monkeypatch.setattr(computer_use, "COMPUTER_USE_WINDOWS_SCHEMA_VERSION", 0)

    response = app.test_client().get(
        "/api/desktop/computer-use/status",
        base_url="http://127.0.0.1:5123",
    )

    assert response.status_code == 200
    assert response.get_json() == {
        "supported": False,
        "status": "unavailable",
        "reason": "unsupported_host",
        "enabled": None,
        "host_platform": "windows",
    }
