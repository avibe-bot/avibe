from __future__ import annotations

import vibe.runtime


import asyncio
import io
import json
import os
import socket
import subprocess
import sys
import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from config import paths
from config.v2_config import (
    AgentsConfig,
    PlatformsConfig,
    RemoteAccessConfig,
    RuntimeConfig,
    SlackConfig,
    UiConfig,
    V2Config,
)
from vibe import cli, internal_client, login_autostart, runtime
from vibe.macos_session_diagnostics import CommandResult
from vibe.desktop_runtime import (
    desktop_caller_provenance,
    desktop_runtime_id,
    desktop_endpoint_payload,
    desktop_origin,
    is_private_desktop_runtime_path,
    private_desktop_backends_root,
    private_desktop_node_bin,
    private_desktop_npm_cli,
    private_desktop_runtime_root,
    requires_desktop_loopback_listener,
    ui_listener_hosts,
)
from vibe.ui_server import _bind_ui_sockets, app


READY_EXTERNAL_CONTROLLER_BUNDLED_UI_FIXTURE = json.loads(
    (
        Path(__file__).parent
        / "fixtures"
        / "desktop_ready_external_controller_bundled_ui.json"
    ).read_text(encoding="utf-8")
)


@pytest.mark.parametrize(
    ("bind_host", "expected_origin", "expected_listeners"),
    [
        ("127.0.0.1", "http://127.0.0.1:5123", ("127.0.0.1",)),
        ("127.0.0.2", "http://127.0.0.1:5123", ("127.0.0.2", "127.0.0.1")),
        ("0.0.0.0", "http://127.0.0.1:5123", ("0.0.0.0",)),
        ("192.168.1.20", "http://127.0.0.1:5123", ("192.168.1.20", "127.0.0.1")),
        ("100.97.103.112", "http://127.0.0.1:5123", ("100.97.103.112", "127.0.0.1")),
        ("::1", "http://[::1]:5123", ("::1",)),
        ("::", "http://[::1]:5123", ("::",)),
        ("*", "http://127.0.0.1:5123", ("0.0.0.0",)),
        ("[::1]", "http://[::1]:5123", ("::1",)),
        ("fd7a:115c:a1e0::42", "http://[::1]:5123", ("fd7a:115c:a1e0::42", "::1")),
    ],
)
def test_desktop_origin_and_listener_contract(bind_host, expected_origin, expected_listeners):
    assert desktop_origin(bind_host, 5123) == expected_origin
    assert desktop_endpoint_payload(bind_host, 5123) == {
        "schema_version": 1,
        "origin": expected_origin,
    }
    assert ui_listener_hosts(bind_host) == expected_listeners


def test_specific_hostname_gets_ipv4_desktop_listener(monkeypatch):
    def unresolved(*_args, **_kwargs):
        raise socket.gaierror("unresolved test hostname")

    monkeypatch.setattr(socket, "getaddrinfo", unresolved)

    assert requires_desktop_loopback_listener("192.0.2.20.example.invalid") is True
    assert ui_listener_hosts("192.0.2.20.example.invalid") == (
        "192.0.2.20.example.invalid",
        "127.0.0.1",
    )


def test_localhost_does_not_add_duplicate_listener(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))
        ],
    )

    assert requires_desktop_loopback_listener("localhost") is False
    assert ui_listener_hosts("localhost") == ("localhost",)


def test_hostname_resolving_to_loopback_does_not_add_duplicate_listener(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))
        ],
    )
    assert requires_desktop_loopback_listener("avibe-loopback.test") is False
    assert ui_listener_hosts("avibe-loopback.test") == ("avibe-loopback.test",)


def test_hostname_resolving_to_another_ipv4_loopback_adds_advertised_listener(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.2", 0))
        ],
    )
    assert requires_desktop_loopback_listener("avibe-other-loopback.test") is True
    assert ui_listener_hosts("avibe-other-loopback.test") == (
        "avibe-other-loopback.test",
        "127.0.0.1",
    )


def test_numeric_string_port_is_normalized_for_endpoint_and_health_urls():
    assert desktop_origin("127.0.0.1", "05123") == "http://127.0.0.1:5123"
    assert desktop_endpoint_payload("127.0.0.1", "5123") == {
        "schema_version": 1,
        "origin": "http://127.0.0.1:5123",
    }
    assert runtime._ui_health_urls("127.0.0.1", "5123") == (
        "http://127.0.0.1:5123/health",
        "http://127.0.0.1:5123/ready",
    )


def test_desktop_runtime_id_accepts_only_lowercase_sha256():
    runtime_id = "a" * 64

    assert desktop_runtime_id({"AVIBE_DESKTOP_RUNTIME_ID": runtime_id}) == runtime_id
    assert desktop_runtime_id({"AVIBE_DESKTOP_RUNTIME_ID": "A" * 64}) is None
    assert desktop_runtime_id({"AVIBE_DESKTOP_RUNTIME_ID": "short"}) is None
    assert desktop_runtime_id({}) is None


def _host_marker(runtime_id: str) -> dict[str, object]:
    """The marker the desktop host writes into a private tree it unpacks.

    `write_marker` in desktop/runtime-host/src/private_runtime.rs serialises
    `RuntimeBundleManifest` into `.avibe-runtime.json` at the tree root,
    `<install root>/<runtime_version>/<archive_sha256[:16]>/`. Field names and
    values are copied from that struct and its `write_bundle` test fixture.
    """

    return {
        "schema_version": 2,
        "runtime_version": "3.0.0-test",
        "os": "macos",
        "arch": "aarch64",
        "archive": "runtime.zip",
        "archive_sha256": runtime_id,
        "archive_size": 1234,
        "unpacked_size": 21,
        "entry_count": 3,
        "tree_sha256": "d" * 64,
        "python_entrypoint": "python/bin/python3",
        "node_entrypoint": "tools/bin/node",
        "npm_entrypoint": "tools/npm/bin/npm-cli.js",
        "python_distribution": {"url": "https://example.invalid/python", "sha256": "a" * 64},
        "node_distribution": {"url": "https://example.invalid/node", "sha256": "b" * 64},
        "npm_version": "10.9.8",
        "avibe_wheel": {"name": "avibe_os-3.0.0-py3-none-any.whl", "sha256": "c" * 64},
    }


def _write_marker(path: Path, marker: object) -> None:
    # serde_json::to_vec writes compact JSON.
    path.write_text(json.dumps(marker, separators=(",", ":")), encoding="utf-8")


@pytest.fixture
def desktop_tree(tmp_path):
    """An unpacked private tree: `python/bin/python3` links to `python3.12`, as in the bundle."""

    if os.name == "nt":
        pytest.skip("the POSIX tree layout links python3 to python3.12")
    runtime_id = "e" * 64
    root = tmp_path / "install" / "3.0.0-test" / runtime_id[:16]
    bin_dir = root / "python" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "python3.12").write_bytes(b"")
    (bin_dir / "python3").symlink_to("python3.12")
    _write_marker(root / ".avibe-runtime.json", _host_marker(runtime_id))
    return SimpleNamespace(root=root, interpreter=bin_dir / "python3", runtime_id=runtime_id)


@pytest.mark.parametrize("name", ["python3", "python3.12"])
def test_a_desktop_tree_interpreter_acts_for_its_tree(desktop_tree, monkeypatch, name):
    monkeypatch.setattr(sys, "executable", str(desktop_tree.interpreter.parent / name))
    other = "f" * 64

    assert desktop_caller_provenance() == {desktop_tree.runtime_id}
    monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ID", desktop_tree.runtime_id)
    assert desktop_caller_provenance() == {desktop_tree.runtime_id}
    monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ID", other)
    assert desktop_caller_provenance() == {desktop_tree.runtime_id, other}


def test_a_caller_outside_any_tree_has_only_its_env_provenance(desktop_tree, monkeypatch, tmp_path):
    outside = tmp_path / "venv" / "bin" / "python3"
    outside.parent.mkdir(parents=True)
    outside.write_bytes(b"")
    monkeypatch.setattr(sys, "executable", str(outside))

    assert desktop_caller_provenance() == frozenset()
    monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ID", desktop_tree.runtime_id)
    assert desktop_caller_provenance() == {desktop_tree.runtime_id}


