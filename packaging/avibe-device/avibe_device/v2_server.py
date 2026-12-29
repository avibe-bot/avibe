"""Pinned-TLS listener for code pairing (protocol v2). Explicitly started; never autostarts."""
from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import os
import signal
import threading
import time

from .v2 import BindingGate, Identity, PairingError, Store

STATUS = {"invalid_request": 400, "unauthorized": 401, "occupied": 409, "busy": 429}
_RATE_WINDOW, _RATE_LIMIT, _RATE_PEERS = 10.0, 12, 256


def create_v2_app(store: Store, fingerprint: str, host=None, *, inactivity=20, threshold=None, settling=0.2):
    from aiohttp import web
    from .host import Host
    from . import listener_log
    from .server import TRIGGER_SECONDS, ConnectionScope, Conversation, ScopeEnded

    app = web.Application(client_max_size=4096)
    codes: dict[str, str] = {}  # Plaintext codes exist only here, never on disk or in a log.
    peers: dict[str, list[float]] = {}
    connections: dict = {}
    room: list[int] = []  # Non-speech frame levels carried across this listener's connections.
    selected_host = host or Host()
    stopping = False

    def limited(request) -> bool:
        now = time.monotonic()
        for peer in [p for p, hits in peers.items() if hits[-1] < now - _RATE_WINDOW]:
            del peers[peer]
        hits = [t for t in peers.get(request.remote or "", []) if t >= now - _RATE_WINDOW]
        if len(hits) >= _RATE_LIMIT or (not hits and len(peers) >= _RATE_PEERS):
            return True
        peers[request.remote or ""] = [*hits, now]
        return False

    def refuse(code: str):
        return web.json_response({"state": code}, status=STATUS.get(code, 403),
                                 headers={"Cache-Control": "no-store"})

    async def claim(request):
        if stopping:
            return refuse("closed")
        if limited(request):
            return refuse("busy")
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise PairingError("invalid_request")
            result = await asyncio.to_thread(
                store.claim, fingerprint=fingerprint, request_id=body.get("request_id"),
                public_key=body.get("public_key"), device_id=body.get("device_id"),
                counter=body.get("counter"), signature=body.get("signature"), codes=codes,
                peer=request.remote or "")
        except PairingError as error:
            # An unavailable or unreadable store answers nobody; the device just sees "closed".
            return refuse(error.code if error.code in STATUS else "closed")
        except (ValueError, UnicodeDecodeError):
            return refuse("invalid_request")
        return web.json_response(result, headers={"Cache-Control": "no-store"})

    async def websocket(request):
        if stopping or limited(request):
            raise web.HTTPUnauthorized()
        try:
            admitted = await asyncio.to_thread(
                store.admit, fingerprint=fingerprint, public_key=request.headers.get("Device-Key", ""),
                counter=request.headers.get("Device-Counter", ""),
                signature=request.headers.get("Device-Signature", ""))
        except PairingError:
            raise web.HTTPUnauthorized() from None
        if connections:
            raise web.HTTPConflict()
        gate = BindingGate(store, admitted)
        ws = web.WebSocketResponse(max_msg_size=16384, heartbeat=15, timeout=1)
        scope = ConnectionScope(gate, gate.generation, gate.binding_id, "", ws, selected_host)
        connections[ws] = scope
        try:
            await scope.prepare(request)
            conversation = Conversation(ws, scope, inactivity=inactivity, threshold=threshold,
                                        settling=settling, device_id=gate.binding_id, trigger_timeout=TRIGGER_SECONDS, room=room,
                                        diagnostics=lambda action, **fields: listener_log.event(
                                            store.root, action, "runtime", **fields))
            tasks = [scope.spawn(conversation.receive()), scope.spawn(conversation.run()), scope.spawn(scope.watch())]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        except ScopeEnded:
            if not ws.prepared:
                raise web.HTTPUnauthorized() from None
        except (ValueError, KeyError, TypeError, asyncio.TimeoutError, asyncio.QueueFull, ConnectionError):
            pass  # Payload-free close: no transcript, key, counter or code in logs.
        finally:
            try:
                await scope.close()
            finally:
                connections.pop(ws, None)
        return ws

    async def shutdown(_app):
        nonlocal stopping
        stopping = True
        codes.clear()
        await asyncio.gather(*(scope.close() for scope in tuple(connections.values())))

    app.router.add_post("/device/v2/claim", claim)
    app.router.add_get("/device/v2/ws", websocket)
    app.on_shutdown.append(shutdown)
    return app


