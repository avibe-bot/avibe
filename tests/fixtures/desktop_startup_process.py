"""Hermetic cmd_start producer for the Rust startup admission integration test.

Only process creation/controller ownership and optional housekeeping are controlled.
cmd_start, both readiness paths, status writes, wire serialization, HTTP and stdout
are production code. No backend, keychain, browser, or user service is contacted.
The Rust parent supplies an empty environment with private homes before imports.
"""
from __future__ import annotations

from importlib import import_module
import json
import os
from pathlib import Path
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer
from types import SimpleNamespace

# The Rust parent kills a late process at its existing deadline and includes
# this stderr tail in the panic. Flush the start too: a killed import has no
# return time. Do not inspect a live import thread's frames.
_imports_started = time.monotonic()


def _startup_import(name: str):
    started_at = time.monotonic()
    print(f"fixture: importing {name} at +{started_at - _imports_started:.3f}s", file=sys.stderr, flush=True)
    module = import_module(name)
    print(f"fixture: imported {name} in {time.monotonic() - started_at:.3f}s", file=sys.stderr, flush=True)
    return module


sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
cli = _startup_import("vibe.cli")
runtime = _startup_import("vibe.runtime")
install_generations = _startup_import("vibe.install_generations")

# With no server arguments, set up these same imports and stop before binding a listener.
if len(sys.argv) == 1:
    sys.exit(0)

scratch = Path(sys.argv[1])
mode, delay, housekeeping = sys.argv[2], float(sys.argv[3]), float(sys.argv[4])
case = sys.argv[5]
controller_ready = threading.Event()
trace = {"python_ready_probes": 0, "health_probes": 0, "service_starts": 0, "ui_starts": 0}
started = 0.0
started_cpu = 0.0
service_pid = os.getpid()


def stage(name: str) -> None:
    if case in ("eof", "budget"):
        print(
            f"fixture: {name} wall_s={time.monotonic() - started:.3f} cpu_s={time.process_time() - started_cpu:.3f}",
            file=sys.stderr, flush=True,
        )