@pytest.mark.parametrize(
    ("node_entrypoint", "path_node", "launcher_node", "expected_version"),
    [
        ("tools/bin/node", False, False, "22.23.4"),
        ("tools/bin/node", True, False, "22.23.4"),
        ("tools/bin/node", True, True, "22.23.4"),
        ("tools/bin/missing", True, False, "24.1.0"),
        ("tools/bin/missing", False, False, None),
        ("../outside-node", True, False, "24.1.0"),
    ],
)
def test_doctor_node_status_prefers_its_own_desktop_bundle(
    desktop_tree, monkeypatch, tmp_path, node_entrypoint, path_node, launcher_node, expected_version
):
    from vibe.api import dependencies_status

    def write_node(path, version):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!/bin/sh\nprintf '%s\\n' 'v{version}'\n", encoding="utf-8")
        path.chmod(0o755)

    bundled = desktop_tree.root / "tools/bin/node"
    write_node(bundled, "22.23.4")
    write_node(desktop_tree.root.parent / "outside-node", "23.0.0")
    _write_marker(
        desktop_tree.root / ".avibe-runtime.json",
        {**_host_marker(desktop_tree.runtime_id), "node_entrypoint": node_entrypoint},
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if path_node:
        write_node(bin_dir / "node", "24.1.0")
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.delenv("VIBE_SHOW_RUNTIME_NODE_BIN", raising=False)
    if launcher_node:
        monkeypatch.setenv("VIBE_SHOW_RUNTIME_NODE_BIN", str(bundled))
    monkeypatch.setattr(sys, "executable", str(desktop_tree.interpreter))

    [node] = dependencies_status(offline=True, dependency_ids=["node"])["deps"]

    assert node["version"] == expected_version
    assert node["status"] == ("ready" if expected_version else "missing")


# Every interpreter layout a desktop bundle ships, from the bundle's own sources.
_BUNDLE_PYTHON_ENTRYPOINTS = sorted(
    {
        target["python_entrypoint"]
        for target in json.loads(
            (Path(__file__).resolve().parents[1] / "desktop" / "runtime-sources.json").read_text(encoding="utf-8")
        )["targets"].values()
    }
)


@pytest.fixture(params=_BUNDLE_PYTHON_ENTRYPOINTS)
def bundle_tree(request, tmp_path):
    """A private tree with the interpreter where one of the bundle targets puts it."""

    runtime_id = "e" * 64
    root = tmp_path / "install" / "3.0.0-test" / runtime_id[:16]
    interpreter = root / request.param
    interpreter.parent.mkdir(parents=True)
    interpreter.write_bytes(b"")
    _write_marker(root / ".avibe-runtime.json", {**_host_marker(runtime_id), "python_entrypoint": request.param})
    return SimpleNamespace(root=root, interpreter=interpreter, entrypoint=request.param, runtime_id=runtime_id)


def test_every_bundle_interpreter_acts_for_its_tree(bundle_tree, monkeypatch):
    monkeypatch.setattr(sys, "executable", str(bundle_tree.interpreter))

    assert desktop_caller_provenance() == {bundle_tree.runtime_id}


def test_a_marker_above_the_tree_root_names_no_tree(bundle_tree, monkeypatch):
    # Its entrypoint does lead to this interpreter, but from above the root.
    (bundle_tree.root / ".avibe-runtime.json").unlink()
    stray = {**_host_marker("f" * 64), "python_entrypoint": f"{bundle_tree.root.name}/{bundle_tree.entrypoint}"}
    _write_marker(bundle_tree.root.parent / ".avibe-runtime.json", stray)
    monkeypatch.setattr(sys, "executable", str(bundle_tree.interpreter))

    assert desktop_caller_provenance() == frozenset()


def _replace_marker(**fields):
    def write(root: Path, interpreter: Path, runtime_id: str) -> None:
        _write_marker(root / ".avibe-runtime.json", {**_host_marker(runtime_id), **fields})

    return write


def _absolute_entrypoint(root: Path, interpreter: Path, runtime_id: str) -> None:
    _replace_marker(python_entrypoint=str(interpreter))(root, interpreter, runtime_id)


def _missing_field(name: str):
    def write(root: Path, interpreter: Path, runtime_id: str) -> None:
        marker = _host_marker(runtime_id)
        del marker[name]
        _write_marker(root / ".avibe-runtime.json", marker)

    return write


def _raw_marker(raw: bytes):
    def write(root: Path, interpreter: Path, runtime_id: str) -> None:
        (root / ".avibe-runtime.json").write_bytes(raw)

    return write


def _oversized_marker(root: Path, interpreter: Path, runtime_id: str) -> None:
    raw = json.dumps(_host_marker(runtime_id)).encode()
    (root / ".avibe-runtime.json").write_bytes(raw + b" " * (32 * 1024 + 1 - len(raw)))


def _symlinked_marker(root: Path, interpreter: Path, runtime_id: str) -> None:
    elsewhere = root.parent / "marker.json"
    _write_marker(elsewhere, _host_marker(runtime_id))
    (root / ".avibe-runtime.json").symlink_to(elsewhere)


@pytest.mark.parametrize(
    "write_marker",
    [
        pytest.param(_replace_marker(archive_sha256="E" * 64), id="uppercase-id"),
        pytest.param(_replace_marker(archive_sha256="e" * 63), id="short-id"),
        pytest.param(_missing_field("archive_sha256"), id="no-id"),
        pytest.param(_missing_field("python_entrypoint"), id="no-entrypoint"),
        pytest.param(_replace_marker(python_entrypoint=["python", "bin", "python3"]), id="entrypoint-not-a-string"),
        pytest.param(_replace_marker(python_entrypoint="tools/bin/node"), id="entrypoint-elsewhere"),
        pytest.param(_absolute_entrypoint, id="absolute-entrypoint"),
        pytest.param(_raw_marker(b"[]"), id="not-an-object"),
        pytest.param(_raw_marker(b"{not json"), id="not-json"),
        pytest.param(_oversized_marker, id="oversized"),
        pytest.param(_symlinked_marker, id="symlinked"),
    ],
)
def test_an_invalid_root_marker_names_no_tree(desktop_tree, monkeypatch, write_marker):
    marker = desktop_tree.root / ".avibe-runtime.json"
    marker.unlink()
    write_marker(desktop_tree.root, desktop_tree.interpreter, desktop_tree.runtime_id)
    # A marker further up does not stand in for the broken one.
    _write_marker(desktop_tree.root.parent / ".avibe-runtime.json", _host_marker(desktop_tree.runtime_id))
    monkeypatch.setattr(sys, "executable", str(desktop_tree.interpreter))

    assert desktop_caller_provenance() == frozenset()


def test_private_desktop_runtime_path_is_confined_to_absolute_launcher_root(tmp_path):
    root = tmp_path / "runtime" / "3.1.0" / ("a" * 16)
    env = {"AVIBE_DESKTOP_RUNTIME_ROOT": str(root)}

    assert private_desktop_runtime_root(env) == root
    assert is_private_desktop_runtime_path(root / "tools" / "bin" / "codex", env)
    assert not is_private_desktop_runtime_path(tmp_path / "runtime-other" / "codex", env)
    assert not is_private_desktop_runtime_path("tools/bin/codex", env)
    assert private_desktop_runtime_root({"AVIBE_DESKTOP_RUNTIME_ROOT": "relative/runtime"}) is None


def test_private_desktop_backend_toolchain_paths_are_separate_and_confined(tmp_path):
    runtime_root = tmp_path / "runtime" / "3.1.0" / ("a" * 16)
    node = runtime_root / "tools" / "node"
    npm_cli = runtime_root / "tools" / "npm" / "bin" / "npm-cli.js"
    node.parent.mkdir(parents=True)
    npm_cli.parent.mkdir(parents=True)
    node.write_text("node", encoding="utf-8")
    node.chmod(0o755)
    npm_cli.write_text("npm", encoding="utf-8")
    backends_root = tmp_path / "backends"
    env = {
        "AVIBE_DESKTOP_RUNTIME_ROOT": str(runtime_root),
        "VIBE_SHOW_RUNTIME_NODE_BIN": str(node),
        "AVIBE_DESKTOP_NPM_CLI": str(npm_cli),
        "AVIBE_DESKTOP_BACKENDS_ROOT": str(backends_root),
    }

    assert private_desktop_node_bin(env) == node
    assert private_desktop_npm_cli(env) == npm_cli
    assert private_desktop_backends_root(env) == backends_root
    assert private_desktop_backends_root(
        {**env, "AVIBE_DESKTOP_BACKENDS_ROOT": str(runtime_root / "backends")}
    ) is None
    assert private_desktop_npm_cli(
        {**env, "AVIBE_DESKTOP_NPM_CLI": str(tmp_path / "outside-npm.js")}
    ) is None


@pytest.mark.parametrize(
    "port",
    [
        0,
        -1,
        65536,
        True,
        None,
        5123.0,
        "",
        "0",
        "65536",
        " 5123",
        "+5123",
        "5123.0",
        "１２３４",
    ],
)
def test_desktop_origin_rejects_invalid_ports(port):
    with pytest.raises(ValueError, match="between 1 and 65535"):
        desktop_origin("127.0.0.1", port)


def test_bind_ui_sockets_adds_same_port_loopback_for_specific_bind(monkeypatch):
    calls = []
    sockets = [object(), object()]

    def fake_bind(host, port):
        calls.append((host, port))
        return sockets[len(calls) - 1]

    monkeypatch.setattr("vibe.ui_server._bind_ui_socket", fake_bind)

    assert _bind_ui_sockets("100.97.103.112", 5123) == sockets
    assert calls == [("100.97.103.112", 5123), ("127.0.0.1", 5123)]


@pytest.mark.parametrize(
    ("bind_host", "expected_listener"),
    [
        ("0.0.0.0", "0.0.0.0"),
        ("127.0.0.1", "127.0.0.1"),
        ("::", "::"),
        ("::1", "::1"),
        # The two spellings a person can configure that are not addresses: the
        # listener they produce has to be one a socket can be given.
        ("*", "0.0.0.0"),
        ("[::1]", "::1"),
    ],
)
def test_bind_ui_sockets_does_not_duplicate_wildcard_or_loopback(bind_host, expected_listener, monkeypatch):
    calls = []

    def fake_bind(host, port):
        calls.append((host, port))
        return object()

    monkeypatch.setattr("vibe.ui_server._bind_ui_socket", fake_bind)

    assert len(_bind_ui_sockets(bind_host, 5123)) == 1
    assert calls == [(expected_listener, 5123)]


def test_bind_ui_sockets_binds_the_wildcard_spelling_for_real():
    """A stubbed bind cannot tell an address from a word, which is how this hid.

    ``getaddrinfo`` is what rejects ``*``, so only a real bind shows whether the
    resolved listener host is one the kernel accepts. Port 0 keeps it ephemeral
    and the socket is closed straight away -- it is never listened on.
    """

    sockets = _bind_ui_sockets("*", 0)
    try:
        assert len(sockets) == 1
    finally:
        for sock in sockets:
            sock.close()


def test_bind_ui_sockets_closes_primary_when_loopback_bind_fails(monkeypatch):
    class FakeSocket:
        closed = False

        def close(self):
            self.closed = True

    primary = FakeSocket()

    def fake_bind(host, _port):
        if host == "127.0.0.1":
            raise OSError("loopback unavailable")
        return primary

    monkeypatch.setattr("vibe.ui_server._bind_ui_socket", fake_bind)

    with pytest.raises(OSError, match="loopback unavailable"):
        _bind_ui_sockets("192.168.1.20", 5123)

    assert primary.closed is True


def test_ui_health_urls_require_primary_and_desktop_listener():
    assert runtime._ui_health_urls("100.97.103.112", 5123) == (
        "http://100.97.103.112:5123/health",
        "http://127.0.0.1:5123/ready",
    )
    assert runtime._ui_health_urls("fd7a:115c:a1e0::42", 5123) == (
        "http://[fd7a:115c:a1e0::42]:5123/health",
        "http://[::1]:5123/ready",
    )


def test_ui_health_urls_require_ready_identity_on_default_loopback_bind():
    assert runtime._ui_health_urls("127.0.0.1", 5123) == (
        "http://127.0.0.1:5123/health",
        "http://127.0.0.1:5123/ready",
    )
    assert runtime._ui_health_urls("0.0.0.0", 5123) == (
        "http://127.0.0.1:5123/health",
        "http://127.0.0.1:5123/ready",
    )
    assert runtime._ui_health_urls("*", 5123) == (
        "http://127.0.0.1:5123/health",
        "http://127.0.0.1:5123/ready",
    )


def test_ui_server_readiness_reuses_wildcard_listener(monkeypatch):
    calls = []

    class Response:
        status = 200

        def __init__(self, payload=b""):
            self.payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return self.payload

    def fake_urlopen(url, timeout):
        calls.append((url, timeout))
        if url.endswith("/ready"):
            return Response(json.dumps(READY_EXTERNAL_CONTROLLER_BUNDLED_UI_FIXTURE).encode("utf-8"))
        return Response()

    monkeypatch.setattr(runtime.urllib.request, "urlopen", fake_urlopen)

    assert runtime._ui_server_readiness("*", 5123) is True
    assert calls == [
        ("http://127.0.0.1:5123/health", 0.5),
        ("http://127.0.0.1:5123/ready", 0.5),
    ]


@pytest.mark.parametrize("response_delay", [0.0, 0.7, 2.5])
def test_desktop_startup_readiness_uses_direct_no_redirect_http(monkeypatch, response_delay):
    """Healthy Controller responses may use the former Rust probe's budget."""
    import time

    requests = []
    proxy_requests = []

    class RuntimeHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            time.sleep(response_delay)
            if self.path == "/health":
                body = b""
            elif self.path == "/ready":
                body = b'{"schema_version":1,"product":"avibe","ready":true}'
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *_args):
            return

    class ProxyTrapHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            proxy_requests.append(self.path)
            self.send_response(502)
            self.end_headers()

        def log_message(self, *_args):
            return

    runtime_server = ThreadingHTTPServer(("127.0.0.1", 0), RuntimeHandler)
    proxy_server = ThreadingHTTPServer(("127.0.0.1", 0), ProxyTrapHandler)
    runtime_thread = threading.Thread(target=runtime_server.serve_forever, daemon=True)
    proxy_thread = threading.Thread(target=proxy_server.serve_forever, daemon=True)
    runtime_thread.start()
    proxy_thread.start()
    try:
        runtime_port = runtime_server.server_address[1]
        proxy_port = proxy_server.server_address[1]
        monkeypatch.setenv("NO_PROXY", "")
        monkeypatch.setenv("no_proxy", "")
        monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{proxy_port}")
        monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{proxy_port}")
        monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{proxy_port}")
        monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda **kwargs: None)
        monkeypatch.setattr(runtime, "service_instance_started", lambda _pid: True)
        monkeypatch.setattr(runtime, "pid_alive", lambda _pid: True)

        assert runtime.wait_for_desktop_startup_ready(
            1234,
            "127.0.0.1",
            runtime_port,
            timeout=4.0,
        ) == 1234
    finally:
        runtime_server.shutdown()
        proxy_server.shutdown()
        runtime_server.server_close()
        proxy_server.server_close()
        runtime_thread.join(timeout=2)
        proxy_thread.join(timeout=2)

    assert requests == ["/ready"]
    assert proxy_requests == []


