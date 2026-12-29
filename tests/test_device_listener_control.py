"""Only the token-backed recorded UI process may ask the Controller to ensure a listener.

Every assertion here is a positive identity or a defensive refusal of an
ordinary local caller; same-user tampering with runtime records is out of scope.
All processes run in a test-owned Avibe home under /tmp (macOS UDS path limit).
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

import pytest

pytestmark = [
    pytest.mark.skipif(os.name == "nt", reason="UI root identity is a Unix kernel peer"),
    pytest.mark.reap_processes,
]

REPO = Path(__file__).resolve().parents[1]
MODEL = "m5stack-cores3"

# Registers itself through the production UI entry gate, then serves commands.
_UI = """
import json, subprocess, sys
from vibe import runtime
runtime.register_ui_start()
print("ready", flush=True)
for line in sys.stdin:
    command = line.strip()
    if command == "ensure":
        from vibe import ui_server
        from vibe.voicebox_settings import VoiceboxError
        try:
            ui_server._ensure_voicebox_listener(sys.argv[1])
            print(json.dumps({"ok": True}), flush=True)
        except VoiceboxError as error:
            print(json.dumps({"ok": False, "code": error.code}), flush=True)
    elif command == "descendant":
        done = subprocess.run([sys.executable, "-c", sys.argv[2], sys.argv[1]], capture_output=True,
                              text=True, timeout=60, check=False)
        print(done.stdout.strip().splitlines()[-1], flush=True)
    else:
        break
"""

# The same UI request code, from a process the runtime never recorded.
_CLIENT = """
import json, sys
from vibe import ui_server
from vibe.voicebox_settings import VoiceboxError
try:
    ui_server._ensure_voicebox_listener(sys.argv[1])
    print(json.dumps({"ok": True}), flush=True)
except VoiceboxError as error:
    print(json.dumps({"ok": False, "code": error.code}), flush=True)
"""

_HOLD_RECORD_LOCK = """
import sys
from config import paths
from vibe import runtime
with runtime._pid_record_lock(paths.get_runtime_ui_pid_path()):
    print("held", flush=True)
    sys.stdin.readline()
