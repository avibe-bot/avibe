"""Resident avault agent socket client.

The resident agent is the protected-tier delivery boundary: Python sends names,
    sealed envelopes, grant ids, and browser-sealed DEK blind boxes over a Unix socket.
User Vault plaintext and DEKs stay inside ``avault``. Only the domain-separated
system credential verbs deliver runtime values to their local consumer.
"""

from __future__ import annotations

import base64
import contextlib
from contextlib import contextmanager
import json
import logging
import os
import signal
import socket
import struct
import subprocess
import stat
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None

from config import paths
from core.process_isolation import KILL_SIGNAL, isolated_subprocess_kwargs, signal_process_tree
from vibe.i18n import t as backend_t

logger = logging.getLogger(__name__)

MAX_AGENT_FRAME_BYTES = 1024 * 1024
DEFAULT_AGENT_SOCKET_TIMEOUT = 20.0
DEFAULT_AGENT_START_TIMEOUT = 5.0
DEFAULT_AGENT_IDLE_TIMEOUT_SECS = 3600
DEFAULT_AGENT_DRAIN_GRACE_SECS = 5.0
AGENT_END_WAIT_SECS = 2.0
RESET_DEFERRED = object()


# Error-frame ``code`` avault 0.1.8+ sets when macOS Keychain has not yet
# approved the binary; older agents never send ``code``.
KEYCHAIN_AUTHORIZATION_REQUIRED_CODE = "keychain_authorization_required"


class AvaultAgentError(Exception):
    """The resident avault agent failed a request."""


class AvaultAgentAuthorizationRequiredError(AvaultAgentError):
    """The agent could not read the master key until the user authorizes avault."""


class AvaultAgentBinaryMismatchError(AvaultAgentError):
    """The resident agent does not match the current avault binary or store configuration."""


