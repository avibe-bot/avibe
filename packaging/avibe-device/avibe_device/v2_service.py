"""Host-facing contract for code pairing. Every caller is responsible for Owner admission first.

The host imports this module; a host that cannot import it treats code pairing as unsupported.
Results are allowlisted projections: never a key, counter, code, code hash or request.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import time

from .v2 import DEFAULT_PORT, Identity, PairingError, Store, descriptor
from .v2_server import check_bind, listener, stop_v2

API_VERSION = 2
OPERATIONS = ("status", "start", "stop", "bind", "target", "unpair")


def status(root: Path) -> dict:
    root = Path(root)
    projection = Store(root).status()
    address = listener(root)
    link = None
    if address and address.get("host") and Identity(root).exists():
        link = descriptor(address["host"], address["port"], Identity(root).fingerprint())
    return {"version": API_VERSION, **projection, "listener": address, "descriptor": link}


def start(root: Path, *, bind: str, port: int = DEFAULT_PORT, timeout: float = 8.0) -> dict:
    root = Path(root).absolute()  # The child's cwd and --state-dir must name the same directory.
    check_bind(bind, port)
    if listener(root) is not None:
        return status(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    # A fixed argv: no shell, no caller-supplied program, no secret in the process list.
    child = subprocess.Popen(
        [sys.executable, "-m", "avibe_device.cli", "--state-dir", str(root), "serve-v2",
         "--bind", bind, "--port", str(port)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True, close_fds=True, cwd=str(root), env=dict(os.environ))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        address = listener(root)
        if address is not None and address.get("host"):
            return status(root)
        if child.poll() is not None:
            raise PairingError("listener_failed")
        time.sleep(0.05)
    raise PairingError("listener_failed")


def stop(root: Path) -> dict:
    stop_v2(Path(root))
    return status(root)


def bind(root: Path, *, code: str, bot: str) -> dict:
    root = Path(root)
    if listener(root) is None:
        # Only the running listener can have shown a live code; see Store.reset_requests.
        raise PairingError("wrong_or_expired")
    Store(root).redeem(code, bot)
    return status(root)


def target(root: Path, *, bot: str) -> dict:
    root = Path(root)
    Store(root).set_bot(bot, running=listener(root) is not None)
    return status(root)


def unpair(root: Path, *, binding_id: str) -> dict:
    Store(Path(root)).unpair(binding_id)
    return status(root)
