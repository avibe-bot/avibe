#!/usr/bin/env python3
"""Hosted Linux/macOS restart-prewarm acceptance gate for PR #6118 (Restart 3D-1).

Exercises unmodified Avibe service/UI/Model Hub/Vibey processes inside a fully
isolated temporary AVIBE_HOME (loopback-only mock Anthropic upstream, offline
pinned Model Hub engine manifest, zero real credentials or host state):

  1. N consecutive `vibe restart` cycles (default 10), each with:
       - 3 concurrent Vibey Turns actively streaming mid-delta across restart
       - 1 queued `--when next` letter waiting behind session 0's running Turn
       - 1 held `--when later` letter waiting in session 2's mailbox
  2. Supervisor killed (`SIGKILL`) while the new prewarmed process is parked:
       - verifies zero leftover processes/zombies and unlocked `service.lock`
       - verifies `vibe start` comes up cleanly and resumes pending work once
  3. Drain exceeding 60 seconds (>45s `_PARK_SECONDS`):
       - verifies parked prewarmed child self-exits before supervisor resume,
         is cleanly reaped, and cold fallback brings the successor up cleanly
  4. Optional update and rollback (`--upgrade-from-repo` / `--upgrade-from-python`).

After EVERY step (zero tolerance):
  - exactly 1 service process, 0 stray/zombie/prewarmed processes, 0 supervisors,
    1 UI process for this AVIBE_HOME
  - exactly 1 lock holder matching the new service PID (`service.lock` + `vibe.pid`)
  - exact requested version (`/api/version`, `service.lock`, running process path)
  - nothing run twice (exact upstream hit counts, exact 1 result row per Turn and
    queued letter, exact 1 `vibe inbox read` delivery for the held letter)
  - wall-clock and supervisor stage timings recorded for side-by-side comparison.

Writes strictly closed-field JSON evidence to `--evidence-path` (or `EVIDENCE_PATH`).
"""

from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
import fcntl
import hashlib
import http.cookiejar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import platform
import re
import select
import shutil
import signal
import socket
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import uuid

import psutil

REPO_ROOT = Path(__file__).resolve().parents[1]
MID = "c-loopback-fixture"
SERVICE_PHASE_RUNNING = "running"
TOKEN_RE = re.compile(r"RGATE_TOKEN:([A-Za-z0-9_-]+)")
PREWARM_LOG_RE = re.compile(
    r"Startup phase=prewarm_released prewarm_ms=(\d+) wait_ms=(\d+)"
)
SENT_NUMBER_RE = re.compile(r"(?:Sent as [^/\s]+/|Kept for \S+ as )(\d+)")
ALLOWED_LABELS = frozenset({"baseline", "candidate"})
ALLOWED_PLATFORMS = frozenset({"linux", "darwin"})


class GateError(RuntimeError):
    """Raised when a restart-prewarm gate invariant fails."""


@dataclass
class TokenPlan:
    token: str
    hold_on_first_hit: bool
    answer: str
    hits: int = 0
    held: threading.Event = field(default_factory=threading.Event)
    closed: threading.Event = field(default_factory=threading.Event)
    completed: threading.Event = field(default_factory=threading.Event)