class AvaultAgentClient:
    """Length-prefixed JSON client for ``avault agent``."""

    def __init__(
        self,
        socket_path: str | Path | None = None,
        *,
        timeout: float | None = DEFAULT_AGENT_SOCKET_TIMEOUT,
        ensure_agent: Callable[[], None] | None = None,
    ) -> None:
        self.socket_path = Path(socket_path) if socket_path is not None else default_agent_socket_path()
        self.timeout = timeout
        self._ensure_agent = ensure_agent

    def request_frame(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Keep the wrapper for source calls: failures also carry metering data."""
        if not isinstance(payload, dict):
            raise AvaultAgentError("agent request payload must be an object")
        # File delivery is local-only, even for a preassembled wire frame.
        if payload.get("type") == "deliver.inject" and any(
            item.get("tier") == "source" or "source_envelope" in item for item in payload.get("secrets") or []
        ):
            raise AvaultAgentError("not_to_file")
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        if not body or len(body) > MAX_AGENT_FRAME_BYTES:
            raise AvaultAgentError("agent request frame size is invalid")
        response = self._round_trip(body)
        if not isinstance(response, dict):
            raise AvaultAgentError("agent returned malformed response")
        return response

    def request(self, payload: dict[str, Any]) -> dict[str, Any]:
        response = self.request_frame(payload)
        if response.get("ok") is not True:
            error = str(response.get("error") or "avault agent request failed")
            if response.get("code") == KEYCHAIN_AUTHORIZATION_REQUIRED_CODE:
                raise AvaultAgentAuthorizationRequiredError(error)
            raise AvaultAgentError(error)
        result = response.get("result")
        if not isinstance(result, dict):
            raise AvaultAgentError("agent returned malformed response")
        return result

    def _round_trip(self, body: bytes) -> Any:
        last_error: OSError | None = None
        request_error = False
        for attempt in range(2):
            if attempt == 1 and self._ensure_agent is None:
                break
            if attempt == 1:
                self._ensure_agent()
            write_started = False
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                    if self.timeout is not None:
                        sock.settimeout(self.timeout)
                    sock.connect(str(self.socket_path))
                    write_started = True
                    _write_frame(sock, body)
                    return _read_json_frame(sock)
            except FileNotFoundError as exc:
                last_error = exc
            except ConnectionRefusedError as exc:
                last_error = exc
            except OSError as exc:
                last_error = exc
                if write_started or attempt == 1:
                    request_error = write_started
                    break
        if request_error:
            detail = f": {last_error}" if last_error else ""
            raise AvaultAgentError(f"avault agent request failed{detail}")
        detail = f": {last_error}" if last_error else ""
        raise AvaultAgentError(f"failed to connect to avault agent{detail}")

    def system_seal(self, *, key: str, plaintext_bytes: bytes) -> dict[str, Any]:
        result = self.request({"type": "system.seal", "key": key,
                               "plaintext_b64": base64.b64encode(plaintext_bytes).decode("ascii")})
        envelope = result.get("envelope")
        if result.get("key") != key or not isinstance(envelope, dict) or envelope.get("domain") != "system" or envelope.get("key") != key:
            raise AvaultAgentError("invalid system.seal response")
        return envelope

    def system_unseal(self, *, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        opened = []
        for start in range(0, len(items), 128):
            chunk = items[start:start + 128]
            results = self.request({"type": "system.unseal", "items": chunk}).get("items")
            if not isinstance(results, list) or len(results) != len(chunk):
                raise AvaultAgentError("invalid system.unseal response")
            for request, item in zip(chunk, results):
                if not isinstance(item, dict) or item.get("key") != request["key"]:
                    raise AvaultAgentError("invalid system.unseal result identity")
                if item.get("ok") is True:
                    try:
                        plaintext = base64.b64decode(item["plaintext_b64"], validate=True)
                    except (KeyError, TypeError, ValueError):
                        raise AvaultAgentError("invalid system.unseal result") from None
                    opened.append({"key": request["key"], "ok": True, "plaintext_bytes": plaintext})
                else:
                    opened.append({"key": request["key"], "ok": False, "code": item.get("code", "avault_unavailable"),
                                   "error": item.get("error", "system credential unavailable")})
        return opened

    def pubkey(self) -> dict[str, Any]:
        return self.request({"type": "pubkey"})

    def grant(
        self,
        *,
        grant_id: str,
        ttl_secs: int,
        deks: list[dict[str, Any]],
        purpose: str = "deliver",
        scope_type: str | None = None,
        scope_ref: str | None = None,
    ) -> dict[str, Any]:
        payload = {
            "type": "grant",
            "grant_id": grant_id,
            "purpose": purpose,
            "ttl_secs": ttl_secs,
            "deks": deks,
        }
        if scope_type and scope_ref:
            payload["scope_type"] = scope_type
            payload["scope_ref"] = scope_ref
        return self.request(payload)

    def release(self, *, grant_id: str) -> dict[str, Any]:
        return self.request({"type": "release", "grant_id": grant_id})

    def deliver_run(
        self,
        *,
        grant_id: str,
        command: list[str],
        secrets: list[dict[str, Any]],
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = {
            "type": "deliver.run",
            "grant_id": grant_id,
            "command": command,
            "secrets": secrets,
        }
        if context is not None:
            payload["context"] = context
        return self.request(payload)

    def deliver_fetch(
        self,
        *,
        grant_id: str,
        name: str,
        envelope: dict[str, Any],
        request: dict[str, Any],
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = {
            "type": "deliver.fetch",
            "grant_id": grant_id,
            "auth": {
                "name": name,
                "tier": "protected",
                "envelope": envelope,
            },
            "request": request,
        }
        if context is not None:
            payload["context"] = context
        return self.request(payload)

    def deliver_inject(
        self,
        *,
        grant_id: str,
        path: str,
        fmt: str,
        secrets: list[dict[str, Any]],
    ) -> dict[str, Any]:
        return self.request(
            {
                "type": "deliver.inject",
                "grant_id": grant_id,
                "path": path,
                "format": fmt,
                "secrets": secrets,
            }
        )

    def totp(
        self,
        *,
        grant_id: str,
        name: str,
        tier: str,
        envelope: dict[str, Any],
        min_ttl_secs: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "type": "totp",
            "grant_id": grant_id,
            "name": name,
            "tier": tier,
            "envelope": envelope,
        }
        if min_ttl_secs is not None:
            payload["min_ttl_secs"] = min_ttl_secs
        return self.request(payload)


class AvaultAgentManager:
    """Start-on-demand supervisor for the long-lived resident agent."""

    def __init__(
        self,
        *,
        socket_path: str | Path | None = None,
        binary_resolver: Callable[[], str] | None = None,
        command_env: Callable[[str], dict[str, str] | None] | None = None,
        store_args: Callable[[], list[str]] | None = None,
        idle_timeout_secs: int = DEFAULT_AGENT_IDLE_TIMEOUT_SECS,
        start_timeout: float = DEFAULT_AGENT_START_TIMEOUT,
    ) -> None:
        self.socket_path = Path(socket_path) if socket_path is not None else default_agent_socket_path()
        self._binary_resolver = binary_resolver or _missing_binary_resolver
        self._store_args = store_args or (lambda: ["--store", "file"])
        self._spawned_store_args: list[str] | None = None
        self._command_env = command_env
        self.idle_timeout_secs = idle_timeout_secs
        self.start_timeout = start_timeout
        self._lock = threading.RLock()
        self._file_lock_fd: int | None = None
        self._file_lock_depth = 0
        self._process: subprocess.Popen | None = None
        self._spawned_binary: str | None = None
        self._spawned_identity: dict[str, Any] | None = None
        self._spawned_fingerprint: str | None = None

    @property
    def lock_path(self) -> Path:
        return self.socket_path.with_name(f"{self.socket_path.name}.lock")

    @contextmanager
    def lifecycle_lock(self, *, create_parent: bool = True, wait: bool = True) -> Iterator[None]:
        """Serialize resident-agent lifecycle transitions across threads and processes.

        With ``wait=False``, a lock another process holds raises ``BlockingIOError``.
        """
        with self._lock:
            if fcntl is None:
                yield
                return
            if self._file_lock_depth > 0:
                self._file_lock_depth += 1
                try:
                    yield
                finally:
                    self._file_lock_depth -= 1
                return
            parent = self.socket_path.parent
            if _socket_path_has_untrusted_symlink(self.socket_path):
                raise AvaultAgentError("refusing to operate on symlinked resident avault agent path")
            if create_parent:
                parent.mkdir(parents=True, exist_ok=True)
            elif not parent.is_dir():
                yield
                return
            fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._file_lock_fd = fd
                self._file_lock_depth = 1
                try:
                    yield
                finally:
                    self._file_lock_depth = 0
                    self._file_lock_fd = None
                    try:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
            finally:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def client(self, *, timeout: float | None = DEFAULT_AGENT_SOCKET_TIMEOUT) -> AvaultAgentClient:
        return AvaultAgentClient(self.socket_path, timeout=timeout, ensure_agent=self.ensure_running)

    def direct_client(self, *, timeout: float | None = DEFAULT_AGENT_SOCKET_TIMEOUT) -> AvaultAgentClient:
        """Connect directly to the verified socket without spawning behind the caller's guard."""
        return AvaultAgentClient(self.socket_path, timeout=timeout, ensure_agent=None)

    def ensure_running(self) -> None:
        if self._socket_responds():
            return
        with self.lifecycle_lock(create_parent=True):
            if self._socket_responds():
                return
            if self._process is not None and self._process.poll() is None:
                if self.socket_path.exists():
                    return
                if self._is_process_draining_locked(self._process):
                    self._process = None
                else:
                    self._terminate_process_locked()
            else:
                self._process = None
            if _socket_is_connectable(self.socket_path):
                raise AvaultAgentError(
                    "resident avault agent socket is busy; refusing to spawn over a live listener"
                )
            self._spawn_locked()
            self._wait_for_socket_locked()
            self._record_binary_identity_locked()

    def reset(self) -> Any:
        with self.lifecycle_lock(create_parent=False):
            self._terminate_process_locked()
            reaped = self._reap_superseded_agents_locked(keep_live_owner=False)
            if reaped is RESET_DEFERRED:
                return RESET_DEFERRED
            self._spawned_binary = None
            self._spawned_store_args = None
            self._spawned_identity = None
            self._spawned_fingerprint = None
            self.binary_identity_path.unlink(missing_ok=True)
            return reaped

    def detach_for_drain(self) -> bool:
        """Detach local manager tracking without signaling a draining resident agent."""
        with self.lifecycle_lock(create_parent=False):
            if _socket_path_has_untrusted_symlink(self.socket_path):
                return False
            if fcntl is not None and self._file_lock_fd is None:
                return False
            self._process = None
            self._spawned_binary = None
            self._spawned_store_args = None
            self._spawned_identity = None
            self._spawned_fingerprint = None
            self.binary_identity_path.unlink(missing_ok=True)
            return True

    def quarantine_for_drain(self, *, drain_secs: float = DEFAULT_AGENT_DRAIN_GRACE_SECS) -> bool:
        """Quarantine ``self.socket_path`` and protect the live agent PID while it drains.

        Records the current socket owner / matching agent PIDs in
        ``self.draining_state_path`` under the cross-process lifecycle lock BEFORE
        unlinking ``self.socket_path`` and ``self.binary_identity_path``. That way
        other processes (such as the service that spawned the agent, or a follow-up
        CLI) can spawn a clean replacement immediately without killing the old
        ``avault`` 0.1.18+ process while it finishes escalating child process-group
        cancellations and zeroizing DEKs.
        """
        with self.lifecycle_lock(create_parent=False):
            if _socket_path_has_untrusted_symlink(self.socket_path):
                return False
            if fcntl is not None and self._file_lock_fd is None:
                return False
            now = time.time()
            bounded_grace = min(max(float(drain_secs), 0.0), DEFAULT_AGENT_DRAIN_GRACE_SECS)
            drain_until = now + bounded_grace
            discovered: dict[int, float | None] = {}
            if self._process is not None and self._process.poll() is None:
                proc_pid = getattr(self._process, "pid", None)
                if type(proc_pid) is int and proc_pid > 1:
                    discovered[proc_pid] = _process_create_time(proc_pid)
            live_pid, _live_or_ambiguous = _probe_socket_owner_pid(self.socket_path)
            if type(live_pid) is int and live_pid > 1:
                discovered[live_pid] = _process_create_time(live_pid)
            for match_pid, match_ct in _matching_agent_processes(self.socket_path):
                discovered[match_pid] = match_ct
            entries = self._load_active_draining_entries_locked(now=now)
            by_pid: dict[int, dict[str, Any]] = {int(entry["pid"]): entry for entry in entries}
            for pid, create_time in discovered.items():
                by_pid[pid] = {
                    "pid": pid,
                    "create_time": create_time,
                    "recorded_at": now,
                    "drain_until": drain_until,
                }
            self._save_draining_entries_locked(list(by_pid.values()))
            try:
                mode = self.socket_path.lstat().st_mode
                if stat.S_ISSOCK(mode):
                    self.socket_path.unlink(missing_ok=True)
            except FileNotFoundError:
                pass
            self.binary_identity_path.unlink(missing_ok=True)
            self._process = None
            self._spawned_binary = None
            self._spawned_store_args = None
            self._spawned_identity = None
            self._spawned_fingerprint = None
            return True

    def reap_superseded_agents(self, *, keep_live_owner: bool = True) -> int:
        """Terminate orphaned or superseded ``avault agent`` processes bound to this socket path.

        When ``keep_live_owner`` is True, any live listener currently serving ``self.socket_path``
        is preserved (and if the socket is connectable or ambiguous but its peer PID cannot be
        attested, no process is terminated). Only same-UID ``avault agent`` processes whose
        ``--socket`` path matches ``self.socket_path`` are ever targeted.
        """
        with self.lifecycle_lock(create_parent=False):
            reaped = self._reap_superseded_agents_locked(keep_live_owner=keep_live_owner)
            return reaped if isinstance(reaped, int) else 0

    def _reap_superseded_agents_locked(self, *, keep_live_owner: bool) -> Any:
        if os.name == "nt":
            return 0
        # Never follow or reap through an untrusted symlink in Avibe-owned path components
        # (such as `.avibe`, `.avibe/run`, or `avault.sock` aliasing another home).
        if _socket_path_has_untrusted_symlink(self.socket_path):
            return RESET_DEFERRED
        # Require an actually held interprocess flock before scanning, signaling, or
        # authorizing filesystem cleanup so an initially absent run/ directory cannot race
        # a concurrent first spawn.
        if fcntl is not None and self._file_lock_fd is None:
            return RESET_DEFERRED
        keep_pids: set[int] = set(self._active_draining_pids_locked())
        reaped = 0
        socket_exists = False
        try:
            socket_exists = stat.S_ISSOCK(self.socket_path.lstat().st_mode)
        except FileNotFoundError:
            socket_exists = False
        except OSError:
            return RESET_DEFERRED
        if keep_live_owner:
            if self._process is not None and self._process.poll() is None:
                if type(self._process.pid) is int and self._process.pid > 1:
                    keep_pids.add(self._process.pid)
            if socket_exists:
                live_pid, connected_or_ambiguous = _probe_socket_owner_pid(self.socket_path)
                if live_pid is not None:
                    keep_pids.add(live_pid)
                elif connected_or_ambiguous:
                    # Socket appears live or ambiguous but peer PID could not be attested;
                    # fail closed so we never kill an active agent we could not identify.
                    return RESET_DEFERRED
        else:
            if socket_exists:
                live_pid, connected_or_ambiguous = _probe_socket_owner_pid(self.socket_path)
                if connected_or_ambiguous and live_pid is None:
                    # Do not turn an inconclusive owner probe into an unrestricted sweep or
                    # destructive cleanup; propagate deferred status to callers.
                    return RESET_DEFERRED
                if live_pid is not None:
                    if live_pid not in keep_pids and _terminate_verified_agent_pid(
                        live_pid, socket_path=self.socket_path
                    ):
                        reaped += 1
                    keep_pids.add(live_pid)

        reaped += _reap_matching_agent_processes(self.socket_path, keep_pids=keep_pids)
        return reaped

    def end_with_the_home(self) -> bool:
        """End the resident agent of a home that was stopped for good; True once it is gone.

        It loses its socket and ends by itself, which finishes a secret file it is writing and wipes the
        keys it holds. Signalling nothing, it acts only on the verified agent that owns this socket. An
        agent running a command (``vibe vault run`` in a terminal) keeps it: ending would cancel the command.
        """
        try:
            with self.lifecycle_lock(create_parent=False, wait=False):
                owner, _ = _probe_socket_owner_pid(self.socket_path)
                if owner is None:
                    return False
                born = dict(_matching_agent_processes(self.socket_path)).get(owner)
                if born is None or _agent_runs_a_command(owner) or not self.quarantine_for_drain():
                    return False
        except BlockingIOError:
            return False  # Somebody is starting or using it at this moment.
        deadline = time.monotonic() + AGENT_END_WAIT_SECS
        while _still_runs(owner, born):
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)
        return True

    def _has_existing_agent_locked(self) -> bool:
        if self._process is not None and self._process.poll() is None:
            return True
        for path in (self.socket_path, self.binary_identity_path):
            try:
                path.lstat()
                return True
            except FileNotFoundError:
                continue
        return False

    def ensure_current_binary(self, *, on_mismatch: Callable[[], None]) -> None:
        """Ensure a live resident agent runs the current binary and store args.

        When an existing socket or recorded identity does not match the current
        executable or store flags, invoke ``on_mismatch`` under the cross-process
        lifecycle lock before spawning a fresh agent so approvals never bind to
        a stale agent.
        """
        with self.lifecycle_lock(create_parent=True):
            if self.serves_current_binary():
                self.ensure_running()
                live_fp = self._socket_fingerprint()
                if self.serves_current_binary(fingerprint=live_fp):
                    return
            for attempt in range(2):
                if self._has_existing_agent_locked():
                    on_mismatch()
                try:
                    self.ensure_running()
                except AvaultAgentBinaryMismatchError:
                    if attempt == 0:
                        continue
                    on_mismatch()
                    raise
                live_fp = self._socket_fingerprint()
                if self.serves_current_binary(fingerprint=live_fp):
                    return
                if attempt == 0:
                    continue
                on_mismatch()
                raise AvaultAgentBinaryMismatchError(
                    "resident avault agent predates the installed avault binary; "
                    "the grant is missing or expired and must be approved again"
                )

    @property
    def binary_identity_path(self) -> Path:
        return self.socket_path.with_name(f"{self.socket_path.name}.binary.json")

    @property
    def draining_state_path(self) -> Path:
        return self.socket_path.with_name(f"{self.socket_path.name}.draining.json")

    def _load_active_draining_entries_locked(self, *, now: float | None = None) -> list[dict[str, Any]]:
        now = time.time() if now is None else now
        try:
            raw = json.loads(self.draining_state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, ValueError):
            with contextlib.suppress(OSError):
                self.draining_state_path.unlink(missing_ok=True)
            return []
        if not isinstance(raw, list):
            with contextlib.suppress(OSError):
                self.draining_state_path.unlink(missing_ok=True)
            return []
        active: list[dict[str, Any]] = []
        changed = False
        for item in raw:
            if not isinstance(item, dict):
                changed = True
                continue
            pid = item.get("pid")
            recorded_at = item.get("recorded_at")
            drain_until = item.get("drain_until")
            create_time = item.get("create_time")
            if (
                type(pid) is not int
                or pid <= 1
                or not isinstance(recorded_at, (int, float))
                or not isinstance(drain_until, (int, float))
                or (create_time is not None and not isinstance(create_time, (int, float)))
            ):
                changed = True
                continue
            if not (recorded_at - 1.0 <= now < drain_until and (drain_until - now) <= DEFAULT_AGENT_DRAIN_GRACE_SECS + 1.0):
                changed = True
                continue
            active.append(
                {
                    "pid": pid,
                    "create_time": float(create_time) if isinstance(create_time, (int, float)) else None,
                    "recorded_at": float(recorded_at),
                    "drain_until": float(drain_until),
                }
            )
        if changed:
            self._save_draining_entries_locked(active)
        return active

    def _save_draining_entries_locked(self, entries: list[dict[str, Any]]) -> None:
        if not entries:
            with contextlib.suppress(OSError):
                self.draining_state_path.unlink(missing_ok=True)
            return
        tmp = self.draining_state_path.with_name(f"{self.draining_state_path.name}.tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(entries, handle)
            os.replace(tmp, self.draining_state_path)
        except OSError:
            logger.warning("failed to record draining resident avault agent state", exc_info=True)

    def _active_draining_pids_locked(self) -> set[int]:
        protected: set[int] = set()
        for entry in self._load_active_draining_entries_locked():
            pid = entry["pid"]
            expected_ct = entry["create_time"]
            if expected_ct is None:
                continue
            actual_ct = _process_create_time(pid)
            if actual_ct is not None and abs(actual_ct - expected_ct) < 1e-3:
                protected.add(pid)
        return protected

    def _is_process_draining_locked(self, proc: subprocess.Popen | None) -> bool:
        if proc is None or proc.poll() is not None:
            return False
        pid = getattr(proc, "pid", None)
        if type(pid) is not int or pid <= 1:
            return False
        for entry in self._load_active_draining_entries_locked():
            if entry["pid"] != pid:
                continue
            expected_ct = entry["create_time"]
            if expected_ct is None:
                return True
            actual_ct = _process_create_time(pid)
            if actual_ct is not None and abs(actual_ct - expected_ct) < 1e-3:
                return True
        return False

    def recorded_identity(self) -> dict[str, Any] | None:
        with self.lifecycle_lock(create_parent=False):
            try:
                recorded = json.loads(self.binary_identity_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None
            return recorded if isinstance(recorded, dict) else None

    def serves_current_binary(self, *, fingerprint: str | None = None) -> bool:
        """Whether the resident agent was started here from the binary resolved now.

        A resident agent outlives a restart of the service and keeps running the executable it
        was started from, so a binary replaced on disk (or an agent this code did
        not start) says nothing about the code behind the socket.
        """
        with self.lifecycle_lock(create_parent=False):
            try:
                recorded = json.loads(self.binary_identity_path.read_text(encoding="utf-8"))
                current = _binary_identity(self._binary_resolver())
            except (OSError, ValueError, AvaultAgentError):
                return False
            # Legacy identity records only ever selected the file store.
            if not isinstance(recorded, dict):
                return False
            if recorded.pop("store_args", ["--store", "file"]) != self._store_args():
                return False
            recorded_fp = recorded.pop("fingerprint", None)
            if fingerprint is not None and recorded_fp != fingerprint:
                return False
            return current is not None and recorded == current

    def _record_binary_identity_locked(self) -> None:
        if self._spawned_binary is None:
            return
        post_identity = _binary_identity(self._spawned_binary)
        expected_pid = getattr(self._process, "pid", None)
        if type(expected_pid) is not int:
            expected_pid = None
        fp = self._spawned_fingerprint or self._socket_fingerprint(expected_pid=expected_pid)
        if (
            self._spawned_identity is None
            or post_identity != self._spawned_identity
            or not fp
            or (self._process is not None and self._process.poll() is not None)
        ):
            self._terminate_process_locked()
            try:
                mode = self.socket_path.lstat().st_mode
                if stat.S_ISSOCK(mode):
                    self.socket_path.unlink(missing_ok=True)
            except FileNotFoundError:
                pass
            self.binary_identity_path.unlink(missing_ok=True)
            self._spawned_binary = None
            self._spawned_store_args = None
            self._spawned_identity = None
            self._spawned_fingerprint = None
            raise AvaultAgentBinaryMismatchError(
                "avault binary changed or failed verification during resident agent startup; "
                "the grant is missing or expired and must be approved again"
            )
        identity = dict(self._spawned_identity)
        if self._spawned_store_args is not None:
            identity["store_args"] = self._spawned_store_args
        identity["fingerprint"] = fp
        tmp = self.binary_identity_path.with_name(f"{self.binary_identity_path.name}.tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(identity, handle)
            os.replace(tmp, self.binary_identity_path)
        except OSError:
            logger.warning("failed to record the resident avault agent binary", exc_info=True)

    def _spawn_locked(self) -> None:
        binary = self._binary_resolver()
        _ensure_agent_socket_parent(self.socket_path.parent)
        _remove_stale_agent_socket(self.socket_path)
        try:
            self.socket_path.lstat()
        except FileNotFoundError:
            pass
        else:
            raise AvaultAgentError("resident avault agent socket is already occupied; refusing to spawn")
        self.binary_identity_path.unlink(missing_ok=True)
        pre_identity = _binary_identity(binary)
        if pre_identity is None:
            raise AvaultAgentError("avault binary not found")
        self._spawned_binary = binary
        self._spawned_identity = pre_identity
        self._spawned_store_args = self._store_args()
        self._spawned_fingerprint = None
        spawn_cwd = (
            str(Path(binary).parent)
            if Path(binary).is_absolute() and Path(binary).parent.is_dir()
            else None
        )
        try:
            self._process = subprocess.Popen(
                [
                    binary,
                    "agent",
                    *self._spawned_store_args,
                    "--socket",
                    str(self.socket_path),
                    "--idle-timeout-secs",
                    str(self.idle_timeout_secs),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                cwd=spawn_cwd,
                env=self._command_env(binary) if self._command_env else None,
                **isolated_subprocess_kwargs(),
            )
        except FileNotFoundError as exc:
            raise AvaultAgentError("avault binary not found") from exc

    def _wait_for_socket_locked(self) -> None:
        deadline = time.monotonic() + self.start_timeout
        expected_pid = getattr(self._process, "pid", None)
        if type(expected_pid) is not int:
            expected_pid = None
        while time.monotonic() < deadline:
            if self._process is not None and self._process.poll() is not None:
                code = self._process.returncode
                self._process = None
                raise AvaultAgentError(f"avault agent exited during startup with code {code}")
            fp = self._socket_fingerprint(expected_pid=expected_pid)
            if fp is not None:
                if self._process is not None and self._process.poll() is not None:
                    code = self._process.returncode
                    self._process = None
                    raise AvaultAgentError(f"avault agent exited during startup with code {code}")
                self._spawned_fingerprint = fp
                return
            time.sleep(0.05)
        self._terminate_process_locked()
        raise AvaultAgentError("timed out waiting for avault agent socket")

    def _socket_fingerprint(self, *, expected_pid: int | None = None) -> str | None:
        if expected_pid is None:
            try:
                client = AvaultAgentClient(self.socket_path, timeout=0.5)
                payload = client.pubkey()
                fp = payload.get("fingerprint")
                return fp if isinstance(fp, str) and fp else None
            except AvaultAgentError:
                return None
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(0.5)
                sock.connect(str(self.socket_path))
                peer_pid = _socket_peer_pid(sock)
                if peer_pid != expected_pid:
                    return None
                _write_frame(sock, json.dumps({"type": "pubkey"}).encode("utf-8"))
                response = _read_json_frame(sock)
        except (OSError, AvaultAgentError):
            return None
        if not isinstance(response, dict) or response.get("ok") is not True:
            return None
        result = response.get("result")
        if not isinstance(result, dict):
            return None
        fp = result.get("fingerprint")
        return fp if isinstance(fp, str) and fp else None

    def _socket_responds(self) -> bool:
        return self._socket_fingerprint() is not None

    def _terminate_process_locked(self) -> None:
        proc = self._process
        self._process = None
        if proc is None or proc.poll() is not None:
            return
        if self._is_process_draining_locked(proc):
            return
        signal_process_tree(proc, signal.SIGTERM, logger, "avault agent")
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            signal_process_tree(proc, KILL_SIGNAL, logger, "avault agent")
            proc.wait(timeout=2)


def default_agent_socket_path() -> Path:
    return paths.get_vibe_remote_dir() / "run" / "avault.sock"


def _ensure_agent_socket_parent(path: Path) -> None:
    avibe_home = paths.get_vibe_remote_dir()
    avibe_home.mkdir(parents=True, exist_ok=True)
    avibe_home.chmod(0o700)
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o700)


def _socket_is_connectable(path: Path) -> bool:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISSOCK(mode):
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.2)
            sock.connect(str(path))
            return True
    except OSError:
        return False


def _socket_peer_credentials(sock: socket.socket) -> tuple[int | None, int | None]:
    """Return kernel-attested ``(pid, uid)`` for a connected local Unix socket."""
    try:
        if sys.platform == "darwin":
            # SOL_LOCAL (0), LOCAL_PEERPID (0x002) -> int32 pid
            pid = struct.unpack("i", sock.getsockopt(0, 0x002, 4))[0]
            uid: int | None = None
            try:
                # SOL_LOCAL (0), LOCAL_PEERCRED (0x001) -> struct xucred { u_int cr_version; uid_t cr_uid; ... }
                raw = sock.getsockopt(0, 0x001, 76)
                if len(raw) >= 8:
                    cr_version, cr_uid = struct.unpack("2I", raw[:8])
                    if cr_version == 0:
                        uid = int(cr_uid)
            except OSError:
                uid = None
            return (pid if type(pid) is int and pid > 1 else None), uid
        if sys.platform.startswith("linux"):
            # SO_PEERCRED -> struct ucred { pid_t pid; uid_t uid; gid_t gid; }
            so_peercred = getattr(socket, "SO_PEERCRED", None)
            if so_peercred is None:
                return None, None
            pid, uid_raw, _gid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, so_peercred, 12))
            return (pid if type(pid) is int and pid > 1 else None), int(uid_raw)
    except OSError:
        return None, None
    return None, None