def test_desktop_startup_readiness_rejects_redirects(monkeypatch):
    requests = []

    class RedirectHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/ready")
            self.end_headers()

        def log_message(self, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda **kwargs: None)
        monkeypatch.setattr(runtime, "service_instance_started", lambda _pid: True)
        monkeypatch.setattr(runtime, "pid_alive", lambda _pid: True)
        assert (
            runtime.wait_for_desktop_startup_ready(
                1234,
                "127.0.0.1",
                server.server_address[1],
                timeout=0.1,
            )
            is None
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert requests == ["/ready"]


@pytest.mark.parametrize("error_type", ["ConnectError", "ReadTimeout"])
def test_desktop_readiness_retries_transport_errors_within_one_budget(monkeypatch, error_type):
    import httpx
    import time

    observations = []

    def fail_request(request):
        observations.append(request.url.path)
        raise getattr(httpx, error_type)("test transport failure", request=request)

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(fail_request), **kwargs),
    )
    monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda **_kwargs: 1234)
    monkeypatch.setattr(runtime, "pid_alive", lambda _pid: True)
    started = time.monotonic()
    assert runtime.wait_for_desktop_startup_ready(
        1234, "127.0.0.1", 5123, timeout=0.2,
    ) is None
    assert time.monotonic() - started < 0.5
    assert len(observations) >= 2
    assert set(observations) == {"/ready"}


@pytest.mark.parametrize("migrating_for", [0.0, 0.6])
def test_desktop_readiness_waits_out_a_database_update(monkeypatch, migrating_for):
    """Giving up mid-update would roll the start back and kill the update.

    The budget is 0.2 s. A service that spends 0.6 s updating its database and
    then answers ready is waited for; with no update, the budget alone decides.
    """
    import time

    started = time.monotonic()

    def updating() -> bool:
        return time.monotonic() - started < migrating_for

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            ready = bool(migrating_for) and not updating()
            body = json.dumps({"schema_version": 1, "product": "avibe", "ready": ready}
                              | ({} if ready else {"code": "service_starting"})).encode()
            self.send_response(200 if ready else 503)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # The service holds the lock through its update, then becomes the owner.
        monkeypatch.setattr(
            runtime, "resolve_service_owner_pid",
            lambda *, include_starting=True: 1234 if include_starting or not updating() else None,
        )
        monkeypatch.setattr(runtime, "service_instance_migrating", lambda pid: pid == 1234 and updating())
        monkeypatch.setattr(runtime, "service_instance_started", lambda pid: not updating())
        monkeypatch.setattr(runtime, "pid_alive", lambda _pid: True)

        result = runtime.wait_for_desktop_startup_ready(1234, "127.0.0.1", server.server_address[1], timeout=0.2)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert result == (1234 if migrating_for else None)
    if migrating_for:
        assert time.monotonic() - started >= migrating_for


@pytest.mark.parametrize("answers_ready", [True, False])
@pytest.mark.parametrize(
    ("initially_migrating", "setup_seconds", "budget_left"),
    [(True, 60, True), (False, 60, False), (True, runtime.SERVICE_MIGRATION_TIMEOUT_SECONDS + 1, False)],
)
def test_desktop_readiness_accounts_for_client_setup(
    monkeypatch, initially_migrating, setup_seconds, budget_left, answers_ready
):
    """The update can finish while the HTTP client is opening, before its first poll.

    Where opening it took the whole budget, one question is still asked: a
    service that answers is not ended, one that is not ready gets no more time.
    """
    import httpx
    import time

    offset = [0]
    requests = []

    def ready(request):
        requests.append(request.url.path)
        if answers_ready:
            return httpx.Response(200, stream=httpx.ByteStream(b'{"schema_version":1,"product":"avibe","ready":true}'))
        offset[0] += 4  # so that a budget of 10 s ends by itself
        return httpx.Response(503, stream=httpx.ByteStream(b'{"schema_version":1,"product":"avibe","ready":false}'))

    class Client(httpx.AsyncClient):
        async def __aenter__(self):
            offset[0] = setup_seconds
            return await super().__aenter__()

    # Advance only the startup wait's clock, not asyncio's request deadline.
    monkeypatch.setattr(runtime, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + offset[0]))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: Client(transport=httpx.MockTransport(ready), **kw))
    monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda **kw: 1234)
    monkeypatch.setattr(runtime, "service_instance_migrating", lambda pid: initially_migrating and offset[0] == 0)
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: True)
    result = runtime.wait_for_desktop_startup_ready(1234, "127.0.0.1", 5123, timeout=10)
    assert result == (1234 if answers_ready else None)
    if answers_ready or not budget_left:
        assert requests == ["/ready"]
    else:
        assert len(requests) == 3


def test_desktop_readiness_asks_once_more_when_time_was_lost_after_a_question(monkeypatch):
    """The disk stalled, or the computer slept, between two questions: the answer from before says nothing."""
    import httpx
    import time

    offset = [0.0]
    asked = []

    def reply(request):
        asked.append(request.url.path)
        ready = b"true" if len(asked) > 1 else b"false"
        return httpx.Response(200, stream=httpx.ByteStream(b'{"schema_version":1,"product":"avibe","ready":' + ready + b"}"))

    def look_up(**_kwargs):
        if len(asked) == 1:
            offset[0] = 300.0  # far beyond the budget, in the middle of a look-up
        return 1234

    client = httpx.AsyncClient
    monkeypatch.setattr(runtime, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + offset[0]))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(reply), **kw))
    monkeypatch.setattr(runtime, "resolve_service_owner_pid", look_up)
    monkeypatch.setattr(runtime, "service_instance_migrating", lambda pid: False)
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: True)
    assert runtime.wait_for_desktop_startup_ready(1234, "127.0.0.1", 5123, timeout=10) == 1234
    assert asked == ["/ready", "/ready"]


@pytest.mark.parametrize(
    ("import_seconds", "budget_seconds", "most_probes"),
    [(1.2, 1.0, 1), (0.6, 1.0, 2)],
)
def test_desktop_readiness_charges_import_time_against_budget(
    monkeypatch, import_seconds, budget_seconds, most_probes
):
    """Lazy imports inside wait_for_desktop_startup_ready must not extend timeout."""
    import builtins
    import httpx
    import time

    offset = 0.0
    observations = []
    real_import = builtins.__import__

    def slow_import(name, *args, **kwargs):
        nonlocal offset
        if name == "httpx":
            offset += import_seconds
        return real_import(name, *args, **kwargs)

    def not_ready(request):
        nonlocal offset
        observations.append((request.url.path, offset))
        offset += 0.25
        return httpx.Response(503, stream=httpx.ByteStream(b'{"schema_version":1,"product":"avibe","ready":false}'))

    real_client = httpx.AsyncClient
    monkeypatch.setattr(builtins, "__import__", slow_import)
    monkeypatch.setattr(runtime, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + offset))
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(not_ready), **kw),
    )
    monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda **kw: None)
    monkeypatch.setattr(runtime, "pid_alive", lambda _pid: True)

    result = runtime.wait_for_desktop_startup_ready(1234, "127.0.0.1", 5123, timeout=budget_seconds)
    assert result is None
    # 0.6 s spent importing leaves only 0.4 s of the 1.0 s budget (2 probes at +0.25 s each),
    # not a fresh 1.0 s (which would allow 4+ probes). Nothing left still allows one.
    assert 1 <= len(observations) <= most_probes