# In the EOF case these children and their real log sinks outlive cmd_start.
# Failsafe from child spawn: start (120s readiness + 10s margin), exit (10s),
# stdout EOF (1s), liveness proof (2s), plus 1s so expiry falls after the proof.
# Normal cleanup uses children-stop, not this 144s orphan limit.
child_script = f"""
import os,sys,time
from pathlib import Path
root, role = Path(sys.argv[1]), sys.argv[2]
deadline = time.monotonic() + {runtime.SERVICE_SLOW_START_TIMEOUT_SECONDS + 10 + 10 + 1 + 2 + 1}
while not (root / 'children-stop').exists() and time.monotonic() < deadline:
    if (root / 'prove-alive').exists():
        (root / (role + '-alive')).write_text(str(os.getpid()))
        print(role, flush=True)
    time.sleep(0.02)
(root / (role + '-done')).touch()
"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        ready = controller_ready.is_set()
        if self.path == "/health":
            trace["health_probes"] += 1
            body, status = b"{}", 200
        elif self.path == "/ready":
            if self.headers.get("User-Agent", "").lower().startswith("python"):
                trace["python_ready_probes"] += 1
            payload = {"schema_version": 1, "product": "avibe", "ready": ready}
            if ready:
                payload["desktop_runtime_id"] = "b" * 64
            else:
                payload["code"] = "controller_unavailable"
            body, status = json.dumps(payload).encode(), 200 if ready else 503
        else:
            body, status = b"", 404
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class LoopbackHTTPServer(ThreadingHTTPServer):
    def server_bind(self):
        # HTTPServer's display-name lookup performs reverse DNS even for
        # 127.0.0.1. The fixture needs only the numeric bound address.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


print("fixture: binding loopback listener", file=sys.stderr, flush=True)
server = LoopbackHTTPServer(("127.0.0.1", 0), Handler)
thread = threading.Thread(target=server.serve_forever, daemon=True)
thread.start()
port = server.server_address[1]
config = SimpleNamespace(
    has_configured_platform_credentials=lambda: True,
    ui=SimpleNamespace(setup_host="127.0.0.1", setup_port=port, open_browser=False),
)
cli._ensure_config = lambda: config
cli._guard_cli_default_state_migration = lambda: None
cli.cache_running_vibe_path = lambda: None
runtime.resolve_service_owner_pid = lambda **kwargs: service_pid if controller_ready.is_set() else None
runtime.service_instance_started = lambda _pid: controller_ready.is_set()


def start_service(*, start_info, **kwargs):
    global service_pid
    # cmd_start creates its readiness deadline immediately before this call.
    trace["service_start_ms"] = (time.monotonic() - started) * 1000
    trace["service_starts"] += 1
    if case == "eof":
        stage("start_service: spawning child")
        child = runtime.spawn_service_background_process(
            [sys.executable, "-c", child_script, str(scratch), "service"],
            "service-stdout.log", "service-stderr.log",
        )
        stage("start_service: child spawned")
        service_pid = child.pid
        start_info.capture(child.pid, reused=False)
    else:
        start_info.capture(service_pid, reused=True)

    def become_ready():
        time.sleep(delay)
        trace["controller_ms"] = (time.monotonic() - started) * 1000
        controller_ready.set()

    threading.Thread(target=become_ready, daemon=True).start()
    return service_pid


def start_ui(host, port, *, start_info, wait_for_ready=True):
    trace["ui_starts"] += 1
    if case == "eof":
        stage("start_ui: spawning child")
        pid = runtime.spawn_background(
            [sys.executable, "-c", child_script, str(scratch), "ui"],
            scratch / "ui.pid", "ui-stdout.log", "ui-stderr.log",
            start_info=start_info,
        )
        stage("start_ui: child spawned")
    else:
        pid = os.getpid()
        start_info.capture(pid, reused=True)
    if wait_for_ready:
        runtime.wait_for_ui_server(host, port)
        stage("start_ui: UI wait returned")
    return pid


def wait_service(pid, timeout):
    return pid if controller_ready.wait(timeout) else None


def housekeeping_work(*_args):
    stage("housekeeping started")
    trace["housekeeping_start_ms"] = (time.monotonic() - started) * 1000
    (scratch / "housekeeping-started").touch()
    time.sleep(housekeeping)
    (scratch / "housekeeping-finished").touch()
    stage("housekeeping ended")


if case in ("eof", "budget"):
    # Receipt mode skips start_ui's own wait; observe the real combined wait instead.
    wait_ready = runtime.wait_for_desktop_startup_ready

    def observed_wait_ready(*args, **kwargs):
        trace["wait_enter_ms"] = (time.monotonic() - started) * 1000
        stage("desktop readiness wait entered")
        try:
            return wait_ready(*args, **kwargs)
        finally:
            trace["wait_return_ms"] = (time.monotonic() - started) * 1000
            stage("desktop readiness wait returned")

    runtime.wait_for_desktop_startup_ready = observed_wait_ready

runtime.start_service = start_service
runtime.start_ui = start_ui
runtime.wait_for_service_ready = wait_service
install_generations.collect_install_generations = housekeeping_work
(scratch / "endpoint.tmp").write_text(f"http://127.0.0.1:{port}", encoding="utf-8")
(scratch / "endpoint.tmp").replace(scratch / "endpoint")
try:
    invocation = sys.stdin.readline().strip()
    started = time.monotonic()
    started_cpu = time.process_time()
    stage("start read")
    args = cli.build_parser().parse_args(
        ["start", "--no-open-browser"] + (["--desktop-receipt"] if mode == "receipt" else [])
        if invocation == "start" else json.loads(invocation)
    )
    try:
        stage("calling cmd_start")
        result = cli.cmd_start(
            open_browser=args.open_browser,
            desktop_receipt=args.desktop_receipt,
            desktop_ready_timeout=args.desktop_ready_timeout,
        )
        stage("cmd_start returned")
    except RuntimeError:
        if case != "budget":
            raise
        stage("cmd_start raised RuntimeError")
        result = 1
    trace["result"] = result
    trace["ready_timeout"] = args.desktop_ready_timeout
    trace["helper_work_ms"] = (time.monotonic() - started) * 1000
    (scratch / "trace.json").write_text(json.dumps(trace), encoding="utf-8")
    stage("trace written")
    assert result == (1 if case == "budget" else 0)
    assert sys.stdin.readline().strip() == "done"
    stage("done read")
    sys.exit(result)
finally:
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)
    stage("server shutdown complete")
