"""Run desktop_main_flow_smoke (DSMOKE-001..005) against the real Avibe Runtime.

Works on both hosted macOS (WKWebView) and hosted Windows (WebView2):
- Assembles an ephemeral test-only copy of `desktop/` (reusing `CARGO_TARGET_DIR`)
  that mounts `tests/dsmoke/` as a real main-thread executable (`dsmoke_runner`)
  so it drives shipped `lib.rs` and `updater.rs` internals directly on the
  process main thread with zero test-only exports in production `src/`.
- Redirects all user/app/WebView2/Runtime state into a disposable temp root.
- Starts the real shipped Avibe Python Runtime (`vibe.ui_server` serving built
  `ui/dist` and `main.py` Controller + ClaudeAgent), substituting ONLY the
  external model CLI via `dsmoke_fake_claude` (a native executable on both
  macOS and Windows).
- Enforces zero non-loopback network egress via `loopback_guard_site`.
- Verifies every named case (DSMOKE-001..004 + -neg controls, and on macOS the
  in-app Vault's DSMOKE-005 pair), zero egress violations, and exit code 0.
"""

from __future__ import annotations

import argparse
from contextlib import suppress
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from textwrap import dedent

REQUIRED_CASE_IDS: tuple[str, ...] = (
    "DSMOKE-001-neg",
    "DSMOKE-001",
    "DSMOKE-002-neg",
    "DSMOKE-002",
    "DSMOKE-003-neg",
    "DSMOKE-003",
    "DSMOKE-004-neg",
    "DSMOKE-004",
)
# macOS only: the in-app Vault's sandbox frame under the shell's navigation
# rule. No other shell advertises the in-app Vault.
MACOS_CASE_IDS: tuple[str, ...] = (
    "DSMOKE-005",
    "DSMOKE-005-neg",
)


# The Workbench's own wording for each way loading the pinned sandbox can fail,
# by catalog key (ui/src/i18n/en.json, `errors`).
_UNREACHABLE_KEYS = ("sandbox_unreachable", "sandbox_offline")
_UNPROMOTED_KEYS = ("sandbox_integrity_failed", "sandbox_build_mismatch")


def load_vault_messages(repo_root: Path) -> dict[str, str]:
    catalog = json.loads((repo_root / "ui/src/i18n/en.json").read_text(encoding="utf-8"))
    return {key: catalog["errors"][key] for key in _UNREACHABLE_KEYS + _UNPROMOTED_KEYS}


def vault_failure_cause(detail: dict, messages: dict[str, str]) -> str:
    """One line saying which of three things a failed DSMOKE-005 is.

    DSMOKE-005 reads the production sandbox origin, so an outage there or a pin
    the origin does not serve yet must not read as the shell bug it guards.
    The shell refusing the frame is decided first: it is the only cause the
    case was written for, and the shell's own refusal list proves it.
    """
    refused = [item.get("url") for item in detail.get("sandbox_navigations_refused") or [] if isinstance(item, dict)]
    if refused:
        return f"frame refused by the shell: its navigation rule cancelled {refused[0]}"
    panel = detail.get("panel_error") or ""
    probe = detail.get("origin_probe") or {}
    status = probe.get("status")
    target = probe.get("url") or "https://sandbox.avibe.bot"
    if probe.get("error") and probe.get("url"):
        return f"origin unreachable: {target} did not answer ({probe['error']})"
    if isinstance(status, int) and status >= 500:
        return f"origin unreachable: {target} answered HTTP {status}"
    if any(messages[key] in panel for key in _UNREACHABLE_KEYS):
        return f"origin unreachable: the Workbench could not download the pinned release (probe: {probe})"
    if isinstance(status, int) and status != 200:
        return f"pin not yet promoted: {target} answered HTTP {status}, so the UI pin is ahead of what vault-sandbox serves"
    if any(messages[key] in panel for key in _UNPROMOTED_KEYS):
        return f"pin not yet promoted: the served release does not match the UI pin (missing file or hash mismatch; probe: {probe})"
    return (
        f"unclassified: the shell refused nothing and the origin answered {status}; panel: {panel or 'no error shown'}"
    )