@pytest.mark.parametrize(
    "response_kind", ["drip", "oversized", "oversized-stream", "starting", "utf16", "compressed", "malformed"],
)
def test_desktop_ready_request_body_has_one_deadline_and_size_bound(monkeypatch, response_kind):
    """A peer sending bytes must not restart the whole observation budget."""
    import time

    completed = threading.Event()
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(time.monotonic())
            body = (
                b'{"schema_version":1,"product":"avibe","ready":true}' + b" " * 1100
                if response_kind in {"oversized", "oversized-stream"}
                else b'{"schema_version":1,"product":"avibe","ready":true}'
            )
            if response_kind == "starting":
                time.sleep(0.02)
                body = b'{"schema_version":1,"product":"avibe","ready":false,"code":"controller_unavailable"}'
            elif response_kind == "utf16":
                body = body.decode().encode("utf-16")
            elif response_kind == "malformed":
                body = b'{"ready":true}'
            elif response_kind == "compressed":
                import gzip

                body = gzip.compress(body)
            self.send_response(503 if response_kind == "starting" else 200)
            if response_kind == "compressed":
                self.send_header("Content-Encoding", "gzip")
            if response_kind != "oversized-stream":
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                if response_kind != "drip":
                    self.wfile.write(body)
                else:
                    for byte in body:
                        self.wfile.write(bytes([byte]))
                        self.wfile.flush()
                        time.sleep(0.02)
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                completed.set()

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda **kwargs: 1234)
        monkeypatch.setattr(runtime, "pid_alive", lambda _pid: True)
        # A retry cycle takes ~130 ms, plus cold client setup on loaded runners.
        timeout = 1.0 if response_kind == "starting" else 0.2
        wall_bound = 1.5 if response_kind == "starting" else 0.5
        started = time.monotonic()
        assert runtime.wait_for_desktop_startup_ready(
            1234, "127.0.0.1", server.server_address[1], timeout=timeout,
        ) is None
        assert time.monotonic() - started < wall_bound
        if response_kind == "starting":
            assert 2 <= len(requests) <= 12, "retries consume the original total deadline and stop"
        assert completed.wait(2)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_ui_server_health_fails_when_old_specific_bind_lacks_desktop_listener(monkeypatch):
    calls = []

    class Response:
        def __init__(self, payload=b""):
            self.status = 200
            self._payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return self._payload

    def fake_urlopen(url, timeout):
        calls.append((url, timeout))
        if url == "http://127.0.0.1:5123/ready":
            raise OSError("connection refused")
        return Response()

    monkeypatch.setattr(runtime.urllib.request, "urlopen", fake_urlopen)

    assert runtime.ui_server_healthy("100.97.103.112", 5123) is False
    assert calls == [
        ("http://100.97.103.112:5123/health", 0.5),
        ("http://127.0.0.1:5123/ready", 0.5),
    ]


def test_ui_server_health_requires_versioned_ready_identity_for_companion_listener(monkeypatch):
    class Response:
        def __init__(self, payload):
            self.status = 200
            self._payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return self._payload

    def fake_urlopen(url, timeout):
        del timeout
        if url.endswith("/ready"):
            return Response(b'{\"ready\":true}')
        return Response(b"")

    monkeypatch.setattr(runtime.urllib.request, "urlopen", fake_urlopen)

    assert runtime.ui_server_healthy("100.97.103.112", 5123) is False


def test_ui_server_health_accepts_the_external_controller_bundled_ui_shape(monkeypatch):
    class Response:
        status = 200

        def __init__(self, payload=b""):
            self._payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return self._payload

    def fake_urlopen(url, timeout):
        del timeout
        if url.endswith("/ready"):
            return Response(json.dumps(READY_EXTERNAL_CONTROLLER_BUNDLED_UI_FIXTURE).encode("utf-8"))
        return Response()

    monkeypatch.setattr(runtime.urllib.request, "urlopen", fake_urlopen)

    assert runtime.ui_server_healthy("100.97.103.112", 5123) is True


@pytest.mark.parametrize(
    ("status", "payload"),
    [
        (
            200,
            {
                "schema_version": 1,
                "product": "avibe",
                "ready": 1,
            },
        ),
        (
            503,
            {
                "schema_version": True,
                "product": "avibe",
                "ready": False,
                "code": "service_starting",
            },
        ),
        (
            503,
            {
                "schema_version": 1,
                "product": "avibe",
                "ready": 0,
                "code": "service_starting",
            },
        ),
    ],
)
def test_ready_identity_rejects_bool_integer_equivalence(status, payload):
    class Response:
        def __init__(self):
            self.status = status

        def read(self):
            return json.dumps(payload).encode("utf-8")

    assert runtime._ui_ready_identity_state(Response()) is None


def test_ready_identity_accepts_valid_desktop_runtime_id():
    class Response:
        status = 200

        def read(self):
            return json.dumps(
                {
                    "schema_version": 1,
                    "product": "avibe",
                    "ready": True,
                    "desktop_runtime_id": "a" * 64,
                }
            ).encode("utf-8")

    assert runtime._ui_ready_identity_state(Response()) is True


def test_ready_identity_accepts_valid_external_controller_ui_runtime_id():
    class Response:
        status = 200

        def read(self):
            return json.dumps(
                {
                    "schema_version": 1,
                    "product": "avibe",
                    "ready": True,
                    "desktop_ui_runtime_id": "b" * 64,
                }
            ).encode("utf-8")

    assert runtime._ui_ready_identity_state(Response()) is True


@pytest.mark.parametrize(
    "payload",
    [
        {
            "schema_version": 1,
            "product": "avibe",
            "ready": True,
            "desktop_ui_runtime_id": "short",
        },
        {
            "schema_version": 1,
            "product": "avibe",
            "ready": True,
            "desktop_runtime_id": "a" * 64,
            "desktop_ui_runtime_id": "b" * 64,
        },
        {
            "schema_version": 1,
            "product": "avibe",
            "ready": True,
            "desktop_ui_runtime_id": None,
        },
        {
            "schema_version": 1,
            "product": "avibe",
            "ready": True,
            "desktop_ui_runtime_id": "A" * 64,
        },
        {
            "schema_version": 1,
            "product": "avibe",
            "ready": True,
            "desktop_ui_runtime_id": "b" * 64,
            "unexpected": True,
        },
    ],
)
def test_ready_identity_rejects_invalid_or_ambiguous_runtime_ids(payload):
    class Response:
        status = 200

        def read(self):
            return json.dumps(payload).encode("utf-8")

    assert runtime._ui_ready_identity_state(Response()) is None


def test_ui_server_compatibility_accepts_versioned_not_ready_identity(monkeypatch):
    payload = json.dumps(
        {
            "schema_version": 1,
            "product": "avibe",
            "ready": False,
            "code": "controller_unavailable",
        }
    ).encode("utf-8")

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

    def fake_urlopen(url, timeout):
        del timeout
        if url.endswith("/ready"):
            raise urllib.error.HTTPError(
                url,
                503,
                "Service Unavailable",
                {},
                io.BytesIO(payload),
            )
        return Response()

    monkeypatch.setattr(runtime.urllib.request, "urlopen", fake_urlopen)

    assert runtime.ui_server_healthy("100.97.103.112", 5123) is False
    assert runtime.ui_server_compatible("100.97.103.112", 5123) is True


@pytest.mark.parametrize(
    "payload",
    [
        {"ready": False, "code": "controller_unavailable"},
        {
            "schema_version": 1,
            "product": "other",
            "ready": False,
            "code": "controller_unavailable",
        },
        {
            "schema_version": 1,
            "product": "avibe",
            "ready": False,
        },
    ],
)
def test_ui_server_compatibility_rejects_invalid_not_ready_identity(monkeypatch, payload):
    encoded_payload = json.dumps(payload).encode("utf-8")

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

    def fake_urlopen(url, timeout):
        del timeout
        if url.endswith("/ready"):
            raise urllib.error.HTTPError(
                url,
                503,
                "Service Unavailable",
                {},
                io.BytesIO(encoded_payload),
            )
        return Response()

    monkeypatch.setattr(runtime.urllib.request, "urlopen", fake_urlopen)

    assert runtime.ui_server_compatible("100.97.103.112", 5123) is False


def test_ui_server_compatibility_rejects_a_valid_runtime_identity_invalid_response(monkeypatch):
    payload = json.dumps(
        {
            "schema_version": 1,
            "product": "avibe",
            "ready": False,
            "code": "runtime_identity_invalid",
        }
    ).encode("utf-8")

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

    def fake_urlopen(url, timeout):
        del timeout
        if url.endswith("/ready"):
            raise urllib.error.HTTPError(
                url,
                503,
                "Service Unavailable",
                {},
                io.BytesIO(payload),
            )
        return Response()

    monkeypatch.setattr(runtime.urllib.request, "urlopen", fake_urlopen)

    assert runtime.ui_server_compatible("100.97.103.112", 5123) is False


def test_start_ui_replaces_a_ui_with_an_invalid_runtime_identity(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path / ".avibe")
    runtime.ensure_dirs()
    paths.get_runtime_ui_pid_path().write_text("12345", encoding="utf-8")
    payload = json.dumps(
        {
            "schema_version": 1,
            "product": "avibe",
            "ready": False,
            "code": "runtime_identity_invalid",
        }
    ).encode("utf-8")
    stopped = []
    spawned = []

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

    def fake_urlopen(url, timeout):
        del timeout
        if url.endswith("/ready"):
            raise urllib.error.HTTPError(
                url,
                503,
                "Service Unavailable",
                {},
                io.BytesIO(payload),
            )
        return Response()

    def fake_spawn(_args, pid_path, _stdout_name, _stderr_name, env=None):
        del env
        spawned.append(True)
        pid_path.write_text("67890", encoding="utf-8")
        return 67890

    monkeypatch.setattr(runtime.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == 12345)
    monkeypatch.setattr(
        runtime,
        "get_process_command",
        lambda pid: "from vibe.ui_server import run_ui_server; run_ui_server('100.97.103.112', 5123)"
        if pid == 12345
        else None,
    )
    monkeypatch.setattr(runtime, "_stop_runtime_pid", lambda pid, *_: stopped.append(pid) or True)
    monkeypatch.setattr(runtime, "spawn_background", fake_spawn)
    monkeypatch.setattr(runtime, "wait_for_ui_server", lambda _host, _port: True)
    monkeypatch.setattr(runtime, "_wait_for_ui_and_service", lambda *_a: True)

    assert runtime.start_ui("100.97.103.112", 5123) == 67890
    assert stopped == [12345]
    assert spawned == [True]


def test_start_ui_restarts_old_specific_bind_without_desktop_listener(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path / ".avibe")
    runtime.ensure_dirs()
    paths.get_runtime_ui_pid_path().write_text("12345", encoding="utf-8")
    stopped = []

    class Response:
        def __init__(self, payload=b""):
            self.status = 200
            self._payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return self._payload

    def fake_urlopen(url, timeout):
        del timeout
        if url == "http://127.0.0.1:5123/ready":
            raise OSError("old UI has no loopback listener")
        return Response()

    def fake_spawn(_args, pid_path, _stdout_name, _stderr_name, env=None):
        del env
        pid_path.write_text("67890", encoding="utf-8")
        return 67890

    monkeypatch.setattr(runtime.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == 12345)
    monkeypatch.setattr(
        runtime,
        "get_process_command",
        lambda pid: "from vibe.ui_server import run_ui_server; run_ui_server('100.97.103.112', 5123)"
        if pid == 12345
        else None,
    )
    monkeypatch.setattr(runtime, "_stop_runtime_pid", lambda pid, *_: stopped.append(pid) or True)
    monkeypatch.setattr(runtime, "spawn_background", fake_spawn)
    monkeypatch.setattr(runtime, "wait_for_ui_server", lambda _host, _port: True)
    monkeypatch.setattr(runtime, "_wait_for_ui_and_service", lambda *_a: True)

    assert runtime.start_ui("100.97.103.112", 5123) == 67890
    assert stopped == [12345]


