"""The use-avibe Skill's Web API calls reach the routes the Web UI serves.

Its pages named bare paths (`POST /config`, `GET /settings`) long after the API
moved under `/api/`; an Agent following them got the SPA's HTML back.
"""

from __future__ import annotations

import importlib.util
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from vibe import ui_server

SKILL = Path(__file__).resolve().parents[1] / "skills" / "use-avibe"
# `GET /api/x`, `vibe_api.py POST /api/x '{}'`, `GET '/api/x?platform=...'`
CALL = re.compile(r"\b(GET|POST|PUT|PATCH|DELETE) '?(/[^\s'`?\"]*)")


def _documented_calls() -> list[tuple[str, str, str]]:
    calls = set()
    for page in sorted(SKILL.rglob("*.md")):
        for method, path in CALL.findall(page.read_text(encoding="utf-8")):
            calls.add((page.relative_to(SKILL).as_posix(), method, path))
    return sorted(calls)


def _served_routes() -> list[tuple[frozenset[str], re.Pattern[str]]]:
    served = []
    for route in ui_server.app.routes:
        path = getattr(route, "path", None)
        # The SPA fallback (`/{path:path}`) answers any path with the app's HTML:
        # exactly what a stale documented path gets back, so it serves no call.
        if not path or ":path}" in path:
            continue
        pattern = re.sub(r"\\\{[^}]+\\\}", "[^/]+", re.escape(path))
        served.append((frozenset(getattr(route, "methods", None) or ()), re.compile(f"{pattern}$")))
    return served


def _is_served(method: str, path: str) -> bool:
    concrete = re.sub(r"<[^>]+>", "x", path)
    return any(method in methods and pattern.match(concrete) for methods, pattern in _served_routes())


def test_the_skill_documents_web_api_calls() -> None:
    assert len(_documented_calls()) > 40


def test_a_path_only_the_spa_answers_is_not_served() -> None:
    assert _is_served("GET", "/api/config") and _is_served("GET", "/status")
    for method, path in (("GET", "/config"), ("GET", "/settings"), ("GET", "/version"), ("POST", "/config")):
        assert not _is_served(method, path), f"{method} {path}"


@pytest.mark.parametrize(("page", "method", "path"), _documented_calls())
def test_every_documented_call_names_a_served_route(page: str, method: str, path: str) -> None:
    assert _is_served(method, path), f"{page}: {method} {path} is not a Web UI route"


def _load_helper():
    spec = importlib.util.spec_from_file_location("vibe_api_helper", SKILL / "scripts" / "vibe_api.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_the_helper_sends_same_origin_evidence_on_reads(tmp_path: Path) -> None:
    seen: list[dict[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server API
            seen.append(dict(self.headers))
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        client = _load_helper().VibeApiClient(base, cookie_jar_path=tmp_path / "cookies")
        assert client.call("GET", "/api/cli/detect?binary=codex") == {"ok": True}
    finally:
        server.shutdown()
        server.server_close()

    # A protected read (`/api/cli/detect`) is refused without it.
    assert seen[0].get("Origin") == base


def test_the_helper_resolves_default_base_from_avibe_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    config_path = tmp_path / "config" / "config.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        json.dumps({"ui": {"setup_host": "127.0.0.1", "setup_port": 15432}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.delenv("VIBE_UI_BASE", raising=False)

    helper = _load_helper()
    assert helper.resolve_default_base() == "http://127.0.0.1:15432"
    assert helper.VibeApiClient(cookie_jar_path=tmp_path / "cookies").base_url == "http://127.0.0.1:15432"

    # Explicit VIBE_UI_BASE takes precedence over config.json.
    monkeypatch.setenv("VIBE_UI_BASE", "http://127.0.0.1:19999")
    assert helper.resolve_default_base() == "http://127.0.0.1:19999"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"ui": {"setup_host": "0.0.0.0", "setup_port": 15100}}, "http://127.0.0.1:15100"),
        ({"ui": {"setup_host": "*", "setup_port": 15100}}, "http://127.0.0.1:15100"),
        ({"ui": {"setup_host": "::", "setup_port": 15100}}, "http://[::1]:15100"),
        ({"ui": {"setup_host": "::0", "setup_port": 15100}}, "http://[::1]:15100"),
        ({"ui": {"setup_host": "::1", "setup_port": 15100}}, "http://[::1]:15100"),
        ({"ui": {"setup_host": "localhost", "setup_port": 15100}}, "http://localhost:15100"),
        (
            {
                "ui": {"setup_host": "10.0.0.5", "setup_port": 15100},
                "remote_access": {
                    "vibe_cloud": {
                        "enabled": True,
                        "instance_id": "inst-1",
                        "instance_secret": "sec-1",
                        "backend_url": "https://avibe.bot",
                    }
                },
            },
            "http://127.0.0.1:15100",
        ),
        (
            {
                "ui": {"setup_host": "fd00::5", "setup_port": 15100},
                "remote_access": {"vibe_cloud": {"enabled": True}},
            },
            "http://[::1]:15100",
        ),
        (
            {
                "ui": {"setup_host": "10.0.0.5", "setup_port": 15100},
                "remote_access": {
                    "vibe_cloud": {
                        "enabled": False,
                        "instance_id": "inst-1",
                        "instance_secret": "sec-1",
                        "backend_url": "https://avibe.bot",
                    }
                },
            },
            "http://10.0.0.5:15100",
        ),
        (
            {
                "ui": {"setup_host": "10.0.0.5", "setup_port": 15100},
                "remote_access": {
                    "vibe_cloud": {
                        "enabled": False,
                        "backend_url": "https://avibe.bot",
                        "instance_id": "",
                        "instance_secret": "",
                    }
                },
            },
            "http://10.0.0.5:15100",
        ),
        (
            {"ui": {"setup_host": "10.0.0.5", "setup_port": 15100}},
            "http://10.0.0.5:15100",
        ),
        ({"ui": {"setup_host": "127.0.0.1"}}, "http://127.0.0.1:5123"),
        ({"ui": {"setup_port": True}}, "http://127.0.0.1:5123"),
        ({"ui": {"setup_port": 0}}, "http://127.0.0.1:5123"),
    ],
)
def test_the_helper_normalizes_configured_ui_host_and_port(
    tmp_path: Path, payload: dict[str, object], expected: str
) -> None:
    import json

    config_path = tmp_path / "config" / "config.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(payload), encoding="utf-8")

    helper = _load_helper()
    assert helper.resolve_default_base(env={"AVIBE_HOME": str(tmp_path)}) == expected


