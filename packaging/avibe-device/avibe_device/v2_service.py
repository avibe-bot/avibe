"""Host-facing contract for code pairing. Every caller is responsible for Owner admission first.

The host imports this module; a host that cannot import it treats code pairing as unsupported.
Results are allowlisted projections: never a key, counter, code, code hash or request.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

from . import listener_log
from .v2 import DEFAULT_PORT, Identity, PairingError, Store, descriptor
from .v2_server import _lifecycle_checkpoint, _ready_listener, check_bind, listener, stop_v2

API_VERSION = 2
SESSION_BINDING_VERSION = 1
LISTENER_ACTION_SOURCE = True
OPERATIONS = ("status", "start", "stop", "bind", "target", "unpair", "reset")


def status(root: Path, *, deadline: float | None = None, cancelled: threading.Event | None = None) -> dict:
    root = Path(root)
    address = listener(root)
    try:
        store = Store(root)
        with store._locked(deadline=deadline, cancelled=cancelled):
            projection = store._project(store._read())
    except PairingError as error:
        if error.code != "state_unavailable":
            raise  # Transient (state_io): this read fails, nothing suggests a reset.
        return {"version": API_VERSION, "state": "unavailable", "paired": False, "binding": None,
                "listener": address, "descriptor": None}
    link = None
    if address and address.get("host") and Identity(root).exists():
        link = descriptor(address["host"], address["port"], Identity(root).fingerprint())
    return {"version": API_VERSION, "state": "ok", **projection, "listener": address, "descriptor": link}


def launch(root: Path, *, bind: str, port: int = DEFAULT_PORT, source: str = "service",
           deadline: float | None = None, cancelled: threading.Event | None = None,
           startup_fd: int | None = None) -> subprocess.Popen:
    """Spawn our own child, without adopting an existing or concurrent lease holder.

    The Controller owns managed readiness and registration. The released ``start`` API
    below retains its detached/concurrent-start semantics for older hosts. Managed
    callers pass the deadline after bounded Store preflight; the child rechecks
    Store and codec before readiness. Legacy callers retain status preflight.
    """
    root = Path(root).absolute()  # The child's cwd and --state-dir must name the same directory.
    check_bind(bind, port)
    _lifecycle_checkpoint(deadline, cancelled)
    if deadline is None and status(root).get("state") == "unavailable":
        raise PairingError("state_unavailable")  # Only an explicit reset gets out of this.
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    # A fixed argv: no shell, no caller-supplied program, no secret in the process list.
    _lifecycle_checkpoint(deadline, cancelled)
    argv = [sys.executable, "-m", "avibe_device.cli", "--state-dir", str(root), "serve-v2",
            "--bind", bind, "--port", str(port)]
    if startup_fd is not None:
        if deadline is None:
            raise PairingError("listener_failed")
        argv.extend(["--startup-fd", str(startup_fd), "--startup-deadline", str(deadline)])
    child = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        start_new_session=True, close_fds=True, cwd=str(root), env=dict(os.environ),
        pass_fds=() if startup_fd is None else (startup_fd,))
    # The host never leaves a zombie behind: reap this child whenever it exits.
    listener_log.event(root, "spawn", source, pid=child.pid, nonblocking=deadline is not None)
    threading.Thread(target=listener_log.reap, args=(root, child, source), name="avibe-device-reaper", daemon=True).start()
    return child


def start(root: Path, *, bind: str, port: int = DEFAULT_PORT, timeout: float = 8.0, source: str = "service") -> dict:
    root = Path(root).absolute()
    check_bind(bind, port)
    if listener(root) is not None:
        return status(root)
    child = launch(root, bind=bind, port=port, source=source)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ready = _ready_listener(root)
        if ready is not None:
            # A slower child could otherwise claim the lease after a subsequent stop.
            winner_pid, _ = ready
            if winner_pid != child.pid:
                _retire_contender(child, deadline)
            return status(root)
        if child.poll() is not None and not _another_listener_may_start(root):
            raise PairingError("listener_failed")
        time.sleep(0.05)
    # A start reported as failed must never come up later: end this invocation's own child.
    listener_log.event(root, "startup_timeout", source, pid=child.pid)
    child.terminate()
    try:
        child.wait(timeout=5)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait(timeout=5)
    raise PairingError("listener_failed")


def _retire_contender(child: subprocess.Popen, deadline: float) -> None:
    """Only our Popen, never a PID from disk. Don't report success until it has exited."""
    if child.poll() is not None:
        return
    try:
        child.terminate()
        try:
            child.wait(timeout=min(1, max(0, deadline - time.monotonic())))
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=max(0, deadline - time.monotonic()))
    except (OSError, subprocess.TimeoutExpired):
        raise PairingError("listener_failed") from None


def _another_listener_may_start(root: Path) -> bool:
    """Our child exited; a concurrent start may own the lease and still be binding."""
    try:
        owner = json.loads((root / "serve.lock").read_text())
    except (OSError, ValueError):
        return False
    from .v2_server import _alive

    return isinstance(owner, dict) and owner.get("pid") != os.getpid() and _alive(owner)


def stop(root: Path, *, source: str = "service") -> dict:
    stop_v2(Path(root), source=source)
    return status(root)


def bind(root: Path, *, code: str, bot: str) -> dict:
    root = Path(root)
    if listener(root) is None:
        # Only the running listener can have shown a live code; see Store.reset_requests.
        raise PairingError("wrong_or_expired")
    Store(root).redeem(code, bot)
    return status(root)


def _with_listener_lease(root: Path, busy: str, action) -> None:
    """Run ``action`` holding the listener lease, so no listener can start meanwhile."""
    from . import lifecycle

    class _Lease:
        pass

    lease = _Lease()
    lease.root = root
    with lifecycle.locked(lease):
        lock = lifecycle.claim(lease)
        if lock is None:
            raise PairingError(busy)
        try:
            (root / "listener.json").unlink(missing_ok=True)  # Hygiene; liveness decides readiness.
            action()
        finally:
            os.close(lock)


def target(root: Path, *, bot: str) -> dict:
    root = Path(root).absolute()
    # Serialized with listener start: a running listener caches the Bot of admitted connections.
    _with_listener_lease(root, "stop_device_before_target_change",
                         lambda: Store(root).set_bot(bot, running=False))
    return status(root)


def reset(root: Path) -> dict:
    """Owner reset of an unavailable pair. Takes the listener lease so it cannot race a start."""
    from . import lifecycle

    root = Path(root).absolute()
    _with_listener_lease(root, "stop_listener_first", lambda: Store(root).reset_unavailable(Identity(root)))
    return status(root)


def unpair(root: Path, *, binding_id: str) -> dict:
    Store(Path(root)).unpair(binding_id)
    return status(root)