def test_start_ui_adopts_versioned_not_ready_ui(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path / ".avibe")
    runtime.ensure_dirs()
    paths.get_runtime_ui_pid_path().write_text("12345", encoding="utf-8")
    payload = json.dumps(
        {
            "schema_version": 1,
            "product": "avibe",
            "ready": False,
            "code": "service_starting",
        }
    ).encode("utf-8")

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

    probe_timeouts = []

    def fake_urlopen(url, timeout):
        probe_timeouts.append(timeout)
        if url.endswith("/ready"):
            raise urllib.error.HTTPError(
                url,
                503,
                "Service Unavailable",
                {},
                io.BytesIO(payload),
            )
        return Response()

    monkeypatch.setattr(runtime.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == 12345)
    monkeypatch.setattr(
        runtime,
        "get_process_command",
        lambda pid: "from vibe.ui_server import run_ui_server; run_ui_server('100.97.103.112', 5123)"
        if pid == 12345
        else None,
    )
    monkeypatch.setattr(runtime, "stop_pid", lambda _pid: pytest.fail("compatible UI must not be stopped"))
    monkeypatch.setattr(
        runtime,
        "spawn_background",
        lambda *_args, **_kwargs: pytest.fail("compatible UI must not be replaced"),
    )

    assert runtime.start_ui("100.97.103.112", 5123) == 12345
    assert probe_timeouts == [runtime.UI_ADOPTION_PROBE_TIMEOUT_SECONDS] * 2


def test_start_ui_normalizes_numeric_string_port_before_spawning(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path / ".avibe")
    runtime.ensure_dirs()
    spawned = []

    def fake_spawn(args, pid_path, stdout_name, stderr_name, env=None):
        spawned.append((args, pid_path, stdout_name, stderr_name, env))
        return 67890

    monkeypatch.setattr(runtime, "spawn_background", fake_spawn)

    assert runtime.start_ui("127.0.0.1", "05123", wait_for_ready=False) == 67890
    executable, flag, code, *arguments = spawned[0][0]
    assert (executable, flag) == (runtime.sys.executable, "-c")
    # The host and the normalized port travel as their own arguments. The code
    # that reads them is fixed: nothing of the address is ever part of it.
    assert arguments == ["127.0.0.1", "5123"]
    assert code == "from vibe.ui_server import run_ui_server; import sys; run_ui_server(sys.argv[1], int(sys.argv[2]))"
    assert "127.0.0.1" not in code and "5123" not in code


@pytest.mark.parametrize("host", ["127.0.0.1", "0.0.0.0"])
def test_start_ui_restarts_old_default_or_wildcard_ui_without_ready_identity(tmp_path, monkeypatch, host):
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path / ".avibe")
    runtime.ensure_dirs()
    paths.get_runtime_ui_pid_path().write_text("12345", encoding="utf-8")
    stopped = []

    class Response:
        def __init__(self, payload=b""):
            self.status = 200
            self._payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return self._payload

    def fake_urlopen(url, timeout):
        del timeout
        if url.endswith("/ready"):
            raise OSError("old UI lacks ready contract")
        return Response()

    def fake_spawn(_args, pid_path, _stdout_name, _stderr_name, env=None):
        del env
        pid_path.write_text("67890", encoding="utf-8")
        return 67890

    monkeypatch.setattr(runtime.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == 12345)
    monkeypatch.setattr(
        runtime,
        "get_process_command",
        lambda pid: f"from vibe.ui_server import run_ui_server; run_ui_server('{host}', 5123)"
        if pid == 12345
        else None,
    )
    monkeypatch.setattr(runtime, "_stop_runtime_pid", lambda pid, *_: stopped.append(pid) or True)
    monkeypatch.setattr(runtime, "spawn_background", fake_spawn)
    monkeypatch.setattr(runtime, "wait_for_ui_server", lambda _host, _port: True)
    monkeypatch.setattr(runtime, "_wait_for_ui_and_service", lambda *_a: True)

    assert runtime.start_ui(host, 5123) == 67890
    assert stopped == [12345]


def test_start_ui_refuses_to_replace_a_stale_ui_that_will_not_stop(tmp_path, monkeypatch):
    # The stale process still owns the configured listener when the stop fails, so a
    # replacement could only die on bind. Starting one anyway would also repoint the
    # pid record at that dead replacement and leave nothing naming the process that
    # actually has to be stopped.
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path / ".avibe")
    runtime.ensure_dirs()
    pid_path = paths.get_runtime_ui_pid_path()
    pid_path.write_text("12345", encoding="utf-8")

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return b""

    def fake_urlopen(url, timeout):
        del timeout
        if url.endswith("/ready"):
            raise OSError("old UI lacks ready contract")
        return Response()

    stop_attempts = []

    monkeypatch.setattr(runtime.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == 12345)
    monkeypatch.setattr(
        runtime,
        "get_process_command",
        lambda pid: "from vibe.ui_server import run_ui_server; run_ui_server('127.0.0.1', 5123)"
        if pid == 12345
        else None,
    )
    monkeypatch.setattr(runtime, "_stop_runtime_pid", lambda pid, *_: stop_attempts.append(pid) or False)
    monkeypatch.setattr(
        runtime,
        "spawn_background",
        lambda *_args, **_kwargs: pytest.fail("a UI that would not stop must not be replaced"),
    )

    assert runtime.start_ui("127.0.0.1", 5123) is None
    assert stop_attempts == [12345]
    assert pid_path.read_text(encoding="utf-8") == "12345"


def test_desktop_endpoint_cli_emits_only_schema_v1_json(monkeypatch, capsys):
    config = SimpleNamespace(ui=SimpleNamespace(setup_port=6123))
    monkeypatch.setattr(cli, "_guard_cli_default_state_migration", lambda: None)
    monkeypatch.setattr(cli, "_ensure_config", lambda: config)
    monkeypatch.setattr(vibe.runtime, "effective_ui_bind_host", lambda _config: "100.97.103.112")
    monkeypatch.setattr(cli, "_open_browser", lambda _url: pytest.fail("desktop endpoint must not open a browser"))

    assert cli.cmd_desktop_endpoint() == 0

    captured = capsys.readouterr()
    assert captured.out == '{"schema_version":1,"origin":"http://127.0.0.1:6123"}\n'
    assert captured.err == ""


def test_desktop_endpoint_cli_parser_requires_explicit_json():
    args = cli.build_parser().parse_args(["desktop", "endpoint", "--json"])
    assert args.command == "desktop"
    assert args.desktop_command == "endpoint"
    assert args.json is True

    with pytest.raises(SystemExit) as exc:
        cli.build_parser().parse_args(["desktop", "endpoint"])
    assert exc.value.code == 2


# What the desktop shell parses (`desktop/runtime-host/src/launcher.rs` reads the same file).
REPLACE_RUNTIME_ENDPOINT = (Path(__file__).parent / "fixtures" / "desktop_endpoint_replace_runtime.json").read_text(
    encoding="utf-8"
)
# The descriptor every shell accepts; a shell that predates `replace_runtime` refuses any other field.
FROZEN_ENDPOINT = '{"schema_version":1,"origin":"http://127.0.0.1:5123"}\n'
OWN_RUNTIME = "b" * 64
OTHER_DESKTOP_RUNTIME = "a" * 64
SERVICE_PID = 4242
OUTLIVED = "outlived its login session"
OTHER_SESSION = "runs in another login session"


def _launchctl_print(target: str, asid: int) -> str:
    aqua = "    session = Aqua\n" if target.startswith("gui/") else ""
    return f"{target} = {{\n{aqua}    security context = {{\n        uid = 501\n        asid = {asid}\n    }}\n}}\n"


def _session_case(
    case_id: str,
    *,
    reported: str | None,
    service_asid: int | None,
    desktop_asid: int | None,
    why: str | None,
    controller: str | None = OWN_RUNTIME,
    caller: str | None = OWN_RUNTIME,
    platform: str = "darwin",
    answers: bool = True,
    stopped: str | None = None,
    compared: bool = True,
):
    """One running Avibe as a desktop start finds it.

    ``why`` is the reason this caller's own Runtime is replaced, or None when
    it is kept. ``stopped`` is the Runtime a hand-over stops; ``compared`` says
    whether the audit sessions are read at all.
    """

    identity = None
    if answers:
        identity = {"ok": True}
        if controller is not None:
            identity["desktop_runtime_id"] = controller
        if reported is not None:
            identity["macos_login_session_state"] = reported
    return pytest.param(
        SimpleNamespace(
            identity=identity,
            service_asid=service_asid,
            desktop_asid=desktop_asid,
            why=why,
            caller=caller,
            platform=platform,
            stopped=OWN_RUNTIME if why is not None else stopped,
            compared=compared,
        ),
        id=case_id,
    )


SESSION_CASES = [
    _session_case(
        "own-outlived-its-login",
        reported="stale_login_session",
        service_asid=100,
        desktop_asid=100,
        why=OUTLIVED,
        compared=False,
    ),
    _session_case(
        "own-in-another-session",
        reported="outside_gui_session",
        service_asid=77,
        desktop_asid=100,
        why=OTHER_SESSION,
    ),
    # The Controller's report is up to a minute old: right after a login it
    # still describes the logged-out interval.
    _session_case(
        "own-report-out-of-date",
        reported="no_gui_session",
        service_asid=77,
        desktop_asid=100,
        why=OTHER_SESSION,
    ),
    _session_case("own-in-this-session", reported="healthy", service_asid=100, desktop_asid=100, why=None),
    # A Runtime that reports no session state, and whose audit session cannot
    # be read, is kept.
    _session_case("own-silent-session-unknown", reported=None, service_asid=None, desktop_asid=100, why=None),
    # A report other than an ended login replaces nothing: the comparison decides.
    _session_case(
        "own-desktop-session-unknown",
        reported="outside_gui_session",
        service_asid=77,
        desktop_asid=None,
        why=None,
    ),
    # A CLI install's Avibe is never a desktop app's to stop; its banner speaks.
    _session_case(
        "user-managed-outlived-its-login",
        reported="stale_login_session",
        service_asid=77,
        desktop_asid=100,
        why=None,
        controller=None,
        compared=False,
    ),
    # Another desktop Runtime is handed over by its identity, as before, and
    # needs no cue.
    _session_case(
        "another-desktop-runtime",
        reported="stale_login_session",
        service_asid=77,
        desktop_asid=100,
        why=None,
        controller=OTHER_DESKTOP_RUNTIME,
        stopped=OTHER_DESKTOP_RUNTIME,
        compared=False,
    ),
    _session_case(
        "controller-silent",
        reported=None,
        service_asid=77,
        desktop_asid=100,
        why=None,
        answers=False,
        compared=False,
    ),
    # A caller that is not a desktop host, as the installed CLI an older or a
    # development shell runs, gets the frozen descriptor.
    _session_case(
        "caller-without-a-runtime-id",
        reported="stale_login_session",
        service_asid=77,
        desktop_asid=100,
        why=None,
        caller=None,
        compared=False,
    ),
    _session_case(
        "not-macos",
        reported="stale_login_session",
        service_asid=77,
        desktop_asid=100,
        why=None,
        platform="linux",
        compared=False,
    ),
]