class MultiTurnMockUpstream:
    """Thread-safe loopback Anthropic SSE upstream supporting concurrent held Turns."""

    def __init__(self, *, dummy_key: str) -> None:
        self.dummy_key = dummy_key
        self.lock = threading.Lock()
        self.plans: dict[str, TokenPlan] = {}
        self.failed = False
        self.failure_reasons: list[str] = []
        self.total_post_messages = 0
        self.total_schema_probes = 0
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0

    def register(self, token: str, *, hold_on_first_hit: bool) -> TokenPlan:
        plan = TokenPlan(
            token=token,
            hold_on_first_hit=hold_on_first_hit,
            answer=f"RGATE_ANSWER:{token}",
        )
        with self.lock:
            self.plans[token] = plan
        return plan

    def record_failure(self, reason: str) -> None:
        with self.lock:
            self.failed = True
            self.failure_reasons.append(reason)

    def _resolve_plan(self, messages: list[dict[str, Any]]) -> TokenPlan | None:
        # Walk backwards from the newest user message so multi-turn Sessions
        # match the current Turn's token rather than an earlier Turn's token.
        for msg in reversed(messages):
            if not isinstance(msg, dict) or msg.get("role") != "user":
                continue
            raw = json.dumps(msg.get("content", ""), ensure_ascii=False)
            matches = TOKEN_RE.findall(raw)
            if matches:
                tok = matches[-1]
                with self.lock:
                    return self.plans.get(tok)
        return None

    def start(self) -> int:
        upstream = self

        class _Handler(BaseHTTPRequestHandler):
            def setup(self) -> None:
                super().setup()
                self.connection.settimeout(10.0)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _authed(self) -> bool:
                return (
                    self.headers.get("x-api-key") == upstream.dummy_key
                    or self.headers.get("Authorization") == f"Bearer {upstream.dummy_key}"
                )

            def _reply_json(self, body: dict[str, Any], status: int = 200) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                if not self._authed():
                    self._reply_json({"error": "unauthorized"}, status=403)
                    return
                self._reply_json(
                    {
                        "data": [
                            {
                                "id": MID,
                                "display_name": MID,
                                "type": "model",
                                "created_at": "2026-12-20T00:00:00Z",
                            }
                        ],
                        "has_more": False,
                    }
                )

            def do_POST(self) -> None:  # noqa: N802
                if not self._authed():
                    upstream.record_failure("post_unauthorized")
                    self._reply_json({"error": "unauthorized"}, status=403)
                    return
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    length = 0
                if length <= 0 or length > 16 * 1024 * 1024:
                    upstream.record_failure("post_invalid_length")
                    self._reply_json({"error": "bad_length"}, status=400)
                    return
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                parsed_path = urllib.parse.urlsplit(self.path).path
                if (
                    parsed_path == "/v1/messages"
                    and body == {"max_tokens": 0, "messages": []}
                    and type(body.get("max_tokens")) is int
                ):
                    with upstream.lock:
                        upstream.total_schema_probes += 1
                    self._reply_json(
                        {
                            "type": "error",
                            "error": {
                                "type": "invalid_request_error",
                                "message": "model is required",
                            },
                        },
                        status=400,
                    )
                    return
                if "count_tokens" in parsed_path:
                    self._reply_json({"input_tokens": 128})
                    return
                if parsed_path != "/v1/messages" or not body.get("stream"):
                    upstream.record_failure(f"unexpected_post:{parsed_path}")
                    self._reply_json({"error": "unexpected"}, status=400)
                    return

                plan = upstream._resolve_plan(body.get("messages") or [])
                if plan is None:
                    upstream.record_failure("unknown_token")
                    self._reply_json({"error": "unknown_token"}, status=400)
                    return

                with upstream.lock:
                    upstream.total_post_messages += 1
                    plan.hits += 1
                    hit_no = plan.hits
                    max_allowed = 2 if plan.hold_on_first_hit else 1
                    if hit_no > max_allowed:
                        upstream.failed = True
                        upstream.failure_reasons.append(
                            f"duplicate_execution:{plan.token}:hit={hit_no}"
                        )
                        self._reply_json({"error": "duplicate_hit"}, status=500)
                        return

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()

                def send_sse(event_obj: dict[str, Any]) -> None:
                    frame = (
                        f"event: {event_obj['type']}\n"
                        f"data: {json.dumps(event_obj)}\n\n"
                    ).encode("utf-8")
                    self.wfile.write(frame)
                    self.wfile.flush()

                head = {
                    "type": "message",
                    "role": "assistant",
                    "id": f"msg_{uuid.uuid4().hex}",
                    "model": MID,
                    "content": [],
                    "usage": {"input_tokens": 128, "output_tokens": 1},
                    "stop_reason": None,
                    "stop_sequence": None,
                }
                send_sse({"type": "message_start", "message": head})
                send_sse(
                    {
                        "type": "content_block_start",
                        "index": 0,
                        "content_block": {"type": "text", "text": ""},
                    }
                )
                if plan.hold_on_first_hit and hit_no == 1:
                    try:
                        for chunk in ("par", "ti", "al"):
                            send_sse(
                                {
                                    "type": "content_block_delta",
                                    "index": 0,
                                    "delta": {"type": "text_delta", "text": chunk},
                                }
                            )
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        plan.held.set()
                        plan.closed.set()
                        return
                    plan.held.set()
                    until = time.monotonic() + 180.0
                    while time.monotonic() < until:
                        try:
                            ready_r, _, _ = select.select([self.connection], [], [], 0.05)
                            if ready_r:
                                peek = self.connection.recv(1, socket.MSG_PEEK)
                                if not peek:
                                    break
                        except (ConnectionResetError, BrokenPipeError, OSError):
                            break
                    plan.closed.set()
                    return

                send_sse(
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": plan.answer},
                    }
                )
                send_sse({"type": "content_block_stop", "index": 0})
                send_sse(
                    {
                        "type": "message_delta",
                        "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                        "usage": {"output_tokens": 8},
                    }
                )
                send_sse({"type": "message_stop"})
                plan.completed.set()

        class _Server(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = _Server(("127.0.0.1", 0), _Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.1},
            name="restart-gate-upstream",
            daemon=True,
        )
        self._thread.start()
        return self.port

    def close(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> Any:
        raise GateError("unexpected_http_redirect")


class LoopbackApiClient:
    """Isolated loopback HTTP client with CSRF handling and no proxy/redirects."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.base = f"http://127.0.0.1:{port}"
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirect(),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        )

    def get_raw(self, path: str, *, timeout: float = 5.0) -> tuple[int, dict[str, Any]]:
        req = urllib.request.Request(
            self.base + path,
            headers={"Origin": self.base, "Accept": "application/json"},
            method="GET",
        )
        with self.opener.open(req, timeout=timeout) as resp:
            raw = resp.read()
            return int(resp.status), json.loads(raw.decode("utf-8")) if raw else {}

    def call(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float = 20.0,
    ) -> dict[str, Any]:
        if not path.startswith("/api/"):
            raise GateError(f"api_path_must_start_with_api:{path}")
        headers = {"Origin": self.base, "Accept": "application/json"}
        if method != "GET":
            _, csrf = self.get_raw("/api/csrf-token", timeout=timeout)
            token = csrf.get("csrf_token")
            if not isinstance(token, str) or not token:
                raise GateError("missing_csrf_token")
            headers["Content-Type"] = "application/json"
            headers["X-Vibe-CSRF-Token"] = token
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.base + path, data=data, headers=headers, method=method
        )
        with self.opener.open(req, timeout=timeout) as resp:
            if not (200 <= resp.status < 300):
                raise GateError(f"unexpected_http_status:{resp.status}:{path}")
            raw = resp.read()
            return json.loads(raw.decode("utf-8")) if raw else {}


class PageAwayMonitor:
    """Poll UI /health every 50ms in a background thread to measure page-away duration."""

    def __init__(self, port: int) -> None:
        self._url = f"http://127.0.0.1:{port}/health"
        self._stop = threading.Event()
        self._first_down: float | None = None
        self._last_down: float | None = None
        self._recovered_at: float | None = None
        self._down_samples = 0
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _probe(self) -> bool:
        try:
            req = urllib.request.Request(self._url, method="GET")
            with urllib.request.urlopen(req, timeout=0.5) as resp:
                return 200 <= resp.status < 300
        except Exception:
            return False

    def _loop(self) -> None:
        while not self._stop.is_set():
            now = time.monotonic()
            ok = self._probe()
            if not ok:
                self._down_samples += 1
                if self._first_down is None:
                    self._first_down = now
                self._last_down = now
                self._recovered_at = None
            elif self._first_down is not None and self._recovered_at is None:
                self._recovered_at = now
            self._stop.wait(0.05)

    def finish(self) -> float:
        self._stop.set()
        self._thread.join(timeout=2.0)
        if self._first_down is None:
            return 0.0
        end = self._recovered_at if self._recovered_at is not None else (self._last_down or time.monotonic())
        return round(max(0.0, end - self._first_down), 3)


def allocate_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def normalize_python_path(raw: str) -> Path:
    """Return an absolute interpreter path without resolving virtualenv symlinks."""
    return Path(os.path.abspath(raw))


def build_isolated_env(
    *,
    avibe_home: Path,
    runner_home: Path,
    tmp_dir: Path,
    repo_root: Path,
    manifest_path: str | None = None,
    session_id: str | None = None,
) -> dict[str, str]:
    """Build a hermetic environment pinned to one AVIBE_HOME and repo checkout."""
    env: dict[str, str] = {}
    for key in ("PATH", "LANG", "LC_ALL", "TERM", "TZ", "USER", "LOGNAME", "SHELL"):
        val = os.environ.get(key)
        if val:
            env[key] = val
    env.setdefault("LC_ALL", "C")
    local_bin = str(runner_home / ".local" / "bin")
    base_path = env.get("PATH") or "/usr/local/bin:/usr/bin:/bin"
    env["PATH"] = f"{local_bin}:{base_path}"
    env.update(
        {
            "HOME": str(runner_home),
            "AVIBE_HOME": str(avibe_home),
            "VIBE_REMOTE_HOME": str(avibe_home),
            "AVAULT_STORE": "file",
            "AVAULT_HOME": str(runner_home / "avault-store"),
            "XDG_CONFIG_HOME": str(runner_home / ".config"),
            "XDG_DATA_HOME": str(runner_home / ".local" / "share"),
            "XDG_CACHE_HOME": str(runner_home / ".cache"),
            "XDG_STATE_HOME": str(runner_home / ".local" / "state"),
            "TMPDIR": str(tmp_dir),
            "PYTHONPATH": str(repo_root),
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
            "VIBE_MODEL_HUB_ENGINE_OFFLINE": "1",
        }
    )
    if manifest_path:
        env["VIBE_MODEL_HUB_ENGINE_MANIFEST_PATH"] = manifest_path
    if session_id:
        env["AVIBE_SESSION_ID"] = session_id
    return env


def stage_avault_binary(*, avault_bin: Path, runner_home: Path) -> Path:
    """Copy a pre-verified avault executable into the isolated runner_home."""
    if not avault_bin.is_file():
        raise GateError(f"avault_binary_missing:{avault_bin}")
    dest_dir = runner_home / ".local" / "bin"
    dest_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    dest = dest_dir / avault_bin.name
    shutil.copy2(avault_bin, dest)
    os.chmod(dest, 0o700)
    return dest


def _engine_platform_key() -> str:
    if sys.platform == "darwin":
        return "darwin-arm64" if platform.machine().lower() in {"arm64", "aarch64"} else "darwin-x64"
    return "linux-arm64" if platform.machine().lower() in {"arm64", "aarch64"} else "linux-amd64"


def seed_engine_archive_cache(*, avibe_home: Path, manifest_path: Path) -> Path:
    """Populate AVIBE_HOME's engine downloads cache before enabling offline mode."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    plat = _engine_platform_key()
    assets = [item for item in manifest.get("assets", []) if item.get("platform") == plat]
    if len(assets) != 1:
        raise GateError(f"engine_manifest_missing_platform:{plat}")
    asset = assets[0]
    url = str(asset.get("url") or "")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "file":
        raise GateError(f"engine_manifest_url_not_file:{url}")
    src = Path(urllib.request.url2pathname(parsed.path))
    if not src.is_file():
        raise GateError(f"engine_archive_missing:{src}")
    expected_sha = str(asset.get("sha256") or "")
    expected_size = int(asset.get("size_bytes") or 0)
    raw = src.read_bytes()
    actual_sha = hashlib.sha256(raw).hexdigest()
    if actual_sha != expected_sha or (expected_size and len(raw) != expected_size):
        raise GateError(f"engine_archive_digest_mismatch:{actual_sha}!={expected_sha}")
    downloads_dir = avibe_home / "runtime" / "model-hub" / "engine" / "downloads"
    downloads_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    cache_name = f"{expected_sha}-{src.name}"
    dest = downloads_dir / cache_name
    tmp = downloads_dir / f".{cache_name}.tmp"
    tmp.write_bytes(raw)
    os.chmod(tmp, 0o600)
    os.replace(tmp, dest)
    return dest


def seed_home_config(
    *,
    python_exe: Path,
    repo_root: Path,
    avibe_home: Path,
    runner_home: Path,
    tmp_dir: Path,
    ui_port: int,
    manifest_path: str | None,
    avault_path: Path | None = None,
) -> None:
    """Seed an isolated V2Config with Model Hub enabled offline and auto-update off."""
    avault_line = (
        f"cfg.agents.avault.cli_path = {str(avault_path)!r}\n" if avault_path is not None else ""
    )
    code = (
        "import os\n"
        "from pathlib import Path\n"
        "from config.v2_config import V2Config\n"
        "home = Path(os.environ['AVIBE_HOME'])\n"
        "cfg = V2Config.default()\n"
        "cfg.ui.setup_host = '127.0.0.1'\n"
        f"cfg.ui.setup_port = {int(ui_port)}\n"
        "cfg.ui.open_browser = False\n"
        "cfg.model_hub.enabled = True\n"
        "cfg.model_hub.runtime_default_applied = True\n"
        "cfg.update.auto_update = False\n"
        "cfg.update.check_interval_minutes = 0\n"
        "cfg.update.model_hub_engine_auto_update = False\n"
        f"{avault_line}"
        "cfg.save(home / 'config' / 'config.json')\n"
    )
    env = build_isolated_env(
        avibe_home=avibe_home,
        runner_home=runner_home,
        tmp_dir=tmp_dir,
        repo_root=repo_root,
        manifest_path=manifest_path,
    )
    cp = subprocess.run(
        [str(python_exe), "-c", code],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if cp.returncode != 0:
        raise GateError(f"seed_home_config_failed:{cp.returncode}:{cp.stderr.strip()[-200:]}")


def read_target_version(*, python_exe: Path, repo_root: Path) -> str:
    cp = subprocess.run(
        [str(python_exe), "-c", "from vibe import __version__; print(__version__)"],
        cwd=str(repo_root),
        env={**os.environ, "PYTHONPATH": str(repo_root)},
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    if cp.returncode != 0 or not cp.stdout.strip():
        raise GateError(f"read_target_version_failed:{cp.returncode}")
    return cp.stdout.strip()


def run_vibe_cli(
    args: list[str],
    *,
    python_exe: Path,
    repo_root: Path,
    avibe_home: Path,
    runner_home: Path,
    tmp_dir: Path,
    manifest_path: str | None = None,
    session_id: str | None = None,
    stdin_text: str | None = None,
    timeout: float = 120.0,
) -> subprocess.CompletedProcess[str]:
    env = build_isolated_env(
        avibe_home=avibe_home,
        runner_home=runner_home,
        tmp_dir=tmp_dir,
        repo_root=repo_root,
        manifest_path=manifest_path,
        session_id=session_id,
    )
    return subprocess.run(
        [str(python_exe), "-m", "vibe", *args],
        cwd=str(repo_root),
        env=env,
        input=stdin_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


@dataclass(frozen=True)
class ProcessCensus:
    service_pids: tuple[int, ...]
    ui_pids: tuple[int, ...]
    supervisor_pids: tuple[int, ...]
    zombie_pids: tuple[int, ...]


@dataclass
class HomeProcessTracker:
    """Retain (pid, create_time) of home-owned processes so zombies stay identifiable after /proc/environ disappears."""

    observed: dict[int, float] = field(default_factory=dict)

    def observe(self, pid: int, create_time: float | None) -> None:
        if pid > 0 and create_time is not None:
            self.observed[pid] = float(create_time)

    def observe_pid(self, pid: int | None) -> None:
        if pid is None or pid <= 0:
            return
        try:
            self.observe(pid, psutil.Process(pid).create_time())
        except (psutil.Error, OSError):
            pass

    def matches(self, pid: int, create_time: float | None) -> bool:
        prev = self.observed.get(pid)
        if prev is None:
            return False
        if create_time is None:
            return True
        return abs(prev - float(create_time)) < 0.1


def classify_home_process(cmdline: list[str], status: str) -> str | None:
    """Classify one AVIBE_HOME-scoped process into service, ui, supervisor, or ignore."""
    if status == psutil.STATUS_ZOMBIE:
        return "zombie"
    joined = " ".join(cmdline)
    if not joined:
        return None
    if (
        "__restart-supervisor" in cmdline
        or "vibe.restart_supervisor" in joined
        or "restart_supervisor.py" in joined
    ):
        return "supervisor"
    if "vibe.ui_server" in joined or "ui_server.py" in joined:
        return "ui"
    if "vibe.log_sink" in joined or "log_sink.py" in joined:
        return None
    if any(
        token in joined
        for token in (
            "vibe.service_main",
            "/main.py",
            " main.py",
        )
    ) or (len(cmdline) >= 2 and Path(cmdline[1]).name == "main.py"):
        return "service"
    return None


def inspect_home_processes(
    avibe_home: Path,
    *,
    tracker: HomeProcessTracker | None = None,
    exclude_pids: frozenset[int] = frozenset(),
) -> ProcessCensus:
    """Scan all processes of this UID tagged with AVIBE_HOME==avibe_home, including tracked zombies."""
    uid = os.getuid()
    target = str(avibe_home)
    service_pids: list[int] = []
    ui_pids: list[int] = []
    supervisor_pids: list[int] = []
    zombie_pids: list[int] = []
    live_home_pids: set[int] = set()
    zombie_candidates: list[tuple[int, int | None, float | None, dict[str, str]]] = []
    skip = set(exclude_pids) | {os.getpid()}

    for proc in psutil.process_iter(["pid", "ppid", "uids", "status", "cmdline", "create_time"]):
        try:
            pid = proc.info["pid"]
            if pid in skip:
                continue
            uids = proc.info.get("uids")
            if uids is not None and uids.real != uid:
                continue
            status = proc.info.get("status") or ""
            ctime = proc.info.get("create_time")
            ppid = proc.info.get("ppid")
            if status == psutil.STATUS_ZOMBIE:
                try:
                    z_env = proc.environ()
                except (psutil.Error, OSError):
                    z_env = {}
                zombie_candidates.append((pid, ppid, ctime, z_env))
                continue
            try:
                env = proc.environ()
            except (psutil.Error, OSError):
                continue
            if env.get("AVIBE_HOME") != target:
                continue
            live_home_pids.add(pid)
            if tracker is not None:
                tracker.observe(pid, ctime)
            cmdline = list(proc.info.get("cmdline") or [])
            kind = classify_home_process(cmdline, status)
            if kind == "service":
                service_pids.append(pid)
            elif kind == "ui":
                ui_pids.append(pid)
            elif kind == "supervisor":
                supervisor_pids.append(pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            continue

    for pid, ppid, ctime, z_env in zombie_candidates:
        owned_by_env = z_env.get("AVIBE_HOME") == target
        owned_by_tracker = tracker is not None and tracker.matches(pid, ctime)
        owned_by_parent = (
            ppid is not None
            and (ppid in live_home_pids or (tracker is not None and ppid in tracker.observed))
        )
        if owned_by_env or owned_by_tracker or owned_by_parent:
            zombie_pids.append(pid)

    return ProcessCensus(
        service_pids=tuple(sorted(service_pids)),
        ui_pids=tuple(sorted(ui_pids)),
        supervisor_pids=tuple(sorted(supervisor_pids)),
        zombie_pids=tuple(sorted(zombie_pids)),
    )


def inspect_service_lock(avibe_home: Path) -> dict[str, Any]:
    """Non-destructively probe flock status and JSON metadata of runtime/service.lock."""
    lock_path = avibe_home / "runtime" / "service.lock"
    if not lock_path.exists():
        return {"exists": False, "locked": False, "pid": None, "avibe_version": None, "phase": None}
    locked = False
    raw = ""
    with lock_path.open("r+", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = False
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except BlockingIOError:
            locked = True
        fh.seek(0)
        raw = fh.read()
    try:
        meta = json.loads(raw) if raw.strip() else {}
    except ValueError:
        meta = {}
    return {
        "exists": True,
        "locked": locked,
        "pid": meta.get("pid") if isinstance(meta.get("pid"), int) else None,
        "avibe_version": meta.get("avibe_version"),
        "phase": meta.get("phase"),
        "command": meta.get("command"),
    }


def read_pid_file(path: Path) -> int | None:
    try:
        first = path.read_text(encoding="utf-8").strip().splitlines()[0].strip()
        val = int(first)
        return val if val > 0 else None
    except (OSError, ValueError, IndexError):
        return None


def count_prewarm_released(avibe_home: Path) -> list[tuple[int, int]]:
    log_path = avibe_home / "logs" / "vibe_remote.log"
    if not log_path.is_file():
        return []
    hits: list[tuple[int, int]] = []
    for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = PREWARM_LOG_RE.search(line)
        if m:
            hits.append((int(m.group(1)), int(m.group(2))))
    return hits


def wait_until(predicate: Any, *, timeout: float, interval: float = 0.1, label: str = "condition") -> Any:
    deadline = time.monotonic() + timeout
    while True:
        val = predicate()
        if val:
            return val
        if time.monotonic() >= deadline:
            raise GateError(f"timeout_waiting_for:{label}")
        time.sleep(min(interval, max(0.01, deadline - time.monotonic())))


def wait_http_ready(api: LoopbackApiClient, *, timeout: float = 90.0) -> dict[str, Any]:
    def _probe() -> dict[str, Any] | None:
        try:
            st_r, r_body = api.get_raw("/ready", timeout=3.0)
            st_h, h_body = api.get_raw("/health", timeout=3.0)
            st_v, v_body = api.get_raw("/api/version", timeout=3.0)
            if (
                st_r == 200
                and r_body.get("ready") is True
                and st_h == 200
                and h_body.get("status") == "ok"
                and st_v == 200
                and isinstance(v_body.get("current"), str)
            ):
                return {"ready": True, "health": "ok", "version": v_body["current"]}
        except (urllib.error.URLError, OSError, ValueError, GateError):
            return None
        return None

    return wait_until(_probe, timeout=timeout, interval=0.2, label="http_ready")


def verify_post_step_invariants(
    *,
    avibe_home: Path,
    api: LoopbackApiClient,
    expected_version: str,
    expected_repo_root: Path,
    tracker: HomeProcessTracker | None = None,
    old_service_pid: int | None = None,
    forbidden_pids: frozenset[int] = frozenset(),
    settle_timeout: float = 15.0,
) -> dict[str, Any]:
    """Zero-tolerance post-step check: 1 service, 1 lock holder, exact version, 0 leftovers."""
    http = wait_http_ready(api, timeout=60.0)

    def _settled() -> tuple[ProcessCensus, dict[str, Any], int | None, int | None] | None:
        census = inspect_home_processes(avibe_home, tracker=tracker)
        lock = inspect_service_lock(avibe_home)
        svc_pid = read_pid_file(avibe_home / "runtime" / "vibe.pid")
        ui_pid = read_pid_file(avibe_home / "runtime" / "vibe-ui.pid")
        if (
            len(census.supervisor_pids) == 0
            and len(census.service_pids) == 1
            and len(census.ui_pids) == 1
            and len(census.zombie_pids) == 0
            and lock["locked"] is True
            and lock["pid"] == svc_pid == census.service_pids[0]
            and lock["phase"] == SERVICE_PHASE_RUNNING
            and ui_pid == census.ui_pids[0]
        ):
            return census, lock, svc_pid, ui_pid
        return None

    try:
        census, lock, svc_pid, ui_pid = wait_until(
            _settled, timeout=settle_timeout, interval=0.15, label="post_step_process_settle"
        )
    except GateError:
        census = inspect_home_processes(avibe_home, tracker=tracker)
        lock = inspect_service_lock(avibe_home)
        svc_pid = read_pid_file(avibe_home / "runtime" / "vibe.pid")
        ui_pid = read_pid_file(avibe_home / "runtime" / "vibe-ui.pid")
        raise GateError(
            "invariant_failed:"
            f"services={census.service_pids} ui={census.ui_pids} "
            f"supervisors={census.supervisor_pids} zombies={census.zombie_pids} "
            f"lock={lock['locked']}/{lock['pid']}/{lock['phase']} "
            f"pidfiles={svc_pid}/{ui_pid}"
        ) from None

    assert svc_pid is not None and ui_pid is not None
    if old_service_pid is not None and svc_pid == old_service_pid:
        raise GateError(f"service_pid_did_not_change:{svc_pid}")
    if svc_pid in forbidden_pids:
        raise GateError(f"service_pid_matched_forbidden:{svc_pid}")
    if http["version"] != expected_version or lock["avibe_version"] != expected_version:
        raise GateError(
            f"version_mismatch:expected={expected_version} "
            f"api={http['version']} lock={lock['avibe_version']}"
        )

    cmdline = psutil.Process(svc_pid).cmdline()
    expected_main = (expected_repo_root / "main.py").resolve()
    expected_root = expected_repo_root.resolve()
    matched_checkout = False
    for arg in cmdline:
        try:
            resolved = Path(arg).resolve()
            if resolved == expected_main or resolved.is_relative_to(expected_root):
                matched_checkout = True
                break
        except (OSError, ValueError):
            continue
    if not matched_checkout:
        raise GateError(f"service_checkout_mismatch:expected={expected_main} got={' '.join(cmdline)[:160]}")

    return {
        "service_pid": svc_pid,
        "ui_pid": ui_pid,
        "service_count": len(census.service_pids),
        "ui_count": len(census.ui_pids),
        "supervisor_count": len(census.supervisor_pids),
        "zombie_count": len(census.zombie_pids),
        "lock_held_by_service": lock["locked"] and lock["pid"] == svc_pid,
        "version_ok": True,
    }


def verify_zero_leftovers(
    avibe_home: Path,
    *,
    tracker: HomeProcessTracker | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Assert zero service, UI, supervisor, or zombie processes and unlocked service.lock."""
    def _clean() -> bool:
        census = inspect_home_processes(avibe_home, tracker=tracker)
        lock = inspect_service_lock(avibe_home)
        return (
            len(census.service_pids) == 0
            and len(census.ui_pids) == 0
            and len(census.supervisor_pids) == 0
            and len(census.zombie_pids) == 0
            and lock["locked"] is False
        )

    try:
        wait_until(_clean, timeout=timeout, interval=0.15, label="zero_leftovers")
    except GateError:
        census = inspect_home_processes(avibe_home, tracker=tracker)
        lock = inspect_service_lock(avibe_home)
        raise GateError(
            f"leftovers_present:services={census.service_pids} ui={census.ui_pids} "
            f"supervisors={census.supervisor_pids} zombies={census.zombie_pids} "
            f"lock_locked={lock['locked']}"
        ) from None
    return {
        "service_count": 0,
        "ui_count": 0,
        "supervisor_count": 0,
        "zombie_count": 0,
        "lock_unlocked": True,
    }


@contextmanager
def ro_sqlite(avibe_home: Path):
    db_path = avibe_home / "state" / "vibe.sqlite"
    with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=5.0)) as conn:
        conn.row_factory = sqlite3.Row
        yield conn


def configure_loopback_route(api: LoopbackApiClient, *, upstream_port: int, dummy_key: str) -> None:
    """Attach our loopback Anthropic mock upstream to Vibey via real API endpoints."""
    sources = api.call("GET", "/api/models/sources").get("sources") or []
    if not sources:
        api.call(
            "POST",
            "/api/models/sources",
            {
                "kind": "api_key",
                "vendor": "anthropic",
                "protocol": "anthropic",
                "display_name": "Restart Gate Loopback",
                "base_url": f"http://127.0.0.1:{upstream_port}",
                "key": dummy_key,
            },
        )
        sources = api.call("GET", "/api/models/sources").get("sources") or []
    if len(sources) != 1:
        raise GateError(f"expected_single_loopback_source:got={len(sources)}")
    src_id = sources[0]["id"]

    order = (
        api.call("GET", "/api/models/agents/vibey/sources")
        .get("agent", {})
        .get("sources", {})
        .get("order")
    )
    if order != [src_id]:
        api.call("PUT", "/api/models/agents/vibey/sources", {"order": [src_id]})

    catalog = (
        api.call("GET", "/api/models/agents/vibey/models")
        .get("agent", {})
        .get("catalog_models")
        or []
    )
    if not any(m.get("id") == MID for m in catalog):
        candidates = (
            api.call("GET", "/api/models/agents/vibey/models/candidates")
            .get("candidates", {})
            .get("providers")
            or []
        )
        matches = [c for c in candidates if c.get("id") == MID]
        if len(matches) != 1:
            raise GateError(f"missing_loopback_candidate_model:{MID}")
        choice = matches[0]
        fields = (
            "id",
            "display_name",
            "origin",
            "models_dev_id",
            "context_window",
            "max_output_tokens",
            "input_modalities",
            "output_modalities",
            "supports_tools",
            "supports_reasoning",
            "reasoning_efforts",
        )
        draft = lambda item: {k: item[k] for k in fields if k in item}  # noqa: E731
        supp = choice["suppliers"][0]
        base = [draft(item) for item in catalog]
        api.call(
            "PUT",
            "/api/models/agents/vibey/models",
            {
                "baseline": base,
                "models": [*base, draft(choice)],
                "expected_suppliers": {
                    MID: [{"source_id": supp["source_id"], "model_id": supp["model_id"]}]
                },
            },
        )


def create_vibey_sessions(
    api: LoopbackApiClient, *, project_id: str, count: int, prefix: str
) -> list[str]:
    sids: list[str] = []
    for idx in range(count):
        resp = api.call(
            "POST",
            "/api/sessions",
            {
                "project_id": project_id,
                "agent_backend": "vibey",
                "agent_name": "vibey",
                "model": MID,
                "title": f"{prefix}-s{idx}",
            },
        )
        sid = resp.get("id")
        if not isinstance(sid, str) or not sid.startswith("ses"):
            raise GateError(f"create_session_failed:{resp}")
        sids.append(sid)
    return sids


@dataclass
class RoundWorkload:
    sids: list[str]
    turn_plans: list[TokenPlan]
    turn_ids: list[str]
    queued_letter_plan: TokenPlan
    later_letter_token: str
    later_letter_number: int


def stage_three_turns_and_waiting_letters(
    *,
    api: LoopbackApiClient,
    upstream: MultiTurnMockUpstream,
    avibe_home: Path,
    python_exe: Path,
    repo_root: Path,
    runner_home: Path,
    tmp_dir: Path,
    manifest_path: str | None,
    project_id: str,
    round_tag: str,
) -> RoundWorkload:
    """Start 3 concurrent held Turns + 1 queued `--when next` letter + 1 `--when later` letter."""
    sids = create_vibey_sessions(api, project_id=project_id, count=3, prefix=round_tag)
    turn_plans: list[TokenPlan] = []
    for idx, sid in enumerate(sids):
        tok = f"{round_tag}_t{idx}_{uuid.uuid4().hex[:8]}"
        plan = upstream.register(tok, hold_on_first_hit=True)
        turn_plans.append(plan)
        resp = api.call(
            "POST",
            f"/api/sessions/{sid}/messages",
            {"text": f"Start turn RGATE_TOKEN:{tok}"},
        )
        if resp.get("ok") is not True or resp.get("queued"):
            raise GateError(f"turn_submit_failed:{sid}:{resp}")

    # Wait until all 3 Turns are genuinely mid-stream on the loopback upstream AND active in SQLite.
    for idx, plan in enumerate(turn_plans):
        if not plan.held.wait(timeout=60.0):
            raise GateError(f"turn_never_held_upstream:{round_tag}:s{idx}")

    turn_ids: list[str] = []
    for idx, sid in enumerate(sids):
        state = api.call("GET", f"/api/sessions/{sid}/turn-state")
        if state.get("foreground") != "running" or not state.get("in_flight"):
            raise GateError(f"turn_not_active:{sid}:{state}")
        with ro_sqlite(avibe_home) as conn:
            rows = conn.execute(
                "SELECT id, state FROM session_turns WHERE session_id = ? ORDER BY created_at, id",
                (sid,),
            ).fetchall()
        if len(rows) != 1 or rows[0]["state"] != "active":
            raise GateError(f"unexpected_initial_turns:{sid}:{[dict(r) for r in rows]}")
        turn_ids.append(str(rows[0]["id"]))

    # 1) Queued letter waiting behind session 0's active Turn (`vibe send --when next --no-reply`).
    q_tok = f"{round_tag}_next_{uuid.uuid4().hex[:8]}"
    queued_plan = upstream.register(q_tok, hold_on_first_hit=False)
    cp_next = run_vibe_cli(
        ["send", sids[0], "--when", "next", "--no-reply"],
        python_exe=python_exe,
        repo_root=repo_root,
        avibe_home=avibe_home,
        runner_home=runner_home,
        tmp_dir=tmp_dir,
        manifest_path=manifest_path,
        session_id=sids[1],
        stdin_text=f"Queued letter RGATE_TOKEN:{q_tok}\n",
        timeout=30.0,
    )
    if cp_next.returncode != 0:
        raise GateError(
            f"vibe_send_next_failed:{cp_next.returncode}:{cp_next.stderr.strip()[:200]}"
        )

    # 2) Held letter waiting in session 2's inbox (`vibe send --when later --no-reply`).
    later_tok = f"{round_tag}_later_{uuid.uuid4().hex[:8]}"
    cp_later = run_vibe_cli(
        ["send", sids[2], "--when", "later", "--no-reply"],
        python_exe=python_exe,
        repo_root=repo_root,
        avibe_home=avibe_home,
        runner_home=runner_home,
        tmp_dir=tmp_dir,
        manifest_path=manifest_path,
        session_id=sids[1],
        stdin_text=f"Waiting letter RGATE_TOKEN:{later_tok}\n",
        timeout=30.0,
    )
    if cp_later.returncode != 0:
        raise GateError(
            f"vibe_send_later_failed:{cp_later.returncode}:{cp_later.stderr.strip()[:200]}"
        )
    m_num = SENT_NUMBER_RE.search(cp_later.stdout)
    if not m_num:
        raise GateError(f"vibe_send_later_missing_number:{cp_later.stdout.strip()[:120]}")
    later_number = int(m_num.group(1))
    with ro_sqlite(avibe_home) as conn:
        row = conn.execute(
            "SELECT held_state FROM agent_messages WHERE number = ? AND receiver_session_id = ?",
            (later_number, sids[2]),
        ).fetchone()
    if row is None or row["held_state"] != "waiting":
        raise GateError(f"later_letter_not_waiting:{later_number}")

    return RoundWorkload(
        sids=sids,
        turn_plans=turn_plans,
        turn_ids=turn_ids,
        queued_letter_plan=queued_plan,
        later_letter_token=later_tok,
        later_letter_number=later_number,
    )


def verify_workload_completed_once(
    *,
    workload: RoundWorkload,
    api: LoopbackApiClient,
    upstream: MultiTurnMockUpstream,
    avibe_home: Path,
    python_exe: Path,
    repo_root: Path,
    runner_home: Path,
    tmp_dir: Path,
    manifest_path: str | None,
) -> dict[str, Any]:
    """Verify all 3 Turns, queued letter, and held waiting letter ran/delivered exactly once."""
    for idx, plan in enumerate(workload.turn_plans):
        if not plan.closed.wait(timeout=20.0):
            raise GateError(f"interrupted_turn_stream_never_closed:s{idx}")
        if not plan.completed.wait(timeout=90.0):
            raise GateError(f"interrupted_turn_never_resumed_and_completed:s{idx}")
    if not workload.queued_letter_plan.completed.wait(timeout=90.0):
        raise GateError("queued_letter_never_completed")

    def _all_idle() -> bool:
        for sid in workload.sids:
            st = api.call("GET", f"/api/sessions/{sid}/turn-state")
            if (
                st.get("foreground") != "idle"
                or st.get("in_flight") is not False
                or st.get("pending_input_count") != 0
                or st.get("pending_activity_output_count") != 0
            ):
                return False
        return True

    wait_until(_all_idle, timeout=60.0, interval=0.25, label="sessions_idle_after_restart")

    if upstream.failed:
        raise GateError(f"upstream_failed:{upstream.failure_reasons[:4]}")

    for idx, (sid, plan, orig_tid) in enumerate(
        zip(workload.sids, workload.turn_plans, workload.turn_ids, strict=True)
    ):
        expected_turns = 2 if idx == 0 else 1
        with ro_sqlite(avibe_home) as conn:
            turns = conn.execute(
                "SELECT id, state, terminal_outcome, "
                "coalesce(json_extract(start_receipt_json, '$.restart_streak'), 0) AS streak "
                "FROM session_turns WHERE session_id = ? ORDER BY created_at, id",
                (sid,),
            ).fetchall()
            results = conn.execute(
                "SELECT id, json_extract(metadata_json, '$.turn_id') AS turn_id, content_text "
                "FROM messages WHERE session_id = ? AND type = 'result' ORDER BY context_seq, id",
                (sid,),
            ).fetchall()
        if len(turns) != expected_turns:
            raise GateError(f"turn_count_mismatch:{sid}:expected={expected_turns} got={len(turns)}")
        if turns[0]["id"] != orig_tid or turns[0]["state"] != "terminal" or turns[0]["terminal_outcome"] != "completed":
            raise GateError(f"resumed_turn_mismatch:{sid}:{dict(turns[0])}")
        if int(turns[0]["streak"]) != 1:
            raise GateError(f"resumed_turn_restart_streak:{sid}:{turns[0]['streak']}")
        if idx == 0 and (
            turns[1]["state"] != "terminal" or turns[1]["terminal_outcome"] != "completed"
        ):
            raise GateError(f"queued_letter_turn_mismatch:{sid}:{dict(turns[1])}")
        if len(results) != expected_turns:
            raise GateError(
                f"result_row_count_mismatch:{sid}:expected={expected_turns} got={len(results)}"
            )
        if results[0]["turn_id"] != orig_tid or (results[0]["content_text"] or "").strip() != plan.answer:
            raise GateError(f"turn_result_text_mismatch:{sid}")
        if plan.hits != 2:
            raise GateError(f"turn_upstream_hits_not_two:{sid}:hits={plan.hits}")
        if idx == 0:
            if (
                results[1]["turn_id"] != turns[1]["id"]
                or (results[1]["content_text"] or "").strip() != workload.queued_letter_plan.answer
            ):
                raise GateError("queued_letter_result_text_mismatch")
            if workload.queued_letter_plan.hits != 1:
                raise GateError(
                    f"queued_letter_upstream_hits_not_one:hits={workload.queued_letter_plan.hits}"
                )

    # Verify held `--when later` letter survived restart intact and reads exactly once.
    with ro_sqlite(avibe_home) as conn:
        row = conn.execute(
            "SELECT held_state FROM agent_messages WHERE number = ? AND receiver_session_id = ?",
            (workload.later_letter_number, workload.sids[2]),
        ).fetchone()
    if row is None or row["held_state"] != "waiting":
        raise GateError(f"later_letter_lost_across_restart:{workload.later_letter_number}")

    cp_read1 = run_vibe_cli(
        ["inbox", "read"],
        python_exe=python_exe,
        repo_root=repo_root,
        avibe_home=avibe_home,
        runner_home=runner_home,
        tmp_dir=tmp_dir,
        manifest_path=manifest_path,
        session_id=workload.sids[2],
        timeout=30.0,
    )
    if cp_read1.returncode != 0 or cp_read1.stdout.count(workload.later_letter_token) != 1:
        raise GateError(
            f"later_letter_read1_mismatch:rc={cp_read1.returncode} "
            f"count={cp_read1.stdout.count(workload.later_letter_token)}"
        )

    cp_read2 = run_vibe_cli(
        ["inbox", "read"],
        python_exe=python_exe,
        repo_root=repo_root,
        avibe_home=avibe_home,
        runner_home=runner_home,
        tmp_dir=tmp_dir,
        manifest_path=manifest_path,
        session_id=workload.sids[2],
        timeout=30.0,
    )
    if cp_read2.returncode != 0 or workload.later_letter_token in cp_read2.stdout:
        raise GateError(f"later_letter_delivered_twice:rc={cp_read2.returncode}")

    return {
        "turns_completed_once": 3,
        "queued_letter_completed_once": True,
        "later_letter_read_once": True,
    }


def trigger_restart_and_get_job_id(
    *,
    python_exe: Path,
    repo_root: Path,
    avibe_home: Path,
    runner_home: Path,
    tmp_dir: Path,
    manifest_path: str | None,
) -> str:
    cp = run_vibe_cli(
        ["restart"],
        python_exe=python_exe,
        repo_root=repo_root,
        avibe_home=avibe_home,
        runner_home=runner_home,
        tmp_dir=tmp_dir,
        manifest_path=manifest_path,
        timeout=60.0,
    )
    if cp.returncode != 0:
        raise GateError(f"vibe_restart_failed:{cp.returncode}:{cp.stderr.strip()[:200]}")
    m = re.search(r"Job ID:\s*([A-Za-z0-9_-]+)", cp.stdout)
    if not m:
        raise GateError(f"vibe_restart_missing_job_id:{cp.stdout.strip()[:160]}")
    return m.group(1)


def wait_restart_status(avibe_home: Path, *, job_id: str, timeout: float = 150.0) -> dict[str, Any]:
    status_path = avibe_home / "runtime" / "restart_status.json"

    def _done() -> dict[str, Any] | None:
        try:
            data = json.loads(status_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if isinstance(data, dict) and data.get("job_id") == job_id and isinstance(data.get("ok"), bool):
            return data
        return None

    data = wait_until(_done, timeout=timeout, interval=0.1, label=f"restart_job:{job_id}")
    if data.get("ok") is not True or data.get("state") != "succeeded":
        raise GateError(f"restart_job_failed:{job_id}:{data.get('state')}:{data.get('error')}")
    return data


def wait_supervisor_pid(avibe_home: Path, *, job_id: str, timeout: float = 15.0) -> int:
    status_path = avibe_home / "runtime" / "restart_status.json"

    def _pid() -> int | None:
        try:
            data = json.loads(status_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if isinstance(data, dict) and data.get("job_id") == job_id:
            spid = data.get("supervisor_pid")
            if isinstance(spid, int) and spid > 0:
                return spid
        return None

    return int(wait_until(_pid, timeout=timeout, interval=0.02, label=f"supervisor_pid:{job_id}"))


def wait_parked_prewarm_child(
    supervisor_pid: int, *, old_service_pid: int, timeout: float = 15.0
) -> int:
    """Wait until the supervisor spawns its inert prewarmed `main.py` child."""
    def _child() -> int | None:
        try:
            sup = psutil.Process(supervisor_pid)
            children = sup.children(recursive=False)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return None
        for ch in children:
            try:
                if ch.pid == old_service_pid:
                    continue
                cmd = ch.cmdline()
                if classify_home_process(cmd, ch.status()) == "service":
                    return ch.pid
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return None

    return int(wait_until(_child, timeout=timeout, interval=0.02, label="parked_prewarm_child"))


def summarize_timings(values: list[float]) -> dict[str, float]:
    ordered = sorted(values)
    if not ordered:
        return {"min_s": 0.0, "median_s": 0.0, "p95_s": 0.0, "max_s": 0.0}
    p95_idx = min(len(ordered) - 1, max(0, int(round(0.95 * (len(ordered) - 1)))))
    return {
        "min_s": round(ordered[0], 3),
        "median_s": round(float(statistics.median(ordered)), 3),
        "p95_s": round(ordered[p95_idx], 3),
        "max_s": round(ordered[-1], 3),
    }


def compare_with_baseline(
    candidate_summary: dict[str, float], baseline_summary: dict[str, float]
) -> dict[str, float]:
    return {
        "baseline_median_s": baseline_summary["median_s"],
        "candidate_median_s": candidate_summary["median_s"],
        "delta_median_s": round(candidate_summary["median_s"] - baseline_summary["median_s"], 3),
        "baseline_p95_s": baseline_summary["p95_s"],
        "candidate_p95_s": candidate_summary["p95_s"],
        "delta_p95_s": round(candidate_summary["p95_s"] - baseline_summary["p95_s"], 3),
    }


def cleanup_home_processes(
    *,
    avibe_home: Path,
    python_exe: Path,
    repo_root: Path,
    runner_home: Path,
    tmp_dir: Path,
    manifest_path: str | None,
) -> None:
    """Stop the isolated AVIBE_HOME cleanly and reap any remaining AVIBE_HOME-scoped processes."""
    try:
        run_vibe_cli(
            ["stop"],
            python_exe=python_exe,
            repo_root=repo_root,
            avibe_home=avibe_home,
            runner_home=runner_home,
            tmp_dir=tmp_dir,
            manifest_path=manifest_path,
            timeout=45.0,
        )
    except Exception:
        pass
    uid = os.getuid()
    target = str(avibe_home)
    for sig in (signal.SIGCONT, signal.SIGTERM, signal.SIGKILL):
        victims: list[psutil.Process] = []
        for proc in psutil.process_iter(["pid", "uids"]):
            try:
                if proc.pid == os.getpid():
                    continue
                uids = proc.info.get("uids")
                if uids is not None and uids.real != uid:
                    continue
                if proc.environ().get("AVIBE_HOME") == target:
                    victims.append(proc)
            except (psutil.Error, OSError):
                continue
        if not victims:
            break
        for proc in victims:
            try:
                proc.send_signal(sig)
            except (psutil.Error, OSError):
                pass
        if sig != signal.SIGCONT:
            psutil.wait_procs(victims, timeout=5.0)


def run_gate(args: argparse.Namespace) -> dict[str, Any]:
    platform_name = "darwin" if sys.platform == "darwin" else "linux"
    if platform_name not in ALLOWED_PLATFORMS:
        raise GateError(f"unsupported_platform:{sys.platform}")
    if args.label not in ALLOWED_LABELS:
        raise GateError(f"invalid_label:{args.label}")
    if not (1 <= args.runs <= 25):
        raise GateError(f"invalid_runs:{args.runs}")
    if not (1.0 <= args.drain_seconds <= 180.0):
        raise GateError(f"invalid_drain_seconds:{args.drain_seconds}")

    repo_root = Path(args.repo_root).resolve()
    python_exe = normalize_python_path(args.python)
    manifest_path = os.environ.get("VIBE_MODEL_HUB_ENGINE_MANIFEST_PATH")
    expected_version = read_target_version(python_exe=python_exe, repo_root=repo_root)

    work_parent = Path(args.work_root).resolve() if args.work_root else Path(tempfile.gettempdir()).resolve()
    work_parent.mkdir(parents=True, exist_ok=True)
    work_dir = Path(tempfile.mkdtemp(prefix=f"restart-gate-{args.label}-", dir=str(work_parent)))
    runner_home = work_dir / "home"
    avault_store = runner_home / "avault-store"
    avibe_home = work_dir / "avibe_home"
    tmp_dir = work_dir / "tmp"
    project_dir = work_dir / "project"
    for d in (runner_home, avault_store, avibe_home, tmp_dir, project_dir):
        d.mkdir(mode=0o700, parents=True, exist_ok=True)

    tracker = HomeProcessTracker()
    dummy_key = f"rgate-dummy-{uuid.uuid4().hex}"
    upstream = MultiTurnMockUpstream(dummy_key=dummy_key)
    ui_port = allocate_loopback_port()
    api = LoopbackApiClient(ui_port)

    evidence: dict[str, Any] = {
        "schema_version": 1,
        "ok": False,
        "label": args.label,
        "platform": platform_name,
        "expected_version": expected_version,
        "expect_prewarm": bool(args.expect_prewarm),
        "runs_requested": int(args.runs),
        "drain_seconds_requested": float(args.drain_seconds),
        "restart_cycles": [],
        "supervisor_kill_while_parked": None,
        "long_drain_over_60s": None,
        "upgrade_and_rollback": None,
        "timings_summary": {},
        "comparison": None,
        "error": None,
    }

    try:
        upstream_port = upstream.start()
        staged_avault: Path | None = None
        if args.avault_bin:
            staged_avault = stage_avault_binary(
                avault_bin=Path(args.avault_bin).resolve(), runner_home=runner_home
            )
        if manifest_path:
            seed_engine_archive_cache(avibe_home=avibe_home, manifest_path=Path(manifest_path))
        seed_home_config(
            python_exe=python_exe,
            repo_root=repo_root,
            avibe_home=avibe_home,
            runner_home=runner_home,
            tmp_dir=tmp_dir,
            ui_port=ui_port,
            manifest_path=manifest_path,
            avault_path=staged_avault,
        )

        # Cold start + route wiring
        cp_start = run_vibe_cli(
            ["start"],
            python_exe=python_exe,
            repo_root=repo_root,
            avibe_home=avibe_home,
            runner_home=runner_home,
            tmp_dir=tmp_dir,
            manifest_path=manifest_path,
            timeout=120.0,
        )
        if cp_start.returncode != 0:
            raise GateError(f"initial_vibe_start_failed:{cp_start.returncode}:{cp_start.stderr.strip()[:200]}")

        current_state = verify_post_step_invariants(
            avibe_home=avibe_home,
            api=api,
            expected_version=expected_version,
            expected_repo_root=repo_root,
            tracker=tracker,
        )
        configure_loopback_route(api, upstream_port=upstream_port, dummy_key=dummy_key)
        project_id = api.call(
            "POST",
            "/api/projects",
            {"folder_path": str(project_dir), "display_name": "Restart Gate Project"},
        )["id"]

        # ------------------------------------------------------------------
        # Scenario 1: N consecutive restarts (3 active Turns + waiting letters)
        # ------------------------------------------------------------------
        restart_to_ready_values: list[float] = []
        supervisor_total_values: list[float] = []
        page_away_values: list[float] = []
        prewarm_ms_values: list[int] = []

        for run_idx in range(1, args.runs + 1):
            round_tag = f"r{run_idx}"
            workload = stage_three_turns_and_waiting_letters(
                api=api,
                upstream=upstream,
                avibe_home=avibe_home,
                python_exe=python_exe,
                repo_root=repo_root,
                runner_home=runner_home,
                tmp_dir=tmp_dir,
                manifest_path=manifest_path,
                project_id=project_id,
                round_tag=round_tag,
            )
            prewarm_before = count_prewarm_released(avibe_home)
            old_pid = int(current_state["service_pid"])

            mon = PageAwayMonitor(ui_port)
            mon.start()
            t0 = time.monotonic()
            try:
                job_id = trigger_restart_and_get_job_id(
                    python_exe=python_exe,
                    repo_root=repo_root,
                    avibe_home=avibe_home,
                    runner_home=runner_home,
                    tmp_dir=tmp_dir,
                    manifest_path=manifest_path,
                )
                status = wait_restart_status(avibe_home, job_id=job_id, timeout=150.0)
                current_state = verify_post_step_invariants(
                    avibe_home=avibe_home,
                    api=api,
                    expected_version=expected_version,
                    expected_repo_root=repo_root,
                    tracker=tracker,
                    old_service_pid=old_pid,
                )
            finally:
                page_away_s = mon.finish()
            restart_to_ready_s = round(time.monotonic() - t0, 3)

            prewarm_after = count_prewarm_released(avibe_home)
            prewarm_delta = len(prewarm_after) - len(prewarm_before)
            if args.expect_prewarm and prewarm_delta != 1:
                raise GateError(f"prewarm_not_released_on_restart:{round_tag}:delta={prewarm_delta}")
            if not args.expect_prewarm and prewarm_delta != 0:
                raise GateError(f"unexpected_prewarm_on_baseline:{round_tag}:delta={prewarm_delta}")

            work_ok = verify_workload_completed_once(
                workload=workload,
                api=api,
                upstream=upstream,
                avibe_home=avibe_home,
                python_exe=python_exe,
                repo_root=repo_root,
                runner_home=runner_home,
                tmp_dir=tmp_dir,
                manifest_path=manifest_path,
            )
            durations = status.get("stage_durations") or {}
            sup_total_s = round(float(durations.get("restart_total_seconds") or 0.0), 3)
            restart_to_ready_values.append(restart_to_ready_s)
            supervisor_total_values.append(sup_total_s)
            page_away_values.append(page_away_s)
            p_ms = prewarm_after[-1][0] if prewarm_delta == 1 else 0
            w_ms = prewarm_after[-1][1] if prewarm_delta == 1 else 0
            if prewarm_delta == 1:
                prewarm_ms_values.append(p_ms)

            evidence["restart_cycles"].append(
                {
                    "run": run_idx,
                    "restart_to_ready_s": restart_to_ready_s,
                    "page_away_s": page_away_s,
                    "restart_total_seconds": sup_total_s,
                    "stop_service_seconds": round(float(durations.get("stop_service_seconds") or 0.0), 3),
                    "start_runtime_seconds": round(float(durations.get("start_runtime_seconds") or 0.0), 3),
                    "wait_service_lock_seconds": round(
                        float(durations.get("wait_service_lock_seconds") or 0.0), 3
                    ),
                    "prewarm_released": prewarm_delta == 1,
                    "prewarm_ms": p_ms,
                    "wait_ms": w_ms,
                    "invariants_ok": True,
                    **work_ok,
                }
            )
            print(
                f"[{args.label}] restart {run_idx}/{args.runs}: "
                f"ready={restart_to_ready_s:.3f}s page_away={page_away_s:.3f}s sup_total={sup_total_s:.3f}s "
                f"prewarm={prewarm_delta == 1} ({p_ms}ms)",
                flush=True,
            )

        evidence["timings_summary"] = {
            "restart_to_ready": summarize_timings(restart_to_ready_values),
            "page_away_seconds": summarize_timings(page_away_values),
            "restart_total_seconds": summarize_timings(supervisor_total_values),
            "prewarm_released_count": sum(1 for c in evidence["restart_cycles"] if c["prewarm_released"]),
            "prewarm_ms_median": round(float(statistics.median(prewarm_ms_values)), 1)
            if prewarm_ms_values
            else 0.0,
        }

        if getattr(args, "skip_fault_scenarios", False):
            if args.compare_baseline:
                base_doc = json.loads(Path(args.compare_baseline).read_text(encoding="utf-8"))
                base_summary = base_doc.get("timings_summary", {})
                comp: dict[str, Any] = {}
                for metric in ("restart_to_ready", "page_away_seconds", "restart_total_seconds"):
                    if metric in base_summary and metric in evidence["timings_summary"]:
                        comp[metric] = compare_with_baseline(
                            evidence["timings_summary"][metric],
                            base_summary[metric],
                        )
                if comp:
                    evidence["comparison"] = comp
            evidence["ok"] = True
            return evidence

        # ------------------------------------------------------------------
        # Scenario 2: Supervisor SIGKILL while the new process is parked
        # ------------------------------------------------------------------
        workload_kill = stage_three_turns_and_waiting_letters(
            api=api,
            upstream=upstream,
            avibe_home=avibe_home,
            python_exe=python_exe,
            repo_root=repo_root,
            runner_home=runner_home,
            tmp_dir=tmp_dir,
            manifest_path=manifest_path,
            project_id=project_id,
            round_tag="supkill",
        )
        old_pid = int(current_state["service_pid"])
        parked_pid: int | None = None
        parked_lock_clean = False
        parked_exited_s: float | None = None
        old_paused = False
        try:
            os.kill(old_pid, signal.SIGSTOP)
            old_paused = True
            job_id = trigger_restart_and_get_job_id(
                python_exe=python_exe,
                repo_root=repo_root,
                avibe_home=avibe_home,
                runner_home=runner_home,
                tmp_dir=tmp_dir,
                manifest_path=manifest_path,
            )
            sup_pid = wait_supervisor_pid(avibe_home, job_id=job_id, timeout=15.0)
            tracker.observe_pid(sup_pid)
            if args.expect_prewarm:
                parked_pid = wait_parked_prewarm_child(
                    sup_pid, old_service_pid=old_pid, timeout=15.0
                )
                tracker.observe_pid(parked_pid)
                # Wait briefly so the prewarmed child finishes imports and parks on select(),
                # while keeping total old_pid pause under stop_pid's 5s SIGTERM grace.
                time.sleep(1.2)
                wait_until(
                    lambda: len(inspect_home_processes(avibe_home, tracker=tracker).ui_pids) == 0,
                    timeout=4.0,
                    interval=0.05,
                    label="ui_stopped_before_supervisor_sigkill",
                )
                if not psutil.pid_exists(parked_pid) or psutil.Process(parked_pid).status() == psutil.STATUS_ZOMBIE:
                    raise GateError(f"parked_child_exited_prematurely:{parked_pid}")
                lock_mid = inspect_service_lock(avibe_home)
                parked_lock_clean = lock_mid["locked"] and lock_mid["pid"] == old_pid
                if not parked_lock_clean:
                    raise GateError(f"parked_child_touched_service_lock:{lock_mid}")
            else:
                wait_until(
                    lambda: len(inspect_home_processes(avibe_home, tracker=tracker).ui_pids) == 0,
                    timeout=4.0,
                    interval=0.05,
                    label="ui_stopped_before_supervisor_sigkill_baseline",
                )

            kill_t0 = time.monotonic()
            os.kill(sup_pid, signal.SIGKILL)
        finally:
            if old_paused:
                try:
                    os.kill(old_pid, signal.SIGCONT)
                except ProcessLookupError:
                    pass

        if parked_pid is not None:
            wait_until(
                lambda: not psutil.pid_exists(parked_pid),
                timeout=10.0,
                interval=0.05,
                label="parked_child_exit_after_supervisor_sigkill",
            )
            parked_exited_s = round(time.monotonic() - kill_t0, 3)

        zero_after_kill = verify_zero_leftovers(avibe_home, tracker=tracker, timeout=25.0)

        t_rec = time.monotonic()
        cp_rec = run_vibe_cli(
            ["start"],
            python_exe=python_exe,
            repo_root=repo_root,
            avibe_home=avibe_home,
            runner_home=runner_home,
            tmp_dir=tmp_dir,
            manifest_path=manifest_path,
            timeout=120.0,
        )
        if cp_rec.returncode != 0:
            raise GateError(f"recovery_vibe_start_failed:{cp_rec.returncode}:{cp_rec.stderr.strip()[:200]}")
        current_state = verify_post_step_invariants(
            avibe_home=avibe_home,
            api=api,
            expected_version=expected_version,
            expected_repo_root=repo_root,
            tracker=tracker,
            old_service_pid=old_pid,
            forbidden_pids=frozenset({parked_pid}) if parked_pid is not None else frozenset(),
        )
        recovery_s = round(time.monotonic() - t_rec, 3)
        kill_work_ok = verify_workload_completed_once(
            workload=workload_kill,
            api=api,
            upstream=upstream,
            avibe_home=avibe_home,
            python_exe=python_exe,
            repo_root=repo_root,
            runner_home=runner_home,
            tmp_dir=tmp_dir,
            manifest_path=manifest_path,
        )
        evidence["supervisor_kill_while_parked"] = {
            "ok": True,
            "parked_child_observed": parked_pid is not None,
            "parked_child_did_not_hold_lock": parked_lock_clean,
            "parked_child_exit_s": parked_exited_s,
            "zero_leftovers_after_kill": zero_after_kill,
            "next_start_ready_s": recovery_s,
            "invariants_ok": True,
            **kill_work_ok,
        }
        print(
            f"[{args.label}] supervisor_kill_while_parked: PASS "
            f"parked_observed={parked_pid is not None} parked_exit={parked_exited_s}s "
            f"next_start={recovery_s:.3f}s",
            flush=True,
        )

        # ------------------------------------------------------------------
        # Scenario 3: Drain of more than 60 seconds (>45s _PARK_SECONDS)
        # ------------------------------------------------------------------
        workload_drain = stage_three_turns_and_waiting_letters(
            api=api,
            upstream=upstream,
            avibe_home=avibe_home,
            python_exe=python_exe,
            repo_root=repo_root,
            runner_home=runner_home,
            tmp_dir=tmp_dir,
            manifest_path=manifest_path,
            project_id=project_id,
            round_tag="longdrain",
        )
        prewarm_before_drain = count_prewarm_released(avibe_home)
        old_pid = int(current_state["service_pid"])
        drain_parked_pid: int | None = None
        parked_self_exit_s: float | None = None
        old_paused = False
        sup_paused = False
        sup_pid_drain: int | None = None
        drain_t0 = 0.0
        try:
            os.kill(old_pid, signal.SIGSTOP)
            old_paused = True
            job_id = trigger_restart_and_get_job_id(
                python_exe=python_exe,
                repo_root=repo_root,
                avibe_home=avibe_home,
                runner_home=runner_home,
                tmp_dir=tmp_dir,
                manifest_path=manifest_path,
            )
            sup_pid_drain = wait_supervisor_pid(avibe_home, job_id=job_id, timeout=15.0)
            tracker.observe_pid(sup_pid_drain)
            if args.expect_prewarm:
                drain_parked_pid = wait_parked_prewarm_child(
                    sup_pid_drain, old_service_pid=old_pid, timeout=15.0
                )
                tracker.observe_pid(drain_parked_pid)
                time.sleep(1.2)
                wait_until(
                    lambda: len(inspect_home_processes(avibe_home, tracker=tracker).ui_pids) == 0,
                    timeout=4.0,
                    interval=0.05,
                    label="ui_stopped_before_long_drain",
                )
            else:
                wait_until(
                    lambda: len(inspect_home_processes(avibe_home, tracker=tracker).ui_pids) == 0,
                    timeout=4.0,
                    interval=0.05,
                    label="ui_stopped_before_long_drain_baseline",
                )
                time.sleep(0.5)

            drain_t0 = time.monotonic()
            os.kill(sup_pid_drain, signal.SIGSTOP)
            sup_paused = True
            os.kill(old_pid, signal.SIGCONT)
            old_paused = False

            # Old service drains & exits cleanly on its queued SIGTERM while supervisor is held.
            wait_until(
                lambda: not psutil.pid_exists(old_pid)
                or psutil.Process(old_pid).status() == psutil.STATUS_ZOMBIE,
                timeout=20.0,
                interval=0.1,
                label="old_service_exit_during_long_drain",
            )
            wait_until(
                lambda: inspect_service_lock(avibe_home)["locked"] is False,
                timeout=15.0,
                interval=0.1,
                label="service_lock_free_during_long_drain",
            )

            # Hold past drain_seconds (>60s) and confirm parked child self-exits (~45s).
            while time.monotonic() - drain_t0 < args.drain_seconds:
                if drain_parked_pid is not None and parked_self_exit_s is None:
                    try:
                        st = psutil.Process(drain_parked_pid).status()
                        if st == psutil.STATUS_ZOMBIE:
                            parked_self_exit_s = round(time.monotonic() - drain_t0, 3)
                    except psutil.NoSuchProcess:
                        parked_self_exit_s = round(time.monotonic() - drain_t0, 3)
                time.sleep(0.25)

            drain_elapsed_s = round(time.monotonic() - drain_t0, 3)
            if args.expect_prewarm and parked_self_exit_s is None:
                raise GateError(
                    f"parked_child_did_not_self_exit_within_drain:{drain_parked_pid}:{drain_elapsed_s}s"
                )
        finally:
            if old_paused:
                try:
                    os.kill(old_pid, signal.SIGCONT)
                except ProcessLookupError:
                    pass
            if sup_paused and sup_pid_drain is not None:
                try:
                    os.kill(sup_pid_drain, signal.SIGCONT)
                except ProcessLookupError:
                    pass

        resume_t0 = time.monotonic()
        wait_restart_status(avibe_home, job_id=job_id, timeout=150.0)
        current_state = verify_post_step_invariants(
            avibe_home=avibe_home,
            api=api,
            expected_version=expected_version,
            expected_repo_root=repo_root,
            tracker=tracker,
            old_service_pid=old_pid,
            forbidden_pids=frozenset({drain_parked_pid}) if drain_parked_pid is not None else frozenset(),
        )
        cold_fallback_ready_s = round(time.monotonic() - resume_t0, 3)
        prewarm_after_drain = count_prewarm_released(avibe_home)
        if len(prewarm_after_drain) != len(prewarm_before_drain):
            raise GateError("expected_cold_fallback_after_long_drain_not_prewarm")
        drain_work_ok = verify_workload_completed_once(
            workload=workload_drain,
            api=api,
            upstream=upstream,
            avibe_home=avibe_home,
            python_exe=python_exe,
            repo_root=repo_root,
            runner_home=runner_home,
            tmp_dir=tmp_dir,
            manifest_path=manifest_path,
        )
        evidence["long_drain_over_60s"] = {
            "ok": True,
            "drain_elapsed_s": drain_elapsed_s,
            "parked_child_observed": drain_parked_pid is not None,
            "parked_self_exit_s": parked_self_exit_s,
            "cold_fallback_used": True,
            "cold_fallback_ready_s": cold_fallback_ready_s,
            "invariants_ok": True,
            **drain_work_ok,
        }
        print(
            f"[{args.label}] long_drain_over_60s: PASS "
            f"drain={drain_elapsed_s:.2f}s parked_self_exit={parked_self_exit_s}s "
            f"fallback_ready={cold_fallback_ready_s:.3f}s",
            flush=True,
        )

        # ------------------------------------------------------------------
        # Scenario 4 (optional): One update and one way back
        # ------------------------------------------------------------------
        if args.upgrade_from_repo and args.upgrade_from_python:
            prev_repo = Path(args.upgrade_from_repo).resolve()
            prev_py = normalize_python_path(args.upgrade_from_python)
            prev_version = read_target_version(python_exe=prev_py, repo_root=prev_repo)

            # Roll back to previous build (way back), then update forward to candidate again.
            steps_out: dict[str, Any] = {}
            for step_name, tgt_py, tgt_repo, tgt_ver in (
                ("rollback_to_previous", prev_py, prev_repo, prev_version),
                ("update_to_candidate", python_exe, repo_root, expected_version),
            ):
                wl = stage_three_turns_and_waiting_letters(
                    api=api,
                    upstream=upstream,
                    avibe_home=avibe_home,
                    python_exe=tgt_py,
                    repo_root=tgt_repo,
                    runner_home=runner_home,
                    tmp_dir=tmp_dir,
                    manifest_path=manifest_path,
                    project_id=project_id,
                    round_tag=step_name,
                )
                prev_pid = int(current_state["service_pid"])
                t_sw = time.monotonic()
                jid = trigger_restart_and_get_job_id(
                    python_exe=tgt_py,
                    repo_root=tgt_repo,
                    avibe_home=avibe_home,
                    runner_home=runner_home,
                    tmp_dir=tmp_dir,
                    manifest_path=manifest_path,
                )
                wait_restart_status(avibe_home, job_id=jid, timeout=150.0)
                current_state = verify_post_step_invariants(
                    avibe_home=avibe_home,
                    api=api,
                    expected_version=tgt_ver,
                    expected_repo_root=tgt_repo,
                    tracker=tracker,
                    old_service_pid=prev_pid,
                )
                sw_s = round(time.monotonic() - t_sw, 3)
                sw_work = verify_workload_completed_once(
                    workload=wl,
                    api=api,
                    upstream=upstream,
                    avibe_home=avibe_home,
                    python_exe=tgt_py,
                    repo_root=tgt_repo,
                    runner_home=runner_home,
                    tmp_dir=tmp_dir,
                    manifest_path=manifest_path,
                )
                steps_out[step_name] = {
                    "ok": True,
                    "target_version": tgt_ver,
                    "restart_to_ready_s": sw_s,
                    "invariants_ok": True,
                    **sw_work,
                }
            evidence["upgrade_and_rollback"] = {"ok": True, **steps_out}

        if args.compare_baseline:
            base_doc = json.loads(Path(args.compare_baseline).read_text(encoding="utf-8"))
            base_summary = base_doc.get("timings_summary", {})
            comp = {}
            for metric in ("restart_to_ready", "page_away_seconds", "restart_total_seconds"):
                if metric in base_summary and metric in evidence["timings_summary"]:
                    comp[metric] = compare_with_baseline(
                        evidence["timings_summary"][metric],
                        base_summary[metric],
                    )
            if comp:
                evidence["comparison"] = comp

        evidence["ok"] = True
        return evidence
    except Exception as exc:
        evidence["ok"] = False
        evidence["error"] = f"{type(exc).__name__}:{str(exc)[:300]}"
        raise
    finally:
        if args.evidence_path:
            out = Path(args.evidence_path)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        if args.summary_md_path:
            md_out = Path(args.summary_md_path)
            md_out.parent.mkdir(parents=True, exist_ok=True)
            md_out.write_text(render_markdown_summary(evidence), encoding="utf-8")
        cleanup_home_processes(
            avibe_home=avibe_home,
            python_exe=python_exe,
            repo_root=repo_root,
            runner_home=runner_home,
            tmp_dir=tmp_dir,
            manifest_path=manifest_path,
        )
        upstream.close()
        shutil.rmtree(work_dir, ignore_errors=True)


def render_markdown_summary(evidence: dict[str, Any]) -> str:
    """Render a concise closed-field Markdown summary for GitHub step summaries."""
    lines = [
        f"### Restart Prewarm Gate — `{evidence.get('label')}` (`{evidence.get('platform')}`)",
        "",
        f"- Verdict: `{'PASS' if evidence.get('ok') else 'FAIL'}`"
        + (f" (`{evidence.get('error')}`)" if evidence.get("error") else ""),
        f"- Version: `{evidence.get('expected_version')}` | Expect prewarm: `{evidence.get('expect_prewarm')}`",
    ]
    ts = evidence.get("timings_summary") or {}
    r2r = ts.get("restart_to_ready") or {}
    sup = ts.get("restart_total_seconds") or {}
    if r2r:
        lines.append(
            f"- Busy restarts ({len(evidence.get('restart_cycles') or [])}/{evidence.get('runs_requested')}): "
            f"wall ready min/med/p95/max = `{r2r.get('min_s')}/{r2r.get('median_s')}/{r2r.get('p95_s')}/{r2r.get('max_s')}s` | "
            f"supervisor total med = `{sup.get('median_s')}s` | "
            f"prewarm released = `{ts.get('prewarm_released_count')}` (median import `{ts.get('prewarm_ms_median')}ms`)"
        )
    comp = evidence.get("comparison") or {}
    if "restart_to_ready" in comp:
        c = comp["restart_to_ready"]
        cs = comp.get("restart_total_seconds") or {}
        lines.append(
            f"- Vs baseline: wall ready median `{c.get('baseline_median_s')}s` -> `{c.get('candidate_median_s')}s` "
            f"(delta `{c.get('delta_median_s'):+.3f}s`), p95 `{c.get('baseline_p95_s')}s` -> `{c.get('candidate_p95_s')}s` "
            f"(delta `{c.get('delta_p95_s'):+.3f}s`); supervisor total median "
            f"`{cs.get('baseline_median_s')}s` -> `{cs.get('candidate_median_s')}s` "
            f"(delta `{cs.get('delta_median_s'):+.3f}s`)"
        )
    sk = evidence.get("supervisor_kill_while_parked")
    if isinstance(sk, dict):
        lines.append(
            f"- Supervisor SIGKILL while parked: `{'PASS' if sk.get('ok') else 'FAIL'}` "
            f"(parked_observed=`{sk.get('parked_child_observed')}`, "
            f"parked_exit=`{sk.get('parked_child_exit_s')}s`, "
            f"next_start=`{sk.get('next_start_ready_s')}s`)"
        )
    ld = evidence.get("long_drain_over_60s")
    if isinstance(ld, dict):
        lines.append(
            f"- Drain >60s: `{'PASS' if ld.get('ok') else 'FAIL'}` "
            f"(drain=`{ld.get('drain_elapsed_s')}s`, "
            f"parked_self_exit=`{ld.get('parked_self_exit_s')}s`, "
            f"cold_fallback_ready=`{ld.get('cold_fallback_ready_s')}s`)"
        )
    return "\n".join(lines) + "\n"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Hosted restart-prewarm acceptance gate")
    parser.add_argument("--repo-root", default=str(REPO_ROOT), help="Checkout directory to execute")
    parser.add_argument("--python", default=sys.executable, help="Python executable for target checkout")
    parser.add_argument("--label", choices=sorted(ALLOWED_LABELS), default="candidate")
    parser.add_argument("--runs", type=int, default=10, help="Consecutive busy restarts (1-25)")
    parser.add_argument(
        "--drain-seconds",
        type=float,
        default=62.0,
        help="Long drain duration in seconds (>60s for production gate)",
    )
    parser.add_argument("--expect-prewarm", action="store_true", default=False)
    parser.add_argument("--no-expect-prewarm", dest="expect_prewarm", action="store_false")
    parser.add_argument("--skip-fault-scenarios", action="store_true", default=False)
    parser.add_argument("--upgrade-from-repo", default=None)
    parser.add_argument("--upgrade-from-python", default=None)
    parser.add_argument("--avault-bin", default=None, help="Path to pre-verified avault executable")
    parser.add_argument("--compare-baseline", default=None)
    parser.add_argument("--work-root", default=None)
    parser.add_argument(
        "--evidence-path",
        default=os.environ.get("EVIDENCE_PATH", ""),
        help="Path to write closed-field JSON evidence",
    )
    parser.add_argument(
        "--summary-md-path",
        default=os.environ.get("SUMMARY_MD_PATH", ""),
        help="Optional path to write a Markdown step summary",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        run_gate(args)
        return 0
    except Exception as exc:
        print(f"RESTART_PREWARM_GATE_FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