def _socket_peer_pid(sock: socket.socket) -> int | None:
    return _socket_peer_credentials(sock)[0]


_MAX_SIDECAR_BYTES = 64 * 1024


def read_resident_agent_sidecar(socket_path: Path) -> dict[str, Any]:
    """Passively read ``<socket>.binary.json`` without following symlinks or mutating state."""
    sidecar_path = socket_path.with_name(f"{socket_path.name}.binary.json")
    if _socket_path_has_untrusted_symlink(sidecar_path):
        return {
            "present": True,
            "valid": False,
            "untrusted_symlink": True,
            "identity": None,
            "store_args": None,
            "fingerprint": None,
        }
    try:
        st = sidecar_path.lstat()
    except FileNotFoundError:
        return {
            "present": False,
            "valid": False,
            "untrusted_symlink": False,
            "identity": None,
            "store_args": None,
            "fingerprint": None,
        }
    except OSError:
        return {
            "present": True,
            "valid": False,
            "untrusted_symlink": False,
            "identity": None,
            "store_args": None,
            "fingerprint": None,
        }
    if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > _MAX_SIDECAR_BYTES:
        return {
            "present": True,
            "valid": False,
            "untrusted_symlink": stat.S_ISLNK(st.st_mode),
            "identity": None,
            "store_args": None,
            "fingerprint": None,
        }
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(sidecar_path, flags)
    except OSError:
        return {
            "present": True,
            "valid": False,
            "untrusted_symlink": False,
            "identity": None,
            "store_args": None,
            "fingerprint": None,
        }
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            raw = json.loads(handle.read(_MAX_SIDECAR_BYTES + 1))
    except (OSError, ValueError):
        return {
            "present": True,
            "valid": False,
            "untrusted_symlink": False,
            "identity": None,
            "store_args": None,
            "fingerprint": None,
        }
    if not isinstance(raw, dict):
        return {
            "present": True,
            "valid": False,
            "untrusted_symlink": False,
            "identity": None,
            "store_args": None,
            "fingerprint": None,
        }
    recorded = dict(raw)
    store_args = recorded.pop("store_args", ["--store", "file"])
    fingerprint = recorded.pop("fingerprint", None)
    identity_keys = {"binary", "dev", "ino", "size", "mtime_ns"}
    valid = (
        set(recorded.keys()) == identity_keys
        and isinstance(recorded.get("binary"), str)
        and isinstance(recorded.get("dev"), int)
        and isinstance(recorded.get("ino"), int)
        and isinstance(recorded.get("size"), int)
        and isinstance(recorded.get("mtime_ns"), int)
        and isinstance(store_args, list)
        and all(isinstance(arg, str) for arg in store_args)
        and isinstance(fingerprint, str)
        and bool(fingerprint)
    )
    return {
        "present": True,
        "valid": valid,
        "untrusted_symlink": False,
        "identity": recorded if valid else None,
        "store_args": list(store_args) if valid else None,
        "fingerprint": fingerprint if valid else None,
    }


