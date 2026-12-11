"""Resident avault agent socket client.

The resident agent is the protected-tier delivery boundary: Python sends names,
sealed envelopes, grant ids, and browser-sealed DEK blind boxes over a Unix
socket. User Vault plaintext and DEKs stay inside ``avault``. Only the
domain-separated system credential verbs deliver runtime values to their local
consumer.
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
import json
import logging
import os
import signal
import socket
import stat
import struct
import subprocess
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
from core.avault_verification import (
    AvaultReceiptStorageUnavailableError,
    AvaultVerificationError,
    VerifiedAvaultLaunch,
    avault_binary_name_for_target,
    build_avault_subprocess_env,
    clear_agent_launch_receipt,
    expected_avault_binary_digest,
    lookup_verified_avault_version,
    prepare_verified_avault_launch,
    read_agent_launch_receipt,
    verify_avault_binary_for_status,
    verify_staged_avault_path,
    version_at_least,
    write_agent_launch_receipt,
)
from core.process_isolation import KILL_SIGNAL, isolated_subprocess_kwargs, signal_process_tree
from vibe.i18n import t as backend_t
from vibe.runtime import process_start_token

logger = logging.getLogger(__name__)

MAX_AGENT_FRAME_BYTES = 1024 * 1024
DEFAULT_AGENT_SOCKET_TIMEOUT = 20.0
DEFAULT_AGENT_START_TIMEOUT = 5.0
DEFAULT_AGENT_IDLE_TIMEOUT_SECS = 3600
RESET_DEFERRED = object()
_RECEIPT_UNSET = object()


# Error-frame ``code`` avault 0.1.8+ sets when macOS Keychain has not yet
# approved the binary; older agents never send ``code``.
KEYCHAIN_AUTHORIZATION_REQUIRED_CODE = "keychain_authorization_required"


class AvaultAgentError(Exception):
    """The resident avault agent failed a request."""


class AvaultAgentAuthorizationRequiredError(AvaultAgentError):
    """The agent could not read the master key until the user authorizes avault."""


class AvaultAgentBinaryMismatchError(AvaultAgentError):
    """The resident agent does not match the current avault binary or store configuration."""


class AvaultAgentReceiptStorageError(AvaultAgentError):
    """The OS-runtime receipt store could not be validated; fail closed without detaching."""


class AvaultAgentIndeterminateError(AvaultAgentError):
    """Resident agent probe or peer attestation was inconclusive; fail closed without detaching."""


class AvaultAgentClient:
    """Length-prefixed JSON client for ``avault agent``."""

    def __init__(
        self,
        socket_path: str | Path | None = None,
        *,
        timeout: float | None = DEFAULT_AGENT_SOCKET_TIMEOUT,
        ensure_agent: Callable[[], None] | None = None,
        peer_verifier: Callable[[socket.socket], None] | None = None,
    ) -> None:
        self.socket_path = Path(socket_path) if socket_path is not None else default_agent_socket_path()
        self.timeout = timeout
        self._ensure_agent = ensure_agent
        self._peer_verifier = peer_verifier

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
                    if self._peer_verifier is not None:
                        self._peer_verifier(sock)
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


def _default_staged_verifier(exec_path: str, sha256: str, target: str) -> bool:
    version = lookup_verified_avault_version(target, sha256)
    if version is None:
        return False
    expected = expected_avault_binary_digest(version, target)
    if expected is None or expected[0] != sha256:
        return False
    return verify_staged_avault_path(
        exec_path,
        expected_sha256=sha256,
        expected_size=expected[1],
        expected_binary_name=avault_binary_name_for_target(target),
    )


def _default_current_digest(binary_resolver: Callable[[], str]) -> str | None:
    try:
        binary = binary_resolver()
    except Exception:  # noqa: BLE001
        return None
    verified = verify_avault_binary_for_status(binary)
    return verified.sha256 if verified is not None else None


class AvaultAgentManager:
    """Start-on-demand supervisor for the long-lived resident agent."""

    def __init__(
        self,
        *,
        socket_path: str | Path | None = None,
        binary_resolver: Callable[[], str] | None = None,
        launch_preparer: Callable[[], VerifiedAvaultLaunch] | None = None,
        current_digest_resolver: Callable[[], str | None] | None = None,
        version_lookup: Callable[[str, str], str | None] | None = None,
        staged_verifier: Callable[[str, str, str], bool] | None = None,
        home_dir: Callable[[], Path] | None = None,
        command_env: Callable[[str], dict[str, str] | None] | None = None,
        store_args: Callable[[], list[str]] | None = None,
        idle_timeout_secs: int = DEFAULT_AGENT_IDLE_TIMEOUT_SECS,
        start_timeout: float = DEFAULT_AGENT_START_TIMEOUT,
    ) -> None:
        self.socket_path = Path(socket_path) if socket_path is not None else default_agent_socket_path()
        self._binary_resolver = binary_resolver or _missing_binary_resolver
        self._launch_preparer = launch_preparer
        self._current_digest_resolver = current_digest_resolver
        self._version_lookup = version_lookup or lookup_verified_avault_version
        self._staged_verifier = staged_verifier or _default_staged_verifier
        self._home_dir_resolver = home_dir
        self._store_args = store_args or (lambda: ["--store", "file"])
        self._spawned_store_args: list[str] | None = None
        self._command_env = command_env or (lambda _binary: build_avault_subprocess_env(deliver_run=False))
        self.idle_timeout_secs = idle_timeout_secs
        self.start_timeout = start_timeout
        self._lock = threading.RLock()
        self._file_lock_fd: int | None = None
        self._file_lock_depth = 0
        self._process: subprocess.Popen | None = None
        self._spawned_launch: VerifiedAvaultLaunch | None = None
        self._spawned_fingerprint: str | None = None

    def _home_dir(self) -> Path:
        if self._home_dir_resolver is not None:
            return Path(os.path.realpath(str(self._home_dir_resolver())))
        return paths.physical_home(paths.get_vibe_remote_dir())

    def _canonical_socket_str(self) -> str:
        parent = os.path.realpath(str(self.socket_path.parent))
        return os.path.join(parent, self.socket_path.name)

    def _prepare_launch(self) -> VerifiedAvaultLaunch:
        if self._launch_preparer is not None:
            return self._launch_preparer()
        binary = self._binary_resolver()
        try:
            return prepare_verified_avault_launch(candidate_path=binary)
        except AvaultVerificationError as exc:
            raise AvaultAgentError(str(exc)) from exc

    def _current_expected_digest(self) -> str | None:
        if self._current_digest_resolver is not None:
            return self._current_digest_resolver()
        if self._launch_preparer is not None:
            try:
                return self._launch_preparer().sha256
            except Exception:  # noqa: BLE001
                return None
        return _default_current_digest(self._binary_resolver)

    @property
    def lock_path(self) -> Path:
        return self.socket_path.with_name(f"{self.socket_path.name}.lock")

    @property
    def binary_identity_path(self) -> Path:
        """Legacy in-home sidecar path (never trusted for attestation; unlinked on reset/spawn)."""
        return self.socket_path.with_name(f"{self.socket_path.name}.binary.json")

    @contextmanager
    def lifecycle_lock(self, *, create_parent: bool = True) -> Iterator[None]:
        """Serialize resident-agent lifecycle transitions across threads and processes."""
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
                fcntl.flock(fd, fcntl.LOCK_EX)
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

    def _make_peer_verifier(
        self,
        *,
        min_version: str | None = None,
        expected_fingerprint: str | None = None,
    ) -> Callable[[socket.socket], None]:
        def _verify(sock: socket.socket) -> None:
            self._attest_connected_socket(
                sock,
                min_version=min_version,
                expected_fingerprint=expected_fingerprint,
            )

        return _verify

    def client(
        self,
        *,
        timeout: float | None = DEFAULT_AGENT_SOCKET_TIMEOUT,
        min_version: str | None = None,
    ) -> AvaultAgentClient:
        return AvaultAgentClient(
            self.socket_path,
            timeout=timeout,
            ensure_agent=self.ensure_running,
            peer_verifier=self._make_peer_verifier(min_version=min_version),
        )

    def direct_client(
        self,
        *,
        timeout: float | None = DEFAULT_AGENT_SOCKET_TIMEOUT,
        min_version: str | None = None,
    ) -> AvaultAgentClient:
        """Connect directly to the verified socket without spawning behind the caller's guard."""
        return AvaultAgentClient(
            self.socket_path,
            timeout=timeout,
            ensure_agent=None,
            peer_verifier=self._make_peer_verifier(min_version=min_version),
        )

    def _read_receipt_or_raise(self) -> dict[str, Any] | None:
        try:
            return read_agent_launch_receipt(home_dir=self._home_dir(), socket_path=self.socket_path)
        except AvaultReceiptStorageUnavailableError as exc:
            raise AvaultAgentReceiptStorageError(str(exc)) from exc

    def recorded_identity_strict(self) -> dict[str, Any] | None:
        """Read authoritative OS-runtime receipt; raise on inaccessible/untrusted storage."""
        with self.lifecycle_lock(create_parent=False):
            return self._read_receipt_or_raise()

    def recorded_identity(self) -> dict[str, Any] | None:
        try:
            return self.recorded_identity_strict()
        except AvaultAgentReceiptStorageError:
            return None

    def _validate_receipt_binding(
        self,
        receipt: dict[str, Any],
        *,
        peer_pid: int | None,
        peer_uid: int | None,
        min_version: str | None = None,
        expected_fingerprint: str | None = None,
    ) -> str:
        """Validate receipt fields and live peer credentials; return authenticated version."""
        if receipt.get("schema") != 2:
            raise AvaultAgentBinaryMismatchError("resident avault agent receipt schema is unsupported")
        if receipt.get("home_id") != str(self._home_dir()):
            raise AvaultAgentBinaryMismatchError("resident avault agent receipt belongs to another home")
        if receipt.get("socket_path") != self._canonical_socket_str():
            raise AvaultAgentBinaryMismatchError("resident avault agent receipt socket mismatch")
        if receipt.get("store_args") != self._store_args():
            raise AvaultAgentBinaryMismatchError("resident avault agent store configuration changed")
        receipt_fp = receipt.get("fingerprint")
        if not isinstance(receipt_fp, str) or not receipt_fp:
            raise AvaultAgentBinaryMismatchError("resident avault agent receipt is missing fingerprint")
        if expected_fingerprint is not None and receipt_fp != expected_fingerprint:
            raise AvaultAgentBinaryMismatchError("resident avault agent fingerprint mismatch")

        receipt_pid = receipt.get("pid")
        receipt_token = receipt.get("start_token")
        if type(receipt_pid) is not int or receipt_pid <= 1 or not isinstance(receipt_token, str) or not receipt_token:
            raise AvaultAgentBinaryMismatchError("resident avault agent receipt is missing process identity")

        if os.name != "nt":
            if peer_uid is None or peer_pid is None:
                raise AvaultAgentIndeterminateError(
                    "resident avault agent socket peer credentials are unavailable"
                )
            if peer_uid != os.getuid() or peer_pid != receipt_pid:
                raise AvaultAgentBinaryMismatchError("resident avault agent socket peer does not match launch receipt")
            live_token = process_start_token(peer_pid)
            if live_token is None:
                if _pid_is_definitely_gone(peer_pid):
                    raise AvaultAgentBinaryMismatchError("resident avault agent process exited during verification")
                raise AvaultAgentIndeterminateError(
                    "resident avault agent process start token is unavailable"
                )
            if live_token != receipt_token:
                raise AvaultAgentBinaryMismatchError("resident avault agent process identity changed")

        target = receipt.get("target")
        sha256 = receipt.get("sha256")
        exec_path = receipt.get("exec_path")
        if not isinstance(target, str) or not isinstance(sha256, str) or not isinstance(exec_path, str):
            raise AvaultAgentBinaryMismatchError("resident avault agent receipt is missing binary identity")

        # Never read a trusted version from the receipt itself; derive it from the code-owned table.
        authenticated_version = self._version_lookup(target, sha256)
        if authenticated_version is None:
            raise AvaultAgentBinaryMismatchError("resident avault agent binary digest is not in the verified release table")
        if min_version is not None and not version_at_least(authenticated_version, min_version):
            raise AvaultAgentBinaryMismatchError(
                f"resident avault agent {authenticated_version} is older than required {min_version}"
            )
        if not self._staged_verifier(exec_path, sha256, target):
            raise AvaultAgentBinaryMismatchError("resident avault agent staged executable failed verification")
        return authenticated_version

    def _attest_connected_socket(
        self,
        sock: socket.socket,
        *,
        min_version: str | None = None,
        expected_fingerprint: str | None = None,
    ) -> str:
        if _socket_path_has_untrusted_symlink(self.socket_path):
            raise AvaultAgentError("refusing to talk over symlinked resident avault agent path")
        peer_pid, peer_uid = _socket_peer_credentials(sock)
        receipt = self._read_receipt_or_raise()
        if receipt is None:
            raise AvaultAgentBinaryMismatchError(
                "resident avault agent has no verified launch receipt; "
                "the grant is missing or expired and must be approved again"
            )
        return self._validate_receipt_binding(
            receipt,
            peer_pid=peer_pid,
            peer_uid=peer_uid,
            min_version=min_version,
            expected_fingerprint=expected_fingerprint,
        )

    def inspect_live_agent(
        self,
        *,
        fingerprint: str | None = None,
        min_version: str | None = None,
    ) -> str:
        """Inspect live socket + OS-runtime receipt.

        Returns one of:
        - ``"current"``: live attested peer matches current binary, store args, fingerprint, and floor
        - ``"absent"``: no live socket and no stale receipt/sidecar
        - ``"mismatch"``: confirmed absent/mismatched receipt or binary/store mismatch
        - ``"storage_unavailable"``: receipt store could not be validated (do NOT detach or expire grants)
        - ``"indeterminate"``: transient socket probe/stat error (do NOT detach or expire grants)
        """
        with self.lifecycle_lock(create_parent=False):
            try:
                receipt = self._read_receipt_or_raise()
            except AvaultAgentReceiptStorageError:
                return "storage_unavailable"

            try:
                mode = self.socket_path.lstat().st_mode
                socket_is_sock = stat.S_ISSOCK(mode)
            except FileNotFoundError:
                socket_is_sock = False
            except OSError:
                return "indeterminate"

            if not socket_is_sock:
                return "mismatch" if receipt is not None else "absent"

            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                    sock.settimeout(0.5)
                    sock.connect(str(self.socket_path))
                    peer_pid, peer_uid = _socket_peer_credentials(sock)
            except (FileNotFoundError, ConnectionRefusedError):
                return "mismatch" if receipt is not None else "absent"
            except OSError:
                return "indeterminate"

            if receipt is None:
                return "mismatch"
            try:
                self._validate_receipt_binding(
                    receipt,
                    peer_pid=peer_pid,
                    peer_uid=peer_uid,
                    min_version=min_version,
                    expected_fingerprint=fingerprint,
                )
            except AvaultAgentReceiptStorageError:
                return "storage_unavailable"
            except AvaultAgentIndeterminateError:
                return "indeterminate"
            except AvaultAgentBinaryMismatchError:
                return "mismatch"
            except AvaultAgentError:
                return "indeterminate"

            current_digest = self._current_expected_digest()
            if not current_digest or receipt.get("sha256") != current_digest:
                return "mismatch"
            return "current"

    def serves_current_binary(self, *, fingerprint: str | None = None, min_version: str | None = None) -> bool:
        """Whether the live resident agent was started here from the verified binary resolved now."""
        return self.inspect_live_agent(fingerprint=fingerprint, min_version=min_version) == "current"

    def ensure_running(self) -> None:
        if self._socket_responds():
            return
        with self.lifecycle_lock(create_parent=True):
            if self._socket_responds():
                return
            if self._process is not None and self._process.poll() is None:
                if self.socket_path.exists():
                    return
                self._terminate_process_locked()
            else:
                self._process = None
            if _socket_is_connectable(self.socket_path):
                # Never adopt or spawn over an unattested live listener without explicit rotation.
                raise AvaultAgentBinaryMismatchError(
                    "resident avault agent socket has an unattested listener; refusing to adopt"
                )
            self._spawn_locked()
            self._wait_for_socket_locked()
            self._record_binary_identity_locked()

    def _verify_current_live_agent_locked(self, *, min_version: str | None = None) -> str:
        """Confirm a ``current`` live agent responds with its attested fingerprint.

        Returns ``"current"``, ``"mismatch"``, or ``"absent"``. Raises
        :class:`AvaultAgentReceiptStorageError` or :class:`AvaultAgentIndeterminateError`
        without mutating or rotating when storage or the pubkey probe is inconclusive.
        """
        probe_status, live_fp = self._probe_current_fingerprint(min_version=min_version)
        if probe_status == "storage_unavailable":
            raise AvaultAgentReceiptStorageError(
                "resident avault agent receipt storage is unavailable; refusing to rotate live agent"
            )
        if probe_status == "ok" and live_fp is not None:
            fp_state = self.inspect_live_agent(fingerprint=live_fp, min_version=min_version)
            if fp_state == "storage_unavailable":
                raise AvaultAgentReceiptStorageError(
                    "resident avault agent receipt storage is unavailable; refusing to rotate live agent"
                )
            if fp_state == "indeterminate":
                raise AvaultAgentIndeterminateError(
                    "resident avault agent socket probe was inconclusive; refusing to rotate live agent"
                )
            return fp_state
        if probe_status == "indeterminate":
            recheck = self.inspect_live_agent(min_version=min_version)
            if recheck == "storage_unavailable":
                raise AvaultAgentReceiptStorageError(
                    "resident avault agent receipt storage is unavailable; refusing to rotate live agent"
                )
            if recheck in {"current", "indeterminate"}:
                raise AvaultAgentIndeterminateError(
                    "resident avault agent pubkey probe timed out or was inconclusive; refusing to rotate live agent"
                )
            return recheck
        return probe_status

    def ensure_current_binary(
        self,
        *,
        on_mismatch: Callable[[], None],
        min_version: str | None = None,
    ) -> None:
        """Ensure a live resident agent runs the current verified binary and store args.

        Fails closed WITHOUT calling ``on_mismatch`` or detaching a live listener
        when receipt storage cannot be validated or a socket/pubkey probe is inconclusive.
        """
        with self.lifecycle_lock(create_parent=True):
            state = self.inspect_live_agent(min_version=min_version)
            if state == "storage_unavailable":
                raise AvaultAgentReceiptStorageError(
                    "resident avault agent receipt storage is unavailable; refusing to rotate live agent"
                )
            if state == "indeterminate":
                raise AvaultAgentIndeterminateError(
                    "resident avault agent socket probe was inconclusive; refusing to rotate live agent"
                )
            if state == "current":
                verified_state = self._verify_current_live_agent_locked(min_version=min_version)
                if verified_state == "current":
                    return
                state = verified_state
            for attempt in range(2):
                if attempt > 0:
                    state = self.inspect_live_agent(min_version=min_version)
                    if state == "storage_unavailable":
                        raise AvaultAgentReceiptStorageError(
                            "resident avault agent receipt storage is unavailable; refusing to rotate live agent"
                        )
                    if state == "indeterminate":
                        raise AvaultAgentIndeterminateError(
                            "resident avault agent socket probe was inconclusive; refusing to rotate live agent"
                        )
                    if state == "current":
                        verified_state = self._verify_current_live_agent_locked(min_version=min_version)
                        if verified_state == "current":
                            return
                        state = verified_state
                if state == "mismatch" or (state == "absent" and self._has_existing_agent_locked()):
                    on_mismatch()
                try:
                    self.ensure_running()
                except AvaultAgentBinaryMismatchError:
                    if attempt == 0:
                        continue
                    on_mismatch()
                    raise
                post_state = self._verify_current_live_agent_locked(min_version=min_version)
                if post_state == "current":
                    return
                if attempt == 0:
                    continue
                on_mismatch()
                raise AvaultAgentBinaryMismatchError(
                    "resident avault agent predates the installed avault binary; "
                    "the grant is missing or expired and must be approved again"
                )

    def reset(self) -> Any:
        with self.lifecycle_lock(create_parent=False):
            # Complete ALL preflight checks (symlink, flock, single receipt read) BEFORE
            # mutating or terminating any process so a deferred reset never causes any
            # destructive side effect.
            preflight_receipt: Any = None
            if os.name != "nt":
                if _socket_path_has_untrusted_symlink(self.socket_path):
                    return RESET_DEFERRED
                if fcntl is not None and self._file_lock_fd is None:
                    return RESET_DEFERRED
                try:
                    preflight_receipt = self._read_receipt_or_raise()
                except AvaultAgentReceiptStorageError:
                    return RESET_DEFERRED
            self._terminate_process_locked()
            reaped = self._reap_superseded_agents_locked(
                keep_live_owner=False,
                validated_receipt=preflight_receipt,
            )
            self._spawned_launch = None
            self._spawned_store_args = None
            self._spawned_fingerprint = None
            clear_agent_launch_receipt(home_dir=self._home_dir(), socket_path=self.socket_path)
            self.binary_identity_path.unlink(missing_ok=True)
            if not _socket_path_has_untrusted_symlink(self.socket_path):
                try:
                    mode = self.socket_path.lstat().st_mode
                    if stat.S_ISSOCK(mode):
                        self.socket_path.unlink(missing_ok=True)
                except FileNotFoundError:
                    pass
                except OSError:
                    pass
            return reaped

    def reap_superseded_agents(self, *, keep_live_owner: bool = True) -> int:
        """Identity-bound cleanup for receipt-attested agents only.

        Never signals an unattested PID merely on ``argv`` / ``cmdline``.
        """
        with self.lifecycle_lock(create_parent=False):
            reaped = self._reap_superseded_agents_locked(keep_live_owner=keep_live_owner)
            return reaped if isinstance(reaped, int) else 0

    def _reap_superseded_agents_locked(
        self,
        *,
        keep_live_owner: bool,
        validated_receipt: Any = _RECEIPT_UNSET,
    ) -> Any:
        if os.name == "nt":
            return 0
        if validated_receipt is _RECEIPT_UNSET:
            if _socket_path_has_untrusted_symlink(self.socket_path):
                return RESET_DEFERRED
            if fcntl is not None and self._file_lock_fd is None:
                return RESET_DEFERRED
            try:
                receipt = self._read_receipt_or_raise()
            except AvaultAgentReceiptStorageError:
                return RESET_DEFERRED
        else:
            receipt = validated_receipt
        if keep_live_owner or receipt is None:
            return 0
        if (
            receipt.get("schema") != 2
            or receipt.get("home_id") != str(self._home_dir())
            or receipt.get("socket_path") != self._canonical_socket_str()
        ):
            return 0
        pid = receipt.get("pid")
        start_token = receipt.get("start_token")
        if type(pid) is not int or pid <= 1 or not isinstance(start_token, str) or not start_token:
            return 0
        if _terminate_receipted_agent_pid(pid, expected_start_token=start_token):
            return 1
        return 0

    def _has_existing_agent_locked(self) -> bool:
        if self._process is not None and self._process.poll() is None:
            return True
        for path in (self.socket_path, self.binary_identity_path):
            try:
                path.lstat()
                return True
            except FileNotFoundError:
                continue
        try:
            return self._read_receipt_or_raise() is not None
        except AvaultAgentReceiptStorageError:
            return False

    def _record_binary_identity_locked(self) -> None:
        launch = self._spawned_launch
        if launch is None:
            return
        expected_pid = getattr(self._process, "pid", None)
        if type(expected_pid) is not int or expected_pid <= 1:
            expected_pid = None
        fp = self._spawned_fingerprint or self._socket_fingerprint(expected_pid=expected_pid)
        start_token = process_start_token(expected_pid) if expected_pid is not None else None
        staged_ok = self._staged_verifier(launch.exec_path, launch.sha256, launch.target)
        if (
            not staged_ok
            or not fp
            or expected_pid is None
            or not start_token
            or (self._process is not None and self._process.poll() is not None)
        ):
            self._terminate_process_locked()
            try:
                mode = self.socket_path.lstat().st_mode
                if stat.S_ISSOCK(mode):
                    self.socket_path.unlink(missing_ok=True)
            except FileNotFoundError:
                pass
            clear_agent_launch_receipt(home_dir=self._home_dir(), socket_path=self.socket_path)
            self.binary_identity_path.unlink(missing_ok=True)
            self._spawned_launch = None
            self._spawned_store_args = None
            self._spawned_fingerprint = None
            raise AvaultAgentBinaryMismatchError(
                "avault binary changed or failed verification during resident agent startup; "
                "the grant is missing or expired and must be approved again"
            )
        try:
            write_agent_launch_receipt(
                home_dir=self._home_dir(),
                socket_path=self.socket_path,
                pid=expected_pid,
                start_token=start_token,
                exec_path=launch.exec_path,
                sha256=launch.sha256,
                target=launch.target,
                store_args=list(self._spawned_store_args or []),
                fingerprint=fp,
            )
            self.binary_identity_path.unlink(missing_ok=True)
        except AvaultReceiptStorageUnavailableError as exc:
            self._terminate_process_locked()
            try:
                mode = self.socket_path.lstat().st_mode
                if stat.S_ISSOCK(mode):
                    self.socket_path.unlink(missing_ok=True)
            except FileNotFoundError:
                pass
            raise AvaultAgentReceiptStorageError(str(exc)) from exc

    def _spawn_locked(self) -> None:
        launch = self._prepare_launch()
        _ensure_agent_socket_parent(self.socket_path.parent)
        _remove_stale_agent_socket(self.socket_path)
        try:
            self.socket_path.lstat()
        except FileNotFoundError:
            pass
        else:
            raise AvaultAgentError("resident avault agent socket is already occupied; refusing to spawn")
        clear_agent_launch_receipt(home_dir=self._home_dir(), socket_path=self.socket_path)
        self.binary_identity_path.unlink(missing_ok=True)
        self._spawned_launch = launch
        self._spawned_store_args = self._store_args()
        self._spawned_fingerprint = None
        try:
            self._process = subprocess.Popen(
                [
                    launch.exec_path,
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
                cwd=launch.exec_dir,
                env=self._command_env(launch.exec_path) if self._command_env else None,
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

    def _probe_current_fingerprint(self, *, min_version: str | None = None) -> tuple[str, str | None]:
        """Probe a live attested agent for its fingerprint without collapsing timeouts to mismatch."""
        for timeout in (0.5, 2.0):
            try:
                client = self.direct_client(timeout=timeout, min_version=min_version)
                payload = client.pubkey()
                fp = payload.get("fingerprint")
                if isinstance(fp, str) and fp:
                    return "ok", fp
                return "indeterminate", None
            except AvaultAgentReceiptStorageError:
                return "storage_unavailable", None
            except AvaultAgentBinaryMismatchError:
                return "mismatch", None
            except AvaultAgentIndeterminateError:
                continue
            except AvaultAgentError as exc:
                lowered = str(exc).lower()
                if any(
                    marker in lowered
                    for marker in ("no such file", "connection refused", "not found", "not running")
                ):
                    return "absent", None
                continue
        return "indeterminate", None

    def _socket_fingerprint(self, *, expected_pid: int | None = None) -> str | None:
        if expected_pid is None:
            try:
                client = self.direct_client(timeout=0.5)
                payload = client.pubkey()
                fp = payload.get("fingerprint")
                return fp if isinstance(fp, str) and fp else None
            except AvaultAgentReceiptStorageError:
                raise
            except AvaultAgentError:
                return None
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(0.5)
                sock.connect(str(self.socket_path))
                peer_pid, peer_uid = _socket_peer_credentials(sock)
                if peer_pid != expected_pid or (os.name != "nt" and peer_uid != os.getuid()):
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
    """Return kernel-reported ``(peer_pid, peer_uid)`` for a connected Unix stream socket."""
    try:
        if sys.platform == "darwin":
            # SOL_LOCAL (0), LOCAL_PEERPID (0x002) -> int32 pid
            pid = struct.unpack("i", sock.getsockopt(0, 0x002, 4))[0]
            # SOL_LOCAL (0), LOCAL_PEERCRED (0x001) -> struct xucred { u32 cr_version; u32 cr_uid; ... }
            raw = sock.getsockopt(0, 0x001, 76)
            cr_version, cr_uid = struct.unpack_from("II", raw, 0)
            if cr_version != 0:
                return None, None
            return pid, cr_uid
        if sys.platform.startswith("linux"):
            # SO_PEERCRED -> struct ucred { pid_t pid; uid_t uid; gid_t gid; }
            so_peercred = getattr(socket, "SO_PEERCRED", None)
            if so_peercred is None:
                return None, None
            pid, uid, _gid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, so_peercred, 12))
            return pid, uid
    except OSError:
        return None, None
    return None, None