def test_the_helper_falls_back_to_legacy_home_and_default_when_config_missing(tmp_path: Path) -> None:
    import json

    helper = _load_helper()
    # Missing config -> fallback default.
    assert helper.resolve_default_base(env={}, home=tmp_path) == helper.DEFAULT_BASE

    # Legacy ~/.vibe_remote is honored when ~/.avibe does not exist.
    legacy_cfg = tmp_path / ".vibe_remote" / "config" / "config.json"
    legacy_cfg.parent.mkdir(parents=True, exist_ok=True)
    legacy_cfg.write_text(json.dumps({"ui": {"setup_port": 16100}}), encoding="utf-8")
    assert helper.resolve_default_base(env={}, home=tmp_path) == "http://127.0.0.1:16100"

    # ~/.avibe takes precedence once present; corrupt config falls back safely.
    avibe_cfg = tmp_path / ".avibe" / "config" / "config.json"
    avibe_cfg.parent.mkdir(parents=True, exist_ok=True)
    avibe_cfg.write_text("{corrupt", encoding="utf-8")
    assert helper.resolve_default_base(env={}, home=tmp_path) == helper.DEFAULT_BASE


def test_the_helper_matches_runtime_effective_ui_bind_host(tmp_path: Path) -> None:
    import json
    from urllib.parse import urlsplit

    from config.v2_config import V2Config
    from vibe import runtime

    helper = _load_helper()
    cases = [
        ("127.0.0.1", False, False),
        ("10.0.0.5", False, False),
        ("10.0.0.5", False, True),
        ("10.0.0.5", True, True),
        ("fd00::5", False, True),
        ("fd00::5", True, True),
        ("0.0.0.0", False, False),
        ("::", False, False),
    ]
    for setup_host, cloud_enabled, paired in cases:
        cfg = V2Config.default()
        cfg.ui.setup_host = setup_host
        cfg.ui.setup_port = 15234
        cfg.remote_access.vibe_cloud.enabled = cloud_enabled
        if paired:
            cfg.remote_access.vibe_cloud.instance_id = "inst-1"
            cfg.remote_access.vibe_cloud.instance_secret = "sec-1"
        bind_host = runtime.effective_ui_bind_host(cfg)
        expected_host = "127.0.0.1" if bind_host in {"0.0.0.0", "*"} else ("::1" if bind_host in {"::", "::0"} else bind_host)

        config_path = tmp_path / "config" / "config.json"
        config_path.parent.mkdir(parents=True, exist_ok=True)
        cfg.save(config_path)

        resolved = urlsplit(helper.resolve_default_base(env={"AVIBE_HOME": str(tmp_path)}))
        assert resolved.hostname == expected_host, (setup_host, cloud_enabled, paired, bind_host, resolved)
        assert resolved.port == 15234


def test_the_helper_cli_calls_the_configured_port_without_explicit_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json

    seen: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server API
            seen.append(self.path)
            body = b'{"status": "ok"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = int(server.server_address[1])
    config_path = tmp_path / "config" / "config.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        json.dumps({"ui": {"setup_host": "127.0.0.1", "setup_port": port}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.delenv("VIBE_UI_BASE", raising=False)
    try:
        helper = _load_helper()
        assert helper.main(["GET", "/health", "--cookie-jar", str(tmp_path / "cookies")]) == 0
    finally:
        server.shutdown()
        server.server_close()

    assert seen == ["/health"]
    assert json.loads(capsys.readouterr().out) == {"status": "ok"}