@pytest.fixture
def desktop_start(monkeypatch, request):
    """A desktop start facing the running Avibe of one session case, with every probe faked."""

    case = request.param
    gui = f"gui/{os.getuid()}"
    service = f"pid/{SERVICE_PID}"
    answers = {}
    if case.service_asid is not None:
        answers[("print", service)] = CommandResult(0, _launchctl_print(service, case.service_asid))
    if case.desktop_asid is not None:
        answers[("print", gui)] = CommandResult(0, _launchctl_print(gui, case.desktop_asid))
    asked: list[list[str]] = []

    def launchctl(command, timeout):
        assert command[0] == "/bin/launchctl"
        asked.append(list(command[1:]))
        return answers.get(tuple(command[1:]), CommandResult(113, "Could not find service"))

    stopped: list[str] = []
    health_asked: list[bool] = []
    monkeypatch.setattr(sys, "platform", case.platform)
    if case.caller is None:
        monkeypatch.delenv("AVIBE_DESKTOP_RUNTIME_ID", raising=False)
    else:
        monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ID", case.caller)
    monkeypatch.setattr(login_autostart, "run_bounded_command", launchctl)
    monkeypatch.setattr(internal_client, "health_identity_sync", lambda: health_asked.append(True) or case.identity)
    monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda *, include_starting=True: SERVICE_PID)
    monkeypatch.setattr(
        runtime,
        "stop_desktop_runtime",
        lambda runtime_id: stopped.append(runtime_id) or runtime.DesktopRuntimeStopResult(),
    )
    monkeypatch.setattr(cli, "_guard_cli_default_state_migration", lambda: None)
    monkeypatch.setattr(cli, "_ensure_config", lambda: SimpleNamespace(ui=SimpleNamespace(setup_port=5123)))
    monkeypatch.setattr(runtime, "effective_ui_bind_host", lambda _config: "127.0.0.1")
    return SimpleNamespace(
        case=case,
        asked=asked,
        stopped=stopped,
        health_asked=health_asked,
        compared=[["print", service], ["print", gui]] if case.compared else [],
    )


@pytest.mark.skipif(os.name == "nt", reason="launchd is faked on any POSIX host; there is no uid on Windows")
@pytest.mark.parametrize("desktop_start", SESSION_CASES, indirect=True)
def test_the_endpoint_asks_the_shell_to_replace_only_its_own_runtime_left_in_another_login_session(
    desktop_start, capsys
):
    case = desktop_start.case

    assert cli.cmd_desktop_endpoint() == 0

    captured = capsys.readouterr()
    # The shell adopts a ready Runtime without starting anything, so this is its only cue.
    assert captured.out == (REPLACE_RUNTIME_ENDPOINT if case.why is not None else FROZEN_ENDPOINT)
    # The reason lands in the shell's bootstrap log, which keeps this command's stderr.
    assert (case.why in captured.err) if case.why is not None else captured.err == ""
    assert desktop_start.asked == desktop_start.compared
    # Discovery costs every other caller nothing new: no health round trip, no launchctl.
    assert bool(desktop_start.health_asked) is (case.caller is not None and case.platform == "darwin")
    assert desktop_start.stopped == [], "discovery never stops anything"


@pytest.mark.skipif(os.name == "nt", reason="launchd is faked on any POSIX host; there is no uid on Windows")
@pytest.mark.parametrize("desktop_start", SESSION_CASES, indirect=True)
def test_a_handover_replaces_the_desktop_hosts_own_runtime_left_in_another_login_session(desktop_start):
    case = desktop_start.case

    assert cli._handover_superseded_desktop_runtime(allowed=True) == 0

    # Scoped to the id health named: this caller's own, or the predecessor's.
    assert desktop_start.stopped == ([case.stopped] if case.stopped is not None else [])
    assert desktop_start.asked == desktop_start.compared


@pytest.mark.skipif(os.name == "nt", reason="launchd is faked on any POSIX host; there is no uid on Windows")
@pytest.mark.parametrize("desktop_start", SESSION_CASES[:1], indirect=True)
def test_a_start_not_asked_to_hand_over_keeps_its_own_runtime_whatever_its_session(desktop_start):
    # A recovery launch, an Agent's `vibe start` and a restart job all start
    # without `--hand-over`: only the desktop host's launch or retry replaces.
    assert cli._handover_superseded_desktop_runtime(allowed=False) == 0

    assert desktop_start.stopped == []
    assert desktop_start.asked == []


def _ready_response(
    monkeypatch,
    owners,
    *,
    controller_ready,
    controller_runtime_id=None,
    ui_runtime_id=None,
    migrating=False,
):
    if ui_runtime_id is None:
        monkeypatch.delenv("AVIBE_DESKTOP_RUNTIME_ID", raising=False)
    else:
        monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ID", ui_runtime_id)
    owner_iter = iter(owners)

    def resolve_owner(*, include_starting):
        return next(owner_iter)

    async def health_identity():
        if not controller_ready:
            return None
        identity = {"ok": True, "service": "vibe-remote-internal", "version": 1}
        if controller_runtime_id is not None:
            identity["desktop_runtime_id"] = controller_runtime_id
        return identity

    monkeypatch.setattr(runtime, "resolve_service_owner_pid", resolve_owner)
    monkeypatch.setattr(runtime, "service_instance_migrating", lambda pid: migrating and pid == 1234)
    monkeypatch.setattr("vibe.internal_client.health_identity", health_identity)
    return app.test_client().get("/ready", base_url="http://127.0.0.1:5123")


def test_ready_reports_service_starting(monkeypatch):
    response = _ready_response(monkeypatch, [None, 1234], controller_ready=False)
    assert response.status_code == 503
    assert response.get_json() == {
        "schema_version": 1,
        "product": "avibe",
        "ready": False,
        "code": "service_starting",
    }


def test_ready_reports_service_unavailable(monkeypatch):
    response = _ready_response(monkeypatch, [None, None], controller_ready=False)
    assert response.status_code == 503
    assert response.get_json() == {
        "schema_version": 1,
        "product": "avibe",
        "ready": False,
        "code": "service_unavailable",
    }


def test_ready_reports_controller_unavailable(monkeypatch):
    response = _ready_response(monkeypatch, [1234, 1234], controller_ready=False)
    assert response.status_code == 503
    assert response.get_json() == {
        "schema_version": 1,
        "product": "avibe",
        "ready": False,
        "code": "controller_unavailable",
    }


def test_ready_reports_a_live_owner_updating_its_database(monkeypatch):
    # The desktop shell keeps waiting on exactly this answer instead of
    # timing out a start whose service is still migrating.
    response = _ready_response(monkeypatch, [1234], controller_ready=True, migrating=True)
    assert response.status_code == 503
    assert response.get_json() == {
        "schema_version": 1,
        "product": "avibe",
        "ready": False,
        "code": "database_migrating",
    }


def test_migration_progress_is_private_but_phase_is_public(monkeypatch, tmp_path):
    _save_remote_access_config(monkeypatch, tmp_path)
    client = app.test_client()
    remote = dict(base_url='https://alex.avibe.bot', environ_base={'REMOTE_ADDR': '203.0.113.10'})
    local = dict(base_url='http://127.0.0.1:5123')
    ordinary = b'{"status":"ok"}'
    assert client.get('/health', **remote).content == ordinary
    runtime.acquire_service_instance_lock()
    try:
        with runtime.service_database_preparation():
            runtime.publish_database_step('20261213_0115')
            now = runtime.time.monotonic_ns()
            monkeypatch.setattr(runtime.time, 'monotonic_ns', lambda: now + 131_000_000_000)
            public = client.get('/health', **remote)
            assert public.status_code == 200 and public.headers['Cache-Control'] == 'no-store'
            assert public.get_json() == {'status': 'ok', 'phase': 'database_migrating'}
            assert 'X-Avibe-Migration-Step' not in public.headers
            assert client.get('/ready', **remote).status_code == 401
            assert client.get('/status', **remote).status_code == 401
            ready = client.get('/ready', **local)
            assert ready.status_code == 503 and ready.get_json()['code'] == 'database_migrating'
            assert ready.headers['X-Avibe-Migration-Step'] == '20261213_0115'
            assert ready.headers['X-Avibe-Migration-Elapsed-Seconds'] == '131'
            status = client.get('/status', **local).get_json()
            assert status['step'] == '20261213_0115' and status['elapsed_seconds'] == 131
        assert client.get('/health', **remote).content == ordinary
    finally:
        runtime.release_service_instance_lock()


def test_ready_reports_owner_race_after_controller_probe(monkeypatch):
    response = _ready_response(monkeypatch, [1234, 5678], controller_ready=True)
    assert response.status_code == 503
    assert response.get_json() == {
        "schema_version": 1,
        "product": "avibe",
        "ready": False,
        "code": "ownership_lost",
    }


def test_ready_reports_owner_loss_even_when_controller_probe_fails(monkeypatch):
    response = _ready_response(monkeypatch, [1234, None], controller_ready=False)
    assert response.status_code == 503
    assert response.get_json() == {
        "schema_version": 1,
        "product": "avibe",
        "ready": False,
        "code": "ownership_lost",
    }


def test_ready_requires_stable_owner_and_healthy_controller(monkeypatch):
    response = _ready_response(monkeypatch, [1234, 1234], controller_ready=True)
    assert response.status_code == 200
    assert response.get_json() == {
        "schema_version": 1,
        "product": "avibe",
        "ready": True,
    }
    assert response.headers["Cache-Control"] == "no-store"


def test_ready_reports_desktop_runtime_identity(monkeypatch):
    response = _ready_response(
        monkeypatch,
        [1234, 1234],
        controller_ready=True,
        controller_runtime_id="a" * 64,
        ui_runtime_id="a" * 64,
    )

    assert response.status_code == 200
    assert response.get_json() == {
        "schema_version": 1,
        "product": "avibe",
        "ready": True,
        "desktop_runtime_id": "a" * 64,
    }


