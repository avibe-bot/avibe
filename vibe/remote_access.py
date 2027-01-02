"""Avibe Cloud remote-access runtime and auth helpers."""

from __future__ import annotations

import base64
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
import hmac
import http.client
import ipaddress
import json
import logging
import ntpath
import os
import re
import shlex
import secrets
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import jwt
import psutil
import requests
from jwt import PyJWKClient

from config import paths
from config.atomic_io import write_atomic
from config.home_record import rebase_into_home
from config.v2_config import CONFIG_LOCK, V2Config, config_recovery_refusal
from core.process_isolation import pid_belongs_to_another_home
from vibe.system_secrets import instance_proof, remote_config_lock as config_file_lock, require_remote_access, resolve_remote_access
from vibe import api, cloudflare_network, connector_comparison, connector_delivery, connector_policy, connector_recovery, desktop_redeem_evidence, runtime
from vibe import instance_address, tunnel_quality, tunnel_renewal
from vibe.authorization import is_personal_owner_grant, normalize_instance_role
from vibe.binding_admission import pairing_operation, publication_operation, run_pairing_operation
from vibe.i18n import notice_headers
from vibe.shutdown_diagnostics import register_shutdown_hook

logger = logging.getLogger(__name__)

SESSION_COOKIE_NAME = "__Host-vibe_remote_session"
# Idle expiry: a browser session lapses this long after the last cookie the
# instance issued it. Organization instances, and pairings whose kind is not yet
# known, use the shorter one.
PERSONAL_SESSION_TTL_SECONDS = 30 * 24 * 60 * 60
ORGANIZATION_SESSION_TTL_SECONDS = 7 * 24 * 60 * 60
# Absolute cap: no renewal extends a session past this long after its sign-in.
SESSION_ABSOLUTE_TTL_SECONDS = 90 * 24 * 60 * 60
# A successful authenticated request re-issues the cookie once it is this old.
SESSION_RENEW_AFTER_SECONDS = 24 * 60 * 60
# A top-level page load re-issues it sooner. WebKit never caps a cookie set on a
# top-level navigation, but may cut one set on a same-site fetch to 7 days when
# the response comes from an address unrelated to the page's (third-party IP
# address cloaking), which a CDN's alternative address can look like. Renewing
# on every app launch keeps the full idle period in the cookie a browser stores.
SESSION_NAVIGATION_RENEW_AFTER_SECONDS = 60 * 60
ORGANIZATION_AUTHORIZATION_REFRESH_SECONDS = 12 * 60 * 60
ORGANIZATION_AUTHORIZATION_OUTAGE_GRACE_SECONDS = 6 * 60 * 60
# Compatibility aliases for released callers and persisted metadata. Policy
# decisions below use the independently named Personal/Organization values.
SESSION_TTL_SECONDS = PERSONAL_SESSION_TTL_SECONDS
SESSION_AUTHORIZATION_REFRESH_SECONDS = ORGANIZATION_AUTHORIZATION_REFRESH_SECONDS
# Keep enough headroom for the cookie name and attributes under the common
# 4096-byte per-cookie browser limit.
SESSION_COOKIE_MAX_VALUE_BYTES = 3800
_SESSION_AUTHORIZATION_REFERENCE_KEY = "authorization_ref"
_SESSION_AUTHORIZATION_REFERENCE_RE = re.compile(r"\A[A-Za-z0-9_-]{24,64}\Z")
_SESSION_BROWSER_ID_KEY = "browser_session_id"
_SESSION_BROWSER_ID_RE = re.compile(r"\A[A-Za-z0-9_-]{24,64}\Z")
OAUTH_ID_TOKEN_CLOCK_LEEWAY_SECONDS = 30
_INSTANCE_ACCESS_SOURCES = frozenset(
    {"owner", "public_instance", "email", "email_domain", "organization_group"}
)
_ORGANIZATION_ROLES = frozenset({"owner", "admin", "member"})
_INSTANCE_KINDS = frozenset({"personal", "organization"})
_CONNECTOR_LOCK = threading.RLock()
_CLOUDFLARED_DOWNLOAD_LOCK = threading.Lock()
_STATUS_HEARTBEAT_LOCK = threading.Lock()
_STATUS_HEARTBEAT_STARTED = False
_STATUS_REPORT_LOCK = threading.Lock()
_STATUS_REPORT_THREADS: set[threading.Thread] = set()
_StatusReport = tuple[V2Config | None, str, str | None]
_STATUS_REPORT_PENDING: _StatusReport | None = None
# Opt-in changes must not be coalesced away by a heartbeat or an ABA toggle.
_DIRECT_STATUS_REPORT_PENDING: deque[_StatusReport] = deque()
_STATUS_REPORT_ATEXIT_REGISTERED = False
_ACTIVE_HOSTNAMES_LOCK = threading.Lock()
_ACTIVE_HOSTNAMES_CACHE: tuple[Path, str, frozenset[str], float | None] | None = None
_AUTHORIZATION_REVISION_KEY = "vibe_instance_authorization_revision"
_AUTHORIZATION_CHECKED_REVISION_KEY = "_authorization_checked_revision"
_AUTHORIZATION_REVISION_LOCK = threading.Lock()


@dataclass(frozen=True)
class _AuthorizationRevisionCache:
    state_path: Path
    instance_id: str
    revision: int
    source_updated_at: float
    file_signature: tuple[int, int, int, int] | None


_AUTHORIZATION_REVISION_CACHE: _AuthorizationRevisionCache | None = None
_AUTHORIZATION_REVISION_SYNC_LOCK = threading.Lock()
_AUTHORIZATION_REVISION_POLL_LOCK = threading.Lock()
_AUTHORIZATION_REVISION_POLL_STARTED = False
_RESET_WAIT_NOTED: tuple[str, str] | None = None
_AUTHORIZATION_REFRESH_LOCK = threading.Lock()
_AUTHORIZATION_REFRESH_FAILURES: dict[tuple[str, str, str, str, int], float] = {}
_AUTHORIZATION_REFRESH_RESULTS: dict[
    tuple[str, str, str, str, int],
    tuple[float, str, str | None, int | None],
] = {}
_AUTHORIZATION_REFRESH_FLIGHTS: dict[
    tuple[str, str, str, str, int],
    tuple[threading.Lock, int],
] = {}
_AUTHORIZATION_BACKGROUND_REFRESH_LOCK = threading.Lock()
_AUTHORIZATION_BACKGROUND_REFRESHES: set[tuple[str, str, str, str, int]] = set()
AUTHORIZATION_REFRESH_FAILURE_BACKOFF_SECONDS = 5.0
STATUS_HEARTBEAT_SECONDS = 5 * 60
RESOURCE_ACL_SYNC_INTERVAL_SECONDS = 30
AUTHORIZATION_REVISION_SYNC_INTERVAL_SECONDS = 15
AUTHORIZATION_REVISION_MAX_AGE_SECONDS = 60
QUALITY_REPORT_SECONDS = 60
QUALITY_SAMPLE_SECONDS = tunnel_quality.SAMPLE_INTERVAL_SECONDS
STATUS_LOG_TAIL_BYTES = 64 * 1024
STATUS_REPORT_DRAIN_SECONDS = 1.0
RECOVERY_READY_TIMEOUT_SECONDS = 30.0
START_PREFERRED_READY_TIMEOUT_SECONDS = 8.0
PREFERRED_PROTOCOL_TTL_SECONDS = 12 * 60 * 60
PREFERRED_PROTOCOL_MAX_FUTURE_SKEW_SECONDS = 300
CONNECTOR_RESTART_MAX_DELAY_SECONDS = 120.0
AVAILABILITY_RECOVERY_MAX_DELAY_SECONDS = 60.0
# Outlasts a start's worst-case hold: 8 s readiness + 8 s stop_pid + the respawn.
CONNECTOR_LIFECYCLE_WAIT_SECONDS = 20.0
# Record cleanups that nothing repeats wait at least 3x the longest bounded hold
# (about 17 s) before giving up, so only a holder stuck for a minute leaves them.
CLEANUP_LOCK_WAIT_SECONDS = 60.0
RECOVERY_EVALUATION_SECONDS = 45.0
RECOVERY_DRAIN_SECONDS = 35.0
UNKNOWN_CONNECTOR_TIMEOUT_SECONDS = 10 * 60
CONNECTOR_START_TIME_SLOP_SECONDS = 2.0
RECOVERY_MANUAL_DEBOUNCE_SECONDS = 10
RECOVERY_ADMISSION_RETRY_SECONDS = 60
TAIL_RECOVERY_COOLDOWN_SECONDS = 3 * tunnel_quality.REQUEST_PATH_WINDOW_SECONDS
RECOVERY_RETRY_POLICY_VERSION = 2
QUALITY_COMPARISON_MAX_AGE_SECONDS = 2 * QUALITY_SAMPLE_SECONDS
REQUEST_PATH_PROBE_ATTEMPTS = 3
REQUEST_PATH_PROBE_TIMEOUT_SECONDS = 3.5
PROTOCOL_EVALUATION_ATTEMPTS = 20
PROTOCOL_EVALUATION_INTERVAL_SECONDS = 1.6
_QUALITY_MONITOR_LOCK = threading.Lock()
_QUALITY_MONITOR_STARTED = False
_QUALITY_EVALUATOR = tunnel_quality.QualityEvaluator()
_QUALITY_SNAPSHOT_LOCK = threading.Lock()
# Join preference-only writes and full monitor checkpoints without acquiring
# the recovery lock from a connector promotion or inventing a quality sample.
_QUALITY_HISTORY_LOCK = threading.Lock()
_QUALITY_SNAPSHOT: dict[str, Any] | None = None
_QUALITY_SNAPSHOT_PATH: Path | None = None
_RECOVERY_LOCK = threading.Lock()
# A denied candidate is not an attempt. Keep admission pacing separate from
# outage debt, which a successful public probe can clear immediately.
_RECOVERY_ADMISSION_RETRY_AT = 0.0
_RECOVERY_THREAD: threading.Thread | None = None
_RECOVERY_STATE = tunnel_quality.empty_recovery()
_RECOVERY_CANCEL_EVENT = threading.Event()
# Local-only identity: never included in the hosted quality aggregate.
_QUALITY_CONTEXT: dict[str, Any] | None = None
_PREFERRED_PROTOCOL: str | None = None
_PREFERRED_PROTOCOL_RECORD: tuple[str, float] | None = None
_RESOURCE_ACL_SYNC_LOCK = threading.Lock()
_RESOURCE_ACL_SYNC_POLL_LOCK = threading.Lock()
_RESOURCE_ACL_SYNC_POLL_STARTED = False
_RESOURCE_ACL_SYNC_ERROR_CODE_RE = re.compile(r"\A[a-z0-9][a-z0-9_:-]{0,119}\Z")
_RESOURCE_ACL_RESOURCE_KINDS = frozenset({"agent", "vault_secret", "skill"})
_RESOURCE_ACL_ACCESS_LEVELS = frozenset({"public", "scope", "private"})
_RESOURCE_ACL_SYNC_STATUSES = frozenset({"in_sync", "pending", "offline", "error", "deleted"})
_RESOURCE_ACL_MAX_REVISION = (1 << 53) - 1
_RESOURCE_ACL_PENDING_VAULT_RELEASE_PREFIX = "resource_acl_pending_vault_release:"
_INSTANCE_ACCESS_SOURCES = frozenset(
    {"owner", "public_instance", "email", "email_domain", "organization_group"}
)
_ORGANIZATION_ROLES = frozenset({"owner", "admin", "member"})
_BLOCKED_PAIRING_BACKEND_HOSTS = {
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "metadata",
    "metadata.google.internal",
}
# Our own control plane. A VPN like Clash or Surge answers every name with an address it has made up (198.18.x.x), and a proxy may be the only one
# that can resolve a name at all. So for this host, on 443, the address decides nothing: its certificate does, checked for this very name before
# the first byte goes out. Never so for a backend that somebody typed in.
_OWN_BACKEND_HOSTS = {"avibe.bot"}
_TUNNEL_CONNECTIVITY_HOSTS = (
    "region1.v2.argotunnel.com",
    "region2.v2.argotunnel.com",
)
_TUNNEL_CONNECTIVITY_PORT = 7844
_REMOTE_ACCESS_SETTING_FIELDS = {
    "transport_protocol",
    "auto_recovery",
    "optimization_profile",
    "edge_ip_version",
    "edge_bind_address",
}


class BackendRequestError(Exception):
    def __init__(self, status: int, payload: dict[str, Any]):
        super().__init__(payload.get("detail") or payload.get("error") or f"HTTP {status}")
        self.status = status
        self.payload = payload


class _DeviceWithdrawn(BackendRequestError):
    """Explicit withdrawal from the validated revision reader."""


class _CompletedInvalidBackendReply(RuntimeError):
    """The pinned peer's whole response was read; its success body was not a JSON object."""


class AuthorizationRevisionPairingChangedError(ValueError):
    """The caller's revision acknowledgement belongs to an older pairing."""


@dataclass(frozen=True)
class AuthorizationResolution:
    state: str
    payload: dict[str, Any] | None = None
    policy: str | None = None
    refreshed: bool = False
    reason: str | None = None
    refresh_pending: bool = False
    bounded_freshness: bool = False
    claims_refresh_at: int | None = None
    # Only the exact cached row this decision admitted can stand in for a current row.
    admitted_stale_record: Mapping[str, Any] | None = None

    @classmethod
    def from_grant(
        cls, payload: dict[str, Any], *, policy: str | None, refreshed: bool = False,
    ) -> AuthorizationResolution:
        """Freeze the freshness decision with the validated grant, not the browser identity."""
        owner = is_personal_owner_grant(
            policy, payload["vibe_instance_role"], payload["vibe_instance_access_source"],
        )
        return cls(
            "current",
            payload=payload,
            policy=policy,
            refreshed=refreshed,
            bounded_freshness=policy is not None and not owner,
            claims_refresh_at=None if owner else session_authorization_refresh_deadline(payload),
        )

    def live_retry_deadline(self, *, decided_at: float) -> float | None:
        """Revisit an unfinished refresh, never extend a positive grant."""
        return decided_at + AUTHORIZATION_REFRESH_FAILURE_BACKOFF_SECONDS if self.refresh_pending else None

    @property
    def current(self) -> bool:
        return self.state == "current" and self.payload is not None

    def live_deadline(self, config, identity, record, *, now):
        """Next instant this decision may change without any storage change.

        Revision freshness is sampled separately: an equal watermark can be
        renewed without shortening or extending the signed identity lifetime.
        """
        deadlines = [_session_identity_deadline(config, identity)]
        if record.get('scope_kind') is None:
            deadlines.append(int(record['expires_at']))
        if self.bounded_freshness or (self.policy is None and _authorization_revision_sync_configured(config)):
            due = self.claims_refresh_at
            if due is None:
                raise ValueError('missing claims deadline')
            if due > now:
                deadlines.append(due)
            if self.reason in {'authorization_grace', 'authorization_refresh_scheduled'}:
                deadlines.append(_authorization_grace_end(record))
        return min(deadlines)


@dataclass(frozen=True)
class _ValidatedPairingBackend:
    base_url: str
    hostname: str
    port: int
    host_header: str
    connect_hosts: tuple[str, ...]
    requires_proxy: bool = False

    @property
    def connect_host(self) -> str:
        return self.connect_hosts[0] if self.connect_hosts else ""


class OAuthCodeExchangeError(Exception):
    def __init__(self, reason: str, detail: str | None = None):
        super().__init__(reason)
        self.reason = reason
        self.detail = detail or ""


def _legacy_cloudflared_path() -> Path:
    """The unpinned copy released versions installed before the managed runtime."""

    suffix = ".exe" if os.name == "nt" else ""
    return paths.get_vibe_remote_dir() / "bin" / f"cloudflared{suffix}"


def _pid_path() -> Path:
    return paths.get_runtime_remote_access_pid_path()


def _state_path() -> Path:
    return paths.get_runtime_dir() / "remote-access-cloudflared.json"


def _connector_requested_path() -> Path:
    return paths.get_runtime_dir() / "remote-access-connector-requested"


def connector_requested() -> bool:
    """The owner's remote access setting, independent of pairing or a transient restart."""
    return _connector_requested_path().is_file()


def _intent_marker() -> Path:
    # Separate from connector process records, which are removed on shutdown.
    return paths.get_state_dir() / "remote-access-connector-intent-v1"


def _finish_intent_upgrade() -> None:
    marker = _intent_marker()
    if not marker.is_file():
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch(exist_ok=False)


def _connector_lifecycle_lock_path() -> Path:
    # Never unlinked: every waiter must lock the same inode.
    return paths.get_runtime_dir() / "remote-access-connector.lock"


class _ConnectorLifecycleBusy(Exception):
    """Another thread or process holds the connector lifecycle lock."""


_USER_WAIT = object()


@contextmanager
def _connector_lifecycle(*, timeout: Any = _USER_WAIT, required: bool = False):
    """Hold the cross-process connector lifecycle lock (L).

    The UI server, its monitor and recovery threads, and the ``vibe remote`` CLI
    all read and rewrite the connector's pid, state, and request files, so each
    read-validate-mutate section runs under one lock shared by every process.
    Lock order is L, then ``_RECOVERY_LOCK``, then ``_CONNECTOR_LOCK``: never
    acquire L fresh while holding either of them. L is re-entrant per thread,
    and the OS releases it when its holder dies. By default it waits as long as
    a user start or stop does; ``timeout=0`` is a try-lock for steps a later
    tick repeats, and record cleanups that nothing repeats wait
    ``CLEANUP_LOCK_WAIT_SECONDS``. A lock file that cannot be opened leaves
    only the per-process locks unless the caller requires the shared lock.
    The yielded flag says whether cross-process exclusion was obtained.
    """

    # Import lazily because storage's package initializer imports V2Config.
    from storage.lock import MigrationFileLock, MigrationLockTimeout

    lock = MigrationFileLock(
        _connector_lifecycle_lock_path(),
        timeout_seconds=CONNECTOR_LIFECYCLE_WAIT_SECONDS if timeout is _USER_WAIT else timeout,
    )
    try:
        lock.acquire()
    except MigrationLockTimeout as exc:
        raise _ConnectorLifecycleBusy(str(exc)) from exc
    except OSError:
        if required:
            raise
        logger.warning("Tunnel connector lifecycle lock is unavailable", exc_info=True)
        yield False
        return
    try:
        yield True
    finally:
        lock.release()


def _active_hostnames_state_path() -> Path:
    return paths.get_state_dir() / "remote-access-active-hostnames.json"


def _authorization_revision_state_path() -> Path:
    return paths.get_state_dir() / "remote-access-authorization-revision.json"


def _authorization_revision_file_lock(path: Path):
    """Return the cross-process lock for the authorization watermark."""

    # Import lazily because storage's package initializer imports V2Config.
    from storage.lock import MigrationFileLock

    return MigrationFileLock(path.with_name(f".{path.name}.lock"))


def _quality_state_path() -> Path:
    return paths.get_runtime_dir() / "remote-access-tunnel-quality.json"


def _quality_history_path() -> Path:
    return paths.get_runtime_dir() / "remote-access-tunnel-quality-history.json"


def _candidate_pid_path() -> Path:
    return paths.get_runtime_dir() / "remote-access-cloudflared-candidate.pid"


def _cloudflared_stderr_path() -> Path:
    return paths.get_runtime_dir() / "remote_access_cloudflared_stderr.log"


def _cloudflared_stdout_path() -> Path:
    return paths.get_runtime_dir() / "remote_access_cloudflared_stdout.log"


def _candidate_cloudflared_stderr_path() -> Path:
    return paths.get_runtime_dir() / "remote_access_cloudflared_candidate_stderr.log"


def _candidate_cloudflared_stdout_path() -> Path:
    return paths.get_runtime_dir() / "remote_access_cloudflared_candidate_stdout.log"


def _clear_cloudflared_logs() -> None:
    for path in (_cloudflared_stdout_path(), _cloudflared_stderr_path()):
        try:
            path.unlink(missing_ok=True)
        except Exception:
            pass


def _version(path: str) -> str | None:
    try:
        result = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=8, check=False)
    except Exception:
        return None
    output = (result.stdout or result.stderr or "").strip().splitlines()
    return output[0] if output else None


def install_cloudflared() -> dict[str, Any]:
    """Install the pinned cloudflared release through the managed-runtime core."""

    from core.cloudflared_runtime import CloudflaredRuntimeManager

    result = CloudflaredRuntimeManager().ensure()
    if result.get("ok") and result.get("path"):
        return {"ok": True, "path": str(result["path"]), "version": result.get("version")}
    return {
        "ok": False,
        "error": "cloudflared_install_failed",
        "detail": str(result.get("message") or result.get("reason") or ""),
    }


def _explicit_cloudflared(config: V2Config | None) -> str | None:
    configured = ""
    if config is not None:
        configured = getattr(config.remote_access.vibe_cloud, "cloudflared_path", "") or ""
    if configured:
        expanded = Path(configured).expanduser()
        if rebase_into_home(expanded) is not None:
            return None
        if expanded.exists() and os.access(expanded, os.X_OK):
            return str(expanded)
    return None


def _resolve_binary(config: V2Config | None = None) -> str | None:
    """An explicit ``cloudflared_path``, else a verified managed pin, else the tracked connector's binary.

    The managed pin may be an earlier one until the packaged pin installs. The
    tracked connector's recorded binary keeps a running tunnel manageable after
    a failed download, until stop() or the exited-record cleanup clears the
    record. Nothing searches PATH.
    """

    explicit = _explicit_cloudflared(config)
    if explicit:
        return explicit
    from core.cloudflared_runtime import CloudflaredRuntimeManager

    managed = CloudflaredRuntimeManager().resolve_binary()
    if managed is not None:
        return str(managed)
    recorded = (_read_state() or {}).get("binary_path")
    if not isinstance(recorded, str) or not recorded or rebase_into_home(recorded) is not None:
        return None
    # The connector record is not a second way to admit a rejected managed binary.
    try:
        path = Path(recorded)
        root = paths.get_runtime_dir() / "cloudflared"
        resolved = path.resolve()
        if (Path(os.path.abspath(path)).is_relative_to(root) or resolved.is_relative_to(root.resolve())
                or rebase_into_home(resolved) is not None):
            return None
        if path.is_file() and os.access(recorded, os.X_OK):
            return recorded
    except (OSError, RuntimeError, ValueError):
        return None
    return None


def _retire_legacy_cloudflared(config: V2Config, binary: str) -> None:
    """Remove the unpinned copy once the connector runs from another binary."""

    legacy = _legacy_cloudflared_path()
    configured = config.remote_access.vibe_cloud.cloudflared_path
    # Compare file identities: ~/.vibe_remote may be a back-symlink to ~/.avibe.
    if _same_file(Path(binary), legacy) or (configured and _same_file(Path(configured).expanduser(), legacy)):
        return
    try:
        legacy.unlink(missing_ok=True)
    except OSError:
        logger.warning("Could not remove the unpinned cloudflared at %s", legacy, exc_info=True)


def _cloudflared_pin_needed(config: V2Config | None) -> bool:
    """Whether the packaged pin is missing and no explicit ``cloudflared_path`` replaces it.

    ``resolve_binary()`` keeps returning an earlier verified pin, so only the
    status says whether the packaged one is installed.
    """

    if _explicit_cloudflared(config):
        return False
    from core.cloudflared_runtime import CloudflaredRuntimeManager

    return CloudflaredRuntimeManager().status().get("matches_manifest") is not True


def _same_file(first: Path, second: Path) -> bool:
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def _read_pid_file(path: Path) -> int | None:
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except Exception:
        return None


def _read_pid() -> int | None:
    return _read_pid_file(_pid_path())


def _is_cloudflared_pid(pid: int | None) -> bool:
    return _cloudflared_pid_state(pid) == "cloudflared"


def _is_cloudflared_executable(value: str) -> bool:
    executable = value.strip().strip("\"'")
    executable_name = Path(executable).name.lower()
    windows_name = ntpath.basename(executable).lower()
    return executable_name in {"cloudflared", "cloudflared.exe"} or windows_name in {"cloudflared", "cloudflared.exe"}


def _command_starts_with_cloudflared(command: str) -> bool:
    command = command.strip()
    for posix in (True, False):
        try:
            parts = shlex.split(command, posix=posix)
        except ValueError:
            continue
        if parts and _is_cloudflared_executable(parts[0]):
            return True

    lower_command = command.lower()
    for marker in (" tunnel ", " tunnel", " --", " access ", " service ", " update ", " version"):
        marker_index = lower_command.find(marker)
        if marker_index > 0 and _is_cloudflared_executable(command[:marker_index]):
            return True
    return _is_cloudflared_executable(command)


def _cloudflared_pid_state(pid: int | None) -> str:
    if not pid or not runtime.pid_alive(pid):
        return "dead"
    try:
        command = runtime.get_process_command(pid)
    except Exception:
        return "unknown"
    if not command:
        return "unknown"
    if not _command_starts_with_cloudflared(command):
        return "other"
    other_home = pid_belongs_to_another_home(pid)
    if other_home is None:
        return "unknown"
    return "other" if other_home else "cloudflared"


def _allocate_metrics_url() -> str:
    host = "127.0.0.1"
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((host, 0))
        port = int(probe.getsockname()[1])
    return f"http://{host}:{port}"


def _configured_protocol(config: V2Config) -> str:
    protocol = str(getattr(config.remote_access.vibe_cloud, "transport_protocol", "auto") or "auto").lower()
    return protocol if protocol in {"auto", "quic", "http2"} else "auto"


def _configured_optimization_profile(config: V2Config) -> str:
    profile = str(
        getattr(config.remote_access.vibe_cloud, "optimization_profile", "balanced")
        or "balanced"
    ).lower()
    return profile if profile in {"stable", "balanced", "low_latency"} else "balanced"


def _configured_edge_ip_version(config: V2Config) -> str:
    version = str(
        getattr(config.remote_access.vibe_cloud, "edge_ip_version", "4") or "4"
    ).lower()
    return version if version in {"auto", "4", "6"} else "auto"


def _configured_edge_bind_address(config: V2Config) -> str:
    return str(
        getattr(config.remote_access.vibe_cloud, "edge_bind_address", "") or ""
    ).strip()


def _remote_access_settings(config: V2Config) -> dict[str, Any]:
    cloud = config.remote_access.vibe_cloud
    return {
        "transport_protocol": _configured_protocol(config),
        "auto_recovery": bool(getattr(cloud, "auto_recovery", True)),
        "optimization_profile": _configured_optimization_profile(config),
        "edge_ip_version": _configured_edge_ip_version(config),
        "edge_bind_address": _configured_edge_bind_address(config),
    }


def _wall_clock_now() -> float:
    wall = getattr(time, "time", None)
    if callable(wall):
        return float(wall())
    return datetime.now(timezone.utc).timestamp()


def _preferred_protocol_expired(recorded_at: float | None, *, now: float) -> bool:
    if recorded_at is None:
        return False
    return (
        (now - recorded_at) >= PREFERRED_PROTOCOL_TTL_SECONDS
        or (recorded_at - now) > PREFERRED_PROTOCOL_MAX_FUTURE_SKEW_SECONDS
    )


def _stored_preferred_protocol(*, now: float | None = None) -> str | None:
    path = _quality_history_path()
    payload = runtime.read_json(path)
    if not isinstance(payload, dict):
        return None
    protocol = payload.get("preferred_protocol")
    if protocol not in {"quic", "http2"}:
        return None
    current_time = _wall_clock_now() if now is None else now
    recorded_at = _parse_timestamp(payload.get("preferred_protocol_at"))
    if recorded_at is None:
        try:
            recorded_at = path.stat().st_mtime
        except OSError:
            recorded_at = None
    if _preferred_protocol_expired(recorded_at, now=current_time):
        return None
    return str(protocol)


def _active_preferred_protocol(*, now: float | None = None) -> str | None:
    current_time = _wall_clock_now() if now is None else now
    if _PREFERRED_PROTOCOL in {"quic", "http2"}:
        recorded_at = (
            _PREFERRED_PROTOCOL_RECORD[1]
            if _PREFERRED_PROTOCOL_RECORD is not None and _PREFERRED_PROTOCOL_RECORD[0] == _PREFERRED_PROTOCOL
            else None
        )
        if _preferred_protocol_expired(recorded_at, now=current_time):
            return None
        return _PREFERRED_PROTOCOL
    return _stored_preferred_protocol(now=current_time)


def _initial_connector_protocol(config: V2Config) -> str:
    configured = _configured_protocol(config)
    if configured != "auto":
        return configured
    return _active_preferred_protocol() or "auto"


def _explicit_candidate_protocol(config: V2Config) -> str:
    """Bounded trials cannot wait for cloudflared's literal auto to switch transports."""
    first = _initial_connector_protocol(config)
    if first not in ('quic', 'http2'):
        first = _effective_protocol(None, None)
    return first if first in ('quic', 'http2') else 'http2'


def _connector_environment(config: V2Config, protocol: str, *, inherit: bool = True) -> dict[str, str]:
    environment = {
        **(os.environ if inherit else {}),
        "TUNNEL_TOKEN": require_remote_access(config).tunnel_token,
        "TUNNEL_TRANSPORT_PROTOCOL": protocol,
        "TUNNEL_EDGE_IP_VERSION": _configured_edge_ip_version(config),
    }
    bind_address = _configured_edge_bind_address(config)
    if bind_address:
        environment["TUNNEL_EDGE_BIND_ADDRESS"] = bind_address
    else:
        environment.pop("TUNNEL_EDGE_BIND_ADDRESS", None)
    return environment


def _launch_state(*, primary: bool = False) -> dict[str, Any] | None:
    """Only a fresh primary may replace a positively damaged, unclaimed record."""
    try:
        return _read_state_file()
    except FileNotFoundError:
        return None
    except ValueError:
        if primary:
            for marker in (_pid_path(), _candidate_pid_path()):
                try:
                    marker.lstat()
                except FileNotFoundError:
                    continue
                except OSError:
                    pass
                raise connector_policy.HandoverFailed() from None
            return None
    except (OSError, RecursionError):
        pass  # A failed read is not evidence of damage.
    raise connector_policy.HandoverFailed() from None


def _ordinary_start_clear(previous: dict | None) -> bool:
    """An absent marker may leave the former primary's slot after a drain."""
    if previous is None:
        return True
    if any(previous.get(k) is not None for k in ('candidate', 'draining', 'pending_tail_rollback')):
        return False
    active = previous.get('active')
    pid = previous.get('pid')
    if active is None and pid is None:
        return True
    return (isinstance(active, dict) and type(pid) is int and pid > 0
            and type(active.get('pid')) is int and active['pid'] == pid
            and _cloudflared_pid_state(pid) in {'dead', 'other'})


def _spawn_connector(
    config: V2Config, protocol: str, command: list[str], *, candidate: bool = False,
    publish: Callable[[int, dict[str, Any] | None], dict[str, Any]], require_policy: bool = False,
    comparison: str | None = None, switch: connector_recovery.Switch | None = None, restoring: str | None = None,
) -> int:
    pid_path = _candidate_pid_path() if candidate else _pid_path()
    stdout = _candidate_cloudflared_stdout_path().name if candidate else 'remote_access_cloudflared_stdout.log'
    stderr = _candidate_cloudflared_stderr_path().name if candidate else 'remote_access_cloudflared_stderr.log'
    if connector_policy.managed_macos(config, command[0]):
        # Under the lifecycle lock. Roll back the early slot only after the
        # failed child is known gone, and only if this is still our publication.
        previous = _launch_state(primary=not candidate)
        published = None
        slot = 'candidate' if candidate else 'active'
        attempt = None

        def record(pid, policy):
            nonlocal published
            if attempt and policy.get('reason') == 'local_reconnect':
                policy['recovery'] = attempt.intent
            elif attempt and attempt.delivered and policy['state'] == 'applied':
                policy['recheck'] = True
            # Keep the writer's exact snapshot even if the first readback fails.
            if 'comparing' in policy:
                policy['reservation'] = connector_comparison.reservation_id(policy['binary'])
            published = publish(pid, policy)
            entry = published[slot]
            if (entry.get('pid') != pid or entry.get('network_policy') != policy
                    or (not candidate and published.get('pid') != pid) or _read_state() != published):
                raise RuntimeError('connector_publication_failed')

        def withdraw(pid):
            if published is not None:
                current = _launch_state() or {}
                if current == published:
                    if previous is None:
                        _state_path().unlink(missing_ok=True)
                    else:
                        runtime.write_json(_state_path(), previous)
                elif current.get(slot) == published[slot] and candidate:
                    # Retain changes outside the failed spare's slot.
                    current[slot] = (previous or {}).get(slot)
                    runtime.write_json(_state_path(), current)
                elif (current.get(slot) or {}).get('pid') == pid:
                    return  # A later publication can even reuse the PID.
            runtime._forget_pid_record(pid_path, pid)

        ui_port = _effective_ui_port(config)
        env = _connector_environment(config, protocol, inherit=False)

        binary = command[0]
        key = connector_policy.request_key(binary) if not candidate else None

        def recovery_check():
            if not attempt or not attempt.valid():
                return False
            if published is None:
                return _launch_state() == previous and connector_recovery.clear()
            return _read_state_file() == published and _sole_connector(published['active'])

        def preference_check():
            if not candidate:
                return connector_policy.tried_unreachable(binary)
            state = _launch_state()
            return (state == (published if published is not None else previous)
                    and connector_policy.ordinary_spare_allowed(state, _read_pid(), binary, ui_port))

        def launch(*, confined, fallback=None, comparing=False, on_permitted=None):
            return connector_policy.spawn_macos(
                command, pid_path, stdout, stderr, env, ui_port=ui_port, require_policy=confined,
                publish=record, withdraw=withdraw, fallback=fallback,
                ordinary_check=preference_check if fallback == 'tried_unreachable' else recovery_check,
                watch_start=bool(key and confined and not require_policy),
                comparison_owner=connector_comparison.owner() if comparing else None, on_permitted=on_permitted,
            )

        if candidate:
            if connector_comparison.pending((previous or {}).get('active') or {}):
                raise connector_policy.HandoverFailed()
            if not require_policy and preference_check():
                return launch(confined=False, fallback='tried_unreachable')
            return launch(confined=True)
        from vibe import binding_cut
        from vibe.binding_health import connector_start_denial

        exits = connector_policy.take_early_exits(key)
        if not key and not comparison and not require_policy:
            with _connector_lifecycle(timeout=0) as locked:
                if locked:
                    attempt = connector_recovery.begin(config, binary, switch, automatic=restoring)

        def recover():
            with _connector_lifecycle(timeout=0, required=True):
                if _configured_protocol(config) == 'auto':
                    env['TUNNEL_TRANSPORT_PROTOCOL'] = 'auto'
                pid = launch(confined=False, fallback='local_reconnect')
                logger.info('Local reconnect started the ordinary managed connector')
                return pid

        if attempt and attempt.switch:
            return recover()
        reason = None
        if comparison in ('delivery', 'registration') and key and not require_policy:
            reason = comparison
        elif not require_policy and key and connector_policy.tried_unreachable(binary):
            reason = 'tried_unreachable'
        else:
            try:
                return launch(confined=True)
            except connector_policy.HandoverFailed as error:
                if attempt and error.unavailable:
                    with _connector_lifecycle(timeout=0, required=True):
                        if _launch_state() == previous and attempt.failed():
                            return recover()
                if require_policy or not key or error.failure not in ('launcher', 'early_exit'):
                    raise
                reason = error.failure
        # The old child must be gone and admission must still hold. Never
        # consume a failed replacement or an ambiguous slot as a first start.
        with _connector_lifecycle(timeout=0, required=True):
            live = V2Config.load()
            if (binding_cut.held() or connector_start_denial(live) or not connector_requested()
                    or not live.remote_access.vibe_cloud.enabled or _resolve_binary(live) != command[0]
                    or _runtime_signature(live, command[0]) != _runtime_signature(config, command[0])
                    or _effective_ui_port(live) != ui_port or _launch_state(primary=True) != previous
                    or not key or key != connector_policy.request_key(binary)
                    or not _ordinary_start_clear(previous)):
                raise connector_policy.HandoverFailed()
            for marker in (pid_path, _candidate_pid_path()):
                try:
                    marker.lstat()
                except FileNotFoundError:
                    continue
                raise connector_policy.HandoverFailed()
            if reason != 'tried_unreachable' and not network_interfaces(require_up=True)['interfaces']:
                raise connector_policy.HandoverFailed()
            if reason == 'early_exit' and not connector_policy.early_exit(key, exits):
                raise connector_policy.HandoverFailed()
            if reason == 'tried_unreachable' and not connector_policy.tried_unreachable(binary):
                raise connector_policy.HandoverFailed()
            if _configured_protocol(live) == 'auto':
                # An ordinary start must not be a short preference trial.
                env['TUNNEL_TRANSPORT_PROTOCOL'] = 'auto'
            if reason == 'tried_unreachable':
                return launch(confined=False, fallback=reason)
            url = _public_health_url(live)
            expected = origin_service_for_pairing(live)
            if not url:
                raise connector_policy.HandoverFailed()
            try:
                if comparison:
                    # Retiring the live line already reserved this comparison.
                    pid = launch(confined=False, fallback=reason, comparing=True)
                else:
                    with connector_comparison.reservation(binary) as spend:
                        pid = launch(confined=False, fallback=reason, comparing=True, on_permitted=spend)
            except connector_policy.HandoverFailed as error:
                if error.failure == 'comparison_exit' and published:
                    connector_comparison.before_stop(published['active'], exited=True)
                raise
            connector_comparison.start(published['active'], expected, url)
            return pid
    if require_policy or comparison:
        raise connector_policy.HandoverFailed()
    if not candidate and not connector_policy.ENABLED and connector_policy.platform == 'darwin':
        connector_recovery.stopping(None)  # Discard any outstanding exception, not the protected history.
        connector_policy.take_early_exits(None)
    pid = runtime.spawn_background(
        command, pid_path, stdout, stderr, env=_connector_environment(config, protocol), bind_process_home=True,
    )
    # Linux can briefly expose an empty command line after exec. Give only
    # this new child time to become identifiable before its first readiness check.
    deadline = time.monotonic() + 2.0
    while _cloudflared_pid_state(pid) == "unknown":
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.02, remaining))
    publish(pid, None)
    return pid


def _connector_command(binary: str, metrics_url: str) -> list[str]:
    parsed = urllib.parse.urlsplit(metrics_url)
    host = parsed.hostname or "127.0.0.1"
    display_host = f"[{host}]" if ":" in host else host
    return [binary, "tunnel", "--metrics", f"{display_host}:{parsed.port}", "--no-autoupdate", "run"]


def _connector_record(
    pid: int,
    metrics_url: str,
    *,
    stdout_path: Path,
    stderr_path: Path,
    requested_protocol: str = "auto",
    network_policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        **({'network_policy': network_policy} if network_policy is not None else {}),
        "pid": pid,
        "started_at": time.time(),
        "metrics_url": metrics_url,
        "stdout_path": str(stdout_path),
        "stderr_path": str(stderr_path),
        "requested_protocol": requested_protocol,
    }


def _write_state(
    pid: int,
    config: V2Config,
    binary: str,
    metrics_url: str,
    requested_protocol: str | None = None,
    network_policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    state = {
        'schema_version': 2,
        'pid': pid,
        **_runtime_signature(config, binary),
        'active': _connector_record(
            pid,
            metrics_url,
            stdout_path=_cloudflared_stdout_path(),
            stderr_path=_cloudflared_stderr_path(),
            requested_protocol=requested_protocol or _initial_connector_protocol(config),
            network_policy=network_policy,
        ),
        'candidate': None,
        'draining': None,
        'pending_tail_rollback': None,
    }
    runtime.write_json(_state_path(), state)
    return state


def _runtime_signature(config: V2Config, binary: str) -> dict[str, str]:
    cloud = config.remote_access.vibe_cloud
    policy = connector_policy.target(_effective_ui_port(config)) if connector_policy.managed_macos(config, binary) else {}
    return {
        **policy,
        "provider": "vibe_cloud",
        "binary_path": binary,
        "public_url": cloud.public_url,
        "tunnel_token_sha256": hashlib.sha256((require_remote_access(config).tunnel_token or "").encode("utf-8")).hexdigest(),
        "transport_protocol": _configured_protocol(config),
        "edge_ip_version": _configured_edge_ip_version(config),
        "edge_bind_address": _configured_edge_bind_address(config),
    }


def _read_state_file() -> dict[str, Any]:
    payload = json.loads(_state_path().read_text(encoding='utf-8'))
    if not isinstance(payload, dict):
        raise ValueError('invalid_connector_record')
    return payload


def _read_state() -> dict[str, Any] | None:
    try:
        return _read_state_file()
    except Exception:
        return None


def _normalize_active_hostnames(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    normalized: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            continue
        hostname = item.strip().lower().rstrip(".")
        if not hostname or "/" in hostname or ":" in hostname or hostname in seen:
            continue
        # A managed name is active only by this computer's own record
        # (``public_url``). This list is avibe.bot's last answer, kept without
        # expiry: it may add custom hostnames, never keep a former managed name
        # served (docs/plans/instance-address-change.md B7).
        if instance_address.is_managed_name(hostname):
            continue
        seen.add(hostname)
        normalized.append(hostname)
    return tuple(normalized)


def discard_managed_active_hostnames() -> None:
    """Rewrite the stored snapshot without managed names, as part of an address switch."""

    global _ACTIVE_HOSTNAMES_CACHE

    state_path = _active_hostnames_state_path()
    with _ACTIVE_HOSTNAMES_LOCK:
        _ACTIVE_HOSTNAMES_CACHE = None
        payload = runtime.read_json(state_path)
        if not isinstance(payload, dict) or payload.get("schema_version") != 1:
            return
        payload["active_hostnames"] = list(_normalize_active_hostnames(payload.get("active_hostnames")))
        try:
            runtime.write_json(state_path, payload)
        except OSError as exc:
            logger.warning("failed to rewrite remote access hostname snapshot: %s", exc)


def record_connector_public_url(public_url: str) -> None:
    """Keep the running connector's recorded signature in step with an address switch.

    The tunnel and its token do not change with the address. Without this the
    next Start or reconcile would see a different signature and bounce it.
    """

    try:
        with _connector_lifecycle(timeout=CLEANUP_LOCK_WAIT_SECONDS):
            state = _read_state()
            if state is None or "public_url" not in state or state["public_url"] == public_url:
                return
            state["public_url"] = public_url
            runtime.write_json(_state_path(), state)
    except _ConnectorLifecycleBusy:
        logger.warning("Could not record the new address on the connector state; the next start may restart the tunnel")
    except OSError:
        logger.warning("Could not record the new address on the connector state", exc_info=True)


def _replace_active_hostnames(config: V2Config, value: Any) -> frozenset[str]:
    global _ACTIVE_HOSTNAMES_CACHE

    instance_id = str(config.remote_access.vibe_cloud.instance_id or "").strip()
    hostnames = _normalize_active_hostnames(value)
    source_updated_at = time.time()
    state_path = _active_hostnames_state_path()
    payload = {
        "schema_version": 1,
        "instance_id": instance_id,
        "active_hostnames": list(hostnames),
        "source_updated_at": source_updated_at,
    }
    with _ACTIVE_HOSTNAMES_LOCK:
        _ACTIVE_HOSTNAMES_CACHE = (state_path, instance_id, frozenset(hostnames), source_updated_at)
        try:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            runtime.write_json(state_path, payload)
        except OSError as exc:
            logger.warning("failed to persist remote access hostname snapshot: %s", exc)
    return frozenset(hostnames)


def active_hostnames(config: V2Config) -> frozenset[str]:
    """Return the latest control-plane hostname snapshot for this instance."""

    global _ACTIVE_HOSTNAMES_CACHE

    instance_id = str(config.remote_access.vibe_cloud.instance_id or "").strip()
    if not instance_id:
        return frozenset()
    state_path = _active_hostnames_state_path()
    with _ACTIVE_HOSTNAMES_LOCK:
        cached = _ACTIVE_HOSTNAMES_CACHE
        if cached is not None and cached[0] == state_path and cached[1] == instance_id:
            return cached[2]

        payload = runtime.read_json(state_path)
        if not isinstance(payload, dict) or payload.get("schema_version") != 1:
            return frozenset()
        if str(payload.get("instance_id") or "").strip() != instance_id:
            return frozenset()
        hostnames = frozenset(_normalize_active_hostnames(payload.get("active_hostnames")))
        try:
            source_updated_at = float(payload["source_updated_at"])
        except (KeyError, TypeError, ValueError):
            source_updated_at = None
        _ACTIVE_HOSTNAMES_CACHE = (state_path, instance_id, hostnames, source_updated_at)
        return hostnames


def _clear_active_hostnames_cache() -> None:
    global _ACTIVE_HOSTNAMES_CACHE

    with _ACTIVE_HOSTNAMES_LOCK:
        _ACTIVE_HOSTNAMES_CACHE = None


def _authorization_revision_sync_configured(config: V2Config | None) -> bool:
    if config is None:
        return False
    cloud = config.remote_access.vibe_cloud
    return bool(
        cloud.enabled
        and cloud.instance_id
        and cloud.has_credential('instance_secret')
        and cloud.backend_url
    )


def _normalize_authorization_revision(value: Any) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError("invalid_authorization_revision")
    return value


def _authorization_revision_pairing_identity(
    config: V2Config,
) -> tuple[bool, str, str, str]:
    cloud = config.remote_access.vibe_cloud
    return (
        bool(cloud.enabled),
        str(cloud.backend_url or "").strip().rstrip("/"),
        str(cloud.instance_id or "").strip(),
        str(require_remote_access(config).instance_secret or "").strip(),
    )


def _assert_authorization_revision_pairing(
    expected: tuple[bool, str, str, str],
) -> None:
    """Fail closed when the captured acknowledgement no longer owns pairing."""

    try:
        current = _authorization_revision_pairing_identity(V2Config.load())
    except Exception as exc:
        raise AuthorizationRevisionPairingChangedError(
            "authorization_revision_pairing_changed"
        ) from exc
    if current != expected:
        raise AuthorizationRevisionPairingChangedError(
            "authorization_revision_pairing_changed"
        )


@contextmanager
def _authorization_revision_pairing_lock(*, persistence_required: bool):
    try:
        with config_file_lock():
            yield
    except TimeoutError as exc:
        if persistence_required:
            raise
        raise AuthorizationRevisionPairingChangedError(
            "authorization_revision_pairing_changed"
        ) from exc


def _authorization_revision_file_signature(path: Path) -> tuple[int, int, int, int] | None:
    try:
        metadata = path.stat()
    except OSError:
        return None
    return (
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
        metadata.st_size,
        metadata.st_ino,
    )


def _read_authorization_revision_payload(path: Path) -> Any:
    """Read the watermark payload, treating malformed content as absent."""

    try:
        return runtime.read_json(path)
    except (OSError, TypeError, ValueError, UnicodeDecodeError):
        return None


def _load_authorization_revision_snapshot(config: V2Config) -> tuple[int, float] | None:
    global _AUTHORIZATION_REVISION_CACHE

    instance_id = str(config.remote_access.vibe_cloud.instance_id or "").strip()
    if not instance_id:
        return None
    state_path = _authorization_revision_state_path()
    with _AUTHORIZATION_REVISION_LOCK:
        file_signature = _authorization_revision_file_signature(state_path)
        cached = _AUTHORIZATION_REVISION_CACHE
        cache_matches = (
            cached is not None
            and cached.state_path == state_path
            and cached.instance_id == instance_id
        )
        if cache_matches and cached.file_signature == file_signature:
            return cached.revision, cached.source_updated_at
        payload = _read_authorization_revision_payload(state_path)
        if not isinstance(payload, dict) or payload.get("schema_version") != 1:
            if cache_matches and cached is not None:
                _AUTHORIZATION_REVISION_CACHE = _AuthorizationRevisionCache(
                    state_path=state_path,
                    instance_id=instance_id,
                    revision=cached.revision,
                    source_updated_at=cached.source_updated_at,
                    file_signature=file_signature,
                )
                return cached.revision, cached.source_updated_at
            if cache_matches:
                _AUTHORIZATION_REVISION_CACHE = None
            return None
        if str(payload.get("instance_id") or "").strip() != instance_id:
            if cache_matches:
                _AUTHORIZATION_REVISION_CACHE = None
            return None
        try:
            revision = _normalize_authorization_revision(payload.get("authorization_revision"))
            source_updated_at = float(payload["source_updated_at"])
        except (KeyError, TypeError, ValueError):
            if cache_matches and cached is not None:
                _AUTHORIZATION_REVISION_CACHE = _AuthorizationRevisionCache(
                    state_path=state_path,
                    instance_id=instance_id,
                    revision=cached.revision,
                    source_updated_at=cached.source_updated_at,
                    file_signature=file_signature,
                )
                return cached.revision, cached.source_updated_at
            if cache_matches:
                _AUTHORIZATION_REVISION_CACHE = None
            return None
        if cache_matches and cached.revision > revision:
            revision = cached.revision
            source_updated_at = cached.source_updated_at
        _AUTHORIZATION_REVISION_CACHE = _AuthorizationRevisionCache(
            state_path=state_path,
            instance_id=instance_id,
            revision=revision,
            source_updated_at=source_updated_at,
            file_signature=file_signature,
        )
        return revision, source_updated_at


def current_authorization_revision(
    config: V2Config,
    *,
    now: float | None = None,
) -> int | None:
    """Return the current fresh device-synchronized authorization revision."""

    snapshot = _load_authorization_revision_snapshot(config)
    return _fresh_authorization_revision(snapshot, now=time.time() if now is None else now)


def _fresh_authorization_revision(snapshot: tuple[int, float] | None, *, now: float) -> int | None:
    if snapshot is None:
        return None
    revision, source_updated_at = snapshot
    age = now - source_updated_at
    if age < 0 or age > AUTHORIZATION_REVISION_MAX_AGE_SECONDS:
        return None
    return revision


def _install_authorization_revision(
    config: V2Config,
    value: Any,
    *,
    persistence_required: bool,
    pairing_guard: Callable[[], None] | None = None,
) -> int:
    global _AUTHORIZATION_REVISION_CACHE

    revision = _normalize_authorization_revision(value)
    pairing_identity = _authorization_revision_pairing_identity(config)
    instance_id = pairing_identity[2]
    if not instance_id:
        raise ValueError("invalid_authorization_revision")
    state_path = _authorization_revision_state_path()
    source_updated_at = time.time()
    with _authorization_revision_pairing_lock(
        persistence_required=persistence_required,
    ):
        with _AUTHORIZATION_REVISION_LOCK:
            cached = _AUTHORIZATION_REVISION_CACHE
            cache_matches = (
                cached is not None
                and cached.state_path == state_path
                and cached.instance_id == instance_id
            )
            cached_revision = cached.revision if cache_matches else None
            previous_revision = cached_revision
            changed = cached_revision != revision
            file_signature = None
            try:
                state_path.parent.mkdir(parents=True, exist_ok=True)
                with _authorization_revision_file_lock(state_path):
                    if pairing_guard is not None:
                        try:
                            pairing_guard()
                        except AuthorizationRevisionPairingChangedError:
                            raise
                        except Exception as exc:
                            raise AuthorizationRevisionPairingChangedError(
                                "authorization_revision_pairing_changed"
                            ) from exc
                    _assert_authorization_revision_pairing(pairing_identity)
                    persisted = _read_authorization_revision_payload(state_path)
                    persisted_revision = None
                    if (
                        isinstance(persisted, dict)
                        and persisted.get("schema_version") == 1
                        and str(persisted.get("instance_id") or "").strip() == instance_id
                    ):
                        try:
                            persisted_revision = _normalize_authorization_revision(
                                persisted.get("authorization_revision")
                            )
                        except ValueError:
                            persisted_revision = None
                    if persisted_revision is not None and (
                        previous_revision is None or persisted_revision > previous_revision
                    ):
                        previous_revision = persisted_revision
                    if cached_revision is None:
                        changed = persisted_revision != revision
                    if previous_revision is not None and revision < previous_revision:
                        raise ValueError("authorization_revision_regressed")
                    runtime.write_json(
                        state_path,
                        {
                            "schema_version": 1,
                            "instance_id": instance_id,
                            "authorization_revision": revision,
                            "source_updated_at": source_updated_at,
                            # Login, ACL acknowledgements, refresh and fallback sync
                            # can advance the revision, never release member push.
                            **({'member_push_hold': persisted['member_push_hold']}
                               if isinstance(persisted, dict) and 'member_push_hold' in persisted else {}),
                        },
                    )
                    file_signature = _authorization_revision_file_signature(state_path)
            except (OSError, TimeoutError):
                if persistence_required:
                    raise
                if previous_revision is not None and revision < previous_revision:
                    raise ValueError("authorization_revision_regressed") from None
                logger.warning(
                    "Authorization revision acknowledgement could not be persisted",
                    exc_info=True,
                )
            _AUTHORIZATION_REVISION_CACHE = _AuthorizationRevisionCache(
                state_path=state_path,
                instance_id=instance_id,
                revision=revision,
                source_updated_at=source_updated_at,
                file_signature=file_signature,
            )
    if changed:
        try:
            from vibe.sse_broker import broker

            broker.publish(
                "authorization.changed",
                {"instance_authorization_revision": revision},
            )
        except Exception:
            logger.debug("failed to publish authorization revision change", exc_info=True)
    return revision


def _replace_authorization_revision(
    config: V2Config,
    value: Any,
    *,
    pairing_guard: Callable[[], None] | None = None,
) -> int:
    return _install_authorization_revision(
        config,
        value,
        persistence_required=True,
        pairing_guard=pairing_guard,
    )


def acknowledge_authorization_revision(
    config: V2Config,
    value: Any,
    *,
    pairing_guard: Callable[[], None] | None = None,
) -> int:
    """Record a mutation acknowledgement without regressing a newer watermark."""

    try:
        return _install_authorization_revision(
            config,
            value,
            persistence_required=False,
            pairing_guard=pairing_guard,
        )
    except ValueError as exc:
        if str(exc) != "authorization_revision_regressed":
            raise
        snapshot = _load_authorization_revision_snapshot(config)
        if snapshot is None:
            raise
        # An out-of-order acknowledgement must not refresh the timestamp for the
        # newer revision; it confirms only the older epoch carried in its result.
        return snapshot[0]


def _clear_authorization_revision_cache() -> None:
    global _AUTHORIZATION_REVISION_CACHE

    with _AUTHORIZATION_REVISION_LOCK:
        _AUTHORIZATION_REVISION_CACHE = None


def _state_connector(name: str) -> dict[str, Any] | None:
    state = _read_state()
    if not state:
        return None
    record = state.get(name)
    if isinstance(record, dict):
        return record
    if name == "active" and isinstance(state.get("pid"), int):
        return {"pid": state["pid"], "metrics_url": state.get("metrics_url")}
    return None


def _pending_tail_rollback() -> dict[str, Any] | None:
    state = _read_state() or {}
    pending = state.get("pending_tail_rollback")
    if not isinstance(pending, dict):
        return None
    active_pid = pending.get("active_pid")
    previous_protocol = pending.get("previous_protocol")
    if not isinstance(active_pid, int) or previous_protocol not in {"quic", "http2"}:
        return None
    return pending


def _connector_lane_reserved_locked(*, owner: threading.Thread | None = None) -> bool:
    """Check the candidate lane, optionally rechecking an existing reservation.

    Callers must hold ``_RECOVERY_LOCK``. Connector state and the candidate PID
    file are checked under ``_CONNECTOR_LOCK`` so settings and recovery observe
    one ownership boundary.
    """

    if _RECOVERY_THREAD is not owner:
        return True
    with _CONNECTOR_LOCK:
        return any(
            (
                connector_comparison.pending(_state_connector('active') or {}),
                _state_connector("candidate"),
                _state_connector("draining"),
                _pending_tail_rollback(),
                _read_pid_file(_candidate_pid_path()),
            )
        )


def _clear_pending_tail_rollback(*, force: bool = False) -> None:
    try:
        with _connector_lifecycle(timeout=CLEANUP_LOCK_WAIT_SECONDS), _CONNECTOR_LOCK:
            state = _read_state() or {}
            pending = state.get("pending_tail_rollback")
            active = state.get("active")
            if not isinstance(pending, dict):
                return
            if (
                not force
                and isinstance(active, dict)
                and isinstance(pending.get("active_pid"), int)
                and active.get("pid") != pending.get("active_pid")
            ):
                return
            state["pending_tail_rollback"] = None
            runtime.write_json(_state_path(), state)
    except _ConnectorLifecycleBusy:
        _log_stranded_records("pending tail rollback", None)


def _log_stranded_records(kind: str, pid: int | None) -> None:
    # Needs a lifecycle holder stuck for CLEANUP_LOCK_WAIT_SECONDS. Monitor
    # reconciliation clears what remains: draining and rollback records on a later
    # tick, a candidate at the next monitor start.
    logger.error("Tunnel %s records stay after the lifecycle lock stayed busy pid=%s", kind, pid)


def _replace_state_connector(name: str, record: dict[str, Any] | None) -> dict[str, Any]:
    state = (_launch_state() if record and 'network_policy' in record else _read_state()) or {}
    state["schema_version"] = 2
    state[name] = record
    if name == "active" and record:
        state["pid"] = record.get("pid")
    runtime.write_json(_state_path(), state)
    return state


def _read_text_tail(path: Path, byte_limit: int) -> str | None:
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - byte_limit))
            return handle.read(byte_limit).decode("utf-8", errors="replace")
    except Exception:
        return None


def _observed_cloudflared_origin_service() -> str | None:
    active = _state_connector("active") or {}
    stderr_path = Path(str(active.get("stderr_path") or _cloudflared_stderr_path()))
    if rebase_into_home(stderr_path) is not None:
        return None
    content = _read_text_tail(stderr_path, STATUS_LOG_TAIL_BYTES)
    if content is None:
        return None
    pattern = re.compile(
        r'originService=([^\s"]+)'
        r'|\\"service\\":\\"(http://[^"\\]+)\\"'
        r'|(?<!\\)"service":"(http://[^"]+)"'
    )
    last_origin = None
    for match in pattern.finditer(content):
        last_origin = next((group for group in match.groups() if group), None)
    return str(last_origin) if last_origin else None


def _running_signature(pid: int | None) -> dict[str, str] | None:
    if not _is_cloudflared_pid(pid):
        return None
    state = _read_state()
    if state is None or state.get("pid") != pid:
        return None
    return {
        **connector_policy.running_target(state, pid),
        "provider": str(state.get("provider") or ""),
        "binary_path": str(state.get("binary_path") or ""),
        "public_url": str(state.get("public_url") or ""),
        "tunnel_token_sha256": str(state.get("tunnel_token_sha256") or ""),
        "transport_protocol": str(state.get("transport_protocol") or ""),
        "edge_ip_version": str(state.get("edge_ip_version") or "4"),
        "edge_bind_address": str(state.get("edge_bind_address") or ""),
    }


def _running_connector_has_metrics(pid: int | None) -> bool:
    active = _state_connector("active") or {}
    metrics_url = active.get("metrics_url")
    if active.get("pid") != pid or not isinstance(metrics_url, str) or not metrics_url:
        return False
    try:
        command = runtime.get_process_command(pid)
        arguments = shlex.split(command, posix=os.name != "nt") if command else []
    except (OSError, ValueError):
        return False
    return any(argument == "--metrics" or argument.startswith("--metrics=") for argument in arguments)


def tunnel_quality_snapshot() -> dict[str, Any] | None:
    with _QUALITY_SNAPSHOT_LOCK:
        if _QUALITY_SNAPSHOT is not None and _QUALITY_SNAPSHOT_PATH == _quality_state_path():
            return json.loads(json.dumps(_QUALITY_SNAPSHOT))
    payload = runtime.read_json(_quality_state_path())
    if isinstance(payload, dict) and payload.get("schema_version") in {1, 2}:
        return payload
    return None


def _live_network_edge_locations(active: dict[str, Any], pid: int | None) -> list[str]:
    metrics_url = active.get("metrics_url")
    if active.get("pid") != pid or not isinstance(metrics_url, str) or not metrics_url:
        return []
    try:
        sample = tunnel_quality.scrape_metrics(metrics_url)
    except Exception:
        logger.debug("Could not obtain live Tunnel edge locations", exc_info=True)
        return []
    return list(sample.edge_locations)


def _connector_presence(pid: int | None, pid_state: str) -> str:
    """Any tracked connector can serve during handover. This is not a readiness check."""
    if pid_state == 'cloudflared':
        return 'running'
    try:
        # Do not infer absence between spawn and publication. The ordinary
        # best-effort readers conflate unreadable records with missing ones.
        with _connector_lifecycle(timeout=0, required=True):
            recorded = []
            for path in (_pid_path(), _candidate_pid_path()):
                try:
                    recorded.append(int(path.read_text(encoding='utf-8')))
                except FileNotFoundError:
                    pass
            try:
                state = json.loads(_state_path().read_text(encoding='utf-8'))
            except FileNotFoundError:
                state = {}
            if not isinstance(state, dict):
                return 'unknown'
            if 'pid' in state:  # Also covers records predating the active slot.
                recorded.append(state['pid'])
            for slot in ('active', 'candidate', 'draining'):
                record = state.get(slot)
                if record is not None:
                    recorded.append(record['pid'])
            if any(type(value) is not int or value <= 0 for value in recorded):
                return 'unknown'
            states = {pid_state}
            for other in set(recorded) - {pid}:
                states.add(_cloudflared_pid_state(other))
            if 'cloudflared' in states:
                return 'running'
            return 'stopped' if states <= {'dead', 'other'} else 'unknown'
    except (_ConnectorLifecycleBusy, OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
        return 'unknown'


def status(
    config: V2Config | None = None,
    *,
    client_colo: str | None = None,
    client_access: str = "local",
    include_network_path: bool = False,
) -> dict[str, Any]:
    try:
        config = config or V2Config.load()
    except Exception:
        config = None
    pid = _read_pid()
    pid_state = _cloudflared_pid_state(pid)
    running = pid_state == "cloudflared"
    presence = _connector_presence(pid, pid_state)
    # Sample the same handover before stale-active cleanup can discard its record.
    policy = None
    if presence != 'stopped' and config is not None:
        try:
            policy = connector_policy.snapshot(pid, _effective_ui_port(config), running=running)
        except Exception:
            # An optional sample cannot prevent a start or a heartbeat.
            policy = {'schema_version': 1, 'state': 'unknown'}
    if pid and pid_state in {"dead", "other"}:
        _discard_exited_connector_records(pid)
    cloud = getattr(getattr(config, "remote_access", None), "vibe_cloud", None) if config else None
    binary = _resolve_binary(config)
    result = {
        "ok": True,
        "provider": "vibe_cloud",
        "enabled": bool(getattr(cloud, "enabled", False)),
        "public_url": getattr(cloud, "public_url", "") if cloud else "",
        "paired": bool(getattr(cloud, "instance_id", "") and cloud.has_credential('tunnel_token')) if cloud else False,
        "running": running,
        "pid": pid if running or pid_state == "unknown" else None,
        "pid_state": pid_state,
        "connector_presence": presence,
        "binary_found": bool(binary),
        "binary_path": binary,
        "binary_version": _version(binary) if binary else None,
        "transport_protocol": _configured_protocol(config) if config is not None else "auto",
        "settings": _remote_access_settings(config) if config is not None else {
            "transport_protocol": "auto",
            "auto_recovery": True,
            "optimization_profile": "balanced",
            "edge_ip_version": "4",
            "edge_bind_address": "",
        },
    }
    try:
        from vibe import direct_lifecycle

        result["direct"] = direct_lifecycle.status_for_config(config)
    except Exception:
        result["direct"] = {
            "enabled": bool(getattr(cloud, "direct", False)),
            "state": "waiting-permission" if getattr(cloud, "direct", False) else "disabled",
            "reason": "awaiting_runtime_status" if getattr(cloud, "direct", False) else "setting_off",
            "certificate_not_after": None,
            "transport_running": False,
            "direct_access_allowed": None,
        }
    if (result['paired'] and result['enabled'] and not running and presence == 'stopped'
            and connector_recovery.available()):
        result['local_reconnect_available'] = True
    quality = tunnel_quality_snapshot()
    if quality is not None:
        result["tunnel_quality"] = quality
    if tunnel_renewal.ENABLED and include_network_path:
        tunnel_renewal.reporting(config, result)
    if policy is not None:
        result['network_policy'] = policy
    if running and include_network_path:
        active = _state_connector("active") or {}
        result["network_path"] = cloudflare_network.network_path_snapshot(
            _live_network_edge_locations(active, pid),
            active.get("metrics_url") if isinstance(active.get("metrics_url"), str) else None,
            client_colo=client_colo,
            client_access=client_access,
        )
    return result


def connector_connects(*, within: float = 20.0) -> bool:
    """Whether Cloudflare has registered a connection of a running connector, waiting for one ``within`` seconds.

    Without one the address does not open. That the process runs says nothing of it: it goes on dialing for as long as it
    lives, also for a tunnel that Cloudflare does not know."""
    deadline = time.monotonic() + within
    while True:
        # While one takes over from another, any of them carries the address. No process is no answer yet: `start`
        # puts a second connector in the place of one that did not connect.
        for connector in filter(None, map(_state_connector, ("active", "candidate", "draining"))):
            metrics_url = connector.get("metrics_url")
            if not isinstance(metrics_url, str) or not _is_cloudflared_pid(connector.get("pid")):
                continue
            try:
                if (tunnel_quality.scrape_metrics(metrics_url).registered_connections or 0) > 0:
                    return True
            except Exception:
                logger.debug("The connector does not say yet how it is connected", exc_info=True)
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)


#: One question to the public address, and the pause before the next.
_ADDRESS_QUESTION_SECONDS = 3.5
_ADDRESS_PAUSE_SECONDS = 2.0


def address_opens(*, within: float = 45.0) -> bool:
    """Whether this computer's address answers whoever calls it from outside, waiting for that ``within`` seconds; 0 asks once.

    Cloudflare registers a connection some seconds before all of its entrances know the way to it. Until then whoever
    opens the address sees an error page of Cloudflare's. No is not a fault: this computer's own network may hide the answer."""
    if not (url := _public_health_url(V2Config.load())):
        return False
    opens, over = threading.Event(), threading.Event()

    def ask() -> None:
        try:
            with _public_probe_session() as session:
                while not over.is_set():
                    try:
                        with session.get(url, timeout=_ADDRESS_QUESTION_SECONDS, allow_redirects=False,
                                         headers={"Cache-Control": "no-cache"}) as answer:
                            if 200 <= answer.status_code < 300:
                                opens.set()
                                return
                    except Exception:
                        logger.debug("The address does not answer yet", exc_info=True)
                    if not within or over.wait(_ADDRESS_PAUSE_SECONDS):
                        return
        finally:
            over.set()

    # Of its own, for a name that the system looks up in vain can take longer than any limit given to the request.
    threading.Thread(target=ask, name="address-opens", daemon=True).start()
    try:
        over.wait(max(within, _ADDRESS_QUESTION_SECONDS))
        return opens.is_set()
    finally:
        over.set()


def avibe_state(*, within: float = 0.0) -> str:
    """How this computer's own Avibe is: ``running``, ``not_answering`` or ``not_running``.

    Behind a connected tunnel only the first opens. One that starts is waited for ``within`` seconds. The process
    record decides whether it runs, for another program may answer on its port."""
    from vibe import runtime

    deadline = time.monotonic() + within
    while not runtime.recorded_ui_is_gone():
        if _local_ui_healthy(None):
            return "running"
        if time.monotonic() >= deadline:
            return "not_answering"
        time.sleep(0.5)
    return "not_running"


def _discard_exited_connector_records(pid: int) -> None:
    """Remove an exited connector's records unless a lifecycle change owns them.

    Called from status(), which must never block: it only try-locks, and
    rechecks the records under the lock.
    """

    try:
        with _connector_lifecycle(timeout=0):
            state = _cloudflared_pid_state(pid)
            if _read_pid() != pid or state not in {'dead', 'other'}:
                return
            active = _state_connector('active') or {}
            if active.get('pid') == pid:
                connector_comparison.before_stop(active, exited=True)
            _pid_path().unlink(missing_ok=True)
            candidate = _state_connector("candidate") or {}
            candidate_state = _cloudflared_pid_state(candidate.get("pid"))
            if (
                candidate_state not in {"cloudflared", "unknown"}
                # Keep retirement ownership until the monitor reconciles it,
                # even if the winning connector has already exited.
                and _state_connector("draining") is None
                and _pending_tail_rollback() is None
            ):
                _state_path().unlink(missing_ok=True)
    except _ConnectorLifecycleBusy:
        return


def network_interfaces(*, require_up: bool = False) -> dict[str, Any]:
    """Return source addresses; recovery requires positive link status too."""

    try:
        stats = psutil.net_if_stats()
        interface_addresses = psutil.net_if_addrs()
    except (OSError, psutil.Error):
        logger.debug("Could not enumerate Tunnel source addresses", exc_info=True)
        return {"ok": True, "interfaces": []}
    interfaces: list[dict[str, Any]] = []
    for name, addresses in interface_addresses.items():
        interface_stats = stats.get(name)
        if (interface_stats is None and require_up) or (interface_stats is not None and not interface_stats.isup):
            continue
        for address in addresses:
            if address.family not in {socket.AF_INET, socket.AF_INET6}:
                continue
            raw_address = str(address.address or "").split("%", 1)[0]
            try:
                parsed = ipaddress.ip_address(raw_address)
            except ValueError:
                continue
            if (
                parsed.is_loopback
                or parsed.is_link_local
                or parsed.is_multicast
                or parsed.is_unspecified
            ):
                continue
            interfaces.append(
                {
                    "id": f"{name}:{parsed}",
                    "name": name,
                    "address": str(parsed),
                    "ip_version": str(parsed.version),
                }
            )
    interfaces.sort(key=lambda item: (item["name"], item["ip_version"], item["address"]))
    return {"ok": True, "interfaces": interfaces}


def edge_binding_error(config: V2Config) -> str | None:
    """Validate a configured source address against the host's live interfaces."""

    bind_address = _configured_edge_bind_address(config)
    if not bind_address:
        return None
    live_addresses = {
        item["address"] for item in network_interfaces()["interfaces"]
    }
    if bind_address not in live_addresses:
        return "edge_bind_address_unavailable"
    bind_version = str(ipaddress.ip_address(bind_address).version)
    configured_version = _configured_edge_ip_version(config)
    if configured_version != "auto" and configured_version != bind_version:
        return "edge_bind_address_family_mismatch"
    return None


def _bounded_tunnel_addresses(timeout_seconds: float = 2.0) -> list[tuple[int, str]]:
    completed = threading.Event()
    resolved: list[tuple[int, str]] = []

    def resolve() -> None:
        for hostname in _TUNNEL_CONNECTIVITY_HOSTS:
            try:
                for family, _socktype, _protocol, _canonname, sockaddr in socket.getaddrinfo(
                    hostname,
                    _TUNNEL_CONNECTIVITY_PORT,
                    type=socket.SOCK_STREAM,
                ):
                    if family not in {socket.AF_INET, socket.AF_INET6}:
                        continue
                    item = (family, str(sockaddr[0]))
                    if item not in resolved:
                        resolved.append(item)
            except OSError:
                logger.debug("Tunnel connectivity DNS lookup failed for %s", hostname, exc_info=True)
        completed.set()

    threading.Thread(target=resolve, name="vibe-tunnel-dns", daemon=True).start()
    completed.wait(max(0.1, timeout_seconds))
    return list(resolved)


def _tcp_tunnel_reachable(
    addresses: list[tuple[int, str]],
    *,
    bind_address: str = "",
    timeout_seconds: float = 2.0,
) -> bool:
    bind_ip = ipaddress.ip_address(bind_address) if bind_address else None
    deadline = time.monotonic() + max(0.1, timeout_seconds)
    for family, address in addresses:
        if bind_ip is not None and (
            (family == socket.AF_INET and bind_ip.version != 4)
            or (family == socket.AF_INET6 and bind_ip.version != 6)
        ):
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            with socket.socket(family, socket.SOCK_STREAM) as probe:
                probe.settimeout(min(0.5, remaining))
                if bind_ip is not None:
                    probe.bind((str(bind_ip), 0))
                target = (
                    (address, _TUNNEL_CONNECTIVITY_PORT, 0, 0)
                    if family == socket.AF_INET6
                    else (address, _TUNNEL_CONNECTIVITY_PORT)
                )
                probe.connect(target)
                return True
        except OSError:
            continue
    return False


def connectivity_diagnostics(config: V2Config | None = None) -> dict[str, Any]:
    config = config or V2Config.load()
    current = status(config)
    requested_family = _configured_edge_ip_version(config)
    resolved_addresses = _bounded_tunnel_addresses()
    addresses = resolved_addresses
    if requested_family in {"4", "6"}:
        expected_family = socket.AF_INET if requested_family == "4" else socket.AF_INET6
        addresses = [item for item in addresses if item[0] == expected_family]
    tcp_available = _tcp_tunnel_reachable(
        addresses,
        bind_address=_configured_edge_bind_address(config),
    ) if addresses else False
    quality = current.get("tunnel_quality") or {}
    active = _state_connector("active") or {}
    sampled_at = _parse_timestamp(quality.get("sampled_at")) if isinstance(quality, dict) else None
    now = time.time()
    quality_is_fresh = (
        isinstance(quality, dict)
        and isinstance(active.get("pid"), int)
        and sampled_at is not None
        and -5 <= now - sampled_at <= QUALITY_COMPARISON_MAX_AGE_SECONDS
        and (
            not isinstance(active.get("started_at"), (int, float))
            or sampled_at >= float(active["started_at"])
        )
    )
    if not quality_is_fresh:
        quality = {}
    effective_protocol = str(
        (quality.get("transport") or {}).get("effective")
        or quality.get("protocol")
        or "unknown"
    )
    quic_status = "available" if current.get("running") and effective_protocol == "quic" else "unknown"
    http2_status = (
        "available"
        if tcp_available or (current.get("running") and effective_protocol == "http2")
        else "unavailable" if addresses else "unknown"
    )
    return {
        "ok": True,
        "sampled_at": tunnel_quality.utc_timestamp(time.time()),
        "effective_protocol": effective_protocol,
        "dns": {"status": "available" if addresses else "unavailable"},
        "quic": {
            "status": quic_status,
            "source": "active_connector" if quic_status == "available" else "not_observed",
        },
        "http2": {
            "status": http2_status,
            "source": "tcp_probe" if tcp_available else "active_connector" if http2_status == "available" else "tcp_probe",
        },
        "cloudflared_version": current.get("binary_version"),
    }


def apply_settings(payload: dict[str, Any], *, operation_id: str | None = None, expected_binding: str | None = None) -> dict[str, Any]:
    """Persist Tunnel controls, replacing a live Connector without an outage."""

    if not isinstance(payload, dict):
        return {"ok": False, "error": "remote_access_settings_invalid"}
    unknown = set(payload) - _REMOTE_ACCESS_SETTING_FIELDS
    if unknown:
        return {"ok": False, "error": "remote_access_settings_invalid"}
    current_config = V2Config.load()
    candidate_payload = api.config_to_payload(current_config, include_secrets=True)
    cloud_payload = candidate_payload["remote_access"]["vibe_cloud"]
    cloud_payload.update(payload)
    try:
        candidate_config = V2Config.from_payload(candidate_payload)
    except ValueError as exc:
        return {
            **status(current_config),
            "ok": False,
            "error": "remote_access_settings_invalid",
            "detail": str(exc),
        }

    binding_error = edge_binding_error(candidate_config)
    if binding_error is not None:
        return {
            **status(current_config),
            "ok": False,
            "error": binding_error,
        }

    from vibe.connection_settings import AUTOMATIC, FIELDS, binding, journal
    network_fields = {FIELDS[key] for key in AUTOMATIC} & set(payload)

    def legacy_reserved(config):
        return operation_id is None and network_fields and journal.legacy_busy(config, network_fields)

    def persist(new_settings: dict[str, Any], *, promotion: tuple[int, str] | None = None):
        with config_file_lock():
            live = V2Config.load()
            if legacy_reserved(live):
                raise RuntimeError('remote_access_settings_unavailable')
            if expected_binding is not None and binding(live) != expected_binding:
                raise RuntimeError("connection_binding_changed")
            if operation_id is not None:
                journal.applying(live, operation_id)
            if any(_remote_access_settings(live)[k] != previous_settings[k] for k in new_settings):
                raise RuntimeError("remote_access_settings_changed")
            if operation_id is not None:
                state = journal.load(live)
                op = journal.owned(state, operation_id, 'applying')
                if promotion is not None:
                    # Write ahead of both config persistence and promotion. The
                    # candidate record (including started_at) becomes the active
                    # record unchanged. No post-promotion write is needed to
                    # prove which connector this operation could have installed.
                    pid, url = promotion
                    candidate = connector_generation('candidate', pid=pid, metrics_url=url)
                    if not candidate:
                        raise RuntimeError('candidate_state_changed')
                    if op.get('candidateGeneration'):
                        # An inherited repair may straddle an earlier promotion.
                        # Keep its actually active fence before staging this one.
                        active = connector_generation()
                        if not active:
                            raise RuntimeError('active_state_unavailable')
                        op['generation'] = active if active in (op.get('generation'), op['candidateGeneration']) else None
                    op['candidateGeneration'] = candidate
                op['writeStarted'] = True
                journal.save(state)
            saved = api.save_config({"remote_access": {"vibe_cloud": new_settings}})
            if promotion is None:
                if operation_id is not None:
                    state = journal.load(saved)
                    journal.owned(state, operation_id, "applying")
                    journal.finish(state, "applied", "saved_without_connector")
                else:
                    journal.legacy_supersede(saved, set(new_settings))
            return saved

    previous_settings = _remote_access_settings(current_config)
    candidate_settings = _remote_access_settings(candidate_config)
    if previous_settings == candidate_settings:
        # A no-op never cancels work. A value still awaiting rollback, however,
        # is not safe to affirm as the current setting.
        if operation_id is None and network_fields:
            with config_file_lock():
                if journal.legacy_busy(V2Config.load(), network_fields, noop=True):
                    return {**status(current_config), 'ok': False, 'error': 'remote_access_settings_unavailable'}
        return {**status(current_config), "ok": True, "settings_applied": False}
    connector_fields = {
        "transport_protocol",
        "edge_ip_version",
        "edge_bind_address",
    }
    connector_changed = any(
        previous_settings[field] != candidate_settings[field]
        for field in connector_fields
    )
    current_status = status(current_config)
    if not connector_changed:
        try:
            candidate_config = persist(payload)
        except RuntimeError as exc:
            if str(exc) != 'remote_access_settings_unavailable':
                raise
            return {**current_status, 'ok': False, 'error': 'remote_access_settings_unavailable'}
        return {
            **status(candidate_config),
            "ok": True,
            "settings_applied": True,
            "connector_replaced": False,
        }

    with _RECOVERY_LOCK:
        if _connector_lane_reserved_locked() or legacy_reserved(V2Config.load()):
            return {
                **current_status,
                "ok": False,
                "error": "remote_access_settings_unavailable",
            }
        with _CONNECTOR_LOCK:
            live_config = V2Config.load()
            live_status = status(live_config)
            if (
                live_status.get("pid_state") == "unknown"
                or _remote_access_settings(live_config) != previous_settings
            ):
                return {
                    **live_status,
                    "ok": False,
                    "error": "remote_access_settings_unavailable",
                }
            if not live_status.get("running"):
                candidate_config = persist(payload)
                return {
                    **status(candidate_config),
                    "ok": True,
                    "settings_applied": True,
                    "connector_replaced": False,
                }

    current_status = live_status

    binary = _resolve_binary(candidate_config)
    if not binary:
        return {**current_status, "ok": False, "error": "cloudflared_not_found"}
    previous_runtime_signature = _runtime_signature(current_config, binary)

    def start_settings_candidate(protocol: str) -> tuple[int, str] | None:
        with _connector_lifecycle(), _RECOVERY_LOCK:
            if _connector_lane_reserved_locked() or legacy_reserved(V2Config.load()):
                return None
            with _CONNECTOR_LOCK:
                return _start_candidate_connector(
                    candidate_config,
                    binary,
                    protocol,
                )

    candidate_pid: int | None = None
    used_auto_fallback = False
    try:
        page_auto = operation_id is not None and _configured_protocol(candidate_config) == 'auto'
        if page_auto:
            returning_to_auto = (
                "transport_protocol" in payload
                and _configured_protocol(current_config) in {"quic", "http2"}
            )
            observed_live = (
                _effective_protocol(_state_connector("active"), None)
                if returning_to_auto
                else "unknown"
            )
            requested_protocol = (
                observed_live
                if observed_live in {"quic", "http2"}
                else _explicit_candidate_protocol(candidate_config)
            )
        else:
            requested_protocol = _initial_connector_protocol(candidate_config)
        started_candidate = start_settings_candidate(requested_protocol)
        if started_candidate is None:
            return {
                **current_status,
                "ok": False,
                "error": "remote_access_settings_unavailable",
            }
        candidate_pid, metrics_url = started_candidate
        if not _wait_candidate_ready(candidate_pid, metrics_url):
            fallback_to_auto = (
                _configured_protocol(candidate_config) == "auto"
                and requested_protocol in {"quic", "http2"}
            )
            _discard_candidate_connector(candidate_pid)
            candidate_pid = None
            if not fallback_to_auto:
                raise RuntimeError("candidate_not_ready")
            fallback = _other_transport(requested_protocol) if page_auto else 'auto'
            used_auto_fallback = not page_auto
            started_candidate = start_settings_candidate(fallback)
            if started_candidate is None:
                return {
                    **current_status,
                    "ok": False,
                    "error": "remote_access_settings_unavailable",
                }
            candidate_pid, metrics_url = started_candidate
            if not _wait_candidate_ready(candidate_pid, metrics_url):
                raise RuntimeError("candidate_not_ready")
        with _connector_lifecycle(), _CONNECTOR_LOCK:
            with CONFIG_LOCK:
                live_config = V2Config.load()
                live_binary = _resolve_binary(live_config)
                if (
                    live_binary != binary
                    or live_config.remote_access.vibe_cloud.enabled
                    != current_config.remote_access.vibe_cloud.enabled
                    or _runtime_signature(live_config, binary) != previous_runtime_signature
                    or _remote_access_settings(live_config) != previous_settings
                ):
                    raise RuntimeError("remote_access_settings_changed")
                candidate_config = persist(payload, promotion=(candidate_pid, metrics_url))
            try:
                replaced = _promote_candidate_connector(candidate_pid, runtime_signature=_runtime_signature(candidate_config, binary))
            except Exception:
                with config_file_lock():
                    latest = V2Config.load()
                    if binding(latest) == binding(candidate_config):
                        restore = {k: previous_settings[k] for k in payload if _remote_access_settings(latest)[k] == candidate_settings[k]}
                        if restore:
                            api.save_config({"remote_access": {"vibe_cloud": restore}}, validate_remote_access_network=False)
                raise
            candidate_pid = None  # now active; a journal I/O failure must never discard it as a candidate
            if used_auto_fallback:
                try:
                    _set_preferred_protocol(None)
                except OSError:
                    logger.debug("Could not clear unready preferred protocol after settings fallback", exc_info=True)
            with config_file_lock():
                if operation_id is not None:
                    journal.verifying(candidate_config, operation_id, connector_generation())
                else:
                    journal.legacy_supersede(candidate_config, set(payload))
    except Exception as exc:
        if candidate_pid is not None:
            _discard_candidate_connector(candidate_pid)
        return {
            **status(current_config),
            "ok": False,
            "error": "remote_access_settings_apply_failed",
            "detail": str(exc),
        }

    drained = _drain_tracked_connector(replaced)
    return {
        **status(candidate_config),
        "ok": True,
        "settings_applied": True,
        "connector_replaced": True,
        "previous_connector_drained": drained,
    }


def connector_generation(slot: str = 'active', *, pid: int | None = None, metrics_url: str | None = None) -> str | None:
    record = _state_connector(slot) or {}
    if ((pid is not None and record.get('pid') != pid) or (metrics_url is not None and record.get('metrics_url') != metrics_url)
            or not record.get('started_at') or not record.get('metrics_url') or not _is_cloudflared_pid(record.get('pid'))):
        return None
    return hashlib.sha256(json.dumps([record['pid'], record['started_at'], record['metrics_url']]).encode()).hexdigest()


def live_direct_status(config: V2Config, *, wait_for_setting: bool = False) -> dict[str, Any] | None:
    """CLI-only local readback; never a recursive runtime-status dependency."""
    from vibe import runtime

    if runtime.recorded_ui_is_gone():
        return None
    deadline = time.monotonic() + (2.0 if wait_for_setting else 0.0)
    with requests.Session() as client:
        client.trust_env = False
        while True:
            try:
                response = client.get(
                    f"{origin_service_for_pairing(config)}/api/remote-access/status",
                    timeout=(0.5, 1.0), allow_redirects=False,
                )
                payload = response.json() if response.status_code == 200 else None
                direct = payload.get("direct") if isinstance(payload, dict) else None
                if isinstance(direct, dict):
                    if direct.get("enabled") == bool(config.remote_access.vibe_cloud.direct):
                        return direct
            except (requests.RequestException, ValueError):
                return None
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.05)


def _local_ui_healthy(config: V2Config | None) -> bool:
    try:
        response = tunnel_quality.local_get(f"{origin_service_for_pairing(config)}/health", timeout=1.0)
        return response.ok
    except Exception:
        return False


def _reported_local_version() -> str:
    from vibe import UNKNOWN_VERSION, __version__

    if __version__ == UNKNOWN_VERSION:
        return "dev"
    # Runtime status accepts 80 characters. Mark a clipped version so its
    # prefix cannot be mistaken for an exact release number. Package versions are ASCII.
    return __version__ if len(__version__) <= 80 else __version__[:77] + "..."


def runtime_status_payload(config: V2Config | None = None, event: str = "heartbeat", last_error: str | None = None) -> dict[str, Any]:
    config = config or V2Config.load()
    current = status(config)
    if tunnel_renewal.ENABLED:
        last_error = tunnel_renewal.reporting(config, current, last_error)
    observed_origin_service = _observed_cloudflared_origin_service()
    payload = {
        "event": event,
        "local_version": _reported_local_version(),
        "ui_healthy": _local_ui_healthy(config),
        "tunnel_running": bool(current.get("running")),
        "cloudflared_found": bool(current.get("binary_found")),
        "expected_origin_service": origin_service_for_pairing(config),
        "direct_paths_enabled": bool(config.remote_access.vibe_cloud.direct),
    }
    if payload["direct_paths_enabled"] is False:
        payload["direct_state"] = "off_by_user"
    if observed_origin_service:
        payload["observed_origin_service"] = observed_origin_service
    policy = current.get('network_policy')
    if isinstance(policy, dict) and type(policy.get('schema_version')) is int and policy['schema_version'] == 1:
        report = {'schema_version': 1, 'state': 'unknown'}
        for key in ('state', 'candidate', 'draining'):
            if key in policy:
                value = policy[key]
                report[key] = value if value in ('applied', 'unprotected', 'unsupported') else 'unknown'
        if report['state'] == 'unprotected' and policy.get('reason') in connector_policy.REASONS:
            report['reason'] = policy['reason']
        payload['network_policy'] = report
    quality = current.get("tunnel_quality")
    if isinstance(quality, dict) and quality.get("schema_version") in {1, 2}:
        payload["tunnel_quality"] = quality
    error = last_error or current.get("error")
    if error:
        payload["last_error"] = str(error)
    return payload


_legacy_guest_pass_status_url: str | None = None
_legacy_policy_status_url: str | None = None


def _post_runtime_status(url: str, payload: dict[str, Any]) -> dict[str, Any]:
    global _legacy_guest_pass_status_url, _legacy_policy_status_url
    # Receivers predating the sample may still understand the guest capability.
    # Try the richest known format first. Only a schema refusal permits a retry.
    body = dict(payload)
    if url in (_legacy_policy_status_url, _legacy_guest_pass_status_url):
        body.pop('network_policy', None)
    if url != _legacy_guest_pass_status_url:
        body['guest_pass_generation_bound'] = True
    while True:
        try:
            result = _json_request(url, body, timeout=5.0)
        except BackendRequestError as exc:
            if exc.status != 422 or exc.payload.get('error') != 'invalid_request':
                raise
            if 'network_policy' in body:
                body = {k: v for k, v in body.items() if k != 'network_policy'}
            elif 'guest_pass_generation_bound' in body:
                body = {k: v for k, v in body.items() if k != 'guest_pass_generation_bound'}
            else:
                raise
        else:
            if 'network_policy' in payload and 'network_policy' not in body:
                _legacy_policy_status_url = url
            if 'guest_pass_generation_bound' not in body:
                _legacy_guest_pass_status_url = url
            return result


def report_runtime_status(config: V2Config | None = None, event: str = "heartbeat", last_error: str | None = None) -> dict[str, Any]:
    try:
        config = config or V2Config.load()
        cloud, _ = resolve_remote_access(config)
        if not (cloud.instance_id and cloud.instance_secret and cloud.backend_url):
            return {"ok": False, "error": "remote_status_not_configured"}
        if urllib.parse.urlsplit(cloud.backend_url).scheme.lower() != "https":
            return {"ok": False, "error": "remote_status_backend_url_invalid"}
        from storage import remote_access_authorization_service

        request_instance_id = str(cloud.instance_id)
        # Keep reporting transport health, but never publish a binding change
        # from a heartbeat that couldn't sample the original generation.
        migrating = runtime.database_migration_in_progress()
        request_binding_generation = (
            None if migrating else remote_access_authorization_service.current_instance_binding_generation(
                ensure=False
            )
        )
        payload = {
            "instance_secret": instance_proof(cloud),
            **runtime_status_payload(config, event=event, last_error=last_error),
        }
        try:
            from vibe import direct_lifecycle

            runtime_status_ticket = (
                direct_lifecycle.runtime_status_request(config)
                if payload.get("direct_paths_enabled") is True else None
            )
            lifecycle = direct_lifecycle.active_lifecycle()
            if runtime_status_ticket is not None and lifecycle is not None:
                payload.update(lifecycle.report_fields(runtime_status_ticket))
        except Exception:
            direct_lifecycle = None
            runtime_status_ticket = None
        try:
            result = _post_runtime_status(
                f"{cloud.backend_url.rstrip('/')}/api/v1/instances/{request_instance_id}/runtime-status",
                payload,
            )
        except BackendRequestError as exc:
            # Only the credential verifier's exact status/code pairs are decisions.
            # A refusal of the previous proof must not close the current direct path.
            from vibe.account_session_revoke import credential_scope
            definitive = {401: 'invalid_device_secret', 403: 'instance_credential_mismatch',
                          404: 'instance_not_found', 409: 'instance_inactive'}
            if (runtime_status_ticket is not None and exc.status in definitive
                    and exc.payload.get('error') == definitive[exc.status]
                    and credential_scope(cloud) == credential_scope(V2Config.read_network(recover=False))):
                direct_lifecycle.accept_runtime_status_response(runtime_status_ticket, {'direct_access_allowed': False})
            raise
        _clear_availability_cooldown(source="runtime_status")
        try:
            # Only the backend's own answer decides: its ``ok`` is true, and a
            # missing or false ``direct_access_allowed`` in it is a no. Anything
            # else that came back as 200 (a portal's page, another service) is
            # silence, like no answer at all.
            if direct_lifecycle is not None and isinstance(result, dict) and result.get("ok") is True:
                direct_lifecycle.accept_runtime_status_response(
                    runtime_status_ticket,
                    {**result},
                )
        except Exception:
            logger.debug("Direct runtime-status response handoff failed")
        _replace_active_hostnames(config, result.get("active_hostnames"))
        instance_address.note_generation_hint(result.get("hostname_generation"))
        from core import read_aloud

        read_aloud.heard(request_instance_id, result.get("read_aloud") is True)
        reported_kind = _normalized_instance_kind(result.get("instance_kind"))
        if reported_kind is not None and not migrating and not runtime.database_migration_in_progress():
            # Capture-before-IO: overlapping heartbeats can arrive out of
            # order. A late Personal response must CAS-fail against a newer
            # Organization generation rather than rewrite the live binding.
            _persist_instance_kind(
                request_instance_id,
                reported_kind,
                reconcile=True,
                expected_binding_generation=request_binding_generation,
            )
        return {"ok": True, **result}
    except Exception as exc:
        return {"ok": False, "error": "remote_status_report_failed", "detail": str(exc)}


def _normalized_instance_kind(value: object) -> str | None:
    return value if isinstance(value, str) and value in _INSTANCE_KINDS else None


def _run_pending_deferred_context_migration() -> dict[str, int | str]:
    """Bind or seal released snapshots against the current pairing."""

    from storage.db import get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.resource_access_service import (
        RESOURCE_BINDING_STATE_UNAVAILABLE,
        RESOURCE_BINDING_STATUS_KEY,
        migrate_legacy_deferred_resource_contexts,
    )

    ensure_sqlite_state()
    engine = get_cached_sqlite_engine()
    with engine.begin() as connection:
        result = migrate_legacy_deferred_resource_contexts(connection)
    if result.get(RESOURCE_BINDING_STATUS_KEY) == RESOURCE_BINDING_STATE_UNAVAILABLE:
        raise RuntimeError("legacy_deferred_context_provenance_unavailable")
    return result


def _runtime_pairing_available(config: V2Config) -> bool:
    try:
        return config.remote_access.vibe_cloud.runtime_credentials() is not None
    except Exception:
        return False


def _known_kind_requires_runtime_pairing(config: V2Config) -> bool:
    """Require complete device credentials once the server-owned kind is known.

    Legacy pre-kind pairings still use the existing authorization path while
    they await backfill. They cannot take either Personal or Organization
    kind-specific bypass; an explicit server-owned kind, however, must never
    be projected from a degraded pairing.
    """

    return _normalized_instance_kind(config.remote_access.vibe_cloud.instance_kind) is not None


def binding_is_ready(config: V2Config, identity: Mapping[str, Any] | None = None) -> bool:
    """C3: single gate for every authorization consumer.

    A missing durable row is the fail-open legacy no-kind path. Once a row
    exists, only ``ready`` for the current pairing admits kind-specific bypass.
    """

    try:
        from storage import remote_access_authorization_service

        cloud = config.remote_access.vibe_cloud
        # bootstrap=True: on the upgrade path a known configured kind with no
        # durable row earns a validated binding through one real transition
        # (C2) before any kind-specific bypass is granted.
        return remote_access_authorization_service.binding_is_ready_for_pairing(
            instance_id=str(cloud.instance_id or ""),
            instance_kind=_normalized_instance_kind(cloud.instance_kind),
            ensure=False,
            bootstrap=True,
        )
    except Exception:
        return False


def _transition_instance_binding(
    *,
    instance_id: str,
    instance_kind: str | None,
    previous_instance_id: str | None = None,
    hold_config_lock: bool = True,
) -> dict[str, Any]:
    """One cross-process identity transition (C2). SQLite is initialized first."""

    from storage import remote_access_authorization_service

    return remote_access_authorization_service.reconcile_instance_binding(
        instance_id=instance_id,
        instance_kind=instance_kind,
        previous_instance_id=previous_instance_id,
        reconcile=_run_pending_deferred_context_migration,
        hold_config_lock=hold_config_lock,
    )


def _authorization_binding_epoch() -> int:
    """Compatibility no-op: durable generation is the only fencing token."""

    return 0


def _persist_instance_kind(
    instance_id: str,
    value: object,
    *,
    reconcile: bool = False,
    expected_binding_generation: int | None = None,
    expected_binding_epoch: int | None = None,
) -> bool | int:
    """Persist kind + reconcile under one cross-process critical section (C2).

    Lock order is owned by reconcile_instance_binding: SQLite init, then
    config_file_lock. This function never takes CONFIG_LOCK. The unused
    ``expected_binding_epoch`` argument exists only so older in-process tests
    that still pass it keep exercising the durable generation CAS.
    """

    del expected_binding_epoch
    instance_kind = _normalized_instance_kind(value)
    if instance_kind is None:
        return False
    from storage import remote_access_authorization_service
    from storage.importer import ensure_sqlite_state

    # C2 lock order: initialize SQLite before taking the config lock, then
    # keep compare + config-write + transition in one critical section.
    ensure_sqlite_state()
    with config_file_lock():
        live_config = V2Config.load()
        live_cloud = live_config.remote_access.vibe_cloud
        if str(live_cloud.instance_id or "") != instance_id:
            return False
        previous_kind = _normalized_instance_kind(live_cloud.instance_kind)
        current_generation = (
            remote_access_authorization_service.current_instance_binding_generation(
                ensure=False
            )
        )
        if (
            expected_binding_generation is not None
            and current_generation > int(expected_binding_generation)
        ):
            return False
        already_ready = remote_access_authorization_service.binding_is_ready_for_pairing(
            instance_id=instance_id,
            instance_kind=instance_kind,
            ensure=False,
        )
        if previous_kind == instance_kind and already_ready:
            return current_generation
        if previous_kind != instance_kind:
            live_generation = (
                remote_access_authorization_service.current_instance_binding_generation(
                    ensure=False
                )
            )
            if (
                expected_binding_generation is not None
                and live_generation > int(expected_binding_generation)
            ):
                return False
            api.save_config(
                {"remote_access": {"vibe_cloud": {"instance_kind": instance_kind}}},
                validate_remote_access_network=False,
            )
        # Whether the kind was already persisted by a prior attempt or just
        # saved above, reconcile it now. The transition is what moves the
        # durable binding to ready.
        try:
            transition = _transition_instance_binding(
                instance_id=instance_id,
                instance_kind=instance_kind,
                hold_config_lock=False,
            )
        except Exception:
            logger.warning("Remote instance binding reconciliation failed", exc_info=True)
            return False
        if expected_binding_generation is not None:
            live_generation = (
                remote_access_authorization_service.current_instance_binding_generation(
                    ensure=False
                )
            )
            try:
                persisted_generation = int(transition.get("generation"))
            except (TypeError, ValueError):
                persisted_generation = live_generation
            # Our own transition advancing the generation is success; only a
            # FOREIGN writer moving past our transition is a lost race.
            if live_generation > persisted_generation:
                return False
            if persisted_generation < int(expected_binding_generation):
                return False
        if not (transition.get("ok") and (transition.get("ready") or instance_kind is None)):
            return False
        try:
            return int(transition.get("generation"))
        except (TypeError, ValueError):
            return remote_access_authorization_service.current_instance_binding_generation(
                ensure=False
            )


def mint_cloud_token(
    config: V2Config | None = None,
    *,
    sub: str,
    email: str,
    scope: str = "asr",
    timeout: float = 8.0,
) -> dict[str, Any] | None:
    """Exchange this instance's device secret for a short-lived user token the
    workbench frontend uses to call avibe.bot's ``/api/cloud/*`` surface directly.

    Returns the backend payload (``access_token`` / ``expires_in``), or ``None``
    when the cloud isn't configured or the mint fails — the caller then falls
    back to the local relay.
    """
    return _mint_instance_cloud_token(
        config or V2Config.load(),
        "user-token",
        {"sub": sub, "email": email, "scope": scope},
        timeout=timeout,
    )


def mint_device_cloud_token(
    config: V2Config | None = None,
    *,
    scope: str = "asr",
    timeout: float = 8.0,
) -> dict[str, Any] | None:
    """Exchange this instance's device secret for a short-lived cloud token
    whose principal is the device itself rather than an avibe.bot user.

    The Workbench opened on this machine's loopback origin (a local browser or
    the desktop shell) carries no avibe.bot session, so it cannot be vouched for
    through ``user-token``. avibe.bot grants this token nothing the device
    secret does not already grant, under the device-secret ASR runtime gate.
    Returns ``None`` when the cloud isn't configured or the mint fails,
    including against a backend that predates the endpoint.
    """
    return _mint_instance_cloud_token(
        config or V2Config.load(),
        "device-token",
        {"scope": scope},
        timeout=timeout,
    )


def _mint_instance_cloud_token(
    config: V2Config,
    endpoint: str,
    payload: dict[str, Any],
    *,
    timeout: float,
) -> dict[str, Any] | None:
    cloud, _ = resolve_remote_access(config)
    if not (cloud.enabled and cloud.instance_id and cloud.instance_secret and cloud.backend_url):
        return None
    try:
        return _json_request(
            f"{cloud.backend_url.rstrip('/')}/api/v1/instances/{cloud.instance_id}/{endpoint}",
            payload,
            timeout=timeout,
            headers={"X-Vibe-Device-Secret": instance_proof(cloud)},
        )
    except (BackendRequestError, RuntimeError):
        return None


def cloud_token_for_request(
    config: V2Config | None,
    cookie_value: str | None,
    scope: str = "asr",
) -> dict[str, Any] | None:
    """Mint a short-lived, subject-bound Cloud ASR token for a remote Member.

    Returns ``{base_url, token, expires_at, scope, capabilities}`` for the
    frontend, or ``None`` when the request is not an eligible remote ASR request
    or the mint fails.

    This deliberately does not reuse ``can_chat``: that capability authorizes a
    local Agent turn and must remain false for every remote caller. New Cloud
    scopes require their own explicit entitlement instead of inheriting ASR.
    """
    if scope != "asr":
        return None
    config = config or V2Config.load()
    identity = parse_session_identity(config, cookie_value)
    if identity is None:
        return None
    resolution = resolve_current_authorization(config, identity)
    if not resolution.current:
        return None
    return cloud_token_for_authorization(config, resolution.payload, scope=scope)


def cloud_token_for_authorization(
    config: V2Config,
    payload: Mapping[str, Any],
    *,
    scope: str = "asr",
) -> dict[str, Any] | None:
    if scope != "asr":
        return None
    from vibe.authorization import context_from_session_payload

    if not context_from_session_payload(payload).can_use_cloud_asr:
        return None
    email = str(payload.get("email", "")).strip()
    sub = str(payload.get("sub", "")).strip()
    if not email or not sub:
        return None
    return _browser_cloud_token(config, mint_cloud_token(config, sub=sub, email=email, scope=scope), scope)


def cloud_token_for_local_device(config: V2Config, *, scope: str = "asr") -> dict[str, Any] | None:
    """Mint a device-principal Cloud ASR token for this machine's own Workbench.

    Returns the same ``{base_url, token, expires_at, scope, capabilities}``
    shape as ``cloud_token_for_authorization``. The caller owns the decision
    that the request is a direct loopback browser on this machine; this helper
    never sees the request.
    """
    if scope != "asr":
        return None
    return _browser_cloud_token(config, mint_device_cloud_token(config, scope=scope), scope)


def _browser_cloud_token(
    config: V2Config,
    minted: Mapping[str, Any] | None,
    scope: str,
) -> dict[str, Any] | None:
    if not minted or not minted.get("access_token"):
        return None
    cloud = config.remote_access.vibe_cloud
    return {
        "base_url": cloud.backend_url.rstrip("/"),
        "token": str(minted["access_token"]),
        "expires_at": int(time.time()) + int(minted.get("expires_in", 0) or 0),
        "scope": scope,
        "capabilities": _cloud_token_capabilities(minted.get("capabilities")),
    }


# Bound on the backend-declared optional features relayed to the browser.
_MAX_CLOUD_TOKEN_CAPABILITIES = 32


def _cloud_token_capabilities(value: Any) -> list[str]:
    """Relay the optional cloud features avibe.bot declared for this token.

    The browser gates optional protocol fields on them (for example
    ``realtime_reply_context`` for the realtime voice ``start`` frame), so only
    a bounded list of strings passes; a backend that predates the field yields
    no capabilities.
    """
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)][:_MAX_CLOUD_TOKEN_CAPABILITIES]


def _resource_acl_sync_configured(config: V2Config | None) -> bool:
    if config is None:
        return False
    cloud = config.remote_access.vibe_cloud
    return bool(cloud.enabled and cloud.instance_id and cloud.has_credential('instance_secret') and cloud.backend_url)


def _resource_acl_device_url(config: V2Config, suffix: str) -> str:
    cloud = config.remote_access.vibe_cloud
    instance_id = urllib.parse.quote(str(cloud.instance_id), safe="")
    return f"{cloud.backend_url.rstrip('/')}/api/v1/instances/{instance_id}/{suffix.lstrip('/')}"


def _device_json_request(
    config: V2Config,
    method: str,
    suffix: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = 8.0,
    notice_language: str | None = None,
) -> dict[str, Any]:
    """Make a paired-instance device request without exposing its secret.

    This is intentionally separate from pairing's pinned-host request path. The
    backend URL here was accepted and normalized during pairing, and the device
    secret only travels in the required request header.
    """

    from vibe import browser_account_transport

    if browser_account_transport.handles(suffix):
        try:
            response = browser_account_transport.request(
                config,
                method,
                suffix,
                payload,
                timeout=timeout,
            )
        except (OSError, ValueError, TimeoutError, http.client.HTTPException) as exc:
            raise RuntimeError("resource_acl_device_unavailable") from exc
        if 300 <= response.status < 400:
            raise BackendRequestError(
                response.status,
                {"error": "backend_http_redirect_blocked"},
            )
        if response.status >= 400:
            error_payload = (
                response.payload
                if isinstance(response.payload, dict)
                else {}
            )
            error_payload.setdefault("error", "resource_acl_device_rejected")
            raise BackendRequestError(response.status, error_payload)
        if not isinstance(response.payload, dict):
            raise RuntimeError("resource_acl_device_invalid_response")
        return response.payload

    cloud = config.remote_access.vibe_cloud
    headers = {
        "Accept": "application/json",
        "User-Agent": "avibe/dev",
        "X-Vibe-Device-Secret": instance_proof(require_remote_access(config)),
        **notice_headers(notice_language),
    }
    try:
        response = requests.request(
            method,
            _resource_acl_device_url(config, suffix),
            json=payload,
            headers=headers,
            timeout=timeout,
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise RuntimeError("resource_acl_device_unavailable") from exc
    if 300 <= response.status_code < 400:
        raise BackendRequestError(response.status_code, {"error": "backend_http_redirect_blocked"})
    if response.status_code >= 400:
        try:
            error_payload = response.json()
        except ValueError:
            error_payload = {}
        if not isinstance(error_payload, dict):
            error_payload = {}
        error_payload.setdefault("error", "resource_acl_device_rejected")
        raise BackendRequestError(response.status_code, error_payload)
    try:
        parsed = response.json()
    except ValueError as exc:
        raise RuntimeError("resource_acl_device_invalid_response") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError("resource_acl_device_invalid_response")
    return parsed


def sync_authorization_revision_once(
    config: V2Config | None = None, *, monitor=None,
) -> dict[str, Any]:
    """Refresh the current paired-instance authorization watermark."""

    if not _AUTHORIZATION_REVISION_SYNC_LOCK.acquire(blocking=False):
        return {"ok": False, "error": "authorization_revision_sync_in_progress"}
    observation = "unknown"
    observe = False
    fallback = False
    try:
        config = config or V2Config.load()
        if monitor is not None and not monitor.due(config, time.monotonic()):
            return {"ok": False, "error": "authorization_revision_deferred"}
        if not _authorization_revision_sync_configured(config):
            return {"ok": False, "error": "authorization_revision_sync_not_configured"}
        if monitor is None:
            result = _device_json_request(config, "GET", "authorization-revision")
        else:
            from vibe import binding_health
            observe = True
            before = binding_health.before_question()
            try:
                result = binding_health.read_revision(config)
                # Break a withdrawal run even if storing the watermark fails.
                # Only the completed update below clears a persisted rejection.
                observation = "accepted_pending_write"
            except _DeviceWithdrawn:
                observation = 'withdrawn'
                binding_health.observe_answer(config, before, ending=True)
                raise
            except BackendRequestError:
                # The validated reader raises this only for the exact device rejection.
                raise
            except (OSError, ValueError, RuntimeError, http.client.HTTPException):
                # Split DNS and proxy virtual addresses may make pairing validation
                # unavailable on a working installation. Keep its established,
                # authenticated watermark transport; it never supplies a verdict.
                fallback = True
                result = _device_json_request(config, 'GET', 'authorization-revision')
            else:
                if result.get('binding_ending') is True:
                    binding_health.observe_answer(config, before, ending=True)
        instance_address.note_generation_hint(result.get("hostname_generation"))
        revision = _replace_authorization_revision(
            config,
            result.get("authorization_revision"),
        )
        if observe and not fallback and 'binding_ending' not in result:
            # Publish the fresh watermark before re-admitting notifications.
            binding_health.observe_answer(config, before, ending=False)
        # The pairing-scoped watermark must still advance for revocation. Only
        # extend SQLite outage grace on a fresh post-migration observation.
        if not runtime.database_migration_in_progress():
            try:
                from storage import remote_access_authorization_service

                remote_access_authorization_service.mark_matching_revision_checked(
                    instance_id=str(config.remote_access.vibe_cloud.instance_id),
                    authorization_revision=revision,
                    checked_at=int(time.time()),
                )
            except Exception:
                logger.warning("Authorization revision context update failed", exc_info=True)
        if not fallback:
            observation = "accepted"
        return {"ok": True, "authorization_revision": revision}
    except BackendRequestError as exc:
        error = exc.payload.get("error")
        if not fallback and exc.status == 401 and exc.payload == {"error": "invalid_device_secret"}:
            observation = "withdrawn" if isinstance(exc, _DeviceWithdrawn) else "rejected"
        return {
            "ok": False,
            "error": error if isinstance(error, str) and error else "authorization_revision_sync_failed",
        }
    except Exception as exc:
        if monitor is not None and config is None:
            monitor.reset()
        error = str(exc)
        if error not in {
            "authorization_revision_regressed",
            "invalid_authorization_revision",
        }:
            error = "authorization_revision_sync_failed"
        return {"ok": False, "error": error}
    finally:
        try:
            if observe and monitor.observe(config, observation, time.monotonic()):
                _stop_withdrawn_connector(monitor.epoch, monitor.generation)
        except Exception:
            logger.warning("Binding health observation could not be recorded")
        finally:
            _AUTHORIZATION_REVISION_SYNC_LOCK.release()


# Three normal 20-second redeem timeouts (four 15-second polling ticks).
_DESKTOP_REPLAY_GRACE_SECONDS = 60


def _desktop_replay_delay() -> int:
    """Scheduling hint only: explicit Desktop retries do not wait for this."""
    from vibe.binding_admission import OperationBusy, admitted

    try:
        # The current dispatch (including a renewed grant) atomically replaces
        # this file. The operation's prepared_at may predate it by hours.
        age = time.time() - _pending_pairing_path().stat().st_mtime
        if 0 <= age < _DESKTOP_REPLAY_GRACE_SECONDS:
            return max(1, int(_DESKTOP_REPLAY_GRACE_SECONDS - age))
        # A slow live request can outlast the grace period. Only select work
        # when no foreground lease is held. Release before network I/O so a
        # returning Desktop can still prepare/retry; replay rechecks the exact
        # record under its own shared admission. Clock rollback also uses this
        # liveness check instead of indefinitely postponing abandoned work.
        with admitted('pairing'):
            return 0
    except (OperationBusy, OSError):
        return 15


def _note_reset_wait(reason: str | None) -> None:
    """Say once where an unbinding or reset stands still. Only the phase and a fixed code, never an exception's text."""
    global _RESET_WAIT_NOTED
    from vibe import binding_reset
    noted = None
    if reason is not None:
        try:
            noted = (binding_reset._read()['phase'], reason)
        except Exception:
            noted = ('unreadable', reason)
    if noted is not None and noted != _RESET_WAIT_NOTED:
        logger.log(logging.INFO if reason == 'waiting' else logging.WARNING,
                   "Clearing this computer's binding has not finished: step=%s reason=%s", *noted)
    _RESET_WAIT_NOTED = noted


def _drive_pending_pairing() -> tuple[bool, int]:
    """One scheduled recovery step; a journal always preempts probing the old key.

    Never recreate a claim, fill missing evidence, or supply new redemption
    inputs here. The two replay entry points acquire admission and recheck the
    observed operation against protected storage before they do any work.
    """
    from vibe.binding_admission import reset_in_progress
    if reset_in_progress():
        from vibe import binding_reset
        from vibe.personal_claim_client import ClaimError
        try:
            outcome = binding_reset.resume()
        except Exception as exc:
            # Leave unreadable, stale or interrupted intents fenced. Do not log
            # journal contents or interpret a recovery error as a credential verdict.
            _note_reset_wait(exc.code if isinstance(exc, ClaimError) else type(exc).__name__)
            return True, 60
        _note_reset_wait('waiting' if outcome == {'state': 'unbinding'} else None)
        return True, 1
    record, error = _read_pending_pairing_record()
    if error:
        return True, 60
    if record is None or _issuer_replay_refused(record):
        return False, 0  # A terminal outcome remains readable, but owns no worker.
    if record['phase'] == 'prepared' and record.get('redeem_request') and (
        record.get('personal_claim') or record.get('desktop_enrollment')
    ) and not record.get('desktop_failure'):
        if record.get('desktop_enrollment') and (delay := _desktop_replay_delay()):
            return True, delay
        result = _retry_installation_pairing(record)
    elif record['phase'] in ('redeemed', 'applied'):
        result = _persist_pairing(None, device_name=record['device_name'], operation_id=record['operation_id'])
    else:
        return True, 60  # Legacy ambiguous / terminal / not yet authorized. No automatic dispatch.
    if result.get('ok'):
        return True, 1  # Reload the new generation on the next tick, including its Off choice.
    retry = result.get('retry_after_seconds')
    return True, min(60, max(1, retry)) if type(retry) is int else 0


def start_authorization_revision_polling(
    config: V2Config | None = None,
    *,
    interval_seconds: int = AUTHORIZATION_REVISION_SYNC_INTERVAL_SECONDS,
) -> None:
    """Start the paired-device authorization watermark poller once."""

    # The UI owns this worker even if a different process binds the data root later.
    # sync_authorization_revision_once reloads config and makes no request while unpaired.
    global _AUTHORIZATION_REVISION_POLL_STARTED

    def loop() -> None:
        from vibe.binding_health import RevisionMonitor
        from vibe.binding_admission import reset_in_progress
        monitor = RevisionMonitor(interval_seconds=interval_seconds)
        retry_delay = 1
        retry_at = 0.
        waiting_since: float | None = None
        while True:
            # Pairing replay/reset can publish a new binding in SQLite. Keep
            # the watermark transport, but defer replay and credential verdicts.
            if runtime.database_migration_in_progress():
                monitor.reset()
                if not reset_in_progress():
                    sync_authorization_revision_once(monitor=None)
                time.sleep(max(1, interval_seconds))
                continue
            pending = True
            if time.monotonic() >= retry_at:
                try:
                    pending, delay = _drive_pending_pairing()
                except Exception:
                    pending, delay = True, 0
                now = time.monotonic()
                if pending:
                    # An unbinding waits until avibe.bot sees the connector gone, on Windows more than a
                    # minute. Ask steadily for that long, so its end is not slept through.
                    if _RESET_WAIT_NOTED is None or _RESET_WAIT_NOTED[1] != 'waiting':
                        waiting_since = None
                    elif waiting_since is None:
                        waiting_since = now
                    steady = waiting_since is not None and now - waiting_since < 180
                    retry_at = now + max(min(retry_delay, 5) if steady else retry_delay, delay)
                    retry_delay = min(5 if steady else 60, retry_delay * 2)
                else:
                    waiting_since = None
                    retry_delay = 1
                    retry_at = 0.
            if pending:
                monitor.reset()
                if not reset_in_progress():
                    # Recovery owns the verdict, not the still-current session's
                    # watermark. Reload config after the replay, even when it failed.
                    sync_authorization_revision_once(monitor=None)
                time.sleep(max(1, min(interval_seconds, retry_at - time.monotonic())))
                continue
            result = sync_authorization_revision_once(monitor=monitor)
            if not result.get("ok") and result.get("error") not in {
                "authorization_revision_deferred",
                "authorization_revision_sync_not_configured",
                "authorization_revision_sync_in_progress",
            }:
                logger.debug(
                    "Authorization revision sync did not complete: %s",
                    result.get("error"),
                )
            time.sleep(max(1, interval_seconds))

    with _AUTHORIZATION_REVISION_POLL_LOCK:
        if _AUTHORIZATION_REVISION_POLL_STARTED:
            return
        try:
            thread = threading.Thread(
                target=loop,
                name="vibe-authorization-revision-sync",
                daemon=True,
            )
            thread.start()
        except Exception:
            return
        _AUTHORIZATION_REVISION_POLL_STARTED = True


def _safe_resource_acl_identifier(value: Any, *, code: str = "invalid_resource_metadata", limit: int = 200) -> str:
    if not isinstance(value, str):
        raise ValueError(code)
    cleaned = value.strip()
    if (
        not cleaned
        or len(cleaned) > limit
        or any(ord(char) < 32 or ord(char) == 127 for char in cleaned)
        or "/" in cleaned
        or "\\" in cleaned
    ):
        raise ValueError(code)
    return cleaned


def _safe_resource_acl_display_name(value: Any, *, code: str = "invalid_resource_metadata", limit: int = 240) -> str:
    if not isinstance(value, str):
        raise ValueError(code)
    cleaned = value.strip()
    if not cleaned or len(cleaned) > limit or any(ord(char) < 32 or ord(char) == 127 for char in cleaned):
        raise ValueError(code)
    return cleaned


def _safe_resource_acl_revision(value: Any) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError("invalid_resource_metadata")
    return value


def _normalize_resource_index_descriptor(resource: Mapping[str, Any]) -> dict[str, Any]:
    resource_kind = resource.get("resource_kind")
    if resource_kind not in _RESOURCE_ACL_RESOURCE_KINDS:
        raise ValueError("invalid_resource_metadata")
    access_level = resource.get("access_level", "private")
    if access_level not in _RESOURCE_ACL_ACCESS_LEVELS:
        raise ValueError("invalid_resource_metadata")
    raw_groups = resource.get("group_ids", [])
    if not isinstance(raw_groups, (list, tuple, set, frozenset)):
        raise ValueError("invalid_resource_metadata")
    group_ids = [_safe_resource_acl_identifier(group_id) for group_id in raw_groups]
    if len(set(group_ids)) != len(group_ids) or len(group_ids) > 256:
        raise ValueError("invalid_resource_metadata")
    if access_level == "scope" and not group_ids:
        raise ValueError("invalid_resource_metadata")
    if access_level != "scope" and group_ids:
        raise ValueError("invalid_resource_metadata")
    descriptor = {
        "resource_id": _safe_resource_acl_identifier(resource.get("resource_id")),
        "resource_kind": resource_kind,
        "display_name": _safe_resource_acl_display_name(resource.get("display_name")),
        "metadata_revision": _safe_resource_acl_revision(resource.get("metadata_revision")),
        "applied_acl_revision": _safe_resource_acl_revision(resource.get("applied_acl_revision")),
        # T5a's baseline endpoint requires access metadata on the first
        # publication. These are ACL identifiers only, never resource content.
        "access_level": access_level,
        "group_ids": group_ids,
    }
    owner_user_id = resource.get("owner_user_id")
    if owner_user_id is not None:
        descriptor["owner_user_id"] = _safe_resource_acl_identifier(owner_user_id)
    sync_status = resource.get("sync_status")
    if sync_status is not None:
        if sync_status not in _RESOURCE_ACL_SYNC_STATUSES:
            raise ValueError("invalid_resource_metadata")
        descriptor["sync_status"] = sync_status
    return descriptor


def publish_resource_index(
    config: V2Config,
    *,
    organization_id: str,
    resources: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Publish the device-safe resource index and applied ACL revisions."""

    if not _resource_acl_sync_configured(config):
        raise RuntimeError("resource_acl_sync_not_configured")
    organization = _safe_resource_acl_identifier(organization_id, code="invalid_organization_id")
    descriptors = [_normalize_resource_index_descriptor(resource) for resource in resources]
    return _device_json_request(
        config,
        "PUT",
        "resource-index",
        {"organization_id": organization, "resources": descriptors},
    )


def pull_resource_acl_intents(config: V2Config) -> dict[str, Any]:
    """Fetch the current desired organization ACL intents for this device."""

    if not _resource_acl_sync_configured(config):
        raise RuntimeError("resource_acl_sync_not_configured")
    return _device_json_request(config, "GET", "resource-acl-intents")


def acknowledge_resource_acl_intent(
    config: V2Config,
    *,
    resource_kind: str,
    resource_id: str,
    revision: int,
    outcome: str,
    error_code: str | None = None,
) -> dict[str, Any]:
    """Acknowledge exactly one applied or rejected control-plane revision."""

    if resource_kind not in _RESOURCE_ACL_RESOURCE_KINDS:
        raise ValueError("invalid_resource_metadata")
    if outcome not in {"applied", "rejected"}:
        raise ValueError("invalid_resource_metadata")
    payload: dict[str, Any] = {
        "resource_kind": resource_kind,
        "resource_id": _safe_resource_acl_identifier(resource_id),
        "revision": _safe_resource_acl_revision(revision),
        "outcome": outcome,
    }
    if outcome == "rejected":
        if not isinstance(error_code, str) or not _RESOURCE_ACL_SYNC_ERROR_CODE_RE.fullmatch(error_code):
            raise ValueError("invalid_resource_metadata")
        payload["error_code"] = error_code
    elif error_code is not None:
        raise ValueError("invalid_resource_metadata")
    return _device_json_request(config, "POST", "resource-acl-acks", payload)


def _resource_acl_sync_error_code(exc: BaseException) -> str:
    if isinstance(exc, BackendRequestError):
        candidate = exc.payload.get("error")
        if isinstance(candidate, str) and _RESOURCE_ACL_SYNC_ERROR_CODE_RE.fullmatch(candidate):
            return candidate
    candidate = getattr(exc, "code", None)
    if isinstance(candidate, str) and _RESOURCE_ACL_SYNC_ERROR_CODE_RE.fullmatch(candidate):
        return candidate
    return "resource_acl_sync_failed"


def _resource_metadata_revision(value: Any) -> int:
    if not isinstance(value, str) or not value.strip():
        return 0
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return max(0, min(int(parsed.timestamp() * 1_000_000), _RESOURCE_ACL_MAX_REVISION))
    except (OverflowError, ValueError):
        return 0


def _local_resource_metadata(connection, resource_kind: str, resource_id: str) -> Mapping[str, Any] | None:
    if resource_kind == "agent":
        from core.vibe_agents import get_agent_resource_metadata

        return get_agent_resource_metadata(connection, resource_id)
    if resource_kind == "vault_secret":
        from storage.vault_service import get_secret_resource_metadata

        return get_secret_resource_metadata(connection, resource_id)
    if resource_kind == "skill":
        from core.services.skills import get_skill_resource_metadata

        return get_skill_resource_metadata(resource_id)
    return None


def _safe_resource_display_name(value: Any, fallback: str) -> str:
    try:
        return _safe_resource_acl_display_name(value)
    except ValueError:
        return _safe_resource_acl_identifier(fallback, limit=240)


def _local_policy_resource_descriptors(organization_id: str) -> list[dict[str, Any]]:
    from storage import resource_access_service
    from storage.db import get_cached_sqlite_engine

    descriptors: list[dict[str, Any]] = []
    engine = get_cached_sqlite_engine()
    with engine.connect() as connection:
        policies = resource_access_service.list_resource_policies(
            organization_id=organization_id,
            connection=connection,
        )
        for policy in policies:
            metadata = _local_resource_metadata(
                connection,
                str(policy["resource_kind"]),
                str(policy["resource_id"]),
            )
            # Omitting a missing source row lets snapshot reconciliation publish
            # the existing control-plane deletion state without exposing stale data.
            if metadata is None:
                continue
            descriptors.append(
                {
                    "resource_id": policy["resource_id"],
                    "resource_kind": policy["resource_kind"],
                    "display_name": _safe_resource_display_name(
                        metadata.get("display_name"),
                        str(policy["resource_id"]),
                    ),
                    "owner_user_id": policy.get("owner_user_id"),
                    "metadata_revision": max(
                        int(policy.get("policy_revision") or 0),
                        _resource_metadata_revision(metadata.get("updated_at")),
                    ),
                    "applied_acl_revision": int(
                        policy.get("last_applied_control_plane_revision") or 0
                    ),
                    "access_level": policy["access_level"],
                    "group_ids": policy.get("group_ids") or [],
                    "sync_status": "in_sync",
                }
            )
    return descriptors


def _validated_intent_fields(intent: Any) -> tuple[str, str, int, str, list[str]]:
    if not isinstance(intent, Mapping):
        raise ValueError("invalid_resource_acl_intent")
    resource_kind = intent.get("resource_kind")
    if resource_kind not in _RESOURCE_ACL_RESOURCE_KINDS:
        raise ValueError("invalid_resource_acl_intent")
    resource_id = _safe_resource_acl_identifier(intent.get("resource_id"), code="invalid_resource_acl_intent")
    revision = _safe_resource_acl_revision(intent.get("revision"))
    access_level = intent.get("access_level")
    if access_level not in _RESOURCE_ACL_ACCESS_LEVELS:
        raise ValueError("invalid_resource_acl_intent")
    raw_groups = intent.get("group_ids")
    if not isinstance(raw_groups, list):
        raise ValueError("invalid_resource_acl_intent")
    group_ids = [_safe_resource_acl_identifier(group_id, code="invalid_resource_acl_intent") for group_id in raw_groups]
    if len(set(group_ids)) != len(group_ids) or len(group_ids) > 256:
        raise ValueError("invalid_resource_acl_intent")
    if access_level == "scope" and not group_ids:
        raise ValueError("invalid_resource_acl_intent")
    if access_level != "scope" and group_ids:
        raise ValueError("invalid_resource_acl_intent")
    return str(resource_kind), resource_id, revision, str(access_level), group_ids


def _pending_vault_release_key(organization_id: str, resource_id: str, revision: int) -> str:
    digest = hashlib.sha256(f"{organization_id}\0{resource_id}\0{revision}".encode()).hexdigest()
    return f"{_RESOURCE_ACL_PENDING_VAULT_RELEASE_PREFIX}{digest}"


def _load_pending_vault_release_scopes(connection, key: str) -> list[dict[str, str]]:
    from sqlalchemy import select
    from storage.models import state_meta

    raw_value = connection.execute(select(state_meta.c.value_json).where(state_meta.c.key == key)).scalar_one_or_none()
    try:
        value = json.loads(raw_value) if raw_value else []
    except (TypeError, ValueError):
        return []
    if not isinstance(value, list):
        return []
    grant_ids = [str(item.get("grant_id") or "") for item in value if isinstance(item, Mapping)]
    return [{"grant_id": grant_id} for grant_id in dict.fromkeys(grant_ids) if grant_id]


def _store_pending_vault_release_scopes(connection, key: str, scopes: list[dict[str, str]]) -> None:
    from storage.models import state_meta

    connection.execute(state_meta.delete().where(state_meta.c.key == key))
    connection.execute(
        state_meta.insert().values(
            key=key,
            value_json=json.dumps(scopes, separators=(",", ":")),
            updated_at=datetime.now().astimezone().isoformat(),
        )
    )


def _clear_pending_vault_release_scopes(connection, key: str) -> None:
    from storage.models import state_meta

    connection.execute(state_meta.delete().where(state_meta.c.key == key))


def _sync_one_organization(
    config: V2Config,
    *,
    organization_id: str,
    resources: Sequence[Mapping[str, Any]] | None,
) -> dict[str, Any]:
    from storage import resource_access_service
    from storage.db import get_cached_sqlite_engine

    organization = _safe_resource_acl_identifier(organization_id, code="invalid_organization_id")
    descriptors = list(resources) if resources is not None else _local_policy_resource_descriptors(organization)
    try:
        publication = publish_resource_index(config, organization_id=organization, resources=descriptors)
        if publication.get("organization_id") != organization:
            return {"organization_id": organization, "ok": False, "error": "resource_organization_mismatch"}
        pulled = pull_resource_acl_intents(config)
    except Exception as exc:
        return {"organization_id": organization, "ok": False, "error": _resource_acl_sync_error_code(exc)}
    if pulled.get("organization_id") != organization:
        return {"organization_id": organization, "ok": False, "error": "resource_organization_mismatch"}
    intents = pulled.get("intents")
    if not isinstance(intents, list):
        return {"organization_id": organization, "ok": False, "error": "resource_acl_device_invalid_response"}

    if runtime.database_migration_in_progress():
        return {'organization_id': organization, 'ok': False, 'error': 'database_migrating'}
    applied = 0
    rejected = 0
    acknowledged = 0
    skipped = 0
    ack_errors = 0
    changed_resource_kinds: set[str] = set()
    # Every applied ACL revision is ACKed to the control plane right after commit,
    # so keep all organization ACL sync writes (Vault, Agent, Skill) on FULL.
    engine = get_cached_sqlite_engine(synchronous_full=True)
    for raw_intent in intents:
        try:
            resource_kind, resource_id, revision, access_level, group_ids = _validated_intent_fields(raw_intent)
        except Exception:
            # A malformed device response is not safe to acknowledge because it
            # does not identify an exact valid revision.
            rejected += 1
            ack_errors += 1
            continue
        release_scopes: list[dict[str, str]] = []
        release_key = (
            _pending_vault_release_key(organization, resource_id, revision)
            if resource_kind == "vault_secret"
            else None
        )
        try:
            with engine.begin() as connection:
                previous_policy = resource_access_service.get_resource_policy(
                    resource_kind,
                    resource_id,
                    connection=connection,
                )
                outcome = resource_access_service.apply_control_plane_intent(
                    connection,
                    organization_id=organization,
                    resource_kind=resource_kind,
                    resource_id=resource_id,
                    revision=revision,
                    access_level=access_level,
                    group_ids=group_ids,
                )
                policy_narrowed = bool(
                    outcome["status"] == "applied"
                    and resource_access_service.resource_policy_narrowed(
                        previous_policy,
                        outcome["policy"],
                    )
                )
                if resource_kind == "vault_secret" and outcome["status"] == "applied":
                    from storage import vault_service

                    if policy_narrowed:
                        revoked_rows = vault_service.revoke_active_grants_for_secret_resource(
                            connection,
                            resource_id,
                        )
                        release_scopes = vault_service.agent_release_scopes_after_rows(connection, revoked_rows)
                        if release_scopes and release_key is not None:
                            _store_pending_vault_release_scopes(connection, release_key, release_scopes)
                if release_key is not None:
                    release_scopes = _load_pending_vault_release_scopes(connection, release_key)
            if outcome["status"] == "applied":
                changed_resource_kinds.add(resource_kind)
                applied += 1
            if release_scopes:
                try:
                    api.release_vault_agent_scopes(
                        release_scopes,
                        reason="resource-access-policy-narrowed",
                    )
                except Exception:
                    logger.warning("failed to release narrowed Vault grant scopes", exc_info=True)
                    ack_errors += 1
                    continue
                try:
                    with engine.begin() as connection:
                        assert release_key is not None
                        _clear_pending_vault_release_scopes(connection, release_key)
                except Exception:
                    logger.warning("failed to clear pending narrowed Vault grant release", exc_info=True)
                    ack_errors += 1
                    continue
            if outcome["status"] == "stale":
                skipped += 1
                continue
            try:
                acknowledge_resource_acl_intent(
                    config,
                    resource_kind=resource_kind,
                    resource_id=resource_id,
                    revision=revision,
                    outcome="applied",
                )
                acknowledged += 1
            except Exception:
                # Keep the committed local policy. The next poll receives the
                # same pending intent and retries this exact acknowledgement.
                ack_errors += 1
        except resource_access_service.ResourceAccessError as exc:
            rejected += 1
            try:
                acknowledge_resource_acl_intent(
                    config,
                    resource_kind=resource_kind,
                    resource_id=resource_id,
                    revision=revision,
                    outcome="rejected",
                    error_code=_resource_acl_sync_error_code(exc),
                )
                acknowledged += 1
            except Exception:
                ack_errors += 1
        except Exception:
            # Unexpected storage or I/O failures are retryable. Do not let the
            # control plane retire the intent while the previous ACL may still
            # be active locally.
            logger.warning("failed to apply resource ACL intent", exc_info=True)
            ack_errors += 1
    if ack_errors == 0 and not descriptors:
        try:
            with engine.begin() as connection:
                resource_access_service.forget_resource_organization(connection, organization)
        except Exception:
            logger.warning("failed to clear published empty resource organization", exc_info=True)
            ack_errors += 1
    if changed_resource_kinds:
        from vibe.sse_broker import broker

        broker.publish(
            "authorization.changed",
            {
                "project_ids": [],
                "resource_kinds": sorted(changed_resource_kinds),
            },
        )
    return {
        "organization_id": organization,
        "ok": ack_errors == 0,
        "applied": applied,
        "rejected": rejected,
        "acknowledged": acknowledged,
        "skipped": skipped,
        "ack_errors": ack_errors,
        "poll_after_seconds": int(pulled.get("poll_after_seconds") or RESOURCE_ACL_SYNC_INTERVAL_SECONDS),
    }


def sync_resource_acl_once(
    config: V2Config | None = None,
    *,
    organization_id: str | None = None,
    resources: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Publish applied state, pull intents, atomically apply, and ACK them.

    Network failures leave the SQLite policy untouched. A caller can provide
    richer safe descriptors for one organization; otherwise the persisted local
    policy rows supply a conservative index baseline.
    """

    if runtime.database_migration_in_progress():
        return {"ok": False, "error": "database_migrating"}
    if not _RESOURCE_ACL_SYNC_LOCK.acquire(blocking=False):
        return {"ok": False, "error": "resource_acl_sync_in_progress"}
    try:
        config = config or V2Config.load()
        if not _resource_acl_sync_configured(config):
            return {"ok": False, "error": "resource_acl_sync_not_configured"}
        if resources is not None and organization_id is None:
            return {"ok": False, "error": "invalid_organization_id"}
        if organization_id is not None:
            organizations = [_safe_resource_acl_identifier(organization_id, code="invalid_organization_id")]
        else:
            from storage import resource_access_service

            organizations = resource_access_service.list_resource_organization_ids()
        results = [
            _sync_one_organization(
                config,
                organization_id=organization,
                resources=resources if resources is not None else None,
            )
            for organization in organizations
        ]
        return {"ok": all(result.get("ok") for result in results), "organizations": results}
    except Exception as exc:
        return {"ok": False, "error": _resource_acl_sync_error_code(exc)}
    finally:
        _RESOURCE_ACL_SYNC_LOCK.release()


def _resource_acl_poll_delay(result: Mapping[str, Any], fallback_seconds: int) -> int:
    fallback = max(1, fallback_seconds)
    organizations = result.get("organizations")
    if not isinstance(organizations, list):
        return fallback

    delays: list[int] = []
    for organization in organizations:
        if not isinstance(organization, Mapping) or not organization.get("ok"):
            continue
        raw_delay = organization.get("poll_after_seconds")
        if isinstance(raw_delay, bool):
            continue
        try:
            delay = int(raw_delay)
        except (TypeError, ValueError):
            continue
        if delay > 0:
            delays.append(delay)
    # One poller serves every organization, so do not poll any organization
    # sooner than the control plane requested.
    return max(delays, default=fallback)


def start_resource_acl_sync_polling(
    config: V2Config | None = None,
    *,
    interval_seconds: int = RESOURCE_ACL_SYNC_INTERVAL_SECONDS,
) -> None:
    """Start the paired-device ACL poller once for the UI process."""

    # As with the revision poller, the per-tick check owns admission, not startup.
    global _RESOURCE_ACL_SYNC_POLL_STARTED

    def loop() -> None:
        while True:
            result = sync_resource_acl_once()
            if result.get('error') == 'database_migrating' or any(
                org.get('error') == 'database_migrating' for org in result.get('organizations') or ()
            ):
                time.sleep(1)
                continue
            if not result.get("ok") and result.get("error") not in {
                "resource_acl_sync_not_configured",
                "resource_acl_sync_in_progress",
            }:
                logger.debug("Resource ACL sync poll did not complete: %s", result.get("error"))
            time.sleep(_resource_acl_poll_delay(result, interval_seconds))

    with _RESOURCE_ACL_SYNC_POLL_LOCK:
        if _RESOURCE_ACL_SYNC_POLL_STARTED:
            return
        try:
            thread = threading.Thread(target=loop, name="vibe-resource-acl-sync", daemon=True)
            thread.start()
        except Exception:
            return
        _RESOURCE_ACL_SYNC_POLL_STARTED = True


def drain_runtime_status_reports(timeout_seconds: float = STATUS_REPORT_DRAIN_SECONDS) -> None:
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    while True:
        with _STATUS_REPORT_LOCK:
            threads = [thread for thread in _STATUS_REPORT_THREADS if thread.is_alive()]
        if not threads:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        for thread in threads:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            thread.join(remaining)


def _report_runtime_status_async(config: V2Config | None = None, event: str = "heartbeat", last_error: str | None = None) -> None:
    global _STATUS_REPORT_ATEXIT_REGISTERED, _STATUS_REPORT_PENDING
    holder: dict[str, threading.Thread] = {}

    def worker() -> None:
        global _STATUS_REPORT_PENDING
        while True:
            with _STATUS_REPORT_LOCK:
                if _DIRECT_STATUS_REPORT_PENDING:
                    pending = _DIRECT_STATUS_REPORT_PENDING.popleft()
                else:
                    pending = _STATUS_REPORT_PENDING
                    _STATUS_REPORT_PENDING = None
                if pending is None:
                    thread = holder.get("thread")
                    if thread is not None:
                        _STATUS_REPORT_THREADS.discard(thread)
                    return
            pending_config, pending_event, pending_error = pending
            try:
                # Transition snapshots must preserve an explicit false across
                # ABA. Ordinary observations instead read current disk state:
                # a coalesced heartbeat may predate the transitions drained
                # above and must not undo their last reported owner choice.
                if pending_event not in {"direct_paths_enabled", "direct_paths_disabled"}:
                    pending_config = None
                report_runtime_status(pending_config, event=pending_event, last_error=pending_error)
            except Exception:
                logger.debug("Tunnel runtime status report failed", exc_info=True)
    with _STATUS_REPORT_LOCK:
        if event in {"direct_paths_enabled", "direct_paths_disabled"}:
            _DIRECT_STATUS_REPORT_PENDING.append((config, event, last_error))
        else:
            _STATUS_REPORT_PENDING = (config, event, last_error)
        if any(thread.is_alive() for thread in _STATUS_REPORT_THREADS):
            return
        try:
            thread = threading.Thread(target=worker, name="vibe-remote-status-report", daemon=True)
        except Exception:
            _STATUS_REPORT_PENDING = None
            return
        holder["thread"] = thread
        _STATUS_REPORT_THREADS.add(thread)
        if not _STATUS_REPORT_ATEXIT_REGISTERED:
            register_shutdown_hook("vibe.remote_access.drain_runtime_status_reports", drain_runtime_status_reports)
            _STATUS_REPORT_ATEXIT_REGISTERED = True
        try:
            thread.start()
        except Exception:
            _STATUS_REPORT_PENDING = None
            _STATUS_REPORT_THREADS.discard(thread)
            return


def start_status_heartbeat(config: V2Config | None = None, interval_seconds: int = STATUS_HEARTBEAT_SECONDS) -> None:
    global _STATUS_HEARTBEAT_STARTED
    def loop() -> None:
        while True:
            _report_runtime_status_async(None, event="heartbeat")
            # The last minute of a session's traffic is logged here when no
            # later request comes to log it (direct_path_use).
            try:
                from vibe import direct_path_use

                direct_path_use.counts.flush()
            except Exception:
                pass
            time.sleep(interval_seconds)

    with _STATUS_HEARTBEAT_LOCK:
        if _STATUS_HEARTBEAT_STARTED:
            return
        try:
            thread = threading.Thread(target=loop, name="vibe-remote-status-heartbeat", daemon=True)
            thread.start()
        except Exception:
            return
        _STATUS_HEARTBEAT_STARTED = True


def _snapshot_change_key(snapshot: dict[str, Any] | None) -> tuple[Any, ...]:
    if not snapshot:
        return ()
    rtt = snapshot.get("rtt_ms") if isinstance(snapshot.get("rtt_ms"), dict) else {}
    recovery = snapshot.get("recovery") if isinstance(snapshot.get("recovery"), dict) else {}
    request_path = snapshot.get("request_path") if isinstance(snapshot.get("request_path"), dict) else {}
    request_latency = request_path.get("latency_ms") if isinstance(request_path.get("latency_ms"), dict) else {}
    return (
        snapshot.get("state"),
        snapshot.get("grade"),
        snapshot.get("ha_connections"),
        rtt.get("median"),
        rtt.get("max"),
        snapshot.get("protocol"),
        request_path.get("status"),
        request_path.get("confidence"),
        request_latency.get("p95"),
        request_latency.get("p99"),
        tuple(snapshot.get("edge_locations") or []),
        recovery.get("state"),
        recovery.get("last_result"),
    )


def _persist_quality_snapshot(
    snapshot: dict[str, Any],
    *,
    publish: bool = True,
    expected_path: Path | None = None,
) -> bool:
    global _QUALITY_SNAPSHOT, _QUALITY_SNAPSHOT_PATH, _PREFERRED_PROTOCOL, _PREFERRED_PROTOCOL_RECORD
    quality_path = _quality_state_path()
    if expected_path is not None and quality_path != expected_path:
        return False
    with _QUALITY_SNAPSHOT_LOCK:
        previous = _QUALITY_SNAPSHOT if _QUALITY_SNAPSHOT_PATH == quality_path else None
        _QUALITY_SNAPSHOT = json.loads(json.dumps(snapshot))
        _QUALITY_SNAPSHOT_PATH = quality_path
    runtime.write_json(quality_path, snapshot)
    with _RECOVERY_LOCK:
        monitor_state = {
            "schema_version": 2,
            "evaluator": _QUALITY_EVALUATOR.export_state(),
            "recovery": json.loads(json.dumps(_RECOVERY_STATE)),
            "retry_policy_version": RECOVERY_RETRY_POLICY_VERSION,
            "context": _QUALITY_CONTEXT,
        }
    with _QUALITY_HISTORY_LOCK:
        now = _wall_clock_now()
        if (
            _PREFERRED_PROTOCOL in {"quic", "http2"}
            and _PREFERRED_PROTOCOL_RECORD is not None
            and _PREFERRED_PROTOCOL_RECORD[0] == _PREFERRED_PROTOCOL
            and _preferred_protocol_expired(_PREFERRED_PROTOCOL_RECORD[1], now=now)
        ):
            _PREFERRED_PROTOCOL = None
            _PREFERRED_PROTOCOL_RECORD = None
        monitor_state["preferred_protocol"] = _PREFERRED_PROTOCOL
        monitor_state["preferred_protocol_at"] = (
            tunnel_quality.utc_timestamp(_PREFERRED_PROTOCOL_RECORD[1])
            if (
                _PREFERRED_PROTOCOL in {"quic", "http2"}
                and _PREFERRED_PROTOCOL_RECORD is not None
                and _PREFERRED_PROTOCOL_RECORD[0] == _PREFERRED_PROTOCOL
            )
            else None
        )
        runtime.write_json(quality_path.with_name(_quality_history_path().name), monitor_state)
    if publish and _snapshot_change_key(previous) != _snapshot_change_key(snapshot):
        try:
            from vibe.sse_broker import broker

            broker.publish("remote_access.quality.changed", snapshot)
        except Exception:
            logger.debug("Failed to publish Tunnel quality change", exc_info=True)
    return True


def _recovery_payload() -> dict[str, Any]:
    with _RECOVERY_LOCK:
        return json.loads(json.dumps(_RECOVERY_STATE))


def _set_recovery_state(**changes: Any) -> dict[str, Any]:
    with _RECOVERY_LOCK:
        new_trigger = changes.get("last_trigger")
        if new_trigger is not None and (new_trigger == "availability") != (_RECOVERY_STATE.get("last_trigger") == "availability"):
            changes.setdefault("attempt_count_window", 0)
        _RECOVERY_STATE.update(changes)
        payload = json.loads(json.dumps(_RECOVERY_STATE))
    snapshot = tunnel_quality_snapshot()
    if snapshot is not None:
        snapshot["recovery"] = payload
        if payload["state"] in {"evaluating", "draining"}:
            snapshot["state"] = "recovering"
        _persist_quality_snapshot(snapshot)
    return payload


def _parse_timestamp(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _clear_availability_cooldown(*, source: str) -> None:
    """Use existing in-process successes; do not alter performance debt or lanes."""
    with _RECOVERY_LOCK:
        if _RECOVERY_STATE.get("last_trigger") != "availability" or _RECOVERY_STATE.get("state") != "cooldown":
            return
        deadline = _RECOVERY_STATE.get("next_attempt_at")
        _RECOVERY_STATE.update(state="idle", next_attempt_at=None, attempt_count_window=0)
    logger.info(
        "Tunnel availability cooldown cleared source=%s previous_cooldown_deadline=%s cooldown_deadline=None",
        source, deadline,
    )


def _recovery_refusal_locked(*, manual: bool, emergency: bool, now: float) -> str | None:
    from vibe.connection_settings import journal
    if journal.owns_connector_lane():
        return "remote_access_busy"
    if _RECOVERY_THREAD is not None:
        return "route_optimization_evaluating"
    if _connector_lane_reserved_locked():
        return "remote_access_busy"
    last_attempt = _parse_timestamp(_RECOVERY_STATE.get("last_attempt_at"))
    if manual:
        if last_attempt is not None and now < last_attempt + RECOVERY_MANUAL_DEBOUNCE_SECONDS:
            return "route_optimization_debounce"
        return None
    if now < _RECOVERY_ADMISSION_RETRY_AT:
        return 'route_optimization_auto_wait'
    next_attempt = _parse_timestamp(_RECOVERY_STATE.get("next_attempt_at"))
    # Shared floor even after success, cooldown clearing, or a trigger change.
    if last_attempt is not None and now < last_attempt + QUALITY_SAMPLE_SECONDS:
        return "route_optimization_auto_wait"
    # An outage supersedes performance debt, but not the bounded outage retry.
    if emergency and _RECOVERY_STATE.get("last_trigger") != "availability":
        return None
    if next_attempt is not None and now < next_attempt:
        return "route_optimization_auto_wait"
    return None


def _reserve_recovery(thread: threading.Thread, *, manual: bool, emergency: bool, now: float, renewal: bool = False) -> str | None:
    global _RECOVERY_THREAD
    with _RECOVERY_LOCK:
        refusal = _recovery_refusal_locked(manual=manual, emergency=emergency, now=now)
        if renewal and refusal == 'route_optimization_auto_wait':
            refusal = None  # Optimization debt is not lane ownership.
        if refusal is None:
            _RECOVERY_THREAD = thread
        return refusal


def _connector_retry_delay(attempt_count: int) -> float:
    return min(QUALITY_SAMPLE_SECONDS * 2 ** min(max(attempt_count - 1, 0), 4), CONNECTOR_RESTART_MAX_DELAY_SECONDS)


def _recovery_backoff_seconds(attempt_count: int, *, trigger: str | None = None) -> float:
    if trigger == "availability":
        return min(_connector_retry_delay(attempt_count), AVAILABILITY_RECOVERY_MAX_DELAY_SECONDS)
    return (60, 120, 300)[min(max(attempt_count - 1, 0), 2)]


def _normalize_recovery_schedule(*, legacy: bool, now: float) -> None:
    """Rebase released cooldowns once; never move a current deadline on restart."""

    with _RECOVERY_LOCK:
        if _RECOVERY_STATE.get("state") in {"evaluating", "draining"}:
            return  # Reconciliation owns interrupted attempts.
        if _RECOVERY_STATE.get("last_result") == "improved":
            _RECOVERY_STATE.update(state="idle", next_attempt_at=None, attempt_count_window=0)
            return
        if legacy:
            # Old counts included successes and were not windowed. Only the last
            # unsuccessful attempt is trustworthy as a consecutive streak.
            failed = _RECOVERY_STATE.get("last_result") in {"failed", "no_improvement"}
            count = 1 if failed else 0
            _RECOVERY_STATE["attempt_count_window"] = count
            old_due = _parse_timestamp(_RECOVERY_STATE.get("next_attempt_at"))
            if old_due is not None:
                last = _parse_timestamp(_RECOVERY_STATE.get("last_attempt_at"))
                anchor = min(last, now) if last is not None else now
                due = min(old_due, anchor + _recovery_backoff_seconds(max(count, 1), trigger=_RECOVERY_STATE.get("last_trigger")))
                _RECOVERY_STATE["next_attempt_at"] = tunnel_quality.utc_timestamp(due)
        due = _parse_timestamp(_RECOVERY_STATE.get("next_attempt_at"))
        if due is None or due <= now:
            _RECOVERY_STATE.update(state="idle", next_attempt_at=None)


def _connector_quality_context(protocol: str | None = None) -> dict[str, Any] | None:
    state = _read_state() or {}
    active = state.get("active") or {"pid": state.get("pid"), "metrics_url": state.get("metrics_url")}
    if not isinstance(active, dict) or not isinstance(active.get("pid"), int):
        return None
    requested = active.get("requested_protocol")
    # Missing metrics / unknown transport is not proof of a path change.
    effective = requested if requested in {"quic", "http2"} else protocol
    context = {
        "pid": active["pid"],
        "started_at": active.get("started_at"),
        "metrics_url": active.get("metrics_url"),
        "edge_ip_version": state.get("edge_ip_version", "4"),
        "edge_bind_address": state.get("edge_bind_address", ""),
    }
    if effective in {"quic", "http2"}:
        context["protocol"] = effective
    return context


def _observe_quality_context(
    protocol: str | None = None,
    *,
    owned: bool = False,
    sampled_connector: dict[str, Any] | None = None,
) -> bool:
    """Accept only evidence bound to this connector, outside an owned transition."""

    global _QUALITY_CONTEXT, _QUALITY_EVALUATOR
    try:
        with _connector_lifecycle(timeout=CLEANUP_LOCK_WAIT_SECONDS if owned else 0), _RECOVERY_LOCK:
            if not owned and _connector_lane_reserved_locked():
                return False
            context = _connector_quality_context(protocol)
            if sampled_connector is not None and any(
                sampled_connector.get(key) != (context or {}).get(key)
                for key in ("pid", "started_at", "metrics_url")
            ):
                return False
            if context is None:
                return True
            previous = _QUALITY_CONTEXT
            same_connector = previous is not None and all(
                previous.get(key) == context.get(key) for key in ("pid", "started_at", "metrics_url")
            )
            if same_connector and "protocol" not in context and previous.get("protocol") in {"quic", "http2"}:
                context["protocol"] = previous["protocol"]
            changed = previous is not None and any(
                key in previous and previous[key] != value for key, value in context.items()
            )
            _QUALITY_CONTEXT = context
            if changed:
                _QUALITY_EVALUATOR = tunnel_quality.QualityEvaluator()
                # Only the completion owns debt for optimizer promotion/rollback.
                if not owned:
                    _RECOVERY_STATE.update(state="idle", next_attempt_at=None, attempt_count_window=0)
            return True
    except _ConnectorLifecycleBusy:
        return False


def _automatic_recovery_enabled(config: V2Config | None = None) -> bool:
    override = os.environ.get("AVIBE_TUNNEL_AUTO_RECOVERY")
    if override is not None:
        return override.strip().lower() not in {"0", "false", "no", "off"}
    if config is None:
        try:
            config = V2Config.load()
        except Exception:
            return True
    return bool(getattr(config.remote_access.vibe_cloud, "auto_recovery", True))


def _public_health_url(config: V2Config) -> str | None:
    public_url = str(config.remote_access.vibe_cloud.public_url or "").strip()
    try:
        parsed = urllib.parse.urlsplit(public_url)
    except ValueError:
        return None
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return None
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, "/health", "", ""))


def _effective_protocol(
    active: dict[str, Any] | None,
    sample: tunnel_quality.MetricsSample | None,
) -> str:
    requested = str((active or {}).get("requested_protocol") or "auto")
    if requested in {"quic", "http2"}:
        return requested
    if sample is not None and sample.smoothed_rtt_ms:
        return "quic"
    if sample is not None and sample.ready:
        return "http2"
    snapshot = tunnel_quality_snapshot() or {}
    observed = snapshot.get("protocol")
    return str(observed) if observed in {"quic", "http2"} else "unknown"


def _request_path_metric(request_path: dict[str, Any] | None, name: str) -> float | None:
    latency = request_path.get("latency_ms") if isinstance(request_path, dict) else None
    value = latency.get(name) if isinstance(latency, dict) else None
    return float(value) if isinstance(value, (int, float)) else None


def _set_preferred_protocol(protocol: str | None) -> None:
    global _PREFERRED_PROTOCOL, _PREFERRED_PROTOCOL_RECORD
    if protocol not in {"quic", "http2", None}:
        return
    now = _wall_clock_now() if protocol in {"quic", "http2"} else None
    with _QUALITY_HISTORY_LOCK:
        path = _quality_history_path()
        history = runtime.read_json(path)
        if not isinstance(history, dict):
            history = {"schema_version": 2}
        history["preferred_protocol"] = protocol
        history["preferred_protocol_at"] = (
            tunnel_quality.utc_timestamp(now) if now is not None else None
        )
        runtime.write_json(path, history)
        _PREFERRED_PROTOCOL = protocol
        _PREFERRED_PROTOCOL_RECORD = (
            (protocol, now) if protocol in {"quic", "http2"} and now is not None else None
        )


def _tail_snapshot_matches_active_protocol(
    current: dict[str, Any],
    quality: dict[str, Any],
) -> bool:
    observed = quality.get("protocol")
    if observed not in {"quic", "http2"}:
        return False
    configured = current.get("transport_protocol")
    requested = (_state_connector("active") or {}).get("requested_protocol")
    if configured in {"quic", "http2"}:
        return requested == configured and observed == configured
    if requested in {"quic", "http2"}:
        return observed == requested
    return True


def _fresh_active_comparison_snapshot(
    current: dict[str, Any],
    *,
    trigger: str,
    now: float,
) -> dict[str, Any] | None:
    quality = current.get("tunnel_quality")
    if isinstance(quality, dict) and trigger != "manual":
        sampled_at = _parse_timestamp(quality.get("sampled_at"))
        age = now - sampled_at if sampled_at is not None else None
        rtt = quality.get("rtt_ms")
        tail_evidence_valid = (
            trigger != "tail_latency"
            or (
                isinstance(quality.get("request_path"), dict)
                and _tail_snapshot_matches_active_protocol(current, quality)
            )
        )
        if (
            age is not None
            and -5 <= age <= QUALITY_COMPARISON_MAX_AGE_SECONDS
            and tail_evidence_valid
            and (
                trigger in {"availability", "errors", "manual"}
                or isinstance(rtt, dict)
                or trigger == "tail_latency"
            )
        ):
            return json.loads(json.dumps(quality))

    active = _state_connector("active") or {}
    metrics_url = active.get("metrics_url")
    if not isinstance(metrics_url, str) or not metrics_url:
        return None
    try:
        sample = tunnel_quality.scrape_metrics(metrics_url)
    except Exception:
        logger.debug("Could not obtain a fresh active Tunnel sample for route optimization", exc_info=True)
        return None
    snapshot = tunnel_quality.QualityEvaluator().update(
        sample,
        connector_count=1,
        recovery=_recovery_payload(),
        effective_protocol=_effective_protocol(active, sample),
    )
    if trigger == "tail_latency":
        return None
    if trigger not in {"availability", "errors", "manual"} and not isinstance(snapshot.get("rtt_ms"), dict):
        return None
    return snapshot


def _tail_retry_at(config: V2Config, snapshot: dict[str, Any], now: float) -> float | None:
    """Only damp a repeat of the pre-switch wobble on the same live path."""
    with _RECOVERY_LOCK:
        hold = _QUALITY_EVALUATOR.tail_cooldown
        protocol = _RECOVERY_STATE.get("result_protocol")
        last = _parse_timestamp(_RECOVERY_STATE.get("last_attempt_at"))
    if (
        hold is None or time.monotonic() >= hold.deadline
        or last is None or not 0 <= now - last < TAIL_RECOVERY_COOLDOWN_SECONDS
        or protocol != snapshot.get("protocol") or tunnel_quality.route_unavailable(snapshot)
        or hold.binding != _pairing_identity_fingerprint(_pairing_identity_from_cloud(config.remote_access.vibe_cloud))
    ):
        return None
    path = snapshot.get("request_path") or {}
    if path.get("failure_rate") != 0:
        return None
    # Never require a percentage increase beyond the probe timeout. Only
    # complete, non-worse measurements below the timeout justify waiting.
    for metric in ("p95", "p99"):
        before = _request_path_metric(hold.previous_path, metric)
        current = _request_path_metric(path, metric)
        if before is None or current is None or not 0 < current <= before:
            return None
        if current >= tunnel_quality.RECOVERY_RESPONSE_TIMEOUT_MS:
            return None
    for bucket in ("over_500_ms", "over_1000_ms", "over_2000_ms"):
        before = (hold.previous_path.get("slow_request_rate") or {}).get(bucket)
        current = (path.get("slow_request_rate") or {}).get(bucket)
        if before is None or current is None or not 0 <= current <= before <= 1:
            return None
    return last + TAIL_RECOVERY_COOLDOWN_SECONDS


def _optimization_refused(
    current: dict[str, Any], error: str, now: float, *, retry_at: str | None = None,
) -> dict[str, Any]:
    recovery = _recovery_payload()
    if error == "route_optimization_auto_wait":
        retry_at = retry_at or recovery.get("next_attempt_at")
        with _RECOVERY_LOCK:
            admission_at = _RECOVERY_ADMISSION_RETRY_AT
        if admission_at > now and admission_at > (_parse_timestamp(retry_at) or 0):
            retry_at = tunnel_quality.utc_timestamp(admission_at)
        last = _parse_timestamp(recovery.get("last_attempt_at"))
        if last is not None and now < last + QUALITY_SAMPLE_SECONDS:
            retry_at = tunnel_quality.utc_timestamp(max(last + QUALITY_SAMPLE_SECONDS, _parse_timestamp(retry_at) or 0))
    if error == "route_optimization_debounce":
        last = _parse_timestamp(recovery.get("last_attempt_at"))
        if last is not None:
            retry_at = tunnel_quality.utc_timestamp(last + RECOVERY_MANUAL_DEBOUNCE_SECONDS)
    return {
        **current, "ok": False, "error": error, "retry_at": retry_at,
        "retry_after_seconds": max(0, int((_parse_timestamp(retry_at) or now) - now + 0.999)),
    }


def optimize_route(
    config: V2Config | None = None, *, trigger: str = "manual", automatic_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Reserve one evaluation; never put manual intent behind automatic debt."""

    global _RECOVERY_THREAD
    now = time.time()
    manual = trigger == "manual"
    current = status(config)
    try:
        with _connector_lifecycle(timeout=0):
            current = status(config)
            if not current.get("running") or current.get("enabled") is False:
                return _optimization_refused(current, "remote_access_not_running", now)
            with _RECOVERY_LOCK:
                # Reject duplicate clicks before taking any new measurements.
                refusal = _recovery_refusal_locked(manual=manual, emergency=True, now=now)
            if refusal in {"route_optimization_evaluating", "remote_access_busy", "route_optimization_debounce"}:
                return _optimization_refused(current, refusal, now)
            previous = _fresh_active_comparison_snapshot(current, trigger=trigger, now=now) if manual else automatic_snapshot
            if previous is None:
                return _optimization_refused(current, "route_optimization_evidence_unavailable", now)
            if trigger == "tail_latency" and config is not None:
                retry_at = _tail_retry_at(config, previous, now)
                if retry_at is not None:
                    return _optimization_refused(
                        current, "route_optimization_auto_wait", now, retry_at=tunnel_quality.utc_timestamp(retry_at),
                    )
            effective_trigger = trigger
            if manual and (int(previous.get("ha_connections") or 0) < 4 or tunnel_quality.route_unavailable(previous)):
                effective_trigger = "availability"
            thread = threading.Thread(
                target=_run_route_optimization,
                args=(config, effective_trigger, previous),
                kwargs={"manual": manual},
                name="vibe-tunnel-route-optimization",
                daemon=True,
            )
            refusal = _reserve_recovery(
                thread, manual=manual, emergency=tunnel_quality.route_unavailable(previous), now=now,
            )
            if refusal is not None:
                return _optimization_refused(current, refusal, now)
            _RECOVERY_CANCEL_EVENT.clear()
            # A reservation is not a trial. Preserve the prior episode and debt
            # until the candidate actually starts.
            _set_recovery_state(state="evaluating")
            logger.info(
                "Tunnel recovery started mode=%s trigger=%s cooldown_deadline=%s",
                "manual" if manual else "automatic", effective_trigger,
                _recovery_payload().get("next_attempt_at"),
            )
            thread.start()
    except _ConnectorLifecycleBusy:
        return _optimization_refused(current, "remote_access_busy", now)
    except Exception as exc:
        with _RECOVERY_LOCK:
            if _RECOVERY_THREAD is locals().get("thread"):
                _RECOVERY_THREAD = None
        _finish_recovery(trigger=trigger, result="failed", previous_median=None, result_median=None, manual=manual)
        return {**current, "ok": False, "error": "route_optimization_start_failed", "detail": str(exc)}
    return {**status(config), "ok": True, "optimization_started": True}


def _candidate_average_snapshot(metrics_url: str, *, handoff=None) -> dict[str, Any] | None:
    evaluator = tunnel_quality.QualityEvaluator()
    deadline = time.monotonic() + RECOVERY_EVALUATION_SECONDS
    snapshots: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        try:
            if handoff is not None and handoff.owners:
                try:
                    sample = tunnel_quality.scrape_metrics(metrics_url, local=True)
                except Exception:
                    # Optional attribution must not disable the ordinary readiness path.
                    handoff.owners = None
                    sample = tunnel_quality.scrape_metrics(metrics_url)
            else:
                sample = tunnel_quality.scrape_metrics(metrics_url)
        except Exception:
            if handoff is not None:
                handoff.observe(None)
            time.sleep(1.0)
            continue
        if handoff is not None:
            handoff.observe(sample)
        snapshots.append(evaluator.update(sample, connector_count=2))
        time.sleep(min(5.0, max(0.0, deadline - time.monotonic())))
    return tunnel_quality.summarize_candidate_snapshots(snapshots)


def _wait_connector_ready(pid: int, metrics_url: str, *, timeout_seconds: float) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if _connector_ready_now(pid, metrics_url):
            return True
        if not _is_cloudflared_pid(pid):
            return False
        time.sleep(1.0)
    return False


def _wait_candidate_ready(pid: int, metrics_url: str) -> bool:
    return _wait_connector_ready(
        pid,
        metrics_url,
        timeout_seconds=RECOVERY_READY_TIMEOUT_SECONDS,
    )


def _connector_ready_now(pid: int, metrics_url: str) -> bool:
    if not _is_cloudflared_pid(pid):
        return False
    try:
        sample = tunnel_quality.scrape_metrics(metrics_url)
        return sample.ready and sample.ha_connections >= 4
    except Exception:
        return False


def _start_candidate_connector(
    config: V2Config,
    binary: str,
    requested_protocol: str,
    *,
    pin_attempt: str | None = None,
    renewal: bool = False,
) -> tuple[int, str]:
    from vibe.binding_health import connector_start_denial
    if reason := connector_start_denial(config):
        raise RuntimeError(reason)
    digest = tunnel_renewal.candidate_hash(config, renewal=renewal) if tunnel_renewal.ENABLED else None
    metrics_url = _allocate_metrics_url()

    def publish(pid, policy):
        candidate = _connector_record(
            pid,
            metrics_url,
            stdout_path=_candidate_cloudflared_stdout_path(),
            stderr_path=_candidate_cloudflared_stderr_path(),
            requested_protocol=requested_protocol,
            network_policy=policy,
        )
        if digest:
            candidate['tunnel_token_sha256'] = digest
        if pin_attempt:
            candidate['pin_attempt'] = pin_attempt  # replica ownership, not an authorization token
        return _replace_state_connector('candidate', candidate)

    candidate_pid = _spawn_connector(
        config, requested_protocol, _connector_command(binary, metrics_url), candidate=True, publish=publish,
    )
    return candidate_pid, metrics_url


def _discard_candidate_connector(pid: int, *, grace_seconds: float = 8, expected_url: str | None = None) -> None:
    if expected_url is not None:
        # Never retire a promoted, superseded, or unidentifiable comparison.
        record = _state_connector('candidate') or {}
        if record.get('pid') != pid or record.get('metrics_url') != expected_url or (_state_connector('active') or {}).get('pid') == pid:
            return
    state = _cloudflared_pid_state(pid)
    if state == "cloudflared":
        runtime.stop_pid(pid, timeout=grace_seconds)
        state = _cloudflared_pid_state(pid)
    if state not in {"dead", "other"}:
        logger.warning("Preserving Tunnel candidate with unverified process identity pid=%s", pid)
        return
    try:
        with _connector_lifecycle(timeout=CLEANUP_LOCK_WAIT_SECONDS), _CONNECTOR_LOCK:
            candidate = _state_connector("candidate") or {}
            if expected_url is not None and (candidate.get('pid') != pid or candidate.get('metrics_url') != expected_url):
                return
            if _read_pid_file(_candidate_pid_path()) == pid:
                _candidate_pid_path().unlink(missing_ok=True)
            if candidate.get("pid") == pid:
                _replace_state_connector("candidate", None)
    except _ConnectorLifecycleBusy:
        _log_stranded_records("candidate", pid)


def _promote_candidate_connector(
    pid: int,
    *,
    pending_tail_rollback: dict[str, Any] | None = None,
    runtime_signature: dict[str, str] | None = None,
    registered_only: bool = False,
) -> dict[str, Any]:
    with _connector_lifecycle(), _CONNECTOR_LOCK:
        from vibe.binding_health import connector_start_denial
        if reason := connector_start_denial(V2Config.load()):
            raise RuntimeError(reason)
        state = _read_state() or {}
        active = state.get("active") if isinstance(state.get("active"), dict) else {"pid": _read_pid()}
        candidate = state.get("candidate")
        if not isinstance(candidate, dict) or candidate.get("pid") != pid:
            raise RuntimeError("candidate_state_changed")
        metrics_url = candidate.get("metrics_url")
        if not isinstance(metrics_url, str):
            raise RuntimeError("candidate_no_longer_ready")
        if registered_only:
            ready = _is_cloudflared_pid(pid) and (tunnel_quality.scrape_metrics(metrics_url).registered_connections or 0) > 0
        else:
            ready = _connector_ready_now(pid, metrics_url)
        if not ready:
            raise RuntimeError("candidate_no_longer_ready")
        old_pid = active.get("pid") if isinstance(active, dict) else None
        connector_recovery.supersede(candidate)
        state["active"] = candidate
        state["candidate"] = None
        state["draining"] = active if isinstance(old_pid, int) and old_pid != pid else None
        state["pending_tail_rollback"] = pending_tail_rollback
        state["pid"] = pid
        if tunnel_renewal.ENABLED:
            tunnel_renewal.promoted(state, runtime_signature)
        elif runtime_signature is not None:
            state.update(runtime_signature)
        runtime.write_json(_state_path(), state)
        _pid_path().write_text(str(pid), encoding="utf-8")
        _candidate_pid_path().unlink(missing_ok=True)
    return active if isinstance(active, dict) else {}


def _drain_tracked_connector(connector: dict[str, Any]) -> bool:
    pid = connector.get("pid")
    if not isinstance(pid, int):
        return True
    state = _cloudflared_pid_state(pid)
    if state == "cloudflared":
        drained = runtime.stop_pid(pid, timeout=RECOVERY_DRAIN_SECONDS)
    else:
        drained = state in {"dead", "other"}
    if not drained:
        logger.warning("Old Tunnel connector remains tracked after drain failed pid=%s", pid)
        return False
    try:
        with _connector_lifecycle(timeout=CLEANUP_LOCK_WAIT_SECONDS), _CONNECTOR_LOCK:
            current = _read_state() or {}
            draining = current.get("draining")
            if isinstance(draining, dict) and draining.get("pid") == pid:
                current["draining"] = None
                runtime.write_json(_state_path(), current)
    except _ConnectorLifecycleBusy:
        _log_stranded_records("draining", pid)
    return True


def _public_probe_session() -> requests.Session:
    """Use the host's effective proxy and CA environment for public probes."""

    session = requests.Session()
    session.mount('https://', tunnel_quality.HealthProbeAdapter())
    return session


class _OriginControlTarget:
    """Worker-owned last observed ingress; log rotation isn't a configuration change."""

    def __init__(self):
        self.generation = self.observed = None

    def resolve(self, generation, config, public_url, cover):
        # Runs in the origin worker; even localhost family resolution may block.
        if generation != self.generation:
            self.generation, self.observed = generation, None
        expected = origin_service_for_pairing(config)
        self.observed = _observed_cloudflared_origin_service() or self.observed
        if self.observed and self.observed.rstrip('/') != expected:
            raise ValueError('Active connector has a different origin')
        return expected + '/health', urllib.parse.urlsplit(public_url).netloc, cover


def _origin_probe_session() -> requests.Session:
    session = requests.Session()
    session.trust_env = False  # Never use a proxy or netrc to reach the listener.
    return session


def _measure_promoted_route(
    config: V2Config,
    protocol: str,
    metrics_url: str,
    *,
    attempts: int = PROTOCOL_EVALUATION_ATTEMPTS,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    url = _public_health_url(config)
    if url is None:
        return None, None
    session = _public_probe_session()
    request_samples: list[tunnel_quality.RequestPathSample] = []
    connector_evaluator = tunnel_quality.QualityEvaluator()
    connector_snapshots: list[dict[str, Any]] = []
    try:
        for index in range(attempts):
            if _RECOVERY_CANCEL_EVENT.is_set():
                raise RuntimeError("route_optimization_cancelled")
            request_samples.append(
                tunnel_quality.probe_request_path(
                    session,
                    url,
                    attempts=1,
                    timeout=REQUEST_PATH_PROBE_TIMEOUT_SECONDS,
                )
            )
            try:
                sample = tunnel_quality.scrape_metrics(metrics_url)
            except Exception:
                logger.debug("Tunnel candidate metrics scrape failed", exc_info=True)
            else:
                connector_snapshots.append(
                    connector_evaluator.update(
                        sample,
                        connector_count=1,
                        configured_protocol=_configured_protocol(config),
                        effective_protocol=protocol,
                    )
                )
            if index + 1 < attempts:
                time.sleep(PROTOCOL_EVALUATION_INTERVAL_SECONDS)
    finally:
        session.close()
    return (
        tunnel_quality.summarize_request_path_samples(
            request_samples,
            baseline_p95_ms=_QUALITY_EVALUATOR.request_baseline(protocol),
        ),
        tunnel_quality.summarize_candidate_snapshots(connector_snapshots),
    )


def _tail_candidate_protocol(config: V2Config, previous_protocol: str) -> str:
    configured = _configured_protocol(config)
    if configured != "auto":
        return configured
    return _other_transport(previous_protocol)


def _other_transport(previous_protocol: str) -> str:
    if previous_protocol == "quic":
        return "http2"
    if previous_protocol == "http2":
        return "quic"
    raise RuntimeError("active_protocol_unknown")


def _run_tail_protocol_recovery(
    config: V2Config,
    binary: str,
    previous: dict[str, Any],
    *,
    manual: bool = False,
) -> tuple[str, str, dict[str, Any] | None]:
    previous_path = previous.get("request_path")
    previous_protocol = str(previous.get("protocol") or "unknown")
    if not isinstance(previous_path, dict) or previous_protocol not in {"quic", "http2"}:
        raise RuntimeError("request_path_comparison_unavailable")
    configured_protocol = _configured_protocol(config)
    active_requested_protocol = str(
        (_state_connector("active") or {}).get("requested_protocol") or "auto"
    )
    if configured_protocol in {"quic", "http2"}:
        if (
            active_requested_protocol != configured_protocol
            or previous_protocol != configured_protocol
        ):
            raise RuntimeError("request_path_comparison_unavailable")
        previous_protocol = configured_protocol
    elif (
        active_requested_protocol in {"quic", "http2"}
        and previous_protocol != active_requested_protocol
    ):
        raise RuntimeError("request_path_comparison_unavailable")

    def activate_and_measure(
        protocol: str,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        candidate_pid: int | None = None
        promoted = False
        try:
            with _connector_lifecycle(), _CONNECTOR_LOCK:
                if _RECOVERY_CANCEL_EVENT.is_set():
                    raise RuntimeError("route_optimization_cancelled")
                active = _state_connector("active") or {}
                active_pid = active.get("pid")
                if not isinstance(active_pid, int) or not _is_cloudflared_pid(active_pid):
                    raise RuntimeError("active_connector_unavailable")
                live_config = V2Config.load()
                if (
                    not live_config.remote_access.vibe_cloud.enabled
                    or not live_config.remote_access.vibe_cloud.has_credential('tunnel_token')
                    or _configured_protocol(live_config) != configured_protocol
                    or (
                        configured_protocol in {"quic", "http2"}
                        and protocol != configured_protocol
                    )
                ):
                    raise RuntimeError("route_optimization_cancelled")
                candidate_pid, metrics_url = _start_candidate_connector(
                    live_config,
                    binary,
                    protocol,
                )
            # Recovery state acquires _RECOVERY_LOCK; never hold _CONNECTOR_LOCK here.
            _set_recovery_state(last_trigger='tail_latency')
            if not _wait_candidate_ready(candidate_pid, metrics_url):
                raise RuntimeError("candidate_not_ready")
            _set_recovery_state(
                state="draining",
                previous_protocol=previous_protocol,
                result_protocol=protocol,
            )
            with _connector_lifecycle(), _CONNECTOR_LOCK:
                if _RECOVERY_CANCEL_EVENT.is_set() or not V2Config.load().remote_access.vibe_cloud.enabled:
                    raise RuntimeError("route_optimization_cancelled")
                replaced = _promote_candidate_connector(
                    candidate_pid,
                    pending_tail_rollback={
                        "active_pid": candidate_pid,
                        "previous_protocol": previous_protocol,
                    },
                )
            promoted = True
            if not _drain_tracked_connector(replaced):
                raise RuntimeError("old_connector_not_drained")
            _set_recovery_state(state="evaluating")
            candidate_path, candidate_connector = _measure_promoted_route(
                config,
                protocol,
                metrics_url,
            )
            active = _state_connector("active") or {}
            active_metrics_url = active.get("metrics_url")
            if not isinstance(active_metrics_url, str) or not _connector_ready_now(
                candidate_pid,
                active_metrics_url,
            ):
                raise RuntimeError("promoted_connector_no_longer_ready")
            return candidate_path, candidate_connector
        finally:
            if candidate_pid is not None and not promoted:
                _discard_candidate_connector(candidate_pid)

    candidate_protocols = [previous_protocol]
    if configured_protocol == "auto":
        alternate = _tail_candidate_protocol(config, previous_protocol)
        # Automatic admission bought one matched trial, not a second switch
        # using the first candidate's uncontrolled public measurement.
        candidate_protocols = [previous_protocol, alternate] if manual else [alternate]
    for candidate_protocol in candidate_protocols:
        candidate_path, candidate_connector = activate_and_measure(candidate_protocol)
        candidate_snapshot = (
            {**candidate_connector, "request_path": candidate_path}
            if isinstance(candidate_path, dict) and isinstance(candidate_connector, dict)
            else None
        )
        if (
            isinstance(candidate_snapshot, dict)
            and tunnel_quality.candidate_is_better(
                previous,
                candidate_snapshot,
                trigger="tail_latency",
            )
        ):
            _clear_pending_tail_rollback()
            if configured_protocol == "auto":
                _set_preferred_protocol(candidate_protocol)
            return "improved", candidate_protocol, candidate_path

    rollback_path, _rollback_connector = activate_and_measure(previous_protocol)
    _clear_pending_tail_rollback()
    if configured_protocol == "auto":
        _set_preferred_protocol(previous_protocol)
    return "no_improvement", previous_protocol, rollback_path or previous_path


def _finish_recovery(
    *,
    trigger: str | None,
    result: str,
    previous_median: float | None,
    result_median: float | None,
    previous_protocol: str | None = None,
    result_protocol: str | None = None,
    previous_p95: float | None = None,
    result_p95: float | None = None,
    previous_p99: float | None = None,
    result_p99: float | None = None,
    manual: bool | None = None,
    tail_cooldown: tunnel_quality.TailCooldown | None = None,
) -> None:
    now = time.time()
    _QUALITY_EVALUATOR.reset_healthy_samples()
    observed = _observe_quality_context(result_protocol if result == "improved" else None, owned=True)
    with _RECOVERY_LOCK:
        _QUALITY_EVALUATOR.tail_cooldown = tail_cooldown if observed and _QUALITY_CONTEXT else None
        same_episode = (trigger == "availability") == (_RECOVERY_STATE.get("last_trigger") == "availability")
        previous_count = int(_RECOVERY_STATE.get("attempt_count_window") or 0) if same_episode else 0
        attempt_count = 0 if result == "improved" else previous_count + 1
    next_attempt = now + _recovery_backoff_seconds(attempt_count, trigger=trigger) if attempt_count else None
    _set_recovery_state(
        state="cooldown" if next_attempt is not None else "idle",
        last_attempt_at=tunnel_quality.utc_timestamp(now),
        last_trigger=trigger,
        last_result=result,
        previous_median_rtt_ms=previous_median,
        result_median_rtt_ms=result_median,
        previous_protocol=previous_protocol,
        result_protocol=result_protocol,
        previous_p95_ms=previous_p95,
        result_p95_ms=result_p95,
        previous_p99_ms=previous_p99,
        result_p99_ms=result_p99,
        next_attempt_at=tunnel_quality.utc_timestamp(next_attempt) if next_attempt is not None else None,
        attempt_count_window=attempt_count,
    )
    logger.info(
        "Tunnel recovery finished mode=%s trigger=%s result=%s cooldown_deadline=%s",
        "manual" if manual else ("automatic" if manual is False else "unknown"), trigger, result,
        tunnel_quality.utc_timestamp(next_attempt) if next_attempt is not None else None,
    )
    _report_runtime_status_async(event="route_optimization")


def _run_route_optimization(
    config: V2Config | None,
    trigger: str,
    previous: dict[str, Any] | None = None,
    *,
    manual: bool = False,
) -> None:
    global _RECOVERY_THREAD, _RECOVERY_ADMISSION_RETRY_AT
    candidate_pid: int | None = None
    metrics_url: str | None = None
    retiring_candidate = False
    promoted = False
    recovery_trigger = trigger
    recovery_thread = threading.current_thread()
    previous = previous or tunnel_quality_snapshot() or {}
    previous_rtt = previous.get("rtt_ms") if isinstance(previous.get("rtt_ms"), dict) else {}
    previous_median = float(previous_rtt["median"]) if previous_rtt.get("median") is not None else None
    previous_protocol = str(previous.get("protocol")) if previous.get("protocol") in {"quic", "http2"} else None
    previous_path = previous.get("request_path") if isinstance(previous.get("request_path"), dict) else None
    previous_p95 = _request_path_metric(previous_path, "p95")
    previous_p99 = _request_path_metric(previous_path, "p99")
    route_down = False
    _report_runtime_status_async(event="route_optimization_started")
    try:
        loaded = config or V2Config.load()
        cloud = loaded.remote_access.vibe_cloud
        binary = _resolve_binary(loaded)
        active = _state_connector("active")
        active_pid = int(active.get("pid")) if active and isinstance(active.get("pid"), int) else _read_pid()
        if not binary or not cloud.enabled or not cloud.has_credential('tunnel_token') or not _is_cloudflared_pid(active_pid):
            raise RuntimeError("active_connector_unavailable")
        if manual and trigger != "availability":
            # The lane is already reserved, but the active connector stays in
            # service while we measure the *current* path (including HTTP/2).
            metrics_url = (active or {}).get("metrics_url")
            if not isinstance(metrics_url, str) or previous_protocol is None:
                raise RuntimeError("request_path_comparison_unavailable")
            fresh_path, fresh_connector = _measure_promoted_route(
                loaded, previous_protocol, metrics_url,
                attempts=tunnel_quality.REQUEST_PATH_HIGH_CONFIDENCE_SAMPLES,
            )
            if fresh_connector is None or fresh_path is None or fresh_path.get("confidence") != "high":
                raise RuntimeError("request_path_comparison_unavailable")
            previous = {**fresh_connector, "request_path": fresh_path}
            if int(previous.get("ha_connections") or 0) < 4 or tunnel_quality.route_unavailable(previous):
                trigger = "availability"
            elif float(previous.get("request_errors_per_minute") or 0) >= 3 or float(previous.get("packet_loss_per_minute") or 0) >= 10:
                trigger = "errors"
            elif not isinstance(previous.get("rtt_ms"), dict) or tunnel_quality.request_path_needs_recovery(
                fresh_path, profile=_configured_optimization_profile(loaded),
            ):
                trigger = "tail_latency"
            else:
                trigger = "manual"
            recovery_trigger = trigger
            previous_rtt = previous.get("rtt_ms") or {}
            previous_median = previous_rtt.get("median")
            previous_path = fresh_path
            previous_p95 = _request_path_metric(fresh_path, "p95")
            previous_p99 = _request_path_metric(fresh_path, "p99")
        if trigger == "tail_latency":
            result, result_protocol, result_path = _run_tail_protocol_recovery(
                loaded,
                binary,
                previous,
                manual=manual,
            )
            _finish_recovery(
                trigger=recovery_trigger,
                manual=manual,
                result=result,
                previous_median=previous_median,
                result_median=None,
                previous_protocol=previous_protocol,
                result_protocol=result_protocol,
                previous_p95=previous_p95,
                result_p95=_request_path_metric(result_path, "p95"),
                previous_p99=previous_p99,
                result_p99=_request_path_metric(result_path, "p99"),
                tail_cooldown=tunnel_quality.TailCooldown(
                    binding=_pairing_identity_fingerprint(_pairing_identity_from_cloud(cloud)),
                    deadline=time.monotonic() + TAIL_RECOVERY_COOLDOWN_SECONDS,
                    previous_path=previous_path,
                ) if result == "improved" and previous_path else None,
            )
            return
        with _connector_lifecycle(), _CONNECTOR_LOCK:
            if _RECOVERY_CANCEL_EVENT.is_set():
                raise RuntimeError("route_optimization_cancelled")
            live_config = V2Config.load()
            if not live_config.remote_access.vibe_cloud.enabled or _RECOVERY_CANCEL_EVENT.is_set():
                raise RuntimeError("route_optimization_cancelled")
            active = _state_connector("active")
            active_pid = int(active.get("pid")) if active and isinstance(active.get("pid"), int) else _read_pid()
            if not binary or not cloud.has_credential('tunnel_token') or not _is_cloudflared_pid(active_pid):
                raise RuntimeError("active_connector_unavailable")
            requested_protocol = str((active or {}).get("requested_protocol") or _initial_connector_protocol(loaded))
            if requested_protocol not in {"auto", "quic", "http2"}:
                requested_protocol = _initial_connector_protocol(loaded)
            if recovery_trigger == "availability" and _configured_protocol(loaded) == "auto":
                # cloudflared's auto mode starts on QUIC and falls back only after
                # repeated dial failures, so it cannot replace a dead QUIC route
                # within the candidate readiness window.
                route_down = tunnel_quality.route_unavailable(previous)
                requested_protocol = "http2" if route_down and previous_protocol == "quic" else "auto"
            candidate_pid, metrics_url = _start_candidate_connector(
                loaded,
                binary,
                requested_protocol,
            )
        # Match the lifecycle -> recovery -> connector order on other paths.
        _set_recovery_state(last_trigger=recovery_trigger)
        if not _wait_candidate_ready(candidate_pid, metrics_url):
            raise RuntimeError("candidate_not_ready")
        from vibe.connection_runtime import AvailabilityHandoff
        handoff = AvailabilityHandoff(_read_state() or {}, binary, compare=recovery_trigger == 'availability')
        candidate_snapshot = _candidate_average_snapshot(metrics_url, handoff=handoff)
        if _RECOVERY_CANCEL_EVENT.is_set():
            raise RuntimeError("route_optimization_cancelled")
        active_now = _state_connector("active") or {}
        active_now_pid = active_now.get("pid")
        comparison_snapshot = previous
        if not isinstance(active_now_pid, int) or not _is_cloudflared_pid(active_now_pid):
            recovery_trigger = "availability"
            comparison_snapshot = {**previous, "ha_connections": 0}
        elif tunnel_quality.route_unavailable(previous):
            # Reported connections are not evidence of service when no request succeeds.
            comparison_snapshot = {**previous, "ha_connections": 0}
        if candidate_snapshot is None or not tunnel_quality.candidate_is_better(
            comparison_snapshot,
            candidate_snapshot,
            trigger=recovery_trigger,
        ):
            handoff.decision(True)
            result_rtt = (candidate_snapshot or {}).get("rtt_ms")
            result_median = float(result_rtt["median"]) if isinstance(result_rtt, dict) and result_rtt.get("median") is not None else None
            _finish_recovery(
                trigger=recovery_trigger,
                manual=manual,
                result="no_improvement",
                previous_median=previous_median,
                result_median=result_median,
                previous_protocol=previous_protocol,
                result_protocol=(candidate_snapshot or {}).get("protocol"),
                previous_p95=previous_p95,
                previous_p99=previous_p99,
            )
            return

        result_rtt = candidate_snapshot.get("rtt_ms")
        result_median = float(result_rtt["median"]) if isinstance(result_rtt, dict) and result_rtt.get("median") is not None else None
        _set_recovery_state(state="draining")
        with _connector_lifecycle(), _CONNECTOR_LOCK:
            if _RECOVERY_CANCEL_EVENT.is_set() or not V2Config.load().remote_access.vibe_cloud.enabled:
                raise RuntimeError("route_optimization_cancelled")
            state = _read_state() or {}
            active = state.get("active") if isinstance(state.get("active"), dict) else {"pid": _read_pid()}
            old_pid = active.get("pid") if isinstance(active, dict) else None
            candidate = state.get("candidate")
            if not isinstance(candidate, dict) or candidate.get("pid") != candidate_pid:
                raise RuntimeError("candidate_state_changed")
            candidate_metrics_url = candidate.get("metrics_url")
            if candidate_metrics_url != metrics_url or not _connector_ready_now(
                candidate_pid,
                candidate_metrics_url,
            ):
                raise RuntimeError("candidate_no_longer_ready")
            keep = handoff.keep_original(state)
            if keep and _read_state() != state:
                raise RuntimeError('connector_state_changed')
            if _RECOVERY_CANCEL_EVENT.is_set():
                raise RuntimeError("route_optimization_cancelled")
            if keep:
                if state.get('draining') is not None:
                    raise RuntimeError('draining_connector_present')
                # Publish who is retiring before the first graceful stop, so
                # the monitor can finish reconciliation if that stop fails.
                state['candidate'] = None
                state['draining'] = candidate
                runtime.write_json(_state_path(), state)
                retiring_candidate = True
                _candidate_pid_path().unlink(missing_ok=True)
            else:
                connector_recovery.supersede(candidate)
                state["active"] = candidate
                state["candidate"] = None
                state["draining"] = active if isinstance(old_pid, int) and old_pid != candidate_pid else None
                state["pid"] = candidate_pid
                if tunnel_renewal.ENABLED:
                    tunnel_renewal.promoted(state)
                runtime.write_json(_state_path(), state)
                _pid_path().write_text(str(candidate_pid), encoding="utf-8")
                _candidate_pid_path().unlink(missing_ok=True)
                promoted = True
        handoff.decision(keep)
        if keep:
            # The original never left its slot. Do not publish the loser's
            # protocol, and do not carry the outage into the next evaluation.
            drained = _drain_tracked_connector(candidate)
            with _connector_lifecycle(), _CONNECTOR_LOCK:
                if not drained or _state_connector('draining') or _RECOVERY_CANCEL_EVENT.is_set():
                    raise RuntimeError('candidate_not_retired')
                if (_state_connector('active') or {}).get('pid') != old_pid or not _is_cloudflared_pid(old_pid):
                    raise RuntimeError('recovered_connector_exited')
                _QUALITY_EVALUATOR.reset_after_recovery()
            _finish_recovery(
                trigger=recovery_trigger, manual=manual, result="improved",
                previous_median=previous_median, result_median=tunnel_quality.rtt_stats([rtt for _, rtt in handoff.original.lines])['median'],
                previous_protocol=previous_protocol, result_protocol='quic',
                previous_p95=previous_p95, previous_p99=previous_p99,
            )
            return
        if route_down:
            # The previous transport failed; restarts must use the one just verified.
            verified_protocol = (
                requested_protocol
                if requested_protocol in {"quic", "http2"}
                else candidate_snapshot.get("protocol")
            )
            if verified_protocol in {"quic", "http2"}:
                _set_preferred_protocol(verified_protocol)
        if isinstance(old_pid, int) and old_pid != candidate_pid:
            old_pid_state = _cloudflared_pid_state(old_pid)
            if old_pid_state == "cloudflared":
                drained = runtime.stop_pid(old_pid, timeout=RECOVERY_DRAIN_SECONDS)
            else:
                drained = old_pid_state in {"dead", "other"}
            if drained:
                try:
                    with _connector_lifecycle(timeout=CLEANUP_LOCK_WAIT_SECONDS), _CONNECTOR_LOCK:
                        state = _read_state() or {}
                        draining = state.get("draining")
                        if isinstance(draining, dict) and draining.get("pid") == old_pid:
                            state["draining"] = None
                            runtime.write_json(_state_path(), state)
                except _ConnectorLifecycleBusy:
                    _log_stranded_records("draining", old_pid)
            else:
                logger.warning("Old Tunnel connector remains tracked after drain failed pid=%s", old_pid)
        _finish_recovery(
            trigger=recovery_trigger,
            manual=manual,
            result="improved",
            previous_median=previous_median,
            result_median=result_median,
            previous_protocol=previous_protocol,
            result_protocol=candidate_snapshot.get("protocol"),
            previous_p95=previous_p95,
            previous_p99=previous_p99,
        )
    except Exception as exc:
        if candidate_pid is None and isinstance(exc, RuntimeError) and exc.args == ('remote_access_busy',):
            # A renewal owns the lane, no trial started. Preserve attempt debt,
            # but pace automatic admission even if public service briefly recovers.
            with _RECOVERY_LOCK:
                _RECOVERY_ADMISSION_RETRY_AT = max(_RECOVERY_ADMISSION_RETRY_AT, time.time() + RECOVERY_ADMISSION_RETRY_SECONDS)
            _set_recovery_state(state='cooldown' if _recovery_payload().get('next_attempt_at') else 'idle')
            logger.info('Tunnel route optimization deferred: remote_access_busy')
            return
        if isinstance(exc, RuntimeError) and exc.args in (('binding_rejected',), ('reset_in_progress',)):
            logger.info("Tunnel route optimization deferred: %s", exc)
        else:
            logger.warning("Tunnel route optimization failed", exc_info=True)
        _finish_recovery(
            trigger=recovery_trigger,
            manual=manual,
            result="failed",
            previous_median=previous_median,
            result_median=None,
            previous_protocol=previous_protocol,
            result_protocol=None,
            previous_p95=previous_p95,
            previous_p99=previous_p99,
        )
    finally:
        try:
            # Refusal before spawn has no candidate of ours. Preserve any lane
            # we did not start, and tracked losers whose graceful stop failed.
            if candidate_pid is not None and not promoted and not retiring_candidate:
                _discard_candidate_connector(candidate_pid, expected_url=metrics_url)
        finally:
            with _RECOVERY_LOCK:
                if _RECOVERY_THREAD is recovery_thread:
                    _RECOVERY_THREAD = None


@dataclass
class _ConnectorRestartSchedule:
    """Backoff for restarting a requested connector that exited on its own."""

    delay_seconds: float = QUALITY_SAMPLE_SECONDS
    due_at: float | None = None
    attempts: int = 0


def _exited_connector_requested(config: V2Config | None) -> bool:
    """Whether ``start()`` requested a connector that is no longer running.

    ``stop()`` withdraws the request, so a connector the user stopped stays
    down. A candidate, draining connector, or tail rollback means route
    recovery owns the connector lane. Reads only connector state, so callers
    may hold ``_CONNECTOR_LOCK``.
    """

    return connector_requested() and _connector_can_start_in_monitor(config)


def _connector_can_start_in_monitor(config: V2Config | None) -> bool:
    if config is None or config.remote_access.provider != "vibe_cloud":
        return False
    cloud = config.remote_access.vibe_cloud
    if not cloud.enabled or not cloud.has_credential('tunnel_token'):
        return False
    from vibe.binding_health import connector_start_denial
    if connector_start_denial(config):
        return False
    return (
        _cloudflared_pid_state(_read_pid()) in {"dead", "other"}
        and _state_connector("candidate") is None
        and _state_connector("draining") is None
        and _pending_tail_rollback() is None
        and _read_pid_file(_candidate_pid_path()) is None
    )


def _restart_exited_connector(
    config: V2Config | None,
    schedule: _ConnectorRestartSchedule,
    now: float,
) -> bool:
    """Restart an exited connector once it has stayed down for the backoff delay.

    A connector that cannot connect at start, for example when the network is
    not up yet after a reboot, exits within seconds. The delay doubles after
    each attempt up to ``CONNECTOR_RESTART_MAX_DELAY_SECONDS``; the monitor
    resets it once a connector reports a ready connection. Returns whether a
    restart was attempted.
    """

    if connector_recovery.restoring_elsewhere() or not _exited_connector_requested(config):
        schedule.due_at = None
        return False
    if resolve_remote_access(config)[1].error:
        schedule.due_at = None
        schedule.delay_seconds = QUALITY_SAMPLE_SECONDS
        schedule.attempts = 0
        return False
    from vibe.connection_settings import journal
    with _RECOVERY_LOCK:
        recovery_owns_lane = _connector_lane_reserved_locked() or journal.owns_connector_lane()
    if recovery_owns_lane:
        schedule.due_at = None
        return False
    if schedule.due_at is None:
        schedule.due_at = now + schedule.delay_seconds
        return False
    if now < schedule.due_at:
        return False
    install_failure = _ensure_cloudflared_pin(config)
    # Lock order is L, then _RECOVERY_LOCK, then _CONNECTOR_LOCK. The lane check
    # above released both before L. Under L no stop or start in any process
    # interleaves, so the request check, spawn, and publish below are one step.
    try:
        with _connector_lifecycle(timeout=0), _CONNECTOR_LOCK:
            if connector_recovery.restoring_elsewhere() or not _exited_connector_requested(config):
                return False
            schedule.due_at = None
            schedule.attempts += 1
            schedule.delay_seconds = _connector_retry_delay(schedule.attempts + 1)
            logger.info("Starting requested tunnel connector")
            # Only explicit starts record the request and only stop() withdraws it.
            result = _start(None, record_request=False, install_failure=install_failure)
    except _ConnectorLifecycleBusy:
        return False  # another lifecycle change is in progress; retry next tick
    if not result.get("ok"):
        logger.warning("Tunnel connector restart failed: %s", result.get("error"))
    return True


def _sole_connector(active: dict) -> bool:
    """Never replace a line on ambiguous spare ownership, even malformed residue."""
    state = _read_state_file()
    if (state.get('pid') != active['pid'] or state.get('active') != active or any(state.get(k) is not None
            for k in ('candidate', 'draining', 'pending_tail_rollback'))):
        return False
    try:
        _candidate_pid_path().lstat()
    except FileNotFoundError:
        return True
    return False


def _retry_undelivered_connector(
    trial: connector_delivery.Trial, origin: tunnel_quality.RequestPathSample | None,
) -> bool:
    """Expire a first launch only after an eligible public delivery window."""
    from vibe import binding_cut, binding_health, connection_settings

    active = trial.active
    policy = active.get('network_policy')
    if (not isinstance(policy, dict) or policy.get('state') != 'applied'
            or trial.cancelled or trial.returned):
        return False
    try:
        reason = trial.retry_reason(origin)
        if not reason or not connector_comparison.available(policy['binary']):
            return False
        with _connector_lifecycle(timeout=0, required=True):
            if (not connector_policy.first_use() or connector_delivery.carrying(active)
                    or not connector_policy.owns_active(active)):
                return False
            with _RECOVERY_LOCK:
                if (_connector_lane_reserved_locked() or connection_settings.journal.owns_connector_lane()
                        or tunnel_renewal.lane_busy(unknown_is_busy=True)):
                    return False
            if not _sole_connector(active):
                return False
            with _CONNECTOR_LOCK:
                config = V2Config.load()
                pid = active['pid']
                binary = policy['binary']
                if (not connector_requested() or binding_cut.held() or binding_health.connector_start_denial(config)
                        or not config.remote_access.vibe_cloud.enabled or resolve_remote_access(config)[1].error
                        or _resolve_binary(config) != binary or not connector_policy.managed_macos(config, binary)
                        or _public_health_url(config) != trial.url
                        or _running_signature(pid) != _runtime_signature(config, binary)):
                    return False
                registered = reason == 'delivery'
                observed = connector_policy.registration(active)
                if observed is True:
                    trial.ever_registered = True
                if observed is not registered:
                    return False
                matches = connector_comparison.origin_matches(active, origin_service_for_pairing(config), trial.url)
                if matches is False or (registered and not matches):
                    return False
                if not network_interfaces(require_up=True)['interfaces'] or not trial.retry_reason(origin):
                    return False
                with connector_comparison.reservation(binary) as spend:
                    live = V2Config.load()
                    process = connector_comparison.matching_process(active)
                    observed = connector_policy.registration(active)
                    if observed is True:
                        trial.ever_registered = True
                    if (process is None or observed is not registered
                            or not connector_requested() or not connector_policy.first_use() or binding_cut.held()
                            or binding_health.connector_start_denial(live) or not live.remote_access.vibe_cloud.enabled
                            or _resolve_binary(live) != binary or _runtime_signature(live, binary) != _running_signature(pid)
                            or not network_interfaces(require_up=True)['interfaces']
                            or not trial.retry_reason(origin, retire=reason)
                            or not runtime.stop_pid(pid, timeout=8, process=process, on_signaled=spend)):
                        return False
                    if (_cloudflared_pid_state(pid) != 'dead' or _read_pid() != pid
                            or _state_connector('active') != active):
                        return True
                    # An already exited process can be reaped without a signal.
                    spend()
                    _pid_path().unlink()
                    _state_path().unlink()
                if connector_requested():
                    _start(config, record_request=False, comparison=reason)
                return True
    except _ConnectorLifecycleBusy:
        return False
    except Exception:
        logger.debug('Could not verify initial connector delivery')
        return False


def _quality_monitor_loop(
    interval_seconds: float,
    quality_path: Path,
    *,
    orphan_candidate_pending: bool = False,
) -> None:
    global _QUALITY_MONITOR_STARTED
    last_report_at = 0.0
    from vibe import binding_cut, binding_health, connection_runtime, connection_settings

    pin_window = connection_settings.PinFailureWindow()
    renewal = tunnel_renewal.Monitor() if tunnel_renewal.ENABLED else None
    previous_probe_tick = 0.0
    restart_schedule = _ConnectorRestartSchedule()
    delivery = connector_delivery.PublicProbe(REQUEST_PATH_PROBE_ATTEMPTS)
    request_probe = tunnel_quality.BackgroundRequestPathProbe(
        _public_probe_session, attempts=REQUEST_PATH_PROBE_ATTEMPTS, timeout=REQUEST_PATH_PROBE_TIMEOUT_SECONDS,
        window_session=delivery.window,
    )
    origin_probe = tunnel_quality.BackgroundOriginControl(_origin_probe_session, request_probe)
    origin_target = _OriginControlTarget()
    matched = tunnel_quality.MatchedRouteWindow()
    rejected = False
    try:
        while quality_path == _quality_state_path() and quality_path.parent.exists():
            started_at = time.monotonic()
            if orphan_candidate_pending:
                # Startup found the lifecycle lock busy; retry until it runs.
                orphan_candidate_pending = not _reconcile_orphan_candidate_when_free()
            _reconcile_connector_lifecycle()
            active_pid = _read_pid()
            running = _is_cloudflared_pid(active_pid)
            active = _state_connector("active") or {}
            metrics_url = active.get("metrics_url")
            candidate = _state_connector("candidate") or {}
            draining = _state_connector("draining") or {}
            connector_count = (
                1
                + int(_is_cloudflared_pid(candidate.get("pid")))
                + int(_is_cloudflared_pid(draining.get("pid")))
                if running
                else 0
            )
            sample = None
            if running and isinstance(metrics_url, str) and metrics_url:
                try:
                    sample = tunnel_quality.scrape_metrics(metrics_url)
                except Exception:
                    logger.debug("Tunnel metrics scrape failed", exc_info=True)
            try:
                loaded = V2Config.load()
            except Exception:
                loaded = None
            if renewal is not None:
                renewal.tick(loaded, active, sample)
            if sample is not None and sample.ready:
                restart_schedule = _ConnectorRestartSchedule()
            configured_protocol = _configured_protocol(loaded) if loaded is not None else "auto"
            effective_protocol = _effective_protocol(active, sample)
            _normalize_recovery_schedule(legacy=False, now=time.time())
            recovery_state = _recovery_payload().get("state")
            public_health_url = _public_health_url(loaded) if loaded is not None else None
            # The scheduled revision read owns rejection and re-admission. Keep
            # local samples and lifecycle cleanup running throughout the pause.
            if loaded is not None:
                paused = binding_health.rejected_at(loaded) is not None or binding_cut.held()
                if paused and not rejected:
                    logger.info('Tunnel recovery paused: binding_rejected')
                rejected = paused
            probe_allowed = (
                not rejected
                and running
                and public_health_url is not None
                and not _is_cloudflared_pid(candidate.get("pid"))
                and not _is_cloudflared_pid(draining.get("pid"))
                and _pending_tail_rollback() is None
                and recovery_state not in {"evaluating", "draining"}
            )
            registered = None
            if sample and sample.registered_connections is not None and sample.ready == (sample.registered_connections > 0):
                registered = sample.ready
            trial = delivery.arm(active, public_health_url if probe_allowed else None, registered=registered)
            if trial and not network_interfaces(require_up=True)['interfaces']:
                # Time with no usable link isn't a delivery window. On the
                # first tick back, send a question before considering a retry.
                delivery.arm({}, None)
                trial = None
            bind = (loaded.ui.setup_host, _effective_ui_port(loaded)) if loaded is not None else None
            context = (active.get("pid"), active.get("started_at"), metrics_url, effective_protocol, public_health_url, bind)
            if trial and _retry_undelivered_connector(trial, origin_probe.completed(context)):
                # Discard evidence about a generation that was just retired.
                delivery.arm({}, None)
                time.sleep(max(0.1, interval_seconds - (time.monotonic() - started_at)))
                continue
            tick = time.monotonic()
            request_path_sample = request_probe.poll(context, public_health_url if probe_allowed else None, window_start=tick)
            # On healthy routes one control suffices. Cover the full duration when a
            # public window fails, slows, or the configured policy suspects the route.
            suspect = (request_path_sample and (not all(request_path_sample.successes)
                                               or max(request_path_sample.latency_ms, default=0) >= 250))
            automatic = (not rejected and loaded is not None and loaded.remote_access.vibe_cloud.enabled
                         and _automatic_recovery_enabled(loaded))
            profile = _configured_optimization_profile(loaded) if automatic else 'balanced'
            cover = bool(trial or (probe_allowed and automatic and (
                suspect or _QUALITY_EVALUATOR.recovery_trigger(profile=profile))))
            def target(generation=context[:3], cfg=loaded, url=public_health_url, cover=cover):
                return origin_target.resolve(generation, cfg, url, cover)
            origin_sample = origin_probe.poll(context, target if probe_allowed else None, window_start=tick)
            matched.observe(context, request_path_sample, origin_sample, now=time.monotonic())
            try:
                # Pin rescue times confirmed registration loss, even while another
                # candidate owns the lane. Don't erase the timer's input on pause.
                connection_runtime.observe_pins(
                    pin_window, loaded, active=active, pid_state=_cloudflared_pid_state(active_pid),
                    sample=sample, interval_seconds=interval_seconds,
                    allow_trial=not rejected and (not running or tunnel_quality.fast_origin(origin_sample, time.monotonic())),
                )
            except _ConnectorLifecycleBusy:
                pass
            except Exception:
                logger.warning("Could not evaluate tunnel pin recovery", exc_info=True)
            if _restart_exited_connector(loaded, restart_schedule, started_at):
                # Never evaluate the generation we just replaced.
                time.sleep(max(0.1, interval_seconds - (time.monotonic() - started_at)))
                continue
            # poll() returns the preceding window. Bound freshness by its start,
            # not collection time (a machine can sleep between the two ticks).
            connection_runtime.observe_public_path(loaded, active, probe_allowed, request_path_sample, previous_probe_tick)
            previous_probe_tick = connection_settings.journal.clock()
            previous_snapshot = tunnel_quality_snapshot()
            snapshot = None
            try:
                # The active identity may have changed during either scrape or
                # public probes. Never attach its old protocol/sample to a new PID.
                with _connector_lifecycle(timeout=0):
                    if _observe_quality_context(
                        effective_protocol if sample is not None else None, sampled_connector=active,
                    ):
                        if request_path_sample is not None and any(request_path_sample.successes):
                            _clear_availability_cooldown(source="public_health_probe")
                        snapshot = _QUALITY_EVALUATOR.update(
                            sample,
                            connector_count=connector_count,
                            recovery=_recovery_payload(),
                            configured_protocol=configured_protocol,
                            effective_protocol=effective_protocol,
                            request_path_sample=request_path_sample,
                        )
                        if snapshot.get("state") == "healthy" and _QUALITY_EVALUATOR.healthy_samples >= 120:
                            with _RECOVERY_LOCK:
                                _RECOVERY_STATE.update(state="idle", next_attempt_at=None, attempt_count_window=0)
                            snapshot["recovery"] = _recovery_payload()
                        if not _persist_quality_snapshot(snapshot, expected_path=quality_path):
                            return
                        if automatic and tunnel_quality.fast_origin(origin_sample, time.monotonic()):
                            trigger, recovery_snapshot = _QUALITY_EVALUATOR.automatic_decision(snapshot, sample, matched, profile)
                            if trigger:
                                # Admission and generation check share this lifecycle lock. Don't
                                # substitute status()'s unpaired display window at reservation.
                                optimize_route(loaded, trigger=trigger, automatic_snapshot=recovery_snapshot)
            except _ConnectorLifecycleBusy:
                pass
            except OSError:
                logger.debug("Tunnel quality state path disappeared; stopping monitor", exc_info=True)
                return
            if snapshot is None:
                time.sleep(max(0.1, interval_seconds - (time.monotonic() - started_at)))
                continue
            if (
                previous_snapshot is not None
                and (previous_snapshot.get("state"), previous_snapshot.get("grade"))
                != (snapshot.get("state"), snapshot.get("grade"))
            ):
                _report_runtime_status_async(event="tunnel_quality_changed")
            now = time.monotonic()
            if now - last_report_at >= QUALITY_REPORT_SECONDS:
                _report_runtime_status_async(event="tunnel_quality")
                last_report_at = now
            time.sleep(max(0.1, interval_seconds - (time.monotonic() - started_at)))
    finally:
        if renewal is not None:
            renewal.close()
        # Invalidate any outstanding challenge now, even when the session
        # must defer close for a resolver that outlives the monitor.
        delivery.arm({}, None)
        origin_probe.close()
        request_probe.close()
        with _QUALITY_MONITOR_LOCK:
            _QUALITY_MONITOR_STARTED = False


def _recorded_connector_pid_is_newer(record: dict[str, Any], pid: int) -> bool:
    value = record.get('started_at')
    recorded = value if type(value) in (float, int) else _parse_timestamp(value)
    if recorded is None or not 0 < recorded <= _wall_clock_now():
        return False
    # The record is written just after launch; allow timestamp resolution and
    # small clock skew. Command access is not needed for either independent read.
    after = recorded + CONNECTOR_START_TIME_SLOP_SECONDS
    birth = runtime.process_create_time(pid)
    if birth is not None and birth > after:
        return True
    try:
        return psutil.boot_time() > after
    except (OSError, RuntimeError, psutil.Error):
        return False


def _unknown_connector_timed_out(slot: str, record: dict[str, Any], active_pid: int | None) -> bool:
    """Called under the lifecycle lock; keep the clock with this record."""
    active_gone = all(_cloudflared_pid_state(pid) in {'dead', 'other'} for pid in (active_pid, _read_pid()))
    since = record.get('unknown_since')
    now = _wall_clock_now()
    if not active_gone:
        if 'unknown_since' in record:
            record.pop('unknown_since')
            _replace_state_connector(slot, record)
        return False
    if type(since) not in (int, float) or not 0 < since <= now:
        _replace_state_connector(slot, {**record, 'unknown_since': now})
        logger.warning('Waiting to reconcile an unidentifiable %s Tunnel connector pid=%s', slot, record['pid'])
        return False
    return now - since >= UNKNOWN_CONNECTOR_TIMEOUT_SECONDS


def _reconcile_draining_connector() -> None:
    if not _state_connector("draining"):
        return
    with _connector_lifecycle(timeout=0):
        with _RECOVERY_LOCK:
            if _RECOVERY_THREAD is not None:
                return  # The worker owns its first, graceful drain.
        draining = _state_connector("draining")
        if not draining or not isinstance(draining.get("pid"), int):
            return
        draining_pid = int(draining["pid"])
        active = _state_connector("active") or {}
        if active.get("pid") == draining_pid:
            _replace_state_connector("draining", None)
            return
        draining_state = _cloudflared_pid_state(draining_pid)
        if draining_state == 'unknown' and not _recorded_connector_pid_is_newer(draining, draining_pid):
            if not _unknown_connector_timed_out('draining', draining, active.get('pid')):
                return
            logger.warning('Releasing unidentifiable draining Tunnel record without signalling pid=%s', draining_pid)
        if draining_state == "cloudflared" and not runtime.stop_pid(draining_pid, timeout=8):
            if 'unknown_since' in draining:
                draining.pop('unknown_since')
                _replace_state_connector('draining', draining)
            logger.warning("Could not stop draining Tunnel connector pid=%s", draining_pid)
            return
        _replace_state_connector("draining", None)


def _restore_tracked_rollback_connector(
    pending: dict[str, Any],
    draining: dict[str, Any],
) -> bool:
    rollback_pid = draining.get("pid")
    metrics_url = draining.get("metrics_url")
    if not isinstance(rollback_pid, int) or not isinstance(metrics_url, str):
        return False
    if draining.get("requested_protocol") != pending.get("previous_protocol"):
        return False
    if not _connector_ready_now(rollback_pid, metrics_url):
        return False
    with _connector_lifecycle(timeout=0), _CONNECTOR_LOCK:
        state = _read_state() or {}
        current_pending = state.get("pending_tail_rollback")
        active = state.get("active")
        current_draining = state.get("draining")
        if (
            current_pending != pending
            or not isinstance(active, dict)
            or active.get("pid") != pending.get("active_pid")
            or not isinstance(current_draining, dict)
            or current_draining != draining
            or _RECOVERY_CANCEL_EVENT.is_set()
        ):
            return False
        tracked = 'network_policy' in active or 'network_policy_target' in state or 'network_policy' in current_draining
        if tracked or (connector_policy.ENABLED and connector_policy.platform == 'darwin'):
            config = V2Config.load()
            binary = _resolve_binary(config)
            if not binary or (tracked and not connector_policy.ENABLED):
                return False
            if (tracked or connector_policy.managed_macos(config, binary)) and not connector_policy.rollback_allowed(
                state, _read_pid(), current_draining, _effective_ui_port(config), binary,
            ):
                return False
        connector_recovery.supersede(current_draining)
        state["active"] = current_draining
        state["draining"] = active
        state["pending_tail_rollback"] = None
        state["pid"] = rollback_pid
        if tunnel_renewal.ENABLED:
            tunnel_renewal.promoted(state)
        runtime.write_json(_state_path(), state)
        _pid_path().write_text(str(rollback_pid), encoding="utf-8")
    _drain_tracked_connector(active)
    return True


def _start_rollback_replacement(pending: dict[str, Any]) -> bool:
    candidate_pid: int | None = None
    promoted = False
    try:
        loaded = V2Config.load()
        cloud = loaded.remote_access.vibe_cloud
        binary = _resolve_binary(loaded)
        if (
            _RECOVERY_CANCEL_EVENT.is_set()
            or not cloud.enabled
            or not cloud.has_credential('tunnel_token')
            or not binary
        ):
            return False
        with _connector_lifecycle(timeout=0), _CONNECTOR_LOCK:
            active = _state_connector("active") or {}
            if (
                active.get("pid") != pending.get("active_pid")
                or _state_connector("draining") is not None
                or _state_connector("candidate") is not None
                or _RECOVERY_CANCEL_EVENT.is_set()
            ):
                return False
            candidate_pid, metrics_url = _start_candidate_connector(
                loaded,
                binary,
                str(pending["previous_protocol"]),
            )
        if not _wait_candidate_ready(candidate_pid, metrics_url):
            return False
        replaced = _promote_candidate_connector(candidate_pid)
        promoted = True
        _drain_tracked_connector(replaced)
        return True
    finally:
        if candidate_pid is not None and not promoted:
            _discard_candidate_connector(candidate_pid)


def _reconcile_pending_tail_rollback() -> None:
    with _RECOVERY_LOCK:
        if _RECOVERY_THREAD is not None:
            return
    state = _read_state() or {}
    raw_pending = state.get("pending_tail_rollback")
    pending = _pending_tail_rollback()
    if pending is None:
        if raw_pending is not None:
            with _connector_lifecycle(timeout=0), _CONNECTOR_LOCK:
                current = _read_state() or {}
                if current.get("pending_tail_rollback") == raw_pending:
                    current["pending_tail_rollback"] = None
                    runtime.write_json(_state_path(), current)
        return
    active = _state_connector("active") or {}
    if active.get("pid") != pending.get("active_pid"):
        _clear_pending_tail_rollback(force=True)
        return
    draining = _state_connector("draining")
    restored = isinstance(draining, dict) and _restore_tracked_rollback_connector(pending, draining)
    if not restored and isinstance(draining, dict):
        _reconcile_draining_connector()
        if _state_connector("draining") is not None:
            return
    if not restored:
        restored = _start_rollback_replacement(pending)
    if not restored:
        logger.warning(
            "Could not yet roll back unverified Tunnel route pid=%s",
            pending.get("active_pid"),
        )
        return
    previous_protocol = str(pending["previous_protocol"])
    _set_preferred_protocol(previous_protocol)
    _finish_reconciled_recovery("failed", result_protocol=previous_protocol)


def _reconcile_exited_candidate() -> None:
    """Release a candidate left behind when its cleanup couldn't take the lock.

    A settings change can be testing a live child outside the lock with no
    recovery thread. Unlike startup reconciliation, never stop or adopt it.
    """
    candidate = _state_connector('candidate')
    if not candidate or 'pin_attempt' in candidate:
        return
    pid = candidate.get('pid')
    if type(pid) is not int or pid <= 0 or _cloudflared_pid_state(pid) not in {'dead', 'other'}:
        return

    from vibe.connection_settings import journal
    with _connector_lifecycle(timeout=0, required=True), _RECOVERY_LOCK, _CONNECTOR_LOCK:
        if _RECOVERY_THREAD is not None or (tunnel_renewal.ENABLED and tunnel_renewal.lane_busy(unknown_is_busy=True)):
            return
        if journal.owns_connector_lane():
            return
        state = _read_state()
        if not state or state.get('candidate') != candidate or _cloudflared_pid_state(pid) not in {'dead', 'other'}:
            return
        path = _candidate_pid_path()
        if _read_pid_file(path) == pid:
            path.unlink(missing_ok=True)
        state['candidate'] = None
        runtime.write_json(_state_path(), state)


def _reconcile_connector_lifecycle() -> None:
    try:
        if connector_comparison.reconcile(_state_connector('active') or {}):
            return
        _reconcile_pending_tail_rollback()
        if _pending_tail_rollback() is None:
            _reconcile_draining_connector()
        # Only this step requires the shared lock even when opening it fails.
        _reconcile_exited_candidate()
    except _ConnectorLifecycleBusy:
        logger.debug("Tunnel connector lifecycle is busy; reconciling on a later tick")
    except Exception:
        logger.warning("Tunnel connector lifecycle reconciliation failed", exc_info=True)


def _finish_reconciled_recovery(
    result: str,
    *,
    result_protocol: str | None = None,
) -> None:
    recovery = _recovery_payload()
    previous_median = recovery.get("previous_median_rtt_ms")
    previous_protocol = recovery.get("previous_protocol")
    previous_p95 = recovery.get("previous_p95_ms")
    previous_p99 = recovery.get("previous_p99_ms")
    trigger = recovery.get("last_trigger")
    if trigger not in {"availability", "latency", "tail_latency", "errors", "manual"}:
        trigger = None
    _finish_recovery(
        trigger=trigger,
        result=result,
        previous_median=float(previous_median) if isinstance(previous_median, (int, float)) else None,
        result_median=None,
        previous_protocol=(
            str(previous_protocol) if previous_protocol in {"quic", "http2"} else None
        ),
        result_protocol=result_protocol,
        previous_p95=float(previous_p95) if isinstance(previous_p95, (int, float)) else None,
        previous_p99=float(previous_p99) if isinstance(previous_p99, (int, float)) else None,
    )


def _reconcile_orphan_candidate() -> bool:
    """Return False to retry when ownership or an unreadable PID remains unresolved."""

    with _connector_lifecycle(timeout=0):
        marker = _candidate_pid_path()
        recorded_pid = _read_pid_file(marker)
        candidate = _state_connector("candidate")
        if not candidate or not isinstance(candidate.get("pid"), int):
            if recorded_pid is None:
                return True
            candidate_pid = recorded_pid
            candidate = {"pid": candidate_pid}
            # A crash can leave only the PID file written at spawn.
            try:
                candidate['started_at'] = marker.stat().st_mtime
            except OSError:
                pass
        else:
            candidate_pid = int(candidate["pid"])
        candidate_state = _cloudflared_pid_state(candidate_pid)
        active = _state_connector("active") or {}
        active_pid = active.get("pid") if isinstance(active.get("pid"), int) else _read_pid()
        active_state = _cloudflared_pid_state(active_pid)

        if candidate.get('pin_attempt') and candidate_pid != active_pid:
            # A comparison replica is never a general recovery candidate. A
            # live pin worker owns its cleanup; on restart, retire (never adopt)
            # the orphan, using the same platform stop policy as handovers.
            from vibe.connection_settings import journal
            with config_file_lock():
                owned = journal.owns_pin_replica(V2Config.load(), candidate['pin_attempt'])
            if owned is None:
                return False  # preserve both slots; ordinary monitoring starts and retries next tick
            if owned:
                return True
            if candidate_state != 'unknown':
                _discard_candidate_connector(candidate_pid, grace_seconds=RECOVERY_DRAIN_SECONDS, expected_url=candidate['metrics_url'])
                return True

        if candidate_pid == active_pid:
            with _CONNECTOR_LOCK:
                state = _read_state() or {}
                if isinstance(state.get("candidate"), dict) and state["candidate"].get("pid") == candidate_pid:
                    state["candidate"] = None
                state["pid"] = candidate_pid
                runtime.write_json(_state_path(), state)
                _pid_path().write_text(str(candidate_pid), encoding="utf-8")
                _candidate_pid_path().unlink(missing_ok=True)
            _finish_reconciled_recovery("improved")
            return True

        if candidate_state == 'unknown':
            if not _recorded_connector_pid_is_newer(candidate, candidate_pid):
                if not _unknown_connector_timed_out('candidate', candidate, active_pid):
                    return False
                logger.warning('Releasing unidentifiable orphan Tunnel candidate without signalling pid=%s', candidate_pid)
            with _CONNECTOR_LOCK:
                if _state_connector('candidate') is not None:
                    _replace_state_connector('candidate', None)
                if recorded_pid == candidate_pid:
                    marker.unlink(missing_ok=True)
            if recorded_pid is not None and recorded_pid != candidate_pid:
                return False  # a different marker needs its own reconciliation
            _finish_reconciled_recovery('failed')
            return True

        if 'unknown_since' in candidate:
            candidate.pop('unknown_since')
            _replace_state_connector('candidate', candidate)
        if candidate_state == "cloudflared" and active_state != "cloudflared":
            if active_state == "unknown":
                logger.warning("Preserving orphan Tunnel candidate because active process identity is unknown")
                return True
            metrics_url = candidate.get("metrics_url")
            try:
                ready = isinstance(metrics_url, str) and tunnel_quality.local_get(
                    f"{metrics_url.rstrip('/')}/ready",
                    timeout=0.5,
                ).ok
            except requests.RequestException:
                ready = False
            if ready:
                with _CONNECTOR_LOCK:
                    state = _read_state() or {}
                    connector_recovery.supersede(candidate)
                    state["active"] = candidate
                    state["candidate"] = None
                    state["pid"] = candidate_pid
                    if tunnel_renewal.ENABLED:
                        tunnel_renewal.promoted(state)
                    runtime.write_json(_state_path(), state)
                    _pid_path().write_text(str(candidate_pid), encoding="utf-8")
                    _candidate_pid_path().unlink(missing_ok=True)
                _finish_reconciled_recovery("improved")
                return True
            if not runtime.stop_pid(candidate_pid, timeout=8):
                logger.warning("Could not stop unready orphan Tunnel candidate pid=%s", candidate_pid)
                return True

        if candidate_state == "cloudflared" and active_state == "cloudflared":
            if not runtime.stop_pid(candidate_pid, timeout=8):
                logger.warning("Could not stop orphan Tunnel candidate pid=%s", candidate_pid)
                return True

        with _CONNECTOR_LOCK:
            if _state_path().exists():
                _replace_state_connector("candidate", None)
            _candidate_pid_path().unlink(missing_ok=True)
        _finish_reconciled_recovery("failed")
        return True


def _reconcile_orphan_candidate_when_free(*, before_listen: bool = False) -> bool:
    """Run the startup orphan-candidate reconciliation; False to retry on a later tick.

    A candidate is spawned only under the lifecycle lock after recovery reserves
    the lane, so while this holds the lock with no recovery reserved, any
    recorded candidate is an orphan.
    """

    try:
        with _connector_lifecycle(timeout=0):
            with _RECOVERY_LOCK:
                recovery_running = _RECOVERY_THREAD is not None
            if recovery_running or (tunnel_renewal.ENABLED and tunnel_renewal.lane_busy()):
                return False
            if before_listen and (_state_connector('candidate') or {}).get('pin_attempt'):
                # A registered comparison may carry streams. Preserve the full
                # stop grace, but run it on a quality-monitor tick, never inline
                # on the UI startup thread.
                return False
            return _reconcile_orphan_candidate()
    except _ConnectorLifecycleBusy:
        return False


def _normalize_orphaned_recovery_state() -> None:
    recovery = _recovery_payload()
    if recovery.get("state") not in {"evaluating", "draining"}:
        return
    if (
        _state_connector("candidate") is not None
        or _state_connector("draining") is not None
        or _pending_tail_rollback() is not None
        or _read_pid_file(_candidate_pid_path()) is not None
    ):
        return
    _finish_reconciled_recovery("failed")


def start_tunnel_quality_monitor(interval_seconds: float = QUALITY_SAMPLE_SECONDS) -> bool:
    global _PREFERRED_PROTOCOL, _PREFERRED_PROTOCOL_RECORD, _QUALITY_EVALUATOR, _QUALITY_MONITOR_STARTED, _QUALITY_CONTEXT
    with _QUALITY_MONITOR_LOCK:
        if _QUALITY_MONITOR_STARTED:
            return True
        _QUALITY_EVALUATOR = tunnel_quality.QualityEvaluator()
        with _RECOVERY_LOCK:
            _RECOVERY_STATE.clear()
            _RECOVERY_STATE.update(tunnel_quality.empty_recovery())
            _QUALITY_CONTEXT = None
        with _QUALITY_HISTORY_LOCK:
            history_path = _quality_history_path()
            persisted = runtime.read_json(history_path)
            _PREFERRED_PROTOCOL = None
            _PREFERRED_PROTOCOL_RECORD = None
            if isinstance(persisted, dict) and persisted.get("schema_version") in {1, 2}:
                preferred = persisted.get("preferred_protocol")
                if preferred in {"quic", "http2"}:
                    now = _wall_clock_now()
                    recorded_at = _parse_timestamp(persisted.get("preferred_protocol_at"))
                    if recorded_at is None:
                        try:
                            recorded_at = history_path.stat().st_mtime
                        except OSError:
                            recorded_at = now
                    if not _preferred_protocol_expired(recorded_at, now=now):
                        _PREFERRED_PROTOCOL = str(preferred)
                        _PREFERRED_PROTOCOL_RECORD = (str(preferred), recorded_at)
        if isinstance(persisted, dict) and persisted.get("schema_version") in {1, 2}:
            evaluator_state = persisted.get("evaluator")
            if isinstance(evaluator_state, dict):
                _QUALITY_EVALUATOR.load_state(evaluator_state)
            with _RECOVERY_LOCK:
                recovery_state = persisted.get("recovery")
                if isinstance(recovery_state, dict):
                    _RECOVERY_STATE.update(
                        {key: recovery_state[key] for key in _RECOVERY_STATE if key in recovery_state}
                    )
                context = persisted.get("context")
                if isinstance(context, dict):
                    _QUALITY_CONTEXT = context
            _normalize_recovery_schedule(
                legacy=persisted.get("retry_policy_version") != RECOVERY_RETRY_POLICY_VERSION,
                now=time.time(),
            )
        orphan_candidate_pending = not _reconcile_orphan_candidate_when_free(before_listen=True)
        _reconcile_connector_lifecycle()
        _normalize_orphaned_recovery_state()
        quality_path = _quality_state_path()
        try:
            thread = threading.Thread(
                target=_quality_monitor_loop,
                args=(interval_seconds, quality_path),
                kwargs={"orphan_candidate_pending": orphan_candidate_pending},
                name="vibe-tunnel-quality-monitor",
                daemon=True,
            )
            _QUALITY_MONITOR_STARTED = True
            thread.start()
        except Exception:
            _QUALITY_MONITOR_STARTED = False
            return False
        return True


def start_runtime_monitoring(config: V2Config | None = None) -> bool:
    """Ensure UI-owned workers; report admission of the connector monitor, not connector health."""

    monitor_ready = start_tunnel_quality_monitor()
    start_status_heartbeat(config)
    start_authorization_revision_polling(config)
    from vibe.project_access_sync import start_project_access_sync

    start_project_access_sync(config)
    start_resource_acl_sync_polling(config)
    return monitor_ready


def _record_device_access_switch(config, enabled):
    """Activity is observational: a ledger failure cannot undo a connector transition."""
    try:
        _write_device_access_switch(config, enabled)
    except Exception:
        logger.warning("Could not record the remote access switch")


def _write_device_access_switch(config, enabled):
    from storage import device_activity
    from storage.db import get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import remote_device_sessions
    from sqlalchemy import select
    from vibe.ui_request_context import has_request_context

    config = config or V2Config.load()
    if not config.remote_access.vibe_cloud.is_runtime_paired():
        return
    binding = device_binding(config)
    device, subject = 'host', None
    ensure_sqlite_state()
    with get_cached_sqlite_engine().begin() as conn:
        if has_request_context():
            from vibe.ui_compat import g
            from vibe.ui_server import _is_direct_loopback_connection
            identity = getattr(g, 'remote_session_identity', None)
            if identity:
                subject = identity['sub']
                device = conn.scalar(select(remote_device_sessions.c.device_id).where(
                    remote_device_sessions.c.binding==binding, remote_device_sessions.c.subject==subject,
                    remote_device_sessions.c.session_id==identity['browser_session_id']))
                if not device:
                    return
            elif not _is_direct_loopback_connection():
                return
        device_activity.record(conn,kind='remoteAccessOn' if enabled else 'remoteAccessOff',
                               binding=binding,subject=subject,device=device,now=int(time.time()))


def _discard_invalid_pid_marker() -> None:
    """Under the lifecycle lock, distinguish a torn PID from a failed read."""
    path = _pid_path()
    try:
        text = path.read_text(encoding='utf-8')
    except (OSError, UnicodeError):
        return
    try:
        int(text.strip())
    except ValueError:
        # An interrupted write can leave an empty file. Never infer anything
        # about a process from it; the independent slot records still count.
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.warning('Could not remove invalid tunnel PID marker', exc_info=True)


def stop(config: V2Config | None = None, *, personal: connector_recovery.Personal | None = None) -> dict[str, Any]:
    """Stop the connector and withdraw the request that keeps one running."""

    from vibe import binding_admission as gate
    try:
        with _connector_lifecycle() as locked:
            if gate.reset_in_progress() and not gate.owns_reset_admission():
                return {'ok': False, 'error': 'reset_in_progress', 'status': 409}
            switch = connector_recovery.stopping(personal) if locked else None
            requested = _connector_requested_path().is_file()
            try:
                # A new-version Stop can arrive before the first UI startup.
                # Consume the legacy default first; never let startup undo it.
                _finish_intent_upgrade()
                _connector_requested_path().unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Could not withdraw the tunnel connector request", exc_info=True)
                result = _stop_connector(config)
                return {**result, "ok": False, "error": "remote_access_request_withdraw_failed", "detail": str(exc)}
            if locked:
                _discard_invalid_pid_marker()
            result = _stop_connector(config)
            if requested and result.get('ok'):
                _record_device_access_switch(config, False)
                if switch:
                    connector_recovery.stopped(switch)
            return result
    except _ConnectorLifecycleBusy:
        return {"ok": False, "error": "remote_access_busy", "stopped": False}


def _stop_withdrawn_connector(epoch: str, generation: str | None = None) -> None:
    """Recheck the observed pairing under the same lock as connector publication."""
    from vibe import binding_health
    from vibe.binding_admission import reset_in_progress

    if (_read_pid() is None and not _state_connector('candidate') and not _state_connector('draining')
            and _read_pid_file(_candidate_pid_path()) is None):
        return
    try:
        with _connector_lifecycle(timeout=0, required=True):
            config = V2Config.load()
            if (runtime.database_migration_in_progress() or reset_in_progress()
                    or not config.remote_access.vibe_cloud.enabled or binding_health.credential_scope(config) != (epoch, generation)
                    or binding_health.withdrawn_at_epoch(epoch, generation) is None):
                return
            journal, error = _read_pending_pairing_record()
            if error or (journal and not _issuer_replay_refused(journal)):
                return
            _stop_connector(config, withdrawn=True)
    except _ConnectorLifecycleBusy:
        return  # Retry on the next confirmed observation.


def stop_connector() -> dict[str, Any]:
    """Stop the process for shutdown, retaining the user's request and activity."""
    try:
        with _connector_lifecycle():
            return _stop_connector()
    except _ConnectorLifecycleBusy:
        return {"ok": False, "error": "remote_access_busy", "stopped": False}


def _stop_connector(
    config: V2Config | None = None, *, withdrawn: bool = False,
    identified: dict[int, psutil.Process] | None = None,
) -> dict[str, Any]:
    reason = 'Stopped tunnel connector: device registration withdrawn' if withdrawn else None

    def retire(pid):
        if identified is not None and pid in identified:
            return runtime.stop_pid(pid, timeout=8, process=identified[pid])
        return runtime.stop_pid(pid, timeout=8)

    try:
        config = config or V2Config.load()
    except Exception:
        config = None
    with _CONNECTOR_LOCK:
        _RECOVERY_CANCEL_EVENT.set()
        for connector_name in ("candidate", "draining"):
            connector = _state_connector(connector_name) or {}
            connector_pid = connector.get("pid")
            if withdrawn and connector_name == 'candidate' and not isinstance(connector_pid, int):
                connector_pid = _read_pid_file(_candidate_pid_path())
            connector_state = _cloudflared_pid_state(connector_pid)
            if connector_state == "unknown":
                result = {**status(config), "ok": False, "error": "cloudflared_process_unknown", "stopped": False}
                _report_runtime_status_async(config, event="stop_failed", last_error="cloudflared_process_unknown")
                return result
            if connector_state == "cloudflared" and not retire(connector_pid):
                result = {**status(config), "ok": False, "error": "cloudflared_stop_failed", "stopped": False}
                _report_runtime_status_async(config, event="stop_failed", last_error="cloudflared_stop_failed")
                return result
            if connector_state == 'cloudflared' and reason:
                logger.info(reason)
                reason = None  # Only one line even if several slots were running.
            if _state_path().exists():
                _replace_state_connector(connector_name, None)
            if connector_name == "candidate":
                _candidate_pid_path().unlink(missing_ok=True)
        pid = _read_pid()
        pid_state = _cloudflared_pid_state(pid)
        if pid is not None and pid_state == "unknown":
            result = {**status(config), "ok": False, "error": "cloudflared_process_unknown", "stopped": False}
            _report_runtime_status_async(config, event="stop_failed", last_error="cloudflared_process_unknown")
            return result
        active = _state_connector('active') or {}
        if pid is not None and pid_state in {"dead", "other"}:
            if active.get('pid') == pid:
                connector_comparison.before_stop(active, exited=True)
            _pid_path().unlink(missing_ok=True)
            _state_path().unlink(missing_ok=True)
            return {**status(config), "ok": True, "stopped": False, "stale_pid": True}
        if connector_comparison.pending(active):
            try:
                process = connector_comparison.matching_process(active)
            except Exception:
                process = None
            if process is None or pid != active.get('pid'):
                _report_runtime_status_async(config, event='stop_failed', last_error='cloudflared_process_unknown')
                return {**status(config), 'ok': False, 'error': 'cloudflared_process_unknown', 'stopped': False}
            connector_comparison.before_stop(active, exited=False)
            stopped = runtime.stop_pid(pid, timeout=8, process=process)
        else:
            stopped = retire(pid) if pid is not None else False
        if stopped:
            post_stop_state = _cloudflared_pid_state(pid)
            if post_stop_state in {"cloudflared", "unknown"}:
                result = {**status(config), "ok": False, "error": "cloudflared_stop_failed", "stopped": False}
                _report_runtime_status_async(config, event="stop_failed", last_error="cloudflared_stop_failed")
                return result
            if reason:
                logger.info(reason)
            _pid_path().unlink(missing_ok=True)
            _state_path().unlink(missing_ok=True)
        if pid is not None and not stopped and _is_cloudflared_pid(pid):
            result = {**status(config), "ok": False, "error": "cloudflared_stop_failed", "stopped": False}
            _report_runtime_status_async(config, event="stop_failed", last_error="cloudflared_stop_failed")
            return result
        result = {**status(config), "ok": True, "stopped": stopped}
        _report_runtime_status_async(config, event="stop")
        return result


def rotate_session_secret(config: V2Config) -> None:
    """Rotate the cloud session secret through the cross-process write
    transaction (#1458) so the rotation cannot revert a concurrent
    Settings save, and mirror the new secret onto the caller's live
    config object."""
    from vibe.system_secrets import SystemSecretStore

    store = SystemSecretStore()
    held = config.remote_access.vibe_cloud
    if not held.has_sealed_credentials():
        live = V2Config.load().remote_access.vibe_cloud
        if (live.has_sealed_credentials() and live.instance_id == held.instance_id
                and resolve_remote_access(live)[0].session_secret == held.session_secret):
            config.remote_access.vibe_cloud = live  # The move came between the caller's save and now.
    key = 'sys.remote.vibe_cloud.default.session_secret'
    new_secret = secrets.token_urlsafe(32)
    # Rotation must not turn an unmigrated binding into a one-field cutover.
    sealed = config.remote_access.vibe_cloud.has_sealed_credentials()
    prepared = store.prepare_live({key: new_secret}) if sealed else {}
    with config_file_lock():
        cfg = V2Config.load()
        cloud = cfg.remote_access.vibe_cloud
        if (cloud.has_sealed_credentials() != sealed or cloud.instance_id != config.remote_access.vibe_cloud.instance_id
                or cloud.session_secret_generation != config.remote_access.vibe_cloud.session_secret_generation
                or cloud.session_secret != config.remote_access.vibe_cloud.session_secret):
            raise ValueError('local_binding_changed')
        if cloud.session_secret_ref and store.allow_remote_access_sealing and not prepared.get(key):
            raise ValueError('Cannot replace a stored credential without a compatible custody provider')
        # Off-release rotation explicitly replaces the old credential. Retire
        # its sidecars and envelope in the same transaction as the new value.
        with store.publishing(cfg, cfg, prepared or {key: None}):
            if not prepared:
                cloud.session_secret = new_secret
            cfg.save()
        for suffix in ('', '_ref', '_generation', '_masked'):
            name = 'session_secret' + suffix
            setattr(config.remote_access.vibe_cloud, name, getattr(cloud, name))


def start(config: V2Config | None = None, *, personal: connector_recovery.Personal | None = None) -> dict[str, Any]:
    """Start the connector and record the request that keeps one running."""

    nonce = connector_recovery.pending_on() if personal else None
    try:
        loaded = config or V2Config.load()
    except Exception:
        loaded = None
    from vibe.binding_admission import reset_in_progress
    if reset_in_progress():
        return {'ok': False, 'error': 'reset_in_progress', 'status': 409}
    install_failure = _ensure_cloudflared_pin(loaded)
    try:
        with _connector_lifecycle() as locked:
            if reset_in_progress():
                return {'ok': False, 'error': 'reset_in_progress', 'status': 409}
            requested = _connector_requested_path().is_file()
            switch = connector_recovery.starting(nonce, personal) if locked else None
            result = _start(loaded or config, record_request=True, install_failure=install_failure,
                            **({'switch': switch} if switch else {}))
            if result.get('ok') and not requested and _connector_requested_path().is_file():
                _record_device_access_switch(loaded or config, True)
            return result
    except _ConnectorLifecycleBusy:
        return {"ok": False, "error": "remote_access_busy", "started": False}


def _ensure_cloudflared_pin(config: V2Config | None) -> dict[str, Any] | None:
    """Install a missing packaged pin before the lifecycle lock; return the failure, if any.

    The lock is held only around short check, spawn, and publish sections, so
    _start() never downloads. After a failure _start() still uses whatever
    _resolve_binary() finds, so a running tunnel keeps its binary.
    """

    from vibe.binding_health import connector_start_denial

    cloud = config.remote_access.vibe_cloud if config is not None else None
    if cloud is None or not cloud.enabled or not cloud.has_credential('tunnel_token') or connector_start_denial(config) or resolve_remote_access(config)[1].error:
        return None
    if not _cloudflared_pin_needed(config):
        return None
    # The installer writes one fixed temporary path, so concurrent starts share one download.
    with _CLOUDFLARED_DOWNLOAD_LOCK:
        if not _cloudflared_pin_needed(config):
            return None
        result = install_cloudflared()
    return None if result.get("ok") else result


def _start(
    config: V2Config | None,
    *,
    record_request: bool,
    install_failure: dict[str, Any] | None = None,
    comparison: str | None = None,
    switch: connector_recovery.Switch | None = None,
    restoring: str | None = None,
) -> dict[str, Any]:
    """Start the connector; callers hold the connector lifecycle lock."""

    fallback_config = config
    if fallback_config is None:
        try:
            fallback_config = V2Config.load()
        except Exception as exc:
            return {"ok": False, "error": "remote_access_config_load_failed", "detail": str(exc), "started": False}
    # Only an explicit stop() withdraws the request, so the automatic restart
    # (record_request=False) cleans up without it and the monitor keeps retrying.
    halt = stop if record_request else _stop_connector
    with _CONNECTOR_LOCK:
        try:
            config = V2Config.load()
        except Exception as exc:
            stop_result = halt(fallback_config)
            return {**stop_result, "ok": False, "error": "remote_access_config_load_failed", "detail": str(exc)}
        cloud = config.remote_access.vibe_cloud
        if not cloud.enabled:
            stop_result = halt(config)
            return {**stop_result, "ok": False, "error": "remote_access_disabled"}
        cloud, custody = resolve_remote_access(config)
        if not custody.error and not cloud.tunnel_token:
            # Unreachable from the restart, whose request check requires a token.
            stop_result = halt(config)
            return {**stop_result, "ok": False, "error": "missing_tunnel_token"}
        from vibe.binding_admission import reset_in_progress
        if reset_in_progress():
            return {'ok': False, 'error': 'reset_in_progress', 'started': False}
        if record_request:
            try:
                _connector_requested_path().parent.mkdir(parents=True, exist_ok=True)
                # Reaffirming an existing request is not a stop/start: keep the
                # inode and mtime used to fence pending connector ownership.
                if not _connector_requested_path().is_file():
                    _connector_requested_path().touch()
            except OSError:
                # The connector still starts; without the request the monitor
                # just does not restart it if it exits.
                logger.warning("Could not record the tunnel connector request", exc_info=True)
        if custody.error:
            return {'ok': False, 'error': custody.error, 'reason': custody.reason, 'started': False, 'status': 503}
        from vibe.binding_health import rejected_at
        if rejected_at(config) is not None:
            return {"ok": False, "error": "binding_rejected", "started": False}
        if connector_recovery.restoring_elsewhere(restoring):
            return {'ok': False, 'error': 'remote_access_busy', 'started': False}
        binary = _resolve_binary(config)
        if not binary:
            # Callers download before taking the lifecycle lock; a request recorded
            # above lets the monitor retry the download later.
            failure = install_failure or {
                "ok": False,
                "error": "cloudflared_install_failed",
                "detail": "cloudflared is not installed",
            }
            _report_runtime_status_async(config, event="start_failed", last_error=str(failure.get("error")))
            return {**status(config), **failure}
        active = _state_connector('active') or {}
        comparing = connector_comparison.reconcile(active, restart=False)
        current = status(config)
        if comparing:
            try:
                running = _running_signature(active['pid']) if current.get('running') else None
                if running is not None and connector_comparison.matching_process(active) is not None:
                    if running == _runtime_signature(config, binary):
                        return {**current, 'ok': True, 'started': False}
                    # A new pairing need not wait for the old comparison. Its
                    # worker can only act on the old, still-pending publication.
                    with _connector_lifecycle(timeout=0, required=True):
                        if _sole_connector(active):
                            comparing = not connector_comparison.withdraw(active, restart=False)
            except Exception:
                pass  # The active trial still owns the lane until reconciliation.
            if comparing:
                return {**current, 'ok': False, 'error': 'remote_access_busy', 'started': False}
            current = status(config)
        if current.get("pid_state") == "unknown":
            _report_runtime_status_async(config, event="start_failed", last_error="cloudflared_process_unknown")
            return {**current, "ok": False, "error": "cloudflared_process_unknown", "started": False}
        if current.get("running"):
            running_sig = _running_signature(current.get("pid"))
            desired_sig = _runtime_signature(config, binary)
            from vibe.connection_runtime import keep_temporary_connector
            retry_policy = restoring and connector_recovery.rescued(active)
            if (not retry_policy and (running_sig == desired_sig or keep_temporary_connector(config, binary, running_sig)
                 or (tunnel_renewal.ENABLED and tunnel_renewal.keep_running(
                     config, running_sig, desired_sig, explicit=record_request)))
                    and _running_connector_has_metrics(current.get("pid"))):
                _retire_legacy_cloudflared(config, binary)
                _report_runtime_status_async(config, event="start")
                return {**current, "ok": True, "started": False}
        ordinary_build = not connector_policy.ENABLED and connector_policy.platform == 'darwin'
        if current.get('running') or (ordinary_build and current.get('connector_presence') != 'stopped'):
            if ordinary_build:
                identified = connector_policy.retiring_processes()
                if identified is None:
                    return {**current, 'ok': False, 'error': 'cloudflared_process_unknown', 'started': False}
                stop_result = _stop_connector(config, identified=identified)
            else:
                stop_result = _stop_connector(config)
            if stop_result.get("ok") is False or stop_result.get("running"):
                return {
                    **stop_result,
                    "ok": False,
                    "error": stop_result.get("error") or "cloudflared_stop_failed",
                    "restarted": False,
                }
        requested_protocol = _initial_connector_protocol(config)
        require_policy = False

        def spawn_connector(protocol: str) -> tuple[int, str, dict[str, Any]]:
            _clear_cloudflared_logs()
            metrics_url = _allocate_metrics_url()

            def publish(pid, policy):
                nonlocal require_policy, requested_protocol
                # Switching transport after a readiness timeout may not remove confinement.
                require_policy = policy is not None and policy['state'] == 'applied'
                if policy and policy['state'] == 'unprotected' and _configured_protocol(config) == 'auto':
                    requested_protocol = 'auto'
                return _write_state(pid, config, binary, metrics_url, requested_protocol=requested_protocol, network_policy=policy)

            pid = _spawn_connector(
                config, protocol, _connector_command(binary, metrics_url), publish=publish, require_policy=require_policy,
                comparison=comparison, switch=switch, restoring=restoring,
            )
            time.sleep(0.2)
            return pid, metrics_url, status(config)

        try:
            pid, metrics_url, current = spawn_connector(requested_protocol)
            preferred_needs_fallback = (
                _configured_protocol(config) == "auto"
                and requested_protocol in {"quic", "http2"}
                and not _wait_connector_ready(
                    pid,
                    metrics_url,
                    timeout_seconds=START_PREFERRED_READY_TIMEOUT_SECONDS,
                )
            )
            active = _state_connector('active') or {}
            serving_now = connector_policy.registration(active) if preferred_needs_fallback and active.get('pid') == pid else None
            if preferred_needs_fallback and serving_now is not True and not connector_delivery.carrying(active):
                preferred_state = _cloudflared_pid_state(pid)
                if preferred_state == "unknown":
                    _report_runtime_status_async(
                        config,
                        event="start_failed",
                        last_error="cloudflared_process_unknown",
                    )
                    return {
                        **current,
                        "ok": False,
                        "error": "cloudflared_process_unknown",
                        "started": False,
                    }
                if preferred_state == "cloudflared" and not runtime.stop_pid(pid, timeout=8):
                    _report_runtime_status_async(
                        config,
                        event="start_failed",
                        last_error="cloudflared_stop_failed",
                    )
                    return {
                        **status(config),
                        "ok": False,
                        "error": "cloudflared_stop_failed",
                        "started": False,
                    }
                _pid_path().unlink(missing_ok=True)
                _state_path().unlink(missing_ok=True)
                try:
                    _set_preferred_protocol(None)
                except OSError:
                    logger.debug("Could not clear unready preferred protocol", exc_info=True)
                requested_protocol = "auto"
                pid, metrics_url, current = spawn_connector(requested_protocol)
        except Exception as exc:
            _report_runtime_status_async(config, event="start_failed", last_error="cloudflared_spawn_failed")
            return {**status(config), "ok": False, "error": "cloudflared_spawn_failed", "detail": str(exc)}
        if not current.get("running"):
            _report_runtime_status_async(config, event="start_failed", last_error="cloudflared_exited")
            return {**current, "ok": False, "error": "cloudflared_exited"}
        result = {**current, "ok": True, "started": True, "pid": pid}
        _retire_legacy_cloudflared(config, binary)
        _report_runtime_status_async(config, event="start")
        return result


def restore_connector() -> dict[str, Any]:
    """Restore saved intent at UI startup without recording a user's switch."""
    request = _connector_requested_path()
    restore = None
    try:
        with _connector_lifecycle():
            config = V2Config.load()
            cloud = config.remote_access.vibe_cloud
            enabled = config.remote_access.provider == "vibe_cloud" and cloud.enabled
            if not _intent_marker().is_file():
                # Old shutdown removed a request even when access was on. Adopt
                # enabled once; publish the request before marking it adopted so
                # an interrupted migration can safely repeat without a false Off.
                if enabled and not request.is_file():
                    request.parent.mkdir(parents=True, exist_ok=True)
                    request.touch(exist_ok=False)
                _finish_intent_upgrade()
            if not enabled or not request.is_file():
                return _stop_connector(config)
            restore = connector_recovery.reserve_restore()
        if tunnel_renewal.ENABLED:
            tunnel_renewal.wait_before_restore()
        # Downloads must not hold the lifecycle lock. An explicit Stop can win
        # in between, so check the request again in the same lock as the spawn.
        install_failure = _ensure_cloudflared_pin(config)
        with _connector_lifecycle():
            if not request.is_file():
                return {"ok": True, "started": False}
            current = connector_recovery.restore_target()
            if current and current != restore:
                # A newer rescue owns its own lifetime, even if it has already
                # delivered and exited. An older waiter cannot spend its receipt.
                return {**status(config), 'started': False}
            if current:
                return _start(config, record_request=False, install_failure=install_failure, restoring=current)
            return _start(config, record_request=False, install_failure=install_failure)
    except _ConnectorLifecycleBusy:
        return {"ok": False, "error": "remote_access_busy", "started": False}
    except OSError as exc:
        return {"ok": False, "error": "remote_access_intent_restore_failed", "detail": str(exc)}
    finally:
        if restore:
            connector_recovery.release_restore(restore)


def reconcile(config: V2Config | None = None) -> dict[str, Any]:
    config = config or V2Config.load()
    if config.remote_access.provider == "vibe_cloud" and config.remote_access.vibe_cloud.enabled:
        return start(config)
    return stop(config)


def _json_request(
    url: str,
    payload: dict[str, Any],
    timeout: float = 20.0,
    headers: dict[str, str] | None = None,
    connection_target: _ValidatedPairingBackend | None = None,
) -> dict[str, Any]:
    if connection_target is not None:
        return _json_request_to_validated_backend(url, payload, connection_target, timeout=timeout, headers=headers)
    try:
        request_headers = {
            "Accept": "application/json",
            "User-Agent": "avibe/dev",
        }
        if headers:
            request_headers.update(headers)
        response = requests.post(
            url,
            json=payload,
            headers=request_headers,
            timeout=timeout,
            allow_redirects=False,
        )
        if 300 <= response.status_code < 400:
            raise BackendRequestError(response.status_code, {"error": "backend_http_redirect_blocked"})
        response.raise_for_status()
        return response.json()
    except requests.HTTPError as exc:
        response = exc.response
        try:
            parsed = response.json() if response is not None else {}
        except ValueError:
            parsed = {}
        if not isinstance(parsed, dict):
            parsed = {}
        parsed.setdefault("error", "backend_http_error")
        if response is not None and response.text and "detail" not in parsed:
            parsed["detail"] = response.text
        status = response.status_code if response is not None else 0
        raise BackendRequestError(status, parsed) from exc
    except requests.RequestException as exc:
        raise RuntimeError(str(exc)) from exc


def _json_request_to_validated_backend(
    url: str,
    payload: dict[str, Any],
    connection_target: _ValidatedPairingBackend,
    *,
    timeout: float,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    parsed = urllib.parse.urlsplit(url)
    target_port = parsed.port or 443
    target_hostname = (parsed.hostname or "").rstrip(".").lower()
    if parsed.scheme.lower() != "https" or target_hostname != connection_target.hostname or target_port != connection_target.port:
        raise RuntimeError("validated backend target mismatch")

    request_headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Host": connection_target.host_header,
        "User-Agent": "avibe/dev",
    }
    if headers:
        request_headers.update(headers)
    request_headers["Host"] = connection_target.host_header

    request_path = urllib.parse.urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
    body = json.dumps(payload).encode("utf-8")
    proxy_url = _validated_backend_proxy_url(url)
    if connection_target.requires_proxy and not proxy_url:
        raise RuntimeError("pairing_backend_proxy_required")
    last_network_error: Exception | None = None
    for connection in _validated_backend_connections(connection_target, timeout, proxy_url):
        try:
            connection.connect()
        except (OSError, http.client.HTTPException) as exc:
            connection.close()
            last_network_error = exc
            continue  # Nothing has gone out yet, so the next address may be asked.
        try:
            connection.request("POST", request_path, body=body, headers=request_headers)
            response = connection.getresponse()
            response_body = response.read()
            if 300 <= response.status < 400:
                raise BackendRequestError(response.status, {"error": "backend_http_redirect_blocked"})
            if response.status >= 400:
                raise BackendRequestError(response.status, _backend_error_payload(response_body))
            try:
                parsed_response = json.loads(response_body.decode("utf-8"), object_pairs_hook=_unique_pairing_object)
            except (UnicodeDecodeError, ValueError, RecursionError):
                raise _CompletedInvalidBackendReply("backend returned invalid JSON") from None
            if not isinstance(parsed_response, dict):
                raise _CompletedInvalidBackendReply("backend returned non-object JSON")
            return parsed_response
        except (OSError, http.client.HTTPException) as exc:
            # It may have been heard, and done: a pairing key is used up by the first time. Nobody is asked a second time.
            raise RuntimeError(str(exc)) from exc
        finally:
            connection.close()
    if last_network_error is not None:
        raise RuntimeError(str(last_network_error)) from last_network_error
    raise RuntimeError("validated backend has no addresses")


def _validated_backend_proxy_url(url: str) -> str | None:
    proxies = requests.utils.get_environ_proxies(url)
    proxy_url = requests.utils.select_proxy(url, proxies)
    if not proxy_url:
        return None
    parsed = urllib.parse.urlsplit(proxy_url)
    if parsed.scheme.lower() not in {"http", "https", *_SOCKS_SCHEMES} or not parsed.hostname:
        raise RuntimeError("unsupported_https_proxy_scheme")
    return proxy_url


def _validated_backend_connections(target: _ValidatedPairingBackend, timeout: float, proxy_url: str | None):
    """Only validated addresses, using the approved proxy and certificate policy. Caller closes each candidate."""
    for host in target.connect_hosts:
        yield _validated_backend_connection(host, target, timeout, proxy_url)


def _validated_backend_connection(
    connect_host: str,
    connection_target: _ValidatedPairingBackend,
    timeout: float,
    proxy_url: str | None,
) -> http.client.HTTPConnection:
    context = _validated_backend_ssl_context()
    if proxy_url:
        proxy = urllib.parse.urlsplit(proxy_url)
        proxy_scheme = proxy.scheme.lower()
        if proxy_scheme in _SOCKS_SCHEMES and proxy.hostname:
            return _PinnedHTTPSSocksConnection(
                connect_host,
                connection_target.port,
                proxy_url=proxy._replace(scheme=_SOCKS_SCHEMES[proxy_scheme], netloc=proxy.netloc if proxy.port else f"{proxy.netloc}:1080").geturl(),
                server_hostname=connection_target.hostname,
                timeout=timeout,
                context=context,
            )
        if proxy_scheme not in {"http", "https"} or not proxy.hostname:
            raise RuntimeError("unsupported_https_proxy_scheme")
        return _PinnedHTTPSProxyConnection(
            proxy.hostname,
            proxy.port or (443 if proxy_scheme == "https" else 80),
            proxy_scheme=proxy_scheme,
            connect_host=connect_host,
            connect_port=connection_target.port,
            server_hostname=connection_target.hostname,
            proxy_headers=_proxy_tunnel_headers(proxy),
            timeout=timeout,
            context=context,
            proxy_context=_validated_backend_ssl_context(),
        )
    return _PinnedHTTPSConnection(
        connect_host,
        connection_target.port,
        server_hostname=connection_target.hostname,
        timeout=timeout,
        context=context,
    )


def _validated_backend_ssl_context() -> ssl.SSLContext:
    ca_bundle = os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get("CURL_CA_BUNDLE") or requests.certs.where()
    if ca_bundle:
        if Path(ca_bundle).is_dir():
            return ssl.create_default_context(capath=ca_bundle)
        return ssl.create_default_context(cafile=ca_bundle)
    return ssl.create_default_context()


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, *, server_hostname: str, **kwargs: Any) -> None:
        super().__init__(host, port=port, **kwargs)
        self._validated_server_hostname = server_hostname

    def connect(self) -> None:
        http.client.HTTPConnection.connect(self)
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self._validated_server_hostname)


#: As they are written in an environment, and as python-socks knows them. The proxy resolves a name in any case.
_SOCKS_SCHEMES = {"socks4": "socks4", "socks4a": "socks4", "socks5": "socks5", "socks5h": "socks5"}


class _PinnedHTTPSSocksConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, *, proxy_url: str, server_hostname: str, **kwargs: Any) -> None:
        super().__init__(host, port=port, **kwargs)
        self._proxy_url = proxy_url
        self._validated_server_hostname = server_hostname

    def connect(self) -> None:
        from python_socks.sync import Proxy

        try:
            self.sock = Proxy.from_url(self._proxy_url, rdns=True).connect(self.host, self.port, timeout=self.timeout)
        except Exception:
            raise OSError("socks_proxy_unavailable") from None  # Its own words may hold who the proxy knows us as.
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self._validated_server_hostname)


class _PinnedHTTPSProxyConnection(http.client.HTTPConnection):
    def __init__(
        self,
        proxy_host: str,
        proxy_port: int,
        *,
        proxy_scheme: str,
        connect_host: str,
        connect_port: int,
        server_hostname: str,
        proxy_headers: dict[str, str] | None,
        **kwargs: Any,
    ) -> None:
        context = kwargs.pop("context")
        proxy_context = kwargs.pop("proxy_context", None)
        super().__init__(proxy_host, port=proxy_port, **kwargs)
        self._context = context
        self._proxy_context = proxy_context or ssl.create_default_context()
        self._proxy_scheme = proxy_scheme
        self._validated_server_hostname = server_hostname
        self.set_tunnel(connect_host, connect_port, headers=proxy_headers)

    def connect(self) -> None:
        self.sock = self._create_connection((self.host, self.port), self.timeout, self.source_address)
        try:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        if self._proxy_scheme == "https":
            self.sock = self._proxy_context.wrap_socket(self.sock, server_hostname=self.host)
        if self._tunnel_host:
            self._tunnel()
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self._validated_server_hostname)


def _proxy_tunnel_headers(proxy: urllib.parse.SplitResult) -> dict[str, str]:
    headers: dict[str, str] = {}
    if proxy.username is not None:
        username = urllib.parse.unquote(proxy.username)
        password = urllib.parse.unquote(proxy.password or "")
        token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
        headers["Proxy-Authorization"] = f"Basic {token}"
    return headers


def _unique_pairing_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("ambiguous pairing response")
    return result


def _backend_error_payload(response_body: bytes) -> dict[str, Any]:
    try:
        # Duplicate keys are not a definitive issuer error (in particular, not
        # the exact expired/unconsumed proof used by a released Desktop).
        parsed = json.loads(response_body.decode("utf-8"), object_pairs_hook=_unique_pairing_object) if response_body else {}
    except (UnicodeDecodeError, ValueError, RecursionError):
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    parsed.setdefault("error", "backend_http_error")
    if response_body and "detail" not in parsed:
        try:
            parsed["detail"] = response_body.decode("utf-8")
        except UnicodeDecodeError:
            parsed["detail"] = response_body.decode("utf-8", errors="replace")
    return parsed


def _normalize_pairing_backend_url(raw_backend_url: str) -> tuple[_ValidatedPairingBackend | None, str | None]:
    raw_value = (raw_backend_url or "https://avibe.bot").strip()
    try:
        parsed = urllib.parse.urlsplit(raw_value)
    except ValueError:
        return None, "invalid_pairing_backend_url"
    if parsed.scheme.lower() != "https" or not parsed.hostname or parsed.username or parsed.password:
        return None, "invalid_pairing_backend_url"
    if parsed.query or parsed.fragment:
        return None, "invalid_pairing_backend_url"

    try:
        port = parsed.port or 443
    except ValueError:
        return None, "invalid_pairing_backend_url"

    hostname = parsed.hostname.rstrip(".").lower()
    try:
        normalized_hostname = hostname.encode("idna").decode("ascii")
    except UnicodeError:
        return None, "invalid_pairing_backend_url"

    if _pairing_backend_host_is_forbidden(normalized_hostname):
        return None, "pairing_backend_url_not_allowed"

    netloc = f"[{normalized_hostname}]" if ":" in normalized_hostname else normalized_hostname
    if port != 443:
        netloc = f"{netloc}:{port}"
    path = parsed.path.rstrip("/")
    base_url = urllib.parse.urlunsplit(("https", netloc, path, "", "")).rstrip("/")

    own = port == 443 and normalized_hostname in _OWN_BACKEND_HOSTS
    if own and _pairing_backend_allows_proxy_name_resolution(base_url):
        # A proxy gets the name, as from every browser. What is resolved here may be made up, or falsified on the way.
        return (
            _ValidatedPairingBackend(
                base_url=base_url,
                hostname=normalized_hostname,
                port=port,
                host_header=netloc,
                connect_hosts=(normalized_hostname,),
                requires_proxy=True,
            ),
            None,
        )

    try:
        literal_address = ipaddress.ip_address(normalized_hostname)
    except ValueError:
        addresses = _resolve_pairing_backend_addresses(normalized_hostname, port)
    else:
        addresses = (literal_address,)

    if not addresses:
        return None, "pairing_backend_unresolvable"
    if not own and any(_pairing_backend_address_is_forbidden(address) for address in addresses):
        return None, "pairing_backend_url_not_allowed"

    return (
        _ValidatedPairingBackend(
            base_url=base_url,
            hostname=normalized_hostname,
            port=port,
            host_header=netloc,
            connect_hosts=tuple(str(address) for address in addresses),
        ),
        None,
    )


def _pairing_backend_allows_proxy_name_resolution(base_url: str) -> bool:
    try:
        return _validated_backend_proxy_url(base_url) is not None
    except RuntimeError:
        return False


def _resolve_pairing_backend_addresses(hostname: str, port: int) -> tuple[ipaddress._BaseAddress, ...]:
    try:
        results = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError:
        return ()
    addresses: list[ipaddress._BaseAddress] = []
    seen: set[ipaddress._BaseAddress] = set()
    for result in results:
        sockaddr = result[4]
        if not sockaddr:
            continue
        try:
            address = ipaddress.ip_address(sockaddr[0])
        except ValueError:
            continue
        if address in seen:
            continue
        seen.add(address)
        addresses.append(address)
    return tuple(addresses)


def _pairing_backend_host_is_forbidden(hostname: str) -> bool:
    return hostname in _BLOCKED_PAIRING_BACKEND_HOSTS or hostname.endswith(".localhost")


def _pairing_backend_address_is_forbidden(address: ipaddress._BaseAddress) -> bool:
    return any(
        (
            not address.is_global,
            address.is_loopback,
            address.is_private,
            address.is_link_local,
            address.is_multicast,
            address.is_reserved,
            address.is_unspecified,
        )
    )


def _effective_ui_port(config: V2Config) -> int:
    raw_port = os.environ.get("VIBE_UI_PORT") or config.ui.setup_port
    try:
        port = int(raw_port)
    except (TypeError, ValueError):
        port = int(config.ui.setup_port)
    if port < 1 or port > 65535:
        return int(config.ui.setup_port)
    return port


def _origin_host_for_pairing(config: V2Config) -> str:
    host = (config.ui.setup_host or "").strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1].strip()
    # "localhost" is ambiguous: cloudflared and the UI server resolve it
    # independently, so on a dual-stack host they can land on different
    # families (::1 vs 127.0.0.1) and surface as a 502. Hand cloudflared
    # a literal loopback IP whose family matches the bind host that
    # ``effective_ui_bind_host`` chooses, so the two sides never disagree
    # and IPv6-only hosts still work.
    if host.lower() == "localhost":
        return "[::1]" if runtime.resolve_localhost_family() == "inet6" else "127.0.0.1"

    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return "127.0.0.1"

    if address.is_loopback:
        return f"[{address.compressed}]" if address.version == 6 else address.compressed
    # Cloud widens non-loopback IPv6 binds to ::. Its IPv6-only listener
    # requires an IPv6 loopback origin, including for specific interface IPs.
    if address.version == 6:
        return "[::1]"
    return "127.0.0.1"


def origin_service_for_pairing(config: V2Config | None = None) -> str:
    config = config or V2Config.load()
    return f"http://{_origin_host_for_pairing(config)}:{_effective_ui_port(config)}"


def _origin_service_to_bind() -> str:
    try:
        return origin_service_for_pairing()
    except FileNotFoundError:  # A server that is bound before its first start has no settings yet.
        return origin_service_for_pairing(V2Config.default())


_PAIRING_REQUIRED_FIELDS = (
    "instance_id",
    "client_id",
    "issuer",
    "authorization_endpoint",
    "token_endpoint",
    "jwks_uri",
    "public_url",
    "redirect_uri",
    "tunnel_token",
    "instance_secret",
)

# A single fixed record owns pairing recovery. Provider-controlled identifiers
# must never become local path components: they are data inside this document.
_PENDING_PAIRING_FILENAME = "pending-pairing.json"
_PENDING_PAIRING_SCHEMA_VERSION = 1
_PENDING_PAIRING_PHASES = frozenset(
    {"prepared", "redeemed", "applied", "revoked", "retirement_pending"}
)
_DEFINITIVE_PAIRING_REDEEM_ERRORS = frozenset(
    {"invalid_pairing_key", "pairing_key_expired", "pairing_key_used"}
)


class _PairingLockUnavailable(RuntimeError):
    """The pairing transaction could not enter the existing config lock."""


class _PairingRevocationUnavailable(RuntimeError):
    """The pending pairing revocation fence could not be persisted."""


# Only the admitted Desktop worker installs a guard. An ordinary CLI or service
# replay owns its own admission; nothing from the caller or journal can set this.
_pairing_worker = threading.local()


@contextmanager
def _with_pairing_home(check: Callable[[], None]):
    previous = getattr(_pairing_worker, "check_home", None)
    _pairing_worker.check_home = check
    try:
        yield
    finally:
        _pairing_worker.check_home = previous


def _check_pairing_home() -> None:
    check = getattr(_pairing_worker, "check_home", None)
    if check is not None:
        check()


@contextmanager
def _pairing_persist_lock(*, fresh: bool = False):
    """Enter the existing config lock while preserving body exceptions. ``fresh``: open the credentials anew for it."""

    _check_pairing_home()
    lock = config_file_lock(fresh=True) if fresh else config_file_lock()
    try:
        lock.__enter__()
    except Exception as exc:
        raise _PairingLockUnavailable(str(exc)) from exc
    try:
        _check_pairing_home()
        yield
    except BaseException as exc:
        if not lock.__exit__(type(exc), exc, exc.__traceback__):
            raise
    else:
        lock.__exit__(None, None, None)


_PAIRING_SEAL_EXTRA_FIELDS = ("backend_url", "instance_kind")
_PAIRING_IDENTITY_FIELDS = (
    "enabled",
    "backend_url",
    "instance_id",
    "instance_kind",
    "client_id",
    "issuer",
    "authorization_endpoint",
    "token_endpoint",
    "jwks_uri",
    "public_url",
    "redirect_uri",
    "tunnel_token",
    "instance_secret",
    "session_secret",
)


def pairing_identity_settings_changed(previous: V2Config | None, candidate: V2Config) -> bool:
    """The settings API may toggle access, but not install or erase its identity."""
    source = (previous or V2Config.default()).remote_access.vibe_cloud
    target = candidate.remote_access.vibe_cloud
    return any(
        getattr(source, field) != getattr(target, field)
        for field in (*_PAIRING_IDENTITY_FIELDS, *(name + suffix for name in ('tunnel_token', 'session_secret', 'instance_secret')
                                                   for suffix in ('_ref', '_generation'))) if field != 'enabled'
    )


def _pending_pairing_dir(*, create: bool = False) -> Path:
    directory = paths.get_state_dir()
    if create:
        directory.mkdir(parents=True, exist_ok=True)
    return directory


def _pending_pairing_path() -> Path:
    return _pending_pairing_dir() / _PENDING_PAIRING_FILENAME


def _pairing_identity_from_cloud(cloud: Any) -> dict[str, Any]:
    cloud = require_remote_access(cloud)
    return {
        field: (
            bool(getattr(cloud, field, False))
            if field == "enabled"
            else (
                _normalized_instance_kind(getattr(cloud, field, ""))
                or ""
                if field == "instance_kind"
                else str(getattr(cloud, field, "") or "")
            )
        )
        for field in _PAIRING_IDENTITY_FIELDS
    }


def _source_identity(cloud: Any) -> dict[str, Any]:
    """The binding that another one may replace. One whose credentials are gone is known by its references to them."""
    return (_identity_by_reference if resolve_remote_access(cloud)[1].state == "needs_reentry" else _pairing_identity_from_cloud)(cloud)


def _identity_by_reference(cloud: Any) -> dict[str, Any]:
    named = {field: f"{getattr(cloud, field + '_ref', None)}:{getattr(cloud, field + '_generation', None)}"
             for field in ("tunnel_token", "instance_secret", "session_secret")}
    return {
        field: named.get(field) or (bool(cloud.enabled) if field == "enabled" else
                                    _normalized_instance_kind(cloud.instance_kind) or "" if field == "instance_kind" else
                                    str(getattr(cloud, field, "") or ""))
        for field in _PAIRING_IDENTITY_FIELDS
    }


def _pairing_identity_fingerprint(identity: Mapping[str, Any]) -> str:
    canonical = {
        field: identity.get(field)
        for field in _PAIRING_IDENTITY_FIELDS
    }
    return hashlib.sha256(
        json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _pairing_target_identity(result: Mapping[str, Any], session_secret: str, *, enabled: bool = True) -> dict[str, Any]:
    values = {
        "enabled": enabled,
        **{field: result.get(field, "") for field in _PAIRING_REQUIRED_FIELDS},
        **{field: result.get(field, "") for field in _PAIRING_SEAL_EXTRA_FIELDS},
        "session_secret": session_secret,
    }
    return {
        field: (
            bool(values.get(field))
            if field == "enabled"
            else (
                _normalized_instance_kind(values.get(field)) or ""
                if field == "instance_kind"
                else str(values.get(field) or "")
            )
        )
        for field in _PAIRING_IDENTITY_FIELDS
    }


def _pairing_response_payload(result: Mapping[str, Any], session_secret: str) -> dict[str, Any]:
    return {
        field: result.get(field)
        for field in (*_PAIRING_REQUIRED_FIELDS, *_PAIRING_SEAL_EXTRA_FIELDS)
    } | {"session_secret": session_secret} | (
        {"binding_disposition": result["binding_disposition"]} if "binding_disposition" in result else {}
    )


def _validate_pairing_response(result: Any) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(result, Mapping):
        return None, "backend returned a non-object pairing response"
    for field in _PAIRING_REQUIRED_FIELDS:
        value = result.get(field)
        if not isinstance(value, str) or not value.strip():
            return None, f"pairing response field {field!r} must be a non-empty string"
    raw_kind = result.get("instance_kind")
    if raw_kind is not None and not isinstance(raw_kind, str):
        return None, "pairing response field 'instance_kind' is invalid"
    return dict(result), None


def _read_pending_pairing_record() -> tuple[dict[str, Any] | None, str | None]:
    path = _pending_pairing_path()
    if not os.path.lexists(path):
        return None, None
    if path.is_symlink() or not path.is_file():
        return None, "pending pairing record is not a regular file"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return None, f"pending pairing record is unreadable: {exc}"
    return _validate_pending_pairing_record(payload)


def _validate_pending_pairing_record(payload: Any) -> tuple[dict[str, Any] | None, str | None]:
    """The released reader's compatibility checks, independent of how bytes were read."""
    if not isinstance(payload, dict):
        return None, "pending pairing record must be an object"
    if payload.get("schema_version") != _PENDING_PAIRING_SCHEMA_VERSION:
        return None, "pending pairing record schema is unsupported"
    if not isinstance(payload.get("operation_id"), str) or not payload["operation_id"].strip():
        return None, "pending pairing record operation_id is invalid"
    phase = payload.get("phase")
    if not isinstance(phase, str) or phase not in _PENDING_PAIRING_PHASES:
        return None, "pending pairing record phase is invalid"
    source_fingerprint = payload.get("source_fingerprint")
    if not isinstance(source_fingerprint, str) or len(source_fingerprint) != 64:
        return None, "pending pairing record source fingerprint is invalid"
    if 'source_was_bound' in payload and type(payload['source_was_bound']) is not bool:
        return None, 'pending pairing source binding flag is invalid'
    source_instance_id = payload.get("source_instance_id")
    if not isinstance(source_instance_id, str):
        return None, "pending pairing record source instance is invalid"
    if "request_fingerprint" in payload:
        fingerprint = payload["request_fingerprint"]
        if (
            not isinstance(fingerprint, str)
            or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None
            or not isinstance(payload.get("session_secret"), str)
            or not payload["session_secret"]
        ):
            return None, "pending pairing request fingerprint is invalid"
    if "personal_claim" in payload or "desktop_enrollment" in payload:
        personal = "personal_claim" in payload
        if personal and "desktop_enrollment" in payload:
            return None, "conflicting enrollment journals"
        desktop = payload.get("personal_claim" if personal else "desktop_enrollment")
        if not isinstance(desktop, dict) or any(
            not isinstance(desktop.get(key), str) or not desktop[key]
            for key in ("installation_id", "account_id")
        ):
            return None, "pending Desktop enrollment is invalid"
        if personal and any(not isinstance(desktop.get(k), str) or not desktop[k] for k in (
            "claim_id", "instance_id", "public_url",
        )):
            return None, "invalid personal claim target"
        retry = payload.get("redeem_request")
        plain = personal and desktop.get("plain") is True
        if personal and payload["phase"] == "prepared" and bool(retry) == plain:
            return None, "missing personal claim redemption"
        if retry is not None and (
            not isinstance(retry, dict)
            or any(not isinstance(retry.get(key), str) or not retry[key] for key in (
                "pairing_key", "redeem_request_id", "device_name", "local_version", "origin_service",
            ))
            or not _same_pairing_request(payload, payload.get("backend_url", ""), retry["pairing_key"])
        ):
            return None, "pending Desktop redemption request is invalid"
        if personal:
            from vibe.personal_claim_client import is_constrained_key

            disposition = desktop.get("binding_disposition")
            key = (retry or {}).get("pairing_key", "")
            if "binding_disposition" in desktop or key.startswith("vrp2_"):
                if disposition not in ("existing", "new") or not is_constrained_key(key) or not source_instance_id:
                    return None, "invalid constrained claim request"
                if phase in {"redeemed", "applied"} and (
                    not isinstance(payload.get("pairing"), dict) or payload["pairing"].get("binding_disposition") != disposition
                ):
                    return None, "invalid constrained pairing receipt"
    if phase in {"redeemed", "applied"}:
        pairing = payload.get("pairing")
        target_identity = payload.get("target_identity")
        if not isinstance(pairing, dict) or not isinstance(target_identity, dict):
            return None, "pending pairing record target is incomplete"
        normalized, error = _validate_pairing_response(pairing)
        if error:
            return None, error
        if not isinstance(pairing.get("backend_url"), str) or not pairing["backend_url"].strip():
            return None, "pending pairing record backend_url is invalid"
        if not isinstance(pairing.get("session_secret"), str) or not pairing["session_secret"].strip():
            return None, "pending pairing record session_secret is invalid"
        if _pairing_identity_fingerprint(target_identity) != payload.get("target_fingerprint"):
            return None, "pending pairing record target fingerprint is invalid"
        if type(target_identity.get("enabled")) is not bool:
            return None, "pending pairing target preference is invalid"
        if _pairing_identity_fingerprint(
            _pairing_target_identity(normalized, pairing["session_secret"], enabled=target_identity["enabled"])
        ) != payload.get("target_fingerprint"):
            return None, "pending pairing record target identity is invalid"
    if phase == "retirement_pending":
        retirement = payload.get("retirement")
        if not isinstance(retirement, dict):
            return None, "pending pairing retirement marker is incomplete"
        if retirement.get("kind") != "definitive_redeem_failure":
            return None, "pending pairing retirement marker kind is invalid"
        if not isinstance(retirement.get("error"), str) or not retirement["error"].strip():
            return None, "pending pairing retirement marker error is invalid"
    return payload, None


def _write_pending_pairing_record(record: Mapping[str, Any]) -> Path:
    _check_pairing_home()
    path = _pending_pairing_path()
    _pending_pairing_dir(create=True)
    write_atomic(path, json.dumps(dict(record), ensure_ascii=False, indent=2, sort_keys=True))
    return path


def _retire_pending_pairing(*, operation_id: str) -> bool:
    record, error = _read_pending_pairing_record()
    if error:
        logger.warning("Reading the pending pairing record for retirement failed: %s", error)
        return False
    if record is None or record.get("operation_id") != operation_id:
        return True
    _check_pairing_home()
    path = _pending_pairing_path()
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return True
    except Exception:
        logger.warning("Discarding the sealed pairing response failed", exc_info=True)
        return False


def _same_pairing_claim_request(record: Mapping[str, Any], claim: Mapping[str, Any]) -> bool:
    """A grant renewal keeps its operation, but never its request identity."""
    return all(record.get(key) == claim.get(key) for key in (
        "operation_id", "request_fingerprint", "redeem_request", "desktop_enrollment", "personal_claim",
    ))


def _retire_prepared_pairing_claim(
    *, claim: Mapping[str, Any], cause: str,
) -> tuple[bool, bool]:
    """Return (retired, terminal_marker_persisted) for this failed operation."""

    try:
        with _pairing_persist_lock():
            record, error = _read_pending_pairing_record()
            if error:
                return False, False
            if (
                record is None
                or not _same_pairing_claim_request(record, claim)
                or record.get("phase") != "prepared"
            ):
                return True, False
            # Record the definitive outcome before deletion. A crash or failed
            # unlink must leave a terminal operation, not an ambiguous claim.
            _write_pending_pairing_record(
                {
                    **record,
                    "phase": "retirement_pending",
                    "retirement": {
                        "kind": "definitive_redeem_failure",
                        "error": cause,
                    },
                }
            )
            return _retire_pending_pairing(operation_id=claim["operation_id"]), True
    except Exception:
        logger.warning("Recording definitive pairing failure failed", exc_info=True)
        return False, False


def _record_desktop_reply(
    claim: Mapping[str, Any], result: dict[str, Any], kind: desktop_redeem_evidence.Disposition,
    *, legacy_failure: str | None = None,
) -> dict[str, Any]:
    """Record only a completed reply to this prepared dispatch; never retire its reservation."""
    try:
        with _pairing_persist_lock():
            current, error = _read_pending_pairing_record()
            if error:
                return {"ok": False, "error": "pairing_recovery_invalid"}
            if (current is None or not desktop_redeem_evidence.same_request(current, claim)
                    or not claim.get("desktop_dispatch") or (kind == "ended_unknown" and current != claim)):
                return {"ok": False, "error": "pairing_superseded_after_redeem",
                        "pairing": {"ok": False, "recoverable": False}}
            # Exact expiry is a fact about this immutable key/request, even if
            # a duplicate was sent meanwhile. Never attribute it to that sender.
            saved = dict(current)
            if legacy_failure is not None:
                saved["desktop_failure"] = legacy_failure  # closed legacy display/renewal value only
            saved["desktop_reply"] = desktop_redeem_evidence.receipt(saved, kind, claim["desktop_dispatch"])
            _write_pending_pairing_record(saved)
            return result
    except (OSError, _PairingLockUnavailable):
        return {"ok": False, "error": "pairing_retirement_failed", "pairing": {"ok": False, "recoverable": True}}


def _pairing_failure_after_claim(
    claim: Mapping[str, Any],
    result: dict[str, Any],
) -> dict[str, Any]:
    """For non-Desktop pairing: retire the prepared claim after a definitive failure."""
    if "desktop_enrollment" in claim:
        # Even an unclassified legacy result must never reach generic retirement.
        return {"ok": False, "error": "pairing_redeem_indeterminate",
                "pairing": {"ok": False, "recoverable": True}}
    retired, marker_persisted = _retire_prepared_pairing_claim(
        claim=claim,
        cause=str(result.get("error") or "pairing_failed"),
    )
    if retired:
        return result
    return {
        **result,
        "error": "pairing_retirement_failed",
        "detail": (
            f"{result.get('error') or 'pairing failure'} was definitive, but the "
            "prepared pairing claim could not be retired"
            + (
                ""
                if marker_persisted
                else "; its retry marker could not be persisted"
            )
        ),
        "pairing": {
            "ok": False,
            "applied": False,
            "recoverable": False,
            "retirement_pending": marker_persisted,
            "cause": result.get("error"),
        },
    }


def _is_definitive_pairing_redeem_failure(error: BackendRequestError) -> bool:
    """Return whether the backend contract proves the key was not redeemed."""

    error_code = error.payload.get("error")
    return isinstance(error_code, str) and error_code in _DEFINITIVE_PAIRING_REDEEM_ERRORS


def _probe_atomic_parent(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=".pairing-preflight.", dir=str(directory))
    try:
        os.close(descriptor)
        descriptor = -1
        os.unlink(temporary_name)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass


def _pairing_local_write_preflight() -> str | None:
    """Return a reason when the local config cannot durably accept a pairing.

    Runs BEFORE the one-time redeem so a predictable local failure never
    consumes the pairing key (#2080). The pairing save writes only
    ``remote_access``; ``api.save_config`` refuses it on the same recovery
    condition checked here (#2079).
    """
    try:
        loaded = V2Config.load()
        recovery_refusal = config_recovery_refusal(loaded, "remote_access")
        if recovery_refusal is not None:
            return recovery_refusal
    except FileNotFoundError:
        pass  # fresh install: save_config seeds defaults
    except Exception as exc:
        return f"config load failed: {exc}"
    _check_pairing_home()
    config_path = paths.get_config_path()
    try:
        _probe_atomic_parent(config_path.parent)
        _check_pairing_home()
        _probe_atomic_parent(_pending_pairing_dir())
        pending_path = _pending_pairing_path()
        if pending_path.exists() and not pending_path.is_file():
            return f"pending pairing record is not a regular file: {pending_path}"
    except Exception as exc:
        return f"local pairing state is not writable: {exc}"
    _check_pairing_home()
    try:
        with config_file_lock():
            pass  # the save itself takes this lock; prove it is acquirable now
    except Exception as exc:
        return f"config lock is unavailable: {exc}"
    return None


def pending_pairing_record_exists() -> bool:
    """Return whether the CLI must hand an existing operation to ``pair``."""

    return _pending_pairing_path().exists()


def pending_pairing_status(config: V2Config | None) -> dict[str, Any] | None:
    """Project advisory local actions, never journal credentials or provenance.

    Atomic publication permits a read-only snapshot here. ``pair`` must still
    re-read and validate ownership under the configuration lock before acting.
    Only the authorized owner-facing status route exposes this projection.
    """

    record, error = _read_pending_pairing_record()
    if error:
        return {"phase": "invalid", "can_resume": False}
    if record is None:
        return None
    phase = record["phase"]
    can_resume = phase == "retirement_pending"
    if config is not None and phase == "prepared" and record.get("redeem_request"):
        can_resume = record["source_fingerprint"] == _pairing_identity_fingerprint(
            _pairing_identity_from_cloud(config.remote_access.vibe_cloud)
        )
    if config is not None and phase in {"redeemed", "applied"}:
        current_identity = _identity_for(record, config)
        current_fingerprint = _pairing_identity_fingerprint(current_identity)
        can_resume = current_fingerprint == record["target_fingerprint"] or (
            phase == "redeemed" and current_fingerprint == record["source_fingerprint"]
        )
    return {
        "phase": phase,
        "can_resume": can_resume,
    }


def _pairing_request_fingerprint(backend_url: str, pairing_key: str, session_secret: str) -> str:
    # Operation-local comparison only: never persist the submitted one-time key
    # or expose this fingerprint in the owner-facing status projection.
    message = json.dumps([backend_url, pairing_key], separators=(",", ":"))
    return hmac.new(session_secret.encode(), message.encode(), hashlib.sha256).hexdigest()


def _same_pairing_request(record: Mapping[str, Any], backend_url: str, pairing_key: str) -> bool:
    fingerprint = record.get("request_fingerprint")
    session_secret = record.get("session_secret")
    return (
        isinstance(fingerprint, str)
        and isinstance(session_secret, str)
        and bool(session_secret)
        and hmac.compare_digest(
            fingerprint, _pairing_request_fingerprint(backend_url, pairing_key, session_secret)
        )
    )


def _new_pairing_claim(
    config: V2Config, backend_url: str, device_name: str, *, pairing_key: str = "", damaged: bool = False,
) -> dict[str, Any]:
    cloud = config.remote_access.vibe_cloud
    source_identity = _identity_by_reference(cloud) if damaged else _pairing_identity_from_cloud(cloud)
    claim = {
        "schema_version": _PENDING_PAIRING_SCHEMA_VERSION,
        "operation_id": secrets.token_hex(16),
        "phase": "prepared",
        "source_fingerprint": _pairing_identity_fingerprint(source_identity),
        "source_instance_id": str(source_identity.get("instance_id") or ""),
        "source_backend_url": str(source_identity.get("backend_url") or ""),
        # The name its devices are filed under went with the credentials of a damaged binding.
        **({"source_damaged": True} if damaged else
           {"source_registry_binding": device_binding(config)} if source_identity.get("instance_id") else {}),
        "backend_url": backend_url,
        "device_name": device_name,
        "session_secret": secrets.token_urlsafe(32),
        "prepared_at": time.time(),
    }
    if pairing_key:
        claim["request_fingerprint"] = _pairing_request_fingerprint(
            backend_url, pairing_key, claim["session_secret"]
        )
    return claim


def _config_for_pairing_record(record: Mapping[str, Any]) -> dict[str, Any]:
    pairing = record["pairing"]
    return {
        "remote_access": {
            "provider": "vibe_cloud",
            "vibe_cloud": {
                "enabled": record["target_identity"]["enabled"],
                "backend_url": pairing["backend_url"],
                "instance_id": pairing["instance_id"],
                "instance_kind": pairing.get("instance_kind") or "",
                "client_id": pairing["client_id"],
                "issuer": pairing["issuer"],
                "authorization_endpoint": pairing["authorization_endpoint"],
                "token_endpoint": pairing["token_endpoint"],
                "jwks_uri": pairing["jwks_uri"],
                "public_url": pairing["public_url"],
                "redirect_uri": pairing["redirect_uri"],
                "tunnel_token": pairing["tunnel_token"],
                "instance_secret": pairing["instance_secret"],
                "session_secret": pairing["session_secret"],
            },
        }
    }


def _continue_requested_after_pairing(config: V2Config) -> dict[str, Any] | None:
    """Refresh a previously requested connector; never turn an existing installation On."""
    if not _connector_requested_path().is_file():
        return None
    install_failure = _ensure_cloudflared_pin(config)
    try:
        with _connector_lifecycle():
            # stop() serialized with this check wins even if the user switched
            # Off after redeem or while the binary was being prepared.
            if not _connector_requested_path().is_file():
                return None
            return _start(config, record_request=False, install_failure=install_failure)
    except _ConnectorLifecycleBusy:
        return {'ok': False, 'error': 'remote_access_busy', 'started': False}


def _queue_connector_after_cli_pairing(config: V2Config, *, was_bound: bool) -> bool:
    """Hand an outstanding start to the local UI's connector monitor."""
    if not runtime.ui_pid_file_points_to_running_ui() or not _cloudflared_pin_needed(config):
        return False
    try:
        with _connector_lifecycle(timeout=0):
            live = V2Config.load()
            if (
                _pairing_identity_from_cloud(live.remote_access.vibe_cloud)
                != _pairing_identity_from_cloud(config.remote_access.vibe_cloud)
                or not _connector_can_start_in_monitor(live)
                or resolve_remote_access(live)[1].error
            ):
                return False
            if connector_requested():
                return True
            if was_bound:
                return False  # A concurrent Stop withdrew the request.
            request = _connector_requested_path()
            request.parent.mkdir(parents=True, exist_ok=True)
            request.touch(exist_ok=False)
            _record_device_access_switch(live, True)
            return True
    except (OSError, _ConnectorLifecycleBusy):
        # The caller still owns a foreground start if handoff was unavailable.
        return False


def _pairing_result_status(config: V2Config, *, start_result: dict[str, Any] | None = None) -> dict[str, Any]:
    result = {**status(config), "ok": True, "pairing": {"ok": True}}
    if start_result is not None:
        result["start"] = start_result
    return result


def _pairing_identity_revoked(base_config: V2Config | None, candidate_config: V2Config) -> bool:
    if base_config is None:
        return False
    previous = base_config.remote_access.vibe_cloud
    current = candidate_config.remote_access.vibe_cloud
    return previous.is_runtime_paired() and not current.is_runtime_paired()


def _release_direct_lifecycle_after_refused_change(base_config: V2Config | None, token: str | None) -> None:
    """Best effort: reopen only the direct-path stop this refused unbind made. Never raises."""
    if base_config is None or not base_config.remote_access.vibe_cloud.direct or not isinstance(token, str):
        return
    try:
        from vibe import direct_lifecycle

        if direct_lifecycle.active_lifecycle() is not None:
            direct_lifecycle.release_pairing_suspension(token)
            return
        from vibe import runtime

        if runtime.recorded_ui_is_gone():
            return  # A UI that starts later begins unsuspended.
        from core.show_pages import SHOW_CLI_EVENT_TOKEN_HEADER, show_cli_event_token

        with requests.Session() as client:
            client.trust_env = False
            client.post(
                f"{origin_service_for_pairing(base_config)}/api/remote-access/direct/release",
                headers={"X-Vibe-Show-Client": "cli", SHOW_CLI_EVENT_TOKEN_HEADER: show_cli_event_token()},
                json={"token": token},
                timeout=(1.0, 5.0),
                allow_redirects=False,
            )
    except Exception:
        logger.warning("Could not reopen the direct path after a refused unbind", exc_info=True)


def _stop_direct_lifecycle_before_pairing_discard(base_config: V2Config | None) -> str | None:
    """Fence a previously opted-in UI owner before retiring its pairing keys.

    Returns that stop's token when one was made, so only it can be undone.
    """

    # Read the persisted/base choice, never the candidate: ON -> OFF can
    # still have a running owner, while OFF must retain the old pairing save
    # behavior without depending on the UI process or its loopback listener.
    if base_config is None or not base_config.remote_access.vibe_cloud.direct:
        return
    try:
        from vibe import direct_lifecycle

        lifecycle = direct_lifecycle.active_lifecycle()
    except ImportError:
        return
    if lifecycle is not None:
        token = direct_lifecycle.suspend_for_pairing_change()
        if token is False:
            raise _PairingRevocationUnavailable(
                "direct access lifecycle could not stop before certificate retirement"
            )
        return token
    if not base_config.remote_access.vibe_cloud.is_runtime_paired():
        return
    try:
        from vibe import runtime

        if runtime.recorded_ui_is_gone():
            return
        from core.show_pages import SHOW_CLI_EVENT_TOKEN_HEADER, show_cli_event_token

        with requests.Session() as client:
            # The shared local token must never follow a proxy or redirect.
            client.trust_env = False
            response = client.post(
                f"{origin_service_for_pairing(base_config)}/api/remote-access/direct/suspend",
                headers={
                    "X-Vibe-Show-Client": "cli",
                    SHOW_CLI_EVENT_TOKEN_HEADER: show_cli_event_token(),
                },
                timeout=(1.0, 11.0),
                allow_redirects=False,
            )
    except requests.RequestException as exc:
        try:
            if runtime.recorded_ui_is_gone():
                return
        except Exception:
            pass
        raise _PairingRevocationUnavailable(
            "UI direct access lifecycle could not be reached before certificate retirement"
        ) from exc
    if response.status_code == 404:
        # A pre-I3 UI has no owner and cannot be serving this path.
        return
    if response.status_code != 200:
        raise _PairingRevocationUnavailable(
            "UI direct access lifecycle refused to stop before certificate retirement"
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise _PairingRevocationUnavailable(
            "UI direct access lifecycle returned an invalid stop response"
        ) from exc
    if not isinstance(payload, dict) or payload.get("ok") is not True or payload.get("stopped") is not True:
        raise _PairingRevocationUnavailable(
            "UI direct access lifecycle did not confirm certificate retirement safety"
        )
    token = payload.get("token")
    return token if isinstance(token, str) and re.fullmatch(r"[0-9a-f]{32}", token) else None


def prepare_pairing_revocation(
    base_config: V2Config | None,
    candidate_config: V2Config,
) -> str | None:
    """Fence pending replay before api.save_config publishes a real unpair."""

    candidate_is_unpaired = not candidate_config.remote_access.vibe_cloud.is_runtime_paired()
    # A TLS key belongs to one pairing, including re-pairing the same instance.
    # Retire before publication so a failed config write loses only the optional
    # direct path, never lets an old key survive a committed pairing change.
    previous_cloud = base_config.remote_access.vibe_cloud if base_config is not None else None
    current_cloud = candidate_config.remote_access.vibe_cloud
    if (
        candidate_is_unpaired
        or previous_cloud is None
        or (previous_cloud != current_cloud and
            _source_identity(previous_cloud) != _source_identity(current_cloud))
    ):
        _stop_direct_lifecycle_before_pairing_discard(base_config)
        from vibe.direct_certificates import discard_direct_certificates

        discard_direct_certificates()
    identity_revoked = _pairing_identity_revoked(base_config, candidate_config)
    if not identity_revoked and not candidate_is_unpaired:
        return None
    record, error = _read_pending_pairing_record()
    if error:
        if not identity_revoked:
            logger.warning(
                "Ignoring an unreadable pending pairing record on an already-unpaired config: %s",
                error,
            )
            return None
        raise _PairingRevocationUnavailable(error)
    if record is None:
        return None
    if record.get("phase") == "revoked" and candidate_is_unpaired:
        return str(record["operation_id"])
    if not identity_revoked:
        return None
    if record.get("phase") not in {"prepared", "redeemed", "applied"}:
        return None
    revoked = {
        **record,
        "phase": "revoked",
        "revoked_at": time.time(),
        "revocation_reason": "config_identity_cleared",
    }
    try:
        _write_pending_pairing_record(revoked)
    except Exception as exc:
        raise _PairingRevocationUnavailable(
            f"pending pairing revocation could not be persisted: {exc}"
        ) from exc
    return str(record["operation_id"])


def complete_pairing_revocation(operation_id: str | None) -> bool:
    """Retire a revoked record after the clearing config transaction commits."""

    if not operation_id:
        return True
    record, error = _read_pending_pairing_record()
    if error or record is None or record.get("operation_id") != operation_id:
        if error:
            logger.error("Revoked pairing record cannot be inspected after config clear: %s", error)
            return False
        return True
    if record.get("phase") == "revoked":
        retired = _retire_pending_pairing(operation_id=operation_id)
        if not retired:
            logger.error(
                "Config clear committed but revoked pairing record retirement failed; "
                "the revoked record remains as a safety fence",
            )
        return retired
    return True


def _bound_http_pair_forbidden(config: V2Config, pending=None) -> bool:
    # Off is a connection preference, not a release of the existing authority.
    cloud = config.remote_access.vibe_cloud
    return bool(config_recovery_refusal(config, "remote_access") or cloud.instance_id or cloud.has_any_credential()
                or cloud.client_id
                or (pending and pending.get("source_instance_id")))


def pair(
    pairing_key: str, backend_url: str, device_name: str = "avibe", *,
    desktop_enrollment: Any = None, unbound_only: bool = False,
) -> dict[str, Any]:
    from vibe import desktop_local_instance

    pairing_key = (pairing_key or "").strip()
    if pairing_key.startswith("vrp2_"):
        return {"ok": False, "error": "invalid_pairing_key"}  # Requires the exact constrained journal.
    if desktop_enrollment is not None:
        try:
            return run_pairing_operation('desktop', _pair_desktop, pairing_key, backend_url, device_name, desktop_enrollment)
        except desktop_local_instance.LocalInstanceError as exc:
            return {"ok": False, "error": exc.code, "status": exc.status}
        except (OSError, _PairingLockUnavailable):
            return {"ok": False, "error": "pairing_local_write_unavailable", "status": 503}
    if not pairing_key and not unbound_only:
        # The Desktop client retries without its key. This read selects only a
        # candidate: _retry_installation_pairing checks the entire request under lock.
        record, _ = _read_pending_pairing_record()
        if record and record.get('desktop_enrollment') and record['phase'] == 'prepared' and record.get('redeem_request'):
            return _resume_installation_request(record)
    return _pair_key(pairing_key, backend_url, device_name, unbound_only=unbound_only)


def pair_for_cli(
    pairing_key: str, backend_url: str, device_name: str, *, on_bound: Callable[[], None],
) -> dict[str, Any]:
    """Observe publication for this CLI invocation, including a journal replay."""
    previous = getattr(_pairing_worker, "on_cli_bound", None)
    _pairing_worker.on_cli_bound = on_bound
    try:
        return pair(pairing_key, backend_url, device_name)
    finally:
        _pairing_worker.on_cli_bound = previous


@pairing_operation
def _pair_key(pairing_key, backend_url, device_name, *, unbound_only):
    from vibe import desktop_local_instance

    if not pairing_key:
        # The existing recovery owner can resume a Desktop redemption after a
        # process restart, without requiring the UI to retain its pairing key.
        record, error = _read_pending_pairing_record()
        if unbound_only:
            try:
                with _pairing_persist_lock():
                    record = desktop_local_instance._pending()
                    if _bound_http_pair_forbidden(desktop_local_instance._config(), record):
                        return {"ok": False, "error": "local_operator_required", "status": 403}
            except (OSError, desktop_local_instance.LocalInstanceError, _PairingLockUnavailable):
                return {"ok": False, "error": "pairing_recovery_unavailable", "status": 503}
            if not record:
                return {"ok": False, "error": "missing_pairing_key"}
        if not error and record and record.get("redeem_request") and record["phase"] == "prepared":
            return _resume_installation_request(record)
        return _persist_pairing(None, device_name=device_name, operation_id=record["operation_id"] if unbound_only else None)
    backend, backend_url_error = _normalize_pairing_backend_url(backend_url)
    if backend_url_error or backend is None:
        return {"ok": False, "error": backend_url_error or "invalid_pairing_backend_url"}
    try:
        origin_service = origin_service_for_pairing()
    except Exception:
        origin_service = "http://127.0.0.1:5123"
    # Provenance must be validated BEFORE the one-time redeem. An unavailable
    # read or failing migration aborts without consuming the key; a genuine
    # unpaired install seals unattributed snapshots so they cannot be adopted.
    try:
        _run_pending_deferred_context_migration()
    except Exception as exc:
        logger.warning("legacy deferred context migration before pairing failed", exc_info=True)
        return {
            "ok": False,
            "error": "pairing_provenance_unavailable",
            "detail": str(exc),
            "pairing": {"ok": False},
        }
    # Every locally-failable condition is checked BEFORE the one-time redeem so
    # a predictable local failure cannot burn the pairing key (#2080).
    preflight_error = _pairing_local_write_preflight()
    if preflight_error:
        return {
            "ok": False,
            "error": "pairing_local_write_unavailable",
            "detail": preflight_error,
            "pairing": {"ok": False},
        }
    from storage.importer import ensure_sqlite_state

    duplicate_operation_id = None
    try:
        ensure_sqlite_state()
        with config_file_lock():
            try:
                current_config = V2Config.load()
            except FileNotFoundError:
                current_config = V2Config.default()
            pending, error = _read_pending_pairing_record()
            if unbound_only and (error or _bound_http_pair_forbidden(current_config, pending)):
                return {"ok": False, "error": "local_operator_required", "status": 403}
            if pending is not None and _same_pairing_request(pending, backend.base_url, pairing_key):
                duplicate_operation_id = str(pending["operation_id"])
            else:
                claim = _new_pairing_claim(
                    current_config, backend.base_url, device_name, pairing_key=pairing_key,
                )
                _write_pending_pairing_record(claim)
    except Exception as exc:
        return {
            "ok": False,
            "error": "pairing_local_write_unavailable",
            "detail": str(exc),
            "pairing": {"ok": False},
        }
    if duplicate_operation_id is not None:
        # Preserve an in-flight owner, or resume its durable response. The
        # selected ID must be revalidated: a new key may claim the record
        # between this short transaction and the recovery transaction.
        return _persist_pairing(
            None, device_name=device_name, operation_id=duplicate_operation_id,
        )
    return _redeem_pairing_claim(claim, backend, {
        "pairing_key": pairing_key,
        "device_name": device_name,
        "local_version": _reported_local_version(),
        "origin_service": origin_service,
    })


def _with_redeem_request(claim, backend_url: str, device_name: str, key: str) -> dict[str, Any]:
    return {
        **claim, "backend_url": backend_url, "device_name": device_name,
        "request_fingerprint": _pairing_request_fingerprint(backend_url, key, claim["session_secret"]),
        "redeem_request": {
            "pairing_key": key, "redeem_request_id": secrets.token_urlsafe(32), "device_name": device_name,
            "local_version": _reported_local_version(), "origin_service": _origin_service_to_bind(),
        },
    }


@pairing_operation
def pair_personal_claim(*, key: str, backend_url: str, device: str, revision: str, installation: str,
                        subject: str, claim_id: str, instance_id: str, hostname: str,
                        binding_disposition: str | None = None, plain: bool = False, same_avibe: bool = False,
                        damaged: bool = False) -> dict[str, Any]:
    """Atomic handoff into the same request-bound pairing journal used by Desktop.

    ``plain``: an ordinary pairing key. avibe.bot redeems it without a request id, so the journal keeps
    who and what it was for, but neither the key nor a request to repeat.
    ``same_avibe``: this computer is bound and gets the same Avibe again, never another; ``damaged``: its binding has
    lost its credentials.
    """
    from vibe import desktop_local_instance as local
    from storage.importer import ensure_sqlite_state

    _check_pairing_home()
    _run_pending_deferred_context_migration()
    _check_pairing_home()
    ensure_sqlite_state()
    with _pairing_persist_lock(fresh=same_avibe):
        config, identity, pending = local._config(), local._installation_id(), local._pending()
        if identity != installation or local.claim_revision(config, identity, pending) != revision:
            return {"ok": False, "error": "local_binding_changed"}
        if pending and (pending["phase"] != "prepared" or pending.get("desktop_enrollment")):
            return {"ok": False, "error": "local_instance_conflict"}
        from vibe.personal_claim_client import is_constrained_key
        if binding_disposition is not None:
            if (pending and not _issuer_replay_refused(pending) or
                    binding_disposition not in ("existing", "new") or not is_constrained_key(key)
                    or not config.remote_access.vibe_cloud.has_credential('instance_secret') or not config.remote_access.vibe_cloud.instance_id):
                return {"ok": False, "error": "local_binding_changed"}
        elif same_avibe:
            cloud = config.remote_access.vibe_cloud
            if (not plain or instance_id != cloud.instance_id
                    or resolve_remote_access(cloud)[1].state != ("needs_reentry" if damaged else "ok")):
                return {"ok": False, "error": "local_binding_changed"}
        elif key.startswith("vrp2_") or config.remote_access.vibe_cloud.has_any_credential() or config.remote_access.vibe_cloud.instance_id:
            return {"ok": False, "error": "local_binding_changed"}
        claim = (_new_pairing_claim(config, backend_url, device, pairing_key=key, damaged=damaged) if plain else
                 _with_redeem_request(_new_pairing_claim(config, backend_url, device), backend_url, device, key))
        claim["personal_claim"] = {"claim_id": claim_id, "installation_id": installation, "account_id": subject,
                                   "instance_id": instance_id, "public_url": "https://" + hostname}
        if binding_disposition is not None:
            claim["personal_claim"]["binding_disposition"] = binding_disposition
        if plain:
            claim["personal_claim"]["plain"] = True
            backend, error = _normalize_pairing_backend_url(backend_url)
            if error or backend is None:
                return {"ok": False, "error": error or "invalid_pairing_backend_url"}
        _write_pending_pairing_record(claim)
    if plain:
        return _redeem_pairing_claim(claim, backend, {
            "pairing_key": key, "device_name": device, "local_version": _reported_local_version(),
            "origin_service": _origin_service_to_bind(),
        })
    return _retry_installation_pairing(claim)


def _pair_desktop(
    pairing_key: str, backend_url: str, device_name: str, guard: Any,
) -> dict[str, Any]:
    from vibe import desktop_local_instance
    from storage.importer import ensure_sqlite_state

    backend, error = _normalize_pairing_backend_url(backend_url)
    if error or backend is None:
        return {"ok": False, "error": error or "invalid_pairing_backend_url"}
    preflight_error = _pairing_local_write_preflight()
    if preflight_error:
        return {"ok": False, "error": "pairing_local_write_unavailable"}
    _run_pending_deferred_context_migration()
    ensure_sqlite_state()
    with _pairing_persist_lock():
        config = desktop_local_instance._config()
        claim = desktop_local_instance._pending()
        desktop_local_instance.validate_guard(guard, config, claim)
        assert claim is not None
        if claim["phase"] == "prepared":
            if config.remote_access.vibe_cloud.instance_id:
                raise desktop_local_instance.LocalInstanceError("local_binding_changed")
            if not desktop_redeem_evidence.prepared(claim):
                raise desktop_local_instance.LocalInstanceError("local_enrollment_unavailable", 503)
            different_key = bool(pairing_key) and not _same_pairing_request(claim, backend.base_url, pairing_key)
            replace_expired_grant = different_key and desktop_redeem_evidence.disposition(claim) == "expired_unconsumed"
            if claim.get("redeem_request") and not replace_expired_grant:
                if different_key and not (
                    claim.get("desktop_failure") == "pairing_key_expired" and "desktop_reply" not in claim
                ):
                    raise desktop_local_instance.LocalInstanceError("local_instance_conflict")
                # A historical display string cannot prove expiry. Replay *only*
                # its saved request; no new key is installed on this invocation.
            else:
                if not pairing_key or not isinstance(device_name, str) or not device_name.strip():
                    raise desktop_local_instance.LocalInstanceError("invalid_request", 400)
                claim = _with_redeem_request(claim, backend.base_url, device_name, pairing_key)
                claim.pop("desktop_failure", None)
                claim.pop("desktop_reply", None)
                claim.pop("desktop_dispatch", None)
                _write_pending_pairing_record(claim)
    if claim["phase"] in {"redeemed", "applied"}:
        return _persist_pairing(None, device_name=device_name, operation_id=claim["operation_id"])
    return _retry_installation_pairing(claim)


def _issuer_replay_refused(record):
    return bool(record and record.get('phase') == 'prepared'
                and (record.get('personal_claim') or {}).get('binding_disposition') in ('existing', 'new')
                and record.get('replay_outcome') == 'issuer_replay_refused')


def _resume_installation_request(record):
    from vibe import desktop_local_instance

    try:
        return _retry_installation_pairing(record)
    except desktop_local_instance.LocalInstanceError as exc:
        return {'ok': False, 'error': exc.code, 'status': exc.status}
    except (OSError, _PairingLockUnavailable):
        return {'ok': False, 'error': 'pairing_recovery_unavailable', 'status': 503}


def _retry_installation_pairing(claim: Mapping[str, Any]) -> dict[str, Any]:
    kind = 'desktop' if claim.get('desktop_enrollment') else 'pairing'
    return run_pairing_operation(kind, _retry_admitted_installation_pairing, claim)


def _retry_admitted_installation_pairing(claim):
    from vibe import desktop_local_instance

    with _pairing_persist_lock():
        current, error = _read_pending_pairing_record()
        config = desktop_local_instance._config()
        if (
            error or current != claim or claim["phase"] != "prepared"
            or desktop_local_instance._installation_id() != (claim.get("personal_claim") or claim["desktop_enrollment"])["installation_id"]
            or _pairing_identity_fingerprint(_pairing_identity_from_cloud(
                config.remote_access.vibe_cloud
            )) != claim["source_fingerprint"]
        ):
            return {"ok": False, "error": "local_binding_changed", "status": 409}
        if _issuer_replay_refused(claim):
            return {'ok': False, 'error': 'issuer_replay_refused', 'status': 409}
        if claim.get("desktop_enrollment"):
            # No wire change: keep the same redeem_request_id. Persist a new
            # local dispatch generation *before* I/O, even for an exact replay.
            # If resolution, transport or the process fails, there is no reply.
            if not desktop_redeem_evidence.prepared(claim):
                return {"ok": False, "error": "pairing_recovery_invalid"}
            claim = desktop_redeem_evidence.begin(claim)
            _write_pending_pairing_record(claim)
    backend, error = _normalize_pairing_backend_url(claim["backend_url"])
    if error or backend is None:
        return {"ok": False, "error": error or "invalid_pairing_backend_url"}
    return _redeem_pairing_claim(claim, backend, claim["redeem_request"])


def _redeem_pairing_claim(
    claim: Mapping[str, Any], backend: Any, request_payload: Mapping[str, Any],
) -> dict[str, Any]:
    """Send only the exact request whose recovery inputs are already durable."""
    origin_service = request_payload["origin_service"]
    _check_pairing_home()
    try:
        result = _json_request(
            f"{backend.base_url}/api/v1/pairing/redeem",
            dict(request_payload),
            connection_target=backend,
        )
    except BackendRequestError as exc:
        _check_pairing_home()
        if claim.get("personal_claim"):
            # Recovery is also reachable from the existing pair route and CLI.
            # The raw upstream body/detail may contain the one-use key or credentials.
            reason = exc.payload.get("error")
            if reason not in ("pairing_key_expired", "registration_indeterminate", "pairing_redeem_pending"):
                reason = "pairing_request_failed"
            failure = {"ok": False, "error": reason, "status": exc.status}
        else:
            failure = {**exc.payload, "ok": False, "status": exc.status}
        retry_after = exc.payload.get("retry_after_seconds")
        if (
            claim.get("redeem_request") and exc.status == 409
            and exc.payload.get("error") == "pairing_redeem_pending"
            and type(retry_after) is int and 1 <= retry_after <= 60
        ):
            return {
                "ok": False, "error": "pairing_redeem_pending", "status": 409,
                "retry_after_seconds": retry_after,
                "pairing": {"ok": False, "recoverable": True, "cause": "pairing_redeem_pending"},
            }
        # This answer is about the exact constrained request. It says no
        # more replay, NOT that the issuer never committed or rolled back.
        code = exc.payload.get('error')
        if (not claim.get('desktop_enrollment') and exc.status == 400 and code == 'pairing_key_expired'
                and claim.get('redeem_request')):
            # Non-Desktop: retire the unused key. Legacy Desktop instead seals
            # dispatch-specific expiry below and retains its enrollment.
            return _pairing_failure_after_claim(claim, failure)
        if ((claim.get('personal_claim') or {}).get('binding_disposition') in ('existing', 'new')
                and ((exc.status == 409 and code == 'registration_indeterminate') or
                     (exc.status in (400, 401, 403, 404, 409, 410, 422)
                      and isinstance(code, str) and code in _DEFINITIVE_PAIRING_REDEEM_ERRORS))):
            with _pairing_persist_lock():
                current, error = _read_pending_pairing_record()
                if error or current != claim:
                    return {'ok': False, 'error': 'local_binding_changed', 'status': 409}
                _write_pending_pairing_record({**claim, 'replay_outcome': 'issuer_replay_refused'})
            return {'ok': False, 'error': 'issuer_replay_refused', 'status': 409}
        # Legacy "invalid"/"used" errors collapse several histories. Only the
        # request-bound expired/unconsumed proof permits Desktop grant renewal.
        definitive = (
            (exc.status == 400 and exc.payload.get("error") == "pairing_key_expired"
             and exc.payload.get("ok", False) is False)
            if claim.get("redeem_request")
            else _is_definitive_pairing_redeem_failure(exc)
        )
        if definitive:
            if claim.get("desktop_enrollment"):
                return _record_desktop_reply(claim, failure, "expired_unconsumed", legacy_failure="pairing_key_expired")
            return _pairing_failure_after_claim(claim, failure)
        outcome = {
            **failure,
            "error": "pairing_redeem_indeterminate",
            "pairing": {"ok": False, "recoverable": bool(claim.get("redeem_request")), "cause": failure.get("error")},
        }
        if (claim.get("desktop_enrollment") and 300 <= exc.status < 500 and exc.status not in (408, 429)
                and not (exc.status == 409 and exc.payload.get("error") == "pairing_redeem_pending")):
            return _record_desktop_reply(claim, outcome, "ended_unknown")
        return outcome
    except Exception as exc:
        outcome = {
            "ok": False,
            "error": "pairing_redeem_indeterminate",
            **({} if claim.get("personal_claim") else {"detail": str(exc)}),
            "pairing": {"ok": False, "recoverable": bool(claim.get("redeem_request")), "cause": "pairing_request_failed"},
        }
        if claim.get("desktop_enrollment") and isinstance(exc, _CompletedInvalidBackendReply):
            # Preserve the existing public recovery response. A completed body is
            # distinct from a lost reply only in this protected record.
            return _record_desktop_reply(claim, outcome, "ended_unknown")
        return outcome
    _check_pairing_home()
    personal = claim.get("personal_claim") or {}
    disposition = personal.get("binding_disposition")
    if disposition is not None and (not isinstance(result, Mapping) or result.get("binding_disposition") != disposition):
        # Network dispatch may already have committed. Preserve the exact replay journal;
        # an unrecognized receipt neither permits local publication nor proves rollback.
        return {"ok": False, "error": "pairing_redeem_indeterminate", "pairing": {"ok": False, "recoverable": True}}
    normalized_result, response_error = _validate_pairing_response(result)
    if disposition is not None and (response_error or normalized_result["instance_id"] != personal["instance_id"]
            or normalized_result["public_url"] != personal["public_url"]):
        return {"ok": False, "error": "pairing_redeem_indeterminate", "pairing": {"ok": False, "recoverable": True}}
    if response_error:
        failure = {"ok": False, "error": "invalid_pairing_response", "detail": response_error}
        if claim.get("desktop_enrollment"):
            return _record_desktop_reply(claim, failure, "ended_unknown", legacy_failure="invalid_pairing_response")
        return _pairing_failure_after_claim(claim, failure)
    assert normalized_result is not None
    personal = claim.get("personal_claim")
    if personal and (normalized_result["instance_id"] != personal["instance_id"]
                     or normalized_result["public_url"] != personal["public_url"]):
        # This is an invalid response to the saved pairing request, not a new
        # user-facing recovery state. Legacy Resume already localizes this code.
        return _pairing_failure_after_claim(claim, {"ok": False, "error": "invalid_pairing_response"})
    instance_kind = _normalized_instance_kind(result.get("instance_kind"))
    origin_update = result.get("tunnel_origin_update")
    if isinstance(origin_update, dict) and origin_update.get("ok") is False:
        if claim.get("desktop_enrollment"):
            # An origin sub-result is not a redemption expiry, whatever text it carries.
            return _record_desktop_reply(claim, {"ok": False, "error": "tunnel_origin_update_failed"},
                                         "ended_unknown", legacy_failure="tunnel_origin_update_failed")
        return _pairing_failure_after_claim(claim, {
            "ok": False,
            "error": "tunnel_origin_update_failed" if personal else str(origin_update.get("error") or "tunnel_origin_update_failed"),
            "pairing": {"ok": False, "origin_service": origin_service},
        })
    pairing_result: dict[str, Any] = {
        **normalized_result,
        "backend_url": backend.base_url,
        "instance_kind": instance_kind,
    }
    return _persist_pairing(
        pairing_result,
        device_name=claim["device_name"],
        operation_id=claim["operation_id"],
        expected_claim=claim,
    )


def _identity_for(record: Mapping[str, Any], config: V2Config) -> dict[str, Any]:
    """This computer's binding as the journal's own claim saw it.

    A damaged source is known by its references, also when its credentials can be opened again: once the key is
    redeemed, avibe.bot has ended them. Whatever else stands here, such as the new binding, is read as ever.
    """
    cloud = config.remote_access.vibe_cloud
    if record.get("source_damaged"):
        source = _identity_by_reference(cloud)
        if _pairing_identity_fingerprint(source) == record["source_fingerprint"]:
            return source
    return _pairing_identity_from_cloud(cloud)


def _wake_handover():
    # The normal definitions bridge can wait for another process. Never put
    # that wait (or the worker itself) on the publication path.
    def send():
        try:
            from core.inbox_events import publish_definitions_updated
            publish_definitions_updated(definition_type='binding-handover')
        except Exception:
            logger.debug('Binding handover hint unavailable')

    try:
        threading.Thread(target=send, name='binding-handover-hint', daemon=True).start()
    except RuntimeError:
        pass  # The durable order also has a periodic consumer.


def _persist_pairing_impl(
    result: Mapping[str, Any] | None,
    *,
    device_name: str,
    operation_id: str | None = None,
    expected_claim: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Claim, apply, and retire one pending pairing under the config lock."""
    from storage.importer import ensure_sqlite_state

    _check_pairing_home()
    try:
        ensure_sqlite_state()
    except Exception as exc:
        if result is not None:
            return {
                "ok": False,
                "error": "pairing_redeem_indeterminate",
                "detail": f"local binding storage failed after redeem: {exc}",
                "pairing": {"ok": False, "recoverable": False},
            }
        return {"ok": False, "error": "pairing_recovery_unavailable", "detail": str(exc)}

    _check_pairing_home()
    try:
        with config_file_lock():
            pass
    except Exception as exc:
        if result is not None:
            return {
                "ok": False,
                "error": "pairing_redeem_indeterminate",
                "detail": f"local config lock was unavailable after redeem: {exc}",
                "pairing": {"ok": False, "recoverable": False},
            }
        return {"ok": False, "error": "pairing_recovery_unavailable", "detail": str(exc)}

    config: V2Config | None = None
    start_result: dict[str, Any] | None = None
    with _pairing_persist_lock():
        record, record_error = _read_pending_pairing_record()
        if record_error:
            if result is not None:
                return {
                    "ok": False,
                    "error": "pairing_redeem_indeterminate",
                    "detail": record_error,
                    "pairing": {"ok": False, "recoverable": False},
                }
            return {"ok": False, "error": "pairing_recovery_invalid", "detail": record_error}
        if result is None and operation_id is not None and (
            record is None or record.get("operation_id") != operation_id
        ):
            return {
                "ok": False,
                "error": "pairing_superseded_after_redeem",
                "detail": "the selected duplicate operation no longer owns recovery",
                "pairing": {"ok": False, "recoverable": False},
            }
        if record is None:
            if result is not None:
                return {
                    "ok": False,
                    "error": "pairing_superseded_after_redeem",
                    "detail": "the local pairing claim was retired before the redeem response returned",
                    "pairing": {"ok": False, "recoverable": False},
                }
            return {"ok": False, "error": "missing_pairing_key"}

        enrollment = record.get("personal_claim") or record.get("desktop_enrollment")
        if enrollment:
            from vibe import desktop_local_instance

            if desktop_local_instance._installation_id() != enrollment["installation_id"]:
                return {"ok": False, "error": "local_binding_changed", "status": 409}

        if result is not None:
            if (
                operation_id is None
                or record.get("operation_id") != operation_id
                or record.get("phase") != "prepared"
                or (expected_claim is not None and not _same_pairing_claim_request(record, expected_claim))
                or (expected_claim is not None and expected_claim.get("desktop_enrollment")
                    and not desktop_redeem_evidence.same_request(record, expected_claim))
            ):
                return {
                    "ok": False,
                    "error": "pairing_superseded_after_redeem",
                    "detail": "the local pairing claim no longer owns publication",
                    "pairing": {"ok": False, "recoverable": False},
                }
            try:
                current_config = V2Config.load()
            except FileNotFoundError:
                current_config = V2Config.default()
            except Exception as exc:
                return {
                    "ok": False,
                    "error": "pairing_superseded_after_redeem",
                    "detail": f"current pairing identity unavailable: {exc}",
                    "pairing": {"ok": False, "recoverable": False},
                }
            current_identity = _identity_for(record, current_config)
            if _pairing_identity_fingerprint(current_identity) != record["source_fingerprint"]:
                return {
                    "ok": False,
                    "error": "pairing_superseded_after_redeem",
                    "detail": "the source pairing changed before the redeem response was published",
                    "pairing": {"ok": False, "recoverable": False},
                }
            session_secret = str(record.get("session_secret") or secrets.token_urlsafe(32))
            # First pair enables access. A prior complete pairing keeps its own preference,
            # including Off. Seal that choice alongside the credentials for crash replay.
            was_bound = bool(current_identity.get("instance_id") and current_identity.get("instance_secret"))
            target_identity = _pairing_target_identity(
                result, session_secret, enabled=bool(current_identity["enabled"]) if was_bound else True,
            )
            record = {
                **record,
                "phase": "redeemed",
                "source_was_bound": was_bound,
                "pairing": _pairing_response_payload(result, session_secret),
                "target_identity": target_identity,
                "target_fingerprint": _pairing_identity_fingerprint(target_identity),
                "redeemed_at": time.time(),
            }
            try:
                _write_pending_pairing_record(record)
            except Exception as exc:
                return {
                    "ok": False,
                    "error": "pairing_redeem_indeterminate",
                    "detail": f"redeemed response was not durably published: {exc}",
                    "pairing": {"ok": False, "recoverable": False},
                }

        phase = record.get("phase")
        if phase == "retirement_pending":
            if not _retire_pending_pairing(operation_id=str(record["operation_id"])):
                return {
                    "ok": False,
                    "error": "pairing_retirement_failed",
                    "detail": "pending pairing retirement marker could not be retired",
                    "pairing": {
                        "ok": False, "applied": False, "recoverable": False,
                        "retirement_pending": True,
                    },
                }
            return {
                "ok": False,
                "error": "pairing_failure_retired",
                "pairing": {"ok": False, "recoverable": False},
            }
        if phase == "prepared":
            return {
                "ok": False,
                "error": "pairing_recovery_not_ready",
                "detail": "the pending operation has not produced a recoverable redeem response",
                "pairing": {"ok": False, "recoverable": False},
            }
        if phase == "revoked":
            return {
                "ok": False,
                "error": "pairing_recovery_revoked",
                "detail": "the pending recovery was invalidated by a local unpair operation",
                "pairing": {"ok": False, "recoverable": False},
            }
        prepared = None
        if phase == 'redeemed':
            from vibe.system_secrets import REMOTE_FIELDS, SystemSecretStore
            store = SystemSecretStore()
            if store.allow_remote_access_sealing:
                prepared = {item.key: record['pairing'][item.field] for item in REMOTE_FIELDS}

    # The redeem receipt is durable. Do not hold the publisher lock over
    # Keychain IPC; recheck both the receipt and source identity afterwards.
    if prepared:
        try:
            prepared = store.prepare_live(prepared)
        except Exception as exc:
            # As without avault: a computer that keeps nothing sealed is bound all the same, and the service seals it
            # once that works. In place of sealed credentials the publication below refuses this. Not a warning: a
            # terminal would print it right above "Binding saved".
            logger.info('Remote access credentials could not be sealed while binding: %s', type(exc).__name__)
            prepared = {}
    with _pairing_persist_lock():
        if _read_pending_pairing_record() != (record, None):
            return {'ok': False, 'error': 'pairing_superseded_after_redeem', 'status': 409}
        try:
            current_config = V2Config.load()
        except FileNotFoundError:
            current_config = V2Config.default()
        except Exception as exc:
            return {
                "ok": False,
                "error": "pairing_recovery_unavailable",
                "detail": f"current pairing config could not be read: {exc}",
            }
        current_identity = _identity_for(record, current_config)
        target_identity = record["target_identity"]
        current_fingerprint = _pairing_identity_fingerprint(current_identity)
        target_fingerprint = record["target_fingerprint"]
        if phase == "redeemed" and current_fingerprint != target_fingerprint:
            if current_fingerprint != record["source_fingerprint"]:
                return {
                    "ok": False,
                    "error": "pairing_superseded_after_redeem",
                    "detail": "a different local identity now owns the pending operation",
                    "pairing": {"ok": False, "recoverable": False},
                }
            _check_pairing_home()
            try:
                # Fail before retiring the source binding. A retry may have lost
                # custody since the redeem.
                if prepared is not None and (prepared or current_config.remote_access.vibe_cloud.has_sealed_credentials()):
                    if not all(prepared.get(item.key) for item in REMOTE_FIELDS):
                        raise ValueError('Cannot publish a partial or downgraded pairing')
                from vibe.instance_address import cleanup_publication_lock
                # Try, never wait in reverse lock order: a #4114 worker may
                # own the lifecycle lock while reconciling an old connector.
                # The receipt is already sealed; retry publication when it drains.
                with _connector_lifecycle(timeout=0), cleanup_publication_lock():
                    _check_pairing_home()
                    if record.get("source_damaged"):
                        if target_identity["instance_id"] != current_identity["instance_id"]:
                            return {"ok": False, "error": "local_binding_changed", "status": 409}
                        from storage import device_registry

                        from vibe.account_session_revoke import pairing_epoch_for_identity

                        # Nobody can compute the name they are filed under any more, and no other binding is here.
                        device_registry.retire_every_binding(
                            record["source_fingerprint"], now=int(time.time()), successor=pairing_epoch_for_identity(
                                target_identity["backend_url"], target_identity["instance_id"], target_identity["instance_secret"]))
                    elif current_identity.get("instance_id"):
                        from storage import device_registry
                        predecessor = device_binding(current_config)
                        if record.get("source_registry_binding", predecessor) != predecessor:
                            return {"ok": False, "error": "local_binding_changed", "status": 409}
                        from vibe.account_session_revoke import pairing_epoch, pairing_epoch_for_identity

                        source_epoch = pairing_epoch(current_config)
                        target_epoch = pairing_epoch_for_identity(
                            target_identity['backend_url'], target_identity['instance_id'], target_identity['instance_secret'],
                        )
                        device_registry.retire_binding(
                            predecessor, epoch=source_epoch if source_epoch != target_epoch else None, now=int(time.time()),
                        )
                    from vibe import connection_settings as cs
                    version, pins = cs.journal.for_binding_cutover(current_config)
                    if version is not None or 'connection_file' in record:
                        record = {**record, 'connection_file': version}
                        _write_pending_pairing_record(record)  # before the single config publication
                    if current_config.remote_access.vibe_cloud.public_relay_trial:
                        _check_pairing_home()
                        cs.adopt_host_enrollment()  # legacy adoption belongs only to the old credential
                    payload = _config_for_pairing_record(record)
                    payload['remote_access']['vibe_cloud'].update(pins)
                    # #4114 can restore a previously saved outbound interface
                    # even while it is offline. This is not a new network edit.
                    _check_pairing_home()
                    options = {'validate_remote_access_network': False} if pins else {}
                    if prepared is not None:
                        options['_pairing_prepared'] = prepared
                    # Commit intent with the credentials on every publication, even
                    # when there was no readable predecessor. Session rotation (Off)
                    # does not change the issuer pairing epoch. No Health I/O here.
                    from vibe.account_session_revoke import pairing_epoch_for_identity
                    epoch = pairing_epoch_for_identity(
                        target_identity['backend_url'], target_identity['instance_id'], target_identity['instance_secret'])
                    previous = current_config.remote_access.vibe_cloud
                    prior = '' if record.get('source_damaged') else pairing_epoch_for_identity(
                        current_identity.get('backend_url') or '', current_identity.get('instance_id'),
                        current_identity.get('instance_secret')) or ''
                    # A different issuer cannot speak for this pool, including
                    # after another pairing to that issuer. Reset starts afresh.
                    origin = previous.backend_url.rstrip('/') if previous.instance_id else 'https://avibe.bot'
                    if (origin != target_identity['backend_url'].rstrip('/') or
                            str(previous._health_handover).startswith('foreign:')):
                        prior = 'foreign'
                    options['_pairing_handover'] = f'{prior}:{epoch}:{target_fingerprint}'
                    config = api.save_config(payload, **options)
                    if prepared and all(prepared.values()):
                        from vibe.system_secrets import pin_pairing_publication
                        pin_pairing_publication(config, prepared, record['pairing'])
            except Exception as exc:
                logger.warning("pairing save failed after the redeem", exc_info=True)
                return {
                    "ok": False,
                    "error": "pairing_save_failed_after_redeem",
                    "detail": str(exc),
                    "orphaned_binding": {
                        "instance_id": str(record["pairing"]["instance_id"]),
                        "device_name": str(record.get("device_name") or device_name),
                    },
                    "pairing": {"ok": False, "recoverable": True},
                }
        else:
            config = current_config

        persisted_identity = _pairing_identity_from_cloud(config.remote_access.vibe_cloud)
        if _pairing_identity_fingerprint(persisted_identity) != target_fingerprint:
            if persisted_identity.get("instance_id") != target_identity.get("instance_id"):
                detail = "persisted_instance_mismatch"
            else:
                detail = "persisted_pairing_identity_mismatch"
            return {
                **status(config),
                "ok": False,
                "error": "pairing_reconciliation_failed",
                "detail": detail,
                "pairing": {"ok": False, "reconciling": True},
            }
        if record.get('connection_file'):
            from vibe import connection_settings as cs
            try:
                _check_pairing_home()
                cs.journal.retire_version(record['connection_file'])
            except OSError:
                return {'ok': False, 'error': 'pairing_retirement_failed', 'pairing': {'recoverable': True}}
        instance_kind = _normalized_instance_kind(record["pairing"].get("instance_kind"))
        _check_pairing_home()
        try:
            transition = _transition_instance_binding(
                instance_id=str(record["pairing"]["instance_id"]),
                instance_kind=instance_kind,
                previous_instance_id=str(record.get("source_instance_id") or "") or None,
                hold_config_lock=False,
            )
        except Exception:
            logger.warning("Remote instance binding transition failed after pairing", exc_info=True)
            return {
                **status(config),
                "ok": False,
                "error": "pairing_reconciliation_failed",
                "pairing": {"ok": False, "reconciling": True},
            }
        if not transition.get("ok"):
            return {
                **status(config),
                "ok": False,
                "error": "pairing_reconciliation_failed",
                "detail": transition.get("error"),
                "pairing": {"ok": False, "reconciling": True},
            }
        if phase == "redeemed":
            applied_record = {
                **record,
                "phase": "applied",
                "applied_at": time.time(),
            }
            try:
                _write_pending_pairing_record(applied_record)
            except Exception as exc:
                return {
                    **status(config),
                    "ok": False,
                    "error": "pairing_retirement_failed",
                    "detail": str(exc),
                    "pairing": {"ok": False, "reconciling": True},
                }
            record = applied_record
        if personal := record.get("personal_claim"):
            # Every completion path (including the old Resume route) passes here.
            # Preserve durable attribution before retiring the only journal that links
            # this claim to this exact credential generation. A failed write is resumable.
            from vibe.personal_claim_client import ClaimError
            from vibe.personal_claims import record_bound
            _check_pairing_home()
            try:
                record_bound(personal["claim_id"], persisted_identity, **(
                    {"disposition": personal["binding_disposition"]} if "binding_disposition" in personal else {}
                ))
            except (OSError, ClaimError):
                return {"ok": False, "error": "pairing_retirement_failed", "pairing": {"recoverable": True}}
        from vibe.binding_health import clear_after_publication
        from vibe.binding_unbind import clear_result
        _check_pairing_home()
        if tunnel_renewal.ENABLED:
            try:
                tunnel_renewal.retire()
            except OSError:
                pass  # A leftover from the previous pairing is fenced by its epoch.
        try:
            clear_after_publication()
            clear_result()  # A later local-only reset must not revive the old unbind result.
        except OSError:
            return {"ok": False, "error": "pairing_retirement_failed", "pairing": {"recoverable": True}}
        if not _retire_pending_pairing(operation_id=str(record["operation_id"])):
            return {
                **status(config),
                "ok": False,
                "error": "pairing_retirement_failed",
                "detail": "pending pairing record could not be retired",
                "pairing": {"ok": False, "reconciling": True},
            }

    assert config is not None
    _check_pairing_home()
    _wake_handover()
    start_result = None
    if config.remote_access.vibe_cloud.enabled:
        # Older sealed records have no source credential flag: preserve their
        # conservative Off behavior when an instance ID was already present.
        was_bound = record.get('source_was_bound', bool(record['source_instance_id']))
        on_cli_bound = getattr(_pairing_worker, "on_cli_bound", None)
        if on_cli_bound is not None and (not was_bound or connector_requested()):
            if _queue_connector_after_cli_pairing(config, was_bound=was_bound):
                start_result = {"pending": True, "started": False}
            # A closed terminal can interrupt this write. Publish any handoff
            # first, and still report the binding before a foreground download.
            on_cli_bound()
        if start_result is None:
            start_result = _continue_requested_after_pairing(config) if was_bound else start(config)
        if start_result is not None:
            _check_pairing_home()
            _report_runtime_status_async(config, event="pair", last_error=start_result.get("error"))
    result = _pairing_result_status(config, start_result=start_result)
    if disposition := (record.get("personal_claim") or {}).get("binding_disposition"):
        result["binding_disposition"] = disposition
    return result


@publication_operation
def _persist_pairing(
    result: Mapping[str, Any] | None,
    *,
    device_name: str,
    operation_id: str | None = None,
    expected_claim: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    try:
        return _persist_pairing_impl(
            result,
            device_name=device_name,
            operation_id=operation_id,
            expected_claim=expected_claim,
        )
    except _PairingLockUnavailable as exc:
        if result is not None:
            return {
                "ok": False,
                "error": "pairing_redeem_indeterminate",
                "detail": f"local config lock was unavailable after redeem: {exc}",
                "pairing": {"ok": False, "recoverable": False},
            }
        return {"ok": False, "error": "pairing_recovery_unavailable", "detail": str(exc)}


def _session_signature(secret: str, payload: str) -> str:
    return hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()


_ORGANIZATION_SESSION_CLAIM_KEYS = (
    "vibe_organization_id",
    "vibe_organization_member_id",
    "vibe_organization_role",
    "vibe_group_ids",
    "vibe_membership_version",
)


def _oidc_claim_string(value: Any, *, reason: str, limit: int = 200) -> str:
    if not isinstance(value, str):
        raise OAuthCodeExchangeError(reason)
    cleaned = value.strip()
    if not cleaned or len(cleaned) > limit or any(ord(char) < 32 or ord(char) == 127 for char in cleaned):
        raise OAuthCodeExchangeError(reason)
    return cleaned


def session_claims_from_oidc(config: V2Config, claims: Mapping[str, Any]) -> dict[str, Any]:
    """Select and validate the OIDC claims safe to retain in the local cookie.

    Current paired control planes must satisfy the frozen claim shape. Only the
    selected values are copied, so unrelated ID-token data never enters the
    local browser session.
    """

    instance_id = _oidc_claim_string(claims.get("vibe_instance_id"), reason="invalid_instance_id")
    if instance_id != config.remote_access.vibe_cloud.instance_id:
        raise OAuthCodeExchangeError("invalid_instance_id")
    instance_role = normalize_instance_role(
        _oidc_claim_string(claims.get("vibe_instance_role"), reason="invalid_instance_role")
    )
    if instance_role is None:
        raise OAuthCodeExchangeError("invalid_instance_role")
    access_source_raw = claims.get("vibe_instance_access_source")
    # An explicit null is not equivalent to an omitted organization claim. It
    # is a malformed frozen-claim shape and must not silently downgrade into a
    # base-only session.
    organization_claim_present = any(key in claims for key in _ORGANIZATION_SESSION_CLAIM_KEYS)
    if access_source_raw is None:
        raise OAuthCodeExchangeError("invalid_instance_access_source")
    access_source = _oidc_claim_string(access_source_raw, reason="invalid_instance_access_source")
    if access_source not in _INSTANCE_ACCESS_SOURCES:
        raise OAuthCodeExchangeError("invalid_instance_access_source")

    session_claims: dict[str, Any] = {
        "vibe_instance_id": instance_id,
        "vibe_instance_role": instance_role,
        "vibe_instance_access_source": access_source,
    }
    raw_authorization_revision = claims.get(_AUTHORIZATION_REVISION_KEY)
    if raw_authorization_revision is None:
        if _authorization_revision_sync_configured(config):
            raise OAuthCodeExchangeError("invalid_authorization_revision")
    else:
        try:
            session_claims[_AUTHORIZATION_REVISION_KEY] = _normalize_authorization_revision(
                raw_authorization_revision
            )
        except ValueError as exc:
            raise OAuthCodeExchangeError("invalid_authorization_revision") from exc
    if not organization_claim_present:
        return session_claims
    organization_id = _oidc_claim_string(claims.get("vibe_organization_id"), reason="invalid_organization_claims")
    member_id = _oidc_claim_string(claims.get("vibe_organization_member_id"), reason="invalid_organization_claims")
    role = _oidc_claim_string(claims.get("vibe_organization_role"), reason="invalid_organization_claims")
    if role not in _ORGANIZATION_ROLES:
        raise OAuthCodeExchangeError("invalid_organization_claims")
    raw_group_ids = claims.get("vibe_group_ids")
    if not isinstance(raw_group_ids, list) or len(raw_group_ids) > 256:
        raise OAuthCodeExchangeError("invalid_organization_claims")
    group_ids = [_oidc_claim_string(group_id, reason="invalid_organization_claims") for group_id in raw_group_ids]
    if len(set(group_ids)) != len(group_ids):
        raise OAuthCodeExchangeError("invalid_organization_claims")
    session_claims.update(
        {
            "vibe_organization_id": organization_id,
            "vibe_organization_member_id": member_id,
            "vibe_organization_role": role,
            "vibe_group_ids": group_ids,
        }
    )
    membership_version = claims.get("vibe_membership_version")
    if membership_version is not None:
        if isinstance(membership_version, int) and not isinstance(membership_version, bool):
            membership_version = str(membership_version)
        session_claims["vibe_membership_version"] = _oidc_claim_string(
            membership_version,
            reason="invalid_organization_claims",
        )
    return session_claims


def session_authorization_revision_state(
    config: V2Config,
    payload: Mapping[str, Any],
    *,
    now: float | None = None,
) -> str:
    """Classify signed remote claims against the fresh device watermark.

    Returns one of ``not_configured`` (no paired revision sync), ``unsigned``
    (the claims carry no usable revision), ``unavailable`` (the fresh device
    watermark could not be read — a recoverable connectivity state, not
    evidence that authorization changed), ``current``, or ``mismatch``.
    """

    if not _authorization_revision_sync_configured(config):
        return "not_configured"
    try:
        signed_revision = _normalize_authorization_revision(
            payload.get(_AUTHORIZATION_REVISION_KEY)
        )
    except ValueError:
        return "unsigned"
    current_revision = current_authorization_revision(config, now=now)
    if current_revision is None:
        return "unavailable"
    return "current" if signed_revision == current_revision else "mismatch"


def session_authorization_is_current(
    config: V2Config,
    payload: Mapping[str, Any],
    *,
    now: float | None = None,
) -> bool:
    """Return whether signed remote claims match the fresh device watermark."""

    return session_authorization_revision_state(config, payload, now=now) in {
        "current",
        "not_configured",
    }


def _encode_session_cookie(secret: str, payload: Mapping[str, Any]) -> str:
    payload_text = urllib.parse.quote(json.dumps(payload, separators=(",", ":")), safe="")
    signature = _session_signature(secret, payload_text)
    cookie_value = f"{payload_text}.{signature}"
    if len(cookie_value.encode("ascii")) > SESSION_COOKIE_MAX_VALUE_BYTES:
        raise OAuthCodeExchangeError("session_cookie_too_large")
    return cookie_value


_SESSION_AUTHORIZATION_CLAIM_KEYS = (
    "vibe_instance_id",
    "vibe_instance_role",
    "vibe_instance_access_source",
    "vibe_instance_authorization_revision",
    *_ORGANIZATION_SESSION_CLAIM_KEYS,
)


def _authorization_revision_from_claims(claims: Mapping[str, Any]) -> int | None:
    try:
        return _normalize_authorization_revision(claims.get(_AUTHORIZATION_REVISION_KEY))
    except ValueError:
        return None


def _authorization_checked_revision(claims: Mapping[str, Any]) -> int | None:
    try:
        checked_revision = _normalize_authorization_revision(
            claims.get(_AUTHORIZATION_CHECKED_REVISION_KEY)
        )
    except ValueError:
        checked_revision = None
    if checked_revision is not None:
        return checked_revision
    return _authorization_revision_from_claims(claims)


def _store_scoped_authorization(
    config: V2Config,
    *,
    reference: str | None,
    subject: str,
    email: str,
    claims: Mapping[str, Any],
    authorization_state: str,
    checked_at: int,
    instance_kind: str | None = None,
    expected_binding_generation: int | None = None,
) -> str:
    from storage import remote_access_authorization_service

    stored_claims = dict(claims)
    persisted_kind = _normalized_instance_kind(instance_kind) or _normalized_instance_kind(
        config.remote_access.vibe_cloud.instance_kind
    )
    if persisted_kind is not None:
        stored_claims["vibe_instance_kind"] = persisted_kind
    scope_kind = "instance"
    scope_ref = str(config.remote_access.vibe_cloud.instance_id or "")
    if expected_binding_generation is None:
        # Recapturing live generation here is the TOCTOU: a transition can
        # complete between the caller's persist-kind CAS and this write, and
        # the recaptured gen would let a stale response resurrect a current
        # row. Callers that produced claims via network/IO must pass the
        # generation they captured BEFORE that IO. Local cookie/legacy paths
        # capture immediately before this call.
        raise remote_access_authorization_service.InstanceBindingChangedError(
            "expected_binding_generation_required"
        )
    return remote_access_authorization_service.upsert_scoped(
        reference=reference,
        instance_id=str(config.remote_access.vibe_cloud.instance_id),
        subject=subject,
        email=email,
        scope_kind=scope_kind,
        scope_ref=scope_ref,
        authorization_state=authorization_state,
        claims=stored_claims,
        last_checked_at=checked_at,
        updated_at=checked_at,
        expected_binding_generation=expected_binding_generation,
    )


def make_session_cookie(
    config: V2Config,
    email: str,
    subject: str,
    *,
    session_claims: Mapping[str, Any],
    device_headers: Mapping[str, str] | None = None,
    account_session_ref: str | None = None,
    account_enroll_before: int | None = None,
    previous: Mapping[str, Any] | None = None,
    owner_signed_out: Mapping[str, Any] | None = None,
    browser: str | None = None,
    origin: Any = None,
) -> str:
    """Issue a new session. ``previous`` (from :func:`same_browser_session`) is the session this
    browser already holds; the new one takes over its device row and it is signed out. ``browser`` is
    the private cookie this browser carries, ``origin`` from where it came (``storage.known_devices``)."""
    cloud, _ = resolve_remote_access(config)
    if not cloud.session_secret:
        raise ValueError("Remote access session secret is not configured")
    issued_at = int(time.time())
    validated_claims = session_claims_from_oidc(config, session_claims)
    revision = _authorization_revision_from_claims(validated_claims)
    if revision is not None:
        try:
            _replace_authorization_revision(config, revision)
        except ValueError as exc:
            raise OAuthCodeExchangeError("stale_authorization_revision") from exc
    stored_claims = {**validated_claims, "claims_issued_at": issued_at}
    from storage import remote_access_authorization_service

    request_binding_generation = (
        remote_access_authorization_service.current_instance_binding_generation(
            ensure=False
        )
    )
    reference = _store_scoped_authorization(
        config,
        reference=None,
        subject=subject,
        email=email,
        claims=stored_claims,
        authorization_state="current",
        checked_at=issued_at,
        expected_binding_generation=request_binding_generation,
    )
    payload = {
        "email": email,
        "sub": subject,
        "instance_id": cloud.instance_id,
        "iat": issued_at,
        "exp": _session_expiry(
            issued_at,
            now=issued_at,
            instance_kind=cloud.instance_kind,
        ),
        "auth_time": issued_at,
        "claims_issued_at": issued_at,
        "device_registered": True,
        # Written down with its device, so no request of it ever does that again.
        **({"device_known": True} if browser else {}),
        _SESSION_BROWSER_ID_KEY: secrets.token_urlsafe(24),
        _SESSION_AUTHORIZATION_REFERENCE_KEY: reference,
    }
    cookie = _encode_session_cookie(cloud.signing_secret, payload)
    register_device_session(config, payload, validated_claims, device_headers or {}, fresh=True,
                            account_session_ref=account_session_ref, account_enroll_before=account_enroll_before,
                            previous=previous, owner_signed_out=owner_signed_out, browser=browser, origin=origin)
    return cookie


def device_binding(config: V2Config) -> str:
    from vibe.device_metadata import binding_key

    cloud = require_remote_access(config)
    return binding_key(cloud.instance_id, cloud.session_secret)


class NewDeviceWaits(Exception):
    """Signed in correctly, and not confirmed here yet: written down, and without a session."""


def register_device_session(config, identity, claims, headers, *, fresh=True, account_session_ref=None,
                            account_enroll_before=None, previous=None, owner_signed_out=None, browser=None, origin=None):
    from vibe.account_session_revoke import credential_scope
    from storage import device_health_registry, device_registry
    from storage.db import get_cached_sqlite_engine
    from vibe.device_metadata import describe

    if not fresh:
        raise PermissionError("session_registration_requires_sign_in")
    epoch, generation = credential_scope(config) if browser or account_session_ref else (None, None)
    notify_epoch = epoch if browser else None
    if browser and not notify_epoch:
        logger.warning("a sign-in without a device secret: a new device would be recorded and no mail sent")
    replaced = device_registry.record_session(
        device_binding(config), identity, claims['vibe_instance_role'], describe(headers),
        expires_at=identity['auth_time'] + SESSION_ABSOLUTE_TTL_SECONDS, now=int(time.time()), fresh=True,
        epoch=epoch if account_session_ref else None, reference=account_session_ref, proof_generation=generation,
        account_enroll_before=account_enroll_before, previous=previous,
        owner_signed_out=owner_signed_out, browser=browser, origin=origin,
        notify_epoch=notify_epoch,
    )
    if browser:
        from vibe.new_device_notices import notify_committed as new_device_committed
        new_device_committed()
    if replaced == device_registry.WAITS:
        raise NewDeviceWaits
    if replaced == device_registry.ENDED:
        from storage.device_account_signout import AccountSignInEnded
        from vibe.account_signout_worker import notify_committed
        notify_committed()
        raise AccountSignInEnded('account_session_signed_out')
    if replaced:
        # Committed: close the replaced session's streams, then clear its unused Health codes.
        old_sid, pending = replaced
        publish_browser_session_revoked(old_sid)
        device_health_registry.finish_pending(get_cached_sqlite_engine(), pending)


def sign_out_as_host(config, binding, device_id, *, actor=None, prepare=None) -> list[str]:
    """Sign one device out as this computer itself does, avibe.bot's sign-in of it included. Returns the sessions it ended."""
    from core import device_channel_release
    from storage import device_registry
    from vibe.account_session_revoke import credential_scope

    epoch, generation = credential_scope(config)
    retired, selection = None, {}
    if device_channel_release.SHIPS_V1:
        from storage.device_cutover import open_paired_source

        retired, selection = set(), {"open_source": open_paired_source}
    ids, _, _, _ = device_registry.sign_out(
        binding, None, owner=True, caller=None, device_id=device_id, now=int(time.time()),
        lifetime=SESSION_ABSOLUTE_TTL_SECONDS, delegate=True, host_epoch=epoch, receipt_scope=epoch,
        by_owner=True, prepare=prepare, actor=actor, retired_channel_devices=retired, proof_generation=generation, **selection)
    return ids


def end_confirmed_device(config, binding, key, *, actor) -> list[str]:
    """A no that came after a yes: the device is in already, so it is signed out, under whatever id the list has for it now."""
    from storage import device_guard
    from storage.db import get_cached_sqlite_engine

    for _ in range(3):
        with get_cached_sqlite_engine().connect() as conn:
            row = device_guard.by_key(conn, binding, key)
        if row is None or not row["session_id"]:
            return []
        if ids := sign_out_as_host(config, binding, row["device_id"], actor=actor):
            return ids
    raise RuntimeError("the device could not be signed out")


def signed_out_session(config: V2Config, cookie_value: str | None) -> dict[str, Any] | None:
    """The signed-out session this request's own cookie names, verified with this instance's
    current secret: its id and the cookie's own deadline (its ``exp``, or ``iat`` + the
    organization limit). Whether the owner ended it, and whether that is finished, is for
    ``record_session`` to read under its lock."""
    identity = parse_session_identity(config, cookie_value, allow_revoked=True)
    sid = identity.get(_SESSION_BROWSER_ID_KEY) if identity is not None else None
    if not isinstance(sid, str) or not _SESSION_BROWSER_ID_RE.fullmatch(sid):
        return None
    valid_until = int(identity["exp"])
    if _normalized_instance_kind(config.remote_access.vibe_cloud.instance_kind) == "organization":
        valid_until = min(valid_until, int(identity["iat"]) + ORGANIZATION_SESSION_TTL_SECONDS)
    return {"sid": sid, "valid_until": valid_until}


def same_browser_session(config: V2Config, cookie_value: str | None, subject: str) -> dict[str, Any] | None:
    """The session this request's own cookie proves the browser holds, for the same account.

    Only the cookie proves it: no name, user agent, address, device id, or sign-in link. A cookie
    of another account, a revoked or expired one, or one signed before a re-pair is not a match.
    """
    identity = parse_session_identity(config, cookie_value)
    if identity is None or identity.get("sub") != subject or not session_identity_is_current(identity):
        return None
    sid = identity.get(_SESSION_BROWSER_ID_KEY)
    if not isinstance(sid, str) or not _SESSION_BROWSER_ID_RE.fullmatch(sid):
        return None
    issued_at, expires_at, auth_time = int(identity["iat"]), int(identity["exp"]), int(identity["auth_time"])
    valid_until = expires_at
    if _normalized_instance_kind(config.remote_access.vibe_cloud.instance_kind) == "organization":
        # The request check refuses it from iat + the organization limit on, whatever its exp says.
        valid_until = min(valid_until, issued_at + ORGANIZATION_SESSION_TTL_SECONDS)
    return {
        "sid": sid,
        "binding": identity["_device_binding"],
        "subject": subject,
        "auth_time": auth_time,
        "valid_until": valid_until,
        # The latest exp any copy of this cookie can carry: what a sign-out tombstones it until.
        "cap": max(expires_at, auth_time + SESSION_ABSOLUTE_TTL_SECONDS),
    }


def _session_idle_ttl_seconds(instance_kind: object) -> int:
    """Return the idle lifetime of a browser session on this kind of instance."""

    if _normalized_instance_kind(instance_kind) == "personal":
        return PERSONAL_SESSION_TTL_SECONDS
    return ORGANIZATION_SESSION_TTL_SECONDS


def _positive_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _session_auth_time(payload: Mapping[str, Any]) -> int | None:
    """Return the sign-in time a session's absolute cap counts from.

    A cookie issued before ``auth_time`` existed counts from its
    ``claims_issued_at``, else its ``iat``, so the upgrade invalidates no
    cookie; the cap then holds from its first renewal on.
    """

    for key in ("auth_time", "claims_issued_at", "iat"):
        value = _positive_int(payload.get(key))
        if value is not None:
            return value
    return None


def _session_expiry(auth_time: int, *, now: int, instance_kind: object) -> int:
    return min(
        now + _session_idle_ttl_seconds(instance_kind),
        auth_time + SESSION_ABSOLUTE_TTL_SECONDS,
    )


def session_cookie_max_age(cookie_value: str, *, now: int | None = None) -> int:
    """Return the seconds left before the ``exp`` of a cookie this module issued."""

    current = int(time.time()) if now is None else now
    payload_text = cookie_value.rsplit(".", 1)[0]
    payload = json.loads(urllib.parse.unquote(payload_text))
    return max(0, int(payload["exp"]) - current)


def revoke_browser_session(payload: Mapping[str, Any]) -> bool:
    recorded, _ = revoke_browser_session_with_cleanup(payload)
    return recorded


def revoke_browser_session_with_cleanup(
    payload: Mapping[str, Any], *, logout: bool = False, account: bool = False, proof: tuple[str, str] | None = None,
    proof_generation: str | None = None, on_ended: Callable[[], None] = lambda: None,
) -> tuple[bool, bool]:
    """Durably sign one browser session out; report revocation and deferred cleanup separately.

    ``on_ended``: this very call ended a live session; one that was out already is recorded the same and ends nothing.

    ``account``: avibe.bot is asked to end the sign-in of this browser there as well, with the computer's proof of
    ``proof_generation`` (``credential_scope``).

    The revocation is kept until the session's absolute cap, the latest
    ``exp`` any cookie of this browser session can carry, so a copy of an older
    cookie, or one renewed by a request that raced the sign-out, stays revoked.
    """

    from storage import remote_access_authorization_service

    session_id = payload.get(_SESSION_BROWSER_ID_KEY)
    if not isinstance(session_id, str) or not _SESSION_BROWSER_ID_RE.fullmatch(session_id):
        return False, False
    try:
        expires_at = int(payload.get("exp", 0))
    except (TypeError, ValueError):
        return False, False
    auth_time = _session_auth_time(payload)
    if auth_time is not None:
        expires_at = max(expires_at, auth_time + SESSION_ABSOLUTE_TTL_SECONDS)
    try:
        deferred = remote_access_authorization_service.revoke_browser_session(
            session_id,
            expires_at=expires_at,
            now=int(time.time()),
            logout=logout,
            account=account,
            proof_generation=proof_generation,
            proof=proof,
            binding=payload.get("_device_binding"),
            subject=payload.get("sub"),
            on_revoked=lambda: (publish_browser_session_revoked(session_id), on_ended()),
        )
    except Exception:
        logger.warning("browser session revocation persistence failed", exc_info=True)
        return False, False
    if account:
        from vibe.account_signout_worker import notify_committed
        notify_committed()
    return True, bool(deferred)


def account_sign_in_is_known(payload: Mapping[str, Any]) -> bool:
    """Whether this Avibe itself can end the avibe.bot sign-in behind this session. In doubt yes: then nothing goes on from here."""
    from storage.db import get_cached_sqlite_engine
    from storage.device_account_signout import is_known

    try:
        with get_cached_sqlite_engine().connect() as conn:
            return is_known(conn, payload.get(_SESSION_BROWSER_ID_KEY))
    except Exception:
        logger.warning("could not look up the account sign-in of a session", exc_info=True)
        return True


def publish_browser_session_revoked(session_id: str) -> None:
    try:
        # The transport's door closes with the session, not at its next renewal:
        # the sidecar ends that device's connection and every stream in it.
        from vibe import direct_rendezvous

        direct_rendezvous.rendezvous.end_session(session_id)
    except Exception:
        logger.debug("failed to end a revoked session's direct admission", exc_info=True)
    try:
        from vibe.sse_broker import broker

        broker.publish(
            "authorization.session-revoked",
            {"browser_session_id": session_id},
        )
    except Exception:
        logger.debug("failed to publish browser session revocation", exc_info=True)


def _browser_session_is_revoked(
    payload: Mapping[str, Any],
    *,
    now: int,
    raise_on_error: bool = False,
) -> bool:
    from vibe.binding_admission import reset_in_progress
    if reset_in_progress():
        return True
    session_id = payload.get(_SESSION_BROWSER_ID_KEY)
    if not isinstance(session_id, str) or not _SESSION_BROWSER_ID_RE.fullmatch(session_id):
        return True
    from storage import remote_access_authorization_service

    try:
        return remote_access_authorization_service.browser_session_is_revoked(
            session_id, now=now, binding=payload.get('_device_binding', ''),
            subject=payload.get('sub', ''), auth_time=_session_auth_time(payload) or 0,
        )
    except Exception:
        # A session check that cannot be read never admits the request; callers
        # that can answer unavailable ask with raise_on_error=True so a busy
        # database refuses the request without signing the browser out.
        logger.warning("browser session revocation lookup failed", exc_info=True)
        if raise_on_error:
            raise
        return True


def _session_identity_deadline(config, payload):
    expiry = int(payload['exp'])
    if _normalized_instance_kind(config.remote_access.vibe_cloud.instance_kind) == 'organization':
        expiry = min(expiry, int(payload['iat']) + ORGANIZATION_SESSION_TTL_SECONDS)
    return expiry


def parse_session_identity(
    config: V2Config,
    cookie_value: str | None,
    *,
    allow_revoked: bool = False,
) -> dict[str, Any] | None:
    """Verify browser identity without evaluating current authorization.

    ``allow_revoked`` skips the sign-out lookup, for the sign-out itself.
    """

    if not cookie_value or "." not in cookie_value:
        return None
    if len(cookie_value.encode("utf-8")) > SESSION_COOKIE_MAX_VALUE_BYTES:
        return None
    cloud, _ = resolve_remote_access(config)
    if not cloud.session_secret:
        return None
    payload_text, signature = cookie_value.rsplit(".", 1)
    if not any(hmac.compare_digest(signature, _session_signature(secret, payload_text))
               for secret in cloud.session_verifiers(time.time())):
        return None
    try:
        payload = json.loads(urllib.parse.unquote(payload_text))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    instance_id = payload.get("instance_id")
    subject = payload.get("sub")
    if instance_id != cloud.instance_id or not isinstance(subject, str) or not subject:
        return None
    email = payload.get("email")
    if not isinstance(email, str) or not email.strip():
        return None
    try:
        issued_at = int(payload.get("iat", 0))
        expires_at = int(payload.get("exp", 0))
    except (TypeError, ValueError):
        return None
    current = int(time.time())
    if issued_at <= 0 or expires_at <= current or expires_at <= issued_at:
        return None
    # A cookie keeps the exp it was issued under. Once the instance is an
    # organization, one idle past the organization limit (a Personal cookie
    # from before a reclassification) is no longer accepted.
    if current >= _session_identity_deadline(config, payload):
        return None
    if "auth_time" in payload:
        auth_time = _positive_int(payload.get("auth_time"))
        if auth_time is None or auth_time > issued_at:
            return None
    else:
        # Fixed once here, from the cookie itself, so its renewal and its
        # sign-out agree on the cap.
        auth_time = _session_auth_time(payload) or issued_at
    authorization_reference = payload.get(_SESSION_AUTHORIZATION_REFERENCE_KEY)
    if not isinstance(authorization_reference, str) or not _SESSION_AUTHORIZATION_REFERENCE_RE.fullmatch(
        authorization_reference
    ):
        return None
    browser_session_id = payload.get(_SESSION_BROWSER_ID_KEY)
    if not isinstance(browser_session_id, str) or not _SESSION_BROWSER_ID_RE.fullmatch(
        browser_session_id
    ):
        return None
    cleaned: dict[str, Any] = {
        "email": email,
        "sub": subject,
        "instance_id": instance_id,
        "iat": issued_at,
        "exp": expires_at,
        "auth_time": auth_time,
        _SESSION_BROWSER_ID_KEY: browser_session_id,
        _SESSION_AUTHORIZATION_REFERENCE_KEY: authorization_reference,
        "_device_binding": device_binding(config),
    }
    claims_issued_at = _positive_int(payload.get("claims_issued_at"))
    if claims_issued_at is not None:
        cleaned["claims_issued_at"] = claims_issued_at
    for flag in ("device_registered", "device_known"):
        if payload.get(flag) is True:
            cleaned[flag] = True
    if not allow_revoked and _browser_session_is_revoked(cleaned, now=current):
        return None
    return cleaned


def session_identity_is_current(payload: Mapping[str, Any], *, now: int | None = None) -> bool:
    current = int(time.time()) if now is None else now
    try:
        expires_at = int(payload.get("exp", 0))
    except (TypeError, ValueError):
        return False
    return expires_at > current and not _browser_session_is_revoked(payload, now=current)


def _device_health_revision_matches(config: V2Config, payload: Mapping[str, Any]) -> bool:
    """Read the persisted watermark under config_file_lock; never consult or update the session cache."""
    try:
        saved = _read_authorization_revision_payload(_authorization_revision_state_path())
    except (OSError, RecursionError):
        return False
    if (not isinstance(saved, dict) or type(saved.get('schema_version')) is not int or saved['schema_version'] != 1
            or saved.get('instance_id') != config.remote_access.vibe_cloud.instance_id):
        return False
    try:
        revision = _normalize_authorization_revision(saved.get('authorization_revision'))
    except ValueError:
        return False
    checked = saved.get('source_updated_at')
    now = time.time()
    return (type(checked) in (int, float) and now - AUTHORIZATION_REVISION_MAX_AGE_SECONDS <= checked <= now
            and revision == _authorization_revision_from_claims(payload))


def live_authorization_is_current(config: V2Config, payload: Mapping[str, Any], *, now: int) -> bool:
    """Check the live answer under the pairing and registry write fences, without cloud I/O."""
    from storage import remote_access_authorization_service

    # Revision sync installs its watermark under the same config lock. It does not revoke
    # every older subject row, so a still-current row alone cannot authorize this operation.
    if not session_identity_is_current(payload, now=now) or not _device_health_revision_matches(config, payload):
        return False
    record = remote_access_authorization_service.load_reference_record(
        reference=payload[_SESSION_AUTHORIZATION_REFERENCE_KEY], instance_id=payload['instance_id'],
        subject=payload['sub'], now=now,
    )
    # A second request may have checked the same grant a second later. Compare authority, not timestamps.
    if not record or record['authorization_state'] != 'current' or record['email'] != payload['email']:
        return False
    claims = record['claims']
    role = normalize_instance_role(claims.get('vibe_instance_role'))
    return bool(
        role is not None
        and role == normalize_instance_role(payload.get('vibe_instance_role'))
        and all(claims.get(key) == payload.get(key)
                for key in (*_SESSION_AUTHORIZATION_CLAIM_KEYS, 'vibe_instance_kind')
                if key != 'vibe_instance_role')
    )


def _load_authorization_record(
    config: V2Config,
    identity: Mapping[str, Any],
    *,
    now: int,
) -> dict[str, Any] | None:
    from storage import remote_access_authorization_service

    instance_id = str(identity.get("instance_id") or "")
    subject = str(identity.get("sub") or "")
    reference = identity.get(_SESSION_AUTHORIZATION_REFERENCE_KEY)
    if not isinstance(reference, str):
        return None
    return remote_access_authorization_service.load_reference_record(
        reference=reference,
        instance_id=instance_id,
        subject=subject,
        now=now,
    )


def _validated_authorization_claims(config, record, *, binding_gate):
    if not binding_gate:
        return None
    if _known_kind_requires_runtime_pairing(config) and not _runtime_pairing_available(config):
        return None
    claims = record.get('claims')
    if not isinstance(claims, Mapping):
        return None
    from vibe.authorization import instance_kind_is_unsupported

    if instance_kind_is_unsupported(claims.get('vibe_instance_kind')):
        return None
    try:
        return session_claims_from_oidc(config, claims)
    except OAuthCodeExchangeError:
        return None


def _authorization_kind_needs_refresh(instance_kind, record):
    if instance_kind is None or record is None:
        return False
    claims = record.get('claims')
    stored = _normalized_instance_kind(claims.get('vibe_instance_kind')) if isinstance(claims, Mapping) else None
    return stored != instance_kind if stored is not None else record.get('authorization_state') in ('stale', 'current')


def accepted_link_account_context(config, record, *, binding_gate):
    """Project accepted account evidence, not a browser session or a request to refresh it."""
    from vibe.authorization import context_from_session_payload

    kind = _normalized_instance_kind(config.remote_access.vibe_cloud.instance_kind)
    if (not record or record['authorization_state'] != 'current' or kind is None
            or _authorization_kind_needs_refresh(kind, record)):
        return None
    claims = _validated_authorization_claims(config, record, binding_gate=binding_gate)
    if claims is None:
        return None
    return context_from_session_payload({**claims, 'sub': record['subject'], 'email': record['email'],
                                         'vibe_instance_kind': kind, 'claims_issued_at': record['claims'].get('claims_issued_at')})


def _validated_authorization_payload(
    config: V2Config,
    identity: Mapping[str, Any],
    record: Mapping[str, Any],
    *,
    binding_gate: bool | None = None,
) -> dict[str, Any] | None:
    # Class 2: one (ready, kind, generation) consultation per evaluation.
    # Callers that already captured the gate pass it in; this function must
    # not trigger a second live read inside the same evaluation.
    gate = binding_is_ready(config, identity) if binding_gate is None else binding_gate
    claims = _validated_authorization_claims(config, record, binding_gate=gate)
    if claims is None:
        return None
    record_email = record.get("email")
    if not isinstance(record_email, str) or not record_email.strip():
        return None
    payload = {
        key: value
        for key, value in identity.items()
        if key not in _SESSION_AUTHORIZATION_CLAIM_KEYS
        and key not in {"vibe_instance_kind", "claims_issued_at"}
    }
    payload["email"] = record_email.strip()
    payload.update(record["claims"])
    payload["vibe_instance_role"] = claims["vibe_instance_role"]
    reference = record.get("id")
    if isinstance(reference, str):
        payload[_SESSION_AUTHORIZATION_REFERENCE_KEY] = reference
    return payload


def _authorization_grace_end(record: Mapping[str, Any]) -> int:
    # The canonical decision uses integer time and includes the last second.
    return int(record.get('last_checked_at') or record.get('created_at') or 0) + ORGANIZATION_AUTHORIZATION_OUTAGE_GRACE_SECONDS + 1


def _authorization_within_grace(record: Mapping[str, Any], *, now: int) -> bool:
    try:
        end = _authorization_grace_end(record)
    except (TypeError, ValueError):
        return False
    return end - ORGANIZATION_AUTHORIZATION_OUTAGE_GRACE_SECONDS - 1 <= now < end


def _authorization_refresh_due(payload: Mapping[str, Any], *, now: int) -> bool:
    try:
        issued_at = int(payload.get("claims_issued_at", 0))
    except (TypeError, ValueError):
        return True
    return issued_at <= 0 or now >= issued_at + ORGANIZATION_AUTHORIZATION_REFRESH_SECONDS


def _fetch_authorization_context(
    config: V2Config,
    identity: Mapping[str, Any],
    record: Mapping[str, Any] | None,
    *,
    now: int,
    observed_revision: int | None,
) -> AuthorizationResolution:
    from storage import remote_access_authorization_service

    request_binding_generation = (
        remote_access_authorization_service.current_instance_binding_generation()
    )
    subject = str(identity.get("sub") or "").strip()
    record_email = record.get("email") if record is not None else None
    email = record_email.strip() if isinstance(record_email, str) and record_email.strip() else ""
    if not email:
        return AuthorizationResolution("unavailable", reason="authorization_context_invalid")
    request_payload: dict[str, Any] = {"sub": subject, "email": email}
    try:
        response = _device_json_request(
            config,
            "POST",
            "authorization-context",
            request_payload,
            timeout=8.0,
        )
    except BackendRequestError as exc:
        if exc.status == 403 and exc.payload.get("error") == "access_denied":
            previous_claims = record.get("claims") if record is not None else {}
            if not isinstance(previous_claims, Mapping):
                previous_claims = {}
            revoked_claims = dict(previous_claims)
            if observed_revision is not None:
                revoked_claims[_AUTHORIZATION_CHECKED_REVISION_KEY] = observed_revision
            try:
                _store_scoped_authorization(
                    config,
                    reference=(
                        str(record.get("id"))
                        if record is not None and record.get("id")
                        else None
                    ),
                    subject=subject,
                    email=email,
                    claims=revoked_claims,
                    authorization_state="revoked",
                    checked_at=now,
                    expected_binding_generation=request_binding_generation,
                )
            except remote_access_authorization_service.InstanceBindingChangedError:
                return AuthorizationResolution(
                    "unavailable",
                    reason="instance_binding_changed",
                )
            except Exception:
                logger.warning("remote authorization revocation persistence failed", exc_info=True)
            return AuthorizationResolution("revoked", reason="access_denied")
        return AuthorizationResolution("unavailable", reason="authorization_context_unavailable")
    except Exception:
        return AuthorizationResolution("unavailable", reason="authorization_context_unavailable")

    if response.get("sub") != subject or response.get("email") != email:
        return AuthorizationResolution("unavailable", reason="authorization_context_invalid")
    instance_kind = _normalized_instance_kind(response.get("instance_kind"))
    if instance_kind is None:
        return AuthorizationResolution("unavailable", reason="instance_kind_unavailable")
    try:
        claims = session_claims_from_oidc(config, response)
    except Exception:
        logger.warning("remote authorization context validation failed", exc_info=True)
        return AuthorizationResolution("unavailable", reason="authorization_context_invalid")
    live_state = remote_access_authorization_service.load_instance_binding_state(
        ensure=False
    )
    live_generation = int((live_state or {}).get("generation") or 0)
    live_id = str((live_state or {}).get("instance_id") or "")
    request_id = str(identity.get("instance_id") or "")
    if live_id and request_id and live_id != request_id:
        return AuthorizationResolution("unavailable", reason="instance_binding_changed")
    if live_generation > int(request_binding_generation):
        # Same-instance kind reclassification is still a binding change.
        return AuthorizationResolution("unavailable", reason="instance_binding_changed")
    try:
        persisted = _persist_instance_kind(
            str(identity.get("instance_id") or ""),
            instance_kind,
            expected_binding_generation=request_binding_generation,
        )
    except Exception:
        logger.warning("remote instance kind persistence failed", exc_info=True)
        persisted = False
    if persisted is False:
        live_state = remote_access_authorization_service.load_instance_binding_state(
            ensure=False
        )
        live_generation = int((live_state or {}).get("generation") or 0)
        live_id = str((live_state or {}).get("instance_id") or "")
        request_id = str(identity.get("instance_id") or "")
        if live_id and request_id and live_id != request_id:
            return AuthorizationResolution("unavailable", reason="instance_binding_changed")
        if live_generation > int(request_binding_generation):
            return AuthorizationResolution("unavailable", reason="instance_binding_changed")
        return AuthorizationResolution("unavailable", reason="instance_kind_persistence_failed")
    try:
        revision = _authorization_revision_from_claims(claims)
        if revision is not None:
            _replace_authorization_revision(config, revision)
        stored_claims = {**claims, "claims_issued_at": now}
        reference = _store_scoped_authorization(
            config,
            reference=(
                str(record.get("id"))
                if record is not None and record.get("id")
                else None
            ),
            subject=subject,
            email=email,
            claims=stored_claims,
            authorization_state="current",
            checked_at=now,
            instance_kind=instance_kind,
            expected_binding_generation=(
                int(persisted)
                if not isinstance(persisted, bool)
                else request_binding_generation
            ),
        )
        refreshed_record = remote_access_authorization_service.load_reference_record(
            reference=reference,
            instance_id=str(identity.get("instance_id") or ""),
            subject=subject,
            now=now,
        )
    except remote_access_authorization_service.InstanceBindingChangedError:
        return AuthorizationResolution("unavailable", reason="instance_binding_changed")
    except Exception:
        logger.warning("remote authorization context persistence failed", exc_info=True)
        return AuthorizationResolution("unavailable", reason="authorization_context_invalid")
    config.remote_access.vibe_cloud.instance_kind = instance_kind
    if refreshed_record is None:
        return AuthorizationResolution("unavailable", reason="authorization_context_persistence_failed")
    payload = _validated_authorization_payload(config, identity, refreshed_record)
    if payload is None:
        return AuthorizationResolution("unavailable", reason="authorization_context_invalid")
    return AuthorizationResolution.from_grant(payload, policy=instance_kind, refreshed=True)


def _refresh_authorization_context(
    config: V2Config,
    identity: Mapping[str, Any],
    record: Mapping[str, Any] | None,
    *,
    now: int,
    force: bool = False,
) -> AuthorizationResolution:
    key = _authorization_refresh_key(identity, record)
    with _AUTHORIZATION_REFRESH_LOCK:
        flight = _AUTHORIZATION_REFRESH_FLIGHTS.get(key)
        if flight is None:
            flight_lock = threading.Lock()
            flight_users = 0
        else:
            flight_lock, flight_users = flight
        _AUTHORIZATION_REFRESH_FLIGHTS[key] = (flight_lock, flight_users + 1)
    flight_lock.acquire()
    try:
        monotonic_now = time.monotonic()
        with _AUTHORIZATION_REFRESH_LOCK:
            recent_result = _AUTHORIZATION_REFRESH_RESULTS.get(key)
            last_failure = _AUTHORIZATION_REFRESH_FAILURES.get(key)
        observed_revision = (
            current_authorization_revision(config)
            if _authorization_revision_sync_configured(config)
            else None
        )
        if (
            not force
            and recent_result is not None
            and monotonic_now - recent_result[0] < AUTHORIZATION_REFRESH_FAILURE_BACKOFF_SECONDS
            and (
                observed_revision is None
                or recent_result[3] == observed_revision
            )
        ):
            from storage import remote_access_authorization_service

            current_record = remote_access_authorization_service.load_scoped(
                instance_id=key[0],
                subject=key[1],
                scope_kind=key[2],
                scope_ref=key[3],
            )
            if recent_result[1] == "revoked":
                return AuthorizationResolution("revoked", reason="access_denied")
            if current_record is not None:
                if current_record.get("authorization_state") == "revoked":
                    return AuthorizationResolution("revoked", reason="access_denied")
                if (
                    recent_result[1] == "current"
                    and current_record.get("authorization_state") == "current"
                ):
                    current_payload = _validated_authorization_payload(
                        config,
                        identity,
                        current_record,
                    )
                    if current_payload is not None:
                        return AuthorizationResolution.from_grant(
                            current_payload, policy=recent_result[2], refreshed=True,
                        )
        if (
            not force
            and last_failure is not None
            and monotonic_now - last_failure < AUTHORIZATION_REFRESH_FAILURE_BACKOFF_SECONDS
        ):
            return AuthorizationResolution("unavailable", reason="authorization_refresh_backoff")
        refreshed = _fetch_authorization_context(
            config,
            identity,
            record,
            now=now,
            observed_revision=observed_revision,
        )
        completed_at = time.monotonic()
        with _AUTHORIZATION_REFRESH_LOCK:
            _AUTHORIZATION_REFRESH_RESULTS.pop(key, None)
            if (
                refreshed.state == "unavailable"
                and refreshed.reason != "instance_binding_changed"
            ):
                _AUTHORIZATION_REFRESH_FAILURES[key] = completed_at
                if len(_AUTHORIZATION_REFRESH_FAILURES) > 1024:
                    cutoff = completed_at - AUTHORIZATION_REFRESH_FAILURE_BACKOFF_SECONDS
                    for stale_key in [
                        item
                        for item, failed_at in _AUTHORIZATION_REFRESH_FAILURES.items()
                        if failed_at < cutoff
                    ]:
                        _AUTHORIZATION_REFRESH_FAILURES.pop(stale_key, None)
            else:
                _AUTHORIZATION_REFRESH_FAILURES.pop(key, None)
                if refreshed.state in {"current", "revoked"}:
                    refreshed_revision = (
                        observed_revision
                        if refreshed.state == "revoked"
                        else _authorization_revision_from_claims(refreshed.payload)
                        if refreshed.payload is not None
                        else None
                    )
                    _AUTHORIZATION_REFRESH_RESULTS[key] = (
                        completed_at,
                        refreshed.state,
                        refreshed.policy,
                        refreshed_revision,
                    )
            if len(_AUTHORIZATION_REFRESH_RESULTS) > 1024:
                cutoff = completed_at - AUTHORIZATION_REFRESH_FAILURE_BACKOFF_SECONDS
                for stale_key in [
                    item
                    for item, (finished_at, _state, _policy, _revision) in _AUTHORIZATION_REFRESH_RESULTS.items()
                    if finished_at < cutoff
                ]:
                    _AUTHORIZATION_REFRESH_RESULTS.pop(stale_key, None)
        return refreshed
    finally:
        flight_lock.release()
        with _AUTHORIZATION_REFRESH_LOCK:
            current_flight = _AUTHORIZATION_REFRESH_FLIGHTS.get(key)
            if current_flight is not None and current_flight[0] is flight_lock:
                if current_flight[1] <= 1:
                    _AUTHORIZATION_REFRESH_FLIGHTS.pop(key, None)
                else:
                    _AUTHORIZATION_REFRESH_FLIGHTS[key] = (
                        flight_lock,
                        current_flight[1] - 1,
                    )


def _authorization_refresh_key(
    identity: Mapping[str, Any],
    record: Mapping[str, Any] | None,
) -> tuple[str, str, str, str, int]:
    scope_kind = str(record.get("scope_kind") or "instance") if record else "instance"
    scope_ref = (
        str(record.get("scope_ref") or identity.get("instance_id") or "")
        if record
        else str(identity.get("instance_id") or "")
    )
    try:
        from storage import remote_access_authorization_service

        generation = remote_access_authorization_service.current_instance_binding_generation(
            ensure=False
        )
    except Exception:
        generation = 0
    return (
        str(identity.get("instance_id") or ""),
        str(identity.get("sub") or ""),
        scope_kind,
        scope_ref,
        int(generation),
    )


def _schedule_authorization_refresh(
    config: V2Config,
    identity: Mapping[str, Any],
    record: Mapping[str, Any] | None,
    *,
    now: int,
) -> None:
    key = _authorization_refresh_key(identity, record)
    with _AUTHORIZATION_BACKGROUND_REFRESH_LOCK:
        if key in _AUTHORIZATION_BACKGROUND_REFRESHES:
            return
        _AUTHORIZATION_BACKGROUND_REFRESHES.add(key)

    def run() -> None:
        try:
            _refresh_authorization_context(config, identity, record, now=now)
        except Exception:
            logger.warning("Background remote authorization refresh failed", exc_info=True)
        finally:
            with _AUTHORIZATION_BACKGROUND_REFRESH_LOCK:
                _AUTHORIZATION_BACKGROUND_REFRESHES.discard(key)

    threading.Thread(
        target=run,
        name="remote-authorization-refresh",
        daemon=True,
    ).start()


def resolve_current_authorization(
    config: V2Config,
    identity: Mapping[str, Any],
    *,
    now: int | None = None,
    allow_refresh: bool = True,
    refresh_revoked: bool = False,
    require_live: bool = False,
) -> AuthorizationResolution:
    """Resolve instance access. require_live never admits from cache or outage grace."""

    revision_now = None if now is None else float(now)
    current = int(time.time()) if now is None else now
    try:
        expires_at = int(identity.get("exp", 0))
    except (TypeError, ValueError):
        return AuthorizationResolution("invalid_identity", reason="identity_expired")
    if expires_at <= current:
        return AuthorizationResolution("invalid_identity", reason="identity_expired")
    try:
        revoked_session = _browser_session_is_revoked(identity, now=current, raise_on_error=True)
    except Exception:
        return AuthorizationResolution(
            "unavailable",
            reason="authorization_record_unavailable",
        )
    if revoked_session:
        return AuthorizationResolution("invalid_identity", reason="identity_expired")
    try:
        record = _load_authorization_record(config, identity, now=current)
    except Exception:
        logger.warning("remote authorization record load failed", exc_info=True)
        return AuthorizationResolution(
            "unavailable",
            reason="authorization_record_unavailable",
        )
    if record is None:
        return AuthorizationResolution(
            "invalid_identity",
            reason="authorization_record_missing",
        )
    stale = record is not None and record.get("authorization_state") == "stale"
    # Older releases invalidated even a denial. Only the denied response
    # writer stores a checked revision separately from the signed one.
    revoked = record is not None and (
        record.get("authorization_state") == "revoked"
        or (stale and _AUTHORIZATION_CHECKED_REVISION_KEY in record["claims"])
    )
    if require_live:
        if revoked:
            return AuthorizationResolution('revoked', reason='access_denied')
        if not allow_refresh or not _runtime_pairing_available(config):
            return AuthorizationResolution('unavailable', reason='authorization_context_unavailable')
        # No recent result, owner background refresh, or outage grace.
        return _refresh_authorization_context(config, identity, record, now=current, force=True)
    if revoked:
        claims = record.get("claims")
        record_revision = (
            _authorization_checked_revision(claims)
            if isinstance(claims, Mapping)
            else None
        )
        observed_revision = (
            current_authorization_revision(config, now=revision_now)
            if _authorization_revision_sync_configured(config)
            else None
        )
        authority_changed = (
            observed_revision is not None
            and record_revision is not None
            and observed_revision != record_revision
        )
        if allow_refresh and (refresh_revoked or authority_changed):
            refreshed = _refresh_authorization_context(
                config,
                identity,
                record,
                now=current,
                force=refresh_revoked,
            )
            if refreshed.state != "unavailable":
                return refreshed
        return AuthorizationResolution("revoked", reason="access_denied")
    # Class 2: capture the binding gate ONCE for this evaluation. Both the
    # payload admission and the kind derivation below use this snapshot; a
    # reconciling that begins mid-evaluation can no longer collapse a failed
    # second read into the legacy no-kind branch.
    binding_gate = binding_is_ready(config, identity)
    payload = (
        _validated_authorization_payload(
            config, identity, record, binding_gate=binding_gate
        )
        if record is not None
        else None
    )
    if (
        payload is None
        and record is not None
        and not _runtime_pairing_available(config)
        and _known_kind_requires_runtime_pairing(config)
    ):
        return AuthorizationResolution("unavailable", reason="pairing_unavailable")
    if payload is None:
        return (
            _refresh_authorization_context(config, identity, record, now=current)
            if allow_refresh
            else AuthorizationResolution("unavailable", reason="authorization_context_missing")
        )

    instance_kind = (
        _normalized_instance_kind(config.remote_access.vibe_cloud.instance_kind)
        if binding_gate
        else None
    )
    signed_revision = _authorization_revision_from_claims(payload)
    current_revision = (
        current_authorization_revision(config, now=revision_now)
        if _authorization_revision_sync_configured(config)
        else None
    )
    if _authorization_kind_needs_refresh(instance_kind, record):
        # A row tagged with the previous kind (or invalidated by a
        # reclassification) must revalidate before EITHER kind-specific
        # policy runs — returning it as current under the new kind would let
        # the old kind's claims outlive the reclassification.
        if allow_refresh:
            return _refresh_authorization_context(config, identity, record, now=current)
        return AuthorizationResolution(
            "unavailable",
            reason="authorization_context_missing",
        )

    grant = AuthorizationResolution.from_grant(payload, policy=instance_kind)
    if stale:
        # Revalidate before any outage grace. A pre-kind owner keeps only the
        # legacy freshness checks below, never the durable Personal policy.
        legacy_owner = (instance_kind is None and payload["vibe_instance_role"] == "owner"
                        and payload["vibe_instance_access_source"] == "owner")
        if not legacy_owner and not is_personal_owner_grant(
            instance_kind, payload["vibe_instance_role"], payload["vibe_instance_access_source"],
        ):
            if allow_refresh:
                return _refresh_authorization_context(config, identity, record, now=current)
            return AuthorizationResolution("unavailable", reason="authorization_context_missing")
        grant = replace(grant, admitted_stale_record=record)
    if instance_kind is not None and not grant.bounded_freshness:
        if allow_refresh and (stale or (
            current_revision is not None and signed_revision is not None and current_revision != signed_revision
        )):
            _schedule_authorization_refresh(config, identity, record, now=current)
            return replace(grant, refresh_pending=True)
        return grant

    if grant.bounded_freshness:
        revision_unknown = current_revision is None or signed_revision is None
        revision_changed = (
            current_revision is not None
            and signed_revision is not None
            and current_revision != signed_revision
        )
        scheduled_refresh = _authorization_refresh_due(payload, now=current)
        within_grace = _authorization_within_grace(record, now=current)
        if (
            scheduled_refresh
            and not revision_unknown
            and not revision_changed
            and within_grace
            and allow_refresh
        ):
            _schedule_authorization_refresh(config, identity, record, now=current)
            return replace(
                grant,
                reason="authorization_refresh_scheduled",
                refresh_pending=True,
            )
        if (revision_changed or scheduled_refresh) and allow_refresh:
            refreshed = _refresh_authorization_context(config, identity, record, now=current)
            if refreshed.state != "unavailable":
                return refreshed
        if revision_unknown or revision_changed or scheduled_refresh:
            if within_grace:
                return replace(
                    grant,
                    reason="authorization_grace",
                    refresh_pending=allow_refresh and (revision_changed or scheduled_refresh),
                )
            return AuthorizationResolution(
                "unavailable",
                policy=instance_kind,
                reason="authorization_grace_expired",
            )
        return grant

    # Pre-kind pairings keep the former strict freshness contract until a
    # successful backchannel response fills the kind. They fail unavailable,
    # never as a fake browser logout.
    if not _authorization_revision_sync_configured(config):
        return grant
    legacy_current = (
        current_revision is not None
        and signed_revision == current_revision
        and not _authorization_refresh_due(payload, now=current)
    )
    if legacy_current:
        if stale and allow_refresh:
            _schedule_authorization_refresh(config, identity, record, now=current)
            return replace(grant, refresh_pending=True)
        return grant
    if allow_refresh:
        return _refresh_authorization_context(config, identity, record, now=current)
    return AuthorizationResolution("unavailable", reason="instance_kind_unavailable")


def session_counts_without_asking(config: V2Config, identity: Mapping[str, Any]) -> tuple[bool | None, bool]:
    """Whether a session would be accepted now, looked at and not used.

    For the renewal of a lasting direct admission. It is the check a request
    passes (``resolve_current_authorization``: the sign-out register, the
    binding, the authorization record) on the identity that session last
    showed, with three differences, all of them "less": it asks avibe.bot
    nothing and schedules no refresh; it renews no cookie; and it notes no
    activity. Returns ``(counts, is_owner)``; ``counts`` is ``None`` when it
    cannot tell without asking: an authorization that has to be refreshed, or
    one a request would only be let through on for the length of an outage.
    """
    now = int(time.time())
    try:
        if now >= _session_identity_deadline(config, identity):
            return False, False
        resolution = resolve_current_authorization(config, identity, now=now, allow_refresh=False)
    except Exception:
        logger.debug("lasting direct admission: session check failed", exc_info=True)
        return None, False
    if resolution.state == "unavailable":
        return None, False
    if not resolution.current:
        return False, False
    if resolution.reason == "authorization_grace":
        # A request would ask avibe.bot here (the claims are due, or the
        # authorization revision moved or is unknown) and is let through on the
        # outage grace only when no answer comes. Without asking, that is not
        # known: a session that was removed or demoted an hour ago looks the same.
        return None, False
    from vibe.authorization import context_from_session_payload

    return True, context_from_session_payload(resolution.payload).has_role("owner")


async def resolve_current_authorization_async(
    config: V2Config,
    identity: Mapping[str, Any],
    *,
    now: int | None = None,
    allow_refresh: bool = True,
    refresh_revoked: bool = False,
) -> AuthorizationResolution:
    import asyncio

    return await asyncio.to_thread(
        resolve_current_authorization,
        config,
        identity,
        now=now,
        allow_refresh=allow_refresh,
        refresh_revoked=refresh_revoked,
    )


def renew_session_cookie(
    config: V2Config,
    payload: Mapping[str, Any],
    *,
    now: int | None = None,
) -> str:
    """Slide browser identity without pretending cached claims were refreshed."""

    cloud, _ = resolve_remote_access(config)
    if not cloud.session_secret:
        raise ValueError("Remote access session secret is not configured")
    current = int(time.time()) if now is None else now
    auth_time = _session_auth_time(payload) or current
    expires_at = _session_expiry(auth_time, now=current, instance_kind=cloud.instance_kind)
    if expires_at <= current:
        raise ValueError("session_absolute_lifetime_reached")
    reference = payload.get(_SESSION_AUTHORIZATION_REFERENCE_KEY)
    if not isinstance(reference, str) or not _SESSION_AUTHORIZATION_REFERENCE_RE.fullmatch(reference):
        raise ValueError("session_authorization_reference_required")
    browser_session_id = payload.get(_SESSION_BROWSER_ID_KEY)
    if not isinstance(browser_session_id, str) or not _SESSION_BROWSER_ID_RE.fullmatch(browser_session_id):
        raise ValueError("browser_session_id_required")
    identity = {
        "email": str(payload.get("email") or ""),
        "sub": str(payload.get("sub") or ""),
        "instance_id": str(payload.get("instance_id") or ""),
        "iat": current,
        "exp": expires_at,
        "auth_time": auth_time,
        "claims_issued_at": int(payload.get("claims_issued_at", payload.get("iat", current))),
        **{flag: True for flag in ('device_registered', 'device_known') if payload.get(flag)},
        _SESSION_BROWSER_ID_KEY: browser_session_id,
        _SESSION_AUTHORIZATION_REFERENCE_KEY: reference,
    }
    from storage.device_registry import touch

    touch(browser_session_id, current, expires_at)
    return _encode_session_cookie(cloud.signing_secret, identity)


def parse_session_cookie(config: V2Config, cookie_value: str | None) -> dict[str, Any] | None:
    """Compatibility wrapper returning only a currently authorized session."""

    identity = parse_session_identity(config, cookie_value)
    if identity is None:
        return None
    result = resolve_current_authorization(config, identity)
    return result.payload if result.current else None


def validate_session_cookie(config: V2Config, cookie_value: str | None) -> bool:
    return parse_session_cookie(config, cookie_value) is not None


def session_needs_renewal(
    payload: Mapping[str, Any],
    now: int | None = None,
    *,
    instance_kind: object = None,
    renew_after: int = SESSION_RENEW_AFTER_SECONDS,
) -> bool:
    """Return whether a successful request should re-issue the session cookie.

    The cookie is re-issued once it is more than ``renew_after`` seconds old
    (SESSION_RENEW_AFTER_SECONDS, or SESSION_NAVIGATION_RENEW_AFTER_SECONDS for
    a top-level page load), or sooner when that would move its expiry later by
    more than that (a cookie from before this policy), and never once it sits
    at the cap.
    """
    current = now if now is not None else int(time.time())
    try:
        issued_at = int(payload.get("iat", 0))
        expires_at = int(payload.get("exp", 0))
    except (TypeError, ValueError):
        return False
    auth_time = _session_auth_time(payload)
    if auth_time is None:
        return False
    renewed_expires_at = _session_expiry(auth_time, now=current, instance_kind=instance_kind)
    if renewed_expires_at <= current or renewed_expires_at == expires_at:
        return False
    return (
        current - issued_at > renew_after
        or renewed_expires_at - expires_at > renew_after
    )


def session_authorization_refresh_deadline(payload: Mapping[str, Any]) -> int | None:
    """Return the wall-clock deadline for refreshing signed authorization claims."""

    try:
        claims_issued_at = int(payload.get("claims_issued_at", payload.get("iat", 0)))
    except (TypeError, ValueError):
        return None
    if claims_issued_at <= 0:
        return None
    return claims_issued_at + SESSION_AUTHORIZATION_REFRESH_SECONDS


def session_needs_authorization_refresh(payload: Mapping[str, Any], now: int | None = None) -> bool:
    """Return whether authorization claims must be refreshed through OIDC."""

    current = now if now is not None else int(time.time())
    deadline = session_authorization_refresh_deadline(payload)
    return deadline is None or current >= deadline


def authorization_url(
    config: V2Config,
    state: str,
    nonce: str,
    code_challenge: str,
    redirect_uri: str | None = None,
) -> str:
    cloud = config.remote_access.vibe_cloud
    params = {
        "client_id": cloud.client_id,
        "redirect_uri": redirect_uri or cloud.redirect_uri,
        "response_type": "code",
        "scope": "openid email",
        "state": state,
        "nonce": nonce,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    if cloud.dev_login_hint:
        params["login_hint"] = cloud.dev_login_hint
    return f"{cloud.authorization_endpoint}?{urllib.parse.urlencode(params)}"


def exchange_oauth_code(
    config: V2Config,
    code: str,
    code_verifier: str,
    redirect_uri: str | None = None,
) -> dict[str, Any]:
    cloud = config.remote_access.vibe_cloud
    response = requests.post(
        cloud.token_endpoint,
        data={
            "grant_type": "authorization_code",
            "client_id": cloud.client_id,
            "redirect_uri": redirect_uri or cloud.redirect_uri,
            "code": code,
            "code_verifier": code_verifier,
        },
        headers={"Accept": "application/json", "User-Agent": "avibe/dev"},
        timeout=20,
    )
    try:
        response.raise_for_status()
    except requests.HTTPError as exc:
        detail = ""
        try:
            payload = response.json()
            detail = str(payload.get("error") or payload.get("detail") or "")
        except Exception:
            detail = response.text[:120]
        raise OAuthCodeExchangeError("token_endpoint_rejected", detail or str(exc)) from exc
    try:
        token_payload = response.json()
    except ValueError as exc:
        raise OAuthCodeExchangeError("invalid_token_response", str(exc)) from exc
    id_token = token_payload.get("id_token")
    if not id_token:
        raise OAuthCodeExchangeError("missing_id_token")
    try:
        jwk_client = PyJWKClient(cloud.jwks_uri)
        signing_key = jwk_client.get_signing_key_from_jwt(id_token)
        claims = jwt.decode(
            id_token,
            signing_key.key,
            algorithms=["RS256"],
            audience=cloud.client_id,
            issuer=cloud.issuer,
            leeway=OAUTH_ID_TOKEN_CLOCK_LEEWAY_SECONDS,
        )
    except jwt.InvalidIssuerError as exc:
        raise OAuthCodeExchangeError("invalid_issuer", str(exc)) from exc
    except jwt.InvalidAudienceError as exc:
        raise OAuthCodeExchangeError("invalid_audience", str(exc)) from exc
    except jwt.ExpiredSignatureError as exc:
        raise OAuthCodeExchangeError("expired_id_token", str(exc)) from exc
    except jwt.ImmatureSignatureError as exc:
        raise OAuthCodeExchangeError("immature_id_token", str(exc)) from exc
    except jwt.InvalidTokenError as exc:
        raise OAuthCodeExchangeError("invalid_id_token", str(exc)) from exc
    except Exception as exc:
        raise OAuthCodeExchangeError("jwks_or_token_validation_failed", str(exc)) from exc
    if claims.get("vibe_instance_id") != cloud.instance_id:
        raise OAuthCodeExchangeError("invalid_instance_id")
    if not claims.get("email_verified"):
        raise OAuthCodeExchangeError("email_not_verified")
    session_claims = session_claims_from_oidc(config, claims)
    return {"claims": claims, "session_claims": session_claims, "token": token_payload}


# --- OAuth handshake store -------------------------------------------------
#
# The login handshake (PKCE ``code_verifier`` + ``nonce`` + device binding) lives
# only between the login-start redirect and the ``/auth/callback`` of one flow
# (~5 min). iOS standalone PWAs run the cross-origin authorize step in a separate
# in-app-browser context, so the handshake *cookie* the callback reads can belong
# to a different ``GET /`` generation than the consent the user approved; we
# therefore also keep the handshake here, keyed by the signed state's random id, so
# the callback can recover it by the (signature-verified) state in the callback URL.
#
# Kept in process memory, not on disk: the UI server is a single process that
# handles both the redirect and the callback, the data is short-lived, and a
# mid-flow restart just means the user logs in again. This avoids a disk/inode DoS
# surface entirely and makes single-use + the cap trivially atomic under one lock.

OAUTH_HANDSHAKE_TTL_SECONDS = 300
# Cap on live handshakes — bounds memory under a burst of unauthenticated login
# starts; sheds new entries when full (preserving in-flight logins). Far above any
# realistic concurrent-login count. (The unauthenticated /auth rate limiter is the
# primary bound; this is a backstop.)
OAUTH_HANDSHAKE_MAX_ENTRIES = 2048
_OAUTH_HANDSHAKE_RID_RE = re.compile(r"\A[A-Za-z0-9_-]{1,64}\Z")
# Guards prune + capacity-check + insert/pop so admission and single-use are atomic.
_OAUTH_STORE_LOCK = threading.Lock()
_oauth_handshakes: dict[str, dict[str, Any]] = {}
# Throttle the "at capacity" warning so it can't itself grow the log under the flood
# it reports.
_OAUTH_STORE_CAPACITY_WARN_INTERVAL_SECONDS = 60.0
_oauth_store_capacity_warned_at = 0.0


def _prune_oauth_handshakes(now: int) -> None:
    """Drop expired handshakes. Caller must hold ``_OAUTH_STORE_LOCK``."""
    for rid in [rid for rid, record in _oauth_handshakes.items() if record.get("exp", 0) <= now]:
        _oauth_handshakes.pop(rid, None)


def _warn_oauth_store_at_capacity() -> None:
    """Log the capacity-shed warning at most once per interval (call under the lock)."""
    global _oauth_store_capacity_warned_at
    now = time.monotonic()
    if now - _oauth_store_capacity_warned_at >= _OAUTH_STORE_CAPACITY_WARN_INTERVAL_SECONDS:
        _oauth_store_capacity_warned_at = now
        logger.warning("oauth handshake store at capacity (>= %d); shedding writes", OAUTH_HANDSHAKE_MAX_ENTRIES)


def store_oauth_handshake(
    rid: str,
    *,
    nonce: str,
    code_verifier: str,
    next_target: str,
    device_hash: str | None = None,
    redirect_uri: str | None = None,
) -> None:
    """Persist a login handshake in memory, keyed by the signed state's random id.

    Single-use, ``OAUTH_HANDSHAKE_TTL_SECONDS`` TTL. Invalid ids are ignored.
    ``device_hash`` binds a later store-fallback recovery to the originating browser.
    """
    if not _OAUTH_HANDSHAKE_RID_RE.match(rid or ""):
        return
    now = int(time.time())
    record = {
        "nonce": nonce,
        "code_verifier": code_verifier,
        "next": next_target,
        "device_hash": device_hash,
        "redirect_uri": redirect_uri,
        "exp": now + OAUTH_HANDSHAKE_TTL_SECONDS,
    }
    with _OAUTH_STORE_LOCK:
        _prune_oauth_handshakes(now)
        # At capacity (a flood of fresh entries): shed this one rather than grow
        # unbounded, but keep in-flight logins. Re-storing an existing id is allowed
        # (it doesn't grow the store).
        if len(_oauth_handshakes) >= OAUTH_HANDSHAKE_MAX_ENTRIES and rid not in _oauth_handshakes:
            _warn_oauth_store_at_capacity()
            return
        _oauth_handshakes[rid] = record


def pop_oauth_handshake(rid: str | None) -> dict[str, Any] | None:
    """Return and remove (single-use) the handshake for ``rid``; None if absent/expired.

    ``dict.pop`` under the lock is atomic, so concurrent callbacks for the same
    ``rid`` get exactly one winner.
    """
    if not rid or not _OAUTH_HANDSHAKE_RID_RE.match(rid):
        return None
    with _OAUTH_STORE_LOCK:
        record = _oauth_handshakes.pop(rid, None)
    if record is None or record.get("exp", 0) <= int(time.time()):
        return None
    return record
