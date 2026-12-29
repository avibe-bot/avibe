#!/usr/bin/env python3
"""Hosted macOS arm64 signed-App restart-prewarm acceptance driver for rc35 Row 7 (B).

Drives one or two REAL signed notarized macOS Avibe.app releases (e.g. rc34 baseline
and rc35 candidate) on GitHub-hosted macos-26 using the proven desktop-live-gate
isolation pattern (isolated HOME/AVIBE_HOME, file-store AVAULT_HOME, zero Keychain,
loopback-only mock Anthropic upstream):

  1. 10 consecutive busy `vibe restart` cycles via the signed App's bundled Runtime:
       - 3 concurrent mid-stream Vibey Turns
       - 1 queued `--when next` letter behind session 0's active Turn
       - 1 held `--when later` letter in session 2's inbox
       - records wall restart-to-ready, supervisor `restart_total_seconds`, and
         `page_away_seconds` (polling `/ready` every 0.1s while down)
  2. Supervisor `SIGKILL` while the new prewarmed process is parked:
       - asserts parked child never holds `service.lock` and exits fast on EOF
       - asserts 0 services, 0 UI, 0 supervisors, 0 zombies, `service.lock` unlocked,
         1 Desktop App intact
       - recovers cleanly via bundled `vibe start` with Desktop Runtime identity
  3. Drain exceeding 60 seconds (>45s `_PARK_SECONDS`):
       - asserts parked child self-exits (~45s), is reaped on supervisor resume,
         and cold fallback brings the successor up cleanly

After EVERY step (zero tolerance):
  - 1 Desktop App (`avibe-desktop`, unchanged PID), 1 service (new PID from the
    signed App's `trees.noindex/<pkg_ver>`), 1 UI, 0 supervisors, 0 zombies
  - 1 `service.lock` holder (`phase="running"`, exact PID & `avibe_version`)
  - `/api/version` (`managed_by="desktop"`, exact `current`) & `/ready`
    (`ready=True`, exact `desktop_runtime_id`)
  - nothing run twice (exact upstream hit counts, 1 result row per Turn & queued
    letter, `restart_streak=1`, exact 1 `vibe inbox read` delivery for held letter).
"""

from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass, field
import fcntl
from functools import partial
import http.cookiejar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import select
import shutil
import signal
import socket
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import uuid

import psutil

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import run_macos_desktop_live_gate as gate  # noqa: E402
from scripts import _opencode_cut_helper as oc_helper  # noqa: E402

intel_smoke = gate.intel_smoke
rc8 = gate.rc8

PORT = 5123
MID = "c-loopback-fixture"
SERVICE_PHASE_RUNNING = "running"
TOKEN_RE = re.compile(r"RGATE_TOKEN:([A-Za-z0-9_-]+)")
PREWARM_LOG_RE = re.compile(
    r"Startup phase=prewarm_released prewarm_ms=(\d+) wait_ms=(\d+)"
)
SENT_NUMBER_RE = re.compile(r"(?:Sent as [^/\s]+/|Kept for \S+ as )(\d+)")
DESKTOP_CARRY_KEYS = (
    "AVIBE_DESKTOP_RUNTIME_ID",
    "AVIBE_DESKTOP_MANAGED_RUNTIME",
    "AVIBE_DESKTOP_SHELL",
    "AVIBE_DESKTOP_RUNTIME_ROOT",
    "AVIBE_DESKTOP_BACKENDS_ROOT",
    "AVIBE_DESKTOP_NPM_CLI",
    "AVIBE_DESKTOP_APP_BUNDLE_DIR",
    "AVIBE_DESKTOP_NODE_BIN",
)


class Row7Error(RuntimeError):
    """Raised when a signed-App Row 7 invariant fails."""


def _log(msg: str) -> None:
    print(f"[row7 {time.strftime('%H:%M:%S', time.gmtime())}] {msg}", flush=True)