@pytest.mark.parametrize(
    ("controller_runtime_id", "ui_runtime_id"),
    [
        ("a" * 64, "b" * 64),
        ("a" * 64, None),
    ],
)
def test_ready_rejects_a_runtime_identity_mismatch(
    monkeypatch,
    controller_runtime_id,
    ui_runtime_id,
):
    response = _ready_response(
        monkeypatch,
        [1234, 1234],
        controller_ready=True,
        controller_runtime_id=controller_runtime_id,
        ui_runtime_id=ui_runtime_id,
    )

    assert response.status_code == 503
    assert response.get_json() == {
        "schema_version": 1,
        "product": "avibe",
        "ready": False,
        "code": "runtime_identity_mismatch",
        **(
            {"desktop_runtime_id": controller_runtime_id}
            if controller_runtime_id is not None
            else {}
        ),
    }


def test_ready_adopts_a_healthy_untagged_controller_even_when_ui_inherits_bundle_identity(monkeypatch):
    response = _ready_response(
        monkeypatch,
        [1234, 1234],
        controller_ready=True,
        controller_runtime_id=None,
        ui_runtime_id="a" * 64,
    )

    assert response.status_code == 200
    assert response.get_json() == READY_EXTERNAL_CONTROLLER_BUNDLED_UI_FIXTURE


def test_ready_rejects_an_invalid_bundled_ui_identity(monkeypatch):
    response = _ready_response(
        monkeypatch,
        [1234, 1234],
        controller_ready=True,
        controller_runtime_id=None,
        ui_runtime_id="invalid",
    )

    assert response.status_code == 503
    assert response.get_json() == {
        "schema_version": 1,
        "product": "avibe",
        "ready": False,
        "code": "runtime_identity_invalid",
    }


