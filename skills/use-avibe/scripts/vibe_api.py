#!/usr/bin/env python3
"""Small Avibe Web UI API helper for agents.

This helper intentionally uses only the Python standard library so it can run
inside local machines and regression containers without installing packages.
"""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from http.cookiejar import MozillaCookieJar
from pathlib import Path
from typing import Any

MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 5123
DEFAULT_BASE = f"http://{DEFAULT_HOST}:{DEFAULT_PORT}"
_BOUND_CLOUD_FIELDS = (
    "instance_id",
    "instance_secret",
    "tunnel_token",
    "client_id",
    "session_secret",
)


def _resolve_avibe_home(env: Mapping[str, str], home: Path | None = None) -> Path:
    custom = (env.get("AVIBE_HOME") or "").strip()
    if custom:
        return Path(custom).expanduser().resolve()
    base_home = Path(home).expanduser() if home is not None else Path.home()
    avibe_dir = base_home / ".avibe"
    legacy_dir = base_home / ".vibe_remote"
    if avibe_dir.exists() or avibe_dir.is_symlink():
        return avibe_dir
    if legacy_dir.exists() or legacy_dir.is_symlink():
        return legacy_dir
    return avibe_dir


def _reset_marker_present(avibe_dir: Path) -> bool:
    """Mirror vibe/network_position.py:_reset_absent (fail closed on dangling symlinks or OSError)."""
    try:
        (avibe_dir / "state" / "remote-binding-reset.json").lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def _is_bound_config(data: Mapping[str, Any], avibe_dir: Path) -> bool:
    if _reset_marker_present(avibe_dir):
        return True
    remote_access = data.get("remote_access")
    if not isinstance(remote_access, Mapping):
        return False
    cloud = remote_access.get("vibe_cloud")
    if not isinstance(cloud, Mapping):
        return False
    return any(isinstance(cloud.get(field), str) and cloud[field].strip() for field in _BOUND_CLOUD_FIELDS)


def _normalize_local_ui_host(raw_host: str, *, bound: bool) -> str:
    host = raw_host.strip()
    bare = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    if not bare or bare in {"0.0.0.0", "*"}:
        return DEFAULT_HOST
    if bare == "::":
        return "[::1]"
    if bare.lower() == "localhost":
        return "localhost"
    parsed_ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    try:
        parsed_ip = ipaddress.ip_address(bare)
    except ValueError:
        parsed_ip = None
    if bound and (parsed_ip is None or not parsed_ip.is_loopback):
        if isinstance(parsed_ip, ipaddress.IPv6Address):
            return "[::1]"
        return DEFAULT_HOST
    if ":" in bare:
        return f"[{bare}]"
    return bare


def resolve_default_base(
    env: Mapping[str, str] | None = None,
    *,
    home: Path | None = None,
) -> str:
    """Resolve the local Avibe Web UI base URL from env or Avibe's config.json."""
    active_env = os.environ if env is None else env
    override = (active_env.get("VIBE_UI_BASE") or "").strip()
    if override:
        return override

    avibe_dir = _resolve_avibe_home(active_env, home=home)
    config_path = avibe_dir / "config" / "config.json"
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return DEFAULT_BASE
    if not isinstance(data, Mapping):
        return DEFAULT_BASE
    ui = data.get("ui")
    if not isinstance(ui, Mapping):
        return DEFAULT_BASE

    raw_port = ui.get("setup_port")
    if raw_port is None:
        port = DEFAULT_PORT
    elif isinstance(raw_port, int) and not isinstance(raw_port, bool) and 1 <= raw_port <= 65535:
        port = raw_port
    else:
        return DEFAULT_BASE

    raw_host = ui.get("setup_host")
    host_text = raw_host if isinstance(raw_host, str) and raw_host.strip() else DEFAULT_HOST
    host = _normalize_local_ui_host(host_text, bound=_is_bound_config(data, avibe_dir))
    return f"http://{host}:{port}"