def probe_resident_agent_peer(socket_path: Path, *, timeout: float = 0.5) -> dict[str, Any]:
    """Passively probe the resident ``avault`` Unix socket without spawning or resetting.

    Reads kernel peer credentials and requests the agent's ephemeral public-key
    fingerprint on the same connected socket so PID and fingerprint are bound
    to one peer without TOCTOU.
    """
    if _socket_path_has_untrusted_symlink(socket_path):
        return {
            "status": "untrusted_socket_path",
            "socket_present": False,
            "listening": False,
            "pid": None,
            "uid_matches": False,
            "fingerprint": None,
            "pubkey_status": None,
        }
    try:
        mode = socket_path.lstat().st_mode
    except FileNotFoundError:
        return {
            "status": "not_running",
            "socket_present": False,
            "listening": False,
            "pid": None,
            "uid_matches": None,
            "fingerprint": None,
            "pubkey_status": None,
        }
    except OSError:
        return {
            "status": "probe_failed",
            "socket_present": False,
            "listening": False,
            "pid": None,
            "uid_matches": None,
            "fingerprint": None,
            "pubkey_status": None,
        }
    if not stat.S_ISSOCK(mode):
        return {
            "status": "probe_failed",
            "socket_present": False,
            "listening": False,
            "pid": None,
            "uid_matches": None,
            "fingerprint": None,
            "pubkey_status": None,
        }
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(str(socket_path))
            peer_pid, peer_uid = _socket_peer_credentials(sock)
            uid_matches = (peer_uid == os.getuid()) if peer_uid is not None else None
            fingerprint: str | None = None
            pubkey_status = "unavailable"
            try:
                _write_frame(sock, json.dumps({"type": "pubkey"}).encode("utf-8"))
                response = _read_json_frame(sock)
                if isinstance(response, dict) and response.get("ok") is True:
                    result = response.get("result")
                    if isinstance(result, dict):
                        fp = result.get("fingerprint")
                        if isinstance(fp, str) and fp:
                            fingerprint = fp
                            pubkey_status = "ok"
                elif isinstance(response, dict) and "agent is busy" in str(response.get("error") or "").lower():
                    pubkey_status = "busy"
            except (OSError, AvaultAgentError):
                fingerprint = None
                pubkey_status = "unavailable"
            return {
                "status": "listening",
                "socket_present": True,
                "listening": True,
                "pid": peer_pid,
                "uid_matches": uid_matches,
                "fingerprint": fingerprint,
                "pubkey_status": pubkey_status,
            }
    except (FileNotFoundError, ConnectionRefusedError):
        return {
            "status": "not_running",
            "socket_present": True,
            "listening": False,
            "pid": None,
            "uid_matches": None,
            "fingerprint": None,
            "pubkey_status": None,
        }
    except OSError:
        return {
            "status": "probe_failed",
            "socket_present": True,
            "listening": False,
            "pid": None,
            "uid_matches": None,
            "fingerprint": None,
            "pubkey_status": None,
        }