def test_cmd_start_reused_controller_starts_missing_ui_and_emits_untagged_ready(
    monkeypatch,
    capsys,
    request,
):
    """The reused-service path must start only the missing UI and become adoptable."""

    config = SimpleNamespace(
        has_configured_platform_credentials=lambda: True,
        ui=SimpleNamespace(setup_host="127.0.0.1", setup_port=5123, open_browser=False),
        language="en",
    )
    spawned = []

    monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ID", "a" * 64)
    # The reused Controller is this Runtime's: a live process carrying its id,
    # which the start's claim reads before it reuses anything. Popen can return
    # while the child is still inside execve, before the kernel has published its
    # environment, so the test waits for the line it prints once it runs.
    controller = subprocess.Popen(
        [sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(60)"],
        stdout=subprocess.PIPE,
        text=True,
    )

    def stop_controller():
        controller.kill()
        controller.wait(timeout=10)
        controller.stdout.close()

    request.addfinalizer(stop_controller)
    assert controller.stdout.readline() == "ready\n"
    monkeypatch.setattr(cli, "_guard_cli_default_state_migration", lambda: None)
    monkeypatch.setattr(cli, "_ensure_config", lambda: config)
    monkeypatch.setattr(cli, "_write_status", lambda *args: None)
    monkeypatch.setattr(cli, "_has_screen", lambda: True)
    monkeypatch.setattr(vibe.runtime, "effective_ui_bind_host", lambda _config: "127.0.0.1")
    monkeypatch.setattr(vibe.runtime, "resolve_service_owner_pid", lambda **_kwargs: controller.pid)
    monkeypatch.setattr(vibe.runtime, "wait_for_service_ready", lambda pid, timeout: pid)
    monkeypatch.setattr(vibe.runtime, "write_status", lambda *args: None)
    monkeypatch.setattr(cli, "_open_browser", lambda _url: pytest.fail("browser is disabled"))

    def reused_service(**kwargs):
        kwargs["start_info"].capture(controller.pid, reused=True)
        return controller.pid

    monkeypatch.setattr(vibe.runtime, "start_service", reused_service)
    monkeypatch.setattr(
        internal_client,
        "health_identity_sync",
        lambda: {"ok": True, "service": "vibe-remote-internal", "version": 1},
    )

    async def health_identity():
        return {"ok": True, "service": "vibe-remote-internal", "version": 1}

    monkeypatch.setattr("vibe.internal_client.health_identity", health_identity)
    def spawn_ui(args, pid_path, *logs, **kwargs):
        # The spawn primitive records and captures the child before returning it.
        spawned.append((args, logs, kwargs))
        pid_path.write_text("5678", encoding="utf-8")
        kwargs["start_info"].capture(5678, reused=False)
        return 5678

    monkeypatch.setattr(vibe.runtime, "spawn_background", spawn_ui)
    # This fake child exercises Controller adoption and /ready, not the
    # listener bind handshake (covered by the CLI socket regression).
    monkeypatch.setattr(vibe.runtime, "_wait_for_ui_bind", lambda *args: None)

    def wait_for_ui(_ui_pid, _service_pid, host, port):
        response = app.test_client().get("/ready", base_url=f"http://{host}:{port}")
        assert response.status_code == 200
        assert response.get_json() == READY_EXTERNAL_CONTROLLER_BUNDLED_UI_FIXTURE
        return True

    monkeypatch.setattr(vibe.runtime, "_wait_for_ui_and_service", wait_for_ui)
    monkeypatch.setattr(vibe.runtime, "stop_service", lambda **kwargs: pytest.fail("reused Controller must survive"))
    monkeypatch.setattr(
        vibe.runtime,
        "stop_ui",
        lambda **_kwargs: pytest.fail("the missing UI path must not stop a surviving UI"),
    )

    assert cli.cmd_start(open_browser=False) == 0

    assert "  http://127.0.0.1:5123" in capsys.readouterr().out.splitlines()
    assert len(spawned) == 1


@pytest.mark.parametrize(
    ("owners", "controller_ready"),
    [
        ([OSError("lock unreadable")], False),
        ([None, OSError("lock unreadable")], False),
        ([1234, OSError("lock unreadable")], True),
    ],
)
def test_ready_preserves_schema_when_owner_probe_fails(monkeypatch, owners, controller_ready):
    owner_iter = iter(owners)

    def resolve_owner(*, include_starting):
        del include_starting
        result = next(owner_iter)
        if isinstance(result, Exception):
            raise result
        return result

    async def health_identity():
        if not controller_ready:
            return None
        return {"ok": True, "service": "vibe-remote-internal", "version": 1}

    monkeypatch.setattr(runtime, "resolve_service_owner_pid", resolve_owner)
    monkeypatch.setattr("vibe.internal_client.health_identity", health_identity)

    response = app.test_client().get("/ready", base_url="http://127.0.0.1:5123")

    assert response.status_code == 503
    assert response.get_json() == {
        "schema_version": 1,
        "product": "avibe",
        "ready": False,
        "code": "owner_probe_failed",
    }


def test_ready_offloads_all_service_owner_probes(monkeypatch):
    owner_iter = iter([1234, 1234, None, 5678])
    owner_calls = []
    phase_calls = []
    offloaded_calls = []
    original_to_thread = asyncio.to_thread

    def resolve_owner(*, include_starting):
        owner_calls.append((include_starting, threading.get_ident()))
        return next(owner_iter)

    def migrating(pid):
        phase_calls.append((pid, threading.get_ident()))
        return False

    async def health_identity():
        return {"ok": True, "service": "vibe-remote-internal", "version": 1}

    async def track_to_thread(func, *args, **kwargs):
        event_loop_thread = threading.get_ident()
        result = await original_to_thread(func, *args, **kwargs)
        offloaded_calls.append((func, args, kwargs, event_loop_thread))
        return result

    monkeypatch.setattr(runtime, "resolve_service_owner_pid", resolve_owner)
    monkeypatch.setattr(runtime, "service_instance_migrating", migrating)
    monkeypatch.setattr("vibe.internal_client.health_identity", health_identity)
    monkeypatch.setattr("vibe.ui_server.asyncio.to_thread", track_to_thread)

    client = app.test_client()
    ready_response = client.get("/ready", base_url="http://127.0.0.1:5123")
    starting_response = client.get("/ready", base_url="http://127.0.0.1:5123")

    assert ready_response.status_code == 200
    assert starting_response.status_code == 503
    assert [include_starting for include_starting, _thread in owner_calls] == [
        False,
        False,
        False,
        True,
    ]
    assert [pid for pid, _thread in phase_calls] == [1234]
    assert [
        (func, args, kwargs) for func, args, kwargs, _thread in offloaded_calls
    ] == [
        (resolve_owner, (), {"include_starting": False}),
        (migrating, (1234,), {}),
        (resolve_owner, (), {"include_starting": False}),
        (resolve_owner, (), {"include_starting": False}),
        (resolve_owner, (), {"include_starting": True}),
    ]
    probe_threads = [owner_calls[0][1], phase_calls[0][1], *(thread for _flag, thread in owner_calls[1:])]
    assert all(
        worker_thread != event_loop_thread
        for worker_thread, (_func, _args, _kwargs, event_loop_thread) in zip(
            probe_threads,
            offloaded_calls,
            strict=True,
        )
    )


def _save_remote_access_config(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = V2Config(
        mode="self_host",
        version="v2",
        platform="slack",
        platforms=PlatformsConfig(enabled=["slack"], primary="slack"),
        slack=SlackConfig(bot_token=""),
        runtime=RuntimeConfig(default_cwd="."),
        agents=AgentsConfig(),
        ui=UiConfig(),
        remote_access=RemoteAccessConfig(),
    )
    cloud = config.remote_access.vibe_cloud
    cloud.enabled = True
    cloud.public_url = "https://alex.avibe.bot"
    cloud.client_id = "vr_client_123"
    cloud.instance_id = "inst_123"
    cloud.session_secret = "session-secret"
    cloud.authorization_endpoint = "https://backend.test/oauth/authorize"
    cloud.redirect_uri = "https://alex.avibe.bot/auth/callback"
    config.save()


@pytest.mark.parametrize(
    ("base_url", "remote_addr", "headers"),
    [
        ("http://attacker.example", "127.0.0.1", {}),
        ("http://127.0.0.1:5123", "203.0.113.10", {}),
        ("http://127.0.0.1.example", "127.0.0.1", {}),
        (
            "http://127.0.0.1:5123",
            "127.0.0.1",
            {"X-Forwarded-For": "203.0.113.10"},
        ),
    ],
)
def test_desktop_runtime_host_header_contract_rejects_non_loopback_local_trust(
    monkeypatch,
    tmp_path,
    base_url,
    remote_addr,
    headers,
):
    _save_remote_access_config(monkeypatch, tmp_path)

    async def fail_health_identity():
        pytest.fail("blocked Host must not reach the readiness route")

    monkeypatch.setattr("vibe.internal_client.health_identity", fail_health_identity)

    response = app.test_client().get(
        "/ready",
        base_url=base_url,
        environ_base={"REMOTE_ADDR": remote_addr},
        headers=headers,
        follow_redirects=False,
    )

    assert response.status_code == 503
    assert response.get_json()["error"] == "remote_access_host_mismatch"


def test_bind_ui_socket_uses_ipv6_family(monkeypatch):
    created_families = []

    class FakeSocket:
        def setsockopt(self, *_args):
            return None

        def bind(self, address):
            assert address == ("::1", 5123)

        def set_inheritable(self, _value):
            return None

    def fake_socket(family):
        created_families.append(family)
        return FakeSocket()

    monkeypatch.setattr(socket, "socket", fake_socket)

    from vibe.ui_server import _bind_ui_socket

    _bind_ui_socket("::1", 5123)
    assert created_families == [socket.AF_INET6]


@pytest.mark.parametrize(
    ("ui_config", "expected_origin"),
    [
        ({"setup_host": "100.97.103.112", "setup_port": 6123}, "http://127.0.0.1:6123"),
        ({"setup_host": "[::1]", "setup_port": 6124}, "http://[::1]:6124"),
    ],
)
def test_desktop_endpoint_cli_fast_dispatch_skips_heavy_imports(tmp_path, ui_config, expected_origin):
    import subprocess

    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)
    (config_dir / "config.json").write_text(json.dumps({"ui": ui_config}), encoding="utf-8")

    env = dict(os.environ)
    env["AVIBE_HOME"] = str(tmp_path)
    env.pop("AVIBE_DESKTOP_RUNTIME_ID", None)
    probe_script = (
        "import json, sys; "
        "sys.argv = ['vibe', 'desktop', 'endpoint', '--json']; "
        "import vibe.cli as cli; "
        "code = 0\n"
        "try:\n"
        "    cli.main()\n"
        "except SystemExit as exc:\n"
        "    code = exc.code\n"
        "loaded = {m: (m in sys.modules) for m in "
        "('alembic', 'sqlalchemy', 'storage.migrations', 'config.v2_config', 'vibe.runtime')}; "
        "sys.stderr.write(json.dumps({'code': code, 'loaded': loaded}) + '\\n')"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", probe_script],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout == f'{{"schema_version":1,"origin":"{expected_origin}"}}\n'
    report = json.loads(proc.stderr.strip().splitlines()[-1])
    assert report["code"] == 0
    assert report["loaded"] == {
        "alembic": False,
        "sqlalchemy": False,
        "storage.migrations": False,
        "config.v2_config": False,
        "vibe.runtime": False,
    }


def test_desktop_endpoint_cli_fast_dispatch_falls_back_for_missing_config_and_missing_json(tmp_path):
    import subprocess

    env = dict(os.environ)
    env["AVIBE_HOME"] = str(tmp_path)
    env.pop("AVIBE_DESKTOP_RUNTIME_ID", None)

    seeded = subprocess.run(
        [sys.executable, "-B", "-m", "vibe", "desktop", "endpoint", "--json"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert seeded.returncode == 0
    assert seeded.stdout == '{"schema_version":1,"origin":"http://127.0.0.1:5123"}\n'
    assert (tmp_path / "config" / "config.json").is_file()

    missing_flag = subprocess.run(
        [sys.executable, "-B", "-m", "vibe", "desktop", "endpoint"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing_flag.returncode == 2


@pytest.mark.parametrize(
    ("setup_host", "cloud_enabled", "expect_fallback"),
    [
        ("127.0.0.1", False, False),
        ("0.0.0.0", False, False),
        ("*", False, False),
        ("100.97.103.112", False, False),
        ("100.97.103.112", True, False),
        ("::1", False, False),
        ("[::1]", True, False),
        ("::", True, False),
        ("fd7a:115c::1", True, False),
        ("localhost", False, False),
        ("localhost", True, True),
    ],
)
def test_fast_desktop_endpoint_origin_fields_matches_effective_ui_bind_host(
    monkeypatch, tmp_path, setup_host, cloud_enabled, expect_fallback
):
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)
    payload = {
        "ui": {"setup_host": setup_host, "setup_port": 6123},
        "remote_access": {"vibe_cloud": {"enabled": cloud_enabled}},
    }
    (config_dir / "config.json").write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))

    fields = cli._fast_desktop_endpoint_origin_fields()
    if expect_fallback:
        assert fields is None
        return

    assert fields is not None
    bind_host, port = fields
    fake_config = SimpleNamespace(
        ui=SimpleNamespace(setup_host=setup_host, setup_port=6123),
        remote_access=SimpleNamespace(vibe_cloud=SimpleNamespace(enabled=cloud_enabled)),
    )
    expected_bind_host = runtime.effective_ui_bind_host(fake_config)
    assert desktop_origin(bind_host, port) == desktop_origin(expected_bind_host, 6123)


@pytest.mark.parametrize("timeout_stage", ["health", "ready", "ready_body", "ready_http_error_body"])
@pytest.mark.parametrize("exc_kind", ["timeout", "url_timeout"])
@pytest.mark.parametrize("argv_style", ["modern", "legacy"])
def test_start_ui_keeps_live_ui_on_probe_timeout_only_when_opt_in(
    tmp_path, monkeypatch, timeout_stage, exc_kind, argv_style
):
    from vibe.desktop_runtime import DESKTOP_KEEP_UNRESPONSIVE_UI_ENV

    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path / ".avibe")
    monkeypatch.setenv(DESKTOP_KEEP_UNRESPONSIVE_UI_ENV, "1")
    runtime.ensure_dirs()
    paths.get_runtime_ui_pid_path().write_text("12345", encoding="utf-8")

    class OkResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

    class StalledBodyResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            raise TimeoutError("timed out reading body")

    class StalledErrorBody(urllib.error.HTTPError):
        def __init__(self, url: str):
            super().__init__(url, 503, "Service Unavailable", hdrs=None, fp=None)

        def read(self, *_args, **_kwargs):
            raise TimeoutError("timed out reading error body")

    def raise_timeout():
        if exc_kind == "timeout":
            raise TimeoutError("timed out")
        raise urllib.error.URLError(TimeoutError("timed out"))

    def fake_urlopen(url, timeout):
        del timeout
        if timeout_stage == "health" and url.endswith("/health"):
            raise_timeout()
        if timeout_stage == "ready" and url.endswith("/ready"):
            raise_timeout()
        if timeout_stage == "ready_body" and url.endswith("/ready"):
            return StalledBodyResponse()
        if timeout_stage == "ready_http_error_body" and url.endswith("/ready"):
            raise StalledErrorBody(url)
        return OkResponse()

    if argv_style == "modern":
        cmdline = runtime.ui_server_argv(sys.executable, "127.0.0.1", 5123)
        cmd_str = " ".join(cmdline)
    else:
        cmdline = None
        cmd_str = "from vibe.ui_server import run_ui_server; run_ui_server('127.0.0.1', 5123)"

    monkeypatch.setattr(runtime.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == 12345)
    monkeypatch.setattr(runtime, "get_process_command", lambda pid: cmd_str if pid == 12345 else None)
    monkeypatch.setattr(
        runtime.psutil,
        "Process",
        lambda pid: SimpleNamespace(cmdline=lambda: cmdline) if (pid == 12345 and cmdline is not None) else (_ for _ in ()).throw(runtime.psutil.NoSuchProcess(pid)),
    )
    monkeypatch.setattr(runtime, "_stop_runtime_pid", lambda *a, **kw: pytest.fail("timed-out live UI must not be stopped"))
    monkeypatch.setattr(runtime, "spawn_background", lambda *a, **kw: pytest.fail("timed-out live UI must not be replaced"))

    info = runtime.ProcessStartInfo()
    assert runtime.start_ui("127.0.0.1", 5123, start_info=info) == 12345
    assert info.pid == 12345
    assert info.reused is True


@pytest.mark.parametrize("case", ["default_without_opt_in", "different_port", "different_host", "connection_refused"])
def test_start_ui_still_replaces_when_not_opted_in_target_differs_or_connection_refused(tmp_path, monkeypatch, case):
    from vibe.desktop_runtime import DESKTOP_KEEP_UNRESPONSIVE_UI_ENV
    from vibe.login_path import runtime_environment

    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path / ".avibe")
    if case == "default_without_opt_in":
        monkeypatch.delenv(DESKTOP_KEEP_UNRESPONSIVE_UI_ENV, raising=False)
    else:
        monkeypatch.setenv(DESKTOP_KEEP_UNRESPONSIVE_UI_ENV, "1")
    runtime.ensure_dirs()
    paths.get_runtime_ui_pid_path().write_text("12345", encoding="utf-8")
    stopped = []
    spawned_envs = []

    def fake_urlopen(url, timeout):
        del url, timeout
        if case == "connection_refused":
            raise urllib.error.URLError(ConnectionRefusedError("refused"))
        raise TimeoutError("timed out")

    old_host = "0.0.0.0" if case == "different_host" else "127.0.0.1"
    old_port = 5124 if case == "different_port" else 5123
    cmdline = runtime.ui_server_argv(sys.executable, old_host, old_port)

    def fake_spawn(_args, pid_path, _stdout_name, _stderr_name, env=None):
        spawned_envs.append(env or {})
        pid_path.write_text("67890", encoding="utf-8")
        return 67890

    monkeypatch.setattr(runtime.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == 12345)
    monkeypatch.setattr(runtime, "get_process_command", lambda pid: " ".join(cmdline) if pid == 12345 else None)
    monkeypatch.setattr(
        runtime.psutil,
        "Process",
        lambda pid: SimpleNamespace(cmdline=lambda: cmdline) if pid == 12345 else (_ for _ in ()).throw(runtime.psutil.NoSuchProcess(pid)),
    )
    monkeypatch.setattr(runtime, "_stop_runtime_pid", lambda pid, *_: stopped.append(pid) or True)
    monkeypatch.setattr(runtime, "spawn_background", fake_spawn)
    monkeypatch.setattr(runtime, "wait_for_ui_server", lambda _host, _port: True)

    assert runtime.start_ui("127.0.0.1", 5123) == 67890
    assert stopped == [12345]
    assert spawned_envs and DESKTOP_KEEP_UNRESPONSIVE_UI_ENV not in spawned_envs[0]
    assert DESKTOP_KEEP_UNRESPONSIVE_UI_ENV not in runtime_environment({DESKTOP_KEEP_UNRESPONSIVE_UI_ENV: "1"})