def check_bind(bind: str, port: int) -> None:
    address = ipaddress.ip_address(bind)
    if address.version != 4 or not (address.is_private or address.is_loopback) or address.is_unspecified:
        raise PairingError("explicit_lan_address_required")
    if type(port) is not int or not 1024 <= port <= 65535:
        raise PairingError("invalid_port")


async def serve_v2(root, *, bind: str, port: int, stopped: asyncio.Event | None = None, host=None,
                   ready=None) -> None:
    """Hold the instance listener lease until stopped. One listener per state directory."""
    from aiohttp import web
    from . import lifecycle, listener_log

    check_bind(bind, port)
    store = Store(root)
    identity = Identity(root)

    class _Lease:  # lifecycle helpers take an object with a ``root``.
        pass

    lease = _Lease()
    lease.root = root
    with lifecycle.locked(lease):
        lock = lifecycle.claim(lease)
        if lock is None:
            raise PairingError("listener_already_running")
        try:
            owner = lifecycle.register(lock)
            # Whatever readiness record exists belongs to an earlier holder: drop it before anything.
            (root / "listener.json").unlink(missing_ok=True)
            # Under the lease: create or verify state and identity before anything is answered.
            fingerprint = store.initialize(identity)
            store.reset_requests()  # Requests and codes of a previous (possibly crashed) listener die.
        except BaseException:
            os.close(lock)
            raise
    loop = asyncio.get_running_loop()
    signals, runner, control = [], None, None
    stop_requested = asyncio.Event()
    install_signals = stopped is None
    stopped = stopped or asyncio.Event()
    control_path = root / "control.sock"
    def on_signal(sig):
        listener_log.event(root, "stop_received", "signal", reason=sig.name)
        stopped.set()

    try:
        if install_signals:
            for sig in (signal.SIGINT, signal.SIGTERM):
                with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
                    loop.add_signal_handler(sig, on_signal, sig)
                    signals.append(sig)

        async def handle_control(reader, writer):
            try:
                request = json.loads(await asyncio.wait_for(reader.readline(), 2))
                if request.get("nonce") == owner["nonce"] and request.get("command") == "stop":
                    listener_log.event(root, "stop_received", listener_log.source(request.get("source")), reason="control")
                    stop_requested.set()
                    writer.write(b'{"ok": true}\n')
                    await writer.drain()
            except (ValueError, OSError, asyncio.TimeoutError, AttributeError):
                pass
            finally:
                writer.close()

        control_path.unlink(missing_ok=True)
        control = await asyncio.start_unix_server(handle_control, path=str(control_path), limit=1024)
        os.chmod(control_path, 0o600)
        runner = web.AppRunner(create_v2_app(store, fingerprint, host), access_log=None, shutdown_timeout=5)
        await runner.setup()
        await web.TCPSite(runner, bind, port, ssl_context=identity.ssl_context()).start()
        _write_listener(root, bind, port, owner)  # Only after the socket is bound.
        listener_log.event(root, "ready", "runtime")
        if ready is not None:
            ready.set()
        while not stopped.is_set() and not stop_requested.is_set():
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stopped.wait(), 0.25)
    finally:
        # Withdraw readiness first: no reader may see an address this listener is about to close.
        (root / "listener.json").unlink(missing_ok=True)
        try:
            if runner is not None:
                await runner.cleanup()
        finally:
            with contextlib.suppress(PairingError, OSError):
                store.reset_requests()  # Before the lease is released: no window for a stale code.
            if control is not None:
                control.close()
                await control.wait_closed()
            control_path.unlink(missing_ok=True)
            for sig in signals:
                loop.remove_signal_handler(sig)
            os.close(lock)