def inspect_resident_agent_status(
    *,
    socket_path: Path,
    verified_binary: Any | None,
    staged_binary_identity: dict[str, Any] | None,
    expected_store_args: list[str],
    managed_unverified: bool = False,
    timeout: float = 0.5,
) -> dict[str, Any]:
    """Assemble a strictly read-only status report for the resident ``avault`` helper.

    Note: ``peer_matches_verified_binary`` proves same-UID ephemeral-pubkey
    consistency against the recorded sidecar for the staged binary, not kernel
    executable-image attestation; callers must never treat this diagnostic flag
    as an authorization boundary.
    """
    binary_verified = verified_binary is not None
    verified_version = str(verified_binary.version) if verified_binary is not None else None
    verified_sha256 = str(verified_binary.sha256) if verified_binary is not None else None
    verified_path = str(verified_binary.resolved_path) if verified_binary is not None else None

    if os.name == "nt":
        return {
            "ok": True,
            "supported": False,
            "status": "unsupported",
            "running": False,
            "pid": None,
            "binary_verified": binary_verified,
            "managed_binary_unverified": bool(managed_unverified),
            "verified_version": verified_version,
            "verified_sha256": verified_sha256,
            "verified_path": verified_path,
            "socket_present": False,
            "sidecar_present": False,
            "sidecar_matches_verified_binary": None,
            "peer_matches_sidecar": None,
            "peer_matches_verified_binary": None,
            "matches_verified_binary": None,
        }

    peer = probe_resident_agent_peer(socket_path, timeout=timeout)
    if peer["status"] == "untrusted_socket_path":
        return {
            "ok": True,
            "supported": True,
            "status": "untrusted_socket_path",
            "running": False,
            "pid": None,
            "binary_verified": binary_verified,
            "managed_binary_unverified": bool(managed_unverified),
            "verified_version": verified_version,
            "verified_sha256": verified_sha256,
            "verified_path": verified_path,
            "socket_present": False,
            "sidecar_present": False,
            "sidecar_matches_verified_binary": False,
            "peer_matches_sidecar": False,
            "peer_matches_verified_binary": False,
            "matches_verified_binary": False,
        }

    sidecar = read_resident_agent_sidecar(socket_path)
    sidecar_present = bool(sidecar["present"])
    expected_identity = dict(staged_binary_identity) if isinstance(staged_binary_identity, dict) else None

    if not sidecar_present:
        sidecar_matches_verified: bool | None = None
    elif not sidecar["valid"] or not binary_verified or expected_identity is None:
        sidecar_matches_verified = False
    else:
        sidecar_matches_verified = (
            sidecar["identity"] == expected_identity
            and sidecar["store_args"] == list(expected_store_args)
        )

    running = bool(peer["listening"])
    peer_pid = peer["pid"]
    peer_uid_matches = peer["uid_matches"]
    peer_fingerprint = peer["fingerprint"]
    pubkey_status = peer.get("pubkey_status")

    if not running:
        peer_matches_sidecar: bool | None = None
        peer_matches_verified: bool | None = None
        matches_verified: bool | None = None
        if peer["status"] == "probe_failed":
            overall_status = "probe_failed"
        elif not binary_verified:
            overall_status = "binary_unverified" if managed_unverified else "binary_missing"
        else:
            overall_status = "not_running"
    elif (
        not binary_verified
        or not sidecar_present
        or not sidecar["valid"]
        or sidecar_matches_verified is not True
        or peer_uid_matches is False
    ):
        # Confirmed sidecar, binary, or peer-UID mismatch.
        if pubkey_status == "ok" and sidecar["valid"] and peer_uid_matches is True:
            peer_matches_sidecar = peer_fingerprint == sidecar["fingerprint"]
        elif peer_uid_matches is False or not sidecar["valid"]:
            peer_matches_sidecar = False
        else:
            peer_matches_sidecar = None
        peer_matches_verified = False
        matches_verified = False
        overall_status = "mismatch"
    elif peer_pid is None or peer_uid_matches is not True or pubkey_status != "ok":
        # Sidecar matches the verified binary and peer UID did not contradict it,
        # but the peer PID/UID or ephemeral pubkey probe was busy or unavailable.
        peer_matches_sidecar = None
        peer_matches_verified = None
        matches_verified = None
        overall_status = "probe_failed"
    else:
        peer_matches_sidecar = peer_fingerprint == sidecar["fingerprint"]
        peer_matches_verified = bool(peer_matches_sidecar)
        matches_verified = peer_matches_verified
        overall_status = "ready" if matches_verified else "mismatch"

    return {
        "ok": True,
        "supported": True,
        "status": overall_status,
        "running": running,
        "pid": peer_pid,
        "binary_verified": binary_verified,
        "managed_binary_unverified": bool(managed_unverified),
        "verified_version": verified_version,
        "verified_sha256": verified_sha256,
        "verified_path": verified_path,
        "socket_present": bool(peer["socket_present"]),
        "sidecar_present": sidecar_present,
        "sidecar_matches_verified_binary": sidecar_matches_verified,
        "peer_matches_sidecar": peer_matches_sidecar,
        "peer_matches_verified_binary": peer_matches_verified,
        "matches_verified_binary": matches_verified,
    }


