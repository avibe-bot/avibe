"""Serialize CLI transitions with the one listener that owns device effects."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
import secrets
import socket
import time

import psutil

CONTROL_TIMEOUT = 12


@contextmanager
def locked(pairing):
    """Never held by the listener while servicing a control request."""
    pairing.root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if pairing.root.stat().st_uid != os.getuid():
        raise ValueError("invalid_state_owner")
    os.chmod(pairing.root, 0o700)
    fd = os.open(pairing.root / "lifecycle.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def claim(pairing):
    fd = os.open(pairing.root / "serve.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def start_token(pid):
    """The host's one process identity (``vibe.runtime.process_start_token``), or None.

    A host release without it, a standalone plugin, or an unreadable start is None:
    every managed check treats that as unverifiable. No second algorithm lives here.
    """
    try:
        from vibe.runtime import process_start_token
    except ImportError:
        return None
    try:
        token = process_start_token(pid)
    except Exception:  # noqa: BLE001 - an unreadable identity is only "unverifiable".
        return None
    return token if isinstance(token, str) and token else None


def same_execution(process, owner) -> bool:
    """Whether ``process`` is the one ``owner`` recorded.

    A record that carries ``start_token`` (in any form) is judged by it alone and
    fails closed when it cannot be proven. Only a released record without that field
    keeps its exact wall-clock creation time comparison, with no tolerance.
    """
    if "start_token" in owner:
        token = owner["start_token"]
        return isinstance(token, str) and bool(token) and start_token(process.pid) == token
    return process.create_time() == owner.get("created")


def register(fd):
    owner = {"pid": os.getpid(), "created": psutil.Process().create_time(), "nonce": secrets.token_hex(16)}
    token = start_token(owner["pid"])
    if token is not None:  # Released readers ignore it; they still read pid/created/nonce.
        owner["start_token"] = token
    os.ftruncate(fd, 0)
    os.write(fd, json.dumps(owner).encode())
    os.fsync(fd)
    return owner


def commit(pairing, command):
    if command == "revoke":
        pairing.revoke()
    elif command in {"stop", "disable", "enable"}:
        pairing.enable(command == "enable")
    else:
        raise ValueError("invalid_lifecycle_command")


def _terminate(pairing, owner):
    # A stale PID is not authority to signal a different process. Process caches
    # creation time and rechecks PID identity for both terminate() and kill().
    pid = owner.get("pid")
    if not isinstance(pid, int) or pid <= 1 or pid == os.getpid():
        raise ValueError("invalid_listener_owner")
    try:
        process = psutil.Process(pid)
        if not same_execution(process, owner) or process.uids().real != os.getuid():
            raise ValueError("listener_identity_changed")
        process.terminate()
        try:
            process.wait(timeout=1)
        except psutil.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)
    except psutil.NoSuchProcess:
        pass
    except psutil.Error:
        raise ValueError("listener_did_not_exit") from None


def transition(pairing, command):
    """Return only after the old listener is gone and the mutation is durable."""
    with locked(pairing):
        lock = claim(pairing)
        if lock is not None:
            try:
                commit(pairing, command)
            finally:
                os.close(lock)
            return
        if command == "enable":
            # Lifecycle serialization means this cannot overtake a stop caller.
            # Enabling an already-running listener changes no generation.
            commit(pairing, command)
            return
        owner = json.loads((pairing.root / "serve.lock").read_text())
        acknowledged = False
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(CONTROL_TIMEOUT)
                client.connect(str(pairing.root / "control.sock"))
                client.sendall(json.dumps({"command": command, "nonce": owner["nonce"]}).encode() + b"\n")
                data = bytearray()
                while b"\n" not in data and len(data) < 1024:
                    chunk = client.recv(1024)
                    if not chunk:
                        break
                    data.extend(chunk)
                acknowledged = json.loads(data).get("ok") is True
        except (OSError, ValueError, KeyError):
            pass
        deadline = time.monotonic() + (2 if acknowledged else 0)
        while True:
            lock = claim(pairing)
            if lock is not None:
                break
            if time.monotonic() >= deadline:
                _terminate(pairing, owner)
                lock = claim(pairing)
                if lock is None:
                    raise ValueError("listener_still_running")
                break
            time.sleep(0.02)
        try:
            if not acknowledged:
                commit(pairing, command)
        finally:
            os.close(lock)
