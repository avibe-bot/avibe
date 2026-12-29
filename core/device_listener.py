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
import sqlite3
import threading
import time
from uuid import uuid4

import psutil
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError

from core.control_ipc import UnixPeerIdentity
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


@dataclass(frozen=True)
class ManagedLaunch:
    model: str
    root: Path
    pid: int
    created: float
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
        self._closed = False

    @property
    def engine(self) -> Engine:
        if self._engine is None:
            from storage.db import get_cached_sqlite_engine

            self._engine = get_cached_sqlite_engine()
        return self._engine

    def _reserve(self) -> _Attempt:
        # No executor is scheduled until this short in-memory decision succeeds.
        with self._registry_lock:
            if self._closed:
                raise VoiceboxError("listener_cancelled")
            if self._active is not None:
                raise VoiceboxError("busy")
            attempt = _Attempt(time.monotonic() + self.timeout)
            self._active = attempt
            return attempt

    def _release(self, attempt: _Attempt, *, unless_cancelled: bool = False) -> bool:
        with self._registry_lock:
            if unless_cancelled and attempt.cancelled.is_set():
                return False
            if self._active is attempt:
                self._active = None
            attempt.done.set()
            return True

    def _discard(self, model: str, attempt: _Attempt) -> None:
        if attempt.child is not None:
            with self._registry_lock:
                current = self._launches.get(model)
                if current is not None and current[1] is attempt.child:
                    self._launches.pop(model)
            self._end_child(attempt.child)
            attempt.child = None

    def _cancel(self, attempt: _Attempt) -> None:
        with self._registry_lock:
            attempt.cancelled.set()

    def ensure(self, model: str, *, startup: bool = False) -> ManagedLaunch:
        """Synchronous worker API; startup alone may migrate or replace a holder."""
        attempt = self._reserve()
        try:
            result = self._ensure(model, startup=startup, attempt=attempt)
            # Complete atomically against aclose, including sync worker callers.
            if not self._release(attempt, unless_cancelled=True):
                self._discard(model, attempt)
                raise VoiceboxError("listener_cancelled")
            return result
        finally:
            self._release(attempt)

    async def ensure_async(self, model: str, *, startup: bool = False) -> ManagedLaunch:
        """Reserve before scheduling; cancellation joins and cleans our actual child."""
        from core.runtime_work import land_step

        attempt = self._reserve()
        try:
            result, cancelled = await land_step(
                asyncio.to_thread(self._ensure, model, startup=startup, attempt=attempt),
                on_cancel=lambda: self._cancel(attempt),
            )
            if cancelled or attempt.cancelled.is_set():
                # Cancellation can race the worker's successful registration.
                # Retire only a child spawned by this attempt, never a prior one.
                result.exception()
                if attempt.child is not None:
                    ended, _ = await land_step(asyncio.to_thread(self._discard, model, attempt))
                    ended.result()
                raise asyncio.CancelledError
            return result.result()
        finally:
            self._release(attempt)

    async def aclose(self) -> None:
        """Fence new work and join the active owner; healthy detached children stay.

        The lifecycle budget is shared across waits. Failed-child termination has
        its own bounded two-second cleanup budget. Kernel/filesystem calls are not
        promised hard realtime. Polling the completion event needs no extra worker.
        """
        from core.runtime_work import land_step

        with self._registry_lock:
            self._closed = True
            attempt = self._active
            if attempt is not None:
                attempt.cancelled.set()
        if attempt is not None:
            async def joined():
                while not attempt.done.is_set():
                    await asyncio.sleep(.01)
            result, cancelled = await land_step(joined())
            result.result()
            if cancelled:
                raise asyncio.CancelledError

    @contextmanager
    def _intent_connection(self, attempt: _Attempt, *, write: bool = False):
        """Do not turn optional intent reads/migration into a long SQLite wait."""
        try:
            with self.engine.connect() as conn:
                previous = conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one()
                try:
                    _checkpoint(attempt.deadline, attempt.cancelled)
                    milliseconds = max(1, min(50, int((attempt.deadline - time.monotonic()) * 1000)))
                    conn.exec_driver_sql(f"PRAGMA busy_timeout={milliseconds}")
                    yield conn
                    if write:
                        _checkpoint(attempt.deadline, attempt.cancelled)
                        conn.commit()
                finally:
                    conn.rollback()
                    conn.exec_driver_sql(f"PRAGMA busy_timeout={previous}")
        except OperationalError as error:
            code = getattr(error.orig, "sqlite_errorcode", 0) & 0xff
            busy = code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
            raise VoiceboxError("busy" if busy else "state_unavailable") from None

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
            with self._intent_connection(attempt) as conn:
                enabled = voice_hardware_setting.enabled(conn)
                desired = voice_hardware_setting.desired_running(conn, model)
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
                    if verified_listener(root) is None:
                        raise VoiceboxError("listener_unverified")
                    _checkpoint(deadline, cancelled)
                    cooperative_stop_v2(root, source="runtime", deadline=deadline, cancelled=cancelled)
                # A live but non-ready previous child still belongs to us. It
                # must not be replaced while starting or losing its lease.
                if current is not None and current[1].poll() is None:
                    raise VoiceboxError("listener_still_running")
                host = settings.lan_address()
                if host is None:
                    raise VoiceboxError("no_lan_address")
                _checkpoint(deadline, cancelled)
                child = service.launch(root, bind=host, port=settings.LISTENER_PORT,
                                       source="runtime" if startup else "settings",
                                       deadline=deadline, cancelled=cancelled)
                attempt.child = child
                try:
                    created = psutil.Process(child.pid).create_time()
                    while child.poll() is None:
                        _checkpoint(deadline, cancelled)
                        owner = verified_listener(root)
                        if (owner is not None and owner["pid"] == child.pid
                                and owner["created"] == created):
                            launch = ManagedLaunch(model, root, child.pid, created, owner["nonce"], str(uuid4()))
                            if self._live(launch, child):
                                with self._registry_lock:
                                    _checkpoint(deadline, cancelled)
                                    self._launches[model] = (launch, child)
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
        return (owner is not None and owner["pid"] == launch.pid and owner["created"] == launch.created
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