def _write_listener(root, bind: str, port: int, owner: dict) -> None:
    from .v2 import _atomic_write

    record = {"protocol": "v2", "pid": owner["pid"], "created": owner["created"], "nonce": owner["nonce"],
              "host": bind, "port": port}
    _atomic_write(root / "listener.json", json.dumps(record).encode(), 0o600)


def lease_held(root) -> bool:
    """Non-blocking lease probe for lifecycle/managed checks and diagnostics.

    Probing an unheld lease takes it for an instant, so legacy address readers
    (``listener``) avoid it. Managed checks only probe after matching readiness.
    """
    import fcntl

    try:
        with (root / "serve.lock").open("rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(lock, fcntl.LOCK_UN)
    except FileNotFoundError:
        pass
    return False


def listener(root) -> dict | None:
    """The address of a v2 listener serving right now, or None. Never touches the lease lock.

    Readiness is proven by the live process, not by a file: the record (written only after the
    socket is bound) must name a process that exists with the same creation time, and the same
    nonce the current lease owner stamped into serve.lock. A record left by a crashed listener,
    read while someone else holds the lease, or written by another protocol, never counts.
    """
    try:
        owner = json.loads((root / "serve.lock").read_text())
        record = json.loads((root / "listener.json").read_text())
        if (not isinstance(owner, dict) or not isinstance(record, dict) or record.get("protocol") != "v2"
                or record.get("nonce") != owner.get("nonce") or record.get("pid") != owner.get("pid")
                or record.get("created") != owner.get("created") or not _alive(record)):
            return None
        return {"host": str(record["host"]), "port": int(record["port"])}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _alive(owner: dict) -> bool:
    """That process exists and is the same one (creation time guards PID reuse)."""
    import psutil

    try:
        process = psutil.Process(int(owner["pid"]))
        return process.create_time() == owner.get("created") and process.status() != psutil.STATUS_ZOMBIE
    except (psutil.Error, KeyError, TypeError, ValueError):
        return False


def verified_listener(root) -> dict | None:
    """Return a live, ready same-user lease identity for managed launch checks.

    This worker-only check also requires the lease to be held. Unlike the legacy
    address projection, it is only used after managed readiness or during an
    explicitly serialized startup handoff.
    """
    import psutil

    try:
        owner = json.loads((root / "serve.lock").read_text())
        if (not isinstance(owner, dict) or type(owner.get("pid")) is not int
                or owner["pid"] <= 1 or not isinstance(owner.get("nonce"), str)
                or not owner["nonce"] or listener(root) is None or not lease_held(root)):
            return None
        process = psutil.Process(owner["pid"])
        if (process.create_time() != owner.get("created") or process.uids().real != os.getuid()
                or process.status() == psutil.STATUS_ZOMBIE):
            return None
        # Reject a lease transition between the readiness and process reads.
        if json.loads((root / "serve.lock").read_text()) != owner:
            return None
        return owner
    except (OSError, ValueError, KeyError, TypeError, psutil.Error):
        return None


def _lifecycle_checkpoint(deadline: float | None, cancelled: threading.Event | None) -> None:
    if cancelled is not None and cancelled.is_set():
        raise PairingError("listener_cancelled")
    if deadline is not None and time.monotonic() >= deadline:
        raise PairingError("listener_failed")


@contextlib.contextmanager
def _cooperative_lock(root, deadline, cancelled):
    """Take the existing lifecycle lock without an unbounded worker wait."""
    import fcntl

    _lifecycle_checkpoint(deadline, cancelled)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if root.stat().st_uid != os.getuid():
        raise PairingError("invalid_state_owner")
    os.chmod(root, 0o700)
    fd = os.open(root / "lifecycle.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        while True:
            _lifecycle_checkpoint(deadline, cancelled)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(.02)
        _lifecycle_checkpoint(deadline, cancelled)
        yield
    finally:
        os.close(fd)


def cooperative_stop_v2(root, *, source: str = "service", timeout: float = 8.0,
                        deadline: float | None = None, cancelled: threading.Event | None = None) -> None:
    """Retire only an identified holder, within the caller's total lifecycle budget.

    No signal escalation. The caller holds the instance change lock; this also
    serializes legacy lifecycle callers. Control service never takes this lock.
    """
    import socket
    from types import SimpleNamespace
    from . import lifecycle, listener_log

    deadline = time.monotonic() + timeout if deadline is None else deadline
    lease = SimpleNamespace(root=root)
    with _cooperative_lock(root, deadline, cancelled):
        lock = lifecycle.claim(lease)
        if lock is not None:
            os.close(lock)
            return
        owner = verified_listener(root)
        if owner is None:
            raise PairingError("listener_unverified")
        _lifecycle_checkpoint(deadline, cancelled)
        listener_log.event(root, "stop_requested", source, pid=owner["pid"], nonblocking=True)
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(min(.05, max(.001, deadline - time.monotonic())))
                client.connect(str(root / "control.sock"))
                _lifecycle_checkpoint(deadline, cancelled)
                client.sendall(json.dumps({
                    "command": "stop", "nonce": owner["nonce"], "source": listener_log.source(source),
                }).encode() + b"\n")
                data = bytearray()
                while b"\n" not in data and len(data) < 1024:
                    _lifecycle_checkpoint(deadline, cancelled)
                    client.settimeout(min(.05, max(.001, deadline - time.monotonic())))
                    try:
                        chunk = client.recv(1024)
                    except socket.timeout:
                        continue
                    if not chunk:
                        break
                    data.extend(chunk)
                if json.loads(data).get("ok") is not True:
                    raise PairingError("listener_still_running")
        except PairingError:
            raise
        except (OSError, ValueError, AttributeError):
            raise PairingError("listener_still_running") from None
        while True:
            _lifecycle_checkpoint(deadline, cancelled)
            lock = lifecycle.claim(lease)
            if lock is not None:
                os.close(lock)
                return
            time.sleep(.02)


def stop_v2(root, *, source: str = "cli") -> None:
    """Return only after the listener released its lease."""
    import socket
    from . import lifecycle, listener_log

    class _Lease:
        pass

    lease = _Lease()
    lease.root = root
    with lifecycle.locked(lease):
        lock = lifecycle.claim(lease)
        if lock is not None:
            (root / "listener.json").unlink(missing_ok=True)  # Hygiene: nobody serves.
            os.close(lock)
            return
        owner = json.loads((root / "serve.lock").read_text())
        listener_log.event(root, "stop_requested", source, pid=owner["pid"])
        with contextlib.suppress(OSError, ValueError, KeyError):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(lifecycle.CONTROL_TIMEOUT)
                client.connect(str(root / "control.sock"))
                client.sendall(json.dumps({"command": "stop", "nonce": owner["nonce"], "source": listener_log.source(source)}).encode() + b"\n")
                client.recv(64)
        deadline = time.monotonic() + 8
        while True:
            lock = lifecycle.claim(lease)
            if lock is not None:
                os.close(lock)
                return
            if time.monotonic() >= deadline:
                listener_log.event(root, "stop_escalated", source, pid=owner["pid"])
                lifecycle._terminate(lease, owner)
                lock = lifecycle.claim(lease)
                if lock is None:
                    raise PairingError("listener_still_running")
                os.close(lock)
                return
            time.sleep(0.05)