def _probe_socket_owner_pid(path: Path) -> tuple[int | None, bool]:
    """Return ``(peer_pid, live_or_ambiguous)`` for a Unix socket path.

    ``live_or_ambiguous`` is False only when the path is absent, not a socket, or
    definitively refused (no live listener). When True and ``peer_pid`` is None,
    callers preserving a live owner must fail closed.
    """
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None, False
    except OSError:
        return None, True
    if not stat.S_ISSOCK(mode):
        return None, False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.2)
            sock.connect(str(path))
            pid = _socket_peer_pid(sock)
            if type(pid) is int and pid > 1:
                return pid, True
            return None, True
    except (FileNotFoundError, ConnectionRefusedError):
        return None, False
    except OSError:
        return None, True


def _socket_path_has_untrusted_symlink(socket_path: Path) -> bool:
    """Return True if the socket entry or any Avibe-owned component below home is a symlink.

    Resolves the Avibe home directory (``paths.get_vibe_remote_dir()``) once via
    ``paths.physical_home()`` as the trust anchor (allowing symlinked homes such as
    ``~/.avibe -> /Volumes/...`` or legacy ``~/.vibe_remote``), then rejects symlinks on
    every Avibe-owned component strictly below that anchor (``run/``, any intermediate
    subdirectories, and ``avault.sock``). For non-home socket paths, both ``socket_path``
    and ``socket_path.parent`` are checked.
    """
    if ".." in socket_path.parts:
        return True
    candidates: list[Path] = []
    vibe_home = paths.get_vibe_remote_dir()
    physical_vibe_home = paths.physical_home(vibe_home)
    rel: Path | None = None
    for anchor in (vibe_home, physical_vibe_home):
        try:
            rel = socket_path.relative_to(anchor)
            break
        except ValueError:
            continue
    if rel is not None and rel.parts:
        cur = physical_vibe_home
        for part in rel.parts:
            cur = cur / part
            candidates.append(cur)
    else:
        candidates.extend([socket_path.parent, socket_path])
    for candidate in candidates:
        try:
            if candidate.is_symlink():
                return True
        except OSError:
            return True
    return False