def _wait_for_mirror(tag: str, timeout_s: float = 900.0) -> None:
    """Wait until dl.avibe.bot/index/releases.json lists *tag* with its macOS arm64 update manifest."""
    url = "https://dl.avibe.bot/index/releases.json"
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            req = urllib.request.Request(
                url, headers={"Cache-Control": "no-cache", "User-Agent": "avibe-row7-probe"}
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            for rel in data.get("releases") or []:
                if (rel.get("tag_name") or rel.get("tag")) == tag:
                    names = {a.get("name") for a in (rel.get("assets") or []) if isinstance(a, dict)}
                    if "desktop-update-aarch64-apple-darwin.json" in names:
                        _log(f"Mirror dl.avibe.bot carries {tag}")
                        return
        except Exception as exc:
            _log(f"Waiting for mirror {tag}: {exc!r}")
        if time.monotonic() >= deadline:
            raise Row7Error(f"mirror_missing:{tag}")
        time.sleep(15.0)


@dataclass
class TokenPlan:
    token: str
    hold_on_first_hit: bool
    answer: str
    hits: int = 0
    held: threading.Event = field(default_factory=threading.Event)
    closed: threading.Event = field(default_factory=threading.Event)
    completed: threading.Event = field(default_factory=threading.Event)


class MultiTurnMockUpstream(oc_helper.OpenCodeMockMixin):
    """Thread-safe loopback Anthropic SSE upstream supporting concurrent held Turns."""

    def __init__(self, *, dummy_key: str) -> None:
        self.dummy_key = dummy_key
        self.lock = threading.Lock()
        self.plans: dict[str, TokenPlan] = {}
        self.init_opencode_plans()
        self.failed = False
        self.failure_reasons: list[str] = []
        self.total_post_messages = 0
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
                if parsed_path != "/v1/messages":
                    upstream.record_failure(f"unexpected_post:{parsed_path}")
                    self._reply_json({"error": "unexpected"}, status=400)
                    return

                if oc_helper.handle_opencode_post(self, upstream, body, default_model=MID):
                    return

                if not body.get("stream"):
                    upstream.record_failure(f"unexpected_non_stream_post:{parsed_path}")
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
                        upstream.failure_reasons.append(f"duplicate_execution:{plan.token}:hit={hit_no}")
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

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.port

    def close(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None


class LoopbackApiClient:
    """Minimal CSRF-aware loopback HTTP client with proxy disabled."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.base_url = f"http://127.0.0.1:{port}"
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(self.jar),
        )
        self._csrf: str | None = None

    def _ensure_csrf(self) -> str:
        if self._csrf:
            return self._csrf
        data = self.call("GET", "/api/csrf-token")
        tok = data.get("csrf_token")
        if not isinstance(tok, str) or not tok:
            raise Row7Error("missing_csrf_token")
        self._csrf = tok
        return tok

    def get_raw(self, path: str, timeout: float = 5.0) -> tuple[int, dict[str, Any]]:
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            headers={"Origin": self.base_url, "Host": f"127.0.0.1:{self.port}"},
            method="GET",
        )
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return resp.status, json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                body = json.loads(raw) if raw.strip() else {}
            except ValueError:
                body = {"raw": raw[:200]}
            return exc.code, body

    def call(self, method: str, path: str, payload: dict[str, Any] | None = None, timeout: float = 45.0) -> dict[str, Any]:
        headers = {"Origin": self.base_url, "Host": f"127.0.0.1:{self.port}"}
        data: bytes | None = None
        if method != "GET":
            headers["X-Vibe-CSRF-Token"] = self._ensure_csrf()
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload if payload is not None else {}).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}{path}", data=data, headers=headers, method=method
        )
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            if exc.code == 403 and method != "GET":
                self._csrf = None
                headers["X-Vibe-CSRF-Token"] = self._ensure_csrf()
                req2 = urllib.request.Request(
                    f"{self.base_url}{path}", data=data, headers=headers, method=method
                )
                with self.opener.open(req2, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    return json.loads(raw) if raw.strip() else {}
            raw = exc.read().decode("utf-8", errors="replace")
            raise Row7Error(f"http_{method}_{path}_{exc.code}:{raw[:200]}") from exc


@dataclass(frozen=True)
class CaseCensus:
    app_pids: tuple[int, ...]
    service_pids: tuple[int, ...]
    ui_pids: tuple[int, ...]
    supervisor_pids: tuple[int, ...]
    zombie_pids: tuple[int, ...]


class CaseProcessTracker:
    """Remembers live PIDs seen inside this case_root so even Zombies stay attributable."""

    def __init__(self) -> None:
        self._known_pids: set[int] = set()

    def observe(self, pid: int) -> None:
        if pid > 0:
            self._known_pids.add(pid)


def inspect_case_processes(case_root: Path, *, tracker: CaseProcessTracker | None = None) -> CaseCensus:
    cp = subprocess.run(
        ["/bin/ps", "-axo", "pid=,ppid=,stat=,command="],
        capture_output=True,
        text=True,
        check=False,
    )
    root_s = str(case_root)
    apps: list[int] = []
    services: list[int] = []
    uis: list[int] = []
    supervisors: list[int] = []
    zombies: list[int] = []
    live_case_pids: set[int] = set()
    zombie_candidates: list[tuple[int, int, str]] = []

    for line in cp.stdout.splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) < 4:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        stat, cmd = parts[2], parts[3]
        if pid == os.getpid():
            continue
        if stat.startswith("Z"):
            zombie_candidates.append((pid, ppid, cmd))
            continue
        if root_s not in cmd:
            continue
        live_case_pids.add(pid)
        if tracker is not None:
            tracker.observe(pid)
        if "/Contents/MacOS/avibe-desktop" in cmd and "WebKit" not in cmd:
            apps.append(pid)
        elif "__restart-supervisor" in cmd or "vibe.restart_supervisor" in cmd:
            supervisors.append(pid)
        elif "vibe.ui_server" in cmd:
            uis.append(pid)
        elif "vibe.log_sink" in cmd:
            continue
        elif "service_main.py" in cmd or "vibe.service_main" in cmd or re.search(r"(?:^|/)main\.py(?:\s|$)", cmd):
            services.append(pid)

    for pid, ppid, cmd in zombie_candidates:
        owned = (
            root_s in cmd
            or ppid in live_case_pids
            or (tracker is not None and pid in tracker._known_pids)
        )
        if owned:
            zombies.append(pid)

    return CaseCensus(
        app_pids=tuple(sorted(apps)),
        service_pids=tuple(sorted(services)),
        ui_pids=tuple(sorted(uis)),
        supervisor_pids=tuple(sorted(supervisors)),
        zombie_pids=tuple(sorted(zombies)),
    )


def inspect_service_lock(avibe_home: Path) -> dict[str, Any]:
    lock_path = avibe_home / "runtime" / "service.lock"
    if not lock_path.exists():
        return {"exists": False, "locked": False, "pid": None, "avibe_version": None, "phase": None}
    locked = False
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
    }


def read_pid_file(path: Path) -> int | None:
    try:
        first = path.read_text(encoding="utf-8").strip().splitlines()[0].strip()
        val = int(first)
        return val if val > 0 else None
    except (OSError, ValueError, IndexError):
        return None


def capture_desktop_carry_env(service_pid: int) -> dict[str, str]:
    """Capture desktop runtime env vars (preserving spaces like 'Application Support') via psutil."""
    env = psutil.Process(service_pid).environ()
    return {k: env[k] for k in DESKTOP_CARRY_KEYS if k in env and env[k]}


def find_bundled_python(home: Path, pkg_ver: str) -> Path:
    trees = home / "Library/Application Support/bot.avibe.desktop/runtime/trees.noindex" / pkg_ver
    matches = sorted(trees.glob("*/python/bin/python3"))
    if not matches:
        raise Row7Error(f"bundled_python_not_found:{pkg_ver}")
    return matches[0]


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
            raise Row7Error(f"timeout_waiting_for:{label}")
        time.sleep(min(interval, max(0.01, deadline - time.monotonic())))


def wait_http_ready(api: LoopbackApiClient, *, expected_runtime_id: str, timeout: float = 90.0) -> dict[str, Any]:
    last_diag: list[str] = ["none"]

    def _probe() -> dict[str, Any] | None:
        try:
            st_r, r_body = api.get_raw("/ready", timeout=3.0)
            st_h, h_body = api.get_raw("/health", timeout=3.0)
            st_v, v_body = api.get_raw("/api/version", timeout=3.0)
            last_diag[0] = (
                f"ready={st_r}:{r_body} health={st_h}:{h_body} "
                f"ver={st_v}:{v_body} exp_rt={expected_runtime_id}"
            )
            if (
                st_r == 200
                and r_body.get("ready") is True
                and r_body.get("desktop_runtime_id") == expected_runtime_id
                and st_h == 200
                and h_body.get("status") == "ok"
                and st_v == 200
                and v_body.get("managed_by") == "desktop"
                and isinstance(v_body.get("current"), str)
            ):
                return {"ready": True, "version": v_body["current"], "desktop_runtime_id": r_body["desktop_runtime_id"]}
        except Exception as exc:
            last_diag[0] = f"exc={type(exc).__name__}:{exc}"
            return None
        return None

    try:
        return wait_until(_probe, timeout=timeout, interval=0.15, label="http_ready")
    except Row7Error:
        _log(f"http_ready timeout last_probe: {last_diag[0][:500]}")
        raise


class PageAwayMonitor:
    """Polls /ready every 0.1s during a restart to record exact page downtime."""

    def __init__(self, api: LoopbackApiClient, *, expected_version: str, expected_runtime_id: str) -> None:
        self.api = api
        self.expected_version = expected_version
        self.expected_runtime_id = expected_runtime_id
        self.down_at: float | None = None
        self.up_at: float | None = None
        self.down_samples = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> "PageAwayMonitor":
        self._thread.start()
        return self

    def _run(self) -> None:
        saw_down = False
        while not self._stop.is_set():
            try:
                st_r, r_body = self.api.get_raw("/ready", timeout=1.0)
                is_up = (
                    st_r == 200
                    and r_body.get("ready") is True
                    and r_body.get("desktop_runtime_id") == self.expected_runtime_id
                )
            except Exception:
                is_up = False
            now = time.monotonic()
            if not is_up:
                self.down_samples += 1
                if self.down_at is None:
                    self.down_at = now
                saw_down = True
            elif saw_down and self.up_at is None:
                self.up_at = now
                break
            time.sleep(0.1)

    def finish(self) -> float | None:
        self._stop.set()
        self._thread.join(timeout=3.0)
        if self.down_at is not None and self.up_at is not None:
            return round(self.up_at - self.down_at, 3)
        return None


def verify_post_step_invariants(
    *,
    case_root: Path,
    avibe_home: Path,
    api: LoopbackApiClient,
    expected_app_pid: int,
    expected_version: str,
    expected_runtime_id: str,
    tracker: CaseProcessTracker,
    old_service_pid: int | None = None,
    forbidden_pids: frozenset[int] = frozenset(),
    settle_timeout: float = 20.0,
) -> dict[str, Any]:
    http = wait_http_ready(api, expected_runtime_id=expected_runtime_id, timeout=90.0)

    def _settled() -> tuple[CaseCensus, dict[str, Any], int, int] | None:
        census = inspect_case_processes(case_root, tracker=tracker)
        lock = inspect_service_lock(avibe_home)
        svc_pid = read_pid_file(avibe_home / "runtime" / "vibe.pid")
        ui_pid = read_pid_file(avibe_home / "runtime" / "vibe-ui.pid")
        if (
            census.app_pids == (expected_app_pid,)
            and len(census.service_pids) == 1
            and len(census.ui_pids) == 1
            and len(census.supervisor_pids) == 0
            and len(census.zombie_pids) == 0
            and lock["locked"] is True
            and lock["pid"] == census.service_pids[0]
            and lock["phase"] == SERVICE_PHASE_RUNNING
            and svc_pid == census.service_pids[0]
            and ui_pid == census.ui_pids[0]
        ):
            return census, lock, svc_pid, ui_pid
        return None

    try:
        census, lock, svc_pid, ui_pid = wait_until(
            _settled, timeout=settle_timeout, interval=0.15, label="post_step_settle"
        )
    except Row7Error:
        census = inspect_case_processes(case_root, tracker=tracker)
        lock = inspect_service_lock(avibe_home)
        svc_pid = read_pid_file(avibe_home / "runtime" / "vibe.pid")
        ui_pid = read_pid_file(avibe_home / "runtime" / "vibe-ui.pid")
        raise Row7Error(
            f"invariant_failed:apps={census.app_pids}(exp={expected_app_pid}) "
            f"svcs={census.service_pids} uis={census.ui_pids} "
            f"sups={census.supervisor_pids} zombies={census.zombie_pids} "
            f"lock={lock['locked']}/{lock['pid']}/{lock['phase']} pidfiles={svc_pid}/{ui_pid}"
        ) from None

    if old_service_pid is not None and svc_pid == old_service_pid:
        raise Row7Error(f"service_pid_did_not_change:{svc_pid}")
    if svc_pid in forbidden_pids:
        raise Row7Error(f"service_pid_matched_forbidden:{svc_pid}")
    if http["version"] != expected_version or lock["avibe_version"] != expected_version:
        raise Row7Error(f"version_mismatch:exp={expected_version} api={http['version']} lock={lock['avibe_version']}")

    return {
        "app_pid": expected_app_pid,
        "service_pid": svc_pid,
        "ui_pid": ui_pid,
        "app_count": len(census.app_pids),
        "service_count": len(census.service_pids),
        "ui_count": len(census.ui_pids),
        "supervisor_count": len(census.supervisor_pids),
        "zombie_count": len(census.zombie_pids),
        "lock_held_by_service": True,
        "version_ok": True,
    }


def verify_zero_runtime_leftovers(
    case_root: Path,
    avibe_home: Path,
    *,
    expected_app_pid: int,
    tracker: CaseProcessTracker,
    timeout: float = 25.0,
) -> dict[str, Any]:
    def _clean() -> bool:
        census = inspect_case_processes(case_root, tracker=tracker)
        lock = inspect_service_lock(avibe_home)
        return (
            census.app_pids == (expected_app_pid,)
            and len(census.service_pids) == 0
            and len(census.ui_pids) == 0
            and len(census.supervisor_pids) == 0
            and len(census.zombie_pids) == 0
            and lock["locked"] is False
        )

    try:
        wait_until(_clean, timeout=timeout, interval=0.15, label="zero_runtime_leftovers")
    except Row7Error:
        census = inspect_case_processes(case_root, tracker=tracker)
        lock = inspect_service_lock(avibe_home)
        raise Row7Error(
            f"leftovers_present:apps={census.app_pids} svcs={census.service_pids} uis={census.ui_pids} "
            f"sups={census.supervisor_pids} zombies={census.zombie_pids} lock={lock['locked']}"
        ) from None
    return {
        "app_count": 1,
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


def run_bundled_vibe(
    args: list[str],
    *,
    bundled_python: Path,
    cli_env: dict[str, str],
    session_id: str | None = None,
    stdin_text: str | None = None,
    timeout: float = 60.0,
) -> subprocess.CompletedProcess[str]:
    env = dict(cli_env)
    if session_id:
        env["AVIBE_SESSION_ID"] = session_id
    else:
        env.pop("AVIBE_SESSION_ID", None)
    return subprocess.run(
        [str(bundled_python), "-I", "-B", "-m", "vibe", *args],
        cwd="/",
        env=env,
        input=stdin_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def configure_loopback_route(api: LoopbackApiClient, *, upstream_port: int, dummy_key: str) -> None:
    sources = api.call("GET", "/api/models/sources").get("sources") or []
    if not sources:
        deadline = time.monotonic() + 30.0
        while True:
            try:
                api.call(
                    "POST",
                    "/api/models/sources",
                    {
                        "kind": "api_key",
                        "vendor": "anthropic",
                        "protocol": "anthropic",
                        "display_name": "Row7 Loopback",
                        "base_url": f"http://127.0.0.1:{upstream_port}",
                        "key": dummy_key,
                    },
                )
                break
            except Row7Error as exc:
                if "engine_down" in str(exc) and time.monotonic() < deadline:
                    time.sleep(2.0)
                    continue
                raise
        sources = api.call("GET", "/api/models/sources").get("sources") or []
    if len(sources) != 1:
        raise Row7Error(f"expected_single_source:{len(sources)}")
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
            raise Row7Error(f"missing_candidate_model:{MID}")
        choice = matches[0]
        fields = (
            "id", "display_name", "origin", "models_dev_id", "context_window",
            "max_output_tokens", "input_modalities", "output_modalities",
            "supports_tools", "supports_reasoning", "reasoning_efforts",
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


@dataclass
class RoundWorkload:
    sids: list[str]
    turn_plans: list[TokenPlan]
    turn_ids: list[str]
    queued_letter_plan: TokenPlan
    later_letter_token: str
    later_letter_number: int


def stage_workload(
    *,
    api: LoopbackApiClient,
    upstream: MultiTurnMockUpstream,
    avibe_home: Path,
    bundled_python: Path,
    cli_env: dict[str, str],
    project_id: str,
    round_tag: str,
) -> RoundWorkload:
    sids: list[str] = []
    for idx in range(3):
        resp = api.call(
            "POST",
            "/api/sessions",
            {
                "project_id": project_id,
                "agent_backend": "vibey",
                "agent_name": "vibey",
                "model": MID,
                "title": f"{round_tag}-s{idx}",
            },
        )
        sid = resp.get("id")
        if not isinstance(sid, str) or not sid.startswith("ses"):
            raise Row7Error(f"create_session_failed:{resp}")
        sids.append(sid)

    turn_plans: list[TokenPlan] = []
    for idx, sid in enumerate(sids):
        tok = f"{round_tag}_t{idx}_{uuid.uuid4().hex[:8]}"
        plan = upstream.register(tok, hold_on_first_hit=True)
        turn_plans.append(plan)
        resp = api.call("POST", f"/api/sessions/{sid}/messages", {"text": f"Start turn RGATE_TOKEN:{tok}"})
        if resp.get("ok") is not True or resp.get("queued"):
            raise Row7Error(f"turn_submit_failed:{sid}:{resp}")

    for idx, plan in enumerate(turn_plans):
        if not plan.held.wait(timeout=60.0):
            raise Row7Error(f"turn_never_held_upstream:{round_tag}:s{idx}")

    turn_ids: list[str] = []
    for sid in sids:
        state = api.call("GET", f"/api/sessions/{sid}/turn-state")
        if state.get("foreground") != "running" or not state.get("in_flight"):
            raise Row7Error(f"turn_not_active:{sid}:{state}")
        with ro_sqlite(avibe_home) as conn:
            rows = conn.execute(
                "SELECT id, state FROM session_turns WHERE session_id = ? ORDER BY created_at, id",
                (sid,),
            ).fetchall()
        if len(rows) != 1 or rows[0]["state"] != "active":
            raise Row7Error(f"unexpected_initial_turns:{sid}")
        turn_ids.append(str(rows[0]["id"]))

    q_tok = f"{round_tag}_next_{uuid.uuid4().hex[:8]}"
    queued_plan = upstream.register(q_tok, hold_on_first_hit=False)
    cp_next = run_bundled_vibe(
        ["send", sids[0], "--when", "next", "--no-reply"],
        bundled_python=bundled_python,
        cli_env=cli_env,
        session_id=sids[1],
        stdin_text=f"Queued letter RGATE_TOKEN:{q_tok}\n",
        timeout=30.0,
    )
    if cp_next.returncode != 0:
        raise Row7Error(f"vibe_send_next_failed:{cp_next.returncode}:{cp_next.stderr.strip()[:200]}")

    later_tok = f"{round_tag}_later_{uuid.uuid4().hex[:8]}"
    cp_later = run_bundled_vibe(
        ["send", sids[2], "--when", "later", "--no-reply"],
        bundled_python=bundled_python,
        cli_env=cli_env,
        session_id=sids[1],
        stdin_text=f"Waiting letter RGATE_TOKEN:{later_tok}\n",
        timeout=30.0,
    )
    if cp_later.returncode != 0:
        raise Row7Error(f"vibe_send_later_failed:{cp_later.returncode}:{cp_later.stderr.strip()[:200]}")
    m_num = SENT_NUMBER_RE.search(cp_later.stdout)
    if not m_num:
        raise Row7Error(f"vibe_send_later_missing_number:{cp_later.stdout.strip()[:120]}")
    later_number = int(m_num.group(1))
    with ro_sqlite(avibe_home) as conn:
        row = conn.execute(
            "SELECT held_state FROM agent_messages WHERE number = ? AND receiver_session_id = ?",
            (later_number, sids[2]),
        ).fetchone()
    if row is None or row["held_state"] != "waiting":
        raise Row7Error(f"later_letter_not_waiting:{later_number}")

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
    bundled_python: Path,
    cli_env: dict[str, str],
) -> dict[str, Any]:
    for idx, plan in enumerate(workload.turn_plans):
        if not plan.closed.wait(timeout=20.0):
            raise Row7Error(f"turn_stream_never_closed:s{idx}")
        if not plan.completed.wait(timeout=90.0):
            raise Row7Error(f"turn_never_resumed_completed:s{idx}")
    if not workload.queued_letter_plan.completed.wait(timeout=90.0):
        raise Row7Error("queued_letter_never_completed")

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

    wait_until(_all_idle, timeout=60.0, interval=0.25, label="sessions_idle")
    if upstream.failed:
        raise Row7Error(f"upstream_failed:{upstream.failure_reasons[:4]}")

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
            raise Row7Error(f"turn_count_mismatch:{sid}:exp={expected_turns} got={len(turns)}")
        if turns[0]["id"] != orig_tid or turns[0]["state"] != "terminal" or turns[0]["terminal_outcome"] != "completed":
            raise Row7Error(f"resumed_turn_mismatch:{sid}")
        if int(turns[0]["streak"]) != 1:
            raise Row7Error(f"resumed_turn_restart_streak:{sid}:{turns[0]['streak']}")
        if idx == 0 and (turns[1]["state"] != "terminal" or turns[1]["terminal_outcome"] != "completed"):
            raise Row7Error(f"queued_letter_turn_mismatch:{sid}")
        if len(results) != expected_turns:
            raise Row7Error(f"result_count_mismatch:{sid}:exp={expected_turns} got={len(results)}")
        if results[0]["turn_id"] != orig_tid or (results[0]["content_text"] or "").strip() != plan.answer:
            raise Row7Error(f"turn_result_mismatch:{sid}")
        if plan.hits != 2:
            raise Row7Error(f"turn_hits_not_two:{sid}:hits={plan.hits}")
        if idx == 0:
            if (
                results[1]["turn_id"] != turns[1]["id"]
                or (results[1]["content_text"] or "").strip() != workload.queued_letter_plan.answer
            ):
                raise Row7Error("queued_letter_result_mismatch")
            if workload.queued_letter_plan.hits != 1:
                raise Row7Error(f"queued_letter_hits_not_one:{workload.queued_letter_plan.hits}")

    with ro_sqlite(avibe_home) as conn:
        row = conn.execute(
            "SELECT held_state FROM agent_messages WHERE number = ? AND receiver_session_id = ?",
            (workload.later_letter_number, workload.sids[2]),
        ).fetchone()
    if row is None or row["held_state"] != "waiting":
        raise Row7Error(f"later_letter_lost:{workload.later_letter_number}")

    cp_r1 = run_bundled_vibe(
        ["inbox", "read"], bundled_python=bundled_python, cli_env=cli_env, session_id=workload.sids[2], timeout=30.0
    )
    if cp_r1.returncode != 0 or cp_r1.stdout.count(workload.later_letter_token) != 1:
        raise Row7Error(f"later_letter_read1_mismatch:rc={cp_r1.returncode}")

    cp_r2 = run_bundled_vibe(
        ["inbox", "read"], bundled_python=bundled_python, cli_env=cli_env, session_id=workload.sids[2], timeout=30.0
    )
    if cp_r2.returncode != 0 or workload.later_letter_token in cp_r2.stdout:
        raise Row7Error(f"later_letter_delivered_twice:rc={cp_r2.returncode}")

    return {"turns_completed_once": 3, "queued_letter_completed_once": True, "later_letter_read_once": True}


def trigger_restart_job_id(*, bundled_python: Path, cli_env: dict[str, str]) -> str:
    cp = run_bundled_vibe(["restart"], bundled_python=bundled_python, cli_env=cli_env, timeout=60.0)
    if cp.returncode != 0:
        raise Row7Error(f"vibe_restart_failed:{cp.returncode}:{cp.stderr.strip()[:200]}")
    m = re.search(r"Job ID:\s*([A-Za-z0-9_-]+)", cp.stdout)
    if not m:
        raise Row7Error(f"vibe_restart_missing_job_id:{cp.stdout.strip()[:160]}")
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
        raise Row7Error(f"restart_job_failed:{job_id}:{data.get('state')}:{data.get('error')}")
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


def wait_parked_prewarm_child(supervisor_pid: int, *, old_service_pid: int, timeout: float = 15.0) -> int:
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
                cmd = " ".join(ch.cmdline())
                if "service_main.py" in cmd or "vibe.service_main" in cmd or "main.py" in cmd:
                    return ch.pid
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return None

    return int(wait_until(_child, timeout=timeout, interval=0.02, label="parked_prewarm_child"))


def summarize(values: list[float]) -> dict[str, float]:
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


def run_signed_release(
    *,
    label: str,
    tag: str,
    expect_prewarm: bool,
    runs: int,
    drain_seconds: float,
    tmp_root: Path,
    dl_dir: Path,
    token: str | None,
) -> dict[str, Any]:
    _wait_for_mirror(tag)
    spec = gate.parse_release_tag(tag, f"invalid_tag_{label}")
    case_root = tmp_root / f"case-{label}"
    shutil.rmtree(case_root, ignore_errors=True)
    case_root.mkdir(parents=True, exist_ok=True)

    home, avibe_home, desktop_env = gate._prepare_env(case_root, seed_workbench=False)
    desktop_env.update(
        AVAULT_STORE="file",
        AVAULT_HOME=str(home / "row7-vault"),
        AVIBE_PORT=str(PORT),
    )

    with_opencode = os.environ.get("ROW7_WITH_OPENCODE", "0") == "1"
    oc_wrapper: Path | None = None
    oc_version: str | None = None
    if with_opencode:
        oc_wrapper, oc_version = oc_helper.seed_opencode_wrapper_and_permission(home)
        _log(f"[{label}] Seeded OpenCode wrapper={oc_wrapper} version={oc_version}")

    from config.v2_config import V2Config
    from core.services.settings import default_config

    cfg_path = avibe_home / "config" / "config.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    prev_avibe_home = os.environ.get("AVIBE_HOME")
    os.environ["AVIBE_HOME"] = str(avibe_home)
    try:
        cfg = default_config()
        cfg.setup_completed = True
        cfg.platforms.enabled = []
        cfg.platforms.primary = "avibe"
        cfg.ui.setup_host = "127.0.0.1"
        cfg.ui.setup_port = PORT
        cfg.save(cfg_path)
        stored = V2Config.load(cfg_path, recover=False)
        if not stored.model_hub.enabled:
            raise Row7Error("model_hub_not_enabled_in_default_config")
    finally:
        if prev_avibe_home is None:
            os.environ.pop("AVIBE_HOME", None)
        else:
            os.environ["AVIBE_HOME"] = prev_avibe_home

    intel_smoke.PORT = PORT
    rc8.PORT = PORT
    gate.PORT = PORT

    owned_pids: set[int] = set()
    ref = gate._extract_signed_app(spec, dl_dir, case_root / "Applications", token=token)
    dummy_key = f"row7-dummy-{uuid.uuid4().hex}"
    upstream = MultiTurnMockUpstream(dummy_key=dummy_key)
    api = LoopbackApiClient(PORT)
    tracker = CaseProcessTracker()

    evidence: dict[str, Any] = {
        "schema_version": 1,
        "ok": False,
        "label": label,
        "tag": tag,
        "package_version": spec.package_version,
        "desktop_version": spec.desktop_version,
        "expect_prewarm": expect_prewarm,
        "runs_requested": runs,
        "drain_seconds_requested": drain_seconds,
        "restart_cycles": [],
        "supervisor_kill_while_parked": None,
        "long_drain_over_60s": None,
        "opencode_hub_crash_lost_gateway": None,
        "timings_summary": {},
        "error": None,
    }

    try:
        upstream_port = upstream.start()
        _log(f"[{label}] Launching signed {tag} ({spec.package_version}) and hydrating...")
        proc = gate._launch_and_hydrate(ref, desktop_env, case_root, owned_pids, f"_row7_{label}")
        ps0 = gate.evaluate_single_runtime(gate._ps_case(case_root), ref["slot_prefix"], proc.pid)
        app_pid = int(ps0["app"])
        owned_pids.update((app_pid, int(ps0["service"]), int(ps0["ui"])))
        tracker.observe(app_pid)
        tracker.observe(int(ps0["service"]))
        tracker.observe(int(ps0["ui"]))

        _log(f"[{label}] Waiting for bundled avault + model-hub-engine...")
        gate._wait_ipc_dependencies(partial(gate._local_request, ipc_setup=True))

        bundled_python = find_bundled_python(home, spec.package_version)
        carry_env = capture_desktop_carry_env(int(ps0["service"]))
        if carry_env.get("AVIBE_DESKTOP_RUNTIME_ID") != ref["runtime_id"]:
            raise Row7Error(f"missing_desktop_carry_env:{sorted(carry_env.keys())}")
        cli_env = {**desktop_env, **carry_env, "LC_ALL": "C"}

        current_state = verify_post_step_invariants(
            case_root=case_root,
            avibe_home=avibe_home,
            api=api,
            expected_app_pid=app_pid,
            expected_version=spec.package_version,
            expected_runtime_id=ref["runtime_id"],
            tracker=tracker,
        )
        configure_loopback_route(api, upstream_port=upstream_port, dummy_key=dummy_key)
        project_dir = case_root / "project"
        project_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        project_id = api.call(
            "POST",
            "/api/projects",
            {"folder_path": str(project_dir), "display_name": f"Row7 {label}"},
        )["id"]

        oc_sid: str | None = None
        oc_work_dir = case_root / "oc_work"
        oc_runs: set[int] = {1, max(2, runs // 2), runs} if with_opencode else set()
        if with_opencode and oc_wrapper is not None:
            src_id = (api.call("GET", "/api/models/sources").get("sources") or [])[0]["id"]
            oc_sid = oc_helper.configure_opencode_hub_session(
                api=api,
                opencode_wrapper=oc_wrapper,
                source_id=src_id,
                stored_model=MID,
                project_dir=oc_work_dir,
                agent_name=f"row8-oc-{label}",
            )
            evidence["opencode_cli_version"] = oc_version
            evidence["opencode_runs"] = sorted(oc_runs)
            _log(f"[{label}] Configured OpenCode hub session {oc_sid} for runs {sorted(oc_runs)}; warming up...")
            oc_warm_s = oc_helper.warmup_opencode_session(api=api, upstream=upstream, oc_sid=oc_sid)
            evidence["opencode_warmup_seconds"] = oc_warm_s
            _log(f"[{label}] OpenCode session {oc_sid} warmed up in {oc_warm_s}s")

        # Scenario 1: N consecutive busy restarts
        ready_vals: list[float] = []
        sup_vals: list[float] = []
        away_vals: list[float] = []
        prewarm_ms_vals: list[int] = []

        for idx in range(1, runs + 1):
            round_tag = f"{label}_r{idx}"
            wl = stage_workload(
                api=api,
                upstream=upstream,
                avibe_home=avibe_home,
                bundled_python=bundled_python,
                cli_env=cli_env,
                project_id=project_id,
                round_tag=round_tag,
            )
            oc_stage = (
                oc_helper.stage_opencode_mid_command(
                    label=round_tag,
                    api=api,
                    upstream=upstream,
                    avibe_home=avibe_home,
                    work_dir=oc_work_dir,
                    oc_sid=oc_sid,
                    expect_checkpoint=(label == "candidate"),
                    start_timeout=120.0 if idx == 1 else 60.0,
                )
                if oc_sid and idx in oc_runs
                else None
            )
            prewarm_before = count_prewarm_released(avibe_home)
            old_pid = int(current_state["service_pid"])
            mon = PageAwayMonitor(
                api, expected_version=spec.package_version, expected_runtime_id=ref["runtime_id"]
            ).start()
            t_r = time.monotonic()
            job_id = trigger_restart_job_id(bundled_python=bundled_python, cli_env=cli_env)
            status_data = wait_restart_status(avibe_home, job_id=job_id, timeout=150.0)
            current_state = verify_post_step_invariants(
                case_root=case_root,
                avibe_home=avibe_home,
                api=api,
                expected_app_pid=app_pid,
                expected_version=spec.package_version,
                expected_runtime_id=ref["runtime_id"],
                tracker=tracker,
                old_service_pid=old_pid,
            )
            wall_s = round(time.monotonic() - t_r, 3)
            away_s = mon.finish()
            owned_pids.update((int(current_state["service_pid"]), int(current_state["ui_pid"])))

            prewarm_after = count_prewarm_released(avibe_home)
            delta = len(prewarm_after) - len(prewarm_before)
            if expect_prewarm and delta != 1:
                raise Row7Error(f"prewarm_not_released:{round_tag}:delta={delta}")
            if not expect_prewarm and delta != 0:
                raise Row7Error(f"unexpected_prewarm_on_baseline:{round_tag}:delta={delta}")
            p_ms, w_ms = prewarm_after[-1] if delta == 1 else (0, 0)
            if delta == 1:
                prewarm_ms_vals.append(p_ms)

            work_ok = verify_workload_completed_once(
                workload=wl,
                api=api,
                upstream=upstream,
                avibe_home=avibe_home,
                bundled_python=bundled_python,
                cli_env=cli_env,
            )
            oc_res = (
                oc_helper.verify_opencode_after_cut(
                    stage=oc_stage,
                    api=api,
                    upstream=upstream,
                    avibe_home=avibe_home,
                    expect_checkpoint_cleaned=(label == "candidate"),
                )
                if oc_stage is not None
                else None
            )
            durs = status_data.get("stage_durations") or status_data.get("stage_durations_seconds") or {}
            sup_total_s = round(float(durs.get("restart_total_seconds", wall_s)), 3)
            ready_vals.append(wall_s)
            sup_vals.append(sup_total_s)
            if away_s is not None:
                away_vals.append(away_s)

            evidence["restart_cycles"].append(
                {
                    "run": idx,
                    "restart_to_ready_s": wall_s,
                    "restart_total_seconds": sup_total_s,
                    "page_away_seconds": away_s,
                    "stop_service_seconds": round(float(durs.get("stop_service_seconds", 0.0)), 3),
                    "wait_service_lock_seconds": round(float(durs.get("wait_service_lock_seconds", 0.0)), 3),
                    "prewarm_released": delta == 1,
                    "prewarm_ms": p_ms,
                    "wait_ms": w_ms,
                    "invariants_ok": True,
                    **work_ok,
                    **({"opencode": oc_res} if oc_res is not None else {}),
                }
            )
            _log(
                f"[{label}] restart {idx}/{runs}: wall={wall_s:.3f}s sup={sup_total_s:.3f}s "
                f"page_away={away_s}s prewarm={delta == 1} ({p_ms}ms)"
            )

        evidence["timings_summary"] = {
            "restart_to_ready": summarize(ready_vals),
            "restart_total_seconds": summarize(sup_vals),
            "page_away_seconds": summarize(away_vals),
            "prewarm_released_count": sum(1 for c in evidence["restart_cycles"] if c["prewarm_released"]),
            "prewarm_ms_median": round(float(statistics.median(prewarm_ms_vals)), 1) if prewarm_ms_vals else 0.0,
        }

        # Scenario 2: Supervisor SIGKILL while new prewarmed process is parked
        wl_kill = stage_workload(
            api=api,
            upstream=upstream,
            avibe_home=avibe_home,
            bundled_python=bundled_python,
            cli_env=cli_env,
            project_id=project_id,
            round_tag=f"{label}_supkill",
        )
        old_pid = int(current_state["service_pid"])
        parked_pid: int | None = None
        parked_lock_clean = False
        parked_exited_s: float | None = None
        old_paused = False
        kill_t0 = 0.0
        try:
            os.kill(old_pid, signal.SIGSTOP)
            old_paused = True
            job_id = trigger_restart_job_id(bundled_python=bundled_python, cli_env=cli_env)
            sup_pid = wait_supervisor_pid(avibe_home, job_id=job_id, timeout=15.0)
            tracker.observe(sup_pid)
            if expect_prewarm:
                parked_pid = wait_parked_prewarm_child(sup_pid, old_service_pid=old_pid, timeout=15.0)
                tracker.observe(parked_pid)
                time.sleep(1.2)
                wait_until(
                    lambda: len(inspect_case_processes(case_root, tracker=tracker).ui_pids) == 0,
                    timeout=4.0,
                    interval=0.05,
                    label="ui_stopped_before_sigkill",
                )
                if not psutil.pid_exists(parked_pid) or psutil.Process(parked_pid).status() == psutil.STATUS_ZOMBIE:
                    raise Row7Error(f"parked_child_exited_prematurely:{parked_pid}")
                lock_mid = inspect_service_lock(avibe_home)
                parked_lock_clean = lock_mid["locked"] and lock_mid["pid"] == old_pid
                if not parked_lock_clean:
                    raise Row7Error(f"parked_child_touched_lock:{lock_mid}")
            else:
                wait_until(
                    lambda: len(inspect_case_processes(case_root, tracker=tracker).ui_pids) == 0,
                    timeout=4.0,
                    interval=0.05,
                    label="ui_stopped_before_sigkill_baseline",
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
                label="parked_child_exit_after_sigkill",
            )
            parked_exited_s = round(time.monotonic() - kill_t0, 3)

        zero_after_kill = verify_zero_runtime_leftovers(
            case_root, avibe_home, expected_app_pid=app_pid, tracker=tracker, timeout=25.0
        )

        t_rec = time.monotonic()
        cp_rec = run_bundled_vibe(["start"], bundled_python=bundled_python, cli_env=cli_env, timeout=120.0)
        if cp_rec.returncode != 0:
            raise Row7Error(f"recovery_start_failed:{cp_rec.returncode}:{cp_rec.stderr.strip()[:200]}")
        current_state = verify_post_step_invariants(
            case_root=case_root,
            avibe_home=avibe_home,
            api=api,
            expected_app_pid=app_pid,
            expected_version=spec.package_version,
            expected_runtime_id=ref["runtime_id"],
            tracker=tracker,
            old_service_pid=old_pid,
            forbidden_pids=frozenset({parked_pid}) if parked_pid is not None else frozenset(),
        )
        owned_pids.update((int(current_state["service_pid"]), int(current_state["ui_pid"])))
        recovery_s = round(time.monotonic() - t_rec, 3)
        kill_work_ok = verify_workload_completed_once(
            workload=wl_kill,
            api=api,
            upstream=upstream,
            avibe_home=avibe_home,
            bundled_python=bundled_python,
            cli_env=cli_env,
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
        _log(
            f"[{label}] supervisor_kill_while_parked: PASS parked_observed={parked_pid is not None} "
            f"parked_exit={parked_exited_s}s next_start={recovery_s:.3f}s"
        )

        # Scenario 3: Drain >60s (>45s _PARK_SECONDS)
        wl_drain = stage_workload(
            api=api,
            upstream=upstream,
            avibe_home=avibe_home,
            bundled_python=bundled_python,
            cli_env=cli_env,
            project_id=project_id,
            round_tag=f"{label}_longdrain",
        )
        prewarm_before_drain = count_prewarm_released(avibe_home)
        old_pid = int(current_state["service_pid"])
        drain_parked_pid: int | None = None
        parked_self_exit_s: float | None = None
        old_paused = False
        sup_paused = False
        sup_pid_drain: int | None = None
        try:
            os.kill(old_pid, signal.SIGSTOP)
            old_paused = True
            job_id = trigger_restart_job_id(bundled_python=bundled_python, cli_env=cli_env)
            sup_pid_drain = wait_supervisor_pid(avibe_home, job_id=job_id, timeout=15.0)
            tracker.observe(sup_pid_drain)
            if expect_prewarm:
                drain_parked_pid = wait_parked_prewarm_child(sup_pid_drain, old_service_pid=old_pid, timeout=15.0)
                tracker.observe(drain_parked_pid)
                time.sleep(1.2)
                wait_until(
                    lambda: len(inspect_case_processes(case_root, tracker=tracker).ui_pids) == 0,
                    timeout=4.0,
                    interval=0.05,
                    label="ui_stopped_before_long_drain",
                )
            else:
                wait_until(
                    lambda: len(inspect_case_processes(case_root, tracker=tracker).ui_pids) == 0,
                    timeout=4.0,
                    interval=0.05,
                    label="ui_stopped_before_long_drain_baseline",
                )
                time.sleep(0.5)

            drain_t0 = time.monotonic()
            os.kill(sup_pid_drain, signal.SIGSTOP)
            sup_paused = True

            # Keep old_pid alive & holding service.lock throughout the >60s drain
            # (faithful to a real >60s drain: avibe-desktop's ReadinessLoss monitor
            # must NOT see an unlocked service.lock and spawn a competing service
            # mid-drain, while the parked prewarmed child self-exits at ~45s).
            while time.monotonic() - drain_t0 < drain_seconds:
                if drain_parked_pid is not None and parked_self_exit_s is None:
                    try:
                        if psutil.Process(drain_parked_pid).status() == psutil.STATUS_ZOMBIE:
                            parked_self_exit_s = round(time.monotonic() - drain_t0, 3)
                    except psutil.NoSuchProcess:
                        parked_self_exit_s = round(time.monotonic() - drain_t0, 3)
                time.sleep(0.25)

            drain_elapsed_s = round(time.monotonic() - drain_t0, 3)
            if expect_prewarm and parked_self_exit_s is None:
                raise Row7Error(f"parked_child_did_not_self_exit:{drain_parked_pid}:{drain_elapsed_s}s")

            # Drain finishes: release old_pid so it drains cleanly on its queued SIGTERM
            # and unlocks service.lock (~0.7s), then immediately resume the supervisor.
            os.kill(old_pid, signal.SIGCONT)
            old_paused = False
            wait_until(
                lambda: not psutil.pid_exists(old_pid) or psutil.Process(old_pid).status() == psutil.STATUS_ZOMBIE,
                timeout=20.0,
                interval=0.05,
                label="old_service_exit_after_long_drain",
            )
            os.kill(sup_pid_drain, signal.SIGCONT)
            sup_paused = False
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
            case_root=case_root,
            avibe_home=avibe_home,
            api=api,
            expected_app_pid=app_pid,
            expected_version=spec.package_version,
            expected_runtime_id=ref["runtime_id"],
            tracker=tracker,
            old_service_pid=old_pid,
            forbidden_pids=frozenset({drain_parked_pid}) if drain_parked_pid is not None else frozenset(),
        )
        owned_pids.update((int(current_state["service_pid"]), int(current_state["ui_pid"])))
        cold_fallback_ready_s = round(time.monotonic() - resume_t0, 3)
        if len(count_prewarm_released(avibe_home)) != len(prewarm_before_drain):
            raise Row7Error("expected_cold_fallback_after_long_drain")
        drain_work_ok = verify_workload_completed_once(
            workload=wl_drain,
            api=api,
            upstream=upstream,
            avibe_home=avibe_home,
            bundled_python=bundled_python,
            cli_env=cli_env,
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
        _log(
            f"[{label}] long_drain_over_60s: PASS drain={drain_elapsed_s:.2f}s "
            f"parked_self_exit={parked_self_exit_s}s fallback_ready={cold_fallback_ready_s:.3f}s"
        )

        # Scenario 4 (#6932): Service SIGKILL while OpenCode through Model Hub survives mid-command.
        # On rc42, the restored poll detects the lost old Model Hub gateway on first failed retry,
        # aborts and ends the old Turn without re-running its effect, and runs the waiting follow-up
        # message to its last word through the new Model Hub gateway.
        if label == "candidate" and with_opencode and oc_sid is not None:
            crash_stage = oc_helper.stage_opencode_mid_command(
                label=f"{label}_hubcrash",
                api=api,
                upstream=upstream,
                avibe_home=avibe_home,
                work_dir=oc_work_dir,
                oc_sid=oc_sid,
                expect_checkpoint=True,
                start_timeout=90.0,
            )
            try:
                log_path = avibe_home / "logs" / "vibe_remote.log"
                log_off = log_path.stat().st_size if log_path.is_file() else 0
                old_pid = int(current_state["service_pid"])
                ui_pid_before = int(current_state["ui_pid"])
                _log(
                    f"[{label}] #6932 crash test: SIGKILL service pid={old_pid} "
                    f"(opencode pids={crash_stage.pre_cut_server_pids}, ui_pid={ui_pid_before})"
                )
                os.kill(old_pid, signal.SIGKILL)
                wait_until(
                    lambda: not psutil.pid_exists(old_pid)
                    or psutil.Process(old_pid).status() == psutil.STATUS_ZOMBIE,
                    timeout=15.0,
                    interval=0.05,
                    label="service_exit_after_sigkill_hubcrash",
                )
                surviving_after_kill = [
                    p
                    for p in crash_stage.pre_cut_server_pids
                    if psutil.pid_exists(p) and psutil.Process(p).status() != psutil.STATUS_ZOMBIE
                ]
                if not surviving_after_kill:
                    raise Row7Error("hubcrash_opencode_did_not_survive_service_sigkill")

                # Allow avibe-desktop up to 4s to auto-respawn; otherwise start cleanly via CLI.
                auto_respawned = False
                dl_auto = time.monotonic() + 4.0
                while time.monotonic() < dl_auto:
                    c_now = inspect_case_processes(case_root, tracker=tracker)
                    if any(p != old_pid for p in c_now.service_pids):
                        auto_respawned = True
                        break
                    time.sleep(0.2)
                if not auto_respawned:
                    cp_start = run_bundled_vibe(
                        ["start"], bundled_python=bundled_python, cli_env=cli_env, timeout=120.0
                    )
                    if cp_start.returncode != 0:
                        raise Row7Error(
                            f"hubcrash_start_failed:{cp_start.returncode}:{cp_start.stderr.strip()[:200]}"
                        )

                current_state = verify_post_step_invariants(
                    case_root=case_root,
                    avibe_home=avibe_home,
                    api=api,
                    expected_app_pid=app_pid,
                    expected_version=spec.package_version,
                    expected_runtime_id=ref["runtime_id"],
                    tracker=tracker,
                    old_service_pid=old_pid,
                )
                owned_pids.update((int(current_state["service_pid"]), int(current_state["ui_pid"])))
                ui_pid_after = int(current_state["ui_pid"])

                # Wait briefly for restore_active_polls() to reattach, then let the surviving bash tool finish
                # so OpenCode contacts the dead old Model Hub gateway port.
                time.sleep(2.5)
                t_rel = time.monotonic()
                crash_stage.cut_release_file.write_text("released\n", encoding="utf-8")

                if not crash_stage.queued_plan.completed.wait(timeout=120.0):
                    st_dbg = api.call("GET", f"/api/sessions/{oc_sid}/turn-state")
                    raise Row7Error(
                        f"hubcrash_queued_timeout:state={st_dbg} "
                        f"cut_hits={crash_stage.cut_plan.tool_call_hits}/{crash_stage.cut_plan.final_answer_hits} "
                        f"q_hits={crash_stage.queued_plan.tool_call_hits}/{crash_stage.queued_plan.final_answer_hits}"
                    )
                settle_s = round(time.monotonic() - t_rel, 3)

                def _oc_idle() -> bool:
                    st = api.call("GET", f"/api/sessions/{oc_sid}/turn-state")
                    return (
                        st.get("foreground") == "idle"
                        and st.get("in_flight") is False
                        and st.get("pending_input_count") == 0
                    )

                wait_until(_oc_idle, timeout=60.0, interval=0.25, label="hubcrash_oc_idle")
                if upstream.failed:
                    raise Row7Error(f"hubcrash_upstream_failed:{upstream.failure_reasons[:4]}")

                cut_eff = [
                    ln
                    for ln in crash_stage.cut_effect_file.read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]
                q_eff = [
                    ln
                    for ln in crash_stage.queued_effect_file.read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]
                if len(cut_eff) != 1 or crash_stage.cut_plan.tool_call_hits != 1 or crash_stage.cut_plan.final_answer_hits != 0:
                    raise Row7Error(
                        f"hubcrash_cut_mismatch:eff={len(cut_eff)} hits={crash_stage.cut_plan.tool_call_hits}/{crash_stage.cut_plan.final_answer_hits}"
                    )
                if len(q_eff) != 1 or crash_stage.queued_plan.tool_call_hits != 1 or crash_stage.queued_plan.final_answer_hits != 1:
                    raise Row7Error(
                        f"hubcrash_queued_mismatch:eff={len(q_eff)} hits={crash_stage.queued_plan.tool_call_hits}/{crash_stage.queued_plan.final_answer_hits}"
                    )

                with ro_sqlite(avibe_home) as conn:
                    cut_row = conn.execute(
                        "SELECT state, terminal_outcome FROM session_turns WHERE id = ?",
                        (crash_stage.cut_turn_id,),
                    ).fetchone()
                    active_polls = int(
                        conn.execute(
                            "SELECT count(*) FROM runtime_records WHERE record_type = 'active_poll'"
                        ).fetchone()[0]
                    )
                    rem_ckpt = int(
                        conn.execute(
                            "SELECT count(*) FROM runtime_records "
                            "WHERE record_type = 'turn_resume_checkpoint' AND record_key = ?",
                            (crash_stage.cut_turn_id,),
                        ).fetchone()[0]
                    )
                    q_res = conn.execute(
                        "SELECT content_text FROM messages "
                        "WHERE session_id = ? AND type = 'result' AND content_text LIKE ?",
                        (oc_sid, f"%{crash_stage.queued_plan.answer}%"),
                    ).fetchall()
                if cut_row is None or cut_row["state"] != "terminal":
                    raise Row7Error(f"hubcrash_cut_not_terminal:{dict(cut_row) if cut_row else None}")
                if active_polls != 0 or rem_ckpt != 0 or len(q_res) != 1:
                    raise Row7Error(
                        f"hubcrash_db_mismatch:active_polls={active_polls} rem_ckpt={rem_ckpt} q_res={len(q_res)}"
                    )

                new_log = ""
                if log_path.is_file():
                    with log_path.open("rb") as fh:
                        fh.seek(min(log_off, log_path.stat().st_size))
                        new_log = fh.read().decode("utf-8", errors="replace")
                lost_gw_logged = "asks the Model Hub gateway of an earlier start; ending its turn" in new_log
                if not lost_gw_logged:
                    raise Row7Error("hubcrash_missing_lost_gateway_log")

                evidence["opencode_hub_crash_lost_gateway"] = {
                    "ok": True,
                    "opencode_pids_survived_sigkill": surviving_after_kill,
                    "auto_respawned_by_desktop": auto_respawned,
                    "ui_pid_before": ui_pid_before,
                    "ui_pid_after": ui_pid_after,
                    "ui_pid_kept": ui_pid_before == ui_pid_after,
                    "release_to_queued_complete_s": settle_s,
                    "lost_gateway_logged": lost_gw_logged,
                    "cut_turn_id": crash_stage.cut_turn_id,
                    "cut_terminal_outcome": str(cut_row["terminal_outcome"]),
                    "cut_effect_count": len(cut_eff),
                    "cut_prompt_hits": crash_stage.cut_plan.tool_call_hits,
                    "cut_final_hits": crash_stage.cut_plan.final_answer_hits,
                    "queued_effect_count": len(q_eff),
                    "queued_answer_count": len(q_res),
                    "active_polls_after": active_polls,
                    "checkpoint_remaining": rem_ckpt,
                }
                _log(
                    f"[{label}] #6932 opencode_hub_crash_lost_gateway: PASS "
                    f"survived_pids={surviving_after_kill} settle={settle_s:.3f}s "
                    f"cut_outcome={cut_row['terminal_outcome']} ui_pid_kept={ui_pid_before == ui_pid_after}"
                )
            finally:
                try:
                    crash_stage.cut_release_file.write_text("released\n", encoding="utf-8")
                except OSError:
                    pass

        evidence["ok"] = True
        return evidence
    except Exception as exc:
        evidence["error"] = f"{type(exc).__name__}:{str(exc)[:240]}"
        _log(f"[{label}] FAILED: {evidence['error']}")
        for log_name in ("vibe_remote.log", "service_stderr.log", "vibe_ui.log"):
            lp = avibe_home / "logs" / log_name
            if lp.is_file():
                lines = lp.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]
                safe_tail = "\n".join(ln.replace(dummy_key, "<redacted>") for ln in lines)
                _log(f"[{label}] --- tail {log_name} ---\n{safe_tail}")
        raise
    finally:
        upstream.close()
        gate._cleanup_rollback_row(
            f"row7_{label}", case_root, home, [ref["manifest"]], desktop_env, owned_pids
        )


def _compare(cand: dict[str, Any], base: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in ("restart_to_ready", "restart_total_seconds", "page_away_seconds"):
        c_s = (cand.get("timings_summary") or {}).get(key)
        b_s = (base.get("timings_summary") or {}).get(key)
        if c_s and b_s:
            out[key] = {
                "baseline_median_s": b_s["median_s"],
                "candidate_median_s": c_s["median_s"],
                "delta_median_s": round(c_s["median_s"] - b_s["median_s"], 3),
                "baseline_p95_s": b_s["p95_s"],
                "candidate_p95_s": c_s["p95_s"],
                "delta_p95_s": round(c_s["p95_s"] - b_s["p95_s"], 3),
            }
    return out


def main() -> int:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    baseline_tag = os.environ.get("ROW7_BASELINE_TAG", "").strip()
    candidate_tag = os.environ.get("ROW7_CANDIDATE_TAG", "").strip()
    runs = int(os.environ.get("ROW7_RUNS", "10"))
    drain_seconds = float(os.environ.get("ROW7_DRAIN_SECONDS", "62"))
    evidence_dir = Path(os.environ.get("ROW7_EVIDENCE_DIR", str(Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "row7-evidence")))
    evidence_dir.mkdir(parents=True, exist_ok=True)

    tmp_root = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "row7-signed-restart"
    shutil.rmtree(tmp_root, ignore_errors=True)
    dl_dir = tmp_root / "dl"
    dl_dir.mkdir(parents=True, exist_ok=True)

    summary: dict[str, Any] = {
        "schema_version": 1,
        "ok": False,
        "baseline": None,
        "candidate": None,
        "comparison": None,
    }
    try:
        if baseline_tag:
            summary["baseline"] = run_signed_release(
                label="baseline",
                tag=baseline_tag,
                expect_prewarm=os.environ.get("ROW7_BASELINE_EXPECT_PREWARM", "0") == "1",
                runs=runs,
                drain_seconds=drain_seconds,
                tmp_root=tmp_root,
                dl_dir=dl_dir,
                token=token,
            )
        if candidate_tag:
            summary["candidate"] = run_signed_release(
                label="candidate",
                tag=candidate_tag,
                expect_prewarm=True,
                runs=runs,
                drain_seconds=drain_seconds,
                tmp_root=tmp_root,
                dl_dir=dl_dir,
                token=token,
            )
        if summary["baseline"] and summary["candidate"]:
            summary["comparison"] = _compare(summary["candidate"], summary["baseline"])
        summary["ok"] = True
        return 0
    except Exception as exc:
        summary["error"] = f"{type(exc).__name__}:{str(exc)[:240]}"
        return 1
    finally:
        out_json = evidence_dir / "row7-signed-restart.json"
        out_json.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(json.dumps(summary, indent=2, sort_keys=True), flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
