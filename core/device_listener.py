"""Controller-owned voice listener launches; blocking lifecycle work stays off-loop.

The instance change lock orders lifecycle changes before plugin Store locks.
``verify_peer`` deliberately never takes that lock: it may be rechecked while
holding a Store lock at admission. Its registry lock only protects snapshots,
and is never held during filesystem, process, database or plugin calls.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass, field
import os
from pathlib import Path
import subprocess
import socket
import sqlite3
import threading
import time
from uuid import uuid4

import psutil
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.pool import NullPool
from sqlalchemy.exc import OperationalError

from core.control_ipc import UnixPeerIdentity
from core.daemon_pool import DaemonPool
from vibe.voicebox_settings import VoiceboxError


_windows_change_lock = threading.Lock()


def _checkpoint(deadline: float | None, cancelled: threading.Event | None) -> None:
    if cancelled is not None and cancelled.is_set():
        raise VoiceboxError("listener_cancelled")
    if deadline is not None and time.monotonic() >= deadline:
        raise VoiceboxError("listener_failed")


@contextmanager
def voicebox_change_lock(*, deadline: float | None = None, cancelled: threading.Event | None = None):
    """Serialize mutations off-loop; release before IPC.

    Windows cleanup retains process-local exclusion. Managed listeners remain
    POSIX-only. Lifecycle workers use bounded polling, ordinary UI callers keep
    the existing blocking API. Filesystem operations themselves are not realtime.
    """
    _checkpoint(deadline, cancelled)
    if os.name == "nt":
        while not _windows_change_lock.acquire(timeout=.02):
            _checkpoint(deadline, cancelled)
        try:
            _checkpoint(deadline, cancelled)
            yield
        finally:
            _windows_change_lock.release()
        return
    import fcntl
    from config.paths import get_state_dir

    root = get_state_dir()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(root / "voicebox-change.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if deadline is None and cancelled is None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        else:
            while True:
                _checkpoint(deadline, cancelled)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    time.sleep(.02)
        _checkpoint(deadline, cancelled)
        yield
    finally:
        os.close(fd)


@dataclass
class _Attempt:
    deadline: float
    cancelled: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)
    child: subprocess.Popen | None = None
    gate: socket.socket | None = None
    committed: bool = False


@dataclass(frozen=True)
class ManagedLaunch:
    model: str
    root: Path
    pid: int
    start_token: str
    lease_nonce: str
    launch_id: str


class ManagedListeners:
    """Authority comes only from this Controller's own Popen, never a registration."""

    def __init__(self, *, engine: Engine | None = None, timeout: float = 8.0):
        self._engine = engine
        self.timeout = timeout
        self._launches: dict[str, tuple[ManagedLaunch, subprocess.Popen]] = {}
        self._registry_lock = threading.Lock()
        self._active: _Attempt | None = None
        self._slot: _Attempt | None = None
        self._pool = DaemonPool(max_workers=1, thread_name_prefix="device-lifecycle")
        self._closed = False

    def _reserve(self) -> _Attempt:
        # This short slot covers probe + lifecycle. A timed-out waiter never
        # releases it: only the actual worker can admit another operation.
        with self._registry_lock:
            if self._closed:
                raise VoiceboxError("listener_cancelled")
            if self._slot is not None:
                raise VoiceboxError("busy")
            attempt = _Attempt(time.monotonic() + self.timeout)
            self._slot = attempt
            return attempt

    def _release(self, attempt: _Attempt) -> None:
        with self._registry_lock:
            if self._active is attempt:
                self._active = None
            if self._slot is attempt:
                self._slot = None
            attempt.done.set()

    def _discard(self, model: str, attempt: _Attempt) -> None:
        if attempt.child is not None and not attempt.committed:
            with self._registry_lock:
                current = self._launches.get(model)
                if current is not None and current[1] is attempt.child:
                    self._launches.pop(model)
            self._end_child(attempt.child)
            attempt.child = None

    @staticmethod
    def _revoke_gate(attempt: _Attempt) -> None:
        # Only the parent direction. The worker retains the child descriptor
        # until Popen returns, so cancellation cannot recycle a pass_fds number.
        if attempt.gate is not None:
            try:
                attempt.gate.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            attempt.gate.close()
            attempt.gate = None

    def _cancel(self, attempt: _Attempt) -> None:
        with self._registry_lock:
            attempt.cancelled.set()
            self._revoke_gate(attempt)

    def _run(self, model: str, startup: bool, attempt: _Attempt) -> ManagedLaunch:
        try:
            _checkpoint(attempt.deadline, attempt.cancelled)
            enabled, desired = self._read_intent(model, attempt)
            _checkpoint(attempt.deadline, attempt.cancelled)
            if not enabled:
                raise VoiceboxError("voice_hardware_off")
            if desired is not True and not (startup and desired is None):
                raise VoiceboxError("listener_not_desired")
            with self._registry_lock:
                _checkpoint(attempt.deadline, attempt.cancelled)
                self._active = attempt
            result = self._ensure(model, startup=startup, attempt=attempt)
            with self._registry_lock:
                if not attempt.committed:
                    _checkpoint(attempt.deadline, attempt.cancelled)
            return result
        except BaseException:
            self._discard(model, attempt)
            raise
        finally:
            with self._registry_lock:
                # COMMIT, if sent, precedes EOF on this ordered socket.
                self._revoke_gate(attempt)
            self._release(attempt)

    async def _settle(self, attempt: _Attempt, grace: float = .25) -> bool:
        """Give normal own-child cleanup a short grace; never join a stuck thread."""
        deadline = time.monotonic() + grace
        cancelled = False
        while not attempt.done.is_set() and time.monotonic() < deadline:
            try:
                await asyncio.sleep(min(.01, max(0, deadline - time.monotonic())))
            except asyncio.CancelledError:
                cancelled = True
                self._cancel(attempt)
        return cancelled

    async def ensure_async(self, model: str, *, startup: bool = False) -> ManagedLaunch:
        """One daemon worker; canceled/timed-out callers never surrender its slot."""
        from vibe.voicebox_settings import model_or_error

        if os.name == "nt":
            raise VoiceboxError("unsupported_platform")
        model = model_or_error(model)
        attempt = self._reserve()
        try:
            future = self._pool.submit(lambda: self._run(model, startup, attempt))
        except BaseException:
            self._release(attempt)
            raise
        pending = asyncio.wrap_future(future)
        # The worker may finish after the caller or its event loop has gone.
        # Consume errors without requiring that caller to rejoin it at shutdown.
        pending.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        try:
            while not pending.done():
                if attempt.cancelled.is_set():
                    raise asyncio.CancelledError
                remaining = attempt.deadline - time.monotonic()
                if remaining <= 0:
                    raise VoiceboxError("listener_failed")
                await asyncio.wait({pending}, timeout=min(.02, remaining))
            if attempt.cancelled.is_set():
                raise asyncio.CancelledError
            return pending.result()
        except BaseException:
            self._cancel(attempt)
            if await self._settle(attempt):
                raise asyncio.CancelledError from None
            raise

    def close(self) -> None:
        """Synchronously fence every caller and revoke peer authority before awaits."""
        with self._registry_lock:
            self._closed = True
            if self._slot is not None:
                self._slot.cancelled.set()
                self._revoke_gate(self._slot)
            self._launches.clear()
        # Keep the queued operation: it must run its cancellation check/finally
        # to relinquish the slot. There can be only one, and it is daemon-owned.
        self._pool.shutdown(wait=False)

    async def aclose(self) -> None:
        """Fence first, then allow at most 250 ms of ordinary cleanup.

        A stuck OS call cannot hold IPC cleanup or interpreter exit hostage.
        Its worker retains the slot and must recheck cancellation before effects
        when it resumes. A completed detached child retains legacy lifetime.
        """
        self.close()
        with self._registry_lock:
            attempt = self._slot
        if attempt is not None and await self._settle(attempt):
            raise asyncio.CancelledError

    @contextmanager
    def _intent_connection(self, attempt: _Attempt, *, write: bool = False):
        """Existing-only independent connection: no checkout, bootstrap or migration.

        Reads use mode=ro against already live state. Existing WAL read marks may
        change, but no durable product writes or recovery are requested. This
        assumes ordinary service connections stay open during the probe; fd and
        inode checks cannot prevent a concurrent external unlink or pool dispose.
        The legacy intent write uses the service's admitted writer; an explicitly
        supplied engine contributes its file path only.
        """
        from config.paths import get_sqlite_state_path
        from storage.registry_binding import IncompatibleDatabaseRevisionError, RegistryBinding

        _checkpoint(attempt.deadline, attempt.cancelled)
        engine = None
        try:
            if write and self._engine is None:
                from storage.db import try_admitted_sqlite_writer
                with try_admitted_sqlite_writer() as conn:
                    _checkpoint(attempt.deadline, attempt.cancelled)
                    yield conn
                    _checkpoint(attempt.deadline, attempt.cancelled)
                return
            path = self._engine.url.database if self._engine is not None else get_sqlite_state_path()
            if not path or str(path) == ":memory:":
                raise VoiceboxError("state_unavailable")
            binding = RegistryBinding(Path(path))
            _checkpoint(attempt.deadline, attempt.cancelled)
            if binding.identity is None or not binding.check().st_size:
                raise VoiceboxError("state_unavailable")
            wal_files = self._live_wal_files(binding.path) if not write else ()

            def check_files():
                binding.check()
                for path, fd, identity in wal_files:
                    current, opened = path.stat(), os.fstat(fd)
                    if (not current.st_size or (current.st_dev, current.st_ino) != identity
                            or (opened.st_dev, opened.st_ino) != identity):
                        raise VoiceboxError("state_unavailable")

            def connect():
                _checkpoint(attempt.deadline, attempt.cancelled)
                check_files()
                db = sqlite3.connect(binding.path.as_uri() + ("?mode=rw" if write else "?mode=ro"),
                                     uri=True, timeout=0)
                db.set_progress_handler(
                    lambda: int(attempt.cancelled.is_set() or time.monotonic() >= attempt.deadline), 32)
                return db

            engine = create_engine("sqlite://", creator=connect, poolclass=NullPool)
            with engine.connect() as conn:
                _checkpoint(attempt.deadline, attempt.cancelled)
                binding.check()
                if write:
                    conn.exec_driver_sql("BEGIN IMMEDIATE")
                yield conn
                _checkpoint(attempt.deadline, attempt.cancelled)
                check_files()
                if write:
                    conn.commit()
        except (OSError, psutil.Error, IncompatibleDatabaseRevisionError):
            raise VoiceboxError("state_unavailable") from None
        except (OperationalError, sqlite3.Error) as error:
            code = getattr(getattr(error, "orig", error), "sqlite_errorcode", 0) & 0xff
            _checkpoint(attempt.deadline, attempt.cancelled)
            busy = code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
            raise VoiceboxError("busy" if busy else "state_unavailable") from None
        finally:
            if engine is not None:
                engine.dispose()

    @staticmethod
    def _live_wal_files(path: Path) -> tuple:
        """Refuse WAL recovery unless this process already holds the live files.

        Do not duplicate/close SQLite fds: POSIX record locks belong to the
        process and closing another fd could release SQLite's locks. Evidence
        is checked before and after the independent read, without a shared
        factory/pool lock or a connection checkout. Concurrent last-connection
        close is outside this normal service-lifetime assumption.
        """
        opened = {Path(item.path): item.fd for item in psutil.Process().open_files()}
        db_fd = opened.get(path)
        if db_fd is None:
            raise VoiceboxError("state_unavailable")
        # Read the already owned descriptor without opening/closing an extra DB
        # fd, which could disturb process-scoped SQLite locks.
        header = os.pread(db_fd, 100, 0)
        if len(header) != 100 or not header.startswith(b"SQLite format 3\0"):
            raise VoiceboxError("state_unavailable")
        if header[18:20] != b"\x02\x02":
            # A rollback journal might require recovery. Optional restore never
            # attempts to distinguish a hot journal from an abandoned one.
            if Path(str(path) + "-journal").exists():
                raise VoiceboxError("state_unavailable")
            required = (path,)
        else:
            required = (path, Path(str(path) + "-wal"), Path(str(path) + "-shm"))
        observed = {item: item.stat() for item in required}
        if any(not info.st_size for info in observed.values()):
            raise VoiceboxError("state_unavailable")
        result = []
        for item, info in observed.items():
            fd = opened.get(item)
            if fd is None:
                raise VoiceboxError("state_unavailable")
            actual = os.fstat(fd)
            identity = (info.st_dev, info.st_ino)
            if (actual.st_dev, actual.st_ino) != identity:
                raise VoiceboxError("state_unavailable")
            result.append((item, fd, identity))
        return tuple(result)

    def _read_intent(self, model: str, attempt: _Attempt) -> tuple[bool, bool | None]:
        from storage import voice_hardware_setting

        with self._intent_connection(attempt) as conn:
            return (voice_hardware_setting.enabled(conn),
                    voice_hardware_setting.desired_running(conn, model))

    def _ensure(self, model: str, *, startup: bool, attempt: _Attempt) -> ManagedLaunch:
        """All blocking lifecycle work runs under one deadline and cancellation fence."""
        from core import voice_codec_runtime
        from storage import voice_hardware_setting
        from vibe import voicebox_settings as settings

        if os.name == "nt":
            raise VoiceboxError("unsupported_platform")
        model = settings.model_or_error(model)
        deadline, cancelled = attempt.deadline, attempt.cancelled
        with voicebox_change_lock(deadline=deadline, cancelled=cancelled):
            enabled, desired = self._read_intent(model, attempt)
            if not enabled:
                raise VoiceboxError("voice_hardware_off")
            service, _ = settings.load_plugin()
            if (service is None or getattr(service, "SESSION_BINDING_VERSION", None) != 1
                    or not callable(getattr(service, "launch", None))):
                raise VoiceboxError("plugin_unsupported")
            _checkpoint(deadline, cancelled)
            # Cheap absence only. Signature and load checks belong to the actual
            # CLI child (Codec runs before serve_v2), bounded by owned readiness.
            if (voice_codec_runtime.bundled_library() is None
                    and not (voice_codec_runtime.manager().runtime_dir / "current.json").is_file()):
                raise VoiceboxError("plugin_not_installed")
            root = settings.state_dir(model).absolute()
            try:
                status = service.status(root, deadline=deadline, cancelled=cancelled)
                _checkpoint(deadline, cancelled)
                if status.get("state") == "unavailable":
                    raise VoiceboxError("state_unavailable")
                binding = status.get("binding")
                if (startup and desired is None and status.get("paired")
                        and isinstance(binding, dict) and binding.get("confirmed_at") is not None):
                    _checkpoint(deadline, cancelled)
                    with self._intent_connection(attempt, write=True) as conn:
                        voice_hardware_setting.set_desired_running(conn, model, True)
                    desired = True
                if desired is not True:
                    raise VoiceboxError("listener_not_desired")
                with self._registry_lock:
                    current = self._launches.get(model)
                if current is not None and self._live(*current):
                    _checkpoint(deadline, cancelled)
                    return current[0]
                with self._registry_lock:
                    self._launches.pop(model, None)

                from avibe_device.v2_server import cooperative_stop_v2, lease_held, verified_listener

                if status.get("listener") is not None or (root.exists() and lease_held(root)):
                    if not startup:
                        raise VoiceboxError("listener_already_running")
                    if verified_listener(root, allow_legacy=True) is None:
                        raise VoiceboxError("listener_unverified")
                    _checkpoint(deadline, cancelled)
                    cooperative_stop_v2(root, source="runtime", deadline=deadline, cancelled=cancelled)
                # A live but non-ready previous child still belongs to us. It
                # must not be replaced while starting or losing its lease.
                if current is not None and current[1].poll() is None:
                    raise VoiceboxError("listener_still_running")
                # A cooperative stop may consume most of the budget. Read the
                # durable intent again immediately before preparing a new child.
                enabled, desired = self._read_intent(model, attempt)
                if not enabled:
                    raise VoiceboxError("voice_hardware_off")
                if desired is not True:
                    raise VoiceboxError("listener_not_desired")
                host = settings.lan_address()
                if host is None:
                    raise VoiceboxError("no_lan_address")
                _checkpoint(deadline, cancelled)
                parent_gate, child_gate = socket.socketpair()
                parent_gate.setblocking(False)
                try:
                    with self._registry_lock:
                        _checkpoint(deadline, cancelled)
                        attempt.gate = parent_gate
                    # The child cannot touch Codec/Store/listener until this
                    # actual Popen has returned and the Controller grants START.
                    child = service.launch(root, bind=host, port=settings.LISTENER_PORT,
                                           source="runtime" if startup else "settings",
                                           deadline=deadline, cancelled=cancelled,
                                           startup_fd=child_gate.fileno())
                    attempt.child = child
                finally:
                    child_gate.close()
                    if attempt.gate is not parent_gate:
                        parent_gate.close()
                try:
                    from vibe.runtime import process_start_token
                    token = process_start_token(child.pid)
                    if token is None:
                        raise VoiceboxError("listener_failed")
                    with self._registry_lock:
                        _checkpoint(deadline, cancelled)
                        if attempt.gate is None or attempt.gate.send(b"S") != 1:
                            raise VoiceboxError("listener_failed")
                    while child.poll() is None:
                        _checkpoint(deadline, cancelled)
                        owner = verified_listener(root)
                        if (owner is not None and owner["pid"] == child.pid
                                and owner["start_token"] == token):
                            launch = ManagedLaunch(model, root, child.pid, token, owner["nonce"], str(uuid4()))
                            if self._live(launch, child):
                                with self._registry_lock:
                                    _checkpoint(deadline, cancelled)
                                    # Delivery + detach is one cancellation fence.
                                    # No authority remains if the COMMIT write fails.
                                    if attempt.gate is None or attempt.gate.send(b"C") != 1:
                                        raise VoiceboxError("listener_failed")
                                    self._launches[model] = (launch, child)
                                    attempt.committed = True
                                return launch
                        if time.monotonic() >= deadline:
                            break
                        time.sleep(0.02)
                    raise VoiceboxError("listener_failed")
                except BaseException:
                    # Only this invocation's own Popen is stopped on failed start.
                    self._end_child(child)
                    attempt.child = None
                    raise
            except psutil.Error:
                raise VoiceboxError("listener_failed") from None
            except ValueError as error:
                raise VoiceboxError(getattr(error, "code", "listener_failed")) from None
            except OSError:
                raise VoiceboxError("listener_failed") from None

    @staticmethod
    def _end_child(child: subprocess.Popen) -> None:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=1)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=1)

    @staticmethod
    def _live(launch: ManagedLaunch, child: subprocess.Popen) -> bool:
        from avibe_device.v2_server import verified_listener

        if child.pid != launch.pid or child.poll() is not None:
            return False
        owner = verified_listener(launch.root)
        return (owner is not None and owner["pid"] == launch.pid and owner["start_token"] == launch.start_token
                and owner["nonce"] == launch.lease_nonce)

    def verify_peer(self, peer: UnixPeerIdentity | None) -> ManagedLaunch:
        """Check the server's kernel peer on every request, never a payload PID.

        No instance flock or Store lock is acquired here. Call in a worker,
        including when rechecking inside the caller's Store admission lock.
        """
        if os.name == "nt":
            raise VoiceboxError("unsupported_platform")
        if not isinstance(peer, UnixPeerIdentity) or peer.uid != os.getuid():
            raise VoiceboxError("listener_unverified")
        with self._registry_lock:
            candidates = tuple(self._launches.values())
        for launch, child in candidates:
            if peer.pid == launch.pid and self._live(launch, child):
                with self._registry_lock:
                    if self._launches.get(launch.model) == (launch, child):
                        return launch
        raise VoiceboxError("listener_unverified")