def _canonical_socket_entry(path_str: str) -> tuple[str, str] | None:
    """Return ``(canonical_parent, basename)`` for an absolute socket path without following
    a symlink on the final socket entry or accepting parent-traversal (``..``) components.

    Relative paths and ``..`` segments are rejected so lexical collapsing can never alias a
    symlinked parent component onto this home's socket path.
    """
    if not path_str or not os.path.isabs(path_str):
        return None
    parts = Path(path_str).parts
    if ".." in parts:
        return None
    normalized = os.path.normpath(path_str)
    parent, name = os.path.split(normalized)
    if not parent or not name or name in {".", ".."}:
        return None
    try:
        if Path(parent).is_symlink():
            return None
        real_parent = os.path.realpath(parent)
    except OSError:
        return None
    return real_parent, name


def _exe_matches_avault(exe_path: str | None) -> bool:
    """Return True only when kernel-reported process image path is an ``avault`` executable.

    Handles upgraded/unlinked executables on Linux where ``/proc/<pid>/exe`` carries a
    trailing ``" (deleted)"`` suffix.
    """
    if not exe_path or not isinstance(exe_path, str):
        return False
    cleaned = exe_path[:-10] if exe_path.endswith(" (deleted)") else exe_path
    if not cleaned:
        return False
    return Path(cleaned).name.lower() in {"avault", "avault.exe"}


def _read_linux_proc_exe(pid: int) -> str:
    return os.readlink(f"/proc/{pid}/exe")


def _read_linux_proc_comm(pid: int) -> bytes:
    return Path(f"/proc/{pid}/comm").read_bytes()


def _proc_image_matches_avault(proc: Any, *, pid: int, psutil_mod: Any) -> bool:
    """Verify that a verified same-UID process runs the ``avault`` executable.

    Bypasses ``psutil.Process.exe()``'s ``argv[0]`` substitution and instance cache on
    real ``psutil.Process`` objects by reading ``/proc/<pid>/exe`` directly via
    ``os.readlink`` on Linux (and native ``proc._proc.exe()`` on other Unix hosts).
    Whenever the kernel executable path is readable, enforces a strict
    ``_exe_matches_avault()`` check. Only on Linux and only when ``/proc/<pid>/exe``
    raises kernel ``PermissionError`` / ``AccessDenied`` (as caused by ``avault``'s
    ``prctl(PR_SET_DUMPABLE, 0)``), falls back to verifying the exact kernel task-name
    bytes ``/proc/<pid>/comm == b"avault\\n"``.
    """
    proc_cls = getattr(psutil_mod, "Process", None)
    is_real_psutil = isinstance(proc_cls, type) and isinstance(proc, proc_cls)
    try:
        if sys.platform.startswith("linux") and is_real_psutil:
            exe_path = _read_linux_proc_exe(pid)
        elif is_real_psutil and hasattr(proc, "_proc") and hasattr(proc._proc, "exe"):
            exe_path = proc._proc.exe()
        else:
            exe_path = proc.exe()
    except (psutil_mod.AccessDenied, PermissionError):
        if not sys.platform.startswith("linux"):
            return False
        try:
            if is_real_psutil:
                return _read_linux_proc_comm(pid) == b"avault\n"
            comm = proc.name()
        except (psutil_mod.NoSuchProcess, psutil_mod.AccessDenied, psutil_mod.ZombieProcess, OSError):
            return False
        return isinstance(comm, str) and comm == "avault"
    except (psutil_mod.NoSuchProcess, psutil_mod.ZombieProcess, OSError):
        return False
    return _exe_matches_avault(exe_path)