def required_case_ids(*, is_macos: bool | None = None) -> tuple[str, ...]:
    macos = (sys.platform == "darwin") if is_macos is None else is_macos
    return REQUIRED_CASE_IDS + (MACOS_CASE_IDS if macos else ())


_WINDOWS_SYSTEM_KEYS = (
    "PATH",
    "Path",
    "PATHEXT",
    "SYSTEMROOT",
    "SystemRoot",
    "WINDIR",
    "windir",
    "COMSPEC",
    "ComSpec",
    "PROGRAMFILES",
    "ProgramFiles",
    "PROGRAMFILES(X86)",
    "ProgramFiles(x86)",
    "COMMONPROGRAMFILES",
    "CommonProgramFiles",
    "PROCESSOR_ARCHITECTURE",
    "NUMBER_OF_PROCESSORS",
    "OS",
    "COMPUTERNAME",
    "SYSTEMDRIVE",
    "SystemDrive",
)

_POSIX_SYSTEM_KEYS = (
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "__CF_USER_TEXT_ENCODING",
)


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def build_isolated_env(root: Path, fixtures: Path, *, is_windows: bool | None = None) -> dict[str, str]:
    windows = (sys.platform == "win32") if is_windows is None else is_windows
    keep_keys = _WINDOWS_SYSTEM_KEYS if windows else _POSIX_SYSTEM_KEYS
    env = {key: os.environ[key] for key in keep_keys if key in os.environ}

    subdirs = {
        "HOME": "home",
        "USERPROFILE": "home",
        "XDG_CONFIG_HOME": "config",
        "XDG_CACHE_HOME": "cache",
        "XDG_DATA_HOME": "data",
        "APPDATA": "appdata",
        "LOCALAPPDATA": "localappdata",
        "TMPDIR": "tmp",
        "TMP": "tmp",
        "TEMP": "tmp",
        "AVIBE_HOME": "avibe-home",
        "AVIBE_COMPUTER_USE_STATE_DIR": "native-state",
        "WEBVIEW2_USER_DATA_FOLDER": "webview2",
    }
    for key, name in subdirs.items():
        path = root / name
        path.mkdir(parents=True, exist_ok=True)
        env[key] = str(path)

    env["AVIBE_DSMOKE_ROOT"] = str(root)
    env["AVIBE_DSMOKE_UPDATER_FIXTURES"] = str(fixtures.resolve())
    return env


def read_egress_violations(egress_log: Path) -> list[dict]:
    if not egress_log.is_file():
        return []
    violations: list[dict] = []
    for raw in egress_log.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            violations.append({"raw": line})
        else:
            violations.append(item if isinstance(item, dict) else {"value": item})
    return violations


def verify_smoke_output(
    output: str,
    returncode: int,
    egress_violations: list[dict] | None = None,
    required: tuple[str, ...] = REQUIRED_CASE_IDS,
    vault_messages: dict[str, str] | None = None,
) -> tuple[bool, list[str], dict[str, dict]]:
    results: dict[str, dict] = {}
    summary_all_ok: bool | None = None
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        case_id = payload.get("id")
        if isinstance(case_id, str) and case_id in required:
            results[case_id] = payload
        elif payload.get("event") == "summary" and isinstance(payload.get("all_ok"), bool):
            summary_all_ok = payload["all_ok"]

    errors: list[str] = []
    if returncode != 0:
        errors.append(f"process exited with code {returncode}")
    for case_id in required:
        record = results.get(case_id)
        if record is None:
            errors.append(f"missing required case result: {case_id}")
        elif record.get("ok") is not True:
            detail = record.get("detail")
            if case_id == "DSMOKE-005" and vault_messages is not None and isinstance(detail, dict):
                errors.append(f"case DSMOKE-005 failed: {vault_failure_cause(detail, vault_messages)}")
            errors.append(f"case {case_id} failed: {detail}")
    if summary_all_ok is not True:
        errors.append(f"missing or non-true summary event (all_ok={summary_all_ok!r})")
    if egress_violations:
        errors.append(f"non-loopback egress violations detected: {egress_violations[:5]}")
    return len(errors) == 0, errors, results