class VibeApiClient:
    def __init__(self, base_url: str | None = None, cookie_jar_path: Path | None = None, timeout: float = 30.0):
        resolved_base = resolve_default_base() if base_url is None else base_url
        self.base_url = resolved_base.rstrip("/")
        self.timeout = timeout
        self.cookie_jar_path = cookie_jar_path or self._default_cookie_jar_path(self.base_url)
        self.cookie_jar_path.parent.mkdir(parents=True, exist_ok=True)
        self.cookie_jar = MozillaCookieJar(str(self.cookie_jar_path))
        if self.cookie_jar_path.exists():
            try:
                self.cookie_jar.load(ignore_discard=True, ignore_expires=True)
            except Exception:
                # Stale or corrupt cookie jars should not block maintenance.
                pass
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cookie_jar))

    @staticmethod
    def _default_cookie_jar_path(base_url: str) -> Path:
        digest = hashlib.sha256(base_url.encode("utf-8")).hexdigest()[:12]
        return Path(tempfile.gettempdir()) / f"vibe_api_{digest}.cookies"

    def call(self, method: str, path: str, payload: Any = None) -> Any:
        method = method.upper()
        url = urllib.parse.urljoin(self.base_url + "/", path.lstrip("/"))
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        # Protected reads need the same-origin evidence mutations do.
        headers = {"Accept": "application/json", "Origin": self.base_url}
        if method in MUTATING_METHODS:
            headers["Content-Type"] = "application/json"
            headers["X-Vibe-CSRF-Token"] = self.get_csrf_token()

        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                body = response.read().decode("utf-8")
                self.cookie_jar.save(ignore_discard=True, ignore_expires=True)
                return json.loads(body) if body else {}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            message = body or exc.reason
            raise SystemExit(f"HTTP {exc.code} {method} {path}: {message}") from exc
        except urllib.error.URLError as exc:
            raise SystemExit(f"Request failed {method} {path}: {exc.reason}") from exc

    def get_csrf_token(self) -> str:
        payload = self.call("GET", "/api/csrf-token")
        token = payload.get("csrf_token") if isinstance(payload, dict) else None
        if not token:
            raise SystemExit("Missing csrf_token from /api/csrf-token")
        return str(token)


def _load_payload(value: str | None) -> Any:
    if value is None:
        return None
    if value == "-":
        return json.load(sys.stdin)
    if value.startswith("@"):
        return json.loads(Path(value[1:]).read_text(encoding="utf-8"))
    return json.loads(value)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Call the local Avibe Web UI API with CSRF handling.",
    )
    parser.add_argument("method", help="HTTP method, for example GET, POST, DELETE")
    parser.add_argument("path", help="API path, for example /api/settings?platform=slack")
    parser.add_argument(
        "payload",
        nargs="?",
        help="JSON payload, @file.json, or - for stdin. Omit for GET/DELETE without a body.",
    )
    parser.add_argument(
        "--base",
        default=None,
        help=(
            "Web UI base URL. Defaults to VIBE_UI_BASE, "
            f"ui.setup_host/ui.setup_port in config.json, or {DEFAULT_BASE}."
        ),
    )
    parser.add_argument(
        "--cookie-jar",
        default=os.environ.get("VIBE_API_COOKIE_JAR"),
        help="Cookie jar path. Defaults to a per-base temp file.",
    )
    parser.add_argument("--timeout", type=float, default=30.0, help="Request timeout in seconds.")
    args = parser.parse_args(argv)

    base_url = args.base or resolve_default_base()
    cookie_jar_path = Path(args.cookie_jar).expanduser() if args.cookie_jar else None
    client = VibeApiClient(base_url, cookie_jar_path=cookie_jar_path, timeout=args.timeout)
    payload = _load_payload(args.payload)
    result = client.call(args.method, args.path, payload)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