"""


@pytest.fixture
def ui_home(monkeypatch):
    from config import paths

    with tempfile.TemporaryDirectory(prefix="avui-", dir="/tmp") as directory:
        home = Path(directory).resolve()
        monkeypatch.setenv("AVIBE_HOME", str(home))
        socket_path = home / "ipc.sock"
        monkeypatch.setenv("VIBE_INTERNAL_DISPATCH_SOCKET", str(socket_path))
        # Prove every runtime record this test reads or writes is test-owned first.
        assert paths.pinned_service_home() is None
        assert paths.get_runtime_ui_pid_path().is_relative_to(home)
        yield home


def _env(home: Path, **extra) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("AVIBE_SESSION")}
    env.update(AVIBE_HOME=str(home), VIBE_INTERNAL_DISPATCH_SOCKET=str(home / "ipc.sock"),
               PYTHONPATH=os.pathsep.join([str(REPO), env.get("PYTHONPATH", "")]), **extra)
    return env


def _spawn(home: Path, script: str, *args: str, **extra) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", script, *args], cwd=REPO, env=_env(home, **extra),
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _await_line(child: subprocess.Popen, expected: str) -> None:
    line = child.stdout.readline().strip()
    if line != expected:
        child.kill()
        raise AssertionError(f"child said {line!r}: {child.stderr.read()[-2000:]}")


def _stop(*children: subprocess.Popen) -> None:
    for child in children:
        if child.poll() is None:
            try:
                child.stdin.write("exit\n")
                child.stdin.flush()
                child.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                child.kill()
                child.wait(timeout=10)


@pytest.fixture
def registered_ui(ui_home):
    children = []

    def start() -> subprocess.Popen:
        child = _spawn(ui_home, _UI, MODEL, _CLIENT)
        children.append(child)
        _await_line(child, "ready")
        return child

    yield start
    _stop(*children)


# -- recorded_ui_matches: same UID/PID/start token, never ancestry or argv -----------------

def test_only_the_recorded_ui_process_matches(registered_ui, ui_home):
    from vibe import runtime

    ui = registered_ui()
    sibling = _spawn(ui_home, "import sys; sys.stdin.readline()")
    try:
        assert runtime.recorded_ui_matches(ui.pid) is True
        assert runtime.recorded_ui_matches(sibling.pid) is False
        assert runtime.recorded_ui_matches(os.getpid()) is False
        for invalid in (0, -1, True, "1"):
            assert runtime.recorded_ui_matches(invalid) is False
    finally:
        _stop(sibling)


def test_a_replacement_record_retires_the_previous_ui(registered_ui):
    from vibe import runtime

    first = registered_ui()
    assert runtime.recorded_ui_matches(first.pid) is True
    second = registered_ui()  # The first is not a UI server command, so the gate admits this.
    assert runtime.recorded_ui_matches(second.pid) is True
    assert runtime.recorded_ui_matches(first.pid) is False


def test_a_released_numeric_only_record_is_not_identity(registered_ui):
    from config import paths
    from vibe import runtime

    ui = registered_ui()
    pid_path = paths.get_runtime_ui_pid_path()
    pid_path.with_suffix(".pid.json").unlink()
    assert pid_path.read_text().strip() == str(ui.pid)
    assert runtime.recorded_ui_matches(ui.pid) is False


def test_an_older_numeric_writer_invalidates_the_token(registered_ui):
    from config import paths
    from config.atomic_io import write_atomic
    from vibe import runtime

    ui = registered_ui()
    # A writer that only knows the numeric file leaves a stale identity beside it.
    write_atomic(paths.get_runtime_ui_pid_path(), str(ui.pid))
    assert runtime.recorded_ui_matches(ui.pid) is False


@pytest.mark.parametrize("identities", ["{not json", "{}", '[{"pid": 1}]', '[{"pid": "x", "stamp": 1}]'])
def test_malformed_identity_fails_closed(registered_ui, identities):
    from config import paths
    from vibe import runtime

    ui = registered_ui()
    paths.get_runtime_ui_pid_path().with_suffix(".pid.json").write_text(identities)
    assert runtime.recorded_ui_matches(ui.pid) is False


def test_an_unreadable_start_token_fails_closed(registered_ui, monkeypatch):
    from vibe import runtime

    ui = registered_ui()
    monkeypatch.setattr(runtime, "process_start_token", lambda _pid: None)
    assert runtime.recorded_ui_matches(ui.pid) is False


def test_a_missing_record_fails_closed(ui_home):
    from vibe import runtime

    assert runtime.recorded_ui_matches(os.getpid()) is False


def test_a_held_record_lock_is_bounded_and_never_identity(registered_ui, ui_home):
    from vibe import runtime

    ui = registered_ui()
    holder = _spawn(ui_home, _HOLD_RECORD_LOCK)
    try:
        _await_line(holder, "held")
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            runtime.recorded_ui_matches(ui.pid, timeout_seconds=0.2)
        assert time.monotonic() - started < 3
    finally:
        _stop(holder)
    assert runtime.recorded_ui_matches(ui.pid) is True


# -- The ensure request: identity before any worker dispatch ---------------------------------

class Listeners:
    def __init__(self):
        self.ensured: list[str] = []

    async def ensure_async(self, model):
        self.ensured.append(model)


def _ensure_payload(**arguments):
    from core.control_requests import new_request

    return new_request("device.voice.listener", {"action": "ensure", "model": MODEL, **arguments}).to_payload()


def _peer(pid, uid=None):
    from core.control_ipc import UnixPeerIdentity

    return UnixPeerIdentity(pid, os.geteuid() if uid is None else uid, sys.executable)


async def _handle(controller, payload, peer):
    from core.handlers.cli_requests import handle_control_request

    async def no_store_step(_operation):
        raise AssertionError("ensure identity and dispatch never use the store worker")

    return (await handle_control_request(controller, payload, run_sync=no_store_step, peer=peer))["payload"]


async def test_the_recorded_ui_ensures_without_the_store_worker(registered_ui):
    ui = registered_ui()
    controller = SimpleNamespace(device_listeners=Listeners())
    payload = await _handle(controller, _ensure_payload(), _peer(ui.pid))
    assert payload["ok"] is True and controller.device_listeners.ensured == [MODEL]


@pytest.mark.parametrize("case", ["no_peer", "other_uid", "unrecorded", "not_a_peer"])
async def test_unverified_callers_never_schedule_ensure(registered_ui, case):
    ui = registered_ui()
    controller = SimpleNamespace(device_listeners=Listeners())
    peer = {"no_peer": None, "other_uid": _peer(ui.pid, os.geteuid() + 1), "unrecorded": _peer(os.getpid()),
            "not_a_peer": {"pid": ui.pid, "uid": os.geteuid()}}[case]
    payload = await _handle(controller, _ensure_payload(), peer)
    assert payload["ok"] is False and payload["code"] == "caller_unverified"
    assert controller.device_listeners.ensured == []


async def test_a_held_record_lock_is_temporarily_unavailable(registered_ui, ui_home):
    ui = registered_ui()
    holder = _spawn(ui_home, _HOLD_RECORD_LOCK)
    try:
        _await_line(holder, "held")
        controller = SimpleNamespace(device_listeners=Listeners())
        started = time.monotonic()
        payload = await _handle(controller, _ensure_payload(), _peer(ui.pid))
        assert time.monotonic() - started < 3
        assert payload["ok"] is False and payload["code"] == "busy"
        assert controller.device_listeners.ensured == []
    finally:
        _stop(holder)


async def test_one_identity_check_at_a_time_without_a_backlog(registered_ui, ui_home):
    """A second request while a check is in flight is refused at once, not queued."""
    ui = registered_ui()
    holder = _spawn(ui_home, _HOLD_RECORD_LOCK)
    try:
        _await_line(holder, "held")
        controller = SimpleNamespace(device_listeners=Listeners())
        first = asyncio.create_task(_handle(controller, _ensure_payload(), _peer(ui.pid)))
        await asyncio.sleep(0.05)
        started = time.monotonic()
        second = await _handle(controller, _ensure_payload(), _peer(ui.pid))
        assert time.monotonic() - started < 0.25
        assert second["code"] == "busy"
        assert (await first)["code"] == "busy"
    finally:
        _stop(holder)
    controller = SimpleNamespace(device_listeners=Listeners())
    assert (await _handle(controller, _ensure_payload(), _peer(ui.pid)))["ok"] is True


async def test_identity_precedes_request_validation(registered_ui):
    controller = SimpleNamespace(device_listeners=Listeners())
    payload = await _handle(controller, _ensure_payload(extra="x"), None)
    assert payload["code"] == "caller_unverified"
    ui = registered_ui()
    payload = await _handle(controller, _ensure_payload(extra="x"), _peer(ui.pid))
    assert payload["code"] == "invalid_device_request" and controller.device_listeners.ensured == []


# -- The whole path over a real Unix socket ------------------------------------------------

@pytest.fixture
async def controller_socket(ui_home):
    import uvicorn

    from core import internal_server

    controller = SimpleNamespace(config=SimpleNamespace(), device_listeners=Listeners())
    app = internal_server.create_app(controller)
    server = internal_server._create_controller_loop_server(uvicorn.Config(
        app, uds=str(ui_home / "ipc.sock"), http=internal_server._unix_http_protocol(),
        lifespan="off", loop="asyncio", log_config=None, access_log=False))
    task = asyncio.create_task(server.serve())
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline and not task.done()
        await asyncio.sleep(0.02)
    # The production host binds owner-only; the client refuses any other mode.
    os.chmod(ui_home / "ipc.sock", 0o600)
    try:
        yield controller
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 10)


async def _ask(child: subprocess.Popen, command: str) -> dict:
    def exchange():
        child.stdin.write(command + "\n")
        child.stdin.flush()
        return child.stdout.readline()

    line = await asyncio.wait_for(asyncio.to_thread(exchange), 60)
    assert line, child.stderr.read()[-2000:]
    return json.loads(line)


async def _run_client(home: Path, **extra) -> dict:
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", _CLIENT, MODEL, cwd=REPO, env=_env(home, **extra),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await asyncio.wait_for(process.communicate(), 60)
    assert out.strip(), err.decode()[-2000:]
    return json.loads(out.decode().strip().splitlines()[-1])


async def test_owner_start_from_the_recorded_ui_crosses_a_real_socket(controller_socket, registered_ui):
    ui = registered_ui()
    assert await _ask(ui, "ensure") == {"ok": True}
    assert controller_socket.device_listeners.ensured == [MODEL]


async def test_unconfirmed_start_survives_the_real_ui_control_exchange(
    controller_socket, registered_ui, monkeypatch,
):
    from vibe.voicebox_settings import VoiceboxError

    async def uncertain(_model):
        raise VoiceboxError("listener_unconfirmed")

    monkeypatch.setattr(controller_socket.device_listeners, "ensure_async", uncertain)
    ui = registered_ui()
    assert await _ask(ui, "ensure") == {"ok": False, "code": "listener_unconfirmed"}


async def test_other_local_callers_are_refused_over_a_real_socket(controller_socket, registered_ui, ui_home):
    ui = registered_ui()
    # A process the runtime never recorded, one that says it is an Agent, and the UI's own descendant.
    assert await _run_client(ui_home) == {"ok": False, "code": "caller_unverified"}
    assert await _run_client(ui_home, AVIBE_SESSION_ID="ses0000000000") == {"ok": False, "code": "caller_unverified"}
    assert await _ask(ui, "descendant") == {"ok": False, "code": "caller_unverified"}
    assert controller_socket.device_listeners.ensured == []


async def test_no_controller_is_a_failed_start(ui_home, registered_ui):
    ui = registered_ui()
    assert await _ask(ui, "ensure") == {"ok": False, "code": "listener_failed"}


async def test_a_cancelled_caller_keeps_the_slot_until_its_check_thread_exits(monkeypatch):
    """Cancellation never frees the identity slot while the actual check still runs."""
    import threading

    from core.handlers import cli_requests
    from vibe import runtime

    entered, gate = threading.Event(), threading.Event()
    calls = []

    def recorded(pid, **_kwargs):
        calls.append(pid)
        if len(calls) == 1:
            entered.set()
            assert gate.wait(10)
        return True

    monkeypatch.setattr(runtime, "recorded_ui_matches", recorded)
    peer = _peer(os.getpid())
    first = asyncio.create_task(cli_requests._listener_caller_refusal(peer))
    try:
        assert await asyncio.to_thread(entered.wait, 10)
        first.cancel()
        await asyncio.sleep(0.05)
        # The first check thread is still inside the record read: a second request is refused at once.
        assert await cli_requests._listener_caller_refusal(peer) == "busy"
        assert calls == [peer.pid]
    finally:
        gate.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(first, 10)
    assert await cli_requests._listener_caller_refusal(peer) is None
    assert calls == [peer.pid, peer.pid]