def _cmdline_matches_avault_agent_socket(cmdline: list[str] | tuple[str, ...] | None, socket_path: Path) -> bool:
    """Return True only for an ``avault`` binary invoked as ``agent`` on absolute ``socket_path``."""
    if not cmdline or not isinstance(cmdline[0], str):
        return False
    if _socket_path_has_untrusted_symlink(socket_path):
        return False
    exe_name = Path(cmdline[0]).name.lower()
    if exe_name not in {"avault", "avault.exe"}:
        return False
    target_key = _canonical_socket_entry(str(socket_path))
    if target_key is None:
        return False
    args = list(cmdline[1:])
    idx = 0
    # Optional top-level `--store <backend>` / `--store=<backend>` before `agent`.
    while idx < len(args):
        token = args[idx]
        if token == "--store":
            idx += 2
            continue
        if token.startswith("--store="):
            idx += 1
            continue
        break
    if idx >= len(args) or args[idx] != "agent":
        return False
    agent_args = args[idx + 1 :]
    i = 0
    while i < len(agent_args):
        token = agent_args[i]
        candidate: str | None = None
        if token == "--socket" and i + 1 < len(agent_args):
            candidate = agent_args[i + 1]
            i += 2
        elif token.startswith("--socket="):
            candidate = token.split("=", 1)[1]
            i += 1
        else:
            i += 1
            continue
        if candidate and _canonical_socket_entry(candidate) == target_key:
            return True
    return False


def _terminate_verified_agent_pid(
    pid: int,
    *,
    socket_path: Path,
    expected_create_time: float | None = None,
) -> bool:
    if os.name == "nt" or type(pid) is not int or pid <= 1 or pid == os.getpid():
        return False
    try:
        import psutil
    except ImportError:
        return False
    try:
        proc = psutil.Process(pid)
        my_uid = os.getuid()
        uids = proc.uids()
        if uids.real != my_uid or getattr(uids, "effective", my_uid) != my_uid:
            return False
        create_time = proc.create_time()
        if not isinstance(create_time, (int, float)) or create_time <= 0:
            return False
        if expected_create_time is not None and create_time != expected_create_time:
            return False
        if not _proc_image_matches_avault(proc, pid=pid, psutil_mod=psutil):
            return False
        if not _cmdline_matches_avault_agent_socket(proc.cmdline(), socket_path):
            return False
        proc.terminate()
        try:
            proc.wait(timeout=1.5)
            return True
        except psutil.TimeoutExpired:
            # Re-verify UID, exact birth time, process image, and cmdline before SIGKILL.
            recheck_uids = proc.uids()
            if (
                proc.is_running()
                and recheck_uids.real == my_uid
                and getattr(recheck_uids, "effective", my_uid) == my_uid
                and proc.create_time() == create_time
                and _proc_image_matches_avault(proc, pid=pid, psutil_mod=psutil)
                and _cmdline_matches_avault_agent_socket(proc.cmdline(), socket_path)
            ):
                proc.kill()
                try:
                    proc.wait(timeout=1.0)
                except psutil.TimeoutExpired:
                    pass
            return True
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
        return False


def _agent_runs_a_command(pid: int) -> bool:
    """Whether the agent has a child, which is a command it delivers secrets to; unreadable counts as yes."""
    import psutil

    try:
        return bool(psutil.Process(pid).children())
    except psutil.NoSuchProcess:
        return False
    except (psutil.Error, OSError):
        return True


def _still_runs(pid: int, born: float) -> bool:
    import psutil

    try:
        proc = psutil.Process(pid)
        return abs(proc.create_time() - born) < 1e-3 and proc.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def _process_create_time(pid: int) -> float | None:
    if os.name == "nt" or type(pid) is not int or pid <= 1:
        return None
    try:
        import psutil
    except ImportError:
        return None
    try:
        ct = psutil.Process(pid).create_time()
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
        return None
    return float(ct) if isinstance(ct, (int, float)) and ct > 0 else None


def _matching_agent_processes(socket_path: Path) -> list[tuple[int, float]]:
    if os.name == "nt":
        return []
    if _socket_path_has_untrusted_symlink(socket_path):
        return []
    try:
        import psutil
    except ImportError:
        return []
    my_uid = os.getuid()
    my_pid = os.getpid()
    matches: list[tuple[int, float]] = []
    for proc in psutil.process_iter(["pid", "uids", "cmdline", "create_time"]):
        try:
            info = proc.info
            pid = info.get("pid")
            if type(pid) is not int or pid <= 1 or pid == my_pid:
                continue
            uids = info.get("uids")
            if uids is None or uids.real != my_uid or getattr(uids, "effective", my_uid) != my_uid:
                continue
            create_time = info.get("create_time")
            if not isinstance(create_time, (int, float)) or create_time <= 0:
                continue
            cmdline = info.get("cmdline")
            if not _cmdline_matches_avault_agent_socket(cmdline, socket_path):
                continue
            if hasattr(proc, "exe"):
                if not _proc_image_matches_avault(proc, pid=pid, psutil_mod=psutil):
                    continue
            elif not _exe_matches_avault(info.get("exe")):
                continue
            matches.append((pid, float(create_time)))
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
            continue
    return matches


def _reap_matching_agent_processes(socket_path: Path, *, keep_pids: set[int]) -> int:
    reaped = 0
    for pid, create_time in _matching_agent_processes(socket_path):
        if pid in keep_pids:
            continue
        if _terminate_verified_agent_pid(
            pid,
            socket_path=socket_path,
            expected_create_time=create_time,
        ):
            reaped += 1
    return reaped


def _remove_stale_agent_socket(path: Path) -> None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(mode):
        return
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.2)
            sock.connect(str(path))
            return
    except ConnectionRefusedError:
        path.unlink(missing_ok=True)
    except OSError:
        return


def _binary_identity(binary: str) -> dict[str, Any] | None:
    try:
        resolved = Path(binary).resolve()
        st = resolved.stat()
    except OSError:
        return None
    return {
        "binary": str(resolved),
        "dev": st.st_dev,
        "ino": st.st_ino,
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
    }


def _missing_binary_resolver() -> str:
    raise AvaultAgentError(backend_t("dependencies.avault.missing"))


def _write_frame(sock: socket.socket, body: bytes) -> None:
    sock.sendall(len(body).to_bytes(4, "big"))
    sock.sendall(body)


def _read_json_frame(sock: socket.socket) -> Any:
    length_bytes = _read_exact(sock, 4)
    length = int.from_bytes(length_bytes, "big")
    if length <= 0 or length > MAX_AGENT_FRAME_BYTES:
        raise AvaultAgentError("agent response frame size is invalid")
    body = _read_exact(sock, length)
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise AvaultAgentError("agent returned malformed JSON") from exc


def _read_exact(sock: socket.socket, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining:
        chunk = sock.recv(remaining)
        if not chunk:
            raise AvaultAgentError("agent closed the socket unexpectedly")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)
