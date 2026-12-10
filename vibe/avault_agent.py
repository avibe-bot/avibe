"""Resident avault agent socket client.

The resident agent is the protected-tier delivery boundary: Python sends names,
    sealed envelopes, grant ids, and browser-sealed DEK blind boxes over a Unix socket.
User Vault plaintext and DEKs stay inside ``avault``. Only the domain-separated
system credential verbs deliver runtime values to their local consumer.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import signal
import socket
import subprocess
import stat
import threading
import time
from pathlib import Path
from typing import Any, Callable

from config import paths
from core.process_isolation import KILL_SIGNAL, isolated_subprocess_kwargs, signal_process_tree
from vibe.i18n import t as backend_t

logger = logging.getLogger(__name__)

MAX_AGENT_FRAME_BYTES = 1024 * 1024
DEFAULT_AGENT_SOCKET_TIMEOUT = 20.0
DEFAULT_AGENT_START_TIMEOUT = 5.0
DEFAULT_AGENT_IDLE_TIMEOUT_SECS = 3600


# Error-frame ``code`` avault 0.1.8+ sets when macOS Keychain has not yet
# approved the binary; older agents never send ``code``.
KEYCHAIN_AUTHORIZATION_REQUIRED_CODE = "keychain_authorization_required"


class AvaultAgentError(Exception):
    """The resident avault agent failed a request."""


class AvaultAgentAuthorizationRequiredError(AvaultAgentError):
    """The agent could not read the master key until the user authorizes avault."""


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

    def request(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise AvaultAgentError("agent request payload must be an object")
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        if not body or len(body) > MAX_AGENT_FRAME_BYTES:
            raise AvaultAgentError("agent request frame size is invalid")
        response = self._round_trip(body)
        if not isinstance(response, dict):
            raise AvaultAgentError("agent returned malformed response")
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
                    opened.append({"key": request["key"], "ok": False, "code": item.get("code", "corrupt_envelope"),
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
        self._process: subprocess.Popen | None = None
        self._spawned_binary: str | None = None

    def client(self, *, timeout: float | None = DEFAULT_AGENT_SOCKET_TIMEOUT) -> AvaultAgentClient:
        return AvaultAgentClient(self.socket_path, timeout=timeout, ensure_agent=self.ensure_running)

    def ensure_running(self) -> None:
        if self._socket_responds():
            return
        with self._lock:
            if self._socket_responds():
                return
            if self._process is not None and self._process.poll() is None:
                if self.socket_path.exists():
                    return
                self._terminate_process_locked()
            else:
                self._process = None
            self._spawn_locked()
            self._wait_for_socket_locked()
            self._record_binary_identity_locked()

    def reset(self) -> None:
        with self._lock:
            self._terminate_process_locked()
            self._spawned_binary = None
            self._spawned_store_args = None
            self.binary_identity_path.unlink(missing_ok=True)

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
        executable or store flags, invoke ``on_mismatch`` under ``self._lock``
        before spawning a fresh agent so approvals never bind to a stale agent.
        """
        with self._lock:
            if self.serves_current_binary():
                self.ensure_running()
                if self.serves_current_binary():
                    return
            if self._has_existing_agent_locked():
                on_mismatch()
            self.ensure_running()
            if not self.serves_current_binary():
                on_mismatch()
                raise AvaultAgentError(
                    "resident avault agent predates the installed avault binary; "
                    "the grant is missing or expired and must be approved again"
                )

    @property
    def binary_identity_path(self) -> Path:
        return self.socket_path.with_name(f"{self.socket_path.name}.binary.json")

    def serves_current_binary(self) -> bool:
        """Whether the resident agent was started here from the binary resolved now.

        A resident agent outlives the service and keeps running the executable it
        was started from, so a binary replaced on disk (or an agent this code did
        not start) says nothing about the code behind the socket.
        """
        with self._lock:
            try:
                recorded = json.loads(self.binary_identity_path.read_text(encoding="utf-8"))
                current = _binary_identity(self._binary_resolver())
            except (OSError, ValueError, AvaultAgentError):
                return False
            # Legacy identity records only ever selected the file store.
            if isinstance(recorded, dict):
                if recorded.pop("store_args", ["--store", "file"]) != self._store_args():
                    return False
            return isinstance(recorded, dict) and current is not None and recorded == current

    def _record_binary_identity_locked(self) -> None:
        identity = _binary_identity(self._spawned_binary) if self._spawned_binary else None
        if identity is None:
            return
        if self._spawned_store_args is not None:
            identity["store_args"] = self._spawned_store_args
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
        self.binary_identity_path.unlink(missing_ok=True)
        self._spawned_binary = binary
        self._spawned_store_args = self._store_args()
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
                env=self._command_env(binary) if self._command_env else None,
                **isolated_subprocess_kwargs(),
            )
        except FileNotFoundError as exc:
            raise AvaultAgentError("avault binary not found") from exc

    def _wait_for_socket_locked(self) -> None:
        deadline = time.monotonic() + self.start_timeout
        while time.monotonic() < deadline:
            if self._process is not None and self._process.poll() is not None:
                code = self._process.returncode
                self._process = None
                raise AvaultAgentError(f"avault agent exited during startup with code {code}")
            if self._socket_responds():
                return
            time.sleep(0.05)
        self._terminate_process_locked()
        raise AvaultAgentError("timed out waiting for avault agent socket")

    def _socket_responds(self) -> bool:
        try:
            client = AvaultAgentClient(self.socket_path, timeout=0.5)
            client.pubkey()
            return True
        except AvaultAgentError:
            return False

    def _terminate_process_locked(self) -> None:
        proc = self._process
        self._process = None
        if proc is None or proc.poll() is not None:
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
    return {"binary": str(resolved), "size": st.st_size, "mtime_ns": st.st_mtime_ns}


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