def _terminate_proc(proc: subprocess.Popen[bytes] | subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    if os.name == "posix":
        with suppress(OSError):
            os.killpg(proc.pid, signal.SIGTERM)
    else:
        with suppress(OSError):
            proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            with suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL)
        else:
            with suppress(OSError):
                proc.kill()
        with suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=3)


# Setup bound (not a speed assertion) for seeding a fresh Avibe home through all
# Alembic migrations in a cold child Python process. Hosted Windows runners take
# 27-53 s (median 37 s) around this step; 120 s provides >2x headroom over the
# observed tail while still failing closed on a genuine hang.
SEED_STATE_TIMEOUT_SECONDS: float = 120.0
# Leave time for the watchdog to write to the captured pipe before the parent kills the child.
_SEED_DUMP_MARGIN_SECONDS = 15


def _seed_output_tail(output: bytes | str | None) -> str:
    tail = (output or "")[-16384:]
    return tail.decode("utf-8", errors="replace") if isinstance(tail, bytes) else tail or "<empty>"


class IsolatedDesktopRuntime:
    """Manages one real isolated Avibe Runtime (vibe.ui_server + main.py)."""

    def __init__(
        self,
        *,
        root: Path,
        repo_root: Path,
        runtime_python: Path,
        fake_claude_exe: Path,
        base_env: dict[str, str],
    ) -> None:
        self.root = root
        self.repo_root = repo_root.resolve()
        # Preserve symlinked venv interpreter paths (macOS `.venv/bin/python`
        # symlinks to the framework python3; `.resolve()` escapes the venv).
        self.runtime_python = Path(os.path.abspath(runtime_python))
        self.fake_claude_exe = fake_claude_exe.resolve()
        self.base_env = base_env
        self.avibe_home = Path(base_env["AVIBE_HOME"])
        self.work_dir = root / "workspace"
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.fake_claude_state_dir = root / "fake-claude-state"
        self.fake_claude_state_dir.mkdir(parents=True, exist_ok=True)
        self.egress_log = root / "egress.jsonl"
        self.ui_port = _free_loopback_port()
        self.origin = f"http://127.0.0.1:{self.ui_port}"
        self._sock_dir: tempfile.TemporaryDirectory[str] | None = None
        self.dispatch_socket: Path | None = None
        if os.name == "posix":
            self._sock_dir = tempfile.TemporaryDirectory(prefix="avibe-ds-", dir="/tmp")
            self.dispatch_socket = Path(self._sock_dir.name) / "d.sock"
        self._procs: list[subprocess.Popen[bytes]] = []
        self._logs: list[object] = []
        self._ctrl_server: ThreadingHTTPServer | None = None
        self.control_url: str = ""
        self._controller_started = False
        self.seed_elapsed_seconds: float | None = None
        self._lock = threading.Lock()
        self.set_agent_mode("reply")

    def set_agent_mode(self, mode: str) -> None:
        if mode not in ("reply", "error"):
            raise ValueError(f"unsupported mode: {mode!r}")
        (self.fake_claude_state_dir / "mode.json").write_text(
            json.dumps({"mode": mode}),
            encoding="utf-8",
        )

    def _runtime_env(self, role_tag: str) -> dict[str, str]:
        loopback_guard = self.repo_root / "tests" / "e2e" / "drivers" / "loopback_guard_site"
        env = dict(self.base_env)
        env.update(
            {
                "PYTHONPATH": f"{loopback_guard}{os.pathsep}{self.repo_root}",
                "AVIBE_LOOPBACK_GUARD_LOG": str(self.egress_log),
                "AVIBE_LOOPBACK_GUARD_TAG": f"dsmoke:{role_tag}",
                "AVIBE_SCOPE_NATIVE_INVENTORY": "1",
                "AVIBE_FAKE_CLAUDE_STATE_DIR": str(self.fake_claude_state_dir),
                "AVIBE_FAKE_CLAUDE_VIBE": json.dumps([str(self.runtime_python), "-m", "vibe"]),
                "AVIBE_MODELS_DEV_URL": f"{self.control_url}/fixtures/models-dev.json",
                "AVIBE_BACKEND_MODEL_CATALOG_URL": f"{self.control_url}/fixtures/backend-models.json",
                "AVIBE_UPDATE_METADATA_URL": f"{self.control_url}/fixtures/pypi-avibe-os.json",
                "AVIBE_RELEASE_INDEX_URL": f"{self.control_url}/fixtures/releases.json",
                "VIBE_MODEL_HUB_ENGINE_OFFLINE": "1",
                "VIBE_SHOW_RUNTIME_OFFLINE": "1",
                "VIBE_TMUX_OFFLINE": "1",
                "VIBE_GIT_OFFLINE": "1",
                "VIBE_STARTUP_DEPENDENCY_RECONCILE": "0",
                "VIBE_INSTALL_SKIP_ASKILL": "1",
                "VIBE_ASKILL_AUTO_UPDATE": "0",
                "VIBE_DISABLE_STDOUT_LOGGING": "1",
                "npm_config_offline": "true",
                "HTTP_PROXY": "",
                "HTTPS_PROXY": "",
                "ALL_PROXY": "",
                "NO_PROXY": "127.0.0.1,::1,localhost",
                "no_proxy": "127.0.0.1,::1,localhost",
            }
        )
        if self.dispatch_socket is not None:
            env["VIBE_INTERNAL_DISPATCH_SOCKET"] = str(self.dispatch_socket)
        return env

    def _start_control_server(self) -> None:
        runtime = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args) -> None:
                pass

            def _send_json(self, status: int, payload: dict) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                if self.path.startswith("/fixtures/"):
                    if "releases.json" in self.path:
                        self._send_json(200, {"schema_version": 1, "repository": "avibe-bot/avibe", "releases": []})
                    elif "backend-models.json" in self.path:
                        catalog_path = runtime.repo_root / "vibe" / "data" / "backend_models.json"
                        data = json.loads(catalog_path.read_text(encoding="utf-8")) if catalog_path.is_file() else {}
                        self._send_json(200, data)
                    elif "pypi" in self.path:
                        self._send_json(200, {"info": {"version": "0.1.0"}, "releases": {}})
                    else:
                        self._send_json(200, {})
                    return
                self._send_json(404, {"error": "not_found"})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                payload = json.loads(raw.decode("utf-8") or "{}")
                if self.path == "/start-controller":
                    try:
                        runtime.start_controller_and_wait_ready()
                        self._send_json(200, {"ok": True})
                    except Exception as exc:
                        self._send_json(500, {"ok": False, "error": str(exc)})
                    return
                if self.path == "/agent-mode":
                    mode = str(payload.get("mode", "reply"))
                    try:
                        runtime.set_agent_mode(mode)
                        self._send_json(200, {"ok": True, "mode": mode})
                    except Exception as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                    return
                self._send_json(404, {"error": "not_found"})

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._ctrl_server = server
        self.control_url = f"http://127.0.0.1:{server.server_port}"
        threading.Thread(target=server.serve_forever, daemon=True).start()

    def _run_seed_program(self, program: str, args: list[str], *, limit: float, margin: float) -> subprocess.CompletedProcess[str]:
        relative_delay = limit - margin
        watchdog = dedent("""\
            import faulthandler, sys, time
            relative = float(sys.argv.pop())
            remaining = float(sys.argv.pop()) - time.monotonic()
            # Prefer the launch deadline; fall back if the interpreters' clock origins disagree.
            delay = remaining if 0.001 <= remaining <= relative else relative
            faulthandler.dump_traceback_later(delay, exit=False)
        """)
        code = watchdog + program + "\nfaulthandler.cancel_dump_traceback_later()"
        env = self._runtime_env("seed")
        dump_at = time.monotonic() + relative_delay
        return subprocess.run(
            [str(self.runtime_python), "-c", code, *args, str(dump_at), str(relative_delay)],
            cwd=str(self.repo_root), env=env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, errors="replace", timeout=limit, check=False,
        )

    def _check_seed_watchdog(self) -> None:
        started = time.monotonic()
        program = "def _dsmoke_seed_sleep():\n    time.sleep(3)\n_dsmoke_seed_sleep()"
        try:
            res = self._run_seed_program(program, [], limit=1.5, margin=1.0)
        except subprocess.TimeoutExpired as exc:
            stderr = _seed_output_tail(exc.stderr)
            if 'in _dsmoke_seed_sleep' in stderr:
                result = "ok"
            else:
                result = f"NOT WORKING: stdout={_seed_output_tail(exc.stdout)!r} stderr={stderr!r}"
        except Exception as exc:
            result = f"NOT WORKING: {exc!r}"
        else:
            result = f"NOT WORKING: rc={res.returncode} stdout={_seed_output_tail(res.stdout)!r} stderr={_seed_output_tail(res.stderr)!r}"
        print(f"dsmoke seed watchdog self-check: {result} ({(time.monotonic()-started)*1000:.0f} ms)", flush=True)

    def _seed_config_and_state(self) -> None:
        ui_dist = self.repo_root / "ui" / "dist"
        if not (ui_dist / "index.html").is_file():
            raise RuntimeError(f"built Workbench ui/dist/index.html missing at {ui_dist}")
        config_dir = self.avibe_home / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        config_payload = {
            "mode": "self_host",
            "version": "v2",
            "setup_completed": True,
            "runtime": {
                "default_cwd": str(self.work_dir),
                "log_level": "INFO",
            },
            "ui": {
                "setup_host": "127.0.0.1",
                "setup_port": self.ui_port,
                "auto_open_browser": False,
                "open_browser": False,
            },
            "update": {
                "auto_update": False,
                "check_interval_minutes": 0,
            },
            "model_hub": {"enabled": False},
            "agents": {
                "default_backend": "claude",
                "claude": {
                    "enabled": True,
                    "cli_path": str(self.fake_claude_exe),
                    "default_model": "claude-smoke",
                    "permission_mode": "bypassPermissions",
                },
                "vibey": {"enabled": False},
                "codex": {"enabled": False},
                "opencode": {"enabled": False},
                "antigravity": {"enabled": False},
            },
            "remote_access": {
                "vibe_cloud": {
                    "enabled": False,
                    "auto_recovery": False,
                }
            },
        }
        config_path = config_dir / "config.json"
        config_path.write_text(json.dumps(config_payload, indent=2), encoding="utf-8")
        if os.name == "posix":
            os.chmod(config_path, 0o600)

        seed_code = dedent("""\
            started, cpu = time.monotonic(), time.process_time()
            def stage(name):
                print(f'dsmoke seed stage: {name} wall_s={time.monotonic()-started:.3f} '
                      f'cpu_s={time.process_time()-cpu:.3f}', file=sys.stderr, flush=True)

            stage('importing seed modules')
            from core.vibe_agents import VibeAgentStore
            from storage import projects_service
            from storage.db import get_cached_sqlite_engine
            stage('constructing store')
            store = VibeAgentStore(track_changes=False)
            stage('store constructed')
            store.ensure_builtin_default_agents(['claude'])
            stage('agents ensured')
            store.set_default_agent_name('claude')
            stage('default set')
            store.close()
            stage('store closed')
            engine = get_cached_sqlite_engine()
            stage('engine obtained')
            with engine.begin() as conn:
                projects_service.create_project(conn, sys.argv[1], display_name='Smoke Workspace')
            stage('project created')
        """)
        self._check_seed_watchdog()
        seed_started = time.monotonic()
        try:
            res = self._run_seed_program(
                seed_code, [str(self.work_dir)], limit=SEED_STATE_TIMEOUT_SECONDS, margin=_SEED_DUMP_MARGIN_SECONDS,
            )
        except subprocess.TimeoutExpired as exc:
            elapsed = time.monotonic() - seed_started
            self.seed_elapsed_seconds = elapsed
            print(
                f"dsmoke seed: timed out after {elapsed:.2f}s (limit={SEED_STATE_TIMEOUT_SECONDS:.0f}s)",
                flush=True,
            )
            print(f"dsmoke seed stdout tail:\n{_seed_output_tail(exc.stdout)}", flush=True)
            print(f"dsmoke seed stderr tail:\n{_seed_output_tail(exc.stderr)}", flush=True)
            raise
        elapsed = time.monotonic() - seed_started
        self.seed_elapsed_seconds = elapsed
        print(
            f"dsmoke seed: {elapsed:.2f}s (rc={res.returncode}, limit={SEED_STATE_TIMEOUT_SECONDS:.0f}s)",
            flush=True,
        )
        if res.returncode != 0:
            raise RuntimeError(f"failed to seed runtime state: {res.stderr.strip() or res.stdout.strip()}")
        for line in res.stderr.splitlines():
            if line.startswith("dsmoke seed stage: "):
                print(line, flush=True)

    def _spawn(self, argv: list[str], role_tag: str) -> subprocess.Popen[bytes]:
        log_path = self.root / f"runtime-{role_tag}.log"
        handle = log_path.open("ab")
        self._logs.append(handle)
        kwargs: dict = {}
        if os.name == "posix":
            kwargs["start_new_session"] = True
        proc = subprocess.Popen(
            argv,
            cwd=str(self.repo_root),
            env=self._runtime_env(role_tag),
            stdin=subprocess.DEVNULL,
            stdout=handle,
            stderr=subprocess.STDOUT,
            **kwargs,
        )
        self._procs.append(proc)
        return proc

    def _probe_ready(self) -> tuple[int | None, bytes]:
        try:
            conn = http.client.HTTPConnection("127.0.0.1", self.ui_port, timeout=2)
            try:
                conn.request("GET", "/ready")
                resp = conn.getresponse()
                return resp.status, resp.read()
            finally:
                conn.close()
        except Exception:
            return None, b""

    def start_ui_only(self) -> None:
        self._start_control_server()
        self._seed_config_and_state()
        self._spawn(
            [
                str(self.runtime_python),
                "-c",
                f"from vibe.ui_server import run_ui_server; run_ui_server('127.0.0.1', {self.ui_port})",
            ],
            "ui_server",
        )
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            for proc in self._procs:
                if proc.poll() is not None:
                    raise RuntimeError(f"ui_server exited prematurely (code={proc.returncode})")
            status, _ = self._probe_ready()
            if status == 503:
                return
            time.sleep(0.15)
        raise RuntimeError("real vibe.ui_server did not answer 503 on /ready within 30s")

    def start_controller_and_wait_ready(self) -> None:
        with self._lock:
            if not self._controller_started:
                self._controller_started = True
                # Keep `main.py` unmodified while preventing macOS session
                # diagnostics from running its background `api.github.com` DNS
                # probe inside the hermetic loopback-only smoke environment.
                bootstrap_controller = (
                    "import runpy, sys; "
                    "import vibe.macos_session_diagnostics as d; "
                    "d.MacOSSessionProbe.capture_dns = lambda self: d.DnsProbeState('unknown', 'offline'); "
                    "runpy.run_path(sys.argv[1], run_name='__main__')"
                )
                self._spawn(
                    [str(self.runtime_python), "-c", bootstrap_controller, str(self.repo_root / "main.py")],
                    "controller",
                )
        deadline = time.monotonic() + 45.0
        last = ""
        while time.monotonic() < deadline:
            for proc in self._procs:
                if proc.poll() is not None:
                    raise RuntimeError(f"runtime child exited prematurely (pid={proc.pid}, code={proc.returncode})")
            status, body = self._probe_ready()
            if status == 200 and b'"ready":true' in body.replace(b" ", b""):
                return
            last = f"status={status} body={body[:160]!r}"
            time.sleep(0.15)
        raise RuntimeError(f"real Avibe Runtime did not reach /ready 200 within 45s ({last})")

    def dump_logs(self) -> str:
        chunks: list[str] = []
        for name in ("runtime-ui_server.log", "runtime-controller.log"):
            p = self.root / name
            if p.is_file():
                text = p.read_text(encoding="utf-8", errors="replace")
                tail = "\n".join(text.splitlines()[-40:])
                if tail.strip():
                    chunks.append(f"--- {name} (tail) ---\n{tail}")
        return "\n".join(chunks)

    def stop(self) -> None:
        if self._ctrl_server is not None:
            with suppress(Exception):
                self._ctrl_server.shutdown()
                self._ctrl_server.server_close()
            self._ctrl_server = None
        for proc in reversed(self._procs):
            _terminate_proc(proc)
        self._procs.clear()
        for handle in self._logs:
            with suppress(Exception):
                handle.close()  # type: ignore[attr-defined]
        self._logs.clear()
        if self._sock_dir is not None:
            with suppress(Exception):
                self._sock_dir.cleanup()
            self._sock_dir = None


