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
    owner_lock = asyncio.Lock()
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
        # Bound concurrent handshakes while allowing a signed replacement.
        if len(connections) >= 4 or any(c.acquired and not c.idle_owner and not c.ended for c in connections.values()):
            raise web.HTTPConflict()
        gate = BindingGate(store, admitted)
        ws = web.WebSocketResponse(max_msg_size=16384, heartbeat=15, timeout=1)
        scope = ConnectionScope(gate, gate.generation, gate.binding_id, "", ws, selected_host, owner_lock=owner_lock)
        connections[ws] = scope

        async def activate(epoch, opener=None, *, idle=False):
            async with owner_lock:
                if scope.ended or (not idle and any(c is not scope and c.acquired and not c.ended
                                                    for c in connections.values())):
                    raise ScopeEnded("device_scope_ended")
                if opener is not None:
                    opened = await opener()  # Controller publishes only after all fallible reads.
                    await asyncio.to_thread(gate.adopt, epoch)
                else:
                    await asyncio.to_thread(gate.activate, epoch)
                    opened = None
                scope.acquired = True
                scope.idle_owner = idle
                # The new Store epoch revoked the previous owner before cleanup.
                for old in tuple(connections.values()):
                    if old is not scope and old.acquired:
                        old.ended = True
                        if old.cleanup_task is None:
                            old.cleanup_task = asyncio.create_task(old._close())
                return opened
        scope.activate = activate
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


class ManagedStartup:
    """Temporary inherited-FD dependency, never an identity or registration RPC.

    START permits preparation; COMMIT detaches only after the Controller proves
    actual readiness. Before COMMIT a tiny daemon monitor exits this process on
    EOF/deadline, after a short normal-unwind grace. The fallback also works if
    Codec or a filesystem call stalls the main thread.
    Already-entered atomic OS writes may finish; no later stage is authorized.
    Process exit releases sockets/lease, so stale files cannot prove liveness.
    This is not subtree cleanup: an external codec verifier already spawned
    without this FD may outlive the listener, including its temporary files.
    """

    def __init__(self, fd: int, deadline: float):
        import math
        import socket

        if type(fd) is not int or fd < 3 or not isinstance(deadline, (float, int)) or not math.isfinite(deadline):
            raise PairingError("listener_failed")
        self.deadline = deadline
        self.socket = socket.socket(fileno=fd)
        self.socket.setblocking(False)
        self._state_lock = threading.Lock()
        self.started = threading.Event()
        self.prepared = threading.Event()
        self.committed = threading.Event()
        self.cancelled = threading.Event()
        self._wake = None
        threading.Thread(target=self._watch, name="device-startup-dependency", daemon=True).start()

    def _watch(self):
        import select

        try:
            for expected in (b"S", b"C"):
                while True:
                    remaining = self.deadline - time.monotonic()
                    if remaining <= 0:
                        raise PairingError("listener_failed")
                    if select.select([self.socket], [], [], min(.05, remaining))[0]:
                        # Publish the parsed grant before check() can see the
                        # following EOF. Both observations share this short lock.
                        with self._state_lock:
                            data = self.socket.recv(1)
                            if data != expected or time.monotonic() >= self.deadline:
                                raise PairingError("listener_failed")
                            if expected == b"S":
                                self.started.set()
                            else:
                                if not self.prepared.is_set():
                                    raise PairingError("listener_failed")
                                # Accept before the deadline and publish the ACK
                                # to the same channel before detaching. A closed
                                # parent direction can never silently authorize.
                                if self.socket.send(b"A") != 1:
                                    raise PairingError("listener_failed")
                                self.committed.set()
                        break
            self.socket.close()
        except BaseException:
            if self.committed.is_set():
                return
            self.cancelled.set()
            with contextlib.suppress(OSError):
                self.socket.close()
            if self._wake is not None:
                with contextlib.suppress(RuntimeError):
                    self._wake()
            # Let a responsive child unwind its runner/control socket/lease.
            # Native/Codec/FS stalls cannot prevent this startup-only fallback.
            time.sleep(.25)
            # No accepted device work exists. Never signal an external PID.
            os._exit(1)

    def wake_on_cancel(self, loop, stopped):
        """Wake normal cleanup without making the monitor depend on that loop."""
        self._wake = lambda: loop.call_soon_threadsafe(stopped.set)
        if self.cancelled.is_set():
            self._wake()

    def wait_start(self):
        while not self.started.wait(.01):
            if self.cancelled.is_set():
                raise PairingError("listener_cancelled")
            if time.monotonic() >= self.deadline:
                raise PairingError("listener_failed")
        self.check()

    def check(self):
        import select
        import socket

        with self._state_lock:
            if self.committed.is_set():
                return
            if self.cancelled.is_set() or time.monotonic() >= self.deadline or not self.started.is_set():
                raise PairingError("listener_cancelled")
            try:
                if select.select([self.socket], [], [], 0)[0] and not self.socket.recv(1, socket.MSG_PEEK):
                    raise PairingError("listener_cancelled")
            except (OSError, ValueError):
                raise PairingError("listener_cancelled") from None

    def store(self, root):
        gate = self

        class PreparingStore(Store):
            @contextlib.contextmanager
            def _locked(self, **kwargs):
                if not gate.committed.is_set():
                    kwargs.update(deadline=gate.deadline, cancelled=gate.cancelled)
                with super()._locked(**kwargs):
                    gate.check()
                    yield

            def _write(self, row):
                gate.check()
                return super()._write(row)

        return PreparingStore(root)