def _pid_is_definitely_gone(pid: int) -> bool:
    """Return True only when the OS confirms ``pid`` no longer exists."""
    try:
        os.kill(pid, 0)
        return False
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    except OSError:
        return False


def _socket_peer_pid(sock: socket.socket) -> int | None:
    return _socket_peer_credentials(sock)[0]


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
            pid, uid = _socket_peer_credentials(sock)
            if type(pid) is int and pid > 1 and (os.name == "nt" or uid == os.getuid()):
                return pid, True
            return None, True
    except (FileNotFoundError, ConnectionRefusedError):
        return None, False
    except OSError:
        return None, True


def _socket_path_has_untrusted_symlink(socket_path: Path) -> bool:
    """Return True if the socket entry or any Avibe-owned component below home is a symlink."""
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


def _terminate_receipted_agent_pid(pid: int, *, expected_start_token: str) -> bool:
    """Signal a receipt-attested non-child agent ONLY via an identity-bound handle (Linux pidfd).

    On platforms without ``pidfd_open`` / ``pidfd_send_signal`` (such as macOS),
    returns False without sending a numeric ``kill(pid)`` so there is no PID-reuse
    signalling window; callers detach the socket cleanly instead.
    """
    if os.name == "nt" or type(pid) is not int or pid <= 1 or pid == os.getpid():
        return False
    pidfd_open = getattr(os, "pidfd_open", None)
    pidfd_send_signal = getattr(signal, "pidfd_send_signal", None)
    if pidfd_open is None or pidfd_send_signal is None:
        return False
    try:
        import psutil
    except ImportError:
        return False
    try:
        pidfd = pidfd_open(pid, 0)
    except OSError:
        return False
    try:
        my_uid = os.getuid()
        try:
            proc = psutil.Process(pid)
            uids = proc.uids()
            if uids.real != my_uid or getattr(uids, "effective", my_uid) != my_uid:
                return False
        except (psutil.Error, OSError):
            return False
        live_token = process_start_token(pid)
        if live_token is None or live_token != expected_start_token:
            return False
        try:
            pidfd_send_signal(pidfd, signal.SIGTERM)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            try:
                pidfd_send_signal(pidfd, 0)
            except ProcessLookupError:
                return True
            except OSError:
                break
            time.sleep(0.05)
        try:
            pidfd_send_signal(pidfd, signal.SIGKILL)
        except (ProcessLookupError, OSError):
            pass
        return True
    finally:
        try:
            os.close(pidfd)
        except OSError:
            pass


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