def stage_smoke_workspace(repo_root: Path, build_dir: Path) -> Path:
    """Copy `desktop/` (minus `target/` and `node_modules/`) plus the files the
    app compiles in from outside it into an ephemeral directory and mount
    `tests/dsmoke/` as a main-thread example (`dsmoke_runner`) without modifying
    the repository.
    """
    repo_root = repo_root.resolve()
    staged_desktop = build_dir / "desktop"
    if build_dir.exists():
        shutil.rmtree(build_dir)
    build_dir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        repo_root / "desktop",
        staged_desktop,
        ignore=shutil.ignore_patterns("target", "node_modules"),
    )
    for rel in ("ui/src/i18n/en.json", "ui/src/i18n/zh.json", "vibe/data/vault_sandbox_release.json"):
        dst = build_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(repo_root / rel, dst)

    lib_rs = staged_desktop / "src-tauri" / "src" / "lib.rs"
    lib_rs.write_text(
        lib_rs.read_text(encoding="utf-8")
        + '\n#[path = "../tests/dsmoke/mod.rs"]\nmod dsmoke;\n'
        + "pub fn run_dsmoke() {\n    dsmoke::run();\n}\n",
        encoding="utf-8",
    )
    updater_rs = staged_desktop / "src-tauri" / "src" / "updater.rs"
    updater_rs.write_text(
        updater_rs.read_text(encoding="utf-8")
        + '\n#[path = "../tests/dsmoke/updater_loopback.rs"]\nmod dsmoke_updater;\n'
        + "pub(crate) use dsmoke_updater::{check_against_loopback_mirror, read_persisted_status};\n",
        encoding="utf-8",
    )
    runner_rs = staged_desktop / "src-tauri" / "examples" / "dsmoke_runner.rs"
    runner_rs.write_text("fn main() {\n    avibe_desktop_lib::run_dsmoke();\n}\n", encoding="utf-8")
    return staged_desktop


