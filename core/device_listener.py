"""Controller-owned voice listener launches; all methods run off the event loop.

The instance change lock orders lifecycle changes before plugin Store locks.
``verify_peer`` deliberately never takes that lock: it may be rechecked while
holding a Store lock at admission. Its registry lock only protects snapshots,
and is never held during filesystem, process, database or plugin calls.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
import threading
import time
from uuid import uuid4

import psutil
from sqlalchemy.engine import Engine

from core.control_ipc import UnixPeerIdentity
from vibe.voicebox_settings import VoiceboxError


@contextmanager
def voicebox_change_lock():
    """Serialize Controller/UI mutations for this instance; release before IPC."""
    if os.name == "nt":
        raise VoiceboxError("unsupported_platform")
    import fcntl
    from config.paths import get_state_dir

    root = get_state_dir()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(root / "voicebox-change.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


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

    @property
    def engine(self) -> Engine:
        if self._engine is None:
            from storage.db import get_cached_sqlite_engine

            self._engine = get_cached_sqlite_engine()
        return self._engine

    def ensure(self, model: str, *, startup: bool = False) -> ManagedLaunch:
        """Read durable eligible intent and ensure our child, without adopting one.

        Only Controller startup may migrate absent legacy intent or cooperatively
        retire a verified old listener. Errors leave desired intent intact.
        """
        from core import voice_codec_runtime
        from storage import voice_hardware_setting
        from vibe import voicebox_settings as settings

        model = settings.model_or_error(model)
        with voicebox_change_lock():
            with self.engine.connect() as conn:
                enabled = voice_hardware_setting.enabled(conn)
                desired = voice_hardware_setting.desired_running(conn, model)
            if not enabled:
                raise VoiceboxError("voice_hardware_off")
            service, _ = settings.load_plugin()
            if (service is None or getattr(service, "SESSION_BINDING_VERSION", None) != 1
                    or not callable(getattr(service, "launch", None))):
                raise VoiceboxError("plugin_unsupported")
            if voice_codec_runtime.status()["state"] != "installed":
                raise VoiceboxError("plugin_not_installed")
            root = settings.state_dir(model).absolute()
            try:
                status = service.status(root)
                if status.get("state") == "unavailable":
                    raise VoiceboxError("state_unavailable")
                binding = status.get("binding")
                if (startup and desired is None and status.get("paired")
                        and isinstance(binding, dict) and binding.get("confirmed_at") is not None):
                    with self.engine.begin() as conn:
                        voice_hardware_setting.set_desired_running(conn, model, True)
                    desired = True
                if desired is not True:
                    raise VoiceboxError("listener_not_desired")
                with self._registry_lock:
                    current = self._launches.get(model)
                if current is not None and self._live(*current):
                    return current[0]
                with self._registry_lock:
                    self._launches.pop(model, None)

                from avibe_device.v2_server import cooperative_stop_v2, lease_held, verified_listener

                if status.get("listener") is not None or (root.exists() and lease_held(root)):
                    if not startup:
                        raise VoiceboxError("listener_already_running")
                    if verified_listener(root) is None:
                        raise VoiceboxError("listener_unverified")
                    cooperative_stop_v2(root, source="runtime", timeout=self.timeout)
                # A live but non-ready previous child still belongs to us. It
                # must not be replaced while starting or losing its lease.
                if current is not None and current[1].poll() is None:
                    raise VoiceboxError("listener_still_running")
                host = settings.lan_address()
                if host is None:
                    raise VoiceboxError("no_lan_address")
                child = service.launch(root, bind=host, port=settings.LISTENER_PORT,
                                       source="runtime" if startup else "settings")
                try:
                    created = psutil.Process(child.pid).create_time()
                    deadline = time.monotonic() + self.timeout
                    while child.poll() is None:
                        owner = verified_listener(root)
                        if (owner is not None and owner["pid"] == child.pid
                                and owner["created"] == created):
                            launch = ManagedLaunch(model, root, child.pid, created, owner["nonce"], str(uuid4()))
                            if self._live(launch, child):
                                with self._registry_lock:
                                    self._launches[model] = (launch, child)
                                return launch
                        if time.monotonic() >= deadline:
                            break
                        time.sleep(0.02)
                    raise VoiceboxError("listener_failed")
                except BaseException:
                    # Only this invocation's own Popen is stopped on failed start.
                    self._end_child(child)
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
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)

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