async def serve_v2(root, *, bind: str, port: int, stopped: asyncio.Event | None = None, host=None,
                   ready=None, startup: ManagedStartup | None = None) -> None:
    """Hold the instance listener lease until stopped. One listener per state directory."""
    from aiohttp import web
    from . import lifecycle, listener_log

    check_bind(bind, port)
    check = startup.check if startup is not None else lambda: None
    check()
    store = startup.store(root) if startup is not None else Store(root)
    identity = Identity(root)

    class _Lease:  # lifecycle helpers take an object with a ``root``.
        pass

    lease = _Lease()
    lease.root = root
    lifecycle_guard = (lifecycle.locked(lease) if startup is None
                       else _cooperative_lock(root, startup.deadline, startup.cancelled))
    with lifecycle_guard:
        check()
        lock = lifecycle.claim(lease)
        if lock is None:
            raise PairingError("listener_already_running")
        try:
            check()
            owner = lifecycle.register(lock)
            check()
            # Whatever readiness record exists belongs to an earlier holder: drop it before anything.
            (root / "listener.json").unlink(missing_ok=True)
            # Under the lease: create or verify state and identity before anything is answered.
            check()
            fingerprint = store.initialize(identity)
            check()
            store.reset_requests()  # Requests and codes of a previous (possibly crashed) listener die.
        except BaseException:
            os.close(lock)
            raise
    loop = asyncio.get_running_loop()
    signals, runner, control = [], None, None
    stop_requested = asyncio.Event()
    install_signals = stopped is None
    stopped = stopped or asyncio.Event()
    if startup is not None:
        startup.wake_on_cancel(loop, stopped)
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

        check()
        control_path.unlink(missing_ok=True)
        control = await asyncio.start_unix_server(handle_control, path=str(control_path), limit=1024)
        os.chmod(control_path, 0o600)
        app = create_v2_app(store, fingerprint, host)
        if startup is not None:
            @web.middleware
            async def admitted(request, handler):
                if not startup.committed.is_set():
                    raise web.HTTPServiceUnavailable()
                return await handler(request)
            app.middlewares.insert(0, admitted)
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=5)
        await runner.setup()
        check()
        await web.TCPSite(runner, bind, port, ssl_context=identity.ssl_context()).start()
        check()
        if startup is not None:
            startup.prepared.set()
        _write_listener(root, bind, port, owner)  # Only after the socket is bound.
        check()
        listener_log.event(root, "ready", "runtime", nonblocking=startup is not None)
        if ready is not None:
            ready.set()
        while not stopped.is_set() and not stop_requested.is_set():
            check()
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
    if "start_token" in owner:
        record["start_token"] = owner["start_token"]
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


def _same_execution(process, owner: dict) -> bool:
    from .lifecycle import same_execution

    return same_execution(process, owner)


def _records_agree(owner, record) -> bool:
    """listener.json was written by the lease holder serve.lock names (both formats alike)."""
    return (isinstance(owner, dict) and isinstance(record, dict) and record.get("protocol") == "v2"
            and record.get("nonce") == owner.get("nonce") and record.get("pid") == owner.get("pid")
            and record.get("created") == owner.get("created")
            and ("start_token" in record) == ("start_token" in owner)
            and record.get("start_token") == owner.get("start_token"))


def listener(root) -> dict | None:
    """The address of a v2 listener serving right now, or None. Never touches the lease lock."""
    ready = _ready_listener(root)
    return ready[1] if ready is not None else None


def _ready_listener(root) -> tuple[int, dict] | None:
    """The PID and address from the same validated readiness record.

    Readiness is proven by the live process, not by a file: the record (written only after the
    socket is bound) must name the process the current lease owner stamped into serve.lock, with
    the same nonce, and that process must still be the same execution (its start token, or for
    a released record its exact creation time). A record left by a crashed listener, read while
    someone else holds the lease, or written by another protocol, never counts.
    """
    try:
        owner = json.loads((root / "serve.lock").read_text())
        record = json.loads((root / "listener.json").read_text())
        if not _records_agree(owner, record) or not _alive(record):
            return None
        return int(record["pid"]), {"host": str(record["host"]), "port": int(record["port"])}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _alive(owner: dict) -> bool:
    """That process exists and is the same execution (start token, or a released exact creation time)."""
    import psutil

    try:
        process = psutil.Process(int(owner["pid"]))
        return _same_execution(process, owner) and process.status() != psutil.STATUS_ZOMBIE
    except (psutil.Error, KeyError, TypeError, ValueError):
        return False


def verified_listener(root, *, allow_legacy: bool = False) -> dict | None:
    """Return a live, ready, held same-user lease identity for managed checks.

    By default only a start-token lease qualifies, judged by that token and never by a
    wall-clock time. ``allow_legacy`` exists for the one consumer that cooperatively
    replaces a released listener at startup: a lease without ``start_token`` is then
    accepted on its exact recorded creation time. Neither path reads ``listener()``.
    """
    import psutil

    try:
        owner = json.loads((root / "serve.lock").read_text())
        record = json.loads((root / "listener.json").read_text())
        if (not isinstance(owner, dict) or type(owner.get("pid")) is not int
                or owner["pid"] <= 1 or not isinstance(owner.get("nonce"), str) or not owner["nonce"]
                or not _records_agree(owner, record)):
            return None
        str(record["host"]), int(record["port"])
        if "start_token" not in owner and not allow_legacy:
            return None
        if not lease_held(root):
            return None
        process = psutil.Process(owner["pid"])
        if (process.uids().real != os.getuid() or process.status() == psutil.STATUS_ZOMBIE
                or not _same_execution(process, owner)):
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
        owner = verified_listener(root, allow_legacy=True)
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