def build_smoke_binary(
    *,
    repo_root: Path,
    build_dir: Path,
    target_dir: Path,
    is_windows: bool | None = None,
) -> Path:
    windows = (sys.platform == "win32") if is_windows is None else is_windows
    ext = ".exe" if windows else ""
    staged_desktop = stage_smoke_workspace(repo_root, build_dir)
    env = dict(os.environ)
    env["CARGO_TARGET_DIR"] = str(target_dir.resolve())
    subprocess.run(
        [
            "cargo",
            "build",
            "--locked",
            "--workspace",
            "--all-features",
            "--features",
            "tauri/custom-protocol",
            "--example",
            "dsmoke_runner",
        ],
        cwd=str(staged_desktop),
        env=env,
        check=True,
    )
    binary = target_dir.resolve() / "debug" / "examples" / f"dsmoke_runner{ext}"
    if not binary.is_file():
        raise RuntimeError(f"built dsmoke_runner missing at {binary}")
    return binary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("executable", nargs="?", type=Path, default=None)
    parser.add_argument("--build-only", action="store_true")
    parser.add_argument("--build-dir", type=Path, default=None)
    parser.add_argument("--target-dir", type=Path, default=None)
    parser.add_argument("--fake-claude", type=Path, default=None)
    parser.add_argument("--fixtures", type=Path, default=None)
    parser.add_argument("--repo-root", type=Path, required=True)
    parser.add_argument("--runtime-python", type=Path, default=None)
    parser.add_argument("--log", type=Path, default=None)
    parser.add_argument("--timeout", type=int, default=150)
    args = parser.parse_args()

    if args.build_only:
        if args.build_dir is None or args.target_dir is None:
            parser.error("--build-only requires --build-dir and --target-dir")
        built = build_smoke_binary(
            repo_root=args.repo_root,
            build_dir=args.build_dir,
            target_dir=args.target_dir,
        )
        print(f"built dsmoke_runner: {built}")
        return 0

    for flag, val in (
        ("executable", args.executable),
        ("--fake-claude", args.fake_claude),
        ("--fixtures", args.fixtures),
        ("--runtime-python", args.runtime_python),
        ("--log", args.log),
    ):
        if val is None:
            parser.error(f"{flag} is required unless --build-only is set")

    assert args.executable is not None
    assert args.fake_claude is not None
    assert args.fixtures is not None
    assert args.runtime_python is not None
    assert args.log is not None

    root = Path(tempfile.mkdtemp(prefix="avibe-dsmoke-"))
    runtime: IsolatedDesktopRuntime | None = None
    try:
        env = build_isolated_env(root, args.fixtures)
        runtime = IsolatedDesktopRuntime(
            root=root,
            repo_root=args.repo_root,
            runtime_python=args.runtime_python,
            fake_claude_exe=args.fake_claude,
            base_env=env,
        )
        runtime.start_ui_only()
        env["AVIBE_DSMOKE_RUNTIME_ORIGIN"] = runtime.origin
        env["AVIBE_DSMOKE_CONTROL_URL"] = runtime.control_url
        args.log.parent.mkdir(parents=True, exist_ok=True)
        with args.log.open("w", encoding="utf-8") as log:
            log.write(f"dsmoke root: {root}\n")
            log.write(f"runtime origin: {runtime.origin}\n")
            log.flush()
            try:
                completed = subprocess.run(
                    [str(args.executable.resolve())],
                    env=env,
                    cwd=root,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    timeout=args.timeout,
                    check=False,
                )
                returncode = completed.returncode
            except subprocess.TimeoutExpired:
                log.write(f"dsmoke timed out after {args.timeout} seconds\n")
                returncode = 124

        output = args.log.read_text(encoding="utf-8", errors="replace")
        print(output, end="")
        egress_violations = read_egress_violations(runtime.egress_log)
        passed, errors, _ = verify_smoke_output(
            output,
            returncode,
            egress_violations,
            required=required_case_ids(),
            vault_messages=load_vault_messages(args.repo_root),
        )
        if not passed:
            runtime_tail = runtime.dump_logs()
            if runtime_tail:
                print(runtime_tail, file=sys.stderr)
            for err in errors:
                print(f"DSMOKE GATE FAILED: {err}", file=sys.stderr)
            return 1
        return 0
    finally:
        if runtime is not None:
            runtime.stop()
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
